"""Wiim Player implementation."""

from __future__ import annotations

import asyncio
import contextlib
import time
import typing
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import (
    ConfigEntryType,
    IdentifierType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
)
from music_assistant_models.errors import (
    MusicAssistantError,
    PlayerCommandFailed,
    PlayerUnavailableError,
)
from music_assistant_models.player import DeviceInfo
from pywiim import WiiMClient
from wiim import PlayingStatus, WiimDevice
from wiim.discovery import async_create_wiim_device
from wiim.exceptions import WiimDeviceException, WiimException, WiimRequestException

from music_assistant.constants import (
    EXTERNAL_PAUSE_IDLE_TIMEOUT,
    PlaybackQuality,
    create_sample_rates_config_entry,
)
from music_assistant.helpers.upnp import create_didl_metadata
from music_assistant.models.player import Player, PlayerMedia
from music_assistant.models.player_protocol import PlaybackQuirk, PlayerProtocol

from .constants import (
    BACKEND_OFFICIAL,
    CONF_NATIVE_PLAYQUEUE,
    EXTERNAL_SOURCES,
    INPUT_MODE_SOURCES,
    PASSIVE_SOURCES,
    REPORTED_SOURCES,
    SOURCE_AIRPLAY,
    SOURCE_ID_TO_INPUT_MODE,
    SOURCE_NETWORK,
    SOURCE_SPOTIFY,
    SOURCE_UNKNOWN,
)
from .grouping import NativeGroupRole
from .native_queue import NativeQueueManager
from .sources import is_own_stream, resolve_active_source

if TYPE_CHECKING:
    from async_upnp_client.client import UpnpDevice, UpnpService, UpnpStateVariable
    from wiim.models import WiimMediaMetadata

    from .grouping import NativeGroupCoordinator
    from .provider import WiimProvider

SDK_TO_MA_STATE: dict[PlayingStatus, PlaybackState] = {
    PlayingStatus.PLAYING: PlaybackState.PLAYING,
    PlayingStatus.PAUSED: PlaybackState.PAUSED,
    PlayingStatus.STOPPED: PlaybackState.IDLE,
    PlayingStatus.LOADING: PlaybackState.PLAYING,
}

# seconds a position read may run ahead of the time since MA handed the device its stream
POSITION_SLACK = 2
# seconds after the handover the time check ends, so an early app seek can't keep it armed
POSITION_CHECK_TIMEOUT = 10
# seconds after the device asked for its file again that its position is read back
FILE_REQUEST_SYNC_DELAY = 1

# seconds to wait after a first follower join for the firmware to restart the leader's stream
JOIN_RESTART_TIMEOUT = 2
# seconds between attempts to set up the SDK device of a speaker that is not reachable
CONNECT_RETRY_INITIAL_DELAY = 30
CONNECT_RETRY_MAX_DELAY = 600


@dataclass
class _JoinRestartWatch:
    """The leader's stream and queue position captured when its first follower joins."""

    uri: str
    queue_id: str
    anchor: float
    anchor_at: float
    speed: float
    duration: int
    restarted: asyncio.Event = field(default_factory=asyncio.Event)


