"""
Audio streaming helpers that interact with core controllers and providers.

This module contains all audio stream acquisition and processing functions
that need access to the MusicAssistant instance. Generic audio utilities
that do not need controller interaction live in helpers/audio.py.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import time
from collections import OrderedDict, deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Sequence
from contextlib import aclosing, asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol, cast
from urllib.parse import urljoin, urlparse
from weakref import WeakValueDictionary

import aiofiles
import aiofiles.os
import aiohttp
import shortuuid
from aiohttp import ClientConnectorSSLError, ClientResponseError, ClientTimeout
from music_assistant_models.audio_processing import (
    AudioDSPDetails,
    AudioOutputDetails,
    AudioQueueProcessing,
)
from music_assistant_models.dsp import (
    AudioChannel,
    ConvolutionFilter,
    DSPConfig,
    DSPFilter,
    DSPState,
    HighLowPassFilter,
    HighLowPassMode,
    HighLowPassSlope,
    LoudnessFilter,
    SafetyLimiterFilter,
)
from music_assistant_models.enums import (
    ContentType,
    CrossfadeMode,
    MediaType,
    PlayerFeature,
    PlayerType,
    ProviderFeature,
    ProviderType,
    SpeakerChannel,
    StreamType,
    VolumeNormalizationMode,
)
from music_assistant_models.errors import (
    AudioError,
    InvalidDataError,
    MediaNotFoundError,
    MusicAssistantError,
    ProviderPermissionDenied,
    ProviderUnavailableError,
    QueueEmpty,
    RateLimited,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)
from music_assistant_models.media_items import Album, AudioFormat, Playlist, Track
from music_assistant_models.player_queue import PlayLogEntry
from music_assistant_models.streamdetails import MultiPartPath, StreamMetadata

from music_assistant.constants import (
    CONF_CROSSFADE_DURATION,
    CONF_CROSSOVER_FREQUENCY,
    CONF_ENTRY_CROSSFADE_DIFFERENT_SAMPLE_RATES,
    CONF_ENTRY_VOLUME_NORMALIZATION_TARGET,
    CONF_FLOW_MODE_SAMPLE_RATE,
    CONF_HIGH_PASS_MAIN_SPEAKERS,
    CONF_OUTPUT_CHANNELS,
    CONF_PLAYER_QUEUES,
    CONF_SUBWOOFER_LEVEL,
    CONF_SUBWOOFER_OWN_CROSSOVER,
    CONF_VALUE_DISABLED,
    CONF_VALUE_ENABLED,
    CONF_VOLUME_NORMALIZATION,
    CONF_VOLUME_NORMALIZATION_FIXED_GAIN_RADIO,
    CONF_VOLUME_NORMALIZATION_FIXED_GAIN_TRACKS,
    CONF_VOLUME_NORMALIZATION_RADIO,
    CONF_VOLUME_NORMALIZATION_TARGET,
    CONF_VOLUME_NORMALIZATION_TRACKS,
    DEFAULT_CROSSOVER_FREQUENCY,
    DEFAULT_HIGH_PASS_MAIN_SPEAKERS,
    DEFAULT_SUBWOOFER_LEVEL,
    DEFAULT_SUBWOOFER_OWN_CROSSOVER,
    DSP_IRS_DIRNAME,
    EXTERNAL_ID_PROVIDER,
    FLOW_MODE_SAMPLE_RATE_48000,
    FLOW_MODE_SAMPLE_RATE_96000,
    FLOW_MODE_SAMPLE_RATE_BIT_PERFECT,
    FLOW_MODE_SAMPLE_RATE_HIGHEST,
    FLOW_MODE_SAMPLE_RATE_SMART,
    INTERNAL_PCM_FORMAT,
    MASS_LOGGER_NAME,
    RADIO_STREAM_READ_TIMEOUT,
    STREAM_STALL_TIMEOUT,
    STREAM_START_TIMEOUT,
    VERBOSE_LOG_LEVEL,
)
from music_assistant.controllers.streams.audio_analysis import (
    LOUDNESS_PROVIDER_PRIORITY,
)
from music_assistant.controllers.streams.audio_buffer import (
    AudioBuffer,
    AudioNotWanted,
    BufferUser,
    read_position_ms,
)
from music_assistant.controllers.streams.audio_processing import (
    AudioOutputPlan,
    get_normalization_details,
)
from music_assistant.controllers.streams.constants import (
    CACHE_CATEGORY_NO_TRACK_MATCH,
    CACHE_CATEGORY_RESOLVED_RADIO_URL,
    CACHE_PROVIDER,
    CONF_ALLOW_CROSSFADE_SAME_ALBUM,
    DEFAULT_VOLUME_NORMALIZATION_MODE,
    DSP_LIVE_AFTER_SAVE_SECONDS,
    HLS_RADIO_INPUT_BURST,
    HLS_RADIO_LIVE_START_SECONDS,
    HLS_RADIO_MIN_START_SEGMENTS,
    HLS_RADIO_SEGMENT_RETRIES,
    ICY_PLACEHOLDER_IMAGE_URLS,
    MIN_VOICE_OVER_DURATION,
    NO_TRACK_MATCH_EXPIRATION,
    NORMALIZATION_LIMITER_CEILING_DB,
    OUTCOME_ONLY_NORMALIZATION_MODES,
    STREAM_SLOT_MATCH_TIMEOUT,
    STREAM_SLOT_PLAYBACK_WAIT_TIMEOUT,
    STREAM_SLOT_WAIT_TIMEOUT,
    STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY,
    STREAMDETAILS_INBAND_TITLE_KEY,
    VOICE_OVER_RAMP,
)
from music_assistant.controllers.streams.dsp_loudness import PlayerDspLoudness
from music_assistant.controllers.streams.ogg_handler import get_chained_ogg_stream
from music_assistant.controllers.streams.smart_fades import SmartFadesMixer
from music_assistant.controllers.streams.smart_fades.fades import SmartFade, StandardCrossFade
from music_assistant.controllers.streams.smart_fades.helpers import SMART_CROSSFADE_DURATION
from music_assistant.controllers.streams.stream_sources import (
    QualityTier,
    SourceCandidate,
    StreamSourceMode,
    StreamSourcePolicy,
    below_upgrade_quality,
    quality_tier,
    rank_provider_mappings,
    rank_stream_sources,
    read_stream_source_policy,
)
from music_assistant.helpers import ssl as ssl_util
from music_assistant.helpers.aiohttp_client import encoded_request_url
from music_assistant.helpers.audio import (
    HTTP_HEADERS,
    HTTP_HEADERS_ICY,
    arriving_audio_format,
    audio_source_silence_keepalive,
    build_concat_filelist,
    calculate_content_length,
    decoded_pcm_format,
    get_bit_rate,
    get_normalization_mode,
    get_parts_from_position,
    is_grouping_preventing_dsp,
    iter_pcm_slices,
    parse_extinf_metadata,
    realtime_pcm_pacer,
    resample_pcm_audio,
    resolve_output_player_ids,
)
from music_assistant.helpers.compare import compare_item_ids
from music_assistant.helpers.dsp import (
    ComplexFilter,
    RoomCorrectionPreview,
    filter_to_ffmpeg_params,
    room_correction_params,
)
from music_assistant.helpers.dsp_loudness import loudness_params, plays_loudness
from music_assistant.helpers.ffmpeg import (
    FFMpeg,
    add_input_fflag,
    get_ffmpeg_overlay_stream,
    get_ffmpeg_stream,
    seeks_by_byte_offset,
)
from music_assistant.helpers.filter_handover import FilterHandover
from music_assistant.helpers.mp3 import (
    NO_SEEK_HINTS,
    Mp3SeekHints,
    ffmpeg_http_headers,
    probe_mp3_seek_hints,
)
from music_assistant.helpers.named_pipe import read_named_pipe
from music_assistant.helpers.playlists import (
    HLS_CONTENT_TYPES,
    PLAYLIST_CONTENT_TYPES,
    PLAYLIST_READ_TIMEOUT,
    IsHLSPlaylist,
    PlaylistItem,
    parse_m3u,
    parse_playlist_data,
    read_playlist_body,
)
from music_assistant.helpers.process import descriptor_path
from music_assistant.helpers.provider_access import exact_provider, playback_sources
from music_assistant.helpers.throttle_retry import RequestPriority, request_priority
from music_assistant.helpers.util import (
    clean_stream_title,
    detect_charset,
    parse_station_stream_title,
    parse_title_and_version,
    remove_file,
)
from music_assistant.models.media_capabilities import AudioStreamMixin
from music_assistant.models.music_provider import (
    MusicProvider,
    ProviderPlayingElsewhereError,
    ProviderStreamLimitError,
)

if TYPE_CHECKING:
    from music_assistant_models.media_items import MediaItemType, ProviderMapping
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.controllers.players.audio_sources import AudioSourceSession
    from music_assistant.controllers.room_correction.models import StoredProfile
    from music_assistant.controllers.streams.audio_analysis import AudioAnalysisController
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player_protocol import PlayerProtocol
    from music_assistant.models.provider import Provider

# ruff: noqa: PLR0915

# Seconds of PCM at the start of a track that are yielded straight to the player,
# never held back for a crossfade.
# Minimum overlap worth blending; below this the tail plays out and the boundary
# is a hard cut. The configured mode picks the fade, this only decides whether a
# boundary can carry one at all.
MIN_CROSSFADE_DURATION = 3

# Bounded wait for the fade-in prefetcher to release a stream at the handover. In
# normal operation it returns on its next chunk; only a stalled source takes longer,
# and then the flow stream is better off opening the track itself.
PREFETCH_HANDOVER_TIMEOUT = 5.0

# Bounded wait for a fade the outgoing stream is still mixing when the incoming
# item's request arrives first (a speaker prefetches the next url well before the
# current track ends, while the outgoing stream only reaches the handover at its own
# paced tail). The speaker holds its early request open for this long; it still has
# the current track buffered meanwhile.
CROSSFADE_HANDOFF_WAIT = 30.0

# The same wait for an incoming item with a realtime source. A speaker gives up on a
# request that sends no audio for about 10 s (seen on Sonos) and drops the item, which
# aborts that source: its single stream slot then has to start over for the next item.
REALTIME_CROSSFADE_HANDOFF_WAIT = 5.0

# Size of the tail slices played out while a fade waits for the incoming track's
# audio. The fade is sized on what is left of the tail once that audio shows up,
# so a small slice keeps it from losing more of the tail than the wait took.
FADE_WAIT_SLICE_MS = 250

# Chunk size for the realtime AudioSource path; small enough to keep ffmpeg→consumer
# latency below ~50 ms while still amortising per-chunk overhead.
AUDIO_SOURCE_CHUNK_SECONDS = 0.02

MP3_SEEK_HINTS_CACHE_SIZE = 64
MP3_SEEK_PROBE_RETRY_SECONDS = 60

# Terminal errors get_icy_radio_stream raises once a single mirror is exhausted; the
# multi-mirror reader treats these as the signal to fail over to the next URL.
RADIO_MIRROR_FAILOVER_ERRORS = (
    MediaNotFoundError,
    ProviderPermissionDenied,
    ProviderUnavailableError,
    RetriesExhausted,
    InvalidDataError,
)

HLS_RADIO_PLAYLIST_TIMEOUT = 10
STREAMDETAILS_HLS_START_SECONDS_KEY = "hls_start_seconds"
_EXTINF_DURATION = re.compile(r"^#EXTINF:\s*(\d+(?:\.\d+)?)", re.MULTILINE)

# Signed radio urls expire, so a failing station restarts on fresh stream details. Runs
# shorter than the minimum playtime count toward the limit so its provider is not hammered.
RADIO_MAX_FAILED_RESTARTS = 3
RADIO_RESTART_MIN_PLAYTIME = 60
RADIO_RESTART_DELAY = 1.0

# The output channels that play the channel of a speaker of a multi-channel player.
SPEAKER_CHANNEL_OUTPUT = {
    SpeakerChannel.FRONT_LEFT: "left",
    SpeakerChannel.FRONT_RIGHT: "right",
    SpeakerChannel.FRONT_CENTER: "mono",
    SpeakerChannel.LFE: "mono",
}

# A full playthrough ends slightly short of the metadata length, so only a larger
# shortfall counts as a source that stopped early.
DURATION_SHORTFALL_SECONDS = 2.0
DURATION_SHORTFALL_RATIO = 0.01
DURATION_SHORTFALL_MAX_SECONDS = 10.0
# A length ffmpeg estimated from the stream (a bitrate guess for a feed without a header)
# is only that accurate.
DURATION_ESTIMATE_RATIO = 0.2


class LiveDspAnswer(NamedTuple):
    """What a stream that plays a DSP config answers to a change of it."""

    # whether the stream plays the changed config from now on, without a restart
    taken: bool
    # the event loop time the change is heard, None when the stream cannot tell
    heard_at: float | None = None


@dataclass
class CrossfadeHandover:
    """The live continuation of a boundary mix, handed from the outgoing stream to the next."""

    # the not-yet-consumed remainder of the mix; exhausted (and owned) by the next
    # item's request
    stream: AsyncGenerator[bytes] | None
    # how much of the next item the mix consumed; final once `stream` is exhausted
    fade_in_media_duration: float
    pcm_format: AudioFormat  # format the mix renders in (the outgoing track's format)
    queue_item_id: str
    # Mode of the fade the 'data' bytes were blended with
    crossfade_mode: CrossfadeMode = CrossfadeMode.DISABLED
    # Offset for the fade_in track's elapsed time calculation, to account for crossfade duration and trim
    elapsed_time_offset: float = 0.0
    # Normalization mode the intro PCM was baked with, used to pin the next track's body to the same mode
    normalization_mode: VolumeNormalizationMode | None = None
    # the running mix underneath the continuation: closing an unstarted generator
    # wrapper never runs its finally, so the source needs closing of its own
    source: AsyncGenerator[bytes] | None = None
    # Queue session the mix was made in; only a request of that session plays it
    session_id: str | None = None

    async def close(self) -> None:
        """Release a mix continuation nothing is going to consume."""
        if self.stream is not None:
            with suppress(Exception):
                await self.stream.aclose()
            self.stream = None
        if self.source is not None:
            with suppress(Exception):
                await self.source.aclose()
            self.source = None


class ItemStreamMarks(Protocol):
    """Takes the two points that divide the stream of a queue item with a fade at either end."""

    def lead_in_ended(
        self, size: int, position_ms: int, normalization: VolumeNormalizationMode | None
    ) -> None:
        """
        Take the point where the fade into the item ends and its own audio goes on.

        :param size: The bytes the stream has yielded up to this point.
        :param position_ms: The position in the item its own audio goes on from.
        :param normalization: The volume normalization the fade pins the item's own audio
            to, if it pins one.
        """

    def source_read_out(self, size: int) -> None:
        """
        Take the point from where the stream yields the held tail of the item and its fade out.

        :param size: The bytes the stream has yielded up to this point.
        """


def _snap_supported_rate_up(target: int, supported_sample_rates: list[int]) -> int:
    """Snap target up, falling back to its highest supported divisor or the maximum."""
    if target in supported_sample_rates:
        return target
    higher = [r for r in supported_sample_rates if r > target]
    if higher:
        return min(higher)
    same_family = [r for r in supported_sample_rates if target % r == 0]
    return max(same_family) if same_family else max(supported_sample_rates)


def _snap_supported_rate_down(target: int, supported_sample_rates: list[int]) -> int:
    """Snap target down to the highest supported rate <= target, falling back to min."""
    if target in supported_sample_rates:
        return target
    lower = [r for r in supported_sample_rates if r < target]
    return max(lower) if lower else min(supported_sample_rates)


async def _continue_mix(head: bytes, mix: AsyncGenerator[bytes]) -> AsyncGenerator[bytes]:
    """
    Yield a boundary mix from where the outgoing stream stopped consuming it.

    :param head: The remainder of the chunk the split landed inside.
    :param mix: The still-open mix output.
    """
    try:
        if head:
            yield head
        async for chunk in mix:
            yield chunk
    finally:
        await mix.aclose()


def overlay_active(queue: PlayerQueue) -> bool:
    """Return True if the given queue has an audio overlay enabled and a source selected."""
    return queue.overlay_enabled and queue.overlay_source is not None


def overlay_mixed_in(queue: PlayerQueue, queue_item: QueueItem, *, flow_mode: bool) -> bool:
    """
    Return True if the queue's audio overlay is mixed into the stream serving this item.

    The overlay rides on the queue's continuous flow stream. Among per-item streams only
    radio carries it, because a station never plays in flow mode and is one long-lived
    stream of its own.

    :param queue: The queue the item plays on.
    :param queue_item: The item the stream serves.
    :param flow_mode: Whether the stream is the queue's flow stream instead of a per-item one.
    """
    if not overlay_active(queue):
        return False
    return flow_mode or queue_item.media_type == MediaType.RADIO


def tail_hold_target(queue_item: QueueItem, max_bytes: int, frame_size: int) -> int:
    """
    Return how many bytes of tail may be held back for a fade right now.

    Nothing until the source has delivered the whole item, the full window after:
    an earlier hold would come out of audio the player is still waiting for.

    :param queue_item: The item being streamed.
    :param max_bytes: The full fade-out window (the cap).
    :param frame_size: PCM frame size the target is aligned down to.
    """
    streamdetails = queue_item.streamdetails
    audio_buffer = cast("AudioBuffer | None", streamdetails.buffer) if streamdetails else None
    if audio_buffer is None or not audio_buffer.eof:
        return 0
    if audio_buffer.has_error:
        # a failed source is skipped without a fade, so its remaining audio is
        # better off played out than held back for one
        return 0
    return max_bytes // frame_size * frame_size


def bit_depth_of_source(streamdetails: StreamDetails) -> int:
    """
    Return the bit depth that carries all of the audio of a source.

    That is the depth its audio is decoded to, or 16 bit for a lossy source, whatever
    depth its decoder gives.

    :param streamdetails: Stream details of the source.
    """
    if quality_tier(streamdetails.audio_format) in (QualityTier.LOSSY_HIGH, QualityTier.LOSSY_LOW):
        return 16
    return decoded_pcm_format(streamdetails).bit_depth


def _delivered_media_covers_item(
    streamdetails: StreamDetails,
    delivered_seconds: float,
    source_duration: float | None = None,
    *,
    duration_estimated: bool = False,
    resumed: bool = False,
) -> bool:
    """
    Return whether the delivered audio matches the item's length.

    :param streamdetails: The item's stream details.
    :param delivered_seconds: Media-time delivered, counted from the start of the item.
    :param source_duration: The length the source itself reports, when it does.
    :param duration_estimated: Whether the item's length is the source's estimate.
    :param resumed: Whether the item was resumed by a seek, so where the delivered audio
        started is only as exact as that seek.
    """
    lengths = [length for length in (streamdetails.duration, source_duration) if length]
    if not lengths:
        return True
    if resumed and streamdetails.duration:
        # a seek that landed early or was ignored delivers more than the item holds
        if delivered_seconds > streamdetails.duration + _duration_tolerance(
            streamdetails.duration, estimated=duration_estimated
        ):
            return False
    return any(
        delivered_seconds >= length - _duration_tolerance(length, estimated=duration_estimated)
        for length in lengths
    )


def _duration_tolerance(length: float, *, estimated: bool = False) -> float:
    """
    Return how far a full playthrough may end from the given length.

    :param length: The length in seconds.
    :param estimated: Whether the length is an estimate of the source.
    """
    tolerance = min(
        DURATION_SHORTFALL_MAX_SECONDS,
        max(DURATION_SHORTFALL_SECONDS, length * DURATION_SHORTFALL_RATIO),
    )
    if estimated:
        return max(tolerance, length * DURATION_ESTIMATE_RATIO)
    return tolerance


def _take_source_length(
    streamdetails: StreamDetails,
    ffmpeg_proc: FFMpeg,
    *,
    approximate_seek: bool,
) -> bool:
    """
    Take the length ffmpeg read from the source where the item's own is missing or off.

    :param streamdetails: The item's stream details.
    :param ffmpeg_proc: The process that has read the source's header.
    :param approximate_seek: Whether ffmpeg resumed the item by a seek by byte offset.
    :return: Whether the length that was taken is only ffmpeg's estimate.
    """
    probed = ffmpeg_proc.parsed_duration
    if probed is None:
        return False
    if not streamdetails.duration:
        # an estimate is no precise length, so it is kept in whole seconds
        streamdetails.duration = int(probed) if ffmpeg_proc.duration_estimated else probed
        return ffmpeg_proc.duration_estimated
    if (
        approximate_seek
        and probed
        and not ffmpeg_proc.duration_estimated
        and abs(probed - streamdetails.duration) > _duration_tolerance(streamdetails.duration)
    ):
        # nothing measured after a seek by byte offset can be trusted, so the length of
        # the file as ffmpeg read it from its header stands in
        streamdetails.duration = probed
    return False


def _reported_source_length(ffmpeg_proc: FFMpeg) -> float | None:
    """
    Return the length ffmpeg read from the source, unless it is only ffmpeg's estimate.

    :param ffmpeg_proc: The process that has read the source's header.
    """
    if ffmpeg_proc.duration_estimated:
        return None
    return ffmpeg_proc.parsed_duration or None


def _confirmed_source_length(ffmpeg_proc: FFMpeg, delivered_seconds: float) -> float | None:
    """
    Return the length ffmpeg read from the source, where a finished stream can be judged by it.

    :param ffmpeg_proc: The process that has read the source.
    :param delivered_seconds: Media-time delivered, counted from the start of the item.
    """
    length = ffmpeg_proc.parsed_duration
    if (
        length
        and ffmpeg_proc.duration_estimated
        and abs(delivered_seconds - length) > _duration_tolerance(length)
    ):
        # an estimate is exact at a constant bitrate and far off otherwise, so it only
        # counts when the delivered audio ends on it
        return None
    return length


def _store_measured_duration(
    streamdetails: StreamDetails,
    delivered_seconds: float,
    *,
    queue_item: QueueItem | None = None,
    play_log_entry: PlayLogEntry | None = None,
    source_duration: float | None = None,
    duration_estimated: bool = False,
    resumed: bool = False,
) -> None:
    """
    Store the measured length on the item, unless it does not match what the item holds.

    :param streamdetails: The item's stream details.
    :param delivered_seconds: Media-time delivered, counted from the start of the item.
    :param queue_item: The queue item to update as well.
    :param play_log_entry: The play log entry to update as well.
    :param source_duration: The length the source itself reports, when it does.
    :param duration_estimated: Whether the item's length is the source's estimate.
    :param resumed: Whether the item was resumed by a seek.
    """
    if not _delivered_media_covers_item(
        streamdetails,
        delivered_seconds,
        source_duration,
        duration_estimated=duration_estimated,
        resumed=resumed,
    ):
        return
    streamdetails.duration = round(delivered_seconds, 3)
    # propagate accurate duration to queue_item so UI displays it
    if queue_item is not None:
        queue_item.duration = streamdetails.duration
    if play_log_entry is not None:
        play_log_entry.duration = streamdetails.duration


async def _incoming_overlap_stream(
    collected: bytes,
    stream: AsyncGenerator[bytes],
    target_size: int,
    overshoot: bytearray,
    on_pulled: Callable[[int], None],
) -> AsyncGenerator[bytes]:
    """
    Yield exactly the incoming track's overlap: what is in hand, then the live stream.

    :param collected: Overlap bytes already collected when the mix starts.
    :param stream: The incoming track's stream, read further as needed; bytes read
        beyond the overlap are not lost (see ``overshoot``) and the stream itself
        stays open for the track's body.
    :param target_size: Exact number of overlap bytes to yield.
    :param overshoot: Receives bytes read beyond the overlap (they open the body).
    :param on_pulled: Called with the size of every chunk taken off the stream here,
        as it is taken - these bypass the caller's own read loop.
    """
    taken = 0
    if collected:
        part = collected[:target_size]
        overshoot.extend(collected[target_size:])
        taken = len(part)
        yield part
    while taken < target_size:
        try:
            next_chunk = await anext(stream)
        except StopAsyncIteration:
            return
        on_pulled(len(next_chunk))
        remaining = target_size - taken
        part = next_chunk[:remaining]
        overshoot.extend(next_chunk[remaining:])
        taken += len(part)
        yield part


@dataclass(eq=False)
class _ItemClaim:
    """A stream's decision to play a queue item, from before it has read any of the item."""

    # who claims, for log lines
    name: str
    # the playback session the stream is part of, the only one the claim holds the item for
    session_id: str | None
    queue_item: QueueItem | None = None


class _IncomingFadePrefetcher:
    """
    Collect the incoming track's fade-in while the outgoing track's tail is held back.

    A flow stream emits nothing while it gathers the audio a transition blends in, so the
    player hears that wait as lost lead. Gathering it alongside the held-back tail instead
    of after it keeps audio flowing right up to the transition. The collected audio and the
    still-open stream are handed over together, so the track is decoded exactly once and the
    seam is a plain continuation.
    """

    def __init__(
        self, audio: StreamsAudio, pcm_format: AudioFormat, session_id: str | None
    ) -> None:
        """
        Initialize the prefetcher for one flow stream.

        :param audio: Audio sub-controller used to open the incoming track's stream.
        :param pcm_format: Shared PCM format of the flow stream.
        :param session_id: Queue session that owns the flow stream.
        """
        self._audio = audio
        self._pcm_format = pcm_format
        self._session_id = session_id
        self._queue_item_id: str | None = None
        self._streamdetails: StreamDetails | None = None
        self._seek_position = 0
        self._stream: AsyncGenerator[bytes] | None = None
        self._chunks: deque[bytes] = deque()
        self._target = 0
        self._failed = False
        self._collected_at_handover = 0
        self._task: asyncio.Task[None] | None = None

    def ensure_started(
        self,
        queue: PlayerQueue,
        queue_item: QueueItem,
        crossfade_mode: CrossfadeMode,
        standard_crossfade_duration: int,
    ) -> None:
        """
        Start collecting the next track's fade-in when it can be served from its buffer.

        Does nothing when a prefetch is already running or the next track is not prepared
        yet, so this is safe (and cheap) to call for every chunk of the outgoing track.

        :param queue: Queue being streamed.
        :param queue_item: Queue item whose tail is currently held back.
        :param crossfade_mode: Crossfade mode selected for this queue item.
        :param standard_crossfade_duration: Configured standard overlap in seconds.
        """
        if self._task is not None or crossfade_mode == CrossfadeMode.DISABLED:
            return
        next_item = self._audio.mass.player_queues.get_next_item(
            queue.queue_id, queue_item.queue_item_id
        )
        tail_overlap = queue_item.streamdetails.tail_overlap if queue_item.streamdetails else None
        if (
            next_item is None
            or next_item.queue_item_id == queue_item.queue_item_id
            # a declared overlap only ever plays into the item it was planned against
            or (
                tail_overlap is not None
                and next_item.queue_item_id != tail_overlap.next_queue_item_id
            )
            or next_item.media_type != MediaType.TRACK
            or (streamdetails := next_item.streamdetails) is None
            # without a duration the read below cannot be kept clear of the track's end
            or not streamdetails.duration
            or (audio_buffer := cast("AudioBuffer | None", streamdetails.buffer)) is None
            or audio_buffer.has_error
            or not audio_buffer.is_valid()
        ):
            return
        overlap: float
        if tail_overlap is not None:
            overlap = tail_overlap.duration + VOICE_OVER_RAMP
        elif crossfade_mode == CrossfadeMode.SMART_CROSSFADE:
            overlap = SMART_CROSSFADE_DURATION
        else:
            overlap = standard_crossfade_duration
        # never read a track to its end in the background: that would report it to its
        # provider as streamed before a single second of it has reached the player.
        # A track always plays at its own pace, so what is left of it after the seek is
        # also what is left of the stream.
        seek_position = int(streamdetails.seek_position)
        overlap = min(overlap, (streamdetails.duration - seek_position) / 2)
        if overlap <= 0:
            return
        self._target = int(self._pcm_format.pcm_sample_size * overlap)
        self._queue_item_id = next_item.queue_item_id
        self._streamdetails = streamdetails
        self._seek_position = seek_position
        self._chunks = deque()
        self._stream = self._audio.get_queue_item_stream(
            next_item,
            pcm_format=self._pcm_format,
            seek_position=seek_position,
            playback_speed=cast("float", next_item.extra_attributes.get("playback_speed", 1.0)),
            raise_on_error=False,
            session_id=self._session_id,
            prepared_buffer=audio_buffer,
        )
        self._task = asyncio.create_task(self._collect(self._stream, self._chunks))
        self._audio.logger.debug(
            "Prefetching %.0f seconds of %s while the tail of %s is held back",
            overlap,
            next_item.name,
            queue_item.name,
        )

    async def take(self, queue_item: QueueItem, seek_position: int) -> AsyncGenerator[bytes] | None:
        """
        Hand over the prefetched stream for the given queue item.

        Returns None unless the prefetch is for exactly the track and position the flow
        stream is about to play and is still usable; the caller then opens the stream
        itself, which also gives a broken source its chance to be re-resolved.

        :param queue_item: Queue item the flow stream is about to play.
        :param seek_position: Position in seconds the item is to be streamed from.
        """
        if self._task is None:
            return None
        if (
            self._queue_item_id != queue_item.queue_item_id
            or self._streamdetails is not queue_item.streamdetails
            or self._seek_position != seek_position
        ):
            await self.close()
            return None
        # stop collecting: from here the flow stream reads the same generator itself
        self._target = 0
        try:
            # the collector only sees the new target once its next chunk arrives, so a
            # source that stalled would hold the handover; give up on it instead
            await asyncio.wait_for(self._task, timeout=PREFETCH_HANDOVER_TIMEOUT)
        except TimeoutError:
            await self.close()
            return None
        if self._failed or (self._streamdetails is not None and self._streamdetails.stream_error):
            await self.close()
            return None
        chunks, stream = self._chunks, self._stream
        assert stream is not None
        self._collected_at_handover = sum(len(chunk) for chunk in chunks)
        self._reset()
        return self._replay(chunks, stream)

    @property
    def collected_at_handover(self) -> int:
        """Return how many bytes the last handover already had in hand."""
        return self._collected_at_handover

    async def close(self) -> None:
        """Abandon a pending prefetch and release the incoming track's stream."""
        task, stream = self._task, self._stream
        # stop the collector before dropping the handles, so a task still running
        # cannot write into the state a next prefetch starts from
        self._target = 0
        if task is not None:
            task.cancel()
            # gather consumes the collector's own cancellation but still lets a
            # cancellation of this task through, so a stopped flow really stops
            await asyncio.gather(task, return_exceptions=True)
        if stream is not None:
            await stream.aclose()
        self._reset()

    # --- Private methods ---

    def _reset(self) -> None:
        """Drop the handles of the current prefetch so a next one can start."""
        self._task = None
        self._stream = None
        self._queue_item_id = None
        self._streamdetails = None
        self._seek_position = 0
        self._chunks = deque()
        self._target = 0
        self._failed = False

    async def _collect(self, stream: AsyncGenerator[bytes], chunks: deque[bytes]) -> None:
        """Read the incoming track until the fade-in target is reached."""
        collected = 0
        try:
            async for chunk in stream:
                chunks.append(chunk)
                collected += len(chunk)
                # re-read the target every chunk: it drops to zero on handover
                if collected >= self._target:
                    return
            # the target is kept clear of the track's end, so running out here means the
            # source gave up early and the flow stream is better off opening it again
            self._failed = True
        except Exception as err:  # noqa: BLE001 - see the comment below
            # the flow stream opens the track itself rather than inheriting a dead stream
            self._failed = True
            self._audio.logger.warning("Failed to prefetch the incoming fade-in: %s", err)

    async def _replay(
        self, chunks: deque[bytes], stream: AsyncGenerator[bytes]
    ) -> AsyncGenerator[bytes]:
        """Yield the collected audio, then continue from the same stream."""
        async with aclosing(stream):
            while chunks:
                yield chunks.popleft()
            async for chunk in stream:
                yield chunk


def _segments_for_seconds(durations: list[float], seconds: float) -> int:
    """
    Return how many segments from the end of a playlist cover the given seconds.

    :param durations: The durations of the segments of the playlist, oldest first.
    :param seconds: The seconds to cover, all segments are returned when they cover less.
    """
    covered = 0.0
    for count, duration in enumerate(reversed(durations), start=1):
        covered += duration
        if covered >= seconds:
            return count
    return len(durations)


class _SourceAnalysisTap:
    """
    Hand the audio of a live source to the analysis providers that follow it.

    A failure of the analysis switches the tap off for the rest of the stream: it is logged
    once and never reaches the source's own audio.
    """

    def __init__(
        self,
        audio_analysis: AudioAnalysisController,
        logger: logging.Logger,
        source_session: AudioSourceSession,
        stream_session_id: str,
        streamdetails: StreamDetails,
        pcm_format: AudioFormat,
    ) -> None:
        """Start the analysis of the source, if any provider follows it."""
        self._audio_analysis = audio_analysis
        self._logger = logger
        self._session_key: str | None = None
        try:
            self._session_key = audio_analysis.start_source_analysis(
                source_session, stream_session_id, streamdetails, pcm_format
            )
        except Exception as err:  # noqa: BLE001 - analysis must never break playback
            self._log_failure(err)

    def feed(self, chunk: bytes) -> None:
        """Hand the next audio of the source to its analysis."""
        if self._session_key is None:
            return
        try:
            self._audio_analysis.feed_source_analysis(self._session_key, chunk)
        except Exception as err:  # noqa: BLE001 - analysis must never break playback
            self._log_failure(err)
            self.stop()

    def stop(self) -> None:
        """End the analysis of the source."""
        session_key, self._session_key = self._session_key, None
        if session_key is None:
            return
        try:
            self._audio_analysis.stop_source_analysis(session_key)
        except Exception as err:  # noqa: BLE001 - analysis must never break playback
            self._log_failure(err)

    def _log_failure(self, err: Exception) -> None:
        self._logger.warning(
            "Audio analysis of this source failed, it plays on without it: %s", err, exc_info=err
        )


