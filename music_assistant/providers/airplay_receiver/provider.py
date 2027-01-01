"""AirPlay Receiver plugin provider implementation."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import time
from contextlib import suppress
from dataclasses import dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING, Any, cast
from weakref import WeakKeyDictionary

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import (
    ConfigEntryType,
    ContentType,
    EventType,
    ImageType,
    MediaType,
    ProviderFeature,
    SourceControl,
    StreamType,
)
from music_assistant_models.errors import (
    AudioError,
    MediaNotFoundError,
    PlayerCommandFailed,
    PlayerUnavailableError,
    UnsupportedFeaturedException,
)
from music_assistant_models.media_items import (
    AudioFormat,
    AudioSource,
    MediaItemImage,
    ProviderMapping,
)
from music_assistant_models.streamdetails import StreamDetails, StreamMetadata
from zeroconf import Error as ZeroconfError
from zeroconf.asyncio import AsyncServiceInfo

from music_assistant.constants import VERBOSE_LOG_LEVEL
from music_assistant.helpers.config_entries import (
    CONF_CONNECTED_PLAYERS,
    CONF_PUBLISH_NAME_TEMPLATE,
    create_connected_players_entry,
    create_publish_name_template_entry,
    resolve_publish_name,
)
from music_assistant.helpers.live_timing import LiveTiming
from music_assistant.helpers.named_pipe import AsyncNamedPipeWriter
from music_assistant.helpers.player import (
    PlayerAvailabilityTracker,
    can_start_playback,
    get_available_player,
)
from music_assistant.helpers.process import AsyncProcess, check_output
from music_assistant.helpers.util import (
    get_ip_pton,
    get_publish_ip_candidates,
    interface_name_for_ip,
    load_provider_module,
)
from music_assistant.models.media_capabilities import SourceControlValue
from music_assistant.models.plugin import PluginProvider
from music_assistant.providers.airplay_receiver.block_audio import BlockAudioReader, PcmFormat
from music_assistant.providers.airplay_receiver.helpers import (
    get_shairport_sync_binary,
    get_shairport_sync_capabilities,
)
from music_assistant.providers.airplay_receiver.metadata import MdnsService, MetadataReader

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable

    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.event import MassEvent
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player
    from music_assistant.providers.airplay.ptp_daemon import PtpDaemon

SUPPORTED_FEATURES = {ProviderFeature.AUDIO_SOURCE}

CONF_AIRPLAY2 = "airplay2"
CONF_LIP_SYNC_CORRECTION = "lip_sync_correction_{player_id}"
# An iPhone sends its audio 2 s before it is due. Of that, 0.3 s is kept to ask again for a
# packet that got lost on the way, or every lost packet would be heard as a gap.
MAX_AUDIO_LEAD_MS = 1700
# how long before it is due shairport-sync hands its audio over, for MA and the players to
# play it on time
AUDIO_LEAD_MS = 1500
# the same for a player that plays the audio as it arrives, whatever the lip sync correction
AS_IT_ARRIVES_LEAD_MS = 1000
MAX_LIP_SYNC_CORRECTION_MS = MAX_AUDIO_LEAD_MS - AS_IT_ARRIVES_LEAD_MS

# milliseconds to wait for a device on the network that already uses a name
MDNS_NAME_LOOKUP_TIMEOUT = 1000
# what classic AirPlay and AirPlay 2 realtime audio always are
DEFAULT_PCM_FORMAT = PcmFormat(sample_rate=44100, channels=2, bit_depth=16)
# seconds a start waits for the first audio, which tells the format the client sends
AUDIO_FORMAT_TIMEOUT = 2.0

# seconds a flush of the AirPlay client must last to count as a pause (a seek resumes at once)
FLUSH_PAUSE_DELAY = 2.0
# seconds after a resume in which a flush still belongs to that same start: shairport-sync
# reports the two from different threads, so the flush can come in last
FLUSH_AFTER_RESUME_WINDOW = 0.25


def airplay_receiver_mdns_host(server_id: str) -> str:
    """
    Return the mDNS host name the AirPlay receivers of a server are announced under.

    :param server_id: The id of the Music Assistant server.
    """
    return f"ma-airplay-receiver-{server_id[:8]}.local."


def airplay_receiver_ports(instance_id: str, player_ids: Iterable[str]) -> dict[str, int]:
    """
    Return the AirPlay port used for each connected player of a receiver instance.

    Deterministically derived from the instance id and player id, so the ports stay
    the same across server restarts (Python's built-in ``hash()`` is salted per
    process). Colliding derivations probe upwards deterministically, staying within
    the 7000-7999 AirPlay 2 range.

    :param instance_id: The provider instance id of the AirPlay receiver.
    :param player_ids: The connected player ids to derive ports for.
    """
    unique_player_ids = sorted(set(player_ids))
    if len(unique_player_ids) > 1000:
        # cannot happen through the UI; guards the probing loop against a
        # malformed stored value hanging startup
        raise ValueError("More connected players than available AirPlay ports")
    ports: dict[str, int] = {}
    claimed: set[int] = set()
    # iterate sorted so probing resolves collisions the same way for any input order
    for player_id in unique_player_ids:
        digest = hashlib.md5(
            f"{instance_id}_{player_id}".encode(), usedforsecurity=False
        ).hexdigest()
        port = 7000 + int(digest, 16) % 1000
        while port in claimed:
            port = 7000 + (port - 7000 + 1) % 1000
        claimed.add(port)
        ports[player_id] = port
    return ports


@dataclass
class _ReceiverDaemon:
    """State for one connected player's shairport-sync receiver."""

    # the connected player this receiver plays on, as stored (also after that player was
    # merged into another one); doubles as the AudioSource item_id and keys the port
    player_id: str
    # player_id sanitized for use in filesystem paths
    safe_player_id: str
    # the name this receiver advertises in the AirPlay device list
    airplay_name: str
    # how much earlier than the AirPlay client asks for the audio plays, in milliseconds
    lip_sync_correction_ms: int
    port: int
    audio_pipe: AsyncNamedPipeWriter
    metadata_pipe: AsyncNamedPipeWriter
    config_file: str
    audio_source: AudioSource
    stream_metadata: StreamMetadata
    shairport_proc: AsyncProcess | None = None
    runner_task: asyncio.Task[None] | None = None
    started: asyncio.Event = field(default_factory=asyncio.Event)
    metadata_reader: MetadataReader | None = None
    audio_reader: BlockAudioReader | None = None
    # codec of the audio the client sends, for display
    source_codec: ContentType = ContentType.ALAC
    # whether the player that streams the audio plays it at its play times
    follows_play_times: bool = False
    # the stream reading the audio and the play times of what it read
    audio_stream: tuple[StreamDetails, LiveTiming] | None = None
    runner_error_count: int = 0
    stop_called: bool = False
    # Currently active player (the one currently playing or selected)
    active_player_id: str | None = None
    # in_use_by_player: the player currently streaming us. Claimed in
    # on_source_selected (NOT in get_stream_details, which MA calls once per
    # session, not for every stream request). Released in on_source_unselected
    # when the session id matches, or in _clear_active_player on external
    # session disconnect.
    in_use_by_player: str | None = None
    # active_session_id is the controller-provided token for the current
    # stream request — used to reject stale on_source_unselected callbacks
    # after a same-queue reconnect supersedes the previous request.
    active_session_id: str | None = None
    pending_stop_task: asyncio.Task[None] | None = None
    # the in-flight externally-triggered playback start (awaits the pending stop)
    pending_start_task: asyncio.Task[None] | None = None
    # pauses the player once a flush of the AirPlay client is not followed by a resume
    pending_pause_task: asyncio.Task[None] | None = None
    # loop time of the last resume of the AirPlay client
    resumed_at: float | None = None
    # the player the source was paused on, which a resume of the AirPlay client plays on again
    paused_player_id: str | None = None
    first_volume_event_received: bool = False  # Track if we've received the first volume event
    # an AirPlay client streams to this receiver (shairport-sync's active state)
    client_active: bool = False
    # an AirPlay client has a session with this receiver, which it keeps while it is paused
    client_connected: bool = False
    # the player a failed playback start waits for, until it can play
    waiting_player_id: str | None = None
    unsubscribe_waiting: Callable[[], None] | None = None
    # the mDNS services published on behalf of the running shairport-sync process, by
    # service type: an AirPlay 2 build hands over _airplay._tcp next to _raop._tcp
    mdns_infos: dict[str, AsyncServiceInfo] = field(default_factory=dict)
    # the names it publishes them under, also while shairport-sync restarts
    mdns_names: dict[str, str] = field(default_factory=dict)
    mdns_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # AirPlay 2 only: the clock interface name and device id (both stable across renames)
    smi_name: str = ""
    device_id: str = ""

    def cover_art_path(self, img_hash: str) -> str:
        """
        Return the provider-scoped image path for this receiver's cover art.

        :param img_hash: Content hash of the current artwork bytes.
        """
        # the player id keeps simultaneous sessions on different receivers from
        # serving each other's artwork through the single provider instance
        return f"cover_art_{self.safe_player_id}_{img_hash}"


