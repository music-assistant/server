"""Playback session coordinator for Sendspin players."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field, replace
from itertools import chain, groupby
from typing import TYPE_CHECKING, Any, NamedTuple, cast
from uuid import UUID, uuid4

import numpy as np
from aiosendspin.models.types import AudioCodec as SendspinAudioCodec
from aiosendspin.server.audio import AudioFormat as SendspinAudioFormat
from aiosendspin.server.push_stream import (
    MAIN_CHANNEL,
    MIN_LEAD_FLOOR_US,
    PushStream,
    StreamStoppedError,
)
from aiosendspin.server.roles.player.v1 import PlayerV1Role
from music_assistant_models.enums import (
    ChannelLayout,
    ContentType,
    CrossfadeMode,
    MediaType,
    PlayerType,
    SpeakerChannel,
)
from music_assistant_models.errors import AudioError, MusicAssistantError
from music_assistant_models.media_items.audio_format import AudioFormat

from music_assistant.constants import (
    MULTI_CHANNEL_LAYOUTS,
    STEREO_SOURCES_FRONT_SPEAKERS,
    PlaybackMethod,
)
from music_assistant.controllers.streams.audio import LiveDspAnswer, overlay_mixed_in
from music_assistant.controllers.streams.audio_processing import get_media_session_id
from music_assistant.controllers.streams.controller import plays_as_flow
from music_assistant.helpers.audio import (
    arriving_audio_format,
    decoded_channels,
    fold_pcm_to_stereo,
    iter_pcm_slices,
    resample_pcm_audio,
)
from music_assistant.helpers.dsp import speaker_pick_filter
from music_assistant.helpers.dsp_loudness import plays_loudness
from music_assistant.helpers.ffmpeg import (
    FFMpeg,
    FlowLayout,
    get_ffmpeg_layout_filter,
    get_ffmpeg_stereo_source_filter,
    get_fold_scale,
    get_layout_stream_channels,
)
from music_assistant.helpers.filter_handover import _HANDOVER_LAND_TIMEOUT_SECONDS, FilterHandover
from music_assistant.helpers.live_timeline import DriftResampler, LiveTimeline, Placement
from music_assistant.helpers.util import import_module_in_thread
from music_assistant.models.media_capabilities import AudioSourceMixin, AudioSourceRefusedError
from music_assistant.models.music_provider import ProviderStreamLimitError
from music_assistant.models.player import PlayerMedia
from music_assistant.models.player_protocol import NativeAnnouncementUnavailable
from music_assistant.providers.sendspin.bridge_role import (
    BRIDGE_BIT_DEPTH,
    BRIDGE_CHANNELS,
    BRIDGE_SAMPLE_RATE,
    BridgePlayerRole,
)
from music_assistant.providers.sendspin.constants import CONF_SMOOTH_TRANSITIONS
from music_assistant.providers.sendspin.pause_fade import PauseFade
from music_assistant.providers.sendspin.skip_crossfade import SKIP_CROSSFADE_S, SkipCrossfade

if TYPE_CHECKING:
    import logging
    from collections.abc import AsyncGenerator, Callable, Coroutine, Iterable, Sequence

    from aiosendspin.server.client import SendspinClient
    from aiosendspin.server.roles import Role
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.controllers.streams.audio_processing import AudioOutputPlan
    from music_assistant.controllers.streams.live_sources import AudioSourceStream
    from music_assistant.helpers.dsp import ComplexFilter
    from music_assistant.helpers.live_timing import LiveTiming

    from .announce_overlay import AnnouncementOverlay
    from .multi_channel import SpeakerOutput
    from .player import SendspinPlayer
    from .provider import SendspinProvider


# Default session PCM format (MA-side and wire) used until _run_playback picks the
# session rate. Same sample format expressed in both MA and Sendspin types.
_DEFAULT_PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_F32LE,
    sample_rate=48000,
    bit_depth=32,
    channels=2,
)
_DEFAULT_SENDSPIN_PCM_FORMAT = SendspinAudioFormat(
    sample_rate=48000,
    bit_depth=32,
    channels=2,
    sample_type="float",
)
# Media types whose upstream always feeds at realtime rate, so the Sendspin queue
# cannot grow after playback begins and their send-ahead stays at the min_buffer_ms
# floor. Buffered types (tracks, podcasts, etc.) race ahead and fill the queue
# naturally, so their send-ahead may extend to a larger required_lead_time_ms without
# lasting cost. A track from a source that feeds just-in-time (StreamDetails.is_realtime)
# is buffered too. Its longer lead lasts the whole stream but only delays the start,
# while the live send-ahead makes a member that needs a long startup lead drop the
# start of the track.
_LIVE_MEDIA_TYPES: frozenset[MediaType] = frozenset(
    {
        MediaType.RADIO,
        MediaType.AUDIO_SOURCE,
        MediaType.PLUGIN_SOURCE,
    }
)


# Sample rate ceiling for lossy output codecs — anything above is wasted bandwidth.
_LOSSY_MAX_SAMPLE_RATE = 48000
# Max PCM slice fed to the producer per iteration.
_PRODUCER_SLICE_US = 100_000
# Max pending chunks between producer and committer before the producer blocks.
_PRODUCER_BACKLOG_SIZE = 64
# Backpressure threshold: push stream sleeps when buffered audio exceeds this.
_PRODUCER_BUFFER_LIMIT_US = 30_000_000
# A source that hands its audio over just-in-time (StreamDetails.is_realtime) delivers only a
# little faster than it plays, and on a queue that crossfades the streams controller holds the
# end of its track back out of what it delivered beyond what the session read. So on such a
# queue the session reads ahead of such a source at this lead for the hold, which then grows
# evenly to the limit above over the ramp.
_REALTIME_START_LEAD_US = 5_000_000
_REALTIME_LEAD_HOLD_US = 300_000_000
_REALTIME_LEAD_RAMP_US = 600_000_000
# The session always reads such a source this much further ahead than the push stream schedules
# new audio. A stall of the source, such as the cold start of its next track, may last this long
# before the push stream moves the play timeline on, which every player hears as a gap.
_REALTIME_LEAD_HEADROOM_US = 2_000_000
# A session buffers this little while it follows DSP changes live, so a change is heard within
# seconds, though never less than a client's lead plus the margin
_SWITCHING_BUFFER_LIMIT_US = 2_000_000
_SWITCHING_BUFFER_MARGIN_US = 1_000_000
# PCM a buffered source queues before its first commit, which carries all of it. That schedules
# this much audio ahead of real time at once, so neither a producer that lags right after the
# start nor a slow first commit moves the play timeline.
_START_QUEUE_US = 500_000
# Commits from the start of a stream in which a moved play timeline is a debug line. A later
# move is a gap on every player, so it is a warning.
_START_LOG_COMMITS = 20
# The least time between two warnings about a moved play timeline, so a producer that lags all
# the time does not fill the log. A warning counts the moves since the one before it.
_MOVE_WARNING_INTERVAL_US = 60_000_000
# How long the session waits, after its audio played out, for a next item the queue still names.
_LATE_HANDOVER_TIMEOUT_S = 10
# How long before its audio plays out a session stops waiting for an item added after its last
# one, which leaves the end of that audio the lead time the players need.
_LAST_AUDIO_LEAD_US = 5_000_000
# Start join promotion once catchup processor lag is within this window of the history tail.
_JOIN_PROMOTE_ARM_WINDOW_US = 2_000_000
# Accept catchup output within this margin of the promotion target.
_JOIN_PROMOTE_TOLERANCE_US = 50_000
# Abort join catchup if promotion hasn't completed within this.
_JOIN_PROMOTION_TIMEOUT_S = 15.0
# Anchor movement that publishes elapsed time and refreshes beats right away.
ANCHOR_REBASE_SIGNIFICANT_US = 500_000
# On top of the lead time the players need: how far ahead of now an announcement is mixed
# into audio that was sent already. It covers what a player's encoder holds back and the
# time the cut itself takes.
_ANNOUNCEMENT_MARGIN_US = 300_000
# Audio that cannot be sent again plays out before an announcement starts: what a live
# source was sent ahead, or the rest of an item before one in another format. This is the
# longest such wait. An announcement that would start later than that is not mixed in.
_ANNOUNCEMENT_MAX_WAIT_US = 3_000_000
# A pause whose fade would start later than this after the pause is not faded but cut.
_PAUSE_FADE_MAX_DELAY_US = 2_000_000
# The longest a pause waits for its fade to play out, also when the source stalls meanwhile.
_PAUSE_FADE_TIMEOUT_S = 5.0
# A skip whose crossfade would start later than this after the skip is not crossfaded but cut.
_SKIP_CROSSFADE_MAX_DELAY_US = 2_000_000
# What the commit of the first audio of an item skipped to takes at most, so it still plays at
# the start of the crossfade.
_SKIP_COMMIT_SLACK_US = 50_000
_LIVE_TIMING_LOG_INTERVAL_US = 60_000_000
# A live source may only know whether it has play times once its first audio arrives, after
# the server already sent some silence; until then, keep checking.
_LIVE_TIMING_RESOLVE_US = 2_000_000
# How much earlier than the players need it a live source has to hand its audio over: what it
# takes to get to the push stream, with room for a stall of the server of about 0.2 seconds:
# a longer one is heard as a gap, on all players.
_LIVE_SOURCE_MARGIN_US = 250_000
# Retain committed history this far behind real-time for late-join backfill.
# This pre-history also warms up ffmpeg's internal filter buffers so the DSP
# output has settled by the time the member's channel goes live.
_HISTORY_KEEP_PAST_US = 1_000_000
# How long after a member joined, or got another 5.1 or 7.1 layout, the session looks whether
# its stream has to start again for it. Changes within this time are one check.
_RESTART_CHECK_DELAY_S = 1.0


class _BufferedFfmpegProcessor:
    """FFmpeg wrapper with small output carry-over buffer and duration-based reads."""

    def __init__(self, ffmpeg: FFMpeg | FilterHandover, audio_format: AudioFormat) -> None:
        self._ffmpeg = ffmpeg
        self._output_buffer = bytearray()
        bytes_per_sample = max(1, int(audio_format.bit_depth // 8))
        self._sample_rate = int(audio_format.sample_rate)
        self._frame_size = bytes_per_sample * int(audio_format.channels)
        self._bytes_per_second = self._sample_rate * self._frame_size
        # ~25ms worth of audio per read syscall.
        self._read_quantum_bytes = max(1, int(self._bytes_per_second * 0.025))
        self._produced_output_us = 0
        # output still to drop, see discard_output_us
        self._discard_bytes = 0
        self._frames_out = 0
        # the frames handed out when a commit was scheduled last, and the session clock time
        # the frame after them plays at
        self._play_anchor: tuple[int, int] | None = None
        # set when a commit was scheduled and when the process closes
        self._committed = asyncio.Event()
        self._closed = False

    async def start(self) -> None:
        await self._ffmpeg.start()

    async def close(self) -> None:
        self._closed = True
        self._committed.set()
        await self._ffmpeg.close()

    async def push(self, pcm: bytes) -> None:
        await self._ffmpeg.write(pcm)

    async def write_eof(self) -> None:
        """Signal no more input, causing ffmpeg to flush its internal buffers."""
        await self._ffmpeg.write_eof()

    def discard_output_us(self, duration_us: int) -> None:
        """
        Drop the next output of ffmpeg, for audio it is only pushed to settle its filters on.

        :param duration_us: The length of the output to drop.
        """
        discard_bytes = self._target_bytes_for_duration_us(duration_us)
        self._discard_bytes += discard_bytes
        # a frame a handover plays from counts the dropped output too
        self._frames_out += discard_bytes // self._frame_size

    async def hand_over(self, filter_params: tuple[str | ComplexFilter, ...]) -> int | None:
        """
        Play another filter chain from now on, without a gap in the output.

        :param filter_params: The filter chain to play.
        :return: The frame of the output the chain plays from, None when no crossfade to it
            started.
        """
        if not isinstance(self._ffmpeg, FilterHandover):
            raise AudioError("This filter process cannot switch its chain")
        return await self._ffmpeg.hand_over(filter_params)

    def mark_played_until(self, time_us: int) -> None:
        """Note the session clock time at which the output handed out so far has played."""
        self._play_anchor = (self._frames_out, time_us)
        self._committed.set()

    async def play_time_us(self, frame: int) -> int | None:
        """
        Return the session clock time a frame of the output plays at.

        The time is told from a commit that carries the frame, which the call waits for.

        :param frame: The frame of the output.
        :return: None when the process closed before such a commit.
        """
        while not self._closed and (self._play_anchor is None or self._play_anchor[0] <= frame):
            self._committed.clear()
            await self._committed.wait()
        if self._closed or self._play_anchor is None:
            return None
        anchor_frame, anchor_us = self._play_anchor
        return anchor_us + (frame - anchor_frame) * 1_000_000 // self._sample_rate

    @property
    def produced_output_us(self) -> int:
        """Return cumulative output duration currently drained from ffmpeg."""
        return self._produced_output_us

    async def read_duration_us(self, duration_us: int) -> bytes:
        """Block-read exactly `duration_us` worth of processed PCM from ffmpeg."""
        target_bytes = self._target_bytes_for_duration_us(duration_us)
        if target_bytes == 0:
            return b""

        while len(self._output_buffer) < target_bytes:
            missing = target_bytes - len(self._output_buffer)
            read_size = max(self._read_quantum_bytes, missing)
            chunk = await self._ffmpeg.readexactly(read_size)
            if not chunk:
                break
            self._buffer_output(chunk)

        out = bytes(self._output_buffer[:target_bytes])
        del self._output_buffer[:target_bytes]
        self._frames_out += len(out) // self._frame_size
        return out

    async def drain_available(self) -> int:
        """
        Non-blocking drain of ffmpeg stdout into internal buffer.

        Returns cumulative produced output duration in microseconds.
        """
        while True:
            try:
                # 1ms timeout: non-blocking check for available data.
                chunk = await asyncio.wait_for(
                    self._ffmpeg.read(self._read_quantum_bytes),
                    timeout=0.001,
                )
            except TimeoutError:
                break
            if not chunk:
                break
            self._produced_output_us += self._duration_us_for_bytes(self._buffer_output(chunk))
            if len(chunk) < self._read_quantum_bytes:
                break
        return self._produced_output_us

    async def drain_forever(self) -> None:
        """Continuously drain ffmpeg stdout into internal buffer until EOF."""
        while True:
            chunk = await self._ffmpeg.read(self._read_quantum_bytes)
            if not chunk:
                break
            self._produced_output_us += self._duration_us_for_bytes(self._buffer_output(chunk))

    def pop_duration_us(self, duration_us: int) -> bytes | None:
        """Pop exactly `duration_us` from already buffered output, or None if insufficient."""
        target_bytes = self._target_bytes_for_duration_us(duration_us)
        if target_bytes == 0:
            return b""
        if len(self._output_buffer) < target_bytes:
            return None
        out = bytes(self._output_buffer[:target_bytes])
        del self._output_buffer[:target_bytes]
        self._frames_out += len(out) // self._frame_size
        return out

    def buffered_duration_us(self) -> int:
        """Return buffered output duration currently available for immediate pop."""
        return self._duration_us_for_bytes(len(self._output_buffer))

    def _buffer_output(self, chunk: bytes) -> int:
        """
        Buffer output read from ffmpeg, without what is to be dropped.

        :param chunk: The output read.
        :return: The number of bytes that were buffered.
        """
        if self._discard_bytes:
            dropped = min(self._discard_bytes, len(chunk))
            self._discard_bytes -= dropped
            chunk = chunk[dropped:]
        self._output_buffer.extend(chunk)
        return len(chunk)

    def _duration_us_for_bytes(self, byte_count: int) -> int:
        if byte_count <= 0 or self._sample_rate <= 0 or self._frame_size <= 0:
            return 0
        frames = byte_count // self._frame_size
        if frames <= 0:
            return 0
        return int((frames * 1_000_000) / self._sample_rate)

    def _target_bytes_for_duration_us(self, duration_us: int) -> int:
        """Convert duration to frame-aligned PCM byte count."""
        if duration_us <= 0 or self._sample_rate <= 0 or self._frame_size <= 0:
            return 0
        samples = max(0, int((duration_us * self._sample_rate + 500_000) / 1_000_000))
        return samples * self._frame_size


class _PulledAudio(NamedTuple):
    """The audio of a chunk as it was pulled in more than two channels, for layout members."""

    pcm: bytes
    # whether every channel was turned down to the level it has in the stereo mix
    at_mix_level: bool


@dataclass(slots=True)
class _HistoryChunk:
    start_time_us: int
    duration_us: int
    pcm: bytes
    timeline_start_us: int
    pcm_format: AudioFormat
    # the audio as it was pulled, of an item pulled in more than two channels
    pulled: _PulledAudio | None = None
    pull_channels: int = 2
    # the layout of a multi-channel player that audio was built in, None for none
    pull_layout: ChannelLayout | None = None


@dataclass(slots=True)
class _PendingChunk:
    pcm: bytes
    duration_us: int
    # the later item whose first chunk this is
    starts_item: PlayerMedia | None = None
    # the audio as it was pulled, of an item pulled in more than two channels
    pulled: _PulledAudio | None = None
    # frames of the item's stream before this chunk
    position: int = 0


class _PendingQueue(asyncio.Queue[_PendingChunk | None]):
    """The chunks waiting for commit, which also takes chunks back in front."""

    _requeueing = False

    def requeue(self, chunks: Sequence[_PendingChunk]) -> None:
        """
        Put chunks back in front of the queue, also beyond its size.

        :param chunks: The chunks, in the order they are committed in.
        """
        self._requeueing = True
        try:
            for chunk in reversed(chunks):
                self.put_nowait(chunk)
        finally:
            self._requeueing = False

    def full(self) -> bool:
        """Return whether the queue takes no more chunks from its producer."""
        return not self._requeueing and super().full()

    def _put(self, item: _PendingChunk | None) -> None:
        if self._requeueing:
            self._queue.appendleft(item)  # type: ignore[attr-defined]
        else:
            super()._put(item)


@dataclass(slots=True)
class _ItemReplacement:
    media: PlayerMedia
    # where the replaced item starts in the session audio
    offset_us: int
    # False when only a restart from the current position replaces the item
    done: asyncio.Future[bool]


@dataclass(slots=True)
class _Skip:
    media: PlayerMedia
    # False when the session cannot crossfade into the item
    done: asyncio.Future[bool]


@dataclass(slots=True)
class _JoinCatchupState:
    """
    Per-member state for a join-catchup processor replaying history through DSP.

    The processor is fed historical + live PCM via ``input_queue``.  Once its
    output catches up to the live stream (within tolerance), it is promoted to
    the member's live pipeline.  See ``_inject_ready_join_historical`` for the
    full promotion lifecycle.
    """

    processor: _BufferedFfmpegProcessor
    input_queue: asyncio.Queue[bytes | None]
    writer_task: asyncio.Task[None]
    drainer_task: asyncio.Task[None]
    snapshot_task: asyncio.Task[None] | None = None
    # The filter chain the processor was started with.
    filter_params: tuple[str | ComplexFilter, ...] = ()
    # The channel count of the audio the processor takes, and the scale it folds that by.
    input_channels: int = 2
    fold_scale: float = 1.0
    # Timeline position of the first history chunk fed into the processor.
    first_history_start_us: int | None = None
    # Timeline position up to which PCM has been enqueued into the processor.
    fed_until_us: int | None = None
    # End of the history snapshot taken when catchup started.
    history_end_us: int | None = None
    # Locked target: once set, promotion fires when output reaches this point.
    promotion_target_end_us: int | None = None
    # Monotonic time when promotion was armed, used for timeout detection.
    promotion_armed_monotonic_s: float | None = None
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass(slots=True)
class _PipelineConfig:
    requires_transform: bool
    filter_params: tuple[str | ComplexFilter, ...]
    dsp_config_id: str | None = None
    # the chain follows the player's volume, so it switches also in a session that buffers far
    follows_volume: bool = False
    # The channel counts the chain takes and gives. More than two for a member with a 5.1 or
    # 7.1 layout: it gives that layout, and takes the one the item is pulled in.
    input_channels: int = 2
    output_channels: int = 2
    # False for a chain that starts with its own placement of a stereo source in the layout
    channel_conform: bool = True
    # True for the chain of a member that plays in a 5.1 or 7.1 layout, and of a speaker of a
    # multi-channel player that picks its channels from one. It is read from the layout of
    # the member: the channel counts of a chain do not tell it
    on_layout: bool = False
    # The layout of a multi-channel player the audio the chain takes was built in, None for
    # none. A chain that differs by it has other filters.
    input_layout: ChannelLayout | None = None
    # the factor the chain turns every channel down by where it folds the audio it takes
    fold_scale: float = 1.0

    @property
    def signature(self) -> tuple[bool, tuple[str | ComplexFilter, ...], int, int, bool]:
        return (
            self.requires_transform,
            self.filter_params,
            self.input_channels,
            self.output_channels,
            self.on_layout,
        )


@dataclass(slots=True)
class _MemberPipeline:
    player_id: str
    channel_id: UUID
    config: _PipelineConfig
    processor: _BufferedFfmpegProcessor | None = None
    ready: bool = False
    push_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # held while the processor is handed over to a changed filter chain
    hand_over_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # the event loop time the member plays the chain it was handed over to last, when known
    chain_heard_at: float | None = None


class _TimelineMoveWarnings:
    """Warn about the moves of a stream's play timeline, at most once a minute."""

    def __init__(self, logger: logging.Logger) -> None:
        """
        Initialize the warnings for one stream.

        :param logger: The logger of the player that plays the stream.
        """
        self._logger = logger
        self._moves = 0
        self._moved_us = 0
        self._lead_us = 0
        self._last_warning_us: int | None = None

    def add(self, moved_us: int, lead_us: int, now_us: int) -> None:
        """
        Count a move, and warn about the moves since the last warning once that is long enough ago.

        :param moved_us: How far the play timeline moved.
        :param lead_us: How far ahead of now the audio after the move is scheduled.
        :param now_us: The time of the move on the clock of the push stream.
        """
        self._moves += 1
        self._moved_us += moved_us
        self._lead_us = lead_us
        if (
            self._last_warning_us is None
            or now_us - self._last_warning_us >= _MOVE_WARNING_INTERVAL_US
        ):
            self.flush()
            self._last_warning_us = now_us

    def flush(self) -> None:
        """Warn about the moves that no warning reported yet."""
        if not self._moves:
            return
        self._logger.warning(
            "Play timeline moved %d time(s), %+.1f ms in all: the audio came later than the "
            "%.1f ms ahead the players need it, so they all played a gap",
            self._moves,
            self._moved_us / 1000,
            self._lead_us / 1000,
        )
        self._moves = self._moved_us = 0