class StreamsAudio:
    """Audio stream acquisition and processing for the streams controller."""

    def __init__(self, mass: MusicAssistant) -> None:
        """
        Initialize StreamsAudio.

        :param mass: The MusicAssistant instance.
        """
        self.mass = mass
        self.logger = logging.getLogger(f"{MASS_LOGGER_NAME}.streams.audio")
        self._crossfade_handover: dict[str, CrossfadeHandover] = {}
        # queue_id -> (item the fade is being built for, set once its data is stored).
        # The speaker asks for the next item's url before the outgoing stream is done,
        # so without this the handoff is a race the fade loses.
        self._crossfade_pending: dict[str, tuple[str, asyncio.Event]] = {}
        # the queue items that streams decided to play. An item keeps the source of whichever
        # buffer it has or gets for as long as it is claimed, also before any of it is read,
        # in the playback session of the stream that claims it
        self._item_claims: set[_ItemClaim] = set()
        self._smart_fades_mixer: SmartFadesMixer | None = None
        # serializes buffer preparation per queue item, so concurrent callers share
        # the single source (and the single capacity reselection) instead of racing
        self._audio_buffer_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = (
            WeakValueDictionary()
        )
        # launches of the same URL reuse the probe instead of fetching it again,
        # a failed probe only until its retry time
        self._mp3_seek_hints: OrderedDict[
            tuple[str, frozenset[tuple[str, str]]], tuple[Mp3SeekHints, float | None]
        ] = OrderedDict()
        # serializes streamdetails resolution per queue item, so concurrent callers share
        # one result instead of each fetching details the others then overwrite
        self._stream_details_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = (
            WeakValueDictionary()
        )
        # queue items whose track was searched for a better copy, so it is searched only once
        # per item; an entry goes with its queue item
        self._better_copy_searched: WeakValueDictionary[tuple[str, str], QueueItem] = (
            WeakValueDictionary()
        )
        # the streams that follow a changed DSP config while they play
        self._live_dsp_handlers: set[Callable[[str, bool], Awaitable[LiveDspAnswer | None]]] = set()
        # per handler, whether its stream plays a DSP config through a stage that takes changes
        self._live_dsp_stages: dict[Any, Callable[[str], bool]] = {}
        # the event loop time of a player's last DSP save, by DSP config id
        self._dsp_saved_at: dict[str, float] = {}
        # who keeps a player's DSP live until they let go, by DSP config id
        self._dsp_live_holds: dict[str, set[object]] = {}
        # the queue session and its items (None for a flow stream) that stream without a live
        # DSP stage, by DSP config id
        self._streams_without_stage: dict[str, tuple[str, str, set[str | None]]] = {}
        # the items whose volume normalization left its limiting to the DSP, by queue item id
        self._limiting_left_to_dsp: WeakValueDictionary[str, StreamDetails] = WeakValueDictionary()
        # the queue session that read a DSP config last and when its first output plan did,
        # by DSP config id
        self._dsp_read_at: dict[str, tuple[str, float]] = {}
        # the players that stream without their DSP and their room correction, by DSP config id
        self._dsp_bypassed: set[str] = set()
        # the room correction that plays in place of a player's stored one, by DSP config id
        self._room_correction_previews: dict[str, RoomCorrectionPreview] = {}
        self.dsp_loudness = PlayerDspLoudness(mass)

    def setup(self) -> None:
        """Set up the audio sub-controller (called after all core controllers are created)."""
        self._smart_fades_mixer = SmartFadesMixer(self.mass.streams)
        self.dsp_loudness.setup()

    def close(self) -> None:
        """Release what the audio sub-controller subscribed to."""
        self.dsp_loudness.close()

    @property
    def smart_fades_mixer(self) -> SmartFadesMixer:
        """Return the smart fades mixer."""
        assert self._smart_fades_mixer is not None, "StreamsAudio.setup() not called"
        return self._smart_fades_mixer

    # --- Public methods ---

    def mark_dsp_live(self, dsp_config_id: str) -> None:
        """
        Let the streams of a player that start from now on follow DSP changes for a while.

        :param dsp_config_id: The player whose DSP config a user saved.
        """
        self._dsp_saved_at[dsp_config_id] = self.mass.loop.time()

    def hold_dsp_live(self, dsp_config_id: str) -> Callable[[], None]:
        """
        Let the streams of a player that start from now on follow DSP changes, until released.

        :param dsp_config_id: The player whose DSP is about to change again and again.
        :return: Call it to release the hold.
        """
        hold = object()
        self._dsp_live_holds.setdefault(dsp_config_id, set()).add(hold)
        return partial(self._release_dsp_live, dsp_config_id, hold)

    def set_dsp_bypass(self, dsp_config_id: str, bypassed: bool) -> None:
        """
        Stream a player without its DSP and its room correction, until switched back.

        Nothing is stored, and only a stream that starts while it is set plays that way.

        :param dsp_config_id: The player whose DSP config it is.
        :param bypassed: Leave the DSP and the room correction out.
        """
        if bypassed:
            self._dsp_bypassed.add(dsp_config_id)
        else:
            self._dsp_bypassed.discard(dsp_config_id)

    def set_room_correction_preview(
        self, dsp_config_id: str, preview: RoomCorrectionPreview | None
    ) -> None:
        """
        Stream a player with a room correction in place of its stored one, until cleared.

        Nothing is stored. A stream that plays takes it with the next DSP change of the player,
        as `mass.config.follow_dsp_change` applies one.

        :param dsp_config_id: The player whose DSP config it is.
        :param preview: The room correction to play, None to play the stored one again.
        """
        if preview is None:
            self._room_correction_previews.pop(dsp_config_id, None)
        else:
            self._room_correction_previews[dsp_config_id] = preview

    def get_live_dsp_stream(
        self,
        audio_input: AsyncGenerator[bytes],
        output_plan: AudioOutputPlan,
        get_output_plan: Callable[..., AudioOutputPlan],
        playing: tuple[str, str, str | None] | None = None,
        allow_stage: bool = True,
        heard_at: Callable[[float], float | None] | None = None,
    ) -> tuple[AsyncGenerator[bytes], list[str | ComplexFilter]]:
        """
        Run the player's DSP of a stream in a stage that follows DSP changes while it plays.

        Only a float stereo stream that starts while the player's DSP is live, or that plays
        loudness, gets the stage, any other one is returned as it is. The stage keeps the PCM
        format, and plays a neutral chain while no DSP is active.

        :param audio_input: The PCM stream, in the input format of the plan.
        :param output_plan: The output plan the stream starts with.
        :param get_output_plan: Return the output plan of the stream as it is now, kept out of
            the playback details when called with `publish=False`.
        :param playing: The queue id, session id and queue item id (None for a flow stream) the
            stream plays, so a DSP change restarts the session while one of its streams lacks the
            stage.
        :param allow_stage: False for a stream that must keep a pace the stage cannot have.
        :param heard_at: Return the event loop time the player plays a position of the stream,
            given in seconds of audio from its start, None when that cannot be told.
        :return: The stream and the filter params left for the final process.
        """
        dsp_config_id = output_plan.dsp_config_id
        # the stage puts out float stereo, a DSP chain may widen a mono stream
        has_stage = (
            allow_stage
            and output_plan.input_format.content_type == ContentType.PCM_F32LE
            and output_plan.input_format.channels == 2
            and (self.is_dsp_live(dsp_config_id) or plays_loudness(output_plan.output_details.dsp))
        )
        if playing is not None and dsp_config_id is not None:
            self._note_stream_stage(dsp_config_id, playing, has_stage)
        if not has_stage:
            return audio_input, output_plan.filter_params
        count = output_plan.dsp_param_count
        handover = FilterHandover(
            output_plan.input_format, output_plan.filter_params[:count], self.logger
        )
        rest = output_plan.filter_params[count:]
        stream = self._live_dsp_stream(
            handover, audio_input, dsp_config_id, get_output_plan, rest, heard_at
        )
        return stream, rest

    def is_dsp_live(self, dsp_config_id: str | None) -> bool:
        """Return whether a player's DSP is held live or was saved so recently that more may follow."""
        if dsp_config_id in self._dsp_live_holds:
            return True
        if dsp_config_id is None or (saved_at := self._dsp_saved_at.get(dsp_config_id)) is None:
            return False
        return self.mass.loop.time() - saved_at < DSP_LIVE_AFTER_SAVE_SECONDS

    async def hand_over_dsp(self, dsp_config_id: str, *, heard_late: bool = False) -> float | None:
        """
        Apply a changed DSP config to the streams that play it, without restarting them.

        :param dsp_config_id: The player whose DSP config changed.
        :param heard_late: Whether the change may be heard only once the audio the players hold
            ahead has played, which a stream that buffers far ahead then takes.
        :return: The event loop time the change is heard, the earliest of the streams that can
            tell and else now. None when no stream plays the config or one that does could not
            take the change.
        """
        if self._dsp_lost_normalization_limiting(dsp_config_id):
            return None
        results = await asyncio.gather(
            *(handler(dsp_config_id, heard_late) for handler in list(self._live_dsp_handlers))
        )
        answers = [result for result in results if result is not None]
        if (
            not answers
            or not all(answer.taken for answer in answers)
            or self._plays_without_stage(dsp_config_id)
        ):
            return None
        return min(
            (answer.heard_at for answer in answers if answer.heard_at is not None),
            default=self.mass.loop.time(),
        )

    def add_live_dsp_handler(
        self,
        handler: Callable[[str, bool], Awaitable[LiveDspAnswer | None]],
        plays: Callable[[str], bool] | None = None,
    ) -> Callable[[], None]:
        """
        Let a stream follow DSP changes while it plays, until the returned callback is called.

        :param handler: Called with the player whose DSP config changed and whether the change
            may be heard late, as `hand_over_dsp` names it. Returns the stream's answer, None
            when the stream does not play that config.
        :param plays: Tells whether the stream plays a DSP config and takes a change of it
            while it plays, for `has_live_dsp_stage`.
        """
        self._live_dsp_handlers.add(handler)
        if plays is not None:
            self._live_dsp_stages[handler] = plays
        return partial(self._remove_live_dsp_handler, handler)

    def has_live_dsp_stage(self, dsp_config_id: str) -> bool:
        """Return whether the streams that play a player's DSP take a change of it as they play."""
        return any(
            plays(dsp_config_id) for plays in self._live_dsp_stages.values()
        ) and not self._plays_without_stage(dsp_config_id)

    def player_dsp_active(self, dsp_config_id: str) -> bool:
        """Return whether a player's DSP is switched on or its room correction plays."""
        return self._get_dsp_config(dsp_config_id).enabled or self._room_correction_plays(
            dsp_config_id
        )

    def dsp_read_since(self, dsp_config_id: str, moment: float) -> bool:
        """Return whether a queue session started on a player's DSP config after a moment."""
        read = self._dsp_read_at.get(dsp_config_id)
        return read is not None and read[1] > moment

    def get_output_channels(self, player: PlayerProtocol) -> str:
        """Return the output channels configured for the protocol that renders a player's audio."""
        return self._get_output_channels(player, player.protocol_id)

    def resolve_player_dsp_config_id(self, player: PlayerProtocol) -> str:
        """
        Return the player identifier that supplies the effective DSP config.

        :param player: The protocol whose DSP config source should be resolved.
        """
        dsp_player_id = player.player.player_id if player.player else player.protocol_id
        if (
            not is_grouping_preventing_dsp(player)
            and player.provider.domain == "player_group"
            and PlayerFeature.MULTI_DEVICE_DSP not in player.supported_features
            and player.group_members
        ):
            child_player = self.mass.players.get_player_by_protocol(player.group_members[0])
            assert child_player is not None
            dsp_player_id = child_player.player_id
        return dsp_player_id

    async def get_stream_details(
        self,
        queue_item: QueueItem,
        seek_position: int = 0,
        fade_in: bool = False,
        prefer_album_loudness: bool = False,
        excluded_provider_instances: set[str] | None = None,
    ) -> StreamDetails:
        """
        Get streamdetails for the given QueueItem.

        This is called just-in-time when a PlayerQueue wants a MediaItem to be played.
        Do not try to request streamdetails too much in advance as this is expiring data.
        The result is also stored on the queue item.

        :param queue_item: Queue item to resolve.
        :param seek_position: Requested playback position in seconds.
        :param fade_in: Whether playback should fade in.
        :param prefer_album_loudness: Whether album loudness should be preferred.
        :param excluded_provider_instances: Provider instances to skip during this selection.
        """
        lock_key = (queue_item.queue_id, queue_item.queue_item_id)
        if (details_lock := self._stream_details_locks.get(lock_key)) is None:
            details_lock = asyncio.Lock()
            self._stream_details_locks[lock_key] = details_lock
        async with details_lock:
            media_item = queue_item.media_item
            if media_item is not None and media_item.provider == EXTERNAL_ID_PROVIDER:
                # a player that addresses the queue by position asks for items the queue
                # did not load, and a track known only by an external id has no source
                await self.mass.player_queues.look_up_external_track(queue_item)
            streamdetails = await self._get_stream_details(
                queue_item,
                seek_position,
                fade_in,
                prefer_album_loudness,
                excluded_provider_instances,
            )
            queue_item.streamdetails = streamdetails
            return streamdetails

    async def get_audio_buffer(
        self,
        queue_item: QueueItem,
        seek_position_ms: int = 0,
        reason: str = "",
        capacity_wait_timeout: float = STREAM_SLOT_PLAYBACK_WAIT_TIMEOUT,
        allow_provider_match: bool = True,
        take_over_slots: bool = True,
        consumer_connected: Callable[[], bool] | None = None,
        user: BufferUser | None = None,
    ) -> AudioBuffer | None:
        """
        Return a ready AudioBuffer for the given queue item.

        Compatible provider mappings are reselected while the owning provider has no free
        source-stream slot. A source that holds such a slot and that nothing needs is stopped
        first, and another queue holding that slot is made to give it up when it is paused, or
        when it plays the account for someone other than the owner this playback is for.
        Other AudioErrors propagate as on a direct buffer request.

        :param queue_item: Queue item whose source should be buffered.
        :param seek_position_ms: Position in milliseconds to start from.
        :param reason: Caller context for logging (e.g. 'prepare_next', 'streaming').
        :param capacity_wait_timeout: Total seconds to spend waiting for source capacity.
        :param allow_provider_match: Whether an on-demand cross-provider match may widen
            the candidates when all are saturated.
        :param take_over_slots: Whether another queue may be made to give up the slot it
            holds, as a paused queue or one playing the account for someone else does.
        :param consumer_connected: Reports whether the consumer this audio is for is still
            connected; once it reports False, no source is opened for it.
        :param user: The party the buffer is for, which uses it from here until it calls
            ``release``. Without one this call only waits for the buffer, which keeps nothing.
        :return: The buffer, or None when the consumer reported it left or the queue no
            longer wants audio for the item.
        :raises ProviderStreamLimitError: If no source slot becomes available within the budget.
        :raises ProviderStreamHeldError: If another player's realtime playback holds the only
            slot of the source and the item needs a new one, refused without waiting.
        """
        lock_key = (queue_item.queue_id, queue_item.queue_item_id)
        if (buffer_lock := self._audio_buffer_locks.get(lock_key)) is None:
            buffer_lock = asyncio.Lock()
            self._audio_buffer_locks[lock_key] = buffer_lock
        async with buffer_lock:
            return await self._get_audio_buffer(
                queue_item,
                seek_position_ms,
                reason,
                capacity_wait_timeout,
                allow_provider_match,
                take_over_slots,
                consumer_connected,
                user,
            )

    async def get_media_stream(
        self,
        streamdetails: StreamDetails,
        pcm_format: AudioFormat,
        seek_position: int = 0,
        filter_params: list[str] | None = None,
        chunk_seconds: float = 1.0,
        source_wait_timeout: float | None = STREAM_SLOT_WAIT_TIMEOUT,
        slot_holder: AudioBuffer | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Get audio stream for given media details as raw PCM.

        A radio station that fails after it played is restarted on fresh stream details
        from its provider, which are updated in place.

        :param streamdetails: Details of the stream to fetch.
        :param pcm_format: Target PCM format the consumer expects.
        :param seek_position: Seek offset in seconds (only honoured when the
            source allows seeking; ignored for live AudioSources).
        :param filter_params: Optional ffmpeg filter expressions.
        :param chunk_seconds: Size of each yielded chunk in seconds of audio.
            Defaults to 1 s for track-like sources; callers streaming live
            AudioSources should pass a much smaller value (e.g. 0.02) to keep
            end-to-end latency low.
        :param source_wait_timeout: Maximum seconds to wait for a free source-stream slot
            on the providing music provider, or None to wait without a timeout.
        :param slot_holder: The audio buffer this stream fills, which the provider lists as
            the holder of its slot. A buffer that is no longer needed once the slot is there
            gets no audio: its source is not opened.
        :raises ProviderStreamLimitError: If the provider has no free slot within the timeout.
        """
        media_args = (streamdetails, pcm_format, seek_position, filter_params, chunk_seconds)
        media_stream = (
            self._get_restarting_radio_media_stream(*media_args)
            if streamdetails.media_type == MediaType.RADIO
            else self._get_media_stream(*media_args, slot_holder)
        )
        # resolve the exact owning instance (even when flagged unavailable) so the
        # slot is charged to the account that issued the streamdetails
        provider = self.mass.get_provider(streamdetails.provider, return_unavailable=True)
        # taken for the queue the audio is for, to which a slot kept for it is free
        queue_id = slot_holder.queue_id if slot_holder is not None else streamdetails.queue_id
        stream_slot = (
            provider.acquire_stream_slot(
                source_wait_timeout,
                slot_holder,
                queue_id=queue_id,
                # asked when the slot goes back: the queue of the buffer may go on with the
                # provider, and then finds the slot there for its next source
                reserve=partial(
                    self.mass.player_queues.keeps_stream_slot, slot_holder, streamdetails.provider
                )
                if slot_holder is not None
                else None,
            )
            if isinstance(provider, MusicProvider)
            else nullcontext()
        )
        async with stream_slot, aclosing(media_stream):
            # the wait for the slot can outlast the need for the audio: asked here, as the
            # first read below is what opens the source
            if slot_holder is not None and slot_holder.release_if_unneeded() is not None:
                return
            async for chunk in media_stream:
                yield chunk

    async def resolve_radio_stream(self, url: str) -> tuple[str, StreamType]:
        """
        Resolve a streaming radio URL.

        Unwraps playlists and determines stream type (ICY, HLS, SHOUTCAST, IN_BAND, HTTP).

        :param url: Radio stream URL to resolve
        """
        mass = self.mass
        if cache := await mass.cache.get(
            key=url, provider=CACHE_PROVIDER, category=CACHE_CATEGORY_RESOLVED_RADIO_URL
        ):
            if TYPE_CHECKING:
                cache = cast("tuple[str, str]", cache)
            return (cache[0], StreamType(cache[1]))

        stream_type = StreamType.HTTP
        timeout = ClientTimeout(total=None, connect=10, sock_read=5)
        playlist_data: bytes | None = None
        playlist_charset: str | None = None

        try:
            async with self._connect_radio_stream(
                url, headers=HTTP_HEADERS_ICY, allow_redirects=True, timeout=timeout
            ) as resp:
                headers = resp.headers
                resp.raise_for_status()
                if not resp.headers:
                    raise InvalidDataError("no headers found")
                # media types are case insensitive, the comparisons below are all lower case
                content_type = headers.get("content-type", "").lower()
                # a server declaring HLS settles it: a media playlist is free to carry none
                # of the tags the parser recognises an HLS playlist by
                is_hls = any(hls_type in content_type for hls_type in HLS_CONTENT_TYPES)
                if not is_hls and (
                    url.endswith((".m3u", ".m3u8", ".pls"))
                    or ".m3u?" in url
                    or ".m3u8?" in url
                    or ".pls?" in url
                    or any(
                        playlist_type in content_type for playlist_type in PLAYLIST_CONTENT_TYPES
                    )
                ):
                    # take the playlist from this very response: a separate request would
                    # go out with another user agent and stricter TLS than the rest of the
                    # radio paths, so a host could answer it differently
                    try:
                        # the probe has no total timeout, so bound the body on its own:
                        # a server trickling bytes would otherwise stall resolving for hours
                        async with asyncio.timeout(PLAYLIST_READ_TIMEOUT):
                            playlist_data = await read_playlist_body(resp.content)
                    except aiohttp.ClientError as err:
                        # the endpoint answered as a playlist, so a truncated body is a bad
                        # playlist - not a reason to fall back to streaming the URL directly
                        raise InvalidDataError(f"Error while fetching playlist {url}") from err
                    playlist_charset = resp.charset

            if headers.get("icy-metaint") is not None:
                stream_type = StreamType.ICY
            elif is_hls:
                stream_type = StreamType.HLS
            elif content_type in ("application/ogg", "audio/ogg"):
                # Ogg streams (Opus/Vorbis) have in-band metadata via Vorbis comments
                stream_type = StreamType.IN_BAND

            if playlist_data is not None:
                try:
                    substreams = await parse_playlist_data(url, playlist_data, playlist_charset)
                    if not any(x for x in substreams if x.length):
                        for line in substreams:
                            if not line.is_url:
                                continue
                            return await self.resolve_radio_stream(line.path)
                        raise InvalidDataError("No content found in playlist")
                except IsHLSPlaylist:
                    stream_type = StreamType.HLS

        except TimeoutError as err:
            self.logger.warning("Timeout while parsing radio URL %s", url)
            raise InvalidDataError(f"Timeout connecting to {url}") from err

        except aiohttp.ClientResponseError as err:
            if err.status == 404:
                raise MediaNotFoundError(f"Radio stream not found: {url}") from err
            if err.status == 403:
                raise InvalidDataError(f"Access denied to radio stream: {url}") from err
            if err.status >= 500:
                raise InvalidDataError(
                    f"Radio stream server error (HTTP {err.status}): {url}"
                ) from err
            if err.status == 400:
                # 400 errors might be from legacy Shoutcast servers
                return await self._handle_client_error_for_radio_stream(url, err, stream_type)
            raise InvalidDataError(f"HTTP error {err.status} from {url}") from err

        except aiohttp.ClientError as err:
            return await self._handle_client_error_for_radio_stream(url, err, stream_type)

        return await self._cache_radio_result(url, stream_type)

    async def get_icy_radio_stream(
        self, url: str, streamdetails: StreamDetails
    ) -> AsyncGenerator[bytes]:
        """
        Stream radio audio with ICY metadata support, reconnecting on disconnect.

        Requires icy-metaint header support. Stream type should be validated
        by resolve_radio_stream() before calling this function.

        :param url: Radio stream URL
        :param streamdetails: StreamDetails to update with metadata
        """
        self.logger.debug("Start streaming radio with ICY metadata from url %s", url)
        timeout = ClientTimeout(total=0, connect=30, sock_read=RADIO_STREAM_READ_TIMEOUT)
        # Budget for *consecutive* reconnects that delivered no audio. A connection
        # that actually streamed data resets it, so a healthy long-running stream can
        # reconnect indefinitely while a dead/looping one bails out instead of spinning.
        failed_reconnects = 0
        max_failed_reconnects = 25

        while True:
            streamed_data = False
            try:
                async with self._connect_radio_stream(
                    url, allow_redirects=True, headers=HTTP_HEADERS_ICY, timeout=timeout
                ) as resp:
                    # surface a non-200 (e.g. on reconnect) as a ClientResponseError so the
                    # terminal/HTTP handling below applies instead of failing on the header
                    resp.raise_for_status()
                    meta_int_str = resp.headers.get("icy-metaint")
                    if not meta_int_str:
                        raise InvalidDataError(f"No icy-metaint header for radio stream: {url}")
                    try:
                        meta_int = int(meta_int_str)
                    except ValueError as err:
                        raise InvalidDataError(
                            f"Invalid icy-metaint value for radio stream: {url}"
                        ) from err
                    if meta_int <= 0:
                        raise InvalidDataError(f"Invalid icy-metaint value for radio stream: {url}")
                    # readexactly raises IncompleteReadError when the server closes the
                    # connection mid-frame; that (and the network errors below) drops us
                    # out to the reconnect handler so a live stream survives the blip.
                    while True:
                        chunk = await resp.content.readexactly(meta_int)
                        streamed_data = True
                        yield chunk
                        meta_byte = await resp.content.readexactly(1)
                        if meta_byte == b"\x00":
                            continue
                        meta_length = ord(meta_byte) * 16
                        meta_data = await resp.content.readexactly(meta_length)
                        self._parse_icy_metadata(meta_data, streamdetails)
            except asyncio.CancelledError:
                self.logger.debug("ICY radio stream cancelled for %s", url)
                raise
            except aiohttp.ClientResponseError as err:
                if err.status == 404:
                    raise MediaNotFoundError(f"Radio stream not found: {url}") from err
                if err.status == 403:
                    raise ProviderPermissionDenied(f"Radio stream access denied: {url}") from err
                raise ProviderUnavailableError(
                    f"Radio stream returned HTTP {err.status}: {err}"
                ) from err
            except (
                asyncio.IncompleteReadError,
                aiohttp.ClientConnectionError,
                aiohttp.ClientPayloadError,
                aiohttp.ServerDisconnectedError,
            ) as err:
                if streamed_data:
                    # a healthy session that dropped - reconnect without spending budget
                    failed_reconnects = 0
                    self.logger.debug("ICY radio stream dropped, reconnecting: %s", err)
                else:
                    failed_reconnects += 1
                    if failed_reconnects > max_failed_reconnects:
                        raise RetriesExhausted(
                            f"ICY radio stream failed after {max_failed_reconnects} "
                            f"reconnects without data: {err}"
                        ) from err
                    self.logger.warning(
                        "ICY radio stream reconnect produced no data (%d/%d): %s",
                        failed_reconnects,
                        max_failed_reconnects,
                        err,
                    )
                await asyncio.sleep(0.5)

    async def get_reconnecting_icy_radio_stream(
        self, url: str | list[MultiPartPath], streamdetails: StreamDetails
    ) -> AsyncGenerator[bytes]:
        """
        Yield ICY radio audio with metadata, failing over across mirror URLs.

        A single URL is delegated to :meth:`get_icy_radio_stream`, which already reconnects
        on disconnect. Multiple URLs are treated as interchangeable mirrors and tried in turn;
        a mirror that delivers audio resets the failover budget, so a healthy mirror keeps
        streaming while a set of unreachable mirrors raises the last error instead of spinning.

        :param url: One stream URL, or a list of mirror URLs to fail over between.
        :param streamdetails: StreamDetails to update with metadata.
        """
        urls = self._normalize_reconnecting_urls(url)
        if len(urls) == 1:
            async for chunk in self.get_icy_radio_stream(urls[0], streamdetails):
                yield chunk
            return

        url_index = 0
        failed_rotations = 0
        max_failed_rotations = len(urls) * 2
        last_err: MusicAssistantError | None = None
        while failed_rotations <= max_failed_rotations:
            current_url = urls[url_index % len(urls)]
            url_index += 1
            delivered_audio = False
            try:
                async for chunk in self.get_icy_radio_stream(current_url, streamdetails):
                    delivered_audio = True
                    failed_rotations = 0
                    # release the previous failure while healthy: it pins the full
                    # exception traceback (with frames) for the lifetime of the stream
                    last_err = None
                    yield chunk
                return
            except RADIO_MIRROR_FAILOVER_ERRORS as err:
                last_err = err
                if not delivered_audio:
                    failed_rotations += 1
                self.logger.warning(
                    "ICY radio mirror %s failed, trying next url (%d/%d): %s",
                    current_url,
                    failed_rotations,
                    max_failed_rotations,
                    err,
                )
        if last_err is not None:
            raise last_err

    async def get_reconnecting_radio_stream(self, url: str) -> AsyncGenerator[bytes]:
        """
        Yield continuous radio stream data, automatically reconnecting on disconnect.

        :param url: URL of the radio stream.
        """
        timeout = ClientTimeout(total=None, connect=30, sock_read=RADIO_STREAM_READ_TIMEOUT)
        # Consecutive reconnects that delivered no audio; any audio resets it.
        reconnect_count = 0
        max_reconnects = 1000

        while reconnect_count <= max_reconnects:
            chunk_count = 0
            try:
                async with self._connect_radio_stream(
                    url, allow_redirects=True, headers=HTTP_HEADERS, timeout=timeout
                ) as resp:
                    async for chunk in resp.content.iter_any():
                        chunk_count += 1
                        yield chunk

                    # Connection closed normally - reconnect
                    self.logger.debug(
                        "Radio stream connection closed after %d chunks, reconnecting... "
                        "(reconnect #%d)",
                        chunk_count,
                        reconnect_count,
                    )
                    reconnect_count = 0 if chunk_count else reconnect_count + 1
                    await asyncio.sleep(0.1)  # Brief delay before reconnect

            except asyncio.CancelledError:
                self.logger.debug("Radio stream cancelled for %s", url)
                raise
            except (
                aiohttp.ClientConnectionError,
                aiohttp.ClientPayloadError,
                aiohttp.ServerDisconnectedError,
            ) as err:
                # Transient network errors - retry
                self.logger.warning("Radio stream error (reconnect #%d): %s", reconnect_count, err)
                reconnect_count = 0 if chunk_count else reconnect_count + 1
                if reconnect_count > max_reconnects:
                    raise RetriesExhausted(
                        f"Radio stream failed after {max_reconnects} reconnects: {err}"
                    ) from err
                await asyncio.sleep(0.5)
            except aiohttp.ClientResponseError as err:
                if err.status == 404:
                    raise MediaNotFoundError(f"Radio stream not found: {url}") from err
                if err.status == 403:
                    raise ProviderPermissionDenied(f"Radio stream access denied: {url}") from err
                # Other HTTP errors (5xx etc) - could be temporary
                raise ProviderUnavailableError(
                    f"Radio stream returned HTTP {err.status}: {err}"
                ) from err

        self.logger.warning("Radio stream reached max reconnects (%d) for %s", max_reconnects, url)

    async def get_hls_substream(self, url: str) -> PlaylistItem:
        """Select the (highest quality) HLS substream for given HLS playlist/URL."""
        mass = self.mass
        timeout = ClientTimeout(total=None, connect=30, sock_read=5 * 60)
        # fetch master playlist and select (best) child playlist
        # https://datatracker.ietf.org/doc/html/draft-pantos-http-live-streaming-19#section-10
        async with mass.http_session_no_ssl.get(
            encoded_request_url(url), allow_redirects=True, headers=HTTP_HEADERS, timeout=timeout
        ) as resp:
            resp.raise_for_status()
            raw_data = await resp.read()
            encoding = await detect_charset(raw_data, preferred=resp.charset)
            master_m3u_data = raw_data.decode(encoding, errors="replace")
            # replaces the current selected url with the actual url if there was a 302 forward
            if url != str(resp.real_url):
                url = str(resp.real_url)
        substreams = parse_m3u(master_m3u_data)
        # There is a chance that we did not get a master playlist with subplaylists
        # but just a single master/sub playlist with the actual audio stream(s)
        # so we need to detect if the playlist child's contain audio streams or
        # sub-playlists.
        if any(
            x
            for x in substreams
            if (x.length or x.path.endswith((".mp4", ".aac")))
            and not x.path.endswith((".m3u", ".m3u8"))
        ):
            return PlaylistItem(path=url, key=substreams[0].key)
        # sort substreams on best quality (highest bandwidth) when available
        if any(x for x in substreams if x.stream_info):
            substreams.sort(
                key=lambda x: int(
                    x.stream_info.get("BANDWIDTH", "0") if x.stream_info is not None else 0
                ),
                reverse=True,
            )
        substream = substreams[0]
        if not urlparse(substream.path).scheme:
            substream.path = urljoin(url, substream.path)
        return substream

    async def get_multi_file_stream(
        self,
        streamdetails: StreamDetails,
        seek_position: int = 0,
    ) -> AsyncGenerator[bytes]:
        """
        Return audio stream for a concatenation of multiple files.

        Arguments:
        seek_position: The position to seek to in seconds
        """
        if not isinstance(streamdetails.path, list):
            raise InvalidDataError("Multi-file streamdetails requires a list of MultiPartPath")
        parts, seek_position = get_parts_from_position(streamdetails.path, seek_position)
        files_list, pass_fds = await self.open_local_files(
            streamdetails, [part.path for part in parts]
        )

        # concat input files
        temp_file = f"/tmp/{shortuuid.random(20)}.txt"  # noqa: S108
        try:
            async with aiofiles.open(temp_file, "w") as f:
                await f.write(
                    build_concat_filelist(files_list, verify_ssl=streamdetails.verify_ssl)
                )
            async for chunk in get_ffmpeg_stream(
                audio_input=temp_file,
                input_format=streamdetails.audio_format,
                output_format=AudioFormat(
                    content_type=ContentType.NUT,
                    sample_rate=streamdetails.audio_format.sample_rate,
                    bit_depth=streamdetails.audio_format.bit_depth,
                    channels=streamdetails.audio_format.channels,
                ),
                extra_input_args=[
                    "-safe",
                    "0",
                    "-f",
                    "concat",
                    "-i",
                    temp_file,
                    "-ss",
                    str(seek_position),
                ],
                pass_fds=pass_fds,
            ):
                yield chunk
        finally:
            for fd in pass_fds:
                os.close(fd)
            await remove_file(temp_file)

    async def open_local_files(
        self, streamdetails: StreamDetails, paths: list[str]
    ) -> tuple[list[str], tuple[int, ...]]:
        """
        Return the inputs ffmpeg opens for the paths of a stream, with the descriptors it needs.

        The provider of a local file stream may open each file itself, so ffmpeg reads the
        file the provider checked. Other paths are returned as they are. The caller closes
        the descriptors once ffmpeg has started or ended.

        :param streamdetails: The stream the paths belong to.
        :param paths: The path of the stream, or of each of its parts.
        :raises AudioError: If the provider is not loaded, or can not or may not open a file.
        """
        if streamdetails.stream_type != StreamType.LOCAL_FILE:
            return paths, ()
        provider = self.mass.get_provider(streamdetails.provider, return_unavailable=True)
        if provider is None:
            raise AudioError(f"Unable to open {streamdetails.uri}: its provider is not loaded")
        if not isinstance(provider, AudioStreamMixin):
            return paths, ()
        inputs: list[str] = []
        fds: list[int] = []
        try:
            for path in paths:
                if (fd := await provider.open_local_file(path)) is None:
                    inputs.append(path)
                    continue
                fds.append(fd)
                inputs.append(descriptor_path(fd))
        except BaseException as err:
            for fd in fds:
                os.close(fd)
            if isinstance(err, MediaNotFoundError):
                raise AudioError(f"Unable to open {streamdetails.uri}: {err}") from err
            raise
        return inputs, tuple(fds)

    def get_player_output_plan(  # noqa: PLR0913
        self,
        protocol_id: str,
        input_format: AudioFormat,
        output_format: AudioFormat,
        *,
        shared_player_ids: Iterable[str] | None = None,
        handoff_format: AudioFormat | None = None,
        queue_id: str | None = None,
        session_id: str | None = None,
        queue_item_id: str | None = None,
        channel: SpeakerChannel | None = None,
        with_subwoofer: bool = False,
        publish: bool = True,
    ) -> AudioOutputPlan:
        """
        Return executable filters and matching output details for a player.

        :param protocol_id: ID of the protocol that renders the audio.
        :param input_format: PCM format entering player-specific processing.
        :param output_format: Furthest downstream output format known to the server.
        :param shared_player_ids: The other protocols receiving this identical output path, as
            the rendering protocol names its group members. An empty iterable marks a path that
            can gain shared destinations later.
        :param handoff_format: Earlier provider handoff format when it differs.
        :param queue_id: Explicit queue identifier for the processing snapshot.
        :param session_id: Explicit queue session identifier for the processing snapshot.
        :param queue_item_id: Queue item for a single-item output path.
        :param channel: The channel a speaker of the multi-channel player plays, in place
            of the configured output channels.
        :param with_subwoofer: Whether the subwoofer of that multi-channel player plays along,
            which takes over the bass of this speaker.
        :param publish: False to keep the plan out of the playback details, for a plan that a
            stream has not taken yet.
        """
        filter_params: list[str | ComplexFilter] = []
        player = self.mass.players.get_output_protocol(protocol_id)
        destination_player_id = player.player.player_id if player and player.player else protocol_id
        resolved_shared_player_ids = (
            resolve_output_player_ids(self.mass, shared_player_ids) - {destination_player_id}
            if shared_player_ids is not None
            else None
        )
        destination_player_ids = {destination_player_id, *(resolved_shared_player_ids or ())}
        if player:
            dsp_config_id = self.resolve_player_dsp_config_id(player)
            dsp = self._resolve_player_dsp_config(player)
        else:
            dsp_config_id = protocol_id
            dsp = self._get_dsp_config(protocol_id)
        room_correction: StoredProfile | None = None
        correction = self._room_correction_filters(dsp_config_id, player, input_format)
        if correction is not None:
            filter_params.extend(correction[0])
            room_correction = correction[1]
        if (
            player
            and not dsp.enabled
            and is_grouping_preventing_dsp(player)
            and self.player_dsp_active(dsp_config_id)
        ):
            dsp_state = DSPState.DISABLED_BY_UNSUPPORTED_GROUP
        else:
            dsp_state = DSPState.ENABLED if dsp.enabled or correction else DSPState.DISABLED

        enabled_filters = [dsp_filter for dsp_filter in dsp.filters if dsp_filter.enabled]
        # a neutral filter (0 dB gain, centered balance) emits no params; exclude
        # it so it is not reported as an active, non-bit-perfect stage
        effective_filters: list[DSPFilter] = []
        if correction and not dsp.enabled:
            # a correction pushes loud audio over full scale, and no filter of the user follows it
            limiter = SafetyLimiterFilter(enabled=True)
            filter_params.extend(filter_to_ffmpeg_params(limiter, input_format, ir_dir=""))
            effective_filters.append(limiter)
        if dsp.enabled:
            ir_dir = os.path.join(self.mass.storage_path, DSP_IRS_DIRNAME)
            known_ir_ids = {record["ir_id"] for record in self.mass.config.get_dsp_irs()}
            for dsp_filter in enabled_filters:
                if isinstance(dsp_filter, LoudnessFilter):
                    if (bass_db := self.dsp_loudness.bass_db(dsp_config_id, dsp)) is not None:
                        filter_params.extend(loudness_params(bass_db))
                        effective_filters.append(replace(dsp_filter, bass_db=bass_db))
                    continue
                if isinstance(dsp_filter, ConvolutionFilter) and dsp_filter.ir_id:
                    # ffmpeg fails to open the graph if the impulse response file is gone,
                    # which costs the player all audio, so drop the filter instead
                    if dsp_filter.ir_id not in known_ir_ids:
                        self.logger.warning(
                            "Skipping the convolution filter of player %s: "
                            "impulse response %s is not stored",
                            protocol_id,
                            dsp_filter.ir_id,
                        )
                        continue
                params = filter_to_ffmpeg_params(dsp_filter, input_format, ir_dir=ir_dir)
                if not params:
                    continue
                filter_params.extend(params)
                effective_filters.append(dsp_filter)
        dsp_param_count = len(filter_params)
        read = self._dsp_read_at.get(dsp_config_id)
        if (
            queue_id is not None
            and session_id is not None
            and (read is None or read[0] != session_id)
            and (queue_data := self.mass.player_queues.queue_data_or_none(queue_id)) is not None
            and queue_data.session_id == session_id
        ):
            # only the first plan of the session a queue is in tells what its stream started with
            self._dsp_read_at[dsp_config_id] = (session_id, time.monotonic())

        channel_value = (
            SPEAKER_CHANNEL_OUTPUT.get(channel, "stereo")
            if channel is not None
            else self._get_output_channels(player, protocol_id)
        )
        source_channel = None
        channel_mix = ""
        # a single channel source is already the downmix and holds no FL/FR to select
        # from, where a pan would silently resolve every gain to zero
        if input_format.channels > 1:
            if channel_value == "left":
                source_channel = AudioChannel.FL
                channel_mix = "FL"
            elif channel_value == "right":
                source_channel = AudioChannel.FR
                channel_mix = "FR"
            elif channel_value == "mono":
                # both source channels feed the downmix, so report ALL to keep the
                # output from ever being presented as bit perfect
                source_channel = AudioChannel.ALL
                channel_mix = "0.5*FL+0.5*FR"
        if channel_mix:
            # the pan runs in the command that emits the handoff format, and it feeds
            # every channel of it explicitly: leaving ffmpeg to upmix from a single
            # channel costs 3 dB through its rematrix
            if (handoff_format or output_format).channels == 1:
                filter_params.append(f"pan=mono|c0={channel_mix}")
            else:
                filter_params.append(f"pan=stereo|c0={channel_mix}|c1={channel_mix}")
        splits_bass = channel == SpeakerChannel.LFE or with_subwoofer
        if splits_bass:
            filter_params.extend(
                self._get_crossover_params(
                    protocol_id, input_format, subwoofer=channel == SpeakerChannel.LFE
                )
            )

        output_details = AudioOutputDetails(
            player_ids=sorted(destination_player_ids),
            dsp=AudioDSPDetails(
                state=dsp_state,
                filters=effective_filters,
                preset_id=dsp.preset_id,
                room_correction_name=room_correction.name if room_correction else None,
            ),
            # together the speakers of a multi-channel player play every channel, so of a
            # speaker only the mono sum is reported
            source_channel=(
                source_channel if channel is None or source_channel == AudioChannel.ALL else None
            ),
            output_format=output_format,
        )
        output_plan = AudioOutputPlan(
            filter_params=filter_params,
            output_details=output_details,
            # the crossover is no filter of the user, so it is not listed with those. It
            # counts for every speaker of the player, also for one it leaves as it is
            alters_audio=splits_bass
            and any(
                self._get_crossover_params(protocol_id, input_format, subwoofer=subwoofer)
                for subwoofer in (True, False)
            ),
            input_format=input_format,
            handoff_format=handoff_format,
            dsp_config_id=dsp_config_id,
            dsp_param_count=dsp_param_count,
        )
        if publish and queue_id is not None and session_id is not None:
            self.mass.streams.audio_processing.update_output(
                destination_player_id,
                output_plan,
                shared_player_ids=resolved_shared_player_ids,
                queue_id=queue_id,
                session_id=session_id,
                queue_item_id=queue_item_id,
            )
        self.logger.log(
            VERBOSE_LOG_LEVEL,
            "Generated ffmpeg params for player %s: %s",
            protocol_id,
            filter_params,
        )
        return output_plan

    async def get_output_format(
        self,
        output_format_str: str,
        player: PlayerProtocol,
        content_sample_rate: int,
        content_bit_depth: int,
        media_type: MediaType = MediaType.UNKNOWN,
        source_bit_depth: int = 16,
    ) -> AudioFormat:
        """
        Parse (player specific) output format details for given format string.

        :param output_format_str: The codec the player asked for.
        :param player: The player the audio is encoded for.
        :param content_sample_rate: Sample rate of the internal PCM being encoded.
        :param content_bit_depth: Bit depth of the internal PCM being encoded.
        :param media_type: Media type being streamed.
        :param source_bit_depth: Bit depth of the source (see ``bit_depth_of_source``), which
            is not the same as ``content_bit_depth`` once the internal PCM is widened for
            processing.
        """
        content_type: ContentType = ContentType.try_parse(output_format_str)
        player_supported_rates = player.get_supported_sample_rates()
        supported_sample_rates = [sr for sr, _ in player_supported_rates]
        if content_sample_rate in supported_sample_rates:
            output_sample_rate = content_sample_rate
        else:
            output_sample_rate = max(supported_sample_rates)
        # only consider bit depths that are actually paired with the chosen sample rate
        bit_depths_for_rate = [
            bd for (sr, bd) in player_supported_rates if sr == output_sample_rate
        ]
        output_bit_depth = min(content_bit_depth, max(bit_depths_for_rate, default=16))

        if not content_type.is_lossless():
            # no point in having a higher bit depth for lossy formats
            output_bit_depth = 16
            output_sample_rate = min(48000, output_sample_rate)
        if media_type not in (MediaType.AUDIO_SOURCE, MediaType.FLOW_STREAM):
            # content_bit_depth is the internal PCM depth (32 bit float once crossfade,
            # normalization or DSP runs), so cap on the source instead: a 16 bit or lossy
            # source stays 16 bit while a hi-res one keeps its own depth. Round up to a
            # container width, which is what the encoders and content length headers assume.
            source_container_bit_depth = (
                16 if source_bit_depth <= 16 else 24 if source_bit_depth <= 24 else 32
            )
            output_bit_depth = min(output_bit_depth, source_container_bit_depth)
        if output_format_str == "pcm":
            content_type = ContentType.from_bit_depth(output_bit_depth)

        output_channels_str = self._get_output_channels(player, player.protocol_id)
        fmt = AudioFormat(
            content_type=content_type,
            sample_rate=output_sample_rate,
            bit_depth=output_bit_depth,
            channels=1 if output_channels_str != "stereo" else 2,
        )
        fmt.bit_rate = get_bit_rate(fmt)
        return fmt

    async def select_pcm_format(
        self,
        player: PlayerProtocol,
        streamdetails: StreamDetails,
        crossfade_enabled: bool,
        overlay_active: bool = False,
        dsp_stage: bool = False,
    ) -> AudioFormat:
        """
        Select the internal PCM format for streaming a single queue item.

        Used by the per-item (non-flow) stream path. The sample rate is the highest
        rate the player supports that is <= the source rate, so the source is never
        upsampled. The bit depth follows the source unless audio processing
        (crossfade, volume normalization, DSP) is active — those need F32 headroom
        to avoid clipping/precision loss. Surround sources are folded down to stereo.
        Realtime AudioSource items skip all processing and get a pure passthrough
        format (source rate/bit depth when the player supports them).

        :param player: The player requesting the stream.
        :param streamdetails: Stream details for the current item.
        :param crossfade_enabled: Whether crossfade is enabled for this stream.
        :param overlay_active: Whether an audio overlay will be mixed into this stream.
        :param dsp_stage: Whether the stream can get the live DSP stage, which takes float PCM.
        """
        if streamdetails.media_type == MediaType.AUDIO_SOURCE:
            return self._select_audio_source_pcm_format(player, streamdetails)
        supported_sample_rates = [sr for sr, _ in player.get_supported_sample_rates()]
        # snap-down: pick the highest supported rate <= source. when the source rate
        # is below every supported rate (e.g. 22 kHz content on a 44.1k-only player),
        # fall back to the lowest supported rate instead of a hardcoded 48 kHz that
        # the player may not actually support.
        output_sample_rate = max(
            (r for r in supported_sample_rates if r <= streamdetails.audio_format.sample_rate),
            default=min(supported_sample_rates),
        )
        content_type, bit_depth = self._pick_pcm_bit_depth(
            (player,),
            streamdetails,
            crossfade_enabled,
            overlay_active,
            dsp_stage,
        )
        pcm_format = AudioFormat(
            sample_rate=output_sample_rate,
            content_type=content_type,
            bit_depth=bit_depth,
            # fold surround sources down to stereo right at the decode step: no
            # output format carries more than two channels, so a wider PCM format
            # only makes every bytes-to-seconds sum on the stream come out short
            channels=min(streamdetails.audio_format.channels, 2),
        )
        if crossfade_enabled or overlay_active:
            pcm_format.channels = 2
        return pcm_format

    async def select_flow_pcm_format(
        self,
        player: PlayerProtocol,
        start_streamdetails: StreamDetails | None = None,
        crossfade_enabled: bool = False,
        overlay_active: bool = False,
        fallback_sample_rate: int | None = None,
        output_players: Iterable[PlayerProtocol] | None = None,
        dsp_stage: bool = False,
    ) -> AudioFormat:
        """
        Select the internal PCM format for a Queue Flow Mode stream.

        Used by the gapless flow path that stitches multiple queue items into one
        continuous PCM stream. The sample rate is driven by the player's
        ``CONF_FLOW_MODE_SAMPLE_RATE`` setting (smart/bit_perfect/48k/96k/highest)
        — for the anchored modes it follows the first track's rate, for the fixed
        modes it snaps to the configured rate. The bit depth follows the first
        track's source unless audio processing is active (then F32 for headroom),
        avoiding an unnecessary up-convert to 32-bit when none of the consumers
        will benefit from it. When the first item is a realtime AudioSource, the
        flow mode config is ignored and a pure passthrough format is used so the
        source audio is delivered with minimum overhead and latency.

        :param player: The player the flow stream is being prepared for.
        :param start_streamdetails: Stream details of the first track in the flow.
            Required for the anchored modes ('smart' / 'bit_perfect') and for the
            bit-depth optimization. May be omitted for the fixed-rate modes — when
            omitted the bit depth defaults to F32.
        :param crossfade_enabled: Whether the queue will use crossfade transitions.
        :param overlay_active: Whether an audio overlay will be mixed into the stream.
        :param fallback_sample_rate: Preferred rate when the first item format is unknown.
        :param output_players: All players consuming the shared PCM stream. Their common
            sample rates and processing requirements determine the session format.
        :param dsp_stage: Whether the stream can get the live DSP stage, which takes float PCM.
        """
        players = tuple(output_players) if output_players is not None else (player,)
        if not players:
            raise AudioError("At least one output player is required")
        supported_sample_rates = sorted(
            set.intersection(
                *(
                    {sample_rate for sample_rate, _ in item.get_supported_sample_rates()}
                    for item in players
                )
            )
        )
        if not supported_sample_rates:
            raise AudioError("Output players do not share a supported sample rate")
        if start_streamdetails is not None and (
            start_streamdetails.media_type == MediaType.AUDIO_SOURCE
        ):
            return self._select_audio_source_pcm_format(
                player,
                start_streamdetails,
                supported_sample_rates=supported_sample_rates,
            )
        flow_mode_conf = cast(
            "str",
            player.config.get_value(CONF_FLOW_MODE_SAMPLE_RATE, FLOW_MODE_SAMPLE_RATE_SMART),
        )

        if flow_mode_conf == FLOW_MODE_SAMPLE_RATE_HIGHEST:
            output_sample_rate = max(supported_sample_rates)
        elif flow_mode_conf == FLOW_MODE_SAMPLE_RATE_48000:
            # for the fixed-rate modes, the user picked a specific bandwidth/quality
            # ceiling; prefer the highest supported rate <= target
            output_sample_rate = _snap_supported_rate_down(48000, supported_sample_rates)
        elif flow_mode_conf == FLOW_MODE_SAMPLE_RATE_96000:
            output_sample_rate = _snap_supported_rate_down(96000, supported_sample_rates)
        else:
            # smart or bit_perfect (default): anchor the flow at the starting track's
            # sample rate; if the player doesn't natively support it, upsample to the
            # closest higher supported rate
            target_rate = (
                start_streamdetails.audio_format.sample_rate
                if start_streamdetails
                else (
                    fallback_sample_rate
                    if fallback_sample_rate is not None
                    else max(supported_sample_rates)
                )
            )
            output_sample_rate = _snap_supported_rate_up(target_rate, supported_sample_rates)

        content_type, bit_depth = self._pick_pcm_bit_depth(
            players, start_streamdetails, crossfade_enabled, overlay_active, dsp_stage
        )
        return AudioFormat(
            content_type=content_type,
            sample_rate=output_sample_rate,
            bit_depth=bit_depth,
            channels=2,
        )

    async def get_audio_source_stream(
        self,
        streamdetails: StreamDetails,
        pcm_format: AudioFormat,
        raise_on_error: bool = True,
        display_name: str | None = None,
        on_no_audio: Callable[[], None] | None = None,
        source_session: AudioSourceSession | None = None,
        stream_session_id: str | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Get the realtime PCM stream for a live AudioSource.

        AudioSources are live/realtime: bytes flow at the producer's pace, with
        no pre-buffering, no loudness hydration, no volume normalization, no
        crossfade/fade-in, no playback-speed shift, no next-track preload. The
        path stays as small as possible to keep end-to-end latency low.

        Fast path: when the source PCM format already matches the consumer's
        ``pcm_format``, the provider's bytes are paced in Python and forwarded
        directly — no ffmpeg in the data path.

        Slow path: when formats differ, ffmpeg resamples/recodes the stream
        (with ``-readrate`` pacing) via ``get_media_stream``.

        :param streamdetails: The stream details of the source to stream.
        :param pcm_format: Output PCM format the consumer wants.
        :param raise_on_error: Re-raise stream errors instead of swallowing them.
        :param display_name: Name to identify the source by in the logs.
        :param on_no_audio: Called when the stream failed without ever producing
            audio, so the caller can mark its own copy of the source unplayable.
        :param source_session: The live source session this stream plays, whose audio the
            analysis providers that may analyse the source follow while it streams.
        :param stream_session_id: Token of the stream request that claimed source_session
            for this stream; its analysis follows only that claim.
        """
        logger = self.logger.getChild("audio_source_stream")
        name = display_name or streamdetails.uri
        bytes_received = 0
        analysis_tap = (
            _SourceAnalysisTap(
                self.mass.streams.audio_analysis,
                logger,
                source_session,
                stream_session_id,
                streamdetails,
                pcm_format,
            )
            if source_session is not None and stream_session_id is not None
            else None
        )
        try:
            async for chunk in self._iter_audio_source_pcm(streamdetails, pcm_format):
                bytes_received += len(chunk)
                if analysis_tap is not None:
                    analysis_tap.feed(chunk)
                yield chunk
        except AudioError as err:
            streamdetails.stream_error = True
            if bytes_received == 0 and not isinstance(err, ProviderStreamLimitError):
                if on_no_audio is not None:
                    on_no_audio()
            if raise_on_error:
                raise
            logger.error(
                "AudioError while streaming AudioSource %s (%s): %s",
                name,
                streamdetails.uri,
                err,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            streamdetails.stream_error = True
            if raise_on_error:
                raise
            logger.exception(
                "Unexpected error while streaming AudioSource %s (%s)",
                name,
                streamdetails.uri,
            )
        finally:
            if analysis_tap is not None:
                analysis_tap.stop()
            streamdetails.seconds_streamed = bytes_received / pcm_format.pcm_sample_size

    async def get_queue_item_stream(  # noqa: C901, PLR0912, PLR0913
        self,
        queue_item: QueueItem,
        pcm_format: AudioFormat,
        seek_position: float = 0,
        playback_speed: float = 1.0,
        raise_on_error: bool = True,
        normalization_override: VolumeNormalizationMode | None = None,
        session_id: str | None = None,
        prepared_buffer: AudioBuffer | None = None,
        exact_seek: bool = False,
        consumer_connected: Callable[[], bool] | None = None,
        seek_position_ms: int | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Get the (PCM) audio stream for a single queue item.

        Audio is always served from the AudioBuffer which stores raw decoded PCM.
        Volume normalization and other filters are applied on-the-fly when reading
        from the buffer.

        AudioSource items dispatch to ``get_audio_source_stream`` instead: they
        are realtime and bypass the buffering/normalization/filter machinery.

        :param normalization_override: Force this volume normalization mode instead of
            re-evaluating it from the (possibly just-updated) loudness measurement. Used by
            the crossfade path to keep a track's replayed intro and its body on the same mode.
        :param session_id: Queue session this stream plays in, which owns processing-detail
            updates.
        :param prepared_buffer: Existing buffer that must be used without opening a new source.
        :param exact_seek: Preserve millisecond precision instead of user-seek quantization.
        :param consumer_connected: Reports whether the consumer of this stream is still
            connected; once it reports False before the source is opened, the stream ends
            without audio and without marking the item.
        :param seek_position_ms: The position to start at in whole milliseconds, read
            exactly; takes the place of ``seek_position``.
        """
        streamdetails = queue_item.streamdetails
        assert streamdetails
        if seek_position_ms is not None:
            seek_position, exact_seek = seek_position_ms / 1000, True

        # streamdetails are cached and reused for retries; reset this before any
        # media-type-specific dispatch so AudioSource failures do not stick.
        streamdetails.stream_error = False

        if queue_item.media_type == MediaType.AUDIO_SOURCE:

            def _mark_item_unavailable() -> None:
                queue_item.available = False

            async for chunk in self.get_audio_source_stream(
                streamdetails=streamdetails,
                pcm_format=pcm_format,
                raise_on_error=raise_on_error,
                display_name=queue_item.name,
                on_no_audio=_mark_item_unavailable,
            ):
                yield chunk
            return
        filter_params: list[str] = []

        logger = self.logger.getChild("queue_item_stream")

        # the item is this stream's from here on, whichever buffer it has or gets: also
        # while the stream waits for the item's lock, for a source slot or for its first read
        claim = _ItemClaim(
            f"stream of {queue_item.name}", session_id or self._playback_session(queue_item)
        )
        buffer_user = BufferUser(claim.name)
        self._claim_item(claim, queue_item)
        try:
            if normalization_override is not None:
                # crossfade path pins the body to the intro's mode; skip hydration/re-eval that could flip it
                streamdetails.volume_normalization_mode = normalization_override
            else:
                # hydrate loudness from audio analysis (just-in-time, so that a measurement
                # completed during a previous play is picked up here). A live analyzer run
                # may have already populated streamdetails.loudness in memory — don't clobber
                # that, and don't clobber a value set upstream by the music provider.
                if streamdetails.loudness is None:
                    if analysis := await self.mass.streams.audio_analysis.get_audio_analysis(
                        streamdetails.item_id,
                        streamdetails.provider,
                        media_type=streamdetails.media_type,
                        # provider loudness wins; the builtin measurement is the per-field fallback
                        priority=LOUDNESS_PROVIDER_PRIORITY,
                    ):
                        if analysis.loudness_integrated is not None:
                            streamdetails.loudness = round(analysis.loudness_integrated, 2)
                        if (
                            analysis.loudness_album is not None
                            and streamdetails.loudness_album is None
                        ):
                            streamdetails.loudness_album = round(analysis.loudness_album, 2)

                # re-evaluate normalization mode: the background loudness analyzer may have
                # updated streamdetails.loudness since get_stream_details was called
                if streamdetails.queue_id:
                    volume_normalization_enabled = (
                        self.mass.config.get_effective_player_queue_config_value(
                            streamdetails.queue_id, CONF_VOLUME_NORMALIZATION, CONF_VALUE_ENABLED
                        )
                        != CONF_VALUE_DISABLED
                    )
                    streamdetails.volume_normalization_mode = get_normalization_mode(
                        self._get_volume_normalization_preference(streamdetails),
                        volume_normalization_enabled,
                        streamdetails,
                        self.mass.streams.source_normalizes_audio(streamdetails),
                    )

            # get or create the AudioBuffer (stores raw decoded PCM). This runs before the
            # filters are built because a source-capacity reselection can hand back another
            # provider's streamdetails, which everything below must then work with.
            if seek_position_ms is None:
                seek_position_ms = int(seek_position * 1000)
            audio_buffer: AudioBuffer | None
            try:
                if prepared_buffer is not None:
                    if streamdetails.buffer is not prepared_buffer or not prepared_buffer.is_valid(
                        seek_position_ms
                    ):
                        raise AudioError("Prepared crossfade buffer is no longer available")  # noqa: TRY301 - handled by except below
                    audio_buffer = prepared_buffer
                    buffer_user.attach(prepared_buffer)
                else:
                    audio_buffer = await self.get_audio_buffer(
                        queue_item,
                        seek_position_ms=seek_position_ms,
                        reason="streaming",
                        consumer_connected=consumer_connected,
                        user=buffer_user,
                    )
            except AudioError as err:
                streamdetails.stream_error = True
                # a prepared buffer that is gone, or a stream slot that is taken, is no failure
                # of the source
                if prepared_buffer is None and not isinstance(err, ProviderStreamLimitError):
                    self.mass.player_queues.report_source_failure(queue_item, session_id)
                if raise_on_error:
                    raise
                logger.error(
                    "AudioError while preparing queue item %s (%s): %s",
                    queue_item.name,
                    streamdetails.uri,
                    err,
                )
                return
            if audio_buffer is None:
                # the consumer left while its audio was being prepared: nothing to serve, and
                # nothing wrong with the item
                return
            streamdetails = queue_item.streamdetails
            assert streamdetails  # for type checking
            if normalization_override is not None:
                # a capacity reselection hands back freshly resolved details, so the
                # crossfade's intro/body normalization pin must be re-applied to them
                streamdetails.volume_normalization_mode = normalization_override

            # handle volume normalization
            gain_correct: float | None = None
            if streamdetails.volume_normalization_mode == VolumeNormalizationMode.DYNAMIC:
                filter_rule = (
                    f"loudnorm=I={streamdetails.target_loudness}"
                    ":TP=-2.0:LRA=10.0:offset=0.0:print_format=json"
                )
                filter_params.append(filter_rule)
            elif streamdetails.volume_normalization_mode == VolumeNormalizationMode.FIXED_GAIN:
                config_key = (
                    CONF_VOLUME_NORMALIZATION_FIXED_GAIN_TRACKS
                    if streamdetails.media_type == MediaType.TRACK
                    else CONF_VOLUME_NORMALIZATION_FIXED_GAIN_RADIO
                )
                gain_value = self.mass.streams.get_config_value(config_key, return_type=float)
                gain_correct = round(gain_value, 2)
                filter_params.append(f"volume={gain_correct}dB")
            elif (
                streamdetails.volume_normalization_mode == VolumeNormalizationMode.MEASUREMENT_ONLY
            ):
                target_loudness = (
                    float(streamdetails.target_loudness)
                    if streamdetails.target_loudness is not None
                    else 0.0
                )
                if streamdetails.prefer_album_loudness and streamdetails.loudness_album is not None:
                    gain_correct = target_loudness - float(streamdetails.loudness_album)
                elif streamdetails.loudness is not None:
                    gain_correct = target_loudness - float(streamdetails.loudness)
                else:
                    gain_correct = 0.0
                gain_correct = round(gain_correct, 2)
                filter_params.append(f"volume={gain_correct}dB")
            streamdetails.volume_normalization_gain_correct = gain_correct
            # a positive gain can push peaks past full scale; a player's DSP chain owns its limiting
            if gain_correct is not None and gain_correct > 0:
                if not self._is_dsp_active_for_queue(streamdetails.queue_id):
                    filter_params.append(
                        f"alimiter=limit={NORMALIZATION_LIMITER_CEILING_DB}dB"
                        ":level=false:asc=true:latency=true"
                    )
                    # an earlier stream of the item may have left its limiting to the DSP
                    self._limiting_left_to_dsp.pop(queue_item.queue_item_id, None)
                else:
                    self._limiting_left_to_dsp[queue_item.queue_item_id] = streamdetails

            # handle playback speed
            if playback_speed != 1.0:
                filter_params.append(f"atempo={playback_speed}")

            # handle optional fade-in
            if streamdetails.fade_in:
                filter_params.insert(0, "afade=type=in:start_time=0:duration=3")

            logger.log(
                VERBOSE_LOG_LEVEL,
                "Starting queue item stream for %s (%s)"
                " - using fade-in: %s"
                " - using volume normalization: %s"
                " - using playback speed: %s",
                queue_item.name,
                streamdetails.uri,
                streamdetails.fade_in,
                streamdetails.volume_normalization_mode,
                playback_speed,
            )

            if (
                streamdetails.queue_id
                and (
                    queue_data := self.mass.player_queues.queue_data_or_none(streamdetails.queue_id)
                )
                and (processing_session_id := session_id or queue_data.session_id)
            ):
                self.mass.streams.audio_processing.update_item_runtime(
                    queue_id=streamdetails.queue_id,
                    session_id=processing_session_id,
                    queue_item_id=queue_item.queue_item_id,
                    input_format=audio_buffer.pcm_format,
                    pcm_format=pcm_format,
                    normalization=get_normalization_details(streamdetails, gain_correct),
                    playback_speed=playback_speed,
                    alters_audio=streamdetails.fade_in,
                )
            # read from buffer with filters applied (volume normalization, speed, fade-in, etc.)
            # if no processing needed, this yields directly from the buffer
            media_stream_gen = audio_buffer.get_stream(
                output_format=pcm_format,
                seek_position_ms=seek_position_ms,
                filter_params=filter_params or None,
                exact_seek=exact_seek,
            )

            first_chunk_received = False
            bytes_received = 0
            finished = False
            start_reported = False
            next_buffer_triggered = False
            stream_started_at = asyncio.get_event_loop().time()
            try:
                async for chunk in media_stream_gen:
                    bytes_received += len(chunk)
                    if not first_chunk_received:
                        first_chunk_received = True
                        logger.log(
                            VERBOSE_LOG_LEVEL,
                            "First audio chunk received for %s (%s) after %.2f seconds",
                            queue_item.name,
                            streamdetails.uri,
                            asyncio.get_event_loop().time() - stream_started_at,
                        )
                        # the same streamdetails serve every stream of this playback (a seek,
                        # a reconnect, a crossfade intro and its body); only the first one,
                        # the one that finds no streamed seconds yet, starts the playback
                        if streamdetails.seconds_streamed is None:
                            start_reported = self._notify_provider_stream_started(streamdetails)
                    # trigger pre-buffering of the next item well before end
                    # to ensure the raw PCM is ready when the next item needs to be streamed.
                    # tracks and sound effects are finite files that fill and close immediately;
                    # live sources (radio, audio_source) open an upstream connection that would
                    # sit idle and likely time out before the player actually consumes it.
                    # For a realtime source the fill-complete signal usually prepares the next
                    # item first; this trigger covers a fill that completed before the player
                    # fetched the item.
                    if (
                        not next_buffer_triggered
                        and streamdetails.duration
                        and (bytes_received / pcm_format.pcm_sample_size + seek_position)
                        >= streamdetails.duration - 60
                        and (
                            next_item := self.mass.player_queues.get_next_item(
                                queue_item.queue_id, queue_item.queue_item_id
                            )
                        )
                        and next_item.queue_item_id != queue_item.queue_item_id
                        and next_item.media_type in (MediaType.TRACK, MediaType.SOUND_EFFECT)
                    ):
                        next_buffer_triggered = True
                        self.mass.player_queues.prepare_next_audio_buffer(
                            queue_item.queue_id, queue_item.queue_item_id
                        )
                    yield chunk
                    del chunk
                finished = True
            except AudioError as err:
                streamdetails.stream_error = True
                # revoke availability when the stream never produced any audio
                if bytes_received == 0 and not isinstance(err, ProviderStreamLimitError):
                    queue_item.available = False
                # the source failed, as opposed to the reading of the audio it delivered
                if audio_buffer.has_error and not isinstance(err, ProviderStreamLimitError):
                    self.mass.player_queues.report_source_failure(queue_item, session_id)
                if raise_on_error:
                    raise
                logger.error(
                    "AudioError while streaming queue item %s (%s): %s",
                    queue_item.name,
                    streamdetails.uri,
                    err,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                streamdetails.stream_error = True
                if raise_on_error:
                    raise
                logger.exception(
                    "Unexpected error while streaming queue item %s (%s)",
                    queue_item.name,
                    streamdetails.uri,
                )
            finally:
                seconds_streamed = bytes_received / pcm_format.pcm_sample_size
                streamdetails.seconds_streamed = seconds_streamed
                logger.log(
                    VERBOSE_LOG_LEVEL,
                    "stream %s for %s in %.2f seconds - seconds streamed/buffered: %.2f",
                    "aborted" if not finished else "finished",
                    streamdetails.uri,
                    asyncio.get_event_loop().time() - stream_started_at,
                    seconds_streamed,
                )
                self._notify_provider_streamed(
                    streamdetails, finished, seconds_streamed, start_reported
                )
                # closed here rather than by the garbage collector, so the buffer sees
                # this reader leave when the stream ends
                await media_stream_gen.aclose()
        finally:
            self._claim_item(claim, None)
            buffer_user.release()

    async def get_queue_item_stream_with_smartfade(  # noqa: C901, PLR0912
        self,
        player: PlayerProtocol,
        queue_item: QueueItem,
        pcm_format: AudioFormat,
        crossfade_mode: CrossfadeMode = CrossfadeMode.SMART_CROSSFADE,
        standard_crossfade_duration: int = 10,
        session_id: str | None = None,
        consumer_connected: Callable[[], bool] | None = None,
        start_ms: int | None = None,
        marks: ItemStreamMarks | None = None,
        player_id: str | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Return one queue item with a crossfade into the next item.

        :param player: Player consuming the stream.
        :param queue_item: Queue item to stream.
        :param pcm_format: Shared PCM format.
        :param crossfade_mode: Mode of the transition into the next item; DISABLED only
            plays the fade the item before mixed into this one.
        :param standard_crossfade_duration: Configured standard crossfade duration.
        :param session_id: Queue session that owns processing-detail updates; only a fade
            mixed in this session plays into the item.
        :param consumer_connected: Reports whether the consumer of this stream is still
            connected; once it reports False, no source is opened for the item and no
            fade into the next item is prepared.
        :param start_ms: The position in the item to go on from, for a stream that takes
            over where another stream of the item was left: it plays no fade into the
            item, reports none and stores no duration.
        :param marks: Takes the points where the fade into the item ends and where the
            held tail of the item starts.
        :param player_id: The id the stream was asked for under. The fade into the next item
            is made for the player that renders under that id by then, such as the new
            leader of a group.
        """
        queue = self.mass.player_queues.get(queue_item.queue_id)
        if not queue:
            raise RuntimeError(f"Queue {queue_item.queue_id} not found")

        streamdetails = queue_item.streamdetails
        assert streamdetails
        # Popped only when it is this item's: the mix continuation is a one-shot
        # generator, so a duplicate prefetch of the same url must not consume its
        # twin's audio - while a request for another item must not steal (and
        # close) a boundary that still belongs to the item after it. A stream that
        # goes on mid-item leaves it to the stream of the item's start.
        handover = (
            None
            if start_ms is not None
            else await self._claim_crossfade_handover(queue, queue_item, session_id)
        )
        if handover is None and start_ms is None and not streamdetails.seek_position:
            # the outgoing stream may still be building this item's fade. A seek
            # discards the fade below either way, and waiting for one would only
            # hold the response open on audio that is about to be thrown away.
            handover = await self._await_pending_crossfade(queue, queue_item, session_id)

        if handover and streamdetails.seek_position > 0:
            # don't do crossfade when seeking into track; the mix would never be
            # consumed, and an unconsumed one holds its incoming stream open
            self.logger.debug(
                "Discarding crossfade data for queue %s - seeking into track (pos=%s)",
                queue.display_name,
                streamdetails.seek_position,
            )
            await handover.close()
            handover = None
        if not handover:
            self.logger.debug(
                "No crossfade data available for queue %s (queue_item_id=%s)",
                queue.display_name,
                queue_item.queue_item_id,
            )

        self.logger.debug(
            "Start Streaming queue track: %s (%s) for queue %s on player %s"
            "- crossfade mode: %s "
            "- crossfading from previous track: %s ",
            queue_item.streamdetails.uri if queue_item.streamdetails else "Unknown URI",
            queue_item.name,
            queue.display_name,
            player.name,
            crossfade_mode,
            "true" if handover else "false",
        )
        # report the fade this item was actually faded into; the fade leaving it is
        # only known once the next item's overlap has been selected further down
        if start_ms is None:
            self._report_crossfade_mode(
                queue.queue_id,
                queue_item,
                pcm_format,
                handover.crossfade_mode if handover else CrossfadeMode.DISABLED,
                session_id,
                # only radio carries an overlay outside flow mode, and radio never takes this path
                overlay_enabled=False,
            )

        # Passes chunks straight through until the source has delivered the whole
        # item (the hold target is zero until buffer EOF); from that moment it
        # collects the item's last window once, as the boundary's fade material.
        tail_window = bytearray()
        bytes_written = 0
        # calculate crossfade buffer size (the ceiling; a slow source's boundary
        # carries whatever its buffer held at EOF, which can be less)
        tail_overlap = (
            streamdetails.tail_overlap if crossfade_mode == CrossfadeMode.VOICE_OVER else None
        )
        crossfade_buffer_duration: float
        if crossfade_mode == CrossfadeMode.DISABLED:
            crossfade_buffer_duration = 0
        elif tail_overlap is not None:
            # a declared overlap is held back exactly
            crossfade_buffer_duration = tail_overlap.duration
            if crossfade_buffer_duration < MIN_VOICE_OVER_DURATION:
                crossfade_buffer_duration = 0
        else:
            crossfade_buffer_duration = (
                SMART_CROSSFADE_DURATION
                if crossfade_mode == CrossfadeMode.SMART_CROSSFADE
                else standard_crossfade_duration
            )
            crossfade_buffer_duration = min(
                crossfade_buffer_duration,
                int(streamdetails.duration / 2)
                if streamdetails.duration
                else crossfade_buffer_duration,
            )
            # skip crossfade if buffer would be too small to be meaningful
            if crossfade_buffer_duration < MIN_CROSSFADE_DURATION:
                crossfade_buffer_duration = 0
        # Ensure crossfade buffer size is aligned to frame boundaries
        # Frame size = bytes_per_sample * channels
        bytes_per_sample = pcm_format.bit_depth // 8
        frame_size = bytes_per_sample * pcm_format.channels
        crossfade_buffer_size = int(pcm_format.pcm_sample_size * crossfade_buffer_duration)
        # Round down to nearest frame boundary
        crossfade_buffer_size = (crossfade_buffer_size // frame_size) * frame_size
        fade_out_data: bytes | None = None
        uncredited_tail_bytes = 0
        # a declared overlap names the item it plays into, so its handoff is claimed
        # before the body streams: a player that fetches that item's url early then
        # waits for the mix (the clip bursts, so it lands within seconds) instead of
        # playing the intro itself
        handoff: asyncio.Event | None = None
        claimed_for: str | None = None
        if tail_overlap is not None and crossfade_buffer_size:
            handoff = asyncio.Event()
            claimed_for = tail_overlap.next_queue_item_id
            self._crossfade_pending[queue.queue_id] = (claimed_for, handoff)

        # a crossfade moves the position too, but only a seek of the request resumes the item
        resumed = handover is None and bool(streamdetails.seek_position)
        # pin the body to DYNAMIC when the intro was baked DYNAMIC,
        # else a late measurement flips it and causes a volume jump
        norm_override: VolumeNormalizationMode | None = None
        if handover and handover.normalization_mode == VolumeNormalizationMode.DYNAMIC:
            norm_override = VolumeNormalizationMode.DYNAMIC

        exact_buffer_seek = handover is not None
        if handover:
            # reported media-time (TRIM + CF) is decoupled from the raw buffer seek below (X)
            streamdetails.seek_position = handover.elapsed_time_offset
            # continue the boundary mix live where the outgoing stream stopped
            # consuming it (the POST portion, this item's blended intro)
            if (mix := handover.stream) is not None:
                try:
                    if handover.pcm_format != pcm_format:
                        # the format changed across the boundary: resample the live mix
                        async for _chunk in resample_pcm_audio(
                            mix, handover.pcm_format, pcm_format
                        ):
                            yield _chunk
                            bytes_written += len(_chunk)
                    else:
                        async for _chunk in mix:
                            yield _chunk
                            bytes_written += len(_chunk)
                finally:
                    # the wrapper's own finally only runs once it has started: a
                    # failure (or abandonment) before its first pull would strand
                    # the raw mix behind it, so release the whole handover
                    await handover.close()
            # skip past the source media the mix consumed (final now it is drained)
            discard_position = handover.fade_in_media_duration
            handover = None
        else:
            discard_position = float(streamdetails.seek_position)
        if start_ms is not None:
            discard_position, exact_buffer_seek = start_ms / 1000, True
        elif marks is not None:
            # the position the buffer cuts the item's own audio at
            marks.lead_in_ended(
                bytes_written,
                read_position_ms(int(discard_position * 1000), exact_buffer_seek),
                norm_override,
            )
        # a repeat of this item loads its details again while this pass still streams
        start_position = streamdetails.seek_position

        total_chunks_received = 0
        # the buffer this item plays from, as of its first chunk: a stop detaches it from
        # the streamdetails before it releases it, and the duration writeback must see that
        source_buffer: AudioBuffer | None = None
        playback_speed = cast("float", queue_item.extra_attributes.get("playback_speed", 1.0))
        item_stream = self.get_queue_item_stream(
            queue_item,
            pcm_format,
            seek_position=discard_position,
            playback_speed=playback_speed,
            normalization_override=norm_override,
            session_id=session_id,
            exact_seek=exact_buffer_seek,
            consumer_connected=consumer_connected,
            seek_position_ms=start_ms,
        )
        try:
            async for chunk in item_stream:
                total_chunks_received += 1
                if total_chunks_received == 1 and queue_item.streamdetails:
                    source_buffer = queue_item.streamdetails.buffer
                tail_window.extend(chunk)
                del chunk
                hold_target = tail_hold_target(queue_item, crossfade_buffer_size, frame_size)
                if len(tail_window) <= hold_target:
                    await asyncio.sleep(0)
                    continue
                # yield everything above the window, in whole frames, so the window is
                # cut at exactly its size however the audio came in; a slice can run
                # short of a whole second, so credit what is actually yielded - a
                # nominal full-second credit inflates the play log and the reported
                # duration
                excess = (len(tail_window) - hold_target) // frame_size * frame_size
                while excess > 0:
                    pcm_slice = bytes(tail_window[: min(excess, pcm_format.pcm_sample_size)])
                    yield pcm_slice
                    bytes_written += len(pcm_slice)
                    excess -= len(pcm_slice)
                    del tail_window[: len(pcm_slice)]
                    await asyncio.sleep(0)

            if consumer_connected is not None and not consumer_connected():
                # the boundary work below loads the next item and claims its fade on behalf of
                # this stream, and the bookkeeping after it would write the empty stream back
                # as the item's duration: neither is for a stream that lost its consumer
                self._release_handoff(queue.queue_id, handoff)
                return

            #### HANDLE END OF TRACK
            if marks is not None:
                marks.source_read_out(bytes_written)

            # get next track for crossfade; without a fade out of this item, the next
            # item's own request loads it
            crossfade_start_time = asyncio.get_event_loop().time()
            next_queue_item: QueueItem | None = None
            if crossfade_mode != CrossfadeMode.DISABLED:
                try:
                    self.logger.debug(
                        "Preloading NEXT track for crossfade for queue %s", queue.display_name
                    )
                    next_queue_item = await self.mass.player_queues.load_next_queue_item(
                        queue.queue_id, queue_item.queue_item_id
                    )
                    # set index_in_buffer to prevent our next track is overwritten while
                    # preloading
                    if next_queue_item.streamdetails is None:
                        raise InvalidDataError(
                            f"No streamdetails for next queue item {next_queue_item.queue_item_id}"
                        )
                    self.mass.player_queues.fading_into(
                        queue.queue_id, next_queue_item.queue_item_id
                    )
                except QueueEmpty:
                    # end of queue reached, no next item
                    next_queue_item = None
                except MusicAssistantError as err:
                    # the held tail plays out plainly; the next item's own request loads it
                    self.logger.warning(
                        "Not fading into the next item on queue %s, it could not be loaded: %s",
                        queue.display_name,
                        err,
                    )
                    next_queue_item = None
        except BaseException:
            # the stream ends before its boundary: nothing will be mixed for a waiter
            self._release_handoff(queue.queue_id, handoff)
            # and the item's buffer sees its reader leave right away
            await item_stream.aclose()
            raise

        crossfade_allowed = False
        transition_mode = CrossfadeMode.DISABLED
        fade_in_buffer_duration = 0.0
        fade_in_playback_speed = 1.0
        # a fade needs enough of the outgoing track to overlap with; a holdback that
        # armed late (or not at all) leaves less than that
        min_fade_out_size = int(
            pcm_format.pcm_sample_size
            * (
                MIN_VOICE_OVER_DURATION
                if crossfade_mode == CrossfadeMode.VOICE_OVER
                else MIN_CROSSFADE_DURATION
            )
        )
        # Claim the handoff the moment the next item is known, before the awaits that
        # size the fade: the speaker can ask for that item's url during them, and a
        # marker registered afterwards would arrive too late to be waited for.
        if next_queue_item is None or next_queue_item.queue_item_id != claimed_for:
            # no next item after all, or not the one a declared overlap named up front
            self._release_handoff(queue.queue_id, handoff)
            handoff = None
        if next_queue_item is not None and handoff is None:
            handoff = asyncio.Event()
            self._crossfade_pending[queue.queue_id] = (
                next_queue_item.queue_item_id,
                handoff,
            )
        try:
            if (
                len(tail_window) >= min_fade_out_size
                and next_queue_item
                and next_queue_item.streamdetails
            ):
                fade_in_playback_speed = cast(
                    "float", next_queue_item.extra_attributes.get("playback_speed", 1.0)
                )
                # the next item plays on the player that renders by now
                renderer = (
                    self.mass.players.get_output_protocol(player_id) if player_id else None
                ) or player
                next_pcm = await self.select_pcm_format(
                    player=renderer,
                    streamdetails=next_queue_item.streamdetails,
                    crossfade_enabled=True,
                )
                crossfade_allowed = self.crossfade_allowed(
                    queue_item,
                    crossfade_mode=crossfade_mode,
                    protocol_id=renderer.protocol_id,
                    flow_mode=False,
                    next_queue_item=next_queue_item,
                    sample_rate=pcm_format.sample_rate,
                    next_sample_rate=next_pcm.sample_rate,
                )
                if crossfade_allowed:
                    # the incoming track's audio may still be on its way: make sure it is
                    # being prepared, and play the tail out plainly meanwhile. A pause here
                    # costs the player its lead, a shorter tail only costs the fade some
                    # of its window.
                    preparation = self.mass.player_queues.prepare_next_audio_buffer(
                        queue.queue_id, queue_item.queue_item_id
                    )
                    played_out = 0
                    async with aclosing(
                        self._play_tail_out(tail_window, pcm_format, next_queue_item, preparation)
                    ) as tail_play_out:
                        async for pcm_slice in tail_play_out:
                            yield pcm_slice
                            played_out += len(pcm_slice)
                            bytes_written += len(pcm_slice)
                    del tail_window[:played_out]
                    transition_mode, fade_in_buffer_duration = self._select_buffered_crossfade(
                        next_queue_item.streamdetails,
                        crossfade_mode,
                        standard_crossfade_duration,
                        fade_out_seconds=len(tail_window) / pcm_format.pcm_sample_size,
                        playback_speed=fade_in_playback_speed,
                    )
                    crossfade_allowed = transition_mode != CrossfadeMode.DISABLED
            if not crossfade_allowed:
                # no crossfade enabled/allowed, just yield the buffer last part
                bytes_written += len(tail_window)
                for pcm_slice in iter_pcm_slices(bytes(tail_window), pcm_format, 1000):
                    yield pcm_slice
                    await asyncio.sleep(0)
            else:
                assert next_queue_item is not None
                assert next_queue_item.streamdetails is not None
                assert next_queue_item.streamdetails.buffer is not None
                fade_in_audio_buffer = cast("AudioBuffer", next_queue_item.streamdetails.buffer)
                # the remaining buffer is the fade-out tail of the current track
                fade_out_data = bytes(tail_window)
                tail_window = bytearray()
                fade_in_buffer_size = int(pcm_format.pcm_sample_size * fade_in_buffer_duration)
                fade_in_buffer_size = (fade_in_buffer_size // frame_size) * frame_size
                # initialized before the try block — the except handler reads it
                first_part_written = 0
                try:
                    smart_fade = await self.smart_fades_mixer.build(
                        fade_in_streamdetails=next_queue_item.streamdetails,
                        fade_out_streamdetails=streamdetails,
                        pcm_format=pcm_format,
                        standard_crossfade_duration=standard_crossfade_duration,
                        mode=transition_mode,
                        fade_out_data=fade_out_data,
                        fade_in_bytes_len=fade_in_buffer_size,
                    )
                    # the mixer degrades to a standard fade when the smart one cannot be planned
                    applied_mode = (
                        CrossfadeMode.STANDARD_CROSSFADE
                        if isinstance(smart_fade, StandardCrossFade)
                        else transition_mode
                    )
                    crossfade_timing = smart_fade.timing_info
                    next_handover = CrossfadeHandover(
                        stream=None,
                        fade_in_media_duration=0.0,
                        pcm_format=pcm_format,
                        queue_item_id=next_queue_item.queue_item_id,
                        crossfade_mode=applied_mode,
                        elapsed_time_offset=(
                            crossfade_timing.fadein_trimmed_duration
                            + crossfade_timing.crossfade_duration
                        )
                        * fade_in_playback_speed,
                        normalization_mode=next_queue_item.streamdetails.volume_normalization_mode,
                        session_id=session_id,
                    )

                    _next_item = next_queue_item

                    # wrap the next track's stream in a counting generator that caps at
                    # the resident fade-in size and records on the handover how much of
                    # the next item the mix consumed (final once the mix is exhausted)
                    async def _limited_fade_in() -> AsyncGenerator[bytes]:
                        fade_in_bytes_consumed = 0
                        fade_in_stream = self.get_queue_item_stream(
                            _next_item,
                            pcm_format,
                            playback_speed=fade_in_playback_speed,
                            session_id=session_id,
                            prepared_buffer=fade_in_audio_buffer,
                        )
                        async with aclosing(fade_in_stream):
                            async for chunk in fade_in_stream:
                                remaining = fade_in_buffer_size - fade_in_bytes_consumed
                                if remaining <= 0:
                                    break
                                take = chunk[:remaining] if len(chunk) >= remaining else chunk
                                fade_in_bytes_consumed += len(take)
                                next_handover.fade_in_media_duration = (
                                    fade_in_bytes_consumed / pcm_format.pcm_sample_size
                                ) * fade_in_playback_speed
                                yield take
                                if len(chunk) >= remaining:
                                    break

                    # Split mix output at end-of-overlap: PRE+CF to this stream, POST is
                    # handed over live to the next item's request.
                    fadeout_share_bytes = int(
                        (
                            crossfade_timing.pre_crossfade_duration
                            + crossfade_timing.crossfade_duration
                        )
                        * pcm_format.pcm_sample_size
                    )
                    fadeout_share_bytes = (fadeout_share_bytes // frame_size) * frame_size
                    fade_in_part = _limited_fade_in()
                    mix_stream = self.smart_fades_mixer.mix(
                        smart_fade,
                        fade_in_part=fade_in_part,
                        fade_out_part=fade_out_data,
                        pcm_format=pcm_format,
                    )
                    # consumed only up to this stream's share: the live remainder is
                    # handed over, so it is closed here solely when never published
                    published = False
                    try:
                        split_leftover = b""
                        async for mix_chunk in mix_stream:
                            remaining = fadeout_share_bytes - first_part_written
                            if len(mix_chunk) < remaining:
                                yield mix_chunk
                                first_part_written += len(mix_chunk)
                                bytes_written += len(mix_chunk)
                                continue
                            if remaining:
                                yield mix_chunk[:remaining]
                                first_part_written += remaining
                                bytes_written += remaining
                            split_leftover = mix_chunk[remaining:]
                            break
                        # tail consumed by the mix but not credited to bytes_written
                        uncredited_tail_bytes = len(fade_out_data) - first_part_written
                        self._report_crossfade_mode(
                            queue.queue_id,
                            queue_item,
                            pcm_format,
                            applied_mode,
                            session_id,
                            overlay_enabled=False,
                        )
                        if stale := self._crossfade_handover.pop(queue_item.queue_id, None):
                            # a boundary nothing consumed (a skip landed in between)
                            await stale.close()
                        pending = self._crossfade_pending.get(queue.queue_id)
                        if pending is None or pending[1] is not handoff:
                            # the queue was cleared (or moved on) while the mix was
                            # being consumed: publishing now would resurrect a
                            # continuation nothing owns. Nothing below this check
                            # may await, or a cleanup landing in that window is
                            # overridden by the publish.
                            raise AudioError("the boundary was cleared during its mix")
                        # starting the fade-in stream can settle the next item's
                        # normalization mode: record what the intro was actually
                        # rendered with, or the pinned body jumps in volume
                        next_handover.normalization_mode = (
                            next_queue_item.streamdetails.volume_normalization_mode
                        )
                        next_handover.stream = _continue_mix(split_leftover, mix_stream)
                        next_handover.source = mix_stream
                        self._crossfade_handover[queue_item.queue_id] = next_handover
                        published = True
                    finally:
                        if not published:
                            await mix_stream.aclose()
                            # the mixer is done with it, so the next item's buffer sees
                            # this reader leave right away
                            await fade_in_part.aclose()
                    self.logger.debug(
                        "Boundary shipped: mode=%s pre=%.2fs cf=%.2fs post=%.2fs "
                        "trimmed_in=%.2fs tail_held=%.2fs to_this_item=%.2fs to_next_item=%.2fs",
                        applied_mode.value,
                        crossfade_timing.pre_crossfade_duration,
                        crossfade_timing.crossfade_duration,
                        crossfade_timing.post_crossfade_duration,
                        crossfade_timing.fadein_trimmed_duration,
                        len(fade_out_data) / pcm_format.pcm_sample_size,
                        first_part_written / pcm_format.pcm_sample_size,
                        crossfade_timing.post_crossfade_duration,
                    )
                    # the tail play-out and the mix's pre-fade plus overlap are pulled at
                    # playback pace inside this interval: it is mostly audio played, not work
                    crossfade_elapsed = asyncio.get_event_loop().time() - crossfade_start_time
                    self.logger.debug(
                        "Stored crossfade data for queue %s"
                        " - next queue_item_id: %s (%.1fs after the outgoing source ended)",
                        queue.display_name,
                        next_queue_item.queue_item_id,
                        crossfade_elapsed,
                    )
                except Exception as err:
                    if first_part_written:
                        # partial mix already played — concat'd fade_out_data would duplicate audio
                        raise
                    # crossfade failed, fall back to just yielding the fade_out_data
                    self.logger.warning(
                        "Crossfade failed for queue %s: %s",
                        queue.display_name,
                        err,
                    )
                    next_queue_item = None
                    for pcm_slice in iter_pcm_slices(fade_out_data, pcm_format, 1000):
                        yield pcm_slice
                        await asyncio.sleep(0)
                    bytes_written += len(fade_out_data)
                    del fade_out_data
        finally:
            # a waiter must be released whichever way this went: the fade landed, it
            # was never allowed, the mixer fell back, or the stream was torn down
            self._release_handoff(queue.queue_id, handoff)
        # make sure the buffer gets cleaned up
        del tail_window
        # a capacity reselection inside the stream replaces the queue item's details,
        # so rebind before the writebacks land on an orphaned object
        streamdetails = queue_item.streamdetails or streamdetails
        # update duration details based on the actual pcm data we sent
        # this also accounts for crossfade and silence stripping
        seconds_streamed = bytes_written / pcm_format.pcm_sample_size
        streamdetails.seconds_streamed = seconds_streamed
        # an externally aborted source ends in a clean EOF mid-track, so the
        # streamed length must not be written back as the item's duration
        source_buffer = source_buffer or streamdetails.buffer
        if start_ms is None and (source_buffer is None or not source_buffer.cancelled):
            uncredited_tail_seconds = uncredited_tail_bytes / pcm_format.pcm_sample_size
            # streamdetails.duration is in media-time; seconds_streamed is stream-time
            # (post-atempo), so we scale by playback_speed to recover media-time.
            written_seconds = (
                start_position + (seconds_streamed + uncredited_tail_seconds) * playback_speed
            )
            _store_measured_duration(
                streamdetails,
                written_seconds,
                queue_item=queue_item,
                resumed=resumed,
            )
        self.logger.debug(
            "Finished Streaming queue track: %s (%s) on queue %s "
            "- crossfade data prepared for next track: %s",
            streamdetails.uri,
            queue_item.name,
            queue.display_name,
            (
                next_queue_item.name
                if next_queue_item and queue_item.queue_id in self._crossfade_handover
                else "N/A"
            ),
        )

    async def get_queue_flow_stream(  # noqa: C901, PLR0912
        self,
        queue: PlayerQueue,
        start_queue_item: QueueItem,
        pcm_format: AudioFormat,
        session_id: str | None = None,
        protocol_player: PlayerProtocol | None = None,
        consumer_connected: Callable[[], bool] | None = None,
        flow_restart: Callable[[StreamDetails], Awaitable[bool]] | None = None,
        restart_bit_depth: int | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Get a flow stream of all tracks in the queue as raw PCM audio.

        yields chunks of exactly 1 second of audio in the given pcm_format.

        :param queue: Queue being streamed.
        :param start_queue_item: First queue item in the flow stream.
        :param pcm_format: Shared PCM format for the complete flow stream.
        :param session_id: Queue session that owns processing-detail updates.
        :param protocol_player: The protocol actually consuming the flow stream.
            Must be the same protocol that was used to select ``pcm_format`` so
            restart decisions are made against the correct supported sample rates
            and flow mode configuration. Falls back to the protocol that renders for the
            queue's player when omitted.
        :param consumer_connected: Reports whether the consumer of this stream is still
            connected; once it reports False, the stream ends before its next item and
            does not report the queue completed.
        :param flow_restart: Returns whether the stream restarts for an item, for a consumer
            that picks the rate of its flow streams itself (such as a group that serves
            several players with one stream). It takes the place of the sample rate check.
        :param restart_bit_depth: Bit depth the consumer gets the flow in, when it takes
            more: in the flow modes that restart for a sample rate, an item with more bits
            restarts the flow.
        """
        # ruff: noqa: PLR0915
        assert pcm_format.content_type.is_pcm()
        queue_track = None
        last_fadeout_part: bytes = b""
        last_streamdetails: StreamDetails | None = None
        last_queue_track: QueueItem | None = None
        last_play_log_entry: PlayLogEntry | None = None
        # Snapshot the queue's current session_id. PlayerQueues rotates this on
        # every new stream session, so if a newer producer takes over the queue
        # (rapid track switch, sync-group reform, dynamic leader handoff) the
        # snapshot will no longer match and we exit cleanly on the next yield or
        # playlog append — preventing two producers from writing to the same
        # pq_data.flow_mode_stream_log.
        pq_data = self.mass.player_queues.queue_data(queue.queue_id)
        flow_session_id = session_id or pq_data.session_id
        if flow_session_id is None or pq_data.session_id != flow_session_id:
            self.logger.debug(
                "Ignoring stale flow stream for queue %s (session %s, active %s)",
                queue.display_name,
                flow_session_id,
                pq_data.session_id,
            )
            return
        queue.flow_mode = True

        def _consumer_left() -> bool:
            """Return True once the consumer of this stream has disconnected."""
            if consumer_connected is None or consumer_connected():
                return False
            self.logger.debug(
                "Flow stream for queue %s lost its consumer - exiting", queue.display_name
            )
            return True

        # without a consumer, leave the session's play log to the producers still playing it
        if _consumer_left():
            return
        # A session can also be handed a second producer, which the session check does not
        # catch: players such as DLNA renderers sometimes open the same flow url twice to
        # probe the audio. Append to the list published here rather than to whatever the
        # queue currently holds, so the entries of a producer that has since been replaced
        # end up in a list nobody reads instead of interleaving with the live one's.
        flow_log: list[PlayLogEntry] = []
        pq_data.flow_mode_stream_log = flow_log
        if not start_queue_item:
            # this can happen in some (edge case) race conditions
            return
        pcm_sample_size = pcm_format.pcm_sample_size
        if start_queue_item.media_type != MediaType.TRACK:
            # no crossfade on non-tracks
            crossfade_mode = CrossfadeMode.DISABLED
            standard_crossfade_duration = 0
        else:
            crossfade_mode = self.mass.streams.get_crossfade_mode(queue)
            # crossfade duration is a global (queue controller) setting; fallback matches
            # CONF_ENTRY_CROSSFADE_DURATION's default
            standard_crossfade_duration = self.mass.config.get_raw_core_config_value(
                CONF_PLAYER_QUEUES, CONF_CROSSFADE_DURATION, 8
            )
        flow_mode_sample_rate_conf, flow_supported_sample_rates = self._flow_restart_context(
            queue.queue_id, protocol_player
        )
        # note: get_crossfade_mode() already falls back to standard when smart fades aren't
        # available (no analysis provider / minimal buffer), so crossfade_mode is safe to use.
        self.logger.info(
            "Start Queue Flow stream for Queue %s - crossfade: %s %s",
            queue.display_name,
            crossfade_mode,
            f"({standard_crossfade_duration}s)"
            if crossfade_mode == CrossfadeMode.STANDARD_CROSSFADE
            else "",
        )
        total_chunks_received = 0

        def _superseded() -> bool:
            """Return True if a newer stream session has taken over this queue."""
            return pq_data.session_id != flow_session_id

        queue_exhausted = False
        incoming_prefetcher = _IncomingFadePrefetcher(self, pcm_format, flow_session_id)
        # this stream's claim on the track it selected, which no other stream can take away
        flow_claim = _ItemClaim(f"flow stream of {queue.display_name}", flow_session_id)
        try:
            while True:
                # bail out early if a newer producer has taken over this queue,
                # so we don't append another entry to a stream log we no longer own
                if _superseded():
                    self.logger.debug(
                        "Flow stream for queue %s superseded (session %s -> %s) "
                        "- exiting before next track",
                        queue.display_name,
                        flow_session_id,
                        pq_data.session_id,
                    )
                    return
                # a consumer that left is only noticed when audio is written to it, which never
                # happens while items produce no audio: end here, without walking the rest of
                # the queue or reporting it completed
                if _consumer_left():
                    return
                # get (next) queue item to stream
                if queue_track is None:
                    queue_track = start_queue_item
                else:
                    try:
                        queue_track = await self.mass.player_queues.load_next_queue_item(
                            queue.queue_id, queue_track.queue_item_id
                        )
                    except QueueEmpty:
                        queue_exhausted = True
                        break
                    # the consumer may have left while the next item was loading
                    if _consumer_left():
                        return
                # the track is this stream's from here on, whether or not it is prepared
                # yet, and while the fade into it is still being built
                self._claim_item(flow_claim, queue_track)

                consumer_restarts = (
                    await flow_restart(queue_track.streamdetails)
                    if flow_restart is not None
                    and queue_track.streamdetails is not None
                    and queue_track is not start_queue_item
                    else None
                )
                if self._flow_stream_needs_restart(
                    queue_track,
                    pcm_format,
                    flow_supported_sample_rates,
                    flow_mode_sample_rate_conf,
                    is_first_track=queue_track is start_queue_item,
                    consumer_restarts=consumer_restarts,
                    restart_bit_depth=restart_bit_depth,
                ):
                    break

                if queue_track.streamdetails is None:
                    self.logger.error(
                        "No StreamDetails for queue item %s (%s) on queue %s - skipping track",
                        queue_track.queue_item_id,
                        queue_track.name,
                        queue.display_name,
                    )
                    continue
                # re-read the effective crossfade settings so a change applies at the
                # next track transition instead of the next stream session; a realtime
                # source still gets its fade decided from what its boundary can
                # actually deliver (see _select_buffered_crossfade)
                if queue_track.media_type != MediaType.TRACK:
                    item_crossfade_mode = CrossfadeMode.DISABLED
                else:
                    item_crossfade_mode = self.mass.streams.get_crossfade_mode(queue)
                    standard_crossfade_duration = self.mass.config.get_raw_core_config_value(
                        CONF_PLAYER_QUEUES, CONF_CROSSFADE_DURATION, 8
                    )
                # the item before fades into this one as the queue is set; a declared
                # overlap only concerns this item's own tail, into the item after it
                incoming_mode = item_crossfade_mode
                tail_overlap = queue_track.streamdetails.tail_overlap
                if tail_overlap is not None:
                    item_crossfade_mode = CrossfadeMode.VOICE_OVER
                if item_crossfade_mode not in (crossfade_mode, CrossfadeMode.VOICE_OVER):
                    self.logger.debug(
                        "Crossfade mode for queue %s changed mid-session: %s -> %s",
                        queue.display_name,
                        crossfade_mode,
                        item_crossfade_mode,
                    )
                    crossfade_mode = item_crossfade_mode
                self.logger.debug(
                    "Start Streaming queue track: %s (%s) for queue %s",
                    queue_track.streamdetails.uri,
                    queue_track.name,
                    queue.display_name,
                )
                # last chance to bail before mutating the stream log: a newer producer
                # may have taken over while we were awaiting load_next_queue_item
                if _superseded():
                    self.logger.debug(
                        "Flow stream for queue %s superseded - exiting before playlog append",
                        queue.display_name,
                    )
                    return
                track_playback_speed = cast(
                    "float", queue_track.extra_attributes.get("playback_speed", 1.0)
                )
                # calculate crossfade buffer size: the ceiling for this item's holdback
                crossfade_buffer_duration: float
                if tail_overlap is not None:
                    # a declared overlap is held back exactly
                    crossfade_buffer_duration = tail_overlap.duration
                    if crossfade_buffer_duration < MIN_VOICE_OVER_DURATION:
                        crossfade_buffer_duration = 0
                else:
                    crossfade_buffer_duration = (
                        SMART_CROSSFADE_DURATION
                        if item_crossfade_mode == CrossfadeMode.SMART_CROSSFADE
                        else standard_crossfade_duration
                    )
                    crossfade_buffer_duration = min(
                        crossfade_buffer_duration,
                        int(queue_track.streamdetails.duration / 2)
                        if queue_track.streamdetails.duration
                        else crossfade_buffer_duration,
                    )
                    # skip crossfade if buffer would be too small to be meaningful
                    if crossfade_buffer_duration < MIN_CROSSFADE_DURATION:
                        crossfade_buffer_duration = 0
                # Ensure crossfade buffer size is aligned to frame boundaries
                # Frame size = bytes_per_sample * channels
                bytes_per_sample = pcm_format.bit_depth // 8
                frame_size = bytes_per_sample * pcm_format.channels
                crossfade_buffer_size = int(pcm_format.pcm_sample_size * crossfade_buffer_duration)
                # Round down to nearest frame boundary
                crossfade_buffer_size = (crossfade_buffer_size // frame_size) * frame_size

                # raw_seek_position feeds the PCM buffer; streamdetails.seek_position
                # (overwritten below) only drives reported elapsed time.
                raw_seek_position = queue_track.streamdetails.seek_position
                # Build eagerly so seek_position is set before PlayLogEntry is appended —
                # consumer-paced mix() would otherwise let the queue briefly report 0.
                crossfade_smart_fade: SmartFade | None = None
                collect_resident = 0.0
                incoming_crossfade_size = crossfade_buffer_size
                incoming_audio_buffer: AudioBuffer | None = None
                build_seconds = 0.0
                transition_mode = CrossfadeMode.DISABLED
                applied_mode = CrossfadeMode.DISABLED
                outgoing_queue_track = last_queue_track
                if last_fadeout_part and last_streamdetails:
                    incoming_duration = 0.0
                    # a tail overlap the outgoing item declared plays into the item it was
                    # planned against, whatever the queue's crossfade setting
                    requested_mode = incoming_mode
                    if (declared := last_streamdetails.tail_overlap) is not None:
                        requested_mode = (
                            CrossfadeMode.VOICE_OVER
                            if queue_track.queue_item_id == declared.next_queue_item_id
                            else CrossfadeMode.DISABLED
                        )
                    if requested_mode == CrossfadeMode.VOICE_OVER or (
                        crossfade_buffer_size > 0 and requested_mode != CrossfadeMode.DISABLED
                    ):
                        # the incoming track's audio may still be on its way: make sure it
                        # is being prepared, and play the tail out plainly meanwhile. A
                        # pause here costs the player its lead, a shorter tail only costs
                        # the fade some of its window.
                        preparation = (
                            self.mass.player_queues.prepare_next_audio_buffer(
                                queue.queue_id, last_queue_track.queue_item_id
                            )
                            if last_queue_track is not None
                            else None
                        )
                        played_out = 0
                        async with aclosing(
                            self._play_tail_out(
                                last_fadeout_part, pcm_format, queue_track, preparation
                            )
                        ) as tail_play_out:
                            async for pcm_slice in tail_play_out:
                                if _superseded():
                                    return
                                yield pcm_slice
                                played_out += len(pcm_slice)
                        last_fadeout_part = last_fadeout_part[played_out:]
                        transition_mode, incoming_duration = self._select_buffered_crossfade(
                            queue_track.streamdetails,
                            requested_mode,
                            standard_crossfade_duration,
                            fade_out_seconds=len(last_fadeout_part) / pcm_sample_size,
                            playback_speed=track_playback_speed,
                        )
                    if transition_mode == CrossfadeMode.DISABLED:
                        # nothing to fade into: flush the held-back tail of the previous track
                        for pcm_slice in iter_pcm_slices(last_fadeout_part, pcm_format, 1000):
                            yield pcm_slice
                            await asyncio.sleep(0)
                        last_fadeout_part = b""
                        last_streamdetails = None
                        last_play_log_entry = None
                        last_queue_track = None
                    else:
                        assert queue_track.streamdetails.buffer is not None
                        incoming_audio_buffer = cast(
                            "AudioBuffer", queue_track.streamdetails.buffer
                        )
                        incoming_crossfade_size = int(
                            pcm_format.pcm_sample_size * incoming_duration
                        )
                        incoming_crossfade_size = (
                            incoming_crossfade_size // frame_size
                        ) * frame_size
                        collect_resident = incoming_audio_buffer.duration_available
                        applied_mode = transition_mode
                        build_started = asyncio.get_event_loop().time()
                        crossfade_smart_fade = await self.smart_fades_mixer.build(
                            fade_in_streamdetails=queue_track.streamdetails,
                            fade_out_streamdetails=last_streamdetails,
                            pcm_format=pcm_format,
                            standard_crossfade_duration=standard_crossfade_duration,
                            mode=transition_mode,
                            fade_out_data=last_fadeout_part,
                            fade_in_bytes_len=incoming_crossfade_size,
                        )
                        build_seconds = asyncio.get_event_loop().time() - build_started
                        timing_info = crossfade_smart_fade.timing_info
                        if isinstance(crossfade_smart_fade, StandardCrossFade):
                            # the mixer degrades to a standard fade when the smart one
                            # cannot be planned, so that is what will really be applied
                            applied_mode = CrossfadeMode.STANDARD_CROSSFADE
                            # A standard fade blends its overlap and passes everything after it
                            # through untouched, so only the overlap has to be in hand before
                            # the transition can start. Holding back the rest buys nothing and
                            # keeps the player waiting - a smart fade does need its full window,
                            # which is only chosen when the analysis it needs is already there.
                            blended_seconds = (
                                timing_info.fadein_trimmed_duration + timing_info.crossfade_duration
                            )
                            blended_size = int(pcm_format.pcm_sample_size * blended_seconds)
                            incoming_crossfade_size = min(
                                incoming_crossfade_size,
                                (blended_size // frame_size) * frame_size,
                            )
                        queue_track.streamdetails.seek_position = (
                            raw_seek_position
                            + (timing_info.fadein_trimmed_duration + timing_info.crossfade_duration)
                            * track_playback_speed
                        )
                # no fade is credited to this track until one is really rendered below
                self._report_crossfade_mode(
                    queue.queue_id,
                    queue_track,
                    pcm_format,
                    CrossfadeMode.DISABLED,
                    flow_session_id,
                    overlay_enabled=overlay_active(queue),
                )
                # append to play log so the queue controller can work out which track is playing
                play_log_entry = PlayLogEntry(
                    queue_track.queue_item_id,
                    seek_position=queue_track.streamdetails.seek_position,
                )
                flow_log.append(play_log_entry)

                bytes_written = 0
                crossfade_buffer = bytearray()
                first_chunk_received = False
                # the buffer this item plays from, as of its first chunk: a stop detaches it
                # from the streamdetails before it releases it, which the duration writeback
                # must see
                source_buffer: AudioBuffer | None = None
                holding_back = item_crossfade_mode != CrossfadeMode.DISABLED

                item_stream = await incoming_prefetcher.take(queue_track, int(raw_seek_position))
                prefetched_size = incoming_prefetcher.collected_at_handover if item_stream else 0
                if item_stream is None:
                    item_stream = self.get_queue_item_stream(
                        queue_track,
                        pcm_format=pcm_format,
                        seek_position=int(raw_seek_position),
                        playback_speed=cast(
                            "float", queue_track.extra_attributes.get("playback_speed", 1.0)
                        ),
                        raise_on_error=False,
                        session_id=flow_session_id,
                        prepared_buffer=incoming_audio_buffer,
                    )

                # closing here releases the decoders on an early exit,
                # instead of leaving them to the garbage collector
                async with aclosing(item_stream):
                    async for chunk in item_stream:
                        # if a newer producer has taken over this queue, stop sending
                        # audio and exit cleanly before the outer-loop end-of-track
                        # bookkeeping mutates seconds_streamed / duration on the log
                        if _superseded():
                            self.logger.debug(
                                "Flow stream for queue %s superseded - stopping chunk yield",
                                queue.display_name,
                            )
                            return
                        total_chunks_received += 1
                        if not first_chunk_received:
                            first_chunk_received = True
                            source_buffer = queue_track.streamdetails.buffer
                            # inform the queue that the track is now loaded in the buffer
                            # so the next track can be preloaded
                            self.mass.player_queues.track_loaded_in_buffer(
                                queue.queue_id, queue_track.queue_item_id
                            )

                        if item_crossfade_mode == CrossfadeMode.DISABLED and not last_fadeout_part:
                            # no cross/smart fade: yield chunks directly without intermediate buffer
                            yield chunk
                            bytes_written += len(chunk)
                            del chunk
                            continue

                        if not last_fadeout_part:
                            # the tail is being held back, so the audio the next transition
                            # blends in can be gathered alongside it instead of after it
                            incoming_prefetcher.ensure_started(
                                queue,
                                queue_track,
                                item_crossfade_mode,
                                standard_crossfade_duration,
                            )

                        # accumulate chunks in the crossfade buffer: the outgoing tail
                        # window, or (at a boundary) whatever of the incoming overlap
                        # arrived before the mix starts
                        crossfade_buffer.extend(chunk)
                        del chunk
                        hold_target = (
                            tail_hold_target(queue_track, crossfade_buffer_size, frame_size)
                            if holding_back
                            else 0
                        )
                        if not last_fadeout_part and len(crossfade_buffer) <= hold_target:
                            await asyncio.sleep(0)
                            continue
                        # handle crossfade of previous track and new track
                        if (
                            last_fadeout_part
                            and last_streamdetails
                            and crossfade_smart_fade is not None
                            and last_play_log_entry is not None
                        ):
                            self.logger.debug(
                                "Starting the transition into %s with %.1fs of its overlap"
                                " in hand (%.1fs prefetched, %.1fs build,"
                                " %.1fs was resident at the boundary)",
                                queue_track.name,
                                len(crossfade_buffer) / pcm_sample_size,
                                prefetched_size / pcm_sample_size,
                                build_seconds,
                                collect_resident,
                            )
                            # The mixer consumes the incoming overlap as it arrives and
                            # emits the blend at that same pace, so the transition
                            # streams instead of first collecting the whole overlap.
                            overlap_overshoot = bytearray()
                            mix_start_collected = len(crossfade_buffer)
                            overlap_pulled = 0

                            def _note_overlap_bytes(count: int) -> None:
                                # the mixer reads the incoming stream itself for the
                                # length of the overlap, so the loop below cannot see
                                # those bytes; the overshoot bookkeeping needs them
                                nonlocal overlap_pulled
                                overlap_pulled += count

                            overlap_stream = _incoming_overlap_stream(
                                bytes(crossfade_buffer),
                                item_stream,
                                incoming_crossfade_size,
                                overlap_overshoot,
                                _note_overlap_bytes,
                            )
                            crossfade_buffer = bytearray()
                            # The mix output is split live as it flows: the first
                            # fadeout_share bytes are the outgoing track's (its held
                            # tail, processed), the rest belong to this one. Credited
                            # per chunk, because a single correction afterwards would
                            # leave the queue's position mapping on the wrong track
                            # for the whole (source-paced) duration of the blend. The
                            # pre-counted tail makes way for that live credit.
                            fadeout_timing = crossfade_smart_fade.timing_info
                            fadeout_share_seconds = (
                                fadeout_timing.pre_crossfade_duration
                                + fadeout_timing.crossfade_duration
                            )
                            fadeout_share = int(fadeout_share_seconds * pcm_sample_size)
                            fadeout_share = (fadeout_share // frame_size) * frame_size
                            assert last_play_log_entry.seconds_streamed is not None
                            last_play_log_entry.seconds_streamed -= (
                                len(last_fadeout_part) / pcm_sample_size
                            )
                            mix_stream = self.smart_fades_mixer.mix(
                                crossfade_smart_fade,
                                fade_in_part=overlap_stream,
                                fade_out_part=last_fadeout_part,
                                pcm_format=pcm_format,
                            )
                            crossfade_bytes_written = 0
                            try:
                                # closed before item_stream on an aborted flow: its
                                # teardown stops the feeder that still holds a read
                                # on item_stream, which must not be closed mid-read
                                async with aclosing(mix_stream):
                                    async for mix_chunk in mix_stream:
                                        yield mix_chunk
                                        outgoing_part = min(
                                            len(mix_chunk),
                                            max(0, fadeout_share - crossfade_bytes_written),
                                        )
                                        last_play_log_entry.seconds_streamed += (
                                            outgoing_part / pcm_sample_size
                                        )
                                        bytes_written += len(mix_chunk) - outgoing_part
                                        crossfade_bytes_written += len(mix_chunk)
                                remaining_bytes = bytes(overlap_overshoot)
                            except Exception as mix_err:
                                if crossfade_bytes_written:
                                    # partial mix already played — concat'd tail would duplicate audio
                                    raise
                                self.logger.warning(
                                    "Crossfade mixer failed for %s, falling back to simple concat: %s",
                                    queue_track.name,
                                    mix_err,
                                )
                                # the tail was un-counted for the live credit above;
                                # it now plays as ordinary outgoing audio
                                last_play_log_entry.seconds_streamed += (
                                    len(last_fadeout_part) / pcm_sample_size
                                )
                                for pcm_slice in iter_pcm_slices(
                                    last_fadeout_part, pcm_format, 1000
                                ):
                                    yield pcm_slice
                                    await asyncio.sleep(0)
                                crossfade_bytes_written = 0
                                remaining_bytes = b""
                                # mix failed — undo the eager seek_position
                                queue_track.streamdetails.seek_position = raw_seek_position
                                play_log_entry.seek_position = raw_seek_position
                                # The mixer teardown cancels its feeder, which was
                                # likely parked reading item_stream - that ends the
                                # stream itself. Play the track from a fresh stream
                                # (its buffer still holds what the mixer consumed)
                                # rather than silently losing its body.
                                await item_stream.aclose()
                                fallback_stream = self.get_queue_item_stream(
                                    queue_track,
                                    pcm_format=pcm_format,
                                    seek_position=int(raw_seek_position),
                                    playback_speed=track_playback_speed,
                                    raise_on_error=False,
                                    session_id=flow_session_id,
                                )
                                async with aclosing(fallback_stream):
                                    async for fallback_chunk in fallback_stream:
                                        if _superseded():
                                            return
                                        yield fallback_chunk
                                        bytes_written += len(fallback_chunk)
                            if crossfade_bytes_written:
                                # the blend really played, so credit both of its sides with it
                                for faded_item in (queue_track, outgoing_queue_track):
                                    if faded_item is None:
                                        continue
                                    self._report_crossfade_mode(
                                        queue.queue_id,
                                        faded_item,
                                        pcm_format,
                                        applied_mode,
                                        flow_session_id,
                                        overlay_enabled=overlay_active(queue),
                                    )
                            if remaining_bytes:
                                for pcm_slice in iter_pcm_slices(remaining_bytes, pcm_format, 1000):
                                    yield pcm_slice
                                    await asyncio.sleep(0)
                                bytes_written += len(remaining_bytes)
                                del remaining_bytes
                            # the position was reported for the planned overlap; an
                            # incoming stream that ended short blended less than that,
                            # and the track must not be reported past its own audio
                            blended = max(
                                0, mix_start_collected + overlap_pulled - len(overlap_overshoot)
                            )
                            assert play_log_entry.seek_position is not None
                            queue_track.streamdetails.seek_position = min(
                                play_log_entry.seek_position,
                                raw_seek_position
                                + blended / pcm_sample_size * track_playback_speed,
                            )
                            play_log_entry.seek_position = queue_track.streamdetails.seek_position
                            last_fadeout_part = b""
                            last_streamdetails = None
                            last_queue_track = None
                            crossfade_buffer = bytearray()

                        # yield everything above the current holdback window; the
                        # slice can run short of a whole second when the window is
                        # small, so credit what is actually yielded - a nominal
                        # full-second credit inflates the play log and pins the
                        # queue's position mapping to the wrong track
                        while len(crossfade_buffer) > hold_target:
                            pcm_slice = bytes(crossfade_buffer[:pcm_sample_size])
                            yield pcm_slice
                            bytes_written += len(pcm_slice)
                            del crossfade_buffer[: len(pcm_slice)]
                            await asyncio.sleep(0)

                if _superseded():
                    # a stop ends the session before it releases its audio (a clean EOF):
                    # booked as finished, the queue would end and resume from its start
                    self.logger.debug(
                        "Flow stream for queue %s superseded - exiting before end-of-track",
                        queue.display_name,
                    )
                    return

                # A source error after partial audio must not look like a completed item.
                # Progress reporting skips items with stream_error, so the item is not
                # marked played; move on to the next queue item like the zero-audio path.
                if first_chunk_received and queue_track.streamdetails.stream_error:
                    if _superseded():
                        return
                    self.logger.warning(
                        "Track %s (%s) on queue %s aborted by a stream error - skipping",
                        queue_track.name,
                        queue_track.streamdetails.uri,
                        queue.display_name,
                    )
                    # the audio sent so far will still play out; keep the play log entry
                    # honest about how much of this item was actually streamed
                    play_log_entry.seconds_streamed = bytes_written / pcm_sample_size
                    if last_fadeout_part:
                        # crossfade into this item never happened — undo the eager seek_position
                        queue_track.streamdetails.seek_position = raw_seek_position
                        play_log_entry.seek_position = raw_seek_position
                    continue

                #### HANDLE END OF TRACK
                if not first_chunk_received:
                    self.logger.warning(
                        "Track %s (%s) on queue %s produced no audio data - skipping",
                        queue_track.name,
                        queue_track.streamdetails.uri if queue_track.streamdetails else "unknown",
                        queue.display_name,
                    )
                    if not queue_track.streamdetails.stream_error:
                        # its source ended without audio; an error is reported where it occurred
                        self.mass.player_queues.report_source_failure(queue_track, flow_session_id)
                    queue_track.streamdetails.stream_error = True
                    play_log_entry.seconds_streamed = 0
                    if last_fadeout_part:
                        queue_track.streamdetails.seek_position = raw_seek_position
                        play_log_entry.seek_position = raw_seek_position
                    continue
                if last_fadeout_part:
                    # edge case: we did not get enough data to make the crossfade
                    # attribute these bytes to the previous track (they are its tail)
                    for pcm_slice in iter_pcm_slices(last_fadeout_part, pcm_format, 1000):
                        yield pcm_slice
                        await asyncio.sleep(0)
                    # no crossfade happened — undo the eager seek_position
                    queue_track.streamdetails.seek_position = raw_seek_position
                    play_log_entry.seek_position = raw_seek_position
                    # full tail was pre-counted and is now yielded as-is
                    last_fadeout_part = b""
                # a fade needs enough of the outgoing track to overlap with; a holdback that
                # armed late (or not at all) leaves less than that
                min_fade_out_size = int(
                    pcm_sample_size
                    * (
                        MIN_VOICE_OVER_DURATION
                        if item_crossfade_mode == CrossfadeMode.VOICE_OVER
                        else MIN_CROSSFADE_DURATION
                    )
                )
                if len(crossfade_buffer) >= min_fade_out_size and self.crossfade_allowed(
                    queue_track,
                    crossfade_mode=item_crossfade_mode,
                    flow_mode=True,
                ):
                    last_fadeout_part = bytes(crossfade_buffer[-crossfade_buffer_size:])
                    last_streamdetails = queue_track.streamdetails
                    last_queue_track = queue_track
                    last_play_log_entry = play_log_entry
                    remaining_bytes = bytes(crossfade_buffer[:-crossfade_buffer_size])
                    if remaining_bytes:
                        for pcm_slice in iter_pcm_slices(remaining_bytes, pcm_format, 1000):
                            yield pcm_slice
                            await asyncio.sleep(0)
                        bytes_written += len(remaining_bytes)
                    del remaining_bytes
                elif item_crossfade_mode != CrossfadeMode.DISABLED and crossfade_buffer:
                    bytes_written += len(crossfade_buffer)
                    for pcm_slice in iter_pcm_slices(bytes(crossfade_buffer), pcm_format, 1000):
                        yield pcm_slice
                        await asyncio.sleep(0)
                crossfade_buffer = bytearray()

                if _superseded():
                    # the tail flush above yields, so a stop can land between the two checks
                    return
                # update duration details based on the actual pcm data we sent
                # this also accounts for crossfade and silence stripping
                seconds_streamed = bytes_written / pcm_sample_size
                queue_track.streamdetails.seconds_streamed = seconds_streamed
                play_log_entry.seconds_streamed = seconds_streamed
                # an externally aborted source ends in a clean EOF mid-track, so the
                # streamed length must not be written back as the item's duration
                source_buffer = source_buffer or queue_track.streamdetails.buffer
                source_aborted = source_buffer is not None and source_buffer.cancelled
                if not source_aborted:
                    # the held-back crossfade tail still counts as this track's media-time
                    tail_seconds = len(last_fadeout_part) / pcm_sample_size
                    # streamdetails.duration is in media-time; seconds_streamed is stream-time
                    # (post-atempo), so we scale by the track's playback_speed to recover media-time.
                    assert play_log_entry.seek_position is not None
                    written_seconds = (
                        play_log_entry.seek_position
                        + (seconds_streamed + tail_seconds) * track_playback_speed
                    )
                    _store_measured_duration(
                        queue_track.streamdetails,
                        written_seconds,
                        queue_item=queue_track,
                        play_log_entry=play_log_entry,
                        resumed=bool(raw_seek_position),
                    )
                if last_play_log_entry is play_log_entry and last_fadeout_part:
                    # Pre-count the full crossfade tail so the queue index calculation
                    # doesn't undercount while waiting for the next track's crossfade mix.
                    # This will be corrected to crossfade_total/2 once the mix completes.
                    assert play_log_entry.seconds_streamed is not None
                    play_log_entry.seconds_streamed += len(last_fadeout_part) / pcm_sample_size
                self.logger.debug(
                    "Finished Streaming queue track: %s (%s) on queue %s",
                    queue_track.streamdetails.uri,
                    queue_track.name,
                    queue.display_name,
                )
        finally:
            self._claim_item(flow_claim, None)
            await incoming_prefetcher.close()
        #### HANDLE END OF QUEUE FLOW STREAM
        # skip end-of-queue bookkeeping if a newer producer has superseded us;
        # the new producer owns queue_buffer_completed and the play log now
        if _superseded():
            self.logger.debug(
                "Flow stream for queue %s superseded - skipping end-of-queue handling",
                queue.display_name,
            )
            return
        # the queue did not play out on a consumer that left, so it is not reported completed
        if _consumer_left():
            return
        # end of queue flow: make sure we yield the last_fadeout_part
        if last_fadeout_part:
            for pcm_slice in iter_pcm_slices(last_fadeout_part, pcm_format, 1000):
                yield pcm_slice
                await asyncio.sleep(0)
            # correct seconds streamed - the duration already includes the tail
            last_part_seconds = len(last_fadeout_part) / pcm_sample_size
            streamdetails = last_streamdetails
            assert streamdetails is not None
            streamdetails.seconds_streamed = (
                streamdetails.seconds_streamed or 0
            ) + last_part_seconds
            last_fadeout_part = b""
        self.logger.info("Finished Queue Flow stream for Queue %s", queue.display_name)
        # only signal completion if we are still the active producer — a later
        # producer would (incorrectly) see this as its own completion otherwise
        if not _superseded():
            # inform the queue controller that all audio data has been generated
            # so it can handle the case where new items were added after the flow stream ended
            self.mass.player_queues.queue_buffer_completed(queue.queue_id, queue_exhausted)

    async def get_overlay_mixed_stream(
        self,
        queue: PlayerQueue,
        audio_input: AsyncGenerator[bytes],
        pcm_format: AudioFormat,
    ) -> AsyncGenerator[bytes]:
        """
        Mix the queue's audio overlay (looping sound effect) into the given PCM stream.

        The mixed output has the exact same PCM format, duration and chunking as the
        input stream. If the overlay source can not be resolved, the original stream
        is passed through unchanged so playback is never interrupted.

        :param queue: The PlayerQueue holding the overlay source and volume.
        :param audio_input: The audio stream (raw PCM in ``pcm_format``) to mix into.
        :param pcm_format: PCM format of both the input and the mixed output.
        """
        overlay = await self._resolve_overlay_input(queue)
        if overlay is None:
            # overlay source unavailable: degrade gracefully to music-only
            async for chunk in audio_input:
                yield chunk
            return
        overlay_input, pass_fds, verify_ssl = overlay
        try:
            async for chunk in get_ffmpeg_overlay_stream(
                audio_input=audio_input,
                overlay_input=overlay_input,
                pcm_format=pcm_format,
                overlay_volume=queue.overlay_volume,
                chunk_size=pcm_format.pcm_sample_size,
                pass_fds=pass_fds,
                verify_ssl=verify_ssl,
            ):
                yield chunk
        finally:
            for fd in pass_fds:
                os.close(fd)

    def crossfade_allowed(
        self,
        queue_item: QueueItem,
        crossfade_mode: CrossfadeMode,
        protocol_id: str | None = None,
        flow_mode: bool = False,
        next_queue_item: QueueItem | None = None,
        sample_rate: int | None = None,
        next_sample_rate: int | None = None,
    ) -> bool:
        """
        Return whether a queue item may be mixed into the item after it.

        :param queue_item: The queue item that ends.
        :param crossfade_mode: The crossfade mode of the queue.
        :param protocol_id: The protocol that plays the item streams; not needed for a flow
            stream.
        :param flow_mode: Whether the items play on one flow stream.
        :param next_queue_item: The item that follows, when it is loaded already.
        :param sample_rate: PCM sample rate of the outgoing item, when known.
        :param next_sample_rate: PCM sample rate of the incoming item, when known.
        """
        if queue_item.streamdetails and (tail_overlap := queue_item.streamdetails.tail_overlap):
            # a declared overlap plays only into the track it was planned against
            next_item = next_queue_item or self.mass.player_queues.get_next_item(
                queue_item.queue_id, queue_item.queue_item_id
            )
            if (
                next_item is None
                or next_item.queue_item_id != tail_overlap.next_queue_item_id
                or next_item.media_type != MediaType.TRACK
            ):
                self.logger.debug(
                    "Skipping the tail overlap of %s: the next item is not the track it was "
                    "planned against",
                    queue_item.name,
                )
                return False
            if not self._may_mix_across_sample_rates(
                protocol_id, flow_mode, sample_rate, next_sample_rate
            ):
                self.logger.info(
                    "Skipping the tail overlap of %s: the player does not play gapless across "
                    "different sample rates (%s vs %s)",
                    queue_item.name,
                    sample_rate,
                    next_sample_rate,
                )
                return False
            if not self._player_has_next_item(protocol_id, flow_mode, next_item):
                self.logger.debug(
                    "Skipping the tail overlap of %s: the player has not received %s yet",
                    queue_item.name,
                    next_item.name,
                )
                return False
            return True
        if crossfade_mode == CrossfadeMode.DISABLED:
            return False
        if not (self.mass.player_queues.get(queue_item.queue_id)):
            return False  # just a guard
        if queue_item.media_type != MediaType.TRACK:
            self.logger.debug("Skipping crossfade: current item is not a track")
            return False
        # check if the next item is part of the same album
        next_item = next_queue_item or self.mass.player_queues.get_next_item(
            queue_item.queue_id, queue_item.queue_item_id
        )
        if not next_item:
            # there is no next item!
            return False
        # check if next item is a track
        if next_item.media_type != MediaType.TRACK:
            self.logger.debug("Skipping crossfade: next item is not a track")
            return False
        allow_same_album = self.mass.config.get_raw_core_config_value(
            "streams", CONF_ALLOW_CROSSFADE_SAME_ALBUM, False
        )
        if not allow_same_album and self._same_album(queue_item, next_item):
            # in general, crossfade is not desired for tracks of the same (gapless) album
            # because we have no accurate way to determine if the album is gapless or not,
            # for now we just never crossfade between tracks of the same album
            self.logger.debug("Skipping crossfade: next item is part of the same album")
            return False

        # check if we're allowed to crossfade on different sample rates
        if not self._may_mix_across_sample_rates(
            protocol_id, flow_mode, sample_rate, next_sample_rate
        ):
            self.logger.debug(
                "Skipping crossfade: player(protocol) does not support gapless playback "
                "with different sample rates (%s vs %s)",
                sample_rate,
                next_sample_rate,
            )
            return False

        if not self._player_has_next_item(protocol_id, flow_mode, next_item):
            self.logger.debug(
                "Skipping crossfade: the player has not received %s as its next item yet",
                next_item.name,
            )
            return False

        return True

    def fade_into_pending(self, queue_id: str, queue_item_id: str) -> bool:
        """
        Return whether the item before has mixed, or is mixing, a fade into this item.

        Such a fade only plays through `get_queue_item_stream_with_smartfade`.

        :param queue_id: The queue the item belongs to.
        :param queue_item_id: The item whose stream is starting.
        """
        handover = self._crossfade_handover.get(queue_id)
        if handover is not None and handover.queue_item_id == queue_item_id:
            return True
        pending = self._crossfade_pending.get(queue_id)
        return pending is not None and pending[0] == queue_item_id

    def fade_pending(self, queue_id: str) -> bool:
        """Return whether an item of the queue has mixed, or is mixing, a fade into the next one."""
        return queue_id in self._crossfade_handover or queue_id in self._crossfade_pending

    def clear_crossfade_handover(self, queue_id: str) -> None:
        """
        Clear any pending crossfade data for a queue.

        :param queue_id: The queue ID to clear crossfade data for.
        """
        if (stale := self._crossfade_handover.pop(queue_id, None)) is not None:
            self.logger.debug("Clearing crossfade data for queue %s", queue_id)
            if stale.stream is not None:
                self.mass.create_task(stale.close())
        # and release anything waiting on a fade this queue will never finish mixing
        if pending := self._crossfade_pending.pop(queue_id, None):
            pending[1].set()

    def item_claimed(self, queue_item: QueueItem) -> bool:
        """
        Return whether a stream of its queue's playback session decided to play the item.

        :param queue_item: The queue item to check.
        """
        return any(self._claim_holds(claim, queue_item) for claim in self._item_claims)

    def claim_item(self, queue_item: QueueItem, session_id: str, name: str) -> Callable[[], None]:
        """
        Claim a queue item for a consumer that decided to play it, before it reads any of it.

        Until the claim ends the item's audio is kept for the playback session of its queue,
        whatever the queue plays now or next.

        :param queue_item: The queue item the consumer decided to play.
        :param session_id: The playback session the consumer plays in.
        :param name: Who claims, for log lines.
        :return: Ends the claim. To be called exactly once, however the consumer ends.
        """
        claim = _ItemClaim(name, session_id)
        self._claim_item(claim, queue_item)
        return partial(self._claim_item, claim, None)

    def claimed_items(self, queue_id: str) -> list[QueueItem]:
        """
        Return the items a stream of the given queue's playback session decided to play.

        :param queue_id: The queue to look at.
        """
        return [
            queue_item
            for claim in self._item_claims
            if (queue_item := claim.queue_item) is not None
            and queue_item.queue_id == queue_id
            and self._claim_holds(claim, queue_item)
        ]

    def get_stream_providers(
        self, mapping: ProviderMapping, allowed: list[str] | None
    ) -> list[Provider]:
        """
        Return the loaded providers that can stream the item a provider mapping points to.

        :param mapping: The provider mapping of the item.
        :param allowed: Music sources the playback user may use, or None for all of them.
        """
        return self._get_mapping_providers(mapping, allowed)

    def get_stream_candidates(
        self,
        provider_mappings: Iterable[ProviderMapping],
        allowed: list[str] | None,
        excluded_provider_instances: set[str] | None = None,
    ) -> list[tuple[ProviderMapping, Provider]]:
        """
        Return the mappings of an item with the loaded providers that may stream them, unranked.

        :param provider_mappings: Mappings attached to the media item.
        :param allowed: Music sources the playback user may use, or None for all of them.
        :param excluded_provider_instances: Provider instances to leave out, if any.
        """
        mappings = list(provider_mappings)
        candidates: dict[tuple[str, str], tuple[ProviderMapping, Provider]] = {}
        # an account that no longer finds an item id is no stand-in for it either
        unavailable = {
            (mapping.provider_instance, mapping.item_id)
            for mapping in mappings
            if not mapping.available
        }
        # best mapping first, so an account standing in for a sibling's item id is backed by
        # the sibling's best mapping
        for mapping in rank_provider_mappings(mappings):
            if not mapping.available:
                self.logger.debug("Skipping unavailable %s", mapping)
                continue
            for provider in self._get_mapping_providers(mapping, allowed):
                if excluded_provider_instances and (
                    provider.instance_id in excluded_provider_instances
                ):
                    continue
                candidate_id = (provider.instance_id, mapping.item_id)
                if candidate_id in unavailable:
                    continue
                # a sibling account only stands in for an item id when the item has no
                # mapping of its own on that account
                if candidate_id in candidates and provider.instance_id != mapping.provider_instance:
                    continue
                candidates[candidate_id] = (mapping, provider)
        return list(candidates.values())

    def has_alternative_match_providers(
        self, media_item: Playlist | Album | Track, allowed: list[str] | None
    ) -> bool:
        """
        Return whether a streaming provider the item has no mapping on could stream a match.

        :param media_item: The item whose own mappings define the providers it is known on.
        :param allowed: Music sources the playback user may use, or None for all of them.
        """
        return self._has_alternative_match_providers(media_item, allowed)

    async def get_shoutcast_stream(
        self, url: str, streamdetails: StreamDetails
    ) -> AsyncGenerator[bytes]:
        """
        Yield audio from a legacy Shoutcast server, with ICY metadata parsed inline.

        :param url: Shoutcast stream URL.
        :param streamdetails: StreamDetails to update with ICY metadata as it arrives.
        """
        self.logger.debug("Start streaming from legacy Shoutcast server: %s", url)

        parsed = urlparse(url)
        host = parsed.hostname
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        try:
            # Open raw socket connection
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=30)
        except TimeoutError as err:
            raise AudioError(f"Timeout connecting to Shoutcast stream {url}") from err
        except (OSError, ConnectionError) as err:
            raise AudioError(f"Failed to connect to Shoutcast stream {url}") from err

        try:
            # Send HTTP request with ICY metadata header
            request = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host}\r\n"
                f"User-Agent: {HTTP_HEADERS['User-Agent']}\r\n"
                f"Icy-MetaData: 1\r\n\r\n"
            )
            writer.write(request.encode())
            await writer.drain()

            # Read and parse response line
            try:
                response_line = await asyncio.wait_for(reader.readline(), timeout=10)
            except TimeoutError as err:
                raise AudioError("Timeout reading Shoutcast response") from err

            if not response_line.startswith(b"ICY"):
                raise InvalidDataError("Invalid Shoutcast response")

            # Read headers until empty line
            headers: dict[str, str] = {}
            while True:
                try:
                    line = await asyncio.wait_for(reader.readline(), timeout=5)
                except TimeoutError as err:
                    raise AudioError("Timeout reading Shoutcast headers") from err

                if line in (b"\r\n", b"\n", b""):
                    break

                if b":" in line:
                    try:
                        key, value = line.decode("latin-1", errors="ignore").split(":", 1)
                        headers[key.strip().lower()] = value.strip()
                    except UnicodeDecodeError, ValueError:
                        continue

            # Get metadata interval
            meta_int_str = headers.get("icy-metaint")
            if not meta_int_str:
                raise InvalidDataError("No icy-metaint header in Shoutcast response")

            try:
                meta_int = int(meta_int_str)
            except ValueError as err:
                raise InvalidDataError("Invalid icy-metaint value") from err

            self.logger.debug("Connected to Shoutcast stream %s (icy-metaint: %s)", url, meta_int)

            # Stream audio data with metadata parsing
            while True:
                try:
                    # Read audio chunk
                    audio_chunk = await reader.readexactly(meta_int)
                    yield audio_chunk

                    # Read metadata length
                    meta_byte = await reader.readexactly(1)
                    if meta_byte == b"\x00":
                        continue

                    meta_length = ord(meta_byte) * 16
                    meta_data = await reader.readexactly(meta_length)
                    self._parse_icy_metadata(meta_data, streamdetails)

                except asyncio.exceptions.IncompleteReadError:
                    # End of stream
                    break

        finally:
            writer.close()
            await writer.wait_closed()

    # --- Private methods ---

    def _notify_provider_stream_started(self, streamdetails: StreamDetails) -> bool:
        """
        Report the start of an item's playback to the provider that owns it.

        Returns whether the provider was told, so its end report is owed.
        """
        if (music_prov := self._get_reporting_provider(streamdetails)) is None:
            return False
        # the base hook is a no-op: a provider that does not implement it never hears of
        # the start, so it is not owed the matching end report either
        if type(music_prov).on_stream_started is MusicProvider.on_stream_started:
            return False
        with request_priority(RequestPriority.LOW):
            self.mass.create_task(music_prov.on_stream_started(streamdetails))
        return True

    def _notify_provider_streamed(
        self,
        streamdetails: StreamDetails,
        finished: bool,
        seconds_streamed: float,
        start_reported: bool,
    ) -> None:
        """Report a (mostly) streamed item back to the provider that owns it."""
        # a stream that reported the start of playback always reports its end too
        if not finished and not start_reported and seconds_streamed < 90:
            return
        if (music_prov := self._get_reporting_provider(streamdetails)) is None:
            return
        # a listening report is background work, whoever streamed
        with request_priority(RequestPriority.LOW):
            self.mass.create_task(music_prov.on_streamed(streamdetails))

    def _get_reporting_provider(self, streamdetails: StreamDetails) -> MusicProvider | None:
        """Return the music provider that receives the playback reports for an item."""
        # only the account that served the stream reports its playback, never another
        # instance of the same service
        provider = exact_provider(self.mass, streamdetails.provider)
        # plugin providers serve playable items too, but the playback callbacks are
        # MusicProvider-only
        if provider is None or provider.type != ProviderType.MUSIC:
            return None
        return cast("MusicProvider", provider)

    def _get_volume_normalization_preference(
        self, streamdetails: StreamDetails
    ) -> VolumeNormalizationMode:
        """Return the configured normalization preference for the stream's media type."""
        conf_key = (
            CONF_VOLUME_NORMALIZATION_RADIO
            if streamdetails.media_type == MediaType.RADIO
            else CONF_VOLUME_NORMALIZATION_TRACKS
        )
        preference = VolumeNormalizationMode(
            self.mass.streams.get_config_value(conf_key, return_type=str)
        )
        # a stored value the options never offered is not a preference: nothing
        # validates a saved config value against them
        if preference in OUTCOME_ONLY_NORMALIZATION_MODES:
            return DEFAULT_VOLUME_NORMALIZATION_MODE
        return preference

    def _update_radio_stream_metadata(
        self,
        streamdetails: StreamDetails,
        artist: str | None,
        title: str,
        image_url: str | None = None,
        album: str | None = None,
    ) -> None:
        """
        Update radio stream metadata and trigger artwork lookup.

        :param streamdetails: The stream details to update.
        :param artist: Artist name (will be normalized).
        :param title: Track title (will be cleaned for display).
        :param image_url: Optional image URL from stream metadata.
        :param album: Optional album name.
        """
        station_image_url = image_url or self.mass.metadata.get_radio_stream_station_image(
            streamdetails
        )
        artist_normalized = (
            self.mass.metadata.normalize_radio_artist_name(artist) if artist else None
        )
        display_title, _ = parse_title_and_version(title, strip_for_display=True)

        streamdetails.stream_metadata = StreamMetadata(
            title=display_title,
            artist=artist_normalized,
            album=album,
            image_url=station_image_url,
        )
        streamdetails.stream_metadata_last_updated = time.time()
        if streamdetails.queue_id:
            self.mass.player_queues.signal_update(streamdetails.queue_id)

        # Fetch artwork in background (track, album then artist)
        if artist and title and not image_url:
            self.mass.call_later(
                0.2,
                self.mass.metadata.update_radio_stream_artwork,
                streamdetails,
                task_id=f"update_radio_artwork_{streamdetails.queue_id}",
            )

    async def _cache_radio_result(
        self,
        url: str,
        stream_type: StreamType,
        resolved_url: str | None = None,
    ) -> tuple[str, StreamType]:
        """Cache and return a radio stream resolution result."""
        result = (resolved_url or url, stream_type)
        await self.mass.cache.set(
            url,
            result,
            expiration=3600 * 3,
            provider=CACHE_PROVIDER,
            category=CACHE_CATEGORY_RESOLVED_RADIO_URL,
        )
        return result

    async def _handle_client_error_for_radio_stream(
        self, url: str, err: aiohttp.ClientError, fallback_stream_type: StreamType
    ) -> tuple[str, StreamType]:
        """Handle aiohttp client errors during radio stream resolution."""
        # Prefer the final post-redirect URL: aiohttp follows redirects before raising,
        # but the original url may just point at a redirector rather than the ICY endpoint.
        request_info = getattr(err, "request_info", None)
        validate_url = str(request_info.url) if request_info is not None else url

        # Check if this is a Shoutcast/ICY response that aiohttp can't parse
        if isinstance(err, aiohttp.ClientResponseError) and "ICY" in str(err).upper():
            self.logger.debug(
                "ICY response detected for %s, validating Shoutcast stream", validate_url
            )
            if await self._validate_shoutcast_stream(validate_url):
                return await self._cache_radio_result(
                    url, StreamType.SHOUTCAST, resolved_url=validate_url
                )
            self.logger.warning(
                "ICY response detected but Shoutcast validation failed for %s", validate_url
            )
            return await self._cache_radio_result(
                url, fallback_stream_type, resolved_url=validate_url
            )

        # Other aiohttp errors - might still be Shoutcast, check it
        self.logger.debug("aiohttp error for %s, checking if legacy Shoutcast stream", validate_url)
        if await self._validate_shoutcast_stream(validate_url):
            return await self._cache_radio_result(
                url, StreamType.SHOUTCAST, resolved_url=validate_url
            )

        # Unknown error - still try to stream
        self.logger.warning(
            "Failed to parse radio URL %s: %s - attempting direct stream", validate_url, str(err)
        )
        # a connection that failed, such as a DNS lookup, says nothing about the stream itself,
        # so it is probed again on the next start rather than streamed without metadata for hours
        if isinstance(err, aiohttp.ClientConnectionError):
            return (validate_url, fallback_stream_type)
        return await self._cache_radio_result(url, fallback_stream_type, resolved_url=validate_url)

    async def _get_stream_details(
        self,
        queue_item: QueueItem,
        seek_position: int,
        fade_in: bool,
        prefer_album_loudness: bool,
        excluded_provider_instances: set[str] | None,
    ) -> StreamDetails:
        """
        Resolve streamdetails for the given QueueItem within its streamdetails lock.

        :param queue_item: Queue item to resolve.
        :param seek_position: Requested playback position in seconds.
        :param fade_in: Whether playback should fade in.
        :param prefer_album_loudness: Whether album loudness should be preferred.
        :param excluded_provider_instances: Provider instances to skip during this selection.
        """
        mass = self.mass
        streamdetails: StreamDetails | None = None
        excluded_provider_instances = excluded_provider_instances or set()
        time_start = time.time()
        self.logger.debug("Getting streamdetails for %s", queue_item.uri)

        if not queue_item.media_item and not queue_item.streamdetails:
            # in case of a non-media item queue item, the streamdetails should already be provided
            # this should not happen, but guard it just in case
            raise MediaNotFoundError(
                f"Unable to retrieve streamdetails for {queue_item.name} ({queue_item.uri})"
            )

        # the playback user's own music sources are steered to first, the ones they
        # may not use at all are dropped
        sources = await playback_sources(mass, queue_item)
        allowed, preferred_providers = sources.allowed, sources.preferred

        # reuse if the buffer can serve this seek position (fast seek path)
        buffered = bool(
            queue_item.streamdetails
            and queue_item.streamdetails.buffer
            and queue_item.streamdetails.buffer.is_valid(int(seek_position * 1000))
        )
        if (
            queue_item.streamdetails
            # cached details of an excluded instance are exactly what we select away from
            and queue_item.streamdetails.provider not in excluded_provider_instances
            # nor of a source that is no longer one of the playback user's; an account that
            # stepped in only keeps the item for as long as its audio is there
            and self._may_serve_playback(
                queue_item.streamdetails.provider, sources.usable if buffered else allowed
            )
            and (
                buffered
                # or reuse if streamdetails hasn't expired yet (new buffer will be created)
                or (queue_item.streamdetails.created_at + queue_item.streamdetails.expiration)
                > time.time()
            )
        ):
            streamdetails = queue_item.streamdetails
            if not buffered:
                # a radio station whose check failed earlier is checked again for the new
                # buffer; a station checked fine answers from the cache
                try:
                    await self._resolve_radio_stream_details(streamdetails)
                except MusicAssistantError as err:
                    # the stored details played before, a failed re-check is no reason to drop them
                    self.logger.debug("Radio re-check failed for %s: %s", streamdetails.uri, err)
        else:
            # need to (re)create streamdetails
            # retrieve streamdetails from provider

            media_item = queue_item.media_item
            assert media_item is not None  # for type checking
            origin = queue_item.origin
            # the copy the item's listing had for it is tried first
            pinned = (
                (origin.provider_instance, origin.item_id)
                if origin and origin.provider_instance and origin.item_id
                else None
            )
            policy = read_stream_source_policy(mass, queue_item.queue_id)
            if media_item.media_type in (MediaType.AUDIOBOOK, MediaType.PODCAST_EPISODE):
                # ranking every track on its own and upgrading a copy are about music: the pin
                # keeps an audiobook or episode, and its progress, on the account it was
                # started from
                policy = replace(policy, upgrade_below=None)
                if policy.mode == StreamSourceMode.BEST_QUALITY_PER_TRACK:
                    policy = replace(policy, mode=StreamSourceMode.BEST_QUALITY)
            candidates = self._get_streamdetail_candidates(
                media_item.provider_mappings,
                preferred_providers,
                excluded_provider_instances,
                allowed,
                policy,
                pinned=pinned,
                stand_ins=sources.stand_ins,
            )
            if not candidates and allowed is not None:
                # tell an item blocked by the user's music sources apart from one whose
                # sources are merely unreachable, by rebuilding without the restriction
                blocked = self._get_streamdetail_candidates(
                    media_item.provider_mappings,
                    preferred_providers,
                    excluded_provider_instances,
                    None,
                    policy,
                    pinned=pinned,
                )
                if blocked:
                    msg = f"{queue_item.name} is not available on any music source of this user"
                    raise MediaNotFoundError(msg, translation_key="media_not_available_for_user")
            if (
                policy.upgrade_below is not None
                # a reselection around a source at its stream limit wants any copy that plays
                and not excluded_provider_instances
                and candidates
                and below_upgrade_quality(candidates[0][0].audio_format, policy)
                and await self._search_better_copy(
                    queue_item, policy.upgrade_below, allowed, preferred_providers
                )
            ):
                candidates = self._get_streamdetail_candidates(
                    media_item.provider_mappings,
                    preferred_providers,
                    excluded_provider_instances,
                    allowed,
                    policy,
                    pinned=pinned,
                    stand_ins=sources.stand_ins,
                )
            streamdetails = await self._request_streamdetails(candidates, media_item)

            if not streamdetails:
                msg = f"Unable to retrieve streamdetails for {queue_item.name} ({queue_item.uri})"
                raise MediaNotFoundError(msg)
            if media_item.provider == "library":
                self._fill_in_mapping_audio_format(media_item, streamdetails)

            # work out how to handle radio stream
            await self._resolve_radio_stream_details(streamdetails)

        # providers report an unknown duration as either None or 0
        if not streamdetails.duration:
            if queue_item.media_item and queue_item.media_item.duration:
                streamdetails.duration = queue_item.media_item.duration
            elif queue_item.duration:
                streamdetails.duration = queue_item.duration
        elif not queue_item.duration:
            # the next track is only handed to the player for items with a known duration
            queue_item.duration = streamdetails.duration
            mass.player_queues.signal_update(queue_item.queue_id, items_changed=True)
        if seek_position and not streamdetails.allow_seek:
            self.logger.warning("seeking is not possible on this stream!")
            seek_position = 0
        elif seek_position and not streamdetails.duration:
            self.logger.warning("seeking is not possible on duration-less streams!")
            seek_position = 0

        if streamdetails.media_type in (MediaType.RADIO, MediaType.AUDIO_SOURCE):
            # radio stations and live audio sources hand over their audio at playback pace
            streamdetails.is_realtime = True

        # set queue_id on the streamdetails so we know what is being streamed
        streamdetails.queue_id = queue_item.queue_id
        # handle skip/fade_in details
        streamdetails.seek_position = seek_position
        streamdetails.fade_in = fade_in

        streamdetails.prefer_album_loudness = prefer_album_loudness
        conf_volume_normalization_target = float(
            mass.streams.get_config_value(CONF_VOLUME_NORMALIZATION_TARGET, return_type=int)
        )
        # guard against invalid volume normalization values
        # range and default_value are guaranteed to be set for this constant
        volume_range = CONF_ENTRY_VOLUME_NORMALIZATION_TARGET.range
        assert volume_range is not None
        if (
            conf_volume_normalization_target < volume_range[0]
            or conf_volume_normalization_target >= volume_range[1]
        ):
            default_val = CONF_ENTRY_VOLUME_NORMALIZATION_TARGET.default_value
            assert isinstance(default_val, (int, float))
            conf_volume_normalization_target = float(default_val)
            self.logger.warning(
                "Invalid volume normalization target configured, resetting to default of %s LUFS",
                CONF_ENTRY_VOLUME_NORMALIZATION_TARGET.default_value,
            )
        streamdetails.target_loudness = conf_volume_normalization_target
        volume_normalization_enabled = (
            mass.config.get_effective_player_queue_config_value(
                streamdetails.queue_id, CONF_VOLUME_NORMALIZATION, CONF_VALUE_ENABLED
            )
            != CONF_VALUE_DISABLED
        )
        streamdetails.volume_normalization_mode = get_normalization_mode(
            self._get_volume_normalization_preference(streamdetails),
            volume_normalization_enabled,
            streamdetails,
            self.mass.streams.source_normalizes_audio(streamdetails),
        )

        self.logger.debug(
            "Retrieved streamdetails for %s in %s milliseconds",
            queue_item.uri,
            int((time.time() - time_start) * 1000),
        )
        return streamdetails

    async def _get_audio_buffer(  # noqa: C901, PLR0912
        self,
        queue_item: QueueItem,
        seek_position_ms: int,
        reason: str,
        capacity_wait_timeout: float,
        allow_provider_match: bool,
        take_over_slots: bool,
        consumer_connected: Callable[[], bool] | None,
        user: BufferUser | None,
    ) -> AudioBuffer | None:
        """
        Create or reuse a ready AudioBuffer within one queue-item preparation lock.

        :param queue_item: Queue item whose source should be buffered.
        :param seek_position_ms: Position in milliseconds to start from.
        :param reason: Caller context for logging.
        :param capacity_wait_timeout: Total seconds to spend waiting for source capacity.
        :param allow_provider_match: Whether an on-demand cross-provider match may widen
            the candidates when all are saturated.
        :param take_over_slots: Whether another queue may be made to give up the slot it
            holds, as a paused queue or one playing the account for someone else does.
        :param consumer_connected: Reports whether the consumer this audio is for is still
            connected, or None when there is no consumer to lose.
        :param user: The party the buffer is for, or None when it is only waited for.
        :return: The buffer, or None when the consumer reported it left or the queue no
            longer wants audio for the item.
        """
        loop = asyncio.get_running_loop()
        # the playback intent lives on the details we start from; keep it across a reselection
        initial_streamdetails = queue_item.streamdetails
        seek_position = (
            int(initial_streamdetails.seek_position)
            if initial_streamdetails
            else seek_position_ms // 1000
        )
        fade_in = bool(initial_streamdetails and initial_streamdetails.fade_in)
        prefer_album_loudness = bool(
            initial_streamdetails and initial_streamdetails.prefer_album_loudness
        )
        # what left the queue's scope gives its audio, and the slot of its source, up first
        self.mass.player_queues.release_unneeded_audio(queue_item.queue_id)
        sources = await playback_sources(self.mass, queue_item)
        allowed, preferred = sources.allowed, sources.preferred
        all_candidate_instances = {
            provider.instance_id
            for mapping in (
                queue_item.media_item.provider_mappings if queue_item.media_item else ()
            )
            if mapping.available
            for provider in self._get_mapping_providers(mapping, sources.usable)
        }
        if initial_streamdetails is not None:
            all_candidate_instances.add(initial_streamdetails.provider)
        # a track may also exist on streaming providers it has no mapping for yet; such a
        # match is only searched once, and only when every known candidate is saturated
        match_pending = (
            allow_provider_match
            and isinstance(queue_item.media_item, Track)
            and self._has_alternative_match_providers(queue_item.media_item, allowed)
        )

        deadline = loop.time() + capacity_wait_timeout
        busy_instances: set[str] = set()
        # the busy candidates whose account plays outside Music Assistant, which can start
        # at once if their provider lets the stream take the account over
        playing_elsewhere_instances: set[str] = set()
        final_pass = False
        last_capacity_error: ProviderStreamLimitError | None = None
        last_failed_streamdetails: StreamDetails | None = None
        while True:
            if queue_item.streamdetails is None or (
                queue_item.streamdetails.provider in busy_instances and not final_pass
            ):
                try:
                    queue_item.streamdetails = await self.get_stream_details(
                        queue_item,
                        seek_position=seek_position,
                        fade_in=fade_in,
                        prefer_album_loudness=prefer_album_loudness,
                        excluded_provider_instances=busy_instances,
                    )
                except (
                    AudioError,
                    MediaNotFoundError,
                    ResourceTemporarilyUnavailable,
                    RetriesExhausted,
                ) as err:
                    if last_capacity_error is None:
                        raise
                    if final_pass:
                        if isinstance(err, (ResourceTemporarilyUnavailable, RetriesExhausted)):
                            # no source resolved while a provider asks us to back off
                            raise
                        # capacity was the root cause, surface the typed (actionable) error
                        raise last_capacity_error from err
                    # no usable alternative mapping: restore the capacity-blocked details
                    # and spend the remaining budget blocking on that provider's slot
                    final_pass = True
                    continue
                finally:
                    if queue_item.streamdetails is None:
                        # never leave the queue item without streamdetails on any exit,
                        # including a cancellation or a non-audio provider failure
                        queue_item.streamdetails = last_failed_streamdetails
            streamdetails = queue_item.streamdetails
            assert streamdetails is not None  # for type checking
            # an item that resumes from its own buffer (the reuse check of get_buffer) opens
            # no new source, so a held slot is nothing to refuse it over
            own_buffer = streamdetails.buffer
            resumes = (
                own_buffer is not None
                and not own_buffer.has_error
                and own_buffer.is_valid(seek_position_ms)
            )
            if not resumes:
                # what holds a slot of this provider and is needed by nothing gives it up
                # first. Everything below is decided after that wait, so it counts what is
                # really in use, and finds out whether the consumer is still there
                await self._release_unneeded_sources(queue_item, streamdetails.provider)
            # the preparation lock and the waits between attempts can outlast the consumer:
            # a source opened for a request nobody reads anymore only ties up its slot
            if consumer_connected is not None and not consumer_connected():
                self.logger.debug(
                    "Not opening the source of %s: its consumer is no longer connected",
                    queue_item.name,
                )
                return None
            remaining = max(deadline - loop.time(), 0)
            alternatives_left = bool(
                all_candidate_instances - busy_instances - {streamdetails.provider}
            )
            # another queue gives its slot up once an attempt finds none free, so that
            # attempt has to be a probe rather than a wait behind that queue
            slot_to_take_over = (
                take_over_slots
                and not final_pass
                and self.mass.player_queues.has_stream_slot_to_take_over(
                    streamdetails.provider, queue_item.queue_id
                )
            )
            # probe (0s) whenever a reselection can still follow: a free slot is still
            # acquired instantly, while a busy one fails fast instead of spending the
            # whole budget on this candidate. Block only on the last resort.
            last_resort = final_pass or not (
                alternatives_left or busy_instances or match_pending or slot_to_take_over
            )
            if last_resort and not resumes:
                # a realtime source keeps its slot until its item ends, so the budget would
                # run out with nothing to show for it: refused as soon as one holds it instead
                self.mass.player_queues.refuse_held_stream_slot(
                    streamdetails.provider, queue_item.queue_id
                )
                provider = self.mass.get_provider(streamdetails.provider, return_unavailable=True)
                if isinstance(provider, MusicProvider) and self._stream_slot_undecided(
                    provider, queue_item.queue_id
                ):
                    await provider.wait_for_stream_slot(
                        remaining,
                        queue_item.queue_id,
                        partial(
                            self._leaves_stream_slot_line,
                            streamdetails.provider,
                            queue_item.queue_id,
                            take_over_slots,
                        ),
                        partial(self._wants_stream_slot, queue_item, consumer_connected),
                    )
                    # the slot is kept for the queue now, or another queue gives its slot up
                    continue
            source_wait = remaining if last_resort else 0.0
            # record whose audio this is before it exists: a queue stop releases only the
            # buffers of the session it is tearing down, and details resolved by an earlier
            # session are reused as they are, so the claim has to be made where the buffer
            # is attached rather than where the details came from. The queue's own session
            # is the owner rather than the one a caller asks for: a superseded request that
            # reuses a live buffer must not take it from the session still playing it
            streamdetails.queue_session_id = (
                queue_data.session_id
                if (queue_data := self.mass.player_queues.queue_data_or_none(queue_item.queue_id))
                else None
            )
            try:
                if not resumes:
                    await self._refuse_source_playing_elsewhere(
                        streamdetails.provider, alternative_available=not last_resort
                    )
                return await AudioBuffer.get_buffer(
                    mass=self.mass,
                    streamdetails=streamdetails,
                    seek_position_ms=seek_position_ms,
                    wait_ready=True,
                    reason=reason,
                    source_wait_timeout=source_wait,
                    on_complete=partial(
                        self.mass.player_queues.track_fully_buffered,
                        queue_item.queue_id,
                        queue_item.queue_item_id,
                    ),
                    user=user,
                    may_release=partial(self._may_release_audio, queue_item),
                    on_created=partial(self.mass.player_queues.register_audio_buffer, queue_item),
                    wanted=partial(self.mass.player_queues.wants_audio, queue_item),
                )
            except AudioNotWanted:
                self.logger.debug(
                    "Not buffering %s: its queue no longer wants its audio", queue_item.name
                )
                return None
            except ProviderStreamLimitError as err:
                last_capacity_error = err
                last_failed_streamdetails = streamdetails
                if slot_to_take_over and await self._take_over_stream_slot(
                    err.provider_instance, queue_item.queue_id, deadline
                ):
                    # the other queue gave its slot up and it comes free: wait for it here
                    final_pass = True
                    continue
                if isinstance(err, ProviderPlayingElsewhereError):
                    if last_resort:
                        # its provider was told that no other source can play the item
                        raise
                    playing_elsewhere_instances.add(err.provider_instance)
                busy_instances.add(err.provider_instance)
                if final_pass or loop.time() >= deadline:
                    raise
                if all_candidate_instances.issubset(busy_instances):
                    discovered: set[str] = set()
                    if match_pending:
                        match_pending = False
                        try:
                            discovered = await self._discover_alternative_provider_mappings(
                                queue_item,
                                busy_instances,
                                max(deadline - loop.time(), 0),
                                allowed,
                                preferred,
                                "all known sources are at their stream limit",
                            )
                        except Exception as err:  # noqa: BLE001 - see the comment below
                            # discovery is best-effort: any failure falls back to the
                            # final blocking wait instead of replacing the typed error
                            self.logger.warning(
                                "Alternative provider search for %s failed: %s",
                                queue_item.name,
                                err,
                            )
                    if discovered:
                        all_candidate_instances.update(discovered)
                    else:
                        # every candidate is saturated: one last blocking wait on the best one,
                        # or one last try on the best one that plays outside Music Assistant
                        if playing_elsewhere_instances:
                            busy_instances -= playing_elsewhere_instances
                        else:
                            busy_instances.clear()
                        final_pass = True
                queue_item.streamdetails = None
            except AudioError:
                if last_capacity_error is None or final_pass:
                    raise
                # a broken alternate must not turn a transient capacity miss into a hard
                # failure: restore the blocked details and spend the rest of the budget there
                queue_item.streamdetails = last_failed_streamdetails
                final_pass = True

    def _may_release_audio(self, queue_item: QueueItem, audio_buffer: AudioBuffer) -> bool:
        """
        Return whether a buffer that nobody reads may give up its audio.

        :param queue_item: The queue item the buffer was created for.
        :param audio_buffer: The buffer.
        """
        return not self.mass.player_queues.audio_in_scope(queue_item, audio_buffer)

    def _claim_item(self, claim: _ItemClaim, queue_item: QueueItem | None) -> None:
        """
        Move a stream's claim to the queue item it decided to play, or end it.

        :param claim: The stream's claim.
        :param queue_item: The item the stream plays from here on, or None when it is done.
        """
        let_go, claim.queue_item = claim.queue_item, queue_item
        if queue_item is None:
            self._item_claims.discard(claim)
        else:
            self._item_claims.add(claim)
        if let_go is None or let_go is queue_item:
            return
        # nothing may need the source of the item the stream let go of any more
        if (streamdetails := let_go.streamdetails) is not None and (
            audio_buffer := cast("AudioBuffer | None", streamdetails.buffer)
        ) is not None:
            audio_buffer.release_if_unneeded()

    def _claim_holds(self, claim: _ItemClaim, queue_item: QueueItem) -> bool:
        """
        Return whether a stream's claim holds a queue item.

        A claim holds its item for the playback it was made for only: no longer once that
        session ended, and not on the queue the item moved to.

        :param claim: The stream's claim.
        :param queue_item: The queue item to hold.
        """
        if claim.queue_item is not queue_item:
            return False
        session_id = self._playback_session(queue_item)
        return session_id is not None and claim.session_id == session_id

    def _playback_session(self, queue_item: QueueItem) -> str | None:
        """
        Return the playback session of the queue an item is on, or None if nothing plays there.

        :param queue_item: The queue item to look up.
        """
        queue_data = self.mass.player_queues.queue_data_or_none(queue_item.queue_id)
        return queue_data.session_id if queue_data is not None else None

    def _leaves_stream_slot_line(
        self, provider_instance: str, queue_id: str, take_over_slots: bool
    ) -> bool:
        """
        Return whether a start that waits for a slot takes another queue's slot over instead.

        :param provider_instance: The provider instance a slot is needed on.
        :param queue_id: The queue that needs the slot.
        :param take_over_slots: Whether another queue may be made to give its slot up.
        :raises ProviderStreamLimitError: When another queue's realtime playback holds the slot.
        """
        self.mass.player_queues.refuse_held_stream_slot(provider_instance, queue_id)
        return take_over_slots and self.mass.player_queues.has_stream_slot_to_take_over(
            provider_instance, queue_id
        )

    def _wants_stream_slot(
        self, queue_item: QueueItem, consumer_connected: Callable[[], bool] | None
    ) -> bool:
        """
        Return whether a start that waited in line still wants the slot for its item.

        :param queue_item: The queue item the slot is for.
        :param consumer_connected: Reports whether the consumer of the audio is still
            connected, or None when there is no consumer to lose.
        """
        if consumer_connected is not None and not consumer_connected():
            return False
        return self.mass.player_queues.wants_audio(queue_item)

    def _stream_slot_undecided(self, provider: MusicProvider, queue_id: str) -> bool:
        """
        Return whether it is open if another queue's realtime playback keeps the only slot.

        That is open while the slot is reserved for another queue, and while a realtime
        source of another queue has the slot and no audio yet.

        :param provider: The provider a slot is needed on.
        :param queue_id: The queue that needs the slot.
        """
        # one realtime holder says nothing about the other slots of a larger budget
        if provider.max_concurrent_streams != 1:
            return False
        if provider.has_available_stream_slot:
            # no source is open: the next source of that queue takes the slot, or it lapses
            return any(
                reserved_for != queue_id for reserved_for in provider.stream_slot_reservations
            )
        # a source that has its slot and no audio yet can still fail and give it back
        return any(
            holder.is_realtime and holder.queue_id != queue_id and not holder.ready.is_set()
            for holder in provider.stream_slot_holders
        )

    async def _release_unneeded_sources(
        self, queue_item: QueueItem, provider_instance: str
    ) -> None:
        """
        Stop the sources nothing needs that hold a stream slot of a provider without a free one.

        :param queue_item: The queue item that needs a slot.
        :param provider_instance: The provider instance the slot is needed on.
        """
        provider = self.mass.get_provider(provider_instance, return_unavailable=True)
        if not isinstance(provider, MusicProvider) or provider.has_available_stream_slot:
            return
        released = False
        for holder in provider.stream_slot_holders:
            if (release := holder.release_if_unneeded()) is not None:
                # the release runs on, whatever happens to the request that asked for it
                await asyncio.shield(release)
                released = True
        if released:
            return
        holders = "; ".join(
            f"{holder.source_name} (used by: {', '.join(self._users_of(holder)) or 'nobody'})"
            for holder in provider.stream_slot_holders
        )
        self.logger.debug(
            "No free %s stream slot for %s, held by: %s",
            provider.name,
            queue_item.name,
            holders or "no audio buffer",
        )

    def _users_of(self, audio_buffer: AudioBuffer) -> list[str]:
        """
        Return who uses a buffer and which streams claim its item, for log lines.

        :param audio_buffer: The buffer to describe.
        """
        users = list(audio_buffer.users)
        for claim in self._item_claims:
            if (
                (queue_item := claim.queue_item) is not None
                and self._claim_holds(claim, queue_item)
                and (streamdetails := queue_item.streamdetails) is not None
                and streamdetails.buffer is audio_buffer
                # a stream that has the buffer is one of its users already
                and claim.name not in users
            ):
                users.append(f"{claim.name} (claims it)")
        return users

    async def _refuse_source_playing_elsewhere(
        self, provider_instance: str, alternative_available: bool
    ) -> None:
        """
        Raise when a provider asks not to take its account from a device outside Music Assistant.

        :param provider_instance: The provider instance a source is about to open on.
        :param alternative_available: Whether another source can still play the item.
        :raises ProviderPlayingElsewhereError: Naming the device the account plays on.
        """
        provider = self.mass.get_provider(provider_instance, return_unavailable=True)
        if not isinstance(provider, MusicProvider):
            return
        # nothing depends on the answer, so it waits out a cooldown instead of sending into it
        with request_priority(RequestPriority.NORMAL):
            device_name = await provider.playing_elsewhere(alternative_available)
        if device_name is not None:
            raise ProviderPlayingElsewhereError(provider, device_name)

    async def _take_over_stream_slot(
        self, provider_instance: str, queue_id: str, deadline: float
    ) -> bool:
        """
        Make another queue give up a slot of the given provider, within the capacity budget.

        :param provider_instance: The provider instance a slot is needed on.
        :param queue_id: The queue that needs the slot.
        :param deadline: Event loop time by which the handover has to be done.
        :return: Whether the other queue's session was ended, which frees its slot shortly.
        """
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return False
        try:
            # the other queue's lock, its device stop and the wait to keep the slot can all
            # take longer than the budget of the playback waiting for them
            async with asyncio.timeout(remaining):
                return await self.mass.player_queues.take_over_stream_slot(
                    provider_instance, queue_id
                )
        except TimeoutError:
            return False

    def _get_streamdetail_candidates(
        self,
        provider_mappings: Iterable[ProviderMapping],
        preferred_providers: list[str],
        excluded_provider_instances: set[str],
        allowed: list[str] | None,
        policy: StreamSourcePolicy,
        pinned: tuple[str, str] | None = None,
        stand_ins: Sequence[str] = (),
    ) -> list[tuple[ProviderMapping, Provider]]:
        """
        Return the mapping candidates that may serve a stream, in the order to try them.

        Every mapping is expanded to the instances that can resolve it; the stream source
        ranking then orders the candidates. The accounts that step in follow all others, in
        the order given.

        :param provider_mappings: Mappings attached to the media item.
        :param preferred_providers: Provider instances the playback user owns, tried first.
        :param excluded_provider_instances: Provider instances unavailable to this attempt.
        :param allowed: Music sources the playback user may use, or None for all of them.
        :param policy: The source selection settings to rank under.
        :param pinned: The (provider instance, item id) the item is to be played from, if any.
        :param stand_ins: Accounts that step in when none of the allowed sources can serve it.
        :return: Ordered provider mapping candidates.
        """
        provider_mappings = list(provider_mappings)
        ranked = rank_stream_sources(
            self._get_source_candidates(provider_mappings, allowed, excluded_provider_instances),
            pinned=pinned,
            preferred=preferred_providers,
            policy=policy,
        )
        # ranked apart from the rest: no pin and no better copy puts one ahead of a closer source
        for stand_in in stand_ins:
            ranked += rank_stream_sources(
                (
                    candidate
                    for candidate in self._get_source_candidates(
                        provider_mappings, [stand_in], excluded_provider_instances
                    )
                    # a plugin provider is not narrowed, so it is among the others already
                    if candidate.provider.instance_id == stand_in
                ),
                policy=policy,
            )
        if ranked and self.logger.isEnabledFor(logging.DEBUG):
            self.logger.debug(
                "Stream source order: %s",
                ", ".join(
                    f"{candidate.provider.instance_id}/{candidate.mapping.item_id} "
                    f"({candidate.reason})"
                    for candidate in ranked
                ),
            )
        return [(candidate.mapping, candidate.provider) for candidate in ranked]

    def _get_source_candidates(
        self,
        provider_mappings: Iterable[ProviderMapping],
        allowed: list[str] | None,
        excluded_provider_instances: set[str],
    ) -> list[SourceCandidate]:
        """
        Return the mappings of an item on the sources that may stream them, for the ranking.

        :param provider_mappings: Mappings attached to the media item.
        :param allowed: Music sources that may serve the stream, or None for all of them.
        :param excluded_provider_instances: Provider instances unavailable to this attempt.
        """
        return [
            SourceCandidate(
                mapping=mapping,
                provider=provider,
                is_streaming=isinstance(provider, MusicProvider) and provider.is_streaming_provider,
            )
            for mapping, provider in self.get_stream_candidates(
                provider_mappings, allowed, excluded_provider_instances
            )
        ]

    def _may_serve_playback(self, instance_id: str, allowed: list[str] | None) -> bool:
        """
        Return whether the given provider instance may serve this playback.

        :param instance_id: The provider instance to check.
        :param allowed: Music sources the playback user may use, or None for all of them.
        """
        if allowed is None:
            return True
        # a plugin provider (ai_radio, smart_playlist) carries no access record of its
        # own, so only music sources are narrowed down to what this user may use
        provider = self.mass.get_provider(instance_id, return_unavailable=True)
        return provider is not None and (
            provider.type != ProviderType.MUSIC or instance_id in allowed
        )

    def _get_mapping_providers(
        self, mapping: ProviderMapping, allowed: list[str] | None
    ) -> list[Provider]:
        """
        Return the mapped provider followed by compatible instances of its streaming catalog.

        :param mapping: Provider mapping whose item ID will be requested.
        :param allowed: Music sources the playback user may use, or None for all of them.
        :return: Loaded provider instances that can resolve the mapping.
        """
        providers: list[Provider] = []
        if (
            (
                primary_provider := self.mass.get_provider(
                    mapping.provider_instance, return_unavailable=True
                )
            )
            and primary_provider.available
            # a plugin provider (ai_radio, smart_playlist) carries no access record of its
            # own, so only music sources are narrowed down to what this user may use
            and (
                allowed is None
                or primary_provider.type != ProviderType.MUSIC
                or primary_provider.instance_id in allowed
            )
        ):
            providers.append(primary_provider)
        # another account of the same streaming catalog serves the same item ID,
        # so it can stand in when the mapped instance can not
        for provider in self.mass.providers:
            if (
                not isinstance(provider, MusicProvider)
                or not provider.available
                or not provider.is_streaming_provider
                or provider.domain != mapping.provider_domain
                or provider in providers
                or (allowed is not None and provider.instance_id not in allowed)
            ):
                continue
            providers.append(provider)
        if not providers:
            self.logger.debug("Skipping %s - provider not available", mapping)
        return providers

    def _is_match_candidate_provider(
        self, provider: MusicProvider, known_domains: set[str], allowed: list[str] | None
    ) -> bool:
        """
        Return whether a provider is eligible to search a track match on.

        :param provider: Music provider to check.
        :param known_domains: Provider domains the track already has mappings for.
        :param allowed: Music sources the playback user may use, or None for all of them.
        """
        return (
            provider.available
            and provider.is_streaming_provider
            and ProviderFeature.SEARCH in provider.supported_features
            and provider.domain not in known_domains
            and MediaType.TRACK in provider.supported_media_types
            and (allowed is None or provider.instance_id in allowed)
        )

    def _has_alternative_match_providers(
        self, media_item: Playlist | Album | Track, allowed: list[str] | None
    ) -> bool:
        """
        Return whether any configured streaming provider could carry an unmapped match.

        :param media_item: Item whose existing mappings define the known provider domains.
        :param allowed: Music sources the playback user may use, or None for all of them.
        """
        known_domains = {mapping.provider_domain for mapping in media_item.provider_mappings}
        return any(
            self._is_match_candidate_provider(provider, known_domains, allowed)
            for provider in self.mass.music.providers
        )

    async def _discover_alternative_provider_mappings(
        self,
        queue_item: QueueItem,
        excluded: set[str],
        remaining: float,
        allowed: list[str] | None,
        preferred: list[str],
        reason: str,
        min_tier: QualityTier | None = None,
    ) -> set[str]:
        """
        Search other streaming providers for the queue item's track and widen its mappings.

        Without a quality to reach, only providers that can start a stream right now are
        searched, up to the first match. With one, the search goes on past a poorer match
        until a match of that quality is found, and a match of unknown quality is only stored.
        A found mapping is added to the media item, and stored for a library item without
        merging another library item into it, so the selection can continue on the discovered
        provider. A provider that recently found no match for a library track is not searched
        for it again.

        :param queue_item: Queue item whose track should be matched on another provider.
        :param excluded: Provider instances not to search on.
        :param remaining: Seconds the caller can spare for the search.
        :param allowed: Music sources the playback user may use, or None for all of them.
        :param preferred: Music sources the playback user owns, searched ahead of the rest.
        :param reason: Why the search runs, for the log.
        :param min_tier: The quality a match is searched for, or None for any match a
            provider can stream right now.
        :return: Provider instances able to serve the discovered mappings.
        """
        media_item = queue_item.media_item
        if not isinstance(media_item, Track):
            return set()
        known_domains = {mapping.provider_domain for mapping in media_item.provider_mappings}
        eligible = [
            provider
            for provider in self.mass.music.providers
            if self._is_match_candidate_provider(provider, known_domains, allowed)
            and provider.instance_id not in excluded
            # a copy that rescues this playback has to stream right now, while a better copy
            # waits for a free slot like any other copy
            and (min_tier is not None or provider.has_available_stream_slot)
        ]
        if not eligible:
            return set()
        # mirror the playback user's provider steering for the search order
        preferred_instances = set(preferred)
        eligible.sort(key=lambda provider: provider.instance_id not in preferred_instances)
        # one instance per domain: a found mapping widens to sibling instances anyway
        candidates: list[MusicProvider] = []
        for provider in eligible:
            if provider.domain in known_domains:
                continue
            known_domains.add(provider.domain)
            candidates.append(provider)
        # the track's own album is free, sufficient evidence for the strict compare and
        # avoids match_provider's multi-provider album lookup on every call
        ref_albums = [media_item.album] if isinstance(media_item.album, Album) else []
        library_track = media_item.provider == "library"
        matches: list[ProviderMapping] = []
        try:
            # one time budget for the whole search, whatever the number of providers
            async with asyncio.timeout(min(STREAM_SLOT_MATCH_TIMEOUT, remaining)):
                for provider in candidates:
                    if library_track and await self._had_no_match(media_item, provider):
                        continue
                    # one failing provider must not end the search on the others
                    try:
                        found = await self.mass.music.tracks.match_provider(
                            media_item, provider, strict=True, ref_albums=ref_albums
                        )
                    except Exception as err:  # noqa: BLE001 - one failing provider must not end the search
                        self.logger.debug("Searching a match on %s failed: %s", provider.name, err)
                        continue
                    if not found and library_track:
                        self._remember_no_match(media_item, provider)
                    matches += found
                    if found and (
                        min_tier is None
                        or max(quality_tier(mapping.audio_format) for mapping in found) >= min_tier
                    ):
                        break
        except TimeoutError:
            self.logger.debug("Searching an alternative provider for %s timed out", media_item.name)
        if not matches:
            return set()
        # a copy of unknown quality can not be judged against the quality searched for: it is
        # kept for later plays, which learn its quality, but takes no part in this selection
        usable = (
            matches
            if min_tier is None
            else [
                mapping
                for mapping in matches
                if quality_tier(mapping.audio_format) != QualityTier.UNKNOWN
            ]
        )
        media_item.provider_mappings.update(usable)
        if media_item.provider == "library":
            # persist in the background so future plays have the mapping ahead of time;
            # cancellation of this playback must never interrupt the library write
            self.mass.create_task(
                self.mass.music.tracks.add_unclaimed_provider_mappings(media_item.item_id, matches)
            )
        self.logger.info(
            "Found %s on %s (searched because %s)",
            media_item.name,
            ", ".join(dict.fromkeys(mapping.provider_domain for mapping in matches)),
            reason,
        )
        return {
            provider.instance_id
            for mapping in usable
            for provider in self._get_mapping_providers(mapping, allowed)
        }

    async def _search_better_copy(
        self,
        queue_item: QueueItem,
        upgrade_below: QualityTier,
        allowed: list[str] | None,
        preferred: list[str],
    ) -> bool:
        """
        Search the other streaming providers for a better copy of a library track.

        Only the first search of a queue item runs; one that finds nothing leaves the chosen
        copy to play.

        :param queue_item: Queue item whose chosen copy is below the upgrade quality.
        :param upgrade_below: The upgrade quality a better copy is searched for.
        :param allowed: Music sources the playback user may use, or None for all of them.
        :param preferred: Music sources the playback user owns, searched ahead of the rest.
        :return: Whether a copy was found and added to the item's mappings.
        """
        media_item = queue_item.media_item
        key = (queue_item.queue_id, queue_item.queue_item_id)
        if (
            not isinstance(media_item, Track)
            or media_item.provider != "library"
            or key in self._better_copy_searched
        ):
            return False
        found = await self._discover_alternative_provider_mappings(
            queue_item,
            set(),
            STREAM_SLOT_MATCH_TIMEOUT,
            allowed,
            preferred,
            "the chosen copy is below the upgrade quality",
            min_tier=upgrade_below,
        )
        # marked only once done, so a search cut short by a cancellation runs again
        self._better_copy_searched[key] = queue_item
        if not found:
            self.logger.debug("No better copy of %s found, it plays as chosen", queue_item.name)
        return bool(found)

    async def _had_no_match(self, track: Track, provider: MusicProvider) -> bool:
        """
        Return whether the provider recently found no match for the library track.

        :param track: The library track to match.
        :param provider: The provider to search the match on.
        """
        return bool(
            await self.mass.cache.get(
                self._no_match_key(track, provider),
                provider=CACHE_PROVIDER,
                category=CACHE_CATEGORY_NO_TRACK_MATCH,
            )
        )

    def _remember_no_match(self, track: Track, provider: MusicProvider) -> None:
        """
        Remember for a while that the provider found no match for the library track.

        :param track: The library track that was matched.
        :param provider: The provider the match was searched on.
        """
        # stored in the background, so a cut short playback never interrupts the write
        self.mass.create_task(
            self.mass.cache.set(
                self._no_match_key(track, provider),
                True,
                expiration=NO_TRACK_MATCH_EXPIRATION,
                provider=CACHE_PROVIDER,
                category=CACHE_CATEGORY_NO_TRACK_MATCH,
            )
        )

    @staticmethod
    def _no_match_key(track: Track, provider: MusicProvider) -> str:
        """Return the cache key that records a provider without a match for a library track."""
        return f"{track.item_id}/{provider.instance_id}"

    async def _request_streamdetails(
        self,
        candidates: Iterable[tuple[ProviderMapping, Provider]],
        media_item: MediaItemType,
    ) -> StreamDetails | None:
        """
        Request stream details from ordered provider mapping candidates.

        A library item's mapping whose own provider no longer finds the item is marked
        unavailable.

        :param candidates: Candidates in mapping and compatible-instance order.
        :param media_item: The media item the candidates belong to.
        :return: The first resolved stream details, or None when every candidate failed.
        :raises RateLimited: When no candidate resolved and a provider is rate limited.
        :raises RetriesExhausted: When no candidate resolved and a provider gave up retrying.
        :raises AudioError: The last (actionable) audio error when no candidate resolved.
        """
        last_audio_error: AudioError | None = None
        temporary_error: RateLimited | RetriesExhausted | None = None
        for mapping, provider in candidates:
            # any provider that streams its own items can own the mapping
            try:
                stream_prov = cast("AudioStreamMixin", provider)
                with request_priority(RequestPriority.HIGH):
                    return await stream_prov.get_stream_details(
                        mapping.item_id, media_item.media_type
                    )
            except AudioError as err:
                # remember the last one so its (actionable) message can be re-raised
                last_audio_error = err
                self.logger.warning("%s", err)
            except MediaNotFoundError as err:
                self.logger.warning("%s", err)
                # another account of the same service may simply lack the item
                if provider.instance_id == mapping.provider_instance:
                    self.mass.create_task(
                        self.mass.music.mark_provider_mapping_unavailable(media_item, mapping)
                    )
            except (RateLimited, RetriesExhausted) as err:
                # the provider asked us to back off, the item may well play once it clears
                temporary_error = err
                self.logger.warning("%s", err)
            except MusicAssistantError as err:
                self.logger.warning("%s", err)
        if temporary_error is not None:
            raise temporary_error
        if last_audio_error is not None:
            raise last_audio_error
        return None

    def _fill_in_mapping_audio_format(
        self, media_item: MediaItemType, streamdetails: StreamDetails
    ) -> None:
        """
        Store the audio format a stream revealed on the library mapping that served it.

        A mapping added without fetching the provider item (e.g. from a MusicBrainz link)
        ranks last among the item's sources until its format is known; the streamdetails
        supply it at no extra provider request. A mapping that already has a format keeps
        it, unless its provider declares that the stream's format supersedes the catalog's.
        Only the mapping of the instance that served the stream is written: another account
        of the same service may be on a different tier.

        :param media_item: The library item being played.
        :param streamdetails: The streamdetails a provider resolved for it.
        """
        mapping = next(
            (
                mapping
                for mapping in media_item.provider_mappings
                if mapping.provider_instance == streamdetails.provider
                and mapping.item_id == streamdetails.item_id
            ),
            None,
        )
        if mapping is None or streamdetails.audio_format.content_type == ContentType.UNKNOWN:
            return
        if mapping.audio_format.content_type != ContentType.UNKNOWN:
            provider = self.mass.get_provider(streamdetails.provider)
            if (
                not isinstance(provider, MusicProvider)
                or not provider.stream_format_supersedes_catalog
                or mapping.audio_format == streamdetails.audio_format
            ):
                return
        # ffmpeg fills in more of the streamdetails' format once the stream runs, so the
        # mapping gets its own copy of what the provider declared
        audio_format = replace(streamdetails.audio_format)
        # the queue keeps this media item, so its next selection ranks on the format
        # right away instead of writing it again
        mapping.audio_format = audio_format
        self.mass.create_task(self._update_mapping_audio_format(media_item, mapping, audio_format))

    async def _update_mapping_audio_format(
        self, media_item: MediaItemType, mapping: ProviderMapping, audio_format: AudioFormat
    ) -> None:
        """Persist the audio format on a library item's provider mapping."""
        # the item or its mapping may be gone by now, e.g. removed while the queue held it
        with suppress(MediaNotFoundError):
            await self.mass.music.update_provider_mapping(
                media_item.media_type,
                media_item.item_id,
                mapping.provider_instance,
                mapping.item_id,
                audio_format=audio_format,
            )

    async def _get_media_stream(
        self,
        streamdetails: StreamDetails,
        pcm_format: AudioFormat,
        seek_position: int,
        filter_params: list[str] | None,
        chunk_seconds: float,
        audio_buffer: AudioBuffer | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Stream one provider source as raw PCM.

        :param streamdetails: Details of the stream to fetch.
        :param pcm_format: Target PCM format the consumer expects.
        :param seek_position: Requested seek offset in seconds.
        :param filter_params: Optional ffmpeg filter expressions.
        :param chunk_seconds: Size of each yielded chunk in seconds of audio.
        :param audio_buffer: The audio buffer this stream fills, which is told the length
            the source reports for the item.
        """
        mass = self.mass
        logger = self.logger.getChild("media_stream")
        logger.log(VERBOSE_LOG_LEVEL, "Starting media stream for %s", streamdetails.uri)
        # copy: the args below are appended per call, while the StreamDetails is cached on
        # the queue item and reused across calls (retry, seek, background analysis)
        extra_input_args = list(streamdetails.extra_input_args or [])
        # the resolver below zeroes out seek_position where the seek is delegated to the
        # source itself, so keep the requested position for the duration writeback
        requested_seek_position = seek_position

        # work out audio source for these streamdetails
        audio_source, seek_position, extra_input_args = await self._resolve_media_stream_source(
            streamdetails, seek_position, extra_input_args
        )

        # pace ffmpeg at native rate for live sources; the producer (e.g.
        # librespot's pipe backend) may otherwise write faster than realtime.
        # The initial burst grants a small bounded read-ahead so downstream
        # jitter does not immediately underrun the player. Providers that need
        # different pacing can pass their own -re/-readrate args to override.
        if (
            streamdetails.media_type == MediaType.AUDIO_SOURCE
            and "-re" not in extra_input_args
            and "-readrate" not in extra_input_args
        ):
            extra_input_args += ["-readrate", "1", "-readrate_initial_burst", "0.5"]

        # skip a remote MP3's ID3 tag on every launch and handle seek support
        ffmpeg_seek_position = 0
        approximate_seek = False
        ffmpeg_input_format = arriving_audio_format(streamdetails)
        if streamdetails.duration and streamdetails.allow_seek:
            await self._add_remote_mp3_input_args(
                streamdetails, audio_source, extra_input_args, seeking=bool(seek_position)
            )
            if seek_position:
                extra_input_args += ["-ss", str(int(seek_position))]
                # a seek by byte offset lands near the position, so where the stream
                # started is not known and nothing measured from it can be trusted
                approximate_seek = seeks_by_byte_offset(
                    audio_source if isinstance(audio_source, str) else "-",
                    ffmpeg_input_format,
                    extra_input_args,
                )
                ffmpeg_seek_position = 0 if approximate_seek else int(seek_position)

        bytes_sent = 0
        finished = False
        cancelled = False
        first_chunk_received = False
        duration_estimated = False
        ffmpeg_loglevel = "debug" if self.logger.isEnabledFor(VERBOSE_LOG_LEVEL) else "info"
        pass_fds: tuple[int, ...] = ()
        if isinstance(audio_source, str):
            inputs, pass_fds = await self.open_local_files(streamdetails, [audio_source])
            audio_source = inputs[0]
        ffmpeg_proc = FFMpeg(
            audio_input=audio_source,
            input_format=ffmpeg_input_format,
            output_format=pcm_format,
            filter_params=filter_params,
            extra_input_args=extra_input_args,
            collect_log_history=True,
            loglevel=ffmpeg_loglevel,
            pass_fds=pass_fds,
            verify_ssl=streamdetails.verify_ssl,
        )

        try:
            await ffmpeg_proc.start()
            assert ffmpeg_proc.proc is not None  # for type checking
            if logger.isEnabledFor(VERBOSE_LOG_LEVEL):
                logger.log(
                    VERBOSE_LOG_LEVEL,
                    "Started media stream for %s - using streamtype: %s "
                    "- pcm format: %s - ffmpeg PID: %s",
                    streamdetails.uri,
                    streamdetails.stream_type,
                    pcm_format.content_type.value,
                    ffmpeg_proc.proc.pid,
                )
            else:
                logger.debug(
                    "Started media stream for %s - using streamtype: %s",
                    streamdetails.uri,
                    streamdetails.stream_type,
                )
            stream_start = mass.loop.time()
            chunk_size = calculate_content_length(pcm_format, chunk_seconds)
            chunk_iter = ffmpeg_proc.iter_chunked(chunk_size)
            while True:
                # Time the read, not the yield: catches a stalled source, ignores backpressure.
                read_timeout = (
                    STREAM_START_TIMEOUT if not first_chunk_received else STREAM_STALL_TIMEOUT
                )
                try:
                    async with asyncio.timeout(read_timeout):
                        chunk = await anext(chunk_iter)
                except StopAsyncIteration:
                    break
                except TimeoutError as err:
                    raise AudioError(f"Source stalled: no audio for {read_timeout}s") from err
                if not first_chunk_received:
                    # At this point ffmpeg has started and should now know the codec used
                    # for encoding the audio.
                    # Note: ffmpeg_proc.input_format is the same object as
                    # ffmpeg_input_format, so sample_rate / bit_depth / bit_rate
                    # parsed from the ffmpeg log already live on streamdetails too.
                    first_chunk_received = True
                    # Skip the codec_type writeback when the provider declared a
                    # decoded format: audio_format already holds the authoritative
                    # source codec and the probed value would just be the
                    # post-decode wire format (e.g. PCM for Spotify Connect).
                    if streamdetails.decoded_audio_format is None:
                        streamdetails.audio_format.codec_type = ffmpeg_proc.input_format.codec_type
                    # Some providers omit (or report 0 for) the item duration; ffmpeg can
                    # usually probe it from the source. Only apply when missing so we
                    # don't clobber an accurate provider value with a rounded one.
                    duration_estimated = _take_source_length(
                        streamdetails, ffmpeg_proc, approximate_seek=approximate_seek
                    )
                    if audio_buffer is not None and (seek_position or not requested_seek_position):
                        # a source that took the seek itself may report only what it delivers
                        audio_buffer.source_duration = _reported_source_length(ffmpeg_proc)
                    logger.debug(
                        "First chunk received after %.2f seconds (codec detected: %s)",
                        mass.loop.time() - stream_start,
                        ffmpeg_proc.input_format.codec_type,
                    )
                yield chunk
                bytes_sent += len(chunk)

            # end of audio/track reached
            logger.debug("End of media stream reached for %s", streamdetails.uri)
            # wait until stderr also completed reading
            await ffmpeg_proc.wait_with_timeout(5)
            logger.log(
                VERBOSE_LOG_LEVEL,
                "FFmpeg process ended with return code %s for %s",
                ffmpeg_proc.returncode,
                streamdetails.uri,
            )
            # a nested source raises through the stdin feeder, where ffmpeg's own exit
            # would otherwise flatten it into a generic AudioError
            if feeder_exception := ffmpeg_proc.stdin_feeder_exception:
                raise feeder_exception  # noqa: TRY301 - handled by except below
            if ffmpeg_proc.returncode not in (0, None):
                log_trail = "\n".join(list(ffmpeg_proc.log_history)[-5:])
                raise AudioError(f"FFMpeg exited with code {ffmpeg_proc.returncode}: {log_trail}")  # noqa: TRY301 - handled by except below
            if bytes_sent == 0:
                # edge case: no audio data was received at all
                raise AudioError("No audio was received")  # noqa: TRY301 - handled by except below
            finished = True
        except (Exception, GeneratorExit, asyncio.CancelledError) as err:
            if isinstance(err, asyncio.CancelledError | GeneratorExit):
                # we were cancelled, just raise
                cancelled = True
                raise
            if feeder_exception := ffmpeg_proc.stdin_feeder_exception:
                if isinstance(feeder_exception, ProviderStreamLimitError):
                    raise ffmpeg_proc.stdin_feeder_exception
                err = feeder_exception
            if isinstance(err, ProviderStreamLimitError):
                raise
            # dump the last 10 lines of the log in case of an unclean exit
            logger.warning("\n".join(list(ffmpeg_proc.log_history)[-10:]))
            raise AudioError(f"Error while streaming: {err}") from err
        finally:
            for fd in pass_fds:
                os.close(fd)
            # An ffmpeg wedged on an input that will never deliver again pays close()'s
            # full drain - some 12 seconds in practice - under a held player lock,
            # before the SIGKILL that was always coming. Once the process has exited
            # close() is free, and it is what cleans up the stdin feeder behind it.
            if ffmpeg_proc.returncode is not None:
                await ffmpeg_proc.close()
            else:
                await ffmpeg_proc.kill()
            # determine how many seconds we've received
            # for pcm output we can calculate this easily
            seconds_received = bytes_sent / pcm_format.pcm_sample_size if bytes_sent else 0
            # seconds_received is media-time: the buffer applies playback speed when reading
            # store accurate duration, but only where it is known how far into the item the
            # stream started: a seek the source took itself yields just the remaining audio
            if (
                finished
                and seconds_received
                and (ffmpeg_seek_position or not requested_seek_position)
            ):
                delivered_seconds = ffmpeg_seek_position + seconds_received
                logger.debug(
                    "Decoded %s to its end: %.3f seconds, listed with %s, its source reports %s",
                    streamdetails.uri,
                    delivered_seconds,
                    streamdetails.duration,
                    ffmpeg_proc.parsed_duration,
                )
                _store_measured_duration(
                    streamdetails,
                    delivered_seconds,
                    source_duration=_confirmed_source_length(ffmpeg_proc, delivered_seconds),
                    duration_estimated=duration_estimated,
                )

            logger.log(
                VERBOSE_LOG_LEVEL,
                "stream %s (with code %s) for %s",
                "cancelled" if cancelled else "finished" if finished else "aborted",
                ffmpeg_proc.returncode,
                streamdetails.uri,
            )

    async def _get_restarting_radio_media_stream(
        self,
        streamdetails: StreamDetails,
        pcm_format: AudioFormat,
        seek_position: int,
        filter_params: list[str] | None,
        chunk_seconds: float,
    ) -> AsyncGenerator[bytes]:
        """Stream a radio station as raw PCM, restarting it on fresh stream details when it fails."""
        played = False
        failed_restarts = 0
        while True:
            run_bytes = 0
            try:
                if played:
                    await self._refresh_radio_stream_details(streamdetails)
                async with aclosing(
                    self._get_media_stream(
                        streamdetails, pcm_format, seek_position, filter_params, chunk_seconds
                    )
                ) as media_stream:
                    async for chunk in media_stream:
                        played = True
                        run_bytes += len(chunk)
                        yield chunk
                return
            except ProviderStreamLimitError:
                raise
            except (MusicAssistantError, aiohttp.ClientError, TimeoutError) as err:
                if not played:
                    raise
                if run_bytes / pcm_format.pcm_sample_size >= RADIO_RESTART_MIN_PLAYTIME:
                    failed_restarts = 0
                failed_restarts += 1
                if failed_restarts > RADIO_MAX_FAILED_RESTARTS:
                    raise
                self.logger.warning(
                    "Radio stream %s failed (%s), restarting on fresh stream details (%d/%d)",
                    streamdetails.uri,
                    err,
                    failed_restarts,
                    RADIO_MAX_FAILED_RESTARTS,
                )
            await asyncio.sleep(RADIO_RESTART_DELAY)

    async def _refresh_radio_stream_details(self, streamdetails: StreamDetails) -> None:
        """Point radio stream details at a fresh stream from the provider that issued them."""
        # pin the exact instance, see _resolve_media_stream_source
        provider = self.mass.get_provider(streamdetails.provider, return_unavailable=True)
        if provider is None or not provider.available:
            raise ProviderUnavailableError(
                f"Provider {streamdetails.provider} for stream is no longer available"
            )
        stream_prov = cast("AudioStreamMixin", provider)
        with request_priority(RequestPriority.HIGH):
            fresh = await stream_prov.get_stream_details(
                streamdetails.item_id, streamdetails.media_type
            )
        await self._resolve_radio_stream_details(fresh)
        # updated in place: the queue item holds these details, metadata callback included
        streamdetails.path = fresh.path
        streamdetails.stream_type = fresh.stream_type
        streamdetails.audio_format = fresh.audio_format
        streamdetails.data = fresh.data

    async def _resolve_radio_stream_details(self, streamdetails: StreamDetails) -> None:
        """Resolve the playable url and stream type of radio stream details in place."""
        if not (
            streamdetails.stream_type in (StreamType.ICY, StreamType.HLS, StreamType.HTTP)
            and streamdetails.media_type == MediaType.RADIO
            and isinstance(streamdetails.path, str)
        ):
            return
        resolved_url, stream_type = await self.resolve_radio_stream(streamdetails.path)
        streamdetails.path = resolved_url
        streamdetails.stream_type = stream_type
        # Set up metadata monitoring callback for HLS radio streams, if not already set
        if stream_type == StreamType.HLS and not streamdetails.stream_metadata_update_callback:
            streamdetails.stream_metadata_update_callback = partial(self._update_hls_radio_metadata)
            streamdetails.stream_metadata_update_interval = 5

    def _report_crossfade_mode(
        self,
        queue_id: str,
        queue_item: QueueItem,
        pcm_format: AudioFormat,
        crossfade_mode: CrossfadeMode,
        session_id: str | None,
        *,
        overlay_enabled: bool,
    ) -> None:
        """
        Publish the crossfade that is actually applied to a queue item's audio.

        :param queue_id: Queue the item is streamed from.
        :param queue_item: Queue item the fade touches.
        :param pcm_format: Shared PCM format leaving queue processing.
        :param crossfade_mode: Mode of the applied fade, SOURCE when the item's own
            source applies it, or DISABLED when none is applied.
        :param session_id: Queue session that owns processing-detail updates.
        :param overlay_enabled: Whether an overlay is mixed into this stream.
        """
        if session_id is None or queue_item.streamdetails is None:
            return
        self.mass.streams.audio_processing.update_item_context(
            queue_id=queue_id,
            session_id=session_id,
            queue_item_id=queue_item.queue_item_id,
            queue_processing=AudioQueueProcessing(
                pcm_format=pcm_format,
                playback_speed=cast(
                    "float", queue_item.extra_attributes.get("playback_speed", 1.0)
                ),
                crossfade_mode=crossfade_mode,
                overlay_active=overlay_enabled,
            ),
            alters_audio=queue_item.streamdetails.fade_in,
        )

    def _release_handoff(self, queue_id: str, handoff: asyncio.Event | None) -> None:
        """
        Release whoever waits on a claimed boundary and drop the claim while it is still this one.

        :param queue_id: The queue the boundary belongs to.
        :param handoff: The claim's event, or None when nothing was claimed.
        """
        if handoff is None:
            return
        handoff.set()
        if self._crossfade_pending.get(queue_id, (None, None))[1] is handoff:
            del self._crossfade_pending[queue_id]

    async def _claim_crossfade_handover(
        self, queue: PlayerQueue, queue_item: QueueItem, session_id: str | None
    ) -> CrossfadeHandover | None:
        """
        Take the published fade into this item, if this request may play it.

        :param queue: The queue this request belongs to.
        :param queue_item: The item whose stream is starting.
        :param session_id: Queue session the request belongs to.
        :return: The fade data, or None when there is none for this item or it was
            mixed in another session.
        """
        handover = self._crossfade_handover.get(queue.queue_id)
        if handover is None or handover.queue_item_id != queue_item.queue_item_id:
            # nothing published, or a leftover boundary for another item (a skip landed
            # in between) that stays for its own request until the next publish
            return None
        del self._crossfade_handover[queue.queue_id]
        if handover.session_id != session_id:
            # made in a session the queue has since left: the item before streams
            # ahead of playback, so a skip can land after it mixed its boundary
            self.logger.debug(
                "Discarding crossfade data for queue %s - mixed in another session",
                queue.display_name,
            )
            await handover.close()
            return None
        return handover

    async def _await_pending_crossfade(
        self, queue: PlayerQueue, queue_item: QueueItem, session_id: str | None
    ) -> CrossfadeHandover | None:
        """
        Wait briefly for a fade into this item that is still being mixed.

        :param queue: The queue this request belongs to.
        :param queue_item: The item whose stream is starting.
        :param session_id: Queue session the request belongs to.
        :return: The fade data if it landed in time, else None.
        """
        pending = self._crossfade_pending.get(queue.queue_id)
        if pending is None or pending[0] != queue_item.queue_item_id:
            return None
        handoff = pending[1]
        realtime = queue_item.streamdetails is not None and queue_item.streamdetails.is_realtime
        max_wait = REALTIME_CROSSFADE_HANDOFF_WAIT if realtime else CROSSFADE_HANDOFF_WAIT
        self.logger.debug(
            "Waiting up to %.1fs for the fade into %s being mixed for queue %s",
            max_wait,
            queue_item.name,
            queue.display_name,
        )
        waited_from = asyncio.get_event_loop().time()
        with suppress(TimeoutError):
            await asyncio.wait_for(handoff.wait(), max_wait)
        # claimed (popped) only when it is this item's own boundary; a stale entry
        # for another item stays for its own request
        handover = await self._claim_crossfade_handover(queue, queue_item, session_id)
        if handover is None and self._crossfade_pending.get(queue.queue_id) is pending:
            # the wait was given up: un-claim the boundary so it is not published
            # later, playing an intro this request is about to play itself
            self._crossfade_pending.pop(queue.queue_id, None)
        self.logger.debug(
            "Waited %.1fs for the fade into %s on queue %s - %s",
            asyncio.get_event_loop().time() - waited_from,
            queue_item.name,
            queue.display_name,
            "landed" if handover else "gave up",
        )
        return handover

    def _fade_source_pending(
        self, queue_item: QueueItem, preparation: asyncio.Task[None] | None
    ) -> bool:
        """
        Return whether the incoming track's audio is still on its way.

        :param queue_item: The incoming (fade-in) queue item.
        :param preparation: The preparation of its audio, if one was started.
        """
        # read the details on every call: a capacity reselection replaces them
        streamdetails = queue_item.streamdetails
        audio_buffer = cast("AudioBuffer | None", streamdetails.buffer if streamdetails else None)
        if audio_buffer is not None:
            return not audio_buffer.has_error and not audio_buffer.ready.is_set()
        # the buffer is attached once the preparation has its source; a preparation
        # that is over without one has given up
        return preparation is not None and not preparation.done()

    async def _play_tail_out(
        self,
        tail: bytes | bytearray,
        pcm_format: AudioFormat,
        queue_item: QueueItem,
        preparation: asyncio.Task[None] | None,
    ) -> AsyncGenerator[bytes]:
        """
        Yield the head of a held tail while the incoming track's audio is on its way.

        Stops as soon as that audio is ready or will never be, leaving the rest of the
        tail to the fade; the caller trims what was yielded. Never runs ahead of
        playback speed, so a player reading ahead cannot take the whole tail before
        the fade.

        :param tail: The held tail of the outgoing track.
        :param pcm_format: PCM format of the tail.
        :param queue_item: The incoming (fade-in) queue item.
        :param preparation: The preparation of its audio, if one was started.
        """
        frame_size = pcm_format.bit_depth // 8 * pcm_format.channels
        slice_size = (
            int(pcm_format.pcm_sample_size * FADE_WAIT_SLICE_MS / 1000) // frame_size * frame_size
        )
        loop = asyncio.get_running_loop()
        started = loop.time()
        played = 0
        while played < len(tail) and self._fade_source_pending(queue_item, preparation):
            if (delay := started + played / pcm_format.pcm_sample_size - loop.time()) > 0:
                # a player still in its opening burst reads as fast as it is served:
                # hold each slice until playback is due to reach it
                await asyncio.sleep(delay)
                if not self._fade_source_pending(queue_item, preparation):
                    break
            pcm_slice = bytes(tail[played : played + slice_size])
            yield pcm_slice
            played += len(pcm_slice)
        if played:
            self.logger.debug(
                "Played %.2fs of the outgoing tail out while %s was on its way",
                played / pcm_format.pcm_sample_size,
                queue_item.name,
            )

    def _may_mix_across_sample_rates(
        self,
        protocol_id: str | None,
        flow_mode: bool,
        sample_rate: int | None,
        next_sample_rate: int | None,
    ) -> bool:
        """
        Return whether a boundary mix may span two items that stream at different rates.

        :param protocol_id: The protocol that plays the item streams; not needed for a flow
            stream.
        :param flow_mode: Whether the items play on one flow stream.
        :param sample_rate: PCM sample rate of the outgoing item, when known.
        :param next_sample_rate: PCM sample rate of the incoming item, when known.
        """
        # a flow stream plays every item at one rate; between item streams the rate
        # switch lands inside the mix, so the player has to play gapless across rates
        if flow_mode or not sample_rate or not next_sample_rate or sample_rate == next_sample_rate:
            return True
        assert protocol_id is not None
        return bool(
            self.mass.config.get_protocol_value(
                protocol_id,
                CONF_ENTRY_CROSSFADE_DIFFERENT_SAMPLE_RATES.key,
                CONF_ENTRY_CROSSFADE_DIFFERENT_SAMPLE_RATES.default_value,
            )
        )

    def _player_has_next_item(
        self, protocol_id: str | None, flow_mode: bool, next_item: QueueItem
    ) -> bool:
        """
        Return whether the player of the item streams holds the item after the boundary.

        :param protocol_id: The protocol that plays the item streams; not needed for a flow
            stream.
        :param flow_mode: Whether the items play on one flow stream.
        :param next_item: The queue item that plays after the boundary.
        """
        # a flow stream carries the next item itself
        if flow_mode or protocol_id is None:
            return True
        protocol = self.mass.players.get_protocol(protocol_id)
        return protocol is None or protocol.has_received_next_item(next_item)

    @staticmethod
    def _same_album(queue_item: QueueItem, next_item: QueueItem) -> bool:
        """
        Return whether two queue items are tracks of the same album.

        :param queue_item: The queue item that ends.
        :param next_item: The queue item that plays after it.
        """
        origin, next_origin = queue_item.origin, next_item.origin
        # played from one album, or from the folder that holds it
        if (
            origin
            and origin.container
            and origin.container.media_type == MediaType.ALBUM
            and next_origin
            and next_origin.container == origin.container
        ):
            return True
        # a playlist or an artist can play an album's tracks in a row as well.
        # An item picks up its library album only once it is loaded, so a queue fed straight
        # from a provider can hold the provider album on the side that is not loaded yet.
        # Matching on the provider mappings recognises both shapes as the same album; the
        # uri-based equality of the album objects does not.
        return bool(
            isinstance(queue_item.media_item, Track)
            and isinstance(next_item.media_item, Track)
            and queue_item.media_item.album
            and next_item.media_item.album
            and compare_item_ids(queue_item.media_item.album, next_item.media_item.album)
        )

    def _select_buffered_crossfade(
        self,
        streamdetails: StreamDetails,
        crossfade_mode: CrossfadeMode,
        standard_crossfade_duration: int,
        fade_out_seconds: float,
        playback_speed: float = 1.0,
    ) -> tuple[CrossfadeMode, float]:
        """
        Select the crossfade this boundary can carry.

        The configured mode picks the fade; the held-back outgoing tail sizes its
        window, up to that mode's ceiling and to what the incoming track can supply.
        Too short a tail to blend at all means no fade rather than a different one.
        A voice over takes the whole held-back tail as its window.

        :param streamdetails: Incoming track stream details.
        :param crossfade_mode: Requested crossfade mode.
        :param standard_crossfade_duration: Configured standard overlap in seconds.
        :param fade_out_seconds: Held-back outgoing tail in seconds.
        :param playback_speed: Incoming track playback-speed multiplier.
        :return: Effective mode and fade-in duration in seconds; for a voice over the
            fade-in also covers the ramp back to full level after the window.
        """
        audio_buffer = streamdetails.buffer
        if crossfade_mode == CrossfadeMode.DISABLED or playback_speed <= 0:
            return CrossfadeMode.DISABLED, 0
        if audio_buffer is None:
            reason = "no prepared audio"
        elif audio_buffer.has_error:
            reason = "its audio failed"
        elif not audio_buffer.is_valid():
            reason = "its audio is no longer valid"
        elif not audio_buffer.ready.is_set():
            reason = "its audio is not ready yet"
        else:
            reason = ""
        if reason:
            self.logger.debug("Not fading into %s: %s", streamdetails.uri, reason)
            return CrossfadeMode.DISABLED, 0

        # The blend streams, so the incoming window does not have to be resident:
        # it arrives while the blend plays. The tail we held back is what bounds it.
        voice_over = crossfade_mode == CrossfadeMode.VOICE_OVER
        window = fade_out_seconds
        if not voice_over:
            window = min(
                SMART_CROSSFADE_DURATION
                if crossfade_mode == CrossfadeMode.SMART_CROSSFADE
                else standard_crossfade_duration,
                window,
            )
        if audio_buffer.eof:
            # the source is done, so what is resident is all there will ever be
            window = min(window, audio_buffer.duration_available / playback_speed)
        if streamdetails.duration:
            # a short incoming track cannot supply a long overlap, and blending into
            # more than half of it would leave the listener no clean part of it. The
            # window is stream time, the track's remaining audio is media time.
            remaining_media = max(0.0, streamdetails.duration - streamdetails.seek_position)
            window = min(window, remaining_media / playback_speed / 2)
        if window < (MIN_VOICE_OVER_DURATION if voice_over else MIN_CROSSFADE_DURATION):
            self.logger.debug(
                "Not fading into %s: a %.1f second window is too short", streamdetails.uri, window
            )
            return CrossfadeMode.DISABLED, 0
        self.logger.debug(
            "Using a %.1f second %s for %s",
            window,
            crossfade_mode.value,
            streamdetails.uri,
        )
        if voice_over:
            return crossfade_mode, window + VOICE_OVER_RAMP
        return crossfade_mode, window

    async def _resolve_media_stream_source(
        self,
        streamdetails: StreamDetails,
        seek_position: int,
        extra_input_args: list[str],
    ) -> tuple[str | AsyncGenerator[bytes], int, list[str]]:
        """
        Resolve the input consumed by ffmpeg for the given stream details.

        :param streamdetails: Details of the stream to fetch.
        :param seek_position: Requested seek offset in seconds.
        :param extra_input_args: Provider-supplied ffmpeg input arguments.
        :return: The ffmpeg input, the remaining seek offset and the ffmpeg input arguments.
        """
        stream_type = streamdetails.stream_type
        if stream_type == StreamType.CUSTOM:
            if streamdetails.media_type == MediaType.AUDIO_SOURCE:
                audio_source = self._open_audio_source_generator(
                    streamdetails,
                    seek_position=seek_position if streamdetails.can_seek else 0,
                )
            else:
                # Pin the exact instance: a domain fallback would stream from a sibling
                # account while the source-stream slot is charged to the issuing instance.
                provider = self.mass.get_provider(streamdetails.provider, return_unavailable=True)
                if provider is None or not provider.available:
                    raise ProviderUnavailableError(
                        f"Provider {streamdetails.provider} for stream is no longer available"
                    )
                stream_prov = cast("AudioStreamMixin", provider)
                audio_source = stream_prov.get_audio_stream(
                    streamdetails, seek_position=seek_position if streamdetails.can_seek else 0
                )
            return audio_source, 0 if streamdetails.can_seek else seek_position, extra_input_args
        if stream_type == StreamType.ICY:
            assert streamdetails.path is not None
            assert isinstance(streamdetails.path, (str, list))
            audio_source = self.get_reconnecting_icy_radio_stream(streamdetails.path, streamdetails)
            return audio_source, 0, extra_input_args
        if stream_type == StreamType.SHOUTCAST:
            assert isinstance(streamdetails.path, str)
            return self.get_shoutcast_stream(streamdetails.path, streamdetails), 0, extra_input_args
        if stream_type == StreamType.IN_BAND:
            assert isinstance(streamdetails.path, str)  # for type checking

            # For IN_BAND (OGG/Opus) radio streams, use chained OGG handler.
            # This handles the chained OGG format by stitching logical bitstreams together
            # so FFmpeg sees a single continuous stream. Metadata is extracted in-band.
            audio_source = get_chained_ogg_stream(
                self.mass,
                streamdetails.path,
                metadata_callback=partial(self._handle_inband_metadata, streamdetails),
            )
            # seeking not possible on radio streams
            return audio_source, 0, extra_input_args
        if stream_type == StreamType.HLS:
            assert isinstance(streamdetails.path, str)  # for type checking
            substream = await self.get_hls_substream(streamdetails.path)
            if streamdetails.media_type == MediaType.RADIO:
                # HLS streams (especially the BBC) struggle when they're played directly
                # with ffmpeg, where they just stop after some minutes,
                # so we tell ffmpeg to loop around in this case.
                start_segments, start_seconds = await self._get_hls_radio_start(substream.path)
                if streamdetails.data is None:
                    streamdetails.data = {}
                if isinstance(streamdetails.data, dict):
                    streamdetails.data[STREAMDETAILS_HLS_START_SECONDS_KEY] = start_seconds
                extra_input_args += [
                    "-stream_loop",
                    "-1",
                    "-live_start_index",
                    str(-start_segments),
                    "-seg_max_retry",
                    str(HLS_RADIO_SEGMENT_RETRIES),
                    "-readrate",
                    "1",
                    "-readrate_initial_burst",
                    str(HLS_RADIO_INPUT_BURST),
                ]
            return substream.path, seek_position, extra_input_args

        # all other stream types (HTTP, FILE, etc)
        if stream_type == StreamType.ENCRYPTED_HTTP:
            assert streamdetails.decryption_key is not None  # for type checking
            extra_input_args += ["-decryption_key", streamdetails.decryption_key]
        if isinstance(streamdetails.path, list):
            # multi part stream, which handles the seek itself
            return self.get_multi_file_stream(streamdetails, seek_position), 0, extra_input_args
        # regular single file/url stream
        assert isinstance(streamdetails.path, str)  # for type checking
        return streamdetails.path, seek_position, extra_input_args

    async def _iter_audio_source_pcm(
        self,
        streamdetails: StreamDetails,
        pcm_format: AudioFormat,
    ) -> AsyncGenerator[bytes]:
        """Yield PCM for an AudioSource, bypassing ffmpeg when formats match."""
        # deliberately the advertised format: an AudioSource provider states the
        # PCM it delivers here, and providers that advertise a codec instead rely
        # on the ffmpeg path below to notice their source ending
        if streamdetails.audio_format == pcm_format:
            source_gen = self._open_audio_source_generator(streamdetails)
            async for chunk in realtime_pcm_pacer(source_gen, pcm_format):
                yield chunk
            return
        # format mismatch → fall back to ffmpeg for resampling (still small chunks)
        async for chunk in self.get_media_stream(
            streamdetails=streamdetails,
            pcm_format=pcm_format,
            filter_params=None,
            chunk_seconds=AUDIO_SOURCE_CHUNK_SECONDS,
        ):
            yield chunk

    def _open_audio_source_generator(
        self,
        streamdetails: StreamDetails,
        seek_position: int = 0,
    ) -> AsyncGenerator[bytes]:
        """
        Open the raw PCM generator for an AudioSource.

        :param streamdetails: Details of the AudioSource to stream.
        :param seek_position: Requested seek offset in seconds.
        """
        if streamdetails.stream_type == StreamType.CUSTOM:
            # pin the exact instance, see _resolve_media_stream_source
            provider = self.mass.get_provider(streamdetails.provider, return_unavailable=True)
            if provider is None or not provider.available:
                raise ProviderUnavailableError(
                    f"Provider {streamdetails.provider} for stream is no longer available"
                )
            stream_prov = cast("AudioStreamMixin", provider)
            audio_source = stream_prov.get_audio_stream(
                streamdetails, seek_position=seek_position if streamdetails.can_seek else 0
            )
            return audio_source_silence_keepalive(
                audio_source, arriving_audio_format(streamdetails)
            )
        if streamdetails.stream_type == StreamType.NAMED_PIPE:
            assert isinstance(streamdetails.path, str)  # for type checking
            return read_named_pipe(streamdetails.path)
        raise AudioError(f"Unsupported stream_type {streamdetails.stream_type} for AudioSource")

    def _handle_inband_metadata(
        self, streamdetails: StreamDetails, metadata: dict[str, str]
    ) -> None:
        """Handle metadata extracted from a chained Ogg stream."""
        title = html.unescape(metadata.get("title", ""))
        artist = html.unescape(metadata.get("artist", ""))
        album = html.unescape(metadata.get("album", ""))
        if not artist and " - " in title:
            artist, title = title.split(" - ", 1)
        if not (title or artist):
            return

        stream_title = f"{artist} - {title}" if artist and title else title or artist
        cleaned_title = clean_stream_title(stream_title)
        if not cleaned_title:
            return
        if self._record_inband_stream_title(streamdetails, cleaned_title):
            return
        if cleaned_title != streamdetails.stream_title:
            self.logger.log(VERBOSE_LOG_LEVEL, "In-band metadata: %s", cleaned_title)
            streamdetails.stream_title = cleaned_title
            self._update_radio_stream_metadata(
                streamdetails,
                artist=artist or None,
                title=title or cleaned_title,
                album=album or None,
            )

    def _record_inband_stream_title(self, streamdetails: StreamDetails, cleaned_title: str) -> bool:
        """
        Record an in-band stream title for provider-owned metadata, if applicable.

        When a provider opts into owning stream_metadata (and stream_title is only
        a derived view of it), writing either from the stream reader would fight the
        provider. The cleaned in-band title is recorded on StreamDetails.data instead,
        as the identity signal for the provider callback.

        :param streamdetails: StreamDetails carrying the stream.
        :param cleaned_title: Cleaned in-band stream title.
        :returns: True when recorded (the caller must not write stream metadata);
            False when no provider callback exists and normal handling applies.
        """
        if (
            streamdetails.stream_metadata_update_callback is None
            or streamdetails.data is None
            or not streamdetails.data.get(STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY)
        ):
            return False
        if streamdetails.data.get(STREAMDETAILS_INBAND_TITLE_KEY) != cleaned_title:
            # occupancy approximates how far this detection leads audible playback
            buffer = streamdetails.buffer
            self.logger.debug(
                "In-band stream title: %s (buffer occupancy: %ss)",
                cleaned_title,
                buffer.size_seconds if buffer is not None else "unknown",
            )
            streamdetails.data[STREAMDETAILS_INBAND_TITLE_KEY] = cleaned_title
        return True

    def _parse_icy_metadata(self, meta_data: bytes, streamdetails: StreamDetails) -> None:
        """
        Parse ICY metadata and update streamdetails.

        Sets the cleaned stream title and, when the title parses as "Artist - Track",
        triggers a radio-artwork metadata update.

        :param meta_data: Raw metadata bytes from an ICY stream chunk.
        :param streamdetails: StreamDetails to update with parsed title and metadata.
        """
        if not meta_data:
            return

        meta_data = meta_data.rstrip(b"\0")
        # Match StreamTitle, handling apostrophes in titles
        stream_title_re = re.search(rb"StreamTitle='(.*?)';", meta_data)

        if not stream_title_re:
            self.logger.log(
                VERBOSE_LOG_LEVEL,
                "ICY metadata does not contain StreamTitle field. Raw: %s",
                meta_data.decode("utf-8", errors="replace")[:200],
            )
            return

        try:
            # in 99% of the cases the stream title is utf-8 encoded
            stream_title = stream_title_re.group(1).decode("utf-8")
        except UnicodeDecodeError:
            # fallback to iso-8859-1
            stream_title = stream_title_re.group(1).decode("iso-8859-1", errors="replace")
        stream_title = html.unescape(stream_title)

        cleaned_stream_title = clean_stream_title(stream_title)

        if not cleaned_stream_title:
            return

        if self._record_inband_stream_title(streamdetails, cleaned_stream_title):
            return

        if cleaned_stream_title == streamdetails.stream_title:
            return

        self.logger.log(VERBOSE_LOG_LEVEL, "ICY Radio streamtitle original: %s", stream_title)
        self.logger.log(
            VERBOSE_LOG_LEVEL, "ICY Radio streamtitle cleaned: %s", cleaned_stream_title
        )
        streamdetails.stream_title = cleaned_stream_title

        # Prefer station-provided cover art from the ICY 'StreamUrl' field (when it is
        # an image) over the MusicBrainz artwork lookup in _update_radio_stream_metadata.
        image_url = self._parse_icy_image_url(meta_data)

        # Parse the original title for structured fields first so stations that announce
        # an album can refine the artwork lookup; fall back to the "Artist - Track" split.
        album: str | None = None
        if parsed := parse_station_stream_title(stream_title):
            track_name, artist_name_raw, album = parsed
        elif " - " in cleaned_stream_title:
            artist_name_raw, track_name = (
                part.strip() for part in cleaned_stream_title.split(" - ", 1)
            )
        else:
            return

        if artist_name_raw and track_name:
            self.logger.debug(
                "ICY metadata: artist='%s', track='%s', album='%s'",
                artist_name_raw,
                track_name,
                album,
            )
            self._update_radio_stream_metadata(
                streamdetails,
                artist=artist_name_raw,
                title=track_name,
                album=album,
                image_url=image_url,
            )

    def _parse_icy_image_url(self, meta_data: bytes) -> str | None:
        """
        Return a PNG or JPEG cover-art URL from the ICY 'StreamUrl' field, if present.

        :param meta_data: Raw metadata bytes from an ICY stream chunk.
        """
        # The trailing semicolon is optional to match sources that omit it.
        stream_url_re = re.search(rb"StreamUrl='([^']*)'", meta_data)
        if not stream_url_re:
            return None
        try:
            image_url = stream_url_re.group(1).decode("utf-8").strip()
        except UnicodeDecodeError:
            return None
        if not image_url:
            return None
        # StreamUrl is not a standardized artwork field (reference clients such as VLC
        # ignore it and it conventionally holds a station website link), so only accept
        # values that point at a PNG or JPEG image.
        parsed = urlparse(image_url)
        if parsed.scheme not in ("http", "https"):
            return None
        if not parsed.path.lower().endswith((".png", ".jpg", ".jpeg")):
            return None
        if image_url in ICY_PLACEHOLDER_IMAGE_URLS:
            return None
        self.logger.debug("ICY metadata: StreamUrl image='%s'", image_url)
        return image_url

    async def _validate_shoutcast_stream(self, url: str) -> bool:
        """
        Return True if the URL responds with a legacy Shoutcast "ICY 200 OK" line.

        :param url: The URL to validate.
        """
        try:
            parsed = urlparse(url)
            host = parsed.hostname
            port = parsed.port or 80
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"

            # Open raw socket connection with timeout
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=10)
            try:
                # Send minimal HTTP request with ICY metadata header
                request = f"GET {path} HTTP/1.1\r\nHost: {host}\r\nIcy-MetaData: 1\r\n\r\n"
                writer.write(request.encode())
                await writer.drain()

                # Read just the response line
                response_line = await asyncio.wait_for(reader.readline(), timeout=5)
            finally:
                writer.close()
                await writer.wait_closed()

            # Check if response starts with "ICY"
            decoded_line = response_line.decode("latin-1", errors="ignore").strip()
            return decoded_line.startswith("ICY")

        except TimeoutError:
            self.logger.debug("Timeout during Shoutcast validation for %s", url)
            return False
        except OSError, ConnectionError:
            self.logger.debug("Connection failed during Shoutcast validation for %s", url)
            return False
        except UnicodeDecodeError:
            self.logger.debug("Invalid response encoding during Shoutcast validation for %s", url)
            return False

    def _resolve_player_dsp_config(self, player: PlayerProtocol) -> DSPConfig:
        """
        Resolve the effective DSP config for a player.

        Single source of truth shared by every code path that needs to know
        whether DSP will run for this player. A protocol uses the config of the
        player it is attached to; single-leg ``player_group`` instances that don't expose
        ``MULTI_DEVICE_DSP`` defer to their first member; players whose grouping
        context prevents DSP get a disabled config back regardless.

        :param player: The protocol that renders the audio to resolve DSP config for.
        """
        dsp_player_id = self.resolve_player_dsp_config_id(player)
        dsp = self._get_dsp_config(dsp_player_id)
        if is_grouping_preventing_dsp(player):
            dsp.enabled = False
        elif player.provider.domain == "player_group" and (
            PlayerFeature.MULTI_DEVICE_DSP not in player.supported_features
        ):
            if not player.group_members:
                dsp.enabled = False
        return dsp

    def _is_dsp_active_for_queue(self, queue_id: str | None) -> bool:
        """
        Return whether DSP runs on the queue's player and on every member of its group.

        :param queue_id: The queue to check; an unknown queue or player counts as no DSP.
        """
        if not queue_id or not (player := self.mass.players.get_player(queue_id)):
            return False
        output_players = [
            member
            for member_id in player.group_members
            if (member := self.mass.players.get_player(member_id))
        ]
        # a group player that hands DSP to its members has no DSP config of its own
        if not (
            player.type == PlayerType.GROUP
            and PlayerFeature.MULTI_DEVICE_DSP in player.supported_features
        ):
            output_players.append(player)
        # a player whose output is not selected yet has no DSP established, which keeps the limiter
        return bool(output_players) and all(
            (protocol := output_player.resolve_output_protocol()) is not None
            and self._resolve_player_dsp_config(protocol).enabled
            for output_player in output_players
        )

    def _room_correction_plays(
        self, dsp_config_id: str, player: PlayerProtocol | None = None
    ) -> bool:
        """
        Return whether a player plays its room correction or a preview in its place.

        :param dsp_config_id: The player whose room correction it is.
        :param player: The protocol that streams, a group without per-player DSP pauses it.
        """
        if dsp_config_id in self._dsp_bypassed:
            return False
        if (
            dsp_config_id not in self._room_correction_previews
            and self.mass.room_correction.playing_profile(dsp_config_id) is None
        ):
            return False
        return player is None or not is_grouping_preventing_dsp(player)

    def _room_correction_filters(
        self, dsp_config_id: str, player: PlayerProtocol | None, input_format: AudioFormat
    ) -> tuple[list[str | ComplexFilter], StoredProfile | None] | None:
        """
        Return the filter params of the room correction a stream plays, None when it plays none.

        :param dsp_config_id: The player whose room correction it is.
        :param player: The protocol that streams.
        :param input_format: The PCM format entering the player's DSP.
        :return: The params and the stored profile they play, which is None for a preview.
        """
        if not self._room_correction_plays(dsp_config_id, player):
            return None
        if (preview := self._room_correction_previews.get(dsp_config_id)) is not None:
            if preview.stereo_only and input_format.channels != 2:
                return None
            params = room_correction_params(preview.stage, input_format) if preview.stage else []
            # a correction the stream cannot carry stays out with its gain
            if preview.stage is not None and not params:
                return None
            if preview.gain_db:
                params.append(f"volume={preview.gain_db}dB")
            return params, None
        profile = self.mass.room_correction.playing_profile(dsp_config_id)
        assert profile is not None
        params = room_correction_params(
            self.mass.room_correction.correction_stage(profile), input_format
        )
        return (params, profile) if params else None

    def _remove_live_dsp_handler(
        self, handler: Callable[[str, bool], Awaitable[LiveDspAnswer | None]]
    ) -> None:
        """Stop asking a stream that has ended to follow DSP changes."""
        self._live_dsp_handlers.discard(handler)
        self._live_dsp_stages.pop(handler, None)

    def _release_dsp_live(self, dsp_config_id: str, hold: object) -> None:
        """Let go of a hold that keeps a player's DSP live."""
        holds = self._dsp_live_holds.get(dsp_config_id, set())
        holds.discard(hold)
        if not holds:
            self._dsp_live_holds.pop(dsp_config_id, None)

    def _get_dsp_config(self, dsp_config_id: str) -> DSPConfig:
        """Return the DSP config a player streams with: its stored one, off while bypassed."""
        dsp = self.mass.config.get_player_dsp_config(dsp_config_id)
        if dsp_config_id in self._dsp_bypassed:
            dsp.enabled = False
        return dsp

    def _note_stream_stage(
        self, dsp_config_id: str, playing: tuple[str, str, str | None], has_stage: bool
    ) -> None:
        """
        Remember whether a stream of a queue session started with the live DSP stage.

        :param dsp_config_id: The player whose DSP config the stream plays.
        :param playing: The queue id, session id and queue item id (None for a flow stream).
        :param has_stage: Whether the stream got the stage.
        """
        queue_id, session_id, queue_item_id = playing
        queue_data = self.mass.player_queues.queue_data_or_none(queue_id)
        if queue_data is None or queue_data.session_id != session_id:
            # a late request of a session the queue has left tells nothing of what plays
            return
        streams = self._streams_without_stage.get(dsp_config_id)
        if streams is None or streams[:2] != (queue_id, session_id):
            streams = (queue_id, session_id, set())
            self._streams_without_stage[dsp_config_id] = streams
        if has_stage:
            streams[2].discard(queue_item_id)
        else:
            streams[2].add(queue_item_id)

    def _plays_without_stage(self, dsp_config_id: str) -> bool:
        """Return whether a player plays a queue stream that started without the live DSP stage."""
        if (streams := self._streams_without_stage.get(dsp_config_id)) is None:
            return False
        queue_id, session_id, queue_item_ids = streams
        queue_data = self.mass.player_queues.queue_data_or_none(queue_id)
        if queue_data is None or queue_data.session_id != session_id:
            return False
        # the next item may already stream, ahead of its turn
        queue = queue_data.queue
        return None in queue_item_ids or any(
            item is not None and item.queue_item_id in queue_item_ids
            for item in (queue.current_item, queue.next_item)
        )

    def _dsp_lost_normalization_limiting(self, dsp_config_id: str) -> bool:
        """Return whether a player's item left its normalization limiting to a DSP that stopped."""
        if (player := self.mass.players.get_player(dsp_config_id)) is None or (
            queue := self.mass.players.get_active_queue(player)
        ) is None:
            return False
        # the next item may already stream, ahead of its turn
        return any(
            item is not None and item.queue_item_id in self._limiting_left_to_dsp
            for item in (queue.current_item, queue.next_item)
        ) and not self._is_dsp_active_for_queue(queue.queue_id)

    async def _live_dsp_stream(
        self,
        handover: FilterHandover,
        audio_input: AsyncGenerator[bytes],
        dsp_config_id: str | None,
        get_output_plan: Callable[..., AudioOutputPlan],
        rest: list[str | ComplexFilter],
        heard_at: Callable[[float], float | None] | None,
    ) -> AsyncGenerator[bytes]:
        """
        Run a stream through a handover that follows changes of the DSP config it plays.

        :param handover: The handover, not yet started, with the stream's DSP chain.
        :param audio_input: The PCM stream.
        :param dsp_config_id: The player whose DSP config the stream plays.
        :param get_output_plan: Return the output plan of the stream as it is now, kept out of
            the playback details when called with `publish=False`.
        :param rest: The filter params of the final process, a change of which needs a restart.
        :param heard_at: Return the event loop time the player plays a position of the stream,
            given in seconds of audio from its start, None when that cannot be told.
        """

        async def _follow_plan() -> LiveDspAnswer:
            plan = get_output_plan(publish=False)
            if plan.filter_params[plan.dsp_param_count :] != rest:
                return LiveDspAnswer(taken=False)
            try:
                frame = await handover.hand_over(plan.filter_params[: plan.dsp_param_count])
            except AudioError as err:
                self.logger.warning("Could not change the DSP of a playing stream: %s", err)
                return LiveDspAnswer(taken=False)
            # the playback details show a plan once its stream plays it
            get_output_plan()
            if frame is None or heard_at is None:
                return LiveDspAnswer(taken=True)
            return LiveDspAnswer(True, heard_at(frame / handover.input_format.sample_rate))

        async def _hand_over(changed_id: str, _heard_late: bool) -> LiveDspAnswer | None:
            return await _follow_plan() if changed_id == dsp_config_id else None

        remove_handler = self.add_live_dsp_handler(
            _hand_over, lambda played_id: played_id == dsp_config_id
        )
        try:
            try:
                await handover.start()
                # a change saved since the output plan of the stream was read reached no handler
                await _follow_plan()
            except BaseException:
                await audio_input.aclose()
                raise
            async with aclosing(handover.iter_stream(audio_input)) as stream:
                async for chunk in stream:
                    yield chunk
        finally:
            remove_handler()
            await handover.close()

    def _get_output_channels(self, player: PlayerProtocol | None, protocol_id: str) -> str:
        """
        Return the configured output channels for the rendering protocol.

        A protocol that rides on another one (such as a Sendspin bridge on an AirPlay
        output) plays the value stored on the protocol it rides on; any other protocol
        plays the value stored on itself (the protocol section of the config UI). Else
        the value stored on the own protocol of its player (the native section) applies,
        else stereo.

        :param player: The protocol that renders the audio, if it is attached.
        :param protocol_id: The id of the protocol that renders the audio.
        """
        own = player.player.own_protocol if player and player.player else None
        fallback = (
            self.mass.config.get_protocol_value(own.protocol_id, CONF_OUTPUT_CHANNELS, "stereo")
            if own
            else "stereo"
        )
        source_id = protocol_id
        if player:
            source_id = player.underlying_protocol_id or player.protocol_id
        return self.mass.config.get_protocol_value(source_id, CONF_OUTPUT_CHANNELS, fallback)

    def _get_crossover_params(
        self, protocol_id: str, audio_format: AudioFormat, *, subwoofer: bool
    ) -> list[str | ComplexFilter]:
        """
        Return the filters that split the bass between a subwoofer and the main speakers.

        :param protocol_id: The id of the protocol of the multi-channel player.
        :param audio_format: The PCM format the filters run at.
        :param subwoofer: True for the subwoofer, False for a main speaker that plays with it.
        """
        config = self.mass.config
        frequency = config.get_protocol_value(
            protocol_id, CONF_CROSSOVER_FREQUENCY, DEFAULT_CROSSOVER_FREQUENCY
        )
        high_pass_mains = config.get_protocol_value(
            protocol_id, CONF_HIGH_PASS_MAIN_SPEAKERS, DEFAULT_HIGH_PASS_MAIN_SPEAKERS
        )
        # two 12 dB/oct sections make the Linkwitz-Riley low-pass and high-pass that sum
        # flat; next to main speakers that play the full range, one section adds the least
        # bass around the crossover
        if subwoofer:
            mode = HighLowPassMode.LOW_PASS
            own_crossover = config.get_protocol_value(
                protocol_id, CONF_SUBWOOFER_OWN_CROSSOVER, DEFAULT_SUBWOOFER_OWN_CROSSOVER
            )
            sections = 0 if own_crossover else 2 if high_pass_mains else 1
        else:
            mode = HighLowPassMode.HIGH_PASS
            sections = 2 if high_pass_mains else 0
        section = HighLowPassFilter(
            enabled=True, mode=mode, frequency=frequency, slope=HighLowPassSlope.DB12
        )
        # a high-pass or low-pass reads no impulse response
        params = filter_to_ffmpeg_params(section, audio_format, ir_dir="") * sections
        if subwoofer and (
            # a gain above 0 dB clips loud bass
            level := min(
                config.get_protocol_value(
                    protocol_id, CONF_SUBWOOFER_LEVEL, DEFAULT_SUBWOOFER_LEVEL
                ),
                0,
            )
        ):
            params.append(f"volume={level}dB")
        return params

    def _pick_pcm_bit_depth(
        self,
        players: Iterable[PlayerProtocol],
        streamdetails: StreamDetails | None,
        crossfade_enabled: bool,
        overlay_active: bool = False,
        dsp_stage: bool = False,
    ) -> tuple[ContentType, int]:
        """
        Return ``(content_type, bit_depth)`` for an internal PCM stream.

        F32 is chosen when audio processing (crossfade, audio overlay, volume
        normalization, DSP) will or may run on the stream — those need the extra
        headroom to avoid clipping and precision loss. Otherwise the source's
        native bit depth is reused so we don't waste memory upcasting a 16-bit
        stream to 32-bit just to pass it through. When the source is unknown
        (no streamdetails) we fall back to F32 conservatively.
        """
        if streamdetails is None:
            return INTERNAL_PCM_FORMAT.content_type, INTERNAL_PCM_FORMAT.bit_depth
        needs_headroom = (
            crossfade_enabled
            or overlay_active
            or streamdetails.volume_normalization_mode
            not in (VolumeNormalizationMode.DISABLED, VolumeNormalizationMode.SOURCE)
            or any(
                self._resolve_player_dsp_config(player).enabled
                or self._room_correction_plays(self.resolve_player_dsp_config_id(player), player)
                for player in players
            )
            # a stream that can get the live DSP stage needs float while the DSP is live
            or (
                dsp_stage
                and any(
                    self.is_dsp_live(self.resolve_player_dsp_config_id(player))
                    for player in players
                )
            )
        )
        if needs_headroom:
            return INTERNAL_PCM_FORMAT.content_type, INTERNAL_PCM_FORMAT.bit_depth
        # the depth the audio arrives in, not the one the source claims: a
        # provider that decoded on our behalf may advertise a narrower format
        # for display, and narrowing the stream to that would truncate it
        decoded_format = decoded_pcm_format(streamdetails)
        return decoded_format.content_type, decoded_format.bit_depth

    def _select_audio_source_pcm_format(
        self,
        player: PlayerProtocol,
        streamdetails: StreamDetails,
        supported_sample_rates: Iterable[int] | None = None,
    ) -> AudioFormat:
        """
        Return a passthrough PCM format for a realtime AudioSource item.

        The format matches the source's native sample rate, bit depth and
        channel count whenever the player can accept them; if the player does
        not support the source's sample rate, it is snapped down to the
        closest supported rate. No F32 widening — realtime sources skip every
        processing stage that would otherwise need it. Surround sources are
        still folded down to stereo, which every output path requires anyway.

        :param player: The player requesting the stream.
        :param streamdetails: Stream details for the AudioSource item.
        :param supported_sample_rates: Rates shared by every output player, if applicable.
        """
        resolved_sample_rates = (
            list(supported_sample_rates)
            if supported_sample_rates is not None
            else [sample_rate for sample_rate, _ in player.get_supported_sample_rates()]
        )
        # the format the audio arrives in, not the one the source claims: a provider
        # that decoded on our behalf may advertise a narrower format for display, and
        # narrowing the stream to that would truncate it
        source_format = arriving_audio_format(streamdetails)
        source_rate = source_format.sample_rate
        if source_rate in resolved_sample_rates:
            output_sample_rate = source_rate
        else:
            output_sample_rate = max(
                (rate for rate in resolved_sample_rates if rate <= source_rate),
                default=min(resolved_sample_rates),
            )
        return AudioFormat(
            content_type=ContentType.from_bit_depth(source_format.bit_depth),
            sample_rate=output_sample_rate,
            bit_depth=source_format.bit_depth,
            # a realtime source may announce more channels than anything downstream can
            # carry (a VBAN stream can be configured up to 8), and player handoff formats
            # copy this count straight through, so fold it here
            channels=min(source_format.channels, 2),
        )

    def _flow_restart_context(
        self, queue_id: str, protocol_player: PlayerProtocol | None
    ) -> tuple[str, list[int]]:
        """
        Resolve the flow mode config and supported sample rates for restart decisions.

        Prefers the protocol actually consuming the flow stream over the one that
        renders for the queue's player now.
        """
        if protocol_player is None and (player := self.mass.players.get_player(queue_id)):
            protocol_player = player.resolve_output_protocol()
        if protocol_player is None:
            return FLOW_MODE_SAMPLE_RATE_SMART, []
        flow_mode_sample_rate_conf = cast(
            "str",
            protocol_player.config.get_value(
                CONF_FLOW_MODE_SAMPLE_RATE, FLOW_MODE_SAMPLE_RATE_SMART
            ),
        )
        supported_sample_rates = sorted(
            {sr for sr, _ in protocol_player.get_supported_sample_rates()}
        )
        return flow_mode_sample_rate_conf, supported_sample_rates

    def _flow_stream_needs_restart(
        self,
        queue_track: QueueItem,
        pcm_format: AudioFormat,
        supported_sample_rates: list[int],
        flow_mode_sample_rate_conf: str,
        is_first_track: bool,
        consumer_restarts: bool | None = None,
        restart_bit_depth: int | None = None,
    ) -> bool:
        """
        Return True if the upcoming queue track requires exiting the flow stream.

        Covers every case where the flow loop should break and hand control back to
        the queue controller for restart:

        - Live media (radio, audio sources): cannot be played inside a flow,
          the controller will fall back to a single-item stream.
        - Sample rate mismatch ('smart' / 'bit_perfect' modes only): the next
          track's sample rate (snapped up to the closest supported player rate,
          mirroring select_flow_pcm_format's anchoring logic) is incompatible with
          the current flow rate, so a new flow must be opened. A consumer that decides
          about restarts itself takes the place of this check.
        - More bits (same modes): the next track has more bits than the flow carries to
          a consumer that takes more.

        The first (anchor) track is always allowed to continue for the sample
        rate check; select_flow_pcm_format has already snapped the flow rate to it.

        :param queue_track: The upcoming queue item.
        :param pcm_format: The current flow stream's PCM format.
        :param supported_sample_rates: Sorted list of the player's supported rates.
        :param flow_mode_sample_rate_conf: The flow mode sample rate config value.
        :param is_first_track: Whether this is the first track of the flow stream.
        :param consumer_restarts: Whether the consumer of the flow restarts it for the
            upcoming track, if it decides that itself.
        :param restart_bit_depth: Bit depth the consumer gets the flow in, when it takes more.
        """
        # live audio (radio, plugin or audio source) cannot be flowed; let the
        # queue controller fall back to single-item streaming for this item
        if queue_track.media_type in (MediaType.RADIO, MediaType.AUDIO_SOURCE):
            self.logger.info(
                "Live media item %s (%s, %s) encountered in flow stream "
                "- breaking out to single item stream",
                queue_track.queue_item_id,
                queue_track.name,
                queue_track.media_type,
            )
            return True

        if is_first_track or queue_track.streamdetails is None:
            return False
        if consumer_restarts is not None:
            if consumer_restarts:
                self.logger.info(
                    "Track %s (%s) needs a new flow stream for the consumer of the flow "
                    "- breaking out to restart flow stream",
                    queue_track.queue_item_id,
                    queue_track.name,
                )
            return consumer_restarts
        raw_next_rate = queue_track.streamdetails.audio_format.sample_rate
        if not raw_next_rate or not supported_sample_rates:
            return False
        effective_next_rate = _snap_supported_rate_up(raw_next_rate, supported_sample_rates)

        # branch order mirrors select_flow_pcm_format: fixed-rate modes resample
        # everything to the chosen rate (no restart); bit_perfect restarts on any
        # mismatch; anything else falls through to smart-anchor behavior so
        # unknown/legacy config values don't silently pin the flow forever.
        fixed_rate = flow_mode_sample_rate_conf in (
            FLOW_MODE_SAMPLE_RATE_48000,
            FLOW_MODE_SAMPLE_RATE_96000,
            FLOW_MODE_SAMPLE_RATE_HIGHEST,
        )
        if fixed_rate:
            needs_restart = False
        elif flow_mode_sample_rate_conf == FLOW_MODE_SAMPLE_RATE_BIT_PERFECT:
            needs_restart = effective_next_rate != pcm_format.sample_rate
        else:
            needs_restart = effective_next_rate > pcm_format.sample_rate

        if needs_restart:
            self.logger.info(
                "Track %s (%s) sample rate %s (snapped to %s) incompatible with flow rate %s "
                "(mode: %s) - breaking out to restart flow stream",
                queue_track.queue_item_id,
                queue_track.name,
                raw_next_rate,
                effective_next_rate,
                pcm_format.sample_rate,
                flow_mode_sample_rate_conf,
            )
            return True
        if (
            restart_bit_depth is not None
            and not fixed_rate
            and (next_bit_depth := bit_depth_of_source(queue_track.streamdetails))
            > restart_bit_depth
        ):
            self.logger.info(
                "Track %s (%s) has %s bits, more than the %s bits of the flow (mode: %s) "
                "- breaking out to restart flow stream",
                queue_track.queue_item_id,
                queue_track.name,
                next_bit_depth,
                restart_bit_depth,
                flow_mode_sample_rate_conf,
            )
            return True
        return False

    @asynccontextmanager
    async def _connect_radio_stream(self, url: str, **kwargs: Any) -> AsyncGenerator[Any]:
        """
        Connect to a radio stream URL with fallback for legacy SSL/TLS configurations.

        Some radio servers use outdated TLS configurations that reject modern
        cipher suites. Since radio streams are public broadcast content,
        relaxing cipher requirements is acceptable.

        :param url: The radio stream URL to connect to.
        :param kwargs: Additional keyword arguments passed to aiohttp get().
        """
        request_url = encoded_request_url(url)
        try:
            async with self.mass.http_session_no_ssl.get(request_url, **kwargs) as resp:
                yield resp
        except ClientConnectorSSLError:
            self.logger.info(
                "SSL handshake failed for %s, retrying with permissive cipher configuration", url
            )
            insecure_ssl_context = ssl_util.client_context_no_verify(
                ssl_util.SSLCipherList.INSECURE
            )
            async with self.mass.http_session_no_ssl.get(
                request_url, ssl=insecure_ssl_context, **kwargs
            ) as resp:
                yield resp

    async def _get_hls_radio_start(self, media_playlist_url: str) -> tuple[int, float | None]:
        """
        Return the segments behind the live edge an HLS radio stream starts and their seconds.

        The seconds are None when the playlist gave no usable segment durations.

        :param media_playlist_url: The url of the media playlist of the stream.
        """
        try:
            async with self.mass.http_session_no_ssl.get(
                encoded_request_url(media_playlist_url),
                headers=HTTP_HEADERS,
                timeout=ClientTimeout(total=HLS_RADIO_PLAYLIST_TIMEOUT),
            ) as resp:
                resp.raise_for_status()
                playlist = (await resp.read()).decode("utf-8", errors="replace")
        except (aiohttp.ClientError, TimeoutError) as err:
            self.logger.debug("Could not read the HLS radio playlist: %s", err)
            return HLS_RADIO_MIN_START_SEGMENTS, None
        durations = [float(value) for value in _EXTINF_DURATION.findall(playlist)]
        if not any(durations):
            return HLS_RADIO_MIN_START_SEGMENTS, None
        needed = _segments_for_seconds(durations, HLS_RADIO_LIVE_START_SECONDS)
        # ffmpeg starts at the first segment of a playlist that is shorter than this
        segments = min(max(needed, HLS_RADIO_MIN_START_SEGMENTS), len(durations))
        return segments, sum(durations[-segments:])

    async def _update_hls_radio_metadata(
        self,
        streamdetails: StreamDetails,
        elapsed_time: int,
    ) -> None:
        """
        Update HLS radio stream metadata by fetching the playlist.

        Fetches the HLS playlist and extracts metadata from EXTINF lines.

        :param streamdetails: StreamDetails object to update with metadata
        :param elapsed_time: Current playback position in seconds (unused for live radio)
        """
        mass = self.mass
        try:
            # Get the actual media playlist URL from cache or resolve it
            # We cache the media_playlist_url in streamdetails.data to avoid re-resolving
            if streamdetails.data is None:
                streamdetails.data = {}
            media_playlist_url = streamdetails.data.get("hls_media_playlist_url")
            if not media_playlist_url:
                try:
                    assert isinstance(streamdetails.path, str)  # for type checking
                    substream = await self.get_hls_substream(streamdetails.path)
                    media_playlist_url = substream.path
                    streamdetails.data["hls_media_playlist_url"] = media_playlist_url
                except Exception as err:  # noqa: BLE001 - metadata polling must never break playback
                    self.logger.warning(
                        "Failed to resolve HLS substream for metadata monitoring: %s", err
                    )
                    return

            # Fetch the media playlist
            timeout = ClientTimeout(total=0, connect=10, sock_read=30)
            try:
                async with mass.http_session_no_ssl.get(
                    encoded_request_url(media_playlist_url), timeout=timeout
                ) as resp:
                    resp.raise_for_status()
                    playlist_content = await resp.text()
            except ClientResponseError as err:
                # Session token likely expired (410/403) — drop cache so next poll re-resolves
                if err.status in (403, 410):
                    streamdetails.data.pop("hls_media_playlist_url", None)
                raise

            # The audio stays as far behind the live edge as the stream started, so the
            # metadata of what plays now is that far back in the playlist
            lines = playlist_content.strip().split("\n")
            entries = [line for line in lines if line.startswith("#EXTINF:")]
            if not entries:
                return
            line = entries[-1]
            start_seconds = streamdetails.data.get(STREAMDETAILS_HLS_START_SECONDS_KEY)
            if start_seconds:
                durations = [float(value) for value in _EXTINF_DURATION.findall("\n".join(entries))]
                if len(durations) == len(entries):
                    line = entries[-_segments_for_seconds(durations, start_seconds)]

            # Extract metadata from EXTINF line
            metadata = parse_extinf_metadata(line)

            # Build stream title from title and artist
            title = html.unescape(metadata.get("title", ""))
            artist = html.unescape(metadata.get("artist", ""))
            image_url = metadata.get("image") or metadata.get("artwork") or metadata.get("cover")
            if not artist and " - " in title:
                artist, title = title.split(" - ", 1)
            if title or artist:
                # Format as "Artist - Title"
                if artist and title:
                    stream_title = f"{artist} - {title}"
                elif title:
                    stream_title = title
                else:
                    stream_title = artist

                # Clean the stream title
                cleaned_title = clean_stream_title(stream_title)

                # Only update if changed
                if cleaned_title != streamdetails.stream_title and cleaned_title:
                    self.logger.log(
                        VERBOSE_LOG_LEVEL, "HLS Radio metadata updated: %s", cleaned_title
                    )
                    streamdetails.stream_title = cleaned_title
                    self._update_radio_stream_metadata(
                        streamdetails,
                        artist=artist or None,
                        title=title or cleaned_title,
                        image_url=image_url,
                    )

        except Exception as err:  # noqa: BLE001 - metadata polling must never break playback
            self.logger.debug("Error fetching HLS metadata: %s", err)

    @staticmethod
    def _normalize_reconnecting_urls(url: str | list[MultiPartPath]) -> list[str]:
        """Normalize a single URL or a sequence into a non-empty list."""
        if isinstance(url, str):
            return [url]
        if not url:
            msg = "Radio stream requires at least one URL"
            raise InvalidDataError(msg)
        return [part.path for part in url]

    async def _resolve_overlay_input(
        self, queue: PlayerQueue
    ) -> tuple[str, tuple[int, ...], bool] | None:
        """
        Resolve the queue's overlay source to the input for ffmpeg.

        Returns the input, the descriptors it needs and whether its certificate must be verified.

        Returns None (with a warning logged) when the source can not be resolved,
        so the caller can degrade to music-only playback. The caller closes the descriptors.
        """
        if not (mapping := queue.overlay_source):
            return None
        try:
            provider = self.mass.get_provider(mapping.provider)
            if provider is None:
                raise MediaNotFoundError(f"Provider {mapping.provider} is not available")  # noqa: TRY301 - handled by except below
            stream_prov = cast("AudioStreamMixin", provider)
            with request_priority(RequestPriority.HIGH):
                streamdetails = await stream_prov.get_stream_details(
                    mapping.item_id, MediaType.SOUND_EFFECT
                )
        except Exception as err:  # noqa: BLE001 - provider code, playback goes on without the overlay
            self.logger.warning(
                "Audio overlay source %s is unavailable (%s) - continuing without overlay",
                mapping.uri,
                str(err) or err.__class__.__name__,
            )
            return None
        if streamdetails.stream_type not in (StreamType.LOCAL_FILE, StreamType.HTTP) or not (
            isinstance(streamdetails.path, str)
        ):
            self.logger.warning(
                "Audio overlay source %s uses unsupported stream type %s "
                "- continuing without overlay",
                mapping.uri,
                streamdetails.stream_type,
            )
            return None
        if streamdetails.stream_type == StreamType.LOCAL_FILE and not await aiofiles.os.path.isfile(
            streamdetails.path
        ):
            # guard against stale sources: feeding a missing file to the mixer would
            # kill the whole (music) stream instead of just the overlay
            self.logger.warning(
                "Audio overlay source %s does not exist - continuing without overlay",
                streamdetails.path,
            )
            return None
        try:
            inputs, pass_fds = await self.open_local_files(streamdetails, [streamdetails.path])
        except AudioError as err:
            self.logger.warning(
                "Audio overlay source %s can not be read (%s) - continuing without overlay",
                mapping.uri,
                err,
            )
            return None
        return inputs[0], pass_fds, streamdetails.verify_ssl

    async def _add_remote_mp3_input_args(
        self,
        streamdetails: StreamDetails,
        audio_source: str | AsyncGenerator[bytes],
        extra_input_args: list[str],
        *,
        seeking: bool,
    ) -> None:
        """
        Add the ffmpeg input args that speed up starting or seeking a remote MP3.

        Skips a leading ID3 tag and, on a seek, lets ffmpeg jump by byte offset.
        Leaves the args alone for anything that is not a plain remote MP3.

        :param streamdetails: Details of the stream being launched.
        :param audio_source: The resolved ffmpeg input.
        :param extra_input_args: The ffmpeg input args collected so far, extended in place.
        :param seeking: Whether this launch seeks into the stream.
        """
        if (
            streamdetails.stream_type != StreamType.HTTP
            or not isinstance(audio_source, str)
            or not audio_source.startswith("http")
            # a provider-set input format brings its own -i, or the input is fetched by POST
            or "-f" in extra_input_args
            or "-post_data" in extra_input_args
        ):
            return
        audio_format = arriving_audio_format(streamdetails)
        mp3_types = (ContentType.MP3, ContentType.MPEG)
        is_mp3 = audio_format.content_type in mp3_types or (
            # the probe itself rejects an unknown format that turns out not to be MPEG audio
            audio_format.content_type == ContentType.UNKNOWN
            and audio_format.codec_type in (*mp3_types, ContentType.UNKNOWN)
        )
        if not is_mp3:
            return
        headers = ffmpeg_http_headers(extra_input_args)
        cache_key = (audio_source, frozenset(headers.items()))
        cached = self._mp3_seek_hints.get(cache_key)
        if cached is not None and (cached[1] is None or cached[1] > time.monotonic()):
            hints = cached[0]
            self._mp3_seek_hints.move_to_end(cache_key)
        else:
            probed = await probe_mp3_seek_hints(self.mass.http_session, audio_source, headers)
            retry_at: float | None = None
            if probed is None:
                self.logger.debug("Could not probe %s for seek hints", streamdetails.uri)
                retry_at = time.monotonic() + MP3_SEEK_PROBE_RETRY_SECONDS
            hints = probed or NO_SEEK_HINTS
            self._mp3_seek_hints[cache_key] = (hints, retry_at)
            self._mp3_seek_hints.move_to_end(cache_key)
            while len(self._mp3_seek_hints) > MP3_SEEK_HINTS_CACHE_SIZE:
                self._mp3_seek_hints.popitem(last=False)
        if hints.skip_bytes:
            self.logger.debug(
                "Skipping %s bytes of ID3 tag in %s", hints.skip_bytes, streamdetails.uri
            )
            extra_input_args += ["-skip_initial_bytes", str(hints.skip_bytes)]
        if seeking and hints.fastseek:
            # seeks by bitrate or the Xing TOC instead of decoding up to the position: exact for
            # CBR, while VBR lands seconds off with a TOC and can be minutes off without one
            add_input_fflag(extra_input_args, "+fastseek")
