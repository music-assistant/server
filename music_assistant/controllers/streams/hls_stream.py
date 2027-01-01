"""
A track, podcast episode or audiobook served to a player as an HLS stream.

Some players take FLAC, or Dolby Digital Plus (E-AC-3) for music in 5.1, as an HLS playlist
of segments in fragmented MP4. They learn the length of the item from the playlist, and
pause, resume and seek by asking for a segment.
The segments are cut from an encode that runs as long as a player asks for one segment
after the other, and the last few are kept in memory for a player that asks one again. A
track that is mixed with its neighbours is cut from its `MixedTrack`, as a file is.
"""

from __future__ import annotations

import asyncio
import logging
import struct
import time
from collections import deque
from copy import copy
from typing import TYPE_CHECKING, Final
from urllib.parse import urlencode, urlparse

from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams.constants import (
    ALLOWANCE_RATE,
    LEAD_CAP_SECONDS,
    RUN_IN_SECONDS,
)
from music_assistant.helpers.ffmpeg import DOLBY_DIGITAL_CODECS, get_ffmpeg_stream

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Coroutine, Iterator
    from typing import Any

    from music_assistant.controllers.streams.mixed_track import MixedTrack
    from music_assistant.controllers.streams.passthrough import PassthroughFile

# The codecs an HLS stream can have.
HLS_CODECS: Final = (ContentType.FLAC, *DOLBY_DIGITAL_CODECS)

# The names of the parts of an HLS stream, under the url of the item.
PLAYLIST_NAME: Final[str] = "index.m3u8"
# the playlist with the segments, of a stream whose own playlist is a multivariant one
MEDIA_PLAYLIST_NAME: Final[str] = "media.m3u8"
INIT_SEGMENT_NAME: Final[str] = "init.mp4"
SEGMENT_SUFFIX: Final[str] = ".m4s"
# the query by which the init segment and the segments of a stream name the position it starts at
START_QUERY: Final[str] = "start"
# the query by which the playlist url of an item names the round of a repeat it plays in, 0 for
# the first play of the item in its load
ROUND_QUERY: Final[str] = "round"

# Seconds of audio in a segment. A FLAC frame is a tenth of a second, so a segment is a whole
# number of frames, and a fragment of the encode. A segment is answered once all of its audio
# is encoded, and a Sonos speaker gives up on a segment after about 10 seconds. A source that
# hands its audio over at playback pace takes as long as a segment lasts to deliver it, and a
# new encode of such a source makes two segments before it answers the first (see
# `HlsStream.segment`), so its stream has short segments. So has that of a player that can not
# hold two long ones (see `PlayerProtocol.needs_short_hls_segments`).
SEGMENT_SECONDS: Final[int] = 10
SHORT_SEGMENT_SECONDS: Final[int] = 2
_FLAC_FRAMES_PER_SECOND: Final[int] = 10
# A Dolby Digital frame is 1536 samples, and a segment has to be a whole number of frames. A
# Dolby Digital stream is 48 kHz, where 8 and 4 seconds are (250 and 125 frames), and 10 and 2
# are not.
DOLBY_DIGITAL_SEGMENT_SECONDS: Final[int] = 8
DOLBY_DIGITAL_SHORT_SEGMENT_SECONDS: Final[int] = 4

# Seconds of audio kept in memory as the last segments made, for a player that asks for the
# one it plays again (when it resumes, or a new leader of a group takes over). An encode of a
# source that is read ahead can also run on this far to a segment a player asks for ahead.
KEPT_SECONDS: Final[int] = 30

# Seconds between two looks at whether a player still waits for a segment that is held.
_HOLD_CHECK_INTERVAL: Final[float] = 0.5

# Seconds a segment may wait for its audio before a debug line tells. That is half of the 10
# seconds a Sonos speaker waits for a segment: a segment that waits longer leaves the speaker
# little time to fetch it. A seek past what a source at playback pace delivered waits about this
# long by design, as the source opens there and the new encode makes two segments first.
_SLOW_SEGMENT_SECONDS: Final[float] = 5