class SendspinPlaybackSession:
    """
    Coordinates playback for a Sendspin player group leader.

    The push stream supports multi-channel audio: members that need per-player
    DSP (EQ, channel mixing, output routing) each get a dedicated ffmpeg
    processor and a separate channel. Members without DSP share MAIN_CHANNEL
    and receive the raw PCM directly.

    Playback runs as two concurrent coroutines inside ``_run_playback``:

    * **Producer** -- reads PCM from the MA stream, slices it into fixed-size
      chunks, queues them, and writes each slice into per-member ffmpeg
      processors (transform push) in parallel.
    * **Consumer** -- dequeues chunks, reads the corresponding transformed
      output from each processor (transform read), prepares all channels on
      the push stream, commits audio, and applies backpressure via
      ``sleep_to_limit_buffer``.

    The first commit of a buffered source waits until ``_START_QUEUE_US`` of audio is
    queued and carries all of it, so the start is scheduled ahead of real time.

    When a new member joins mid-playback, a *join-catchup* processor replays
    committed history through the member's DSP chain so it can be promoted
    to the live pipeline without an audible gap.
    """

    def __init__(self, player: SendspinPlayer) -> None:
        """Initialize session coordinator bound to the owning player."""
        self.player = player
        self.playback_task: asyncio.Task[None] | None = None
        self.pending_join_members: set[str] = set()
        self._state_lock = asyncio.Lock()
        self._members: set[str] = set()
        self._member_pipelines: dict[str, _MemberPipeline] = {}
        self._push_stream: PushStream | None = None
        self._playback_running = False
        self._producer_eof_sent = False
        self._timeline_start_us: int | None = None
        # where the next chunk to commit starts in the session audio, which counts the audio
        # a live source had left out too
        self._produced_audio_us = 0
        self._history: deque[_HistoryChunk] = deque()
        self._join_catchup: dict[str, _JoinCatchupState] = {}
        self._pipeline_config_cache: dict[str, _PipelineConfig] = {}
        # the channel of a member that is sent nothing, which no pipeline feeds
        self._unfed_channel = uuid4()
        self._preassigned_channels: dict[str, UUID] = {}
        self._mapping_dirty = True
        self._cancel_requested = False
        # PCM formats are refreshed at the start of every _run_playback, and at each
        # later item when items keep their own format: the wire/MA-side rate follows the
        # source within the range of rates the members play (see _select_session_pcm_formats),
        # F32 is always used internally for DSP headroom.
        self._pcm_format: AudioFormat = _DEFAULT_PCM_FORMAT
        self._sendspin_pcm_format: SendspinAudioFormat = _DEFAULT_SENDSPIN_PCM_FORMAT
        # The channel count the item that is opened is pulled in: 2, or the 5.1 or 7.1 of
        # its source while a member takes a layout. The session audio is its stereo mix.
        self._pull_channels = 2
        # The layout of a multi-channel player that item is built in, of a continuous stream
        # whose members all play in it. With the channel count it makes up the pull: one that
        # is built in a layout is not folded again by the speakers that pick from it.
        self._pull_layout: ChannelLayout | None = None
        self._queue_id: str | None = None
        self._queue_session_id: str | None = None
        # stream details of the item the session sends, which the players' sample rate follows
        self._item_streamdetails: StreamDetails | None = None
        # whether the session blends the audio of its items, and whether it mixes an overlay in
        self._start_mixes: tuple[bool, bool] = (False, False)
        # the session's items in play order, each with where its audio starts in the session audio
        self._item_starts: list[tuple[int, PlayerMedia]] = []
        # the channel count each of those items was pulled in, by where it starts
        self._item_pulls: dict[int, int] = {}
        # the layout each of those items was built in, of the ones built in one
        self._item_layouts: dict[int, ChannelLayout] = {}
        # the opened item whose source sent no audio yet
        self._opening_item: PlayerMedia | None = None
        # the item the queue handed over to play after the last opened one
        self._next_media: PlayerMedia | None = None
        self._next_media_ready = asyncio.Event()
        # the session sent the end of its audio, so it plays no further item
        self._audio_ended = False
        # where items start whose head the item before mixed into its own tail
        self._faded_in_offsets: set[int] = set()
        self._producer_task: asyncio.Task[None] | None = None
        self._replacement: _ItemReplacement | None = None
        self._skip: _Skip | None = None
        # the announcement mixed into the session audio, the fade of a pause, or the crossfade
        # of a skip
        self._announcement: AnnouncementOverlay | PauseFade | SkipCrossfade | None = None
        # whether the running stream plays at the play times of its live source
        self._timed_live_audio = False
        # wakes a commit loop that waits for audio, while a playback runs
        self._wake_commit_loop: Callable[[], None] | None = None
        # Held while the member DSP processes are (re)started or fed: they take the session
        # audio in order, also the audio an announcement has them process again.
        self._dsp_feed_lock = asyncio.Lock()
        # bumped when the member DSP processes were fed all queued audio again
        self._dsp_generation = 0
        self._dsp_refeed_task: asyncio.Task[None] | None = None
        # the queued chunks that task still has to feed, the one it feeds now first
        self._dsp_refeed_chunks: deque[_PendingChunk] = deque()
        # where in the session audio the audio starts that every member got in the format
        # it has now: a member takes no cut in audio it was sent in another format
        self._member_format_offset_us = 0
        # whether the session started while the DSP of one of its clients was live, which
        # gives its filter processes a chain that can be switched
        self._switching = False
        # whether the session still follows DSP changes live, with a short buffer. Once no
        # DSP of its clients is live any more it buffers far ahead until it ends
        self._short_buffer = False
        # the DSP configs that were live at some time in the session, by their id
        self._live_dsp_ids: set[str] = set()
        # the handovers of members that joined on an older filter chain than their config names
        self._join_handovers: set[asyncio.Task[LiveDspAnswer | None]] = set()

    def flow_track_anchor_us(self, track_start_offset_us: int) -> int | None:
        """
        Server-clock time of the current flow track's file-position 0.

        ``track_start_offset_us`` is the current track's start offset within the
        flow stream (minus its file seek), so beats timed from the track file
        map onto the shared audio timeline regardless of queue position. Returns
        None until the first chunk commits and the timeline anchor is known.
        """
        if self._timeline_start_us is None:
            return None
        return self._timeline_start_us + track_start_offset_us

    def item_start_us(self, queue_item_id: str, now_us: int) -> int | None:
        """
        Return the server-clock time where the given queue item's audio starts playing.

        :param queue_item_id: The queue item to look up among this session's items.
        :param now_us: The current server-clock time. Of an item that plays more than once, it
            picks the pass that plays then, or the next pass while another item plays then.
        """
        if self._timeline_start_us is None:
            return None
        passes: list[int] = []
        playing_item_id: str | None = None
        for offset_us, media in self._item_starts:
            start_us = self._timeline_start_us + offset_us
            if start_us <= now_us:
                playing_item_id = media.queue_item_id
            if media.queue_item_id == queue_item_id:
                passes.append(start_us)
        if not passes:
            return None
        if (
            playing_item_id != queue_item_id
            and (next_us := next((start_us for start_us in passes if start_us > now_us), None))
            is not None
        ):
            return next_us
        # the pass that plays now, or the last one of an item that ended; else the first one
        return max((start_us for start_us in passes if start_us <= now_us), default=passes[0])

    def upcoming_item(self) -> tuple[PlayerMedia, PlayerMedia, int] | None:
        """Return the item playing now, the item after it, and the server-clock time it starts."""
        push_stream = self._push_stream
        if push_stream is None or (anchor_us := self._timeline_start_us) is None:
            return None
        playing_offset_us, playing = self._playing_item(anchor_us, push_stream.now_us())
        if playing is None:
            return None
        return next(
            (
                (playing, media, anchor_us + offset_us)
                for offset_us, media in self._started_items()
                if offset_us > playing_offset_us
            ),
            None,
        )

    def set_next_media(self, media: PlayerMedia) -> bool:
        """
        Hand over the item to play after the one playing now.

        :param media: The item that follows the playing one.
        :return: False when the session cannot play it next, because another item was already
            sent ahead in its place or the end of its audio was sent. Only replace_next_media
            or a restart from the current position plays it then.
        """
        if self._audio_ended:
            return False
        if (replacement := self._replacement) is not None:
            # the cut still running plays this item in place of the one it replaces
            replacement.media = media
            return True
        current = self.player.current_media
        opened = [item for _, item in self._item_starts]
        if opened and opened[-1] is not current and any(item is current for item in opened):
            # the last opened item does not play yet, so it was sent ahead
            sent_ahead = opened[-1]
            if media.queue_item_id != sent_ahead.queue_item_id:
                return False
            # the same item is handed over again, unless the queue repeats it after itself
            if self._following_item_id(sent_ahead) != media.queue_item_id:
                return True
        self._next_media = media
        self._next_media_ready.set()
        return True

    async def replace_next_media(self, media: PlayerMedia) -> bool:
        """
        Replace the item sent ahead after the one playing now, keeping the audio before it.

        :param media: The item that now follows the playing one.
        :return: False when only a restart from the current position replaces the item.
        """
        if (replacement := self._replacement) is not None:
            # the cut still running plays this item in place of the one it replaces
            replacement.media = media
            return True
        task = self._producer_task
        push_stream = self._push_stream
        if (
            task is None
            or task.done()
            or push_stream is None
            or (anchor_us := self._timeline_start_us) is None
        ):
            return False
        playing_offset_us, _ = self._playing_item(anchor_us, push_stream.now_us())
        offset_us = next((o for o, _ in self._item_starts if o > playing_offset_us), None)
        if offset_us is None or offset_us in self._faded_in_offsets:
            return False
        if media.source_id and self.player.mass.streams.audio.fade_pending(media.source_id):
            # the cut would drop a fade into a later item, which only a restart resets
            return False
        replacement = self._replacement = _ItemReplacement(
            media, offset_us, asyncio.get_running_loop().create_future()
        )
        task.cancel()
        return await asyncio.shield(replacement.done)

    async def skip_to(self, media: PlayerMedia) -> bool:
        """
        Skip to another item of the queue the session plays, with a short crossfade into it.

        The item that plays fades out over the start of the given item, from the first audio
        the players can still take anew. The players keep their stream.

        :param media: The item of the queue to play now.
        :return: False when the session cannot crossfade into the item, so only a new playback
            plays it.
        """
        task = self._producer_task
        push_stream = self._push_stream
        if (
            task is None
            or task.done()
            or push_stream is None
            or self._announcement is not None
            or self._replacement is not None
            or not self.player.config.get_value(CONF_SMOOTH_TRANSITIONS, True)
            # the queue starts a continuous stream anew for any item
            or self.player.playback_method is not PlaybackMethod.PLAYER_QUEUE
            or not media.source_id
            or media.source_id != self._queue_id
            or not media.queue_item_id
            or self._plays_live_audio(media)
            or any(self._plays_live_audio(item) for _, item in self._item_starts)
            or self.player.mass.streams.audio.fade_pending(media.source_id)
            or not self._group_takes_timed_clears()
            # not offered on the outputs of bridged players, which it was not tried on
            or any(
                isinstance(role, BridgePlayerRole)
                for client in self.player.api.group.clients
                for role in client.active_roles
            )
            or self._pull_channels != 2
            or self._item_pull(media) != (2, None)
            or (start_us := self.earliest_announcement_us()) is None
            or start_us - push_stream.now_us() > _SKIP_CROSSFADE_MAX_DELAY_US
        ):
            return False
        # set now, so no pause fade or announcement starts while the session cuts for the skip
        self._announcement = SkipCrossfade(self._pcm_format)
        skip = self._skip = _Skip(media, asyncio.get_running_loop().create_future())
        task.cancel()
        return await asyncio.shield(skip.done)

    @property
    def plays_audio(self) -> bool:
        """Return whether the session is sending audio that has not come to its end."""
        push_stream = self._push_stream
        return (
            self._wake_commit_loop is not None
            and push_stream is not None
            and not push_stream.is_stopped
            and self._timeline_start_us is not None
            and not self._audio_ended
        )

    def can_mix_announcement(self) -> bool:
        """Return whether an announcement can be mixed into the audio the session sends."""
        return self.earliest_announcement_us() is not None

    def earliest_announcement_us(self) -> int | None:
        """
        Return the server-clock time an announcement can start at.

        None when it cannot be mixed in: nothing plays, the audio is about to end, or the
        audio that was sent would keep the announcement waiting too long.
        """
        push_stream = self._push_stream
        if push_stream is None or not self.plays_audio:
            return None
        earliest_us, sent_until_us, resend = self._replaceable_audio(push_stream)
        # without audio to send again, it starts with the audio that is sent next
        start_us = resend[0].start_time_us if resend else sent_until_us
        if start_us - earliest_us > _ANNOUNCEMENT_MAX_WAIT_US:
            return None
        # a start between two chunks waits for the next one
        return max(earliest_us + _PRODUCER_SLICE_US, start_us)

    def mix_announcement(self, overlay: AnnouncementOverlay) -> bool:
        """
        Mix an announcement into the session audio, as soon as the players can take it.

        The overlay tells when it starts and ends. End it with end_announcement.

        :param overlay: The announcement, in the audio format of the session.
        :return: False when the session cannot mix it in (any more), or plays another one.
        """
        wake_commit_loop = self._wake_commit_loop
        if (
            self._announcement is not None
            or wake_commit_loop is None
            or not self.can_mix_announcement()
            or overlay.pcm_format != self._pcm_format
        ):
            return False
        self._announcement = overlay
        wake_commit_loop()
        return True

    def end_announcement(self, overlay: AnnouncementOverlay) -> None:
        """
        Stop mixing an announcement into the session audio.

        :param overlay: The announcement, as given to mix_announcement.
        """
        if self._announcement is overlay:
            self._announcement = None
            # also one that was not placed yet, which nothing waits for any longer then
            overlay.cancel()

    async def fade_out(self) -> None:
        """
        Fade the audio out to silence, from the first audio the players can still take anew.

        The progress the players show stands still from the start of the fade. Returns once the
        fade played out, or at once when the player of the session has smooth transitions
        switched off or the audio cannot be faded, which leaves the audio and the progress as
        they were. After the fade the audio stays silent until the playback is cancelled.
        """
        push_stream = self._push_stream
        wake_commit_loop = self._wake_commit_loop
        if (
            push_stream is None
            or wake_commit_loop is None
            or self._announcement is not None
            or not self.player.config.get_value(CONF_SMOOTH_TRANSITIONS, True)
            # a source that pauses ends its audio itself, so there is nothing left to fade
            or any(media.media_type == MediaType.AUDIO_SOURCE for _, media in self._item_starts)
            or not self._group_takes_timed_clears()
            or (start_us := self.earliest_announcement_us()) is None
            or start_us - push_stream.now_us() > _PAUSE_FADE_MAX_DELAY_US
        ):
            return
        fade = self._announcement = PauseFade(self._pcm_format)
        if (metadata_role := self.player._metadata_role) is not None:
            # the players show where the pause was pressed, not the audio that fades out
            metadata_role.freeze_progress()
        wake_commit_loop()
        try:
            async with asyncio.timeout(_PAUSE_FADE_TIMEOUT_S):
                await fade.wait_ended(push_stream.now_us)
        except TimeoutError:
            self.player.logger.debug("The fade of the pause did not play out in time")
        except asyncio.CancelledError:
            if self._announcement is fade:
                self._announcement = None
            fade.cancel()
            raise

    @property
    def pcm_format(self) -> AudioFormat:
        """Return the audio format of the session."""
        return self._pcm_format

    # -- Public API ------------------------------------------------------------

    async def transfer_to(self, new_player: SendspinPlayer) -> None:
        """
        Transfer session ownership to a new player.

        Used during dynamic leader switching to keep the push stream alive
        while the old leader is removed from the sendspin group. The PushStream
        and all internal state (pipelines, history, join-catchup) stay intact; the new
        leader takes over the playing media and its position, and leaves the member set.

        Cleans up the old leader's pipeline/channel state so its FFmpeg
        processor is released.

        :param new_player: The SendspinPlayer that will take over as session owner.
        """
        old_leader_id = self.player.protocol_id
        # the session follows its items through the player's current media
        new_player._attr_current_media = self.player.current_media
        # the old leader plays none of it anymore, and a queue would follow its stale item
        self.player._attr_current_media = None
        # only the owner is given the position, so the new owner's own is stale
        new_player._attr_elapsed_time = self.player.elapsed_time
        new_player._attr_elapsed_time_last_updated = self.player.elapsed_time_last_updated
        self.player = new_player
        # Release the old leader's DSP pipeline -- it's no longer in the group
        # and _refresh_member_mappings won't touch it since it only iterates
        # current members + the (new) leader.
        async with self._state_lock:
            pipeline = self._member_pipelines.pop(old_leader_id, None)
            self._pipeline_config_cache.pop(old_leader_id, None)
            self._preassigned_channels.pop(old_leader_id, None)
            # Members exclude the leader, so the new leader's next sync_members won't remove it.
            self._members.discard(new_player.protocol_id)
            self._mapping_dirty = True
        if pipeline is not None and pipeline.processor is not None:
            await self._close_member_ffmpeg(pipeline.processor)

    async def cancel(self, reason: str, *, keep_stream: bool = False) -> None:
        """
        Cancel and await the active playback task, if any.

        :param reason: Why the task is being cancelled, for logging and the cancel message.
        :param keep_stream: Keep the stream active for a track change and only have clients
            clear their buffers. Unencrypted clients and clients on a wire from before Sendspin
            spec #177 get their stream ended instead.
        """
        task = self.playback_task
        if task is None:
            return
        if task.done():
            if self.playback_task is task:
                self.playback_task = None
            return
        self.player.logger.debug("Cancelling playback task (%s)", reason)
        self._cancel_requested = True
        task.cancel(msg=reason)
        if keep_stream:
            with suppress(Exception):
                self._stop_push_stream(keep_stream=True)
        with suppress(asyncio.CancelledError, Exception):
            await task
        if self.playback_task is task:
            self.playback_task = None

    async def start(self, media: PlayerMedia, restart: bool = False) -> None:
        """Start background playback for `media`."""
        active_task = self.playback_task
        if active_task is not None and not active_task.done():
            if not restart:
                raise RuntimeError("playback already active")
            await self.cancel("restart requested", keep_stream=True)
        self._cancel_requested = False
        self._item_starts = []
        self._audio_ended = False
        self._faded_in_offsets = set()
        self._next_media = None
        self._next_media_ready.clear()
        self.playback_task = asyncio.create_task(self._run_playback(media))
        self._attach_task_exception_logger(self.playback_task, "playback")

    async def close(self) -> None:
        """Stop playback and release all managed resources."""
        await self.cancel("session close")
        self.pending_join_members.clear()
        async with self._state_lock:
            self._members.clear()
            self._mapping_dirty = True
        await self._clear_member_pipelines()
        await self._clear_join_catchup()
        async with self._state_lock:
            self._history.clear()
            self._produced_audio_us = 0
            self._timeline_start_us = None
            self._pipeline_config_cache.clear()
            self._preassigned_channels.clear()

    async def get_session_sample_rate(self, start_streamdetails: StreamDetails) -> int:
        """
        Return the sample rate this group picks for a session starting with an item.

        :param start_streamdetails: Stream details of the first item of the session.
        """
        provider = cast("SendspinProvider", self.player.provider)
        member_rates: list[int] = []
        for client in self.player.api.group.clients:
            if provider.is_silent_client(client.client_id):
                continue
            session_format = await provider.get_client_session_format(
                client.client_id, start_streamdetails
            )
            if session_format is not None:
                member_rates.append(_counted_sample_rate(_to_audio_format(*session_format)))
            elif rate := self._get_member_sample_rate(client.client_id):
                member_rates.append(rate)
        return self._pick_session_sample_rate(
            arriving_audio_format(start_streamdetails).sample_rate, member_rates
        )

    async def add_member(self, player_id: str) -> None:
        """Add a member to the group with DSP-aware lifecycle handling."""
        async with self._state_lock:
            if player_id in self._members:
                return
            self.pending_join_members.add(player_id)
            # Preserve any channel pre-resolved during add_client so join-time
            # role requirements and prepared audio stay on the same channel.
            self._preassigned_channels.setdefault(player_id, uuid4())
        try:
            await self._prepare_joining_member(player_id)
            await self._start_join_catchup(player_id)
        except Exception:
            async with self._state_lock:
                self.pending_join_members.discard(player_id)
            await self._release_player_channel(player_id)
            raise
        # Promote to full member even if already pending to avoid losing
        # the join when a cancelled task clears our pending flag.
        async with self._state_lock:
            if player_id not in self.pending_join_members:
                return
            self._members.add(player_id)
            self._mapping_dirty = True
            self.pending_join_members.discard(player_id)

    async def remove_member(self, player_id: str) -> None:
        """Remove a member from the group and clean up per-member playback state."""
        async with self._state_lock:
            self.pending_join_members.discard(player_id)
            self._members.discard(player_id)
            self._mapping_dirty = True
            self._pipeline_config_cache.pop(player_id, None)
            self._preassigned_channels.pop(player_id, None)
        await self._stop_join_catchup(player_id)
        await self._release_player_channel(player_id)

    async def sync_members(self, member_ids: set[str]) -> None:
        """Reconcile session members to exactly the provided set."""
        async with self._state_lock:
            current_members = set(self._members)
            stale_pending = self.pending_join_members - member_ids
        for player_id in stale_pending:
            await self.remove_member(player_id)
        for player_id in current_members - member_ids:
            await self.remove_member(player_id)
        for player_id in member_ids - current_members:
            await self.add_member(player_id)
        if member_ids - current_members and any(
            self._member_layout(player_id) is not None
            for player_id in (self.player.protocol_id, *member_ids)
        ):
            self.check_restart_later()

    def streams(self, player_id: str) -> bool:
        """
        Return whether a playback of this session sends a player audio at this moment.

        Such a player keeps its 5.1 or 7.1 layout, or its stereo, until its stream starts again.

        :param player_id: The leader or a member.
        """
        return self._playback_running and (
            player_id == self.player.protocol_id or player_id in self._members
        )

    def check_restart_later(self) -> None:
        """
        Start the stream again in a moment, when the layouts of its members then ask for it.

        For a playback with a member that has a 5.1 or 7.1 layout or gets one, after a member
        joined it or the layout of one changed. The stream starts again when a member is sent
        audio in another layout than it has by then, or when audio that is still to be heard
        was pulled in fewer channels than its members take.
        """
        if not self._playback_running:
            return
        self.player.mass.call_later(
            _RESTART_CHECK_DELAY_S,
            self._restart_when_due,
            self.playback_task,
            task_id=f"sendspin_layout_{self.player.protocol_id}",
        )

    # -- Helpers ---------------------------------------------------------------

    def _attach_task_exception_logger(self, task: asyncio.Task[Any], name: str) -> None:
        """Log unhandled exception from background task when it finishes."""

        def _done_callback(done_task: asyncio.Task[Any]) -> None:
            if done_task.cancelled():
                return
            with suppress(Exception):
                exc = done_task.exception()
                # the streams controller logs a source refusing this speaker itself
                if exc is not None and not isinstance(exc, AudioSourceRefusedError):
                    self.player.logger.exception(
                        "Background task failed: %s",
                        name,
                        exc_info=exc,
                    )

        task.add_done_callback(_done_callback)

    def _get_join_readiness(self) -> tuple[bool, str | None]:
        """Check whether live join DSP preparation can be performed right now."""
        if self._playback_running and self._push_stream is not None:
            return (True, None)
        return (False, "no active stream context")

    # -- Snapshot helper -------------------------------------------------------

    async def _snapshot_active_pipelines(
        self,
    ) -> tuple[set[str], tuple[tuple[str, _MemberPipeline], ...]]:
        """Return (join_pending_ids, active_pipelines) under lock."""
        async with self._state_lock:
            members = self._members
            leader_id = self.player.protocol_id
            return set(self._join_catchup), tuple(
                (mid, p)
                for mid, p in self._member_pipelines.items()
                if mid in members or mid == leader_id
            )

    # -- Join catchup ----------------------------------------------------------

    async def _start_join_catchup(self, player_id: str) -> None:  # noqa: PLR0915
        """Start dedicated join catchup processor fed from committed history."""
        async with self._state_lock:
            playback_active = self._playback_running and self._push_stream is not None
        if not playback_active or not self._is_member(player_id):
            return

        pipeline = await self._sync_member_pipeline(player_id)
        if not pipeline.config.requires_transform:
            return

        await self._stop_join_catchup(player_id)

        # read once, as a change made while the processor starts replaces the config
        config = pipeline.config
        filter_params = config.filter_params
        ffmpeg_obj = self._create_member_ffmpeg(config)
        pcm_format, pull = self._pcm_format, (self._pull_channels, self._pull_layout)
        processor = _BufferedFfmpegProcessor(
            ffmpeg_obj, _with_channels(pcm_format, config.output_channels)
        )
        await processor.start()
        # Bounded queue sized to hold the full buffer duration with some headroom.
        queue_size = (_PRODUCER_BUFFER_LIMIT_US // _PRODUCER_SLICE_US) + _PRODUCER_BACKLOG_SIZE
        input_queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=queue_size)

        async with self._state_lock:
            history_snapshot = list(self._history)
        # With no history yet, the commit fanout feeds the processor from the first chunk on.
        history_end_us = (
            history_snapshot[-1].start_time_us + history_snapshot[-1].duration_us
            if history_snapshot
            else None
        )
        writer_task: asyncio.Task[None] | None = None
        drainer_task: asyncio.Task[None] | None = None
        snapshot_task: asyncio.Task[None] | None = None
        state: _JoinCatchupState | None = None
        registered = False

        async def _writer() -> None:
            while True:
                chunk = await input_queue.get()
                if chunk is None:
                    return
                await processor.push(chunk)

        async def _drainer() -> None:
            await processor.drain_forever()

        stale = outdated_config = False
        try:
            async with self._state_lock:
                # a member with a layout takes the audio as it is pulled, which a config read
                # before a change of layout no longer names
                outdated_config = config.on_layout and (
                    (config.input_channels, config.input_layout)
                    != (self._pull_channels, self._pull_layout)
                )
                if outdated_config:
                    self._pipeline_config_cache.pop(player_id, None)
                # a format switch or a leave while the processor started makes it stale
                stale = (
                    self._pcm_format != pcm_format
                    or (self._pull_channels, self._pull_layout) != pull
                    or outdated_config
                    or not self._is_member(player_id)
                )
                if not stale:
                    writer_task = asyncio.create_task(_writer())
                    drainer_task = asyncio.create_task(_drainer())
                    self._attach_task_exception_logger(writer_task, f"join_writer_{player_id}")
                    self._attach_task_exception_logger(drainer_task, f"join_drainer_{player_id}")

                    state = _JoinCatchupState(
                        processor=processor,
                        input_queue=input_queue,
                        writer_task=writer_task,
                        drainer_task=drainer_task,
                        filter_params=filter_params,
                        input_channels=config.input_channels,
                        fold_scale=config.fold_scale,
                        history_end_us=history_end_us,
                    )
                    self._join_catchup[player_id] = state
                    # Start eagerly so the feed holds the write lock before any commit fanout.
                    snapshot_task = asyncio.create_task(
                        self._feed_join_history(player_id, state, history_snapshot),
                        eager_start=True,
                    )
                    self._attach_task_exception_logger(snapshot_task, f"join_snapshot_{player_id}")
                    state.snapshot_task = snapshot_task
                    registered = True
        except BaseException:
            if not registered:
                # If registered, cleanup is handled via _stop_join_catchup/_clear_join_catchup.
                async with self._state_lock:
                    current = self._join_catchup.get(player_id)
                    if current is state:
                        self._join_catchup.pop(player_id, None)
                for task in (snapshot_task, drainer_task, writer_task):
                    if task is None:
                        continue
                    task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await task
                with suppress(Exception):
                    await processor.close()
            raise
        if stale:
            with suppress(Exception):
                await processor.close()
            if (
                self._pcm_format != pcm_format
                or (self._pull_channels, self._pull_layout) != pull
                or outdated_config
            ) and self._is_member(player_id):
                await self._start_join_catchup(player_id)

    async def _feed_join_history(
        self,
        player_id: str,
        state: _JoinCatchupState,
        history_snapshot: list[_HistoryChunk],
    ) -> None:
        """Feed historical PCM into a join-catchup processor."""
        processor = state.processor
        async with state.write_lock:
            first_history_start_us: int | None = None
            previous_end_us: int | None = None
            for hist_chunk in await self._history_in_session_format(
                history_snapshot, state.input_channels
            ):
                if first_history_start_us is None:
                    first_history_start_us = hist_chunk.start_time_us
                    async with self._state_lock:
                        current = self._join_catchup.get(player_id)
                        if current is not None and current.processor is processor:
                            current.first_history_start_us = first_history_start_us
                            current.fed_until_us = first_history_start_us
                if previous_end_us is not None and hist_chunk.start_time_us > previous_end_us:
                    gap_us = hist_chunk.start_time_us - previous_end_us
                    silence = self._silence_for_duration_us(gap_us, state.input_channels)
                    if silence:
                        await self._enqueue_join_pcm(state, silence)
                await self._enqueue_join_pcm(
                    state,
                    _member_audio(hist_chunk, state.input_channels, state.fold_scale),
                )
                previous_end_us = hist_chunk.start_time_us + hist_chunk.duration_us
                async with self._state_lock:
                    current = self._join_catchup.get(player_id)
                    if current is not None and current.processor is processor:
                        current.fed_until_us = previous_end_us

    async def _history_in_session_format(
        self, history: list[_HistoryChunk], input_channels: int = 2
    ) -> list[_HistoryChunk]:
        """
        Return history with the audio sent before a format switch converted to the session format.

        :param history: Committed history chunks, oldest first.
        :param input_channels: The channel count the pipeline takes that the history is for:
            with more than two, audio that was sent in another layout is converted to that one.
        """
        session_format = _with_channels(self._pcm_format, input_channels)
        converted: list[_HistoryChunk] = []
        for (pcm_format, at_mix_level), group in groupby(
            history,
            key=lambda chunk: (
                _member_input_format(chunk, input_channels),
                # audio that was pulled in stereo is its own stereo mix
                input_channels > 2 and (chunk.pulled is None or chunk.pulled.at_mix_level),
            ),
        ):
            chunks = list(group)
            if pcm_format == session_format:
                converted.extend(chunks)
                continue
            start_us = chunks[0].start_time_us
            frame_size = pcm_format.bit_depth // 8 * pcm_format.channels
            fold_scale = get_fold_scale(pcm_format.channels, input_channels)
            pcm = bytearray()
            previous_end_us = start_us
            for chunk in chunks:
                gap_frames = round(
                    (chunk.start_time_us - previous_end_us) * pcm_format.sample_rate / 1_000_000
                )
                pcm += bytes(max(0, gap_frames) * frame_size)
                pcm += _member_audio(chunk, input_channels, fold_scale)
                previous_end_us = chunk.start_time_us + chunk.duration_us
            resampled = b"".join(
                [
                    resampled_chunk
                    async for resampled_chunk in resample_pcm_audio(
                        bytes(pcm), pcm_format, session_format
                    )
                ]
            )
            converted.append(
                _HistoryChunk(
                    start_time_us=start_us,
                    duration_us=previous_end_us - start_us,
                    pcm=resampled,
                    timeline_start_us=chunks[0].timeline_start_us,
                    pcm_format=self._pcm_format,
                    pulled=_PulledAudio(resampled, at_mix_level) if input_channels > 2 else None,
                    pull_channels=input_channels,
                )
            )
        return converted

    async def _stop_join_catchup(self, player_id: str) -> None:
        """Stop and remove dedicated join catchup processor for one player."""
        async with self._state_lock:
            state = self._join_catchup.pop(player_id, None)
        if state is None:
            return
        tasks = [state.writer_task, state.drainer_task]
        if state.snapshot_task is not None:
            tasks.append(state.snapshot_task)
        for task in tasks:
            task.cancel()
        try:
            # a cancel of the caller still reaches it through gather
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            with suppress(Exception):
                await state.processor.close()

    async def _promote_join_catchup_processor(
        self,
        player_id: str,
        pipeline: _MemberPipeline,
        target_end_us: int,
    ) -> None:
        """Promote join catchup processor to the member's live DSP processor."""
        old_processor: _BufferedFfmpegProcessor | None = None
        # Hold live pushes until the writer has flushed the PCM queued ahead of them.
        async with pipeline.push_lock:
            async with self._state_lock:
                state = self._join_catchup.pop(player_id, None)
                if state is None:
                    return
                old_processor = pipeline.processor
                pipeline.processor = state.processor
                joined_with_older_chain = state.filter_params != pipeline.config.filter_params
                if joined_with_older_chain:
                    # the config names the chain that plays, which the handover below starts from
                    pipeline.config = replace(pipeline.config, filter_params=state.filter_params)
                    self._pipeline_config_cache[player_id] = pipeline.config
            if state.snapshot_task is not None:
                state.snapshot_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await state.snapshot_task
            # Let writer flush queued PCM before handoff; cancel if queue is full.
            try:
                state.input_queue.put_nowait(None)
            except asyncio.QueueFull:
                state.writer_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await state.writer_task
            state.drainer_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await state.drainer_task
        if joined_with_older_chain:
            # not awaited, as the chain lands in the reads of the caller
            handing_over = asyncio.create_task(self._hand_over_member(player_id))
            self._join_handovers.add(handing_over)
            handing_over.add_done_callback(self._join_handovers.discard)
            self._attach_task_exception_logger(handing_over, f"join_handover_{player_id}")
        if self._producer_eof_sent and pipeline.config.requires_transform:
            with suppress(Exception):
                await pipeline.processor.write_eof()
        if old_processor is not None and old_processor is not state.processor:
            with suppress(Exception):
                await old_processor.close()

    async def _clear_join_catchup(self) -> None:
        """Stop and remove all dedicated join catchup processors."""
        async with self._state_lock:
            player_ids = list(self._join_catchup.keys())
        for player_id in player_ids:
            await self._stop_join_catchup(player_id)

    async def _release_player_channel(self, player_id: str) -> None:
        """Release per-member channel/DSP state for a removed member."""
        async with self._state_lock:
            pipeline = self._member_pipelines.pop(player_id, None)
            self._preassigned_channels.pop(player_id, None)
        if pipeline is None or pipeline.processor is None:
            return
        await self._close_member_ffmpeg(pipeline.processor)

    # -- Playback pipeline -----------------------------------------------------

    async def _run_playback(self, media: PlayerMedia) -> None:  # noqa: C901, PLR0912, PLR0915
        """
        Run the playback pipeline for a single media session.

        Pulls PCM from the MA stream, feeds main + per-member DSP channels into the
        Sendspin push stream, and commits audio continuously. Supports dynamic group
        membership changes and late-join historical backfill while running.
        """
        # aiosendspin resamples and encodes with PyAV, which it imports lazily on first use -
        # from inside commit_audio(), on the event loop. Pull that import forward to a thread,
        # before the play timeline exists, so its cost can neither stall audio production nor
        # push the timeline into a forward rebase.
        await import_module_in_thread("av")
        push_stream: PushStream | None = None
        source_stream: AudioSourceStream | None = None
        setup_done = False
        try:
            # A line-in has no queue item, so it is opened first to learn its format.
            if media.media_type == MediaType.AUDIO_SOURCE:
                source_stream = await self.player.mass.streams.open_audio_source_stream(
                    media, self.player.protocol_id
                )
            # let the Sendspin formats follow the first item's sample rate, then
            # refresh the session PCM format from the members' preferred outputs before
            # building any pipelines; member ffmpeg pipelines and pre-computed filter
            # params depend on this rate so the cache must also be cleared
            self._item_streamdetails = (
                source_stream.streamdetails
                if source_stream is not None
                else self._get_item_streamdetails(media)
            )
            self._start_mixes = self._get_start_mixes(media)
            self._live_dsp_ids = set()
            self._switching = self._short_buffer = self._has_live_switch()
            await self._follow_session_sample_rate(
                [client.client_id for client in self.player.api.group.clients]
            )
            self._pcm_format, self._sendspin_pcm_format = self._select_session_pcm_formats()
            self._pull_channels, self._pull_layout = (
                # a live input is one source, so it keeps its layout in a continuous stream too
                (self._pull_channels_for(source_stream.streamdetails, flow_mode=False), None)
                if source_stream is not None
                else self._item_pull(media)
            )
            self._item_pulls = {}
            self._item_layouts = {}
            self._queue_id = media.source_id
            self._queue_session_id = get_media_session_id(media)
            self._pipeline_config_cache.clear()
            self.player.logger.debug(
                "Sendspin session PCM format: %d Hz / F32",
                self._pcm_format.sample_rate,
            )
            # the group this playback streams to, which stays behind when its leader leaves it
            group = self.player.api.group
            push_stream = self._create_push_stream()
            push_stream.set_live_source(self._is_live_source(media))
            async with self._state_lock:
                self._push_stream = push_stream
                self._playback_running = True
                self._producer_eof_sent = False
                self._history.clear()
                self._produced_audio_us = 0
                self._member_format_offset_us = 0
                self._timeline_start_us = None
                self._mapping_dirty = True
            setup_done = True
        except Exception:
            # A track change stops the previous stream without stream/end, so a failed
            # setup has to end this one. Cancellation propagates untouched, since there
            # the successor keeps the stream.
            if push_stream is not None:
                with suppress(Exception):
                    push_stream.stop()
            await self._reset_session_state()
            raise
        finally:
            if not setup_done and source_stream is not None:
                await source_stream.aclose()
        # Bounded queue between producer (stream reader) and consumer (committer).
        pending_chunks = _PendingQueue(maxsize=_PRODUCER_BACKLOG_SIZE)
        # Shadow deque mirroring pending_chunks for join-catchup backlog peeking.
        pending_backlog: deque[_PendingChunk] = deque()
        pending_duration_us = 0

        def _wake_commit_loop() -> None:
            # a commit loop that waits for audio does not see an announcement to start
            if pending_chunks.empty():
                wake_up = _PendingChunk(pcm=b"", duration_us=0)
                pending_chunks.put_nowait(wake_up)
                pending_backlog.append(wake_up)

        self._wake_commit_loop = _wake_commit_loop
        # Set once the first commit may go out. Live audio has nothing ahead to wait for.
        start_queued = asyncio.Event()
        if self._plays_live_audio(media):
            start_queued.set()
        # where the next produced chunk starts in the session audio
        produced_us = 0
        # what brings the pulled audio of the item that plays to the level of its stereo mix
        level_offset: float | None = None
        last_elapsed_update_s: float | None = None
        reported_anchor_us: int | None = None
        reported_upcoming: tuple[PlayerMedia | None, float | None] = (None, None)
        live_timing: LiveTiming | None = None
        live_timeline = LiveTimeline(self._pcm_format.sample_rate)
        drift_resampler = DriftResampler(self._pcm_format.sample_rate)
        # the resampler takes the audio as it was pulled in a layout as a channel of its own
        pulled_channel = uuid4()
        last_timeline_log_us = 0
        # a flush only needs the clients cleared when audio went out since the last clear
        committed_since_clear = False

        async def _produce_pending_chunks(
            item_media: PlayerMedia | None, late_after_us: int | None = None
        ) -> None:
            while item_media is not None:
                if (
                    self._item_starts
                    and item_media.source_id
                    and item_media.queue_item_id
                    and self.player.mass.streams.audio.fade_into_pending(
                        item_media.source_id, item_media.queue_item_id
                    )
                ):
                    self._faded_in_offsets.add(produced_us)
                self._opening_item = item_media
                try:
                    await _produce_item_chunks(item_media, late_after_us)
                    # A source shorter than the start queue plays what it has.
                    start_queued.set()
                finally:
                    sent_no_audio = self._opening_item is item_media
                    # an item that ends without audio still takes its turn, so the queue moves on
                    self._opening_item = None
                late_after_us = None
                if (
                    sent_no_audio
                    and len(self._item_starts) > 1
                    and item_media.source_id
                    and item_media.queue_item_id
                    and self._takes_handovers(item_media)
                ):
                    # The queue hands over the item after this one once this one loads, which
                    # its stream only reports with its first audio.
                    self.player.mass.player_queues.track_loaded_in_buffer(
                        item_media.source_id, item_media.queue_item_id
                    )
                item_media = await _next_item_media(item_media)
            await _play_out_announcement()
            self._audio_ended = True

        async def _play_out_announcement() -> None:
            # an announcement that runs past the last audio plays on over silence
            if (overlay := self._announcement) is None:
                return
            placed = asyncio.create_task(overlay.wait_placed())
            try:
                await asyncio.wait({placed, commit_task}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                placed.cancel()
                await asyncio.gather(placed, return_exceptions=True)
            await _queue_silence_under(overlay)

        async def _queue_silence_under(
            overlay: AnnouncementOverlay | PauseFade | SkipCrossfade,
        ) -> None:
            while (
                self._announcement is overlay
                and not overlay.cancelled
                and (end_offset_us := overlay.end_offset_us) is not None
                and (
                    silence := self._silence_for_duration_us(
                        slice_us := min(_PRODUCER_SLICE_US, end_offset_us - produced_us)
                    )
                )
            ):
                await _queue_chunk(
                    _PendingChunk(
                        silence,
                        self._duration_us(silence, self._pcm_format),
                        pulled=_PulledAudio(
                            self._silence_for_duration_us(slice_us, self._pull_channels),
                            # the announcement keeps the level it had over the last item
                            at_mix_level=level_offset is not None,
                        )
                        if self._pull_channels > 2
                        else None,
                    )
                )

        async def _queue_chunk(pending: _PendingChunk) -> None:
            nonlocal pending_duration_us, produced_us
            async with self._dsp_feed_lock:
                await self._refresh_member_mappings()
            await pending_chunks.put(pending)
            if (overlay := self._announcement) is not None:
                pending.pcm = overlay.mix(pending.pcm, produced_us, self._pcm_format)
                if pending.pulled is not None:
                    pending.pulled = self._mix_into_pulled(overlay, pending.pulled, produced_us)
                if (
                    isinstance(overlay, SkipCrossfade)
                    and (end_offset_us := overlay.end_offset_us) is not None
                    and produced_us + pending.duration_us >= end_offset_us
                ):
                    self._announcement = None
            pending_backlog.append(pending)
            pending_duration_us += pending.duration_us
            # A full queue blocks the producer, so it cannot grow any further.
            if pending_duration_us >= _START_QUEUE_US or pending_chunks.full():
                start_queued.set()
            produced_us += pending.duration_us
            dsp_generation = self._dsp_generation
            async with self._dsp_feed_lock:
                # an announcement that started meanwhile had the member DSP processes take
                # all queued audio again, this chunk included
                if dsp_generation == self._dsp_generation:
                    await self._transform_member_chunks(
                        await self._live_transform_pipelines(), pending
                    )

        async def _next_item_media(item_media: PlayerMedia) -> PlayerMedia | None:
            while True:
                if not self._next_media_ready.is_set():
                    if not self._takes_handovers(item_media):
                        if self._queue_opened_another_session(item_media):
                            # the queue opens the session of an item it skips to before it hands
                            # that item over, which ended the stream read here, so the session
                            # waits for the skip to crossfade into it
                            await _wait_for_handover(_play_out(_LAST_AUDIO_LEAD_US))
                        return None
                    if self._following_item_id(item_media) is None:
                        # nothing follows, so the end of the audio goes out with its full lead
                        await _flush_member_pipelines()
                    # the queue hands over the next item once the last one plays, or once one is
                    # added after it, so wait for it until the audio sent so far is about to end
                    await _wait_for_handover(_play_out(_LAST_AUDIO_LEAD_US))
                if not self._next_media_ready.is_set() and self._following_item_id(item_media):
                    # the item after a short one is handed over once that one plays, which can be
                    # after its audio played out, so it follows after a gap
                    await _flush_member_pipelines()
                    await _wait_for_handover(_late_handover())
                self._next_media_ready.clear()
                next_media, self._next_media = self._next_media, None
                # drop an item handed over before the queue changed, and wait for the one that
                # follows now, which the queue hands over only when there is one
                if next_media is None or next_media.queue_item_id == self._following_item_id(
                    item_media
                ):
                    return next_media

        async def _wait_for_handover(deadline: Coroutine[Any, Any, None]) -> None:
            waiters = {
                asyncio.create_task(self._next_media_ready.wait()),
                asyncio.create_task(deadline),
            }
            try:
                await asyncio.wait({*waiters, commit_task}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for waiter in waiters:
                    waiter.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)

        async def _late_handover() -> None:
            await _play_out(0)
            await asyncio.sleep(_LATE_HANDOVER_TIMEOUT_S)

        async def _play_out(lead_us: int) -> None:
            # Timed from the clock: a member's DSP holds back the last chunk until more
            # audio follows, so the commits never catch up while this waits.
            while True:
                anchor_us = self._timeline_start_us
                # before the first commit, nothing played yet
                remaining_us = (
                    produced_us
                    if anchor_us is None
                    else anchor_us + produced_us - push_stream.now_us()
                )
                if remaining_us <= lead_us:
                    return
                await asyncio.sleep((remaining_us - lead_us) / 1_000_000)

        async def _produce_item_chunks(  # noqa: PLR0915
            item_media: PlayerMedia, late_after_us: int | None = None
        ) -> None:
            nonlocal level_offset
            starts_item = item_media if self._item_starts else None
            item_offset_us = produced_us
            self._item_pulls.pop(item_offset_us, None)
            self._item_starts.append((produced_us, item_media))
            audio_source: AsyncGenerator[bytes] | None = None
            frame_size = self._pcm_format.channels * self._pcm_format.bit_depth // 8
            position = 0
            completed = False
            try:
                await self._load_item_streamdetails(item_media)
                realtime_since_us = (
                    push_stream.now_us() if self._leaves_source_room_for_fade(item_media) else None
                )
                if starts_item is not None:
                    await _switch_to_item_format(item_media)
                pull_format = _with_channels(self._pcm_format, self._pull_channels)
                if source_stream is None:
                    self._item_pulls[item_offset_us] = pull_format.channels
                audio_source = (
                    source_stream.stream(pull_format)
                    if source_stream is not None
                    else self.player.mass.streams.get_stream(
                        item_media,
                        pull_format,
                        self.player.protocol_id,
                        self._open_in_layout(item_offset_us),
                    )
                )
                if late_after_us is not None:
                    audio_source = _audio_skipped_to(audio_source, late_after_us)
                async for chunk in audio_source:
                    if not chunk:
                        continue
                    for slice_chunk in iter_pcm_slices(
                        chunk, pull_format, target_duration_ms=_PRODUCER_SLICE_US // 1000
                    ):
                        if not slice_chunk:
                            continue
                        duration_us = self._duration_us(slice_chunk, pull_format)
                        if duration_us <= 0:
                            continue
                        pending = _PendingChunk(
                            pcm=slice_chunk,
                            duration_us=duration_us,
                            starts_item=starts_item,
                            position=position,
                        )
                        if pull_format.channels > 2:
                            # Here and not in a thread: the fold of a chunk takes about
                            # 0.1 ms in 7.1 at 48 kHz and 0.4 ms at 192 kHz.
                            if position == 0:
                                level_offset = self._pulled_level_offset(item_media)
                            pending.pulled = _PulledAudio(
                                _scaled(slice_chunk, 10 ** ((level_offset or 0.0) / 20)),
                                at_mix_level=level_offset is not None,
                            )
                            pending.pcm = fold_pcm_to_stereo(slice_chunk, pull_format)
                        position += len(pending.pcm) // frame_size
                        starts_item = self._opening_item = None
                        await _queue_chunk(pending)
                    if realtime_since_us is not None:
                        await _play_out(
                            max(
                                _realtime_send_ahead_us(push_stream.now_us() - realtime_since_us),
                                self._announcement_lead_us(),
                                self._scheduled_lead_us() + _REALTIME_LEAD_HEADROOM_US,
                            )
                        )
                completed = True
            except MusicAssistantError as err:
                # an item that fails after another one keeps that one's audio playing
                if len(self._item_starts) == 1:
                    raise
                self.player.logger.warning("Skipping %s: %s", item_media.uri, err)
            finally:
                if not completed and audio_source is not None:
                    close_task = asyncio.create_task(audio_source.aclose())
                    try:
                        await asyncio.shield(close_task)
                    except asyncio.CancelledError:
                        await close_task
                        raise

        async def _audio_skipped_to(
            source: AsyncGenerator[bytes], late_after_us: int
        ) -> AsyncGenerator[bytes]:
            # The item skipped to plays at the cut when its first audio comes in time. Else the
            # item before it fades out to silence and it starts at the end of the crossfade, also
            # when it ends or fails without audio.
            first_audio: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
            late_fade = asyncio.create_task(_fade_out_when_late(late_after_us, first_audio))
            try:
                try:
                    async for chunk in source:
                        if chunk and not first_audio.done():
                            first_audio.set_result(True)
                            # a fade that started meanwhile goes before the audio
                            await late_fade
                            # the item's start is final now, also for what the player
                            # published of it before the skip got here
                            self.player.on_flow_timeline_changed()
                        yield chunk
                except MusicAssistantError:
                    if not first_audio.done():
                        first_audio.set_result(False)
                    await late_fade
                    raise
                if not first_audio.done():
                    first_audio.set_result(False)
                await late_fade
            finally:
                late_fade.cancel()
                await asyncio.gather(late_fade, return_exceptions=True)
                await source.aclose()

        async def _fade_out_when_late(
            late_after_us: int, first_audio: asyncio.Future[bool]
        ) -> None:
            with suppress(TimeoutError):
                async with asyncio.timeout(
                    max(0, late_after_us - push_stream.now_us()) / 1_000_000
                ):
                    if await asyncio.shield(first_audio):
                        return
            if not isinstance(crossfade := self._announcement, SkipCrossfade):
                return
            await _queue_silence_under(crossfade)
            # the item starts where its audio does
            offset_us, media = self._item_starts[-1]
            self._item_starts[-1] = (produced_us, media)
            if (pull_channels := self._item_pulls.pop(offset_us, None)) is not None:
                self._item_pulls[produced_us] = pull_channels

        async def _switch_to_item_format(item_media: PlayerMedia) -> None:
            if (streamdetails := self._get_item_streamdetails(item_media)) is None:
                return
            sample_rate = await self._later_item_sample_rate(streamdetails)
            if sample_rate == self._pcm_format.sample_rate and self._item_pull(item_media) == (
                self._pull_channels,
                self._pull_layout,
            ):
                return
            pcm_format, sendspin_pcm_format = self._pcm_format, self._sendspin_pcm_format
            if rate_changed := sample_rate != pcm_format.sample_rate:
                pcm_format, sendspin_pcm_format = _session_pcm_formats(sample_rate)
            # the member DSP processes run at one rate and take one layout, so they play out and
            # restart for the new one, and a join catch-up promoted while they drain gets its
            # EOF too
            self._producer_eof_sent = True
            await self._write_eof_to_member_pipelines()
            await _commit_queued_chunks()
            # with the members there are now: one that joined during the wait counts
            pull_channels, pull_layout = self._item_pull(item_media)
            async with self._state_lock:
                self._pcm_format = pcm_format
                self._sendspin_pcm_format = sendspin_pcm_format
                self._pull_channels = pull_channels
                self._pull_layout = pull_layout
                self._producer_eof_sent = False
            await self._restart_member_pipelines()
            if rate_changed:
                if (overlay := self._announcement) is not None:
                    await overlay.convert(pcm_format)
                self.player.logger.debug(
                    "Sendspin session PCM format: %d Hz / F32", pcm_format.sample_rate
                )

        async def _flush_member_pipelines() -> None:
            # the member DSP processes hold back their last chunk until their input ends
            self._producer_eof_sent = True
            await self._write_eof_to_member_pipelines()
            await _commit_queued_chunks()
            async with self._state_lock:
                self._producer_eof_sent = False
            await self._restart_member_pipelines()

        async def _commit_queued_chunks() -> None:
            drained = asyncio.create_task(pending_chunks.join())
            try:
                await asyncio.wait({drained, commit_task}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                drained.cancel()
                await asyncio.gather(drained, return_exceptions=True)

        async def _cut_items_from(replacement: _ItemReplacement) -> bool:
            nonlocal produced_us
            offset_us = replacement.offset_us
            # the queued audio of the replaced items follows all queued audio before them
            queued = [pending_chunks.get_nowait() for _ in range(pending_chunks.qsize())]
            for _ in queued:
                pending_chunks.task_done()
            dropped: list[_PendingChunk] = []
            while pending_backlog and produced_us > offset_us:
                dropped.append(pending_backlog.pop())
                produced_us -= dropped[-1].duration_us
            # audio an announcement has sent again can be more than the queue takes
            pending_chunks.requeue(
                [pending for pending in queued[: len(pending_backlog)] if pending is not None]
            )
            produced_us = offset_us
            if pending_backlog:
                # nothing from the cut on was committed, so the cut needs no stream/clear
                replacement.done.set_result(True)
            await self._drop_from_dsp_refeed(dropped)
            # the member DSP processes hold back their last chunk until their input ends
            self._producer_eof_sent = True
            await self._write_eof_to_member_pipelines()
            await _commit_queued_chunks()
            async with self._state_lock:
                cut_us = next(
                    (
                        chunk.start_time_us
                        for chunk in self._history
                        if chunk.start_time_us - chunk.timeline_start_us >= offset_us
                    ),
                    None,
                )
            if cut_us is not None and (
                cut_us < push_stream.now_us() + self._announcement_lead_us()
                or not await push_stream.clear_from(cut_us)
            ):
                return False
            async with self._state_lock:
                self._history = deque(
                    chunk
                    for chunk in self._history
                    if chunk.start_time_us - chunk.timeline_start_us < offset_us
                )
                self._produced_audio_us = min(self._produced_audio_us, offset_us)
                self._item_starts = [item for item in self._item_starts if item[0] < offset_us]
                self._faded_in_offsets = {o for o in self._faded_in_offsets if o < offset_us}
                self._producer_eof_sent = False
            self._next_media = None
            self._next_media_ready.clear()
            # the member DSP processes hold audio of the replaced items
            await self._restart_member_pipelines()
            if (anchor_us := self._timeline_start_us) is not None:
                await _report_timeline(anchor_us, push_stream.now_us())
            return True

        async def _cut_for_skip(media: PlayerMedia) -> int | None:
            """
            Cut the audio for a skip at the first audio the players can take anew.

            The crossfade of the skip starts there, with the audio of the item that played.

            :param media: The item the session skips to.
            :return: The server-clock time of the cut, None when the players take no cut in time.
            """
            nonlocal produced_us
            if not isinstance(crossfade := self._announcement, SkipCrossfade):
                return None
            queued = [pending_chunks.get_nowait() for _ in range(pending_chunks.qsize())]
            for _ in queued:
                pending_chunks.task_done()
            dropped = list(pending_backlog)
            pending_backlog.clear()
            await self._drop_from_dsp_refeed(dropped)
            # the member DSP processes hold back their last chunk until their input ends
            self._producer_eof_sent = True
            await self._write_eof_to_member_pipelines()
            await _commit_queued_chunks()
            async with self._state_lock:
                _, sent_until_us, resend = self._replaceable_audio(push_stream)
            latest_us = push_stream.now_us() + _SKIP_CROSSFADE_MAX_DELAY_US
            cut_us: int | None = None
            cut_offset_us = self._produced_audio_us
            if resend:
                if resend := await self._cut_sent_audio(push_stream, resend, latest_us):
                    cut_us = resend[0].start_time_us
                    cut_offset_us = cut_us - resend[0].timeline_start_us
            elif sent_until_us <= latest_us:
                # nothing that was sent can be sent again, so the skip starts after it
                cut_us = sent_until_us
            if cut_us is None:
                self._announcement = None
                crossfade.cancel()
                return None
            tail = self._skip_tail(
                cut_offset_us,
                chain((chunk.pcm for chunk in resend), (chunk.pcm for chunk in dropped)),
            )
            async with self._state_lock:
                self._history = deque(
                    chunk for chunk in self._history if chunk.start_time_us < cut_us
                )
                self._produced_audio_us = cut_offset_us
                self._item_starts = [item for item in self._item_starts if item[0] < cut_offset_us]
                self._faded_in_offsets = {o for o in self._faded_in_offsets if o < cut_offset_us}
                # the queue plays the item in a session of its own
                self._queue_session_id = get_media_session_id(media)
                self._producer_eof_sent = False
            produced_us = cut_offset_us
            self._next_media = None
            self._next_media_ready.clear()
            # the member DSP processes take the audio before the cut first, as for an announcement
            await self._feed_member_pipelines_again(pending_backlog)
            crossfade.start(cut_offset_us, tail)
            return cut_us

        anchor_move_task_id = f"sendspin_anchor_move_{uuid4().hex}"
        first_heard_task_id = f"sendspin_first_heard_{uuid4().hex}"
        first_heard_scheduled = False
        first_heard_reported = False
        report_when_heard = False
        item_start_task_id = f"sendspin_item_start_{uuid4().hex}"

        async def _report_timeline(anchor_us: int, now_us: int) -> None:
            nonlocal last_elapsed_update_s, reported_anchor_us, reported_upcoming
            nonlocal first_heard_scheduled, first_heard_reported, report_when_heard
            if isinstance(self._announcement, (PauseFade, SkipCrossfade)):
                # the player shows the pause or the item it skips to, not the audio that fades out
                return
            # The first commit reports too, since beats published before it were timed
            # from an estimated start. Later moves are compared against the last reported
            # anchor so small ones add up.
            if (
                reported_anchor_us is None
                or abs(anchor_us - reported_anchor_us) >= ANCHOR_REBASE_SIGNIFICANT_US
            ):
                timeline_changed = True
                reported_anchor_us = anchor_us
            else:
                timeline_changed = False
            stream_position_s = (now_us - anchor_us) / 1_000_000
            heard = False
            if not first_heard_reported and stream_position_s < 0:
                # The first commits happen the players' lead time before position 0 plays,
                # so the position published now runs ahead by that much. Publish it again
                # once the audio is heard: the later updates are too small a correction
                # to re-anchor a published position by themselves. Follow the anchor until
                # then: a new stream can start out on the old one's schedule.
                if not first_heard_scheduled or timeline_changed or report_when_heard:
                    first_heard_scheduled = True
                    self.player.mass.call_later(
                        -stream_position_s, _report_when_heard, task_id=first_heard_task_id
                    )
            elif not first_heard_reported and first_heard_scheduled:
                heard = True
            item_offset_us, item_media = self._playing_item(anchor_us, now_us)
            shown = next(
                (
                    (index, offset_us)
                    for index, (offset_us, media) in enumerate(self._item_starts)
                    if media is self.player.current_media
                ),
                None,
            )
            # An item only takes over from an earlier item of this session the player shows.
            item_changed = shown is not None and any(
                media is item_media for _, media in self._item_starts[shown[0] + 1 :]
            )
            if item_changed:
                self.player._attr_current_media = item_media
            elif shown is not None:
                # A schedule moved on after the audio ran out can put an earlier item at now.
                item_offset_us = shown[1]
            elapsed_real_s = max(0.0, (now_us - anchor_us - item_offset_us) / 1_000_000)
            # A rebase or a new item can step the position back, which would keep the gate shut.
            if (
                timeline_changed
                or heard
                or item_changed
                or last_elapsed_update_s is None
                or elapsed_real_s - last_elapsed_update_s >= 1.0
            ):
                last_elapsed_update_s = elapsed_real_s
                self.player._attr_elapsed_time = elapsed_real_s
                self.player._attr_elapsed_time_last_updated = time.time()
                # The correction when the first audio is heard is smaller than what
                # update_state() takes for a moved position, so it has to insist.
                self.player.update_state(force_update=heard)
            if heard:
                first_heard_reported = True
                report_when_heard = False
                self.player.mass.cancel_timer(first_heard_task_id)
                self.player.on_first_audio_heard()
            if timeline_changed:
                self.player.on_flow_timeline_changed()
            upcoming = self._upcoming_item_start()
            if (
                timeline_changed
                or upcoming[0] is not reported_upcoming[0]
                or upcoming[1] != reported_upcoming[1]
            ):
                reported_upcoming = upcoming
                self.player.on_upcoming_item_changed()
            # A move queued behind the playing audio must apply even if no commit follows.
            async with self._state_lock:
                move_start_us = self._queued_move_start_us_locked(now_us, reported_anchor_us)
            if move_start_us is None:
                self.player.mass.cancel_timer(anchor_move_task_id)
            else:
                self.player.mass.call_later(
                    (move_start_us - now_us) / 1_000_000,
                    _apply_queued_move,
                    task_id=anchor_move_task_id,
                )
            # The next item can start while nothing is committed, like after the last item.
            if (next_item_start_us := self._next_item_start_us(anchor_us, now_us)) is None:
                self.player.mass.cancel_timer(item_start_task_id)
            else:
                self.player.mass.call_later(
                    (next_item_start_us - now_us) / 1_000_000,
                    _apply_item_start,
                    task_id=item_start_task_id,
                )

        async def _report_when_heard() -> None:
            nonlocal report_when_heard
            now_us = push_stream.now_us()
            async with self._state_lock:
                if not self._history:
                    return
                anchor_us = self._playing_timeline_start_us_locked(now_us)
            report_when_heard = True
            await _report_timeline(anchor_us, now_us)

        async def _apply_queued_move() -> None:
            now_us = push_stream.now_us()
            async with self._state_lock:
                if not self._history:
                    return
                anchor_us = self._playing_timeline_start_us_locked(now_us)
                self._timeline_start_us = anchor_us
            await _report_timeline(anchor_us, now_us)

        async def _apply_item_start() -> None:
            nonlocal last_elapsed_update_s
            # an item that starts publishes its position from there
            last_elapsed_update_s = None
            if (anchor_us := self._timeline_start_us) is not None:
                await _report_timeline(anchor_us, push_stream.now_us())

        def _take_start_queue(first: _PendingChunk) -> tuple[_PendingChunk, bool]:
            """
            Join the audio queued for the start of the stream to its first chunk.

            :param first: The first chunk of the stream, already taken from the queue.
            :return: The joined chunk, and whether the source ended with it.
            """
            nonlocal pending_duration_us
            chunks = [first]
            queued_us = first.duration_us
            source_ended = False
            while queued_us < _START_QUEUE_US and not pending_chunks.empty():
                pending = pending_chunks.get_nowait()
                if pending is None:
                    source_ended = True
                    break
                pending_chunks.task_done()
                pending_backlog.popleft()
                pending_duration_us = max(0, pending_duration_us - pending.duration_us)
                chunks.append(pending)
                queued_us += pending.duration_us
            if len(chunks) == 1:
                return first, source_ended
            pcm = b"".join(chunk.pcm for chunk in chunks)
            joined = _PendingChunk(
                pcm, self._duration_us(pcm, self._pcm_format), position=first.position
            )
            if first.pulled is not None:
                joined.pulled = first.pulled._replace(
                    pcm=b"".join(chunk.pulled.pcm for chunk in chunks if chunk.pulled)
                )
            return joined, source_ended

        commit_count = 0
        previous_timeline_start_us: int | None = None
        # session audio that was not played, which moves the timeline without a gap
        left_out_us = 0
        # times the audio that was sent was dropped
        clears = 0
        # Clock times of the commit loop, for the debug line about a moved timeline.
        first_lead_us = 0
        previous_commit_called_us = 0

        async def _commit(
            pcm: bytes,
            member_chunks: list[tuple[_MemberPipeline, bytes]],
            member_pipelines: list[_MemberPipeline],
            duration_us: int,
            waiting_since_us: int,
            session_us: int,
            play_start_us: int | None = None,
            pulled: _PulledAudio | None = None,
        ) -> int | None:
            """
            Commit a chunk and return where it starts, or None once the stream stopped.

            ``session_us`` is its length in the session audio, which resampling changes a little.
            """
            nonlocal commit_count, previous_timeline_start_us, first_lead_us
            nonlocal previous_commit_called_us, left_out_us
            clears_before = clears
            push_stream.prepare_audio(pcm, self._sendspin_pcm_format, channel_id=MAIN_CHANNEL)
            for pipeline, member_pcm in member_chunks:
                push_stream.prepare_audio(
                    member_pcm,
                    self._sendspin_pcm_format
                    if pipeline.config.output_channels == 2
                    else self._layout_sendspin_format(pipeline.config.output_channels),
                    channel_id=pipeline.channel_id,
                )
            commit_called_us = push_stream.now_us()
            try:
                commit_start_us = await (
                    push_stream.commit_audio()
                    if play_start_us is None
                    else push_stream.commit_audio(play_start_us=play_start_us)
                )
            except StreamStoppedError:
                # Stream stopped since it was replaced by another stream
                self.player.logger.debug("Stopping commit loop due to stopped push stream")
                return None
            # a commit in flight when the stream stopped returns without sending its audio
            if not push_stream.is_stopped:
                for pipeline in member_pipelines:
                    if pipeline.processor is not None:
                        pipeline.processor.mark_played_until(int(commit_start_us) + duration_us)
            if self._short_buffer and not self._has_live_switch():
                self._short_buffer = False
            await push_stream.sleep_to_limit_buffer(
                self._switching_buffer_limit_us()
                if self._short_buffer
                else _PRODUCER_BUFFER_LIMIT_US
            )
            commit_now_us = push_stream.now_us()
            committed_history_chunk = _HistoryChunk(
                start_time_us=int(commit_start_us),
                duration_us=duration_us,
                pcm=pcm,
                # aiosendspin moves the schedule forward when the producer falls behind.
                timeline_start_us=int(commit_start_us) - self._produced_audio_us,
                pcm_format=self._pcm_format,
                pulled=pulled,
                pull_channels=self._pull_channels,
                pull_layout=self._pull_layout,
            )
            async with self._state_lock:
                # A commit in flight when the next playback replaced this stream still
                # returns, stamped from the old stream's buffer (up to 30 s ahead). The
                # session state belongs to the new stream by then: leave it alone.
                if push_stream.is_stopped or self._push_stream is not push_stream:
                    self.player.logger.debug("Stopping commit loop: the push stream was replaced")
                    return None
                if clears != clears_before:
                    # dropped while it was on its way, so a joining player must not get it either
                    self._produced_audio_us += session_us
                    left_out_us += session_us
                    return int(commit_start_us)
                self._history.append(committed_history_chunk)
                anchor_us = self._playing_timeline_start_us_locked(commit_now_us)
                self._timeline_start_us = anchor_us
                if (overlay := self._announcement) is not None:
                    overlay.on_committed(self._produced_audio_us, int(commit_start_us), session_us)
                self._produced_audio_us += session_us
                self._prune_history_locked(commit_now_us)
            commit_count += 1
            timeline_start_us = committed_history_chunk.timeline_start_us + left_out_us
            left_out_us += session_us - duration_us
            lead_us = int(commit_start_us) - commit_called_us
            if commit_count == 1:
                first_lead_us = lead_us
            elif (
                previous_timeline_start_us is not None
                # anything smaller is rounding
                and abs(moved_us := timeline_start_us - previous_timeline_start_us) >= 1_000
            ):
                if commit_count <= _START_LOG_COMMITS:
                    self.player.logger.debug(
                        "Play timeline moved %+.1f ms at commit %d of the stream: the commit "
                        "before it and what follows it took %.1f ms, then getting the audio "
                        "of this one ready %.1f ms; scheduled %.1f ms ahead, the first "
                        "commit %.1f ms",
                        moved_us / 1000,
                        commit_count,
                        (waiting_since_us - previous_commit_called_us) / 1000,
                        (commit_called_us - waiting_since_us) / 1000,
                        lead_us / 1000,
                        first_lead_us / 1000,
                    )
                elif play_start_us is None:
                    # audio placed at a source's play time moves the timeline on purpose
                    timeline_moves.add(moved_us, lead_us, commit_now_us)
            previous_timeline_start_us = timeline_start_us
            previous_commit_called_us = commit_called_us
            await _report_timeline(anchor_us, commit_now_us)
            await self._fanout_history_chunk_to_join_processors(committed_history_chunk)
            return int(commit_start_us)

        async def _leave_out(duration_us: int) -> bool:
            """Pass over session audio that is not played, or return False once the stream stopped."""
            nonlocal left_out_us
            async with self._state_lock:
                # like a commit, this must not touch a replacing stream's state
                if push_stream.is_stopped or self._push_stream is not push_stream:
                    return False
                self._produced_audio_us += duration_us
            left_out_us += duration_us
            return True

        async def _commit_timed(
            timing: LiveTiming,
            pending: _PendingChunk,
            member_chunks: list[tuple[_MemberPipeline, bytes]],
            member_pipelines: list[_MemberPipeline],
            waiting_since_us: int,
        ) -> bool:
            """Commit a chunk where the source wants it played, if it can still play in time."""
            nonlocal committed_since_clear, last_timeline_log_us
            sample_rate = self._pcm_format.sample_rate
            frame_size = self._pcm_format.channels * self._pcm_format.bit_depth // 8
            frames = len(pending.pcm) // frame_size
            found = timing.play_time(pending.position, frames, sample_rate)
            timing.prune(pending.position + frames, sample_rate)
            now_us = push_stream.now_us()
            if now_us - last_timeline_log_us >= _LIVE_TIMING_LOG_INTERVAL_US:
                self.player.logger.debug("Live source timeline: %s", live_timeline.summary())
                last_timeline_log_us = now_us
            players_lead_us = _players_live_lead_us(self.player.api.group.clients)
            live_timeline.set_players_lead(players_lead_us)
            offset = 0
            placement: Placement | None = None
            if self._announcement is not None:
                # the clip is mixed into this audio, so all of it plays, in order
                placement = live_timeline.append(now_us)
            elif found is not None:
                offset, play_ns = found
                # the source times its audio on the raw clock of the host, Sendspin on the
                # server's timeline, which runs at the rate the server corrects it to
                play_us = self.player.mass.timeline_clock.from_raw_ns(play_ns) / 1000
                if timing.max_lead is not None:
                    # a source that hands its audio over later than the players need plays later
                    lead_us = players_lead_us + _LIVE_SOURCE_MARGIN_US
                    play_us += max(0, lead_us - timing.max_lead * 1e6)
                placement = live_timeline.place(play_us, frames - offset, now_us)
            if placement is None or (offset := offset + placement.skip_frames) == frames:
                # inserted silence, audio the source flushed or repeats, or audio that is late
                return await _leave_out(pending.duration_us)
            if placement.play_start_us is not None:
                drift_resampler.reset()
            to_resample = [
                (MAIN_CHANNEL, pending.pcm[offset * frame_size :], self._pcm_format.channels)
            ]
            for pipeline, chunk in member_chunks:
                channels = pipeline.config.output_channels
                start = offset * channels * self._pcm_format.bit_depth // 8
                to_resample.append((pipeline.channel_id, chunk[start:], channels))
            if pending.pulled is not None:
                start = offset * self._pull_channels * self._pcm_format.bit_depth // 8
                to_resample.append(
                    (pulled_channel, pending.pulled.pcm[start:], self._pull_channels)
                )
            pcm, *resampled = drift_resampler.process(placement.adjust, to_resample)
            pulled = (
                pending.pulled._replace(pcm=resampled.pop()) if pending.pulled is not None else None
            )
            frames_out = len(pcm) // frame_size
            if not frames_out:
                # a new anchor's first frames are all still inside the resampler
                return await _leave_out(pending.duration_us)
            skipped_us = offset * 1_000_000 // sample_rate
            if offset and not await _leave_out(skipped_us):
                return False
            # set before the commit, so a flush while it is in flight still clears it
            committed_since_clear = True
            commit_start_us = await _commit(
                pcm,
                list(zip((pipeline for pipeline, _ in member_chunks), resampled, strict=True)),
                member_pipelines,
                frames_out * 1_000_000 // sample_rate,
                waiting_since_us,
                pending.duration_us - skipped_us,
                placement.play_start_us,
                pulled,
            )
            if commit_start_us is None:
                return False
            live_timeline.committed(placement, commit_start_us, frames - offset, frames_out)
            return True

        async def _clear_sent_audio() -> None:
            """Have the players drop the audio they were sent, so the next audio is placed anew."""
            nonlocal clears
            async with self._state_lock:
                # like a commit, this must not touch a replacing stream's state
                if push_stream.is_stopped or self._push_stream is not push_stream:
                    return
                # aiosendspin's clear() forgets its timeline, so the next commit anchors anew
                live_timeline.reset()
                push_stream.clear(end_roles=self._roles_ended_by_a_clear())
                self._history.clear()
                clears += 1

        async def _clear_on_new_epoch(timing: LiveTiming) -> None:
            """Drop audio the source flushed right away, not only once new audio arrives."""
            nonlocal committed_since_clear
            epoch = timing.epoch
            while True:
                epoch = await timing.wait_for_new_epoch(epoch)
                # the clip of an announcement is in the audio that was sent, so that plays out
                if not committed_since_clear or self._announcement is not None:
                    continue
                committed_since_clear = False
                await _clear_sent_audio()

        resolve_live_timing = self._may_have_live_timing(media)

        async def _commit_pending_chunks() -> None:  # noqa: PLR0915
            nonlocal pending_duration_us, live_timing, last_timeline_log_us
            clear_task: asyncio.Task[None] | None = None
            # the clears after which the players that are joining started over
            handled_clears = 0

            def _joining_takes_dropped_audio() -> bool:
                return clears != handled_clears

            await start_queued.wait()
            source_ended = False
            self._timed_live_audio = False
            try:
                while not source_ended:
                    waiting_since_us = push_stream.now_us()
                    pending = await pending_chunks.get()
                    if pending is None:
                        break
                    if await self._start_pending_announcement(
                        pending, push_stream, pending_chunks, pending_backlog
                    ):
                        continue
                    pending_backlog.popleft()
                    pending_duration_us = max(0, pending_duration_us - pending.duration_us)
                    if (
                        resolve_live_timing
                        and live_timing is None
                        and self._produced_audio_us < _LIVE_TIMING_RESOLVE_US
                    ):
                        live_timing = self._get_live_timing(media)
                        if live_timing is not None:
                            self.player.logger.debug("Playing at the live source's play times")
                            self._timed_live_audio = True
                            last_timeline_log_us = push_stream.now_us()
                            if self._produced_audio_us:
                                # what went out so far is the server's silence, scheduled on
                                # Sendspin's own timeline, which the source's play times may
                                # overlap
                                await _clear_sent_audio()
                            clear_task = asyncio.create_task(_clear_on_new_epoch(live_timing))
                            self._attach_task_exception_logger(clear_task, "clear_on_new_epoch")
                    # a member that joined before the start gets its audio in the commits after
                    # the first, so those are left to come. Audio that may be timed is placed
                    # chunk by chunk: a joined chunk could span a flush, or inserted silence.
                    if commit_count == 0 and not self._join_catchup and not resolve_live_timing:
                        pending, source_ended = _take_start_queue(pending)
                    if _joining_takes_dropped_audio():
                        # Such a player would put the next audio after the audio that was dropped.
                        # This loop would wait for its audio while it starts over, so do it here.
                        handled_clears = clears
                        await self._restart_join_catchups(list(self._join_catchup))
                    await self._inject_ready_join_historical(
                        push_stream,
                        pending_backlog,
                        pending,
                        _joining_takes_dropped_audio,
                    )
                    if pending.starts_item is not None:
                        client_ids = [client.client_id for client in self.player.api.group.clients]
                        if streamdetails := self._get_item_streamdetails(pending.starts_item):
                            await self._follow_later_item(client_ids, streamdetails)
                        for client_id in client_ids:
                            self._get_output_plan(client_id, pending.starts_item.queue_item_id)
                    join_pending_ids, pipelines = await self._snapshot_active_pipelines()
                    transform_pipelines: list[_MemberPipeline] = []
                    for member_id, pipeline in pipelines:
                        if not pipeline.config.requires_transform:
                            continue
                        if member_id in join_pending_ids:
                            continue
                        transform_pipelines.append(pipeline)
                    # read even for audio that is dropped, so member pipelines stay aligned
                    transformed_chunks = await asyncio.gather(
                        *(
                            self._read_member_chunk(pipeline, pending.duration_us)
                            for pipeline in transform_pipelines
                        ),
                        return_exceptions=True,
                    )
                    member_chunks: list[tuple[_MemberPipeline, bytes]] = []
                    for pipeline, transformed_chunk in zip(
                        transform_pipelines, transformed_chunks, strict=True
                    ):
                        if isinstance(transformed_chunk, BaseException):
                            self.player.logger.warning(
                                "Transform read failed for channel %s: %s",
                                pipeline.channel_id,
                                transformed_chunk,
                            )
                            continue
                        if transformed_chunk is None:
                            continue
                        member_chunks.append((pipeline, transformed_chunk))
                    if live_timing is not None:
                        if not await _commit_timed(
                            live_timing,
                            pending,
                            member_chunks,
                            transform_pipelines,
                            waiting_since_us,
                        ):
                            break
                    elif (
                        await _commit(
                            pending.pcm,
                            member_chunks,
                            transform_pipelines,
                            pending.duration_us,
                            waiting_since_us,
                            pending.duration_us,
                            pulled=pending.pulled,
                        )
                        is None
                    ):
                        break
                    pending_chunks.task_done()
            finally:
                if clear_task is not None:
                    clear_task.cancel()

        timeline_moves = _TimelineMoveWarnings(self.player.logger)
        commit_task = asyncio.create_task(_commit_pending_chunks())
        self._attach_task_exception_logger(commit_task, "commit_pending_chunks")
        # however the stream ends, the moves since the last warning are reported too
        commit_task.add_done_callback(lambda _task: timeline_moves.flush())
        producer_stopped_cleanly = False
        remove_dsp_handler = self.player.mass.streams.audio.add_live_dsp_handler(
            self._hand_over_dsp, self._takes_dsp_changes
        )
        try:
            item_media: PlayerMedia | None = media
            # the latest the first audio of an item skipped to is queued to play at the cut
            late_after_us: int | None = None
            while item_media is not None:
                producer_task = self._producer_task = asyncio.create_task(
                    _produce_pending_chunks(item_media, late_after_us)
                )
                item_media = late_after_us = None
                try:
                    await producer_task
                except asyncio.CancelledError:
                    current_task = asyncio.current_task()
                    if current_task and current_task.cancelling():
                        raise
                    if (skip := self._skip) is not None:
                        cut_us = await _cut_for_skip(skip.media)
                        self._skip = None
                        if not skip.done.done():
                            skip.done.set_result(cut_us is not None)
                        if cut_us is not None:
                            self.player.logger.debug("Skipped to %s", skip.media.uri)
                            item_media = skip.media
                            late_after_us = (
                                cut_us - self._scheduled_lead_us() - _SKIP_COMMIT_SLACK_US
                            )
                        continue
                    if (replacement := self._replacement) is None:
                        raise
                    kept = await _cut_items_from(replacement)
                    self._replacement = None
                    if not replacement.done.done():
                        replacement.done.set_result(kept)
                    if kept:
                        self.player.logger.debug(
                            "Replaced the item sent ahead with %s", replacement.media.uri
                        )
                        # the queue may have moved on from the replacement while the cut ran
                        self._next_media = replacement.media
                        self._next_media_ready.set()
                        item_media = await _next_item_media(self._item_starts[-1][1])
            self._audio_ended = True
            producer_stopped_cleanly = True
        finally:
            # an ending session leaves nothing to replace, and plays no item it skips to
            if (replacement := self._replacement) is not None:
                self._replacement = None
                if not replacement.done.done():
                    replacement.done.set_result(True)
            if (skip := self._skip) is not None:
                self._skip = None
                if not skip.done.done():
                    skip.done.set_result(False)
            remove_dsp_handler()
            if producer_stopped_cleanly and not self._cancel_requested and not commit_task.done():
                try:
                    # Mark EOF so that catchup processors promoted after this
                    # point also get flushed (see _promote_join_catchup_processor).
                    self._producer_eof_sent = True
                    await self._write_eof_to_member_pipelines()
                    # Producer finished normally; send a None sentinel so the
                    # consumer exits cleanly.  The queue may be full, so retry
                    # with a deadline before falling back to cancellation.
                    sentinel_sent = False
                    deadline = time.monotonic() + 1.0
                    while not sentinel_sent and not commit_task.done():
                        try:
                            pending_chunks.put_nowait(None)
                            sentinel_sent = True
                        except asyncio.QueueFull:
                            if time.monotonic() >= deadline:
                                break
                            await asyncio.sleep(0.01)
                    if not sentinel_sent:
                        commit_task.cancel()
                except asyncio.CancelledError:
                    # a new playback can take over here too, as in the drain below
                    producer_stopped_cleanly = False
                    commit_task.cancel()
            else:
                commit_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await commit_task
            # On clean EOF, wait for clients to finish playing their
            # buffered audio before sending stream/end (which clears
            # client buffers per the Sendspin spec). Skip this when a
            # new playback is superseding this one, so skipping tracks is still fast.
            if producer_stopped_cleanly and not self._cancel_requested:
                try:
                    # resamplers and encoders hold the end of the audio back until flushed
                    try:
                        await push_stream.flush_audio()
                    except Exception:
                        self.player.logger.exception("Failed to flush the end of the audio")
                    await self._wait_for_buffer_drain()
                except asyncio.CancelledError:
                    # New playback interrupted the drain — treat as
                    # non-clean stop so we skip group.stop() below
                    # and let the new playback handle the transition.
                    producer_stopped_cleanly = False
            for task_id in (anchor_move_task_id, first_heard_task_id, item_start_task_id):
                self.player.mass.cancel_timer(task_id)
                self.player.mass.cancel_task(task_id)
            self._wake_commit_loop = None
            await self._stop_dsp_refeed()
            with suppress(Exception):
                # Same condition as the group.stop() at a natural end below. That stop resets
                # the reported position to 0 (spec: stop rewinds), so the snapshot only
                # carries the position if the stop below raises.
                self._stop_push_stream(
                    snapshot_progress=producer_stopped_cleanly and not self._cancel_requested,
                )
            await self._clear_join_catchup()
            await self._clear_member_pipelines()
            await self._reset_session_state()
            self.player.on_upcoming_item_changed()
            if producer_stopped_cleanly and not self._cancel_requested:
                with suppress(Exception):
                    # the clip of an announcement ends where the held track stands still
                    await group.stop(keep_progress=self.player.announcement_held())
            elif not group.has_active_stream and (
                not self._cancel_requested or group is not self.player.api.group
            ):
                # Nothing takes over from a playback that failed, or whose leader left the
                # group, so its players would keep reporting playing without a stream. A cancel
                # for new media, a seek or a stop leaves the group to its caller.
                with suppress(Exception):
                    await group.stop(keep_progress=True)

    # -- Join injection --------------------------------------------------------

    async def _inject_ready_join_historical(
        self,
        push_stream: PushStream,
        pending_backlog: deque[_PendingChunk],
        pending: _PendingChunk,
        sent_audio_dropped: Callable[[], bool],
    ) -> bool:
        """
        Inject join-catchup historical audio once processor output reaches history end.

        Join promotion lifecycle:
        1. A catchup processor is fed historical PCM and new commits in parallel.
        2. Once the processor's output lag falls within _JOIN_PROMOTE_ARM_WINDOW_US
           of the history tail, promotion is "armed" and a target end timestamp is locked.
        3. Once output reaches the target (within _JOIN_PROMOTE_TOLERANCE_US), the
           catchup processor is promoted to the member's live DSP pipeline and its
           output up to the live tail is injected as the member's history.
        4. If promotion doesn't complete within _JOIN_PROMOTION_TIMEOUT_S, it's aborted.

        :param push_stream: The stream of the running playback.
        :param pending_backlog: The chunks that were produced and wait for their commit.
        :param pending: The chunk that is committed next.
        :param sent_audio_dropped: Whether the audio the players catch up with was dropped.
        """
        injected_any = False
        async with self._state_lock:
            items = list(self._join_catchup.items())
        for player_id, state in items:
            produced_output_us = state.processor.produced_output_us
            async with self._state_lock:
                current = self._join_catchup.get(player_id)
                if current is None or current.processor is not state.processor:
                    continue
                first_history_start_us = current.first_history_start_us
                fed_until_us = current.fed_until_us
                history_end_us = current.history_end_us
                promotion_target_end_us = current.promotion_target_end_us
                promotion_armed_monotonic_s = current.promotion_armed_monotonic_s
            if first_history_start_us is None or fed_until_us is None or history_end_us is None:
                continue
            max_ready_end_us = min(
                fed_until_us,
                first_history_start_us + max(0, produced_output_us),
            )
            if promotion_target_end_us is None:
                lag_to_tail_us = history_end_us - max_ready_end_us
                if lag_to_tail_us > _JOIN_PROMOTE_ARM_WINDOW_US:
                    continue
                async with self._state_lock:
                    current = self._join_catchup.get(player_id)
                    if current is None or current.processor is not state.processor:
                        continue
                    if current.promotion_target_end_us is None:
                        current.promotion_target_end_us = history_end_us
                        current.promotion_armed_monotonic_s = time.monotonic()
                    promotion_target_end_us = current.promotion_target_end_us
                    promotion_armed_monotonic_s = current.promotion_armed_monotonic_s
            target_end_us = promotion_target_end_us
            if (
                promotion_armed_monotonic_s is not None
                and time.monotonic() - promotion_armed_monotonic_s > _JOIN_PROMOTION_TIMEOUT_S
            ):
                self.player.logger.error(
                    "Join promotion timed out for %s after %.1fs; dropping join catchup",
                    player_id,
                    _JOIN_PROMOTION_TIMEOUT_S,
                )
                await self._stop_join_catchup(player_id)
                continue
            if max_ready_end_us + _JOIN_PROMOTE_TOLERANCE_US < target_end_us:
                continue
            pipeline = await self._sync_member_pipeline(player_id)
            await self._prefeed_pending_backlog_for_join(state, pending, pending_backlog)
            await self._promote_join_catchup_processor(player_id, pipeline, target_end_us)
            if pipeline.processor is not state.processor:
                continue
            # Read after promotion so its flush has written the newest committed PCM to ffmpeg.
            transformed_history = await state.processor.read_duration_us(
                history_end_us - first_history_start_us
            )
            if sent_audio_dropped():
                # the player takes part from the next audio on
                continue
            # Split the blob into slices so push_stream can yield between encodes.
            member_format = (
                self._sendspin_pcm_format
                if pipeline.config.output_channels == 2
                else self._layout_sendspin_format(pipeline.config.output_channels)
            )
            frame_stride = (member_format.bit_depth // 8) * member_format.channels
            slice_bytes = (
                int(member_format.sample_rate * _PRODUCER_SLICE_US / 1_000_000) * frame_stride
            )
            for offset in range(0, len(transformed_history), slice_bytes):
                push_stream.prepare_historical_audio(
                    transformed_history[offset : offset + slice_bytes],
                    member_format,
                    channel_id=pipeline.channel_id,
                    start_time_us=first_history_start_us if offset == 0 else None,
                )
            injected_any = True
        return injected_any

    async def _prefeed_pending_backlog_for_join(
        self,
        state: _JoinCatchupState,
        pending: _PendingChunk,
        pending_backlog: deque[_PendingChunk],
    ) -> None:
        """
        Push current chunk + queued pending chunks into join processor before promotion.

        Between the last committed chunk and the next commit, there may be
        chunks already queued by the producer that the catchup processor hasn't
        seen yet.  Feeding them now avoids a gap in transformed audio after
        promotion.
        """
        for item in (pending, *pending_backlog):
            await self._enqueue_join_pcm(
                state, _member_audio(item, state.input_channels, state.fold_scale)
            )

    async def _fanout_history_chunk_to_join_processors(self, hist_chunk: _HistoryChunk) -> None:
        """Feed newly committed history chunk into all active join-catchup processors."""
        async with self._state_lock:
            items = list(self._join_catchup.items())
        for player_id, state in items:
            async with state.write_lock:
                # Read current state under lock.
                async with self._state_lock:
                    current = self._join_catchup.get(player_id)
                    if current is None or current.processor is not state.processor:
                        continue
                    previous_end_us = current.fed_until_us
                    first_history_start_us = current.first_history_start_us
                # Initialize first_history_start_us if this is the first chunk.
                if first_history_start_us is None:
                    first_history_start_us = hist_chunk.start_time_us
                    previous_end_us = first_history_start_us
                # Fill timeline gaps with silence.
                if previous_end_us is not None and hist_chunk.start_time_us > previous_end_us:
                    gap_us = hist_chunk.start_time_us - previous_end_us
                    silence = self._silence_for_duration_us(gap_us, state.input_channels)
                    if silence:
                        await self._enqueue_join_pcm(state, silence)
                await self._enqueue_join_pcm(
                    state,
                    _member_audio(hist_chunk, state.input_channels, state.fold_scale),
                )
                # Write updated state back under lock.
                new_end_us = hist_chunk.start_time_us + hist_chunk.duration_us
                async with self._state_lock:
                    current = self._join_catchup.get(player_id)
                    if current is not None and current.processor is state.processor:
                        if current.first_history_start_us is None:
                            current.first_history_start_us = first_history_start_us
                        if current.fed_until_us is None:
                            current.fed_until_us = first_history_start_us
                        current.fed_until_us = new_end_us
                        current.history_end_us = new_end_us

    async def _enqueue_join_pcm(
        self,
        state: _JoinCatchupState,
        pcm: bytes,
    ) -> None:
        """
        Enqueue PCM into a joining member writer queue.

        Bails out immediately if the writer task is dead to avoid blocking
        the commit loop on a queue with no consumer.
        """
        if state.writer_task.done():
            return
        try:
            state.input_queue.put_nowait(pcm)
        except asyncio.QueueFull:
            if state.writer_task.done():
                return
            await state.input_queue.put(pcm)

    # -- Member pipeline management --------------------------------------------

    async def _refresh_member_mappings(self) -> None:
        """Re-evaluate per-member channel mapping and DSP requirements."""
        async with self._state_lock:
            if not self._mapping_dirty:
                return
            member_ids = tuple(self._members)
            self._mapping_dirty = False
        for member_id in member_ids:
            await self._sync_member_pipeline(member_id)
        # Keep leader pipeline in sync so leader DSP can be applied when required.
        await self._sync_member_pipeline(self.player.protocol_id)

    async def _sync_member_pipeline(self, player_id: str) -> _MemberPipeline:
        """Create/update pipeline state for one member from current MA config."""
        config = self._get_pipeline_config_cached(player_id)
        release_processor: _BufferedFfmpegProcessor | None = None
        start_processor: _BufferedFfmpegProcessor | None = None
        async with self._state_lock:
            current = self._member_pipelines.get(player_id)
            if current is not None and current.config.signature == config.signature:
                return current
            if current and current.config.requires_transform:
                channel_id = current.channel_id if config.requires_transform else MAIN_CHANNEL
                release_processor = current.processor
            elif config.requires_transform:
                channel_id = self._get_or_create_preassigned_channel(player_id)
            else:
                channel_id = MAIN_CHANNEL
                self._preassigned_channels.pop(player_id, None)
            processor: _BufferedFfmpegProcessor | None = None
            if config.requires_transform:
                ffmpeg_obj = self._create_member_ffmpeg(config)
                processor = _BufferedFfmpegProcessor(
                    ffmpeg_obj, _with_channels(self._pcm_format, config.output_channels)
                )
                if self._push_stream is not None:
                    # An announcement is cut into the audio a player was sent, and a player
                    # switching format resumes where its sent audio ends, from this cache.
                    self._push_stream.enable_pcm_cache_for_channel(channel_id)
                start_processor = processor
            pipeline = _MemberPipeline(
                player_id=player_id,
                channel_id=channel_id,
                config=config,
                processor=processor,
            )
            self._member_pipelines[player_id] = pipeline
        if start_processor is not None:
            try:
                await start_processor.start()
            except Exception as err:
                async with self._state_lock:
                    if (
                        self._member_pipelines.get(player_id) is not None
                        and self._member_pipelines[player_id].processor is start_processor
                    ):
                        self._member_pipelines.pop(player_id, None)
                with suppress(Exception):
                    await self._close_member_ffmpeg(start_processor)
                raise RuntimeError(f"Failed to start member DSP ffmpeg for {player_id}") from err
        if release_processor is not None:
            await self._close_member_ffmpeg(release_processor)
        return pipeline

    def _takes_dsp_changes(self, dsp_config_id: str) -> bool:
        """Return whether a member plays a DSP config and takes a change of it while it plays."""
        return self._short_buffer and any(
            pipeline.config.dsp_config_id == dsp_config_id and not pipeline.config.on_layout
            for pipeline in self._member_pipelines.values()
        )

    async def _hand_over_dsp(
        self, dsp_config_id: str, heard_late: bool = False
    ) -> LiveDspAnswer | None:
        """
        Switch the members that play a changed DSP config to it without a gap.

        :param dsp_config_id: The player whose DSP config changed.
        :param heard_late: Whether the change may be heard once the buffered audio has played.
        :return: None when no member plays it, else whether every member that does took it and
            the event loop time the first of them plays it.
        """
        async with self._state_lock:
            player_ids = [
                player_id
                for player_id, pipeline in self._member_pipelines.items()
                if pipeline.config.dsp_config_id == dsp_config_id
            ]
            # a member that is still joining reads the changed config once it gets its pipeline
            for player_id, config in list(self._pipeline_config_cache.items()):
                if (
                    config.dsp_config_id == dsp_config_id
                    and player_id not in self._member_pipelines
                ):
                    del self._pipeline_config_cache[player_id]
        if not player_ids:
            return None
        if not (self._short_buffer or heard_late):
            # the change would be heard only once the long buffer has played
            return LiveDspAnswer(taken=False)
        # together, so the speakers of a multi-channel player switch at about the same audio
        results = await asyncio.gather(
            *(self._hand_over_member(player_id, heard_late) for player_id in player_ids)
        )
        answers = [result for result in results if result is not None]
        if not answers:
            return None
        return LiveDspAnswer(
            all(answer.taken for answer in answers),
            min(
                (answer.heard_at for answer in answers if answer.heard_at is not None), default=None
            ),
        )

    async def _hand_over_member(
        self, player_id: str, heard_late: bool = False
    ) -> LiveDspAnswer | None:
        """
        Switch one member to the filter chain its config names now, without a gap in its audio.

        :param player_id: The member whose DSP config changed.
        :param heard_late: Whether the change may be heard once the buffered audio has played,
            which is then told without a time.
        :return: None when its pipeline is gone, else whether the member plays that chain from
            now on and the event loop time it does, when that can be told.
        """
        pipeline = self._member_pipelines.get(player_id)
        if pipeline is None:
            return None
        # one change after the other, so the member ends on the newest one
        async with pipeline.hand_over_lock:
            config = self._read_pipeline_config(player_id, publish=False)
            while True:
                async with self._state_lock:
                    if self._member_pipelines.get(player_id) is not pipeline:
                        # the member left, or its next pipeline reads the config again
                        return None
                    if pipeline.config.signature == config.signature:
                        self._read_pipeline_config(player_id)
                        # the chain may be one it took before and does not play yet
                        heard_at = pipeline.chain_heard_at
                        if heard_at is not None and heard_at <= self.player.mass.loop.time():
                            heard_at = None
                        return LiveDspAnswer(True, heard_at)
                    processor = pipeline.processor
                    if (
                        processor is None
                        or not (pipeline.config.requires_transform and config.requires_transform)
                        # a chain in a 5.1 or 7.1 layout starts over to change
                        or pipeline.config.on_layout
                        or config.on_layout
                    ):
                        # more than the filter chain changed
                        return LiveDspAnswer(taken=False)
                try:
                    frame = await processor.hand_over(config.filter_params)
                except AudioError as err:
                    if (
                        pipeline.processor is processor
                        and self._member_pipelines.get(player_id) is pipeline
                    ):
                        self.player.logger.warning(
                            "Could not change the DSP of %s live: %s", player_id, err
                        )
                        return LiveDspAnswer(taken=False)
                    # the member left, or a join catch-up promoted meanwhile replaced the processor
                    continue
                async with self._state_lock:
                    if (
                        pipeline.processor is processor
                        and self._member_pipelines.get(player_id) is pipeline
                    ):
                        pipeline.config = config
                        self._pipeline_config_cache[player_id] = config
                        break
            pipeline.chain_heard_at = None
            # the playback details show a plan once its member plays it
            self._read_pipeline_config(player_id)
            if heard_late:
                # the time is told from a commit, which the next change would have to wait for
                return LiveDspAnswer(taken=True)
            if frame is not None and (push_stream := self._push_stream) is not None:
                # a commit that does not come leaves the change without a time
                with suppress(TimeoutError):
                    async with asyncio.timeout(_HANDOVER_LAND_TIMEOUT_SECONDS):
                        play_time_us = await processor.play_time_us(frame)
                    if play_time_us is not None:
                        ahead_us = max(0, play_time_us - push_stream.now_us())
                        now = self.player.mass.loop.time()
                        pipeline.chain_heard_at = now + ahead_us / 1_000_000
            return LiveDspAnswer(True, pipeline.chain_heard_at)

    def _get_pipeline_config_cached(
        self,
        player_id: str,
        *,
        force_refresh: bool = False,
    ) -> _PipelineConfig:
        """Return cached pipeline config for a player, calculating on cache miss."""
        if not force_refresh and (cached := self._pipeline_config_cache.get(player_id)) is not None:
            return cached
        config = self._read_pipeline_config(player_id)
        self._pipeline_config_cache[player_id] = config
        return config

    def _read_pipeline_config(self, player_id: str, *, publish: bool = True) -> _PipelineConfig:
        """
        Read MA config and determine if member needs a dedicated DSP channel.

        :param player_id: The member the config is for.
        :param publish: False to keep its output plan out of the playback details, for a
            config the member has not taken yet.
        """
        provider = cast("SendspinProvider", self.player.provider)
        if provider.is_silent_client(player_id):
            # a client that renders nothing takes the audio as it is
            return _PipelineConfig(requires_transform=False, filter_params=())
        # a speaker of a multi-channel player plays with the settings of that player
        output = provider.speaker_output(player_id)
        protocol_id = output.protocol_id
        # the DSP settings are those of the player the member's protocol belongs to
        member = self.player.mass.players.get_player_by_protocol(protocol_id)
        dsp_config = self.player.mass.config.get_player_dsp_config(
            member.player_id if member else protocol_id
        )
        dsp_enabled = bool(dsp_config.enabled)
        # the session format is that of the newest item opened, and a flow stream has one
        # output for all the items it carries
        newest = self._item_starts[-1][1] if self._item_starts else None
        queue_item_id = (
            newest.queue_item_id if newest is not None and self._takes_handovers(newest) else None
        )
        output_plan = self._get_output_plan(player_id, queue_item_id, publish=publish)
        filter_params = tuple(output_plan.filter_params) if output_plan is not None else ()
        # a ComplexFilter (e.g. convolution) is never a plain string, so it always counts
        custom_filter_graph = any(
            not isinstance(param, str) or param.strip() for param in filter_params
        )
        dsp_config_id = output_plan.dsp_config_id if output_plan is not None else None
        layout = self._filter_layout(player_id, output)
        if layout is not None and output.layout is not None and output.channels is not None:
            # A speaker picks its channels from the stream of the layout of its multi-channel
            # player. The pull is brought into that layout first, unless it was built in it.
            in_layout = (
                None
                if self._pull_layout == output.layout
                else get_ffmpeg_layout_filter(
                    output.layout,
                    self._pull_channels,
                    output.stereo_sources or STEREO_SOURCES_FRONT_SPEAKERS,
                )
            )
            if output_plan is None:
                # never the whole stream on one speaker
                filter_params = (
                    speaker_pick_filter(output.channels, layout, output.wire_channels),
                )
            return _PipelineConfig(
                requires_transform=True,
                filter_params=(in_layout, *filter_params) if in_layout else filter_params,
                dsp_config_id=dsp_config_id,
                input_channels=self._pull_channels,
                output_channels=output.wire_channels or len(output.channels),
                # FFmpeg's own fold would run ahead of the pick, down to what the speaker is sent
                channel_conform=False,
                on_layout=True,
                input_layout=self._pull_layout,
                fold_scale=get_fold_scale(self._pull_channels, layout, output.layout)
                if in_layout
                else 1.0,
            )
        if layout is not None:
            placement = self._stereo_source_placement(player_id, layout)
            return _PipelineConfig(
                requires_transform=True,
                filter_params=(placement, *filter_params) if placement else filter_params,
                dsp_config_id=dsp_config_id,
                input_channels=self._pull_channels,
                output_channels=layout,
                channel_conform=placement is None,
                on_layout=True,
                input_layout=self._pull_layout,
                fold_scale=get_fold_scale(self._pull_channels, layout),
            )
        requires_transform = dsp_enabled or custom_filter_graph or self._has_dsp_stage(player_id)
        return _PipelineConfig(
            requires_transform=requires_transform,
            filter_params=filter_params,
            dsp_config_id=dsp_config_id,
            follows_volume=output_plan is not None
            and plays_loudness(output_plan.output_details.dsp),
        )

    def _stereo_source_placement(self, player_id: str, layout: int) -> ComplexFilter | None:
        """
        Return the fragment that places the item that is pulled in the layout of a member.

        None for an item that plays on the front pair, or that is pulled in a layout itself.

        :param player_id: The member, which has a 5.1 or 7.1 layout.
        :param layout: The channel count of that layout.
        """
        member = self.player.provider.get_protocol(player_id)
        if member is None or self._pull_channels > 2:
            return None
        return get_ffmpeg_stereo_source_filter(
            self.player.mass.streams.audio.get_stereo_sources(member), self._pull_channels, layout
        )

    def _get_output_plan(
        self, player_id: str, queue_item_id: str | None, *, publish: bool = True
    ) -> AudioOutputPlan | None:
        """
        Return a player's output plan at the session format, and report it for a queue item.

        :param player_id: The player the plan is for.
        :param queue_item_id: The queue item the plan is reported for, or None for the session.
        :param publish: False to return the plan without reporting it.
        """
        provider = cast("SendspinProvider", self.player.provider)
        if provider.is_silent_client(player_id):
            return None
        # a speaker of a multi-channel player plays with the settings of that player
        output = provider.speaker_output(player_id)
        # the filters of a member with a 5.1 or 7.1 layout run on that layout
        layout = self._filter_layout(player_id, output)
        pcm_format = (
            self._pcm_format if layout is None else _with_channels(self._pcm_format, layout)
        )
        # what a speaker that picks its channels from the layout of its player adds to its plan
        picked_from_layout: dict[str, Any] = {}
        if output.protocol_id != player_id and layout is not None:
            picked_from_layout = {
                "wire_channels": output.wire_channels,
                "player_channels": output.player_channels,
                # a continuous stream in the layout of the player does not tell its stereo items
                "stereo_source": self._pull_channels <= 2,
            }
        try:
            return self.player.mass.streams.audio.get_player_output_plan(
                output.protocol_id,
                pcm_format,
                self._get_member_output_format(player_id),
                handoff_format=pcm_format,
                # a subwoofer plays along with the main speakers, which report for their player
                queue_id=self._queue_id if output.channels != (SpeakerChannel.LFE,) else None,
                session_id=self._queue_session_id,
                queue_item_id=queue_item_id,
                channels=output.channels,
                with_subwoofer=output.with_subwoofer,
                publish=publish,
                **picked_from_layout,
            )
        except Exception as err:  # noqa: BLE001 - any failure means no dedicated dsp channel
            self.player.logger.debug("Could not build the output plan for %s: %s", player_id, err)
            return None

    def _get_item_streamdetails(self, media: PlayerMedia) -> StreamDetails | None:
        """Return the resolved stream details of a queue item of this session."""
        if not media.source_id or not media.queue_item_id:
            return None
        queue_item = self.player.mass.player_queues.get_item(media.source_id, media.queue_item_id)
        return queue_item.streamdetails if queue_item else None

    def _item_pull_channels(self, media: PlayerMedia) -> int:
        """
        Return the channel count an item of this session is pulled in.

        :param media: The item.
        """
        if (streamdetails := self._get_item_streamdetails(media)) is None:
            return 2
        pull = self._pull_channels_for(streamdetails, plays_as_flow(self.player, media.media_type))
        if pull > 2:
            # never more channels than the streams controller buffers an item in for this
            # player, which a radio station on a continuous player would have
            pull = min(pull, self.player.pull_channel_count(None))
        return pull

    def _item_pull(self, media: PlayerMedia) -> tuple[int, ChannelLayout | None]:
        """
        Return what an item of this session is pulled as.

        :param media: The item.
        :return: The channel count it is pulled in, and the layout of a multi-channel player
            it is built in: that of a continuous stream of a queue whose members all play in
            that layout, at least one of them a multi-channel player. None for any other item.
        """
        pull_channels = self._item_pull_channels(media)
        if (
            pull_channels <= 2
            # the stream of a group that renders one stream for its members is no queue item
            or not media.source_id
            or not media.queue_item_id
            or not plays_as_flow(self.player, media.media_type)
        ):
            return pull_channels, None
        layouts = self._streamed_layouts()
        layout = next(iter(layouts)) if len(layouts) == 1 else None
        if (
            layout is None
            or get_layout_stream_channels(layout) != pull_channels
            or not any(
                owner is not None and owner.type == PlayerType.MULTI_CHANNEL
                for owner in self.player.layout_owners()
            )
        ):
            return pull_channels, None
        return pull_channels, layout

    def _open_in_layout(self, item_offset_us: int) -> FlowLayout | None:
        """
        Return the layout the item that is opened is built in, None for one that is built in none.

        The layout is kept for the item, which the check for a restart reads.

        :param item_offset_us: Where the item starts in the session audio.
        """
        self._item_layouts.pop(item_offset_us, None)
        if (layout := self._pull_layout) is None:
            return None
        self._item_layouts[item_offset_us] = layout
        # placed as the player that leads the pull plays a stereo source
        return FlowLayout(layout, self.player.mass.streams.audio.get_stereo_sources(self.player))

    def _pulled_level_offset(self, media: PlayerMedia) -> float | None:
        """
        Return the gain in dB that brings the pulled audio of an item to the level of its mix.

        :param media: The item, which gave its first audio in more than two channels.
        :return: None for audio that stays at the level it was pulled at.
        """
        if (
            # only members that play it unfolded share a continuous stream of more than two
            # channels, so the streams controller sets the level of its items itself
            plays_as_flow(self.player, media.media_type)
            or (streamdetails := self._get_item_streamdetails(media)) is None
        ):
            return None
        return self.player.mass.streams.audio.pulled_level_offset(
            streamdetails, self._pull_channels
        )

    def _pull_channels_for(self, streamdetails: StreamDetails, flow_mode: bool) -> int:
        """
        Return the channel count the members of this session have a source pulled in.

        :param streamdetails: The stream details of the source.
        :param flow_mode: Whether the source is part of one continuous stream of items.
        """
        layouts = self._streamed_layouts()
        if layouts <= {None}:
            return 2
        return pull_channel_count(layouts, flow_mode, arriving_audio_format(streamdetails).channels)

    def _streamed_layouts(self) -> set[ChannelLayout | None]:
        """Return the layout each member that renders audio is streamed in, None for a stereo one."""
        return {
            owner.speaker_layout(streamed=True) if owner is not None else None
            for owner in self.player.layout_owners()
        }

    def _restart_due(self) -> bool:
        """
        Return whether the stream has to start again for the layouts of its members.

        That is when a member is sent audio in another layout than it has now, when a
        multi-channel player with a centre, surround or rear speakers is streamed as another
        set-up than it has now, or when audio that is still to be heard was pulled in too few
        channels: the item that plays or one opened behind it, pulled in fewer channels than
        the members take of it. A continuous stream counts when it would be pulled in other
        channels or built in another layout at all.
        """
        from .player import SendspinPlayer  # noqa: PLC0415 - player.py imports this module

        if (push_stream := self._push_stream) is None:
            return False
        provider = cast("SendspinProvider", self.player.provider)
        if any(
            owner.stream_outdated()
            for player_id in {self.player.protocol_id, *self._members}
            if isinstance(owner := provider.layout_owner(player_id), SendspinPlayer)
        ):
            return True
        playing_offset_us = 0
        if (anchor_us := self._timeline_start_us) is not None:
            playing_offset_us, _ = self._playing_item(anchor_us, push_stream.now_us())
        for offset_us, media in self._item_starts:
            if offset_us < playing_offset_us or (pulled := self._item_pulls.get(offset_us)) is None:
                continue
            wanted, layout = self._item_pull(media)
            if (
                (wanted, layout) != (pulled, self._item_layouts.get(offset_us))
                if plays_as_flow(self.player, media.media_type)
                else wanted > pulled
            ):
                return True
        return False

    async def _restart_when_due(self, playback_task: asyncio.Task[None] | None) -> None:
        """
        Start the stream again when the layouts of its members ask for it, see `_restart_due`.

        :param playback_task: The playback the check was asked for.
        """
        if (player := self.player.player) is None:
            return
        players = self.player.mass.players
        # a command that runs ends first: the stream it starts has the layouts of its members
        async with players.get_group_and_player_lock(player.player_id):
            if self.playback_task is not playback_task or not self._restart_due():
                return
            await players.on_player_dsp_change(player.player_id, after_group_change=True)

    def _member_layout(self, player_id: str) -> int | None:
        """
        Return the channel count of the 5.1 or 7.1 layout a member is streamed in, or None.

        For a speaker of a multi-channel player that is the stream its player is streamed in,
        which the speaker picks its channels from.

        :param player_id: The Sendspin client id of the member.
        """
        from .player import SendspinPlayer  # noqa: PLC0415 - player.py imports this module

        owner = cast("SendspinProvider", self.player.provider).layout_owner(player_id)
        return owner.streamed_layout if isinstance(owner, SendspinPlayer) else None

    def _filter_layout(self, player_id: str, output: SpeakerOutput) -> int | None:
        """
        Return the channel count of the 5.1 or 7.1 stream the filters of a member run on, or None.

        :param player_id: The Sendspin client id of the member.
        :param output: What the member plays.
        """
        if output.protocol_id == player_id:
            return self._member_layout(player_id)
        # a speaker its multi-channel player is not streamed with yet plays a stereo stream
        if output.layout is None or output.channels is None:
            return None
        return get_layout_stream_channels(output.layout)

    def _leaves_source_room_for_fade(self, media: PlayerMedia) -> bool:
        """Return whether a queue item is a track from a just-in-time source on a queue that fades."""
        streamdetails = self._get_item_streamdetails(media)
        if (
            not media.source_id
            or streamdetails is None
            or not streamdetails.is_realtime
            or streamdetails.media_type != MediaType.TRACK
        ):
            return False
        mass = self.player.mass
        queue = mass.player_queues.get(media.source_id)
        return (
            queue is not None and mass.streams.get_crossfade_mode(queue) != CrossfadeMode.DISABLED
        )

    async def _follow_later_item(self, client_ids: list[str], streamdetails: StreamDetails) -> None:
        """
        Let the players' formats follow a later item, whose first audio is committed next.

        :param client_ids: The clients of the group.
        :param streamdetails: Stream details of the item.
        """
        formats = [self._get_member_preferred_format(client_id) for client_id in client_ids]
        # each player's new format starts where the audio it was sent ends
        self._item_streamdetails = streamdetails
        await self._follow_session_sample_rate(client_ids, later_item=True)
        if formats != [self._get_member_preferred_format(client_id) for client_id in client_ids]:
            self._member_format_offset_us = self._produced_audio_us

    def _get_start_mixes(self, media: PlayerMedia) -> tuple[bool, bool]:
        """
        Return whether a session blends the audio of its items, and whether it mixes an overlay in.

        :param media: The media the session starts with.
        """
        if not media.source_id or not media.queue_item_id:
            return False, False
        mass = self.player.mass
        queue = mass.player_queues.get(media.source_id)
        queue_item = mass.player_queues.get_item(media.source_id, media.queue_item_id)
        if queue is None or queue_item is None:
            return False, False
        # a station or a line-in is a stream of its own, not the flow stream of the queue
        flow_mode = queue_item.media_type not in (MediaType.RADIO, MediaType.AUDIO_SOURCE)
        return (
            flow_mode and mass.streams.flow_stream_blends_items(queue, queue_item),
            overlay_mixed_in(queue, queue_item, flow_mode=flow_mode),
        )

    async def _load_item_streamdetails(self, media: PlayerMedia) -> None:
        """Resolve the stream details of a queue item that has none yet."""
        if not media.source_id or not media.queue_item_id:
            return
        queue_item = self.player.mass.player_queues.get_item(media.source_id, media.queue_item_id)
        if queue_item is not None and queue_item.streamdetails is None:
            try:
                await self.player.mass.streams.audio.get_stream_details(queue_item=queue_item)
            except MusicAssistantError as err:
                # a stream slot that is taken is no failure of the source
                if not isinstance(err, ProviderStreamLimitError):
                    self.player.mass.player_queues.report_source_failure(
                        queue_item, get_media_session_id(media)
                    )
                raise

    async def _follow_session_sample_rate(
        self, player_ids: Iterable[str], *, later_item: bool = False
    ) -> None:
        """
        Let the given players' Sendspin formats follow the sample rate of this session.

        A multi-channel player follows it once for all its speakers.

        :param player_ids: The players to update.
        :param later_item: The session's item follows another one the players played.
        """
        from .player import SendspinPlayer  # noqa: PLC0415 - player.py imports this module

        provider = cast("SendspinProvider", self.player.provider)
        crossfade_enabled, overlay_active = self._start_mixes
        owners = {
            owner.protocol_id: owner
            for player_id in player_ids
            if isinstance(owner := provider.layout_owner(player_id), SendspinPlayer)
        }
        for owner in owners.values():
            await owner.follow_session_sample_rate(
                self._item_streamdetails,
                crossfade_enabled=crossfade_enabled,
                overlay_active=overlay_active,
                later_item=later_item,
            )

    async def _prepare_joining_member(self, player_id: str) -> None:
        """
        Set the format of a member that joins the stream: its own, or as a speaker of its player.

        :param player_id: The Sendspin client id of the member.
        """
        from .multi_channel import (  # noqa: PLC0415 - imports this module through player.py
            SendspinMultiChannelPlayer,
        )

        provider = cast("SendspinProvider", self.player.provider)
        owner = provider.layout_owner(player_id)
        if not isinstance(owner, SendspinMultiChannelPlayer) or owner.protocol_id == player_id:
            await self._follow_session_sample_rate([player_id])
            return
        await owner.prepare_speaker(player_id)
        async with self._state_lock:
            # one the channel resolver read before the player of the speaker was prepared
            self._pipeline_config_cache.pop(player_id, None)

    def _select_session_pcm_formats(self) -> tuple[AudioFormat, SendspinAudioFormat]:
        """
        Pick the session PCM format (MA-side + wire) from the members' preferred formats.

        F32 is always used for DSP headroom. The sample rate is the rate of the session's
        first item, kept within the lowest and the highest rate the members play; without
        a known first item rate, the leader's rate takes its place. A member with a lossy
        output codec counts with at most 48 kHz, as higher rates yield no perceivable
        quality gain there. Members playing another rate than the session are resampled
        on the receiving side.
        """
        provider = cast("SendspinProvider", self.player.provider)
        member_rates = [
            rate
            for client in self.player.api.group.clients
            if not provider.is_silent_client(client.client_id)
            and (rate := self._get_member_sample_rate(client.client_id))
        ]
        streamdetails = self._item_streamdetails
        sample_rate = self._pick_session_sample_rate(
            arriving_audio_format(streamdetails).sample_rate if streamdetails else 0,
            member_rates,
        )
        return _session_pcm_formats(sample_rate)

    async def _later_item_sample_rate(self, streamdetails: StreamDetails) -> int:
        """
        Return the session sample rate for an item that follows another one in the session.

        :param streamdetails: Stream details of the item.
        """
        return later_item_sample_rate(
            await self.get_session_sample_rate(streamdetails),
            self._pcm_format.sample_rate,
        )

    def _pick_session_sample_rate(self, source_rate: int, member_rates: list[int]) -> int:
        """
        Return the session sample rate for a source rate and the rates the members play.

        :param source_rate: The sample rate the audio of the first item arrives in, 0 when
            unknown.
        :param member_rates: The rates the members count with, see _get_member_sample_rate.
        """
        if not member_rates:
            return _DEFAULT_PCM_FORMAT.sample_rate
        source_rate = source_rate or self._get_member_sample_rate(self.player.protocol_id) or 0
        return min(max(source_rate, min(member_rates)), max(member_rates))

    def _get_member_output_format(self, player_id: str) -> AudioFormat:
        """
        Return the actual output AudioFormat for a group member.

        Derives the format from the member's sendspin player role (preferred codec
        and format), falling back to the internal PCM format if unavailable.
        """
        return self._get_member_preferred_format(player_id) or self._pcm_format

    def _get_member_sample_rate(self, player_id: str) -> int | None:
        """
        Return the sample rate a group member counts with for the session rate.

        :param player_id: The Sendspin client id of the member.
        :return: The member's preferred rate, at most 48 kHz for a lossy output codec,
            or None for a member without a known preferred format.
        """
        if (output := self._get_member_preferred_format(player_id)) is None:
            return None
        return _counted_sample_rate(output)

    def _get_member_preferred_format(self, player_id: str) -> AudioFormat | None:
        """
        Return the preferred output AudioFormat of a group member, if it has one.

        :param player_id: The Sendspin client id of the member.
        """
        provider = cast("SendspinProvider", self.player.provider)
        client = provider.server_api.get_client(player_id)
        if client is not None:
            for role in client.roles_by_family("player"):
                if isinstance(role, PlayerV1Role):
                    preferred_fmt = role.preferred_format
                    preferred_codec = role.preferred_codec
                    if preferred_fmt is not None and preferred_codec is not None:
                        return _to_audio_format(preferred_fmt, preferred_codec)
                elif isinstance(role, BridgePlayerRole):
                    fmt = role.preferred_format
                    if fmt is not None:
                        return AudioFormat(
                            content_type=ContentType.from_bit_depth(fmt.bit_depth),
                            sample_rate=fmt.sample_rate,
                            bit_depth=fmt.bit_depth,
                            channels=fmt.channels,
                        )
                    return AudioFormat(
                        content_type=ContentType.from_bit_depth(BRIDGE_BIT_DEPTH),
                        sample_rate=BRIDGE_SAMPLE_RATE,
                        bit_depth=BRIDGE_BIT_DEPTH,
                        channels=BRIDGE_CHANNELS,
                    )
        return None

    def _layout_sendspin_format(self, channels: int) -> SendspinAudioFormat:
        """
        Return the format the push stream is handed the audio of a 5.1 or 7.1 pipeline in.

        :param channels: The channel count of the layout.
        """
        return replace(self._sendspin_pcm_format, channels=channels)

    def _get_or_create_preassigned_channel(self, player_id: str) -> UUID:
        """Return stable dedicated channel id for transform-required player."""
        if (channel_id := self._preassigned_channels.get(player_id)) is not None:
            return channel_id
        channel_id = uuid4()
        self._preassigned_channels[player_id] = channel_id
        return channel_id

    # -- FFmpeg lifecycle ------------------------------------------------------

    def _create_member_ffmpeg(self, config: _PipelineConfig) -> FFMpeg | FilterHandover:
        """Create per-member FFMpeg for DSP pipeline."""
        if config.on_layout:
            return FFMpeg(
                audio_input="-",
                input_format=_with_channels(self._pcm_format, config.input_channels),
                output_format=_with_channels(self._pcm_format, config.output_channels),
                filter_params=list(config.filter_params),
                channel_conform=config.channel_conform,
            )
        if self._switching or config.follows_volume:
            return FilterHandover(self._pcm_format, config.filter_params, self.player.logger)
        return FFMpeg(
            audio_input="-",
            input_format=self._pcm_format,
            output_format=self._pcm_format,
            filter_params=list(config.filter_params),
        )

    async def _transform_member_chunk(self, pipeline: _MemberPipeline, chunk: bytes) -> None:
        """Push one PCM chunk into a member DSP pipeline."""
        async with pipeline.push_lock:
            processor = pipeline.processor
            if processor is None:
                return
            await processor.push(chunk)

    async def _read_member_chunk(
        self,
        pipeline: _MemberPipeline,
        duration_us: int,
    ) -> bytes | None:
        """Read one transformed chunk from a member DSP pipeline."""
        processor = pipeline.processor
        if processor is None or duration_us <= 0:
            return b""
        transformed = await processor.read_duration_us(duration_us)
        if not transformed:
            return None
        pipeline.ready = True
        return bytes(transformed)

    async def _write_eof_to_member_pipelines(self) -> None:
        """Flush the member DSP processes, so their last reads return instead of blocking."""
        # after the audio an announcement has them process again
        async with self._dsp_feed_lock:
            _, pipelines = await self._snapshot_active_pipelines()
            for _, pipeline in pipelines:
                async with pipeline.push_lock:
                    if pipeline.processor is not None and pipeline.config.requires_transform:
                        with suppress(Exception):
                            await pipeline.processor.write_eof()

    async def _close_member_ffmpeg(self, processor: _BufferedFfmpegProcessor) -> None:
        """Close an ffmpeg processor, suppressing errors."""
        with suppress(Exception):
            await processor.close()

    async def _clear_member_pipelines(self) -> None:
        """Release all member pipeline resources."""
        async with self._state_lock:
            pipelines = list(self._member_pipelines.values())
            self._member_pipelines.clear()
        for pipeline in pipelines:
            if pipeline.processor is not None:
                await self._close_member_ffmpeg(pipeline.processor)

    async def _restart_member_pipelines(self) -> None:
        """Start the member DSP processes and DSP catch-ups over from the next produced audio."""
        async with self._state_lock:
            self._mapping_dirty = True
            joining = list(self._join_catchup)
        await self._clear_join_catchup()
        await self._clear_member_pipelines()
        # cleared once the pipelines are gone, as a handover of theirs records its config
        async with self._state_lock:
            self._pipeline_config_cache.clear()
        # a member still catching up starts over in the session's current format
        await self._restart_join_catchups(joining)

    async def _restart_join_catchups(self, player_ids: list[str]) -> None:
        """Start the DSP catch-up of joining members over, from the history there is now."""
        for player_id in player_ids:
            try:
                await self._start_join_catchup(player_id)
            except (MusicAssistantError, OSError) as err:
                self.player.logger.warning(
                    "Restarting the DSP catch-up of %s failed: %s", player_id, err
                )

    async def _start_pending_announcement(
        self,
        pending: _PendingChunk,
        push_stream: PushStream,
        pending_chunks: _PendingQueue,
        pending_backlog: deque[_PendingChunk],
    ) -> bool:
        """
        Place an announcement that waits for it in the session audio, from the commit loop.

        :param pending: The chunk taken from the queue for commit.
        :param push_stream: The stream of the running playback.
        :param pending_chunks: The chunks waiting for commit.
        :param pending_backlog: The mirror of that queue.
        :return: True when the chunk is not to commit now: it went back to the queue
            behind the audio that is sent again, or it only woke the loop.
        """
        overlay = self._announcement
        # the crossfade of a skip is placed by the cut for the skip
        if overlay is not None and not isinstance(overlay, SkipCrossfade) and overlay.pending:
            pending_chunks.requeue([pending])
            pending_chunks.task_done()
            await self._place_announcement(overlay, push_stream, pending_chunks, pending_backlog)
            return True
        if pending.pcm:
            return False
        pending_backlog.popleft()
        pending_chunks.task_done()
        return True

    async def _place_announcement(
        self,
        overlay: AnnouncementOverlay | PauseFade,
        push_stream: PushStream,
        pending_chunks: _PendingQueue,
        pending_backlog: deque[_PendingChunk],
    ) -> None:
        """
        Place an announcement in the session audio, at the first audio the players can take.

        Audio that was sent from there on is taken back and queued again, with the
        announcement mixed in.

        :param overlay: The announcement, or the fade of a pause, to place.
        :param push_stream: The stream of the running playback.
        :param pending_chunks: The chunks waiting for commit.
        :param pending_backlog: The mirror of that queue.
        """
        async with self._state_lock:
            earliest_us, sent_until_us, resend = self._replaceable_audio(push_stream)
        not_before_us = overlay.not_before_us or 0
        # the last chunk that starts before the announcement does is the first sent again
        resend = resend[max(0, sum(chunk.start_time_us <= not_before_us for chunk in resend) - 1) :]
        requeued: list[_PendingChunk] = []
        if overlay.pcm_format == self._pcm_format and (
            resend := await self._cut_sent_audio(
                push_stream, resend, max(earliest_us, not_before_us) + _ANNOUNCEMENT_MAX_WAIT_US
            )
        ):
            cut_us = resend[0].start_time_us
            cut_offset_us = cut_us - resend[0].timeline_start_us
            async with self._state_lock:
                self._history = deque(
                    chunk for chunk in self._history if chunk.start_time_us < cut_us
                )
                self._produced_audio_us = cut_offset_us
            requeued = [
                _PendingChunk(chunk.pcm, chunk.duration_us, pulled=chunk.pulled) for chunk in resend
            ]
            pending_chunks.requeue(requeued)
            pending_backlog.extendleft(reversed(requeued))
            start_offset_us = cut_offset_us + max(0, not_before_us - cut_us)
        elif (
            overlay.pcm_format != self._pcm_format
            or sent_until_us - earliest_us > _ANNOUNCEMENT_MAX_WAIT_US
        ):
            if self._announcement is overlay:
                self._announcement = None
            overlay.fail(
                NativeAnnouncementUnavailable(
                    "the audio it was sent cannot be replaced by audio with the announcement"
                )
            )
            return
        else:
            # a live source: what was sent plays out and the announcement starts with
            # the audio that is sent next
            start_offset_us = self._produced_audio_us + max(
                0, not_before_us - max(sent_until_us, earliest_us)
            )
        if self._announcement is overlay:
            overlay.start(start_offset_us)
            # all audio that is (again) waiting for commit was produced without the announcement
            offset_us = self._produced_audio_us
            for chunk in pending_backlog:
                chunk.pcm = overlay.mix(chunk.pcm, offset_us, self._pcm_format)
                if chunk.pulled is not None:
                    chunk.pulled = self._mix_into_pulled(overlay, chunk.pulled, offset_us)
                offset_us += chunk.duration_us
        elif not requeued:
            # withdrawn while it waited, and nothing was taken back for it
            return
        await self._feed_member_pipelines_again(pending_backlog)

    def _mix_into_pulled(
        self,
        overlay: AnnouncementOverlay | PauseFade | SkipCrossfade,
        pulled: _PulledAudio,
        offset_us: int,
    ) -> _PulledAudio:
        """
        Return the audio of a chunk as it was pulled in a layout, with an announcement mixed in.

        The music goes down on every channel and the clip plays on the front pair.

        :param overlay: The announcement, or the fade of a pause, which fades every channel.
        :param pulled: The audio of the chunk in the 5.1 or 7.1 layout it was pulled in.
        :param offset_us: Where the chunk starts in the session audio.
        """
        return pulled._replace(
            pcm=overlay.mix(
                pulled.pcm, offset_us, _with_channels(self._pcm_format, self._pull_channels)
            )
        )

    def _replaceable_audio(self, push_stream: PushStream) -> tuple[int, int, list[_HistoryChunk]]:
        """
        Return which of the audio that was sent to the players can still be replaced.

        :param push_stream: The stream of the running playback.
        :return: The server-clock time from which the players can take other audio than
            they were sent, the time the audio that was sent ends at, and the chunks sent
            for in between that can be sent again, in order: those the session and every
            member got in the format they have now.
        """
        earliest_us = push_stream.now_us() + self._announcement_lead_us() + _ANNOUNCEMENT_MARGIN_US
        sent_until_us = (
            self._history[-1].start_time_us + self._history[-1].duration_us
            if self._history
            else earliest_us
        )
        if self._timed_live_audio:
            # placed by its position in the source, which audio that is sent again no longer has
            return earliest_us, sent_until_us, []
        pcm_format = self._pcm_format
        resend: list[_HistoryChunk] = []
        for chunk in reversed(self._history):
            if (
                chunk.start_time_us < earliest_us
                or chunk.start_time_us - chunk.timeline_start_us < self._member_format_offset_us
                # mostly the very same format object, which spares comparing all of its fields
                or (chunk.pcm_format is not pcm_format and chunk.pcm_format != pcm_format)
                or chunk.pull_channels != self._pull_channels
                or chunk.pull_layout != self._pull_layout
            ):
                break
            resend.append(chunk)
        resend.reverse()
        return earliest_us, sent_until_us, resend

    async def _cut_sent_audio(
        self, push_stream: PushStream, resend: list[_HistoryChunk], latest_us: int
    ) -> list[_HistoryChunk]:
        """
        Have the players drop audio that was sent to them, to send it again.

        The cut is at the first chunk the stream takes it at: the first one given, else
        the start of a later item. A player that changes format with an item only takes a
        cut from that item on.

        :param push_stream: The stream of the running playback.
        :param resend: The sent chunks that may be sent again, in order.
        :param latest_us: The latest server-clock time to cut at.
        :return: The chunks from the cut on, none when the stream takes no cut in time.
        """
        item_offsets_us = [offset_us for offset_us, _ in self._item_starts]
        previous_offset_us = 0
        for index, chunk in enumerate(resend):
            if chunk.start_time_us > latest_us:
                break
            offset_us = chunk.start_time_us - chunk.timeline_start_us
            starts_item = any(
                previous_offset_us < item_offset_us <= offset_us
                for item_offset_us in item_offsets_us
            )
            previous_offset_us = offset_us
            if (index == 0 or starts_item) and await push_stream.clear_from(chunk.start_time_us):
                return resend[index:]
        return []

    def _skip_tail(self, cut_offset_us: int, audio: Iterable[bytes]) -> bytes:
        """
        Return the audio of the item that played from the cut of a skip on, as far as it fades out.

        That is up to the crossfade length, or up to the start of an item after it.

        :param cut_offset_us: Where the cut is in the session audio.
        :param audio: The chunks of session audio from the cut on, in order.
        """
        tail_us = int(SKIP_CROSSFADE_S * 1_000_000)
        if (
            end_us := next((o for o, _ in self._item_starts if o >= cut_offset_us), None)
        ) is not None:
            tail_us = min(tail_us, end_us - cut_offset_us)
        frame_size = self._pcm_format.channels * self._pcm_format.bit_depth // 8
        tail_size = tail_us * self._pcm_format.sample_rate // 1_000_000 * frame_size
        tail = bytearray()
        for pcm in audio:
            if len(tail) >= tail_size:
                break
            tail += pcm
        return bytes(tail[:tail_size])

    async def _feed_member_pipelines_again(self, pending_backlog: deque[_PendingChunk]) -> None:
        """
        Start the member DSP processes over with the audio that is waiting for commit.

        Returns once the processes are started. They take the audio in the background,
        ahead of what the producer feeds them next.

        :param pending_backlog: The chunks waiting for commit, in order.
        """
        await self._take_dsp_feed_lock()
        feeding = False
        try:
            # Both with the lock held and in one go: the producer feeds a chunk itself
            # only when it queued that chunk after this.
            self._dsp_generation += 1
            queued = deque(pending_backlog)
            if any(
                pipeline.config.requires_transform for pipeline in self._member_pipelines.values()
            ):
                await self._restart_member_pipelines()
            # Processes that were flushed at the end of the queue are only there again once
            # the mappings are resolved, which the producer leaves to the next chunk it queues.
            await self._refresh_member_mappings()
            if pipelines := await self._live_transform_pipelines():
                # A filter that starts over without the audio before it clicks. So the
                # processes first take the audio that was sent last, and what they make
                # of it is dropped.
                async with self._state_lock:
                    warm_up = self._dsp_warm_up_chunks()
                for pipeline in pipelines:
                    if pipeline.processor is not None:
                        for chunk in warm_up:
                            pipeline.processor.discard_output_us(chunk.duration_us)
                queued.extendleft(reversed(warm_up))
                self._dsp_refeed_chunks = queued
                self._dsp_refeed_task = asyncio.create_task(self._feed_queued_chunks(pipelines))
                self._attach_task_exception_logger(self._dsp_refeed_task, "dsp_refeed")
                feeding = True
        finally:
            if not feeding:
                self._dsp_feed_lock.release()

    def _dsp_warm_up_chunks(self) -> list[_PendingChunk]:
        """Return the audio that was sent last, for member DSP processes that start over."""
        warm_up: list[_PendingChunk] = []
        duration_us = 0
        for chunk in reversed(self._history):
            if (
                chunk.pcm_format != self._pcm_format
                or chunk.pull_channels != self._pull_channels
                or chunk.pull_layout != self._pull_layout
                or duration_us >= _HISTORY_KEEP_PAST_US
            ):
                break
            warm_up.append(_PendingChunk(chunk.pcm, chunk.duration_us, pulled=chunk.pulled))
            duration_us += chunk.duration_us
        warm_up.reverse()
        return warm_up

    async def _feed_queued_chunks(self, pipelines: list[_MemberPipeline]) -> None:
        """
        Feed the queued chunks to DSP pipelines and release the feed lock the caller holds.

        :param pipelines: The DSP pipelines to feed.
        """
        queued = self._dsp_refeed_chunks
        try:
            while queued:
                chunk = queued[0]
                await self._transform_member_chunks(pipelines, chunk)
                if queued and queued[0] is chunk:
                    queued.popleft()
            if self._producer_eof_sent:
                # the processes they replace were flushed, and what waits for that flush
                # waits for the audio these hold back
                for pipeline in pipelines:
                    if pipeline.processor is not None:
                        with suppress(Exception):
                            await pipeline.processor.write_eof()
        finally:
            self._dsp_feed_lock.release()

    async def _drop_from_dsp_refeed(self, dropped: list[_PendingChunk]) -> None:
        """
        Keep chunks that are no longer queued out of the member DSP processes.

        :param dropped: The chunks that were dropped from the end of the queue.
        """
        refeed_task, queued = self._dsp_refeed_task, self._dsp_refeed_chunks
        if refeed_task is None or refeed_task.done() or not queued:
            return
        dropped_ids = {id(chunk) for chunk in dropped}
        while queued and id(queued[-1]) in dropped_ids:
            queued.pop()
        if not queued:
            # It was feeding a dropped chunk. Nothing reads what the processes make of
            # that audio, so they may never take it.
            await self._stop_dsp_refeed()

    async def _stop_dsp_refeed(self) -> None:
        """Stop feeding the queued chunks to the member DSP processes again."""
        if (refeed_task := self._dsp_refeed_task) is not None:
            self._dsp_refeed_task = None
            refeed_task.cancel()
            await asyncio.gather(refeed_task, return_exceptions=True)
            # what it did not feed is not kept
            self._dsp_refeed_chunks.clear()

    async def _live_transform_pipelines(self) -> list[_MemberPipeline]:
        """Return the member DSP pipelines that take the session audio as it is produced."""
        join_pending_ids, pipelines = await self._snapshot_active_pipelines()
        return [
            pipeline
            for member_id, pipeline in pipelines
            if pipeline.config.requires_transform and member_id not in join_pending_ids
        ]

    async def _transform_member_chunks(
        self, pipelines: list[_MemberPipeline], chunk: _PendingChunk
    ) -> None:
        """
        Push one chunk into member DSP pipelines, logging the ones that fail.

        :param pipelines: The DSP pipelines to push the chunk into.
        :param chunk: The chunk, of which each pipeline gets the audio it takes.
        """
        results = await asyncio.gather(
            *(
                self._transform_member_chunk(
                    pipeline,
                    _member_audio(
                        chunk, pipeline.config.input_channels, pipeline.config.fold_scale
                    ),
                )
                for pipeline in pipelines
            ),
            return_exceptions=True,
        )
        for pipeline, result in zip(pipelines, results, strict=True):
            if isinstance(result, BaseException):
                self.player.logger.warning(
                    "Transform push failed for channel %s: %s", pipeline.channel_id, result
                )

    async def _take_dsp_feed_lock(self) -> None:
        """Take the lock on the input of the member DSP processes, for the commit loop."""
        acquire = asyncio.ensure_future(self._dsp_feed_lock.acquire())
        try:
            while not acquire.done():
                # A producer that holds the lock can be waiting for a process to take its
                # audio, which that process only does once its output is read.
                _, pipelines = await self._snapshot_active_pipelines()
                for _, pipeline in pipelines:
                    if pipeline.processor is not None and pipeline.config.requires_transform:
                        await pipeline.processor.drain_available()
                await asyncio.wait({acquire}, timeout=0.005)
        except BaseException:
            if acquire.done() and not acquire.cancelled():
                self._dsp_feed_lock.release()
            acquire.cancel()
            raise

    def _announcement_lead_us(self) -> int:
        """Return how far ahead of now the players need audio that replaces what they were sent."""
        return _players_lead_us(self.player.api.group.clients, with_replace_lead=True)

    def _scheduled_lead_us(self) -> int:
        """Return how far ahead of now the push stream schedules new audio of a buffered source."""
        # PushStream moves the play timeline on when audio comes later than this
        return _players_lead_us(self.player.api.group.clients, with_replace_lead=False)

    # -- Push stream -----------------------------------------------------------

    def _create_push_stream(self) -> PushStream:
        """Create PushStream with channel resolver for per-member routing."""
        return self.player.api.group.start_stream(channel_resolver=self._resolve_channel_for_player)

    async def _wait_for_buffer_drain(self) -> None:
        """
        Wait until every player of the group has handed the committed audio to its output.

        Called before stopping the push stream on natural EOF to prevent
        stream/end from clearing client buffers while audio is still playing.

        Raises asyncio.CancelledError if a new playback request interrupts.
        """
        ps = self._push_stream
        if ps is None or ps.is_stopped:
            return
        async with self._state_lock:
            if not self._history:
                return
            committed_end_us = self._history[-1].start_time_us + self._history[-1].duration_us
        self.player.logger.debug("Waiting for client buffer drain before stream/end")
        # A player hands each chunk to its output early by its output delay,
        # so the player with the smallest delay is the last to finish.
        while output_delays_us := _players_output_delays_us(self.player.api.group.clients):
            remaining_us = committed_end_us - min(output_delays_us) - ps.now_us()
            if remaining_us <= 0:
                break
            # Wake every second to read the delays again, since players can leave or change them.
            await asyncio.sleep(min(remaining_us, 1_000_000) / 1_000_000)
        self.player.logger.debug("Client buffer drain complete")

    def _stop_push_stream(
        self, *, snapshot_progress: bool = False, keep_stream: bool = False
    ) -> None:
        """
        Stop the active PushStream.

        :param snapshot_progress: Freeze the group's playback progress first. Pass this
            only for a natural end of stream, never for one being superseded.
        :param keep_stream: Clear buffered audio without ending the client stream, apart from
            unencrypted clients and clients on a wire from before Sendspin spec #177.
        """
        ps = self._push_stream
        if ps is None or ps.is_stopped:
            return
        if snapshot_progress and (metadata_role := self.player._metadata_role) is not None:
            # The group can only resolve the live position while the stream is up; once
            # it is down the freeze can just re-emit the last anchor that was pushed.
            metadata_role.freeze_progress()
        if keep_stream:
            ps.clear(end_roles=self._roles_ended_by_a_clear())
        ps.stop(keep_stream=keep_stream)

    def _group_takes_timed_clears(self) -> bool:
        """Return whether every player of the group keeps the audio before a timed clear."""
        return all(
            # a client on a wire from before Sendspin spec #177 drops all of its audio
            (client.connection is None or not client.connection.uses_pre_spec_177_wire)
            and all(
                role.supports_timestamped_clear()
                for role in client.active_roles
                if role.get_audio_requirements() is not None
            )
            for client in self.player.api.group.clients
        )

    def _roles_ended_by_a_clear(self) -> set[Role]:
        """Return the roles whose stream has to end when the audio they were sent is cleared."""
        server_api = cast("SendspinProvider", self.player.provider).server_api
        # Unencrypted and pre-spec-#177 clients predate reliable stream/clear handling.
        # All server clients are checked, since the stream stays with its group when its
        # leader leaves.
        return {
            role
            for client in server_api.clients
            if (connection := client.connection) is not None and connection.uses_pre_spec_177_wire
            for role in client.active_roles
        }

    async def _reset_session_state(self) -> None:
        """Drop all per-session playback state so the next session starts clean."""
        if (overlay := self._announcement) is not None:
            self._announcement = None
            overlay.cancel()
        async with self._state_lock:
            self._push_stream = None
            self._playback_running = False
            self._timeline_start_us = None
            self._produced_audio_us = 0
            self._history.clear()
            self._item_streamdetails = None
            self._start_mixes = (False, False)
            self._item_starts = []
            self._item_pulls = {}
            self._item_layouts = {}
            self._switching = self._short_buffer = False
            self._live_dsp_ids = set()
            # Drop cached DSP decisions so next playback reflects latest config.
            self._pipeline_config_cache.clear()

    def _resolve_channel_for_player(self, player_id: str) -> UUID:
        """Channel resolver callback for per-player routing."""
        pipeline = self._member_pipelines.get(player_id)
        if pipeline is not None:
            config = pipeline.config
        else:
            # Force a fresh config read for pending/unknown joiners so the very
            # first resolution (triggered by add_client) uses up-to-date DSP settings.
            force = player_id not in self._members and player_id != self.player.protocol_id
            config = self._get_pipeline_config_cached(player_id, force_refresh=force)
            if not config.requires_transform:
                return MAIN_CHANNEL
        if (
            config.on_layout
            and (client_format := self._get_member_preferred_format(player_id)) is not None
            and client_format.channels != config.output_channels
        ):
            provider = cast("SendspinProvider", self.player.provider)
            if provider.speaker_output(player_id).protocol_id != player_id:
                # A speaker of a multi-channel player is never sent the whole mix: it waits
                # without audio until its format is set for its channels, or until its
                # player takes it out of the group.
                return self._unfed_channel
            # a client that came back without its layout: it gets the stereo audio
            # until the stream starts again, never its 5.1 or 7.1 audio folded down
            # by its role
            return MAIN_CHANNEL
        if pipeline is not None:
            return pipeline.channel_id
        return self._get_or_create_preassigned_channel(player_id)

    # -- History ---------------------------------------------------------------

    def _playing_timeline_start_us_locked(self, now_us: int) -> int:
        """Return the anchor of the chunk playing at ``now_us``, or of the next one in a gap."""
        # Speakers play audio sent before a schedule move at its old timestamps.
        for chunk in self._history:
            if chunk.start_time_us + chunk.duration_us > now_us:
                return chunk.timeline_start_us
        return self._history[-1].timeline_start_us

    def _playing_item(self, anchor_us: int, now_us: int) -> tuple[int, PlayerMedia | None]:
        """
        Return where the item playing at ``now_us`` starts in the session audio, and its media.

        Before the first item plays, that is the first item.

        :param anchor_us: Server-clock time where the session audio starts.
        :param now_us: The server-clock time to look up.
        """
        playing: tuple[int, PlayerMedia | None] = (0, None)
        for offset_us, media in self._started_items() or self._item_starts[:1]:
            if playing[1] is not None and anchor_us + offset_us > now_us:
                break
            playing = (offset_us, media)
        return playing

    def _started_items(self) -> list[tuple[int, PlayerMedia]]:
        """Return the session's items with their starts, without one that sent no audio yet."""
        return [item for item in self._item_starts if item[1] is not self._opening_item]

    def _upcoming_item_start(self) -> tuple[PlayerMedia | None, float | None]:
        """Return the item after the one playing now, if any, and the file position it starts at."""
        if (upcoming := self.upcoming_item()) is None:
            return None, None
        # A crossfade into the item moves its start once its stream starts.
        streamdetails = self._get_item_streamdetails(upcoming[1])
        return upcoming[1], None if streamdetails is None else streamdetails.seek_position

    def _takes_handovers(self, media: PlayerMedia) -> bool:
        """
        Return whether the queue hands over items to play after the given one.

        :param media: An item of this session.
        """
        if (
            not media.source_id
            or not media.queue_item_id
            or PlaybackMethod.PLAYER_QUEUE not in self.player.playback_methods
        ):
            return False
        queue_data = self.player.mass.player_queues.queue_data_or_none(media.source_id)
        if queue_data is None or queue_data.session_id != self._queue_session_id:
            # the queue stopped or started something else, which ended this session's stream
            return False
        # a flow stream carries the rest of the queue itself
        return not queue_data.queue.flow_mode

    def _queue_opened_another_session(self, media: PlayerMedia) -> bool:
        """
        Return whether the queue of the given item plays on in another session than this one.

        :param media: An item of this session.
        """
        if not media.source_id:
            return False
        queue_data = self.player.mass.player_queues.queue_data_or_none(media.source_id)
        return queue_data is not None and queue_data.session_id not in (
            None,
            self._queue_session_id,
        )

    def _following_item_id(self, media: PlayerMedia) -> str | None:
        """
        Return the queue item the queue hands over to play after the given one, if any.

        :param media: An item of this session.
        """
        if not media.source_id or not media.queue_item_id or not self._takes_handovers(media):
            return None
        following = self.player.mass.player_queues.get_next_item(
            media.source_id, media.queue_item_id
        )
        return None if following is None else following.queue_item_id

    def _next_item_start_us(self, anchor_us: int, now_us: int) -> int | None:
        """
        Return the server-clock time where the first item after ``now_us`` starts, if any.

        :param anchor_us: Server-clock time where the session audio starts.
        :param now_us: The current server-clock time.
        """
        return next(
            (
                anchor_us + offset_us
                for offset_us, _ in self._started_items()
                if anchor_us + offset_us > now_us
            ),
            None,
        )

    def _queued_move_start_us_locked(self, now_us: int, reported_anchor_us: int) -> int | None:
        """Return when the first unplayed chunk that moves the reported anchor starts playing."""
        for chunk in self._history:
            if (
                chunk.start_time_us > now_us
                and abs(chunk.timeline_start_us - reported_anchor_us)
                >= ANCHOR_REBASE_SIGNIFICANT_US
            ):
                return chunk.start_time_us
        return None

    def _prune_history_locked(self, now_monotonic_us: int) -> None:
        """Drop old history chunks that are fully in the past."""
        # History start times are on the push stream clock, so this is what plays now.
        cutoff_us = now_monotonic_us - _HISTORY_KEEP_PAST_US
        while self._history and (
            self._history[0].start_time_us + self._history[0].duration_us <= cutoff_us
        ):
            self._history.popleft()

    # -- PCM utilities ---------------------------------------------------------

    @staticmethod
    def _duration_us(audio: bytes, audio_format: AudioFormat) -> int:
        """Compute chunk duration from PCM payload size."""
        bytes_per_sample = max(1, int(audio_format.bit_depth // 8))
        bytes_per_second = (
            int(audio_format.sample_rate) * bytes_per_sample * int(audio_format.channels)
        )
        if bytes_per_second <= 0:
            return 0
        return int((len(audio) / bytes_per_second) * 1_000_000)

    def _silence_for_duration_us(self, duration_us: int, channels: int | None = None) -> bytes:
        """
        Generate silent PCM with frame-aligned duration at the current session rate.

        :param duration_us: The length of the silence.
        :param channels: The channel count of the silence, None for that of the session format.
        """
        if duration_us <= 0:
            return b""
        bytes_per_sample = max(1, int(self._pcm_format.bit_depth // 8))
        frame_size = bytes_per_sample * (channels or int(self._pcm_format.channels))
        samples = max(0, round((duration_us / 1_000_000) * int(self._pcm_format.sample_rate)))
        return b"\x00" * (samples * frame_size)

    def _is_member(self, player_id: str) -> bool:
        """Return whether a player is a member of this session or joining it."""
        return player_id in self._members or player_id in self.pending_join_members

    def _may_have_live_timing(self, media: PlayerMedia) -> bool:
        """Return whether the session plays a live AudioSource, the only kind with play times."""
        # an AudioSource is never queued: it plays as media of its own type
        return media.media_type == MediaType.AUDIO_SOURCE

    def _get_live_timing(self, media: PlayerMedia) -> LiveTiming | None:
        """Return the play times of a live source that provides its own."""
        streamdetails = self._item_streamdetails
        if (
            streamdetails is None
            and media.source_id
            and (session := self.player.mass.players.audio_sources.get(media.source_id))
        ):
            streamdetails = session.streamdetails
        if streamdetails is None:
            return None
        provider = self.player.mass.get_provider(streamdetails.provider)
        if not isinstance(provider, AudioSourceMixin):
            return None
        return provider.get_audio_source_timing(streamdetails)

    def _is_live_source(self, media: PlayerMedia) -> bool:
        """
        Return whether this media plays as a live source.

        :param media: The media about to be played.
        """
        return media.media_type in _LIVE_MEDIA_TYPES

    def _plays_live_audio(self, media: PlayerMedia) -> bool:
        """
        Return whether the audio of this media arrives live, also when a group streams it.

        :param media: The media about to be played.
        """
        if self._is_live_source(media):
            return True
        if media.media_type != MediaType.FLOW_STREAM or not media.source_id:
            return False
        # A group that streams one source to all its members (a Universal Group) hands each
        # member a flow stream of it, under the id of the group player's queue as source_id.
        group_player = self.player.mass.players.get_player(
            self.player.mass.player_queues.player_id_for(media.source_id)
        )
        group_protocol = group_player.own_protocol if group_player else None
        group_media = group_protocol.current_media if group_protocol else None
        return group_media is not None and self._is_live_source(group_media)

    def _has_dsp_stage(self, player_id: str) -> bool:
        """
        Return whether a client plays through a filter process also while its DSP is off.

        A client gets one once its DSP is live while the session follows DSP changes, so that
        DSP on and off are a chain handover. It keeps the process until the session ends.

        :param player_id: The client, a multi-channel player for its speakers.
        """
        dsp_config_id = self._member_dsp_config_id(player_id)
        if dsp_config_id is None:
            return False
        if self._short_buffer and self.player.mass.streams.audio.is_dsp_live(dsp_config_id):
            self._live_dsp_ids.add(dsp_config_id)
        return dsp_config_id in self._live_dsp_ids

    def _has_live_switch(self) -> bool:
        """Return whether the DSP of a client in the group of the session is live."""
        is_dsp_live = self.player.mass.streams.audio.is_dsp_live
        # the group holds a client before the session has it as a member
        return any(
            is_dsp_live(self._member_dsp_config_id(client.client_id))
            for client in self.player.api.group.clients
        )

    def _member_dsp_config_id(self, player_id: str) -> str | None:
        """Return the player whose DSP config a client plays with, None for a virtual player."""
        provider = cast("SendspinProvider", self.player.provider)
        if provider.is_virtual_player(player_id):
            return None
        # a speaker of a multi-channel player plays with the settings of that player, which
        # stands for its speakers while they are still to join
        protocol_id = provider.speaker_output(player_id).protocol_id
        protocol = self.player.mass.players.get_output_protocol(protocol_id)
        if protocol is None:
            return protocol_id
        return self.player.mass.streams.audio.resolve_player_dsp_config_id(protocol)

    def _switching_buffer_limit_us(self) -> int:
        """Return how far ahead a session buffers while it follows DSP changes, above every lead."""
        # sleep_to_limit_buffer adds the longest output delay of the members to this limit
        lead_us = max(
            (
                max(role.get_min_buffer_us(), role.get_required_lead_time_us())
                for client in self.player.api.group.clients
                for role in client.roles_by_family("player")
            ),
            default=0,
        )
        return max(_SWITCHING_BUFFER_LIMIT_US, lead_us + _SWITCHING_BUFFER_MARGIN_US)


def pull_channel_count(
    layouts: set[ChannelLayout | None], flow_mode: bool, source_channels: int | None
) -> int:
    """
    Return the channel count a group pulls a source in.

    Two while no member has a layout. With one, a source of more than two channels is
    pulled in the nearest of 5.1 and 7.1 it has, and a continuous (flow) stream in the
    stream of the layout of the members when they all have the same one.

    :param layouts: The layout of each member that renders audio (see
        `SendspinPlayer.speaker_layout`), None for a member without a layout.
    :param flow_mode: Whether the group plays its queue as one continuous stream.
    :param source_channels: Channel count of the source, None for the most channels any
        source is pulled in.
    """
    if layouts <= {None}:
        return 2
    if flow_mode:
        # one stream carries every item, so it has a layout only when all members share
        # it: layouts of one stream width still place a stereo source each their own way
        layout = next(iter(layouts)) if len(layouts) == 1 else None
        return (layout and get_layout_stream_channels(layout)) or 2
    if source_channels is None:
        return max(MULTI_CHANNEL_LAYOUTS)
    if source_channels <= 2:
        return 2
    return decoded_channels(source_channels, max(MULTI_CHANNEL_LAYOUTS))


def later_item_sample_rate(sample_rate: int, session_sample_rate: int) -> int:
    """
    Return the sample rate a session plays a later item at: it switches only up, to a higher rate.

    :param sample_rate: The rate a session starting with the item would play at.
    :param session_sample_rate: The rate the session plays at now.
    """
    return max(sample_rate, session_sample_rate)


def _realtime_send_ahead_us(streamed_us: int) -> int:
    """
    Return how far a session reads ahead of a just-in-time source it has streamed for a while.

    :param streamed_us: How long the session has streamed the source.
    """
    ramp = min(max(streamed_us - _REALTIME_LEAD_HOLD_US, 0) / _REALTIME_LEAD_RAMP_US, 1.0)
    return _REALTIME_START_LEAD_US + int(
        ramp * (_PRODUCER_BUFFER_LIMIT_US - _REALTIME_START_LEAD_US)
    )


def _players_lead_us(clients: Iterable[SendspinClient], *, with_replace_lead: bool) -> int:
    """Return the longest lead ahead of now that the players of a group need their audio."""
    return max(
        (
            max(
                role.get_min_buffer_us(),
                role.get_required_lead_time_us(),
                # closer than this, a bridged player plays on what it was handed
                role.get_replace_lead_us()
                if with_replace_lead and isinstance(role, BridgePlayerRole)
                else 0,
            )
            + role.get_output_delay_us()
            for client in clients
            for role in client.active_roles
            if role.get_audio_requirements() is not None
        ),
        default=0,
    )


def _players_live_lead_us(clients: Iterable[SendspinClient]) -> int:
    """Return the longest lead ahead of now that the players of a group need live audio."""
    return max(
        (
            max(role.get_min_buffer_us(), MIN_LEAD_FLOOR_US) + role.get_output_delay_us()
            for client in clients
            for role in client.active_roles
            if role.get_audio_requirements() is not None
        ),
        default=0,
    )


def _players_output_delays_us(clients: Iterable[SendspinClient]) -> list[int]:
    """Return the output delays of the players of a group that take audio."""
    return [
        role.get_output_delay_us()
        for client in clients
        for role in client.active_roles
        if role.get_audio_requirements() is not None
    ]


def _session_pcm_formats(sample_rate: int) -> tuple[AudioFormat, SendspinAudioFormat]:
    """
    Return the session PCM format (MA-side + wire) at a sample rate.

    :param sample_rate: The sample rate of the session.
    """
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=sample_rate,
        bit_depth=32,
        channels=2,
    )
    sendspin_pcm_format = SendspinAudioFormat(
        sample_rate=sample_rate,
        bit_depth=32,
        channels=2,
        sample_type="float",
    )
    return pcm_format, sendspin_pcm_format


def _member_audio(
    chunk: _PendingChunk | _HistoryChunk, input_channels: int, fold_scale: float
) -> bytes:
    """
    Return the audio of a chunk that a pipeline takes.

    That is the stereo audio for a pipeline that takes two channels and for a chunk that was
    pulled in stereo, else the audio as it was pulled.

    :param chunk: The chunk.
    :param input_channels: The channel count the pipeline takes.
    :param fold_scale: The factor the pipeline turns every channel down by where it folds the
        audio. Audio at the level of its stereo mix is given that much louder, so it still is
        at that level after the fold.
    """
    if input_channels == 2 or chunk.pulled is None:
        return chunk.pcm
    if not chunk.pulled.at_mix_level:
        return chunk.pulled.pcm
    return _scaled(chunk.pulled.pcm, 1 / fold_scale)


def _scaled(pcm: bytes, factor: float) -> bytes:
    """
    Return 32-bit float PCM with every sample multiplied by a factor.

    :param pcm: The audio.
    :param factor: The factor.
    """
    if factor == 1:
        return pcm
    return (np.frombuffer(pcm, dtype="<f4") * np.float32(factor)).tobytes()


def _member_input_format(chunk: _HistoryChunk, input_channels: int) -> AudioFormat:
    """
    Return the format of the audio a pipeline takes of a chunk that was sent.

    :param chunk: The chunk.
    :param input_channels: The channel count the pipeline takes.
    """
    if input_channels > 2 and chunk.pulled is not None:
        return _with_channels(chunk.pcm_format, chunk.pull_channels)
    return chunk.pcm_format


def _with_channels(pcm_format: AudioFormat, channels: int) -> AudioFormat:
    """
    Return a PCM format in another channel count, the format itself when it has that count.

    :param pcm_format: The PCM format.
    :param channels: The channel count.
    """
    if pcm_format.channels == channels:
        return pcm_format
    return AudioFormat(
        content_type=pcm_format.content_type,
        sample_rate=pcm_format.sample_rate,
        bit_depth=pcm_format.bit_depth,
        channels=channels,
    )


def _to_audio_format(audio_format: SendspinAudioFormat, codec: SendspinAudioCodec) -> AudioFormat:
    """
    Return the MA AudioFormat of a Sendspin format in a codec.

    :param audio_format: The Sendspin format.
    :param codec: The codec of the format.
    """
    if codec == SendspinAudioCodec.FLAC:
        content_type = ContentType.FLAC
    elif codec == SendspinAudioCodec.OPUS:
        content_type = ContentType.OPUS
    else:
        content_type = ContentType.from_bit_depth(audio_format.bit_depth)
    return AudioFormat(
        content_type=content_type,
        sample_rate=audio_format.sample_rate,
        bit_depth=audio_format.bit_depth,
        channels=audio_format.channels,
    )


def _counted_sample_rate(output_format: AudioFormat) -> int:
    """
    Return the sample rate a member playing a format counts with for the session rate.

    :param output_format: The format the member plays.
    """
    if output_format.content_type in (ContentType.OPUS, ContentType.MP3, ContentType.AAC):
        return min(output_format.sample_rate, _LOSSY_MAX_SAMPLE_RATE)
    return output_format.sample_rate
