"""
Teufel Raumfeld Player Provider.

Raumfeld exposes a central *RaumfeldHost* webservice that manages the system's
*rooms* and dynamic *zones* (groups of rooms). We model:

* each Raumfeld **room** as a stable Music Assistant :class:`RaumfeldPlayer`
* each Raumfeld **zone** as a Music Assistant sync-group (leader + members)

A :class:`RaumfeldHost` keeps an in-memory model of the host's current rooms, zones and
devices, which we read from; commands go to the host's web service and to the UPnP
services of its renderers.

A background supervisor owns the host connection: it never hard-fails on a
(temporarily) unreachable host, and it stops following the host when it drops, until it
can be reached again.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, cast
from urllib.parse import urljoin, urlparse

import aiohttp
from async_upnp_client.exceptions import UpnpError
from music_assistant_models.enums import IdentifierType, ProtocolRole
from music_assistant_models.errors import MusicAssistantError

from music_assistant.constants import (
    CONF_ENABLE_ICY_METADATA,
    CONF_IP_ADDRESS,
    CONF_PORT,
    CONF_PROTOCOL_IDENTIFIERS,
)
from music_assistant.controllers.players.matching import DeviceIdentity, identifiers_match
from music_assistant.models.player_provider import PlayerProvider

from . import webservice
from .constants import (
    BUTTON_ITEM_CACHE_TTL,
    CACHE_CATEGORY_BUTTON_ITEMS,
    CACHE_CATEGORY_RELEASED_OUTPUTS,
    CACHE_CATEGORY_ROOM_ID,
    DEFAULT_PORT,
    DEVICE_INFO_TIMEOUT,
    GROUP_SETTLE_TIME,
    HOST_CHECK_FAILURES,
    HOST_ERRORS,
    HOST_SEARCH_INTERVAL,
    INITIAL_UPDATE_TIMEOUT,
    LIBRARY_REFRESH_INTERVAL,
    LINE_IN_OBJECT_ID,
    PROTOCOL_ID_PREFIX,
    RECONNECT_INTERVAL,
    RELEASED_OUTPUTS_KEY,
    ROOM_ID_CACHE_TTL,
    STATION_BUTTONS,
    UNLOAD_TIMEOUT,
    ZONE_WATCH_INTERVAL,
)
from .events import (
    ROOM_EVENTS_PATH,
    ROOM_TRANSPORT_EVENTS_PATH,
    ZONE_EVENTS_PATH,
    RendererEvents,
)
from .helpers import (
    discover_hosts,
    host_is_valid,
    parse_control_url,
    parse_library_items,
    parse_line_in,
    parse_model_name,
    parse_serial_number,
    room_udn_to_protocol_id,
    serial_to_protocol_id,
)
from .host import RaumfeldHost
from .player import RaumfeldPlayer
from .upnp import (
    SERVICE_AV_TRANSPORT,
    SERVICE_CONTENT_DIRECTORY,
    SERVICE_RENDERING_CONTROL,
    browse,
    get_action,
    get_software_version,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from music_assistant_models.config_entries import ConfigEntry

    from music_assistant.models.player_protocol import PlayerProtocol


class RaumfeldPlayerProvider(PlayerProvider):
    """Player provider for Teufel Raumfeld multiroom devices."""

    host: RaumfeldHost
    # the volume and mute events of the rooms' own renderers, and their transport events
    # (what Spotify Connect plays on a room outside any zone)
    room_events: RendererEvents
    room_transport_events: RendererEvents
    # the transport events of the zone renderers, and the zones last subscribed to
    zone_events: RendererEvents
    _zone_event_locations: set[str]
    _host_address: str
    _host_port: int
    _supervisor_task: asyncio.Task[None] | None = None
    _update_task: asyncio.Task[None] | None = None
    _zone_watch_task: asyncio.Task[None] | None = None
    # the host's zones as seen on the previous look, when they differed from Music
    # Assistant's groups, since when it could not be told whether a leader was taken out
    # of them, how many group changes MA is making right now, and when the last one ended
    _pending_zones: frozenset[frozenset[str]] | None = None
    _undecided_since: float | None = None
    _group_changes: int = 0
    _group_changed_at: float = 0.0
    _connected: bool = False
    # health checks the host has missed in a row while connected
    _host_check_failures: int = 0
    # when the network was last searched for a host that stopped answering
    _host_searched_at: float = 0.0
    # renderer UUID -> (Line-In stream url, title) for rooms that expose an analog input
    _line_in: dict[str, tuple[str, str]]
    # when the station buttons were last read
    _library_read_at: float = 0.0
    # room name -> renderer hardware serial, the basis for the protocol id. Read from the
    # device once and kept, so a resync does not refetch a description per room.
    _room_serials: dict[str, str]
    # room name -> UDN of the renderer the room's serial, model and control URL were read from
    _room_serial_renderers: dict[str, str]
    # room name -> renderer model name, read from the same device description
    _room_models: dict[str, str]
    # room name -> AVTransport control URL of its renderer as the description gives it,
    # usually relative to the renderer's own address
    _room_transport_paths: dict[str, str]
    # room UDN -> UDN of the renderer the room is read and controlled through
    # (see _settle_room_renderer)
    _room_renderers: dict[str, str]
    # room UDN -> the protocol id the room got before, or None if it never got one; read from
    # the cache once per room (see _load_room_pin)
    _room_pins: dict[str, str | None]
    # renderer UDN -> device description, for the renderers of rooms of several speakers
    _renderer_descriptions: dict[str, str]
    # room name -> protocol id, from _room_pins or _room_serials on every sync (see _assign_room_ids)
    _room_ids: dict[str, str]
    # rooms already warned about falling back to their room UDN, so the warning goes out once
    # per room
    _shared_serial_warned: set[str]
    # protocol id of an output taken off a room -> UDN of the speaker it belongs to; read from
    # the cache once (see CACHE_CATEGORY_RELEASED_OUTPUTS)
    _released_outputs: dict[str, str] | None
    # room name -> software version of its speaker, and the rooms it was read for since the
    # last connect: a speaker that installed an update restarts, and the host with it
    _room_versions: dict[str, str]
    _versions_read: set[str]
    # held while the rooms are synced, which discovery and the supervisor both do
    _sync_lock: asyncio.Lock

    def line_in(self, renderer_uuid: str | None) -> tuple[str, str] | None:
        """Return the ``(stream url, title)`` of a room's Line-In input, or ``None``."""
        if not renderer_uuid:
            return None
        return self._line_in.get(renderer_uuid.lower())

    def room_model(self, room: str) -> str | None:
        """
        Return the model name of a room's renderer, or ``None`` if it is unknown.

        :param room: The Raumfeld room name to look up.
        """
        return self._room_models.get(room)

    def room_speaker_count(self, room: str) -> int:
        """
        Return how many speakers the host lists in a room.

        :param room: The Raumfeld room name to look up.
        """
        return len(self.host.renderer_udns(room))

    def room_software_version(self, room: str) -> str | None:
        """
        Return the software version of a room's speaker, or ``None`` if it is unknown.

        :param room: The Raumfeld room name to look up.
        """
        return self._room_versions.get(room)

    def room_transport_url(self, room: str) -> str | None:
        """
        Return the AVTransport control URL of a room's own renderer, or ``None``.

        :param room: The Raumfeld room name to look up.
        """
        # joined to the renderer's current address: it gets a new port when it restarts,
        # while the serial and this path are read only once
        path = self._room_transport_paths.get(room)
        location = self.room_renderer_location(room)
        if path is None or location is None:
            return None
        return urljoin(location, path)

    def zone_location(self, zone: list[str]) -> str | None:
        """
        Return the device description URL of a zone's renderer, or ``None``.

        :param zone: The rooms of the zone.
        """
        if (zone_udn := self.host.zone_udn(zone)) is None:
            return None
        return self.host.location(zone_udn)

    @property
    def group_change_settling(self) -> bool:
        """Return whether a group change Music Assistant made is still running or settling."""
        return bool(self._group_changes) or time.time() - self._group_changed_at < GROUP_SETTLE_TIME

    @contextmanager
    def changing_group(self) -> Iterator[None]:
        """Keep the host's zones from being mirrored while Music Assistant changes a group."""
        self._group_changes += 1
        try:
            yield
        finally:
            self._group_changes -= 1
            # the settle time counts from the end of the change, a failed one included
            self._group_changed_at = time.time()

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to configure this provider (setup input is in setup_flow)."""
        return ()

    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        self._host_address = str(self.get_setup_value(CONF_IP_ADDRESS) or "")
        self._host_port = cast("int", self.get_setup_value(CONF_PORT) or DEFAULT_PORT)
        self._line_in = {}
        self._room_serials = {}
        self._room_serial_renderers = {}
        self._room_models = {}
        self._room_transport_paths = {}
        self._room_renderers = {}
        self._room_pins = {}
        self._renderer_descriptions = {}
        self._room_ids = {}
        self._shared_serial_warned = set()
        self._released_outputs = None
        self._room_versions = {}
        self._versions_read = set()
        self._sync_lock = asyncio.Lock()
        # empty until connected; replaced by a fresh one on every connect
        self.host = RaumfeldHost(self.mass.http_session, self._host_url, self._handle_rooms_changed)
        self.room_events = RendererEvents(
            self.mass, ROOM_EVENTS_PATH, SERVICE_RENDERING_CONTROL, self._handle_room_event
        )
        self.room_transport_events = RendererEvents(
            self.mass,
            ROOM_TRANSPORT_EVENTS_PATH,
            SERVICE_AV_TRANSPORT,
            self._handle_room_transport_event,
        )
        self.zone_events = RendererEvents(
            self.mass, ZONE_EVENTS_PATH, SERVICE_AV_TRANSPORT, self._handle_zone_event
        )
        self._zone_event_locations = set()
        # a background supervisor owns the connection so a missing or (temporarily)
        # unreachable host never leaves the provider permanently unavailable
        self._supervisor_task = self.mass.create_task(self._supervise())

    async def unload(self, is_removed: bool = False) -> None:
        """Handle unload/close of the provider."""
        tasks = [
            task
            for task in (self._supervisor_task, self._update_task, self._zone_watch_task)
            if task and not task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            # let them finish, so following the host has ended before the provider is gone
            await asyncio.wait(tasks, timeout=UNLOAD_TIMEOUT)
        self._supervisor_task = None
        self._update_task = None
        self._zone_watch_task = None
        try:
            async with asyncio.timeout(UNLOAD_TIMEOUT):
                await asyncio.gather(
                    self.room_events.close(),
                    self.room_transport_events.close(),
                    self.zone_events.close(),
                )
        except TimeoutError:
            self.logger.debug("Ending the Raumfeld renderer events took too long")

    async def discover_players(self) -> None:
        """Attach the rooms of the connected host that have no attached protocol."""
        # the supervisor does the same on every check of the host; this brings a room back
        # without waiting for it, after its player was enabled or removed
        if self._connected:
            await self._sync_rooms()

    def get_zone_for_room(self, room: str) -> list[str] | None:
        """
        Return the sorted room list of the zone ``room`` belongs to, or ``None`` if idle.

        :param room: The Raumfeld room name to look up.
        """
        for zone_rooms in self.host.get_zones():
            if room in zone_rooms:
                return list(zone_rooms)
        return None

    def room_renderer_location(self, room: str) -> str | None:
        """
        Return the device description URL of a room's own (physical) media renderer.

        :param room: The Raumfeld room name to look up.
        """
        if (renderer_udn := self._room_renderer_udn(room)) is None:
            return None
        return self.host.location(renderer_udn)

    def resolve_room_renderer(self, room: str) -> tuple[str | None, str | None]:
        """
        Return the ``(renderer UUID, renderer IP)`` for a room, or ``(None, None)``.

        :param room: The Raumfeld room name to look up.
        """
        rend_udn = self._room_renderer_udn(room)
        devloc = self.host.location(rend_udn) if rend_udn else None
        uuid = rend_udn.removeprefix("uuid:") if rend_udn else None
        ip_address = urlparse(devloc).hostname if devloc else None
        return uuid, ip_address

    async def browse_library(self, object_id: str, children: bool) -> str | None:
        """
        Browse the host's own library, returning its DIDL-Lite, or ``None`` if it gave none.

        :param object_id: The library object to browse.
        :param children: Whether to list its children rather than describe it.
        :raises UpnpError: When the host's media server rejects the request.
        :raises KeyError: When the host lists no media server.
        """
        return await browse(
            self.mass.http_session, self._media_server_location(), object_id, children
        )

    async def create_zone(self, rooms: list[str]) -> None:
        """
        Have the host put rooms in a zone of their own.

        :param rooms: The rooms of the new zone.
        :raises KeyError: When the host does not know one of the rooms.
        """
        room_udns = [self._known_room_udn(room) for room in rooms]
        await webservice.connect_rooms_to_zone(self.mass.http_session, self._host_url, room_udns)

    async def add_room_to_zone(self, room: str, zone: list[str]) -> None:
        """
        Have the host add a room to an existing zone.

        :param room: The room to add.
        :param zone: The rooms of the zone to add it to.
        :raises KeyError: When the host does not know the room or the zone.
        """
        if (zone_udn := self.host.zone_udn(zone)) is None:
            raise KeyError(f"No zone of {', '.join(zone)}")
        await webservice.connect_room_to_zone(
            self.mass.http_session, self._host_url, self._known_room_udn(room), zone_udn
        )

    async def drop_room(self, room: str) -> None:
        """
        Have the host take a room out of its zone.

        :param room: The room to take out.
        :raises KeyError: When the host does not know the room.
        """
        await webservice.drop_room(
            self.mass.http_session, self._host_url, self._known_room_udn(room)
        )

    async def enter_standby(self, room: str) -> None:
        """
        Switch a room off (manual standby).

        :param room: The room to switch off.
        :raises KeyError: When the host does not know the room.
        """
        await webservice.enter_manual_standby(
            self.mass.http_session, self._host_url, self._known_room_udn(room)
        )

    async def leave_standby(self, room: str) -> None:
        """
        Wake a room from standby.

        :param room: The room to wake.
        :raises KeyError: When the host does not know the room.
        """
        await webservice.leave_standby(
            self.mass.http_session, self._host_url, self._known_room_udn(room)
        )

    async def refresh_station_buttons(self, player: RaumfeldPlayer) -> None:
        """
        Read a room's station buttons again, as they can be reassigned at any time.

        A room whose buttons cannot be read keeps the ones it has.

        :param player: The player of the room.
        """
        if (buttons := await self._read_station_buttons(player.room)) is not None:
            player.set_station_buttons(buttons)

    async def _supervise(self) -> None:
        """Supervise the host connection: connect when reachable, pause when it drops."""
        while True:
            try:
                if not self._connected:
                    await self._try_connect()
                elif self._update_task is None or self._update_task.done():
                    # following the host ended (it stopped answering), which would freeze
                    # its state - drop so the next cycle reconnects and follows it again
                    await self._disconnect(f"stopped answering ({self._follow_error()})")
                elif not await host_is_valid(
                    self.mass.http_session, self._host_address, self._host_port
                ):
                    # one missed answer is a slow host; only a run of them is a lost one
                    self._host_check_failures += 1
                    if self._host_check_failures >= HOST_CHECK_FAILURES:
                        await self._disconnect(
                            f"did not answer {HOST_CHECK_FAILURES} health checks in a row"
                        )
                else:
                    self._host_check_failures = 0
                    # host still healthy: re-sync so a room that (re)appeared or vanished
                    # (e.g. a speaker returning from deep standby) is attached again or
                    # detached without needing a full reconnect
                    await self._resync()
            except asyncio.CancelledError:
                raise
            except HOST_ERRORS as err:
                self.logger.debug("Raumfeld supervisor error: %r", err)
            except Exception:
                # anything else (an answer from the host nobody expected) must not
                # end the supervisor, or the provider would never reconnect this session
                self.logger.exception("Unexpected error in the Raumfeld connection supervisor")
            await asyncio.sleep(RECONNECT_INTERVAL)

    async def _try_connect(self) -> None:
        """Try once to connect to the host and register its rooms."""
        if not self._host_address:
            self.logger.debug("No Raumfeld host configured yet; will retry")
            return
        if (
            not await host_is_valid(self.mass.http_session, self._host_address, self._host_port)
            and not await self._follow_moved_host()
        ):
            self.logger.debug("Raumfeld host %s not reachable yet; will retry", self._host_address)
            return
        # a fresh host object avoids stale state left by a previous failed attempt
        self.host = RaumfeldHost(self.mass.http_session, self._host_url, self._handle_rooms_changed)
        self._update_task = self.mass.create_task(self.host.run())
        try:
            async with asyncio.timeout(INITIAL_UPDATE_TIMEOUT):
                await self.host.wait_ready()
        except TimeoutError:
            self.logger.warning(
                "Timed out waiting for initial data from Raumfeld host %s; will retry",
                self._host_address,
            )
            await self._disconnect("initial update timed out")
            return
        # load Line-In inputs before attaching the rooms so each room can expose its own
        await self._load_line_in()
        self._library_read_at = 0.0
        self._versions_read = set()
        await self.mass.cache.delete(
            None, category=CACHE_CATEGORY_BUTTON_ITEMS, provider=self.instance_id
        )
        await self._resync()
        # restore the existing Raumfeld zones into MA's group state (e.g. a group that
        # survived a restart), then keep following changes made outside Music Assistant
        self._sync_groups()
        self._pending_zones = None
        self._zone_watch_task = self.mass.create_task(self._watch_zones())
        self._connected = True
        self.logger.info("Connected to Raumfeld host %s", self._host_address)

    async def _follow_moved_host(self) -> bool:
        """
        Look for the host on the network, and take its new address when it moved.

        Returns whether a host answers at the address the provider now uses.
        """
        if time.time() - self._host_searched_at < HOST_SEARCH_INTERVAL:
            return False
        self._host_searched_at = time.time()
        try:
            found = [host for host in await discover_hosts() if host != self._host_address]
        except OSError as err:
            self.logger.debug("Searching the network for the Raumfeld host failed: %r", err)
            return False
        if len(found) > 1:
            # another Raumfeld system on the same network: which one is ours cannot be told
            self.logger.debug(
                "Found more than one other Raumfeld host (%s), keeping %s",
                found,
                self._host_address,
            )
            return False
        if not found or not await host_is_valid(self.mass.http_session, found[0], self._host_port):
            return False
        self.logger.info(
            "Raumfeld host moved from %s to %s, using the new address", self._host_address, found[0]
        )
        self._host_address = found[0]
        self._update_setup_data(CONF_IP_ADDRESS, found[0])
        return True

    async def _disconnect(self, reason: str) -> None:
        """Stop the update loop and mark players unavailable until the host returns."""
        if self._connected:
            self.logger.warning("Raumfeld host %s %s - pausing", self._host_address, reason)
        self._connected = False
        self._host_check_failures = 0
        for task in (self._update_task, self._zone_watch_task):
            if task and not task.done():
                task.cancel()
        self._update_task = None
        self._zone_watch_task = None
        for player in self.protocols:
            if isinstance(player, RaumfeldPlayer):
                player.set_available(False)

    async def _resync(self) -> None:
        """Periodic re-sync: register rooms that (re)appeared and unregister vanished ones."""
        await self._sync_rooms()
        await self._refresh_room_events()
        await self._refresh_zone_events()
        if time.time() - self._library_read_at >= LIBRARY_REFRESH_INTERVAL:
            self._library_read_at = time.time()
            await self._load_library_sources()

    async def _load_library_sources(self) -> None:
        """Read each room's station buttons, and offer them as sources."""
        for player in self.protocols:
            if isinstance(player, RaumfeldPlayer):
                await self.refresh_station_buttons(player)

    async def _read_station_buttons(self, room: str) -> list[tuple[int, str, str, bool]] | None:
        """
        Return the station buttons of a room's speaker: ``(button, object id, title, container)``.

        Return ``None`` when the buttons could not be read.

        :param room: The Raumfeld room name.
        """
        renderer_uuid, _ = self.resolve_room_renderer(room)
        if renderer_uuid is None:
            return None
        try:
            action = await get_action(
                self.mass.http_session,
                self._media_server_location(),
                SERVICE_CONTENT_DIRECTORY,
                "GetStationButtonAssignment",
            )
            assigned = [
                (button, response.get("ObjectID") or "")
                for button in STATION_BUTTONS
                if (
                    response := await action.async_call(
                        Renderer=f"uuid:{renderer_uuid}", Button=button
                    )
                )
            ]
        except (*HOST_ERRORS, UpnpError) as err:
            self.logger.debug("Failed to read the station buttons of %s: %r", room, err)
            return None
        buttons = []
        for button, object_id in assigned:
            if not object_id:
                continue
            if (item := await self._describe_button_item(object_id)) is None:
                # whether it is an album or a single item decides how it plays, so a button
                # whose item could not be read waits for a later read
                continue
            buttons.append((button, object_id, *item))
        return buttons

    async def _describe_button_item(self, object_id: str) -> tuple[str, bool] | None:
        """
        Return the title of a button's item and whether it is a container, or ``None``.

        :param object_id: The library object assigned to the button.
        """
        # a reassigned button gets a new object id, so a cached id needs no new read
        cached = await self.mass.cache.get(
            object_id, provider=self.instance_id, category=CACHE_CATEGORY_BUTTON_ITEMS
        )
        if cached is not None:
            title, container = cached
            return str(title), bool(container)
        items = parse_library_items(await self._browse(object_id, children=False))
        if not items:
            return None
        await self.mass.cache.set(
            object_id,
            [items[0][1], items[0][2]],
            expiration=BUTTON_ITEM_CACHE_TTL,
            provider=self.instance_id,
            category=CACHE_CATEGORY_BUTTON_ITEMS,
        )
        return items[0][1], items[0][2]

    async def _browse(self, object_id: str, children: bool) -> str | None:
        """
        Browse the host's media server, returning its DIDL-Lite, or ``None``.

        :param object_id: The library object to browse.
        :param children: Whether to list its children rather than describe it.
        """
        try:
            return await self.browse_library(object_id, children)
        except (*HOST_ERRORS, UpnpError) as err:
            self.logger.debug("Failed to browse %s on the Raumfeld host: %r", object_id, err)
            return None

    async def _load_line_in(self) -> None:
        """Fetch the host's Line-In inputs, keyed by renderer UUID."""
        try:
            didl = await self.browse_library(LINE_IN_OBJECT_ID, children=True)
        except (*HOST_ERRORS, UpnpError) as err:
            self.logger.debug("Failed to browse Raumfeld Line-In inputs: %r", err)
            return
        self._line_in = parse_line_in(didl)

    async def _sync_rooms(self) -> None:
        """Register a protocol for every Raumfeld room; unregister the ones of rooms that left."""
        async with self._sync_lock:
            # ``get_rooms`` returns the list of room names currently known to the host.
            rooms = self.host.get_rooms()
            self._forget_moved_renderers(rooms)
            # a new room's id comes from its renderer's hardware serial, which has to be read
            # from the device once; a new room whose serial we cannot read yet is skipped for
            # now rather than attached under an id that would have to change once the serial
            # comes in. A room keeps the id it got, see _assign_room_ids.
            for room in rooms:
                await self._load_room_pin(room)
                await self._settle_room_renderer(room)
                await self._ensure_room_serial(room)
            self._assign_room_ids(rooms)
            await self._pin_room_ids()
            await self._read_software_versions(
                [room for room in rooms if room not in self._versions_read]
            )
            ids = {
                room: protocol_id
                for room in rooms
                if (protocol_id := self._room_protocol_id(room)) is not None
            }
            # a room whose UDN the host no longer lists (e.g. a speaker that dropped to deep
            # standby or left the network) is gone until it returns; its player stays,
            # unavailable. Match on the stable protocol id, never the room name, so a rename
            # does not orphan it. Detached before any room attaches: a room that now has
            # another id can only take over the player of its old one once that is detached.
            for known in self.protocols:
                if isinstance(known, RaumfeldPlayer) and known.protocol_id not in ids.values():
                    await self.mass.players.unregister(known.protocol_id)
            for room, protocol_id in ids.items():
                if (existing := self.get_protocol(protocol_id)) is not None:
                    # already attached (e.g. after a reconnect): mark it available and, since
                    # the protocol id is tied to the hardware, follow a room rename by
                    # refreshing the stored room name (used for host calls) and the display name
                    if isinstance(existing, RaumfeldPlayer):
                        existing.set_room(room)
                        existing.set_software_version(self.room_software_version(room))
                        # a room keeps its player when the speaker it plays through changes
                        existing.set_model(self.room_model(room))
                        existing.set_speaker_count(self.room_speaker_count(room))
                        renderer_uuid, renderer_ip = self.resolve_room_renderer(room)
                        existing.set_line_in(self.line_in(renderer_uuid))
                        await existing.set_renderer(renderer_uuid, renderer_ip)
                        existing.set_available(True)
                    self._ensure_icy_default(protocol_id)
                    continue
                if not self.mass.players.wants_protocol(protocol_id):
                    continue
                player = RaumfeldPlayer(provider=self, protocol_id=protocol_id, room=room)
                await self.mass.players.register(player)
                # attaching creates the record; a room that did not attach (e.g. while the
                # provider unloads) has no record to store the default in
                if self.get_protocol(protocol_id) is player:
                    self._ensure_icy_default(protocol_id)
                    self.logger.debug("Registered Raumfeld room '%s' as %s", room, protocol_id)
            await self._let_go_of_moved_speakers(rooms, ids)

    async def _refresh_room_events(self) -> None:
        """Follow the events of every room's own renderer, and tell each room which come in."""
        locations = [
            location
            for room in self.host.get_rooms()
            if (location := self.room_renderer_location(room)) is not None
        ]
        await asyncio.gather(
            self.room_events.refresh(locations), self.room_transport_events.refresh(locations)
        )
        for player in self.protocols:
            if isinstance(player, RaumfeldPlayer):
                location = self.room_renderer_location(player.room)
                player.set_rendering_events(
                    location is not None and self.room_events.follows(location)
                )
                player.set_room_transport_events(
                    location is not None and self.room_transport_events.follows(location)
                )

    async def _refresh_zone_events(self) -> None:
        """Follow the events of every zone renderer, and tell each room whether its zone's come in."""
        self._zone_event_locations = self._zone_locations()
        await self.zone_events.refresh(self._zone_event_locations)
        for player in self.protocols:
            if not isinstance(player, RaumfeldPlayer):
                continue
            zone = self.get_zone_for_room(player.room)
            location = self.zone_location(zone) if zone else None
            followed = location is not None and self.zone_events.follows(location)
            player.set_zone_events(location if followed else None)

    def _zone_locations(self) -> set[str]:
        """Return the description URLs of the zone renderers the host lists."""
        return {
            location
            for zone in self.host.get_zones()
            if (location := self.zone_location(zone)) is not None
        }

    def _handle_zone_event(self, location: str, changes: dict[str, str]) -> None:
        """Have the rooms of a zone read it, after it reported a change."""
        rooms = next(
            (zone for zone in self.host.get_zones() if self.zone_location(zone) == location), []
        )
        if state := changes.get("TransportState"):
            self.logger.debug("Zone %s reports %s", rooms, state)
        for player in self.protocols:
            if isinstance(player, RaumfeldPlayer) and player.room in rooms:
                player.zone_event(location)

    def _handle_room_event(self, location: str, changes: dict[str, str]) -> None:
        """Pass a room renderer's volume and mute event on to the room's player."""
        for player in self.protocols:
            if (
                isinstance(player, RaumfeldPlayer)
                and self.room_renderer_location(player.room) == location
            ):
                player.set_rendering_events(True)
                player.apply_rendering_event(changes)

    def _handle_room_transport_event(self, location: str, _changes: dict[str, str]) -> None:
        """Have a room read what its own renderer plays, after it reported a change."""
        for player in self.protocols:
            if (
                isinstance(player, RaumfeldPlayer)
                and self.room_renderer_location(player.room) == location
            ):
                player.set_room_transport_events(True)
                player.state_event()

    def _handle_rooms_changed(self, rooms: set[str]) -> None:
        """Have rooms read, after the host reported a new power state or Spotify session."""
        for player in self.protocols:
            if isinstance(player, RaumfeldPlayer) and player.room in rooms:
                player.state_event()

    async def _watch_zones(self) -> None:
        """Follow zone changes made outside Music Assistant (e.g. in the Raumfeld app)."""
        while True:
            await asyncio.sleep(ZONE_WATCH_INTERVAL)
            try:
                await self._follow_zones()
                if self._zone_locations() != self._zone_event_locations:
                    # a zone was made or ended: follow its events right away
                    await self._refresh_zone_events()
            except asyncio.CancelledError:
                raise
            except HOST_ERRORS as err:
                self.logger.debug("Failed to compare Raumfeld zones: %r", err)
            except Exception:
                # one bad look must not end the watcher, or zone changes made in the
                # Raumfeld app would no longer be followed until the host reconnects
                self.logger.exception("Unexpected error while following the Raumfeld zones")

    async def _follow_zones(self) -> None:
        """Mirror the host's zones once they differ from MA's groups and have settled."""
        zones = self._grouped_zones()
        # compare with the groups MA shows right now, not with what was mirrored last: a
        # group made in MA and undone in the Raumfeld app brings the host back to a layout
        # that was mirrored before, while MA still shows the group
        if zones == self._shown_groups():
            self._pending_zones = None
            self._undecided_since = None
            return
        # Regrouping passes through states in between, on the host as well as while Music
        # Assistant changes a group itself. Mirroring one of those is what once left two
        # players leading each other, so only a layout that held for two looks in a row is
        # taken over, and none at all while a change MA made is still settling.
        if zones != self._pending_zones:
            self._pending_zones = zones
            self._undecided_since = None
            return
        if self.group_change_settling:
            return
        # A leader taken out of the zone its group plays in hands its queue over to the
        # rooms that play on, as MA does when a leader leaves its group; mirroring the zones
        # first would leave those rooms playing a queue that no player shows.
        undecided = False
        for player in list(self.protocols):
            if not isinstance(player, RaumfeldPlayer):
                continue
            handing_over = await player.leave_group_if_dropped()
            if handing_over:
                self._pending_zones = None
                self._undecided_since = None
                return
            undecided = undecided or handing_over is None
        owners = await self._queue_owners()
        if undecided or owners is None:
            # a zone did not answer, or the layout or playback moved on meanwhile: look
            # again, until mirroring the zones as they are is all that is left
            if self._undecided_since is None:
                self._undecided_since = time.time()
            if time.time() - self._undecided_since < GROUP_SETTLE_TIME:
                return
        # the reads took a while: mirror only the layout they were taken for
        if self.group_change_settling or self._grouped_zones() != zones:
            return
        self.logger.debug(
            "Raumfeld zones differ from the groups shown, following them: %s -> %s",
            sorted(sorted(group) for group in self._shown_groups()),
            sorted(sorted(zone) for zone in zones),
        )
        self._pending_zones = None
        self._undecided_since = None
        self._sync_groups(owners or {})

    def _grouped_zones(self) -> frozenset[frozenset[str]]:
        """Return the host's zones that hold more than one room with a player."""
        zones = (
            frozenset(room for room in zone_rooms if self._room_player(room) is not None)
            for zone_rooms in self.host.get_zones()
        )
        return frozenset(zone for zone in zones if len(zone) > 1)

    def _shown_groups(self) -> frozenset[frozenset[str]]:
        """Return the sync groups Music Assistant shows right now, as sets of rooms."""
        groups = set()
        for player in self.protocols:
            if not isinstance(player, RaumfeldPlayer) or not player.leads_group:
                continue
            members = (self.get_protocol(pid) for pid in player.group_members)
            groups.add(
                frozenset(member.room for member in members if isinstance(member, RaumfeldPlayer))
            )
        return frozenset(groups)

    def _room_player(self, room: str) -> RaumfeldPlayer | None:
        """Return the attached protocol of a room, or ``None``."""
        if (protocol_id := self._room_protocol_id(room)) is None:
            return None
        player = self.get_protocol(protocol_id)
        return player if isinstance(player, RaumfeldPlayer) else None

    async def _queue_owners(self) -> dict[frozenset[str], str] | None:
        """
        Return the room whose queue a zone plays, for each zone more than one room claims.

        Return ``None`` while that cannot be told: a zone did not answer, or playback changed
        on one of those rooms during the reads.
        """
        # two groups that both play a queue MA started, merged in the Raumfeld app, play on
        # with only one of those queues: the zone's stream tells which
        owners: dict[frozenset[str], str] = {}
        generations: dict[RaumfeldPlayer, int] = {}
        for zone_rooms in self.host.get_zones():
            claimants = self._queue_claimants(
                [player for room in zone_rooms if (player := self._room_player(room)) is not None]
            )
            if len(claimants) < 2:
                continue
            generations.update((claimant, claimant.playback_generation) for claimant in claimants)
            answers = []
            for claimant in claimants:
                answers.append(plays := await claimant.plays_queue_in(list(zone_rooms)))
                if plays:
                    owners[frozenset(zone_rooms)] = claimant.protocol_id
                    break
            else:
                if None in answers:
                    return None
        if not all(
            player.playback_unchanged_since(generation)
            for player, generation in generations.items()
        ):
            return None
        return owners

    def _sync_groups(self, owners: dict[frozenset[str], str] | None = None) -> None:
        """
        Mirror the current Raumfeld zones into the players' sync-group state.

        :param owners: For zones more than one room claims, the room whose queue plays there.
        """
        groups: dict[str, list[str]] = {}
        for zone_rooms in self.host.get_zones():
            # coordinator first: the room the zone was created from (get_zones sorts them)
            member_ids = [
                member.protocol_id
                for room in self._zone_rooms_leader_first(zone_rooms)
                if (member := self._room_player(room)) is not None
            ]
            if len(member_ids) < 2:
                continue
            owner = (owners or {}).get(frozenset(zone_rooms))
            leader_id = owner if owner in member_ids else self._pick_leader(member_ids)
            groups[leader_id] = [leader_id, *(pid for pid in member_ids if pid != leader_id)]
        # Every player gets its list in one pass, leaders and all others (emptied) alike: a
        # former leader that became a follower must not keep a stale list, or it would form
        # a circular group with the new leader. A follower plays its leader's queue, so the
        # next item of its own queue goes, before an end watch could start it later on.
        followers = {member_id for members in groups.values() for member_id in members[1:]}
        for player in self.protocols:
            if isinstance(player, RaumfeldPlayer):
                player.set_group_members(groups.get(player.protocol_id, []))
                if player.protocol_id in followers:
                    player.drop_next_item()

    def _pick_leader(self, member_ids: list[str]) -> str:
        """
        Return which member leads a zone's group in Music Assistant.

        :param member_ids: The protocol ids of the zone's rooms, the zone coordinator first.
        """
        # The member playing a queue Music Assistant started leads, and failing that one that
        # already leads a group here: the host's coordinator is often another room than the
        # one MA grouped or played from, and making that other room the leader would leave
        # the queue's own player showing nothing. A follower is passed over: it mirrors its
        # leader's playing state, and still names its own queue as its source until it is
        # stopped. Only a zone with neither (made and played from the Raumfeld app) takes
        # the host's coordinator.
        members = [
            member
            for member_id in member_ids
            if isinstance(member := self.get_protocol(member_id), RaumfeldPlayer)
        ]
        if claimants := self._queue_claimants(members):
            return claimants[0].protocol_id
        for member in members:
            if member.leads_group:
                return member.protocol_id
        return member_ids[0]

    def _queue_claimants(self, members: list[RaumfeldPlayer]) -> list[RaumfeldPlayer]:
        """Return the members that play a queue Music Assistant started, followers left out."""
        following = {
            member_id
            for player in self.protocols
            if isinstance(player, RaumfeldPlayer) and player.leads_group
            for member_id in player.group_members[1:]
        }
        return [
            member
            for member in members
            if member.plays_own_queue and member.protocol_id not in following
        ]

    def _room_protocol_id(self, room: str) -> str | None:
        """Return the protocol id of a room, or ``None`` if its serial is not known yet."""
        return self._room_ids.get(room)

    def _assign_room_ids(self, rooms: list[str]) -> None:
        """
        Give each room the protocol id it had, or derive one from its serial or room UDN.

        :param rooms: The rooms the host lists now.
        """
        # The host runs virtual renderers that inherit its own serial, so two rooms can end
        # up reporting the same one. Only one of them can use it as its id; the other falls
        # back to its room UDN so it still shows up. Taking the rooms in a fixed order (by
        # room UDN) makes the same room keep the serial on every start, so ids - and the
        # player config stored under them - do not swap between restarts. A room whose
        # speaker came from a room that keeps the id it gave falls back the same way.
        ids: dict[str, str] = {}
        # protocol id -> the room that has it
        claimed: dict[str, str] = {}
        for room in rooms:
            if (pinned := self._room_pin(room)) is not None and pinned not in claimed:
                claimed[pinned] = room
                ids[room] = pinned
        unassigned = [room for room in rooms if room not in ids and room in self._room_serials]
        for room in sorted(unassigned, key=self._room_sort_key):
            serial = self._room_serials[room]
            if (protocol_id := serial_to_protocol_id(serial)) not in claimed:
                claimed[protocol_id] = room
                ids[room] = protocol_id
                continue
            room_udn = self._room_udn(room)
            if room_udn is None:
                continue
            ids[room] = room_udn_to_protocol_id(room_udn)
            if room not in self._shared_serial_warned:
                self._shared_serial_warned.add(room)
                holder = claimed[protocol_id]
                if self._room_pin(holder) == protocol_id:
                    self.logger.warning(
                        "Room %s reports serial %s, whose id room %s keeps from before; using "
                        "its room UDN for its id instead, which a rebuild of the Raumfeld "
                        "system would change",
                        room,
                        serial,
                        holder,
                    )
                else:
                    self.logger.warning(
                        "Room %s reports the same serial (%s) as room %s; using its room UDN "
                        "for its id instead, which a rebuild of the Raumfeld system would "
                        "change",
                        room,
                        serial,
                        holder,
                    )
        self._room_ids = ids

    def _follow_error(self) -> str:
        """Return why following the host ended, for the log."""
        task = self._update_task
        if task is None or not task.done() or task.cancelled() or task.exception() is None:
            return "no reason given"
        error = task.exception()
        # the host model ends with a group holding the error of the read that gave up
        while isinstance(error, BaseExceptionGroup) and error.exceptions:
            error = error.exceptions[0]
        return repr(error)

    def _room_udn(self, room: str) -> str | None:
        """Return the room UDN the host reports for a room, or ``None``."""
        return self.host.room_udn(room)

    def _known_room_udn(self, room: str) -> str:
        """Return the room UDN the host reports for a room, raising ``KeyError`` if none."""
        if (udn := self._room_udn(room)) is None:
            raise KeyError(f"Unknown room {room}")
        return udn

    def _media_server_location(self) -> str:
        """Return the description URL of the host's media server, raising ``KeyError`` if none."""
        udn = self.host.media_server_udn
        if udn is None or (location := self.host.location(udn)) is None:
            raise KeyError("The Raumfeld host lists no media server")
        return location

    @property
    def _host_url(self) -> str:
        """Return the base URL of the host's web service."""
        return f"http://{self._host_address}:{self._host_port}"

    def _forget_moved_renderers(self, rooms: list[str]) -> None:
        """
        Drop what was read for a room whose renderer now sits in another room.

        :param rooms: The rooms the host reports now.
        """
        # A speaker moved to another room (or a room set up again under a new UDN) still
        # holds its serial under the room it left. Kept, it would claim that serial first
        # and push the speaker in its new room onto a room-UDN id, a new player each move.
        owners = self._renderer_rooms(rooms)
        for room, renderer_udn in list(self._room_serial_renderers.items()):
            if owners.get(renderer_udn, room) != room:
                self._forget_room(room)

    def _renderer_rooms(self, rooms: list[str]) -> dict[str, str]:
        """
        Return the room each renderer the host lists sits in, by renderer UDN.

        :param rooms: The rooms the host reports now.
        """
        return {
            renderer_udn: room
            for room in rooms
            if (room_udn := self._room_udn(room)) is not None
            for renderer_udn in self._room_renderer_list(room_udn)
        }

    async def _let_go_of_moved_speakers(self, rooms: list[str], ids: dict[str, str]) -> None:
        """
        Let go of what belongs to a speaker that plays in another room now.

        Only a speaker the host lists in another room counts: a speaker in deep standby is
        not listed at all, the same as one that left the Raumfeld system, and comes back.

        :param rooms: The rooms the host reports now.
        :param ids: The protocol id of each room the host lists now that has one, by room name.
        """
        if self.mass.closing:
            return
        owners = self._renderer_rooms(rooms)
        await self._remove_left_rooms(ids, owners)
        await self._release_moved_outputs(ids, owners)
        await self._drop_superseded_outputs(ids)

    async def _remove_left_rooms(self, ids: dict[str, str], owners: dict[str, str]) -> None:
        """
        Remove the player of a room the host no longer lists, whose speaker is in another room now.

        Moving the only speaker of a room into another one ends the room. Its player would stay
        behind, unavailable, and keep the outputs of that speaker, so they would not show up
        as the player of their own that a further speaker of a room gets.

        :param ids: The protocol id of each room the host lists now that has one, by room name.
        :param owners: The room each renderer the host lists sits in, by renderer UDN.
        """
        listed = set(ids.values())
        kept = {
            player_id
            for protocol_id in listed
            if (player_id := self.mass.players.get_player_id_of_protocol(protocol_id))
        }
        for protocol_id in self.mass.config.get_protocol_ids_of_provider(self.instance_id):
            if protocol_id in listed or (renderer_uuid := self._stored_uuid(protocol_id)) is None:
                continue
            renderer_udn = f"uuid:{renderer_uuid}"
            room = owners.get(renderer_udn)
            # a room without an id yet may still take the id of the speaker; one that plays
            # through the speaker may be the same room under another id, see _assign_room_ids
            if room not in ids or self._room_renderer_udn(room) == renderer_udn:
                continue
            player_id = self.mass.players.get_player_id_of_protocol(protocol_id)
            if player_id is None or player_id in kept:
                continue
            self.logger.info(
                "The speaker of %s plays in room %s now; removing the player of the room it left",
                protocol_id,
                room,
            )
            await self.mass.players.remove(player_id)

    async def _release_moved_outputs(self, ids: dict[str, str], owners: dict[str, str]) -> None:
        """
        Take the outputs of a speaker that is in another room now off the room it left.

        An output taken off gets a player of its own. A room that plays through the speaker of
        an output taken off before takes it back, also the room it was taken off once the
        speaker returns there: the server keeps an output taken off a player apart from it.

        :param ids: The protocol id of each room the host lists now that has one, by room name.
        :param owners: The room each renderer the host lists sits in, by renderer UDN.
        """
        released = await self._load_released_outputs()
        known = dict(released)
        rooms = [
            (room, protocol)
            for room, protocol_id in ids.items()
            if isinstance(protocol := self.get_protocol(protocol_id), RaumfeldPlayer)
            and protocol.player is not None
        ]
        changed: dict[str, RaumfeldPlayer] = {}
        for room, protocol in rooms:
            own = [self._speaker_identity(udn) for udn in self.host.renderer_udns(room)]
            elsewhere = {
                udn: self._speaker_identity(udn) for udn, owner in owners.items() if owner != room
            }
            for output in self._room_outputs(protocol):
                identity = self._output_identity(output)
                if any(identifiers_match(identity, speaker) for speaker in own):
                    continue
                speaker_udn = self._speaker_of(identity, elsewhere)
                if speaker_udn is not None and await self._release_output(
                    output, speaker_udn, room
                ):
                    changed[protocol.protocol_id] = protocol
        for room, protocol in rooms:
            if await self._take_back_outputs(room, protocol):
                changed[protocol.protocol_id] = protocol
        for output_id in list(released):
            if self.mass.players.get_player_id_of_protocol(output_id) is None:
                # the output is gone for good
                del released[output_id]
        if released != known:
            await self.mass.cache.set(
                RELEASED_OUTPUTS_KEY,
                released,
                expiration=ROOM_ID_CACHE_TTL,
                provider=self.instance_id,
                category=CACHE_CATEGORY_RELEASED_OUTPUTS,
                persistent=True,
            )
        for protocol in changed.values():
            # an unused player of the speaker the room plays through now may join it
            await self.mass.players.register(protocol)

    async def _take_back_outputs(self, room: str, protocol: RaumfeldPlayer) -> bool:
        """
        Merge into a room the outputs taken off before of the speaker it plays through now.

        The outputs of another speaker of the room, which the room took while it played through
        that one, are taken off it first. Returns whether the room changed.

        :param room: The Raumfeld room name.
        :param protocol: The attached protocol of the room.
        """
        released = self._released_outputs or {}
        player = protocol.player
        speaker_udn = self._room_renderer_udn(room)
        if player is None or speaker_udn is None:
            return False
        speaker = self._speaker_identity(speaker_udn)
        holders: set[str] = set()
        for output_id, owner_udn in list(released.items()):
            if owner_udn != speaker_udn:
                continue
            holder_id = self.mass.players.get_player_id_of_protocol(output_id)
            if holder_id == player.player_id:
                del released[output_id]
            elif holder_id is not None and self._holds_only(holder_id, speaker):
                holders.add(holder_id)
        if not holders:
            return False
        others = {
            udn: self._speaker_identity(udn)
            for udn in self.host.renderer_udns(room)
            if udn != speaker_udn
        }
        changed = False
        for output in self._room_outputs(protocol):
            identity = self._output_identity(output)
            if identifiers_match(identity, speaker):
                continue
            if (other_udn := self._speaker_of(identity, others)) is not None:
                changed |= await self._release_output(output, other_udn, room)
        for holder_id in holders:
            try:
                await self.mass.players.merge_players(player.player_id, holder_id)
            except MusicAssistantError as err:
                self.logger.debug("Could not add %s to room %s: %r", holder_id, room, err)
                continue
            self.logger.info("Room %s plays through its speaker again; took its outputs back", room)
            changed = True
        return changed

    async def _release_output(self, output: PlayerProtocol, speaker_udn: str, room: str) -> bool:
        """
        Take an output off the player of a room, and remember the speaker it belongs to.

        Returns whether it was taken off.

        :param output: The output, attached to the player of the room.
        :param speaker_udn: The UDN of the speaker the output belongs to.
        :param room: The Raumfeld room name.
        """
        try:
            await self.mass.players.unlink_protocol(output.protocol_id)
        except MusicAssistantError as err:
            self.logger.debug("Could not take %s off room %s: %r", output.protocol_id, room, err)
            return False
        self.logger.info("%s belongs to another speaker now; taken off room %s", output.name, room)
        if self._released_outputs is not None:
            self._released_outputs[output.protocol_id] = speaker_udn
        return True

    async def _drop_superseded_outputs(self, ids: dict[str, str]) -> None:
        """
        Remove a room's cast/dlna output that its speaker left behind under an old id.

        A Teufel speaker that regenerates its UPnP UDN, or its Chromecast that gets a new
        cast id, returns under a new protocol id. The output under the old id stays attached
        to the room's player, unavailable, and holds the one slot its domain has there, so
        the output under the new id can neither attach to the room nor be merged into it and
        becomes a standalone duplicate. When the speaker is plainly back under a new id - the
        unavailable output still matches the room's current renderer (a renderer that only
        changed its id keeps its IP), and a reachable output of the same domain that belongs
        to that renderer exists on another player - the stale output is removed and that
        player is merged into the room, so the room absorbs the renderer again. An unavailable
        output that does not match the renderer belongs to another speaker of the room that is
        only switched off, so it is left in place.

        :param ids: The protocol id of each room the host lists now, by room name.
        """
        for room, protocol_id in ids.items():
            protocol = self.get_protocol(protocol_id)
            if not isinstance(protocol, RaumfeldPlayer) or protocol.player is None:
                continue
            renderer_udn = self._room_renderer_udn(room)
            if renderer_udn is None:
                continue
            player_id = protocol.player.player_id
            speaker = self._speaker_identity(renderer_udn)
            holders: set[str] = set()
            stale: list[PlayerProtocol] = []
            for output in self._room_outputs(protocol):
                if output.available:
                    continue
                if not identifiers_match(self._output_identity(output), speaker):
                    # belongs to another speaker of the room that is only switched off
                    continue
                fresh = self._superseding_output(output, player_id, speaker)
                if fresh is None:
                    continue
                stale.append(output)
                if fresh.player is not None:
                    holders.add(fresh.player.player_id)
            for output in stale:
                self.logger.info(
                    "%s came back under a new id in room %s; removing the stale output",
                    output.name,
                    room,
                )
                await self.mass.players.remove_protocol(output.protocol_id)
            for holder_id in holders:
                if self.mass.players.get_player(holder_id) is None:
                    # a held output attaches to the room itself once the slot is free
                    continue
                try:
                    await self.mass.players.merge_players(player_id, holder_id)
                except MusicAssistantError as err:
                    self.logger.debug("Could not add %s to room %s: %r", holder_id, room, err)
                    continue
                self.logger.info("Room %s took back its renderer under its new id", room)

    def _superseding_output(
        self, stale: PlayerProtocol, room_player_id: str, speaker: DeviceIdentity
    ) -> PlayerProtocol | None:
        """
        Return a reachable output that is the room's renderer back under a new id, or ``None``.

        That is an available protocol of the same domain as the stale output, on another
        player, whose identifiers match the room's current renderer.

        :param stale: The unavailable output of the room, under the renderer's old id.
        :param room_player_id: Id of the room's player.
        :param speaker: What the host tells about the room's current renderer.
        """
        domain = stale.provider.domain
        for candidate in self.mass.players.iter_protocols():
            if (
                candidate.protocol_id == stale.protocol_id
                or not candidate.available
                or candidate.provider.domain != domain
            ):
                continue
            if candidate.player is not None and candidate.player.player_id == room_player_id:
                continue
            if identifiers_match(self._output_identity(candidate), speaker):
                return candidate
        return None

    async def _load_released_outputs(self) -> dict[str, str]:
        """Return the outputs taken off a room before, read from the cache once."""
        if self._released_outputs is None:
            cached = await self.mass.cache.get(
                RELEASED_OUTPUTS_KEY,
                provider=self.instance_id,
                category=CACHE_CATEGORY_RELEASED_OUTPUTS,
            )
            self._released_outputs = (
                {
                    str(output_id): str(speaker_udn)
                    for output_id, speaker_udn in cached.items()
                    if isinstance(speaker_udn, str)
                }
                if isinstance(cached, dict)
                else {}
            )
        return self._released_outputs

    def _room_outputs(self, protocol: RaumfeldPlayer) -> list[PlayerProtocol]:
        """
        Return the outputs attached to the player of a room that can be taken off it.

        :param protocol: The attached protocol of the room.
        """
        if protocol.player is None:
            return []
        return [
            output
            for output in protocol.player.attached_protocols.values()
            if output.provider_id != self.instance_id
            and output.underlying_protocol_id is None
            and output.role != ProtocolRole.VIRTUAL
        ]

    def _holds_only(self, player_id: str, speaker: DeviceIdentity) -> bool:
        """
        Return whether a player holds outputs of one speaker only, and some are there.

        :param player_id: The id of the player.
        :param speaker: What the host tells about the speaker.
        """
        if (player := self.mass.players.get_player(player_id)) is None:
            return False
        outputs = [
            output
            for output in player.attached_protocols.values()
            if output.underlying_protocol_id is None
        ]
        return bool(outputs) and all(
            output.provider_id != self.instance_id
            and identifiers_match(self._output_identity(output), speaker)
            for output in outputs
        )

    @staticmethod
    def _output_identity(output: PlayerProtocol) -> DeviceIdentity:
        """
        Return what an output reports about its device, to match it to a speaker.

        :param output: The output.
        """
        return DeviceIdentity(
            identifiers=output.identifiers,
            domains=frozenset({output.provider.domain}),
            native=output.role in (ProtocolRole.NATIVE, ProtocolRole.CONTROL),
        )

    @staticmethod
    def _speaker_of(identity: DeviceIdentity, speakers: dict[str, DeviceIdentity]) -> str | None:
        """
        Return the UDN of the speaker an output belongs to, or ``None``.

        :param identity: What the output reports about its device.
        :param speakers: What the host tells about each speaker, by renderer UDN.
        """
        return next(
            (udn for udn, speaker in speakers.items() if identifiers_match(identity, speaker)),
            None,
        )

    def _speaker_identity(self, renderer_udn: str) -> DeviceIdentity:
        """
        Return what the host tells about a speaker, to match the outputs of its device with.

        :param renderer_udn: The UDN of the speaker's renderer.
        """
        identifiers = {(IdentifierType.UUID, renderer_udn.removeprefix("uuid:"))}
        if (location := self.host.location(renderer_udn)) and (ip := urlparse(location).hostname):
            identifiers.add((IdentifierType.IP_ADDRESS, ip))
        return DeviceIdentity(
            identifiers=frozenset(identifiers), domains=frozenset({self.domain}), native=True
        )

    def _stored_uuid(self, protocol_id: str) -> str | None:
        """
        Return the renderer UUID stored for a room, or ``None``.

        :param protocol_id: The protocol id of the room.
        """
        record = self.mass.config.get_protocol_record(protocol_id) or {}
        stored = (record.get("values") or {}).get(CONF_PROTOCOL_IDENTIFIERS)
        if not isinstance(stored, list):
            return None
        for entry in stored:
            if isinstance(entry, list) and len(entry) == 2 and entry[0] == IdentifierType.UUID:
                return str(entry[1])
        return None

    def _forget_room(self, room: str) -> None:
        """Drop the serial, model and control URL read for a room."""
        self._room_serials.pop(room, None)
        self._room_serial_renderers.pop(room, None)
        self._room_models.pop(room, None)
        self._room_transport_paths.pop(room, None)

    def _room_sort_key(self, room: str) -> str:
        """Return a stable sort key for a room: its UDN, or its name if that is unknown."""
        return self._room_udn(room) or room

    def _room_renderer_udn(self, room: str) -> str | None:
        """Return the UDN of the renderer a room is identified by, or ``None``."""
        if (room_udn := self._room_udn(room)) is None:
            return None
        renderers = self._room_renderer_list(room_udn)
        chosen = self._room_renderers.get(room_udn)
        if chosen in renderers:
            return chosen
        return renderers[0] if renderers else None

    def _room_renderer_list(self, room_udn: str) -> list[str]:
        """
        Return a room's renderer UDNs, in the order the host lists them.

        :param room_udn: The room's UDN.
        """
        for room in self.host.get_rooms():
            if self.host.room_udn(room) == room_udn:
                return self.host.renderer_udns(room)
        return []

    def _room_pin(self, room: str) -> str | None:
        """Return the protocol id a room got before, or ``None``."""
        if (room_udn := self._room_udn(room)) is None:
            return None
        return self._room_pins.get(room_udn)

    async def _load_room_pin(self, room: str) -> None:
        """Read the protocol id a room got before from the cache, once per room."""
        if (room_udn := self._room_udn(room)) is None or room_udn in self._room_pins:
            return
        pinned = await self.mass.cache.get(
            room_udn, provider=self.instance_id, category=CACHE_CATEGORY_ROOM_ID
        )
        # anything but one of this provider's protocol ids is not an id the room got
        valid = isinstance(pinned, str) and pinned.startswith(f"{PROTOCOL_ID_PREFIX}_")
        self._room_pins[room_udn] = pinned if valid else None

    async def _pin_room_ids(self) -> None:
        """Remember the protocol id of every room that got a new one."""
        for room, protocol_id in self._room_ids.items():
            if (room_udn := self._room_udn(room)) is None:
                continue
            if self._room_pins.get(room_udn) == protocol_id:
                continue
            self._room_pins[room_udn] = protocol_id
            await self.mass.cache.set(
                room_udn,
                protocol_id,
                expiration=ROOM_ID_CACHE_TTL,
                provider=self.instance_id,
                category=CACHE_CATEGORY_ROOM_ID,
                persistent=True,
            )

    async def _settle_room_renderer(self, room: str) -> None:
        """
        Choose the renderer a room is read and controlled through, kept while it is in the room.

        :param room: The Raumfeld room name.
        """
        if (room_udn := self._room_udn(room)) is None:
            return
        renderers = self._room_renderer_list(room_udn)
        if not renderers:
            return
        previous = self._room_renderers.get(room_udn)
        chosen = previous if previous in renderers else None
        if len(renderers) > 1:
            # the speaker that gave the room its id, also once it is back from being away
            chosen = await self._renderer_of_room_player(room, renderers) or chosen
        chosen = chosen or renderers[0]
        if chosen == previous:
            return
        self._room_renderers[room_udn] = chosen
        if previous is not None:
            # read again from the renderer the room goes through now
            self._forget_room(room)
            self._versions_read.discard(room)

    async def _renderer_of_room_player(self, room: str, renderers: list[str]) -> str | None:
        """
        Return the renderer whose serial gave the room its id, or ``None``.

        :param room: The Raumfeld room name.
        :param renderers: The renderer UDNs of the room, in the host's order.
        """
        pinned = self._room_pin(room)
        for rend_udn in renderers:
            if (serial := await self._renderer_serial(rend_udn)) is None:
                continue
            protocol_id = serial_to_protocol_id(serial)
            if pinned is not None:
                if protocol_id == pinned:
                    return rend_udn
            # a room not seen before: keep the id a former version of this provider stored
            # it under
            elif self.mass.config.get_protocol_record(protocol_id) is not None:
                return rend_udn
        return None

    async def _renderer_serial(self, rend_udn: str) -> str | None:
        """
        Read (and remember) the hardware serial of a renderer.

        :param rend_udn: The renderer's UDN.
        """
        if (description := self._renderer_descriptions.get(rend_udn)) is None:
            if (location := self._renderer_location(rend_udn)) is None:
                return None
            if (description := await self._read_description(location)) is None:
                return None
            self._renderer_descriptions[rend_udn] = description
        return parse_serial_number(description)

    def _renderer_location(self, rend_udn: str) -> str | None:
        """
        Return the device description URL of a renderer, or ``None``.

        :param rend_udn: The renderer's UDN.
        """
        return self.host.location(rend_udn)

    async def _read_description(self, location: str) -> str | None:
        """
        Read a renderer's device description, or ``None`` if that failed.

        :param location: The device description URL.
        """
        timeout = aiohttp.ClientTimeout(total=DEVICE_INFO_TIMEOUT)
        try:
            async with self.mass.http_session.get(location, timeout=timeout) as resp:
                return await resp.text()
        except HOST_ERRORS as err:
            self.logger.debug("Failed to read device description at %s: %r", location, err)
            return None

    async def _ensure_room_serial(self, room: str) -> str | None:
        """Read (and remember) the hardware serial of a room's renderer."""
        renderer_udn = self._room_renderer_udn(room)
        if (cached := self._room_serials.get(room)) is not None:
            if renderer_udn is None or self._room_serial_renderers.get(room) == renderer_udn:
                return cached
            # another speaker took the room's place: what was read belongs to the one it had
            self._forget_room(room)
        location = self.room_renderer_location(room)
        if location is None:
            return None
        if (description := await self._read_description(location)) is None:
            return None
        if (serial := parse_serial_number(description)) is None:
            self.logger.debug("Renderer of room %s reports no serial number", room)
            return None
        self._room_serials[room] = serial
        if renderer_udn is not None:
            self._room_serial_renderers[room] = renderer_udn
        if (model := parse_model_name(description)) is not None:
            self._room_models[room] = model
        if (control_url := parse_control_url(description, "AVTransport")) is not None:
            self._room_transport_paths[room] = control_url
        return serial

    async def _read_software_versions(self, rooms: list[str]) -> None:
        """Read the software version of each room's speaker, all at once."""
        if not rooms:
            return
        self._versions_read.update(rooms)
        versions = await asyncio.gather(*(self._read_software_version(room) for room in rooms))
        for room, version in zip(rooms, versions, strict=True):
            if version is not None:
                self._room_versions[room] = version

    async def _read_software_version(self, room: str) -> str | None:
        """Return the software version of a room's speaker, or ``None`` if it cannot be read."""
        _, address = self.resolve_room_renderer(room)
        if address is None or (location := self.host.raumfeld_device_location(address)) is None:
            return None
        try:
            async with asyncio.timeout(DEVICE_INFO_TIMEOUT):
                return await get_software_version(self.mass.http_session, location)
        except (*HOST_ERRORS, UpnpError) as err:
            self.logger.debug("Failed to read the software version of %s: %r", room, err)
            return None

    def _ensure_icy_default(self, protocol_id: str) -> None:
        """
        Store the ICY-metadata default for a player that has none stored yet.

        :param protocol_id: The protocol of the room whose stored config to check.
        """
        # Flow mode and the chunked profile come from the player and its config entries.
        # The ICY preference, however, is read straight from stored config with the base
        # entry's own default ("disabled"), so the "basic" default this provider's entry
        # declares would only take effect once the user saves the player's settings. Store
        # it once - only while nothing is stored, so a value the user picks later stays.
        if self.mass.config.get_protocol_value(protocol_id, CONF_ENABLE_ICY_METADATA) is None:
            self.mass.config.set_protocol_value(protocol_id, CONF_ENABLE_ICY_METADATA, "basic")

    def _zone_rooms_leader_first(self, zone_rooms: list[str]) -> list[str]:
        """Return the zone's rooms ordered with the coordinator (leader) first."""
        if (zone_udn := self.host.zone_udn(zone_rooms)) is None:
            return list(zone_rooms)
        ordered = [room for room in self.host.zone_rooms(zone_udn) if room in zone_rooms]
        # keep any room the coordinator list didn't cover
        ordered += [room for room in zone_rooms if room not in ordered]
        return ordered