class WiimPlayer(PlayerProtocol):
    """Wiim Player in Music Assistant."""

    linkplay_backend = BACKEND_OFFICIAL

    # the device reports a source the app released as plain 'paused', indistinguishable
    # from a real pause, so only the grace period can tell us the session is over.
    _attr_external_pause_idle_timeout = EXTERNAL_PAUSE_IDLE_TIMEOUT
    # the source comes from the device's own input mode, and the source list leaves out
    # the network input our stream arrives on, so a listed source (e.g. TV) is a takeover.
    _attr_trusts_reported_source = True

    def __init__(
        self,
        provider: WiimProvider,
        protocol_id: str,
        upnp_device: UpnpDevice,
        description_url: str,
        ip_address: str,
        mac_address: str | None = None,
    ) -> None:
        """
        Initialize the Player.

        :param provider: The WiiM provider.
        :param protocol_id: Id of the protocol.
        :param upnp_device: The UPnP description of the device, as discovery probed it.
        :param description_url: The URL of that description.
        :param ip_address: The address the device was discovered at.
        :param mac_address: The MAC address the device advertises, if any.
        """
        super().__init__(provider, protocol_id)

        self._attr_name = upnp_device.friendly_name
        self._attr_type = PlayerType.PLAYER
        self._attr_supported_features = {
            PlayerFeature.PLAY_MEDIA,
            PlayerFeature.ENQUEUE,
            PlayerFeature.GAPLESS_PLAYBACK,
            PlayerFeature.SEEK,
            PlayerFeature.NEXT_PREVIOUS,
            PlayerFeature.VOLUME_SET,
            PlayerFeature.VOLUME_MUTE,
            PlayerFeature.PAUSE,
            PlayerFeature.SET_MEMBERS,
            PlayerFeature.SELECT_SOURCE,
        }
        self._attr_available = False
        self._attr_needs_poll = True
        # the SDK device, set up at every attach
        self._device: WiimDevice | None = None
        self._connect_task: asyncio.Task[None] | None = None
        self._location_changed = asyncio.Event()
        self._udn = upnp_device.udn
        self._description_url = description_url
        self._wiim_controller = provider.wiim_controller

        self._attr_device_info = DeviceInfo(
            model=upnp_device.model_name,
            manufacturer=upnp_device.manufacturer or "WiiM",
        )
        self._attr_device_info.add_identifier(IdentifierType.UUID, self._udn.removeprefix("uuid:"))
        self._attr_device_info.add_identifier(IdentifierType.IP_ADDRESS, ip_address)
        if mac_address:
            self._attr_device_info.add_identifier(IdentifierType.MAC_ADDRESS, mac_address)

        self._last_logged_sdk_uri: str | None = None
        self._last_logged_sdk_status: PlayingStatus | None = None
        self._ma_stream_uri: str | None = None
        # the stream URL MA last handed the device and the monotonic time it did so
        self._ma_stream_sent: tuple[str, float] | None = None
        # the vendor the device names while it plays a stream of ours, None while it plays none
        self._ma_session_vendor: str | None = None
        self._logged_missing_player_status = False
        # the metadata of the file MA last handed the device, while its start is to be checked
        self._unchecked_file_metadata: str | None = None
        self._join_restart_watch: _JoinRestartWatch | None = None
        self._pending_join_resume: _JoinRestartWatch | None = None
        self._native_groups: NativeGroupCoordinator = provider.native_groups
        # a copy of the low-level client's detected capabilities, reused to pre-seed each
        # fresh command client so topology reads do not re-probe the device
        self._command_capabilities: dict[str, Any] | None = None
        # the firmware lifts the mute on any volume command, so a level set while muted
        # is held here and only sent at the unmute
        self._volume_while_muted: int | None = None
        self._native_queue = NativeQueueManager(self)
        self._position_sync_task_id = f"wiim_sync_position_{protocol_id}"

    @property
    def device(self) -> WiimDevice:
        """
        Return the SDK device of the speaker.

        :raises PlayerUnavailableError: While the SDK device is not set up.
        """
        if self._device is None:
            raise PlayerUnavailableError(f"{self.display_name} is not connected")
        return self._device

    @property
    def supported_features(self) -> set[PlayerFeature]:
        """Return the supported features of the player."""
        return self._attr_supported_features

    @property
    def default_playback_quirks(self) -> set[PlaybackQuirk]:
        """Return the quirks of the device in how it wants its audio delivered."""
        # the device pauses, resumes and seeks by asking for a part of a track
        return {PlaybackQuirk.FETCHES_FILES}

    @property
    def can_seek_in_file(self) -> bool:
        """Return True: the device seeks in a track it plays as a file by asking for that part."""
        return True

    @property
    def stops_on_pause(self) -> bool:
        """Return True while the device loads our stream: it refuses a pause until it plays."""
        return (
            self._queue_id is not None
            and self._attr_active_source == self._queue_id
            and self.device.playing_status == PlayingStatus.LOADING
        )

    @property
    def default_playback_quality(self) -> PlaybackQuality:
        """Return the playback quality level to use when the user picked none."""
        return PlaybackQuality.LOSSLESS_UNCOMPRESSED

    @property
    def native_available(self) -> bool:
        """Return whether the device is currently reachable for grouping commands."""
        return self._device is not None and self._device.available

    @property
    def native_ip(self) -> str | None:
        """Return the device's current IP address, if known."""
        if self._device is not None:
            return self._device.ip_address
        return self.device_info.ip_address

    @property
    def native_device_udn(self) -> str:
        """Return the device UDN used for official SDK grouping commands."""
        return self._udn

    @property
    def can_group_with(self) -> set[str]:
        """Return the ids of the peers of either backend this player can group with."""
        return self._native_groups.can_group_with(self)

    @property
    def grouping_locked(self) -> bool:
        """Withdraw grouping while following a group MA has not discovered."""
        # An unknown-leader follower belongs to an external group MA cannot see the leader
        # of; locking here keeps core from offering it as a grouping target for a regroup
        # the coordinator would then have to refuse.
        return self._native_groups.is_unknown_leader_follower(self.protocol_id)

    @property
    def poll_interval(self) -> int:
        """Return the poll interval in seconds, short while playing to keep the position fresh."""
        return 5 if self.playback_state == PlaybackState.PLAYING else 30

    def is_native_group_compatible(self, other: PlayerProtocol) -> bool:
        """Only reachable coordinator-approved peers of either backend group natively."""
        return other.protocol_id in self.can_group_with

    def set_location(self, ip_address: str, description_url: str) -> None:
        """
        Follow the speaker to the address discovery found it at.

        :param ip_address: The address of the speaker.
        :param description_url: The URL of its UPnP description at that address.
        """
        self._attr_device_info.add_identifier(IdentifierType.IP_ADDRESS, ip_address)
        self._description_url = description_url
        self._location_changed.set()

    def make_command_client(self) -> WiiMClient:
        """
        Return a command-only LinkPlay client bound to this device's current address.

        The official backend owns playback and eventing through the WiiM SDK; this
        low-level client is used only for native topology reads and cross-backend grouping
        commands, borrows the shared session and is never closed. Any capabilities detected
        by an earlier client are passed on so a fresh client does not re-probe the device.
        """
        if not (ip := self.native_ip):
            raise PlayerCommandFailed(f"Cannot command {self.protocol_id}: device address unknown")
        capabilities = dict(self._command_capabilities) if self._command_capabilities else None
        return WiiMClient(ip, session=self.mass.http_session, capabilities=capabilities)

    def store_command_capabilities(self, capabilities: dict[str, Any]) -> None:
        """
        Cache a copy of a command client's detected capabilities for later reuse.

        :param capabilities: The capabilities a command client detected for this device.
        """
        # an empty dict means detection has not produced anything to reuse; caching it would
        # wrongly mark future clients as already-detected and skip real probing
        if capabilities:
            self._command_capabilities = dict(capabilities)

    def on_native_group_update(self) -> None:
        """Re-publish state after the topology coordinator changed this player's role."""
        # role/membership are derived by the coordinator, not from this player's own
        # attributes, so force a recalculation (e.g. synced_to) even when idle.
        self._update_ma_state_from_sdk_cache(force_update=True)

    # --- Lifecycle ---

    async def on_attach(self, player: Player) -> None:
        """
        Set up the SDK device and follow its events while the protocol is attached.

        :param player: The player the protocol is attached to.
        """
        self._native_queue.attach()
        self._connect_task = self.mass.create_task(self._connect())

    async def poll(self) -> None:
        """Poll player for transport state and position updates."""
        if self._device is None:
            # the SDK device is still being set up
            return
        await self._sync_position()
        await self._refresh_device_status()
        await self._native_queue.sync_position()
        # slow, TTL-gated re-read of the native slave list (no busy polling loop)
        await self._native_groups.refresh_leader(self)

    async def on_detach(self) -> None:
        """Handle logic when the protocol is detached from its player."""
        await self._native_queue.detach()
        await super().on_detach()
        self.mass.cancel_timer(self._position_sync_task_id)
        if (connect_task := self._connect_task) is not None:
            self._connect_task = None
            connect_task.cancel()
            # waits for the setup to end without raising how it ended: a failed setup was
            # logged when it failed
            await asyncio.wait([connect_task])
        self._native_groups.unregister(self.protocol_id)
        self._native_groups.schedule_reconcile()
        if (device := self._device) is None:
            return
        self._device = None
        self._attr_available = False
        device.general_event_callback = None
        device.av_transport_event_callback = None
        device.rendering_control_event_callback = None
        device.play_queue_event_callback = None
        try:
            await self._wiim_controller.remove_device(device.udn)
            await device.disconnect()
        except Exception:
            self.logger.exception("Error tearing down WiiM device %s", self.name)
        self.logger.debug("Player %s detached, SDK resources released", self.name)

    async def get_config_entries(self) -> list[ConfigEntry]:
        """Return player-specific config entries."""
        return [
            create_sample_rates_config_entry(
                max_sample_rate=192000,
                safe_max_sample_rate=192000,
                max_bit_depth=24,
                safe_max_bit_depth=24,
            ),
            ConfigEntry(
                key=CONF_NATIVE_PLAYQUEUE,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
                requires_reload=True,
                advanced=True,
            ),
        ]

    # --- Player commands ---

    async def play_media(self, media: PlayerMedia) -> None:
        """Play media command."""
        self._drop_join_restart_resume()
        stream_url = await self.mass.streams.resolve_stream_url(self.protocol_id, media)
        serves_as_file = self.mass.streams.stream_url_serves_as_file(stream_url)
        didl_metadata = create_didl_metadata(media, stream_url, serves_as_file)
        self.set_current_media(
            uri=stream_url,
            title=media.title,
            artist=media.artist,
            album=media.album,
            image_url=media.image_url,
            duration=media.duration,
            source_id=media.source_id,
            clear_all=True,
        )
        self._attr_elapsed_time = 0
        self._attr_elapsed_time_last_updated = time.time()
        self._ma_stream_uri = stream_url
        self._ma_stream_sent = (stream_url, time.monotonic())
        # The DLNA file handover recovery must not run while PlayQueue is starting.
        self._unchecked_file_metadata = None
        if await self._native_queue.start(media, stream_url, didl_metadata):
            self._update_ma_state_from_sdk_cache(preferred_source=self._queue_id)
            return
        self._unchecked_file_metadata = didl_metadata if serves_as_file else None
        try:
            await self.device.async_play(uri=stream_url, metadata=didl_metadata)
        except WiimException as err:
            # The device never took our stream, so the guard must not outlive the attempt.
            self._ma_stream_uri = None
            self._ma_stream_sent = None
            self._handle_command_error("play_media", err)
            return
        self._update_ma_state_from_sdk_cache(preferred_source=self._queue_id)

    async def enqueue_next_media(self, media: PlayerMedia) -> None:
        """Handle enqueuing of the next queue item on the player."""
        stream_url = await self.mass.streams.resolve_stream_url(self.protocol_id, media)
        didl_metadata = create_didl_metadata(
            media, stream_url, self.mass.streams.stream_url_serves_as_file(stream_url)
        )
        self.logger.debug(
            "enqueue_next_media on %s: queue_item_id=%s, uri=%s",
            self._attr_name,
            media.queue_item_id,
            stream_url,
        )
        if await self._native_queue.enqueue(media, stream_url, didl_metadata):
            return
        try:
            await self.device._invoke_upnp_action(
                "AVTransport",
                "SetNextAVTransportURI",
                NextURI=stream_url,
                NextURIMetaData=didl_metadata,
            )
        except WiimException as err:
            self.logger.warning("Enqueue failed on %s: %s", self._attr_name, err)

    async def play(self) -> None:
        """Play command."""
        try:
            await self.device.async_play()
        except WiimException as err:
            self._handle_command_error("play", err)
            return
        await self._sync_position()

    async def pause(self) -> None:
        """Pause command."""
        self._drop_join_restart_resume()
        try:
            await self.device.async_pause()
        except WiimException as err:
            self._handle_command_error("pause", err)
            raise PlayerCommandFailed(f"{self._attr_name} did not pause: {err}") from err
        await self._sync_position()

    async def stop(self) -> None:
        """Stop command."""
        self._drop_join_restart_resume()
        await self._native_queue.reset()
        self._attr_active_source = None
        self._attr_current_media = None
        self._ma_stream_uri = None
        self._unchecked_file_metadata = None
        try:
            await self.device.async_stop()
        except WiimException as err:
            self._handle_command_error("stop", err)
            return
        self._update_ma_state_from_sdk_cache()

    async def next_track(self) -> None:
        """Skip to the next track of the session the device plays by itself."""
        try:
            await self.device.async_next()
        except WiimException as err:
            self._handle_command_error("next_track", err)

    async def previous_track(self) -> None:
        """Skip to the previous track of the session the device plays by itself."""
        try:
            await self.device.async_previous()
        except WiimException as err:
            self._handle_command_error("previous_track", err)

    async def seek(self, position: int) -> None:
        """Seek to position in seconds."""
        # a seek on the device runs ahead of the time since the handover
        self._ma_stream_sent = None
        try:
            await self.device.async_seek(position)
        except WiimException as err:
            self._handle_command_error("seek", err)

    def on_file_requested_again(self) -> None:
        """Read the position back after the device resumed or seeked by itself."""
        # the device sends no event for a seek of its own, which would leave the old position
        # on display until the next poll
        self.mass.call_later(
            FILE_REQUEST_SYNC_DELAY, self._sync_position, task_id=self._position_sync_task_id
        )

    async def volume_set(self, volume_level: int) -> None:
        """Handle VOLUME_SET command on the player."""
        if self.device.is_muted:
            self._volume_while_muted = volume_level
            self._update_ma_state_from_sdk_cache()
            return
        try:
            await self.device.async_set_volume(volume_level)
        except WiimException as err:
            self._handle_command_error("volume_set", err)
            return
        self._update_ma_state_from_sdk_cache()

    async def volume_mute(self, muted: bool) -> None:
        """Handle VOLUME MUTE command on the player."""
        try:
            if not muted and self._volume_while_muted is not None:
                # sent first, so the speaker never plays at the level it was muted at
                await self.device.async_set_volume(self._volume_while_muted)
                self._volume_while_muted = None
            await self.device.async_set_mute(muted)
        except WiimException as err:
            self._handle_command_error("volume_mute", err)
            return
        self._update_ma_state_from_sdk_cache()

    async def select_source(self, source: str) -> None:
        """
        Handle SELECT SOURCE command on the player.

        :param source: The source(id) to select, as defined in the source_list.
        """
        sdk_mode = SOURCE_ID_TO_INPUT_MODE.get(source)
        if not sdk_mode:
            self.logger.warning("Unknown source '%s' for %s", source, self.display_name)
            return
        input_already_active = (
            INPUT_MODE_SOURCES[sdk_mode].is_input and self.device.play_mode == sdk_mode
        )
        try:
            await self.device.async_set_play_mode(sdk_mode)
            if input_already_active:
                # a stopped device stays on its input: switching to it again does not start it
                await self.device.async_play()
        except WiimException as err:
            self._handle_command_error("select_source", err)
            return
        self._update_ma_state_from_sdk_cache(preferred_source=source)

    async def set_members(
        self,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """Handle SET_MEMBERS command on the player."""
        queue_id = self._queue_id
        queue = self.mass.player_queues.get(queue_id) if queue_id else None
        pq_data = self.mass.player_queues.queue_data_or_none(queue_id) if queue_id else None
        entry_sdk_uri = self.device.current_media.uri if self.device.current_media else None
        self.logger.debug(
            "set_members entry on %s: add=%s, remove=%s | "
            "queue.current_item_id=%s, queue.next_item_id=%s, "
            "queue.next_item_id_enqueued=%s | "
            "sdk.current_uri=%s, sdk.playing_status=%s",
            self._attr_name,
            player_ids_to_add,
            player_ids_to_remove,
            queue.current_item.queue_item_id if queue and queue.current_item else None,
            queue.next_item.queue_item_id if queue and queue.next_item else None,
            pq_data.next_item_id_enqueued if pq_data else None,
            entry_sdk_uri,
            self.device.playing_status,
        )
        self._join_restart_watch = self._create_join_restart_watch(player_ids_to_add)
        try:
            await self._native_groups.set_members(self, player_ids_to_add, player_ids_to_remove)
        finally:
            # a restart that fired before a later follower failed still needs the resume
            await self._resume_after_join_restart()
            self._join_restart_watch = None
            exit_sdk_uri = self.device.current_media.uri if self.device.current_media else None
            self.logger.debug(
                "set_members exit on %s: sdk.current_uri=%s, sdk.playing_status=%s, "
                "queue.current_item_id=%s",
                self._attr_name,
                exit_sdk_uri,
                self.device.playing_status,
                queue.current_item.queue_item_id if queue and queue.current_item else None,
            )

    # --- SDK event handlers ---

    def _handle_sdk_general_device_update(self, device: WiimDevice) -> None:
        """Handle general updates from the SDK (availability changes)."""
        if not device.available:
            self.logger.debug("Device %s became unavailable", self._attr_name)
            self._update_ma_state_from_sdk_cache()
            return
        if device.supports_http_api:
            self.logger.debug("Device %s available, ensuring subscriptions", self._attr_name)
            self.mass.create_task(self._ensure_subscriptions_and_update())
        else:
            self._update_ma_state_from_sdk_cache()

    def _handle_sdk_av_transport_event(
        self, service: UpnpService, state_variables: list[UpnpStateVariable[typing.Any]]
    ) -> None:
        """Handle AVTransport events from the SDK."""
        event_data = self.device.event_data
        if transport_state := event_data.get("TransportState"):
            try:
                sdk_status = PlayingStatus(transport_state)
            except ValueError:
                pass
            else:
                watch = self._join_restart_watch
                media = self.device.current_media
                if (
                    watch
                    and sdk_status == PlayingStatus.LOADING
                    and media
                    and media.uri == watch.uri
                ):
                    watch.restarted.set()
                if sdk_status in (
                    PlayingStatus.PLAYING,
                    PlayingStatus.PAUSED,
                    PlayingStatus.LOADING,
                ):
                    self.mass.create_task(self._sync_position())
                if (
                    sdk_status == PlayingStatus.PAUSED
                    and self._attr_playback_state != PlaybackState.PAUSED
                    and not self._loaded_uri()
                ):
                    # A session without a URI is one an app runs on the device. The events
                    # report it as paused once it stopped (a Cast session after its stop),
                    # where the polled status says stopped, so don't wait for the next poll.
                    self.mass.create_task(self._refresh_device_status())
        self._update_ma_state_from_sdk_cache()

    def _handle_sdk_rendering_control_event(
        self, service: UpnpService, state_variables: list[UpnpStateVariable[typing.Any]]
    ) -> None:
        """Handle RenderingControl events from the SDK."""
        self._update_ma_state_from_sdk_cache()
        for sv in state_variables:
            if sv.name == "LastChange" and sv.value and "Slave" in str(sv.value):
                # a slave was added/removed: force a live topology + self-role re-read,
                # deduplicated so a burst of events coalesces into one refresh.
                self._schedule_topology_refresh()
                break

    def _handle_sdk_play_queue_event(
        self, service: UpnpService, state_variables: list[UpnpStateVariable[typing.Any]]
    ) -> None:
        """Handle PlayQueue events from the SDK."""
        self._update_ma_state_from_sdk_cache()
        if self._native_queue.active:
            self.mass.create_task(self._native_queue.sync_position())

    # --- Private helpers ---

    @property
    def _queue_id(self) -> str | None:
        """Return the id of the queue of the player this protocol is attached to."""
        return (
            self.mass.player_queues.queue_id_for(self.player.player_id)
            if self.player is not None
            else None
        )

    async def _connect(self) -> None:
        """Set up the SDK device and follow its events."""
        self._device = device = await self._create_device()
        device.general_event_callback = self._handle_sdk_general_device_update
        device.rendering_control_event_callback = self._handle_sdk_rendering_control_event
        device.av_transport_event_callback = self._handle_sdk_av_transport_event
        device.play_queue_event_callback = self._handle_sdk_play_queue_event
        await self._wiim_controller.add_device(device)
        self._attr_device_info.model = device.model_name
        self._attr_device_info.manufacturer = device.manufacturer or "WiiM"
        self._attr_device_info.software_version = device.firmware_version
        self._attr_source_list = [
            INPUT_MODE_SOURCES[mode_name]
            for mode_name in device.supported_input_modes
            if mode_name in INPUT_MODE_SOURCES and mode_name != SOURCE_NETWORK
        ]
        self._attr_source_list.append(PASSIVE_SOURCES[SOURCE_AIRPLAY])
        self._attr_source_list.append(PASSIVE_SOURCES[SOURCE_SPOTIFY])
        self._attr_source_list.extend(EXTERNAL_SOURCES.values())
        self._attr_source_list.append(PASSIVE_SOURCES[SOURCE_UNKNOWN])
        # read the live topology before the availability goes out, then reconcile so any
        # leader that already lists this device, or that it leads, self-heals regardless
        # of discovery order.
        await self._native_groups.refresh_leader(self, force=True)
        self._native_groups.schedule_reconcile()
        self._update_ma_state_from_sdk_cache()

    async def _create_device(self) -> WiimDevice:
        """Create the SDK device, retrying with a growing delay while it is not reachable."""
        delay = CONNECT_RETRY_INITIAL_DELAY
        while True:
            self._location_changed.clear()
            ip_address = self.native_ip
            create = asyncio.ensure_future(
                async_create_wiim_device(
                    self._description_url,
                    self.mass.http_session_no_ssl,
                    host=ip_address,
                    local_host=await self.mass.streams.get_source_ip(ip_address),
                    polling_interval=60,
                )
            )
            try:
                return await asyncio.shield(create)
            except asyncio.CancelledError:
                # a detach cancelled the setup: release the device it still creates
                create.add_done_callback(self._disconnect_abandoned_device)
                raise
            except (WiimRequestException, WiimDeviceException) as err:
                self.logger.warning("Failed to initialize WiiM device at %s: %s", ip_address, err)
            with contextlib.suppress(TimeoutError):
                # a new location is tried at once
                await asyncio.wait_for(self._location_changed.wait(), delay)
            delay = min(delay * 2, CONNECT_RETRY_MAX_DELAY)

    def _disconnect_abandoned_device(self, create: asyncio.Future[WiimDevice]) -> None:
        """
        Disconnect an SDK device whose setup finished after the protocol was detached.

        :param create: The finished setup of the device.
        """
        if not create.cancelled() and create.exception() is None:
            self.mass.create_task(create.result().disconnect())

    def _update_ma_state_from_sdk_cache(
        self, force_update: bool = False, preferred_source: str | None = None
    ) -> None:
        """
        Update MA state from SDK's cache/HTTP poll attributes.

        :param force_update: Recalculate the player state even when nothing reported changed.
        :param preferred_source: The source a command just selected, for when the device state
            still reports what it played before (our stream started, or an input was picked).
        """
        was_available = self._attr_available
        self._attr_available = self.native_available
        self._republish_peers_if_availability_changed(was_available)
        if self._device is not None and self._device.name != self._attr_name:
            self._attr_name = self._device.name
        self._update_channel_layout()

        if not self._attr_available:
            self._attr_current_media = None
            self._attr_active_source = None
            self.update_state(force_update=force_update)
            return

        self._update_volume_from_sdk_cache()

        # The coordinator is the single native topology authority across both backends; this
        # mapper only reads the role, never writes it. The self-follower signal is fed from a
        # live group read on the poll/event refresh path.
        if self._native_groups.role_of(self.protocol_id) == NativeGroupRole.FOLLOWER:
            self._publish_follower_state(force_update)
            return

        media = self.device.current_media
        device_uri = self._loaded_uri()
        play_mode = self.device.play_mode
        polled_status = self._polled_player_status()
        session_vendor = self._external_session_vendor(device_uri, polled_status.get("vendor"))

        # Playback state
        new_state = self._resolve_playback_state(device_uri, play_mode, session_vendor)
        if new_state is not None:
            self._attr_playback_state = new_state

        # Group members
        self._attr_group_members = self._native_groups.members_of(self.protocol_id)

        # The queue is registered just after the player, so an early poll can precede it.
        queue_id = self._queue_id
        ma_queue = self.mass.player_queues.get(queue_id) if queue_id else None
        if preferred_source is not None:
            # A command just told us what the device plays; the cached state lags behind it.
            self._attr_active_source = preferred_source
        else:
            self._attr_active_source = resolve_active_source(
                play_mode=play_mode,
                vendor=session_vendor,
                uri=device_uri,
                own_hosts=self._own_stream_hosts,
                own_stream_uri=bool(device_uri and device_uri == self._ma_stream_uri),
                queue_id=queue_id,
                queue_has_item=bool(ma_queue and ma_queue.current_item),
            )

        source_display_name: str | None = None
        if play_mode and play_mode in INPUT_MODE_SOURCES:
            source_display_name = INPUT_MODE_SOURCES[play_mode].name
        elif input_mode := SOURCE_ID_TO_INPUT_MODE.get(self._attr_active_source or ""):
            source_display_name = INPUT_MODE_SOURCES[input_mode].name
        elif passive_source := REPORTED_SOURCES.get(self._attr_active_source or ""):
            source_display_name = passive_source.name

        is_ma_source = self._queue_id is not None and self._attr_active_source == self._queue_id
        sdk_has_metadata = bool(media and (media.title or media.artist or media.album))

        if is_ma_source and (native_media := self._native_queue.current_media()) is not None:
            self._attr_current_media = native_media
        elif self._attr_active_source is None:
            self._attr_current_media = None
        elif is_ma_source and not sdk_has_metadata:
            # Keep the metadata play_media set until the SDK catches up.
            pass
        else:
            self._attr_current_media = self._current_media_for(
                media, is_ma_source, source_display_name, polled_status
            )

        self._log_sdk_state_change()
        self.update_state(force_update=force_update)

    def _current_media_for(
        self,
        media: WiimMediaMetadata | None,
        is_ma_source: bool,
        source_display_name: str | None,
        polled_status: dict[str, str],
    ) -> PlayerMedia:
        """
        Return the media the player reports as current.

        :param media: The media the SDK reports, if any.
        :param is_ma_source: Whether the active source is the queue of this player.
        :param source_display_name: The display name of the active source, as a title fallback.
        :param polled_status: The player status the SDK keeps from its last poll.
        """
        media_title = media.title if media else None
        media_artist = media.artist if media else None
        media_album = media.album if media else None
        if not is_ma_source and not (media_title or media_artist):
            # An external session (Tidal Connect and friends) reports its track through the player
            # status the SDK polls, so mirror that instead of showing nothing.
            media_title = self._decode_polled_text(polled_status.get("Title"))
            media_artist = self._decode_polled_text(polled_status.get("Artist"))
            media_album = self._decode_polled_text(polled_status.get("Album"))
        return PlayerMedia(
            uri=(media.uri if media else None) or "",
            title=media_title or source_display_name,
            artist=media_artist,
            album=media_album,
            image_url=media.image_url if media else None,
            duration=media.duration if media else None,
            source_id=self._attr_active_source,
        )

    def _resolve_playback_state(
        self, device_uri: str, play_mode: str | None, session_vendor: str | None
    ) -> PlaybackState | None:
        """
        Map the SDK playing status to a MA playback state.

        Returns ``None`` when the current state should be kept: either no status
        is known yet, or the report is implausible and should not propagate.

        :param device_uri: The media URI currently loaded on the device ("" if none).
        :param play_mode: The device's current play mode (input source).
        :param session_vendor: The vendor of a session another app runs on the device, if any.
        """
        # widened annotation: the SDK types playing_status as non-optional, but
        # we stay tolerant of a None from mocks/edge paths (as the code always has)
        sdk_status: PlayingStatus | None = self.device.playing_status
        if sdk_status is None:
            return None
        new_state = SDK_TO_MA_STATE.get(sdk_status, PlaybackState.IDLE)
        # The device acks transport commands with a transient (false) PLAYING
        # report while no media is loaded yet (observed during group session
        # setup). Nothing Music Assistant feeds it can play in network mode
        # without a URI, so keep the previous state instead of propagating the
        # false start and the PLAYING->IDLE->PLAYING flicker it causes
        # downstream. External inputs (line-in, Bluetooth, ...) legitimately
        # play without a URI and are not affected, and neither is a session the
        # device runs itself (Tidal Connect reports no URI but names its vendor):
        # suppressing that one leaves the player idle, where core ignores the
        # source it reports.
        if (
            new_state == PlaybackState.PLAYING
            and play_mode == SOURCE_NETWORK
            and not device_uri
            and not session_vendor
        ):
            return None
        return new_state

    def _log_sdk_state_change(self) -> None:
        """Log a debug line whenever the SDK-reported URI or playing_status changes."""
        new_sdk_uri = self.device.current_media.uri if self.device.current_media else None
        new_sdk_status = self.device.playing_status
        if (
            new_sdk_uri == self._last_logged_sdk_uri
            and new_sdk_status == self._last_logged_sdk_status
        ):
            return
        queue_id = self._queue_id
        ma_queue = self.mass.player_queues.get(queue_id) if queue_id else None
        self.logger.debug(
            "WiiM state changed on %s: uri=%r->%r, status=%s->%s | queue.current_item_id=%s",
            self._attr_name,
            self._last_logged_sdk_uri,
            new_sdk_uri,
            self._last_logged_sdk_status,
            new_sdk_status,
            ma_queue.current_item.queue_item_id if ma_queue and ma_queue.current_item else None,
        )
        self._last_logged_sdk_uri = new_sdk_uri
        self._last_logged_sdk_status = new_sdk_status

    async def _ensure_subscriptions_and_update(self) -> None:
        """Re-subscribe to UPnP events and update state."""
        try:
            await self.device.ensure_subscriptions()
        except WiimException as err:
            self.logger.warning("Failed to re-subscribe for %s: %s", self._attr_name, err)
        self._update_ma_state_from_sdk_cache()

    async def _refresh_device_status(self) -> None:
        """Fetch fresh transport state, play mode and volume from the device."""
        if not self.device.available:
            # the SDK owns availability detection and recovery; querying a device it
            # already gave up on only holds up the poll of every other player.
            return
        try:
            await self.device.async_update_http_status()
        except WiimException as err:
            self.logger.debug("Failed to refresh status for %s: %s", self._attr_name, err)
            return
        self._update_ma_state_from_sdk_cache()

    async def _sync_position(self) -> None:
        """Fetch fresh position from the device and update state."""
        try:
            await self.device.sync_device_duration_and_position()
        except WiimException as err:
            self.logger.debug("Failed to sync position for %s: %s", self._attr_name, err)
            return
        media = self.device.current_media
        if (
            media is not None
            and media.position is not None
            and self._ma_stream_sent is not None
            and media.uri == self._ma_stream_sent[0]
        ):
            stream_url, sent_at = self._ma_stream_sent
            since_sent = time.monotonic() - sent_at
            # a file the device has yet to load is reported as being at its end
            if media.position != media.duration and await self._hand_over_file_again(
                stream_url, media.position, since_sent
            ):
                self._update_ma_state_from_sdk_cache()
                return
            # While loading our stream the device can report it at the position it last played,
            # further than the stream can have played since we handed it over.
            if since_sent < POSITION_CHECK_TIMEOUT and media.position > since_sent + POSITION_SLACK:
                self._update_ma_state_from_sdk_cache()
                return
            # A read that fits shows the device plays our stream, so later app seeks may run ahead.
            # One at 0 s or at the stream's end doesn't show that yet.
            if media.position and media.position != media.duration:
                self._ma_stream_sent = None
        # Right after taking our stream the device briefly reports it as being at its end.
        if (
            media is not None
            and media.uri
            and media.uri == self._ma_stream_uri
            and media.position != media.duration
        ):
            self._ma_stream_uri = None
        # The device reports its previous content's position until it loads our stream URI.
        if self._ma_stream_uri is None and media is not None and media.position is not None:
            self._attr_elapsed_time = media.position
            self._attr_elapsed_time_last_updated = time.time()
        self._update_ma_state_from_sdk_cache()

    async def _hand_over_file_again(
        self, stream_url: str, position: int, since_sent: float
    ) -> bool:
        """
        Hand the device its file again when it does not load it at its first byte.

        The start of a file is checked until the device plays it or got it a second time.

        :param stream_url: The URL of the stream MA handed the device, which it reports.
        :param position: The position in seconds the device reports for that stream.
        :param since_sent: Seconds since MA handed the device the stream.
        :return: Whether the file was handed over again.
        """
        # A SetAVTransportURI handover would destroy the device-native playlist.
        if self._native_queue.active:
            self._unchecked_file_metadata = None
            return False
        metadata = self._unchecked_file_metadata
        if metadata is None:
            return False
        if position <= since_sent:
            if self.device.playing_status == PlayingStatus.PLAYING:
                self._unchecked_file_metadata = None
            return False
        # The firmware loads a new stream where an earlier seek on the device went, and drops
        # it when that is past its end. It does so once, so a second handover starts right.
        self.logger.debug(
            "%s loads its new stream at %s s, handing it over again", self._attr_name, position
        )
        self._unchecked_file_metadata = None
        self._ma_stream_sent = (stream_url, time.monotonic())
        try:
            await self.device.async_play(uri=stream_url, metadata=metadata)
        except WiimException as err:
            self._handle_command_error("play_media", err)
        return True

    def _handle_command_error(self, action: str, err: WiimException) -> None:
        """Handle a command error by logging and refreshing state."""
        self.logger.warning("Command '%s' failed on %s: %s", action, self._attr_name, err)
        self._update_ma_state_from_sdk_cache()

    def _republish_peers_if_availability_changed(self, was_available: bool) -> None:
        """Re-publish every native peer when this device's availability just flipped."""
        # availability changes whether every peer can offer this device as a native grouping
        # candidate, which no topology reconcile would otherwise pick up.
        if was_available != self._attr_available:
            self._native_groups.schedule_republish()

    def _publish_follower_state(self, force_update: bool = False) -> None:
        """
        Publish the volume-only state of a native follower and clear its playback.

        :param force_update: Recalculate the player state even when nothing reported changed.
        """
        # MA derives a follower's playback from the leader, so this player publishes only its
        # own volume/mute and manages no members. Clear the follower-owned state first so the
        # active-output clear below (which publishes immediately) never emits the stale
        # pre-group playback, then drop any active output so the final state mirrors the
        # leader (synced_to) or falls back to idle instead of a stale linked protocol; it is
        # left cleared on leaving, where normal playback reselects an output.
        self._attr_playback_state = PlaybackState.IDLE
        self._attr_active_source = None
        self._attr_current_media = None
        self._attr_group_members = []
        if self.player is not None and self.player.active_output_protocol is not None:
            self.player.set_active_output_protocol(None)
        self.update_state(force_update=force_update)

    def _schedule_topology_refresh(self) -> None:
        """Force one live topology + self-role re-read, deduplicated over Slave-event bursts."""
        # abort_existing=False deduplicates on the shared task_id: while a forced read is in
        # flight, further events neither start a second read (leading-edge throttle) nor
        # cancel the running one, so a burst neither hammers the device nor starves
        # reconciliation.
        self.mass.create_task(
            self._native_groups.refresh_leader(self, force=True),
            task_id=f"wiim_topology_{self.protocol_id}",
        )

    def _create_join_restart_watch(
        self, player_ids_to_add: list[str] | None
    ) -> _JoinRestartWatch | None:
        """Return a watch when this join makes the playing leader group its first follower."""
        # the firmware only restarts a stream it started while it had no followers
        if not player_ids_to_add:
            return None
        if [m for m in self._native_groups.members_of(self.protocol_id) if m != self.protocol_id]:
            return None
        if self._attr_playback_state != PlaybackState.PLAYING:
            return None
        # the leader's own queue or the syncgroup queue it renders, never an external source
        if self.player is None:
            return None
        queue = self.mass.players.get_active_queue(self.player)
        active_source = self.player.active_source
        if (
            not queue
            or not active_source
            or queue.queue_id != self.mass.player_queues.queue_id_for(active_source)
        ):
            return None
        if not queue.active or not queue.current_item:
            return None
        # live streams have no duration and cannot be seeked, the restart is harmless there
        if not queue.current_item.duration:
            return None
        media = self.device.current_media
        if not media or not media.uri:
            return None
        return _JoinRestartWatch(
            uri=media.uri,
            queue_id=queue.queue_id,
            anchor=queue.elapsed_time,
            anchor_at=queue.elapsed_time_last_updated,
            speed=queue.playback_speed,
            duration=int(queue.current_item.duration),
        )

    async def _resume_after_join_restart(self) -> None:
        """Resume the queue at the pre-join position if the firmware restarted the stream."""
        if not (watch := self._join_restart_watch):
            return
        try:
            await asyncio.wait_for(watch.restarted.wait(), timeout=JOIN_RESTART_TIMEOUT)
        except TimeoutError:
            return
        # pause takes no playback lock, so a newer command can land while the join runs
        if self._join_restart_watch is not watch:
            return
        self._join_restart_watch = None
        # past the end the last second plays out and the queue completes the track as usual
        position = min(
            int(watch.anchor + (time.time() - watch.anchor_at) * watch.speed), watch.duration - 1
        )
        self.logger.info(
            "WiiM firmware restarted the stream of %s on the first follower join, resuming at %s s",
            self._attr_name,
            position,
        )
        # the seek takes the group's lock before the player's, while the join may run under
        # the player's lock alone, so it waits for the join to return to keep that order
        self._pending_join_resume = watch
        self.mass.create_task(self._seek_after_join_restart(watch, position))

    def _drop_join_restart_resume(self) -> None:
        """Let a newer playback command win over a join-restart resume."""
        self._join_restart_watch = None
        self._pending_join_resume = None

    async def _seek_after_join_restart(self, watch: _JoinRestartWatch, position: int) -> None:
        """Play the queue's item again from a position, in a new stream the firmware keeps."""
        try:
            async with self.mass.players.get_group_and_player_lock(
                self.mass.player_queues.player_id_for(watch.queue_id)
            ):
                # a command that waited behind the join ran first and dropped the resume
                if self._pending_join_resume is not watch:
                    return
                self._pending_join_resume = None
                queue = self.mass.player_queues.get(watch.queue_id)
                if queue is None or queue.current_item is None:
                    return
                # a seek would go to the device, which is reloading the file from its start
                await self.mass.player_queues.play_index(
                    watch.queue_id, queue.current_item.queue_item_id, seek_position=position
                )
        except MusicAssistantError as err:
            self.logger.warning(
                "Failed to resume %s after the stream restart: %s", self._attr_name, err
            )

    def _update_channel_layout(self) -> None:
        """Take over the layout of the native set this speaker leads, and its type."""
        self._attr_channel_layout = self._native_groups.channel_layout_of(self.protocol_id)
        self._attr_type = (
            PlayerType.PLAYER if self._attr_channel_layout is None else PlayerType.MULTI_CHANNEL
        )

    def _update_volume_from_sdk_cache(self) -> None:
        """Update the level and mute from the SDK cache, keeping a level set while muted."""
        if not self.device.is_muted:
            # unmuted on the device itself, which then plays at the level it reports
            self._volume_while_muted = None
        self._attr_volume_level = (
            self.device.volume if self._volume_while_muted is None else self._volume_while_muted
        )
        self._attr_volume_muted = self.device.is_muted

    @property
    def _own_stream_hosts(self) -> set[str]:
        """Return the hosts that serve Music Assistant's own streams."""
        hosts = {"127.0.0.1", "localhost"}
        if publish_ip := getattr(self.mass.streams, "publish_ip", None):
            hosts.add(str(publish_ip))
        return hosts

    def _loaded_uri(self) -> str:
        """Return the URI the device has loaded ("" if none)."""
        media = self.device.current_media
        # "unknown" is the device's placeholder for no URI, as in its track fields
        return media.uri if media and media.uri and media.uri != "unknown" else ""

    def _polled_player_status(self) -> dict[str, str]:
        """Return the player status the SDK keeps from its last poll (vendor and track fields)."""
        # The SDK only exposes the fields of that status it maps itself, so its cached payload is
        # read here: the vendor is the only field that names the app behind a session the device
        # runs itself (Tidal Connect, a DLNA push), and Title/Artist/Album its only track fields.
        status = getattr(self.device, "_player_properties", None)
        if not isinstance(status, dict):
            if not self._logged_missing_player_status:
                # A library bump that renames this dict would quietly make an external session
                # look like our queue again, so leave a trace once per player.
                self._logged_missing_player_status = True
                self.logger.info(
                    "The wiim library no longer exposes the player status this provider reads, so "
                    "%s cannot name an external session (Tidal Connect and friends) as its source",
                    self._attr_name,
                )
            return {}
        return {str(key): value for key, value in status.items() if isinstance(value, str)}

    def _external_session_vendor(self, device_uri: str, vendor: str | None) -> str | None:
        """Return the polled vendor if it names another app's session, and track our own session."""
        vendor = (vendor or "").strip()
        if self.device.playing_status == PlayingStatus.STOPPED:
            self._ma_session_vendor = None
        elif device_uri:
            plays_ours = device_uri == self._ma_stream_uri or is_own_stream(
                device_uri, self._own_stream_hosts
            )
            self._ma_session_vendor = vendor if plays_ours else None
        # The polled status lags the device by a poll interval, so while a stream we handed over
        # still loads, its vendor names the session before it. Our session ends when the device
        # stops or plays another stream; until then the vendor it named for our stream is ours
        # (Music Assistant playing Tidal reports vendor Tidal), and only a new vendor is another app.
        if not vendor or self._ma_stream_uri is not None or vendor == self._ma_session_vendor:
            return None
        return vendor

    @staticmethod
    def _decode_polled_text(value: str | None) -> str | None:
        """Return a text field of the polled player status decoded (the device reports it hex)."""
        if not value:
            return None
        with contextlib.suppress(ValueError):
            decoded = bytes.fromhex(value).decode("utf-8").strip()
            if decoded and decoded.lower() != "unknown":
                return decoded
        return None

    def _native_queue_enabled(self) -> bool:
        """Enable native queue playback for non-follower players."""
        return (
            self.get_config_value(CONF_NATIVE_PLAYQUEUE, False) is True
            and bool(self.native_ip)
            and self._native_groups.role_of(self.protocol_id) != NativeGroupRole.FOLLOWER
        )
