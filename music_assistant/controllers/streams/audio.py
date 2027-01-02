"""
StreamsAudio: the audio sub-controller of the streams controller.

A queue item's stream details, buffer and decoded source, the queue streams with their
crossfades, volume normalization, and the output format and DSP of a player. Audio helpers
that need no MusicAssistant instance live in helpers/audio.py.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
import weakref
from collections import OrderedDict, deque
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Sequence,
)
from contextlib import aclosing, nullcontext, suppress
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol, cast
from weakref import WeakValueDictionary

import aiofiles
import aiofiles.os
import aiohttp
import shortuuid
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
    SpeakerDistanceFilter,
)
from music_assistant_models.enums import (
    ContentType,
    CrossfadeMode,
    MediaType,
    PlayerFeature,
    PlayerType,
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
    ProviderUnavailableError,
    QueueEmpty,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)
from music_assistant_models.media_items import (
    Album,
    Audiobook,
    AudioFormat,
    ItemMapping,
    Playlist,
    PodcastEpisode,
    Track,
)
from music_assistant_models.player_queue import PlayLogEntry

from music_assistant.constants import (
    CONF_BASS_MANAGEMENT,
    CONF_CROSSOVER_FREQUENCY,
    CONF_ENTRY_CROSSFADE_DIFFERENT_SAMPLE_RATES,
    CONF_ENTRY_VOLUME_NORMALIZATION_TARGET,
    CONF_HIGH_PASS_MAIN_SPEAKERS,
    CONF_OUTPUT_CHANNELS,
    CONF_PASSTHROUGH_FORMATS,
    CONF_STEREO_SOURCES,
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
    INTERNAL_PCM_FORMAT,
    MASS_LOGGER_NAME,
    MIN_CROSSFADE_DURATION,
    MULTI_CHANNEL_LAYOUTS,
    STEREO_SOURCES_FRONT_SPEAKERS,
    STREAM_STALL_TIMEOUT,
    STREAM_START_TIMEOUT,
    VERBOSE_LOG_LEVEL,
)
from music_assistant.controllers.player_queues.helpers import played_as_part_of_album
from music_assistant.controllers.streams.audio_analysis import (
    LOUDNESS_ANALYSIS_DOMAIN,
    LOUDNESS_PROVIDER_PRIORITY,
    PROVIDER_LOUDNESS_DOMAIN,
    RelatedLoudness,
    RelatedLoudnessBasis,
    is_same_loudness,
    stereo_mix_loudness,
)
from music_assistant.controllers.streams.audio_buffer import (
    AudioBuffer,
    AudioNotWanted,
    BufferUser,
    FilterLeadIn,
    max_buffer_seconds,
    read_position_ms,
)
from music_assistant.controllers.streams.audio_processing import (
    AudioOutputPlan,
    get_normalization_details,
)
from music_assistant.controllers.streams.constants import (
    CONF_ALLOW_CROSSFADE_SAME_ALBUM,
    CONF_BUFFER_SIZE,
    CONF_BUFFER_SIZE_DEFAULT,
    DEFAULT_VOLUME_NORMALIZATION_MODE,
    DSP_LIVE_AFTER_SAVE_SECONDS,
    DSP_LIVE_HEARD_MARGIN_SECONDS,
    FILE_HEAD_START,
    HLS_RADIO_INPUT_BURST,
    HLS_RADIO_INPUT_CATCHUP,
    HLS_RADIO_SEGMENT_RETRIES,
    ITEM_AUDIO_CODECS,
    LIVE_SOURCE_INPUT_BURST,
    LOUDNESS_ESTIMATE_WAIT_SECONDS,
    MIN_VOICE_OVER_DURATION,
    NEXT_ITEM_LEAD_SECONDS,
    NORMALIZATION_LIMITER_CEILING_DB,
    OUTCOME_ONLY_NORMALIZATION_MODES,
    STREAM_HEAD_START,
    STREAM_SLOT_MATCH_TIMEOUT,
    STREAM_SLOT_PLAYBACK_WAIT_TIMEOUT,
    STREAM_SLOT_WAIT_TIMEOUT,
    STREAMDETAILS_HLS_START_SECONDS_KEY,
    UNPLAYABLE_TRACK_MATCH_TIMEOUT,
    VOICE_OVER_RAMP,
    BufferMode,
    BufferSize,
    PacingProfile,
    get_standard_crossfade_duration,
    output_pace,
)
from music_assistant.controllers.streams.dsp_loudness import PlayerDspLoudness
from music_assistant.controllers.streams.errors import RadioStreamRefusedError
from music_assistant.controllers.streams.inband_titles import keep_title_state
from music_assistant.controllers.streams.item_claims import ItemClaim, ItemClaims
from music_assistant.controllers.streams.item_gain import (
    GainStage,
    ItemGain,
    ItemGains,
    corrected_gain,
)
from music_assistant.controllers.streams.ogg_handler import get_chained_ogg_stream
from music_assistant.controllers.streams.passthrough import (
    PassthroughFiles,
    selected_passthrough_formats,
)
from music_assistant.controllers.streams.radio import RadioStreams
from music_assistant.controllers.streams.smart_fades import SmartFadesMixer
from music_assistant.controllers.streams.smart_fades.fades import (
    FittedCrossFade,
    SmartFade,
    StandardCrossFade,
)
from music_assistant.controllers.streams.smart_fades.helpers import (
    SMART_CROSSFADE_DURATION,
    UNPLANNED_TAIL_DURATION,
)
from music_assistant.controllers.streams.source_length import (
    apply_measured_duration,
    confirmed_source_length,
    lookup_result,
    measured_or_reported_length,
    reported_source_length,
    take_source_length,
)
from music_assistant.controllers.streams.source_selection import SourceSelection
from music_assistant.controllers.streams.stream_sources import (
    QualityTier,
    StreamSourceMode,
    below_upgrade_quality,
    listed_as_unplayable,
    quality_tier,
    read_stream_source_policy,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import user_auth_context
from music_assistant.helpers.audio import (
    PCM_FULL_SCALE,
    arriving_audio_format,
    audio_source_silence_keepalive,
    build_concat_filelist,
    calculate_content_length,
    decoded_pcm_format,
    get_bit_rate,
    get_measured_duration,
    get_normalization_mode,
    get_parts_from_position,
    is_grouping_preventing_dsp,
    iter_pcm_slices,
    pcm_container_bit_depth,
    pcm_to_float,
    realtime_pcm_pacer,
    resample_pcm_audio,
    resolve_output_player_ids,
    store_measured_duration,
    take_aligned_pcm,
    two_channel_output_mode,
)
from music_assistant.helpers.buffered_generator import buffered
from music_assistant.helpers.compare import compare_item_ids
from music_assistant.helpers.dsp import (
    SUBWOOFER_BASS_GAIN,
    SUBWOOFER_LFE_GAIN,
    ComplexFilter,
    RoomCorrectionPreview,
    bass_to_lfe_filter,
    convolution_ir_ids,
    filter_to_ffmpeg_params,
    has_subwoofer,
    joined_chains_filter,
    lfe_limiter_filter,
    room_correction_params,
    speaker_delays,
    speaker_distances,
    speaker_pick_filter,
)
from music_assistant.helpers.dsp_loudness import loudness_params, plays_loudness
from music_assistant.helpers.ffmpeg import (
    FFMpeg,
    LiveOverlay,
    add_input_fflag,
    get_ffmpeg_layout_filter,
    get_ffmpeg_overlay_stream,
    get_ffmpeg_stereo_source_filter,
    get_ffmpeg_stream,
    get_fold_scale,
    get_stereo_mix_offset,
    get_stereo_source_lead_in,
    mask_ffmpeg_log,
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
    PlaylistItem,
)
from music_assistant.helpers.process import descriptor_path
from music_assistant.helpers.provider_access import (
    exact_provider,
    playback_sources,
    playback_sources_for,
    playback_user_or_stand_in,
    resolve_playback_user,
)
from music_assistant.helpers.throttle_retry import RequestPriority, request_priority
from music_assistant.helpers.util import (
    remove_file,
)
from music_assistant.models.media_capabilities import AudioSourceMixin, AudioStreamMixin
from music_assistant.models.music_provider import (
    MusicProvider,
    ProviderPlayingElsewhereError,
    ProviderStreamHeldError,
    ProviderStreamLimitError,
)

if TYPE_CHECKING:
    from music_assistant_models.auth import User
    from music_assistant_models.config_entries import ConfigValueType
    from music_assistant_models.media_items import (
        PlayableMediaItemType,
        ProviderMapping,
    )
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem
    from music_assistant_models.streamdetails import StreamDetails, TailOverlap

    from music_assistant.controllers.players.audio_source_sessions import AudioSourceSession
    from music_assistant.controllers.room_correction.models import StoredProfile
    from music_assistant.controllers.streams.audio_analysis import AudioAnalysisController
    from music_assistant.controllers.streams.smart_fades.models import CrossfadeTimingInfo
    from music_assistant.helpers.ffmpeg import FlowLayout
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player_protocol import PlayerProtocol
    from music_assistant.models.provider import Provider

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
# A subwoofer with a crossover of its own gets the bass of the main speakers of 5.1 or 7.1
# audio below this frequency: the full range of five or seven speakers together would keep
# its limiter busy.
OWN_CROSSOVER_BASS_TOP_HZ = 200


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
    # the running mix underneath the continuation: closing an unstarted generator
    # wrapper never runs its finally, so the source needs closing of its own
    source: AsyncGenerator[bytes] | None = None
    # Queue session the mix was made in; only a request of that session plays it
    session_id: str | None = None
    # the queue item the mix fades out of: the same item for the repeat of an item
    from_queue_item_id: str | None = None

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
    """Takes the points that divide the stream of a queue item with a fade at either end."""

    def lead_in_started(self, start_position: float) -> None:
        """
        Take the start of the item, for a stream that starts with the fade into it.

        :param start_position: The position in the item its stream counts from, in seconds.
        """

    def lead_in_ended(self, size: int, position_ms: int) -> None:
        """
        Take the point where the fade into the item ends and its own audio goes on.

        :param size: The bytes the stream has yielded up to this point.
        :param position_ms: The position in the item its own audio goes on from.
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


def _stream_sample_rates(player: PlayerProtocol, codec: ContentType, channels: int) -> list[int]:
    """
    Return the sample rates the PCM of a stream can be read in for a player.

    :param player: The player the stream is for.
    :param codec: The codec the stream goes out in.
    :param channels: The channel count of the stream (see `stream_channel_count`).
    """
    if channels > 2:
        # only the formats that list this many channels in the codec carry the stream
        return [sr for sr, _ in player.get_supported_sample_rates(codec, channels)]
    # those of the formats that list two channels
    return [sr for sr, _ in player.get_supported_sample_rates()]


def _item_sample_rate(
    player: PlayerProtocol, streamdetails: StreamDetails, codec: ContentType, channels: int
) -> int:
    """
    Return the sample rate a single queue item is read in for a player.

    :param player: The player the item is streamed to.
    :param streamdetails: The stream details of the item.
    :param codec: The codec the item goes out in.
    :param channels: The channel count of its stream (see `stream_channel_count`).
    """
    supported_sample_rates = _stream_sample_rates(player, codec, channels)
    # snap-down: pick the highest supported rate <= source. when the source rate
    # is below every supported rate (e.g. 22 kHz content on a 44.1k-only player),
    # fall back to the lowest supported rate instead of a hardcoded 48 kHz that
    # the player may not actually support.
    return max(
        (r for r in supported_sample_rates if r <= streamdetails.audio_format.sample_rate),
        default=min(supported_sample_rates),
    )


async def _continue_stream(head: bytes, stream: AsyncGenerator[bytes]) -> AsyncGenerator[bytes]:
    """
    Yield a stream from where its first reader stopped consuming it.

    :param head: What the first reader left of the last chunk it took.
    :param stream: The still-open stream, closed when this one ends.
    """
    try:
        if head:
            yield head
        async for chunk in stream:
            yield chunk
    finally:
        await stream.aclose()


def _item_pcm_format(audio_format: AudioFormat) -> AudioFormat:
    """
    Return the PCM format to decode an item outside a queue in.

    :param audio_format: The format the item is delivered in.
    :raises InvalidDataError: If an item is not delivered in this format.
    """
    if audio_format.content_type.is_pcm():
        return audio_format
    if audio_format.content_type not in ITEM_AUDIO_CODECS:
        msg = (
            f"An item is not delivered as {audio_format.content_type.value}, "
            f"only as raw PCM or {', '.join(ITEM_AUDIO_CODECS)}"
        )
        raise InvalidDataError(msg)
    bit_depth = pcm_container_bit_depth(audio_format.bit_depth)
    return AudioFormat(
        content_type=ContentType.from_bit_depth(bit_depth),
        sample_rate=audio_format.sample_rate,
        bit_depth=bit_depth,
        channels=audio_format.channels,
    )


async def _encode_item_audio(
    item_audio: AsyncGenerator[bytes], pcm_format: AudioFormat, audio_format: AudioFormat
) -> AsyncGenerator[bytes]:
    """
    Encode the audio of an item outside a queue.

    :param item_audio: The audio as raw PCM, closed when this stream ends.
    :param pcm_format: The format of that audio.
    :param audio_format: The format to encode it in.
    """
    async with aclosing(item_audio):
        # an item without audio raises its own error here, before there is an encoder to wrap it
        head = await anext(item_audio, b"")
        encoded = get_ffmpeg_stream(_continue_stream(head, item_audio), pcm_format, audio_format)
        async with aclosing(encoded):
            async for chunk in encoded:
                yield chunk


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


def tail_release_sizes(
    held_bytes: int, hold_target: int, frame_size: int, max_slice_bytes: int
) -> Iterator[int]:
    """
    Yield the sizes of the slices to release from a held tail, oldest audio first.

    Together they release everything above the hold target in whole frames, so what
    stays held is exactly the target however the audio came in.

    :param held_bytes: How many bytes are held right now.
    :param hold_target: How many bytes may stay held (see ``tail_hold_target``).
    :param frame_size: PCM frame size; ``max_slice_bytes`` must be a multiple of it.
    :param max_slice_bytes: The largest slice to release at once.
    """
    excess = (held_bytes - hold_target) // frame_size * frame_size
    while excess > 0:
        slice_size = min(excess, max_slice_bytes)
        yield slice_size
        excess -= slice_size


def pcm_frame_size(pcm_format: AudioFormat) -> int:
    """
    Return the size in bytes of one PCM frame: one sample of every channel.

    :param pcm_format: The PCM format of the audio.
    """
    return pcm_format.bit_depth // 8 * pcm_format.channels


def frame_aligned_pcm_size(seconds: float, pcm_format: AudioFormat) -> int:
    """
    Return the size in bytes of a duration of PCM audio, rounded down to whole frames.

    :param seconds: The duration.
    :param pcm_format: The PCM format of the audio.
    """
    frame_size = pcm_frame_size(pcm_format)
    return int(pcm_format.pcm_sample_size * seconds) // frame_size * frame_size


def fade_window_seconds(
    crossfade_mode: CrossfadeMode, standard_crossfade_duration: float, *, with_analysis: bool
) -> float:
    """
    Return the longest overlap a crossfade mode fades over, in seconds.

    :param crossfade_mode: The crossfade mode.
    :param standard_crossfade_duration: The configured standard crossfade duration.
    :param with_analysis: Whether a smart crossfade is planned from the analysis of the tracks.
    """
    if crossfade_mode == CrossfadeMode.SMART_CROSSFADE:
        return SMART_CROSSFADE_DURATION if with_analysis else UNPLANNED_TAIL_DURATION
    return standard_crossfade_duration


def held_tail_seconds(
    tail_overlap: TailOverlap | None,
    crossfade_mode: CrossfadeMode,
    standard_crossfade_duration: float,
    item_duration: float | None,
    *,
    with_analysis: bool,
) -> float:
    """
    Return how many seconds of an item's tail to hold back for the fade into the next item.

    A declared tail overlap is held exactly; otherwise the window of the crossfade mode,
    at most half the item. Zero when that is too short to carry a fade.

    :param tail_overlap: The overlap the item declares into the next item, when it is used.
    :param crossfade_mode: The mode of the fade out of the item.
    :param standard_crossfade_duration: The configured standard crossfade duration.
    :param item_duration: The duration of the item, if known.
    :param with_analysis: Whether a smart crossfade is planned from the analysis of the tracks.
    """
    if tail_overlap is not None:
        # a declared overlap is held back exactly
        if tail_overlap.duration < MIN_VOICE_OVER_DURATION:
            return 0
        return tail_overlap.duration
    window = fade_window_seconds(
        crossfade_mode, standard_crossfade_duration, with_analysis=with_analysis
    )
    window = min(window, int(item_duration / 2) if item_duration else window)
    # skip crossfade if buffer would be too small to be meaningful
    if window < MIN_CROSSFADE_DURATION:
        return 0
    return window


def min_fade_out_size(crossfade_mode: CrossfadeMode, pcm_format: AudioFormat) -> int:
    """
    Return the smallest held tail in bytes that a fade out of an item can be made from.

    :param crossfade_mode: The mode of the fade out of the item.
    :param pcm_format: The PCM format of the held tail.
    """
    return int(
        pcm_format.pcm_sample_size
        * (
            MIN_VOICE_OVER_DURATION
            if crossfade_mode == CrossfadeMode.VOICE_OVER
            else MIN_CROSSFADE_DURATION
        )
    )


def tail_crossfade_mode(queue_mode: CrossfadeMode, queue_item: QueueItem) -> CrossfadeMode:
    """
    Return how the end of a queue item mixes into the next item.

    :param queue_mode: The crossfade mode set on the queue.
    :param queue_item: The queue item, with its stream details resolved.
    """
    assert queue_item.streamdetails is not None
    if queue_item.streamdetails.tail_overlap is not None:
        # a declared overlap plays into the item it was planned against,
        # whatever the queue's crossfade setting
        return CrossfadeMode.VOICE_OVER
    if queue_item.media_type != MediaType.TRACK:
        return CrossfadeMode.DISABLED
    return queue_mode


def applied_crossfade_mode(smart_fade: SmartFade, requested_mode: CrossfadeMode) -> CrossfadeMode:
    """
    Return the crossfade mode a built fade really applies.

    :param smart_fade: The fade the mixer built for the requested mode.
    :param requested_mode: The mode the fade was built for.
    """
    # the mixer degrades to a standard fade when the smart one cannot be built
    if isinstance(smart_fade, StandardCrossFade) and not isinstance(smart_fade, FittedCrossFade):
        return CrossfadeMode.STANDARD_CROSSFADE
    return requested_mode


def fade_out_share_size(timing: CrossfadeTimingInfo, pcm_format: AudioFormat) -> int:
    """
    Return how many bytes at the start of a mix's output belong to the outgoing track.

    That is its pre-fade part and the overlap; what follows belongs to the incoming track.

    :param timing: The timing of the mix.
    :param pcm_format: The PCM format of the mix.
    """
    return frame_aligned_pcm_size(
        timing.pre_crossfade_duration + timing.crossfade_duration, pcm_format
    )


def fade_in_share_seconds(timing: CrossfadeTimingInfo) -> float:
    """
    Return how many seconds of the incoming track a mix uses.

    That is its trimmed start and the overlap; the incoming track goes on from there.

    :param timing: The timing of the mix.
    """
    return timing.fadein_trimmed_duration + timing.crossfade_duration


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


def _has_expired(streamdetails: StreamDetails) -> bool:
    """Return whether the time its provider gave the stream details has passed."""
    return streamdetails.created_at + streamdetails.expiration <= time.time()


