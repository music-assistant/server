"""
Controller to stream audio to players.

The streams controller hosts a basic, unprotected HTTP-only webserver
purely to stream audio packets to players.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from dataclasses import dataclass
from functools import partial, wraps
from ipaddress import ip_address
from math import ceil
from typing import TYPE_CHECKING, Any, NamedTuple, cast
from uuid import uuid4

from aiofiles.os import wrap
from aiohttp import web
from mashumaro import DataClassDictMixin
from music_assistant_models.audio_processing import AudioQueueProcessing
from music_assistant_models.auth import Scope
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption, ConfigValueType
from music_assistant_models.enums import (
    ConfigEntryType,
    ContentType,
    CrossfadeMode,
    MediaType,
    PlaybackState,
    PlayerFeature,
    ProviderType,
    RepeatMode,
    VolumeNormalizationMode,
)
from music_assistant_models.errors import (
    AudioError,
    InvalidDataError,
    MediaNotFoundError,
    PlayerUnavailableError,
    ProviderUnavailableError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)
from music_assistant_models.helpers import get_global_cache_value
from music_assistant_models.media_items import AudioFormat

from music_assistant.constants import (
    CONF_BACKGROUND_SCAN_CONCURRENCY,
    CONF_BIND_IP,
    CONF_BIND_PORT,
    CONF_CROSSFADE_DURATION,
    CONF_CROSSFADE_MODE,
    CONF_ENTRY_ENABLE_ICY_METADATA,
    CONF_ENTRY_LOG_LEVEL,
    CONF_ENTRY_VOLUME_NORMALIZATION_TARGET,
    CONF_LOG_LEVEL,
    CONF_PLAYER_QUEUES,
    CONF_PUBLISH_IP,
    CONF_VALUE_AUTO,
    CONF_VOLUME_NORMALIZATION_FIXED_GAIN_RADIO,
    CONF_VOLUME_NORMALIZATION_FIXED_GAIN_TRACKS,
    CONF_VOLUME_NORMALIZATION_RADIO,
    CONF_VOLUME_NORMALIZATION_TRACKS,
    DEFAULT_BACKGROUND_SCAN_CONCURRENCY,
    DEFAULT_HOST,
    DEFAULT_STREAM_HEADERS,
    DLNA_CONTENT_FEATURES,
    DLNA_CONTENT_FEATURES_FILE,
    DLNA_CONTENT_FEATURES_REALTIME,
    ICY_HEADERS,
    VERBOSE_LOG_LEVEL,
    WILDCARD_BIND_IPS,
)
from music_assistant.controllers.players.helpers import AnnounceData
from music_assistant.controllers.streams.announcements import (
    DEFAULT_RENDER_TIMEOUT,
    AnnouncementRenderer,
)
from music_assistant.controllers.streams.audio import (
    StreamsAudio,
    bit_depth_of_source,
    overlay_active,
    overlay_mixed_in,
)
from music_assistant.controllers.streams.audio_analysis import AudioAnalysisController
from music_assistant.controllers.streams.audio_processing import (
    AudioProcessingManager,
)
from music_assistant.controllers.streams.constants import (
    CONF_ALLOW_CROSSFADE_SAME_ALBUM,
    CONF_BUFFER_SIZE,
    CONF_BUFFER_SIZE_DEFAULT,
    CONF_SMART_FADES_LOG_LEVEL,
    CONF_STREAM_SOURCE_MODE,
    CONF_UPGRADE_BELOW_QUALITY,
    DEFAULT_PORT,
    DEFAULT_VOLUME_NORMALIZATION_MODE,
    FILE_HEAD_START,
    FLOW_STREAM_MAX_LEAD_OUT_SECONDS,
    ICY_WRITE_SIZE,
    LOSSY_RADIO_CODECS,
    LOST_STREAM_GRACE,
    LOST_STREAM_POLL_SETTLE,
    OUTCOME_ONLY_NORMALIZATION_MODES,
    BufferSize,
    PacingProfile,
    get_available_buffer_sizes,
    output_pace,
    output_pacing_args,
    pacing_profile,
)
from music_assistant.controllers.streams.file_stream import (
    FILE_CODECS,
    MAX_FILL_SECONDS,
    MAX_MIXED_FILES_PER_PLAYER,
    FileKey,
    FileStream,
    FileStreams,
    declared_frames,
    is_connected,
    parse_range,
    player_hangs_up,
)
from music_assistant.controllers.streams.live_announcements import (
    LIVE_ANNOUNCEMENT_STREAM_PATH,
    LiveAnnouncementManager,
)
from music_assistant.controllers.streams.mixed_track import SMART_FADE_STRETCH, MixedTrack
from music_assistant.controllers.streams.smart_fades.helpers import SMART_CROSSFADE_DURATION
from music_assistant.controllers.streams.stream_sources import StreamSourceMode, UpgradeQuality
from music_assistant.helpers.api import api_command
from music_assistant.helpers.audio import (
    audio_source_head_start,
    calculate_content_length,
    create_streaming_wave_header,
    get_content_length,
    get_mime_type,
    pcm_container_bit_depth,
    realtime_pcm_pacer,
    store_content_length_in_cache,
)
from music_assistant.helpers.ffmpeg import (
    CACHE_ATTR_FFMPEG_VERSION,
    CACHE_ATTR_LIBSOXR_PRESENT,
    check_ffmpeg_version,
    get_ffmpeg_stream,
)
from music_assistant.helpers.ffmpeg import LOGGER as FFMPEG_LOGGER
from music_assistant.helpers.throttle_retry import (
    RequestPriority,
    request_priority,
    set_request_priority,
)
from music_assistant.helpers.util import (
    format_ip_for_url,
    get_ip_addresses,
    get_publish_ip_candidates,
    get_source_ip_for_target,
    sanitize_http_header_value,
)
from music_assistant.helpers.webserver import Webserver, redact_sensitive_headers
from music_assistant.models.core_controller import CoreController
from music_assistant.models.media_capabilities import AudioSourceMixin, AudioSourceRefusedError
from music_assistant.models.music_provider import MusicProvider, ProviderStreamLimitError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Iterator

    from music_assistant_models.config_entries import CoreConfig
    from music_assistant_models.player import PlayerMedia
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.controllers.player_queues.state import PlayerQueueData
    from music_assistant.controllers.players.audio_sources import AudioSourceSession
    from music_assistant.helpers.json import SerializableType
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player_protocol import PlayerProtocol


isfile = wrap(os.path.isfile)

# request-scoped key under which a per-item stream request records the queue item it resolved to
_REQUEST_QUEUE_ITEM_ID = "queue_item_id"


def _volume_normalization_preference_options() -> list[ConfigValueOption]:
    """Return the normalization modes that can be picked as a preference."""
    return [
        ConfigValueOption(mode.value)
        for mode in VolumeNormalizationMode
        if mode not in OUTCOME_ONLY_NORMALIZATION_MODES
    ]


def _audio_source_headers(source_name: str, output_format_str: str) -> dict[str, str]:
    """
    Return the response headers for a live audio source stream.

    Live sources are sender-paced, so they always advertise the realtime DLNA
    flags. ``icy-name`` is sanitized of every control character, not just
    newlines, because aiohttp rejects the rest as a header injection attempt.

    :param source_name: Name of the source as shown on the player it plays on.
    :param output_format_str: Output format to derive the content type from.
    """
    return {
        **DEFAULT_STREAM_HEADERS,
        "icy-name": sanitize_http_header_value(source_name),
        "contentFeatures.dlna.org": DLNA_CONTENT_FEATURES_REALTIME,
        "Content-Type": get_mime_type(output_format_str),
    }


async def _wav_passthrough_stream(
    audio_input: AsyncGenerator[bytes], output_format: AudioFormat
) -> AsyncGenerator[bytes]:
    """
    Yield a WAV header followed by raw PCM bytes from ``audio_input``.

    Closes ``audio_input`` when this generator is closed, so a provider waiting in
    its own finally to release a claim is not left until garbage collection - a
    reconnect would otherwise block on a claim nobody is holding on purpose.

    :param audio_input: The PCM stream to pass through.
    :param output_format: Format the WAV header should describe.
    """
    async with aclosing(audio_input):
        yield create_streaming_wave_header(output_format)
        async for chunk in audio_input:
            yield chunk


def _get_publish_addresses(
    bind_ip: str, configured_publish_ip: str | None, publish_candidates: tuple[str, ...]
) -> list[str]:
    """
    Return the addresses this host publishes on, best candidate first.

    :param bind_ip: The configured bind IP (a wildcard means all interfaces).
    :param configured_publish_ip: The explicitly configured publish IP, or None when auto.
    :param publish_candidates: Host addresses reachable from the local network, ranked.
    """
    if configured_publish_ip:
        # an explicitly configured address is the authoritative answer
        return [configured_publish_ip]
    if bind_ip and bind_ip not in WILDCARD_BIND_IPS:
        # only one interface is served, so no other address can be reached
        return [bind_ip]
    # auto-detected: keep the whole ranked list - publish_ip takes the best of them and
    # the network fingerprint watches all of them to spot an interface change
    return list(publish_candidates)


def _log_not_found(
    handler: Callable[[StreamsController, web.Request], Coroutine[Any, Any, web.StreamResponse]],
) -> Callable[[StreamsController, web.Request], Coroutine[Any, Any, web.StreamResponse]]:
    """Log at debug level why the decorated stream handler answers a request with a 404."""

    @wraps(handler)
    async def _handle(self: StreamsController, request: web.Request) -> web.StreamResponse:
        try:
            return await handler(self, request)
        except web.HTTPNotFound as err:
            self.logger.debug(
                "Refusing %s request to %s: %s", request.method, request.path, err.reason
            )
            raise

    return _handle


class AbortFlowStream(Exception):
    """Raised to end a flow response whose session rotated during its setup."""


# the probe route answers any origin: a browser on the local network calls it cross-origin
_INFO_CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
    "Access-Control-Max-Age": "86400",
}


@dataclass
class StreamServerInfo(DataClassDictMixin):
    """The address players are handed to fetch audio from, as it is in use right now."""

    base_url: str


class AudioSourceStream:
    """A live source selected for one raw PCM consumer, with its stream details resolved."""

    def __init__(
        self,
        streams: StreamsController,
        session: AudioSourceSession,
        provider: AudioSourceMixin,
        streamdetails: StreamDetails,
        playback_session_id: str,
        stream_session_id: str,
    ) -> None:
        """Initialize instance."""
        self.streamdetails = streamdetails
        self._streams = streams
        self._session = session
        self._provider = provider
        self._playback_session_id = playback_session_id
        self._stream_session_id = stream_session_id
        self._serving = False
        self._closed = False

    def stream(self, pcm_format: AudioFormat) -> AsyncGenerator[bytes]:
        """
        Stream the source as raw PCM, releasing it when the stream ends.

        :param pcm_format: The PCM format the consumer wants.
        """
        return self._streams._count_as_output_stream(self._iter_pcm(pcm_format))

    async def aclose(self) -> None:
        """Release the source, and take it off its player when it never streamed."""
        if self._closed:
            return
        self._closed = True
        await self._streams._close_audio_source(
            self._session,
            self._provider,
            self._playback_session_id,
            self._stream_session_id,
            served=self._serving,
        )

    async def _iter_pcm(self, pcm_format: AudioFormat) -> AsyncGenerator[bytes]:
        session = self._session
        players = self._streams.mass.players
        self._serving = True
        try:
            async for chunk in self._streams.audio.get_audio_source_stream(
                streamdetails=self.streamdetails,
                pcm_format=pcm_format,
                raise_on_error=False,
                display_name=players.get_audio_source_name(session.source, session.player_id),
                source_session=session,
                stream_session_id=self._stream_session_id,
            ):
                if (
                    players.get_audio_source_session(session.player_id) is not session
                    or session.playback_session_id != self._playback_session_id
                    or session.stream_session_id != self._stream_session_id
                ):
                    break
                yield chunk
        finally:
            await self.aclose()


class _LiveItemStreamEnd(NamedTuple):
    """A track that was paced through the live DSP stage and handed over in full."""

    session_id: str
    # the event loop time at which the player runs out of the track
    time: float
    queue_item_id: str
    # the length of the track's stream
    seconds: float


class StreamsController(CoreController):
    """Controller to stream audio to players."""

    domain: str = "streams"

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize instance."""
        super().__init__(mass)
        self._server = Webserver(self.logger, enable_dynamic_routes=True)
        self.register_dynamic_route = self._server.register_dynamic_route
        self.unregister_dynamic_route = self._server.unregister_dynamic_route
        self.manifest.name = "Streamserver"
        self.manifest.description = (
            "Music Assistant's core controller that is responsible for "
            "streaming audio to players on the local network."
        )
        self.manifest.icon = "cast-audio"
        self.announcement_renderer = AnnouncementRenderer()
        self.live_announcements = LiveAnnouncementManager(mass, self.logger)
        self._bind_ip: str = "0.0.0.0"  # noqa: S104 - listen on all interfaces by default
        self._base_url: str = ""
        self._configured_publish_ip: str | None = None
        # every address players may reach this host on, best candidate first; publish_ip is
        # the first of them and the network fingerprint watches the whole list for changes
        self._publish_addresses: list[str] = []
        # the network as it was at the previous setup, to spot a runtime change
        self._network_fingerprint: tuple[str, str, int, tuple[str, ...]] | None = None
        self.audio = StreamsAudio(mass)
        self.audio_processing = AudioProcessingManager(mass)
        self._audio_analysis = AudioAnalysisController(self)
        # Open per-item responses by queue, so a session rotation can abort the
        # stale ones: some players (Sonos) sit out their old stream before they
        # load the new session, and a response blocked in a write never notices
        # on its own that its session is gone
        self._open_item_streams: dict[str, list[tuple[str, web.Request]]] = {}
        # The tracks that players fetch as a file
        self._file_streams = FileStreams()
        # Per queue, the session and the items whose GET requests ended in it since the
        # player last asked for another item, which that next request checks
        self._ended_item_streams: dict[str, tuple[str, set[str]]] = {}
        # Per queue, the session and the items whose audio went out to a player in full in it
        self._items_served_to_end: dict[str, tuple[str, set[str]]] = {}
        # Per player, the path of the flow stream it got last and the bytes sent of it, which a
        # player that lost the connection asks to continue after
        self._flow_bytes_sent: dict[str, tuple[str, int]] = {}
        # Per queue, the last track paced through the live DSP stage and handed over in full
        self._live_item_stream_ends: dict[str, _LiveItemStreamEnd] = {}
        # Number of queue streams (single item or flow) actively serving a player right now,
        # counted for both entry points: the http routes and the raw-PCM get_stream helper.
        # Audio analysis reads this (via audio_analysis.playback_active) to yield CPU while a
        # queue stream is live. Announcements are a separate path that never runs analysis.
        self._active_output_streams = 0
        # owners (e.g. a plugin) that require flow mode for a queue, by queue id
        self._flow_mode_owners: dict[str, set[str]] = {}
        self._boundary_mix_owners: dict[str, set[str]] = {}

    @property
    def audio_analysis(self) -> AudioAnalysisController:
        """Return the AudioAnalysisController instance."""
        return self._audio_analysis

    def output_stream_active(self) -> bool:
        """Return whether a queue stream (single item or flow) is actively serving a player."""
        return self._active_output_streams > 0

    async def get_diagnostics(self) -> dict[str, SerializableType]:
        """Return diagnostics info for this controller to include in diagnostics reports."""
        return {
            "ffmpeg_version": get_global_cache_value(CACHE_ATTR_FFMPEG_VERSION),
            "libsoxr_support": get_global_cache_value(CACHE_ATTR_LIBSOXR_PRESENT),
            "active_output_streams": self._active_output_streams,
            "active_announcements": self.announcement_renderer.active_announcements,
            "active_announcement_renders": self.announcement_renderer.active_renders,
            "active_live_announcements": self.live_announcements.active_sessions,
            "publish_ip_configured": self._configured_publish_ip is not None,
        }

    @property
    def base_url(self) -> str:
        """Return the base_url for the streamserver."""
        return self._base_url

    @property
    def bind_ip(self) -> str:
        """Return the IP address this streamserver is bound to."""
        return self._bind_ip

    @api_command("streams/info", required_scope=Scope.CONFIG_CORE_READ)
    def get_streamserver_info(self) -> StreamServerInfo:
        """Return the address the streamserver is currently reachable on for players."""
        return StreamServerInfo(base_url=self.base_url)

    async def get_source_ip(self, target_ip: str | None = None) -> str | None:
        """
        Return a local, bindable source IP on the player-facing network.

        For callers that bind a socket or hand a local interface address to a helper
        process, so their traffic leaves on the network the players live on. The result
        is always an address of this host, never the advertised address, which may not
        exist here at all.

        Returns None when no single interface should be pinned, which the caller must
        read as "bind all interfaces and let the routing table decide".

        :param target_ip: IP address of the device the traffic is meant for. Omit it for
            a shared consumer that serves every player at once; such a caller can only be
            pinned by an explicitly configured bind IP.
        """
        if self._bind_ip and self._bind_ip not in WILDCARD_BIND_IPS:
            if target_ip and not _same_ip_family(self._bind_ip, target_ip):
                return None
            return self._bind_ip
        if not target_ip:
            return None
        return await get_source_ip_for_target(target_ip) or None

    def get_publish_ip(self, target_ip: str) -> str | None:
        """
        Return the address to advertise to the device at ``target_ip``, if one is configured.

        Only an explicitly configured publish IP is returned. An auto-detected one is a
        guess at this host's primary interface, which on a multi-homed host is not
        necessarily the network the players live on, so callers that can derive the
        address from the connection itself must prefer that over the guess.

        Returns None when no publish IP was configured, or when the configured one cannot
        apply to this device.

        :param target_ip: IP address of the device that would receive the address, used to
            reject an address of the wrong IP family.
        """
        if not self._configured_publish_ip:
            return None
        if not _same_ip_family(self._configured_publish_ip, target_ip):
            return None
        return self._configured_publish_ip

    @property
    def smart_fades_available(self) -> bool:
        """
        Return whether smart crossfade can be used on this server.

        Requires a large-enough audio buffer (at least balanced) and a loaded
        smart fades audio analysis provider.
        """
        buffer_size = BufferSize(
            self.mass.config.get_raw_core_config_value(
                self.domain, CONF_BUFFER_SIZE, CONF_BUFFER_SIZE_DEFAULT
            )
        )
        return (
            buffer_size != BufferSize.MINIMAL and self.audio_analysis.smart_fades_provider_available
        )

    def get_crossfade_mode(self, queue: PlayerQueue) -> CrossfadeMode:
        """
        Return the effective crossfade mode for a queue.

        Combines the per-play on/off toggle with the crossfade_mode setting and smart fades
        availability: smart when enabled, selected and available; standard when enabled but smart
        is not selected/available; disabled otherwise.
        """
        if not queue.crossfade_enabled:
            return CrossfadeMode.DISABLED
        # default to smart when this server can use it, else standard
        default_mode = (
            CrossfadeMode.SMART_CROSSFADE
            if self.smart_fades_available
            else CrossfadeMode.STANDARD_CROSSFADE
        )
        mode = self.mass.config.get_effective_player_queue_config_value(
            queue.queue_id, CONF_CROSSFADE_MODE, default_mode
        )
        if mode == CrossfadeMode.SMART_CROSSFADE and self.smart_fades_available:
            return CrossfadeMode.SMART_CROSSFADE
        return CrossfadeMode.STANDARD_CROSSFADE

    def source_normalizes_audio(self, streamdetails: StreamDetails) -> bool:
        """
        Return whether the item's own source already levelled this audio.

        Correcting a level the source set would mean normalizing twice, the second
        time against a measurement of its own output.

        :param streamdetails: Stream details of the item.
        """
        # plugin providers serve playable items too, and only a music provider
        # declares this (a plugin's live audio is handled by the media type)
        provider = self.mass.get_provider(streamdetails.provider)
        return isinstance(provider, MusicProvider) and provider.delivers_normalized_audio(
            streamdetails
        )

    def is_smart_fades_active(self, queue: PlayerQueue) -> bool:
        """Return whether the queue's effective crossfade mode is smart crossfade."""
        return self.get_crossfade_mode(queue) == CrossfadeMode.SMART_CROSSFADE

    def set_flow_mode_required(self, queue_id: str, owner: str, required: bool) -> None:
        """
        Require (or release) flow mode for a queue on behalf of an owner.

        A queue is streamed in flow mode while any owner requires it. Like the audio
        overlay, this takes effect at the next play start: a running player is never
        switched over.

        :param queue_id: Queue to require flow mode for.
        :param owner: Identifier of the requester, e.g. a provider instance id.
        :param required: True to require flow mode, False to release this owner's claim.
        """
        self._set_required(self._flow_mode_owners, queue_id, owner, required)

    def flow_mode_required(self, queue_id: str) -> bool:
        """
        Return whether any owner requires flow mode for the queue.

        :param queue_id: Queue to check.
        """
        return queue_id in self._flow_mode_owners

    def set_boundary_mix_required(self, queue_id: str, owner: str, required: bool) -> None:
        """
        Require (or release) that the queue's item boundaries are mixed, on behalf of an owner.

        A queue with items that declare a tail overlap needs them mixed into the next
        item. A player that plays gapless does that between its item streams; any other
        player is streamed in flow mode while an owner requires it, decided at each play
        start from the output protocol that start selects.

        :param queue_id: Queue whose boundaries must be mixed.
        :param owner: Identifier of the requester, e.g. a provider instance id.
        :param required: True to require it, False to release this owner's claim.
        """
        self._set_required(self._boundary_mix_owners, queue_id, owner, required)

    def boundary_mix_required(self, queue_id: str) -> bool:
        """
        Return whether any owner requires the queue's item boundaries to be mixed.

        :param queue_id: Queue to check.
        """
        return queue_id in self._boundary_mix_owners

    def flow_stream_blends_items(self, queue: PlayerQueue, start_queue_item: QueueItem) -> bool:
        """
        Return whether the flow stream of a queue blends the audio of its items.

        :param queue: The queue that plays.
        :param start_queue_item: The item the flow stream starts with.
        """
        crossfade_mode = (
            self.get_crossfade_mode(queue)
            if start_queue_item.media_type == MediaType.TRACK
            else CrossfadeMode.DISABLED
        )
        # a declared tail overlap is mixed like a crossfade, and a queue a plugin holds
        # in flow mode or has the boundaries mixed of is about to carry such items
        return (
            crossfade_mode != CrossfadeMode.DISABLED
            or self.flow_mode_required(queue.queue_id)
            or self.boundary_mix_required(queue.queue_id)
            or (
                start_queue_item.streamdetails is not None
                and start_queue_item.streamdetails.tail_overlap is not None
            )
        )

    def mixes_item_boundaries(self, queue_id: str) -> bool:
        """
        Return whether the server mixes the boundary between two items for the queue's player.

        True when the player streams in flow mode or plays gapless; a declared tail
        overlap only plays on such a player.

        :param queue_id: Queue to check.
        """
        player = self.mass.players.get_player(queue_id)
        return player is not None and (player.flow_mode or player.supports_gapless)

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return all Config Entries for this core module (if any)."""
        ip_addresses = await get_ip_addresses(include_ipv6=True)
        return (
            ConfigEntry(
                key=CONF_BUFFER_SIZE,
                type=ConfigEntryType.STRING,
                default_value=CONF_BUFFER_SIZE_DEFAULT,
                # Only offer presets the host's RAM can sustain (Balanced >= 4GB,
                # Maximum >= 7GB); see get_available_buffer_sizes.
                options=[ConfigValueOption(size.value) for size in get_available_buffer_sizes()],
                required=False,
                category="playback",
            ),
            ConfigEntry(
                key=CONF_VOLUME_NORMALIZATION_RADIO,
                type=ConfigEntryType.STRING,
                default_value=DEFAULT_VOLUME_NORMALIZATION_MODE,
                options=_volume_normalization_preference_options(),
                category="volume_normalization",
                advanced=True,
            ),
            ConfigEntry(
                key=CONF_VOLUME_NORMALIZATION_TRACKS,
                type=ConfigEntryType.STRING,
                default_value=DEFAULT_VOLUME_NORMALIZATION_MODE,
                options=_volume_normalization_preference_options(),
                category="volume_normalization",
                advanced=True,
            ),
            ConfigEntry(
                key=CONF_VOLUME_NORMALIZATION_FIXED_GAIN_RADIO,
                type=ConfigEntryType.FLOAT,
                range=(-20, 10),
                default_value=-6,
                category="volume_normalization",
                advanced=True,
            ),
            ConfigEntry(
                key=CONF_VOLUME_NORMALIZATION_FIXED_GAIN_TRACKS,
                type=ConfigEntryType.FLOAT,
                range=(-20, 10),
                default_value=-6,
                category="volume_normalization",
                advanced=True,
            ),
            CONF_ENTRY_VOLUME_NORMALIZATION_TARGET,
            ConfigEntry(
                key=CONF_ALLOW_CROSSFADE_SAME_ALBUM,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
                category="crossfade",
                advanced=True,
            ),
            ConfigEntry(
                key=CONF_STREAM_SOURCE_MODE,
                type=ConfigEntryType.STRING,
                default_value=StreamSourceMode.BEST_QUALITY,
                options=[ConfigValueOption(mode.value) for mode in StreamSourceMode],
                category="source_selection",
            ),
            ConfigEntry(
                key=CONF_UPGRADE_BELOW_QUALITY,
                type=ConfigEntryType.STRING,
                default_value=UpgradeQuality.OFF,
                options=[ConfigValueOption(quality.value) for quality in UpgradeQuality],
                category="source_selection",
            ),
            ConfigEntry(
                key=CONF_PUBLISH_IP,
                type=ConfigEntryType.STRING,
                default_value=CONF_VALUE_AUTO,
                required=False,
                category="generic",
                advanced=True,
                requires_reload=True,
                validate=_is_valid_publish_ip,
            ),
            ConfigEntry(
                key=CONF_BIND_PORT,
                type=ConfigEntryType.INTEGER,
                default_value=DEFAULT_PORT,
                category="generic",
                advanced=True,
                requires_reload=True,
            ),
            ConfigEntry(
                key=CONF_BIND_IP,
                type=ConfigEntryType.STRING,
                default_value=DEFAULT_HOST,
                options=[ConfigValueOption(x, title=x) for x in {DEFAULT_HOST, *ip_addresses}],
                category="generic",
                advanced=True,
                required=False,
                requires_reload=True,
            ),
            ConfigEntry(
                key=CONF_SMART_FADES_LOG_LEVEL,
                type=ConfigEntryType.STRING,
                options=CONF_ENTRY_LOG_LEVEL.options,
                default_value="GLOBAL",
                category="audio_analysis",
                advanced=True,
            ),
            ConfigEntry(
                key=CONF_BACKGROUND_SCAN_CONCURRENCY,
                type=ConfigEntryType.INTEGER,
                range=(1, 16),
                default_value=DEFAULT_BACKGROUND_SCAN_CONCURRENCY,
                category="audio_analysis",
            ),
        )

    async def setup(self, config: CoreConfig) -> None:
        """Async initialize of module."""
        # initialize the audio sub-controller (needs mass.streams to be set)
        self.audio.setup()
        self._audio_analysis.setup()
        self._setup_derived_loggers(config)
        # perform check for ffmpeg version
        await check_ffmpeg_version()
        # start the webserver
        self.publish_port = config.get_value(CONF_BIND_PORT, DEFAULT_PORT)
        configured_publish_ip = str(config.get_value(CONF_PUBLISH_IP) or CONF_VALUE_AUTO)
        self._configured_publish_ip = (
            None if configured_publish_ip == CONF_VALUE_AUTO else configured_publish_ip
        )
        raw_publish_ip = self.mass.config.get_raw_core_config_value(self.domain, CONF_PUBLISH_IP)
        if not _is_valid_publish_ip(raw_publish_ip):
            # config parsing already swapped the invalid stored value for auto; reset the
            # stored value too, so the setting reads back as auto and this warns only once
            self.logger.warning(
                "Published IP address %r in the network settings is not an IP address, "
                "resetting it to auto",
                raw_publish_ip,
            )
            self.mass.config.set_raw_core_config_value(
                self.domain, CONF_PUBLISH_IP, CONF_VALUE_AUTO
            )
        publish_candidates = await get_publish_ip_candidates(include_ipv6=True)
        bind_ip = str(config.get_value(CONF_BIND_IP))
        self._resolve_publish_state(bind_ip, publish_candidates)
        await self._server.setup(
            bind_ip=bind_ip,
            bind_port=cast("int", self.publish_port),
            static_routes=[
                (
                    "*",
                    "/flow/{session_id}/{queue_id}/{queue_item_id}/{player_id}.{fmt}",
                    self.serve_queue_flow_stream,
                ),
                (
                    "*",
                    "/single/{session_id}/{queue_id}/{queue_item_id}/{player_id}.{fmt}",
                    self.serve_queue_item_stream,
                ),
                (
                    "*",
                    "/single/{session_id}/{queue_id}/pos/{queue_index:\\d+}/{player_id}.{fmt}",
                    self.serve_queue_item_stream,
                ),
                (
                    "*",
                    "/source/{session_id}/{source_player_id}/{player_id}.{fmt}",
                    self.serve_audio_source_stream,
                ),
                ("*", "/announcement/{player_id}.{fmt}", self.serve_announcement_stream),
                (
                    "GET",
                    LIVE_ANNOUNCEMENT_STREAM_PATH,
                    self.live_announcements.serve_stream,
                ),
                ("GET", "/info", self._handle_info_request),
                ("OPTIONS", "/info", self._handle_info_preflight),
            ],
        )
        # adopt what the server actually bound to: a configured port of 0 is only resolved
        # by the OS at bind time and an unavailable bind IP falls back to all interfaces
        self.publish_port = cast("int", self._server.port)
        self._resolve_publish_state(self._server.bind_ip or DEFAULT_HOST, publish_candidates)
        # print a big fat message in the log where the streamserver is running
        # because this is a common source of issues for people with more complex setups
        self.logger.log(
            logging.INFO if self.mass.config.onboard_done else logging.WARNING,
            "\n\n################################################################################\n"
            "Started streamserver on %s:%s\n"
            "This is the IP address that is communicated to players.\n"
            "If this is incorrect, audio will not play!\n"
            "See the documentation for how to configure the publish IP for the Streamserver\n"
            "in Settings --> System --> Network\n"
            "################################################################################\n",
            self.publish_ip,
            self.publish_port,
        )
        await self._reload_network_dependent_providers()

    async def post_setup(self) -> None:
        """Handle logic after all core controllers have been set up."""
        # the music library migrations have moved any legacy analysis rows over by now
        await self._audio_analysis.setup_database()
        # the inbound half of a live announcement rides on the webserver: it is the only
        # one of the two servers that authenticates (and that browsers reach over https)
        self.live_announcements.setup()

    async def close(self) -> None:
        """Cleanup on exit."""
        self.audio.close()
        await self._audio_analysis.close()
        await self.live_announcements.close()
        await self._server.close()

    async def update_config(self, config: CoreConfig, changed_keys: set[str]) -> None:
        """Handle logic when the config is updated."""
        await super().update_config(config, changed_keys)
        if changed_keys & {f"values/{CONF_SMART_FADES_LOG_LEVEL}", f"values/{CONF_LOG_LEVEL}"}:
            self._setup_derived_loggers(config)

    async def resolve_stream_url(
        self, player_id: str, media: PlayerMedia, queue_index: int | None = None
    ) -> str:
        """
        Resolve the stream URL for the given PlayerMedia.

        :param player_id: The (protocol) player ID requesting the stream.
        :param media: The PlayerMedia object for which to resolve the stream URL.
        :param queue_index: Address the queue item by this queue position instead of its id,
            for a player that plays out of a cached copy of the queue: the URL then plays
            whatever the queue holds at that position when the player fetches it.
        :return: The resolved stream URL as a string.
        """
        if media.media_type == MediaType.ANNOUNCEMENT:
            return media.uri
        protocol_player = self.mass.players.get_output_protocol(player_id)
        if media.media_type == MediaType.FLOW_STREAM:
            if (
                protocol_player is not None
                and media.source_id
                and (source_player := self.mass.players.get_player(media.source_id))
                and (source_protocol := source_player.own_protocol) is not None
                and (url := source_protocol.get_shared_stream_url(media, protocol_player))
            ):
                # a member of a group that renders one stream for all its members fetches
                # that stream in the codec of the protocol that plays it
                return url
            return media.uri
        if protocol_player is not None:
            # a position-based url plays whatever the queue holds there once it is fetched,
            # so it is not tied to the station of the item there now
            station_is_lossy = queue_index is None and self._station_is_lossy(media)
            output_codec = protocol_player.output_codec_for(media.media_type, station_is_lossy)
        else:
            output_codec = ContentType.FLAC
        fmt = output_codec.value
        # handle raw pcm without exact format specifiers
        if output_codec.is_pcm() and ";" not in fmt:
            fmt += f";codec=pcm;rate={44100};bitrate={16};channels={2}"
        if media.media_type == MediaType.AUDIO_SOURCE and not media.queue_item_id:
            # a source playing on a player, rather than an item in a queue
            if not media.source_id or not media.queue_session_id:
                raise InvalidDataError("Can not resolve stream URL: Invalid PlayerMedia data")
            return (
                f"{self.base_url}/source/{media.queue_session_id}"
                f"/{media.source_id}/{player_id}.{fmt}"
            )
        session_id = media.queue_session_id
        queue_item_id = media.queue_item_id
        if not session_id or not queue_item_id:
            raise InvalidDataError("Can not resolve stream URL: Invalid PlayerMedia data")
        queue_id = media.source_id
        queue = self.mass.player_queues.get(queue_id) if queue_id else None
        crossfade_needs_flow_mode = (
            # crossfade only applies to tracks; if the queue has it enabled but the player(protocol)
            # does not support gapless playback, we need to enforce flow mode
            media.media_type == MediaType.TRACK
            and queue is not None
            and queue.crossfade_enabled
            and protocol_player
            and not protocol_player.supports_feature(PlayerFeature.GAPLESS_PLAYBACK)
        )
        # the audio overlay is mixed into the queue's continuous (flow) stream;
        # per-item requests would restart the overlay at every track boundary
        overlay_needs_flow_mode = queue is not None and overlay_active(queue)
        # Determine flow_mode based on the actual player's capabilities.
        # This is done here (just-in-time) because the player's protocol determines this
        flow_mode = (
            protocol_player is not None
            and (
                protocol_player.flow_mode
                or crossfade_needs_flow_mode
                or overlay_needs_flow_mode
                or (queue_id is not None and self._needs_flow_mode(queue_id, protocol_player))
            )
            and media.media_type not in (MediaType.RADIO, MediaType.AUDIO_SOURCE)
        )
        if queue_index is not None and not flow_mode:
            return (
                f"{self.base_url}/single/{session_id}/{queue_id}/pos/{queue_index}"
                f"/{player_id}.{fmt}"
            )
        base_path = "flow" if flow_mode else "single"
        return (
            f"{self.base_url}/{base_path}/{session_id}/{queue_id}/{queue_item_id}/{player_id}.{fmt}"
        )

    def close_superseded_item_streams(self, queue_id: str, current_session_id: str | None) -> None:
        """
        Abort open per-item responses of sessions the queue has moved past.

        :param queue_id: The queue whose open responses to check.
        :param current_session_id: The session that owns playback now; every open
            response of another session is aborted.
        """
        for session_id, request in list(self._open_item_streams.get(queue_id) or []):
            if session_id == current_session_id:
                continue
            # aborted rather than closed: a graceful close waits for the very send
            # buffer the player stopped reading, which is what kept this alive
            if (transport := request.transport) is not None:
                transport.abort()

    def requested_item_ids(self, queue_id: str, session_id: str) -> set[str]:
        """
        Return the ids of the queue items that players have an open GET request for.

        A requested item can still be waiting for its first audio.

        :param queue_id: The queue whose stream requests to look at.
        :param session_id: The playback session the requests must belong to.
        """
        return self._requested_item_ids(queue_id, session_id)

    def served_to_end(self, queue_id: str, session_id: str, queue_item_id: str) -> bool:
        """
        Return whether all of the audio of a queue item went out to a player in a playback session.

        :param queue_id: The queue the item belongs to.
        :param session_id: The playback session the item was streamed in.
        :param queue_item_id: The queue item.
        """
        record = self._items_served_to_end.get(queue_id)
        return record is not None and record[0] == session_id and queue_item_id in record[1]

    def restart_lost_stream(self, stream_url: str) -> bool:
        """
        Restart the queue of a stream a player gave up on, at the position that plays now.

        For a player that reports a playback error on a stream it was playing. Only the flow
        stream of the queue's current session restarts, within the queue's restart limit.

        :param stream_url: The URL of the stream the player gave up on.
        :return: Whether the queue restarts.
        """
        flow_url_prefix = f"{self.base_url}/flow/"
        if not stream_url.startswith(flow_url_prefix):
            return False
        # <session_id>/<queue_id>/<queue_item_id>/<player_id>.<fmt>
        url_parts = stream_url.removeprefix(flow_url_prefix).split("/")
        if len(url_parts) != 4:
            return False
        session_id, queue_id = url_parts[:2]
        return self.mass.player_queues.restart_lost_flow_stream(queue_id, session_id)

    def serves_as_file(
        self, player: PlayerProtocol, queue_item: QueueItem, output_codec: ContentType
    ) -> bool:
        """
        Return whether the single item stream of a queue item is served to a player as a file.

        A file has a declared length and answers requests for a part of it, so the player
        can pause, resume and seek by itself.

        :param player: The player that fetches the stream.
        :param queue_item: The queue item the stream carries.
        :param output_codec: The codec the stream is encoded in for the player.
        """
        if not (
            player.fetches_files
            and output_codec in FILE_CODECS
            and queue_item.media_type == MediaType.TRACK
            and queue_item.duration
            and queue_item.extra_attributes.get("playback_speed", 1.0) == 1.0
            and (queue := self.mass.player_queues.get(queue_item.queue_id))
        ):
            return False
        # an overlay is mixed into the stream as it plays, and is made only once
        if overlay_mixed_in(queue, queue_item, flow_mode=False):
            return False
        # a track that comes around again while its file is kept would get that file again,
        # with the mixes of the play before in it
        returns_soon = queue.repeat_mode == RepeatMode.ONE or (
            queue.repeat_mode == RepeatMode.ALL and queue.items <= MAX_MIXED_FILES_PER_PLAYER
        )
        if returns_soon and (
            self.get_crossfade_mode(queue) != CrossfadeMode.DISABLED
            or self.audio.fade_into_pending(queue.queue_id, queue_item.queue_item_id)
        ):
            return False
        # a file with a mix ends where the mix takes over, short of the size it declared
        if player.requires_complete_files and (
            self.audio.fade_into_pending(queue.queue_id, queue_item.queue_item_id)
            or (
                PlayerFeature.GAPLESS_PLAYBACK in player.supported_features
                and self.get_crossfade_mode(queue) != CrossfadeMode.DISABLED
            )
        ):
            return False
        streamdetails = queue_item.streamdetails
        return streamdetails is None or (
            streamdetails.allow_seek
            and not streamdetails.fade_in
            and streamdetails.tail_overlap is None
        )

    def stream_url_serves_as_file(self, stream_url: str) -> bool:
        """
        Return whether a stream URL that is handed to a player is answered as a file.

        :param stream_url: A URL from `resolve_stream_url`.
        """
        single_url_prefix = f"{self.base_url}/single/"
        if not stream_url.startswith(single_url_prefix):
            return False
        # <session_id>/<queue_id>/<queue_item_id>/<player_id>.<fmt>, or with the item named
        # by its position in the queue: <session_id>/<queue_id>/pos/<index>/<player_id>.<fmt>
        url_parts = stream_url.removeprefix(single_url_prefix).split("/")
        item: str | int
        if len(url_parts) == 4:
            item = url_parts[2]
        elif len(url_parts) == 5 and url_parts[2] == "pos" and url_parts[3].isdecimal():
            item = int(url_parts[3])
        else:
            return False
        player_id, _, fmt = url_parts[-1].partition(".")
        player = self.mass.players.get_output_protocol(player_id)
        queue_item = self.mass.player_queues.get_item(url_parts[1], item)
        if player is None or queue_item is None:
            return False
        return self.serves_as_file(player, queue_item, ContentType.try_parse(fmt))

    def release_file_streams(self, queue_id: str, current_session_id: str | None) -> None:
        """
        Release the files that players fetched of tracks in sessions the queue has moved past.

        :param queue_id: The queue whose files to release.
        :param current_session_id: The session that owns playback now, if any.
        """
        self._file_streams.release(queue_id, current_session_id)

    @_log_not_found
    async def serve_queue_item_stream(self, request: web.Request) -> web.StreamResponse:  # noqa: C901, PLR0912, PLR0915
        """Stream single queueitem audio to a player."""
        self._log_request(request)
        # what a stream request asks of a provider is playback
        set_request_priority(RequestPriority.HIGH)
        queue_id = request.match_info["queue_id"]
        player_id = request.match_info["player_id"]
        if not (queue := self.mass.player_queues.get(queue_id)):
            raise web.HTTPNotFound(reason=f"Unknown Queue: {queue_id}")
        session_id = request.match_info["session_id"]
        pq_data = self.mass.player_queues.queue_data(queue.queue_id)
        if pq_data.session_id is None or session_id != pq_data.session_id:
            raise web.HTTPNotFound(reason=f"Unknown (or invalid) session: {session_id}")
        if not (player := self.mass.players.get_output_protocol(player_id)):
            raise web.HTTPNotFound(reason=f"Unknown Player: {player_id}")
        if (queue_index := request.match_info.get("queue_index")) is not None:
            # the player plays out of a cached copy of the queue and addresses its items by
            # position, so it gets whatever the queue holds there now, not what it cached there
            queue_item = self.mass.player_queues.get_item(queue_id, int(queue_index))
            if not queue_item:
                raise web.HTTPNotFound(reason=f"No queue item at position {queue_index}")
            if request.method == "GET":
                player.on_queue_position_served(int(queue_index), queue_item.queue_item_id)
        else:
            queue_item_id = request.match_info["queue_item_id"]
            queue_item = self.mass.player_queues.get_item(queue_id, queue_item_id)
            if not queue_item:
                raise web.HTTPNotFound(reason=f"Unknown Queue item: {queue_item_id}")
        queue_item_id = queue_item.queue_item_id
        # the sweeps over open requests read the item from here, however the URL named it
        request[_REQUEST_QUEUE_ITEM_ID] = queue_item_id

        is_audio_source = (
            queue_item.media_item is not None
            and queue_item.media_item.media_type == MediaType.AUDIO_SOURCE
        )

        # HEAD probes for AudioSource items return a minimal response without
        # touching the plugin. on_source_selected is the lifecycle hook that
        # claims ownership and fires off transfer/handoff side effects (stop
        # the previous player, redirect on disallowed switch, etc.), and a
        # renderer probing with HEAD before GET should not trigger any of
        # that. The actual GET request goes through the full hook chain.
        if request.method != "GET" and is_audio_source:
            # Validate the AudioSource provider still exists before advertising the
            # source. Many DLNA renderers cache HEAD responses; returning 200
            # for a URI whose provider has been unloaded would lie to the
            # renderer and the follow-up GET would fail unrecoverably.
            assert queue_item.media_item is not None
            if not isinstance(
                self.mass.get_provider(queue_item.media_item.provider), AudioSourceMixin
            ):
                raise web.HTTPNotFound(
                    reason=f"AudioSource provider {queue_item.media_item.provider} unavailable"
                )
            # For PCM-fmt URLs, advertise audio/wav in HEAD: most DLNA renderers
            # key off the HEAD Content-Type to pick a decoder and do not handle
            # raw PCM (application/octet-stream). The actual GET response will
            # still wrap the bytes into a WAV container if needed via the same
            # mime-type translation downstream.
            head_fmt = request.match_info["fmt"]
            if ContentType.try_parse(head_fmt).is_pcm():
                head_fmt = ContentType.WAV.value
            headers = {
                **DEFAULT_STREAM_HEADERS,
                "icy-name": sanitize_http_header_value(queue_item.name),
                "contentFeatures.dlna.org": DLNA_CONTENT_FEATURES_REALTIME,
                "Content-Type": get_mime_type(head_fmt),
            }
            resp = web.StreamResponse(status=200, reason="OK", headers=headers)
            await resp.prepare(request)
            return resp

        # Fire on_source_selected hook for every AudioSource GET — this is the
        # single point where exclusive plugin sources claim ownership. Firing
        # unconditionally (regardless of whether streamdetails are cached from
        # a previous request) means a disconnect/reconnect for the same queue
        # item re-claims the lock with a fresh session id, instead of streaming
        # against the stale ownership of the prior request.
        # Source identity comes from queue_item.media_item because streamdetails
        # may not exist yet on the first request.
        # stream_session_id is a fresh per-request token threaded through to
        # on_source_unselected so the provider can distinguish a stale
        # teardown (e.g. a same-queue reconnect's first request completing
        # AFTER its replacement has already started streaming) from the
        # currently active session's real teardown.
        audio_source_provider: AudioSourceMixin | None = None
        audio_source_id: str | None = None
        stream_session_id = uuid4().hex
        # registered before any await below: a session rotation mid-setup must be
        # able to abort this response too, or a stale request keeps its connection
        # open (gating some players' cutover) until the player times it out
        stream_entry = (session_id, request)
        self._open_item_streams.setdefault(queue_id, []).append(stream_entry)
        # the player decided to play this item, so its queue keeps the item's audio from
        # here on, also when a queue change during the setup below makes another item next
        end_item_claim = (
            self.audio.claim_item(
                queue_item, session_id, f"request of {player.display_name} for {queue_item.name}"
            )
            if request.method == "GET"
            else None
        )
        try:
            if pq_data.session_id != session_id:
                # rotated between the validation above and the registration: the
                # sweep may already have run, so nothing else catches this one
                raise web.HTTPNotFound(reason=f"Unknown (or invalid) session: {session_id}")
            if request.method == "GET":
                # a track the player gave up on may still fill a source that holds the stream
                # slot this request needs; this request counts as open, so asking for a track
                # again keeps its source
                await self._release_abandoned_item_sources(queue_id, session_id, pq_data)
            if (
                is_audio_source
                and queue_item.media_item is not None
                and (prov := self.mass.get_provider(queue_item.media_item.provider))
                and isinstance(prov, AudioSourceMixin)
            ):
                audio_source_id = queue_item.media_item.item_id
                # Wire the provider into the finally block BEFORE awaiting the
                # hook: if the provider partially mutates state (claims the lock,
                # records the session id) and then raises a non-RuntimeError
                # exception (buggy plugin, asyncio.CancelledError, etc.), the
                # finally must still fire on_source_unselected so the lock gets
                # released. The provider's session-id guard makes a spurious
                # release a no-op if the lock was never actually claimed.
                audio_source_provider = prov
                try:
                    await prov.on_source_selected(
                        audio_source_id, player_id, queue_id, stream_session_id
                    )
                except RuntimeError as err:
                    # Provider intentionally aborts the original request (e.g.
                    # allow_player_switch=False has just redirected play_media to
                    # the configured target). Surface as 404 so the disallowed
                    # player drops the connection cleanly instead of treating an
                    # uncaught 500 as transient and retrying. The provider
                    # contract requires raising BEFORE claiming, so this is a
                    # clean abort — but we still let the finally run, where the
                    # session-id guard makes the unselect a no-op.
                    self.logger.info(
                        "AudioSource %s aborted stream for player %s: %s",
                        audio_source_id,
                        player_id,
                        err,
                    )
                    raise web.HTTPNotFound(reason=str(err))
            if not queue_item.streamdetails:
                try:
                    queue_item.streamdetails = await self.audio.get_stream_details(
                        queue_item=queue_item
                    )
                except Exception as e:  # noqa: BLE001 - provider code, any failure is answered as not found
                    self.logger.error(
                        "Failed to get streamdetails for QueueItem %s: %s", queue_item_id, e
                    )
                    # a source capacity miss or a provider asking us to back off is
                    # transient, the item itself is fine.
                    # neither is a HEAD probe a playback attempt: renderers probe
                    # speculatively (Sonos at every track boundary), so one transient
                    # error there must not condemn an item the following GET can play
                    if request.method == "GET" and not isinstance(
                        e,
                        (
                            ProviderStreamLimitError,
                            ResourceTemporarilyUnavailable,
                            RetriesExhausted,
                        ),
                    ):
                        queue_item.available = False
                    raise web.HTTPNotFound(
                        reason=f"No streamdetails for Queue item: {queue_item_id}"
                    )

            standard_crossfade_duration = self.mass.config.get_raw_core_config_value(
                CONF_PLAYER_QUEUES, CONF_CROSSFADE_DURATION, 8
            )
            crossfade_mode = self._select_item_crossfade_mode(queue, queue_item, player)
            # the item before may have mixed (or be mixing) a fade into this one,
            # which only the smart fade stream plays
            fade_in_pending = self.audio.fade_into_pending(queue_id, queue_item.queue_item_id)

            mix_overlay = overlay_mixed_in(queue, queue_item, flow_mode=False)
            # a file keeps the pace of its own head start, so it gets no live DSP stage
            dsp_stage = not self.serves_as_file(
                player, queue_item, ContentType.try_parse(request.match_info["fmt"])
            )
            # pick output format based on the streamdetails and player capabilities
            pcm_format = await self.audio.select_pcm_format(
                player=player,
                streamdetails=queue_item.streamdetails,
                crossfade_enabled=crossfade_mode != CrossfadeMode.DISABLED or fade_in_pending,
                overlay_active=mix_overlay,
                dsp_stage=dsp_stage,
            )
            output_format = await self.audio.get_output_format(
                output_format_str=request.match_info["fmt"],
                player=player,
                content_sample_rate=pcm_format.sample_rate,
                content_bit_depth=pcm_format.bit_depth,
                media_type=queue_item.media_type,
                source_bit_depth=bit_depth_of_source(queue_item.streamdetails),
            )

            # prepare request, add some DLNA/UPNP compatible headers
            # icy-name is sanitized (all control chars, not just newlines) to avoid a
            # "Potential header injection attack" ValueError by aiohttp
            # see https://github.com/music-assistant/support/issues/4913
            # and https://github.com/music-assistant/support/issues/5791
            # use realtime DLNA flags for radio (sender-paced) since the source delivers slowly
            dlna_features = (
                DLNA_CONTENT_FEATURES_REALTIME
                if queue_item.media_type != MediaType.TRACK
                else DLNA_CONTENT_FEATURES
            )
            # a radio or live item carries its titles in the stream for a player that shows them
            icy = (
                self._icy_framing(request, lambda: queue_item, full=False)
                if player.shows_stream_titles
                and queue_item.media_type in (MediaType.RADIO, MediaType.AUDIO_SOURCE)
                else None
            )
            headers = {
                **DEFAULT_STREAM_HEADERS,
                **(icy.headers if icy else {}),
                "icy-name": sanitize_http_header_value(queue_item.name),
                "contentFeatures.dlna.org": dlna_features,
                "Content-Type": get_mime_type(output_format.output_format_str),
            }

            if self.serves_as_file(player, queue_item, output_format.content_type):
                return await self._serve_file(
                    request,
                    queue,
                    queue_item,
                    player,
                    pcm_format,
                    output_format,
                    headers,
                    crossfade_mode
                    if crossfade_mode != CrossfadeMode.DISABLED or fade_in_pending
                    else None,
                    standard_crossfade_duration,
                )

            resp = web.StreamResponse(status=200, reason="OK", headers=headers)
            resp.content_type = get_mime_type(output_format.output_format_str)
            if player.requires_content_length and not queue_item.duration:
                # just set an insane high content length to make sure the player keeps playing
                resp.content_length = calculate_content_length(output_format, 12 * 3600)
            elif player.requires_content_length and queue_item.duration:
                # estimate content length based on effective duration
                # account for seek position (e.g., crossfade from previous track)
                seek_pos = queue_item.streamdetails.seek_position if queue_item.streamdetails else 0
                effective_duration = max(queue_item.duration - seek_pos, 1)
                # use cached actual bytes-per-second if available (from a previous stream)
                resp.content_length = await get_content_length(
                    self.mass, queue_item.uri, output_format, effective_duration
                )

            await resp.prepare(request)

            # return early if this is not a GET request
            if request.method != "GET":
                return resp

            self._update_audio_processing_context(
                queue=queue,
                queue_item=queue_item,
                pcm_format=pcm_format,
                overlay_enabled=mix_overlay,
                session_id=session_id,
            )

            # a player that gives up while its audio is still being prepared closes its
            # connection, which nothing below would notice before a source got opened for it
            def _player_connected() -> bool:
                return request.transport is not None

            if crossfade_mode != CrossfadeMode.DISABLED or fade_in_pending:
                # crossfade is enabled (or a fade into this item waits), use special
                # crossfaded single item stream where the crossfade of the next track is
                # present in the stream of a single track. This only works if the player
                # supports gapless playback!
                audio_input = self.audio.get_queue_item_stream_with_smartfade(
                    player=player,
                    queue_item=queue_item,
                    pcm_format=pcm_format,
                    crossfade_mode=crossfade_mode,
                    standard_crossfade_duration=standard_crossfade_duration,
                    session_id=session_id,
                    consumer_connected=_player_connected,
                    player_id=player_id,
                )
            else:
                # no crossfade, just a regular single item stream
                audio_input = self.audio.get_queue_item_stream(
                    queue_item=queue_item,
                    pcm_format=pcm_format,
                    seek_position=int(queue_item.streamdetails.seek_position),
                    playback_speed=cast(
                        "float", queue_item.extra_attributes.get("playback_speed", 1.0)
                    ),
                    session_id=session_id,
                    consumer_connected=_player_connected,
                )
            if mix_overlay:
                audio_input = self.audio.get_overlay_mixed_stream(queue, audio_input, pcm_format)
            # stream the audio
            # this final ffmpeg process in the chain converts raw lossless PCM into
            # the desired output format for the player including any player specific
            # filter params such as channels mixing, DSP, resampling and, only if
            # needed, encoding to lossy formats
            get_output_plan = partial(
                self.audio.get_player_output_plan,
                protocol_id=player.protocol_id,
                input_format=pcm_format,
                output_format=output_format,
                shared_player_ids=player.group_members,
                queue_id=queue_id,
                session_id=session_id,
                queue_item_id=queue_item.queue_item_id,
            )
            output_plan = get_output_plan()
            filter_params = output_plan.filter_params
            # Fast path for live AudioSource: when the player accepts WAV at the
            # source's exact PCM rate/depth/channels and no filters apply, we
            # skip the encode ffmpeg entirely and just stream a WAV header
            # followed by the raw PCM bytes — saves an ffmpeg process and the
            # latency of its internal buffer on every realtime stream.
            audio_bytes: AsyncGenerator[bytes]
            if (
                queue_item.media_type == MediaType.AUDIO_SOURCE
                and output_format.content_type == ContentType.WAV
                and not filter_params
                and output_format.sample_rate == pcm_format.sample_rate
                and output_format.bit_depth == pcm_format.bit_depth
                and output_format.channels == pcm_format.channels
            ):
                audio_bytes = _wav_passthrough_stream(audio_input, output_format)
            else:
                staged_input, filter_params = self.audio.get_live_dsp_stream(
                    audio_input,
                    output_plan,
                    get_output_plan,
                    None
                    if queue_item.media_type == MediaType.AUDIO_SOURCE
                    else (queue_id, session_id, queue_item.queue_item_id),
                    heard_at=partial(
                        self._heard_at, player, (queue_id, session_id, queue_item.queue_item_id)
                    ),
                )
                profile = pacing_profile(
                    queue_item.media_type, queue_item.streamdetails.is_realtime
                )
                pacing: PacingProfile | None = profile
                if (
                    queue_item.media_type != MediaType.AUDIO_SOURCE
                    and not queue_item.streamdetails.is_realtime
                    and staged_input is not audio_input
                ):
                    staged_input = self._pace_live_item_stream(
                        staged_input,
                        pcm_format,
                        queue_id,
                        session_id,
                        queue_item.queue_item_id,
                        profile,
                    )
                    pacing = None
                audio_input = staged_input
                audio_bytes = get_ffmpeg_stream(
                    audio_input=audio_input,
                    input_format=pcm_format,
                    output_format=output_format,
                    filter_params=filter_params,
                    extra_input_args=output_pacing_args(pacing) if pacing else [],
                )
            first_chunk_received = False
            bytes_sent = 0
            stream_completed = False
            stream_failure: AudioError | None = None
            # Mark this player as actively streaming so audio analysis yields CPU to playback
            # for the duration of the transfer (see audio_analysis.playback_active).
            self._active_output_streams += 1
            try:
                # aclosing guarantees the generator (and thus the ffmpeg process chain
                # behind it) is torn down immediately when the player disconnects
                # mid-stream, instead of lingering until garbage collection finalizes
                # the abandoned generator.
                async with aclosing(audio_bytes):
                    async for chunk in audio_bytes:
                        if pq_data.session_id != session_id:
                            # playback moved on (or stopped) while this response was open;
                            # the flow path checks the same thing per chunk
                            self.logger.debug(
                                "Ending stream for %s: session %s is no longer current",
                                queue_item.name,
                                session_id,
                            )
                            break
                        try:
                            for part in icy.frame(chunk) if icy else (chunk,):
                                await resp.write(part)
                            bytes_sent += len(chunk)
                            if not first_chunk_received:
                                first_chunk_received = True
                                # inform the queue that the track is now loaded in the buffer
                                # so for example the next track can be enqueued
                                self.mass.player_queues.track_loaded_in_buffer(
                                    queue_item.queue_id, queue_item.queue_item_id
                                )
                        except (BrokenPipeError, ConnectionResetError, ConnectionError) as err:
                            if pq_data.session_id != session_id:
                                # deliberately aborted: playback moved on and the stale
                                # response was closed under the player
                                self.logger.debug(
                                    "Ending stream for %s: session %s is no longer current",
                                    queue_item.name,
                                    session_id,
                                )
                            elif (
                                first_chunk_received
                                and not (player.player and player.player.stop_called)
                                and queue_item.streamdetails.duration  # ignore for radio streams
                            ):
                                # Player disconnected (unexpected) after receiving at least
                                # some data. This could indicate buffering issues, network
                                # problems, or player-specific issues.
                                self.logger.warning(
                                    "Player %s disconnected prematurely from stream for %s (%s) - "
                                    "error: %s, sent %d bytes, content_length=%s",
                                    queue.display_name,
                                    queue_item.name,
                                    queue_item.uri,
                                    err.__class__.__name__,
                                    bytes_sent,
                                    resp.content_length,
                                )
                            break
                    else:
                        stream_completed = True
            except AudioError as err:
                # the response is already being written: raising answers one that is
                # long gone, which aiohttp logs as two unhandled tracebacks. Whose
                # failure it is stays with the layer that knows, which has already
                # flagged the item when the audio was this item's own.
                stream_failure = err
            finally:
                self._active_output_streams -= 1
            if (
                first_chunk_received
                and not stream_completed
                and queue_item.media_type in (MediaType.RADIO, MediaType.AUDIO_SOURCE)
            ):
                # a radio or live item never ends by itself
                self._watch_lost_stream(
                    request, pq_data, session_id, player, queue_item.queue_item_id
                )
            if (
                stream_completed
                and first_chunk_received
                and not queue_item.streamdetails.stream_error
            ):
                self._mark_served_to_end(queue_id, session_id, queue_item_id)
            if stream_failure is not None or queue_item.streamdetails.stream_error:
                # every stage in between replaces the message with one of its own, so
                # the reason worth reporting is the one at the bottom of the chain
                self.logger.error(
                    "Error streaming QueueItem %s (%s) to %s: %s",
                    queue_item.name,
                    queue_item.uri,
                    queue.display_name,
                    _root_cause(stream_failure) if stream_failure else "see the preceding log",
                )
                # the body stops short of an announced content length, and aiohttp
                # relays the 'Connection: close' we advertise without applying it -
                # so the player waits out a stream that already ended (as the flow route)
                resp.force_close()
            elif (
                stream_completed
                and bytes_sent > 0
                and queue_item.streamdetails
                and queue_item.streamdetails.seconds_streamed
                and queue_item.duration
            ):
                # cache the actual encoded bytes-per-second for this URI + output format
                # so future content_length estimates are near-exact. Only a stream that ran
                # to its end measures that: one the player left early counts the bytes it
                # got against the audio already read ahead of them, which announces the
                # next play too short and cuts it off.
                self.mass.create_task(
                    store_content_length_in_cache(
                        self.mass,
                        queue_item.uri,
                        output_format,
                        bytes_sent,
                        queue_item.streamdetails.seconds_streamed,
                    )
                )
            return resp
        finally:
            if end_item_claim is not None:
                end_item_claim()
            # read while this request is still registered: only what the player asked for
            # after it tells whether the player moved on from this track
            newer_item_ids = self._requested_item_ids(queue_id, session_id, after=stream_entry)
            if entries := self._open_item_streams.get(queue_id):
                with suppress(ValueError):
                    entries.remove(stream_entry)
                if not entries:
                    del self._open_item_streams[queue_id]
            if request.method == "GET" and pq_data.session_id == session_id:
                # a request for another track that only comes in later is not open yet to
                # count as newer here, so it finds this one in the record instead
                self._ended_item_ids(queue_id, session_id).add(queue_item_id)
                if newer_item_ids and queue_item_id not in self._requested_item_ids(
                    queue_id, session_id
                ):
                    # the player asked for another track after this one and nothing streams
                    # this one any more: if its source still fills, the player gave up on it
                    # and the newer request may wait for its stream slot. Released in the
                    # background, so a failing release cannot skip the source teardown below
                    self.mass.create_task(
                        self.mass.player_queues.release_failed_item_source(queue_id, queue_item_id),
                        task_name=f"release_dropped_item_source_{queue_id}",
                    )
            # Paired with on_source_selected — fires regardless of how streaming
            # ended (normal completion, client disconnect, exception). Lets
            # NAMED_PIPE plugins release ownership without depending on an
            # external session event. The stream_session_id is the same token
            # passed to on_source_selected; the provider must reject the
            # callback if it does not match the currently stored active
            # session (otherwise a stale teardown from a superseded same-queue
            # request would clear the live claim of its replacement).
            if audio_source_provider is not None and audio_source_id is not None:
                # Provider teardown failures must not break the response cycle
                # (we're already in finally for a stream that ended one way or
                # another), but they MUST surface in logs — otherwise a buggy
                # plugin leaks _in_use_by_queue forever and there is no trail.
                try:
                    await audio_source_provider.on_source_unselected(
                        audio_source_id, queue_id, stream_session_id
                    )
                except Exception:
                    self.logger.warning(
                        "on_source_unselected raised for provider %s source %s queue %s",
                        audio_source_provider.instance_id,
                        audio_source_id,
                        queue_id,
                        exc_info=True,
                    )

    async def serve_audio_source_stream(self, request: web.Request) -> web.StreamResponse:
        """Stream a live AudioSource playing on a player."""
        self._log_request(request)
        # what a stream request asks of a provider is playback
        set_request_priority(RequestPriority.HIGH)
        session, player, prov = self._resolve_audio_source_request(request)
        playback_session_id = session.playback_session_id
        # the session's own player, never the url's: the consuming player differs for
        # protocol and group members, and the claim belongs to the owner
        source_player_id = session.player_id

        # A renderer probing with HEAD must not trigger the selection side effects
        # on_source_selected fires (stopping the previous player, redirecting a
        # disallowed switch), so answer it without touching the plugin.
        if request.method != "GET":
            return await self._serve_audio_source_head(request, session, player)

        stream_session_id = uuid4().hex
        # wire the provider in before awaiting the hook: a plugin that claims the
        # source and then raises must still get its release
        claimed = False
        serving = False
        try:
            try:
                claimed = True
                await prov.on_source_selected(
                    # deliberately the owner for both: providers store this id to stop
                    # or re-target the player later, and the url's player can be an
                    # ephemeral protocol bridge whose id is invalid by then
                    session.source_id,
                    source_player_id,
                    source_player_id,
                    stream_session_id,
                )
                if not self.mass.players.claim_audio_source_session(
                    session, playback_session_id, stream_session_id
                ):
                    raise web.HTTPNotFound(reason="AudioSource session was superseded")
            except RuntimeError as err:
                # the plugin refuses this player (e.g. it just redirected playback
                # elsewhere); a 404 makes the renderer drop the connection instead of
                # retrying a 500 as transient
                self.logger.info(
                    "AudioSource %s aborted stream for player %s: %s",
                    session.source_id,
                    player.protocol_id,
                    err,
                )
                raise web.HTTPNotFound(reason=str(err)) from err

            if (streamdetails := session.streamdetails) is None:
                try:
                    streamdetails = await prov.get_stream_details(
                        session.source_id, MediaType.AUDIO_SOURCE
                    )
                except Exception as err:
                    self.logger.error(
                        "Failed to get streamdetails for AudioSource %s: %s",
                        session.source_id,
                        err,
                    )
                    raise web.HTTPNotFound(reason="Failed to get stream details") from err
                session.attach_streamdetails(streamdetails)

            resp, audio_bytes = await self._prepare_audio_source_stream(
                request=request,
                player=player,
                session=session,
                streamdetails=streamdetails,
                provider=prov,
                stream_session_id=stream_session_id,
            )
            serving = True
            self._active_output_streams += 1
            try:
                async with aclosing(audio_bytes):
                    async for chunk in audio_bytes:
                        if (
                            self.mass.players.get_audio_source_session(source_player_id)
                            is not session
                            or session.playback_session_id != playback_session_id
                            or session.stream_session_id != stream_session_id
                        ):
                            self.logger.debug(
                                "Ending stream for %s: a newer request took the source over",
                                session.source.name,
                            )
                            break
                        try:
                            await resp.write(chunk)
                        except BrokenPipeError, ConnectionResetError, ConnectionError:
                            break
            finally:
                self._active_output_streams -= 1
            return resp
        finally:
            if claimed:
                try:
                    await prov.on_source_unselected(
                        session.source_id, source_player_id, stream_session_id
                    )
                except Exception:
                    self.logger.warning(
                        "on_source_unselected raised for provider %s source %s player %s",
                        prov.instance_id,
                        session.source_id,
                        source_player_id,
                        exc_info=True,
                    )
            if not serving:
                self.mass.create_task(
                    self._release_unstarted_audio_source(session, playback_session_id),
                    task_name=f"release_unstarted_audio_source_{source_player_id}",
                )

    async def serve_queue_flow_stream(self, request: web.Request) -> web.StreamResponse:  # noqa: PLR0915
        """Stream Queue Flow audio to player."""
        self._log_request(request)
        # what a stream request asks of a provider is playback
        set_request_priority(RequestPriority.HIGH)
        queue_id = request.match_info["queue_id"]
        player_id = request.match_info["player_id"]
        if not (queue := self.mass.player_queues.get(queue_id)):
            raise web.HTTPNotFound(reason=f"Unknown Queue: {queue_id}")
        session_id = request.match_info["session_id"]
        queue_data = self.mass.player_queues.queue_data(queue_id)
        if queue_data.session_id is None or session_id != queue_data.session_id:
            raise web.HTTPNotFound(reason=f"Unknown (or invalid) session: {session_id}")
        if not (player := self.mass.players.get_output_protocol(player_id)):
            raise web.HTTPNotFound(reason=f"Unknown Player: {player_id}")
        if self.mass.player_queues.flow_stream_finished(queue_id):
            # the session already streamed everything it had; a player that opens it again
            # (Sonos reconnects to a stream url that ended) would replay the current track
            self.logger.debug(
                "Denying flow stream request from %s: its session already streamed to the end",
                player.display_name,
            )
            if request.headers.get("Range") and (range_start := request.http_range.start):
                # a Cast receiver resumes a stream that closed short of its declared length;
                # a 404 makes it drop its buffer, a 416 lets it play out and finish
                raise web.HTTPRequestRangeNotSatisfiable(
                    headers={"Content-Range": f"bytes */{range_start}"}
                )
            raise web.HTTPNotFound(reason=f"Flow stream already finished: {session_id}")
        if (
            request.method == "GET"
            and request.headers.get("Range")
            and (range_start := request.http_range.start)
            and (flow_sent := self._flow_bytes_sent.get(player_id))
            and flow_sent[0] == request.path
            and range_start <= flow_sent[1]
            and self.mass.player_queues.restart_lost_flow_stream(queue_id, session_id)
        ):
            # the player lost its connection and asks to continue after the bytes it holds,
            # which a new stream can not do: the queue restarts it where it plays now
            raise web.HTTPRequestRangeNotSatisfiable(
                headers={"Content-Range": f"bytes */{range_start}"}
            )
        start_queue_item_id = request.match_info["queue_item_id"]
        start_queue_item = self._get_flow_start_item(queue, start_queue_item_id)
        if not start_queue_item:
            raise web.HTTPNotFound(reason=f"Unknown Queue item: {start_queue_item_id}")

        # select the PCM format for the flow stream, anchored on the first track
        mix_overlay = overlay_mixed_in(queue, start_queue_item, flow_mode=True)
        flow_pcm_format = await self.audio.select_flow_pcm_format(
            player,
            start_streamdetails=start_queue_item.streamdetails,
            crossfade_enabled=self.flow_stream_blends_items(queue, start_queue_item),
            overlay_active=mix_overlay,
            dsp_stage=True,
        )

        # work out output format/details
        output_format = await self.audio.get_output_format(
            output_format_str=request.match_info["fmt"],
            player=player,
            content_sample_rate=flow_pcm_format.sample_rate,
            content_bit_depth=flow_pcm_format.bit_depth,
            media_type=start_queue_item.media_type,
            source_bit_depth=(
                bit_depth_of_source(start_queue_item.streamdetails)
                if start_queue_item.streamdetails
                else 16
            ),
        )
        # the most bits the player takes in this format, which an item with more bits than
        # the flow has gets by a restart of the flow
        max_output_format = await self.audio.get_output_format(
            output_format_str=request.match_info["fmt"],
            player=player,
            content_sample_rate=flow_pcm_format.sample_rate,
            content_bit_depth=32,
            media_type=MediaType.FLOW_STREAM,
        )
        restart_bit_depth = (
            output_format.bit_depth
            if max_output_format.bit_depth > output_format.bit_depth
            else None
        )
        # work out ICY metadata support
        icy_preference = self.mass.config.get_protocol_value(
            player_id,
            CONF_ENTRY_ENABLE_ICY_METADATA.key,
            CONF_ENTRY_ENABLE_ICY_METADATA.default_value,
        )
        # use current item here and not buffered item, otherwise
        # the icy metadata will be too much ahead
        icy = (
            self._icy_framing(request, lambda: queue.current_item, full=icy_preference == "full")
            if icy_preference != "disabled"
            else None
        )

        # prepare request, add some DLNA/UPNP compatible headers.
        # icy-name (in DEFAULT_STREAM_HEADERS) is always present so players have a
        # readable stream name; the rest of the ICY/shoutcast metadata headers are
        # only advertised when the client actually requested ICY metadata, rather
        # than on every flow response.
        headers = {
            **DEFAULT_STREAM_HEADERS,
            **(icy.headers if icy else {}),
            "contentFeatures.dlna.org": DLNA_CONTENT_FEATURES_REALTIME,
            "Content-Type": get_mime_type(output_format.output_format_str),
        }

        resp = web.StreamResponse(status=200, reason="OK", headers=headers)
        if player.requires_content_length:
            # just set an insane high content length to make sure the player keeps playing
            resp.content_length = calculate_content_length(output_format, 12 * 3600)

        await resp.prepare(request)

        # return early if this is not a GET request
        if request.method != "GET":
            return resp

        self._update_audio_processing_context(
            queue=queue,
            queue_item=start_queue_item,
            pcm_format=flow_pcm_format,
            overlay_enabled=mix_overlay,
            session_id=session_id,
        )
        get_output_plan = partial(
            self.audio.get_player_output_plan,
            player.protocol_id,
            flow_pcm_format,
            output_format,
            shared_player_ids=player.group_members,
            queue_id=queue_id,
            session_id=session_id,
        )
        output_plan = get_output_plan()

        # all checks passed, start streaming!
        # this final ffmpeg process in the chain will convert the raw, lossless PCM audio into
        # the desired output format for the player including any player specific filter params
        # such as channels mixing, DSP, resampling and, only if needed, encoding to lossy formats
        self.logger.debug("Start serving Queue flow audio stream for %s", queue.display_name)

        # Mark this player as actively streaming so audio analysis yields CPU to playback
        # for the duration of the flow stream (see audio_analysis.playback_active).
        self._active_output_streams += 1
        flow_stream = self.audio.get_queue_flow_stream(
            queue=queue,
            start_queue_item=start_queue_item,
            pcm_format=flow_pcm_format,
            session_id=session_id,
            protocol_player=player,
            consumer_connected=lambda: request.transport is not None,
            restart_bit_depth=restart_bit_depth,
        )
        if mix_overlay:
            flow_stream = self.audio.get_overlay_mixed_stream(queue, flow_stream, flow_pcm_format)
        flow_stream, filter_params = self.audio.get_live_dsp_stream(
            flow_stream,
            output_plan,
            get_output_plan,
            (queue_id, session_id, None),
            heard_at=partial(self._heard_at, player, None),
        )
        audio_bytes = get_ffmpeg_stream(
            audio_input=flow_stream,
            input_format=flow_pcm_format,
            output_format=output_format,
            filter_params=filter_params,
            # we need to slowly feed the music to avoid the player stopping and later
            # restarting (or completely failing) the audio stream by keeping the buffer short.
            # this is reported to be an issue especially with Chromecast players.
            # see for example: https://github.com/music-assistant/support/issues/3717
            # one continuous stream, so the player gains nothing from running far ahead
            extra_input_args=output_pacing_args(),
            # without ICY framing, pass on whatever ffmpeg has encoded: an exact 1s read
            # holds back FLAC on quiet passages until the player gives up waiting.
            # with ICY framing the write loop counts bytes towards the metadata interval
            chunk_size=ICY_WRITE_SIZE if icy else None,
        )
        bytes_sent = 0

        async def write(data: bytes) -> None:
            nonlocal bytes_sent
            # counted before the write, so a player never holds more than recorded
            bytes_sent += len(data)
            self._flow_bytes_sent[player_id] = (request.path, bytes_sent)
            await resp.write(data)

        client_disconnected = False
        # same registry as the single-item route: a forced-flow player (overlay)
        # seeks through the same session rotation and its stale response must be
        # abortable the same way
        stream_entry = (session_id, request)
        self._open_item_streams.setdefault(queue_id, []).append(stream_entry)
        try:
            if queue_data.session_id != session_id:
                # rotated during the setup above: the sweep could not see this
                # response yet, so it must end itself instead of streaming stale
                client_disconnected = True
                raise AbortFlowStream  # noqa: TRY301 - handled by except below
            # aclosing guarantees the flow stream (and thus the ffmpeg process chain
            # behind it) is torn down immediately when the player disconnects
            # mid-stream, instead of lingering until garbage collection finalizes
            # the abandoned generator.
            async with aclosing(audio_bytes):
                async for chunk in audio_bytes:
                    try:
                        for part in icy.frame(chunk) if icy else (chunk,):
                            await write(part)
                    except (BrokenPipeError, ConnectionResetError, ConnectionError) as err:
                        # a superseded response is aborted under us and this is
                        # its normal end
                        client_disconnected = True
                        if queue_data.session_id == session_id and not (
                            player.player and player.player.stop_called
                        ):
                            self.logger.info(
                                "Player %s disconnected from the flow stream of %s - "
                                "error: %s, sent %d bytes",
                                player.display_name,
                                queue.display_name,
                                err.__class__.__name__,
                                bytes_sent,
                            )
                        break
        except AbortFlowStream:
            await audio_bytes.aclose()
        finally:
            self._active_output_streams -= 1
            if entries := self._open_item_streams.get(queue_id):
                with suppress(ValueError):
                    entries.remove(stream_entry)
                if not entries:
                    del self._open_item_streams[queue_id]

        if not self.mass.player_queues.flow_stream_finished(queue_id):
            self._watch_lost_stream(request, queue_data, session_id, player)
        if not client_disconnected and player.requires_content_length:
            await self._finish_flow_stream(request, resp, queue_id, session_id, player)

        return resp

    async def serve_announcement_stream(self, request: web.Request) -> web.StreamResponse:
        """Stream announcement audio to a player."""
        self._log_request(request)
        # what a stream request asks of a provider is playback
        set_request_priority(RequestPriority.HIGH)
        player_id = request.match_info["player_id"]
        if not (player := self.mass.players.get_output_protocol(player_id)):
            raise web.HTTPNotFound(reason=f"Unknown Player: {player_id}")
        if not (announce_data := self.announcement_renderer.get_for_player(player_id)):
            raise web.HTTPNotFound(reason=f"No pending announcements for Player: {player_id}")

        # work out output format/details
        fmt = request.match_info["fmt"]
        audio_format = AudioFormat(content_type=ContentType.try_parse(fmt))

        fixed_content_length = self._announcement_requires_content_length(player_id, announce_data)

        # return early if this is not a GET request:
        # players often probe the url with a HEAD request before fetching it and
        # rendering the announcement for such a probe would run the entire (costly)
        # TTS/ffmpeg chain twice for a single announcement.
        if request.method != "GET":
            resp = web.StreamResponse(status=200, reason="OK", headers=DEFAULT_STREAM_HEADERS)
            resp.content_type = get_mime_type(audio_format.output_format_str)
            await resp.prepare(request)
            return resp

        if fixed_content_length:
            # given the fact that an announcement is just a short audio clip,
            # just send it over completely at once so we have a fixed content length
            data = bytearray()
            announcement_stream = self.get_announcement_stream(announce_data, audio_format)
            # aclosing guarantees the stream (and thus the ffmpeg process chain behind
            # it) is torn down immediately when the request is cancelled, instead of
            # lingering until garbage collection finalizes the abandoned generator.
            async with aclosing(announcement_stream):
                async for chunk in announcement_stream:
                    data += chunk
            return web.Response(
                body=bytes(data),
                content_type=get_mime_type(audio_format.output_format_str),
                headers=DEFAULT_STREAM_HEADERS,
            )

        resp = web.StreamResponse(status=200, reason="OK", headers=DEFAULT_STREAM_HEADERS)
        resp.content_type = get_mime_type(audio_format.output_format_str)
        await resp.prepare(request)

        # all checks passed, start streaming!
        self.logger.debug(
            "Start serving audio stream for Announcement %s to %s",
            announce_data["announcement_url"],
            player.display_name,
        )
        announcement_stream = self.get_announcement_stream(announce_data, audio_format)
        # aclosing guarantees the stream (and thus the ffmpeg process chain behind
        # it) is torn down immediately when the player disconnects mid-stream,
        # instead of lingering until garbage collection finalizes the abandoned
        # generator.
        async with aclosing(announcement_stream):
            async for chunk in announcement_stream:
                try:
                    await resp.write(chunk)
                except BrokenPipeError, ConnectionResetError:
                    break

        self.logger.debug(
            "Finished serving audio stream for Announcement %s to %s",
            announce_data["announcement_url"],
            player.display_name,
        )

        return resp

    def get_announcement_url(
        self,
        player_id: str,
        content_type: ContentType = ContentType.MP3,
    ) -> str:
        """
        Get the url that serves the announcement registered for the given player.

        :param player_id: The player the announcement is played on.
        :param content_type: The format to serve the announcement in.
        """
        # use stream server to host announcement on local network
        # this ensures playback on all players, including ones that do not
        # like https hosts and it also offers the pre-announce 'bell'
        return f"{self.base_url}/announcement/{player_id}.{content_type.value}"

    def get_stream(
        self,
        media: PlayerMedia,
        pcm_format: AudioFormat,
        player_id: str | None = None,
        force_flow_mode: bool = False,
        flow_restart: Callable[[StreamDetails], Awaitable[bool]] | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Get a stream of the given media as raw PCM audio.

        This is used as helper for player providers that can consume the raw PCM
        audio stream directly (e.g. AirPlay) and not rely on HTTP transport.

        :param media: The PlayerMedia to stream.
        :param pcm_format: The desired output PCM format.
        :param player_id: The player ID requesting the stream. Used to determine
            if flow mode should be used based on the player's capabilities.
        :param force_flow_mode: Force flow mode regardless of player capabilities.
            Used for multi-client streaming scenarios that require continuous streams.
        :param flow_restart: For a consumer that picks the rate of its flow stream itself,
            see ``get_queue_flow_stream``.
        """
        # select audio source
        if media.media_type == MediaType.ANNOUNCEMENT:
            # special case: stream announcement
            assert media.custom_data
            return self.get_announcement_stream(cast("AnnounceData", media.custom_data), pcm_format)
        if (
            media.source_id
            and (source_player := self.mass.players.get_player(media.source_id))
            and (source_protocol := source_player.own_protocol) is not None
            and (shared_stream := source_protocol.get_shared_stream(media, pcm_format))
        ):
            # special case: a member of a group that renders one stream for all its
            # members fetches that stream, which the protocol of the group tells apart
            # from the group fetching the stream of its own queue
            return shared_stream
        if session := self._get_live_audio_source_session(media):
            return self._get_audio_source_session_stream(
                session, pcm_format, player_id or session.player_id
            )
        if media.source_id and media.queue_item_id:
            # Queue stream request - determine flow_mode based on player capabilities
            # or force it if explicitly requested (e.g., for multi-client streaming)
            protocol_player = (
                self.mass.players.get_output_protocol(player_id) if player_id else None
            )
            queue_id = media.source_id
            queue = self.mass.player_queues.get(queue_id)
            queue_session_id = media.queue_session_id
            crossfade_needs_flow_mode = (
                # crossfade only applies to tracks; if the queue has it enabled but the
                # player(protocol) does not support gapless playback, we need to enforce flow mode
                media.media_type == MediaType.TRACK
                and queue is not None
                and queue.crossfade_enabled
                and protocol_player
                and not protocol_player.supports_feature(PlayerFeature.GAPLESS_PLAYBACK)
            )
            # the audio overlay is mixed into the queue's continuous (flow) stream;
            # per-item requests would restart the overlay at every track boundary
            overlay_needs_flow_mode = queue is not None and overlay_active(queue)
            flow_mode = (
                force_flow_mode
                or (protocol_player is not None and protocol_player.flow_mode)
                or crossfade_needs_flow_mode
                or overlay_needs_flow_mode
                or self._needs_flow_mode(queue_id, protocol_player)
            )
            if media.media_type in (MediaType.RADIO, MediaType.AUDIO_SOURCE):
                # flow_mode for live/infinite streams is pointless
                flow_mode = False
            if flow_mode:
                # flow stream request
                assert queue
                start_queue_item = self._get_flow_start_item(queue, media.queue_item_id)
                assert start_queue_item
                mix_overlay = overlay_mixed_in(queue, start_queue_item, flow_mode=True)
                self._update_audio_processing_context(
                    queue=queue,
                    queue_item=start_queue_item,
                    pcm_format=pcm_format,
                    overlay_enabled=mix_overlay,
                    session_id=queue_session_id,
                )
                flow_stream = self.audio.get_queue_flow_stream(
                    queue=queue,
                    start_queue_item=start_queue_item,
                    pcm_format=pcm_format,
                    session_id=queue_session_id,
                    protocol_player=protocol_player,
                    flow_restart=flow_restart,
                )
                if mix_overlay:
                    flow_stream = self.audio.get_overlay_mixed_stream(
                        queue, flow_stream, pcm_format
                    )
                return self._count_as_output_stream(flow_stream)
            # single item stream (e.g. radio or non-flow mode)
            queue_item = self.mass.player_queues.get_item(media.source_id, media.queue_item_id)
            assert queue_item
            assert queue  # the item was found in that queue's data, so the queue exists
            crossfade_mode = (
                self._select_item_crossfade_mode(queue, queue_item, protocol_player)
                if protocol_player is not None and queue_item.streamdetails is not None
                else CrossfadeMode.DISABLED
            )
            mix_overlay = overlay_mixed_in(queue, queue_item, flow_mode=False)
            self._update_audio_processing_context(
                queue=queue,
                queue_item=queue_item,
                pcm_format=pcm_format,
                overlay_enabled=mix_overlay,
                session_id=queue_session_id,
            )
            # the item before may have mixed (or be mixing) a fade into this one,
            # which only the smart fade stream plays
            fade_in_pending = self.audio.fade_into_pending(queue_id, queue_item.queue_item_id)
            inner_stream: AsyncGenerator[bytes]
            if protocol_player is not None and (
                crossfade_mode != CrossfadeMode.DISABLED or fade_in_pending
            ):
                inner_stream = self.audio.get_queue_item_stream_with_smartfade(
                    player=protocol_player,
                    queue_item=queue_item,
                    pcm_format=pcm_format,
                    crossfade_mode=crossfade_mode,
                    standard_crossfade_duration=self.mass.config.get_raw_core_config_value(
                        CONF_PLAYER_QUEUES, CONF_CROSSFADE_DURATION, 8
                    ),
                    session_id=queue_session_id,
                    player_id=player_id,
                )
            else:
                inner_stream = self.audio.get_queue_item_stream(
                    queue_item=queue_item,
                    pcm_format=pcm_format,
                    seek_position=(
                        int(queue_item.streamdetails.seek_position)
                        if queue_item.streamdetails
                        else 0
                    ),
                    playback_speed=cast(
                        "float", queue_item.extra_attributes.get("playback_speed", 1.0)
                    ),
                    session_id=queue_session_id,
                )
            if mix_overlay:
                inner_stream = self.audio.get_overlay_mixed_stream(queue, inner_stream, pcm_format)
            # mirror the on_source_selected/unselected lifecycle the HTTP route
            # fires, so direct-PCM consumers (AirPlay, Snapcast, UGP) honour the
            # plugin contract too
            if (
                queue_item.media_item is not None
                and queue_item.media_item.media_type == MediaType.AUDIO_SOURCE
            ):
                inner_stream = self._wrap_with_audio_source_lifecycle(
                    inner=inner_stream,
                    queue_item=queue_item,
                    player_id=player_id or media.source_id,
                )
            # the HTTP route and the flow stream record the first chunk that goes out to the
            # player; this stream is handed to the player provider itself, so record it here, on
            # the final stream: an overlay mix that fails before emitting audio served nothing
            inner_stream = self._follow_single_item_stream(
                inner_stream,
                queue_item,
                queue_session_id,
                loads_next=protocol_player is not None
                and protocol_player.supports_feature(PlayerFeature.ENQUEUE),
                faded_in=fade_in_pending,
            )
            return self._count_as_output_stream(inner_stream)
        # assume url or some other direct path
        # NOTE: this will fail if its an uri not playable by ffmpeg
        return get_ffmpeg_stream(
            audio_input=media.uri,
            input_format=AudioFormat(content_type=ContentType.try_parse(media.uri)),
            output_format=pcm_format,
        )

    async def open_audio_source_stream(
        self, media: PlayerMedia, consumer_player_id: str
    ) -> AudioSourceStream | None:
        """
        Select the live source ``media`` plays, so a raw PCM consumer can pick its format.

        The caller streams the result, or releases it with ``aclose`` when it does not.

        :param media: The media about to be played.
        :param consumer_player_id: The id of the output protocol that will consume the stream.
        :return: None when ``media`` is not a live source playing on a player.
        :raises AudioSourceRefusedError: When the plugin of the source refuses this consumer.
        """
        if not (session := self._get_live_audio_source_session(media)):
            return None
        return await self._open_audio_source_stream(session, consumer_player_id)

    async def get_preview_stream(
        self,
        provider_instance_id_or_domain: str,
        item_id: str,
        media_type: MediaType = MediaType.TRACK,
    ) -> AsyncGenerator[bytes]:
        """Create a 30 seconds preview audioclip for the given media item."""
        if not (music_prov := self.mass.get_provider(provider_instance_id_or_domain)):
            raise ProviderUnavailableError
        if music_prov.type != ProviderType.MUSIC:
            msg = f"{provider_instance_id_or_domain} is not a music provider"
            raise InvalidDataError(msg)
        music_prov = cast("MusicProvider", music_prov)

        try:
            await self.mass.music.get_item(
                media_type,
                item_id,
                provider_instance_id_or_domain,
                allow_update_metadata=False,
            )
        except MediaNotFoundError as err:
            msg = f"Item {item_id} not found in provider {provider_instance_id_or_domain}"
            raise InvalidDataError(msg) from err

        with request_priority(RequestPriority.HIGH):
            streamdetails = await music_prov.get_stream_details(item_id, media_type)
        pcm_format = AudioFormat(
            content_type=ContentType.from_bit_depth(streamdetails.audio_format.bit_depth),
            sample_rate=streamdetails.audio_format.sample_rate,
            bit_depth=pcm_container_bit_depth(streamdetails.audio_format.bit_depth),
            channels=streamdetails.audio_format.channels,
        )
        async for chunk in get_ffmpeg_stream(
            audio_input=self.audio.get_media_stream(
                streamdetails=streamdetails, pcm_format=pcm_format
            ),
            input_format=pcm_format,
            output_format=AudioFormat(content_type=ContentType.AAC),
            extra_input_args=["-t", "30"],
        ):
            yield chunk

    async def get_announcement_stream(
        self, announce_data: AnnounceData, output_format: AudioFormat
    ) -> AsyncGenerator[bytes]:
        """
        Get the audio of an announcement (pre-announce chime + announcement).

        Any number of consumers may stream the same announcement at once; its source is
        fetched and decoded only once. The audio stays available while the stream is
        held open.

        :param announce_data: The announcement to stream.
        :param output_format: The format to deliver the audio in.
        """
        render = self.announcement_renderer.acquire(announce_data)
        try:
            # aclosing guarantees this consumer's ffmpeg encoder is torn down
            # immediately when it goes away, instead of lingering until garbage
            # collection finalizes the abandoned generator.
            stream = render.get_stream(output_format)
            async with aclosing(stream):
                async for chunk in stream:
                    yield chunk
        finally:
            await self.announcement_renderer.release(render)

    async def get_announcement_duration(
        self, announcement: PlayerMedia, timeout: float = DEFAULT_RENDER_TIMEOUT
    ) -> float | None:
        """
        Get the exact duration (in seconds) of an announcement, once it finished rendering.

        Waits for the audio to be rendered in full, so call this while the announcement
        plays rather than before handing it to a player. Returns None when the length can
        not be determined, e.g. the announcement is no longer playing or its source did
        not deliver in time.

        :param announcement: The announcement to return the duration for.
        :param timeout: Maximum time to wait for the audio to finish rendering.
        """
        if announcement.duration:
            return announcement.duration
        if not announcement.custom_data:
            return None
        render = self.announcement_renderer.get(cast("AnnounceData", announcement.custom_data))
        if render is None:
            return None
        duration = await render.wait_finished(timeout)
        return ceil(duration) if duration else None

    def _resolve_audio_source_request(
        self, request: web.Request
    ) -> tuple[AudioSourceSession, PlayerProtocol, AudioSourceMixin]:
        """
        Resolve a source stream request to its session, consuming player and provider.

        :param request: The stream request to resolve.
        :raises web.HTTPNotFound: When any of the three is gone, or the url names a
            session that is no longer the one playing.
        """
        source_player_id = request.match_info["source_player_id"]
        player_id = request.match_info["player_id"]
        session_id = request.match_info["session_id"]
        session = self.mass.players.get_audio_source_session(source_player_id)
        if session is None:
            raise web.HTTPNotFound(reason=f"No audio source playing on {source_player_id}")
        if session_id != session.playback_session_id:
            raise web.HTTPNotFound(reason=f"Unknown (or invalid) session: {session_id}")
        if not (player := self.mass.players.get_output_protocol(player_id)):
            raise web.HTTPNotFound(reason=f"Unknown Player: {player_id}")
        prov = self.mass.get_provider(session.provider_instance_id)
        if not isinstance(prov, AudioSourceMixin):
            raise web.HTTPNotFound(
                reason=f"AudioSource provider {session.provider_instance_id} unavailable"
            )
        return session, player, prov

    async def _release_unstarted_audio_source(
        self, session: AudioSourceSession, playback_session_id: str
    ) -> None:
        """
        Take a source that never started off the player holding it.

        Without this the player goes on publishing a source that never played, with
        its own queue held inactive behind it. Run it as a task of its own: it waits
        for the player's lock, which the command that started the source can still
        hold while its consumer waits for the stream.

        :param session: The session whose stream failed before any audio flowed.
        :param playback_session_id: Playback session active when stream setup started.
        """
        current_session = self.mass.players.get_audio_source_session(session.player_id)
        if (
            current_session is not session
            or current_session.playback_session_id != playback_session_id
        ):
            # already superseded, so it is not ours to release
            return
        self.logger.debug(
            "AudioSource %s never started on player %s, releasing it",
            session.source_id,
            session.player_id,
        )
        try:
            await self.mass.players.deselect_source(
                session.player_id,
                provider_instance_id=session.provider_instance_id,
                source_id=session.source_id,
                playback_session_id=playback_session_id,
            )
        except Exception:
            # deselect_source already absorbs the expected stop failures, so anything
            # arriving here is a defect worth a trail rather than a silent half-cleanup
            self.logger.warning(
                "Failed to release AudioSource %s on player %s",
                session.source_id,
                session.player_id,
                exc_info=True,
            )

    async def _serve_audio_source_head(
        self, request: web.Request, session: AudioSourceSession, player: PlayerProtocol
    ) -> web.StreamResponse:
        """
        Answer a HEAD probe for a live audio source without touching its provider.

        :param request: The probe to answer.
        :param session: The session whose source is being probed.
        :param player: The player probing the stream.
        """
        head_fmt = request.match_info["fmt"]
        if ContentType.try_parse(head_fmt).is_pcm():
            # most DLNA renderers pick a decoder from the HEAD content type and
            # cannot handle raw PCM
            head_fmt = ContentType.WAV.value
        source_name = self._audio_source_name(session, player)
        resp = web.StreamResponse(
            status=200, reason="OK", headers=_audio_source_headers(source_name, head_fmt)
        )
        await resp.prepare(request)
        return resp

    async def _prepare_audio_source_stream(
        self,
        request: web.Request,
        player: PlayerProtocol,
        session: AudioSourceSession,
        streamdetails: StreamDetails,
        provider: AudioSourceMixin,
        stream_session_id: str,
    ) -> tuple[web.StreamResponse, AsyncGenerator[bytes]]:
        """
        Open the response for a live audio source and build the audio behind it.

        :param request: The stream request being answered.
        :param player: The player consuming this stream.
        :param session: The session whose source is being streamed.
        :param streamdetails: The stream details resolved for that source.
        :param provider: Provider delivering the live source.
        :param stream_session_id: Token of the stream request that claimed the session.
        :return: The prepared response and the encoded audio to write to it.
        """
        pcm_format = await self.audio.select_pcm_format(
            player=player,
            streamdetails=streamdetails,
            crossfade_enabled=False,
            overlay_active=False,
        )
        output_format = await self.audio.get_output_format(
            output_format_str=request.match_info["fmt"],
            player=player,
            content_sample_rate=pcm_format.sample_rate,
            content_bit_depth=pcm_format.bit_depth,
            media_type=MediaType.AUDIO_SOURCE,
        )
        source_name = self._audio_source_name(session, player)
        resp = web.StreamResponse(
            status=200,
            reason="OK",
            headers=_audio_source_headers(source_name, output_format.output_format_str),
        )
        resp.content_type = get_mime_type(output_format.output_format_str)
        if player.requires_content_length:
            # a live source has no length, so advertise one it will never reach
            resp.content_length = calculate_content_length(output_format, 12 * 3600)
        await resp.prepare(request)

        audio_input = self.audio.get_audio_source_stream(
            streamdetails=streamdetails,
            pcm_format=pcm_format,
            raise_on_error=False,
            display_name=source_name,
            source_session=session,
            stream_session_id=stream_session_id,
        )
        if head_start := player.live_stream_head_start(output_format.content_type):
            audio_input = audio_source_head_start(audio_input, pcm_format, head_start)
        get_output_plan = partial(
            self.audio.get_player_output_plan,
            protocol_id=player.protocol_id,
            input_format=pcm_format,
            output_format=output_format,
            shared_player_ids=player.group_members,
            queue_id=session.player_id,
            session_id=session.playback_session_id,
        )
        output_plan = get_output_plan()
        filter_params = output_plan.filter_params
        self._update_audio_source_processing_context(session, provider)
        if (
            output_format.content_type == ContentType.WAV
            and not filter_params
            and output_format.sample_rate == pcm_format.sample_rate
            and output_format.bit_depth == pcm_format.bit_depth
            and output_format.channels == pcm_format.channels
        ):
            # the player takes the source's exact PCM, so skip the encode ffmpeg and
            # its buffer latency and send a WAV header with the raw bytes
            return resp, _wav_passthrough_stream(audio_input, output_format)
        audio_input, filter_params = self.audio.get_live_dsp_stream(
            audio_input,
            output_plan,
            get_output_plan,
            heard_at=partial(self._heard_at, player, None),
        )
        return resp, get_ffmpeg_stream(
            audio_input=audio_input,
            input_format=pcm_format,
            output_format=output_format,
            filter_params=filter_params,
            # keep the encode stage from reading further ahead than it needs to: a live
            # source's latency is whatever is buffered between it and the player
            extra_input_args=output_pacing_args(PacingProfile.LOW_LATENCY),
        )

    def _audio_source_name(self, session: AudioSourceSession, player: PlayerProtocol) -> str:
        """
        Return the name of the source of a session as shown on the player fetching its stream.

        :param session: The session whose source is streamed.
        :param player: The protocol fetching the stream.
        """
        shown_on = player.player.player_id if player.player else session.player_id
        return self.mass.players.get_audio_source_name(session.source, shown_on)

    async def _get_audio_source_session_stream(
        self,
        session: AudioSourceSession,
        pcm_format: AudioFormat,
        consumer_player_id: str,
    ) -> AsyncGenerator[bytes]:
        """
        Stream a live source to a consumer that takes raw PCM rather than the http url.

        AirPlay, Snapcast, universal groups and the MSX bridge all consume PCM directly,
        so they never reach the http route and need the plugin lifecycle fired here
        instead — those hooks are what claim and release the source and kick acquisition
        side effects into life.

        :param session: The live source session playing on its owner.
        :param pcm_format: The PCM format the consumer wants.
        :param consumer_player_id: The player consuming this stream, which is not
            necessarily the one that owns the source.
        """
        source_stream = await self._open_audio_source_stream(session, consumer_player_id)
        async with aclosing(source_stream.stream(pcm_format)) as chunks:
            async for chunk in chunks:
                yield chunk

    async def _open_audio_source_stream(
        self, session: AudioSourceSession, consumer_player_id: str
    ) -> AudioSourceStream:
        prov = self.mass.get_provider(session.provider_instance_id)
        if not isinstance(prov, AudioSourceMixin):
            raise AudioError(
                f"AudioSource provider {session.provider_instance_id} is not available"
            )
        playback_session_id = session.playback_session_id
        stream_session_id = uuid4().hex
        opened = False
        try:
            try:
                await prov.on_source_selected(
                    session.source_id,
                    consumer_player_id,
                    session.player_id,
                    stream_session_id,
                )
            except RuntimeError as err:
                # the plugin refuses this consumer, e.g. it just redirected playback
                self.logger.info(
                    "AudioSource %s aborted stream for player %s: %s",
                    session.source_id,
                    consumer_player_id,
                    err,
                )
                raise AudioSourceRefusedError(str(err)) from err
            if not self.mass.players.claim_audio_source_session(
                session, playback_session_id, stream_session_id
            ):
                raise AudioError("AudioSource session was superseded")
            if (streamdetails := session.streamdetails) is None:
                with request_priority(RequestPriority.HIGH):
                    streamdetails = await prov.get_stream_details(
                        session.source_id, MediaType.AUDIO_SOURCE
                    )
                session.attach_streamdetails(streamdetails)
            self._update_audio_source_processing_context(session, prov)
            opened = True
        finally:
            if not opened:
                await self._close_audio_source(
                    session, prov, playback_session_id, stream_session_id, served=False
                )
        return AudioSourceStream(
            self, session, prov, streamdetails, playback_session_id, stream_session_id
        )

    async def _close_audio_source(
        self,
        session: AudioSourceSession,
        provider: AudioSourceMixin,
        playback_session_id: str,
        stream_session_id: str,
        *,
        served: bool,
    ) -> None:
        try:
            await provider.on_source_unselected(
                session.source_id, session.player_id, stream_session_id
            )
        except Exception:
            self.logger.warning(
                "on_source_unselected raised for provider %s source %s player %s",
                provider.instance_id,
                session.source_id,
                session.player_id,
                exc_info=True,
            )
        if not served:
            self.mass.create_task(
                self._release_unstarted_audio_source(session, playback_session_id),
                task_name=f"release_unstarted_audio_source_{session.player_id}",
            )

    def _get_live_audio_source_session(self, media: PlayerMedia) -> AudioSourceSession | None:
        """Return the session of the live source ``media`` plays on a player, if it is one."""
        if (
            media.media_type != MediaType.AUDIO_SOURCE
            or media.queue_item_id
            or not media.source_id
            or not (session := self.mass.players.get_audio_source_session(media.source_id))
        ):
            return None
        if media.queue_session_id != session.playback_session_id:
            # a stale request from a superseded session must not attach to the one
            # playing now; the http route rejects the same mismatch with a 404
            raise AudioError(f"Unknown (or invalid) audio source session: {media.queue_session_id}")
        return session

    async def _wrap_with_audio_source_lifecycle(
        self,
        inner: AsyncGenerator[bytes],
        queue_item: QueueItem,
        player_id: str,
    ) -> AsyncGenerator[bytes]:
        """
        Wrap an AudioSource queue item stream with on_source_selected/unselected hooks.

        Direct-PCM consumers (AirPlay, Snapcast, UGP, ...) call ``get_stream`` instead
        of going through the HTTP route, but the plugin contract requires the
        lifecycle hooks to fire for every actual stream request — they're what
        claim/release the per-queue exclusive ownership and trigger acquisition
        side effects like the Spotify Connect Web API play kick. This wrapper
        gives those consumers the same lifecycle the HTTP route already provides.

        :param inner: The underlying audio stream generator.
        :param queue_item: The AudioSource queue item being streamed.
        :param player_id: The id the stream is requested under.
        """
        media_item = queue_item.media_item
        assert media_item is not None  # caller checked media_type == AUDIO_SOURCE
        prov = self.mass.get_provider(media_item.provider)
        queue_id = queue_item.queue_id
        if not isinstance(prov, AudioSourceMixin):
            async for chunk in inner:
                yield chunk
            return
        source_id = media_item.item_id
        stream_session_id = uuid4().hex
        # single try/finally so on_source_unselected fires even when
        # on_source_selected raises after partially claiming state; the
        # provider's session_id guard makes a no-op claim release safe.
        try:
            try:
                await prov.on_source_selected(source_id, player_id, queue_id, stream_session_id)
            except RuntimeError as err:
                # provider intentionally aborts the request — surface as AudioError
                raise AudioError(str(err)) from err
            async for chunk in inner:
                yield chunk
        finally:
            try:
                await prov.on_source_unselected(source_id, queue_id, stream_session_id)
            except Exception:
                self.logger.exception(
                    "on_source_unselected raised for provider %s source %s queue %s",
                    prov.instance_id,
                    source_id,
                    queue_id,
                )

    async def _count_as_output_stream(self, inner: AsyncGenerator[bytes]) -> AsyncGenerator[bytes]:
        """
        Forward a queue stream while it counts towards the active-output-stream gauge.

        Direct-PCM consumers (AirPlay, Snapcast, Sendspin, Squeezelite, UGP, ...) call
        ``get_stream`` instead of going through the HTTP route, so without this they never
        register as playing and audio analysis keeps its idle CPU budget while they stream.

        :param inner: The queue (flow or single item) stream to forward.
        """
        self._active_output_streams += 1
        try:
            # aclosing guarantees the generator (and thus the ffmpeg process chain behind
            # it) is torn down when the consumer stops iterating; an async for does not
            # close its iterator on its own.
            async with aclosing(inner):
                async for chunk in inner:
                    yield chunk
        finally:
            self._active_output_streams -= 1

    async def _follow_single_item_stream(
        self,
        inner: AsyncGenerator[bytes],
        queue_item: QueueItem,
        session_id: str | None,
        *,
        loads_next: bool,
        faded_in: bool,
    ) -> AsyncGenerator[bytes]:
        """
        Forward a single-item stream, reporting its first chunk to the queue.

        :param inner: The queue item stream to forward.
        :param queue_item: The queue item the stream carries.
        :param session_id: The queue session the stream was requested for, if the request named
            one; a stream left over from a superseded load records nothing. The stream ends once
            its session is no longer current.
        :param loads_next: Report the item as loaded in the player's buffer, so the queue hands
            the player the item after it.
        :param faded_in: The item before mixed a fade into this item.
        """
        queue_data = self.mass.player_queues.queue_data_or_none(queue_item.queue_id)
        served = False
        async with aclosing(inner):
            async for chunk in inner:
                if (
                    session_id is not None
                    and queue_data is not None
                    and queue_data.session_id != session_id
                ):
                    self.logger.debug(
                        "Ending stream for %s: session %s is no longer current",
                        queue_item.name,
                        session_id,
                    )
                    break
                if not served:
                    served = True
                    if queue_data is not None:
                        if loads_next:
                            self.mass.player_queues.track_loaded_in_buffer(
                                queue_item.queue_id, queue_item.queue_item_id, faded_in=faded_in
                            )
                        else:
                            self.mass.player_queues.mark_item_served(
                                queue_item.queue_id, queue_item.queue_item_id
                            )
                yield chunk
            else:
                if (
                    served
                    and session_id is not None
                    and not (queue_item.streamdetails and queue_item.streamdetails.stream_error)
                ):
                    self._mark_served_to_end(
                        queue_item.queue_id, session_id, queue_item.queue_item_id
                    )

    async def _serve_file(
        self,
        request: web.Request,
        queue: PlayerQueue,
        queue_item: QueueItem,
        player: PlayerProtocol,
        pcm_format: AudioFormat,
        output_format: AudioFormat,
        headers: dict[str, str],
        mix_mode: CrossfadeMode | None,
        standard_crossfade_duration: int,
    ) -> web.StreamResponse:
        """
        Answer a request for a queue item that is served as a file.

        :param request: The request of the player.
        :param queue: The queue the item plays on.
        :param queue_item: The queue item, with its stream details resolved.
        :param player: The protocol that renders the file for the player that fetches it.
        :param pcm_format: PCM format a new file reads its audio in.
        :param output_format: Format of a new file.
        :param headers: The headers of a stream response for this item.
        :param mix_mode: How the stream of a new file mixes its end into the next item, or
            None for a stream that is only the track; DISABLED only plays the fade the
            item before mixed into this one.
        :param standard_crossfade_duration: Configured standard crossfade duration.
        """
        assert queue_item.streamdetails is not None
        session_id = request.match_info["session_id"]
        start_position = int(queue_item.streamdetails.seek_position)
        key = FileKey(session_id, queue.queue_id, queue_item.queue_item_id, start_position)
        # kept under the id the url names: the protocol that renders it can change in between
        url_player_id = request.match_info["player_id"]
        file = self._file_streams.get(url_player_id, key)
        requested_again = file is not None
        if file is None:
            frames = declared_frames(queue_item, output_format.sample_rate)
            end_ms = start_position * 1000 + -(-frames * 1000 // output_format.sample_rate)
            # what a mix is made from at most; a declared length can be a second too long
            tail_ms = end_ms - (standard_crossfade_duration + 1) * 1000
            if mix_mode == CrossfadeMode.SMART_CROSSFADE:
                tail_ms = end_ms - (SMART_CROSSFADE_DURATION + 1) * 1000
                frames += SMART_FADE_STRETCH * output_format.sample_rate
                end_ms += SMART_FADE_STRETCH * 1000
            profile = pacing_profile(queue_item.media_type, queue_item.streamdetails.is_realtime)
            file = FileStream(pcm_format, output_format, frames, FILE_HEAD_START[profile])
            if mix_mode is not None:
                file.mix = MixedTrack(
                    pcm_format,
                    end_ms,
                    tail_ms,
                    partial(
                        self.audio.get_queue_item_stream_with_smartfade,
                        player=player,
                        queue_item=queue_item,
                        pcm_format=pcm_format,
                        crossfade_mode=mix_mode,
                        standard_crossfade_duration=standard_crossfade_duration,
                        session_id=session_id,
                        player_id=url_player_id,
                    ),
                    partial(
                        self.audio.get_queue_item_stream,
                        queue_item=queue_item,
                        pcm_format=pcm_format,
                        session_id=session_id,
                    ),
                )
            self._file_streams.add(url_player_id, key, file)
        if file.mix is not None and (max_size := file.mix.max_size) is not None:
            # what the mixes left of the track is known before a request reaches its end
            file.end_at(file.offset_of(max_size))

        headers = {
            **headers,
            "Accept-Ranges": "bytes",
            "contentFeatures.dlna.org": DLNA_CONTENT_FEATURES_FILE,
        }
        range_header = request.headers.get("Range")
        size = file.size_for(range_header)
        part = parse_range(range_header, size)
        if part is None:
            part = range(size)
            resp = web.StreamResponse(status=200, reason="OK", headers=headers)
        elif part:
            headers["Content-Range"] = f"bytes {part.start}-{part.stop - 1}/{size}"
            resp = web.StreamResponse(status=206, headers=headers)
        else:
            raise web.HTTPRequestRangeNotSatisfiable(headers={"Content-Range": f"bytes */{size}"})
        resp.content_length = len(part)
        await resp.prepare(request)
        if request.method != "GET":
            return resp
        if (
            requested_again
            and queue.current_item is not None
            and queue.current_item.queue_item_id == queue_item.queue_item_id
        ):
            # a player fetches the next track ahead, which is no resume or seek
            self.mass.loop.call_soon(player.on_file_requested_again)

        self._update_audio_processing_context(
            queue=queue,
            queue_item=queue_item,
            pcm_format=file.pcm_format,
            overlay_enabled=False,
            session_id=session_id,
        )
        if await self._send_file_part(request, resp, file, part, queue_item, player) < part.stop:
            # the body stops short of the announced content length, and aiohttp relays
            # the 'Connection: close' we advertise without applying it - so the player
            # waits out a stream that already ended
            resp.force_close()
        return resp

    async def _send_file_part(
        self,
        request: web.Request,
        resp: web.StreamResponse,
        file: FileStream,
        part: range,
        queue_item: QueueItem,
        player: PlayerProtocol,
    ) -> int:
        """
        Send a part of a file to a player: its start from memory, the rest from an encode.

        :param request: The request of the player.
        :param resp: The prepared response to that request.
        :param file: The file.
        :param part: The bytes of the file the player asks for.
        :param queue_item: The queue item the file carries.
        :param player: The player that fetches the file.
        :return: The offset in the file up to where the part was sent.
        """
        assert queue_item.streamdetails is not None
        session_id = request.match_info["session_id"]
        pq_data = self.mass.player_queues.queue_data(queue_item.queue_id)
        address = request.remote
        offset = part.start
        if memory := file.head(part):
            try:
                await resp.write(memory)
            except ConnectionError:
                return offset
            offset += len(memory)
            if offset == part.stop:
                return offset
            if part.start == 0 and file.has_audio_in_memory:
                # a player asks for the start of a file again before it resumes or seeks,
                # and leaves that request for the part it really wants. An encode is only
                # worth starting for a player that stays and reads on
                running = file.readers.get(address)
                if await player_hangs_up(request) or file.readers.get(address) not in (
                    running,
                    None,
                ):
                    return offset

        file.add_reader(request, offset)
        self.logger.debug(
            "Serving %s as a file to %s from byte %s of %s",
            queue_item.name,
            player.display_name,
            offset,
            file.size,
        )
        stream_failure: AudioError | None = None
        loaded = False
        self._active_output_streams += 1
        try:
            async with aclosing(
                self._encode_file(request, file, queue_item, player, offset)
            ) as audio_bytes:
                async for chunk in audio_bytes:
                    if pq_data.session_id != session_id:
                        self.logger.debug(
                            "Ending stream for %s: session %s is no longer current",
                            queue_item.name,
                            session_id,
                        )
                        break
                    # more audio than the file declared is cut off
                    data = chunk[: part.stop - offset]
                    if file.readers.get(address) is request and is_connected(request):
                        # audio handed to a connection that is still open may reach the
                        # player, also when the write fails
                        file.mark_sent(range(offset, offset + len(data)))
                    try:
                        await resp.write(data)
                    except ConnectionError:
                        # a player that pauses or seeks hangs up, and asks for the rest later
                        break
                    file.keep(offset, data)
                    offset += len(data)
                    if not loaded:
                        loaded = True
                        # inform the queue that the track is now loaded in the buffer
                        # so for example the next track can be enqueued. Told for every
                        # part that is encoded: a player that seeks, or that plays the
                        # track again, needs its next track handed over again
                        self.mass.player_queues.track_loaded_in_buffer(
                            queue_item.queue_id, queue_item.queue_item_id
                        )
                    if offset == part.stop:
                        break
        except AudioError as err:
            stream_failure = err
        finally:
            self._active_output_streams -= 1
            file.remove_reader(request)
        if stream_failure is not None or queue_item.streamdetails.stream_error:
            self.logger.error(
                "Error streaming QueueItem %s (%s) to %s: %s",
                queue_item.name,
                queue_item.uri,
                player.display_name,
                _root_cause(stream_failure) if stream_failure else "see the preceding log",
            )
        elif offset >= file.size:
            # the audio ran up to the end of the file, its real size once it ended short
            self._mark_served_to_end(queue_item.queue_id, session_id, queue_item.queue_item_id)
            self._log_cut_off(queue_item, file)
        return offset

    async def _encode_file(
        self,
        request: web.Request,
        file: FileStream,
        queue_item: QueueItem,
        player: PlayerProtocol,
        offset: int,
    ) -> AsyncGenerator[bytes]:
        """
        Encode a file from an offset to the end of its audio.

        Audio that ends before the declared size of the file sets its real size. For a
        player that needs its files complete it is followed by silence up to that size,
        unless more is missing than a file is filled up with.

        :param request: The request the encode runs for.
        :param file: The file to encode.
        :param queue_item: The queue item the file carries.
        :param player: The player that fetches the file.
        :param offset: Offset in the file of the first byte to deliver, past the header.
        """
        assert queue_item.streamdetails is not None
        if file.audio_end is not None and offset >= file.audio_end:
            # the audio ended before this part: there is none to read and encode
            for chunk in file.silence(offset):
                yield chunk
            return
        session_id = request.match_info["session_id"]
        start_ms, run_in = file.encode_start(offset)
        if file.mix is not None:
            audio_input = file.mix.read(
                start_ms * file.pcm_format.pcm_sample_size // 1000, lambda: is_connected(request)
            )
        else:
            audio_input = self.audio.get_queue_item_stream(
                queue_item=queue_item,
                pcm_format=file.pcm_format,
                seek_position_ms=int(queue_item.streamdetails.seek_position) * 1000 + start_ms,
                session_id=session_id,
                consumer_connected=lambda: is_connected(request),
            )
        get_output_plan = partial(
            self.audio.get_player_output_plan,
            protocol_id=player.protocol_id,
            input_format=file.pcm_format,
            output_format=file.output_format,
            shared_player_ids=player.group_members,
            queue_id=queue_item.queue_id,
            session_id=session_id,
            queue_item_id=queue_item.queue_item_id,
        )
        # a file keeps the audio it encoded, so a DSP change restarts its session
        audio_input, filter_params = self.audio.get_live_dsp_stream(
            audio_input,
            get_output_plan(),
            get_output_plan,
            (queue_item.queue_id, session_id, queue_item.queue_item_id),
            allow_stage=False,
        )
        # the audio that is dropped comes on top of the burst, so it costs the player none
        burst = file.burst(offset) + run_in / file.byte_rate
        position = offset - run_in
        async with aclosing(
            get_ffmpeg_stream(
                audio_input=audio_input,
                input_format=file.pcm_format,
                output_format=file.encode_format,
                filter_params=filter_params,
                extra_input_args=output_pacing_args(burst=burst),
                extra_output_args=file.encoder_args,
            )
        ) as encoded:
            async for chunk in encoded:
                position += len(chunk)
                if position > offset:
                    yield chunk[offset - position :]
                    offset = position
        # an encode also ends when its audio is taken away or its player has gone, so only
        # a source that was read out for a player that stayed tells where the file ends
        if file.mix is not None:
            read_out = file.mix.size is not None
        else:
            buffer = queue_item.streamdetails.buffer
            read_out = buffer is not None and buffer.eof and not buffer.has_error
        if is_connected(request) and read_out and position < file.size:
            # a mix ends its file on purpose: the end of the track is in the next file
            fill = (
                file.mix is None
                and player.requires_complete_files
                and file.size - position <= MAX_FILL_SECONDS * file.byte_rate
            )
            self.logger.debug(
                "%s ends at byte %s of the %s its file declared%s",
                queue_item.name,
                position,
                file.size,
                ", the rest is silence" if fill else "",
            )
            if not fill:
                file.end_at(position)
                return
            file.audio_end = position
            for chunk in file.silence(offset):
                yield chunk

    def _log_cut_off(self, queue_item: QueueItem, file: FileStream) -> None:
        """
        Log how much more audio a queue item has than the file that was served to its end.

        :param queue_item: The queue item the file carries.
        :param file: The file.
        """
        assert queue_item.streamdetails is not None
        buffer = queue_item.streamdetails.buffer
        # a mix ends its file on purpose: the end of the track is in the next file
        if buffer is None or file.mix is not None:
            return
        # the audio that is decoded is all of the item once its source is read out
        decoded = buffer.first_buffered_chunk + buffer.duration_available
        declared = int(queue_item.streamdetails.seek_position) + file.seconds
        if (cut_off := round(decoded - declared, 3)) > 0:
            self.logger.debug(
                "%s has %s%s seconds more audio than its file declared, which is cut off",
                queue_item.name,
                "" if buffer.eof and not buffer.has_error else "at least ",
                cut_off,
            )

    def _served_by(self, queue_item: QueueItem | None, provider_instance: str) -> bool:
        """
        Return whether a queue item is a track the given provider instance serves.

        :param queue_item: Queue item to check, or None when there is none.
        :param provider_instance: Instance id of the provider to match.
        """
        if queue_item is None or queue_item.media_type != MediaType.TRACK:
            return False
        if (streamdetails := queue_item.streamdetails) is not None:
            # already resolved, so this is the provider that will really serve it
            return streamdetails.provider == provider_instance
        if (media_item := queue_item.media_item) is None:
            return False
        return media_item.provider == provider_instance or any(
            mapping.provider_instance == provider_instance
            for mapping in media_item.provider_mappings
        )

    def _select_item_crossfade_mode(
        self, queue: PlayerQueue, queue_item: QueueItem, player: PlayerProtocol
    ) -> CrossfadeMode:
        """
        Return how the stream of a single queue item mixes its end into the next item.

        :param queue: The queue the item plays on.
        :param queue_item: The item about to be streamed, with its stream details resolved.
        :param player: The player that plays the item.
        """
        assert queue_item.streamdetails is not None
        if queue_item.streamdetails.tail_overlap is not None:
            # a declared overlap plays into the item it was planned against,
            # whatever the queue's crossfade setting
            crossfade_mode = CrossfadeMode.VOICE_OVER
        elif queue_item.media_type != MediaType.TRACK:
            crossfade_mode = CrossfadeMode.DISABLED
        else:
            # a realtime source gets a fade decided from what its boundary
            # can actually deliver (see _select_buffered_crossfade)
            crossfade_mode = self.get_crossfade_mode(queue)
        if (
            crossfade_mode != CrossfadeMode.DISABLED
            and PlayerFeature.GAPLESS_PLAYBACK not in player.supported_features
        ):
            if crossfade_mode == CrossfadeMode.VOICE_OVER:
                self.logger.debug(
                    "Ignoring the tail overlap of %s: player %s does not play gapless",
                    queue_item.name,
                    player.display_name,
                )
            else:
                self.logger.warning(
                    "Crossfade disabled: Player %s does not support gapless playback, "
                    "consider enabling flow mode to enable crossfade on this player.",
                    player.display_name,
                )
            crossfade_mode = CrossfadeMode.DISABLED
        return crossfade_mode

    def _update_audio_processing_context(
        self,
        queue: PlayerQueue,
        queue_item: QueueItem,
        pcm_format: AudioFormat,
        overlay_enabled: bool,
        session_id: str | None = None,
    ) -> None:
        """
        Store the shared processing context selected for a queue item.

        Our own crossfade is left out on purpose: only the audio layer knows whether
        one really happens, and it reports that itself once the boundary has decided.
        A crossfade the source performs is the exception - the audio layer never sees
        that one, so it is carried here.

        :param queue: Active player queue.
        :param queue_item: Queue item being prepared.
        :param pcm_format: Shared PCM format leaving queue processing.
        :param overlay_enabled: Whether an overlay is mixed into this stream.
        :param session_id: Queue session that owns processing-detail updates.
        """
        if queue_item.streamdetails is None:
            return
        queue_data = self.mass.player_queues.queue_data_or_none(queue.queue_id)
        if (
            queue_data is None
            or (processing_session_id := session_id or queue_data.session_id) is None
            or queue_data.session_id != processing_session_id
        ):
            return
        self.audio_processing.start_session(queue.queue_id, processing_session_id)
        self.audio_processing.update_item_context(
            queue_id=queue.queue_id,
            session_id=processing_session_id,
            queue_item_id=queue_item.queue_item_id,
            queue_processing=AudioQueueProcessing(
                pcm_format=pcm_format,
                playback_speed=cast(
                    "float",
                    queue_item.extra_attributes.get("playback_speed", 1.0),
                ),
                crossfade_mode=CrossfadeMode.DISABLED,
                overlay_active=overlay_enabled,
            ),
            alters_audio=queue_item.streamdetails.fade_in,
        )

    def _update_audio_source_processing_context(
        self,
        session: AudioSourceSession,
        provider: AudioSourceMixin,
    ) -> None:
        """
        Publish source-owned processing for a live AudioSource.

        :param session: Active source session to publish.
        :param provider: Provider delivering the live source.
        """
        if session.streamdetails is None:
            return
        self.audio_processing.update_source_context(
            session.player_id,
            session.playback_session_id,
            crossfade_enabled=provider.delivers_crossfaded_audio(session.streamdetails),
            volume_normalization_enabled=provider.delivers_normalized_audio(session.streamdetails),
        )

    def _announcement_requires_content_length(
        self, player_id: str, announce_data: AnnounceData
    ) -> bool:
        """
        Return whether an announcement stream must be served with a fixed content length.

        Announcement urls are registered under the id of the player, but the stream
        may be fetched by one of its protocols; the protocol that performs the fetch
        tells whether it needs one.
        """
        announce_player = None
        if announce_player_id := announce_data.get("announce_player_id"):
            announce_player = self.mass.players.get_protocol(announce_player_id)
        if announce_player is None and (player := self.mass.players.get_player(player_id)):
            announce_player = player.resolve_output_protocol()
        if announce_player is None:
            return False
        return announce_player.requires_content_length

    def _icy_framing(
        self,
        request: web.Request,
        current_item: Callable[[], QueueItem | None],
        *,
        full: bool,
    ) -> _IcyFraming | None:
        """
        Return the ICY framing of a stream, None when the player does not ask for metadata.

        :param request: The stream request.
        :param current_item: Returns the item the stream plays at the moment it is called.
        :param full: Whether to add the image of the item.
        """
        if request.headers.get("Icy-MetaData", "") != "1":
            return None
        return _IcyFraming(self.audio_analysis, current_item, full=full)

    def _get_flow_start_item(self, queue: PlayerQueue, queue_item_id: str) -> QueueItem | None:
        """
        Return the item a flow stream of the queue's current session starts at.

        :param queue: The queue to stream.
        :param queue_item_id: The item the session started at.
        """
        queue_data = self.mass.player_queues.queue_data(queue.queue_id)
        if queue_data.flow_mode_stream_log and queue.current_item:
            # a stream of this session already played, so this is a player that reconnects
            # or restarts its stream: it continues at the item that plays now
            queue_item_id = queue.current_item.queue_item_id
        return self.mass.player_queues.get_item(queue.queue_id, queue_item_id)

    async def _finish_flow_stream(
        self,
        request: web.Request,
        resp: web.StreamResponse,
        queue_id: str,
        session_id: str,
        protocol: PlayerProtocol,
    ) -> None:
        """
        Close a fully served flow stream, giving the player time to drain when it ends the queue.

        :param request: The flow stream request.
        :param resp: The flow stream response, already fully written.
        :param queue_id: Id of the queue the flow stream belongs to.
        :param session_id: Stream session this response was opened for.
        :param protocol: The output protocol that requested the flow stream.
        """
        if self.mass.player_queues.flow_queue_exhausted(queue_id, session_id):
            # the player is still holding audio it has not rendered yet and drops that as
            # soon as the stream ends, so let it play out first.
            # a flow that ends to be restarted right away gets no such grace: there the
            # player should go idle as soon as possible so the next stream can start.
            self.logger.debug(
                "Flow stream for queue %s reached the end of the queue - holding the "
                "connection open (at most %ss) until the player played out its buffer",
                queue_id,
                FLOW_STREAM_MAX_LEAD_OUT_SECONDS,
            )
            for _ in range(FLOW_STREAM_MAX_LEAD_OUT_SECONDS):
                if request.transport is None or self.mass.player_queues.flow_stream_played_out(
                    queue_id, session_id, protocol
                ):
                    break
                await asyncio.sleep(1)
        # aiohttp derives keep-alive from the request, so the 'Connection: close' we
        # advertise is relayed to the player but never applied to the response itself.
        # Without this the player is left waiting on a stream that already ended.
        resp.force_close()

    def _watch_lost_stream(
        self,
        request: web.Request,
        queue_data: PlayerQueueData,
        session_id: str,
        protocol: PlayerProtocol,
        queue_item_id: str | None = None,
    ) -> None:
        """
        Restart the queue of a stream its player closed, unless the player asks for it again.

        For a stream that does not end by itself. The queue restarts where it plays now when
        the player has no stream of the session open again after LOST_STREAM_GRACE seconds.
        A player that is still connected or was stopped, or a session the queue moved past,
        restarts nothing.

        :param request: The stream request whose response ended.
        :param queue_data: The server-side record of the queue the stream belongs to.
        :param session_id: Stream session the response was opened for.
        :param protocol: The output protocol that requested the stream.
        :param queue_item_id: The item of a single item stream, which only restarts while it
            is still the current item of the queue; None for a flow stream.
        """
        if (
            request.transport is not None
            or queue_data.session_id != session_id
            or (protocol.player and protocol.player.stop_called)
        ):
            return
        queue = queue_data.queue
        player_id = request.match_info["player_id"]
        self.logger.debug(
            "Player %s closed its stream of %s: restarting playback unless it asks for the "
            "stream again within %s seconds",
            protocol.display_name,
            queue.display_name,
            LOST_STREAM_GRACE,
        )
        self.mass.call_later(
            LOST_STREAM_GRACE,
            self._restart_lost_stream_unless_reopened,
            queue.queue_id,
            session_id,
            player_id,
            queue_item_id,
            task_id=f"lost_stream_{queue.queue_id}_{player_id}",
        )

    async def _restart_lost_stream_unless_reopened(
        self, queue_id: str, session_id: str, player_id: str, queue_item_id: str | None = None
    ) -> None:
        """
        Restart a queue whose player lost its stream, unless the player has one open again.

        :param queue_id: The queue the lost stream belongs to.
        :param session_id: Stream session of the lost stream.
        :param player_id: The id the player requested the lost stream under.
        :param queue_item_id: The item of a lost single item stream; None for a flow stream.
        """
        if self._stream_reopened(queue_id, session_id, player_id):
            return
        protocol = self.mass.players.get_output_protocol(player_id)
        if protocol is not None and protocol.needs_poll:
            # a player without state events may have been stopped at the device since its
            # last poll
            try:
                await protocol.poll()
            except PlayerUnavailableError:
                self.logger.debug(
                    "Not restarting the lost stream of %s: it is unavailable",
                    protocol.display_name,
                )
                return
            except Exception as err:
                self.logger.warning(
                    "Not restarting the lost stream of %s: polling it failed: %s",
                    protocol.display_name,
                    err,
                    exc_info=err if self.logger.isEnabledFor(10) else None,
                )
                return
            await asyncio.sleep(LOST_STREAM_POLL_SETTLE)
            if self._stream_reopened(queue_id, session_id, player_id):
                return
        self.mass.player_queues.restart_lost_flow_stream(
            queue_id, session_id, only_while_playing=True, queue_item_id=queue_item_id
        )

    def _stream_reopened(self, queue_id: str, session_id: str, player_id: str) -> bool:
        """
        Return whether a player has a stream of a session open again.

        :param queue_id: The queue the stream belongs to.
        :param session_id: Stream session of the stream.
        :param player_id: The id the player requested the stream under.
        """
        return any(
            entry_session_id == session_id
            and request.method == "GET"
            and request.match_info.get("player_id") == player_id
            and request.transport is not None
            for entry_session_id, request in self._open_item_streams.get(queue_id) or []
        )

    def _requested_item_ids(
        self,
        queue_id: str,
        session_id: str,
        after: tuple[str, web.Request] | None = None,
    ) -> set[str]:
        """
        Return the ids of the queue items that players still have an open GET request for.

        :param queue_id: The queue whose stream requests to look at.
        :param session_id: The playback session the requests must belong to.
        :param after: Only count the requests that came in after this registered one.
        """
        entries = self._open_item_streams.get(queue_id) or []
        if after is not None:
            entries = entries[entries.index(after) + 1 :] if after in entries else []
        # a request whose player closed the connection no longer counts, even while its
        # handler has yet to notice that on its next write
        return {
            _request_queue_item_id(request)
            for entry_session_id, request in entries
            if entry_session_id == session_id
            and request.method == "GET"
            and request.transport is not None
        }

    def _ended_item_ids(self, queue_id: str, session_id: str) -> set[str]:
        """
        Return the items whose GET requests ended since the player last asked for another one.

        :param queue_id: The queue the requests belong to.
        :param session_id: The playback session the requests belong to; what an earlier
            session recorded is dropped.
        """
        record = self._ended_item_streams.get(queue_id)
        if record is None or record[0] != session_id:
            record = self._ended_item_streams[queue_id] = (session_id, set())
        return record[1]

    def _mark_served_to_end(self, queue_id: str, session_id: str, queue_item_id: str) -> None:
        """
        Record that all of the audio of a queue item went out to a player.

        :param queue_id: The queue the item belongs to.
        :param session_id: The playback session the item was streamed in; what an earlier
            session recorded is dropped.
        :param queue_item_id: The queue item.
        """
        record = self._items_served_to_end.get(queue_id)
        if record is None or record[0] != session_id:
            record = self._items_served_to_end[queue_id] = (session_id, set())
        record[1].add(queue_item_id)

    async def _pace_live_item_stream(
        self,
        audio_input: AsyncGenerator[bytes],
        pcm_format: AudioFormat,
        queue_id: str,
        session_id: str,
        queue_item_id: str,
        profile: PacingProfile,
    ) -> AsyncGenerator[bytes]:
        """
        Pace a track that follows DSP changes from when the player runs out of the one before.

        :param audio_input: The track's PCM stream after the live DSP stage.
        :param pcm_format: The format of the PCM stream.
        :param queue_id: The queue the track plays in.
        :param session_id: The playback session the track plays in.
        :param queue_item_id: The queue item of the track.
        :param profile: The kind of source the track comes from, which sets its head start.
        """
        # Do not remove this pacing to "fix" slow buffering. See the usage policy.
        # A DSP change is only heard once the audio buffered ahead has played, and a
        # player that fetches a track once the one before is downloaded still holds the
        # rest of that one, so the pace starts when that rest has played.
        pace, burst, catchup = output_pace(profile)
        start_time = self.mass.loop.time()
        ended = self._live_item_stream_ends.get(queue_id)
        if ended is not None and ended.session_id == session_id:
            start_time = max(start_time, ended.time)
        seconds = 0.0
        async with (
            aclosing(audio_input),
            aclosing(
                realtime_pcm_pacer(audio_input, pcm_format, burst, pace, start_time, catchup)
            ) as paced,
        ):
            async for chunk in paced:
                seconds += len(chunk) / pcm_format.pcm_sample_size
                yield chunk
        self._live_item_stream_ends[queue_id] = _LiveItemStreamEnd(
            session_id, start_time + seconds, queue_item_id, seconds
        )

    def _heard_at(
        self, player: PlayerProtocol, item: tuple[str, str, str] | None, seconds: float
    ) -> float | None:
        """
        Return the event loop time a player plays a position of a stream it is served.

        :param player: The protocol the stream is served to.
        :param item: The queue id, session id and queue item id of a stream of one queue item,
            None for a stream the player plays for as long as it reads it.
        :param seconds: The position in seconds of audio from the start of the stream.
        :return: None when the position the player reports does not tell.
        """
        if (
            player.playback_state != PlaybackState.PLAYING
            or (position := player.corrected_elapsed_time) is None
        ):
            return None
        ahead = seconds - position
        if item is not None:
            queue_id, session_id, queue_item_id = item
            queue = self.mass.player_queues.get(queue_id)
            if queue is None or (playing := queue.current_item) is None:
                return None
            ended = self._live_item_stream_ends.get(queue_id)
            if ended is not None and ended.session_id != session_id:
                ended = None
            if ended is not None and ended.queue_item_id == queue_item_id:
                # an earlier stream of the same item, as with repeat one. The position does not
                # tell which of the two the player plays
                return None
            if playing.queue_item_id != queue_item_id:
                # the player still plays the item before, which the position it reports is in
                if ended is None or ended.queue_item_id != playing.queue_item_id:
                    return None
                ahead += ended.seconds
        return self.mass.loop.time() + max(0.0, ahead)

    async def _release_abandoned_item_sources(
        self, queue_id: str, session_id: str, queue_data: PlayerQueueData
    ) -> None:
        """
        Release the sources of the tracks a player moved away from to ask for another one.

        These are the track it fetched last, the tracks whose requests ended since it last
        asked for another one and the tracks it hung up on, unless an open request still
        streams them.

        :param queue_id: The queue the player streams.
        :param session_id: The playback session the player streams in.
        :param queue_data: The queue's server-side record.
        """
        candidate_ids = set(self._ended_item_ids(queue_id, session_id))
        if queue_data.last_served_item_id is not None:
            candidate_ids.add(queue_data.last_served_item_id)
        # a player that hung up before its first audio left a request that has not ended
        # yet, while its source may already hold the slot
        candidate_ids.update(
            _request_queue_item_id(request)
            for entry_session_id, request in self._open_item_streams.get(queue_id) or []
            if entry_session_id == session_id
            and request.method == "GET"
            and request.transport is None
        )
        for item_id in candidate_ids:
            # checked anew for every track, as each release suspends while the source stops
            if queue_data.session_id != session_id:
                return
            if item_id in self._requested_item_ids(queue_id, session_id):
                # still, or again, streamed: it keeps its source and stays recorded
                continue
            self._ended_item_ids(queue_id, session_id).discard(item_id)
            await self.mass.player_queues.release_failed_item_source(queue_id, item_id)

    def _log_request(self, request: web.Request) -> None:
        """Log request."""
        if self.logger.isEnabledFor(VERBOSE_LOG_LEVEL):
            self.logger.log(
                VERBOSE_LOG_LEVEL,
                "Got %s request to %s from %s\nheaders: %s\n",
                request.method,
                request.path,
                request.remote,
                redact_sensitive_headers(request.headers),
            )
        else:
            self.logger.debug(
                "Got %s request to %s from %s (HTTP/%s.%s, connection: %s)",
                request.method,
                request.path,
                request.remote,
                request.version.major,
                request.version.minor,
                request.headers.get("Connection", "-"),
            )

    async def _reload_network_dependent_providers(self) -> None:
        """Reload the providers that captured the streamserver network, if it changed."""
        previous = self._network_fingerprint
        current = (
            self._bind_ip,
            str(self.publish_ip),
            cast("int", self.publish_port),
            tuple(self._publish_addresses),
        )
        if previous is None or previous == current:
            self._network_fingerprint = current
            return
        # these providers bind or advertise the network while they load, so a plain
        # reload is what moves them over - they share no lighter rebind path
        instance_ids = [
            prov.instance_id
            for prov in self.mass.providers
            if prov.reload_on_streams_network_change
        ]
        for instance_id in instance_ids:
            try:
                config = await self.mass.config.get_provider_config(instance_id)
                self.logger.info(
                    "Streamserver network changed, reloading provider %s",
                    config.name or config.domain,
                )
                await self.mass.load_provider_config(config)
            except Exception as err:
                self.logger.warning(
                    "Error reloading provider %s: %s",
                    instance_id,
                    str(err) or err.__class__.__name__,
                    exc_info=err,
                )
        # only mark the new network as applied once the loop completed, so a run cut short
        # by a second config change runs again on the next reload
        self._network_fingerprint = current

    def _setup_derived_loggers(self, config: CoreConfig) -> None:
        """Set up the log level of the audio, ffmpeg and smart fades loggers."""
        # copy log level to audio/ffmpeg loggers
        self.audio.logger.setLevel(self.logger.level)
        FFMPEG_LOGGER.setLevel(self.logger.level)
        log_level = str(config.get_value(CONF_SMART_FADES_LOG_LEVEL))
        if log_level == "GLOBAL":
            self.audio.smart_fades_mixer.logger.setLevel(self.logger.level)
        else:
            self.audio.smart_fades_mixer.logger.setLevel(log_level)

    def _resolve_publish_state(self, bind_ip: str, publish_candidates: tuple[str, ...]) -> None:
        """
        Resolve the addresses and base URL to advertise for the given bind address.

        Reads ``self.publish_port``, so set that first.

        :param bind_ip: Address the streamserver binds to (a wildcard means all interfaces).
        :param publish_candidates: Host addresses reachable from the local network, ranked.
        """
        self._bind_ip = bind_ip
        self._publish_addresses = _get_publish_addresses(
            bind_ip, self._configured_publish_ip, publish_candidates
        )
        # the single address players are handed, taken from the top of the ranked list
        self.publish_ip = self._publish_addresses[0]
        self._base_url = f"http://{format_ip_for_url(self.publish_ip)}:{self.publish_port}"

    async def _handle_info_request(self, request: web.Request) -> web.Response:
        """Answer a reachability probe with this server's id."""
        # a browser on the local network checks whether the published address leads to
        # this server; the id is public already, the webserver's /info reports it too
        return web.json_response({"server_id": self.mass.server_id}, headers=_INFO_CORS_HEADERS)

    async def _handle_info_preflight(self, request: web.Request) -> web.Response:
        """Answer the CORS preflight a browser may send ahead of a probe."""
        return web.Response(status=204, headers=_INFO_CORS_HEADERS)

    def _needs_flow_mode(self, queue_id: str, protocol_player: PlayerProtocol | None) -> bool:
        """
        Return whether a plugin's requirements put the queue in flow mode on this player.

        :param queue_id: Queue about to be streamed.
        :param protocol_player: The player (protocol) that will render the stream.
        """
        if self.flow_mode_required(queue_id):
            return True
        # mixed boundaries only need flow mode on a player that cannot play gapless
        return (
            self.boundary_mix_required(queue_id)
            and protocol_player is not None
            and not protocol_player.supports_feature(PlayerFeature.GAPLESS_PLAYBACK)
        )

    def _station_is_lossy(self, media: PlayerMedia) -> bool:
        """
        Return whether the media is a radio station of a queue that is known to send lossy audio.

        :param media: The media to stream.
        """
        if media.media_type != MediaType.RADIO or not media.source_id or not media.queue_item_id:
            return False
        queue_item = self.mass.player_queues.get_item(media.source_id, media.queue_item_id)
        # the stream details of an item are loaded once it starts or is up next; an item
        # that starts has been probed by then, so the codec it really sends is known
        if queue_item is None or queue_item.streamdetails is None:
            return False
        audio_format = queue_item.streamdetails.audio_format
        codec = (
            audio_format.codec_type
            if audio_format.codec_type != ContentType.UNKNOWN
            else audio_format.content_type
        )
        return codec in LOSSY_RADIO_CODECS

    @staticmethod
    def _set_required(
        owners: dict[str, set[str]], queue_id: str, owner: str, required: bool
    ) -> None:
        """
        Record or release one owner's requirement on a queue.

        :param owners: The registry of owners per queue.
        :param queue_id: Queue the requirement applies to.
        :param owner: Identifier of the requester.
        :param required: True to record the requirement, False to release it.
        """
        if required:
            owners.setdefault(queue_id, set()).add(owner)
            return
        if (queue_owners := owners.get(queue_id)) is None:
            return
        queue_owners.discard(owner)
        if not queue_owners:
            del owners[queue_id]


class _IcyFraming:
    """Frames the titles of what a stream plays into its audio, as ICY metadata."""

    def __init__(
        self,
        audio_analysis: AudioAnalysisController,
        current_item: Callable[[], QueueItem | None],
        *,
        full: bool,
    ) -> None:
        """
        Initialize the framing of one stream.

        :param audio_analysis: The controller that tells the metadata shown for a stream.
        :param current_item: Returns the item the stream plays at the moment it is called.
        :param full: Whether to add the image of the item.
        """
        self._audio_analysis = audio_analysis
        self._current_item = current_item
        self._full = full
        self._interval = 256000 if full else 16384
        self._bytes_until_meta = self._interval

    @property
    def headers(self) -> dict[str, str]:
        """Return the response headers that announce the metadata to the player."""
        return {**ICY_HEADERS, "icy-metaint": str(self._interval)}

    def frame(self, chunk: bytes) -> Iterator[bytes]:
        """
        Yield a chunk of audio in the parts to write, a metadata block at every interval.

        :param chunk: The next audio of the stream.
        """
        while chunk:
            head, chunk = chunk[: self._bytes_until_meta], chunk[self._bytes_until_meta :]
            yield head
            self._bytes_until_meta -= len(head)
            if self._bytes_until_meta == 0:
                yield _icy_metadata_block(
                    self._audio_analysis, self._current_item(), full=self._full
                )
                self._bytes_until_meta = self._interval


def _icy_metadata_block(
    audio_analysis: AudioAnalysisController, current_item: QueueItem | None, *, full: bool
) -> bytes:
    """
    Return the length-prefixed ICY metadata block for the item a stream plays.

    :param audio_analysis: The controller that tells the metadata shown for a stream.
    :param current_item: The item the stream plays, if any.
    :param full: Whether to add the image of the item.
    """
    stream_metadata = (
        audio_analysis.shown_stream_metadata(current_item.streamdetails)
        if current_item and current_item.streamdetails
        else None
    )
    if stream_metadata and stream_metadata.title:
        title = (
            f"{stream_metadata.artist} - {stream_metadata.title}"
            if stream_metadata.artist
            else stream_metadata.title
        )
    elif current_item and current_item.name:
        title = current_item.name
    else:
        title = "Music Assistant"
    metadata = f"StreamTitle='{title}';".encode()
    if full and current_item and current_item.image:
        metadata += f"StreamURL='{current_item.image.path}'".encode()
    while len(metadata) % 16 != 0:
        metadata += b"\x00"
    return chr(len(metadata) // 16).encode() + metadata


def _same_ip_family(ip: str, other_ip: str) -> bool:
    """Return whether two addresses belong to the same IP family."""
    return (":" in ip) == (":" in other_ip)


def _is_valid_publish_ip(value: ConfigValueType) -> bool:
    """Return whether a configured publish IP value is usable: auto, empty or an IP address."""
    if not value or value == CONF_VALUE_AUTO:
        return True
    if not isinstance(value, str):
        return False
    # consumers hand the publish IP to APIs that only take IP literals (mDNS, AirPlay),
    # so a hostname is rejected rather than resolved
    try:
        ip_address(value)
    except ValueError:
        return False
    return True


def _request_queue_item_id(request: web.Request) -> str:
    """Return the queue item a registered stream request plays, however its URL named it."""
    # a request addressed by queue position resolved its item on the way in; the id and
    # flow routes name it in the URL
    return request.get(_REQUEST_QUEUE_ITEM_ID) or request.match_info["queue_item_id"]


def _root_cause(err: BaseException) -> BaseException:
    """Return the deepest error in a chain of re-raises that still says something."""
    # a bare TimeoutError() ends plenty of chains: taking it would report nothing
    deepest = err
    while (cause := err.__cause__) is not None:
        err = cause
        if str(err):
            deepest = err
    return deepest