# Seconds an encode waits for a request of the next segment before it ends. A player that
# plays asks for one every segment; one that pauses asks for nothing, and gets a new encode
# when it resumes, as it does for a file.
RUN_IDLE_TIMEOUT: Final[int] = 30

# Samples of silence in the fragment that stands in for a listed segment past the end of the
# audio. A player that gets an error for such a segment cuts off the end of the track. A Dolby
# Digital stream has one frame there (see `end_fragment_samples`).
END_FRAGMENT_SAMPLES: Final[int] = 64

# The flags of a tfhd box with a default sample duration, and of a trun box whose samples each
# have a duration of their own.
_TFHD_DEFAULT_DURATION: Final[int] = 0x08
_TRUN_SAMPLE_DURATION: Final[int] = 0x100


def patch_fragment(fragment: bytes, sequence_number: int, decode_time: int) -> bytes:
    """
    Return a fragment of fragmented MP4 moved to its place in a stream.

    :param fragment: A moof box with its mdat box.
    :param sequence_number: The sequence number of the fragment, 1 for the first.
    :param decode_time: The time of its first sample, in samples since the start of the stream.
    """
    data = bytearray(fragment)
    for box_type, offset, size in _boxes(data):
        if box_type != b"moof":
            continue
        for child_type, child, child_size in _boxes(data, offset + 8, offset + size):
            if child_type == b"mfhd":
                struct.pack_into(">I", data, child + 12, sequence_number)
            elif child_type == b"traf":
                for leaf_type, leaf, _ in _boxes(data, child + 8, child + child_size):
                    if leaf_type != b"tfdt":
                        continue
                    # version 1 holds the time in 64 bits
                    if data[leaf + 8] == 1:
                        struct.pack_into(">Q", data, leaf + 12, decode_time)
                    else:
                        struct.pack_into(">I", data, leaf + 12, decode_time)
    return bytes(data)


def fragment_samples(fragment: bytes) -> int:
    """
    Return how many samples a fragment of fragmented MP4 holds, per channel.

    :param fragment: A moof box with its mdat box.
    """
    samples = 0
    for box_type, offset, size in _boxes(fragment):
        if box_type != b"moof":
            continue
        for child_type, child, child_size in _boxes(fragment, offset + 8, offset + size):
            if child_type != b"traf":
                continue
            default_duration = 0
            for leaf_type, leaf, _ in _boxes(fragment, child + 8, child + child_size):
                flags = int.from_bytes(fragment[leaf + 9 : leaf + 12])
                if leaf_type == b"tfhd" and flags & _TFHD_DEFAULT_DURATION:
                    # behind the track id: a base data offset and a sample description index,
                    # each when its flag is set
                    at = leaf + 16 + 8 * bool(flags & 0x01) + 4 * bool(flags & 0x02)
                    default_duration = struct.unpack_from(">I", fragment, at)[0]
                elif leaf_type == b"trun":
                    samples += _trun_samples(fragment, leaf, flags, default_duration)
    return samples


def is_hls_url(stream_url: str) -> bool:
    """
    Return whether a stream url is the playlist of an HLS stream.

    :param stream_url: A url from `StreamsController.resolve_stream_url`.
    """
    return urlparse(stream_url).path.endswith(f"/{PLAYLIST_NAME}")


def stream_url_codec(stream_url: str) -> ContentType:
    """
    Return the codec a stream url names, also when it is the playlist of an HLS stream.

    :param stream_url: A url from `StreamsController.resolve_stream_url`.
    """
    path = urlparse(stream_url).path.removesuffix(f"/{PLAYLIST_NAME}")
    return ContentType.try_parse(path.rsplit(".", 1)[-1])