def _serves_from_buffer(streamdetails: StreamDetails, seek_position_ms: int) -> bool:
    """Return whether an item plays from the buffer it has, without opening its source."""
    audio_buffer: AudioBuffer | None = streamdetails.buffer
    return (
        audio_buffer is not None
        and not audio_buffer.has_error
        and audio_buffer.is_valid(seek_position_ms)
    )


def _renew_source(streamdetails: StreamDetails, fresh: StreamDetails) -> None:
    """
    Point stream details at the source of fresh ones, and keep everything else they hold.

    :param streamdetails: The stream details to update.
    :param fresh: The stream details the provider gave for the same item just now.
    """
    streamdetails.stream_type = fresh.stream_type
    streamdetails.audio_format = fresh.audio_format
    streamdetails.decoded_audio_format = fresh.decoded_audio_format
    streamdetails.path = fresh.path
    streamdetails.data = (
        keep_title_state(streamdetails.data, fresh.data)
        if streamdetails.media_type == MediaType.RADIO
        else fresh.data
    )
    streamdetails.size = fresh.size
    streamdetails.extra_input_args = fresh.extra_input_args
    streamdetails.decryption_key = fresh.decryption_key
    streamdetails.verify_ssl = fresh.verify_ssl
    streamdetails.can_seek = fresh.can_seek
    streamdetails.allow_seek = fresh.allow_seek
    streamdetails.expiration = fresh.expiration
    streamdetails.created_at = fresh.created_at


class _StartGain(NamedTuple):
    """The gain in dB an item starts at, and the one its estimated loudness asks for, if any."""

    gain: float
    estimate: float | None = None


class _FlowLog(list[PlayLogEntry]):
    """The play log of one flow stream, which knows whether that stream still runs."""

    running = True


class ReadAhead:
    """
    Hold back the playback reports of a queue item stream that is read ahead of its playback.

    The stream reports nothing to its provider until its reader calls ``start_playback``, as
    the first audio goes out to the player. A stream that ends before that leaves its item as
    if it never streamed. Until then the stream reads no further than its buffer keeps the
    audio it starts at.
    """

    def __init__(
        self, audio: StreamsAudio, streamdetails: StreamDetails, from_item_start: bool
    ) -> None:
        """
        Initialize the reports of a stream that is about to be read ahead.

        :param audio: Audio sub-controller that reports the playback to the provider.
        :param streamdetails: Stream details of the item the stream plays.
        :param from_item_start: Whether the stream plays the item from its start.
        """
        self._audio = audio
        self._streamdetails = streamdetails
        self._from_item_start = from_item_start
        self.playing = asyncio.Event()
        self.start_reported = False

    def start_playback(self) -> None:
        """Report the start of the playback, as the first audio of the stream goes out."""
        self.playing.set()
        self.start_reported = self._audio._notify_provider_stream_started(
            self._streamdetails, self._from_item_start
        )


