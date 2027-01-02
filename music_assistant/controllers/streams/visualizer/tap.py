"""
The source of visualizer data: frames straight from the audio a player plays.

Reads the decoded PCM that the streams controller already buffers for the item
a player is playing, so any player can be watched whatever protocol it renders
over. The read is passive - it takes no audio away from playback and changes
nothing about grouping or output protocol - so watching a visualizer never
interrupts what is playing.

Frames carry a play-at timestamp on the server's clock. The tap anchors the
track's media timeline to that clock from the position the player reports, so a
viewer draws each frame at the time it is audible. How closely that matches
depends on how precisely the player reports its position.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
from collections import deque
from typing import TYPE_CHECKING, cast

from music_assistant_models.enums import MediaType, PlaybackState
from music_assistant_models.media_items import MediaItemPalette

from music_assistant.controllers.streams.audio_analysis import SMART_FADES_ANALYSIS_DOMAIN
from music_assistant.controllers.streams.audio_buffer import (
    AudioBufferDiscarded,
    AudioBufferEOF,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import system_auth_context
from music_assistant.models.audio_analysis import AudioAnalysisData

from .features import FEATURE_TYPES, FeatureExtractor, features_available
from .messages import (
    VisualizerColors,
    VisualizerFrame,
    VisualizerMessage,
    VisualizerReset,
    VisualizerTrack,
    VisualizerType,
)

if TYPE_CHECKING:
    import logging
    from collections.abc import Callable, Collection

    import numpy as np
    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem

    from music_assistant.controllers.player_queues.state import ReportedPosition
    from music_assistant.controllers.streams.audio_buffer import AudioBuffer
    from music_assistant.mass import MusicAssistant

WAVE_SAMPLES = 1024
# A higher sample rate is brought down to at most this, which bounds the traffic and makes a
# hi-res track look like a CD.
MAX_SAMPLE_RATE = 48000
# Size of a sample of the mono 16 bit PCM the frames are made of.
SAMPLE_BYTES = 2
# Derived from the model, so a field added upstream is forwarded automatically.
COLOR_FIELDS = tuple(field.name for field in dataclasses.fields(MediaItemPalette))
# The loudness everything is drawn at, in LUFS: that of a common modern master, so most tracks
# stay as they are. The target the user listens at is lower, and would leave part of the 8 bits
# of the waveform unused.
DRAWING_LOUDNESS = -9.0
# How much the gain it is drawn at changes from one second to the next, in dB, when more gets
# known of its loudness while it plays. Slow enough that nobody sees the level move.
GAIN_STEP_DB = 1.0
# How far ahead of audible a frame is released; viewers schedule by timestamp.
LEAD_SECONDS = 5.0
# Gap between where the anchor says the playhead is and where the queue says it
# is that means the audio moved (a seek), which starts a new timeline. Up to this
# gap it is the time a player took to start, and the timeline moves along with it.
# Scaled by playback speed where compared: that time lives on the wall clock and
# inflates by the speed factor on its way into media time.
RESYNC_THRESHOLD_SECONDS = 3.0
# How far a timeline can be off before it moves. Nobody sees less than this.
IN_STEP_SECONDS = 0.1
# How long a position can take to get to us. A player that seems this far behind
# the timeline can be right on it.
REPORT_DELAY_SECONDS = 0.25
# How long a tap waits for more audio, or for a player to play, before it looks
# again at what plays and at the frames that are due.
IDLE_POLL_SECONDS = 0.5
# How often a tap looks for the analysis of a track that plays for the first time. That
# needs all audio of the track, so it lands seconds into it, or minutes for a long one.
ANALYSIS_RETRY_SECONDS = 3.0
# How far behind now a viewer still gets frames. It draws the newest past frame at
# once, and the rest is the lead ahead.
BACKLOG_PAST_SECONDS = 1.0
# How far behind now the ring keeps released frames: as far as a timeline can move
# later, which makes them due again.
RING_PAST_SECONDS = BACKLOG_PAST_SECONDS + RESYNC_THRESHOLD_SECONDS
# Memory ceiling on the audio read ahead (~11MB per tap), far beyond any fetch
# burst; past it the tap stops reading and accepts a hole.
HELD_SECONDS = 120


def server_now_us() -> int:
    """Return the server's clock in microseconds, the domain frame timestamps live in."""
    # Monotonic: a viewer only ever needs the server's clock to be consistent
    # with itself, and a wall clock stepping under NTP would strand every frame
    # already scheduled.
    return int(time.monotonic() * 1_000_000)