def segment_seconds_of(codec: ContentType, short: bool = False) -> int:
    """
    Return the seconds of audio in a segment of an HLS stream with its length.

    :param codec: The codec of the stream.
    :param short: Whether the stream has short segments.
    """
    if codec in DOLBY_DIGITAL_CODECS:
        return DOLBY_DIGITAL_SHORT_SEGMENT_SECONDS if short else DOLBY_DIGITAL_SEGMENT_SECONDS
    return SHORT_SEGMENT_SECONDS if short else SEGMENT_SECONDS


def end_fragment_samples(codec: ContentType) -> int:
    """
    Return the samples of silence in the fragment for a listed segment past the end of the audio.

    :param codec: The codec of the stream.
    """
    if dolby_digital := DOLBY_DIGITAL_CODECS.get(codec):
        # the codec has no shorter frame
        return dolby_digital.frame_samples
    return END_FRAGMENT_SAMPLES


def encode_format_of(output_format: AudioFormat) -> AudioFormat:
    """
    Return the format an encode of an HLS stream is asked for: its codec in fragmented MP4.

    :param output_format: The format of the stream, in one of the `HLS_CODECS`.
    """
    encode_format = copy(output_format)
    encode_format.content_type = ContentType.MP4
    encode_format.codec_type = output_format.content_type
    return encode_format


