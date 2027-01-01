"""SnapCastProvider."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import shutil
import socket
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, cast

from bidict import bidict
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType, MediaType, PlaybackState
from music_assistant_models.errors import SetupFailedError
from music_assistant_models.helpers import create_safe_string
from snapcast.control.server import CONTROL_PORT, Snapserver
from zeroconf import NonUniqueNameException
from zeroconf.asyncio import AsyncServiceInfo

from music_assistant.constants import CONF_LOG_LEVEL, VERBOSE_LOG_LEVEL
from music_assistant.helpers.json import SerializableType
from music_assistant.helpers.process import AsyncProcess, check_output
from music_assistant.helpers.util import get_ip_pton
from music_assistant.models.player_provider import PlayerProvider
from music_assistant.providers.snapcast.constants import (
    CONF_CATEGORY_BUILT_IN,
    CONF_EXTERNAL_SERVER_BUFFER_SIZE,
    CONF_HELP_LINK,
    CONF_SERVER_BUFFER_SIZE,
    CONF_SERVER_CHUNK_MS,
    CONF_SERVER_CONTROL_PORT,
    CONF_SERVER_HOST,
    CONF_SERVER_INITIAL_VOLUME,
    CONF_SERVER_SEND_AUDIO_TO_MUTED,
    CONF_SERVER_TRANSPORT_CODEC,
    CONF_STREAM_BIT_DEPTH,
    CONF_STREAM_IDLE_THRESHOLD,
    CONF_STREAM_SAMPLE_RATE,
    CONF_USE_EXTERNAL_SERVER,
    CONTROL_SCRIPT,
    DEFAULT_SNAPCAST_FORMAT,
    DEFAULT_SNAPSERVER_CONFIG_FILE,
    DEFAULT_SNAPSERVER_IP,
    DEFAULT_SNAPSERVER_PLUGIN_DIR,
    DEFAULT_SNAPSERVER_PORT,
    DEFAULT_SNAPSTREAM_IDLE_THRESHOLD,
    MASS_ANNOUNCEMENT_POSTFIX,
    MASS_GROUP_POSTFIX,
    MASS_STREAM_PREFIX,
    SHIPPED_SNAPSERVER_CONFIG_FILE,
    SNAPCAST_BIT_DEPTHS,
    SNAPCAST_SAMPLE_RATES,
    SNAPCLIENT_LIVENESS_POLL_INTERVAL,
    SNAPWEB_DIR,
    snapcast_stream_format,
)
from music_assistant.providers.snapcast.ma_stream import SnapcastMAStream
from music_assistant.providers.snapcast.player import SnapCastPlayer

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.player import PlayerMedia

    from .snap_cntrl_proto import SnapclientProto, SnapgroupProto, SnapserverProto


async def _create_cntrl_server(
    loop: asyncio.AbstractEventLoop,
    host: str,
    port: int = CONTROL_PORT,
    reconnect: bool = False,
) -> SnapserverProto:
    """Server factory."""
    server = Snapserver(loop, host, port, reconnect)
    await server.start()
    return cast("SnapserverProto", server)


class SnapCastProvider(PlayerProvider):
    """SnapCastProvider."""

    reload_on_streams_network_change = True
    _snapserver: SnapserverProto
    _snapserver_runner: asyncio.Task[None] | None
    _snapserver_started: asyncio.Event | None
    _snapcast_server_host: str
    _snapcast_server_control_port: int
    _ids_map: bidict[str, str]  # ma_id / snapclient_id
    _use_builtin_server: bool
    _stop_called: bool
    _controlscript_available: bool
    _snapcast_ma_streams: dict[str, SnapcastMAStream]
    _snapcast_ma_streams_lock: asyncio.Lock
    _last_status_refresh: float
    _snapcast_stream_format: AudioFormat
    _zc_services: dict[str, AsyncServiceInfo]

    @property
    def stream_audio_format(self) -> AudioFormat:
        """Return the configured PCM format for Music Assistant Snapcast TCP sources."""
        return getattr(self, "_snapcast_stream_format", DEFAULT_SNAPCAST_FORMAT)

    @property
    def transport_codec(self) -> str | None:
        """
        Return the codec the built-in Snapserver sends to its clients.

        None when an external Snapserver is used: its codec is not set by Music Assistant.
        """
        if not self._use_builtin_server:
            return None
        return str(self._snapcast_server_transport_codec)

    @property
    def queue_control_available(self) -> bool:
        """
        Return whether queue-based control scripts are available.

        Indicates if the Snapcast control script has been successfully initialized
        and can be used to control playback via a queue-specific control channel.
        """
        return (
            self._use_builtin_server
            and self._controlscript_available
            and self._snapserver_started is not None
            and self._snapserver_started.is_set()
        )

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to setup this provider."""
        returncode, output = await check_output("snapserver", "-v")
        snapserver_version = -1
        if returncode == 0:
            # Parse version from output, handling potential noise from library warnings
            # Expected format: "0.27.0" or similar version string
            output_str = output.decode()
            if version_match := re.search(r"(\d+)\.(\d+)\.(\d+)", output_str):
                snapserver_version = int(version_match.group(2))
        local_snapserver_present = snapserver_version >= 27 and snapserver_version != 30
        if returncode == 0 and not local_snapserver_present:
            raise SetupFailedError(
                f"Invalid snapserver version. Expected >= 27 and != 30, got {snapserver_version}"
            )

        return (
            ConfigEntry(
                key=CONF_SERVER_BUFFER_SIZE,
                type=ConfigEntryType.INTEGER,
                range=(200, 6000),
                default_value=1000,
                required=False,
                category=CONF_CATEGORY_BUILT_IN,
                hidden=not local_snapserver_present,
                depends_on=CONF_USE_EXTERNAL_SERVER,
                depends_on_value_not=True,
                help_link=CONF_HELP_LINK,
            ),
            ConfigEntry(
                key=CONF_SERVER_CHUNK_MS,
                type=ConfigEntryType.INTEGER,
                range=(10, 100),
                default_value=26,
                required=False,
                category=CONF_CATEGORY_BUILT_IN,
                hidden=not local_snapserver_present,
                depends_on=CONF_USE_EXTERNAL_SERVER,
                depends_on_value_not=True,
                help_link=CONF_HELP_LINK,
            ),
            ConfigEntry(
                key=CONF_SERVER_INITIAL_VOLUME,
                type=ConfigEntryType.INTEGER,
                range=(0, 100),
                default_value=25,
                required=False,
                category=CONF_CATEGORY_BUILT_IN,
                hidden=not local_snapserver_present,
                depends_on=CONF_USE_EXTERNAL_SERVER,
                depends_on_value_not=True,
                help_link=CONF_HELP_LINK,
            ),
            ConfigEntry(
                key=CONF_SERVER_SEND_AUDIO_TO_MUTED,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
                required=False,
                category=CONF_CATEGORY_BUILT_IN,
                hidden=not local_snapserver_present,
                depends_on=CONF_USE_EXTERNAL_SERVER,
                depends_on_value_not=True,
                help_link=CONF_HELP_LINK,
            ),
            ConfigEntry(
                key=CONF_SERVER_TRANSPORT_CODEC,
                type=ConfigEntryType.STRING,
                options=[
                    ConfigValueOption("flac"),
                    ConfigValueOption("ogg"),
                    ConfigValueOption("opus"),
                    ConfigValueOption("pcm"),
                ],
                default_value="flac",
                required=False,
                category=CONF_CATEGORY_BUILT_IN,
                hidden=not local_snapserver_present,
                depends_on=CONF_USE_EXTERNAL_SERVER,
                depends_on_value_not=True,
                help_link=CONF_HELP_LINK,
            ),
            ConfigEntry(
                key=CONF_USE_EXTERNAL_SERVER,
                type=ConfigEntryType.BOOLEAN,
                default_value=not local_snapserver_present,
                required=False,
                advanced=local_snapserver_present,
            ),
            ConfigEntry(
                key=CONF_SERVER_HOST,
                type=ConfigEntryType.STRING,
                default_value=DEFAULT_SNAPSERVER_IP,
                required=False,
                depends_on=CONF_USE_EXTERNAL_SERVER,
                advanced=local_snapserver_present,
            ),
            ConfigEntry(
                key=CONF_SERVER_CONTROL_PORT,
                type=ConfigEntryType.INTEGER,
                default_value=DEFAULT_SNAPSERVER_PORT,
                required=False,
                depends_on=CONF_USE_EXTERNAL_SERVER,
                advanced=local_snapserver_present,
            ),
            ConfigEntry(
                key=CONF_EXTERNAL_SERVER_BUFFER_SIZE,
                type=ConfigEntryType.INTEGER,
                range=(20, 6000),
                default_value=1000,
                required=False,
                depends_on=CONF_USE_EXTERNAL_SERVER,
                advanced=True,
                help_link=CONF_HELP_LINK,
            ),
            ConfigEntry(
                key=CONF_STREAM_IDLE_THRESHOLD,
                type=ConfigEntryType.INTEGER,
                default_value=DEFAULT_SNAPSTREAM_IDLE_THRESHOLD,
                required=True,
                advanced=local_snapserver_present,
            ),
            ConfigEntry(
                key=CONF_STREAM_SAMPLE_RATE,
                type=ConfigEntryType.INTEGER,
                options=[ConfigValueOption(rate) for rate in SNAPCAST_SAMPLE_RATES],
                default_value=DEFAULT_SNAPCAST_FORMAT.sample_rate,
                required=False,
                depends_on=CONF_USE_EXTERNAL_SERVER,
                advanced=local_snapserver_present,
            ),
            ConfigEntry(
                key=CONF_STREAM_BIT_DEPTH,
                type=ConfigEntryType.INTEGER,
                options=[ConfigValueOption(depth) for depth in SNAPCAST_BIT_DEPTHS],
                default_value=DEFAULT_SNAPCAST_FORMAT.bit_depth,
                required=False,
                depends_on=CONF_USE_EXTERNAL_SERVER,
                advanced=local_snapserver_present,
            ),
        )

    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        self._set_snapcast_log_level()
        self._use_builtin_server = not self.config.get_value(CONF_USE_EXTERNAL_SERVER)
        self._stop_called = False
        self._controlscript_available = False
        self._zc_services = {}
        if self._use_builtin_server:
            if Path(DEFAULT_SNAPSERVER_CONFIG_FILE).exists():
                self._snapcast_server_config_file = DEFAULT_SNAPSERVER_CONFIG_FILE
            else:
                # Fallback for dev environments without a Snapserver config file.
                # If the file is missing, Snapserver silently ignores all command-line arguments.
                self._snapcast_server_config_file = str(SHIPPED_SNAPSERVER_CONFIG_FILE)

            self._snapcast_server_host = "127.0.0.1"
            self._snapcast_server_control_port = DEFAULT_SNAPSERVER_PORT
            self._snapcast_server_buffer_size = cast(
                "int", self.config.get_value(CONF_SERVER_BUFFER_SIZE)
            )
            self._snapcast_server_chunk_ms = self.config.get_value(CONF_SERVER_CHUNK_MS)
            self._snapcast_server_initial_volume = self.config.get_value(CONF_SERVER_INITIAL_VOLUME)
            self._snapcast_server_send_to_muted = self.config.get_value(
                CONF_SERVER_SEND_AUDIO_TO_MUTED
            )
            self._snapcast_server_transport_codec = self.config.get_value(
                CONF_SERVER_TRANSPORT_CODEC
            )
        else:
            self._snapcast_server_host = str(self.config.get_value(CONF_SERVER_HOST))
            self._snapcast_server_control_port = int(
                str(self.config.get_value(CONF_SERVER_CONTROL_PORT))
            )
            self._snapcast_server_buffer_size = cast(
                "int", self.config.get_value(CONF_EXTERNAL_SERVER_BUFFER_SIZE)
            )
        self._snapcast_stream_idle_threshold = self.config.get_value(CONF_STREAM_IDLE_THRESHOLD)
        # Higher rates / 24-bit are only supported with an external Snapserver for now.
        # The built-in server always stays at the default 48 kHz / 16-bit format.
        if self._use_builtin_server:
            self._snapcast_stream_format = DEFAULT_SNAPCAST_FORMAT
        else:
            self._snapcast_stream_format = snapcast_stream_format(
                cast("int", self.config.get_value(CONF_STREAM_SAMPLE_RATE)),
                cast("int", self.config.get_value(CONF_STREAM_BIT_DEPTH)),
            )
        self._ids_map = bidict({})
        self._last_status_refresh = 0.0

        self._snapcast_ma_streams = {}
        self._snapcast_ma_streams_lock = asyncio.Lock()

        if self._use_builtin_server:
            await self._start_builtin_server()
        else:
            self._snapserver_runner = None
            self._snapserver_started = None
        try:
            self._snapserver = await _create_cntrl_server(
                self.mass.loop,
                self._snapcast_server_host,
                port=self._snapcast_server_control_port,
                reconnect=True,
            )
            self._snapserver.set_on_update_callback(self._handle_update)
            self.logger.info(
                "Started connection to Snapserver %s",
                f"{self._snapcast_server_host}:{self._snapcast_server_control_port}",
            )
            # register callback for when the connection gets lost to the snapserver
            self._snapserver.set_on_disconnect_callback(self._handle_disconnect)

        except OSError as err:
            msg = "Unable to start the Snapserver connection ?"
            raise SetupFailedError(msg) from err

    async def update_config(self, config: ProviderConfig, changed_keys: set[str]) -> None:
        """Handle logic when the config is updated."""
        await super().update_config(config, changed_keys)
        # a log level(-only) change does not reload the provider,
        # so realign snapcast's logger here
        if f"values/{CONF_LOG_LEVEL}" in changed_keys:
            self._set_snapcast_log_level()

    async def discover_players(self) -> None:
        """Attach the clients of the snapserver that have no attached protocol."""
        for snap_client in self._snapserver.clients:
            if not snap_client.identifier:
                continue
            protocol_id = self._generate_and_register_id(snap_client.identifier)
            if self.get_protocol(protocol_id) is None and (
                player := self._handle_player_init(snap_client)
            ):
                snap_client.set_callback(player._handle_player_update)
        self._update_group_callbacks()

    async def unload(self, is_removed: bool = False) -> None:
        """Handle close/cleanup of the provider."""
        self._stop_called = True

        for snap_client in self._snapserver.clients:
            if not (player_id := self._get_ma_id(snap_client.identifier)):
                continue
            if not (player := self.get_protocol(player_id)):
                continue
            if player.playback_state != PlaybackState.PLAYING:
                continue
            await player.stop()

        for stream_name in list(self._snapcast_ma_streams):
            await self.delete_ma_stream(stream_name)

        self._snapserver.stop()
        await self._stop_builtin_server()

        # unregister the snapcast mdns services
        for info in self._zc_services.values():
            await self.mass.discovery.aiozc.async_unregister_service(info)
        self._zc_services.clear()

    async def get_diagnostics(self) -> dict[str, SerializableType]:
        """Return diagnostics info for this provider to include in diagnostics reports."""
        return {
            "builtin_server": self._use_builtin_server,
            "builtin_server_started": (
                self._snapserver_started.is_set() if self._snapserver_started else None
            ),
            "clients_total": len(self._snapserver.clients),
            "clients_connected": sum(client.connected for client in self._snapserver.clients),
            "groups": len(self._snapserver.groups),
            "streams": len(self._snapserver.streams),
            "ma_streams": len(self._snapcast_ma_streams),
        }

    async def refresh_server_status(self) -> None:
        """
        Refresh the full snapserver state, throttled to once per poll cycle.

        Snapcast players all poll within the same controller pass; this collapses
        that burst into a single Server.GetStatus so each client's lastSeen is
        refreshed once per interval. Transient errors are ignored and retried.
        """
        now = self.mass.loop.time()
        if now - self._last_status_refresh < SNAPCLIENT_LIVENESS_POLL_INTERVAL / 2:
            return
        self._last_status_refresh = now
        try:
            status, _ = await self._snapserver.status()
            if isinstance(status, dict) and "server" in status:
                self._snapserver.synchronize(status)
        except Exception:
            self.logger.debug("Snapserver status refresh failed", exc_info=True)

    def poke_group_members(self, snap_group: SnapgroupProto) -> None:
        """Process Snapcast group callback."""
        for snap_client_id in snap_group.clients:
            if ma_player := self.get_snap_player(client_id=snap_client_id):
                ma_player.poke_player_update()

    async def remove_client(self, player_id: str) -> None:
        """
        Remove the client of a player from the snapserver.

        :param player_id: ID of the protocol of the client.
        """
        success, error_msg = await self._snapserver.delete_client(
            self._get_snapclient_id(player_id)
        )
        if success:
            self.logger.debug("Snapclient removed %s", player_id)
        else:
            self.logger.warning("Unable to remove snapclient %s: %s", player_id, error_msg)

    async def ensure_player_owned_group(
        self, ma_player_id: str, set_stream_id: str | None = None
    ) -> SnapgroupProto | None:
        """
        Ensure a Snapcast group is owned by the given player.

        This method guarantees that the returned Snapcast group is *owned* by the
        specified Music Assistant player, meaning the group name equals the
        player's ID and the player is the group leader.

        Behavior:
        - If the player is already the leader of its current group, that group is
        returned unchanged.
        - If the player is a member of another group (but not the leader), the
        player is removed from that group, which causes Snapcast to create a new
        single-client group for the player.
        - The resulting group is renamed to the player's ID.

        If `set_stream_id` is provided and a new group is created, the group's
        stream is updated accordingly.

        Args:
            ma_player_id: Music Assistant player ID.
            set_stream_id: Optional Snapcast stream ID to assign to the player's group.

        Returns:
            The Snapcast group owned by the player, or ``None`` if the player is not
            currently part of any group.
        """
        player_client = self.get_snap_client(player_id=ma_player_id)
        if player_client is None:
            return None

        curr_group = player_client.group

        if curr_group is None:
            return None

        if curr_group.name == ma_player_id:
            return curr_group

        group_members = list(curr_group.clients)
        if len(group_members) > 1 and curr_group.name:
            # player is member of other player group, remove it, which results in a new group
            group_members.remove(player_client.identifier)
            res = await self._snapserver.group_clients(curr_group.identifier, group_members)
            if not (isinstance(res, dict) and "server" in res):
                raise RuntimeError("Couldn't remove client from group")
            self._snapserver.synchronize(res)
            curr_group = player_client.group
            if curr_group is None:
                return None
            if set_stream_id:
                await curr_group.set_stream(set_stream_id)

        await curr_group.set_name(ma_player_id)
        return curr_group

    async def isolate_player_to_dedicated_group(
        self,
        target_player_id: str,
        target_stream_id: str | None = None,
        others_stream_id: str | None = "default",
    ) -> None:
        """
        Isolate a player into a dedicated Snapcast group.

        Ensures that the target player ends up in a group where it is the sole
        member and group leader.

        Behavior:
        - The target player is first ensured to own its group.
        - All other members of that group are removed.
        - Each removed player is placed into its own dedicated group.
        - Removed players' groups are optionally assigned `others_stream_id`.
        - The target group is optionally assigned `target_stream_id`.

        Callbacks for affected clients and groups are temporarily disabled during
        the operation to avoid intermediate state updates.

        Args:
            target_player_id: Music Assistant player ID to isolate.
            target_stream_id: Optional stream ID to assign to the target player's group.
            others_stream_id: Stream ID assigned to newly created groups for removed players.
        """
        this_client_id = self._get_snapclient_id(target_player_id)
        target_group = await self.ensure_player_owned_group(
            target_player_id, set_stream_id=target_stream_id
        )

        if target_group is None:
            return

        target_group.set_callback(None)
        group_members = list(target_group.clients)
        group_members.remove(this_client_id)
        for client_id in group_members:
            client = self._snapserver.client(client_id)
            client.set_callback(None)
        if group_members:
            res = await self._snapserver.group_clients(target_group.identifier, [this_client_id])
            if not (isinstance(res, dict) and "server" in res):
                raise RuntimeError("Couldn't remove client from group")
            self._snapserver.synchronize(res)
            for client_id in group_members:
                if (ma_player_id := self._get_ma_id(client_id)) is None:
                    continue
                if ma_player := cast("SnapCastPlayer", self.get_protocol(ma_player_id)):
                    client = self._snapserver.client(client_id)
                    if client is not None:
                        if client.group is not None:
                            await client.group.set_name(ma_player_id)
                            if others_stream_id:
                                await client.group.set_stream(others_stream_id)
                        client.set_callback(ma_player._handle_player_update)

        if target_stream_id is not None:
            await target_group.set_stream(target_stream_id)

    async def get_snapcast_media_stream(
        self,
        media: PlayerMedia,
        filter_settings_owner: str | None = None,
        existing_only: bool = False,
    ) -> SnapcastMAStream | None:
        """
        Get or create a Snapcast Music Assistant stream for the given media.

        Determines a deterministic Snapcast stream name based on the media type
        and source, and either returns an existing stream or creates a new one.

        Behavior:
        - Announcement and generic media streams use a hashed name.
        - Plugin and queue-backed sources reuse a stable stream name.
        - Queue-backed streams may persist across playback sessions; a reused one plays
          with the DSP settings of `filter_settings_owner`.
        - If `existing_only` is True, no new stream will be created.

        Newly created streams are registered with the Snapcast server and fully
        set up before being returned.

        Args:
            media: Media item to stream.
            filter_settings_owner: Optional player/entity ID used to resolve DSP filters.
            existing_only: If True, only return an existing stream.

        Returns:
            A ``SnapcastMAStream`` instance, or ``None`` if no stream exists and
            `existing_only` is True.
        """
        stream_name: str = ""
        name_suffix: str = ""
        queue_id: str | None = None
        source_id: str | None = None
        destroy_on_stop = True

        if media.media_type == MediaType.ANNOUNCEMENT:
            stream_name += hashlib.md5(media.uri.encode()).hexdigest()[:6]
            name_suffix = MASS_ANNOUNCEMENT_POSTFIX
        elif media.media_type == MediaType.AUDIO_SOURCE and media.source_id:
            # a live source: scope the stream to the player that owns it (media.source_id).
            # A queue_item_id, which a selected source does not carry, would add a
            # short hash so a quick re-select cannot collide with a half-torn-down
            # stream of the same name (destroy_on_stop is async; the create lookup
            # can run before the delete completes).
            uniq = (
                hashlib.md5(media.queue_item_id.encode()).hexdigest()[:6]
                if media.queue_item_id
                else ""
            )
            stream_name += f"{media.source_id}_{uniq}" if uniq else media.source_id
            source_id = media.source_id
        elif media.source_id and await self._is_shared_group_stream(media):
            stream_name += media.source_id
            # apart from the stream of the queue itself, which a player of its own plays
            name_suffix = MASS_GROUP_POSTFIX
        elif media.source_id and media.queue_item_id:
            stream_name += media.source_id
            queue_id = media.source_id
            source_id = media.source_id
            destroy_on_stop = False
        else:
            stream_name += hashlib.md5(media.uri.encode()).hexdigest()[:6]

        stream_name = create_safe_string(stream_name, lowercase=False)
        stream_name = f"{MASS_STREAM_PREFIX}{stream_name}{name_suffix}"
        async with self._snapcast_ma_streams_lock:
            if not (stream := self._snapcast_ma_streams.get(stream_name)):
                if existing_only:
                    return None

                stream = SnapcastMAStream(
                    provider=self,
                    media=media,
                    stream_name=stream_name,
                    filter_settings_owner=filter_settings_owner,
                    source_id=source_id,
                    use_cntrl_script=bool(queue_id) and self.queue_control_available,
                    destroy_on_stop=destroy_on_stop,
                )
                self._snapcast_ma_streams[stream_name] = stream
            else:
                stream.update_media(media)
                # a stream shared by players at once (group, announcement) keeps its first settings
                if queue_id and filter_settings_owner != stream.filter_settings_owner:
                    # a group left on the stream by another player would play along
                    for group in self._snapserver.groups:
                        if group.stream == stream.stream_id and group.name != filter_settings_owner:
                            await group.set_stream("default")
                    stream.update_filter_settings(from_player=filter_settings_owner)
        await stream.setup()
        return stream

    def get_snap_ma_stream(self, stream_name: str) -> SnapcastMAStream | None:
        """
        Return an existing Music Assistant Snapcast stream by name.

        Args:
            stream_name: Snapcast stream name.

        Returns:
            The corresponding ``SnapcastMAStream`` instance, or ``None`` if not found.
        """
        return self._snapcast_ma_streams.get(stream_name)

    async def delete_ma_stream(self, stream_name: str) -> None:
        """
        Remove and destroy a Music Assistant Snapcast stream.

        The stream is removed from internal tracking and its resources are
        destroyed asynchronously. Errors during destruction are logged but
        otherwise ignored.

        Args:
            stream_name: Snapcast stream name to delete.
        """
        async with self._snapcast_ma_streams_lock:
            stream = self._snapcast_ma_streams.pop(stream_name, None)

        if not stream:
            return

        try:
            await stream.destroy()
        except Exception:
            self.logger.exception("Failed to destroy stream session %s", stream_name)

    def update_stream_usage(self) -> None:
        """
        Update usage state for all tracked Snapcast streams.

        Marks streams as "in use" if they are currently assigned to any Snapcast
        group, and schedules unused streams for delayed shutdown.

        This method should be called whenever group or stream assignments change
        on the Snapcast server.
        """
        unused_streams = set(self._snapcast_ma_streams.keys())
        for grp in self._snapserver.groups:
            stream_id = grp.stream
            if stream_id in self._snapcast_ma_streams:
                ma_stream = self._snapcast_ma_streams[stream_id]
                ma_stream.set_in_use(True)
                unused_streams.discard(stream_id)

            if not unused_streams:
                break

        for stream_id in unused_streams:
            self._snapcast_ma_streams[stream_id].set_in_use(False)

    def get_snap_client(
        self, *, client_id: str | None = None, player_id: str | None = None
    ) -> SnapclientProto | None:
        """Return the snapclient for either given client_id or player_id."""
        if player_id is not None:
            if client_id is not None and client_id != self._get_snapclient_id(client_id):
                raise ValueError("provided client_id and player_id do not match")
            client_id = self._get_snapclient_id(player_id)

        if client_id:
            with suppress(KeyError):
                return self._snapserver.client(client_id)

        return None

    def get_snap_player(
        self, *, client_id: str | None = None, player_id: str | None = None
    ) -> SnapCastPlayer | None:
        """Return the MA SnapCastPlayer for either given client_id or player_id."""
        if client_id is not None:
            if (mapped_id := self._get_ma_id(client_id)) is None:
                return None
            if player_id is not None and player_id != mapped_id:
                raise ValueError("provided client_id and player_id do not match")
            player_id = mapped_id

        if player_id is None:
            return None

        if ma_player := self.get_protocol(player_id):
            assert isinstance(ma_player, SnapCastPlayer)  # for type checking
            return ma_player

        return None

    async def _start_builtin_server(self) -> None:
        """Start the built-in Snapserver."""
        if self._use_builtin_server:
            self._snapserver_started = asyncio.Event()
            self._snapserver_runner = self.mass.create_task(self._builtin_server_runner())
            try:
                # during startup the executor and event loop can be contended
                # by other providers loading, which delays the start signal
                # by several seconds
                await asyncio.wait_for(self._snapserver_started.wait(), 30)
            except TimeoutError as err:
                # cancel the runner so the spawned snapserver process
                # does not linger and occupy the ports on the next attempt
                await self._stop_builtin_server()
                msg = "Builtin Snapserver did not start within 30 seconds"
                raise SetupFailedError(msg) from err

    async def _stop_builtin_server(self) -> None:
        """Stop the built-in Snapserver."""
        self.logger.info("Stopping, built-in Snapserver")
        if self._snapserver_runner and not self._snapserver_runner.done():
            self._snapserver_runner.cancel()

    def _setup_controlscript(self) -> str | None:
        """
        Copy control script to plugin directory (blocking I/O).

        :return: plugin dir if successful, None otherwise.
        """
        logger = self.logger.getChild("snapserver")
        if not CONTROL_SCRIPT.exists():
            logger.warning("Control script does not exist: %s", CONTROL_SCRIPT)
            return None

        candidates = (
            Path(DEFAULT_SNAPSERVER_PLUGIN_DIR),
            # fallback directory for dev environments
            Path(self.mass.storage_path) / "snapcast" / "plugins",
        )
        for plugin_dir in candidates:
            control_dest = plugin_dir / "control.py"
            try:
                plugin_dir.mkdir(parents=True, exist_ok=True)
                # Clean up existing file
                control_dest.unlink(missing_ok=True)

                # Copy the control script to the plugin directory
                shutil.copy2(CONTROL_SCRIPT, control_dest)
                # Ensure it's executable
                control_dest.chmod(0o755)
                logger.debug("Copied controlscript to: %s", control_dest)
                return str(plugin_dir)
            except (OSError, PermissionError) as err:
                logger.debug("Could not copy controlscript to %s : %s", plugin_dir, err)
        logger.warning("Could not copy controlscript (metadata/control disabled)")
        return None

    async def _builtin_server_runner(self) -> None:
        """Start running the builtin snapserver."""
        assert self._snapserver_started is not None  # for type checking
        if self._snapserver_started.is_set():
            raise RuntimeError("Snapserver is already started!")
        logger = self.logger.getChild("snapserver")
        logger.info("Starting builtin Snapserver...")
        addresses = [await get_ip_pton(self.mass.streams.publish_ip)]
        # a DNS-SD instance name is a single DNS label, so bound the name to 63 utf-8 bytes
        instance_name = self.mass.webserver.server_name.encode()[:63].decode("utf-8", "ignore")
        # register the snapcast mdns services
        for name, port in (
            ("-http", 1780),
            ("-jsonrpc", 1705),
            ("-stream", 1704),
            ("-tcp", 1705),
            ("", 1704),
        ):
            zeroconf_type = f"_snapcast{name}._tcp.local."
            try:
                info = AsyncServiceInfo(
                    zeroconf_type,
                    name=f"{instance_name}.{zeroconf_type}",
                    properties={"is_mass": "true"},
                    addresses=addresses,
                    port=port,
                    server=f"{socket.gethostname()}.local",
                )
                if name in self._zc_services:
                    await self.mass.discovery.aiozc.async_update_service(info)
                else:
                    await self.mass.discovery.aiozc.async_register_service(info, strict=False)
                self._zc_services[name] = info
            except NonUniqueNameException:
                self.logger.debug(
                    "Could not register mdns record for %s as its already in use",
                    zeroconf_type,
                )
            except Exception:
                self.logger.exception("Could not register mdns record for %s", zeroconf_type)

        args = [
            "snapserver",
            # config settings taken from
            # https://raw.githubusercontent.com/badaix/snapcast/86cd4b2b63e750a72e0dfe6a46d47caf01426c8d/server/etc/snapserver.conf
            f"--config={self._snapcast_server_config_file}",
            f"--server.datadir={self.mass.storage_path}",
            "--http.enabled=true",
            "--http.port=1780",
            f"--http.doc_root={SNAPWEB_DIR}",
            "--tcp-control.enabled=true",
            f"--tcp-control.port={self._snapcast_server_control_port}",
            (
                f"--stream.sampleformat={self.stream_audio_format.sample_rate}"
                f":{self.stream_audio_format.bit_depth}"
                f":{self.stream_audio_format.channels}"
            ),
            f"--stream.buffer={self._snapcast_server_buffer_size}",
            f"--stream.chunk_ms={self._snapcast_server_chunk_ms}",
            f"--stream.codec={self._snapcast_server_transport_codec}",
            f"--stream.send_to_muted={str(self._snapcast_server_send_to_muted).lower()}",
            f"--streaming_client.initial_volume={self._snapcast_server_initial_volume}",
        ]
        loop = asyncio.get_running_loop()
        plugin_dir = await loop.run_in_executor(None, self._setup_controlscript)
        if plugin_dir is not None:
            args.append(f"--stream.plugin_dir={plugin_dir}")
            self._controlscript_available = True

        started_handle: asyncio.Handle | None = None
        async with AsyncProcess(args, stdout=True, name="snapserver") as snapserver_proc:
            try:
                # keep reading from stdout until exit
                async for raw_data in snapserver_proc.iter_any():
                    text = raw_data.decode().strip()
                    for line in text.split("\n"):
                        logger.debug(line)
                        if "(Snapserver) Version 0." in line:
                            # delay init a small bit to prevent race conditions
                            # where we try to connect too soon
                            if started_handle is None:
                                started_handle = self.mass.loop.call_later(
                                    2, self._snapserver_started.set
                                )

            except asyncio.CancelledError:
                # Currently, MA doesn't guarantee a defined shutdown order;
                # Make sure to close socket servers before
                # shutting down the snapcast server.
                #
                # Snapserver versions older than 0.35 don't always cleanup the control
                # script processes properly. We do it explicitly when closing a socket server.
                for stream_name in list(self._snapcast_ma_streams):
                    await self.delete_ma_stream(stream_name)
                self._snapcast_ma_streams.clear()
                raise

            finally:
                if started_handle is not None:
                    started_handle.cancel()
                if self._snapserver_started is not None:
                    self._snapserver_started.clear()
                self._controlscript_available = False

    def _get_ma_id(self, snap_client_id: str) -> str | None:
        """Return the MA protocol id for the given snapclient id, or None if not known."""
        return self._ids_map.inverse.get(snap_client_id)

    def _get_snapclient_id(self, player_id: str) -> str:
        search_dict = self._ids_map
        snap_id = search_dict.get(player_id)
        assert snap_id is not None  # for type checking
        return snap_id

    def _generate_and_register_id(self, snap_client_id: str) -> str:
        search_dict = self._ids_map.inverse
        if snap_client_id not in search_dict:
            new_id = "ma_" + str(re.sub(r"\W+", "", snap_client_id))
            self._ids_map[new_id] = snap_client_id
            return new_id
        return search_dict[snap_client_id]

    def _handle_player_init(self, snap_client: SnapclientProto) -> SnapCastPlayer | None:
        """Register the protocol of a snapclient."""
        protocol_id = self._generate_and_register_id(snap_client.identifier)
        if not self.mass.players.wants_protocol(protocol_id):
            self.logger.debug("Ignoring disabled snapcast player: %s", protocol_id)
            return None
        player = self.get_protocol(protocol_id)
        if not player:
            snap_client = self._snapserver.client(self._get_snapclient_id(protocol_id))
            player = SnapCastPlayer(
                provider=self,
                protocol_id=protocol_id,
                snap_client=snap_client,
            )
            player.setup()
        else:
            player = cast("SnapCastPlayer", player)  # for type checking
        asyncio.run_coroutine_threadsafe(self.mass.players.register(player), loop=self.mass.loop)
        return player

    def _handle_update(self) -> None:
        """Process Snapcast init Player/Group and set callback ."""
        for snap_client in self._snapserver.clients:
            if not snap_client.identifier:
                self.logger.warning(
                    "Detected Snapclient %s without identifier, skipping", snap_client.friendly_name
                )
                continue
            if ma_player := self._handle_player_init(snap_client):
                snap_client.set_callback(ma_player._handle_player_update)
        for snap_client in self._snapserver.clients:
            if player := self.get_snap_player(client_id=snap_client.identifier):
                snap_client.set_callback(player._handle_player_update)
        self._update_group_callbacks()

    def _handle_disconnect(self, exc: Exception) -> None:
        """Handle disconnect callback from snapserver."""
        if self._stop_called or self.mass.closing:
            # prevent auto-reconnecting of snapcast controller
            self._snapserver.stop()
            # we're instructed to stop/exit, so no need to restart the connection
            return
        self.logger.info(
            "Connection to SnapServer lost, reason: %s. Reloading provider in 5 seconds.",
            str(exc),
        )
        # schedule a reload of the provider, armed under the load path's task id so any
        # (re)load starting before it fires cancels it
        self.mass.call_later(
            5,
            self.mass.load_provider,
            self.instance_id,
            allow_retry=True,
            task_id=f"load_provider_{self.instance_id}",
        )

    def _update_group_callbacks(self, poke: bool = False) -> None:
        for grp in self._snapserver.groups:
            grp.set_callback(self.poke_group_members)
            if poke:
                self.poke_group_members(grp)

    def _set_snapcast_log_level(self) -> None:
        """Align snapcast's log level with the provider's log level."""
        # snapcast is very chatty at debug level, so only pass through its
        # debug logging when verbose logging is enabled
        if self.logger.isEnabledFor(VERBOSE_LOG_LEVEL):
            logging.getLogger("snapcast").setLevel(logging.DEBUG)
        else:
            logging.getLogger("snapcast").setLevel(self.logger.level + 10)

    async def _is_shared_group_stream(self, media: PlayerMedia) -> bool:
        """Return whether media is the one stream a group renders for all of its members."""
        if not media.source_id or not (
            group := self.mass.players.get_player(
                self.mass.player_queues.player_id_for(media.source_id)
            )
        ):
            return False
        if (protocol := group.own_protocol) is None:
            return False
        if (shared_stream := protocol.get_shared_stream(media, self.stream_audio_format)) is None:
            return False
        # only asked to tell the media apart: the snapcast stream fetches the audio itself
        await shared_stream.aclose()
        return True