def visualizer_sample_rate(sample_rate: int) -> int:
    """
    Return the sample rate of the audio a visualizer gets.

    :param sample_rate: The sample rate of the audio in the playback buffer.
    """
    return sample_rate // _rate_divider(sample_rate)


def pcm_to_visualizer_audio(data: bytes, pcm_format: AudioFormat) -> bytes:
    """
    Return a PCM chunk as the mono 16 bit PCM the frames of a visualizer are made of.

    :param data: Raw interleaved PCM as the playback buffer holds it.
    :param pcm_format: The buffer's PCM format.
    """
    # numpy is imported where it is used to keep it off the server startup path
    import numpy as np  # noqa: PLC0415

    mono = pcm_to_mono(data, pcm_format)
    if (divider := _rate_divider(pcm_format.sample_rate)) > 1:
        mono = mono[: mono.size - mono.size % divider].reshape(-1, divider).mean(axis=1)
    return np.rint(np.clip(mono, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def apply_gain(audio: bytes, gain: float) -> bytes:
    """
    Return mono 16 bit PCM at another level. Peaks that no longer fit are cut off.

    :param audio: The audio, as pcm_to_visualizer_audio returns it.
    :param gain: The gain in dB.
    """
    if not gain:
        return audio
    import numpy as np  # noqa: PLC0415

    samples = np.frombuffer(audio, dtype="<i2") * 10 ** (gain / 20)
    return np.rint(np.clip(samples, -32767.0, 32767.0)).astype("<i2").tobytes()


def pcm_to_mono(data: bytes, pcm_format: AudioFormat) -> np.ndarray:
    """
    Return a PCM chunk as mono float32 in -1.0..1.0.

    :param data: Raw interleaved PCM as the playback buffer holds it.
    :param pcm_format: The buffer's PCM format, giving bit depth and channel count.
    """
    import numpy as np  # noqa: PLC0415

    bit_depth = pcm_format.bit_depth
    if bit_depth == 24:
        # No numpy dtype covers packed 24-bit, so assemble the samples by byte.
        packed: np.ndarray = np.frombuffer(data, dtype=np.uint8)
        packed = packed[: packed.size - packed.size % 3].reshape(-1, 3).astype(np.int32)
        raw = packed[:, 0] | packed[:, 1] << 8 | packed[:, 2] << 16
        raw[raw >= 1 << 23] -= 1 << 24
        scale = float(1 << 23)
    else:
        dtype = "<i2" if bit_depth == 16 else "<i4"
        width = np.dtype(dtype).itemsize
        raw = np.frombuffer(data[: len(data) - len(data) % width], dtype=dtype)
        scale = float(1 << (width * 8 - 1))
    channels = max(1, pcm_format.channels)
    mono: np.ndarray
    if channels > 1:
        # Fold to mono in one pass, straight to float32: converting the whole
        # interleaved chunk first would cost twice the memory for no gain.
        # A truncated chunk drops its dangling frame rather than failing here.
        raw = raw[: raw.size - raw.size % channels]
        mono = raw.reshape(-1, channels).mean(axis=1, dtype=np.float32)
    else:
        mono = raw.astype(np.float32)
    mono /= scale
    return mono


def palette_payload(palette: MediaItemPalette | None) -> dict[str, list[int] | None]:
    """
    Return a color@v1 payload for a track palette.

    A track without a palette yields every field as null, so a viewer drops the
    previous track's tint rather than keeping it over the new one.

    :param palette: The palette resolved for the artwork now showing, if any.
    """
    payload: dict[str, list[int] | None] = {}
    for name in COLOR_FIELDS:
        value = getattr(palette, name, None) if palette is not None else None
        payload[name] = list(value) if value else None
    return payload


@dataclasses.dataclass
class TrackCursor:
    """Where a tap has read to in the current track, and how its media time maps to the clock."""

    item_id: str
    # Clock time at which this track's media time zero was (or will be) audible.
    anchor_us: int
    # Next 1-second buffer chunk to read; chunk N is second N of the media time.
    next_chunk: int
    # Sample rate of the audio the frames are made of.
    sample_rate: int
    # Audio left over from the previous chunk, and the media time it starts at.
    carry: bytes = b""
    carry_media: float = 0.0
    # Media seconds per wall-clock second (atempo, audiobooks/podcasts).
    speed: float = 1.0
    # Of a live stream: its buffer, and the chunk the position of its player counts from.
    live_start: tuple[AudioBuffer, int] | None = None
    # Whether the anchor is from a position of the player itself, not only of its queue.
    confirmed: bool = False
    # The gain in dB the last second was drawn at.
    gain: float | None = None
    # Made once someone asks for what it computes.
    features: FeatureExtractor | None = None

    def playhead(self) -> float:
        """Return where the anchor says the audible playhead is now, in media seconds."""
        return (server_now_us() - self.anchor_us) / 1_000_000 * self.speed

    def media_to_clock_us(self, media_seconds: float) -> int:
        """Return the clock time at which a media position becomes audible."""
        return self.anchor_us + int(media_seconds / self.speed * 1_000_000)


@dataclasses.dataclass(eq=False)
class Subscriber:
    """One party that watches a player."""

    types: frozenset[VisualizerType]
    callback: Callable[[VisualizerMessage], None]

    def wants(self, message: VisualizerMessage) -> bool:
        """Return whether a message is for this subscriber."""
        if isinstance(message, VisualizerReset):
            return True
        if isinstance(message, VisualizerColors):
            return VisualizerType.COLOR in self.types
        if isinstance(message, VisualizerTrack):
            return VisualizerType.TRACK in self.types
        return message.type in self.types


class Tap:
    """One reader of a player's audio, shared by everyone who watches that player."""

    def __init__(self, player_id: str) -> None:
        """
        Initialize the tap.

        :param player_id: The player whose audio this tap follows.
        """
        self.player_id = player_id
        self.subscribers: list[Subscriber] = []
        # All beats of the track. A subscriber that joins mid-track gets the ones that
        # are still ahead, and so does everyone when the timeline moves.
        self.beats: list[VisualizerFrame] = []
        # What is known of the whole track, handed out again in the same cases.
        self.track: VisualizerTrack | None = None
        # Audio read ahead with its chunk number, held as mono 16 bit PCM until
        # within LEAD_SECONDS of audible.
        self.held: deque[tuple[int, bytes]] = deque()
        # Released frames from RING_PAST_SECONDS ago through the release lead,
        # replayed to a subscriber that joins mid-track and when the timeline moves.
        self.ring: deque[VisualizerFrame] = deque()
        # What started the current timeline, None while nothing plays.
        self.timeline: VisualizerReset | None = None
        # Latest palette, replayed to subscribers that join mid-track.
        self.colors: VisualizerColors | None = None
        # Analysis already fetched for the current item, so a re-anchor
        # (a seek) rebuilds the schedule without querying again. Positive only:
        # a cached miss would suppress analysis that lands late in the track.
        self.analysis: tuple[str, AudioAnalysisData] | None = None
        self.task: asyncio.Task[None] | None = None
        self.analysis_task: asyncio.Task[None] | None = None

    def backlog(self) -> list[VisualizerMessage]:
        """Return what a subscriber that joins now has missed and still needs."""
        messages = self.scheduled()
        if self.colors is not None:
            messages.append(self.colors)
        return messages

    def scheduled(self) -> list[VisualizerMessage]:
        """Return the current timeline with all on it that a subscriber can still use."""
        now_us = server_now_us()
        oldest_us = now_us - int(BACKLOG_PAST_SECONDS * 1_000_000)
        messages: list[VisualizerMessage] = [self.timeline] if self.timeline else []
        if self.track is not None:
            messages.append(self.track)
        messages += [frame for frame in self.ring if frame.timestamp_us >= oldest_us]
        messages += [beat for beat in self.beats if beat.timestamp_us > now_us]
        return messages

    def deliver(self, subscriber: Subscriber, message: VisualizerMessage) -> None:
        """Hand a message to one subscriber, if it is still there and asked for it."""
        if subscriber in self.subscribers and subscriber.wants(message):
            subscriber.callback(message)

    def fan_out(self, message: VisualizerMessage) -> None:
        """Hand a message to every subscriber that asked for it."""
        for subscriber in tuple(self.subscribers):
            self.deliver(subscriber, message)

    def release(self, frames: list[VisualizerFrame]) -> None:
        """
        Hand out frames that are due, and keep them for subscribers that join later.

        :param frames: The frames, in the order they are heard.
        """
        self.ring.extend(frames)
        now_us = server_now_us()
        kept_from_us = now_us - int(RING_PAST_SECONDS * 1_000_000)
        # keep the ring to what an attaching viewer can use
        while self.ring and self.ring[0].timestamp_us < kept_from_us:
            self.ring.popleft()
        usable_from_us = now_us - int(BACKLOG_PAST_SECONDS * 1_000_000)
        for frame in frames:
            if frame.timestamp_us >= usable_from_us:
                self.fan_out(frame)

    def move(self, offset_us: int) -> None:
        """
        Hand out again what is scheduled, for a timeline that moved on the clock.

        :param offset_us: How much later everything is heard than it was scheduled for.
        """
        self.ring = deque(_moved(frame, offset_us) for frame in self.ring)
        self.beats = [_moved(beat, offset_us) for beat in self.beats]
        if self.track is not None and self.track.start_us is not None:
            self.track = dataclasses.replace(self.track, start_us=self.track.start_us + offset_us)
        for message in self.scheduled():
            self.fan_out(message)

    def reset(self, message: VisualizerReset) -> None:
        """Drop everything scheduled from a timeline that no longer applies."""
        # a hydration still in flight would land beats for that dead timeline
        if self.analysis_task is not None:
            self.analysis_task.cancel()
            self.analysis_task = None
        self.ring.clear()
        self.beats.clear()
        self.track = None
        self.held.clear()
        self.timeline = message if message.playing else None
        self.fan_out(message)


class VisualizerSource:
    """The one source of visualizer data, which reads a player's audio while someone watches it."""

    def __init__(self, mass: MusicAssistant, logger: logging.Logger) -> None:
        """
        Initialize the source.

        :param mass: The MusicAssistant instance.
        :param logger: Logger of the streams controller this source belongs to.
        """
        self.mass = mass
        self.logger = logger.getChild("visualizer")
        # One shared tap per player that is watched.
        self._taps: dict[str, Tap] = {}

    def subscribe(
        self,
        player_id: str,
        types: Collection[VisualizerType],
        callback: Callable[[VisualizerMessage], None],
    ) -> Callable[[], None]:
        """
        Watch what a player plays, until the returned function is called.

        The callback runs on the event loop. It gets the frames of the given types about
        LEAD_SECONDS before their audio is heard (beats: all that the track still has), and a
        VisualizerReset when those it got no longer apply. When something plays already, it gets
        what is still ahead before this returns. A callback that raises gets nothing more.

        :param player_id: The player to watch, which does not have to play.
        :param types: What to watch.
        :param callback: Called with each message.
        """
        if (tap := self._taps.get(player_id)) is None:
            tap = self._taps[player_id] = Tap(player_id)
            # everyone who watches the player shares this task, so it runs as none of them
            with system_auth_context():
                tap.task = self.mass.create_task(self._run(tap))
            self.logger.debug("Visualizer tap following %s", player_id)

        def unsubscribe() -> None:
            if subscriber not in tap.subscribers:
                return
            tap.subscribers.remove(subscriber)
            if not tap.subscribers:
                self._stop(tap)

        def guarded(message: VisualizerMessage) -> None:
            # an error in one subscriber must not end the tap for the others
            try:
                callback(message)
            except Exception:
                self.logger.exception("A visualizer of %s failed, so it is dropped", player_id)
                unsubscribe()

        subscriber = Subscriber(frozenset(types), guarded)
        backlog = tap.backlog()
        tap.subscribers.append(subscriber)
        for message in backlog:
            tap.deliver(subscriber, message)
        return unsubscribe

    def _stop(self, tap: Tap) -> None:
        """Forget a tap that nobody watches any more, with its reader and what works for it."""
        del self._taps[tap.player_id]
        for task in (tap.task, tap.analysis_task):
            if task is not None:
                task.cancel()
        tap.task = None
        tap.analysis_task = None
        self.logger.debug("Visualizer tap for %s removed", tap.player_id)

    async def _run(self, tap: Tap) -> None:
        """Read the player's audio for as long as the tap lives, making frames of it."""
        cursor: TrackCursor | None = None
        while True:
            try:
                cursor = await self._read_once(tap, cursor)
            except Exception as err:  # noqa: BLE001 - see the comment below
                # a source that failed mid-track is a playback problem, not a
                # reason for this tap to stop following the player
                self.logger.debug("Tap for %s could not read: %s", tap.player_id, err)
                cursor = None
                await asyncio.sleep(IDLE_POLL_SECONDS)

    async def _read_once(self, tap: Tap, cursor: TrackCursor | None) -> TrackCursor | None:
        """
        Advance a tap by at most one buffer chunk.

        :param tap: The tap being fed.
        :param cursor: The cursor from the previous pass, if it still has one.
        :return: The cursor to carry into the next pass, or None to start over.
        """
        source = self._playing_source(tap.player_id)
        if source is None:
            if cursor is not None:
                tap.reset(VisualizerReset(playing=False, sample_rate=None))
            await asyncio.sleep(IDLE_POLL_SECONDS)
            return None
        queue, item, buffer = source
        self._sync_color(tap)
        cursor = self._align(
            tap,
            cursor,
            item,
            queue.corrected_elapsed_time,
            buffer,
            queue.playback_speed,
            self.mass.player_queues.reported_position(queue.queue_id),
        )
        # the next held second can be due already
        wait = 0 if await self._render_due(tap, cursor, item) else IDLE_POLL_SECONDS
        if len(tap.held) >= HELD_SECONDS:
            await asyncio.sleep(wait)
            return cursor
        # Read everything the buffer has as soon as it is there: players fetch in
        # gulps, so the eviction edge jumps, and a live stream keeps next to nothing
        # of what it handed out. The wait is bounded, as a seek, new colors and the
        # frames that come due do not wait for more audio.
        reading = asyncio.timeout(wait)
        try:
            async with reading:
                pcm = await buffer.read_chunk_for_analysis(cursor.next_chunk)
        except Exception as err:  # noqa: BLE001
            # nothing to read for now: the audio is still to come, the source ended or
            # failed while its audio plays on, or the retained window moved past us
            # (_align catches up next pass)
            if reading.expired():
                return cursor
            if not isinstance(err, (AudioBufferEOF, AudioBufferDiscarded)):
                self.logger.debug("Tap for %s could not read: %r", tap.player_id, err)
            await asyncio.sleep(wait)
            return cursor
        audio = await asyncio.to_thread(pcm_to_visualizer_audio, pcm, buffer.pcm_format)
        tap.held.append((cursor.next_chunk, audio))
        cursor.next_chunk += 1
        return cursor

    def _playing_source(self, player_id: str) -> tuple[PlayerQueue, QueueItem, AudioBuffer] | None:
        """Return the queue, item and PCM buffer of what a player is playing right now."""
        queue = self.mass.player_queues.get_active_queue(player_id)
        if queue is None or queue.state != PlaybackState.PLAYING:
            return None
        item = queue.current_item
        if item is None or item.streamdetails is None:
            return None
        # An external source (a provider streaming straight to the device) has
        # no buffer here, so there is no audio for us to read.
        buffer = cast("AudioBuffer | None", item.streamdetails.buffer)
        if buffer is None:
            return None
        return queue, item, buffer

    def _align(
        self,
        tap: Tap,
        cursor: TrackCursor | None,
        item: QueueItem,
        position: float,
        buffer: AudioBuffer,
        speed: float = 1.0,
        reported: ReportedPosition | None = None,
    ) -> TrackCursor:
        """
        Return a cursor whose timeline still matches what the player is playing.

        A new track, a seek, a resume or a speed change re-anchors the media
        timeline to the server's clock. Falling behind the buffer's retained
        window does not: the cursor catches up on the same timeline. A player that
        is a bit off it moves the timeline, with all that is scheduled on it.

        :param tap: The tap being fed.
        :param cursor: The cursor in use, if the tap already has one.
        :param item: The queue item now playing.
        :param position: Position the queue has for it, in seconds.
        :param buffer: The item's PCM buffer.
        :param speed: Playback speed the queue plays the item at.
        :param reported: Position the player itself reports for it, if it does.
        """
        oldest = buffer.first_readable_chunk
        sample_rate = visualizer_sample_rate(buffer.pcm_format.sample_rate)
        # Chunk N is second N of an item, except of a live stream. That has no start, so the
        # position of its player counts from where its reader joined the buffer.
        live_start = (buffer, buffer.reader_start) if buffer.is_live_stream else None
        counted_from = live_start[1] if live_start else 0
        jump = RESYNC_THRESHOLD_SECONDS * speed
        if reported is not None and abs(reported.position - position) > jump:
            # the player still reports from before a seek or a skip
            reported = None
        playhead = (position if reported is None else reported.position) + counted_from
        if (
            cursor is not None
            and cursor.item_id == item.queue_item_id
            and cursor.live_start == live_start
            and cursor.sample_rate == sample_rate
            and cursor.speed == speed
            and abs(cursor.playhead() - playhead) <= jump
        ):
            # eviction may have overtaken us; same timeline, so just catch up
            cursor.next_chunk = max(cursor.next_chunk, oldest)
            self._keep_in_step(tap, cursor, playhead, reported)
            return cursor
        # what the queue puts in the past can still be to come: it counts from the moment
        # the player was asked to play
        reach = jump if reported is None else 0.0
        start_chunk = max(int(max(0.0, playhead - reach)), oldest)
        cursor = TrackCursor(
            item_id=item.queue_item_id,
            anchor_us=server_now_us() - int(playhead / speed * 1_000_000),
            next_chunk=start_chunk,
            sample_rate=sample_rate,
            speed=speed,
            live_start=live_start,
            confirmed=reported is not None,
        )
        tap.reset(VisualizerReset(playing=True, sample_rate=sample_rate))
        self._schedule_analysis(tap, item, cursor)
        return cursor

    def _keep_in_step(
        self, tap: Tap, cursor: TrackCursor, playhead: float, reported: ReportedPosition | None
    ) -> None:
        """
        Move the timeline of a cursor when the player turns out to be elsewhere on it.

        :param tap: The tap being fed.
        :param cursor: The cursor in use.
        :param playhead: Where the player is, in media seconds.
        :param reported: The position of the player itself that the playhead is from, None when
            it is only from its queue.
        """
        if reported is None and cursor.confirmed:
            # the queue counts from the moment the player was asked to play, so it knows less
            return
        ahead = (cursor.playhead() - playhead) / cursor.speed
        tolerance = IN_STEP_SECONDS
        if reported is not None and cursor.confirmed:
            # from the second report on, only as far as it proves the timeline wrong
            margin = reported.margin / cursor.speed
            ahead -= max(-margin, min(margin, ahead))
            tolerance = REPORT_DELAY_SECONDS
        cursor.confirmed = reported is not None
        if -IN_STEP_SECONDS <= ahead <= tolerance:
            return
        self.logger.debug("Moving the timeline of %s by %.2f seconds", tap.player_id, ahead)
        offset_us = round(ahead * 1_000_000)
        cursor.anchor_us += offset_us
        tap.move(offset_us)

    async def _render_due(self, tap: Tap, cursor: TrackCursor, item: QueueItem) -> bool:
        """
        Turn the next held second into frames and hand them out, once all of it is due.

        :param tap: The tap whose audio is due.
        :param cursor: The cursor on the timeline of that audio.
        :param item: The queue item that audio is from.
        :return: Whether there was one.
        """
        if not tap.held:
            return False
        chunk, audio = tap.held[0]
        if cursor.media_to_clock_us(chunk + 1) > server_now_us() + int(LEAD_SECONDS * 1_000_000):
            return False
        tap.held.popleft()
        cursor.gain = await self._drawing_gain(item, cursor.gain)
        with_features = any(subscriber.types & FEATURE_TYPES for subscriber in tap.subscribers)
        # in a thread: on a slow machine this takes long enough to be heard in playback
        frames = await asyncio.to_thread(
            self._render_second, cursor, chunk, audio, with_features, cursor.gain
        )
        tap.release(frames)
        return True

    async def _drawing_gain(self, item: QueueItem, last_gain: float | None) -> float:
        """
        Return the gain in dB that brings the next second of an item to the level it is drawn at.

        :param item: The queue item now playing.
        :param last_gain: The gain of the second before it, None for the first one of a timeline.
        """
        streamdetails = item.streamdetails
        assert streamdetails is not None  # for type checking
        loudness = await self.mass.streams.audio.get_source_loudness(streamdetails)
        gain = 0.0 if loudness is None else DRAWING_LOUDNESS - loudness
        if last_gain is None:
            return gain
        return max(last_gain - GAIN_STEP_DB, min(last_gain + GAIN_STEP_DB, gain))

    def _render_second(
        self, cursor: TrackCursor, chunk: int, audio: bytes, with_features: bool, gain: float = 0.0
    ) -> list[VisualizerFrame]:
        """
        Turn one second of audio into frames, in the order they are heard.

        :param cursor: The cursor on the timeline of the audio.
        :param chunk: The number of the buffer chunk the audio is from.
        :param audio: The audio, as pcm_to_visualizer_audio returns it.
        :param with_features: Whether to make frames of the spectrum, loudness and onsets too.
        :param gain: The gain in dB the audio is drawn at.
        """
        import numpy as np  # noqa: PLC0415

        audio = apply_gain(audio, gain)
        sample_rate = cursor.sample_rate
        carried = len(cursor.carry) / SAMPLE_BYTES / sample_rate
        if abs(cursor.carry_media + carried - chunk) > 0.001:
            # the leftover belongs to audio we are no longer continuing from
            cursor.carry = b""
            cursor.carry_media = float(chunk)
        samples = np.frombuffer(cursor.carry + audio, dtype="<i2")
        waveform = np.rint(samples / 32767.0 * 127.0 + 128.0).astype(np.uint8).tobytes()
        frames: list[VisualizerFrame] = []
        offset = 0
        while len(waveform) - offset >= WAVE_SAMPLES:
            window = waveform[offset : offset + WAVE_SAMPLES]
            offset += WAVE_SAMPLES
            # stamped at the end of the window, the instant it finishes sounding
            timestamp_us = cursor.media_to_clock_us(cursor.carry_media + offset / sample_rate)
            frames.append(VisualizerFrame(VisualizerType.WAVEFORM, timestamp_us, window))
        cursor.carry = samples[offset:].tobytes()
        cursor.carry_media += offset / sample_rate
        if not with_features or not features_available():
            return frames
        if cursor.features is None:
            cursor.features = FeatureExtractor(sample_rate)
        # in media time, as it starts over when the timestamps and the samples do not
        # advance together, which at another speed they do not on the clock
        frames += [
            VisualizerFrame(kind, cursor.media_to_clock_us(media_us / 1_000_000), data)
            for kind, media_us, data in cursor.features.process(audio, chunk * 1_000_000)
        ]
        frames.sort(key=lambda frame: frame.timestamp_us)
        return frames

    def _sync_color(self, tap: Tap) -> None:
        """Fan out the track palette whenever it changes (once per track, in practice)."""
        player = self.mass.players.get_player(tap.player_id)
        media = player.current_media if player is not None else None
        colors = VisualizerColors(palette_payload(media.palette if media is not None else None))
        if colors != tap.colors:
            tap.colors = colors
            tap.fan_out(colors)

    def _schedule_analysis(self, tap: Tap, item: QueueItem, cursor: TrackCursor) -> None:
        """
        (Re)build what a tap has of the analysis of a track, on a new timeline.

        A re-anchor of an item whose analysis is already cached (a seek)
        rebuilds it in place, without a task or a new query.

        :param tap: The tap to fan it out to.
        :param item: The queue item now playing.
        :param cursor: The cursor on the timeline of that item.
        """
        if tap.analysis is not None and tap.analysis[0] == item.queue_item_id:
            self._fan_out_analysis(tap, item, tap.analysis[1], cursor)
            return
        # until it is there nothing is known, and what was of the last track ends here
        self._fan_out_analysis(tap, item, AudioAnalysisData(), cursor)
        tap.analysis_task = self.mass.create_task(
            self._hydrate_analysis(tap, item, cursor),
            task_id=f"visualizer_analysis_{tap.player_id}",
            abort_existing=True,
        )

    async def _hydrate_analysis(self, tap: Tap, item: QueueItem, cursor: TrackCursor) -> None:
        """Wait for the analysis of a track, as long as it plays, and fan it out."""
        streamdetails = item.streamdetails
        if streamdetails is None:
            return
        # smart_fades is the only AA provider that produces beats, and it only takes tracks.
        # Without it, or for anything else, no amount of waiting will turn any up.
        if (
            streamdetails.media_type is not MediaType.TRACK
            or not self.mass.streams.audio_analysis.smart_fades_provider_available
        ):
            return
        # the next timeline cancels this, but there is none once the last subscriber is gone
        while tap.subscribers:
            analysis = await self.mass.streams.audio_analysis.get_audio_analysis(
                streamdetails.item_id,
                streamdetails.provider,
                media_type=streamdetails.media_type,
                priority=(SMART_FADES_ANALYSIS_DOMAIN,),
            )
            if analysis is not None:
                tap.analysis = (item.queue_item_id, analysis)
                self._fan_out_analysis(tap, item, analysis, cursor)
                return
            await asyncio.sleep(ANALYSIS_RETRY_SECONDS)

    def _fan_out_analysis(
        self, tap: Tap, item: QueueItem, analysis: AudioAnalysisData, cursor: TrackCursor
    ) -> None:
        """
        Fan out what is known of a track, and its beats that are still ahead.

        :param tap: The tap to fan it out to.
        :param item: The queue item now playing.
        :param analysis: The analysis of that item, empty while there is none.
        :param cursor: The cursor on the timeline of that item.
        """
        tap.track = _track_info(item, analysis, cursor)
        tap.fan_out(tap.track)
        beats = analysis.beats or ()
        downbeats = {float(value) for value in analysis.downbeats or ()}
        now_us = server_now_us()
        scheduled = 0
        for beat in beats:
            timestamp_us = cursor.media_to_clock_us(float(beat))
            flags = b"\x01" if float(beat) in downbeats else b"\x00"
            frame = VisualizerFrame(VisualizerType.BEAT, timestamp_us, flags)
            tap.beats.append(frame)
            if timestamp_us > now_us:
                tap.fan_out(frame)
                scheduled += 1
        if beats:
            self.logger.debug("Scheduled %s of %s beat(s)", scheduled, len(beats))


def _moved(frame: VisualizerFrame, offset_us: int) -> VisualizerFrame:
    """Return a frame that is heard a number of microseconds later."""
    return dataclasses.replace(frame, timestamp_us=frame.timestamp_us + offset_us)


def _track_info(
    item: QueueItem, analysis: AudioAnalysisData, cursor: TrackCursor
) -> VisualizerTrack:
    """
    Return what is known of the whole item that plays.

    :param item: The queue item now playing.
    :param analysis: The analysis of that item, empty while there is none.
    :param cursor: The cursor on the timeline of that item.
    """
    if cursor.live_start is not None:
        return VisualizerTrack()

    def steps(curve: list[float] | None) -> bytes | None:
        return bytes(round(value * 255) for value in curve) if curve else None

    duration = analysis.duration or item.duration
    return VisualizerTrack(
        start_us=cursor.anchor_us,
        duration=duration / cursor.speed if duration else None,
        bpm=analysis.bpm,
        beats_per_bar=analysis.beats_per_bar,
        key=analysis.key,
        mode=analysis.mode,
        energy=steps(analysis.rms_energy),
        bass=steps(analysis.band_rms_low),
        vocals=steps(analysis.vocal_activity),
    )


def _rate_divider(sample_rate: int) -> int:
    """Return the whole factor that brings a sample rate down to at most MAX_SAMPLE_RATE."""
    return -(-sample_rate // MAX_SAMPLE_RATE)