class _IncomingFadePrefetcher:
    """
    Collect the incoming track's fade-in while the outgoing track's tail is held back.

    A flow stream emits nothing while it gathers the audio a transition blends in, so the
    player hears that wait as lost lead. Gathering it alongside the held-back tail instead
    of after it keeps audio flowing right up to the transition. The collected audio and the
    still-open stream, with a read still in flight, are handed over together, so the track
    is decoded exactly once and the seam is a plain continuation.
    """

    def __init__(
        self,
        audio: StreamsAudio,
        pcm_format: AudioFormat,
        session_id: str | None,
        flow_layout: FlowLayout | None = None,
    ) -> None:
        """
        Initialize the prefetcher for one flow stream.

        :param audio: Audio sub-controller used to open the incoming track's stream.
        :param pcm_format: Shared PCM format of the flow stream.
        :param session_id: Queue session that owns the flow stream.
        :param flow_layout: The layout of a multi-channel player the flow stream is built in.
        """
        self._audio = audio
        self._pcm_format = pcm_format
        self._session_id = session_id
        self._flow_layout = flow_layout
        self._queue_item_id: str | None = None
        self._streamdetails: StreamDetails | None = None
        self._audio_buffer: AudioBuffer | None = None
        self._seek_position = 0
        self._stream: AsyncGenerator[bytes] | None = None
        self._read_ahead: ReadAhead | None = None
        self._chunks: deque[bytes] = deque()
        self._target = 0
        self._failed = False
        self._collected_at_handover = 0
        self._lead_in: FilterLeadIn | None = None
        self._lead_in_at_handover: FilterLeadIn | None = None
        self._task: asyncio.Task[None] | None = None
        self._pending_read: asyncio.Task[bytes] | None = None

    def ensure_started(
        self,
        queue: PlayerQueue,
        queue_item: QueueItem,
        crossfade_mode: CrossfadeMode,
        standard_crossfade_duration: int,
        *,
        with_analysis: bool,
    ) -> None:
        """
        Start collecting the next track's fade-in when it can be served from its buffer.

        Does nothing when a prefetch is already running or the next track is not prepared
        yet, so this is safe (and cheap) to call for every chunk of the outgoing track.

        :param queue: Queue being streamed.
        :param queue_item: Queue item whose tail is currently held back.
        :param crossfade_mode: Crossfade mode selected for this queue item.
        :param standard_crossfade_duration: Configured standard overlap in seconds.
        :param with_analysis: Whether a smart crossfade is planned from the analysis of the tracks.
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
            # its buffer hands out each second once, and the fade needs the first ones
            or not streamdetails.allow_seek
            or (audio_buffer := cast("AudioBuffer | None", streamdetails.buffer)) is None
            or audio_buffer.has_error
            or not audio_buffer.is_valid()
        ):
            return
        overlap: float
        if tail_overlap is not None:
            overlap = tail_overlap.duration + VOICE_OVER_RAMP
        else:
            overlap = fade_window_seconds(
                crossfade_mode, standard_crossfade_duration, with_analysis=with_analysis
            )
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
        self._audio_buffer = audio_buffer
        self._seek_position = seek_position
        self._chunks = deque()
        self._read_ahead = ReadAhead(self._audio, streamdetails, from_item_start=not seek_position)
        # one of its own: the item before still plays, so this read starts on nothing
        self._lead_in = FilterLeadIn(get_stereo_source_lead_in)
        self._stream = self._audio.get_queue_item_stream(
            next_item,
            pcm_format=self._pcm_format,
            seek_position=seek_position,
            playback_speed=cast("float", next_item.extra_attributes.get("playback_speed", 1.0)),
            raise_on_error=False,
            session_id=self._session_id,
            prepared_buffer=audio_buffer,
            read_ahead=self._read_ahead,
            lead_in=self._lead_in,
            flow_layout=self._flow_layout,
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
        # stop collecting without waiting for the read in flight, which a source that
        # delivers just in time completes up to a chunk later: the flow stream takes that
        # read over and continues the same generator from there
        await self._stop_collecting()
        assert self._audio_buffer is not None
        if (
            self._failed
            or (self._streamdetails is not None and self._streamdetails.stream_error)
            # a read that waits for the track to play does not see that its audio is gone
            or self._audio_buffer.has_error
            or self._audio_buffer.cancelled
        ):
            await self.close()
            return None
        chunks, stream, read_ahead = self._chunks, self._stream, self._read_ahead
        pending_read = self._pending_read
        assert stream is not None
        assert read_ahead is not None
        self._collected_at_handover = sum(len(chunk) for chunk in chunks)
        self._lead_in_at_handover = self._lead_in
        self._reset()
        return self._replay(chunks, stream, read_ahead, pending_read)

    @property
    def collected_at_handover(self) -> int:
        """Return how many bytes the last handover already had in hand."""
        return self._collected_at_handover

    def would_start_on(self, lead_in: FilterLeadIn) -> bool:
        """
        Return whether the stream that is read ahead would have started on a held end.

        :param lead_in: Holds the end of the item that plays before the one read ahead.
        """
        return self._lead_in is not None and lead_in.holds_start_of(self._lead_in)

    @property
    def lead_in_at_handover(self) -> FilterLeadIn:
        """Return the lead-in that takes the end of the stream handed over last."""
        assert self._lead_in_at_handover is not None
        return self._lead_in_at_handover

    async def close(self) -> None:
        """Abandon a pending prefetch and release the incoming track's stream."""
        # stop the collector before dropping the handles, so a task still running
        # cannot write into the state a next prefetch starts from
        await self._stop_collecting()
        if self._stream is not None:
            await self._close_stream(self._stream, self._pending_read)
        self._reset()

    # --- Private methods ---

    def _reset(self) -> None:
        """Drop the handles of the current prefetch so a next one can start."""
        self._task = None
        self._pending_read = None
        self._stream = None
        self._read_ahead = None
        self._lead_in = None
        self._queue_item_id = None
        self._streamdetails = None
        self._audio_buffer = None
        self._seek_position = 0
        self._chunks = deque()
        self._target = 0
        self._failed = False

    async def _stop_collecting(self) -> None:
        """Stop the collector, leaving a read it has in flight running."""
        if self._task is None:
            return
        self._task.cancel()
        # gather consumes the collector's own cancellation but still lets a
        # cancellation of this task through, so a stopped flow really stops
        await asyncio.gather(self._task, return_exceptions=True)

    async def _collect(self, stream: AsyncGenerator[bytes], chunks: deque[bytes]) -> None:
        """Read the incoming track until the fade-in target is reached."""
        collected = 0
        try:
            while collected < self._target:
                self._pending_read = asyncio.ensure_future(anext(stream))
                # shielded: stopping the collector leaves the read to the handover
                chunk = await asyncio.shield(self._pending_read)
                self._pending_read = None
                chunks.append(chunk)
                collected += len(chunk)
        except StopAsyncIteration:
            # the target is kept clear of the track's end, so running out here means the
            # source gave up early and the flow stream is better off opening it again
            self._failed = True
        except Exception as err:  # noqa: BLE001 - see the comment below
            # the flow stream opens the track itself rather than inheriting a dead stream
            self._failed = True
            self._audio.logger.warning("Failed to prefetch the incoming fade-in: %s", err)

    async def _replay(
        self,
        chunks: deque[bytes],
        stream: AsyncGenerator[bytes],
        read_ahead: ReadAhead,
        pending_read: asyncio.Task[bytes] | None,
    ) -> AsyncGenerator[bytes]:
        """Yield the collected audio, then continue from the same stream."""
        try:
            # the track plays from the first audio handed on, not from when it was collected
            read_ahead.start_playback()
            while chunks:
                yield chunks.popleft()
            if pending_read is not None:
                try:
                    chunk = await pending_read
                except StopAsyncIteration:
                    return
                pending_read = None
                yield chunk
            async for chunk in stream:
                yield chunk
        finally:
            await self._close_stream(stream, pending_read)

    @staticmethod
    async def _close_stream(
        stream: AsyncGenerator[bytes], pending_read: asyncio.Task[bytes] | None
    ) -> None:
        """Close the incoming track's stream, cancelling a read of it still in flight."""
        if pending_read is not None:
            # a stream cannot be closed while a read of it runs
            pending_read.cancel()
            await asyncio.gather(pending_read, return_exceptions=True)
        await stream.aclose()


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
        """
        Start the analysis of the source, if any provider follows it.

        :param audio_analysis: The controller that runs the analysis.
        :param logger: The logger a failure of the analysis is logged to.
        :param source_session: The live source session the stream plays.
        :param stream_session_id: Token of the stream request the stream was opened with.
        :param streamdetails: The stream details of the source.
        :param pcm_format: PCM format of the audio that will be fed.
        """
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
        # the gains of the items that play with Automatic normalization on an estimate
        self.item_gains = ItemGains()
        self.passthrough_files = PassthroughFiles(self)
        # the ids of the stream details of the items played as part of an album that started
        # playing; an id leaves with its stream details
        self._album_items_started: set[int] = set()
        self._crossfade_handover: dict[str, CrossfadeHandover] = {}
        # queue_id -> (item the fade is being built for, set once its data is stored).
        # The speaker asks for the next item's url before the outgoing stream is done,
        # so without this the handoff is a race the fade loses.
        self._crossfade_pending: dict[str, tuple[str, asyncio.Event]] = {}
        self._item_claims = ItemClaims(mass)
        self._radio = RadioStreams(mass, self.logger)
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
        # by their id: the stream details whose next stream from the item's start begins a new
        # playback, as their playback ended or the queue starts the item over
        self._new_playback_pending: WeakValueDictionary[int, StreamDetails] = WeakValueDictionary()
        self._source_selection = SourceSelection(mass, self.logger)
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
        # the open single item streams with the stage of each queue session, in the order
        # they started
        self._open_item_stages: dict[tuple[str, str], list[object]] = {}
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
        head_start: float | None = None,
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
        :param head_start: Seconds of audio the stream hands over ahead of playback, None for
            the head start of a buffered track. A change that would be heard later than it plus
            `DSP_LIVE_HEARD_MARGIN_SECONDS` restarts playback.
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
        buffered_head_start = STREAM_HEAD_START[PacingProfile.BUFFERED]
        max_heard_in = max(head_start or 0.0, buffered_head_start) + DSP_LIVE_HEARD_MARGIN_SECONDS
        stream = self._live_dsp_stream(
            handover,
            audio_input,
            dsp_config_id,
            get_output_plan,
            rest,
            heard_at,
            playing,
            max_heard_in,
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
            *(handler(dsp_config_id, heard_late) for handler in list(self._live_dsp_handlers)),
            return_exceptions=True,
        )
        answers: list[LiveDspAnswer] = []
        for result in results:
            if isinstance(result, BaseException):
                # a stream that failed to take the change counts as one that did not, so the
                # caller restarts playback and every stream of the config gets the same DSP
                self.logger.error(
                    "A stream of %s failed to take a DSP change",
                    dsp_config_id,
                    exc_info=result,
                )
                answers.append(LiveDspAnswer(taken=False))
            elif result is not None:
                answers.append(result)
        if (
            not answers
            or not all(answer.taken for answer in answers)
            or self.plays_without_stage(dsp_config_id)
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
        ) and not self.plays_without_stage(dsp_config_id)

    def plays_without_stage(self, dsp_config_id: str) -> bool:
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

    def player_dsp_active(self, dsp_config_id: str) -> bool:
        """Return whether a player's DSP is switched on or its room correction plays."""
        return self._get_dsp_config(dsp_config_id).enabled or self._room_correction_plays(
            dsp_config_id
        )

    def dsp_read_since(self, dsp_config_id: str, moment: float) -> bool:
        """Return whether a stream started on a player's DSP config after a moment."""
        read = self._dsp_read_at.get(dsp_config_id)
        return read is not None and read[1] > moment

    def resolve_player_dsp_config_id(self, player: PlayerProtocol) -> str:
        """
        Return the player identifier that supplies the effective DSP config.

        :param player: The protocol whose DSP config source should be resolved.
        """
        return player.player.player_id if player.player else player.protocol_id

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
            await self._identify_passthrough(queue_item, streamdetails)
            self.mass.streams.audio_analysis.record_related_items(
                streamdetails, queue_item.media_item
            )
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
        when it plays the account for someone other than the owner this playback is for. As a
        last resort, another queue whose playback holds the only slot is stopped when the
        provider's take-over setting lets this start do so (see
        PlayerQueuesController.has_stream_slot_to_take_over).
        Other AudioErrors propagate as on a direct buffer request.

        :param queue_item: Queue item whose source should be buffered.
        :param seek_position_ms: Position in milliseconds to start from.
        :param reason: Caller context for logging (e.g. 'prepare_next', 'streaming').
        :param capacity_wait_timeout: Total seconds to spend waiting for source capacity.
        :param allow_provider_match: Whether an on-demand cross-provider match may widen
            the candidates when all are saturated.
        :param take_over_slots: Whether another queue may be made to give up the slot it
            holds, as a paused queue, one playing the account for someone else or one whose
            playback this start takes over does.
        :param consumer_connected: Reports whether the consumer this audio is for is still
            connected; once it reports False, no source is opened for it.
        :param user: The party the buffer is for, which uses it from here until it calls
            ``release``. Without one this call only waits for the buffer, which keeps nothing.
        :return: The buffer, or None when the consumer reported it left, the queue no longer
            wants audio for the item, or a call without a user is for an item that is
            passed through.
        :raises ProviderStreamLimitError: If no source slot becomes available within the budget.
        :raises ProviderStreamHeldError: If another player's playback holds the only slot of the
            source and the item needs a new one, refused without waiting.
        """
        # the file of such an item goes to the player without being decoded. A user reads the
        # decoded audio, for a stream that carries the item some other way
        if user is None and self._passes_through(queue_item):
            return None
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
        filter_params: Sequence[str | ComplexFilter] | None = None,
        chunk_seconds: float = 1.0,
        source_wait_timeout: float | None = STREAM_SLOT_WAIT_TIMEOUT,
        slot_holder: AudioBuffer | None = None,
        channel_conform: bool = True,
        input_burst: float = LIVE_SOURCE_INPUT_BURST,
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
        :param channel_conform: Widen or fold the channel count before the filters.
            False when those filters already place the channels.
        :param input_burst: Seconds a live AudioSource that needs pacing may run ahead of
            playback speed.
        :raises ProviderStreamLimitError: If the provider has no free slot within the timeout.
        """
        media_args = (streamdetails, pcm_format, seek_position, filter_params, chunk_seconds)
        media_stream = (
            self._get_restarting_radio_media_stream(*media_args)
            if streamdetails.media_type == MediaType.RADIO
            else self._get_media_stream(*media_args, slot_holder, channel_conform, input_burst)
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

    async def get_item_stream(
        self,
        item: Track | Audiobook | PodcastEpisode | str,
        audio_format: AudioFormat,
        seek_position: int,
        queue_id: str | None,
        request_user: User | None,
    ) -> AsyncGenerator[bytes]:
        """
        Get the audio of one media item, at playback speed.

        :param item: The item to stream, or its uri.
        :param audio_format: The format to deliver the audio in.
        :param seek_position: Position in seconds to start from.
        :param queue_id: The queue the audio is for, None when it is for no queue.
        :param request_user: The user the audio is for without a queue, None for anonymous
            playback.
        """
        pcm_format = _item_pcm_format(audio_format)
        user = request_user
        if queue_id is not None:
            user = await resolve_playback_user(self.mass, queue_id)
        media_item = await self._get_item_with_end(item, user)
        buffer_size = BufferSize(
            self.mass.config.get_raw_core_config_value(
                "streams", CONF_BUFFER_SIZE, CONF_BUFFER_SIZE_DEFAULT
            )
        )
        # read as far ahead as the buffer of a queue does, in chunks of a second: a source gives
        # its stream slot back once it is read, which at playback speed takes as long as the item
        item_audio = buffered(
            self._get_item_audio(media_item, pcm_format, seek_position, queue_id, user),
            buffer_size=max_buffer_seconds(buffer_size, pcm_format),
            min_buffer_before_yield=1,
        )
        # Do not remove this pacing to "fix" slow buffering. See the usage policy.
        pace, _, catchup = output_pace(PacingProfile.BUFFERED)
        # ahead of the encoder: only the size of PCM tells how long it plays
        item_audio = realtime_pcm_pacer(
            item_audio,
            pcm_format,
            FILE_HEAD_START[PacingProfile.BUFFERED],
            pace,
            catchup=catchup,
        )
        if not audio_format.content_type.is_pcm():
            item_audio = _encode_item_audio(item_audio, pcm_format, audio_format)
        async with aclosing(item_audio):
            async for chunk in item_audio:
                yield chunk

    async def get_item_download(
        self,
        item: Track | Audiobook | PodcastEpisode | str,
        audio_format: AudioFormat,
        request_user: User | None,
    ) -> AsyncGenerator[bytes]:
        """
        Get the audio of one media item from the user's own files, as fast as it can be read.

        :param item: The item to download, or its uri.
        :param audio_format: The format to deliver the audio in.
        :param request_user: The user the audio is for, None for no one in particular.
        """
        pcm_format = _item_pcm_format(audio_format)
        media_item = await self._get_item_with_end(item, request_user)
        item_audio = self._get_item_audio(
            media_item, pcm_format, 0, None, request_user, own_files_only=True
        )
        if not audio_format.content_type.is_pcm():
            item_audio = _encode_item_audio(item_audio, pcm_format, audio_format)
        async with aclosing(item_audio):
            async for chunk in item_audio:
                yield chunk

    def get_reconnecting_radio_stream(self, url: str) -> AsyncGenerator[bytes]:
        """
        Yield continuous radio stream data, automatically reconnecting on disconnect.

        :param url: URL of the radio stream.
        """
        return self._radio.get_reconnecting_radio_stream(url)

    async def get_hls_substream(self, url: str) -> PlaylistItem:
        """Select the (highest quality) HLS substream for given HLS playlist/URL."""
        return await self._radio.get_hls_substream(url)

    async def get_multi_file_stream(
        self,
        streamdetails: StreamDetails,
        seek_position: int = 0,
    ) -> AsyncGenerator[bytes]:
        """
        Return audio stream for a concatenation of multiple files.

        :param streamdetails: Stream details whose path is the list of parts to play.
        :param seek_position: The position to seek to in seconds.
        :raises InvalidDataError: When the path of the stream details is not a list of parts.
        """
        if not isinstance(streamdetails.path, list):
            raise InvalidDataError("Multi-file streamdetails requires a list of MultiPartPath")
        parts, seek_position = get_parts_from_position(streamdetails.path, seek_position)
        # ffmpeg seeks in the first part as it opens it when its duration shows it holds the
        # position; otherwise ffmpeg reads the parts up to the position and drops that audio
        first_part_duration = parts[0].duration
        inpoint = (
            seek_position if first_part_duration and seek_position < first_part_duration else 0
        )
        files_list, pass_fds = await self.open_local_files(
            streamdetails, [part.path for part in parts]
        )

        # concat input files
        temp_file = f"/tmp/{shortuuid.random(20)}.txt"  # noqa: S108
        concat_args = ["-safe", "0", "-f", "concat", "-i", temp_file]
        if seek_position > inpoint:
            concat_args += ["-ss", str(seek_position)]
        try:
            async with aiofiles.open(temp_file, "w") as f:
                await f.write(
                    build_concat_filelist(
                        files_list, verify_ssl=streamdetails.verify_ssl, inpoint=inpoint
                    )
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
                extra_input_args=concat_args,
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

    def get_player_output_plan(  # noqa: PLR0913, PLR0915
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
        channels: Sequence[SpeakerChannel] | None = None,
        wire_channels: int | None = None,
        player_channels: Collection[SpeakerChannel] | None = None,
        with_subwoofer: bool = False,
        stereo_source: bool = False,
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
        :param channels: The channels a speaker of the multi-channel player plays, in the
            order it is sent them, in place of the configured output channels. From a 5.1 or
            7.1 `input_format`, which holds the audio in the layout of that player, the plan
            puts out those channels alone. A speaker on the LFE and other channels of such a
            format gets on its LFE the plan of the subwoofer and on the others that of a
            main speaker.
        :param wire_channels: The channel count a speaker on one channel is sent from a 5.1
            or 7.1 `input_format`, with its channel in each of them. None for one.
        :param player_channels: Every channel that multi-channel player has a speaker for. Of
            the speaker distances only those of its speakers count then. None for a player
            that plays every channel of `input_format`.
        :param with_subwoofer: Whether the subwoofer of that multi-channel player plays along,
            which takes over the bass of this speaker.
        :param stereo_source: Whether a 5.1 or 7.1 `input_format` of that multi-channel player
            holds a mono or stereo source. The subwoofer then plays the bass of the front
            pair, which holds the bass of such a source however it is placed, and one with a
            crossover of its own gets the full range of that pair.
        :param publish: False to keep the plan out of the playback details, for a plan that a
            stream has not taken yet.
        """
        # what a speaker picks out of the 5.1 or 7.1 stream of its multi-channel player
        picked = (
            tuple(channels)
            if channels is not None and input_format.channels in MULTI_CHANNEL_LAYOUTS
            else None
        )
        if picked is not None and len(picked) > 1 and SpeakerChannel.LFE in picked:
            # it plays what a main speaker and a subwoofer of their own play: both plans, so
            # that every filter works per channel on what it does for those two
            speaker_plan = partial(
                self.get_player_output_plan,
                protocol_id,
                input_format,
                output_format,
                handoff_format=handoff_format,
                session_id=session_id,
                queue_item_id=queue_item_id,
                player_channels=player_channels,
                stereo_source=stereo_source,
            )
            mains = tuple(channel for channel in picked if channel != SpeakerChannel.LFE)
            main_plan = speaker_plan(
                shared_player_ids=shared_player_ids,
                queue_id=queue_id,
                channels=mains,
                with_subwoofer=True,
                publish=publish,
            )
            # a subwoofer plays along with the main speakers, which report for their player
            subwoofer_plan = speaker_plan(channels=(SpeakerChannel.LFE,), publish=False)
            joined = joined_chains_filter(
                [
                    (main_plan.filter_params, [picked.index(channel) for channel in mains]),
                    (subwoofer_plan.filter_params, [picked.index(SpeakerChannel.LFE)]),
                ],
                len(picked),
            )
            return replace(main_plan, filter_params=[joined], dsp_param_count=0)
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
        # of a stereo stream a speaker on one channel plays that channel, any other all of it
        channel = channels[0] if channels is not None and len(channels) == 1 else None
        splits_bass = channel == SpeakerChannel.LFE or with_subwoofer
        # the subwoofer plays the deep notes itself, also in a set that splits the bass itself
        virtual_bass = not splits_bass and not (
            player and player.player and has_subwoofer(player.player.state.channel_layout)
        )
        correction = self._room_correction_filters(
            dsp_config_id, player, input_format, virtual_bass=virtual_bass
        )
        if correction is not None:
            filter_params.extend(correction[0])
            room_correction = correction[1]
        # ahead of the DSP of the player, which then works on what each speaker plays
        bass_management: list[str | ComplexFilter] = []
        if picked is None:
            bass_management = self._get_bass_management_params(player, protocol_id, input_format)
            filter_params.extend(bass_management)
        elif splits_bass:
            filter_params.extend(
                self._get_crossover_params(
                    protocol_id,
                    input_format,
                    subwoofer=channel == SpeakerChannel.LFE,
                    stereo_source=stereo_source,
                )
            )
        if (
            player
            and not dsp.enabled
            and is_grouping_preventing_dsp(player)
            and self.player_dsp_active(dsp_config_id)
        ):
            dsp_state = DSPState.DISABLED_BY_UNSUPPORTED_GROUP
        else:
            dsp_state = DSPState.ENABLED if dsp.enabled else DSPState.DISABLED

        enabled_filters = [dsp_filter for dsp_filter in dsp.filters if dsp_filter.enabled]
        # a neutral filter (0 dB gain, centered balance) emits no params; exclude
        # it so it is not reported as an active, non-bit-perfect stage
        effective_filters: list[DSPFilter] = []
        loudness_bass: float | None = None
        speaker_delays_ms: dict[AudioChannel, float] = {}
        if correction and not dsp.enabled:
            # a correction pushes loud audio over full scale, and no filter of the user follows it
            limiter = SafetyLimiterFilter(enabled=True)
            filter_params.extend(filter_to_ffmpeg_params(limiter, input_format, ir_dir="", irs={}))
            effective_filters.append(limiter)
        if dsp.enabled:
            ir_dir = os.path.join(self.mass.storage_path, DSP_IRS_DIRNAME)
            irs = {record["ir_id"]: record for record in self.mass.config.get_dsp_irs()}
            # FFmpeg widens a mono stream ahead of these filters, unless it goes out in one channel
            mono_widened = (handoff_format or output_format).channels > 1
            for dsp_filter in enabled_filters:
                if isinstance(dsp_filter, LoudnessFilter):
                    # reported apart from the filters, which older models fail to read with it
                    loudness_bass = self.dsp_loudness.bass_db(dsp_config_id, dsp)
                    if loudness_bass is not None:
                        filter_params.extend(loudness_params(loudness_bass))
                    continue
                if isinstance(dsp_filter, SpeakerDistanceFilter):
                    if player_channels is not None:
                        # a distance stays stored for a speaker the player no longer has
                        dsp_filter = replace(  # noqa: PLW2901
                            dsp_filter,
                            distances=speaker_distances(dsp_filter, player_channels),
                        )
                    # reported apart from the filters, which older models fail to read with it
                    for name, samples in speaker_delays(dsp_filter, input_format).items():
                        speaker_delays_ms[AudioChannel(name)] = round(
                            samples * 1000 / input_format.sample_rate, 2
                        )
                    filter_params.extend(
                        filter_to_ffmpeg_params(dsp_filter, input_format, ir_dir=ir_dir, irs=irs)
                    )
                    continue
                if isinstance(dsp_filter, ConvolutionFilter):
                    missing = [
                        ir_id
                        for ir_id in convolution_ir_ids(dsp_filter, input_format.channels)
                        if ir_id not in irs
                    ]
                    # ffmpeg fails to open the graph if the impulse response file is gone,
                    # which costs the player all audio, so drop the filter instead
                    if missing:
                        self.logger.warning(
                            "Skipping the convolution filter of player %s: "
                            "impulse response %s is not stored",
                            protocol_id,
                            missing[0],
                        )
                        continue
                params = filter_to_ffmpeg_params(
                    dsp_filter, input_format, ir_dir=ir_dir, irs=irs, mono_widened=mono_widened
                )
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
            and (
                (
                    (source := self.mass.players.audio_sources.get(queue_id)) is not None
                    and source.playback_session_id == session_id
                )
                or (
                    (queue_data := self.mass.player_queues.queue_data_or_none(queue_id)) is not None
                    and queue_data.session_id == session_id
                )
            )
        ):
            # only the first plan of the session a queue or a live source is in tells what its
            # stream started with
            self._dsp_read_at[dsp_config_id] = (session_id, time.monotonic())

        channel_value = (
            SPEAKER_CHANNEL_OUTPUT.get(channel, "stereo")
            if channel is not None
            else self.get_output_channels(player, protocol_id)
        )
        if picked is not None:
            # every main speaker feeds the subwoofer, as both sides of a stereo stream do
            source_channel = AudioChannel.ALL if channel == SpeakerChannel.LFE else None
            filter_params.append(speaker_pick_filter(picked, input_format.channels, wire_channels))
            if channel == SpeakerChannel.LFE:
                # the bass of the main speakers and the LFE together pass full scale. Last, so
                # that the speaker is sent nothing above it, whatever the DSP of the player adds
                limiter = SafetyLimiterFilter(enabled=True, ceiling=0)
                filter_params.extend(
                    filter_to_ffmpeg_params(limiter, input_format, ir_dir="", irs={})
                )
        else:
            source_channel, channel_params = self._get_channel_selection_params(
                channel_value, input_format, (handoff_format or output_format).channels
            )
            filter_params.extend(channel_params)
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
                loudness_bass_db=loudness_bass,
                speaker_delays_ms=speaker_delays_ms,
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
            alters_audio=(
                splits_bass
                and any(
                    self._get_crossover_params(protocol_id, input_format, subwoofer=subwoofer)
                    for subwoofer in (True, False)
                )
            )
            # a preview has no profile name to tell it by
            or bool(correction and correction[0])
            or bool(bass_management),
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

        WAV goes out as raw PCM to a player that does not read its header (see
        `PlayerProtocol.reads_wav_header`).

        :param output_format_str: The codec the player asked for.
        :param player: The player the audio is encoded for.
        :param content_sample_rate: Sample rate of the internal PCM being encoded.
        :param content_bit_depth: Bit depth of the internal PCM being encoded.
        :param media_type: Media type being streamed.
        :param source_bit_depth: Bit depth of the source (see ``bit_depth_of_source``), which
            is not the same as ``content_bit_depth`` once the internal PCM is widened for
            processing.
        """
        return self._output_format(
            output_format_str,
            player,
            content_sample_rate,
            content_bit_depth,
            media_type,
            source_bit_depth,
        )

    def get_output_channels(self, player: PlayerProtocol | None, protocol_id: str) -> str:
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
        return self._get_rendering_protocol_value(
            player, protocol_id, CONF_OUTPUT_CHANNELS, "stereo"
        )

    def get_stereo_sources(self, player: PlayerProtocol) -> str:
        """
        Return how a stereo or mono source plays in the 5.1 or 7.1 stream of a protocol.

        Front speakers only, all speakers or upmix, stored where the output channels of that
        protocol are (see `get_output_channels`).

        :param player: The protocol that renders the audio.
        """
        return self._get_rendering_protocol_value(
            player, player.protocol_id, CONF_STEREO_SOURCES, STEREO_SOURCES_FRONT_SPEAKERS
        )

    def get_passthrough_format_ids(self, player: PlayerProtocol) -> list[str]:
        """
        Return the formats a protocol is set to get passed through, by `PassthroughFormat.format_id`.

        Stored where the output channels of that protocol are (see `get_output_channels`).

        :param player: The protocol that renders the audio.
        """
        no_formats: list[str] = []
        return self._get_rendering_protocol_value(
            player, player.protocol_id, CONF_PASSTHROUGH_FORMATS, no_formats
        )

    def requested_channel_count(self, player: PlayerProtocol, codec: ContentType) -> int:
        """
        Return the channel count a player asks for in a codec: 2, 6 (5.1) or 8 (7.1).

        More than two when its output channels setting asks for that layout and its playable
        formats list it for the codec, whoever it plays with (see `stream_channel_count`).

        :param player: The protocol that renders the audio.
        :param codec: The codec the audio goes out in.
        """
        output_channels = self.get_output_channels(player, player.protocol_id)
        channels = next(
            (count for count, layout in MULTI_CHANNEL_LAYOUTS.items() if layout == output_channels),
            2,
        )
        if channels == 2 or not any(
            playable.codec == codec and channels in playable.channels
            for playable in player.playable_formats
        ):
            return 2
        return channels

    def stream_channel_count(self, player: PlayerProtocol, codec: ContentType) -> int:
        """
        Return the channel count of the stream a player gets in a codec: 2, 6 (5.1) or 8 (7.1).

        More than two only for a player that plays alone at this moment and asks for that
        layout in the codec (see `requested_channel_count`). Every item of such a stream
        plays in that layout.

        :param player: The protocol that renders the stream.
        :param codec: The codec the stream goes out in.
        """
        channels = self.requested_channel_count(player, codec)
        if channels == 2:
            return 2
        # one stream for several players stays stereo: that of a group, of a player that
        # leads others and of one that plays along
        if player.type == PlayerType.GROUP:
            return 2
        if (device := player.player) is not None and (
            device.group_members or device.active_group or device.synced_to
        ):
            return 2
        return channels

    def queue_item_channel_count(self, queue_item: QueueItem) -> int:
        """
        Return the channel count of the stream a queue item plays in (see `stream_channel_count`).

        For a protocol that pulls its audio in a channel count of its own
        (`PlayerProtocol.pull_channel_count`), the most it pulls a source in.

        :param queue_item: The queue item, which plays on the player of its queue.
        """
        return self._queue_channel_count(
            queue_item.queue_id,
            lambda protocol: [self.mass.streams.queue_item_codec(protocol, queue_item)],
        )

    def queue_channel_count(self, queue_id: str) -> int:
        """
        Return the most channels a track can play in on the player of a queue: 2, 6 or 8.

        For whoever chooses what to play before there is an item with stream details, whose
        own stream can be narrower (see `queue_item_channel_count`).

        :param queue_id: The queue, stereo when it has no player that can play.
        """
        return self._queue_channel_count(queue_id, self.mass.streams.track_codecs)

    def pulled_level_offset(self, streamdetails: StreamDetails, channels: int) -> float | None:
        """
        Return the gain in dB that brings a pulled item to the level its stereo mix plays at.

        For a protocol that pulls a queue item by itself (`StreamsController.get_stream()`) in
        more than two channels: it plays at the gain of its stereo mix, so a player that plays
        it unfolded is this much too loud. Ask it once the item gave its first audio.

        :param streamdetails: The stream details of the item.
        :param channels: The channel count the item is pulled in.
        :return: None for an item whose gain does not follow from a loudness, which has no
            level to be brought to.
        """
        if streamdetails.volume_normalization_mode not in (
            VolumeNormalizationMode.DYNAMIC,
            VolumeNormalizationMode.MEASUREMENT_ONLY,
        ):
            return None
        audio_buffer = cast("AudioBuffer | None", streamdetails.buffer)
        return self._unfolded_level_offset(streamdetails, audio_buffer, channels)

    def item_output_format(
        self, output_codec: ContentType, player: PlayerProtocol, streamdetails: StreamDetails
    ) -> AudioFormat:
        """
        Return the format a single queue item will be streamed to a player in.

        For whoever needs it before the stream of the item is asked for.

        :param output_codec: The codec the item is streamed in.
        :param player: The player the audio is encoded for.
        :param streamdetails: The stream details of the item.
        """
        return self._output_format(
            output_codec.value,
            player,
            _item_sample_rate(
                player,
                streamdetails,
                output_codec,
                self.stream_channel_count(player, output_codec),
            ),
            # the depth an item is processed in is never below that of its source
            INTERNAL_PCM_FORMAT.bit_depth,
            streamdetails.media_type,
            bit_depth_of_source(streamdetails),
        )

    async def select_pcm_format(
        self,
        player: PlayerProtocol,
        streamdetails: StreamDetails,
        crossfade_enabled: bool,
        overlay_active: bool = False,
        dsp_stage: bool = False,
        output_codec: ContentType | None = None,
    ) -> AudioFormat:
        """
        Select the internal PCM format for streaming a single queue item.

        Used by the per-item (non-flow) stream path. The sample rate is the highest
        rate the player supports that is <= the source rate, so the source is never
        upsampled. The bit depth follows the source unless audio processing
        (crossfade, the audio overlay, volume normalization, DSP) is active — those need
        F32 headroom to avoid clipping/precision loss. Surround sources are folded down to
        stereo, unless the stream plays in 5.1 or 7.1 (see `stream_channel_count`): every
        source then plays in that layout.
        Realtime AudioSource items skip all processing and get a pure passthrough
        format (source rate/bit depth when the player supports them).

        :param player: The player requesting the stream.
        :param streamdetails: Stream details for the current item.
        :param crossfade_enabled: Whether crossfade is enabled for this stream.
        :param overlay_active: Whether an audio overlay will be mixed into this stream.
        :param dsp_stage: Whether the stream can get the live DSP stage, which takes float PCM.
        :param output_codec: The codec the stream goes out in, as the url of its request
            names it. When omitted, the codec the player is streamed this kind of media in.
        """
        if output_codec is None:
            output_codec = player.output_codec_for(streamdetails.media_type)
        stream_channels = self.stream_channel_count(player, output_codec)
        if streamdetails.media_type == MediaType.AUDIO_SOURCE:
            return self._select_audio_source_pcm_format(
                player,
                streamdetails,
                _stream_sample_rates(player, output_codec, stream_channels),
                stream_channels,
            )
        output_sample_rate = _item_sample_rate(player, streamdetails, output_codec, stream_channels)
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
            # fold surround sources down to stereo right at the decode step: unless the
            # stream plays in 5.1 or 7.1 its output carries two channels, so a wider PCM
            # format only makes every bytes-to-seconds sum on the stream come out short
            channels=min(streamdetails.audio_format.channels, 2),
        )
        if crossfade_enabled or overlay_active:
            pcm_format.channels = 2
        if stream_channels > 2:
            return replace(pcm_format, channels=stream_channels, output_format_str="")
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
        output_codec: ContentType | None = None,
    ) -> AudioFormat:
        """
        Select the internal PCM format for a Queue Flow Mode stream.

        Used by the gapless flow path that stitches multiple queue items into one
        continuous PCM stream, which keeps this format for all its items. The sample
        rate is the first track's rate, snapped to a rate every player supports.
        The bit depth follows the first track's source unless audio processing is active
        (then F32 for headroom), avoiding an unnecessary up-convert to 32-bit when none of
        the consumers will benefit from it. When the first item is a realtime AudioSource,
        a pure passthrough format is used so the source audio is delivered with minimum
        overhead and latency. The stream is stereo, or 5.1 or 7.1 for a single player that
        plays that layout (see `stream_channel_count`).

        :param player: The player the flow stream is being prepared for.
        :param start_streamdetails: Stream details of the first track in the flow. When
            omitted the sample rate is the fallback rate (or the highest supported one)
            and the bit depth defaults to F32.
        :param crossfade_enabled: Whether the queue will use crossfade transitions.
        :param overlay_active: Whether an audio overlay will be mixed into the stream.
        :param fallback_sample_rate: Preferred rate when the first item format is unknown.
        :param output_players: All players consuming the shared PCM stream. Their common
            sample rates and processing requirements determine the session format.
        :param dsp_stage: Whether the stream can get the live DSP stage, which takes float PCM.
        :param output_codec: The codec the stream goes out in, as the url of its request
            names it. When omitted, the codec of the playback quality of the player.
        """
        players = tuple(output_players) if output_players is not None else (player,)
        if not players:
            raise AudioError("At least one output player is required")
        if output_codec is None:
            output_codec = player.output_codec
        channels = self.stream_channel_count(players[0], output_codec) if len(players) == 1 else 2
        supported_sample_rates = sorted(
            set.intersection(
                *(set(_stream_sample_rates(item, output_codec, channels)) for item in players)
            )
        )
        if not supported_sample_rates:
            raise AudioError("Output players do not share a supported sample rate")
        if start_streamdetails is not None and (
            start_streamdetails.media_type == MediaType.AUDIO_SOURCE
        ):
            return self._select_audio_source_pcm_format(
                player, start_streamdetails, supported_sample_rates, channels
            )
        # anchor the flow at the starting track's sample rate; if the player doesn't
        # natively support it, upsample to the closest higher supported rate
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
            channels=channels,
        )

    async def get_audio_source_stream(
        self,
        streamdetails: StreamDetails,
        pcm_format: AudioFormat,
        raise_on_error: bool = True,
        display_name: str | None = None,
        source_session: AudioSourceSession | None = None,
        stream_session_id: str | None = None,
        input_burst: float = LIVE_SOURCE_INPUT_BURST,
    ) -> AsyncGenerator[bytes]:
        """
        Get the realtime PCM stream for a live AudioSource.

        AudioSources are live/realtime: bytes flow at the producer's pace, with
        no pre-buffering, no loudness hydration, no volume normalization, no
        crossfade/fade-in, no playback-speed shift, no next-track preload. The
        path stays as small as possible to keep end-to-end latency low. A source
        whose stream details set ``needs_pacing`` is held to playback speed.

        Fast path: when the source PCM format already matches the consumer's
        ``pcm_format``, or only differs from it in integer samples where the
        consumer takes floating point, no ffmpeg is in the data path.

        Slow path: when formats differ, ffmpeg resamples/recodes the stream
        via ``get_media_stream``.

        :param streamdetails: The stream details of the source to stream.
        :param pcm_format: Output PCM format the consumer wants.
        :param raise_on_error: Re-raise stream errors instead of swallowing them.
        :param display_name: Name to identify the source by in the logs.
        :param source_session: The live source session this stream plays, whose audio the
            analysis providers that may analyse the source follow while it streams.
        :param stream_session_id: Token of the stream request that claimed source_session
            for this stream; its analysis follows only that claim.
        :param input_burst: Seconds a source that needs pacing may run ahead of playback speed.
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
            async with aclosing(
                self._iter_audio_source_pcm(
                    streamdetails,
                    pcm_format,
                    source_session.player_id if source_session is not None else None,
                    input_burst,
                )
            ) as pcm:
                async for chunk in pcm:
                    bytes_received += len(chunk)
                    if analysis_tap is not None:
                        analysis_tap.feed(chunk)
                    yield chunk
        except AudioError as err:
            streamdetails.stream_error = True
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

    async def get_queue_item_stream(  # noqa: C901, PLR0912, PLR0913, PLR0915
        self,
        queue_item: QueueItem,
        pcm_format: AudioFormat,
        seek_position: float = 0,
        playback_speed: float = 1.0,
        raise_on_error: bool = True,
        session_id: str | None = None,
        prepared_buffer: AudioBuffer | None = None,
        exact_seek: bool = False,
        consumer_connected: Callable[[], bool] | None = None,
        seek_position_ms: int | None = None,
        read_ahead: ReadAhead | None = None,
        continues_play_from_start: bool = False,
        lead_in: FilterLeadIn | None = None,
        flow_layout: FlowLayout | None = None,
        pulled: bool = False,
    ) -> AsyncGenerator[bytes]:
        """
        Get the (PCM) audio stream for a single queue item.

        Audio is always served from the AudioBuffer which stores raw decoded PCM.
        Volume normalization and other filters are applied on-the-fly when reading
        from the buffer.

        :param queue_item: The queue item to stream, with its stream details resolved.
        :param pcm_format: The PCM format of the output.
        :param seek_position: The position to start at in seconds.
        :param playback_speed: The speed to play the item at (1.0 is normal speed).
        :param raise_on_error: Raise when the item fails to stream, instead of logging it and
            ending the stream.
        :param session_id: Queue session this stream plays in, which owns processing-detail
            updates.
        :param prepared_buffer: Existing buffer that must be used without opening a new source.
        :param exact_seek: Preserve millisecond precision instead of user-seek quantization.
        :param consumer_connected: Reports whether the consumer of this stream is still
            connected; once it reports False before the source is opened, the stream ends
            without audio and without marking the item.
        :param seek_position_ms: The position to start at in whole milliseconds, read
            exactly; takes the place of ``seek_position``.
        :param read_ahead: For a stream that is read ahead of its playback: holds back its
            reports to the provider until the reader starts that playback.
        :param continues_play_from_start: Whether the stream continues a play of the item from
            its start, whose audio up to the seek position its consumer had from elsewhere.
        :param lead_in: For a stream that plays its items back to back: holds the end of the
            item that played right before this one, and takes the end of this one.
        :param flow_layout: For an item of a continuous stream that is built in the layout of
            a multi-channel player: the layout the item is brought into, in the channel
            count ``pcm_format`` has.
        :param pulled: Whether a protocol pulls the item by itself as raw PCM. It then plays at
            the gain of its stereo mix in every channel count, and the protocol brings the
            players that play it unfolded to the level of that mix (`pulled_level_offset`).
        """
        streamdetails = queue_item.streamdetails
        assert streamdetails
        if seek_position_ms is not None:
            seek_position, exact_seek = seek_position_ms / 1000, True

        # streamdetails are cached and reused for retries; reset this so an earlier
        # failure does not stick.
        streamdetails.stream_error = False

        logger = self.logger.getChild("queue_item_stream")

        # the item is this stream's from here on, whichever buffer it has or gets: also
        # while the stream waits for the item's lock, for a source slot or for its first read
        claim = ItemClaim(
            f"stream of {queue_item.name}",
            session_id or self._item_claims.playback_session(queue_item),
        )
        buffer_user = BufferUser(claim.name)
        self._item_claims.move_claim(claim, queue_item)
        # the lookup of the loudness estimate, with the stream details it was started for
        loudness_estimate: tuple[StreamDetails, asyncio.Task[RelatedLoudness | None]] | None = None
        # the lookup of the loudness of the album the item plays as part of
        album_loudness: asyncio.Task[float | None] | None = None
        try:
            # hydrate loudness from audio analysis (just-in-time, so that a measurement
            # completed during a previous play is picked up here). A live analyzer run
            # may have already populated streamdetails.loudness in memory — don't clobber
            # that, and don't clobber a value set upstream by the music provider.
            if streamdetails.loudness is None and not self._stored_loudness_is_estimate(
                streamdetails
            ):
                if analysis := await self.mass.streams.audio_analysis.get_audio_analysis(
                    streamdetails.item_id,
                    streamdetails.provider,
                    media_type=streamdetails.media_type,
                    # provider loudness wins; the builtin measurement is the per-field fallback
                    priority=LOUDNESS_PROVIDER_PRIORITY,
                ):
                    if analysis.loudness_integrated is not None:
                        streamdetails.loudness = round(analysis.loudness_integrated, 2)
                    if analysis.loudness_album is not None and streamdetails.loudness_album is None:
                        streamdetails.loudness_album = round(analysis.loudness_album, 2)

            # re-evaluate normalization mode: the background loudness analyzer may have
            # updated streamdetails.loudness since get_stream_details was called
            if streamdetails.queue_id:
                streamdetails.volume_normalization_mode = self._resolve_normalization_mode(
                    streamdetails, streamdetails.queue_id
                )
            if self._album_loudness_would_apply(streamdetails):
                # looked up while the buffer gets ready, like the estimate below
                album_loudness = asyncio.create_task(self._get_album_loudness(queue_item))
            if (
                streamdetails.volume_normalization_mode == VolumeNormalizationMode.DYNAMIC
                and self.item_gains.get(streamdetails) is None
                and self._get_album_run_gain(queue_item) is None
            ):
                # looked up while the buffer gets ready, so it never delays the first audio
                loudness_estimate = (
                    streamdetails,
                    asyncio.create_task(
                        self._get_related_loudness(streamdetails, queue_item.media_item)
                    ),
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
            filter_params, gain_stage, gain_correct = await self._prepare_volume_normalization(
                queue_item,
                streamdetails,
                audio_buffer,
                seek_position_ms,
                loudness_estimate,
                album_loudness,
                # a pulled item keeps the gain of its stereo mix, see `pulled_level_offset`
                0.0
                if pulled
                else self._unfolded_level_offset(
                    streamdetails, audio_buffer, pcm_format.channels, flow_layout
                ),
            )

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
            read_filters: list[str | ComplexFilter] = [*filter_params]
            channel_conform = True
            placement_lead_in: FilterLeadIn | None = None
            if layout_filter := self._layout_filter(
                queue_item, audio_buffer, pcm_format.channels, flow_layout
            ):
                # after the volume normalization of the item, in place of the widening or
                # the fold of its channels, which FFmpeg would run ahead of every filter
                read_filters.append(layout_filter)
                channel_conform = False
            if isinstance(layout_filter, ComplexFilter):
                # the placement of a stereo source has a memory, so it starts on the audio
                # that came before and leaves its end for the read after it
                placement_lead_in = (
                    lead_in if lead_in is not None else FilterLeadIn(get_stereo_source_lead_in)
                )
            if lead_in is not None and placement_lead_in is None:
                # this read leaves no end for the next one to start on
                lead_in.clear()
            media_stream_gen = audio_buffer.get_stream(
                output_format=pcm_format,
                seek_position_ms=seek_position_ms,
                filter_params=read_filters or None,
                exact_seek=exact_seek,
                gain_stage=gain_stage,
                channel_conform=channel_conform,
                lead_in=placement_lead_in,
                # a fade-in starts on silence, and another speed changes the number of frames
                start_on_lead_in=not streamdetails.fade_in and playback_speed == 1.0,
                # a gain stage has given its gain ahead of the filters
                filter_gain=(gain_correct or 0.0) if gain_stage is None else 0.0,
                playing=read_ahead.playing if read_ahead else None,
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
                        if read_ahead is None:
                            start_reported = self._notify_provider_stream_started(
                                streamdetails,
                                from_item_start=seek_position_ms == 0 or continues_play_from_start,
                            )
                    # trigger pre-buffering of the next item well before end
                    # to ensure the raw PCM is ready when the next item needs to be streamed.
                    # tracks and sound effects are files that fill their buffer right away;
                    # live sources (radio, audio_source) open an upstream connection that would
                    # sit idle and likely time out before the player actually consumes it.
                    # For a realtime source the fill-complete signal usually prepares the next
                    # item first; this trigger covers a fill that completed before the player
                    # fetched the item.
                    if (
                        not next_buffer_triggered
                        and streamdetails.duration
                        and (bytes_received / pcm_format.pcm_sample_size + seek_position)
                        >= streamdetails.duration - NEXT_ITEM_LEAD_SECONDS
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
                if bytes_received == 0 and not isinstance(
                    err, ProviderStreamLimitError | RadioStreamRefusedError
                ):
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
                logger.log(
                    VERBOSE_LOG_LEVEL,
                    "stream %s for %s in %.2f seconds - seconds streamed/buffered: %.2f",
                    "aborted" if not finished else "finished",
                    streamdetails.uri,
                    asyncio.get_event_loop().time() - stream_started_at,
                    seconds_streamed,
                )
                # a stream read ahead of a playback that never started was never heard
                if read_ahead is None or read_ahead.playing.is_set():
                    streamdetails.seconds_streamed = seconds_streamed
                    if finished:
                        self._new_playback_pending[id(streamdetails)] = streamdetails
                    self._notify_provider_streamed(
                        streamdetails,
                        finished,
                        seconds_streamed,
                        read_ahead.start_reported if read_ahead else start_reported,
                    )
                # closed here rather than by the garbage collector, so the buffer sees
                # this reader leave when the stream ends
                await media_stream_gen.aclose()
        finally:
            if loudness_estimate is not None and not loudness_estimate[1].done():
                loudness_estimate[1].cancel()
            if album_loudness is not None and not album_loudness.done():
                album_loudness.cancel()
            self._item_claims.move_claim(claim, None)
            buffer_user.release()

    async def get_queue_item_stream_with_smartfade(  # noqa: C901, PLR0912, PLR0913, PLR0915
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
        pulled: bool = False,
        with_analysis: bool = True,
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
        :param pulled: Whether a protocol pulls the stream as raw PCM
            (`StreamsController.get_stream()`). The next item is then mixed in only when the
            protocol pulls it in the channel count of this stream
            (`PlayerProtocol.pull_channel_count`).
        :param with_analysis: Whether a smart crossfade is planned from the analysis of the tracks.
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
        else:
            crossfade_buffer_duration = held_tail_seconds(
                tail_overlap,
                crossfade_mode,
                standard_crossfade_duration,
                streamdetails.duration,
                with_analysis=with_analysis,
            )
        frame_size = pcm_frame_size(pcm_format)
        crossfade_buffer_size = frame_aligned_pcm_size(crossfade_buffer_duration, pcm_format)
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
        exact_buffer_seek = handover is not None
        if handover:
            if handover.from_queue_item_id == queue_item.queue_item_id:
                # the fade into the next play of an item that repeats itself moves the start of
                # the play that runs
                self.mass.player_queues.keep_play_start(queue_item, handover.elapsed_time_offset)
            # reported media-time (TRIM + CF) is decoupled from the raw buffer seek below (X)
            streamdetails.seek_position = handover.elapsed_time_offset
            if marks is not None:
                marks.lead_in_started(handover.elapsed_time_offset)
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
            session_id=session_id,
            exact_seek=exact_buffer_seek,
            consumer_connected=consumer_connected,
            seek_position_ms=start_ms,
            pulled=pulled,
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
                for slice_size in tail_release_sizes(
                    len(tail_window), hold_target, frame_size, pcm_format.pcm_sample_size
                ):
                    pcm_slice = bytes(tail_window[:slice_size])
                    yield pcm_slice
                    bytes_written += len(pcm_slice)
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
                    if next_queue_item.streamdetails is None:
                        raise InvalidDataError(
                            f"No streamdetails for next queue item {next_queue_item.queue_item_id}"
                        )
                    # prevent our next track from being overwritten while preloading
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
        min_fade_out_bytes = min_fade_out_size(crossfade_mode, pcm_format)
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
                len(tail_window) >= min_fade_out_bytes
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
                    output_codec=self.mass.streams.queue_item_codec(renderer, next_queue_item),
                )
                next_channels = next_pcm.channels
                if pulled:
                    # a protocol that pulls its audio picks the width of each item itself
                    next_channels = (
                        renderer.pull_channel_count(
                            arriving_audio_format(next_queue_item.streamdetails).channels
                        )
                        or next_channels
                    )
                # a mix has one layout and its end is the start of the next stream, so two
                # streams of different widths play gapless instead
                crossfade_allowed = next_channels == pcm_format.channels and self.crossfade_allowed(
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
                        with_analysis=with_analysis,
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
                fade_in_buffer_size = frame_aligned_pcm_size(fade_in_buffer_duration, pcm_format)
                # initialized before the try block — the except handler reads it
                first_part_written = 0
                try:
                    smart_fade = await self.smart_fades_mixer.build(
                        fade_in_streamdetails=next_queue_item.streamdetails,
                        fade_out_streamdetails=streamdetails,
                        pcm_format=pcm_format,
                        standard_crossfade_duration=standard_crossfade_duration,
                        mode=transition_mode,
                        with_analysis=with_analysis,
                        fade_out_data=fade_out_data,
                        fade_in_bytes_len=fade_in_buffer_size,
                    )
                    applied_mode = applied_crossfade_mode(smart_fade, transition_mode)
                    crossfade_timing = smart_fade.timing_info
                    next_handover = CrossfadeHandover(
                        stream=None,
                        fade_in_media_duration=0.0,
                        pcm_format=pcm_format,
                        queue_item_id=next_queue_item.queue_item_id,
                        crossfade_mode=applied_mode,
                        elapsed_time_offset=fade_in_share_seconds(crossfade_timing)
                        * fade_in_playback_speed,
                        session_id=session_id,
                        from_queue_item_id=queue_item.queue_item_id,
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
                            pulled=pulled,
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
                    fadeout_share_bytes = fade_out_share_size(crossfade_timing, pcm_format)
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
                        next_handover.stream = _continue_stream(split_leftover, mix_stream)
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
            apply_measured_duration(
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

    async def get_queue_flow_stream(  # noqa: C901, PLR0912, PLR0915
        self,
        queue: PlayerQueue,
        start_queue_item: QueueItem,
        pcm_format: AudioFormat,
        session_id: str | None = None,
        consumer_connected: Callable[[], bool] | None = None,
        flow_layout: FlowLayout | None = None,
    ) -> AsyncGenerator[bytes]:
        """
        Get a flow stream of all tracks in the queue as raw PCM audio.

        Yields audio in the given pcm_format, in chunks of varying size. Every item
        plays in that format; the stream ends before a radio station or a live source.

        :param queue: Queue being streamed.
        :param start_queue_item: First queue item in the flow stream.
        :param pcm_format: Shared PCM format for the complete flow stream.
        :param session_id: Queue session that owns processing-detail updates.
        :param consumer_connected: Reports whether the consumer of this stream is still
            connected; once it reports False, the stream ends before its next item and
            does not report the queue completed.
        :param flow_layout: The layout of a multi-channel player to build the stream in:
            every item is brought into it, in the channel count ``pcm_format`` has.
        """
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
        flow_log = _FlowLog()
        replaced_log = pq_data.flow_mode_stream_log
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
            standard_crossfade_duration = get_standard_crossfade_duration(self.mass)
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
        incoming_prefetcher = _IncomingFadePrefetcher(
            self, pcm_format, flow_session_id, flow_layout
        )
        # the end of the item that plays, for the item that plays right after it
        lead_in = FilterLeadIn(get_stereo_source_lead_in)
        # this stream's claim on the track it selected, which no other stream can take away
        flow_claim = ItemClaim(f"flow stream of {queue.display_name}", flow_session_id)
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
                self._item_claims.move_claim(flow_claim, queue_track)

                if self._flow_stream_needs_restart(queue_track):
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
                    incoming_mode = CrossfadeMode.DISABLED
                else:
                    incoming_mode = self.mass.streams.get_crossfade_mode(queue)
                    standard_crossfade_duration = get_standard_crossfade_duration(self.mass)
                with_analysis = self.mass.streams.plans_smart_fades(queue.queue_id)
                # the item before fades into this one as the queue is set; a declared
                # overlap only concerns this item's own tail, into the item after it
                item_crossfade_mode = tail_crossfade_mode(incoming_mode, queue_track)
                tail_overlap = queue_track.streamdetails.tail_overlap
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
                crossfade_buffer_duration = held_tail_seconds(
                    tail_overlap,
                    item_crossfade_mode,
                    standard_crossfade_duration,
                    queue_track.streamdetails.duration,
                    with_analysis=with_analysis,
                )
                frame_size = pcm_frame_size(pcm_format)
                crossfade_buffer_size = frame_aligned_pcm_size(
                    crossfade_buffer_duration, pcm_format
                )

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
                            with_analysis=with_analysis,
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
                        incoming_crossfade_size = frame_aligned_pcm_size(
                            incoming_duration, pcm_format
                        )
                        collect_resident = incoming_audio_buffer.duration_available
                        build_started = asyncio.get_event_loop().time()
                        crossfade_smart_fade = await self.smart_fades_mixer.build(
                            fade_in_streamdetails=queue_track.streamdetails,
                            fade_out_streamdetails=last_streamdetails,
                            pcm_format=pcm_format,
                            standard_crossfade_duration=standard_crossfade_duration,
                            mode=transition_mode,
                            with_analysis=with_analysis,
                            fade_out_data=last_fadeout_part,
                            fade_in_bytes_len=incoming_crossfade_size,
                        )
                        build_seconds = asyncio.get_event_loop().time() - build_started
                        timing_info = crossfade_smart_fade.timing_info
                        applied_mode = applied_crossfade_mode(crossfade_smart_fade, transition_mode)
                        if isinstance(crossfade_smart_fade, StandardCrossFade):
                            # A standard fade blends its overlap and passes everything after it
                            # through untouched, so only the overlap has to be in hand before
                            # the transition can start. Holding back the rest buys nothing and
                            # keeps the player waiting - the other fades take their full window,
                            # which streams through them as it arrives.
                            incoming_crossfade_size = min(
                                incoming_crossfade_size,
                                frame_aligned_pcm_size(
                                    fade_in_share_seconds(timing_info), pcm_format
                                ),
                            )
                        queue_track.streamdetails.seek_position = (
                            raw_seek_position
                            + fade_in_share_seconds(timing_info) * track_playback_speed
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

                if last_fadeout_part:
                    # the item fades in over the one before: it does not start on its end
                    lead_in.clear()
                elif (
                    incoming_prefetcher.would_start_on(lead_in)
                    and (track_buffer := queue_track.streamdetails.buffer) is not None
                    and track_buffer.is_valid(int(raw_seek_position * 1000))
                ):
                    # the item starts on the end of the one before, which the read that
                    # was started ahead of it did not have: it is read again, from a buffer
                    # that still holds its start. Any other read ahead goes on as it is
                    await incoming_prefetcher.close()
                item_stream = await incoming_prefetcher.take(queue_track, int(raw_seek_position))
                prefetched_size = incoming_prefetcher.collected_at_handover if item_stream else 0
                if item_stream is None:
                    item_stream = self.get_queue_item_stream(
                        queue_track,
                        pcm_format=pcm_format,
                        seek_position=int(raw_seek_position),
                        playback_speed=track_playback_speed,
                        raise_on_error=False,
                        session_id=flow_session_id,
                        prepared_buffer=incoming_audio_buffer,
                        lead_in=lead_in,
                        flow_layout=flow_layout,
                    )
                else:
                    lead_in = incoming_prefetcher.lead_in_at_handover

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
                                with_analysis=with_analysis,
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
                            fadeout_share = fade_out_share_size(fadeout_timing, pcm_format)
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
                                # the track starts on silence again, and leaves its end
                                # for the item behind it
                                lead_in = FilterLeadIn(get_stereo_source_lead_in)
                                fallback_stream = self.get_queue_item_stream(
                                    queue_track,
                                    pcm_format=pcm_format,
                                    seek_position=int(raw_seek_position),
                                    playback_speed=track_playback_speed,
                                    raise_on_error=False,
                                    session_id=flow_session_id,
                                    lead_in=lead_in,
                                    flow_layout=flow_layout,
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

                        # yield everything above the current holdback window, in whole
                        # frames, so the window is cut at exactly its size; the slice
                        # can run short of a whole second, so credit what is actually
                        # yielded - a nominal full-second credit inflates the play log
                        # and pins the queue's position mapping to the wrong track
                        for slice_size in tail_release_sizes(
                            len(crossfade_buffer), hold_target, frame_size, pcm_sample_size
                        ):
                            pcm_slice = bytes(crossfade_buffer[:slice_size])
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
                min_fade_out_bytes = min_fade_out_size(item_crossfade_mode, pcm_format)
                if len(crossfade_buffer) >= min_fade_out_bytes and self.crossfade_allowed(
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
                    apply_measured_duration(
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
            flow_log.running = False
            # a request that ends before it finished an item, while the stream it replaced
            # still runs, only probed the url: hand the play log back to that stream
            if (
                pq_data.flow_mode_stream_log is flow_log
                and not _superseded()
                and all(entry.seconds_streamed is None for entry in flow_log)
                and isinstance(replaced_log, _FlowLog)
                and replaced_log.running
            ):
                pq_data.flow_mode_stream_log = replaced_log
            self._item_claims.move_claim(flow_claim, None)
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
        Mix the queue's audio overlay (sound effect) into the given PCM stream.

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
            async with aclosing(
                get_ffmpeg_overlay_stream(
                    audio_input=audio_input,
                    overlay_input=overlay_input,
                    pcm_format=pcm_format,
                    overlay_volume=queue.overlay_volume,
                    chunk_size=pcm_format.pcm_sample_size,
                    pass_fds=pass_fds,
                    verify_ssl=verify_ssl,
                )
            ) as mixed_stream:
                async for chunk in mixed_stream:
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
        next_item = next_queue_item or self.mass.player_queues.get_next_item(
            queue_item.queue_id, queue_item.queue_item_id
        )
        if any(item and self._passes_through(item) for item in (queue_item, next_item)):
            self.logger.debug("Skipping crossfade: an item that is passed through has no mix")
            return False
        if queue_item.streamdetails and (tail_overlap := queue_item.streamdetails.tail_overlap):
            # a declared overlap plays only into the track it was planned against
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

    def mark_new_playback(self, queue_item: QueueItem) -> None:
        """
        Report the next stream of a queue item from its start as a new playback.

        For a queue that plays an item from its start again: its stream details can still be
        those of the playback before, which reported its start already.

        :param queue_item: The queue item, with its stream details resolved.
        """
        if (streamdetails := queue_item.streamdetails) is not None:
            self._new_playback_pending[id(streamdetails)] = streamdetails

    def item_claimed(self, queue_item: QueueItem) -> bool:
        """
        Return whether a stream of its queue's playback session decided to play the item.

        :param queue_item: The queue item to check.
        """
        return self._item_claims.item_claimed(queue_item)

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
        return self._item_claims.claim_item(queue_item, session_id, name)

    def claimed_items(self, queue_id: str) -> list[QueueItem]:
        """
        Return the items a stream of the given queue's playback session decided to play.

        :param queue_id: The queue to look at.
        """
        return self._item_claims.claimed_items(queue_id)

    def get_stream_providers(
        self, mapping: ProviderMapping, allowed: list[str] | None
    ) -> list[Provider]:
        """
        Return the loaded providers that can stream the item a provider mapping points to.

        :param mapping: The provider mapping of the item.
        :param allowed: Music sources the playback user may use, or None for all of them.
        """
        return self._source_selection.get_stream_providers(mapping, allowed)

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
        return self._source_selection.get_stream_candidates(
            provider_mappings, allowed, excluded_provider_instances
        )

    def has_alternative_match_providers(
        self, media_item: Playlist | Album | Track, allowed: list[str] | None
    ) -> bool:
        """
        Return whether a streaming provider the item has no mapping on could stream a match.

        :param media_item: The item whose own mappings define the providers it is known on.
        :param allowed: Music sources the playback user may use, or None for all of them.
        """
        return self._source_selection.has_alternative_match_providers(media_item, allowed)

    async def has_searchable_match_providers(
        self, track: Track, allowed: list[str] | None, preferred: list[str]
    ) -> bool:
        """
        Return whether a search at stream time would still look for the track elsewhere.

        That is a streaming provider the track has no mapping on, unless it recently found no
        match for the track.

        :param track: The track to search a match for.
        :param allowed: Music sources the playback user may use, or None for all of them.
        :param preferred: Music sources the playback user owns, searched ahead of the rest.
        """
        return await self._source_selection.has_searchable_match_providers(
            track, allowed, preferred
        )

    async def get_source_loudness(self, streamdetails: StreamDetails) -> float | None:
        """
        Return how loud the audio of an item is before any gain, in LUFS.

        While the item has no loudness of its own, that is the estimate it plays on. For audio
        of more than two channels it is the loudness of the stereo mix.

        :param streamdetails: The stream details of the item.
        :return: None when that is not known, as for a source that sets the level itself.
        """
        if self.mass.streams.source_normalizes_audio(streamdetails):
            # a measurement can be from before the source did that
            return None
        loudness, _ = await self._get_stereo_mix_loudness(streamdetails)
        if loudness is None and (item_gain := self.item_gains.get(streamdetails)) is not None:
            return item_gain.loudness
        return loudness

    def volume_normalization_applies(self, streamdetails: StreamDetails) -> bool:
        """
        Return whether volume normalization applies to a stream once its loudness is known.

        For a track that plays as part of an album, that includes the album's loudness.
        Stream details that were not resolved for a queue, such as those of a background
        scan, count as normalized.

        :param streamdetails: The stream details of the item.
        """
        mode = streamdetails.volume_normalization_mode
        if (
            mode == VolumeNormalizationMode.DISABLED
            and streamdetails.queue_id is not None
            and (
                streamdetails.loudness is None
                or (streamdetails.prefer_album_loudness and streamdetails.loudness_album is None)
            )
        ):
            # Measured loudness plays an item without a value of its own, or a track of an
            # album without one, unadjusted: resolve it as it will be once measured
            measured = replace(
                streamdetails,
                loudness=streamdetails.target_loudness,
                loudness_album=streamdetails.target_loudness,
            )
            mode = self._resolve_normalization_mode(measured, streamdetails.queue_id)
        return mode not in (VolumeNormalizationMode.DISABLED, VolumeNormalizationMode.SOURCE)

    # --- Private methods ---

    def _notify_provider_stream_started(
        self, streamdetails: StreamDetails, from_item_start: bool
    ) -> bool:
        """
        Report the start of an item's playback to the provider that owns it.

        :param streamdetails: The stream details of the item.
        :param from_item_start: Whether the stream plays the item from its start.
        :return: Whether the provider was told, so its end report is owed.
        """
        # the same streamdetails serve every stream of this playback (a seek, a reconnect, a
        # crossfade intro and its body); only the first one, the one that finds no streamed
        # seconds yet, starts the playback. Once the playback ended, or the queue starts the
        # item over, a stream from the item's start begins the next one
        starts_over = (
            from_item_start and self._new_playback_pending.pop(id(streamdetails), None) is not None
        )
        if streamdetails.seconds_streamed is not None and not starts_over:
            return False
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
        """
        Report a (mostly) streamed item back to the provider that owns it.

        :param streamdetails: The stream details of the item.
        :param finished: Whether the item streamed to its end.
        :param seconds_streamed: Seconds of the item that streamed.
        :param start_reported: Whether the start of its playback was reported to the provider.
        """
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

    async def _prepare_volume_normalization(
        self,
        queue_item: QueueItem,
        streamdetails: StreamDetails,
        audio_buffer: AudioBuffer,
        seek_position_ms: int,
        loudness_estimate: tuple[StreamDetails, asyncio.Task[RelatedLoudness | None]] | None,
        album_loudness: asyncio.Task[float | None] | None,
        level_offset: float,
    ) -> tuple[list[str], GainStage | None, float | None]:
        """
        Prepare the volume normalization of a queue item stream whose buffer is ready.

        Sets the normalization mode and gain correction of the stream details to what the
        stream applies.

        :param queue_item: The queue item to stream.
        :param streamdetails: The stream details the buffer was prepared for.
        :param audio_buffer: The buffer the stream reads from.
        :param seek_position_ms: The position the stream starts at, in milliseconds.
        :param loudness_estimate: The lookup of the item's related loudness, if one was
            started, with the stream details it was started for.
        :param album_loudness: The lookup of the loudness of the album the item plays as part
            of, if one was started.
        :param level_offset: The gain in dB the stream plays at on top of a gain that follows
            from a loudness (see `_unfolded_level_offset`).
        :return: The filter params that apply the gain and its limiter, the gain stage that
            applies the gain instead of a filter, and the gain correction in dB.
        """
        filter_params: list[str] = []
        # the album's loudness and the estimate share one wait for the first audio
        deadline = asyncio.get_running_loop().time() + LOUDNESS_ESTIMATE_WAIT_SECONDS
        album_loudness_applied = await self._apply_album_loudness(
            streamdetails, album_loudness, deadline
        )
        if streamdetails.queue_id and (
            album_loudness_applied
            or streamdetails.volume_normalization_mode == VolumeNormalizationMode.DYNAMIC
        ):
            # the album's loudness came in, or a measurement may have finished ahead in the
            # buffer while it got ready
            streamdetails.volume_normalization_mode = self._resolve_normalization_mode(
                streamdetails, streamdetails.queue_id
            )
        if streamdetails.prefer_album_loudness and (key := id(streamdetails)) not in (
            self._album_items_started
        ):
            # the next item of its album run plays as this one started
            self._album_items_started.add(key)
            weakref.finalize(streamdetails, self._album_items_started.discard, key)
        if (
            loudness_estimate is not None
            and streamdetails.volume_normalization_mode != VolumeNormalizationMode.DYNAMIC
        ):
            # the item does not start on an estimate
            loudness_estimate[1].cancel()

        # handle volume normalization
        gain_correct: float | None = None
        gain_stage: GainStage | None = None
        if streamdetails.volume_normalization_mode == VolumeNormalizationMode.DYNAMIC:
            if (item_gain := self.item_gains.get(streamdetails)) is None:
                if (start := self._get_album_run_gain(queue_item)) is None:
                    start = await self._estimate_start_gain(
                        queue_item, streamdetails, loudness_estimate, deadline
                    )
                item_gain = self.item_gains.get_or_create(streamdetails, start.gain, start.estimate)
            # an album keeps one estimate for all of its tracks, so their gain is never corrected
            if not streamdetails.prefer_album_loudness and GainStage.supports(
                audio_buffer.pcm_format
            ):
                if audio_buffer.mode == BufferMode.ROLLING:
                    item_gain.follow_rolling_buffer(audio_buffer)
                await GainStage.load()
                gain_stage = GainStage(
                    item_gain,
                    audio_buffer.pcm_format,
                    partial(self._correct_item_gain, streamdetails, item_gain),
                    level_offset,
                )
            gain_correct = round(item_gain.gain_at(seek_position_ms / 1000) + level_offset, 2)
            if gain_stage is None:
                filter_params.append(f"volume={gain_correct}dB")
        elif streamdetails.volume_normalization_mode == VolumeNormalizationMode.FIXED_GAIN:
            gain_correct = self._fixed_normalization_gain(streamdetails)
            filter_params.append(f"volume={gain_correct}dB")
        elif streamdetails.volume_normalization_mode == VolumeNormalizationMode.MEASUREMENT_ONLY:
            target_loudness = (
                float(streamdetails.target_loudness)
                if streamdetails.target_loudness is not None
                else 0.0
            )
            loudness, loudness_album = await self._get_stereo_mix_loudness(streamdetails)
            if streamdetails.prefer_album_loudness and loudness_album is not None:
                gain_correct = target_loudness - float(loudness_album) + level_offset
            elif loudness is not None:
                gain_correct = target_loudness - float(loudness) + level_offset
            else:
                gain_correct = 0.0
            gain_correct = round(gain_correct, 2)
            filter_params.append(f"volume={gain_correct}dB")
        streamdetails.volume_normalization_gain_correct = gain_correct
        # a positive gain can push peaks past full scale, and the gain of a stage can still
        # be corrected upwards; a player's DSP chain owns its limiting
        if gain_stage is not None or (gain_correct is not None and gain_correct > 0):
            if not self._is_dsp_active_for_queue(streamdetails.queue_id):
                filter_params.append(
                    f"alimiter=limit={NORMALIZATION_LIMITER_CEILING_DB}dB"
                    ":level=false:asc=true:latency=true"
                )
                # an earlier stream of the item may have left its limiting to the DSP
                self._limiting_left_to_dsp.pop(queue_item.queue_item_id, None)
            else:
                self._limiting_left_to_dsp[queue_item.queue_item_id] = streamdetails
        return filter_params, gain_stage, gain_correct

    def _resolve_normalization_mode(
        self, streamdetails: StreamDetails, queue_id: str
    ) -> VolumeNormalizationMode:
        """
        Return the volume normalization mode to apply to a stream as things are now.

        :param streamdetails: The stream details of the item.
        :param queue_id: The queue the item plays in.
        """
        volume_normalization_enabled = (
            self.mass.config.get_effective_player_queue_config_value(
                queue_id, CONF_VOLUME_NORMALIZATION, CONF_VALUE_ENABLED
            )
            != CONF_VALUE_DISABLED
        )
        preference = self._get_volume_normalization_preference(streamdetails)
        mode = get_normalization_mode(
            preference,
            volume_normalization_enabled,
            streamdetails,
            self.mass.streams.source_normalizes_audio(streamdetails),
        )
        if (
            mode == VolumeNormalizationMode.MEASUREMENT_ONLY
            and preference == VolumeNormalizationMode.FALLBACK_DYNAMIC
            and self.item_gains.get(streamdetails) is not None
        ):
            # an item keeps the gain it started with, whatever was measured since
            return VolumeNormalizationMode.DYNAMIC
        return mode

    def _album_loudness_would_apply(self, streamdetails: StreamDetails) -> bool:
        """Return whether the loudness of the album an item plays as part of would set its gain."""
        if (
            not streamdetails.prefer_album_loudness
            or streamdetails.loudness_album is not None
            or streamdetails.queue_id is None
            # an item keeps the gain it started with
            or self.item_gains.get(streamdetails) is not None
        ):
            return False
        with_album = replace(streamdetails, loudness_album=streamdetails.target_loudness)
        return (
            self._resolve_normalization_mode(with_album, streamdetails.queue_id)
            == VolumeNormalizationMode.MEASUREMENT_ONLY
        )

    async def _get_album_loudness(self, queue_item: QueueItem) -> float | None:
        """Return the loudness of the album run an item plays in, or None; never raises."""
        if (album := played_as_part_of_album(queue_item)) is None:
            return None
        try:
            queues = self.mass.player_queues
            queue_id = queue_item.queue_id
            if (index := queues.index_by_id(queue_id, queue_item.queue_item_id)) is None:
                return None
            if (
                index > 0
                and (previous := queues.get_item(queue_id, index - 1)) is not None
                and (played_from := played_as_part_of_album(previous)) is not None
                and played_from.uri == album.uri
                and (details := previous.streamdetails) is not None
                and id(details) in self._album_items_started
                and details.loudness_album is None
            ):
                # the rest of an album run plays as the run started, so it keeps its balance
                return None
            # an album enqueued twice in a row counts once
            tracks = {
                item.media_item
                for item in self._get_album_run_items(queue_id, index, album)
                if isinstance(item.media_item, Track)
            }
            return await self.mass.streams.audio_analysis.get_album_loudness(list(tracks))
        except Exception as err:  # noqa: BLE001 - it must never fail a stream start
            self.logger.debug("Loudness lookup of album %s failed: %s", album.uri, err)
            return None

    def _get_album_run_gain(self, queue_item: QueueItem) -> _StartGain | None:
        """Return the gain an item starts at when its album run plays on an estimate, if it does."""
        if (
            queue_item.streamdetails is None
            or not queue_item.streamdetails.prefer_album_loudness
            or (album := played_as_part_of_album(queue_item)) is None
        ):
            return None
        queue_id = queue_item.queue_id
        index = self.mass.player_queues.index_by_id(queue_id, queue_item.queue_item_id)
        if index is None:
            return None
        for item in self._get_album_run_items(queue_id, index, album):
            if (
                (details := item.streamdetails) is not None
                and details.prefer_album_loudness
                and (item_gain := self.item_gains.get(details)) is not None
                # a target changed since then needs a new gain
                and item_gain.target_loudness == queue_item.streamdetails.target_loudness
            ):
                if item_gain.estimate is None:
                    # the run plays at the fixed gain
                    return _StartGain(item_gain.start_gain)
                return self._limit_album_estimate(queue_item.streamdetails, item_gain.estimate)
        return None

    def _get_album_run_items(
        self, queue_id: str, index: int, album: ItemMapping
    ) -> Iterator[QueueItem]:
        """Yield the queue items around an index that play as part of the album."""
        queues = self.mass.player_queues
        for start, step in ((index, -1), (index + 1, 1)):
            position = start
            # get_item counts a negative index from the end of the queue
            while position >= 0 and (item := queues.get_item(queue_id, position)):
                # a mixed-in item or one of another album ends the run
                played_from = played_as_part_of_album(item)
                if played_from is None or played_from.uri != album.uri:
                    break
                yield item
                position += step

    async def _apply_album_loudness(
        self,
        streamdetails: StreamDetails,
        lookup: asyncio.Task[float | None] | None,
        deadline: float,
    ) -> bool:
        """Give an item its album's loudness if the lookup is in by the deadline (loop time)."""
        if (
            lookup is None
            or not streamdetails.prefer_album_loudness
            or streamdetails.loudness_album is not None
        ):
            return False
        try:
            async with asyncio.timeout_at(deadline):
                loudness = await lookup
        except TimeoutError:
            self.logger.debug("Loudness of the album of %s is late", streamdetails.uri)
            return False
        if loudness is None:
            return False
        streamdetails.loudness_album = loudness
        self.logger.debug(
            "%s plays at the loudness of its album: %.1f LUFS", streamdetails.uri, loudness
        )
        return True

    def _correct_item_gain(self, streamdetails: StreamDetails, item_gain: ItemGain) -> None:
        """
        Make the one correction of the gain of an item once what is measured of it calls for one.

        :param streamdetails: The stream details of the item.
        :param item_gain: The gain of the item.
        """
        if item_gain.corrected or streamdetails.target_loudness is None:
            return
        gain = corrected_gain(
            item_gain,
            streamdetails.target_loudness,
            streamdetails.loudness,
            self.mass.streams.audio_analysis.get_running_loudness(streamdetails),
            spoken=streamdetails.media_type != MediaType.TRACK,
        )
        if gain is None or not item_gain.correct(gain) or item_gain.correction is None:
            return
        self.logger.debug(
            "Volume normalization gain of %s moves from %s dB to %s dB from %s s on",
            streamdetails.uri,
            item_gain.start_gain,
            item_gain.correction.gain,
            item_gain.correction.start,
        )

    async def _estimate_start_gain(
        self,
        queue_item: QueueItem,
        streamdetails: StreamDetails,
        loudness_estimate: tuple[StreamDetails, asyncio.Task[RelatedLoudness | None]] | None,
        deadline: float,
    ) -> _StartGain:
        """
        Return the gain an item starts at when no measurement sets it.

        Waits for the estimate until the deadline.

        :param queue_item: The queue item.
        :param streamdetails: The stream details of the item.
        :param loudness_estimate: The lookup of its related loudness, if one was started, with
            the stream details it was started for.
        :param deadline: The loop time to wait for the estimate until.
        """
        if loudness_estimate is not None and loudness_estimate[0] is streamdetails:
            lookup = loudness_estimate[1]
        else:
            # none was started, or for stream details another copy of the item has replaced
            if loudness_estimate is not None:
                loudness_estimate[1].cancel()
            lookup = asyncio.create_task(
                self._get_related_loudness(streamdetails, queue_item.media_item)
            )
        related: RelatedLoudness | None = None
        try:
            async with asyncio.timeout_at(deadline):
                related = await lookup
        except TimeoutError:
            self.logger.debug("Loudness estimate for %s is late", streamdetails.uri)
        if (
            streamdetails.prefer_album_loudness
            and (related is None or related.basis != RelatedLoudnessBasis.ALBUM)
            and (own_loudness := (await self._get_stereo_mix_loudness(streamdetails))[0])
            is not None
        ):
            # the item's own value tells more about its album than music outside of it
            related = RelatedLoudness(own_loudness, RelatedLoudnessBasis.ALBUM, 1)
        if related is None or streamdetails.target_loudness is None:
            gain = self._fixed_normalization_gain(streamdetails)
            self.logger.debug(
                "No loudness estimate for %s, starting at the fixed gain of %s dB",
                streamdetails.uri,
                gain,
            )
            return _StartGain(gain)
        estimate = round(streamdetails.target_loudness - related.loudness, 2)
        if streamdetails.prefer_album_loudness:
            # the whole album plays on this estimate and nothing corrects it: turned up on a
            # guess, a loud album with a quiet intro would end up far too loud
            start = self._limit_album_estimate(streamdetails, estimate)
        else:
            start = _StartGain(estimate, estimate)
        self.logger.debug(
            "Loudness of %s estimated at %.1f LUFS from its %s (%d items), starting at %s dB",
            streamdetails.uri,
            related.loudness,
            related.basis,
            related.sample_count,
            start.gain,
        )
        return start

    def _limit_album_estimate(self, streamdetails: StreamDetails, estimate: float) -> _StartGain:
        """Return the gain a track starts at on the gain in dB estimated for its album."""
        # a gain applies to the stereo mix, whose fold turned every channel of a multi-channel
        # track down: with that much gain the track plays as mastered, not louder
        limit = abs(get_stereo_mix_offset(arriving_audio_format(streamdetails).channels))
        return _StartGain(min(estimate, limit), estimate)

    async def _get_related_loudness(
        self, streamdetails: StreamDetails, media_item: PlayableMediaItemType | None
    ) -> RelatedLoudness | None:
        """Return the loudness estimate of an item from related audio, or None on any failure."""
        try:
            return await self.mass.streams.audio_analysis.get_related_loudness(
                streamdetails, media_item
            )
        except Exception as err:  # noqa: BLE001 - an estimate must never fail a stream start
            self.logger.debug("Loudness estimate for %s failed: %s", streamdetails.uri, err)
            return None

    async def _get_stereo_mix_loudness(
        self, streamdetails: StreamDetails
    ) -> tuple[float | None, float | None]:
        """Return the loudness of the stereo mix of an item and of its album, in LUFS."""
        loudness, loudness_album = streamdetails.loudness, streamdetails.loudness_album
        channels = arriving_audio_format(streamdetails).channels
        if channels <= 2 or (loudness is None and loudness_album is None):
            return loudness, loudness_album
        get_stored = partial(
            self.mass.streams.audio_analysis.get_audio_analysis,
            streamdetails.item_id,
            streamdetails.provider,
            media_type=streamdetails.media_type,
        )
        if (provided := await get_stored(priority=(PROVIDER_LOUDNESS_DOMAIN,))) is None:
            return loudness, loudness_album
        # the stream details can also hold a measurement, or an album value that comes from the
        # tracks: those are of the stereo mix already
        if is_same_loudness(loudness, provided.loudness_integrated):
            stored = await get_stored(priority=(LOUDNESS_ANALYSIS_DOMAIN,))
            measured = stored.loudness_integrated if stored is not None else None
            loudness = stereo_mix_loudness(loudness, measured, channels)
        if is_same_loudness(loudness_album, provided.loudness_album):
            loudness_album = stereo_mix_loudness(loudness_album, None, channels)
        return loudness, loudness_album

    def _fixed_normalization_gain(self, streamdetails: StreamDetails) -> float:
        """Return the configured fixed gain in dB for the media type of a stream."""
        config_key = (
            CONF_VOLUME_NORMALIZATION_FIXED_GAIN_RADIO
            if streamdetails.media_type == MediaType.RADIO
            else CONF_VOLUME_NORMALIZATION_FIXED_GAIN_TRACKS
        )
        return round(self.mass.streams.get_config_value(config_key, return_type=float), 2)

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

    def _stored_loudness_is_estimate(self, streamdetails: StreamDetails) -> bool:
        """
        Return whether the stored loudness of an item is only the estimate its gain starts at.

        That holds for a radio station under Automatic, which is measured again on every play.

        :param streamdetails: The stream details of the item.
        """
        return (
            streamdetails.media_type == MediaType.RADIO
            and self._get_volume_normalization_preference(streamdetails)
            == VolumeNormalizationMode.FALLBACK_DYNAMIC
        )

    async def _get_stream_details(  # noqa: PLR0915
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
        buffered = queue_item.streamdetails is not None and _serves_from_buffer(
            queue_item.streamdetails, int(seek_position * 1000)
        )
        if (
            queue_item.streamdetails
            # cached details of an excluded instance are exactly what we select away from
            and queue_item.streamdetails.provider not in excluded_provider_instances
            # nor of a source that is no longer one of the playback user's; an account that
            # stepped in only keeps the item for as long as its audio is there
            and self._source_selection.may_serve_playback(
                queue_item.streamdetails.provider, sources.usable if buffered else allowed
            )
            and (
                buffered
                # or reuse if streamdetails hasn't expired yet (new buffer will be created)
                or not _has_expired(queue_item.streamdetails)
            )
        ):
            streamdetails = queue_item.streamdetails
            if not buffered:
                # a radio station whose check failed earlier is checked again for the new
                # buffer; a station checked fine answers from the cache
                try:
                    await self._radio.resolve_radio_stream_details(streamdetails)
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

            def streamdetail_candidates(
                allowed_sources: list[str] | None, stand_ins: Sequence[str] = ()
            ) -> list[tuple[ProviderMapping, Provider]]:
                return self._source_selection.get_streamdetail_candidates(
                    media_item.provider_mappings,
                    preferred_providers,
                    excluded_provider_instances,
                    allowed_sources,
                    policy,
                    pinned=pinned,
                    stand_ins=stand_ins,
                )

            candidates = streamdetail_candidates(allowed, sources.stand_ins)
            if not candidates and allowed is not None:
                # tell an item blocked by the user's music sources apart from one whose
                # sources are merely unreachable, by rebuilding without the restriction
                blocked = streamdetail_candidates(None)
                if blocked:
                    msg = f"{queue_item.name} is not available on any music source of this user"
                    raise MediaNotFoundError(msg, translation_key="media_not_available_for_user")
            if (
                not candidates
                # a reselection around a source at its stream limit follows a selection that
                # searched already
                and not excluded_provider_instances
                and isinstance(media_item, Track)
                # not a track whose sources are merely unreachable
                and listed_as_unplayable(media_item.provider_mappings)
                and await self._source_selection.discover_alternative_provider_mappings(
                    queue_item,
                    set(),
                    UNPLAYABLE_TRACK_MATCH_TIMEOUT,
                    allowed,
                    preferred_providers,
                    "its own sources list it as unplayable",
                    no_playable_copy=True,
                )
            ):
                candidates = streamdetail_candidates(allowed, sources.stand_ins)
            if (
                policy.upgrade_below is not None
                # a reselection around a source at its stream limit wants any copy that plays
                and not excluded_provider_instances
                and candidates
                and below_upgrade_quality(candidates[0][0].audio_format, policy)
                and await self._source_selection.search_better_copy(
                    queue_item, policy.upgrade_below, allowed, preferred_providers
                )
            ):
                candidates = streamdetail_candidates(allowed, sources.stand_ins)
            streamdetails = await self._source_selection.request_streamdetails(
                candidates, media_item
            )

            if not streamdetails:
                msg = f"Unable to retrieve streamdetails for {queue_item.name} ({queue_item.uri})"
                raise MediaNotFoundError(msg)
            if media_item.provider == "library":
                self._source_selection.fill_in_mapping_audio_format(media_item, streamdetails)

            # work out how to handle radio stream
            await self._radio.resolve_radio_stream_details(streamdetails)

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

        if streamdetails.media_type == MediaType.RADIO:
            # radio stations hand over their audio at playback pace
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
        streamdetails.volume_normalization_mode = self._resolve_normalization_mode(
            streamdetails, queue_item.queue_id
        )

        self.logger.debug(
            "Retrieved streamdetails for %s in %s milliseconds",
            queue_item.uri,
            int((time.time() - time_start) * 1000),
        )
        return streamdetails

    async def _get_audio_buffer(  # noqa: C901, PLR0912, PLR0915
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
        if (
            initial_streamdetails is not None
            and queue_item.media_item is not None
            and _has_expired(initial_streamdetails)
            and not _serves_from_buffer(initial_streamdetails, seek_position_ms)
        ):
            initial_streamdetails = await self._refresh_stream_details(
                queue_item, initial_streamdetails, seek_position_ms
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
            for provider in self._source_selection.get_stream_providers(mapping, sources.usable)
        }
        if initial_streamdetails is not None:
            all_candidate_instances.add(initial_streamdetails.provider)
        # a track may also exist on streaming providers it has no mapping for yet; such a
        # match is only searched once, and only when every known candidate is saturated
        match_pending = (
            allow_provider_match
            and isinstance(queue_item.media_item, Track)
            and self._source_selection.has_alternative_match_providers(
                queue_item.media_item, allowed
            )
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
            resumes = _serves_from_buffer(streamdetails, seek_position_ms)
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
                # a source paced by playback keeps its slot until its item ends, so the budget
                # would run out with nothing to show for it: refused as soon as one holds it instead
                try:
                    self.mass.player_queues.refuse_held_stream_slot(
                        streamdetails.provider, queue_item.queue_id
                    )
                except ProviderStreamHeldError:
                    # unless the provider's take-over setting lets this start stop it
                    if not (
                        take_over_slots
                        and self.mass.player_queues.has_stream_slot_to_take_over(
                            streamdetails.provider, queue_item.queue_id, stop_playback=True
                        )
                        and await self._take_over_stream_slot(
                            streamdetails.provider,
                            queue_item.queue_id,
                            deadline,
                            stop_playback=True,
                        )
                    ):
                        raise
                    # that playback stopped and its slot comes free: wait for it here
                    final_pass = True
                    continue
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
                    stream_channels=partial(self.queue_item_channel_count, queue_item),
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
                            discovered = (
                                await self._source_selection.discover_alternative_provider_mappings(
                                    queue_item,
                                    busy_instances,
                                    min(STREAM_SLOT_MATCH_TIMEOUT, max(deadline - loop.time(), 0)),
                                    allowed,
                                    preferred,
                                    "all known sources are at their stream limit",
                                )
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

    async def _refresh_stream_details(
        self, queue_item: QueueItem, streamdetails: StreamDetails, seek_position_ms: int
    ) -> StreamDetails:
        """
        Fetch the expired stream details of a queue item again, to open its source with.

        :param queue_item: The queue item, which gets the details that are returned.
        :param streamdetails: The expired stream details of the item.
        :param seek_position_ms: Position in milliseconds the source is opened for.
        :return: The given stream details, renewed in place, or new ones when another source
            serves the item now.
        :raises AudioError: If no stream details can be had.
        """
        item_start = streamdetails.seek_position
        try:
            fresh = await self.get_stream_details(
                queue_item,
                seek_position=seek_position_ms // 1000,
                fade_in=streamdetails.fade_in,
                prefer_album_loudness=streamdetails.prefer_album_loudness,
            )
        except AudioError:
            raise
        except (MusicAssistantError, aiohttp.ClientError, TimeoutError) as err:
            raise AudioError(
                f"Unable to refresh the stream details of {queue_item.name} ({type(err).__name__})"
            ) from err
        # the source can be opened further on than where this play of the item started
        fresh.seek_position = item_start
        if fresh.uri != streamdetails.uri:
            return fresh
        # the loudness, the gain and the play in progress are all kept with these details
        _renew_source(streamdetails, fresh)
        queue_item.streamdetails = streamdetails
        return streamdetails

    def _may_release_audio(self, queue_item: QueueItem, audio_buffer: AudioBuffer) -> bool:
        """
        Return whether a buffer that nobody reads may give up its audio.

        :param queue_item: The queue item the buffer was created for.
        :param audio_buffer: The buffer.
        """
        return not self.mass.player_queues.audio_in_scope(queue_item, audio_buffer)

    def _leaves_stream_slot_line(
        self, provider_instance: str, queue_id: str, take_over_slots: bool
    ) -> bool:
        """
        Return whether a start that waits for a slot takes another queue's slot over instead.

        :param provider_instance: The provider instance a slot is needed on.
        :param queue_id: The queue that needs the slot.
        :param take_over_slots: Whether another queue may be made to give its slot up.
        :raises ProviderStreamLimitError: When another queue's playback holds the slot.
        """
        try:
            self.mass.player_queues.refuse_held_stream_slot(provider_instance, queue_id)
        except ProviderStreamHeldError:
            # unless the provider's take-over setting lets this start stop that playback
            if take_over_slots and self.mass.player_queues.has_stream_slot_to_take_over(
                provider_instance, queue_id, stop_playback=True
            ):
                return True
            raise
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
        Return whether it is open if another queue's playback keeps the only slot.

        That is open while the slot is reserved for another queue, while a realtime source of
        another queue has the slot and no audio yet, and while a source of another queue still
        fills its buffer, which it may fill up.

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
        # a source that has its slot and no audio yet can still fail and give it back, and one
        # that still fills its buffer either gives it back or fills up and keeps it
        return any(
            holder.queue_id != queue_id
            and (
                (holder.is_realtime and not holder.ready.is_set())
                or (holder.is_buffering and not holder.paced_by_playback)
            )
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
        for claim in self._item_claims.holding_claims():
            if (
                (queue_item := claim.queue_item) is not None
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

    async def _get_item_with_end(
        self, item: Track | Audiobook | PodcastEpisode | str, user: User | None
    ) -> Track | Audiobook | PodcastEpisode:
        """
        Return the media item to stream outside a queue.

        :param item: The item, or its uri.
        :param user: The user the audio is for, None for anonymous playback.
        :raises InvalidDataError: If its audio has no end, like a radio station.
        """
        if isinstance(item, str):
            # a lookup without a user would use every source, also one of somebody else
            with user_auth_context(playback_user_or_stand_in(user)):
                media_item = await self.mass.music.get_item_by_uri(item)
        else:
            media_item = item
        if not isinstance(media_item, Track | Audiobook | PodcastEpisode):
            msg = (
                "Only a track, audiobook or podcast episode can be streamed on its own, "
                f"got {type(media_item).__name__}"
            )
            raise InvalidDataError(msg)
        return media_item

    async def _get_item_audio(
        self,
        media_item: Track | Audiobook | PodcastEpisode,
        pcm_format: AudioFormat,
        seek_position: int,
        queue_id: str | None,
        user: User | None,
        own_files_only: bool = False,
    ) -> AsyncGenerator[bytes]:
        """
        Stream a media item from the first of its sources that delivers audio.

        :param media_item: The item to stream, from the copies its provider mappings point to.
        :param pcm_format: The PCM format to deliver the audio in.
        :param seek_position: Position in seconds to start from.
        :param queue_id: The queue the stream slot of the source is taken for, if any.
        :param user: The user whose music sources are used, None for anonymous playback.
        :param own_files_only: Whether the audio may only come from the user's own files.
        :raises MediaNotFoundError: If none of the music sources has the item.
        """
        sources = playback_sources_for(self.mass, user)
        policy = replace(read_stream_source_policy(self.mass), surround=pcm_format.channels > 2)
        if media_item.media_type != MediaType.TRACK:
            # upgrading a copy is about music
            policy = replace(policy, upgrade_below=None)
        candidates = self._source_selection.get_streamdetail_candidates(
            media_item.provider_mappings,
            sources.preferred,
            set(),
            sources.allowed,
            policy,
            stand_ins=sources.stand_ins,
        )
        if own_files_only:
            # Do not let any other source through. See the usage policy.
            candidates = [
                (mapping, provider)
                for mapping, provider in candidates
                if isinstance(provider, AudioStreamMixin) and provider.allow_file_download
            ]
            if not candidates:
                raise MediaNotFoundError(f"{media_item.name} is not in the user's own files")
        started = False
        last_error: Exception | None = None
        for tried, candidate in enumerate(candidates, start=1):
            try:
                streamdetails = await self._source_selection.request_streamdetails(
                    [candidate], media_item
                )
                if streamdetails is None:
                    continue
                streamdetails.duration = streamdetails.duration or media_item.duration
                if seek_position and not (streamdetails.allow_seek and streamdetails.duration):
                    last_error = AudioError(
                        f"{streamdetails.uri} can only be played from its start"
                    )
                    continue
                # the slot of the source is taken for this queue
                streamdetails.queue_id = queue_id
                await self._refuse_source_playing_elsewhere(
                    streamdetails.provider, alternative_available=tried < len(candidates)
                )
                media_stream = self.get_media_stream(streamdetails, pcm_format, seek_position)
                async with aclosing(media_stream):
                    async for chunk in media_stream:
                        started = True
                        yield chunk
                return
            except (MusicAssistantError, aiohttp.ClientError, TimeoutError) as err:
                if started:
                    raise
                self.logger.debug(
                    "%s does not deliver %s: %s", candidate[1].instance_id, media_item.uri, err
                )
                last_error = err
        if last_error is None:
            msg = f"{media_item.name} is not available on any of the music sources to stream from"
            raise MediaNotFoundError(msg, translation_key="media_not_available_for_user")
        if isinstance(last_error, MusicAssistantError):
            raise last_error
        raise AudioError(f"Unable to stream {media_item.name}: {last_error!r}") from last_error

    async def _take_over_stream_slot(
        self, provider_instance: str, queue_id: str, deadline: float, stop_playback: bool = False
    ) -> bool:
        """
        Make another queue give up a slot of the given provider, within the capacity budget.

        :param provider_instance: The provider instance a slot is needed on.
        :param queue_id: The queue that needs the slot.
        :param deadline: Event loop time by which the handover has to be done.
        :param stop_playback: Stop the queue whose playback holds the only slot instead (see
            PlayerQueuesController.has_stream_slot_to_take_over).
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
                    provider_instance, queue_id, stop_playback
                )
        except TimeoutError:
            return False

    async def _get_media_stream(  # noqa: PLR0912, PLR0915
        self,
        streamdetails: StreamDetails,
        pcm_format: AudioFormat,
        seek_position: int,
        filter_params: Sequence[str | ComplexFilter] | None,
        chunk_seconds: float,
        audio_buffer: AudioBuffer | None = None,
        channel_conform: bool = True,
        input_burst: float = LIVE_SOURCE_INPUT_BURST,
    ) -> AsyncGenerator[bytes]:
        """
        Stream one provider source as raw PCM.

        :param streamdetails: Details of the stream to fetch.
        :param pcm_format: Target PCM format the consumer expects.
        :param seek_position: Requested seek offset in seconds.
        :param filter_params: Optional ffmpeg filter expressions.
        :param chunk_seconds: Size of each yielded chunk in seconds of audio.
        :param audio_buffer: The audio buffer this stream fills, which is told the length
            an earlier stream of the item measured, or the one its source reports.
        :param input_burst: Seconds a live AudioSource that needs pacing may run ahead of
            playback speed.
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
        # only a track gets a length declared, from the buffer its stream fills; it is looked
        # up while the source is opened, so the start of a stream never waits for the cache
        length_lookup = (
            mass.create_task(get_measured_duration(mass, streamdetails.uri))
            if audio_buffer is not None and streamdetails.media_type == MediaType.TRACK
            else None
        )

        # work out audio source for these streamdetails
        audio_source, seek_position, extra_input_args = await self._resolve_media_stream_source(
            streamdetails, seek_position, extra_input_args, input_burst
        )

        # hold what ffmpeg reads of a live source to playback speed: alone it paces a named
        # pipe that ffmpeg reads itself and a compressed custom stream, which the pacer of
        # _open_audio_source_generator passes on unpaced; its PCM is paced there already.
        # The initial burst grants a small bounded read-ahead so downstream
        # jitter does not immediately underrun the player.
        if streamdetails.media_type == MediaType.AUDIO_SOURCE and streamdetails.needs_pacing:
            extra_input_args += [
                "-readrate",
                "1",
                "-readrate_initial_burst",
                str(input_burst),
            ]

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
            channel_conform=channel_conform,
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
                    # ffmpeg_input_format, so the codec_type / sample_rate / bit_depth /
                    # bit_rate parsed from the ffmpeg log already live on streamdetails too.
                    # With a decoded format they land on that one, so audio_format keeps the
                    # source codec instead of the PCM it was decoded to.
                    first_chunk_received = True
                    # Some providers omit (or report 0 for) the item duration; ffmpeg can
                    # usually probe it from the source. Only apply when missing so we
                    # don't clobber an accurate provider value with a rounded one.
                    duration_estimated = take_source_length(
                        streamdetails, ffmpeg_proc, approximate_seek=approximate_seek
                    )
                    if audio_buffer is not None and ffmpeg_proc.parsed_duration:
                        audio_buffer.source_length_read = True
                    if (
                        audio_buffer is not None
                        # the length a provider reported for its own audio stands
                        and audio_buffer.source_duration is None
                        # the length of the whole item only tells what follows where the
                        # stream is known to start: a seek by byte offset lands near its
                        # position, and a source that took the seek itself may report only
                        # what it delivers
                        and (ffmpeg_seek_position or not requested_seek_position)
                    ):
                        remembered_length = lookup_result(length_lookup)
                        audio_buffer.source_duration = measured_or_reported_length(
                            remembered_length, reported_source_length(ffmpeg_proc)
                        )
                        audio_buffer.source_duration_exact = (
                            audio_buffer.source_duration is not None
                            and audio_buffer.source_duration == remembered_length
                        )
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
                log_trail = mask_ffmpeg_log("\n".join(list(ffmpeg_proc.log_history)[-5:]))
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
                if isinstance(feeder_exception, ProviderStreamLimitError | RadioStreamRefusedError):
                    raise ffmpeg_proc.stdin_feeder_exception
                err = feeder_exception
            if isinstance(err, ProviderStreamLimitError | RadioStreamRefusedError):
                raise
            # dump the last 10 lines of the log in case of an unclean exit
            logger.warning(mask_ffmpeg_log("\n".join(list(ffmpeg_proc.log_history)[-10:])))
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
                measured_length = apply_measured_duration(
                    streamdetails,
                    delivered_seconds,
                    source_duration=confirmed_source_length(ffmpeg_proc, delivered_seconds),
                    duration_estimated=duration_estimated,
                )
                if (
                    measured_length
                    and length_lookup is not None
                    # a decode from a position is only as exact as the seek to it
                    and not requested_seek_position
                ):
                    mass.create_task(
                        store_measured_duration(mass, streamdetails.uri, measured_length)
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
        filter_params: Sequence[str | ComplexFilter] | None,
        chunk_seconds: float,
    ) -> AsyncGenerator[bytes]:
        """
        Stream a radio station as raw PCM, restarting it on fresh stream details when it fails.

        :param streamdetails: Details of the station, pointed at the fresh stream on a restart.
        :param pcm_format: Target PCM format the consumer expects.
        :param seek_position: Requested seek offset in seconds.
        :param filter_params: Optional ffmpeg filter expressions.
        :param chunk_seconds: Size of each yielded chunk in seconds of audio.
        """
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
        stream_prov = self._issuing_stream_provider(streamdetails)
        with request_priority(RequestPriority.HIGH):
            fresh = await stream_prov.get_stream_details(
                streamdetails.item_id, streamdetails.media_type
            )
        await self._radio.resolve_radio_stream_details(fresh)
        # updated in place: the queue item holds these details, metadata callback included
        _renew_source(streamdetails, fresh)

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
        :param crossfade_mode: Mode of the applied fade, or DISABLED when none is applied.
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
        slice_size = frame_aligned_pcm_size(FADE_WAIT_SLICE_MS / 1000, pcm_format)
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
        *,
        with_analysis: bool,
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
        :param with_analysis: Whether a smart crossfade is planned from the analysis of the tracks.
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
                fade_window_seconds(
                    crossfade_mode, standard_crossfade_duration, with_analysis=with_analysis
                ),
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
        input_burst: float = LIVE_SOURCE_INPUT_BURST,
    ) -> tuple[str | AsyncGenerator[bytes], int, list[str]]:
        """
        Resolve the input consumed by ffmpeg for the given stream details.

        :param streamdetails: Details of the stream to fetch.
        :param seek_position: Requested seek offset in seconds.
        :param extra_input_args: Provider-supplied ffmpeg input arguments.
        :param input_burst: Seconds a live AudioSource that needs pacing may run ahead of
            playback speed.
        :return: The ffmpeg input, the remaining seek offset and the ffmpeg input arguments.
        """
        stream_type = streamdetails.stream_type
        if stream_type == StreamType.CUSTOM:
            if streamdetails.media_type == MediaType.AUDIO_SOURCE:
                audio_source = self._open_audio_source_generator(
                    streamdetails,
                    seek_position=seek_position if streamdetails.can_seek else 0,
                    input_burst=input_burst,
                )
            else:
                stream_prov = self._issuing_stream_provider(streamdetails)
                audio_source = stream_prov.get_audio_stream(
                    streamdetails, seek_position=seek_position if streamdetails.can_seek else 0
                )
            return audio_source, 0 if streamdetails.can_seek else seek_position, extra_input_args
        if stream_type == StreamType.ICY:
            assert streamdetails.path is not None
            assert isinstance(streamdetails.path, (str, list))
            audio_source = self._radio.get_reconnecting_icy_radio_stream(
                streamdetails.path, streamdetails
            )
            return audio_source, 0, extra_input_args
        if stream_type == StreamType.SHOUTCAST:
            assert isinstance(streamdetails.path, str)
            return (
                self._radio.get_shoutcast_stream(streamdetails.path, streamdetails),
                0,
                extra_input_args,
            )
        if stream_type == StreamType.IN_BAND:
            assert isinstance(streamdetails.path, str)  # for type checking

            # For IN_BAND (OGG/Opus) radio streams, use chained OGG handler.
            # This handles the chained OGG format by stitching logical bitstreams together
            # so FFmpeg sees a single continuous stream. Metadata is extracted in-band.
            audio_source = get_chained_ogg_stream(
                self.mass,
                streamdetails.path,
                metadata_callback=partial(self._radio.handle_inband_metadata, streamdetails),
            )
            # seeking not possible on radio streams
            return audio_source, 0, extra_input_args
        if stream_type == StreamType.HLS:
            assert isinstance(streamdetails.path, str)  # for type checking
            if streamdetails.media_type == MediaType.RADIO:
                # HLS streams (especially the BBC) struggle when they're played directly
                # with ffmpeg, where they just stop after some minutes,
                # so we tell ffmpeg to loop around in this case.
                (
                    media_playlist_url,
                    start_segments,
                    start_seconds,
                ) = await self._radio.get_hls_radio_source(streamdetails.path)
                if streamdetails.data is None:
                    streamdetails.data = {}
                if isinstance(streamdetails.data, dict):
                    streamdetails.data[STREAMDETAILS_HLS_START_SECONDS_KEY] = start_seconds
                    # the title is read from the playlist that plays
                    streamdetails.data["hls_media_playlist_url"] = media_playlist_url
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
                    "-readrate_catchup",
                    str(HLS_RADIO_INPUT_CATCHUP),
                ]
                return media_playlist_url, seek_position, extra_input_args
            substream = await self._radio.get_hls_substream(streamdetails.path)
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
        player_id: str | None = None,
        input_burst: float = LIVE_SOURCE_INPUT_BURST,
    ) -> AsyncGenerator[bytes]:
        """
        Yield PCM for an AudioSource, bypassing ffmpeg when only the sample encoding differs.

        :param streamdetails: The stream details of the source.
        :param pcm_format: Output PCM format the consumer wants.
        :param player_id: The player the source plays on, whose stereo sources setting
            places a stereo source in a 5.1 or 7.1 stream.
        :param input_burst: Seconds a source that needs pacing may run ahead of playback speed.
        """
        # deliberately the advertised format: an AudioSource provider states the
        # PCM it delivers here, and providers that advertise a codec instead rely
        # on the ffmpeg path below to notice their source ending
        source_format = streamdetails.audio_format
        # ffmpeg holds PCM back until it has a block of it, which is up to 0.1 s
        to_float = (
            source_format != pcm_format
            and pcm_format.content_type == ContentType.PCM_F32LE
            and source_format.content_type in PCM_FULL_SCALE
            and source_format.sample_rate == pcm_format.sample_rate
            and source_format.channels == pcm_format.channels
        )
        if to_float or source_format == pcm_format:
            async with aclosing(
                self._open_audio_source_generator(streamdetails, input_burst=input_burst)
            ) as pcm:
                pending = bytearray()
                async for chunk in pcm:
                    if not to_float:
                        yield chunk
                        continue
                    pending.extend(chunk)
                    if aligned := take_aligned_pcm(pending, source_format):
                        yield pcm_to_float(aligned, source_format.content_type).tobytes()
            return
        # format mismatch → fall back to ffmpeg for resampling (still small chunks)
        stereo_source_filter = (
            self._stereo_source_filter(
                player_id, streamdetails.audio_format.channels, pcm_format.channels
            )
            if pcm_format.channels > 2
            else None
        )
        async with aclosing(
            self.get_media_stream(
                streamdetails=streamdetails,
                pcm_format=pcm_format,
                filter_params=[stereo_source_filter] if stereo_source_filter else None,
                chunk_seconds=AUDIO_SOURCE_CHUNK_SECONDS,
                channel_conform=stereo_source_filter is None,
                input_burst=input_burst,
            )
        ) as media_stream:
            async for chunk in media_stream:
                yield chunk

    def _open_audio_source_generator(
        self,
        streamdetails: StreamDetails,
        seek_position: int = 0,
        input_burst: float = LIVE_SOURCE_INPUT_BURST,
    ) -> AsyncGenerator[bytes]:
        """
        Open the raw PCM generator for an AudioSource, held to playback speed if it needs pacing.

        :param streamdetails: Details of the AudioSource to stream.
        :param seek_position: Requested seek offset in seconds.
        :param input_burst: Seconds a source that needs pacing may run ahead of playback speed.
        """
        arriving_format = arriving_audio_format(streamdetails)
        if streamdetails.stream_type == StreamType.CUSTOM:
            stream_prov = self._issuing_stream_provider(streamdetails)
            provider_stream = stream_prov.get_audio_stream(
                streamdetails, seek_position=seek_position if streamdetails.can_seek else 0
            )
            audio_source = audio_source_silence_keepalive(
                provider_stream,
                arriving_format,
                on_silence=(
                    partial(stream_prov.on_audio_source_silence, streamdetails, provider_stream)
                    if isinstance(stream_prov, AudioSourceMixin)
                    else None
                ),
            )
        elif streamdetails.stream_type == StreamType.NAMED_PIPE:
            assert isinstance(streamdetails.path, str)  # for type checking
            audio_source = read_named_pipe(streamdetails.path)
        else:
            raise AudioError(f"Unsupported stream_type {streamdetails.stream_type} for AudioSource")
        if not streamdetails.needs_pacing:
            return audio_source
        # -readrate limits how fast ffmpeg reads, not how fast the pipe in front of it
        # fills: unpaced, a producer that writes faster than realtime (librespot's pipe
        # backend) fills every buffer behind it with audio that a skip has to play out.
        return realtime_pcm_pacer(audio_source, arriving_format, initial_burst_s=input_burst)

    def _issuing_stream_provider(self, streamdetails: StreamDetails) -> AudioStreamMixin:
        """
        Return the provider instance that issued the stream details, to stream them from.

        :param streamdetails: The stream details to stream.
        :raises ProviderUnavailableError: When that instance is no longer available.
        """
        # Pin the exact instance: a domain fallback would stream from a sibling
        # account while the source-stream slot is charged to the issuing instance.
        provider = self.mass.get_provider(streamdetails.provider, return_unavailable=True)
        if provider is None or not provider.available:
            raise ProviderUnavailableError(
                f"Provider {streamdetails.provider} for stream is no longer available"
            )
        return cast("AudioStreamMixin", provider)

    def _resolve_player_dsp_config(self, player: PlayerProtocol) -> DSPConfig:
        """
        Resolve the effective DSP config for a player.

        Single source of truth shared by every code path that needs to know
        whether DSP will run for this player. A protocol uses the config of the
        player it is attached to; players whose grouping context prevents DSP get a
        disabled config back regardless.

        :param player: The protocol that renders the audio to resolve DSP config for.
        """
        dsp_player_id = self.resolve_player_dsp_config_id(player)
        dsp = self._get_dsp_config(dsp_player_id)
        if is_grouping_preventing_dsp(player):
            dsp.enabled = False
        return dsp

    def _unfolded_level_offset(
        self,
        streamdetails: StreamDetails,
        audio_buffer: AudioBuffer | None,
        stream_channels: int,
        flow_layout: FlowLayout | None = None,
    ) -> float:
        """
        Return the gain in dB that brings an item to the level its stereo mix plays at.

        :param streamdetails: The stream details of the item.
        :param audio_buffer: The buffer its audio is read from, None for one that holds the
            channels of the stream.
        :param stream_channels: Channel count of the stream.
        :param flow_layout: The layout of a multi-channel player the stream is built in,
            None for a stream that is in the layout its channel count names.
        """
        source_channels = arriving_audio_format(streamdetails).channels
        if source_channels <= 2 or stream_channels <= 2:
            return 0.0
        # the loudness of an item is that of its stereo mix, whose fold turns every channel
        # down. The folds on the way to this stream have done a part of that already
        buffer_channels = audio_buffer.pcm_format.channels if audio_buffer else stream_channels
        folded = get_fold_scale(source_channels, buffer_channels) * get_fold_scale(
            buffer_channels, stream_channels, flow_layout.layout if flow_layout else None
        )
        return round(20 * math.log10(get_fold_scale(source_channels, 2) / folded), 2)

    def _layout_filter(
        self,
        queue_item: QueueItem,
        audio_buffer: AudioBuffer,
        stream_channels: int,
        flow_layout: FlowLayout | None,
    ) -> str | ComplexFilter | None:
        """
        Return the filter that brings the audio of a queue item into the layout of its stream.

        None when FFmpeg's own widening or fold of the channel count does that.

        :param queue_item: The queue item, with its stream details resolved.
        :param audio_buffer: The buffer its audio is read from.
        :param stream_channels: Channel count of the stream.
        :param flow_layout: The layout of a multi-channel player the stream is built in,
            None for a stream that is in the layout its channel count names.
        """
        if flow_layout is None and stream_channels <= 2:
            return None
        assert queue_item.streamdetails is not None
        # of the source: a wider one that its buffer holds folded to stereo is no stereo source
        source_channels = arriving_audio_format(queue_item.streamdetails).channels
        if flow_layout is None:
            return self._stereo_source_filter(
                self.mass.player_queues.player_id_for(queue_item.queue_id),
                source_channels,
                stream_channels,
            )
        return get_ffmpeg_layout_filter(
            flow_layout.layout,
            # the fold goes by the channels the buffer holds, not by those of the source
            audio_buffer.pcm_format.channels,
            flow_layout.stereo_sources if source_channels <= 2 else STEREO_SOURCES_FRONT_SPEAKERS,
        )

    def _stereo_source_filter(
        self, player_id: str | None, input_channels: int, output_channels: int
    ) -> ComplexFilter | None:
        """
        Return the fragment that places a mono or stereo source in the stream of a player, or None.

        :param player_id: The player the audio plays on.
        :param input_channels: Channel count of the audio being read.
        :param output_channels: Channel count of the stream being opened.
        """
        if input_channels > 2 or output_channels <= 2:
            return None
        if (protocol := self._get_next_play_protocol(player_id)) is None:
            return None
        return get_ffmpeg_stereo_source_filter(
            self.get_stereo_sources(protocol), input_channels, output_channels
        )

    def _queue_channel_count(
        self, queue_id: str, get_codecs: Callable[[PlayerProtocol], Iterable[ContentType]]
    ) -> int:
        """
        Return the most channels the player of a queue gets a stream in.

        :param queue_id: The queue.
        :param get_codecs: Gives the codecs the stream can go out in for the protocol that plays.
        """
        protocol = self._get_next_play_protocol(self.mass.player_queues.player_id_for(queue_id))
        if protocol is None:
            return 2
        # the stream of a group is pulled by the protocol of its leader
        if (pulled := protocol.resolve_output_protocol().pull_channel_count(None)) is not None:
            return pulled
        return max(self.stream_channel_count(protocol, codec) for codec in get_codecs(protocol))

    def _get_next_play_protocol(self, player_id: str | None) -> PlayerProtocol | None:
        """
        Return the protocol a player renders through when it plays now, or None.

        :param player_id: The player of the queue or the source.
        """
        player = self.mass.players.get_player(player_id) if player_id else None
        # the output a play request picks, so that audio prepared ahead of a start is in the
        # layout the start plays
        return self.mass.players.get_next_play_protocol(player) if player is not None else None

    def _get_rendering_protocol_value[ValueT: ConfigValueType](
        self, player: PlayerProtocol | None, protocol_id: str, key: str, default: ValueT
    ) -> ValueT:
        """
        Return an audio setting of the protocol that renders the audio (see `get_output_channels`).

        :param player: The protocol that renders the audio, if it is attached.
        :param protocol_id: The id of the protocol that renders the audio.
        :param key: The key of the setting.
        :param default: The value when no protocol stores one.
        """
        own = player.player.own_protocol if player and player.player else None
        fallback = (
            self.mass.config.get_protocol_value(own.protocol_id, key, default) if own else default
        )
        source_id = protocol_id
        if player:
            source_id = player.underlying_protocol_id or player.protocol_id
        return self.mass.config.get_protocol_value(source_id, key, fallback)

    def _is_dsp_active_for_queue(self, queue_id: str | None) -> bool:
        """
        Return whether DSP runs on the queue's player and on every member of its group.

        :param queue_id: The queue to check; an unknown queue or player counts as no DSP.
        """
        if not queue_id or not (
            player := self.mass.players.get_player(self.mass.player_queues.player_id_for(queue_id))
        ):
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

    def _output_format(
        self,
        output_format_str: str,
        player: PlayerProtocol,
        content_sample_rate: int,
        content_bit_depth: int,
        media_type: MediaType,
        source_bit_depth: int,
    ) -> AudioFormat:
        """
        Return the format audio is encoded in for a player, see `get_output_format`.

        :param output_format_str: The codec the player asked for.
        :param player: The player the audio is encoded for.
        :param content_sample_rate: Sample rate of the internal PCM being encoded.
        :param content_bit_depth: Bit depth of the internal PCM being encoded.
        :param media_type: Media type being streamed.
        :param source_bit_depth: Bit depth of the source.
        """
        content_type: ContentType = ContentType.try_parse(output_format_str)
        stream_channels = self.stream_channel_count(player, content_type)
        player_supported_rates = (
            player.get_supported_sample_rates(content_type, stream_channels)
            if stream_channels > 2
            else player.get_supported_sample_rates(content_type)
        )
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
        if content_type.is_lossless():
            # a player that does not list the depth of the source gets the lowest one it does
            output_bit_depth = max(output_bit_depth, min(bit_depths_for_rate, default=16))
        if output_format_str == "pcm" or (
            content_type == ContentType.WAV and not player.reads_wav_header
        ):
            content_type = ContentType.from_bit_depth(output_bit_depth)

        output_channels_str = two_channel_output_mode(
            self.get_output_channels(player, player.protocol_id)
        )
        fmt = AudioFormat(
            content_type=content_type,
            sample_rate=output_sample_rate,
            bit_depth=output_bit_depth,
            channels=stream_channels
            if stream_channels > 2
            else (1 if output_channels_str != "stereo" else 2),
        )
        fmt.bit_rate = get_bit_rate(fmt)
        return fmt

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
        self,
        dsp_config_id: str,
        player: PlayerProtocol | None,
        input_format: AudioFormat,
        *,
        virtual_bass: bool,
    ) -> tuple[list[str | ComplexFilter], StoredProfile | None] | None:
        """
        Return the filter params of the room correction a stream plays, None when it plays none.

        :param dsp_config_id: The player whose room correction it is.
        :param player: The protocol that streams.
        :param input_format: The PCM format entering the player's DSP.
        :param virtual_bass: False to leave out the virtual bass of the correction.
        :return: The params and the stored profile they play, which is None for a preview.
        """
        if not self._room_correction_plays(dsp_config_id, player):
            return None
        if (preview := self._room_correction_previews.get(dsp_config_id)) is not None:
            if preview.stereo_only and input_format.channels != 2:
                return None
            stage = preview.stage
            if stage is not None and not virtual_bass:
                stage = replace(stage, virtual_bass=None)
            params = room_correction_params(stage, input_format) if stage else []
            # a correction the stream cannot carry stays out with its gain
            if stage is not None and not params:
                return None
            if preview.gain_db:
                params.append(f"volume={preview.gain_db}dB")
            return params, None
        profile = self.mass.room_correction.playing_profile(dsp_config_id)
        assert profile is not None
        stage = self.mass.room_correction.correction_stage(profile)
        if not virtual_bass:
            stage = replace(stage, virtual_bass=None)
        params = room_correction_params(stage, input_format)
        return (params, profile) if params else None

    def _passes_through(self, queue_item: QueueItem) -> bool:
        """
        Return whether an item is passed through to the player of its queue.

        :param queue_item: The queue item.
        """
        return self.passthrough_files.get(
            queue_item.streamdetails
        ) is not None and self.mass.streams.passes_through(queue_item)

    async def _identify_passthrough(
        self, queue_item: QueueItem, streamdetails: StreamDetails
    ) -> None:
        """
        Find out whether an item is passed through, on a player that is set to get such files.

        :param queue_item: The queue item.
        :param streamdetails: The stream details of the item.
        """
        if streamdetails.media_type != MediaType.TRACK:
            return
        protocol = self._get_next_play_protocol(
            self.mass.player_queues.player_id_for(queue_item.queue_id)
        )
        if protocol is None or not selected_passthrough_formats(self, protocol):
            return
        if await self.passthrough_files.identify(streamdetails) is None:
            return
        # settled here, before the item before it can start a fade into it
        if self.mass.streams.passes_through(queue_item, protocol):
            streamdetails.volume_normalization_mode = VolumeNormalizationMode.DISABLED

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
        playing: tuple[str, str, str | None] | None,
        max_heard_in: float,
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
        :param playing: The queue id, session id and queue item id (None for a flow stream) the
            stream plays.
        :param max_heard_in: Seconds from now after which a change the player would hear only
            then restarts playback instead.
        """
        handed_out = False
        open_stages: list[object] | None = None
        if playing is not None and playing[2] is not None:
            open_stages = self._open_item_stages.setdefault(playing[:2], [])
            open_stages.append(handover)

        async def _follow_plan(heard_late: bool = False) -> LiveDspAnswer:
            plan = get_output_plan(publish=False)
            if plan.filter_params[plan.dsp_param_count :] != rest:
                return LiveDspAnswer(taken=False)
            if (
                not heard_late
                and handed_out
                and open_stages is not None
                and open_stages[0] is not handover
            ):
                # a next item the player fetched while the one before still streams: what it
                # handed out plays after audio of the item before that would take the change,
                # so the change would be heard, then not, then heard again. A change that may
                # be heard late (loudness) is taken, as it never restarts playback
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
            heard = heard_at(frame / handover.input_format.sample_rate)
            if (
                not heard_late
                and heard is not None
                and heard - self.mass.loop.time() > max_heard_in
            ):
                # the player holds far more of the stream than its head start
                return LiveDspAnswer(taken=False)
            return LiveDspAnswer(True, heard)

        async def _hand_over(changed_id: str, heard_late: bool) -> LiveDspAnswer | None:
            return await _follow_plan(heard_late) if changed_id == dsp_config_id else None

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
                    handed_out = True
                    yield chunk
        finally:
            remove_handler()
            if open_stages is not None:
                open_stages.remove(handover)
                if not open_stages and playing is not None:
                    self._open_item_stages.pop(playing[:2], None)
            await handover.close()

    def _get_bass_management_params(
        self, player: PlayerProtocol | None, protocol_id: str, audio_format: AudioFormat
    ) -> list[str | ComplexFilter]:
        """
        Return the filters that play the bass of the main speakers of a player on its LFE channel.

        Nothing unless the audio has a 5.1 or 7.1 layout and bass management is on for the
        protocol. The LFE channel they hand on stays within full scale.

        :param player: The protocol that renders the audio, if it is attached.
        :param protocol_id: The id of the protocol that renders the audio.
        :param audio_format: The PCM format the filters run at.
        """
        if audio_format.channels not in MULTI_CHANNEL_LAYOUTS or not (
            self._get_rendering_protocol_value(player, protocol_id, CONF_BASS_MANAGEMENT, False)
        ):
            return []
        frequency = self._get_rendering_protocol_value(
            player, protocol_id, CONF_CROSSOVER_FREQUENCY, DEFAULT_CROSSOVER_FREQUENCY
        )
        high_pass = HighLowPassFilter(
            enabled=True,
            mode=HighLowPassMode.HIGH_PASS,
            frequency=frequency,
            slope=HighLowPassSlope.DB12,
        )
        return [
            # reads the main speakers before their bass is taken off
            bass_to_lfe_filter(audio_format, frequency),
            # the bass of every main speaker together can pass full scale on the LFE channel
            lfe_limiter_filter(audio_format),
            # two sections, as the low-pass of the bass has
            *filter_to_ffmpeg_params(high_pass, audio_format, ir_dir="", irs={}) * 2,
        ]

    def _get_channel_selection_params(
        self, channel_value: str, audio_format: AudioFormat, output_channels: int
    ) -> tuple[AudioChannel | None, list[str | ComplexFilter]]:
        """
        Return what the output channels of a player select of a stereo stream, and the filters.

        :param channel_value: The output channels: stereo, left, right or mono.
        :param audio_format: The PCM format the filters run at.
        :param output_channels: The channel count the audio goes out in.
        :return: The channel of the source that plays (all for the mix of both, None when
            nothing is selected) and the filters that select it.
        """
        source_channel = None
        channel_mix = ""
        # a single channel source is already the downmix and holds no FL/FR to select
        # from, where a pan would silently resolve every gain to zero
        if audio_format.channels > 1:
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
        if not channel_mix:
            return source_channel, []
        # the pan runs in the command that emits the handoff format, and it feeds
        # every channel of it explicitly: leaving ffmpeg to upmix from a single
        # channel costs 3 dB through its rematrix
        if output_channels == 1:
            return source_channel, [f"pan=mono|c0={channel_mix}"]
        return source_channel, [f"pan=stereo|c0={channel_mix}|c1={channel_mix}"]

    def _get_crossover_params(
        self,
        protocol_id: str,
        audio_format: AudioFormat,
        *,
        subwoofer: bool,
        stereo_source: bool = False,
    ) -> list[str | ComplexFilter]:
        """
        Return the filters that split the bass between a subwoofer and the main speakers.

        In a 5.1 or 7.1 format the main speakers and the subwoofer each have a channel. The
        filters of the subwoofer put what it plays on the LFE channel: the bass of every main
        speaker and the LFE of the audio. That channel can pass full scale behind them.

        :param protocol_id: The id of the protocol of the multi-channel player.
        :param audio_format: The PCM format the filters run at.
        :param subwoofer: True for the subwoofer, False for a main speaker that plays with it.
        :param stereo_source: Whether a 5.1 or 7.1 format holds a mono or stereo source, of
            which the subwoofer plays the front pair alone.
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
        level = 0
        if subwoofer:
            mode = HighLowPassMode.LOW_PASS
            own_crossover = config.get_protocol_value(
                protocol_id, CONF_SUBWOOFER_OWN_CROSSOVER, DEFAULT_SUBWOOFER_OWN_CROSSOVER
            )
            sections = 0 if own_crossover else 2 if high_pass_mains else 1
            # a gain above 0 dB clips loud bass
            level = min(
                config.get_protocol_value(
                    protocol_id, CONF_SUBWOOFER_LEVEL, DEFAULT_SUBWOOFER_LEVEL
                ),
                0,
            )
            if audio_format.channels in MULTI_CHANNEL_LAYOUTS:
                if own_crossover and not stereo_source:
                    frequency, sections = OWN_CROSSOVER_BASS_TOP_HZ, 1
                # the low-pass is on the bass of the main speakers alone: the LFE of the
                # audio plays at its full range, as on a player with one output for it
                bass = bass_to_lfe_filter(
                    audio_format,
                    frequency,
                    bass_gain=SUBWOOFER_BASS_GAIN,
                    lfe_gain=SUBWOOFER_LFE_GAIN,
                    sections=sections,
                    # what a placement adds on the other speakers is no bass, and would
                    # reach a subwoofer with a crossover of its own at its full range
                    front_pair_only=stereo_source,
                )
                # the subwoofer plays the LFE channel alone, so a gain on the stream is its level
                return [bass, f"volume={level}dB"] if level else [bass]
        else:
            mode = HighLowPassMode.HIGH_PASS
            sections = 2 if high_pass_mains else 0
        section = HighLowPassFilter(
            enabled=True, mode=mode, frequency=frequency, slope=HighLowPassSlope.DB12
        )
        # a high-pass or low-pass reads no impulse response
        params = filter_to_ffmpeg_params(section, audio_format, ir_dir="", irs={}) * sections
        if level:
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
        stream_channels: int = 2,
    ) -> AudioFormat:
        """
        Return a passthrough PCM format for a realtime AudioSource item.

        The format matches the source's native sample rate, bit depth and
        channel count whenever the player can accept them; if the player does
        not support the source's sample rate, it is snapped down to the
        closest supported rate. No F32 widening — realtime sources skip every
        processing stage that would otherwise need it. Surround sources are
        still folded down to stereo, unless the stream plays in 5.1 or 7.1.

        :param player: The player requesting the stream.
        :param streamdetails: Stream details for the AudioSource item.
        :param supported_sample_rates: Rates shared by every output player, if applicable.
        :param stream_channels: The channel count of the stream (see `stream_channel_count`).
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
            channels=(stream_channels if stream_channels > 2 else min(source_format.channels, 2)),
        )

    def _flow_stream_needs_restart(self, queue_track: QueueItem) -> bool:
        """
        Return True if the upcoming queue track requires exiting the flow stream.

        :param queue_track: The upcoming queue item.
        """
        # live audio (radio or plugin) cannot be flowed; let the
        # queue controller fall back to single-item streaming for this item
        if queue_track.media_type == MediaType.RADIO:
            self.logger.info(
                "Live media item %s (%s, %s) encountered in flow stream "
                "- breaking out to single item stream",
                queue_track.queue_item_id,
                queue_track.name,
                queue_track.media_type,
            )
            return True
        return False

    async def _resolve_overlay_input(
        self, queue: PlayerQueue
    ) -> tuple[str | LiveOverlay, tuple[int, ...], bool] | None:
        """
        Resolve the queue's overlay source to the input for ffmpeg.

        The caller closes the descriptors.

        :param queue: The queue whose overlay source to resolve.
        :return: The input, the descriptors it needs and whether its certificate must be
            verified; None (with a warning logged) when the source can not be resolved, so the
            caller can degrade to music-only playback.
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
            if streamdetails.stream_type == StreamType.CUSTOM:
                audio_format = arriving_audio_format(streamdetails)
                content_type = audio_format.content_type
                if not content_type.is_pcm() or content_type == ContentType.PCM:
                    # ffmpeg stops, and the music with it, on an input it can not open
                    raise AudioError(  # noqa: TRY301 - handled by except below
                        f"audio in {content_type} instead of raw PCM such as s16le"
                    )
                streamdetails.queue_id = queue.queue_id
                live_audio = self._in_stream_slot(
                    provider, stream_prov.get_audio_stream(streamdetails)
                )
                overlay = LiveOverlay(live_audio, audio_format, mapping.uri or mapping.name)
                return overlay, (), True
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

    async def _in_stream_slot(
        self, provider: Provider, overlay_audio: AsyncGenerator[bytes]
    ) -> AsyncGenerator[bytes]:
        """
        Yield the audio of a live overlay, which holds a stream slot of its provider meanwhile.

        :param provider: The provider that streams the overlay.
        :param overlay_audio: The audio of the overlay.
        :raises ProviderStreamLimitError: If the provider has no free slot.
        """
        # The music waits for the overlay, so the overlay does not wait for a slot. It takes
        # none in the name of the queue either: that would use up the one kept for its next track.
        stream_slot = (
            provider.acquire_stream_slot(0)
            if isinstance(provider, MusicProvider)
            else nullcontext()
        )
        async with stream_slot, aclosing(overlay_audio):
            async for chunk in overlay_audio:
                yield chunk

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
