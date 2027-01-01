"""
Controller to stream audio to players.

The streams controller hosts a basic, unprotected HTTP-only webserver
purely to stream audio packets to players.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from dataclasses import dataclass, replace
from functools import partial, wraps
from ipaddress import ip_address
from math import ceil
from typing import TYPE_CHECKING, Any, NamedTuple, NoReturn, cast

from aiofiles.os import wrap
from aiohttp import web
from mashumaro import DataClassDictMixin
from music_assistant_models.audio_processing import AudioQueueProcessing
from music_assistant_models.auth import Scope
from music_assistant_models.config_entries import (
    ConfigActionResult,
    ConfigEntry,
    ConfigValueOption,
    ConfigValueType,
)
from music_assistant_models.enums import (
    ConfigEntryType,
    ContentType,
    CrossfadeMode,
    MediaType,
    PlaybackState,
    PlayerFeature,
    ProviderType,
    VolumeNormalizationMode,
)
from music_assistant_models.errors import (
    AudioError,
    InvalidDataError,
    MediaNotFoundError,
    ProviderUnavailableError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)
from music_assistant_models.helpers import get_global_cache_value
from music_assistant_models.media_items import AudioFormat

from music_assistant.constants import (
    CACHE_ATTR_LIBSOXR_PRESENT,
    CONF_ANALYSIS_SPEED,
    CONF_BIND_IP,
    CONF_BIND_PORT,
    CONF_CROSSFADE_MODE,
    CONF_ENTRY_LOG_LEVEL,
    CONF_ENTRY_VOLUME_NORMALIZATION_TARGET,
    CONF_LOG_LEVEL,
    CONF_PUBLISH_IP,
    CONF_SMART_CROSSFADE_STYLE,
    CONF_VALUE_ALL_NETWORKS,
    CONF_VALUE_AUTO,
    CONF_VOLUME_NORMALIZATION_FIXED_GAIN_RADIO,
    CONF_VOLUME_NORMALIZATION_FIXED_GAIN_TRACKS,
    CONF_VOLUME_NORMALIZATION_RADIO,
    CONF_VOLUME_NORMALIZATION_TRACKS,
    DEFAULT_HOST,
    DEFAULT_STREAM_HEADERS,
    DLNA_CONTENT_FEATURES,
    DLNA_CONTENT_FEATURES_FILE,
    DLNA_CONTENT_FEATURES_REALTIME,
    ICY_HEADERS,
    MASS_LOGO_ONLINE,
    VERBOSE_LOG_LEVEL,
    WILDCARD_BIND_IPS,
    AnalysisSpeed,
    IcyMetadata,
    SmartCrossfadeStyle,
)
from music_assistant.controllers.players.helpers import AnnounceData
from music_assistant.controllers.streams.analysis_worker_settings import (
    handle_worker_config_action,
    worker_config_entries,
)
from music_assistant.controllers.streams.announcements import (
    DEFAULT_RENDER_TIMEOUT,
    AnnouncementRenderer,
)
from music_assistant.controllers.streams.audio import (
    StreamsAudio,
    bit_depth_of_source,
    fade_window_seconds,
    overlay_mixed_in,
    tail_crossfade_mode,
)
from music_assistant.controllers.streams.audio_analysis import AudioAnalysisController
from music_assistant.controllers.streams.audio_processing import (
    AudioProcessingManager,
    passthrough_output_plan,
)
from music_assistant.controllers.streams.constants import (
    CONF_ALLOW_CROSSFADE_SAME_ALBUM,
    CONF_BUFFER_SIZE,
    CONF_BUFFER_SIZE_DEFAULT,
    CONF_SMART_FADES_LOG_LEVEL,
    CONF_STREAM_SOURCE_MODE,
    CONF_UPGRADE_BELOW_QUALITY,
    DEFAULT_ITEM_AUDIO_FORMAT,
    DEFAULT_PORT,
    DEFAULT_VOLUME_NORMALIZATION_MODE,
    FILE_HEAD_START,
    ICY_WRITE_SIZE,
    NEXT_ITEM_LEAD_SECONDS,
    OUTCOME_ONLY_NORMALIZATION_MODES,
    STREAM_HEAD_START,
    BufferSize,
    PacingProfile,
    get_available_buffer_sizes,
    get_standard_crossfade_duration,
    output_pace,
    output_pacing_args,
    pacing_profile,
)
from music_assistant.controllers.streams.declared_length import (
    StreamPart,
    asked_stream_part,
    declared_stream_size,
    declared_wav_data_size,
)
from music_assistant.controllers.streams.delivery import (
    ItemDelivery,
    item_stream_mix_refusal,
    multi_channel_codecs,
)
from music_assistant.controllers.streams.errors import RadioStreamRefusedError, root_cause
from music_assistant.controllers.streams.file_stream import (
    FILE_CODECS,
    MAX_FILL_SECONDS,
    SOURCE_LENGTH_WAIT,
    FileStream,
    declared_frames,
    is_connected,
    parse_range,
    player_hangs_up,
)
from music_assistant.controllers.streams.hls_stream import (
    HLS_CODECS,
    INIT_SEGMENT_NAME,
    MEDIA_PLAYLIST_NAME,
    PLAYLIST_NAME,
    ROUND_QUERY,
    SEGMENT_SUFFIX,
    START_QUERY,
    HlsStream,
    encode_format_of,
    encoder_args,
)
from music_assistant.controllers.streams.kept_streams import (
    KeptStreamKey,
    KeptStreams,
)
from music_assistant.controllers.streams.live_announcements import (
    LIVE_ANNOUNCEMENT_STREAM_PATH,
    LiveAnnouncementManager,
)
from music_assistant.controllers.streams.live_hls_stream import (
    LIVE_SEGMENT_SECONDS,
    LiveHlsStream,
)
from music_assistant.controllers.streams.live_sources import AudioSourceStream, LiveSources
from music_assistant.controllers.streams.mixed_track import SMART_FADE_STRETCH, MixedTrack
from music_assistant.controllers.streams.queue_stream_requests import (
    REQUEST_QUEUE_ITEM_ID,
    QueueStreamRequests,
)
from music_assistant.controllers.streams.source_length import (
    source_length_is_known,
    source_length_is_pending,
)
from music_assistant.controllers.streams.stream_sources import StreamSourceMode, UpgradeQuality
from music_assistant.controllers.streams.visualizer import VisualizerRelay, VisualizerSource
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.api import api_command
from music_assistant.helpers.audio import (
    get_mime_type,
    pcm_container_bit_depth,
    realtime_pcm_pacer,
)
from music_assistant.helpers.ffmpeg import (
    CACHE_ATTR_FFMPEG_VERSION,
    check_ffmpeg_version,
    get_ffmpeg_stream,
    get_layout_stream_channels,
)
from music_assistant.helpers.ffmpeg import LOGGER as FFMPEG_LOGGER
from music_assistant.helpers.player import get_shown_as
from music_assistant.helpers.throttle_retry import (
    RequestPriority,
    request_priority,
    set_request_priority,
)
from music_assistant.helpers.util import (
    format_ip_for_url,
    get_interface_names,
    get_ip_addresses,
    get_ip_per_network,
    get_publish_ip_candidates,
    get_source_ip_for_target,
    sanitize_http_header_value,
)
from music_assistant.helpers.webserver import Webserver, redact_sensitive_headers
from music_assistant.models.core_controller import CoreController
from music_assistant.models.music_provider import MusicProvider, ProviderStreamLimitError
from music_assistant.models.player_protocol import Delivery, PlaybackQuirk

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterator

    from music_assistant_models.config_entries import CoreConfig
    from music_assistant_models.media_items import Audiobook, PodcastEpisode, Track
    from music_assistant_models.player import PlayerMedia
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.controllers.player_queues.state import PlayerQueueData
    from music_assistant.controllers.streams.passthrough import PassthroughFile
    from music_assistant.helpers.ffmpeg import FlowLayout
    from music_assistant.helpers.json import SerializableType
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player_protocol import PlayerProtocol


isfile = wrap(os.path.isfile)

# the headers of every part of an HLS stream, which has a length of its own. A Cast receiver
# fetches the parts from the web page of its app, which only reads what allows its origin
_HLS_HEADERS = {
    "Server": DEFAULT_STREAM_HEADERS["Server"],
    "Cache-Control": "no-cache",
    "Access-Control-Allow-Origin": "*",
}

# the parts of an HLS stream: its playlists, its init segment and its segments
_HLS_PART_PATTERN = (
    f"{re.escape(PLAYLIST_NAME)}|{re.escape(MEDIA_PLAYLIST_NAME)}"
    f"|{re.escape(INIT_SEGMENT_NAME)}|\\d+{re.escape(SEGMENT_SUFFIX)}"
)

# the most bytes of one field of an ICY metadata block: the title of a stream or the url of
# its image. A block holds at most 255 * 16 bytes, its length byte counting units of 16
_ICY_FIELD_MAX_BYTES = 1024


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
        self.visualizer = VisualizerSource(mass, self.logger)
        self.visualizer_relay = VisualizerRelay(mass, self.logger, self.visualizer)
        self._bind_ip: str = "0.0.0.0"  # noqa: S104 - listen on all interfaces by default
        self._use_all_networks = False
        self._base_url: str = ""
        # the address and port players are handed, set in setup
        self.publish_ip: str
        self.publish_port: int
        self._configured_publish_ip: str | None = None
        # every address players may reach this host on, best candidate first; publish_ip is
        # the first of them and the network fingerprint watches the whole list for changes
        self._publish_addresses: list[str] = []
        # the network as it was at the previous setup, to spot a runtime change
        self._network_fingerprint: (
            tuple[str, bool, str, int, tuple[str, ...]] | tuple[()] | None
        ) = None
        self.audio = StreamsAudio(mass)
        self.audio_processing = AudioProcessingManager(mass)
        self._audio_analysis = AudioAnalysisController(self)
        # The tracks that players fetch as a file, and as an HLS stream
        self._file_streams: KeptStreams[FileStream] = KeptStreams()
        self._hls_streams: KeptStreams[HlsStream] = KeptStreams()
        # The live HLS streams players fetch: of queue items and the flow stream of a queue,
        # which is kept under the item it starts with
        self._live_hls_streams: KeptStreams[LiveHlsStream] = KeptStreams()
        self._live_sources = LiveSources(self)
        self._item_delivery = ItemDelivery(self)
        self._queue_stream_requests = QueueStreamRequests(self)
        # Per queue, the last track paced through the live DSP stage and handed over in full
        self._live_item_stream_ends: dict[str, _LiveItemStreamEnd] = {}
        # Number of queue streams (single item or flow) actively serving a player right now,
        # and of live source streams, counted for the http routes and the raw-PCM get_stream
        # helper alike. Audio analysis reads this (via audio_analysis.playback_active) to yield
        # CPU while such a stream is live. Announcements are a separate path that never runs
        # analysis.
        self._active_output_streams = 0
        # owners (e.g. a plugin) that require the item boundaries of a queue mixed, by queue id
        self._boundary_mix_owners: dict[str, set[str]] = {}

    @property
    def audio_analysis(self) -> AudioAnalysisController:
        """Return the AudioAnalysisController instance."""
        return self._audio_analysis

    def output_stream_active(self) -> bool:
        """Return whether a stream of a queue or of a live source is actively serving a player."""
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

    @property
    def use_all_networks(self) -> bool:
        """
        Return whether the user has players on the networks of containers, VMs or VPNs as well.

        Only set while no specific bind IP is; without it those networks are left out.
        """
        return self._use_all_networks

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

    async def get_source_ips(self) -> list[str]:
        """
        Return the local source IPv4 addresses that together reach every player-facing network.

        For callers that have no single device to aim at, such as a network search or a
        multicast sender. There is one address per network, so a device on it is not reached
        twice, and only one when the user configured a bind IP.

        Returns an empty list when there is no IPv4 address to pin (an IPv6 bind IP, or a host
        without a network), which the caller must read as "let the routing table decide".
        """
        if self._bind_ip and self._bind_ip not in WILDCARD_BIND_IPS:
            return [self._bind_ip] if _same_ip_family(self._bind_ip, DEFAULT_HOST) else []
        return await self.get_announce_ips()

    async def get_announce_ips(self) -> list[str]:
        """
        Return the local source IPv4 addresses that together reach every local network.

        For announcing this server to its clients, which are not necessarily on the network the
        user picked for the players. There is one address per network, and none on a host
        without a network, which the caller must read as "let the routing table decide".
        """
        # a host can be on one network twice, e.g. over both ethernet and wifi: the candidates
        # are ranked, so the first address of a network is the best one
        candidates = await (
            get_ip_addresses() if self._use_all_networks else get_publish_ip_candidates()
        )
        return list((await get_ip_per_network(candidates)).values())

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
    def smart_fades_use_analysis(self) -> bool:
        """
        Return whether smart crossfade uses the analysis of the tracks on this server.

        Requires a large-enough audio buffer (at least balanced) and a loaded
        smart fades audio analysis provider. Otherwise smart crossfade only listens
        to how a track ends and the next one starts.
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

        Disabled while crossfade is off for the queue, else the crossfade_mode setting. Smart
        is the default where it uses the analysis of the tracks, standard elsewhere.

        :param queue: The queue to return the crossfade mode for.
        """
        if not queue.crossfade_enabled:
            return CrossfadeMode.DISABLED
        default_mode = (
            CrossfadeMode.SMART_CROSSFADE
            if self.smart_fades_use_analysis
            else CrossfadeMode.STANDARD_CROSSFADE
        )
        mode = self.mass.config.get_effective_player_queue_config_value(
            queue.queue_id, CONF_CROSSFADE_MODE, default_mode
        )
        if mode == CrossfadeMode.SMART_CROSSFADE:
            return CrossfadeMode.SMART_CROSSFADE
        return CrossfadeMode.STANDARD_CROSSFADE

    def plans_smart_fades(self, queue_id: str) -> bool:
        """
        Return whether the smart crossfades of a queue are planned from the analysis of the tracks.

        They are not without the analysis, nor on a queue that is set to radio style. Says
        nothing of the crossfade mode of the queue.

        :param queue_id: The queue to return it for.
        """
        return self.smart_fades_use_analysis and not self.plays_radio_style(queue_id)

    def plays_radio_style(self, queue_id: str | None) -> bool:
        """
        Return whether the smart crossfades of a queue are in radio style.

        :param queue_id: The queue to return it for, None for audio that plays without one.
        """
        return (
            queue_id is not None
            and self.mass.config.get_effective_player_queue_config_value(
                queue_id, CONF_SMART_CROSSFADE_STYLE, SmartCrossfadeStyle.AUTOMATIC
            )
            == SmartCrossfadeStyle.RADIO
        )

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

    def report_source_length(self, streamdetails: StreamDetails, seconds: float) -> None:
        """
        Report the exact length of the audio a provider hands over as a custom stream.

        Only for a length that is exact to a fraction of a second. It counts for the
        stream that runs when it is reported, so a provider reports it from that stream,
        and again when the length turns out to be another.

        :param streamdetails: Stream details of the stream that hands the audio over.
        :param seconds: Length of the whole item in seconds, wherever the stream started.
        """
        if (buffer := streamdetails.buffer) is not None:
            buffer.source_duration = seconds
            buffer.source_duration_exact = True

    def is_smart_fades_active(self, queue: PlayerQueue) -> bool:
        """Return whether the queue's effective crossfade mode is smart crossfade."""
        return self.get_crossfade_mode(queue) == CrossfadeMode.SMART_CROSSFADE

    def set_boundary_mix_required(self, queue_id: str, owner: str, required: bool) -> None:
        """
        Require (or release) that the queue's item boundaries are mixed, on behalf of an owner.

        A queue with items that declare a tail overlap needs them mixed into the next
        item. A flow stream that starts while an owner requires it blends its items. Between
        item streams only a player whose playback method mixes item boundaries does so
        (`PlayerProtocol.mixes_item_boundaries`); this does not change the playback method.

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
        # a declared tail overlap is mixed like a crossfade, and a queue a plugin has the
        # boundaries mixed of is about to carry such items
        return (
            crossfade_mode != CrossfadeMode.DISABLED
            or self.boundary_mix_required(queue.queue_id)
            or (
                start_queue_item.streamdetails is not None
                and start_queue_item.streamdetails.tail_overlap is not None
            )
        )

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return all Config Entries for this core module (if any)."""
        local_ips = await get_publish_ip_candidates(include_ipv6=True)
        # the networks of the players are the likely choice, so those of containers and VPNs last
        ip_addresses = dict.fromkeys((*local_ips, *await get_ip_addresses(include_ipv6=True)))
        interface_names = await get_interface_names()
        return (
            ConfigEntry(
                key=CONF_BUFFER_SIZE,
                type=ConfigEntryType.STRING,
                default_value=CONF_BUFFER_SIZE_DEFAULT,
                # Only offer presets the host's RAM can sustain (Balanced >= 4GB,
                # Maximum >= 8GB); see get_available_buffer_sizes.
                options=[ConfigValueOption(size) for size in get_available_buffer_sizes()],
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
                options=[ConfigValueOption(mode) for mode in StreamSourceMode],
                category="source_selection",
            ),
            ConfigEntry(
                key=CONF_UPGRADE_BELOW_QUALITY,
                type=ConfigEntryType.STRING,
                default_value=UpgradeQuality.OFF,
                options=[ConfigValueOption(quality) for quality in UpgradeQuality],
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
                options=[
                    ConfigValueOption(DEFAULT_HOST, translation_key="automatic"),
                    *(
                        ConfigValueOption(
                            ip, title=f"{ip} ({name})" if (name := interface_names.get(ip)) else ip
                        )
                        for ip in ip_addresses
                    ),
                    ConfigValueOption(CONF_VALUE_ALL_NETWORKS),
                ],
                category="generic",
                # there is nothing to choose for most users, whose server is on one network
                advanced=len(await get_ip_per_network(await get_publish_ip_candidates())) < 2,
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
                key=CONF_ANALYSIS_SPEED,
                type=ConfigEntryType.STRING,
                default_value=AnalysisSpeed.BALANCED,
                options=[ConfigValueOption(speed) for speed in AnalysisSpeed],
                category="audio_analysis",
            ),
            *worker_config_entries(self._audio_analysis.worker_pool),
        )

    async def handle_config_action(
        self, action: str
    ) -> tuple[ConfigEntry, ...] | ConfigActionResult | None:
        """Run the action of a button, and show the analysis workers as they are after it."""
        if await handle_worker_config_action(self._audio_analysis.worker_pool, action):
            return await self.get_config_entries()
        return await super().handle_config_action(action)

    async def setup(self, config: CoreConfig) -> None:
        """Async initialize of module."""
        # initialize the audio sub-controller (needs mass.streams to be set)
        self.audio.setup()
        self._audio_analysis.setup()
        self._setup_derived_loggers(config)
        # perform check for ffmpeg version
        await check_ffmpeg_version()
        # start the webserver
        self.publish_port = cast("int", config.get_value(CONF_BIND_PORT, DEFAULT_PORT))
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
        self._use_all_networks = bind_ip == CONF_VALUE_ALL_NETWORKS
        if self._use_all_networks:
            bind_ip = DEFAULT_HOST
        self._resolve_publish_state(bind_ip, publish_candidates)
        await self._server.setup(
            bind_ip=bind_ip,
            bind_port=self.publish_port,
            static_routes=[
                (
                    "*",
                    "/flow/{session_id}/{queue_id}/{queue_item_id}/{player_id}.{fmt}",
                    self.serve_queue_flow_stream,
                ),
                (
                    "*",
                    "/flow/{session_id}/{queue_id}/{queue_item_id}/{player_id}.{fmt}"
                    f"/{{hls_part:{_HLS_PART_PATTERN}}}",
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
                    "/single/{session_id}/{queue_id}/{queue_item_id}/{player_id}.{fmt}"
                    f"/{{hls_part:{_HLS_PART_PATTERN}}}",
                    self.serve_queue_item_stream,
                ),
                (
                    "*",
                    "/single/{session_id}/{queue_id}/pos/{queue_index:\\d+}/{player_id}.{fmt}"
                    f"/{{hls_part:{_HLS_PART_PATTERN}}}",
                    self.serve_queue_item_stream,
                ),
                (
                    "*",
                    "/source/{session_id}/{source_player_id}/{player_id}.{fmt}",
                    self.serve_audio_source_stream,
                ),
                (
                    "*",
                    "/source/{session_id}/{source_player_id}/{player_id}.{fmt}"
                    f"/{{hls_part:{_HLS_PART_PATTERN}}}",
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
        self.mass.create_task(self._audio_analysis.seed_related_loudness())
        # the inbound half of a live announcement rides on the webserver: it is the only
        # one of the two servers that authenticates (and that browsers reach over https)
        self.live_announcements.setup()
        self.visualizer_relay.setup()
        # analysis workers open their links on the webserver as well
        self._audio_analysis.worker_pool.setup()

    async def close(self) -> None:
        """Cleanup on exit."""
        self.audio.close()
        await self._audio_analysis.close()
        await self.live_announcements.close()
        await self.visualizer_relay.close()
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

        :param player_id: The (protocol) player ID requesting the stream, or the ID of a queue,
            which stands for the own protocol of its player.
        :param media: The PlayerMedia object for which to resolve the stream URL.
        :param queue_index: Address the queue item by this queue position instead of its id,
            for a player that plays out of a cached copy of the queue: the URL then plays
            whatever the queue holds at that position when the player fetches it.
        :return: The resolved stream URL as a string: for a stream that goes out as an HLS
            stream (see `item_delivery`), the URL of its playlist.
        """
        if media.media_type == MediaType.ANNOUNCEMENT:
            return media.uri
        protocol_player = self.mass.players.get_output_protocol(player_id)
        if media.media_type == MediaType.FLOW_STREAM:
            if (
                protocol_player is not None
                and media.source_id
                and (
                    source_player := self.mass.players.get_player(
                        self.mass.player_queues.player_id_for(media.source_id)
                    )
                )
                and (source_protocol := source_player.own_protocol) is not None
                and (url := source_protocol.get_shared_stream_url(media, protocol_player))
            ):
                # a member of a group that renders one stream for all its members fetches
                # that stream in the codec of the protocol that plays it
                return url
            return media.uri
        # Determine flow_mode from the playback method setting of the protocol that plays it.
        # This is done here (just-in-time) because the player's protocol determines this
        flow_mode = plays_as_flow(protocol_player, media.media_type)
        if protocol_player is not None:
            # the flow stream is not the stream of the item it starts with. A position-based
            # url plays whatever the queue holds there once it is fetched, so it is not tied
            # to the station there now. A podcast episode or audiobook there does set its
            # codec: the player is told the codec of every item with its url
            source_is_lossy = (
                not flow_mode
                and (queue_index is None or media.media_type != MediaType.RADIO)
                and self._item_delivery.source_is_lossy(
                    media.media_type, media.source_id, media.queue_item_id, media.queue_session_id
                )
            )
            output_codec = protocol_player.output_codec_for(media.media_type, source_is_lossy)
            if not flow_mode:
                output_codec = self._item_delivery.multi_channel_codec(
                    protocol_player,
                    output_codec,
                    media.source_id,
                    media.queue_item_id,
                    media.queue_session_id,
                )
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
            stream_url = (
                f"{self.base_url}/source/{media.queue_session_id}"
                f"/{media.source_id}/{player_id}.{fmt}"
            )
            if self._item_delivery.streams_as_hls(protocol_player, output_codec):
                stream_url += f"/{PLAYLIST_NAME}"
            return stream_url
        session_id = media.queue_session_id
        queue_item_id = media.queue_item_id
        if not session_id or not queue_item_id:
            raise InvalidDataError("Can not resolve stream URL: Invalid PlayerMedia data")
        queue_id = media.source_id
        if flow_mode:
            stream_url = (
                f"{self.base_url}/flow/{session_id}/{queue_id}/{queue_item_id}/{player_id}.{fmt}"
            )
            if self._item_delivery.streams_as_hls(protocol_player, output_codec):
                stream_url += f"/{PLAYLIST_NAME}"
            return stream_url
        item = f"pos/{queue_index}" if queue_index is not None else queue_item_id
        stream_url = f"{self.base_url}/single/{session_id}/{queue_id}/{item}/{player_id}.{fmt}"
        if (
            protocol_player is not None
            and Delivery.HLS in protocol_player.deliveries_for(output_codec)
            and queue_id
            and (queue_item := self.mass.player_queues.get_item(queue_id, queue_item_id))
            and self._item_delivery.goes_out_as_hls(
                protocol_player,
                self.item_delivery(protocol_player, queue_item, output_codec),
                output_codec,
            )
        ):
            # the url commits the item to HLS only: its first request settles whether it goes
            # out with its length or live, as the stream details then tell
            stream_url += f"/{PLAYLIST_NAME}"
        return stream_url

    def close_superseded_streams(self, queue_id: str, current_session_id: str | None) -> None:
        """
        Abort the open responses of the streams of a queue in sessions it has moved past.

        :param queue_id: The queue whose open responses to check.
        :param current_session_id: The session that owns playback now; every open
            response of another session is aborted.
        """
        self._queue_stream_requests.close_superseded_streams(queue_id, current_session_id)

    def requested_item_ids(self, queue_id: str, session_id: str) -> set[str]:
        """
        Return the ids of the queue items that players have an open GET request for.

        A requested item can still be waiting for its first audio.

        :param queue_id: The queue whose stream requests to look at.
        :param session_id: The playback session the requests must belong to.
        """
        return self._queue_stream_requests.requested_item_ids(queue_id, session_id)

    def served_to_end(self, queue_id: str, session_id: str, queue_item_id: str) -> bool:
        """
        Return whether all of the audio of a queue item went out to a player in a playback session.

        :param queue_id: The queue the item belongs to.
        :param session_id: The playback session the item was streamed in.
        :param queue_item_id: The queue item.
        """
        return self._queue_stream_requests.served_to_end(queue_id, session_id, queue_item_id)

    def restart_lost_stream(self, stream_url: str) -> bool:
        """
        Restart the queue of a stream a player gave up on, at the position that plays now.

        For a player that reports a playback error on a stream it was playing. Only the flow
        stream of the queue's current session restarts, within the queue's restart limit.

        :param stream_url: The URL of the stream the player gave up on.
        :return: Whether the queue restarts.
        """
        return self._queue_stream_requests.restart_lost_stream(stream_url)

    def item_delivery(
        self,
        player: PlayerProtocol,
        queue_item: QueueItem,
        output_codec: ContentType | None = None,
        requested_format: AudioFormat | None = None,
        settles: bool = True,
    ) -> Delivery:
        """
        Return how the single item stream of a queue item is handed to a player.

        A file and an HLS stream (`Delivery.HLS`) have a declared length and answer requests
        for a part of them, so the player can pause, resume and seek by itself. The item goes
        out in the first of those the player takes its codec in (`PlayerProtocol.deliveries_for`)
        that it can, else as a stream without a length (`Delivery.STREAM`): a live HLS stream
        for a player that takes the codec only as HLS. What the first request for the audio of
        an item is answered with stands for the rest of the playback session of its queue. An
        item that goes out as a file or an HLS stream plays without the fade-in of a resume.

        :param player: The player that fetches the stream.
        :param queue_item: The queue item the stream carries.
        :param output_codec: The codec the stream is encoded in for the player, None for
            the codec the item is streamed in to it.
        :param requested_format: The format a request for the item is answered in, for the
            route that answers it. Whoever asks without one, before that request, gets the
            answer the request for its audio is expected to get: a podcast episode whose
            source is not open yet counts as one whose source tells its length.
        :param settles: Whether that request is one for the audio of the item. A probe
            settles nothing.
        """
        return self._item_delivery.item_delivery(
            player, queue_item, output_codec, requested_format, settles
        )

    def queue_item_codec(self, player: PlayerProtocol, queue_item: QueueItem) -> ContentType:
        """
        Return the codec the stream a queue item plays in goes out in for a player.

        That is the codec its stream url names (see `resolve_stream_url`): that of the flow
        stream for a player that plays its queue as one, else that of the item, which for an
        item with more than two channels can be another one than the player is streamed in
        otherwise (see `ItemDelivery.multi_channel_codec`).

        :param player: The protocol that renders the stream.
        :param queue_item: The queue item the stream carries.
        """
        if plays_as_flow(player, queue_item.media_type):
            return player.output_codec_for(queue_item.media_type)
        source_is_lossy = self._item_delivery.source_is_lossy(
            queue_item.media_type, queue_item.queue_id, queue_item.queue_item_id, None
        )
        return self._item_delivery.multi_channel_codec(
            player,
            player.output_codec_for(queue_item.media_type, source_is_lossy),
            queue_item.queue_id,
            queue_item.queue_item_id,
            None,
        )

    def track_codecs(self, player: PlayerProtocol) -> list[ContentType]:
        """
        Return the codecs a track of a queue can go out in for a player.

        That of its playback quality, then those only a track with more than two channels goes
        out in (see `ItemDelivery.multi_channel_codec`). For whoever has no queue item yet, see
        `queue_item_codec` for the codec of one.

        :param player: The protocol that renders the stream.
        """
        codec = player.output_codec_for(MediaType.TRACK)
        if plays_as_flow(player, MediaType.TRACK):
            return [codec]
        return [codec, *multi_channel_codecs(player, codec)]

    def passes_through(self, queue_item: QueueItem, player: PlayerProtocol | None = None) -> bool:
        """
        Return whether a queue item is passed through to a player.

        See `ItemDelivery.passes_through`.

        :param queue_item: The queue item the stream carries.
        :param player: The player that fetches the stream, None for the one a play of its
            queue picks.
        """
        if self.audio.passthrough_files.get(queue_item.streamdetails) is None:
            return False
        if player is None:
            queue_player = self.mass.players.get_player(
                self.mass.player_queues.player_id_for(queue_item.queue_id)
            )
            if queue_player is None or not (
                player := self.mass.players.get_next_play_protocol(queue_player)
            ):
                return False
        return self._item_delivery.passes_through(player, queue_item)

    def serves_as_file(
        self,
        player: PlayerProtocol,
        queue_item: QueueItem,
        output_codec: ContentType | None = None,
        requested_format: AudioFormat | None = None,
        settles: bool = True,
    ) -> bool:
        """
        Return whether the single item stream of a queue item is served to a player as a file.

        See `item_delivery`.

        :param player: The player that fetches the stream.
        :param queue_item: The queue item the stream carries.
        :param output_codec: The codec the stream is encoded in for the player, None for
            the codec the item is streamed in to it.
        :param requested_format: The format a request for the item is answered in, for the
            route that answers it.
        :param settles: Whether that request is one for the audio of the item.
        """
        return self._item_delivery.serves_as_file(
            player, queue_item, output_codec, requested_format, settles
        )

    def serves_in_parts(self, player: PlayerProtocol, queue_item: QueueItem) -> bool:
        """
        Return whether a queue item is served to a player in parts it asks for itself.

        That is as a file or as an HLS stream with its length (see `item_delivery`): the
        player can pause, resume and seek in the item by itself.

        :param player: The player that fetches the stream.
        :param queue_item: The queue item the stream carries.
        """
        return self._item_delivery.serves_in_parts(player, queue_item)

    def pauses_in_place(self, player: PlayerProtocol, queue_item: QueueItem) -> bool:
        """
        Return whether a player resumes a queue item by itself after a pause.

        That is an item served in parts (see `serves_in_parts`), and any item but a radio
        station that goes out as a live HLS stream, which waits for its player. A radio
        station runs on while its player pauses: a pause there is a stop.

        :param player: The player that fetches the stream.
        :param queue_item: The queue item the stream carries.
        """
        return self._item_delivery.pauses_in_place(player, queue_item)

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

    def sent_in_parts(self, queue_id: str, queue_item_id: str) -> bool:
        """
        Return whether a queue item went out in parts the player asks for itself.

        That is as a file or as an HLS stream with its length, in the session its queue plays
        in now.

        :param queue_id: The queue the item is on.
        :param queue_item_id: The queue item.
        """
        return self._item_delivery.sent_in_parts(queue_id, queue_item_id)

    def start_after_fade(self, player: PlayerProtocol, queue_item: QueueItem) -> float | None:
        """
        Return the position a queue item starts at in the stream its player already fetched.

        :param player: The player that fetches the stream.
        :param queue_item: The queue item the stream carries.
        :return: The position in seconds that the fade into the item left it at, None when the
            player gets the item in a stream that is still to be made, or without a fade.
        """
        session_id = self.mass.player_queues.queue_data(queue_item.queue_id).session_id
        if session_id is None or not self.serves_in_parts(player, queue_item):
            return None
        item = (session_id, queue_item.queue_id, queue_item.queue_item_id)
        start = self._file_streams.start_after_fade(*item)
        return self._hls_streams.start_after_fade(*item) if start is None else start

    def release_queue_streams(self, queue_id: str, current_session_id: str | None) -> None:
        """
        Release the files, HLS streams and live HLS streams of a queue in past sessions.

        :param queue_id: The queue whose files, HLS streams and live HLS streams to release.
        :param current_session_id: The session that owns playback now, if any.
        """
        self._file_streams.release(queue_id, current_session_id)
        self._hls_streams.release(queue_id, current_session_id)
        self._live_hls_streams.release(queue_id, current_session_id)

    def release_live_source_streams(self, player_id: str) -> None:
        """
        Release the live HLS streams of the live source of a player, which unselects it.

        :param player_id: The player whose live source streams to release.
        """
        self._live_sources.release_live_source_streams(player_id)

    @_log_not_found
    async def serve_queue_item_stream(self, request: web.Request) -> web.StreamResponse:
        """Stream single queueitem audio to a player."""
        self._log_request(request)
        # what a stream request asks of a provider is playback
        set_request_priority(RequestPriority.HIGH)
        queue_id = request.match_info["queue_id"]
        player_id = request.match_info["player_id"]
        session_id = request.match_info["session_id"]
        queue, queue_data, player = _resolve_queue_request(
            self.mass, queue_id, session_id, player_id
        )
        queue_item = _resolve_queue_item(self.mass, request, queue_id, player)
        queue_item_id = queue_item.queue_item_id
        # the sweeps over open requests read the item from here, however the URL named it
        request[REQUEST_QUEUE_ITEM_ID] = queue_item_id
        part = None
        if queue_item.media_type == MediaType.RADIO:
            self._refuse_ended_radio(request, player, queue_item)
            if (part := asked_stream_part(request, player)) is None:
                # a radio stream does not end by itself, so a player may ask to continue the
                # one it lost
                self._refuse_lost_stream_continuation(request, queue_item_id)
        hls_part = request.match_info.get("hls_part")

        # registered before any await below: a session rotation mid-setup must be
        # able to abort this response too, or a stale request keeps its connection
        # open (gating some players' cutover) until the player times it out
        stream_entry = (session_id, request)
        self._queue_stream_requests.register_open_stream(queue_id, stream_entry)
        # the player decided to play this item, so its queue keeps the item's audio from
        # here on, also when a queue change during the setup below makes another item next
        end_item_claim = (
            self.audio.claim_item(
                queue_item, session_id, f"request of {player.display_name} for {queue_item.name}"
            )
            if request.method == "GET"
            else None
        )
        hold_until_played_out = False
        try:
            if queue_data.session_id != session_id:
                # rotated between the validation above and the registration: the
                # sweep may already have run, so nothing else catches this one
                raise web.HTTPNotFound(reason=f"Unknown (or invalid) session: {session_id}")
            if request.method == "GET":
                # a track the player gave up on may still fill a source that holds the stream
                # slot this request needs; this request counts as open, so asking for a track
                # again keeps its source
                await self._queue_stream_requests.release_abandoned_item_sources(
                    queue_id, session_id, queue_data, queue_item
                )
            await self._ensure_item_streamdetails(request, queue_item)
            if request.method == "GET" and queue_item.media_type == MediaType.PODCAST_EPISODE:
                await self._wait_for_source_length(request, player, queue_item)

            plan = await self._plan_item_stream(request, queue, queue_item, player)

            if hls_part is not None:
                return await self._serve_hls(request, queue, queue_item, player, plan)
            if self.serves_as_file(
                player,
                queue_item,
                plan.output_format.content_type,
                requested_format=plan.output_format,
                # a probe settles nothing: the source of the item may not be open yet
                settles=request.method == "GET",
            ):
                return await self._serve_file(request, queue, queue_item, player, plan)

            resp, hold_until_played_out = await self._stream_item(
                request, queue, queue_item, player, queue_data, plan, part
            )
            return resp
        finally:
            self._queue_stream_requests.end_item_request(
                request, queue_data, queue_item_id, stream_entry, end_item_claim
            )
            if hold_until_played_out:
                await self._queue_stream_requests.finish_item_stream(
                    request, resp, queue_data, queue_item, session_id, player
                )

    @_log_not_found
    async def serve_audio_source_stream(self, request: web.Request) -> web.StreamResponse:
        """Stream a live AudioSource playing on a player."""
        return await self._live_sources.serve_audio_source_stream(request)

    @_log_not_found
    async def serve_queue_flow_stream(self, request: web.Request) -> web.StreamResponse:
        """Stream Queue Flow audio to player."""
        self._log_request(request)
        # what a stream request asks of a provider is playback
        set_request_priority(RequestPriority.HIGH)
        queue_id = request.match_info["queue_id"]
        player_id = request.match_info["player_id"]
        session_id = request.match_info["session_id"]
        queue, queue_data, player = _resolve_queue_request(
            self.mass, queue_id, session_id, player_id
        )
        hls_part = request.match_info.get("hls_part")
        if (
            hls_part is not None
            and (live := self._live_hls_streams.get(player_id, _flow_key(request))) is not None
        ):
            # also once the flow stream ended: the player plays out the segments it holds
            return await self._serve_live_part(request, live)
        self._refuse_ended_flow(request, player)
        start_queue_item_id = request.match_info["queue_item_id"]
        start_queue_item = self._get_flow_start_item(queue, start_queue_item_id)
        if not start_queue_item:
            raise web.HTTPNotFound(reason=f"Unknown Queue item: {start_queue_item_id}")

        plan = await self._plan_flow_stream(request, queue, start_queue_item, player)

        if hls_part is not None:
            return await self._serve_live_flow(request, queue, start_queue_item, player, plan)

        resp, hold_lead_out = await self._stream_flow(
            request, queue, start_queue_item, player, queue_data, plan
        )
        if hold_lead_out:
            await self._queue_stream_requests.finish_flow_stream(
                request, resp, queue_id, session_id, player
            )

        return resp

    @_log_not_found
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
        if self.audio.stream_channel_count(player, audio_format.content_type) > 2:
            # in a 5.1 or 7.1 stream the announcement plays on the front pair, in a sample
            # rate and bit depth the player lists that layout in
            audio_format = await self.audio.get_output_format(
                output_format_str=fmt,
                player=player,
                content_sample_rate=audio_format.sample_rate,
                content_bit_depth=audio_format.bit_depth,
                media_type=MediaType.ANNOUNCEMENT,
            )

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
                except ConnectionError:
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
        flow_layout: FlowLayout | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Get a stream of the given media as raw PCM audio.

        This is used as helper for player providers that can consume the raw PCM
        audio stream directly (e.g. AirPlay) and not rely on HTTP transport.

        :param media: The PlayerMedia to stream.
        :param pcm_format: The desired output PCM format.
        :param player_id: The player (protocol) that plays the stream. Its playback method
            setting decides whether a queue plays as one continuous (flow) stream, and it sets
            the crossfade and processing of the stream.
        :param flow_layout: The layout of a multi-channel player to build a continuous (flow)
            stream in: every item of the queue is brought into it, in the channel count of
            the stream of that layout (see `get_layout_stream_channels`). Media that plays
            by itself (an item of a player that plays item by item, a radio station, a live
            source) is read without it.
        :raises AudioError: If the media is a live source session that is no longer the one
            playing.
        :raises ValueError: If a continuous stream is asked for in another channel count
            than its layout plays in.
        """
        # select audio source
        if media.media_type == MediaType.ANNOUNCEMENT:
            # special case: stream announcement
            assert media.custom_data
            return self.get_announcement_stream(cast("AnnounceData", media.custom_data), pcm_format)
        if (
            media.source_id
            and (
                source_player := self.mass.players.get_player(
                    self.mass.player_queues.player_id_for(media.source_id)
                )
            )
            and (source_protocol := source_player.own_protocol) is not None
            and (shared_stream := source_protocol.get_shared_stream(media, pcm_format))
        ):
            # special case: a member of a group that renders one stream for all its
            # members fetches that stream, which the protocol of the group tells apart
            # from the group fetching the stream of its own queue
            return shared_stream
        if session := self._live_sources.get_live_audio_source_session(media):
            return self._live_sources.get_audio_source_session_stream(
                session, pcm_format, player_id or session.player_id
            )
        if media.source_id and media.queue_item_id:
            # Queue stream request - flow mode follows the playback method setting
            # of the protocol
            protocol_player = (
                self.mass.players.get_output_protocol(player_id) if player_id else None
            )
            if plays_as_flow(protocol_player, media.media_type):
                if flow_layout is not None and pcm_format.channels != (
                    get_layout_stream_channels(flow_layout.layout)
                ):
                    raise ValueError(
                        f"No continuous stream of {pcm_format.channels} channels is built in "
                        f"the {flow_layout.layout.value} layout"
                    )
                return self._queue_flow_pcm(
                    media.source_id,
                    media.queue_item_id,
                    media.queue_session_id,
                    pcm_format,
                    flow_layout,
                )
            # single item stream (e.g. radio or non-flow mode)
            return self._queue_item_pcm(
                media.source_id,
                media.queue_item_id,
                media.queue_session_id,
                pcm_format,
                protocol_player,
                player_id,
            )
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
        :raises AudioError: When the session is unknown or was superseded, or its provider is
            not available.
        """
        return await self._live_sources.open_audio_source_stream(media, consumer_player_id)

    def get_item_stream(
        self,
        item: Track | Audiobook | PodcastEpisode | str,
        audio_format: AudioFormat | None = None,
        seek_position: int = 0,
        queue_id: str | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Get the audio of one media item, at playback speed after a head start.

        For a provider that needs the audio of an item itself. It is the plain audio of the
        item, without volume normalization, crossfade or DSP. It does not count as a play and
        changes nothing in a queue. Close the stream when it is not read to its end: it can
        keep a stream of the music source in use while it is open.

        The provider mappings of the item decide where the audio can come from: pass a copy
        with only one of them to get that exact copy of the item. The next one is tried when a
        source has no stream to spare or does not deliver, until there is audio. Errors are
        raised where the stream is read.

        :param item: A track, audiobook or podcast episode, or its uri.
        :param audio_format: The format to deliver the audio in: raw PCM, WAV, FLAC, MP3 or
            AAC, the last two at its bit rate. 16 bit stereo PCM at 44.1 kHz when omitted.
            The header of a WAV or FLAC tells no length.
        :param seek_position: Position in seconds to start from.
        :param queue_id: The queue the audio is for, which gets it from the music sources of
            the user it plays for. Without one these are the sources of the user of the current
            request, or the ones everyone may use when there is no such user.
        :raises InvalidDataError: If the item has no end, like a radio station or a live source,
            or is not delivered in the format.
        :raises MediaNotFoundError: If none of the music sources has the item.
        :raises ProviderStreamLimitError: If the music source has no stream to spare.
        :raises AudioError: If the music source does not deliver the audio, or not from the
            requested position.
        """
        # the user is read here, as the stream may be read outside of the request
        return self.audio.get_item_stream(
            item,
            audio_format or DEFAULT_ITEM_AUDIO_FORMAT,
            seek_position,
            queue_id,
            get_current_user(),
        )

    def get_item_download(
        self,
        item: Track | Audiobook | PodcastEpisode | str,
        audio_format: AudioFormat | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Get the audio of one media item from the user's own files, as fast as it can be read.

        For a provider that copies the audio, to a device that plays it offline for example.
        Only the user's own files may be copied, so an item that only a music service has is not
        found. It is the plain audio of the item, as `get_item_stream()` gives it. Errors are
        raised where the audio is read.

        :param item: A track, audiobook or podcast episode, or its uri.
        :param audio_format: The format to deliver the audio in: raw PCM, WAV, FLAC, MP3 or
            AAC, the last two at its bit rate. 16 bit stereo PCM at 44.1 kHz when omitted.
            The header of a WAV or FLAC tells no length.
        :raises InvalidDataError: If the item has no end, like a radio station or a live source,
            or is not delivered in the format.
        :raises MediaNotFoundError: If the item is not in the files the user of the current
            request may use, or everyone when there is no such user.
        :raises AudioError: If the file can not be read.
        """
        # the user is read here, as the audio may be read outside of the request
        return self.audio.get_item_download(
            item, audio_format or DEFAULT_ITEM_AUDIO_FORMAT, get_current_user()
        )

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

    async def _count_as_output_stream(self, inner: AsyncGenerator[bytes]) -> AsyncGenerator[bytes]:
        """
        Forward a stream while it counts towards the active-output-stream gauge.

        Audio analysis reads the gauge to leave the CPU to playback. The routes count what
        they write to a player this way, and so does the raw PCM that direct-PCM consumers
        (AirPlay, Snapcast, Sendspin, Squeezelite, UGP, ...) get from ``get_stream``.

        :param inner: The stream to forward.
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
                    self._queue_stream_requests.mark_served_to_end(
                        queue_item.queue_id, session_id, queue_item.queue_item_id
                    )

    async def _ensure_item_streamdetails(self, request: web.Request, queue_item: QueueItem) -> None:
        """
        Give a queue item its stream details, unless it has them.

        :param request: The request of the player for the item.
        :param queue_item: The queue item.
        :raises web.HTTPNotFound: When the stream details can not be had.
        """
        queue_item_id = queue_item.queue_item_id
        if not queue_item.streamdetails:
            try:
                queue_item.streamdetails = await self.audio.get_stream_details(
                    queue_item=queue_item
                )
            except Exception as e:  # noqa: BLE001 - provider code, any failure is answered as not found
                # a source capacity miss, a radio station refusing us or a provider
                # asking us to back off is transient, the item itself is fine.
                # neither is a HEAD probe a playback attempt: renderers probe
                # speculatively (Sonos at every track boundary), so one transient
                # error there must not condemn an item the following GET can play
                transient = isinstance(
                    e,
                    (
                        ProviderStreamLimitError,
                        RadioStreamRefusedError,
                        ResourceTemporarilyUnavailable,
                        RetriesExhausted,
                    ),
                )
                if request.method != "GET":
                    log_level = logging.DEBUG
                elif transient:
                    log_level = logging.WARNING
                else:
                    log_level = logging.ERROR
                self.logger.log(
                    log_level,
                    "Failed to get streamdetails for QueueItem %s: %s",
                    queue_item_id,
                    e,
                )
                if request.method == "GET" and not transient:
                    queue_item.available = False
                raise web.HTTPNotFound(reason=f"No streamdetails for Queue item: {queue_item_id}")

    async def _plan_item_stream(
        self,
        request: web.Request,
        queue: PlayerQueue,
        queue_item: QueueItem,
        player: PlayerProtocol,
    ) -> _ItemStreamPlan:
        """
        Work out the formats, the mixing and the headers a queue item is streamed with.

        :param request: The request of the player.
        :param queue: The queue the item plays on.
        :param queue_item: The queue item, with its stream details resolved.
        :param player: The protocol that renders the stream for the player that fetches it.
        """
        assert queue_item.streamdetails is not None  # for type checking
        standard_crossfade_duration = get_standard_crossfade_duration(self.mass)
        crossfade_mode, fade_in_pending, mix_overlay = self._select_item_mix(
            queue, queue_item, player
        )
        mix_mode = _item_mix_mode(crossfade_mode, fade_in_pending)
        # an item served in parts (a file or an HLS stream with its length) keeps its own
        # pace, so it gets no live DSP stage
        output_codec_str = request.match_info["fmt"]
        output_codec = ContentType.try_parse(output_codec_str)
        if "hls_part" in request.match_info:
            output_codec = self._item_delivery.hls_codec(player, queue_item, output_codec)
            output_codec_str = output_codec.value
        dsp_stage = self.item_delivery(player, queue_item, output_codec) == Delivery.STREAM

        # pick output format based on the streamdetails and player capabilities
        pcm_format = await self.audio.select_pcm_format(
            player=player,
            streamdetails=queue_item.streamdetails,
            crossfade_enabled=mix_mode is not None,
            overlay_active=mix_overlay,
            dsp_stage=dsp_stage,
            output_codec=output_codec,
        )
        output_format = await self.audio.get_output_format(
            output_format_str=output_codec_str,
            player=player,
            content_sample_rate=pcm_format.sample_rate,
            content_bit_depth=pcm_format.bit_depth,
            media_type=queue_item.media_type,
            source_bit_depth=bit_depth_of_source(queue_item.streamdetails),
        )

        # add some DLNA/UPNP compatible headers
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
        # a radio station is one stream for all it plays, so it carries its titles itself
        icy = (
            self._icy_framing(
                request, player, lambda: _icy_track_info(self.audio_analysis, queue_item)
            )
            if queue_item.media_type == MediaType.RADIO
            else None
        )
        headers = {
            **DEFAULT_STREAM_HEADERS,
            **(icy.headers if icy else {}),
            "icy-name": sanitize_http_header_value(get_shown_as(queue_item) or queue_item.name),
            "contentFeatures.dlna.org": dlna_features,
            "Content-Type": get_mime_type(output_format.output_format_str),
        }
        return _ItemStreamPlan(
            standard_crossfade_duration=standard_crossfade_duration,
            crossfade_mode=crossfade_mode,
            fade_in_pending=fade_in_pending,
            mix_overlay=mix_overlay,
            pcm_format=pcm_format,
            output_format=output_format,
            headers=headers,
            icy=icy,
        )

    async def _stream_item(
        self,
        request: web.Request,
        queue: PlayerQueue,
        queue_item: QueueItem,
        player: PlayerProtocol,
        queue_data: PlayerQueueData,
        plan: _ItemStreamPlan,
        part: range | None = None,
    ) -> tuple[web.StreamResponse, bool]:
        """
        Answer a request for a queue item with a stream without a length.

        :param request: The request of the player.
        :param queue: The queue the item plays on.
        :param queue_item: The queue item, with its stream details resolved.
        :param player: The protocol that renders the stream for the player that fetches it.
        :param queue_data: The record of the queue, which tells whether its session still plays.
        :param plan: The formats, the mixing and the headers the item is streamed with.
        :param part: The bytes of the stream to answer with, as a part of a file, None for
            the stream itself.
        :return: The response, and whether to close it only once the player played the
            item out.
        """
        assert queue_item.streamdetails is not None  # for type checking
        queue_id = request.match_info["queue_id"]
        session_id = request.match_info["session_id"]
        queue_item_id = queue_item.queue_item_id
        stream_part = None
        if part is None:
            resp = web.StreamResponse(status=200, reason="OK", headers=plan.headers)
            if PlaybackQuirk.REQUIRES_CONTENT_LENGTH in player.playback_quirks:
                resp.content_length = declared_stream_size(plan.output_format)
        else:
            # a part is cut by its place in the stream, which titles framed in would shift
            headers = {k: v for k, v in plan.headers.items() if k != "icy-metaint"}
            plan = replace(plan, icy=None, headers=headers)
            stream_part = StreamPart(part, plan.output_format, headers)
            resp = stream_part.response

        await resp.prepare(request)

        # return early if this is not a GET request
        if request.method != "GET":
            return resp, False

        audio_bytes = self._encode_item_stream(
            request,
            queue,
            queue_item,
            player,
            plan,
            wav_data_size=declared_wav_data_size(plan.output_format) if stream_part else None,
        )
        if stream_part is not None:
            audio_bytes = stream_part.cut(audio_bytes)
        first_chunk_received, stream_completed, stream_failure = await self._write_item_stream(
            request, resp, queue_item, player, queue_data, plan, audio_bytes
        )
        if stream_part is not None and stream_part.sent:
            # the response ended at its part, the station plays on
            stream_completed = False
            if stream_part.read_out:
                # the station goes on where the file of it ends: its queue starts it again,
                # while its player still plays it
                self.mass.player_queues.restart_lost_flow_stream(
                    queue_id, session_id, only_while_playing=True, queue_item_id=queue_item_id
                )
        hold_until_played_out = False
        if (
            first_chunk_received
            and not stream_completed
            and queue_item.media_type == MediaType.RADIO
        ):
            # a radio item never ends by itself
            self._queue_stream_requests.watch_lost_stream(
                request, queue_data, session_id, player, queue_item.queue_item_id
            )
        if stream_completed and first_chunk_received and not queue_item.streamdetails.stream_error:
            self._queue_stream_requests.mark_served_to_end(queue_id, session_id, queue_item_id)
        if stream_failure is not None or queue_item.streamdetails.stream_error:
            self._log_item_stream_error(queue_item, player, stream_failure)
            # the body stops short of an announced content length, and aiohttp
            # relays the 'Connection: close' we advertise without applying it -
            # so the player waits out a stream that already ended (as the flow route)
            resp.force_close()
        elif (
            stream_part is None and PlaybackQuirk.REQUIRES_CONTENT_LENGTH in player.playback_quirks
        ):
            # the body ends short of the length declared above: without a close the
            # player waits for the rest. Such a player drops the audio it holds at the
            # close, so it is closed once it played the item out (after the request's cleanup)
            hold_until_played_out = True
        return resp, hold_until_played_out

    def _encode_item_stream(
        self,
        request: web.Request,
        queue: PlayerQueue,
        queue_item: QueueItem,
        player: PlayerProtocol,
        plan: _ItemStreamPlan,
        wav_data_size: int | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Return the audio of a queue item as the player gets it, paced for its stream.

        :param request: The request of the player.
        :param queue: The queue the item plays on.
        :param queue_item: The queue item, with its stream details resolved.
        :param player: The protocol that renders the stream for the player that fetches it.
        :param plan: The formats and the mixing the item is streamed with.
        :param wav_data_size: Size in bytes of the audio the header of a WAV stream declares,
            None for a stream of unknown length.
        """
        assert queue_item.streamdetails is not None  # for type checking
        queue_id = request.match_info["queue_id"]
        session_id = request.match_info["session_id"]
        player_id = request.match_info["player_id"]
        self._update_audio_processing_context(
            queue=queue,
            queue_item=queue_item,
            pcm_format=plan.pcm_format,
            overlay_enabled=plan.mix_overlay,
            session_id=session_id,
        )

        # a player that gives up while its audio is still being prepared closes its
        # connection, which nothing below would notice before a source got opened for it
        def _player_connected() -> bool:
            return request.transport is not None

        audio_input = self._item_audio_input(
            queue,
            queue_item,
            player,
            plan.pcm_format,
            plan.crossfade_mode,
            plan.fade_in_pending,
            plan.mix_overlay,
            session_id,
            player_id,
            _player_connected,
        )
        # stream the audio
        pacing = pacing_profile(queue_item.media_type, queue_item.streamdetails.is_realtime)
        return self._player_encode(
            audio_input,
            player,
            plan.pcm_format,
            plan.output_format,
            queue_id=queue_id,
            session_id=session_id,
            queue_item_id=queue_item.queue_item_id,
            pacing_args=output_pacing_args(pacing),
            stage_pacing=None if queue_item.streamdetails.is_realtime else pacing,
            wav_data_size=wav_data_size,
        )

    async def _write_item_stream(
        self,
        request: web.Request,
        resp: web.StreamResponse,
        queue_item: QueueItem,
        player: PlayerProtocol,
        queue_data: PlayerQueueData,
        plan: _ItemStreamPlan,
        audio_bytes: AsyncGenerator[bytes],
    ) -> tuple[bool, bool, AudioError | None]:
        """
        Write the audio of a queue item to its response, until it ends or no one listens.

        :param request: The request of the player.
        :param resp: The prepared response to write to.
        :param queue_item: The queue item, with its stream details resolved.
        :param player: The protocol that renders the stream for the player that fetches it.
        :param queue_data: The record of the queue, which tells whether its session still plays.
        :param plan: The framing of the titles the item is streamed with.
        :param audio_bytes: The audio to write.
        :return: Whether any audio was written, whether the audio ran to its end, and the
            error the audio failed with, if it did.
        """
        assert queue_item.streamdetails is not None  # for type checking
        session_id = request.match_info["session_id"]
        player_id = request.match_info["player_id"]
        is_radio = queue_item.media_type == MediaType.RADIO
        first_chunk_received = False
        bytes_sent = 0
        stream_completed = False
        stream_failure: AudioError | None = None
        try:
            # aclosing guarantees the generator (and thus the ffmpeg process chain
            # behind it) is torn down immediately when the player disconnects
            # mid-stream, instead of lingering until garbage collection finalizes
            # the abandoned generator.
            async with aclosing(self._count_as_output_stream(audio_bytes)) as counted_audio:
                async for chunk in counted_audio:
                    if queue_data.session_id != session_id:
                        # playback moved on (or stopped) while this response was open;
                        # the flow path checks the same thing per chunk
                        self.logger.debug(
                            "Ending stream for %s: session %s is no longer current",
                            queue_item.name,
                            session_id,
                        )
                        break
                    try:
                        for part in plan.icy.frame(chunk) if plan.icy else (chunk,):
                            if is_radio:
                                # recorded before the write: a player never holds more than recorded
                                self._queue_stream_requests.record_stream_bytes_sent(
                                    player_id, request.path, bytes_sent + len(part)
                                )
                            await resp.write(part)
                            bytes_sent += len(part)
                        if not first_chunk_received:
                            first_chunk_received = True
                            # inform the queue that the track is now loaded in the buffer
                            # so for example the next track can be enqueued
                            self.mass.player_queues.track_loaded_in_buffer(
                                queue_item.queue_id, queue_item.queue_item_id
                            )
                    except ConnectionError as err:
                        if queue_data.session_id != session_id:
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
                                player.display_name,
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
        return first_chunk_received, stream_completed, stream_failure

    def _refuse_ended_flow(self, request: web.Request, player: PlayerProtocol) -> None:
        """
        Refuse a request for a flow stream that can not be continued.

        :param request: The request of the player.
        :param player: The protocol that renders the stream for the player that fetches it.
        :raises web.HTTPNotFound: When the session of the stream already streamed to its end.
        :raises web.HTTPRequestRangeNotSatisfiable: When the session already streamed to its
            end and the player resumes at an offset, or when the player lost its stream and
            asks to continue it, which restarts the flow stream of the queue where it plays now.
        """
        queue_id = request.match_info["queue_id"]
        session_id = request.match_info["session_id"]
        if self.mass.player_queues.flow_stream_finished(queue_id):
            # the session already streamed everything it had; a player that opens it again
            # (Sonos reconnects to a stream url that ended) would replay the current track
            self.logger.debug(
                "Denying flow stream request from %s: its session already streamed to the end",
                player.display_name,
            )
            _refuse_ended_stream(request, f"Flow stream already finished: {session_id}")
        self._refuse_lost_stream_continuation(request)

    def _refuse_ended_radio(
        self, request: web.Request, player: PlayerProtocol, queue_item: QueueItem
    ) -> None:
        """
        Refuse a request for a radio item that already streamed to its end, and move its queue on.

        :param request: The request of the player.
        :param player: The protocol that renders the stream for the player that fetches it.
        :param queue_item: The radio item the request is for.
        :raises web.HTTPNotFound: When all of the item's audio already went out to a player in
            the playback session of the request.
        :raises web.HTTPRequestRangeNotSatisfiable: When it did, and the player resumes at an
            offset.
        """
        queue_id = request.match_info["queue_id"]
        session_id = request.match_info["session_id"]
        if (
            request.method != "GET"
            # a player fetches the parts of an HLS stream until it played out what it holds
            or request.match_info.get("hls_part") is not None
            or not self.served_to_end(queue_id, session_id, queue_item.queue_item_id)
        ):
            return
        # the source of the station ended; a player that opens its stream again (Sonos
        # reconnects to a stream url that ended) would replay it from its start, over and over
        self.logger.debug(
            "Denying the stream of %s to %s: it already streamed to its end",
            queue_item.name,
            player.display_name,
        )
        self.mass.player_queues.move_past_ended_item(queue_id, session_id, queue_item.queue_item_id)
        _refuse_ended_stream(
            request, f"Radio item already streamed to its end: {queue_item.queue_item_id}"
        )

    def _refuse_lost_stream_continuation(
        self, request: web.Request, queue_item_id: str | None = None
    ) -> None:
        """
        Refuse a player's request to continue a stream it lost, when its queue restarts instead.

        :param request: The request of the player.
        :param queue_item_id: The radio item the request is for, None for the flow stream.
        :raises web.HTTPRequestRangeNotSatisfiable: When the player asks to continue the flow
            stream or radio stream it got last, after the bytes it holds, and the queue restarts
            where it plays now.
        """
        queue_id = request.match_info["queue_id"]
        player_id = request.match_info["player_id"]
        session_id = request.match_info["session_id"]
        if (
            request.method == "GET"
            and (stream_sent := self._queue_stream_requests.stream_bytes_sent(player_id))
            and stream_sent[0] == request.path
            and request.headers.get("Range")
            # a suffix range (bytes=-N) has a negative start: a probe of the end, no continuation
            and 0 < (range_start := request.http_range.start or 0) <= stream_sent[1]
            and self.mass.player_queues.restart_lost_flow_stream(
                queue_id, session_id, queue_item_id=queue_item_id
            )
        ):
            # the player lost its connection and asks to continue after the bytes it holds,
            # which a new stream can not do: the queue restarts it where it plays now
            raise web.HTTPRequestRangeNotSatisfiable(
                headers={"Content-Range": f"bytes */{range_start}"}
            )

    async def _plan_flow_stream(
        self,
        request: web.Request,
        queue: PlayerQueue,
        start_queue_item: QueueItem,
        player: PlayerProtocol,
    ) -> _FlowStreamPlan:
        """
        Work out the formats and the mixing the flow stream of a queue is streamed with.

        :param request: The request of the player.
        :param queue: The queue the flow stream plays.
        :param start_queue_item: The item the flow stream starts with.
        :param player: The protocol that renders the stream for the player that fetches it.
        """
        # select the PCM format for the flow stream, anchored on the first track
        mix_overlay = overlay_mixed_in(queue, start_queue_item, flow_mode=True)
        flow_pcm_format = await self.audio.select_flow_pcm_format(
            player,
            start_streamdetails=start_queue_item.streamdetails,
            crossfade_enabled=self.flow_stream_blends_items(queue, start_queue_item),
            overlay_active=mix_overlay,
            dsp_stage=True,
            output_codec=ContentType.try_parse(request.match_info["fmt"]),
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
        return _FlowStreamPlan(
            mix_overlay=mix_overlay,
            pcm_format=flow_pcm_format,
            output_format=output_format,
        )

    async def _stream_flow(
        self,
        request: web.Request,
        queue: PlayerQueue,
        start_queue_item: QueueItem,
        player: PlayerProtocol,
        queue_data: PlayerQueueData,
        plan: _FlowStreamPlan,
    ) -> tuple[web.StreamResponse, bool]:
        """
        Answer a request for the flow stream of a queue with a stream without a length.

        :param request: The request of the player.
        :param queue: The queue the flow stream plays.
        :param start_queue_item: The item the flow stream starts with.
        :param player: The protocol that renders the stream for the player that fetches it.
        :param queue_data: The record of the queue, which tells whether its session still plays.
        :param plan: The formats and the mixing the flow stream is made with.
        :return: The response, and whether the stream ran to its end on a player that needs a
            content length, which `QueueStreamRequests.finish_flow_stream` then closes.
        """
        queue_id = request.match_info["queue_id"]
        session_id = request.match_info["session_id"]
        # use current item here and not buffered item, otherwise
        # the icy metadata will be too much ahead
        icy = self._icy_framing(
            request, player, lambda: _icy_track_info(self.audio_analysis, queue.current_item)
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
            "Content-Type": get_mime_type(plan.output_format.output_format_str),
        }

        resp = web.StreamResponse(status=200, reason="OK", headers=headers)
        if PlaybackQuirk.REQUIRES_CONTENT_LENGTH in player.playback_quirks:
            resp.content_length = declared_stream_size(plan.output_format)

        await resp.prepare(request)

        # return early if this is not a GET request
        if request.method != "GET":
            return resp, False

        self._update_audio_processing_context(
            queue=queue,
            queue_item=start_queue_item,
            pcm_format=plan.pcm_format,
            overlay_enabled=plan.mix_overlay,
            session_id=session_id,
        )

        # all checks passed, start streaming!
        self.logger.debug("Start serving Queue flow audio stream for %s", queue.display_name)

        flow_stream = self._flow_audio_input(
            queue,
            start_queue_item,
            plan.pcm_format,
            plan.mix_overlay,
            session_id,
            lambda: request.transport is not None,
        )
        audio_bytes = self._player_encode(
            flow_stream,
            player,
            plan.pcm_format,
            plan.output_format,
            queue_id=queue_id,
            session_id=session_id,
            # we need to slowly feed the music to avoid the player stopping and later
            # restarting (or completely failing) the audio stream by keeping the buffer short.
            # this is reported to be an issue especially with Chromecast players.
            # see for example: https://github.com/music-assistant/support/issues/3717
            # one continuous stream, so the player gains nothing from running far ahead
            pacing_args=output_pacing_args(),
            # without ICY framing, pass on whatever ffmpeg has encoded: an exact 1s read
            # holds back FLAC on quiet passages until the player gives up waiting.
            # with ICY framing the write loop counts bytes towards the metadata interval
            chunk_size=ICY_WRITE_SIZE if icy else None,
        )
        cut_off = await self._write_flow_stream(
            request, resp, queue, player, queue_data, icy, audio_bytes
        )

        if not self.mass.player_queues.flow_stream_finished(queue_id):
            self._queue_stream_requests.watch_lost_stream(request, queue_data, session_id, player)
        return resp, not cut_off and PlaybackQuirk.REQUIRES_CONTENT_LENGTH in player.playback_quirks

    async def _write_flow_stream(
        self,
        request: web.Request,
        resp: web.StreamResponse,
        queue: PlayerQueue,
        player: PlayerProtocol,
        queue_data: PlayerQueueData,
        icy: _IcyFraming | None,
        audio_bytes: AsyncGenerator[bytes],
    ) -> bool:
        """
        Write the flow stream of a queue to its response, until it ends or no one listens.

        :param request: The request of the player.
        :param resp: The prepared response to write to.
        :param queue: The queue the flow stream plays.
        :param player: The protocol that renders the stream for the player that fetches it.
        :param queue_data: The record of the queue, which tells whether its session still plays.
        :param icy: Frames the titles into the stream, if the player asked for them.
        :param audio_bytes: The audio to write.
        :return: Whether the stream was cut off: the player went away, the session moved on,
            or the audio failed.
        """
        queue_id = request.match_info["queue_id"]
        player_id = request.match_info["player_id"]
        session_id = request.match_info["session_id"]
        bytes_sent = 0

        async def write(data: bytes) -> None:
            nonlocal bytes_sent
            # counted before the write, so a player never holds more than recorded
            bytes_sent += len(data)
            self._queue_stream_requests.record_stream_bytes_sent(
                player_id, request.path, bytes_sent
            )
            await resp.write(data)

        cut_off = False
        # same registry as the single-item route: a seek moves a flow stream to a new
        # session too, and its stale response must be abortable the same way
        stream_entry = (session_id, request)
        self._queue_stream_requests.register_open_stream(queue_id, stream_entry)
        try:
            if queue_data.session_id != session_id:
                # rotated during the setup of the stream: the sweep could not see this
                # response yet, so it must end itself instead of streaming stale
                cut_off = True
                await audio_bytes.aclose()
            else:
                # aclosing guarantees the flow stream (and thus the ffmpeg process chain
                # behind it) is torn down immediately when the player disconnects
                # mid-stream, instead of lingering until garbage collection finalizes
                # the abandoned generator.
                async with aclosing(self._count_as_output_stream(audio_bytes)) as counted_audio:
                    async for chunk in counted_audio:
                        try:
                            for part in icy.frame(chunk) if icy else (chunk,):
                                await write(part)
                        except ConnectionError as err:
                            # a superseded response is aborted under us and this is
                            # its normal end
                            cut_off = True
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
        except AudioError as err:
            # the response is already being written: raising answers one that is
            # long gone, which aiohttp logs as an unhandled traceback
            cut_off = True
            self.logger.error(
                "Error streaming the flow stream of %s to %s: %s",
                queue.display_name,
                player.display_name,
                root_cause(err),
            )
            # aiohttp relays the 'Connection: close' we advertise without applying it -
            # so the player waits out a stream that already ended
            resp.force_close()
        finally:
            self._queue_stream_requests.unregister_open_stream(queue_id, stream_entry)
        return cut_off

    async def _serve_file(
        self,
        request: web.Request,
        queue: PlayerQueue,
        queue_item: QueueItem,
        player: PlayerProtocol,
        plan: _ItemStreamPlan,
    ) -> web.StreamResponse:
        """
        Answer a request for a queue item that is served as a file.

        :param request: The request of the player.
        :param queue: The queue the item plays on.
        :param queue_item: The queue item, with its stream details resolved.
        :param player: The protocol that renders the file for the player that fetches it.
        :param plan: The formats and the mixing of a new file, and the headers of a stream
            response for this item.
        """
        assert queue_item.streamdetails is not None
        session_id = request.match_info["session_id"]
        # kept under the id the url names: the protocol that renders it can change in between
        url_player_id = request.match_info["player_id"]
        key = _queue_item_key(request, queue_item)
        from_first_byte = _asks_from_first_byte(request)
        if not from_first_byte:
            key = key._replace(start_position=self._play_start(queue, queue_item))
        file = self._file_streams.get(url_player_id, key)
        if file is None and not from_first_byte:
            file = self._file_streams.get(url_player_id, key, any_start=True)
        if file is not None and (
            # a url names the codec of its file: the item was fetched in another one before,
            # by a url that was made for another item at its position or before it was loaded
            file.output_format.content_type != plan.output_format.content_type
            # a probe settles nothing: the first request for the audio from the first byte
            # declares the length from what is known by then
            or (request.method == "GET" and from_first_byte and not file.fetched)
        ):
            self._file_streams.discard(url_player_id, file)
            file = None
        requested_again = file is not None and file.fetched
        if file is None:
            frames, mix = self._declared_length(
                request,
                queue_item,
                key.start_position,
                player,
                plan.pcm_format,
                plan.output_format,
                plan.mix_mode,
                plan.standard_crossfade_duration,
            )
            profile = pacing_profile(queue_item.media_type, queue_item.streamdetails.is_realtime)
            file = FileStream(
                plan.pcm_format,
                plan.output_format,
                frames,
                FILE_HEAD_START[profile],
                key.start_position,
            )
            file.mix = mix
            self._file_streams.add(url_player_id, key, file)
        if request.method == "GET":
            file.fetched = True
        if file.mix is not None and (max_size := file.mix.max_size) is not None:
            # what the mixes left of the track is known before a request reaches its end
            file.end_at(file.offset_of(max_size))

        headers = {
            **plan.headers,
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

    def _play_start(self, queue: PlayerQueue, queue_item: QueueItem) -> int:
        """
        Return the position in a queue item that the play of it its player is in started at.

        :param queue: The queue the item plays on.
        :param queue_item: The queue item, with its stream details resolved.
        """
        assert queue_item.streamdetails is not None
        if (
            queue.current_item is not None
            and queue.current_item.queue_item_id == queue_item.queue_item_id
        ):
            # the next play of an item that repeats itself moves the start of its stream
            # details while the play before it runs on
            return int(self.mass.player_queues.current_play_start(queue.queue_id))
        return int(queue_item.streamdetails.seek_position)

    def _hls_stream_key(
        self, request: web.Request, queue: PlayerQueue | None, queue_item: QueueItem
    ) -> KeptStreamKey:
        """
        Return what makes the VOD HLS stream a request for a queue item asks for.

        A playlist url that names the first round of the item's load asks for the play of the
        item its player is in. Any other request asks for the stream from where the item's
        stream details start.

        :param request: The request for a part of the stream.
        :param queue: The queue the item plays on, if it still exists.
        :param queue_item: The queue item, with its stream details resolved.
        """
        key = _queue_item_key(request, queue_item)
        if queue is None or request.query.get(ROUND_QUERY) != "0":
            return key
        # the speaker reads the playlist of the play it is in again before it fetches the next
        # round, under the url of its own round: the next play of an item that repeats itself
        # moved the start of its stream details by then
        return key._replace(start_position=self._play_start(queue, queue_item))

    def _kept_hls_stream(
        self, request: web.Request, url_player_id: str, key: KeptStreamKey
    ) -> HlsStream | None:
        """
        Return the kept HLS stream a request for a part of a queue item goes to, if it exists.

        A part goes to the stream it names the start of while that is kept, and otherwise to
        the stream from where the item's stream details start: a player can not have a stream
        made from a start it names.

        :param request: The request for a part of the stream.
        :param url_player_id: The id the player fetches the stream under.
        :param key: The item, its playback and the position its stream details start at.
        """
        if (named_start := _named_hls_start(request)) is not None and (
            hls := self._hls_streams.get_exact(
                url_player_id, key._replace(start_position=named_start)
            )
        ) is not None:
            return hls
        return self._hls_streams.get(url_player_id, key)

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
        queue_data = self.mass.player_queues.queue_data(queue_item.queue_id)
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
        try:
            async with aclosing(
                self._count_as_output_stream(
                    self._encode_file(
                        request,
                        file,
                        queue_item,
                        player,
                        offset,
                        continues_play_from_start=part.start == 0,
                    )
                )
            ) as audio_bytes:
                async for chunk in audio_bytes:
                    if queue_data.session_id != session_id:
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
            file.remove_reader(request)
        if stream_failure is not None or queue_item.streamdetails.stream_error:
            self._log_item_stream_error(queue_item, player, stream_failure)
        elif offset >= file.size:
            # the audio ran up to the end of the file, its real size once it ended short
            self._queue_stream_requests.mark_served_to_end(
                queue_item.queue_id, session_id, queue_item.queue_item_id
            )
            self._log_cut_off(queue_item, file)
        return offset

    async def _encode_file(
        self,
        request: web.Request,
        file: FileStream,
        queue_item: QueueItem,
        player: PlayerProtocol,
        offset: int,
        *,
        continues_play_from_start: bool,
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
        :param continues_play_from_start: Whether the encode continues a play of the file from
            its start.
        """
        assert queue_item.streamdetails is not None
        if file.audio_end is not None and offset >= file.audio_end:
            # the audio ended before this part: there is none to read and encode
            for chunk in file.silence(offset):
                yield chunk
            return
        session_id = request.match_info["session_id"]
        start_ms, run_in = file.encode_start(offset)
        audio_input = self._part_audio_input(
            file,
            queue_item,
            session_id,
            start_ms,
            lambda: is_connected(request),
            continues_play_from_start=continues_play_from_start,
        )
        # the audio that is dropped comes on top of the burst, so it costs the player none
        burst = file.burst(offset) + run_in / file.byte_rate
        position = offset - run_in
        async with aclosing(
            self._player_encode(
                audio_input,
                player,
                file.pcm_format,
                file.output_format,
                queue_id=queue_item.queue_id,
                session_id=session_id,
                queue_item_id=queue_item.queue_item_id,
                pacing_args=output_pacing_args(burst=burst),
                encode_format=file.encode_format,
                encoder_args=file.encoder_args,
                # a file keeps the audio it encoded, so a DSP change restarts its session
                allow_stage=False,
            )
        ) as encoded:
            async for chunk in encoded:
                position += len(chunk)
                if position > offset:
                    yield chunk[offset - position :]
                    offset = position
        # an encode also ends when its audio is taken away or its player has gone, so only
        # a source that was read out for a player that stayed tells where the file ends
        read_out = _source_read_out(queue_item, file.mix)
        if is_connected(request) and read_out and position < file.size:
            # a mix ends its file on purpose: the end of the track is in the next file
            fill = (
                file.mix is None
                and PlaybackQuirk.REQUIRES_COMPLETE_FILES in player.playback_quirks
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
        declared = file.start_position + file.seconds
        if (cut_off := round(decoded - declared, 3)) > 0:
            self.logger.debug(
                "%s has %s%s seconds more audio than its file declared, which is cut off",
                queue_item.name,
                "" if buffer.eof and not buffer.has_error else "at least ",
                cut_off,
            )

    def _declared_length(
        self,
        request: web.Request,
        queue_item: QueueItem,
        start_position: int,
        player: PlayerProtocol,
        pcm_format: AudioFormat,
        output_format: AudioFormat,
        mix_mode: CrossfadeMode | None,
        standard_crossfade_duration: int,
    ) -> tuple[int, MixedTrack | None]:
        """
        Return the length a file or HLS stream of a queue item declares, and what it is cut from.

        :param request: The request the file or HLS stream is made for.
        :param queue_item: The queue item, with its stream details resolved.
        :param start_position: The position in the item the file or HLS stream starts at, in
            seconds.
        :param player: The protocol that renders the stream for the player that fetches it.
        :param pcm_format: PCM format the audio is read in.
        :param output_format: Format of the file or HLS stream.
        :param mix_mode: How the stream mixes its end into the next item, or None for a
            stream that is only the track; DISABLED only plays the fade the item before
            mixed into this one.
        :param standard_crossfade_duration: Configured standard crossfade duration.
        :return: The declared length in frames, and the stream of the track with its mixes
            for a track that is mixed with its neighbours.
        """
        frames = declared_frames(queue_item, output_format.sample_rate, start_position)
        end_ms = start_position * 1000 + -(-frames * 1000 // output_format.sample_rate)
        # what a mix is made from at most; a declared length can be a second too long
        tail_ms = end_ms - (standard_crossfade_duration + 1) * 1000
        with_analysis = False
        if mix_mode == CrossfadeMode.SMART_CROSSFADE:
            with_analysis = self.plans_smart_fades(queue_item.queue_id)
            window = fade_window_seconds(
                mix_mode, standard_crossfade_duration, with_analysis=with_analysis
            )
            tail_ms = end_ms - (int(window) + 1) * 1000
            if with_analysis:
                # only a planned fade slows the end of the track down
                frames += SMART_FADE_STRETCH * output_format.sample_rate
                end_ms += SMART_FADE_STRETCH * 1000
        if mix_mode is None:
            return frames, None
        session_id = request.match_info["session_id"]
        mix = MixedTrack(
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
                player_id=request.match_info["player_id"],
                with_analysis=with_analysis,
            ),
            partial(
                self.audio.get_queue_item_stream,
                queue_item=queue_item,
                pcm_format=pcm_format,
                session_id=session_id,
            ),
        )
        return frames, mix

    async def _serve_hls(
        self,
        request: web.Request,
        queue: PlayerQueue,
        queue_item: QueueItem,
        player: PlayerProtocol,
        plan: _ItemStreamPlan,
    ) -> web.StreamResponse:
        """
        Answer a request for the playlist, the init segment or a segment of an HLS stream.

        An item that goes out with its length (see `item_delivery`) is a VOD stream, any
        other a live one.

        :param request: The request of the player.
        :param queue: The queue the item plays on.
        :param queue_item: The queue item, with its stream details resolved.
        :param player: The protocol that renders the stream for the player that fetches it.
        :param plan: The formats and the mixing of a new HLS stream.
        """
        assert queue_item.streamdetails is not None
        if plan.output_format.content_type not in HLS_CODECS:
            # a url that names a queue position is answered with what the queue holds there
            raise web.HTTPNotFound(reason=f"{queue_item.name} can not be served as HLS")
        delivery = self.item_delivery(
            player,
            queue_item,
            plan.output_format.content_type,
            requested_format=plan.output_format,
            settles=request.method == "GET",
        )
        if delivery != Delivery.HLS:
            return await self._serve_live_item(request, queue, queue_item, player, plan)
        # kept under the id the url names: the protocol that renders it can change in between
        url_player_id = request.match_info["player_id"]
        key = self._hls_stream_key(request, queue, queue_item)
        hls = self._kept_hls_stream(request, url_player_id, key)
        if hls is None and self.passes_through(queue_item, player):
            hls = self._passthrough_hls_stream(queue_item, key.start_position, player, plan)
            self._hls_streams.add(url_player_id, key, hls)
        if hls is None:
            frames, mix = self._declared_length(
                request,
                queue_item,
                key.start_position,
                player,
                plan.pcm_format,
                plan.output_format,
                plan.mix_mode,
                plan.standard_crossfade_duration,
            )
            profile = pacing_profile(queue_item.media_type, queue_item.streamdetails.is_realtime)
            hls = HlsStream(
                plan.pcm_format,
                plan.output_format,
                frames,
                FILE_HEAD_START[profile],
                lambda: _source_read_out(queue_item, mix),
                queue_item.name,
                self.logger,
                short_segments=player.needs_short_hls_segments,
                realtime=profile == PacingProfile.REALTIME,
                start_position=key.start_position,
            )
            hls.mix = mix
            self._hls_streams.add(url_player_id, key, hls)
        part = request.match_info["hls_part"]
        headers = {
            **_HLS_HEADERS,
            "Content-Type": get_mime_type("mp4"),
            "icy-name": sanitize_http_header_value(get_shown_as(queue_item) or queue_item.name),
        }
        if part == PLAYLIST_NAME and hls.passthrough is not None:
            headers["Content-Type"] = get_mime_type("m3u8")
            body = hls.multivariant_playlist(request.query.get(ROUND_QUERY)).encode()
        elif part in (PLAYLIST_NAME, MEDIA_PLAYLIST_NAME):
            headers["Content-Type"] = get_mime_type("m3u8")
            body = hls.playlist().encode()
        elif part == INIT_SEGMENT_NAME:
            if hls.passthrough is None:
                body = await hls.init_segment()
            else:
                body = await self._passthrough_init_segment(
                    request, hls.passthrough, queue_item, player
                )
        elif request.method != "GET":
            # a probe of a segment gets no audio
            resp = web.StreamResponse(headers=headers)
            await resp.prepare(request)
            return resp
        else:
            segment = await self._hls_segment(
                request, hls, queue, queue_item, player, int(part.removesuffix(SEGMENT_SUFFIX))
            )
            return await self._send_segment(request, headers, segment)
        return web.Response(body=body, headers=headers)

    def _passthrough_hls_stream(
        self,
        queue_item: QueueItem,
        start_position: int,
        player: PlayerProtocol,
        plan: _ItemStreamPlan,
    ) -> HlsStream:
        """
        Return the HLS stream of a queue item that is passed through, copied from its file.

        :param queue_item: The queue item, with its stream details resolved.
        :param start_position: The position in the item the stream starts at, in seconds.
        :param player: The protocol that renders the stream for the player that fetches it.
        :param plan: The formats of the stream.
        """
        assert queue_item.streamdetails is not None
        passthrough = self.audio.passthrough_files.get(queue_item.streamdetails)
        assert passthrough is not None
        hls = HlsStream(
            plan.pcm_format,
            replace(
                plan.output_format,
                bit_rate=passthrough.audio_format.bit_rate,
                spatial_format=passthrough.audio_format.spatial_format,
            ),
            (passthrough.frames - passthrough.frame_at(start_position)) * passthrough.frame_samples,
            FILE_HEAD_START[pacing_profile(queue_item.media_type)],
            # a copy that ends without an error has read its file to the end
            lambda: True,
            queue_item.name,
            self.logger,
            short_segments=player.needs_short_hls_segments,
            start_position=start_position,
        )
        hls.passthrough = passthrough
        return hls

    async def _passthrough_init_segment(
        self,
        request: web.Request,
        passthrough: PassthroughFile,
        queue_item: QueueItem,
        player: PlayerProtocol,
    ) -> bytes:
        """
        Return the init segment of a queue item that is passed through, copied from its file.

        :param request: The request of the player.
        :param passthrough: The file.
        :param queue_item: The queue item the stream carries.
        :param player: The protocol that renders the stream for the player that fetches it.
        :raises web.HTTPNotFound: If the file can not be read.
        """
        assert queue_item.streamdetails is not None
        try:
            return await self.audio.passthrough_files.init_segment(
                queue_item.streamdetails, passthrough
            )
        except AudioError as err:
            if request.method == "GET":
                self._report_passthrough_failure(
                    queue_item, request.match_info["session_id"], had_audio=False
                )
            self._log_item_stream_error(queue_item, player, err)
            raise web.HTTPNotFound(reason=f"No audio for {queue_item.name}") from err

    async def _hls_segment(
        self,
        request: web.Request,
        hls: HlsStream,
        queue: PlayerQueue,
        queue_item: QueueItem,
        player: PlayerProtocol,
        index: int,
    ) -> bytes:
        """
        Return a segment of an HLS stream for a request, once its pacing lets it go.

        :param request: The request of the player.
        :param hls: The HLS stream.
        :param queue: The queue the item plays on.
        :param queue_item: The queue item the stream carries.
        :param player: The protocol that renders the stream for the player that fetches it.
        :param index: Number of the segment, 0 for the first.
        :raises web.HTTPNotFound: If the stream has no such segment, or no audio for it.
        """
        assert queue_item.streamdetails is not None
        if index >= hls.segment_count:
            raise web.HTTPNotFound(reason=f"{queue_item.name} has no segment {index}")
        session_id = request.match_info["session_id"]
        self._update_audio_processing_context(
            queue=queue,
            queue_item=queue_item,
            pcm_format=hls.pcm_format if hls.passthrough is None else None,
            overlay_enabled=False,
            session_id=session_id,
        )
        if hls.passthrough is not None:
            player_id = player.player.player_id if player.player else player.protocol_id
            self.audio_processing.update_output(
                player_id,
                passthrough_output_plan(player_id, hls.output_format),
                queue_id=queue.queue_id,
                session_id=session_id,
                queue_item_id=queue_item.queue_item_id,
            )
            self._prepare_item_after_passthrough(hls, queue_item, index)
        try:
            segment = await hls.segment(
                index,
                partial(self._encode_hls, hls, queue_item, player, session_id),
                lambda: is_connected(request),
            )
        except AudioError as err:
            self._log_item_stream_error(queue_item, player, err)
            raise web.HTTPNotFound(reason=f"No audio for segment {index}") from err
        if segment is None:
            if not is_connected(request):
                raise web.HTTPNotFound(reason=f"The player left before it got segment {index}")
            raise web.HTTPNotFound(reason=f"The audio broke off before segment {index}")
        if index == hls.segment_count - 1 and not queue_item.streamdetails.stream_error:
            self._queue_stream_requests.mark_served_to_end(
                queue.queue_id, session_id, queue_item.queue_item_id
            )
        return segment

    async def _send_segment(
        self, request: web.Request, headers: dict[str, str], segment: bytes
    ) -> web.Response:
        """
        Send a segment of an HLS stream to the player that asked for it.

        :param request: The request of the player.
        :param headers: The headers of the answer.
        :param segment: The segment.
        """
        resp = web.Response(body=segment, headers=headers)
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            await resp.prepare(request)
            await resp.write_eof()
        except ConnectionError as err:
            self.logger.debug(
                "The answer to %s (%s bytes) broke off after %.1f seconds: %s",
                request.path,
                len(segment),
                loop.time() - started,
                err or type(err).__name__,
            )
        return resp

    async def _encode_hls(
        self,
        hls: HlsStream,
        queue_item: QueueItem,
        player: PlayerProtocol,
        session_id: str,
        index: int,
        wanted: Callable[[], bool],
    ) -> AsyncGenerator[bytes]:
        """
        Encode the HLS stream of a queue item from the start of a segment to its end.

        It runs as fast as its segments are asked for: the HLS stream paces the segments it
        hands out (`HlsStream.hold_seconds`).

        :param hls: The HLS stream.
        :param queue_item: The queue item the stream carries.
        :param player: The protocol that renders the stream for the player that fetches it.
        :param session_id: The playback session the stream belongs to.
        :param index: Number of the segment the encode starts with.
        :param wanted: Reports whether the encode is still wanted.
        """
        if hls.passthrough is not None:
            encoded = self._count_as_output_stream(
                self._copy_passthrough(hls, hls.passthrough, queue_item, session_id, index)
            )
        else:
            start_ms, encoder_args = hls.encode_start(index)
            audio_input = self._part_audio_input(hls, queue_item, session_id, start_ms, wanted)
            encoded = self._player_encode(
                # a player fetches the segments one by one: the run counts while it plays
                self._count_as_output_stream(audio_input),
                player,
                hls.pcm_format,
                hls.output_format,
                queue_id=queue_item.queue_id,
                session_id=session_id,
                queue_item_id=queue_item.queue_item_id,
                # the HLS stream paces the segments it hands out (HlsStream.hold_seconds)
                pacing_args=[],
                encode_format=hls.encode_format,
                encoder_args=encoder_args,
                # the stream keeps the segments it encoded, so a DSP change restarts its session
                allow_stage=False,
            )
        loaded = False
        async with aclosing(encoded):
            async for chunk in encoded:
                if not loaded:
                    loaded = True
                    # the queue hands the player its next item once this one is loaded,
                    # again after a seek
                    self.mass.player_queues.track_loaded_in_buffer(
                        queue_item.queue_id, queue_item.queue_item_id
                    )
                yield chunk

    async def _copy_passthrough(
        self,
        hls: HlsStream,
        passthrough: PassthroughFile,
        queue_item: QueueItem,
        session_id: str,
        index: int,
    ) -> AsyncGenerator[bytes]:
        """
        Copy the file of a queue item that is passed through, from the start of a segment to its end.

        :param hls: The HLS stream of the item.
        :param passthrough: The file.
        :param queue_item: The queue item the stream carries.
        :param session_id: The playback session the stream belongs to.
        :param index: Number of the segment the copy starts with.
        """
        streamdetails = queue_item.streamdetails
        assert streamdetails is not None
        streamdetails.stream_error = False
        first_frame = (
            passthrough.frame_at(hls.start_position)
            + index * hls.segment_frames // passthrough.frame_samples
        )
        has_audio = False
        try:
            async with aclosing(
                self.audio.passthrough_files.copy(
                    streamdetails,
                    passthrough,
                    first_frame,
                    encoder_args(hls.output_format, hls.segment_seconds),
                )
            ) as copied:
                async for chunk in copied:
                    has_audio = True
                    yield chunk
        except AudioError:
            self._report_passthrough_failure(queue_item, session_id, had_audio=has_audio)
            raise

    def _report_passthrough_failure(
        self, queue_item: QueueItem, session_id: str, had_audio: bool
    ) -> None:
        """
        Record that the file of a queue item that is passed through could not be read.

        :param queue_item: The queue item.
        :param session_id: The playback session the audio was for.
        :param had_audio: Whether audio was read before it failed; an item that gave none is
            no longer available.
        """
        assert queue_item.streamdetails is not None
        queue_item.streamdetails.stream_error = True
        if not had_audio:
            queue_item.available = False
        self.mass.player_queues.report_source_failure(queue_item, session_id)

    def _prepare_item_after_passthrough(
        self, hls: HlsStream, queue_item: QueueItem, index: int
    ) -> None:
        """
        Have the audio of the next item made ready once a passed through item nears its end.

        :param hls: The HLS stream of the passed through item.
        :param queue_item: The passed through item.
        :param index: Number of the segment that is asked for.
        """
        lead_frames = NEXT_ITEM_LEAD_SECONDS * hls.output_format.sample_rate
        if hls.next_item_prepared or (index + 1) * hls.segment_frames < hls.frames - lead_frames:
            return
        next_item = self.mass.player_queues.get_next_item(
            queue_item.queue_id, queue_item.queue_item_id
        )
        # the connection of a live source would time out before the player gets to it
        if next_item and next_item.media_type in (MediaType.TRACK, MediaType.SOUND_EFFECT):
            hls.next_item_prepared = True
            self.mass.player_queues.prepare_next_audio_buffer(
                queue_item.queue_id, queue_item.queue_item_id
            )

    async def _serve_live_item(
        self,
        request: web.Request,
        queue: PlayerQueue,
        queue_item: QueueItem,
        player: PlayerProtocol,
        plan: _ItemStreamPlan,
    ) -> web.StreamResponse:
        """
        Answer a request for a part of the live HLS stream of a queue item.

        The stream starts with a request for its playlist. A radio station or a live source
        gets a window, anything else an EVENT playlist. A request for the playlist after a
        player got its end is another play of the item, which gets a new stream.

        :param request: The request of the player.
        :param queue: The queue the item plays on.
        :param queue_item: The queue item, with its stream details resolved.
        :param player: The protocol that renders the stream for the player that fetches it.
        :param plan: The formats and the mixing of a new stream.
        """
        assert queue_item.streamdetails is not None
        # kept under the id the url names: the protocol that renders it can change in between
        url_player_id = request.match_info["player_id"]
        key = _live_item_key(request, queue_item)
        live = self._live_hls_streams.get(url_player_id, key)
        starts = request.method == "GET" and request.match_info["hls_part"] == PLAYLIST_NAME
        if starts and (live is None or live.played_out):
            if live is not None:
                live.close()
            session_id = request.match_info["session_id"]
            queue_data = self.mass.player_queues.queue_data(queue.queue_id)
            profile = pacing_profile(queue_item.media_type, queue_item.streamdetails.is_realtime)
            live = LiveHlsStream(
                plan.output_format.sample_rate,
                STREAM_HEAD_START[profile],
                lambda: queue_data.session_id == session_id,
                self.logger,
                window=queue_item.media_type == MediaType.RADIO,
            )
            self._live_hls_streams.add(url_player_id, key, live)
            self._update_audio_processing_context(
                queue=queue,
                queue_item=queue_item,
                pcm_format=plan.pcm_format,
                overlay_enabled=plan.mix_overlay,
                session_id=session_id,
            )
            audio_input = self._item_audio_input(
                queue,
                queue_item,
                player,
                plan.pcm_format,
                plan.crossfade_mode,
                plan.fade_in_pending,
                plan.mix_overlay,
                session_id,
                url_player_id,
                live.wanted,
            )
            live.start(
                self._encode_live_item(
                    live,
                    queue,
                    queue_item,
                    player,
                    audio_input,
                    plan.pcm_format,
                    plan.output_format,
                    plan.fade_in_pending,
                    session_id,
                )
            )
        return await self._serve_live_part(request, live)

    async def _serve_live_flow(
        self,
        request: web.Request,
        queue: PlayerQueue,
        start_queue_item: QueueItem,
        player: PlayerProtocol,
        plan: _FlowStreamPlan,
    ) -> web.StreamResponse:
        """
        Answer a request for a part of the flow stream of a queue as a live HLS stream.

        The stream starts with a request for its playlist, which is an EVENT playlist.

        :param request: The request of the player.
        :param queue: The queue the flow stream plays.
        :param start_queue_item: The item the flow stream starts with.
        :param player: The protocol that renders the stream for the player that fetches it.
        :param plan: The formats and the mixing of a new stream.
        """
        url_player_id = request.match_info["player_id"]
        live = self._live_hls_streams.get(url_player_id, _flow_key(request))
        if (
            live is None
            and request.method == "GET"
            and request.match_info["hls_part"] == PLAYLIST_NAME
        ):
            session_id = request.match_info["session_id"]
            queue_data = self.mass.player_queues.queue_data(queue.queue_id)
            live = LiveHlsStream(
                plan.output_format.sample_rate,
                STREAM_HEAD_START[PacingProfile.BUFFERED],
                lambda: queue_data.session_id == session_id,
                self.logger,
            )
            self._live_hls_streams.add(url_player_id, _flow_key(request), live)
            self._update_audio_processing_context(
                queue=queue,
                queue_item=start_queue_item,
                pcm_format=plan.pcm_format,
                overlay_enabled=plan.mix_overlay,
                session_id=session_id,
            )
            live.start(
                self._encode_live_flow(live, queue, start_queue_item, player, plan, session_id)
            )
        return await self._serve_live_part(request, live)

    async def _serve_live_part(
        self, request: web.Request, live: LiveHlsStream | None
    ) -> web.StreamResponse:
        """
        Answer a request for the playlist, the init segment or a segment of a live HLS stream.

        :param request: The request of the player.
        :param live: The live HLS stream, None when there is none for the request.
        :raises web.HTTPNotFound: For a stream that is not there, or a part it does not have.
        """
        part = request.match_info["hls_part"]
        if part == MEDIA_PLAYLIST_NAME:
            raise web.HTTPNotFound(reason=f"A live HLS stream has no {part}")
        headers = {**_HLS_HEADERS, "Content-Type": get_mime_type("mp4")}
        if part == PLAYLIST_NAME:
            headers["Content-Type"] = get_mime_type("m3u8")
        if request.method != "GET":
            # a probe gets no audio, and starts no stream
            resp = web.StreamResponse(headers=headers)
            await resp.prepare(request)
            return resp
        if live is None:
            raise web.HTTPNotFound(reason=f"No live HLS stream for {part}")
        connected = partial(is_connected, request)
        body: bytes | None
        if part == PLAYLIST_NAME:
            body = (await live.playlist(connected)).encode()
        elif part == INIT_SEGMENT_NAME:
            body = await live.init_segment(connected)
        else:
            body = await live.segment(int(part.removesuffix(SEGMENT_SUFFIX)), connected)
        if body is None:
            raise web.HTTPNotFound(reason=f"The live HLS stream has no {part}")
        return web.Response(body=body, headers=headers)

    async def _encode_live_item(
        self,
        live: LiveHlsStream,
        queue: PlayerQueue,
        queue_item: QueueItem,
        player: PlayerProtocol,
        audio_input: AsyncGenerator[bytes],
        pcm_format: AudioFormat,
        output_format: AudioFormat,
        fade_in_pending: bool,
        session_id: str,
    ) -> AsyncGenerator[bytes]:
        """
        Encode the live HLS stream of a queue item, for as long as the stream runs.

        The stream holds the claim on the item while it runs.

        :param live: The live HLS stream.
        :param queue: The queue the item plays on.
        :param queue_item: The queue item, with its stream details resolved.
        :param player: The protocol that renders the stream for the player that fetches it.
        :param audio_input: The audio of the item.
        :param pcm_format: PCM format the audio is read in.
        :param output_format: Format of the stream.
        :param fade_in_pending: Whether the item before mixed a fade into this one.
        :param session_id: The playback session the stream belongs to.
        """
        assert queue_item.streamdetails is not None
        end_claim = self.audio.claim_item(
            queue_item,
            session_id,
            f"live HLS stream of {player.display_name} for {queue_item.name}",
        )
        try:
            audio_input = self._follow_single_item_stream(
                audio_input, queue_item, session_id, loads_next=True, faded_in=fade_in_pending
            )
            async with aclosing(
                self._encode_live(
                    live,
                    self._count_as_output_stream(audio_input),
                    player,
                    pcm_format,
                    output_format,
                    queue_id=queue.queue_id,
                    session_id=session_id,
                    queue_item_id=queue_item.queue_item_id,
                )
            ) as encoded:
                async for chunk in encoded:
                    yield chunk
        except AudioError as err:
            self._log_item_stream_error(queue_item, player, err)
        finally:
            end_claim()

    async def _encode_live_flow(
        self,
        live: LiveHlsStream,
        queue: PlayerQueue,
        start_queue_item: QueueItem,
        player: PlayerProtocol,
        plan: _FlowStreamPlan,
        session_id: str,
    ) -> AsyncGenerator[bytes]:
        """
        Encode the flow stream of a queue as a live HLS stream, for as long as the stream runs.

        :param live: The live HLS stream.
        :param queue: The queue the flow stream plays.
        :param start_queue_item: The item the flow stream starts with.
        :param player: The protocol that renders the stream for the player that fetches it.
        :param plan: The formats and the mixing of the stream.
        :param session_id: The playback session the stream belongs to.
        """
        flow_stream = self._flow_audio_input(
            queue, start_queue_item, plan.pcm_format, plan.mix_overlay, session_id, live.wanted
        )
        encode = self._encode_live(
            live,
            self._count_as_output_stream(flow_stream),
            player,
            plan.pcm_format,
            plan.output_format,
            queue_id=queue.queue_id,
            session_id=session_id,
        )
        try:
            async with aclosing(encode) as encoded:
                async for chunk in encoded:
                    yield chunk
        except AudioError as err:
            self.logger.error(
                "Error streaming the flow stream of %s to %s: %s",
                queue.display_name,
                player.display_name,
                root_cause(err),
            )

    def _encode_live(
        self,
        live: LiveHlsStream,
        audio_input: AsyncGenerator[bytes],
        player: PlayerProtocol,
        pcm_format: AudioFormat,
        output_format: AudioFormat,
        *,
        queue_id: str,
        session_id: str,
        queue_item_id: str | None = None,
        live_source: bool = False,
    ) -> AsyncGenerator[bytes]:
        """
        Return the encode of a live HLS stream, paced as a stream of its source is.

        It hands over the head start of the stream at once, then runs at playback speed. See
        the usage policy.

        :param live: The live HLS stream.
        :param audio_input: The audio of the stream.
        :param player: The protocol that renders the stream for the player that fetches it.
        :param pcm_format: PCM format of the audio.
        :param output_format: Format of the stream.
        :param queue_id: The queue, or player of a live source, the stream plays on.
        :param session_id: The playback session the stream belongs to.
        :param queue_item_id: The queue item, for the stream of a single item.
        :param live_source: Whether the audio is that of a live source.
        """
        return self._player_encode(
            audio_input,
            player,
            pcm_format,
            output_format,
            queue_id=queue_id,
            session_id=session_id,
            queue_item_id=queue_item_id,
            pacing_args=output_pacing_args(burst=live.head_start_seconds),
            encode_format=encode_format_of(output_format),
            encoder_args=encoder_args(output_format, LIVE_SEGMENT_SECONDS),
            live_source=live_source,
            head_start=live.head_start_seconds,
        )

    def _queue_flow_pcm(
        self,
        queue_id: str,
        queue_item_id: str,
        session_id: str | None,
        pcm_format: AudioFormat,
        flow_layout: FlowLayout | None,
    ) -> AsyncGenerator[bytes]:
        """
        Return the flow stream of a queue as raw PCM, for a player that takes it directly.

        :param queue_id: The queue to stream.
        :param queue_item_id: The item the playback session started at.
        :param session_id: The playback session the stream belongs to.
        :param pcm_format: The PCM format to stream in.
        :param flow_layout: The layout of a multi-channel player to build the stream in.
        """
        queue = self.mass.player_queues.get(queue_id)
        assert queue
        start_queue_item = self._get_flow_start_item(queue, queue_item_id)
        assert start_queue_item
        mix_overlay = overlay_mixed_in(queue, start_queue_item, flow_mode=True)
        self._update_audio_processing_context(
            queue=queue,
            queue_item=start_queue_item,
            pcm_format=pcm_format,
            overlay_enabled=mix_overlay,
            session_id=session_id,
        )
        flow_stream = self._flow_audio_input(
            queue, start_queue_item, pcm_format, mix_overlay, session_id, flow_layout=flow_layout
        )
        return self._count_as_output_stream(flow_stream)

    def _queue_item_pcm(
        self,
        queue_id: str,
        queue_item_id: str,
        session_id: str | None,
        pcm_format: AudioFormat,
        player: PlayerProtocol | None,
        player_id: str | None,
    ) -> AsyncGenerator[bytes]:
        """
        Return the stream of a single queue item as raw PCM, for a player that takes it directly.

        :param queue_id: The queue the item plays on.
        :param queue_item_id: The queue item to stream.
        :param session_id: The playback session the stream belongs to.
        :param pcm_format: The PCM format to stream in.
        :param player: The protocol that plays the stream, or None for a stream without one,
            which is mixed with no neighbour.
        :param player_id: The id the player asks for the stream under.
        """
        queue_item = self.mass.player_queues.get_item(queue_id, queue_item_id)
        assert queue_item
        queue = self.mass.player_queues.get(queue_id)
        assert queue  # the item was found in that queue's data, so the queue exists
        crossfade_mode, fade_in_pending, mix_overlay = self._select_item_mix(
            queue, queue_item, player
        )
        self._update_audio_processing_context(
            queue=queue,
            queue_item=queue_item,
            pcm_format=pcm_format,
            overlay_enabled=mix_overlay,
            session_id=session_id,
        )
        inner_stream = self._item_audio_input(
            queue,
            queue_item,
            player,
            pcm_format,
            crossfade_mode,
            fade_in_pending,
            mix_overlay,
            session_id,
            player_id,
            pulled=True,
        )
        # the HTTP route and the flow stream record the first chunk that goes out to the
        # player; this stream is handed to the player provider itself, so record it here, on
        # the final stream: an overlay mix that fails before emitting audio served nothing
        inner_stream = self._follow_single_item_stream(
            inner_stream,
            queue_item,
            session_id,
            loads_next=player is not None and player.supports_feature(PlayerFeature.ENQUEUE),
            faded_in=fade_in_pending,
        )
        return self._count_as_output_stream(inner_stream)

    def _item_audio_input(  # noqa: PLR0913
        self,
        queue: PlayerQueue,
        queue_item: QueueItem,
        player: PlayerProtocol | None,
        pcm_format: AudioFormat,
        crossfade_mode: CrossfadeMode,
        fade_in_pending: bool,
        mix_overlay: bool,
        session_id: str | None,
        player_id: str | None,
        consumer_connected: Callable[[], bool] | None = None,
        *,
        pulled: bool = False,
    ) -> AsyncGenerator[bytes]:
        """
        Return the audio of the single item stream of a queue item, as PCM.

        :param queue: The queue the item plays on.
        :param queue_item: The queue item, with its stream details resolved.
        :param player: The protocol that renders the stream for the player that fetches it,
            or None for a stream without one, which is mixed with no neighbour.
        :param pcm_format: PCM format to read the audio in.
        :param crossfade_mode: How the stream mixes its end into the next item.
        :param fade_in_pending: Whether the item before mixed a fade into this one.
        :param mix_overlay: Whether an overlay is mixed into the stream.
        :param session_id: The playback session the stream belongs to.
        :param player_id: The id the player fetches the stream under.
        :param consumer_connected: Reports whether the consumer of the stream is still there.
        :param pulled: Whether a protocol pulls the stream as raw PCM.
        """
        audio_input: AsyncGenerator[bytes]
        if player is not None and _item_mix_mode(crossfade_mode, fade_in_pending) is not None:
            # crossfade is enabled (or a fade into this item waits), use special
            # crossfaded single item stream where the crossfade of the next track is
            # present in the stream of a single track. This only works if the player
            # supports gapless playback!
            audio_input = self.audio.get_queue_item_stream_with_smartfade(
                player=player,
                queue_item=queue_item,
                pcm_format=pcm_format,
                crossfade_mode=crossfade_mode,
                standard_crossfade_duration=get_standard_crossfade_duration(self.mass),
                session_id=session_id,
                consumer_connected=consumer_connected,
                player_id=player_id,
                pulled=pulled,
                with_analysis=crossfade_mode == CrossfadeMode.SMART_CROSSFADE
                and self.plans_smart_fades(queue.queue_id),
            )
        else:
            # no crossfade, just a regular single item stream
            audio_input = self.audio.get_queue_item_stream(
                queue_item=queue_item,
                pcm_format=pcm_format,
                seek_position=(
                    int(queue_item.streamdetails.seek_position) if queue_item.streamdetails else 0
                ),
                playback_speed=cast(
                    "float", queue_item.extra_attributes.get("playback_speed", 1.0)
                ),
                session_id=session_id,
                consumer_connected=consumer_connected,
                pulled=pulled,
            )
        if mix_overlay:
            audio_input = self.audio.get_overlay_mixed_stream(queue, audio_input, pcm_format)
        return audio_input

    def _flow_audio_input(
        self,
        queue: PlayerQueue,
        start_queue_item: QueueItem,
        pcm_format: AudioFormat,
        mix_overlay: bool,
        session_id: str | None,
        consumer_connected: Callable[[], bool] | None = None,
        flow_layout: FlowLayout | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Return the audio of the flow stream of a queue, as PCM.

        :param queue: The queue the flow stream plays.
        :param start_queue_item: The item the flow stream starts with.
        :param pcm_format: PCM format to read the audio in.
        :param mix_overlay: Whether an overlay is mixed into the stream.
        :param session_id: The playback session the stream belongs to.
        :param consumer_connected: Reports whether the consumer of the stream is still there.
        :param flow_layout: The layout of a multi-channel player to build the stream in.
        """
        flow_stream = self.audio.get_queue_flow_stream(
            queue=queue,
            start_queue_item=start_queue_item,
            pcm_format=pcm_format,
            session_id=session_id,
            consumer_connected=consumer_connected,
            flow_layout=flow_layout,
        )
        if mix_overlay:
            flow_stream = self.audio.get_overlay_mixed_stream(queue, flow_stream, pcm_format)
        return flow_stream

    def _part_audio_input(
        self,
        stream: FileStream | HlsStream,
        queue_item: QueueItem,
        session_id: str,
        start_ms: int,
        wanted: Callable[[], bool],
        *,
        continues_play_from_start: bool = False,
    ) -> AsyncGenerator[bytes]:
        """
        Return the audio of a queue item served in parts, as PCM, from a point in its stream.

        :param stream: The file or HLS stream the item is served as.
        :param queue_item: The queue item, with its stream details resolved.
        :param session_id: The playback session the stream belongs to.
        :param start_ms: Milliseconds into the stream the audio starts at.
        :param wanted: Reports whether the audio is still wanted.
        :param continues_play_from_start: Whether the audio continues a play of the stream from
            its start.
        """
        assert queue_item.streamdetails is not None
        if stream.mix is not None:
            return stream.mix.read(start_ms * stream.pcm_format.pcm_sample_size // 1000, wanted)
        start_position = stream.start_position
        return self.audio.get_queue_item_stream(
            queue_item=queue_item,
            pcm_format=stream.pcm_format,
            seek_position_ms=start_position * 1000 + start_ms,
            session_id=session_id,
            consumer_connected=wanted,
            # the stream of an item that starts at a position begins past the item's start
            continues_play_from_start=continues_play_from_start and start_position == 0,
        )

    def _player_encode(  # noqa: PLR0913
        self,
        audio_input: AsyncGenerator[bytes],
        player: PlayerProtocol,
        pcm_format: AudioFormat,
        output_format: AudioFormat,
        *,
        queue_id: str,
        session_id: str,
        queue_item_id: str | None = None,
        pacing_args: list[str],
        encode_format: AudioFormat | None = None,
        encoder_args: list[str] | None = None,
        chunk_size: int | None = None,
        live_source: bool = False,
        allow_stage: bool = True,
        stage_pacing: PacingProfile | None = None,
        head_start: float | None = None,
        wav_data_size: int | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Return audio encoded for a player, through the filters of its output plan.

        A stream that starts while the player's DSP is live runs that DSP in a stage that
        follows DSP changes while it plays (see `StreamsAudio.get_live_dsp_stream`).

        :param audio_input: The audio to encode, as PCM.
        :param player: The protocol that renders the audio for the player.
        :param pcm_format: PCM format of the audio.
        :param output_format: Format the player gets.
        :param queue_id: The queue, or player of a live source, the audio plays on.
        :param session_id: The playback session the audio belongs to.
        :param queue_item_id: The queue item, for the stream of a single item.
        :param pacing_args: The ffmpeg input arguments that pace the encode, see the usage
            policy. Empty for a stream that is paced elsewhere.
        :param encode_format: Format the encode writes, when the output is cut from it.
        :param encoder_args: Extra ffmpeg output arguments of the encode.
        :param chunk_size: Size of the chunks to yield, None for what the encode has written.
        :param live_source: Whether the audio is that of a live source.
        :param allow_stage: False for a stream that must keep a pace the stage cannot have, so a
            DSP change restarts its session.
        :param stage_pacing: The pacing profile of an item that is not realtime. When the item
            gets the stage, the server paces it from when the player runs out of the track
            before, instead of `pacing_args`.
        :param head_start: Seconds of audio `pacing_args` hand over ahead of playback, None for
            the head start of a buffered track.
        :param wav_data_size: Size in bytes of the audio the header of a WAV stream declares,
            None for a stream of unknown length.
        """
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
            queue_item_id=queue_item_id,
        )
        staged_input, filter_params = self.audio.get_live_dsp_stream(
            audio_input,
            get_output_plan(),
            get_output_plan,
            None if live_source else (queue_id, session_id, queue_item_id),
            allow_stage=allow_stage,
            head_start=head_start,
            heard_at=partial(
                self._heard_at,
                player,
                None
                if live_source or queue_item_id is None
                else (queue_id, session_id, queue_item_id),
            ),
        )
        if (
            stage_pacing is not None
            and queue_item_id is not None
            and staged_input is not audio_input
        ):
            staged_input = self._pace_live_item_stream(
                staged_input, pcm_format, queue_id, session_id, queue_item_id, stage_pacing
            )
            pacing_args = []
        return get_ffmpeg_stream(
            audio_input=staged_input,
            input_format=pcm_format,
            output_format=encode_format or output_format,
            filter_params=filter_params,
            chunk_size=chunk_size,
            extra_input_args=pacing_args,
            extra_output_args=encoder_args,
            zero_wav_data_size=PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE in player.playback_quirks,
            wav_data_size=wav_data_size,
        )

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
        Pace a track that follows DSP changes, so the player holds no more than its head start.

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
        # rest of that one. That rest counts against the head start, which goes out at the
        # pace while the rest plays, so the player never holds more than the head start
        pace, burst, catchup = output_pace(profile)
        start_time = plays_from = self.mass.loop.time()
        ended = self._live_item_stream_ends.get(queue_id)
        if ended is not None and ended.session_id == session_id:
            plays_from = max(start_time, ended.time)
            held = plays_from - start_time
            start_time = max(start_time, plays_from - burst)
            burst = max(0.0, burst - held)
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
            session_id, plays_from + seconds, queue_item_id, seconds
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

    def _select_item_mix(
        self, queue: PlayerQueue, queue_item: QueueItem, player: PlayerProtocol | None
    ) -> tuple[CrossfadeMode, bool, bool]:
        """
        Return how the single item stream of a queue item is mixed.

        :param queue: The queue the item plays on.
        :param queue_item: The item about to be streamed.
        :param player: The protocol that plays the stream, or None for a stream without one,
            which mixes its end into nothing.
        :return: How the stream mixes its end into the next item, whether the item before
            mixed a fade into this one, and whether the overlay of the queue is mixed in.
        """
        if self.passes_through(queue_item, player):
            return CrossfadeMode.DISABLED, False, False
        crossfade_mode = (
            self._select_item_crossfade_mode(queue, queue_item, player)
            if player is not None and queue_item.streamdetails is not None
            else CrossfadeMode.DISABLED
        )
        # the item before may have mixed (or be mixing) a fade into this one,
        # which only the smart fade stream plays
        fade_in_pending = self.audio.fade_into_pending(queue.queue_id, queue_item.queue_item_id)
        mix_overlay = overlay_mixed_in(queue, queue_item, flow_mode=False)
        return crossfade_mode, fade_in_pending, mix_overlay

    def _select_item_crossfade_mode(
        self, queue: PlayerQueue, queue_item: QueueItem, player: PlayerProtocol
    ) -> CrossfadeMode:
        """
        Return how the stream of a single queue item mixes its end into the next item.

        :param queue: The queue the item plays on.
        :param queue_item: The item about to be streamed, with its stream details resolved.
        :param player: The player that plays the item.
        """
        # a realtime source gets a fade decided from what its boundary
        # can actually deliver (see _select_buffered_crossfade)
        crossfade_mode = tail_crossfade_mode(self.get_crossfade_mode(queue), queue_item)
        if (
            crossfade_mode != CrossfadeMode.DISABLED
            and (refusal := item_stream_mix_refusal(player)) is not None
        ):
            if crossfade_mode == CrossfadeMode.VOICE_OVER:
                self.logger.debug(
                    "Ignoring the tail overlap of %s: player %s %s",
                    queue_item.name,
                    player.display_name,
                    refusal,
                )
            else:
                self.logger.debug(
                    'Crossfade disabled: player %s %s, pick "Continuous stream" as its '
                    "playback method to crossfade on this player",
                    player.display_name,
                    refusal,
                )
            crossfade_mode = CrossfadeMode.DISABLED
        return crossfade_mode

    def _update_audio_processing_context(
        self,
        queue: PlayerQueue,
        queue_item: QueueItem,
        pcm_format: AudioFormat | None,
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
        :param pcm_format: Shared PCM format leaving queue processing, None for an item that
            is passed through.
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

    def _announcement_requires_content_length(
        self, player_id: str, announce_data: AnnounceData
    ) -> bool:
        """
        Return whether an announcement stream must be served with a fixed content length.

        Announcement urls are registered under the id of the player, but the stream
        may be fetched by one of its protocols; the protocol that performs the fetch
        tells whether it needs one.

        :param player_id: The id the announcement url is registered under.
        :param announce_data: The data of the announcement.
        """
        announce_player = None
        if announce_player_id := announce_data.get("announce_player_id"):
            announce_player = self.mass.players.get_protocol(announce_player_id)
        if announce_player is None and (player := self.mass.players.get_player(player_id)):
            announce_player = player.resolve_output_protocol()
        if announce_player is None:
            return False
        return PlaybackQuirk.REQUIRES_CONTENT_LENGTH in announce_player.playback_quirks

    def _icy_framing(
        self,
        request: web.Request,
        player: PlayerProtocol,
        track_info: Callable[[], tuple[str, str | None]],
    ) -> _IcyFraming | None:
        """
        Return the ICY framing of a stream, None when its player gets no track info in it.

        :param request: The stream request.
        :param player: The protocol that renders the stream for the player that fetches it.
        :param track_info: Returns the title and the image url (if any) of what the stream plays
            at the moment it is called.
        """
        setting = player.icy_metadata
        if setting is IcyMetadata.DISABLED or request.headers.get("Icy-MetaData", "") != "1":
            return None
        return _IcyFraming(track_info, full=setting is IcyMetadata.FULL)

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

    def _log_item_stream_error(
        self, queue_item: QueueItem, player: PlayerProtocol, failure: AudioError | None
    ) -> None:
        """
        Log that the stream of a queue item to a player failed.

        :param queue_item: The queue item that was streamed.
        :param player: The player it was streamed to.
        :param failure: The error the audio failed with; None when an earlier log line tells.
        """
        self.logger.error(
            "Error streaming QueueItem %s (%s) to %s: %s",
            queue_item.name,
            queue_item.uri,
            player.display_name,
            # every stage in between replaces the message with one of its own, so
            # the reason worth reporting is the one at the bottom of the chain
            root_cause(failure) if failure else "see the preceding log",
        )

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
            self._use_all_networks,
            self.publish_ip,
            self.publish_port,
            tuple(self._publish_addresses),
        )
        if previous is None or previous == current:
            self._network_fingerprint = current
            return
        # a second config change can cut this run short with only a part moved over, so the next
        # one runs again whatever the network is by then, the previous one included
        self._network_fingerprint = ()
        await self.mass.discovery.follow_player_network()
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

    async def _wait_for_source_length(
        self, request: web.Request, player: PlayerProtocol, queue_item: QueueItem
    ) -> None:
        """
        Let the source of a podcast episode tell its length before its audio is first sent.

        Only the request that fixes the length the episode declares waits, for a source that
        is not open yet, and no longer than `SOURCE_LENGTH_WAIT`: the one that settles whether
        the episode goes out as a file, or the first one for its HLS stream.

        :param request: The request for the audio of the episode.
        :param player: The player that fetches the stream.
        :param queue_item: The episode, with its stream details resolved.
        """
        assert queue_item.streamdetails is not None
        if "hls_part" in request.match_info:
            url_player_id = request.match_info["player_id"]
            hls_key = self._hls_stream_key(
                request, self.mass.player_queues.get(queue_item.queue_id), queue_item
            )
            live_key = _live_item_key(request, queue_item)
            declares_length = (
                self._kept_hls_stream(request, url_player_id, hls_key) is None
                and self._live_hls_streams.get(url_player_id, live_key) is None
            )
        else:
            codec = ContentType.try_parse(request.match_info["fmt"])
            declares_length = (
                codec in FILE_CODECS
                and Delivery.FILE in player.deliveries_for(codec)
                and self._item_delivery.delivery_choice(
                    queue_item.queue_id, queue_item.queue_item_id
                )
                is None
            )
        if not (declares_length and source_length_is_pending(queue_item)):
            return
        opening = self.mass.create_task(
            self.audio.get_audio_buffer(
                queue_item,
                seek_position_ms=int(queue_item.streamdetails.seek_position) * 1000,
                reason="file length",
                consumer_connected=lambda: is_connected(request),
            ),
            task_name=f"source_length_{queue_item.queue_id}",
            log_exceptions=False,
        )
        # left running when the wait ends: whatever the request then gets reads from the
        # source this opens, and reports a source that fails. A source tells its length
        # with its first audio, before its buffer holds enough of it to be ready
        with suppress(TimeoutError):
            async with asyncio.timeout(SOURCE_LENGTH_WAIT):
                while not (opening.done() or source_length_is_known(queue_item)):
                    await asyncio.sleep(0.02)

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

    def __init__(self, track_info: Callable[[], tuple[str, str | None]], *, full: bool) -> None:
        """
        Initialize the framing of one stream.

        :param track_info: Returns the title and the image url (if any) of what the stream plays
            at the moment it is called.
        :param full: Whether the blocks carry the image, which sends them less often.
        """
        self._track_info = track_info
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
                title, image_url = self._track_info()
                yield _icy_block(title, image_url if self._full else None)
                self._bytes_until_meta = self._interval


@dataclass(frozen=True, slots=True)
class _ItemStreamPlan:
    """How a request for a single queue item stream is answered, once its details are known."""

    standard_crossfade_duration: int
    # how the stream mixes its end into the next item
    crossfade_mode: CrossfadeMode
    # whether the item before mixed (or is mixing) a fade into this one
    fade_in_pending: bool
    # whether the audio overlay of the queue is mixed into the stream
    mix_overlay: bool
    pcm_format: AudioFormat
    output_format: AudioFormat
    headers: dict[str, str]
    # frames the titles into the stream of a radio item, for a player that gets them
    icy: _IcyFraming | None

    @property
    def mix_mode(self) -> CrossfadeMode | None:
        """Return the mode the stream is mixed with its neighbours in (see `_item_mix_mode`)."""
        return _item_mix_mode(self.crossfade_mode, self.fade_in_pending)


@dataclass(frozen=True, slots=True)
class _FlowStreamPlan:
    """How a request for the flow stream of a queue is answered, once its start item is known."""

    # whether the audio overlay of the queue is mixed into the stream
    mix_overlay: bool
    pcm_format: AudioFormat
    output_format: AudioFormat


def _icy_track_info(
    audio_analysis: AudioAnalysisController, current_item: QueueItem | None
) -> tuple[str, str | None]:
    """
    Return the title and the image url (if any) a stream shows for the item it plays.

    :param audio_analysis: The controller that tells the metadata shown for a stream.
    :param current_item: The item the stream plays, if any.
    """
    if shown_as := get_shown_as(current_item):
        return shown_as, MASS_LOGO_ONLINE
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
    return title, current_item.image.path if current_item and current_item.image else None


def _icy_block(title: str, image_url: str | None = None) -> bytes:
    """
    Return the length-prefixed ICY metadata block that shows a title.

    :param title: The title to show.
    :param image_url: The url of an image to send along, if any.
    """
    metadata = f"StreamTitle='{_icy_field(title)}';".encode()
    if image_url:
        metadata += f"StreamURL='{_icy_field(image_url)}'".encode()
    while len(metadata) % 16 != 0:
        metadata += b"\x00"
    return bytes([len(metadata) // 16]) + metadata


def _icy_field(value: str) -> str:
    """
    Return a value that fits in a field of an ICY metadata block.

    Drops control characters and every "';", which would end the field early, and cuts the
    value to _ICY_FIELD_MAX_BYTES, so a block with two fields stays within the 255 * 16
    bytes its length byte can tell.

    :param value: The value to put in the field.
    """
    value = "".join(char for char in value if char.isprintable())
    while "';" in value:
        value = value.replace("';", "'")
    return value.encode()[:_ICY_FIELD_MAX_BYTES].decode(errors="ignore")


def _volume_normalization_preference_options() -> list[ConfigValueOption]:
    """Return the normalization modes that can be picked as a preference."""
    return [
        ConfigValueOption(mode)
        for mode in VolumeNormalizationMode
        if mode not in OUTCOME_ONLY_NORMALIZATION_MODES
    ]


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


def _item_mix_mode(crossfade_mode: CrossfadeMode, fade_in_pending: bool) -> CrossfadeMode | None:
    """
    Return the mode the stream of a single queue item is mixed with its neighbours in.

    None for a stream that is only the track; DISABLED only plays the fade the item before
    mixed into this one.

    :param crossfade_mode: How the stream mixes its end into the next item.
    :param fade_in_pending: Whether the item before mixed a fade into this one.
    """
    if crossfade_mode != CrossfadeMode.DISABLED or fade_in_pending:
        return crossfade_mode
    return None


def plays_as_flow(protocol_player: PlayerProtocol | None, media_type: MediaType) -> bool:
    """
    Return whether a queue plays as one continuous (flow) stream rather than one per item.

    The playback method setting of the protocol decides; a radio station or a live source
    never plays in flow mode.

    :param protocol_player: The protocol that plays the queue, None when none is known.
    :param media_type: The media type of what starts to play.
    """
    return (
        protocol_player is not None
        and protocol_player.flow_mode
        # flow_mode for live/infinite streams is pointless
        and media_type not in (MediaType.RADIO, MediaType.AUDIO_SOURCE)
    )


def _resolve_queue_request(
    mass: MusicAssistant, queue_id: str, session_id: str, player_id: str
) -> tuple[PlayerQueue, PlayerQueueData, PlayerProtocol]:
    """
    Resolve what a queue stream url names to the queue, its record and the consuming player.

    :param mass: The Music Assistant instance.
    :param queue_id: The queue the url names.
    :param session_id: The playback session the url names.
    :param player_id: The player the url names.
    :raises web.HTTPNotFound: When the queue or the player is gone, or the url names a
        session that is no longer the one playing.
    """
    if not (queue := mass.player_queues.get(queue_id)):
        raise web.HTTPNotFound(reason=f"Unknown Queue: {queue_id}")
    queue_data = mass.player_queues.queue_data(queue_id)
    if queue_data.session_id is None or session_id != queue_data.session_id:
        raise web.HTTPNotFound(reason=f"Unknown (or invalid) session: {session_id}")
    if not (player := mass.players.get_output_protocol(player_id)):
        raise web.HTTPNotFound(reason=f"Unknown Player: {player_id}")
    return queue, queue_data, player


def _resolve_queue_item(
    mass: MusicAssistant, request: web.Request, queue_id: str, player: PlayerProtocol
) -> QueueItem:
    """
    Resolve the queue item a stream url names, by its id or by its position in the queue.

    A request for the audio of a position tells the player which item it is served there.

    :param mass: The Music Assistant instance.
    :param request: The stream request.
    :param queue_id: The queue the url names.
    :param player: The player the url names.
    :raises web.HTTPNotFound: When the queue holds no such item.
    """
    if (queue_index := request.match_info.get("queue_index")) is not None:
        # the player plays out of a cached copy of the queue and addresses its items by
        # position, so it gets whatever the queue holds there now, not what it cached there
        queue_item = mass.player_queues.get_item(queue_id, int(queue_index))
        if not queue_item:
            raise web.HTTPNotFound(reason=f"No queue item at position {queue_index}")
        if request.method == "GET":
            player.on_queue_position_served(int(queue_index), queue_item.queue_item_id)
    else:
        queue_item_id = request.match_info["queue_item_id"]
        queue_item = mass.player_queues.get_item(queue_id, queue_item_id)
        if not queue_item:
            raise web.HTTPNotFound(reason=f"Unknown Queue item: {queue_item_id}")
    return queue_item


def _refuse_ended_stream(request: web.Request, reason: str) -> NoReturn:
    """
    Refuse a request for a stream that already went out to its end.

    :param request: The request of the player.
    :param reason: The reason the refusal gives.
    :raises web.HTTPRequestRangeNotSatisfiable: When the player resumes at an offset.
    :raises web.HTTPNotFound: For any other request.
    """
    if request.headers.get("Range") and (range_start := request.http_range.start):
        # a Cast receiver resumes a stream that closed short of its declared length;
        # a 404 makes it drop its buffer, a 416 lets it play out and finish
        raise web.HTTPRequestRangeNotSatisfiable(
            headers={"Content-Range": f"bytes */{range_start}"}
        )
    raise web.HTTPNotFound(reason=reason)


def _queue_item_key(request: web.Request, queue_item: QueueItem) -> KeptStreamKey:
    """
    Return what makes the file or HLS stream a request for a queue item asks for.

    :param request: The request for the item.
    :param queue_item: The queue item, with its stream details resolved.
    """
    assert queue_item.streamdetails is not None
    return KeptStreamKey(
        request.match_info["session_id"],
        queue_item.queue_id,
        queue_item.queue_item_id,
        int(queue_item.streamdetails.seek_position),
    )


def _asks_from_first_byte(request: web.Request) -> bool:
    """
    Return whether a request for the file of a queue item asks for it from its first byte.

    Such a request can start a play of the item, from where its stream details start. A player
    asks for every other part within a play it started before.

    :param request: The request for the file.
    """
    part = parse_range(request.headers.get("Range"), sys.maxsize)
    return part is None or part.start == 0


def _named_hls_start(request: web.Request) -> int | None:
    """
    Return the start of the HLS stream a request for a part of it names, None for its playlist.

    Every other part, the media playlist of a passed through item among them, names the start of
    the stream its playlist listed it in, none for the start of the item. A start that can not be
    read names no stream.

    :param request: The request for a part of the stream.
    """
    if request.match_info["hls_part"] == PLAYLIST_NAME:
        return None
    try:
        return int(request.query.get(START_QUERY, 0))
    except ValueError:
        return None


def _live_item_key(request: web.Request, queue_item: QueueItem) -> KeptStreamKey:
    """
    Return what makes the live HLS stream a request for a queue item asks for.

    That is the item in its playback session, whatever position its stream details start at.

    :param request: The request for a part of the stream.
    :param queue_item: The queue item.
    """
    # the plays of an item in one session follow one another, and the start position moves
    # while one plays: a fade into the item, or the next play of an item that repeats itself
    return KeptStreamKey(
        request.match_info["session_id"], queue_item.queue_id, queue_item.queue_item_id, 0
    )


def _flow_key(request: web.Request) -> KeptStreamKey:
    """
    Return what makes the live HLS stream a request for the flow stream of a queue asks for.

    :param request: The request for a part of the flow stream.
    """
    return KeptStreamKey(
        request.match_info["session_id"],
        request.match_info["queue_id"],
        request.match_info["queue_item_id"],
        0,
    )


def _source_read_out(queue_item: QueueItem, mix: MixedTrack | None) -> bool:
    """
    Return whether the source of a queue item was read to its end without an error.

    :param queue_item: The queue item, with its stream details resolved.
    :param mix: The stream of the track with its mixes, for a track mixed with its neighbours.
    """
    if mix is not None:
        return mix.size is not None
    assert queue_item.streamdetails is not None
    buffer = queue_item.streamdetails.buffer
    return buffer is not None and buffer.eof and not buffer.has_error