def encoder_args(output_format: AudioFormat, segment_seconds: int) -> list[str]:
    """
    Return the encoder arguments that cut an encode into the segments of an HLS stream.

    :param output_format: The format of the stream.
    :param segment_seconds: Seconds of audio in a segment.
    """
    args = ["-frag_duration", str(segment_seconds * 1_000_000)]
    if output_format.content_type == ContentType.FLAC:
        return ["-frame_size", str(output_format.sample_rate // _FLAC_FRAMES_PER_SECOND), *args]
    return args


async def encode_silence(output_format: AudioFormat) -> tuple[bytes, bytes]:
    """
    Return the init segment of an HLS stream in a format, and a fragment of a short silence.

    The init segment only depends on the format, so every encode of the stream has the same.

    :param output_format: The format of the stream.
    """
    codec = output_format.content_type
    pcm_format = AudioFormat(
        content_type=ContentType.from_bit_depth(output_format.bit_depth),
        sample_rate=output_format.sample_rate,
        bit_depth=output_format.bit_depth,
        channels=output_format.channels,
    )

    async def _silence() -> AsyncGenerator[bytes]:
        yield bytes(end_fragment_samples(codec) * pcm_format.channels * pcm_format.bit_depth // 8)

    splitter = Mp4Splitter()
    fragments: list[bytes] = []
    async for chunk in get_ffmpeg_stream(
        audio_input=_silence(),
        input_format=pcm_format,
        output_format=encode_format_of(output_format),
        extra_output_args=encoder_args(output_format, segment_seconds_of(codec)),
    ):
        fragments += splitter.feed(chunk)
    return bytes(splitter.init), fragments[0]


class Mp4Splitter:
    """Cuts fragmented MP4 that comes in chunks into its init segment and its fragments."""

    def __init__(self) -> None:
        """Initialize instance."""
        self._data = bytearray()
        # the ftyp and moov boxes in front of the fragments, complete once the moov came in
        self.init = bytearray()
        self.init_complete = False
        self._moof: bytes | None = None

    def feed(self, chunk: bytes) -> list[bytes]:
        """
        Take the next chunk, and return the fragments that are complete with it.

        :param chunk: The next bytes of the encode.
        """
        self._data += chunk
        fragments: list[bytes] = []
        consumed = 0
        for box_type, offset, size in _boxes(self._data):
            consumed = offset + size
            box = bytes(self._data[offset:consumed])
            if box_type in (b"ftyp", b"moov"):
                self.init += box
                self.init_complete = box_type == b"moov"
            elif box_type == b"moof":
                self._moof = box
            elif box_type == b"mdat" and self._moof is not None:
                fragments.append(self._moof + box)
                self._moof = None
        del self._data[:consumed]
        return fragments


class HlsStream:
    """
    One queue item as the HLS stream a player fetches.

    Its formats, its declared length and the length of its segments are fixed when it is made,
    so every segment a player asks for is cut from the same stream.
    """

    def __init__(
        self,
        pcm_format: AudioFormat,
        output_format: AudioFormat,
        frames: int,
        head_start: int,
        source_read_out: Callable[[], bool],
        name: str,
        logger: logging.Logger,
        short_segments: bool = False,
        realtime: bool = False,
        start_position: int = 0,
    ) -> None:
        """
        Initialize the stream, on the first request for it.

        :param pcm_format: PCM format the audio is read in.
        :param output_format: The format of the stream.
        :param frames: Length of the audio the stream declares, in frames.
        :param head_start: Seconds of audio the stream may send ahead at the first request for
            a segment, the start of its allowance (see `ALLOWANCE_RATE`).
        :param source_read_out: Reports whether the source of the item was read to its end.
        :param name: Name of the item, for the log.
        :param logger: Logger for a segment that waits long for its audio.
        :param short_segments: Whether the player needs short segments, whatever the source.
        :param realtime: Whether the source of the item hands its audio over at playback
            pace. The stream then has short segments, a request never waits for an encode to
            make the segments before its own, and a new encode answers its first segment once
            it made the one after it as well.
        :param start_position: The position in the item the stream starts at, in seconds.
        """
        self.pcm_format = pcm_format
        self.output_format = output_format
        self.start_position = start_position
        self.encode_format = encode_format_of(output_format)
        self.frames = frames
        self.segment_seconds = segment_seconds_of(
            output_format.content_type, short=realtime or short_segments
        )
        self.segment_frames = output_format.sample_rate * self.segment_seconds
        self.segment_count = max(-(-frames // self.segment_frames), 1)
        self._kept_segments = KEPT_SECONDS // self.segment_seconds
        # how many segments, from its next one on, the encode that runs makes for a request. An
        # encode of a source at playback pace would keep a player waiting as long as the audio
        # in between lasts, so a request for any but its next segment starts a new encode there.
        self._run_reach = 1 if realtime else self._kept_segments
        # whether a new encode makes the segment after the one asked before it answers: a player
        # that starts in the middle of a segment holds only the rest of it, from a source at
        # playback pace the next segment comes a whole segment later, and a Sonos speaker does
        # not wait for it but plays on by its own clock
        self._segment_in_hand = realtime
        # the stream it is cut from, for a track that is mixed with its neighbours
        self.mix: MixedTrack | None = None
        # the file it is copied from, for a track that is passed through
        self.passthrough: PassthroughFile | None = None
        # whether the item after such a track was made ready
        self.next_item_prepared = False
        # the first listed segment past the end of the audio, once the audio ended before
        # the declared length, and the frame the audio ended at
        self.audio_end: int | None = None
        self._audio_end_frame = 0
        self._source_read_out = source_read_out
        self._name = name
        self._logger = logger
        self._head_start = head_start
        self._kept: dict[int, bytes] = {}
        self._run: _EncodeRun | None = None
        # one request makes segments at a time
        self._lock = asyncio.Lock()
        self._silence: tuple[bytes, bytes] | None = None
        self._silence_lock = asyncio.Lock()
        # the pacing: the first request for a segment, the segments sent with the moment their
        # allowance lets them go, the segment asked for last and where the player started to
        # play the segments it asks for now
        self._first_request: float | None = None
        self._sent: dict[int, float] = {}
        self._last_asked = -1
        self._play_start_segment = 0
        self._play_started = 0.0
        self._requests = 0
        self._idle: asyncio.TimerHandle | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    @property
    def in_use(self) -> bool:
        """Return whether an encode of the stream runs, or a player waits for a segment."""
        return self._requests > 0 or self._run is not None

    def playlist(self) -> str:
        """Return the playlist of the stream, which lists the segments of its declared length."""
        rate = self.output_format.sample_rate
        # the parts of a stream that starts further in name that start: the next play of an
        # item that repeats itself can have a stream of its own while the player reads this one
        query = f"?{START_QUERY}={self.start_position}" if self.start_position else ""
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:7",
            f"#EXT-X-TARGETDURATION:{self.segment_seconds}",
            "#EXT-X-MEDIA-SEQUENCE:0",
            "#EXT-X-PLAYLIST-TYPE:VOD",
            "#EXT-X-INDEPENDENT-SEGMENTS",
            f'#EXT-X-MAP:URI="{INIT_SEGMENT_NAME}{query}"',
        ]
        for index in range(self.segment_count):
            frames = min(self.segment_frames, self.frames - index * self.segment_frames)
            lines += [f"#EXTINF:{frames / rate:.6f},", f"{index}{SEGMENT_SUFFIX}{query}"]
        lines.append("#EXT-X-ENDLIST")
        return "\n".join(lines) + "\n"

    def multivariant_playlist(self, repeat_round: str | None) -> str:
        """
        Return the playlist that tells the format of a passed through stream.

        It names one other playlist, `MEDIA_PLAYLIST_NAME`, which is that of `playlist`.

        :param repeat_round: The round the url of the request names (see `ROUND_QUERY`), None
            when it names none.
        """
        assert self.passthrough is not None
        passthrough_format = self.passthrough.passthrough_format
        query: dict[str, int | str] = {}
        # the start makes the player get the playlist of this stream, whatever the item's stream
        # details start at by then
        if self.start_position:
            query[START_QUERY] = self.start_position
        if repeat_round is not None:
            query[ROUND_QUERY] = repeat_round
        uri = f"{MEDIA_PLAYLIST_NAME}?{urlencode(query)}" if query else MEDIA_PLAYLIST_NAME
        # a file that does not tell its bit rate has at most the highest one of its codec
        bit_rate = (
            self.output_format.bit_rate or DOLBY_DIGITAL_CODECS[passthrough_format.codec].bit_rate
        )
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:7",
            "#EXT-X-INDEPENDENT-SEGMENTS",
            f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="{passthrough_format.name}",'
            f'DEFAULT=YES,AUTOSELECT=YES,CHANNELS="{passthrough_format.hls_channels}",URI="{uri}"',
            f"#EXT-X-STREAM-INF:BANDWIDTH={bit_rate * 1000},"
            f'CODECS="{passthrough_format.hls_codec}",AUDIO="audio"',
            uri,
        ]
        return "\n".join(lines) + "\n"

    async def init_segment(self) -> bytes:
        """Return the init segment of the stream."""
        return (await self._encoded_silence())[0]

    def encode_start(self, index: int) -> tuple[int, list[str]]:
        """
        Return where an encode that starts with a segment reads from, and its encoder arguments.

        An encode reads from a second before the segment, so filters and resamplers have
        settled, and its encoder drops that second: its first fragment starts on the segment
        exactly. It ends at the declared length.

        :param index: Number of the segment.
        :return: The millisecond of the stream the encode reads from, and the arguments of
            its encoder.
        """
        start_seconds = index * self.segment_seconds
        run_in = min(RUN_IN_SECONDS, start_seconds)
        rate = self.output_format.sample_rate
        seconds = (self.frames - index * self.segment_frames) / rate
        args = [
            *encoder_args(self.output_format, self.segment_seconds),
            "-ss",
            str(run_in),
            "-t",
            f"{seconds:.6f}",
        ]
        return (start_seconds - run_in) * 1000, args

    def hold_seconds(self, index: int) -> float:
        """
        Return how long a request for a segment is held before it is answered.

        A segment the stream never sent counts against its allowance, as the audio of a file
        does: it is sent no further ahead than the head start of the stream plus
        `ALLOWANCE_RATE` seconds for every second since the first request for a segment. From
        here on the segment counts as sent, and a request for it again waits for what is left
        of that hold. Every segment also waits until it starts within `LEAD_CAP_SECONDS` of
        where the player is estimated to play. See the usage policy.

        :param index: Number of the segment, 0 for the first.
        """
        now = time.monotonic()
        if self._first_request is None:
            self._first_request = self._play_started = now
            self._play_start_segment = index
        elif index not in (self._last_asked, self._last_asked + 1):
            # a request that does not follow the one before is a seek: playing goes on there
            self._play_start_segment, self._play_started = index, now
        self._last_asked = index
        segment_seconds = self.segment_seconds
        # a player that starts, resumes or seeks plays somewhere in the segment it asks first
        play_position = (self._play_start_segment + 1) * segment_seconds + now - self._play_started
        hold = max(index * segment_seconds - LEAD_CAP_SECONDS - play_position, 0.0)
        if (released_at := self._sent.get(index)) is None:
            audio_sent = (len(self._sent) + 1) * segment_seconds
            allowed_at = (audio_sent - self._head_start) / ALLOWANCE_RATE
            released_at = self._sent[index] = self._first_request + allowed_at
        return max(hold, released_at - now)

    async def segment(
        self,
        index: int,
        open_encode: Callable[[int, Callable[[], bool]], AsyncGenerator[bytes]],
        connected: Callable[[], bool],
    ) -> bytes | None:
        """
        Return a segment of the stream, once the pacing lets it go.

        A listed segment past the end of the audio carries none, and is answered at once. A
        segment that is not kept comes from the encode that runs, when it reaches it within
        the kept seconds (for a source at playback pace: when it is the next one it makes),
        or else from a new encode that starts at the segment. For a source at playback pace
        such a new encode makes the segment after it as well before the segment is returned,
        unless the request starts a play of the item (the first request of the stream for its
        first segment, or one for the first segment after the last): a player that starts in
        the middle of the segment then has the next one in hand.

        :param index: Number of the segment, 0 for the first.
        :param open_encode: Opens an encode of the stream from the start of a segment, for as
            long as a callable reports it is wanted. It yields fragmented MP4.
        :param connected: Reports whether the player that asks is still there.
        :return: The segment, or None when the player left before it got it, or the audio of
            the item broke off before it.
        """
        self._requests += 1
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        try:
            # a request for the first segment that starts a play of the item, as the first of
            # the stream or after the last segment (a repeat), plays from the start of it
            starts_play = index == 0 and self._last_asked in (-1, self.segment_count - 1)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.hold_seconds(index)
            if await self._past_audio_end(index, open_encode, connected):
                # it carries no audio, so there is nothing to pace
                deadline = loop.time()
            while connected() and (left := deadline - loop.time()) > 0:
                await asyncio.sleep(min(left, _HOLD_CHECK_INTERVAL))
            if not connected():
                return None
            if (kept := self._kept.get(index)) is not None:
                return kept
            async with self._lock:
                return await self._make_segment(index, open_encode, connected, starts_play)
        finally:
            self._requests -= 1
            if not self._requests and self._run is not None and not self._closed:
                self._idle = asyncio.get_running_loop().call_later(
                    RUN_IDLE_TIMEOUT, self._end_idle_run
                )

    def close(self) -> None:
        """Give up what the stream keeps, and end the encode that runs."""
        self._closed = True
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        if self.mix is not None:
            self.mix.close()
        self._kept.clear()
        if self._run is not None:
            self._start_task(self._end_run_when_free())

    async def _make_segment(
        self,
        index: int,
        open_encode: Callable[[int, Callable[[], bool]], AsyncGenerator[bytes]],
        connected: Callable[[], bool],
        starts_play: bool,
    ) -> bytes | None:
        """
        Make a segment, from the encode that runs or a new one.

        :param index: Number of the segment, 0 for the first.
        :param open_encode: Opens an encode of the stream from the start of a segment.
        :param connected: Reports whether the player that asks is still there.
        :param starts_play: Whether the request starts a play of the item from its start.
        """
        if (kept := self._kept.get(index)) is not None:
            return kept
        if self.audio_end is not None and index >= self.audio_end:
            return await self._end_segment(index)
        if self._closed or not connected():
            return None
        loop = asyncio.get_running_loop()
        started = loop.time()
        until = index
        run = self._run
        if run is None or not run.next_segment <= index < run.next_segment + self._run_reach:
            await self._end_run()
            run = self._run = _EncodeRun(index)
            run.encoded = open_encode(index, run.wanted)
            if self._segment_in_hand and not starts_play:
                until = min(index + 1, self.segment_count - 1)
        try:
            while run.next_segment <= until:
                if (fragment := await run.next_fragment()) is None:
                    break
                self._keep(
                    run.next_segment,
                    patch_fragment(
                        fragment, run.next_segment + 1, run.next_segment * self.segment_frames
                    ),
                )
                run.next_segment += 1
        except BaseException as err:
            await self._end_run()
            # once the segment asked for is made, a failure is that of the segment after it,
            # which a new encode makes when it is asked for
            if run.next_segment <= index or not isinstance(err, Exception):
                raise
        if (kept := self._kept.get(index)) is not None:
            if (waited := loop.time() - started) >= _SLOW_SEGMENT_SECONDS:
                self._logger.debug(
                    "Segment %s of %s of %s waited %.1f seconds for its audio (%s bytes)",
                    index,
                    self.segment_count,
                    self._name,
                    waited,
                    len(kept),
                )
            return kept
        # the encode ended before the segment
        await self._end_run()
        if self._closed or not self._source_read_out():
            # it broke off: a player that asks again gets a new encode
            return None
        self.audio_end = run.next_segment
        self._audio_end_frame = run.next_segment * self.segment_frames
        if (last := self._kept.get(run.next_segment - 1)) is not None:
            self._audio_end_frame = (run.next_segment - 1) * self.segment_frames + (
                fragment_samples(last)
            )
        return await self._end_segment(index)

    async def _past_audio_end(
        self,
        index: int,
        open_encode: Callable[[int, Callable[[], bool]], AsyncGenerator[bytes]],
        connected: Callable[[], bool],
    ) -> bool:
        """
        Return whether a listed segment lies past the end of the audio.

        :param index: Number of the segment.
        :param open_encode: Opens an encode of the stream from the start of a segment.
        :param connected: Reports whether the player that asks is still there.
        """
        if (
            self.audio_end is None
            and (run := self._run) is not None
            and run.next_segment == index
            and self._source_read_out()
        ):
            # with the source read out, the encode that runs tells at once whether its next
            # segment has audio: it makes it, or it ends and sets the end of the audio
            async with self._lock:
                if self._run is run and run.next_segment == index:
                    await self._make_segment(index, open_encode, connected, starts_play=False)
        return self.audio_end is not None and index >= self.audio_end

    async def _end_segment(self, index: int) -> bytes:
        """
        Return a listed segment past the end of the audio: one short frame of silence.

        The silences follow the audio without a gap in its timeline, which a player that
        plays the fragments as one stream (Cast) can stall on.

        :param index: Number of the segment.
        """
        assert self.audio_end is not None
        fragment = (await self._encoded_silence())[1]
        silence_samples = end_fragment_samples(self.output_format.content_type)
        decode_time = self._audio_end_frame + (index - self.audio_end) * silence_samples
        return patch_fragment(fragment, index + 1, decode_time)

    async def _encoded_silence(self) -> tuple[bytes, bytes]:
        """Return the init segment of the stream and its fragment of a short silence."""
        async with self._silence_lock:
            if self._silence is None:
                self._silence = await encode_silence(self.output_format)
        return self._silence

    def _keep(self, index: int, segment: bytes) -> None:
        """
        Keep a segment, in place of the oldest when too many are kept.

        :param index: Number of the segment.
        :param segment: The segment.
        """
        if self._closed:
            return
        self._kept[index] = segment
        while len(self._kept) > self._kept_segments:
            del self._kept[next(iter(self._kept))]

    async def _end_run(self) -> None:
        """End the encode that runs, if one does."""
        if (run := self._run) is None:
            return
        self._run = None
        await run.end()

    async def _end_run_when_free(self) -> None:
        """End the encode that runs, once no request makes a segment with it."""
        async with self._lock:
            await self._end_run()

    def _end_idle_run(self) -> None:
        """End the encode that runs, as no player asked for a segment for a while."""
        self._idle = None
        if not self._requests:
            self._start_task(self._end_run_when_free())

    def _start_task(self, coro: Coroutine[Any, Any, None]) -> None:
        """
        Run a coroutine in a task the stream holds on to until it is done.

        :param coro: The coroutine.
        """
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


class _EncodeRun:
    """One encode of an HLS stream, from the start of a segment on."""

    def __init__(self, first_segment: int) -> None:
        """
        Initialize the run.

        :param first_segment: Number of the segment the encode starts with.
        """
        # the segment its next fragment is
        self.next_segment = first_segment
        self.encoded: AsyncGenerator[bytes] | None = None
        self.ended = False
        self._splitter = Mp4Splitter()
        self._fragments: deque[bytes] = deque()

    def wanted(self) -> bool:
        """Return whether the run is still wanted."""
        return not self.ended

    async def next_fragment(self) -> bytes | None:
        """Return the next fragment of the encode, or None at its end."""
        assert self.encoded is not None
        while not self._fragments:
            chunk = await anext(self.encoded, None)
            if chunk is None:
                return None
            self._fragments.extend(self._splitter.feed(chunk))
        return self._fragments.popleft()

    async def end(self) -> None:
        """End the encode."""
        self.ended = True
        if self.encoded is not None:
            await self.encoded.aclose()


def _boxes(
    data: bytes | bytearray, start: int = 0, end: int | None = None
) -> Iterator[tuple[bytes, int, int]]:
    """
    Yield the type, offset and size of each complete MP4 box in a stretch of data.

    :param data: The data.
    :param start: Offset of the first box.
    :param end: Offset where the stretch ends, None for the end of the data.
    """
    end = len(data) if end is None else end
    offset = start
    while offset + 8 <= end:
        size, box_type = struct.unpack_from(">I4s", data, offset)
        if size == 1:
            if offset + 16 > end:
                return
            size = struct.unpack_from(">Q", data, offset + 8)[0]
        if size < 8 or offset + size > end:
            return
        yield box_type, offset, size
        offset += size


def _trun_samples(fragment: bytes, trun: int, flags: int, default_duration: int) -> int:
    """
    Return how many samples the run of a track fragment holds, per channel.

    :param fragment: The fragment.
    :param trun: Offset of the trun box in the fragment.
    :param flags: The flags of the trun box.
    :param default_duration: The duration of a sample the tfhd box gives, for a run whose
        samples have none of their own.
    """
    sample_count = struct.unpack_from(">I", fragment, trun + 12)[0]
    if not flags & _TRUN_SAMPLE_DURATION:
        return int(sample_count * default_duration)
    # behind the sample count: a data offset and the flags of the first sample, each when its
    # flag is set, then the fields of every sample that its flags name
    at = trun + 16 + 4 * bool(flags & 0x01) + 4 * bool(flags & 0x04)
    sample_size = 4 * (flags & 0xF00).bit_count()
    return sum(
        struct.unpack_from(">I", fragment, at + index * sample_size)[0]
        for index in range(sample_count)
    )