class AirPlayReceiverProvider(PluginProvider):
    """Implementation of an AirPlay Receiver Plugin."""

    reload_on_streams_network_change = True
    # the shared PTP daemon, held while receiving AirPlay 2
    _ptp_daemon: PtpDaemon | None = None
    _unsub_timeline_rate: Callable[[], None] | None = None

    def __init__(
        self, mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
    ) -> None:
        """Initialize MusicProvider."""
        super().__init__(mass, manifest, config, SUPPORTED_FEATURES)
        self._shairport_bin: str | None = None
        self._daemons: dict[str, _ReceiverDaemon] = {}
        # each stream's own timing: successive streams of a receiver share their stream details
        self._stream_timings: WeakKeyDictionary[AsyncGenerator[bytes], LiveTiming] = (
            WeakKeyDictionary()
        )
        # players whose daemon gave up permanently; skipped by reconcile until the
        # player comes back or the provider reloads
        self._failed_player_ids: set[str] = set()
        # seeded where the player events are subscribed, so no event is missed in between
        self._availability: PlayerAvailabilityTracker
        self._reconcile_lock = asyncio.Lock()
        self._unload_called = False
        self._unsubscribe: Callable[[], None] | None = None
        # the connected players are immutable per load: config changes reload the provider
        self._assigned_player_ids: tuple[str, ...] = tuple(
            cast("list[str]", self.get_config_value(CONF_CONNECTED_PLAYERS) or [])
        )
        # One unique AirPlay 2 (7000+) port per connected player. The ports must be
        # stable across restarts: the AirPlay provider uses them to recognize (and
        # ignore) our own shairport-sync advertisements in discovery.
        self._ports = airplay_receiver_ports(self.instance_id, self._assigned_player_ids)

    @property
    def airplay_ports(self) -> set[int]:
        """Return the AirPlay ports of the currently running receiver daemons."""
        return {daemon.port for daemon in self._daemons.values()}

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return runtime options for this provider."""
        return (
            create_connected_players_entry(
                self.mass, cast("list[str]", self.get_config_value(CONF_CONNECTED_PLAYERS) or [])
            ),
            create_publish_name_template_entry(self.get_config_value(CONF_PUBLISH_NAME_TEMPLATE)),
            ConfigEntry(
                key=CONF_AIRPLAY2,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
                required=False,
                advanced=True,
            ),
            *(
                self._create_lip_sync_correction_entry(stored_id)
                for stored_id in self._receiver_ids.values()
            ),
        )

    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        self._shairport_bin = await get_shairport_sync_binary()
        if self.get_config_value(CONF_AIRPLAY2) and not await self._enable_airplay2():
            self.logger.warning("Receiving AirPlay 1 only")

    async def loaded_in_mass(self) -> None:
        """Start the receiver daemons and follow the connected players' lifecycle."""
        await super().loaded_in_mass()
        if self._assigned_player_ids:
            self._availability = PlayerAvailabilityTracker(self.mass)
            self._subscribe_player_events()
        # players come online after plugins load, so on a cold boot this typically starts
        # nothing yet: the events of players becoming available drive the daemon startups
        await self._reconcile()

    async def update_config(self, config: ProviderConfig, changed_keys: set[str]) -> None:
        """Handle logic when the config is updated."""
        correction_keys = {
            f"values/{CONF_LIP_SYNC_CORRECTION.format(player_id=stored_id)}"
            for stored_id in self._receiver_ids.values()
        }
        if changed_keys and changed_keys <= correction_keys:
            # only restart the receivers it changed for, so the others keep playing
            self.config = config
            await self._reconcile()
            return
        await super().update_config(config, changed_keys)

    async def unload(self, is_removed: bool = False) -> None:
        """Handle close/cleanup of the provider."""
        self._unload_called = True
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        async with self._reconcile_lock:
            daemons = list(self._daemons.values())
            self._daemons.clear()
        if daemons:
            await asyncio.gather(*(self._stop_receiver(daemon) for daemon in daemons))
            # drop the standing source entries from the players' cached source lists
            for daemon in daemons:
                self.mass.players.trigger_player_update(daemon.player_id)
        if self._unsub_timeline_rate is not None:
            self._unsub_timeline_rate()
            self._unsub_timeline_rate = None
        if self._ptp_daemon is not None:
            await self._ptp_daemon.release(self.instance_id)
            self._ptp_daemon = None

    async def get_audio_sources(self) -> list[AudioSource]:
        """Return the AudioSources this plugin currently exposes."""
        return [daemon.audio_source for daemon in self._daemons.values()]

    def get_player_audio_sources(self, player_id: str) -> list[AudioSource]:
        """Return the AudioSource bound to the given connected player, if any."""
        return [
            daemon.audio_source
            for stored_id, daemon in self._daemons.items()
            if self.mass.players.resolve_player_id(stored_id) == player_id
        ]

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """
        Return StreamDetails for streaming the AirPlay audio to a queue.

        Side-effect-free: ownership is claimed in on_source_selected, which the
        streams controller fires before this method on every stream request;
        this method runs once per session.

        :raises AudioError: When no AirPlay client streams to the receiver.
        """
        daemon = self._daemons.get(item_id)
        if daemon is None:
            raise MediaNotFoundError(f"Unknown AudioSource: {item_id}")
        if not daemon.client_active:
            raise AudioError(
                "AirPlay receiver has no active client — start playback from your "
                "AirPlay-capable device first"
            )
        pcm_format = await self._get_pcm_format(daemon)
        # the client's codec is known no earlier than its first audio
        source_format, decoded_format = _create_audio_formats(daemon.source_codec, pcm_format)
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=source_format,
            decoded_audio_format=decoded_format,
            media_type=MediaType.AUDIO_SOURCE,
            stream_type=StreamType.CUSTOM,
            stream_metadata=daemon.stream_metadata,
            # the sender paces its audio already; pacing it again holds back the refill
            # after every pause until it is too late to play
            extra_input_args=["-readrate", "0"],
        )

    def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """Return the PCM audio the receiver gets from its AirPlay client."""
        assert streamdetails.decoded_audio_format is not None  # for type checking
        timing = LiveTiming(streamdetails.decoded_audio_format.sample_rate)
        stream = self._iter_audio(streamdetails, timing)
        self._stream_timings[stream] = timing
        return stream

    @property
    def gives_play_times(self) -> bool:
        """Return True: an AirPlay client tells when its audio has to be heard."""
        return True

    def get_audio_source_timing(self, streamdetails: StreamDetails) -> LiveTiming | None:
        """Return the play times of the receiver stream opened with these exact stream details."""
        daemon = self._daemons.get(streamdetails.item_id)
        if daemon is None or daemon.audio_stream is None:
            return None
        stream, timing = daemon.audio_stream
        return timing if stream is streamdetails else None

    def on_audio_source_silence(
        self,
        streamdetails: StreamDetails,
        stream: AsyncGenerator[bytes],
        position: int,
        frames: int,
    ) -> None:
        """Account for silence the server inserts while the AirPlay client sends nothing."""
        if (timing := self._stream_timings.get(stream)) is not None:
            timing.add_silence(position, frames)

    async def on_source_control(
        self,
        source_id: str,
        action: SourceControl,
        value: SourceControlValue = None,
    ) -> None:
        """
        Handle source control commands (no-op: AirPlay receiver is passive).

        The AudioSource advertises no control capabilities, so MA will not invoke
        any actions here. Override exists only to satisfy the contract.
        """
        del source_id, action

    async def on_source_selected(
        self,
        source_id: str,
        player_id: str,
        owner_player_id: str,
        stream_session_id: str,
    ) -> None:
        """
        Handle callback when this AudioSource is selected/started on a player.

        :raises RuntimeError: When no AirPlay client streams to the receiver.
        """
        daemon = self._daemons.get(source_id)
        if daemon is None or not player_id:
            return
        if not daemon.client_active:
            # raised before claiming, so the streams controller cleanly refuses the request
            raise RuntimeError("No AirPlay client is streaming to this receiver")
        # the source plays now, which settles a start that waits for its player
        self._stop_waiting(daemon)

        # Cache the owner_player_id (user-facing MA player) rather than the protocol-
        # level player_id; protocol bridges (e.g. Sendspin's spb_…) can tear
        # down between streams and their ID is then invalid for play_media.
        active_player_id = owner_player_id

        # If another player is still streaming the source, kick it out.
        # The lock claim a few lines below replaces the previous queue's claim;
        # the prior stream's on_source_unselected may fire later, but its
        # session-id guard keeps it from clobbering the new claim.
        if daemon.in_use_by_player and daemon.in_use_by_player != active_player_id:
            prev_player_id = daemon.in_use_by_player
            self.logger.info(
                "Source selected on player %s, stopping playback on %s",
                active_player_id,
                prev_player_id,
            )
            try:
                await self.mass.players.cmd_stop(prev_player_id)
            except Exception as err:  # noqa: BLE001 - a failing stop must not block the new source
                self.logger.debug("Failed to stop previous player %s: %s", prev_player_id, err)

        # Claim ownership for this player. The lock lives here (not in
        # get_stream_details) because this hook runs for every stream request,
        # get_stream_details only once per session.
        daemon.in_use_by_player = owner_player_id
        # Record this request's session id so a later on_source_unselected can
        # tell whether it is the live teardown or a stale callback from a
        # superseded same-queue request.
        daemon.active_session_id = stream_session_id
        protocol = self.mass.players.get_output_protocol(player_id)
        daemon.follows_play_times = protocol is not None and protocol.follows_source_play_times
        # the stream details of a source that plays on are from before its pause
        self._update_shown_codec(daemon)

        # Update the active player
        daemon.active_player_id = active_player_id
        self.logger.debug("Active player set to: %s", active_player_id)

    async def on_source_unselected(
        self, source_id: str, owner_player_id: str, stream_session_id: str
    ) -> None:
        """Release the queue-scoped exclusive claim when MA tears down the stream."""
        daemon = self._daemons.get(source_id)
        if daemon is None:
            return
        # Reject stale callbacks: only release if this is still the active
        # session. A owner_player_id check alone is not sufficient — same-queue
        # reconnects (player drops + reopens the same stream URL before the
        # original request's finally fires) would otherwise let the old
        # request's late callback clear the live claim of the new stream.
        if daemon.active_session_id != stream_session_id:
            return
        daemon.active_session_id = None
        if daemon.in_use_by_player == owner_player_id:
            daemon.in_use_by_player = None

    async def resolve_image(self, path: str) -> bytes:
        """
        Resolve an image from an image path.

        This returns raw bytes of the cover art image received from AirPlay metadata.

        :param path: The image path, carrying the receiver's player id and the
            current cover art content hash suffix.
        """
        for daemon in self._daemons.values():
            if not (daemon.metadata_reader and daemon.metadata_reader.cover_art_bytes):
                continue
            current_hash = hashlib.md5(
                daemon.metadata_reader.cover_art_bytes, usedforsecurity=False
            ).hexdigest()[:8]
            # Only serve when the suffix matches the current artwork's hash, so a
            # stale request can't cache new bytes under an old hash key.
            if path == daemon.cover_art_path(current_hash):
                return daemon.metadata_reader.cover_art_bytes
        return b""

    async def _on_player_event(self, event: MassEvent) -> None:
        """Reconcile the receiver daemons after a connected player's lifecycle event."""
        if self._unload_called:
            return
        # a removal passes the tracker too, so the player's return is recognized
        came_available = self._availability.became_available(event)
        if event.event == EventType.PLAYER_REMOVED and event.object_id:
            if self.mass.players.resolve_player_id(event.object_id) != event.object_id:
                # merged into another player: the receiver plays on that one from now on
                self._subscribe_player_events()
                await self._reconcile()
                return
            # permanent removal: stop the daemon; a temporarily unavailable player
            # (which fires only PLAYER_UPDATED) keeps its running daemon so the
            # advertised device identity stays stable across the outage
            async with self._reconcile_lock:
                for stored_id in self._stored_ids_of(event.object_id):
                    if daemon := self._daemons.pop(stored_id, None):
                        # the session may be consumed by ANOTHER player (cross-select or
                        # sync-group owner); release it so that player is not left bound
                        # to a source that can no longer stream
                        self._clear_active_player(daemon)
                        await self._stop_receiver(daemon)
            return
        if came_available and event.object_id:
            # a player that comes back earns a permanently failed daemon a fresh start
            self._failed_player_ids.difference_update(self._stored_ids_of(event.object_id))
        await self._reconcile()

    async def _reconcile(self) -> None:
        """
        Align the running receiver daemons with the connected players.

        Starts a daemon for every connected player that is available, and restarts
        a daemon whose advertised name drifted from the player's current name or whose
        lip sync correction changed. A player keeps one receiver, also when several
        connected players were merged into it.
        """
        async with self._reconcile_lock:
            if self._unload_called:
                return
            template = self.get_config_value(CONF_PUBLISH_NAME_TEMPLATE)
            receiver_ids = self._receiver_ids.values()
            for stored_id in self._daemons.keys() - receiver_ids:
                # merged into another connected player, whose own receiver stays
                merged = self._daemons.pop(stored_id)
                self._clear_active_player(merged)
                await self._stop_receiver(merged)
                self.mass.players.trigger_player_update(stored_id)
            for player_id in receiver_ids:
                if player_id in self._failed_player_ids:
                    # this daemon gave up permanently; blocked from restarts until the
                    # player comes back or the provider reloads
                    continue
                player = get_available_player(self.mass, player_id)
                if player is None:
                    # not available (yet): never start a daemon for it; an already
                    # running one is deliberately kept (see _on_player_event)
                    continue
                airplay_name = resolve_publish_name(template, player.name)
                daemon = self._daemons.get(player_id)
                if (
                    daemon is not None
                    and daemon.airplay_name == airplay_name
                    and daemon.lip_sync_correction_ms == self._get_lip_sync_correction(player_id)
                ):
                    continue
                if daemon is not None:
                    # shairport-sync only reads its config at startup: restart on a changed
                    # name (which follows the player name) or lip sync correction.
                    # A live session is released first so the consuming player's queue
                    # is not left held by a source the replaced daemon cannot stream
                    # (unload and player removal already release via the controller).
                    self._clear_active_player(daemon)
                    del self._daemons[player_id]
                    await self._stop_receiver(daemon)
                self._start_receiver(player_id, player, airplay_name)
                # the standing source entry feeds the player's cached source list
                self.mass.players.trigger_player_update(player_id)

    @property
    def _connected_player_ids(self) -> tuple[str, ...]:
        """Return the ids the connected players answer to now, also after one was merged."""
        return tuple(self._receiver_ids)

    @property
    def _receiver_ids(self) -> dict[str, str]:
        """
        Return the stored id that keys the receiver of each connected player, by its id now.

        That is the id of the player itself when it is connected, else the first connected
        player that was merged into it: the receiver keeps the port and name it had.
        """
        receiver_ids: dict[str, str] = {}
        for stored_id in self._assigned_player_ids:
            player_id = self.mass.players.resolve_player_id(stored_id)
            if player_id not in receiver_ids or stored_id == player_id:
                receiver_ids[player_id] = stored_id
        return receiver_ids

    def _stored_ids_of(self, player_id: str) -> set[str]:
        """
        Return the stored ids of the connected players that answer to a player id now.

        :param player_id: Id of a player.
        """
        return {
            stored_id
            for stored_id in self._assigned_player_ids
            if self.mass.players.resolve_player_id(stored_id) == player_id
        }

    def _create_lip_sync_correction_entry(self, stored_id: str) -> ConfigEntry:
        """
        Return the lip sync correction entry of a connected player.

        :param stored_id: The connected player as stored, which keys its receiver.
        """
        player = self.mass.players.get_player(stored_id)
        return ConfigEntry(
            key=CONF_LIP_SYNC_CORRECTION.format(player_id=stored_id),
            type=ConfigEntryType.INTEGER,
            default_value=0,
            range=(0, MAX_LIP_SYNC_CORRECTION_MS),
            required=False,
            advanced=True,
            # the key is per player (dynamic), so pin a static catalog key
            translation_key="lip_sync_correction",
            translation_params=[player.name if player else stored_id],
        )

    def _get_lip_sync_correction(self, stored_id: str) -> int:
        """
        Return the configured lip sync correction of a connected player in milliseconds.

        :param stored_id: The connected player as stored, which keys its receiver.
        """
        return self.get_config_value(
            CONF_LIP_SYNC_CORRECTION.format(player_id=stored_id), 0, return_type=int
        )

    def _subscribe_player_events(self) -> None:
        """Follow the lifecycle events of the connected players."""
        if self._unsubscribe is not None:
            self._unsubscribe()
        self._unsubscribe = self.mass.subscribe(
            self._on_player_event,
            event_filter=(
                EventType.PLAYER_ADDED,
                EventType.PLAYER_REMOVED,
                EventType.PLAYER_CONFIG_UPDATED,
                EventType.PLAYER_UPDATED,
            ),
            id_filter=self._connected_player_ids,
        )

    def _start_receiver(self, player_id: str, player: Player, airplay_name: str) -> None:
        """
        Create the receiver state for a connected player and start its daemon.

        :param player_id: The connected player as stored, which keys the receiver and its port.
        :param player: The (available) player this receiver plays on.
        :param airplay_name: The name to advertise in the AirPlay device list.
        """
        safe_player_id = re.sub(r"[^A-Za-z0-9_.-]", "_", player_id)
        receiver_key = f"{self.instance_id}_{safe_player_id}"
        runtime_path = self.mass.runtime_path
        audio_source = AudioSource(
            # the player id is stable across renames, so the source uri survives them
            item_id=player_id,
            provider=self.instance_id,
            name=self.name,
            owner_player_id=player_id,
            provider_mappings={
                ProviderMapping(
                    item_id=player_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    audio_format=_create_audio_formats(ContentType.ALAC, DEFAULT_PCM_FORMAT)[0],
                )
            },
            can_play_pause=False,
            can_seek=False,
            can_next_previous=False,
            exclusive=True,
            allow_external_trigger=True,
            # passive: only selectable while an AirPlay client streams (see _set_client_active)
            can_initiate=False,
        )
        daemon = _ReceiverDaemon(
            player_id=player_id,
            safe_player_id=safe_player_id,
            airplay_name=airplay_name,
            lip_sync_correction_ms=self._get_lip_sync_correction(player_id),
            port=self._ports[player_id],
            audio_pipe=AsyncNamedPipeWriter(f"{runtime_path}/ma_airplay_audio_{receiver_key}"),
            metadata_pipe=AsyncNamedPipeWriter(
                f"{runtime_path}/ma_airplay_metadata_{receiver_key}"
            ),
            config_file=f"{runtime_path}/ma_shairport_sync_{receiver_key}.conf",
            audio_source=audio_source,
            # no title until a track plays, so the source shows by its own name
            stream_metadata=StreamMetadata(title=""),
        )
        if self._ptp_daemon is not None:
            # with the server in it: a second server may offer a player with the same id
            digest = hashlib.md5(
                f"{self.mass.server_id}_{receiver_key}".encode(), usedforsecurity=False
            ).digest()
            daemon.smi_name = f"/ma-{digest.hex()[:12]}"
            # a locally administered unicast MAC, so it cannot clash with real hardware
            daemon.device_id = bytes([(digest[0] | 0x02) & 0xFE, *digest[1:6]]).hex().upper()
        self._daemons[player_id] = daemon
        self._setup_shairport_daemon(daemon)

    async def _stop_receiver(self, daemon: _ReceiverDaemon) -> None:
        """Stop a receiver's shairport-sync daemon and release its resources."""
        daemon.stop_called = True
        # before the awaits below, so no waiting start can be spawned meanwhile
        self._stop_waiting(daemon)

        # a pending stop or deferred start must not wake after the teardown and
        # act on the replaced daemon's session; cancel BOTH before awaiting either
        # (awaiting first could let the other progress meanwhile), and await so a
        # cancellation-delayed player command cannot land after the daemon is gone
        pending_tasks = [
            task
            for task in (
                daemon.pending_stop_task,
                daemon.pending_start_task,
                daemon.pending_pause_task,
            )
            if task and not task.done()
        ]
        for pending_task in pending_tasks:
            pending_task.cancel()
        for pending_task in pending_tasks:
            with suppress(asyncio.CancelledError):
                await pending_task
        daemon.pending_stop_task = None
        daemon.pending_start_task = None
        daemon.pending_pause_task = None

        # Stop metadata reader
        if daemon.metadata_reader:
            await daemon.metadata_reader.stop()
            daemon.metadata_reader = None

        # Stop shairport-sync process
        if daemon.runner_task and not daemon.runner_task.done():
            daemon.runner_task.cancel()
            with suppress(asyncio.CancelledError):
                await daemon.runner_task
            daemon.runner_task = None

        # the runner does this when its process exits, but a stop that lands while the
        # runner already closes the process cuts that teardown short
        if daemon.audio_reader:
            await daemon.audio_reader.stop()
            daemon.audio_reader = None
        await self._unpublish_mdns_service(daemon)

        # Reset the shairport process reference
        daemon.shairport_proc = None
        daemon.started.clear()

    async def _give_up_receiver(self, daemon: _ReceiverDaemon, error: str) -> None:
        """
        Permanently stop a single failed receiver, leaving the other receivers running.

        :param daemon: The receiver whose daemon failed permanently.
        :param error: The daemon's failure description.
        """
        async with self._reconcile_lock:
            # a rename restart, player removal or unload may have replaced or
            # stopped the receiver meanwhile; only the live one gives up
            if self._daemons.get(daemon.player_id) is not daemon:
                return
            del self._daemons[daemon.player_id]
            self._failed_player_ids.add(daemon.player_id)
            self.logger.warning(
                "Giving up on AirPlay receiver '%s' for player %s: %s "
                "Other players are unaffected; reload the provider to retry.",
                daemon.airplay_name,
                daemon.player_id,
                error,
            )
            # release a consuming player so it is not left bound to a dead source
            self._clear_active_player(daemon)
            await self._stop_receiver(daemon)
        # drop the standing source entry from the player's cached source list
        self.mass.players.trigger_player_update(daemon.player_id)

    def _setup_shairport_daemon(self, daemon: _ReceiverDaemon) -> None:
        """Handle setup of the shairport-sync daemon for a receiver."""
        # a delayed restart can fire after the receiver was stopped or replaced
        if daemon.stop_called or self._daemons.get(daemon.player_id) is not daemon:
            return
        daemon.started.clear()
        daemon.runner_task = self.mass.create_task(self._shairport_runner(daemon))

    async def _shairport_runner(self, daemon: _ReceiverDaemon) -> None:
        """Run a receiver's shairport-sync daemon in a background task."""
        assert self._shairport_bin
        self.logger.info("Starting AirPlay Receiver background daemon for %s", daemon.airplay_name)
        await self._setup_pipes_and_config(daemon)

        try:
            args: list[str] = [
                self._shairport_bin,
                "--configfile",
                daemon.config_file,
            ]
            daemon.shairport_proc = shairport = AsyncProcess(
                args, stderr=True, name=f"shairport-sync[{daemon.airplay_name}]"
            )

            # Open the FIFO before shairport-sync starts writing metadata to it.
            daemon.metadata_reader = MetadataReader(
                daemon.metadata_pipe.path, self.logger, partial(self._on_metadata_update, daemon)
            )
            await daemon.metadata_reader.start()
            # drained from the start, so shairport-sync never blocks on the audio pipe
            daemon.audio_reader = BlockAudioReader(
                daemon.audio_pipe.path, self.logger, partial(self._on_format_change, daemon)
            )
            await daemon.audio_reader.start()

            await shairport.start()

            # Check if process started successfully
            await asyncio.sleep(0.1)
            if shairport.returncode is not None:
                self.logger.error(
                    "shairport-sync exited immediately with code %s", shairport.returncode
                )
                return

            # Keep reading logging from stderr until exit
            self.logger.debug("Starting to read shairport-sync stderr")
            async for stderr_line in shairport.iter_stderr():
                line = stderr_line.strip()
                self._process_shairport_log_line(daemon, line)

        finally:
            await shairport.close()
            self.logger.info(
                "AirPlay Receiver background daemon stopped for %s (exit code: %s)",
                daemon.airplay_name,
                shairport.returncode,
            )

            # Stop metadata reader
            if daemon.metadata_reader:
                await daemon.metadata_reader.stop()
            if daemon.audio_reader:
                await daemon.audio_reader.stop()
                daemon.audio_reader = None

            # nothing answers on the advertised port any more
            await self._unpublish_mdns_service(daemon)

            # Clean up pipes and config
            await self._cleanup_pipes_and_config(daemon)

            self._handle_runner_exit(daemon)

    def _handle_runner_exit(self, daemon: _ReceiverDaemon) -> None:
        """
        Decide how to follow up on a receiver's daemon exit (restart, give up or unload).

        :param daemon: The receiver daemon whose shairport-sync process exited.
        """
        if daemon.stop_called:
            # deliberately stopped (unload, rename restart or player removal)
            return
        if not daemon.started.is_set():
            # the binary produced no output at all: an environment-level problem
            # every receiver would hit alike
            self.unload_with_error("Unable to initialize shairport-sync daemon.")
        # Auto restart if not stopped manually
        elif daemon.runner_error_count >= 5:
            # deferred task (no eager start): this runs on the daemon's own
            # runner task, which the give-up is about to stop
            self.mass.create_task(
                self._give_up_receiver(
                    daemon, "shairport-sync daemon failed to start multiple times."
                ),
                eager_start=False,
            )
        else:
            # the client's session ended with the process
            daemon.client_connected = False
            daemon.runner_error_count += 1
            self.mass.call_later(2, self._setup_shairport_daemon, daemon)

    def _process_shairport_log_line(self, daemon: _ReceiverDaemon, line: str) -> None:
        """
        Process a log line from shairport-sync stderr.

        :param daemon: The receiver daemon the log line originates from.
        :param line: The log line to process.
        """
        # any output proves the binary runs: a subsequent exit is then handled by
        # the supervised restart path (per receiver) instead of unloading the
        # provider as uninitializable
        if not daemon.started.is_set():
            daemon.started.set()
        # Check for fatal errors (log them, but process will exit on its own)
        if "fatal error:" in line.lower() or "unknown option" in line.lower():
            self.logger.error("Fatal error from shairport-sync: %s", line)
            return
        # Log connection messages at INFO level, everything else at DEBUG
        if "connection from" in line:
            self.logger.info("AirPlay client connected: %s", line)
        else:
            # Note: Play begin/stop events arrive through the metadata pipe,
            # so we don't need to parse stderr logs
            self.logger.debug(line)

    async def _setup_pipes_and_config(self, daemon: _ReceiverDaemon) -> None:
        """
        Set up named pipes and configuration file for shairport-sync.

        :raises: OSError if pipe or config file creation fails.
        """
        # Remove any existing pipes and config
        await self._cleanup_pipes_and_config(daemon)

        # Create named pipes for audio and metadata
        await daemon.audio_pipe.create()
        await daemon.metadata_pipe.create()

        # Create configuration file
        await self._create_config_file(daemon)

    async def _cleanup_pipes_and_config(self, daemon: _ReceiverDaemon) -> None:
        """Clean up named pipes and configuration file."""
        await daemon.audio_pipe.remove()
        await daemon.metadata_pipe.remove()
        await check_output("rm", "-f", daemon.config_file)

    async def _create_config_file(self, daemon: _ReceiverDaemon) -> None:
        """Create a receiver's shairport-sync configuration file from the template."""
        # Read template
        template_path = os.path.join(os.path.dirname(__file__), "bin", "shairport-sync.conf")

        def _read_template() -> str:
            with open(template_path, encoding="utf-8") as f:
                return f.read()

        template = await asyncio.to_thread(_read_template)

        # Replace placeholders. The name lands inside a quoted libconfig string:
        # escape it so a quote or backslash in a player name cannot break the config.
        safe_name = daemon.airplay_name.replace("\\", "\\\\").replace('"', '\\"')
        config_content = template.replace("{AIRPLAY_NAME}", safe_name)
        config_content = config_content.replace("{METADATA_PIPE}", daemon.metadata_pipe.path)
        config_content = config_content.replace("{AUDIO_PIPE}", daemon.audio_pipe.path)
        config_content = config_content.replace("{PORT}", str(daemon.port))
        # shairport-sync adds the offset to the delay the client asks for: negative is earlier
        config_content = config_content.replace(
            "{LATENCY_OFFSET}", f"{-daemon.lip_sync_correction_ms / 1000:.3f}"
        )
        audio_lead_ms = _get_audio_lead_ms(daemon.lip_sync_correction_ms)
        config_content = config_content.replace("{AUDIO_LEAD}", f"{audio_lead_ms / 1000:.3f}")
        config_content = config_content.replace(
            "{SERVICE_LINES}", await self._get_service_lines(daemon)
        )

        # Set default volume based on the connected player's current volume if available
        # Convert player volume (0-100) to AirPlay volume (-30.0 to 0.0 dB)
        player_volume = 100  # Default to 100%
        if _player := self.mass.players.get_player(daemon.player_id):
            if _player.volume_level is not None:
                player_volume = _player.volume_level
        # Map 0-100 to -30.0...0.0
        airplay_volume = (player_volume / 100.0) * 30.0 - 30.0
        config_content = config_content.replace("{DEFAULT_VOLUME}", f"{airplay_volume:.1f}")

        # Write config file
        def _write_config() -> None:
            with open(daemon.config_file, "w", encoding="utf-8") as f:
                f.write(config_content)

        await asyncio.to_thread(_write_config)

    async def _publish_mdns_service(
        self, daemon: _ReceiverDaemon, proc: AsyncProcess | None, service: MdnsService
    ) -> None:
        """
        Publish, or refresh, the mDNS service a receiver's shairport-sync handed over.

        :param daemon: The receiver the service belongs to.
        :param proc: The shairport-sync process that handed the service over.
        :param service: The service to publish.
        """
        async with daemon.mdns_lock:
            # the process may have exited, and withdrawn its service, in the meantime
            if proc is None or proc is not daemon.shairport_proc or proc.closed:
                return
            # senders only learn the address Music Assistant is reached on, not those of
            # unrelated interfaces (e.g. Docker or VPN), unless no interface of this host
            # holds that address (e.g. a port-forwarded publish IP)
            ip = await self.mass.streams.get_source_ip() or self.mass.streams.publish_ip
            if interface_name_for_ip(ip):
                ips: tuple[str, ...] = (ip,)
            else:
                ips = await get_publish_ip_candidates(include_ipv6=True)
            if daemon.smi_name:
                # the PTP daemon follows AirPlay 2 senders over IPv4 only
                ips = tuple(address for address in ips if ":" not in address) or ips
            aiozc = self.mass.discovery.aiozc
            try:
                addresses = [await get_ip_pton(address) for address in ips]
                info = AsyncServiceInfo(
                    f"{service.service_type}.local.",
                    await self._get_mdns_service_name(daemon, service),
                    port=service.port,
                    properties=service.txt,
                    addresses=addresses,
                    # a host name of our own: other mDNS responders on this host also
                    # answer for its host name, with addresses senders may not reach
                    server=airplay_receiver_mdns_host(self.mass.server_id),
                )
                if service.service_type not in daemon.mdns_infos:
                    # no probing: the name is free, and a restart would otherwise trip over
                    # the previous process's goodbye
                    announcing = await aiozc.async_register_service(
                        info, cooperating_responders=True
                    )
                else:
                    announcing = await aiozc.async_update_service(info)
                daemon.mdns_infos[service.service_type] = info
                # hold the lock until the announcements are out: one sent after a later
                # goodbye would bring the withdrawn service back in the senders' caches
                await announcing
            except (ZeroconfError, OSError) as err:
                self.logger.warning(
                    "Unable to announce AirPlay receiver '%s' on the network: %s",
                    daemon.airplay_name,
                    err,
                )

    async def _get_mdns_service_name(self, daemon: _ReceiverDaemon, service: MdnsService) -> str:
        """
        Return the name a receiver publishes a service under, numbered if the plain one is taken.

        :param daemon: The receiver the service belongs to.
        :param service: The service shairport-sync handed over.
        """
        if full_name := daemon.mdns_names.get(service.service_type):
            return full_name
        service_type = f"{service.service_type}.local."
        # the instance name is a single DNS label of at most 63 bytes, and zeroconf
        # splits names at every dot: a one dot leader looks the same as a dot
        name = service.name.replace(".", "\u2024").encode()
        number = 0
        while True:
            number += 1
            suffix = f" ({number})" if number > 1 else ""
            label = name[: 63 - len(suffix)].decode("utf-8", "ignore") + suffix
            full_name = f"{label}.{service_type}"
            # a classic AirPlay service has the receiver's own device id in its name, an
            # AirPlay 2 one only the name of the player, which another server may offer too
            if service.service_type == "_airplay._tcp":
                found = await self.mass.discovery.aiozc.async_get_service_info(
                    service_type, full_name, MDNS_NAME_LOOKUP_TIMEOUT
                )
                # not what this server itself announced before a restart
                if found and found.server != airplay_receiver_mdns_host(self.mass.server_id):
                    continue
            if any(full_name in other.mdns_names.values() for other in self._daemons.values()):
                continue
            daemon.mdns_names[service.service_type] = full_name
            return full_name

    async def _unpublish_mdns_service(self, daemon: _ReceiverDaemon) -> None:
        """Withdraw the mDNS services published for a receiver, if any."""
        async with daemon.mdns_lock:
            infos, daemon.mdns_infos = list(daemon.mdns_infos.values()), {}
            for info in infos:
                try:
                    # wait for the goodbyes, so a receiver started right after (e.g. on a
                    # reload) announces its services after them
                    await (await self.mass.discovery.aiozc.async_unregister_service(info))
                except (ZeroconfError, OSError) as err:
                    # e.g. zeroconf already closed at shutdown
                    self.logger.debug("Unable to withdraw mDNS service %s: %s", info.name, err)

    def _clear_active_player(self, daemon: _ReceiverDaemon) -> None:
        """
        Clear a receiver's active player.

        Called when playback ends to reset the receiver's session state.
        """
        prev_player_id = daemon.active_player_id
        source_session = (
            self.mass.players.audio_sources.get(prev_player_id) if prev_player_id else None
        )
        daemon.active_player_id = None
        daemon.in_use_by_player = None
        daemon.active_session_id = None

        if prev_player_id:
            self.logger.debug("Playback ended on player %s, clearing active player", prev_player_id)
            # the player is not playing us any more, so it should stop saying it is
            self.mass.create_task(
                self.mass.players.deselect_source(
                    prev_player_id,
                    stop_playback=False,
                    provider_instance_id=self.instance_id,
                    source_id=daemon.player_id,
                    playback_session_id=(
                        source_session.playback_session_id if source_session else None
                    ),
                )
            )

    def _on_metadata_update(self, daemon: _ReceiverDaemon, metadata: dict[str, Any]) -> None:
        """
        Handle metadata updates from a receiver's shairport-sync daemon.

        :param daemon: The receiver daemon the update originates from.
        :param metadata: Dictionary containing metadata updates.
        """
        self.logger.log(VERBOSE_LOG_LEVEL, "Received metadata update: %s", metadata)

        # the metadata reader outlives the cancelled tasks for a moment during
        # teardown; a stopped daemon must not schedule new work from late events
        if daemon.stop_called:
            return

        if "mdns_service" in metadata:
            self.mass.create_task(
                self._publish_mdns_service(daemon, daemon.shairport_proc, metadata["mdns_service"])
            )
            return

        if "client_connected" in metadata:
            daemon.client_connected = metadata["client_connected"]
            return

        # Handle play state changes (shairport-sync's active state begin/end)
        if "play_state" in metadata:
            self._handle_play_state_change(daemon, metadata["play_state"])
            return

        if "source_codec" in metadata:
            daemon.source_codec = ContentType.try_parse(metadata["source_codec"])
            self._update_shown_codec(daemon)
            return

        # Handle metadata start (new track starting)
        if "metadata_start" in metadata:
            return

        # Handle volume changes from AirPlay client
        if "volume" in metadata and daemon.in_use_by_player:
            self._handle_volume_change(daemon, metadata["volume"])

        # Update source metadata fields
        self._update_source_metadata(daemon, metadata)

        # Handle cover art updates
        self._update_cover_art(daemon, metadata)

        # Push the metadata update through to the active queue item's streamdetails
        if daemon.in_use_by_player:
            self.mass.players.audio_sources.update_metadata(
                daemon.in_use_by_player,
                daemon.player_id,
                self.instance_id,
                daemon.stream_metadata,
            )

    def _update_shown_codec(self, daemon: _ReceiverDaemon) -> None:
        """Show the codec a receiver's client sends on the player that plays it, if any."""
        if daemon.in_use_by_player:
            self.mass.players.audio_sources.update_codec(
                daemon.in_use_by_player, daemon.player_id, self.instance_id, daemon.source_codec
            )

    def _handle_play_state_change(self, daemon: _ReceiverDaemon, play_state: str) -> None:
        """
        Handle the start, pause, resume or end of an AirPlay client's playback.

        :param daemon: The receiver daemon the state change originates from.
        :param play_state: The new play state ("playing", "flushed", "resumed" or "stopped").
        """
        if play_state == "flushed":
            if (
                daemon.resumed_at is not None
                and self.mass.loop.time() - daemon.resumed_at < FLUSH_AFTER_RESUME_WINDOW
            ):
                return
            if (player_id := daemon.in_use_by_player) and daemon.pending_pause_task is None:
                daemon.pending_pause_task = self.mass.create_task(
                    self._pause_after_flush(daemon, player_id)
                )
            return
        if play_state == "resumed":
            daemon.resumed_at = self.mass.loop.time()
            self._cancel_pending_pause(daemon)
            if not (player_id := daemon.paused_player_id):
                return
            daemon.paused_player_id = None
            if daemon.pending_start_task and not daemon.pending_start_task.done():
                return
            self.logger.info("AirPlay playback resumed, playing on player %s", player_id)
            daemon.active_player_id = player_id
            daemon.pending_start_task = self.mass.create_task(
                self._start_playback(daemon, player_id)
            )
            return
        if play_state == "playing":
            # Reset volume event flag for new playback session
            daemon.first_volume_event_received = False
            self._set_client_active(daemon, True)
            # a new client session replaces a start that still waits for its player
            self._stop_waiting(daemon)
            # Initiate playback via the standard play_media flow on the target player
            if not daemon.in_use_by_player:
                if daemon.pending_start_task and not daemon.pending_start_task.done():
                    # a start is already in flight; a second one would double play_media
                    # and leave the first task untracked for teardown cancellation
                    return
                target_player_id = self.mass.players.resolve_player_id(daemon.player_id)
                self.logger.info("Starting AirPlay playback on player %s", target_player_id)
                daemon.active_player_id = target_player_id
                daemon.pending_start_task = self.mass.create_task(
                    self._start_playback(daemon, target_player_id)
                )
        elif play_state == "stopped":
            self.logger.info("AirPlay playback stopped")
            self._cancel_pending_pause(daemon)
            daemon.paused_player_id = None
            # Reset volume event flag for next session
            daemon.first_volume_event_received = False
            # Get the current player before clearing
            current_player_id = daemon.in_use_by_player
            # Clear active player state (also clears in_use_by_player)
            self._clear_active_player(daemon)
            self._stop_waiting(daemon)
            self._set_client_active(daemon, False)
            # Track the stop so a new session cannot overtake it.
            if current_player_id:
                daemon.pending_stop_task = self.mass.create_task(
                    self.mass.players.cmd_stop(current_player_id)
                )

    async def _pause_after_flush(self, daemon: _ReceiverDaemon, player_id: str) -> None:
        """
        Show the player as paused once a flush of the AirPlay client is not followed by a resume.

        :param daemon: The receiver whose AirPlay client flushed.
        :param player_id: The player streaming the receiver's source.
        """
        await asyncio.sleep(FLUSH_PAUSE_DELAY)
        daemon.pending_pause_task = None
        if daemon.in_use_by_player != player_id:
            return
        daemon.paused_player_id = player_id
        # shairport-sync writes nothing while paused; the server's silence keepalive keeps
        # the player's stream flowing, so a speaker (Sonos) still takes the stop promptly
        try:
            await self.mass.players.pause_audio_source(
                player_id, daemon.player_id, self.instance_id
            )
        except Exception as err:  # noqa: BLE001 - player code, a resume still plays on
            self.logger.debug("Failed to pause player %s: %s", player_id, err)

    def _cancel_pending_pause(self, daemon: _ReceiverDaemon) -> None:
        """Cancel the pause a flush of the AirPlay client scheduled, if it is still waiting."""
        if daemon.pending_pause_task is not None:
            daemon.pending_pause_task.cancel()
            daemon.pending_pause_task = None

    async def _start_playback(self, daemon: _ReceiverDaemon, target_player_id: str) -> None:
        """Start playback after any pending stop completes, or once the player can play."""
        pending_stop_task = daemon.pending_stop_task
        if pending_stop_task is not None:
            # Await (even if already done) so a failed stop's exception is retrieved,
            # and continue regardless of how it failed: a stop that can't complete must
            # not keep the next session from starting. The reference is cleared only
            # after the await so concurrent starts (rapid "playing" events before the
            # stream is claimed) all await the same stop instead of racing past it.
            try:
                await pending_stop_task
            except Exception as err:  # noqa: BLE001 - a failed stop must not block the next session
                self.logger.warning("Failed to stop previous AirPlay playback: %s", err)
            # Don't clear a newer stop that replaced ours while we were awaiting.
            if daemon.pending_stop_task is pending_stop_task:
                daemon.pending_stop_task = None
        try:
            await self.mass.player_queues.play_media(
                self.mass.player_queues.queue_id_for(target_player_id),
                str(daemon.audio_source.uri),
            )
        except PlayerUnavailableError, PlayerCommandFailed:
            if can_start_playback(self.mass, target_player_id):
                raise
            # the AirPlay client starts no new session while it keeps streaming, so the
            # start waits for the player (or a member of a group player) to come back,
            # unless another player took the source meanwhile
            if daemon.client_active and not daemon.in_use_by_player:
                self.logger.info(
                    "Player %s cannot play right now, AirPlay playback starts once it can",
                    target_player_id,
                )
                self._wait_for_player(daemon, target_player_id)

    def _on_format_change(self, daemon: _ReceiverDaemon, pcm_format: PcmFormat) -> None:
        """
        Restart a receiver's playback, as its stream can't carry the format of the audio.

        :param daemon: The receiver whose AirPlay client switched to another format.
        :param pcm_format: The format the audio arrives in now.
        """
        player_id = daemon.in_use_by_player
        if daemon.stop_called or daemon.audio_stream is None or not player_id:
            return
        self.logger.info(
            "AirPlay audio changed to %s Hz %s-bit, restarting playback on player %s",
            pcm_format.sample_rate,
            pcm_format.bit_depth,
            player_id,
        )
        # a source that starts again on its player keeps its stream details
        streamdetails = daemon.audio_stream[0]
        streamdetails.audio_format, streamdetails.decoded_audio_format = _create_audio_formats(
            daemon.source_codec, pcm_format
        )
        daemon.pending_start_task = self.mass.create_task(
            self._restart_playback(daemon, player_id, daemon.pending_start_task)
        )

    async def _restart_playback(
        self,
        daemon: _ReceiverDaemon,
        player_id: str,
        previous_start: asyncio.Task[None] | None,
    ) -> None:
        """
        Start a receiver's playback again on the player that plays it.

        :param daemon: The receiver to restart the playback of.
        :param player_id: The player that plays the receiver's source.
        :param previous_start: The start that may still be in flight.
        """
        if previous_start is not None:
            with suppress(Exception):
                await previous_start
        if daemon.in_use_by_player == player_id:
            await self._start_playback(daemon, player_id)

    def _wait_for_player(self, daemon: _ReceiverDaemon, player_id: str) -> None:
        """
        Start a receiver's playback on a player as soon as that player can play.

        :param daemon: The receiver whose playback could not start.
        :param player_id: The player to start the playback on.
        """
        self._stop_waiting(daemon)
        daemon.waiting_player_id = player_id
        # any player can be a member that makes a group player playable
        daemon.unsubscribe_waiting = self.mass.subscribe(
            partial(self._on_waiting_player_event, daemon),
            event_filter=(EventType.PLAYER_ADDED, EventType.PLAYER_UPDATED),
        )

    def _stop_waiting(self, daemon: _ReceiverDaemon) -> None:
        """Stop waiting for a player to start a receiver's playback on."""
        daemon.waiting_player_id = None
        if daemon.unsubscribe_waiting is not None:
            daemon.unsubscribe_waiting()
            daemon.unsubscribe_waiting = None

    def _on_waiting_player_event(self, daemon: _ReceiverDaemon, _event: MassEvent) -> None:
        """Start the playback that waits for its player, once that player can play."""
        # an event dispatched before the wait ended can still arrive afterwards
        player_id = daemon.waiting_player_id
        if player_id is None or not can_start_playback(self.mass, player_id):
            return
        self._stop_waiting(daemon)
        self.logger.info("Player %s can play again, starting AirPlay playback", player_id)
        daemon.pending_start_task = self.mass.create_task(self._start_playback(daemon, player_id))

    def _set_client_active(self, daemon: _ReceiverDaemon, active: bool) -> None:
        """
        Record whether an AirPlay client streams to a receiver.

        While one does, the receiver's source can be selected on a player.

        :param daemon: The receiver the AirPlay client streams to.
        :param active: Whether an AirPlay client streams to the receiver.
        """
        if daemon.client_active == active:
            return
        daemon.client_active = active
        daemon.audio_source = replace(daemon.audio_source, can_initiate=active)
        # the standing source entry feeds the connected player's cached source list
        self.mass.players.trigger_player_update(daemon.player_id)

    def _handle_volume_change(self, daemon: _ReceiverDaemon, volume: int) -> None:
        """
        Handle volume changes from AirPlay client (iOS/macOS device).

        ignore_volume_control = "yes" means shairport-sync doesn't do software volume control,
        but we still receive volume level changes from the client to apply to the player.

        :param daemon: The receiver daemon the volume change originates from.
        :param volume: The new volume level (0-100).
        """
        # Skip the first volume event as it's the initial sync from default_airplay_volume
        # We don't want to override the player's current volume on startup
        if not daemon.first_volume_event_received:
            daemon.first_volume_event_received = True
            self.logger.debug(
                "Received initial AirPlay volume (%s%%), skipping to preserve player volume",
                volume,
            )
            return

        # Type check: ensure we have a valid player ID
        player_id = daemon.in_use_by_player
        if not player_id:
            return

        self.logger.debug(
            "AirPlay client volume changed to %s%%, applying to player %s",
            volume,
            player_id,
        )
        try:
            self.mass.create_task(self.mass.players.cmd_volume_set(player_id, volume))
        except UnsupportedFeaturedException:
            self.logger.debug("Player %s does not support volume control", player_id)

    def _update_source_metadata(self, daemon: _ReceiverDaemon, metadata: dict[str, Any]) -> None:
        """
        Update a receiver's source metadata fields from AirPlay metadata.

        :param daemon: The receiver daemon the update originates from.
        :param metadata: Dictionary containing metadata updates.
        """
        # Update individual metadata fields
        if "title" in metadata:
            daemon.stream_metadata.title = metadata["title"]

        if "artist" in metadata:
            daemon.stream_metadata.artist = metadata["artist"]

        if "album" in metadata:
            daemon.stream_metadata.album = metadata["album"]

        if "duration" in metadata:
            daemon.stream_metadata.duration = metadata["duration"]

        if "elapsed_time" in metadata:
            daemon.stream_metadata.elapsed_time = metadata["elapsed_time"]
            # Always set elapsed_time_last_updated to current time when we receive elapsed_time
            daemon.stream_metadata.elapsed_time_last_updated = time.time()

    def _update_cover_art(self, daemon: _ReceiverDaemon, metadata: dict[str, Any]) -> None:
        """
        Update a receiver's cover art image URL from AirPlay metadata.

        :param daemon: The receiver daemon the update originates from.
        :param metadata: Dictionary containing metadata updates.
        """
        if (
            "cover_art_timestamp" in metadata
            and daemon.metadata_reader
            and daemon.metadata_reader.cover_art_bytes
        ):
            # Use a content hash in the path so each unique image gets its own
            # thumbnail cache entry (the thumbnail cache is keyed on provider+path).
            img_hash = hashlib.md5(
                daemon.metadata_reader.cover_art_bytes, usedforsecurity=False
            ).hexdigest()[:8]
            image = MediaItemImage(
                type=ImageType.THUMB,
                path=daemon.cover_art_path(img_hash),
                provider=self.instance_id,
                remotely_accessible=False,
            )
            daemon.stream_metadata.image_url = self.mass.metadata.get_image_url(image)
        elif daemon.metadata_reader and daemon.metadata_reader.cover_art_bytes:
            if not daemon.stream_metadata.image_url:
                img_hash = hashlib.md5(
                    daemon.metadata_reader.cover_art_bytes, usedforsecurity=False
                ).hexdigest()[:8]
                image = MediaItemImage(
                    type=ImageType.THUMB,
                    path=daemon.cover_art_path(img_hash),
                    provider=self.instance_id,
                    remotely_accessible=False,
                )
                daemon.stream_metadata.image_url = self.mass.metadata.get_image_url(image)

    async def _enable_airplay2(self) -> bool:
        """Prepare receiving AirPlay 2; return False when it is not possible here."""
        assert self._shairport_bin
        capabilities = await get_shairport_sync_capabilities(self._shairport_bin)
        if not capabilities.can_receive_airplay2:
            self.logger.warning(
                "This shairport-sync cannot receive AirPlay 2 for Music Assistant "
                "(needs AirPlay 2 and the metadata mDNS backend)"
            )
            return False
        try:
            # only loaded here: classic AirPlay needs nothing of the AirPlay provider
            await load_provider_module(self.mass.get_provider_manifest("airplay"))
            from music_assistant.providers.airplay.ptp_daemon import PtpDaemon  # noqa: PLC0415
        except (ImportError, RuntimeError) as err:
            self.logger.warning("Receiving AirPlay 2 needs the AirPlay provider: %s", err)
            return False
        # The shared PTP daemon owns UDP 319/320 and stands in for nqptp.
        ptp_daemon = PtpDaemon.get(self.mass)
        await ptp_daemon.acquire(self.instance_id, self.logger, nqptp_compat=True)
        if await ptp_daemon.wait_ready() and ptp_daemon.nqptp_active:
            self._ptp_daemon = ptp_daemon
            # The daemon restarts on a new rate of the timeline. Only the start of a session
            # tells it which client's clock to follow, so the rate waits until none is open.
            self._unsub_timeline_rate = self.mass.timeline_clock.add_rate_listener(
                pinned=self._has_airplay2_session
            )
            return True
        self.logger.warning("The PTP daemon cannot time AirPlay 2 reception")
        await ptp_daemon.release(self.instance_id)
        return False

    def _has_airplay2_session(self) -> bool:
        """Return whether an AirPlay 2 client has a session with one of the receivers."""
        return any(daemon.smi_name and daemon.client_connected for daemon in self._daemons.values())

    async def _get_service_lines(self, daemon: _ReceiverDaemon) -> str:
        """Build the shairport-sync ``general`` lines selecting AirPlay 1 or AirPlay 2."""
        if self._ptp_daemon is None or not daemon.smi_name:
            # never "auto": that turns into AirPlay 2 whenever an nqptp is around, and
            # classic advertises only the _raop._tcp service
            return '\tservice_type = "classic";\n'
        lines = [
            # fail instead of falling back to classic AirPlay on the AirPlay 2 port
            'service_type = "airplay2";',
            f'nqptp_shared_memory_interface_name = "{daemon.smi_name}";',
            f"airplay_device_id = 0x{daemon.device_id}L;",
        ]
        # the PTP daemon follows senders over IPv4 only
        if bind_ip := await self.mass.streams.get_source_ip():
            lines.append(f'address = "{bind_ip}";')
        return "".join(f"\t{line}\n" for line in lines)

    async def _get_pcm_format(self, daemon: _ReceiverDaemon) -> PcmFormat:
        """Return the format a receiver's audio arrives in, or the usual one if none arrives."""
        if daemon.audio_reader is not None:
            with suppress(TimeoutError):
                async with asyncio.timeout(AUDIO_FORMAT_TIMEOUT):
                    return await daemon.audio_reader.wait_for_format()
        return DEFAULT_PCM_FORMAT

    async def _iter_audio(
        self, streamdetails: StreamDetails, timing: LiveTiming
    ) -> AsyncGenerator[bytes]:
        """Yield a receiver's audio, recording the play time of each frame in ``timing``."""
        daemon = self._daemons.get(streamdetails.item_id)
        if daemon is None or daemon.audio_reader is None:
            raise AudioError(f"AirPlay receiver {streamdetails.item_id} is not running")
        arriving = streamdetails.decoded_audio_format
        assert arriving is not None  # for type checking
        pcm_format = PcmFormat(arriving.sample_rate, arriving.channels, arriving.bit_depth)
        timing.max_lead = _get_audio_lead_ms(daemon.lip_sync_correction_ms) / 1000
        daemon.audio_stream = (streamdetails, timing)
        max_lead_ms = None if daemon.follows_play_times else AS_IT_ARRIVES_LEAD_MS
        try:
            async for chunk in daemon.audio_reader.iter_audio(timing, pcm_format, max_lead_ms):
                yield chunk
        finally:
            if daemon.audio_stream and daemon.audio_stream[1] is timing:
                daemon.audio_stream = None


def _get_audio_lead_ms(lip_sync_correction_ms: int) -> int:
    """
    Return how long before its play time shairport-sync hands audio over.

    :param lip_sync_correction_ms: The lip sync correction of the receiver.
    """
    # shairport-sync ignores an offset that doesn't fit next to the lead
    return min(AUDIO_LEAD_MS, MAX_AUDIO_LEAD_MS - lip_sync_correction_ms)


def _create_audio_formats(
    source_codec: ContentType, pcm_format: PcmFormat
) -> tuple[AudioFormat, AudioFormat]:
    """
    Return the format of the audio a client sends, and of the PCM shairport-sync decodes it to.

    :param source_codec: The codec the client sends.
    :param pcm_format: The PCM shairport-sync decodes it to.
    """
    source_format, decoded_format = (
        AudioFormat(
            content_type=content_type,
            codec_type=content_type,
            sample_rate=pcm_format.sample_rate,
            bit_depth=pcm_format.bit_depth,
            channels=pcm_format.channels,
        )
        for content_type in (source_codec, ContentType.from_bit_depth(pcm_format.bit_depth))
    )
    return source_format, decoded_format
