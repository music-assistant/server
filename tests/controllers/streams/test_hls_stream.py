"""Tests for the HLS stream a track is served as to a player that takes its codec as HLS."""

from __future__ import annotations

import asyncio
import logging
import math
import struct
from types import SimpleNamespace
from typing import TYPE_CHECKING

import numpy as np
import pytest
from music_assistant_models.enums import ContentType
from music_assistant_models.errors import AudioError
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams import hls_stream
from music_assistant.controllers.streams.hls_stream import (
    END_FRAGMENT_SAMPLES,
    HlsStream,
    Mp4Splitter,
    encode_silence,
    fragment_samples,
    patch_fragment,
)
from music_assistant.helpers.ffmpeg import DOLBY_DIGITAL_CODECS, get_ffmpeg_stream
from tests.common import virtual_loop_clock
from tests.controllers.streams.multi_channel_rig import (
    LEVEL,
    OTHER_SURROUND_TONES,
    SURROUND_TONES,
    channel_tones,
    decode,
    tone_pcm,
)
from tests.controllers.streams.route_rig import (
    BYTES_PER_SECOND,
    FLAC_16,
    PCM_16,
    ManualMonotonicTime,
    always_connected,
    decode_fmp4,
    make_simple_tone,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

pytestmark = pytest.mark.usefixtures("ffmpeg_version_checked")

FLAC_24 = AudioFormat(content_type=ContentType.FLAC, sample_rate=48000, bit_depth=24)
SEGMENT_FRAMES = 441000
# Dolby Digital Plus in 5.1, the float PCM it is encoded from, and the frames of one of its segments
EAC3_5_1 = AudioFormat(content_type=ContentType.EAC3, sample_rate=48000, bit_depth=16, channels=6)
PCM_5_1 = AudioFormat(
    content_type=ContentType.PCM_F32LE, sample_rate=48000, bit_depth=32, channels=6
)
EAC3_SEGMENT_FRAMES = 8 * 48000
EAC3_FRAME_SAMPLES = DOLBY_DIGITAL_CODECS[ContentType.EAC3].frame_samples
# the samples a Dolby Digital Plus encoder starts ahead of its audio, which stay in the timeline
EAC3_START_SAMPLES = 256
HEAD_START = 60
# the head start of a source that hands its audio over just-in-time
REALTIME_HEAD_START = 12
# how a Sonos speaker fetches an HLS stream (measured on a stereo pair): one segment at a time,
# the next about 0.86 seconds after each answer, and it gives up on a segment after about 10
# seconds. It starts to play about 0.45 seconds after it has the segment it plays first, and
# plays on by its own clock from then on.
SONOS_NEXT_REQUEST = 0.86
SONOS_START = 0.45
SONOS_SEGMENT_WAIT = 10
# a source at playback pace that is opened at a position: the seconds it takes before its
# first audio, and the seconds it then delivers at once
SOURCE_OPENS = 1.0
SOURCE_BURST = 1.0
_LOGGER = logging.getLogger(__name__)


async def _close(hls: HlsStream) -> None:
    """
    Close an HLS stream, and wait until its encode has ended.

    :param hls: The HLS stream.
    """
    hls.close()
    await asyncio.gather(*hls._tasks)


def _boxes(data: bytes, start: int = 0, end: int | None = None) -> list[tuple[bytes, int, int]]:
    """
    Return the type, offset and size of the MP4 boxes in a stretch of data.

    :param data: The data.
    :param start: Offset of the first box.
    :param end: Offset where the stretch ends.
    """
    end = len(data) if end is None else end
    boxes = []
    while start < end:
        size, box_type = struct.unpack_from(">I4s", data, start)
        boxes.append((box_type, start, size))
        start += size
    return boxes


def _place(fragment: bytes) -> tuple[int, int]:
    """
    Return the sequence number and the decode time a fragment carries.

    :param fragment: A moof box with its mdat box.
    """
    (_, moof, moof_size), _ = _boxes(fragment)
    children = {box_type: offset for box_type, offset, _ in _boxes(fragment, moof + 8, moof_size)}
    sequence_number = struct.unpack_from(">I", fragment, children[b"mfhd"] + 12)[0]
    traf = children[b"traf"]
    traf_size = struct.unpack_from(">I", fragment, traf)[0]
    (tfdt,) = [o for t, o, _ in _boxes(fragment, traf + 8, traf + traf_size) if t == b"tfdt"]
    version = fragment[tfdt + 8]
    decode_time = struct.unpack_from(">Q" if version == 1 else ">I", fragment, tfdt + 12)[0]
    return sequence_number, decode_time


class _Encodes:
    """Opens real encodes of the audio of an item, as the streams controller does."""

    def __init__(
        self,
        hls: HlsStream,
        pcm: bytes,
        source_at: int | None = None,
        fails_at: int | None = None,
    ) -> None:
        """
        Initialize instance.

        :param hls: The HLS stream the encodes are for.
        :param pcm: The audio of the item.
        :param source_at: The second up to where a source at playback pace delivered the audio,
            and then delivers no more: an encode that starts before it waits there, one that
            starts at or past it gets the source opened there, which delivers at once. None for
            a source that delivered it all.
        :param fails_at: The second of the item where its source fails, None for one that
            does not.
        """
        self._hls = hls
        self._pcm = pcm
        self._source_at = source_at
        self._fails_at = fails_at
        # the segment every encode that was opened starts with
        self.opened: list[int] = []
        self.closed = 0

    def __call__(self, index: int, wanted: Callable[[], bool]) -> AsyncGenerator[bytes]:
        """
        Open an encode from the start of a segment.

        :param index: Number of the segment.
        :param wanted: Reports whether the encode is still wanted.
        """
        self.opened.append(index)
        start_ms, encoder_args = self._hls.encode_start(index)
        pcm_format = self._hls.pcm_format
        second = pcm_format.pcm_sample_size
        audio = self._pcm[start_ms * second // 1000 :]
        stands_still = None
        if self._source_at is not None and start_ms < self._source_at * 1000:
            stands_still = (self._source_at * 1000 - start_ms) * second // 1000

        fails = None
        if self._fails_at is not None:
            fails = (self._fails_at * 1000 - start_ms) * second // 1000

        async def _audio() -> AsyncGenerator[bytes]:
            for start in range(0, len(audio), second):
                if stands_still is not None and start >= stands_still:
                    await asyncio.Event().wait()
                if fails is not None and start >= fails:
                    raise AudioError("The source failed")
                yield audio[start : start + second]

        return self._tracked(
            get_ffmpeg_stream(
                audio_input=_audio(),
                input_format=pcm_format,
                output_format=self._hls.encode_format,
                extra_output_args=encoder_args,
            )
        )

    async def _tracked(self, encoded: AsyncGenerator[bytes]) -> AsyncGenerator[bytes]:
        try:
            async for chunk in encoded:
                yield chunk
        finally:
            self.closed += 1


class _PacedEncodes:
    """
    Encodes of an item whose source hands its audio over at playback pace, on the loop clock.

    An encode yields one fragment for every segment, at the moment the source delivered the
    audio of the segment and the second after it: a real encode reads the buffer of the item in
    seconds, and its muxer closes a fragment on the frame after it. An encode that starts past
    what the source delivered opens the source again at its start, as the buffer of such a
    source does.
    """

    def __init__(
        self, hls: HlsStream, fragment: bytes, delivered: float, length: float | None = None
    ) -> None:
        """
        Initialize instance.

        :param hls: The HLS stream the encodes are for.
        :param fragment: The fragment that every segment is.
        :param delivered: The second up to where the source delivered the audio now. It
            delivers a second for every second from here on.
        :param length: Seconds of audio the source has, None for the declared length.
        """
        self._hls = hls
        self._fragment = fragment
        self._length = hls.frames / hls.output_format.sample_rate if length is None else length
        # the moment the source delivered audio up to a second, at playback pace from there
        self._delivered = (asyncio.get_running_loop().time(), delivered)
        # the segment every encode that was opened starts with
        self.opened: list[int] = []

    def __call__(self, index: int, wanted: Callable[[], bool]) -> AsyncGenerator[bytes]:
        """
        Open an encode from the start of a segment.

        :param index: Number of the segment.
        :param wanted: Reports whether the encode is still wanted.
        """
        self.opened.append(index)
        now = asyncio.get_running_loop().time()
        since, second = self._delivered
        reads_from = max(index * self._hls.segment_seconds - 1, 0)
        if reads_from > second + max(now - since, 0):
            self._delivered = (now + SOURCE_OPENS, reads_from + SOURCE_BURST)
        return self._encode(index)

    def read_out(self) -> bool:
        """Return whether the source delivered all of its audio."""
        since, second = self._delivered
        return second + max(asyncio.get_running_loop().time() - since, 0) >= self._length

    async def _encode(self, index: int) -> AsyncGenerator[bytes]:
        loop = asyncio.get_running_loop()
        seconds = self._hls.segment_seconds
        length = self._length
        for segment in range(index, math.ceil(length / seconds)):
            since, second = self._delivered
            needed = min((segment + 1) * seconds, length) + 1
            await asyncio.sleep(max(since + max(needed - second, 0) - loop.time(), 0))
            yield self._fragment


def _pace_on_the_loop_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Let the pacing of the HLS streams of a test read the clock of the running loop.

    :param monkeypatch: The monkeypatch of the test.
    """
    monkeypatch.setattr(
        hls_stream, "time", SimpleNamespace(monotonic=lambda: asyncio.get_running_loop().time())
    )


async def _play_from(
    hls: HlsStream,
    open_encode: Callable[[int, Callable[[], bool]], AsyncGenerator[bytes]],
    position: float,
    following: int,
) -> tuple[float, list[float]]:
    """
    Let a speaker play a stream from a position as a Sonos speaker does.

    It asks for the segment that holds the position, and plays from the position
    `SONOS_START` after it got it, on by its own clock. It asks for one segment after the
    other, each `SONOS_NEXT_REQUEST` after the answer before.

    :param hls: The HLS stream.
    :param open_encode: Opens the encodes of the stream.
    :param position: The second of the stream the speaker plays from.
    :param following: How many segments after the first the speaker asks for.
    :return: The seconds the first segment took, and for each following segment the seconds
        it came later than the speaker asked for it and needed it: 0 or less for a segment
        that was in time, or that the speaker asked for only once it needed it and got at
        once.
    """
    loop = asyncio.get_running_loop()
    seconds = hls.segment_seconds
    first = int(position // seconds)
    asked = loop.time()
    assert await hls.segment(first, open_encode, always_connected) is not None
    # the clock adds up float steps: a time is rounded, so no check hangs on its last bits
    took = round(loop.time() - asked, 6)
    plays_from = loop.time() + SONOS_START
    late = []
    for index in range(first + 1, first + 1 + following):
        await asyncio.sleep(SONOS_NEXT_REQUEST)
        asked = loop.time()
        assert await hls.segment(index, open_encode, always_connected) is not None
        needed = plays_from + index * seconds - position
        late.append(round(loop.time() - max(asked, needed), 6))
    return took, late


async def _fetch_listed(
    hls: HlsStream, open_encode: Callable[[int, Callable[[], bool]], AsyncGenerator[bytes]]
) -> list[tuple[float, float]]:
    """
    Let a speaker fetch every listed segment of a stream from its start, as a Sonos speaker does.

    :param hls: The HLS stream.
    :param open_encode: Opens the encodes of the stream.
    :return: For each listed segment the moment the speaker asked for it, and the moment it
        got it.
    """
    loop = asyncio.get_running_loop()
    times = []
    for index in range(hls.segment_count):
        if index:
            await asyncio.sleep(SONOS_NEXT_REQUEST)
        asked = loop.time()
        assert await hls.segment(index, open_encode, always_connected) is not None
        times.append((asked, loop.time()))
    return times


def _hls(
    seconds: float,
    *,
    read_out: bool = True,
    head_start: int = HEAD_START,
    realtime: bool = False,
    output_format: AudioFormat = FLAC_16,
) -> HlsStream:
    """
    Build the HLS stream of an item that declares a length.

    :param seconds: The length the stream declares.
    :param read_out: What the stream is told of whether the source was read to its end.
    :param head_start: Seconds of audio the stream may send ahead of playback.
    :param realtime: Whether the source hands its audio over at playback pace.
    :param output_format: The format of the stream: FLAC in stereo, or Dolby Digital Plus in 5.1.
    """
    return HlsStream(
        PCM_5_1 if output_format is EAC3_5_1 else PCM_16,
        output_format,
        round(seconds * output_format.sample_rate),
        head_start,
        lambda: read_out,
        "Long Run",
        _LOGGER,
        realtime=realtime,
    )


def test_the_playlist_lists_the_segments_of_the_declared_length() -> None:
    """The playlist is a VOD playlist of ten second segments, the last one what is left."""
    hls = _hls(34.5)

    assert hls.segment_count == 4
    assert hls.playlist() == (
        "#EXTM3U\n"
        "#EXT-X-VERSION:7\n"
        "#EXT-X-TARGETDURATION:10\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n"
        "#EXT-X-PLAYLIST-TYPE:VOD\n"
        "#EXT-X-INDEPENDENT-SEGMENTS\n"
        '#EXT-X-MAP:URI="init.mp4"\n'
        "#EXTINF:10.000000,\n0.m4s\n"
        "#EXTINF:10.000000,\n1.m4s\n"
        "#EXTINF:10.000000,\n2.m4s\n"
        "#EXTINF:4.500000,\n3.m4s\n"
        "#EXT-X-ENDLIST\n"
    )


def test_a_source_at_playback_pace_gets_short_segments() -> None:
    """Its segments are two seconds: such a source delivers one as long as it lasts."""
    hls = _hls(8.5, realtime=True)

    assert hls.segment_count == 5
    assert hls.playlist() == (
        "#EXTM3U\n"
        "#EXT-X-VERSION:7\n"
        "#EXT-X-TARGETDURATION:2\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n"
        "#EXT-X-PLAYLIST-TYPE:VOD\n"
        "#EXT-X-INDEPENDENT-SEGMENTS\n"
        '#EXT-X-MAP:URI="init.mp4"\n'
        "#EXTINF:2.000000,\n0.m4s\n"
        "#EXTINF:2.000000,\n1.m4s\n"
        "#EXTINF:2.000000,\n2.m4s\n"
        "#EXTINF:2.000000,\n3.m4s\n"
        "#EXTINF:0.500000,\n4.m4s\n"
        "#EXT-X-ENDLIST\n"
    )


@pytest.mark.parametrize("output_format", [FLAC_16, FLAC_24])
async def test_a_fragment_is_moved_to_its_place(output_format: AudioFormat) -> None:
    """The sequence number and the decode time of a fragment are set, and nothing else."""
    init, fragment = await encode_silence(output_format)

    assert [box_type for box_type, _, _ in _boxes(init)] == [b"ftyp", b"moov"]
    assert [box_type for box_type, _, _ in _boxes(fragment)] == [b"moof", b"mdat"]
    patched = patch_fragment(fragment, 8, 7 * SEGMENT_FRAMES)

    assert _place(patched) == (8, 7 * SEGMENT_FRAMES)
    assert len(patched) == len(fragment)
    mdat = _boxes(fragment)[1][1]
    assert patched[mdat:] == fragment[mdat:]


async def test_an_encode_is_cut_the_same_in_any_chunks() -> None:
    """The splitter finds the same boxes however the encode comes in."""
    hls = _hls(25)
    encodes = _Encodes(hls, make_simple_tone(25))
    encoded = b"".join([chunk async for chunk in encodes(0, always_connected)])
    whole = Mp4Splitter()
    fragments = whole.feed(encoded)
    in_chunks = Mp4Splitter()

    pieces = [in_chunks.feed(encoded[start : start + 999]) for start in range(0, len(encoded), 999)]

    assert len(fragments) == 3
    assert [fragment for piece in pieces for fragment in piece] == fragments
    assert in_chunks.init == whole.init == await hls.init_segment()


async def test_the_segments_of_one_encode_play_as_the_item() -> None:
    """Segments asked for one after the other come from one encode, and decode to the audio."""
    pcm = make_simple_tone(25)
    hls = _hls(25)
    encodes = _Encodes(hls, pcm)

    segments = [await hls.segment(index, encodes, always_connected) for index in range(3)]

    assert encodes.opened == [0]
    assert all(segment is not None for segment in segments)
    assert [_place(segment) for segment in segments if segment] == [
        (1, 0),
        (2, SEGMENT_FRAMES),
        (3, 2 * SEGMENT_FRAMES),
    ]
    assert await decode_fmp4(await hls.init_segment() + b"".join(s for s in segments if s)) == pcm
    await _close(hls)


async def test_a_segment_of_a_new_encode_is_the_same_as_in_one_encode() -> None:
    """An encode that starts with a segment drops its run-in exactly at the segment."""
    pcm = make_simple_tone(35)
    hls = _hls(35)

    segment = await hls.segment(2, _Encodes(hls, pcm), always_connected)

    assert segment is not None
    assert _place(segment) == (3, 2 * SEGMENT_FRAMES)
    second = 20 * BYTES_PER_SECOND
    assert (
        await decode_fmp4(await hls.init_segment() + segment)
        == pcm[second : second + 10 * BYTES_PER_SECOND]
    )
    await _close(hls)


async def test_the_short_segments_play_as_the_item() -> None:
    """Short segments are cut exactly on their boundaries, from one encode and from a new one."""
    pcm = make_simple_tone(8.5)
    hls = _hls(8.5, realtime=True)
    encodes = _Encodes(hls, pcm)
    frames = 2 * 44100

    segments = [await hls.segment(index, encodes, always_connected) for index in range(5)]
    single = _hls(8.5, realtime=True)
    new_encode = await single.segment(2, _Encodes(single, pcm), always_connected)

    assert encodes.opened == [0]
    assert [_place(segment) for segment in segments if segment] == [
        (index + 1, index * frames) for index in range(5)
    ]
    assert await decode_fmp4(await hls.init_segment() + b"".join(s for s in segments if s)) == pcm
    assert new_encode is not None
    assert _place(new_encode) == (3, 2 * frames)
    assert (
        await decode_fmp4(await single.init_segment() + new_encode)
        == pcm[4 * BYTES_PER_SECOND : 6 * BYTES_PER_SECOND]
    )
    await _close(hls)
    await _close(single)


async def test_the_last_segment_ends_at_the_declared_length() -> None:
    """Audio past the declared length is cut off exactly where the playlist says."""
    pcm = make_simple_tone(30)
    hls = _hls(24.5)

    segment = await hls.segment(2, _Encodes(hls, pcm), always_connected)

    assert segment is not None
    assert len(await decode_fmp4(await hls.init_segment() + segment)) == round(
        4.5 * BYTES_PER_SECOND
    )
    await _close(hls)


async def test_an_encode_runs_on_to_a_segment_a_little_ahead_and_a_seek_starts_a_new_one() -> None:
    """A segment within reach of the encode comes from it, one further away from a new encode."""
    hls = _hls(100)
    encodes = _Encodes(hls, make_simple_tone(100))
    first = await hls.segment(0, encodes, always_connected)

    ahead = await hls.segment(2, encodes, always_connected)
    again = await hls.segment(0, encodes, always_connected)
    far = await hls.segment(8, encodes, always_connected)
    back = await hls.segment(1, encodes, always_connected)

    assert first is again
    assert ahead is not None
    assert far is not None
    assert _place(far) == (9, 8 * SEGMENT_FRAMES)
    # the first encode ran on to 2 for the request ahead, and made 1 on the way
    assert back is not None
    assert _place(back) == (2, SEGMENT_FRAMES)
    assert encodes.opened == [0, 8]
    await _close(hls)


async def test_a_request_ahead_of_an_encode_at_playback_pace_starts_a_new_one() -> None:
    """A player that seeks past what the source delivered gets a new encode, opened there."""
    pcm = make_simple_tone(30)
    hls = _hls(30, realtime=True)
    # the source delivered seven seconds, and delivers no more for now
    encodes = _Encodes(hls, pcm, source_at=7)
    assert await hls.segment(0, encodes, always_connected) is not None

    ahead = await asyncio.wait_for(hls.segment(5, encodes, always_connected), 10)
    following = await hls.segment(6, encodes, always_connected)

    assert ahead is not None
    assert _place(ahead) == (6, 5 * 2 * 44100)
    assert following is not None
    assert (
        await decode_fmp4(await hls.init_segment() + ahead + following)
        == pcm[10 * BYTES_PER_SECOND : 14 * BYTES_PER_SECOND]
    )
    assert encodes.opened == [0, 5]
    assert encodes.closed == 1
    await _close(hls)


@pytest.mark.parametrize("seconds", [11.5, 12], ids=["within it", "at its end"])
async def test_audio_that_ends_with_the_first_segment_of_a_new_encode_ends_there(
    seconds: float,
) -> None:
    """A segment whose encode ends with it needs no segment after it, and silences follow."""
    pcm = make_simple_tone(seconds)
    hls = _hls(20, realtime=True)
    encodes = _Encodes(hls, pcm)
    assert await hls.segment(0, encodes, always_connected) is not None

    ahead = await hls.segment(5, encodes, always_connected)
    after = [await hls.segment(index, encodes, always_connected) for index in (6, 7)]

    init = await hls.init_segment()
    assert ahead is not None
    assert await decode_fmp4(init + ahead) == pcm[10 * BYTES_PER_SECOND :]
    assert hls.audio_end == 6
    for segment in after:
        assert segment is not None
        assert await decode_fmp4(init + segment) == bytes(END_FRAGMENT_SAMPLES * 4)
    assert encodes.opened == [0, 5]
    await _close(hls)


async def test_a_new_encode_that_fails_after_the_segment_asked_for_still_answers_it() -> None:
    """The failure belongs to the segment after it, which gets it when it is asked for."""
    pcm = make_simple_tone(30)
    hls = _hls(30, realtime=True)
    encodes = _Encodes(hls, pcm, fails_at=12)
    assert await hls.segment(0, encodes, always_connected) is not None

    ahead = await hls.segment(5, encodes, always_connected)

    assert ahead is not None
    assert (
        await decode_fmp4(await hls.init_segment() + ahead)
        == pcm[10 * BYTES_PER_SECOND : 12 * BYTES_PER_SECOND]
    )
    with pytest.raises(AudioError):
        await hls.segment(6, encodes, always_connected)
    assert encodes.opened == [0, 5, 6]


async def test_a_new_encode_of_a_source_that_is_read_ahead_answers_at_once() -> None:
    """Such a source delivers faster than playback: its encode makes only what is asked."""
    pcm = make_simple_tone(100)
    hls = _hls(100)
    # the source delivered 91 seconds, and delivers no more for now
    encodes = _Encodes(hls, pcm, source_at=91)
    assert await hls.segment(0, encodes, always_connected) is not None

    far = await asyncio.wait_for(hls.segment(8, encodes, always_connected), 10)

    assert far is not None
    assert _place(far) == (9, 8 * SEGMENT_FRAMES)
    assert encodes.opened == [0, 8]
    await _close(hls)


async def test_the_short_segments_kept_are_the_last_thirty_seconds() -> None:
    """A player that asks again for a segment of the last 30 seconds gets it as it was."""
    pcm = make_simple_tone(36)
    hls = _hls(36, realtime=True)
    encodes = _Encodes(hls, pcm)
    segments = [await hls.segment(index, encodes, always_connected) for index in range(16)]

    again = [await hls.segment(index, encodes, always_connected) for index in range(1, 16)]
    assert encodes.opened == [0]
    first_again = await hls.segment(0, encodes, always_connected)

    assert all(segment is segments[index] for index, segment in enumerate(again, start=1))
    assert first_again is not None
    assert first_again is not segments[0]
    assert encodes.opened == [0, 0]
    await _close(hls)


async def test_listed_segments_past_the_audio_are_a_short_silence() -> None:
    """Audio that ends early ends in a short segment, and every listed one after is silence."""
    pcm = make_simple_tone(12)
    hls = _hls(32)
    encodes = _Encodes(hls, pcm)

    segments = [await hls.segment(index, encodes, always_connected) for index in range(4)]

    assert encodes.opened == [0]
    assert hls.audio_end == 2
    init = await hls.init_segment()
    assert [segment is not None for segment in segments] == [True] * 4
    assert await decode_fmp4(init + b"".join(s for s in segments[:2] if s)) == pcm
    for index in (2, 3):
        segment = segments[index]
        assert segment is not None
        assert await decode_fmp4(init + segment) == bytes(END_FRAGMENT_SAMPLES * 4)
    await _close(hls)


@pytest.mark.parametrize(
    ("realtime", "audio_end"), [(False, 2), (True, 7)], ids=["read ahead", "at playback pace"]
)
async def test_the_silences_past_the_audio_follow_it_without_a_gap(
    realtime: bool, audio_end: int
) -> None:
    """Each fragment starts where the one before it ended, from the frame the audio ended at."""
    pcm = make_simple_tone(12.37)
    hls = _hls(42, realtime=realtime)
    encodes = _Encodes(hls, pcm)

    segments = [
        await hls.segment(index, encodes, always_connected) for index in range(audio_end + 3)
    ]

    assert hls.audio_end == audio_end
    expected_time = 0
    for index, segment in enumerate(segments):
        assert segment is not None
        assert _place(segment) == (index + 1, expected_time)
        expected_time += fragment_samples(segment)
    assert expected_time == len(pcm) // 4 + 3 * END_FRAGMENT_SAMPLES
    await _close(hls)


def test_a_dolby_digital_stream_has_segments_of_whole_frames() -> None:
    """Its segments are eight seconds, and four for a source at playback pace."""
    hls = _hls(20.5, output_format=EAC3_5_1)
    paced = _hls(20.5, output_format=EAC3_5_1, realtime=True)

    assert hls.playlist() == (
        "#EXTM3U\n"
        "#EXT-X-VERSION:7\n"
        "#EXT-X-TARGETDURATION:8\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n"
        "#EXT-X-PLAYLIST-TYPE:VOD\n"
        "#EXT-X-INDEPENDENT-SEGMENTS\n"
        '#EXT-X-MAP:URI="init.mp4"\n'
        "#EXTINF:8.000000,\n0.m4s\n"
        "#EXTINF:8.000000,\n1.m4s\n"
        "#EXTINF:4.500000,\n2.m4s\n"
        "#EXT-X-ENDLIST\n"
    )
    assert (paced.segment_seconds, paced.segment_count) == (4, 6)
    assert hls.segment_frames % EAC3_FRAME_SAMPLES == 0
    assert paced.segment_frames % EAC3_FRAME_SAMPLES == 0


async def test_the_segments_of_a_dolby_digital_stream_play_as_the_item() -> None:
    """Each segment holds its eight seconds, and each channel only its own signal."""
    pcm = tone_pcm(6, 20.5, SURROUND_TONES)
    hls = _hls(20.5, output_format=EAC3_5_1)
    encodes = _Encodes(hls, pcm)

    segments = [await hls.segment(index, encodes, always_connected) for index in range(3)]

    assert encodes.opened == [0]
    made = [segment for segment in segments if segment]
    assert [_place(segment) for segment in made] == [
        (1, 0),
        (2, EAC3_SEGMENT_FRAMES),
        (3, 2 * EAC3_SEGMENT_FRAMES),
    ]
    assert [fragment_samples(segment) for segment in made] == [
        EAC3_SEGMENT_FRAMES,
        EAC3_SEGMENT_FRAMES,
        round(4.5 * 48000) + EAC3_START_SAMPLES,
    ]
    decoded = decode(await hls.init_segment() + b"".join(made), 6)
    for start in (0.25, 7.75, 19.75):
        assert [list(tones) for tones in channel_tones(*decoded, start=start)] == [
            [tone] for tone in SURROUND_TONES
        ]
    await _close(hls)


async def test_a_new_encode_of_a_dolby_digital_stream_starts_on_its_segment() -> None:
    """An encode that starts with a segment makes that segment, of the same length."""
    # only the second segment holds the other tones
    pcm = (
        tone_pcm(6, 8, SURROUND_TONES)
        + tone_pcm(6, 8, OTHER_SURROUND_TONES)
        + tone_pcm(6, 4.5, SURROUND_TONES)
    )
    hls = _hls(20.5, output_format=EAC3_5_1)

    segment = await hls.segment(1, _Encodes(hls, pcm), always_connected)

    assert segment is not None
    assert _place(segment) == (2, EAC3_SEGMENT_FRAMES)
    assert fragment_samples(segment) == EAC3_SEGMENT_FRAMES
    decoded = decode(await hls.init_segment() + segment, 6)
    for start in (0.1, 7.4):
        assert [list(tones) for tones in channel_tones(*decoded, start=start)] == [
            [tone] for tone in OTHER_SURROUND_TONES
        ]
    await _close(hls)


@pytest.mark.parametrize("realtime", [False, True], ids=["read ahead", "at playback pace"])
async def test_every_encode_of_a_dolby_digital_stream_has_the_same_init_segment(
    realtime: bool,
) -> None:
    """An encode from the start, one from a seek and the silence all start with the same boxes."""
    pcm = tone_pcm(6, 20.5, SURROUND_TONES)
    hls = _hls(20.5, output_format=EAC3_5_1, realtime=realtime)
    init = await hls.init_segment()

    for index in (0, 1, hls.segment_count - 1):
        splitter = Mp4Splitter()
        async for chunk in _Encodes(hls, pcm)(index, always_connected):
            splitter.feed(chunk)
        assert splitter.init == init

    assert [box_type for box_type, _, _ in _boxes(init)] == [b"ftyp", b"moov"]


async def test_the_init_segment_of_a_dolby_digital_stream_is_what_a_soundbar_plays() -> None:
    """It names 5.1 at 48 kHz and 1024 kbit/s, and a timeline that starts with the first frame."""
    init = await _hls(20.5, output_format=EAC3_5_1).init_segment()

    # the bit rate, the sample rate and the 3/2 channel mode with LFE, as the codec packs them
    assert init[init.index(b"dec3") + 4 :][:5] == bytes.fromhex("2000200f00")
    # one edit, which skips nothing of the encode
    assert struct.unpack_from(">IIIi", init, init.index(b"elst") + 4) == (0, 1, 0, 0)


async def test_a_speaker_plays_a_dolby_digital_stream_at_the_level_of_its_audio() -> None:
    """A decoder that brings the dialogue level to -20 dB leaves the volume as it is."""
    hls = _hls(8, output_format=EAC3_5_1)

    segment = await hls.segment(0, _Encodes(hls, tone_pcm(6, 8, SURROUND_TONES)), always_connected)

    assert segment is not None
    decoded = decode(await hls.init_segment() + segment, 6, target_level=-20)
    for tones, tone in zip(channel_tones(*decoded), SURROUND_TONES, strict=True):
        assert tones == {tone: pytest.approx(LEVEL, rel=0.05)}
    await _close(hls)


async def test_listed_segments_past_dolby_digital_audio_are_a_frame_of_silence() -> None:
    """Each of them is one frame of the codec, and follows what came before without a gap."""
    pcm = tone_pcm(6, 12.37, SURROUND_TONES)
    hls = _hls(40, output_format=EAC3_5_1)
    encodes = _Encodes(hls, pcm)

    segments = [await hls.segment(index, encodes, always_connected) for index in range(5)]

    assert hls.audio_end == 2
    expected_time = 0
    for index, segment in enumerate(segments):
        assert segment is not None
        assert _place(segment) == (index + 1, expected_time)
        expected_time += fragment_samples(segment)
    silence = segments[-1]
    assert silence is not None
    assert fragment_samples(silence) == EAC3_FRAME_SAMPLES
    samples = np.frombuffer(decode(await hls.init_segment() + silence, 6)[0], "<f4")
    assert len(samples) == EAC3_FRAME_SAMPLES * 6
    # a decoder of the codec leaves its dither in silence, far below what 16 bit holds
    assert np.abs(samples).max() < 1e-5
    await _close(hls)


async def test_audio_that_broke_off_is_no_end() -> None:
    """An encode whose source was not read out ends nothing: the next request tries again."""
    hls = _hls(32, read_out=False)
    encodes = _Encodes(hls, make_simple_tone(12))

    assert await hls.segment(2, encodes, always_connected) is None
    assert hls.audio_end is None
    assert await hls.segment(2, encodes, always_connected) is None
    assert encodes.opened == [2, 2]


async def test_a_player_that_left_gets_nothing_and_leaves_the_encode_alone() -> None:
    """A request whose player hung up starts no encode in the place of the one that runs."""
    hls = _hls(60)
    encodes = _Encodes(hls, make_simple_tone(60))
    await hls.segment(0, encodes, always_connected)

    assert await hls.segment(5, encodes, lambda: False) is None
    assert await hls.segment(1, encodes, always_connected) is not None
    assert encodes.opened == [0]
    await _close(hls)


async def test_an_encode_nobody_asks_anything_of_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    """A paused player, or one that moved on, does not keep its encode reading the item."""
    monkeypatch.setattr(hls_stream, "RUN_IDLE_TIMEOUT", 0.05)
    hls = _hls(60)
    encodes = _Encodes(hls, make_simple_tone(60))
    await hls.segment(0, encodes, always_connected)
    assert encodes.closed == 0

    await asyncio.sleep(0.3)

    assert encodes.closed == 1
    assert not hls.in_use
    # a kept segment is still there, and the next one comes from a new encode
    assert await hls.segment(0, encodes, always_connected) is not None
    assert await hls.segment(1, encodes, always_connected) is not None
    assert encodes.opened == [0, 1]
    await _close(hls)


async def test_closing_the_stream_ends_its_encode() -> None:
    """A stream that is released ends the encode that runs."""
    hls = _hls(60)
    encodes = _Encodes(hls, make_simple_tone(60))
    await hls.segment(0, encodes, always_connected)

    await _close(hls)

    assert encodes.closed == 1
    assert not hls.in_use


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualMonotonicTime:
    """Return the clock the pacing of the HLS streams of a test reads."""
    fake = ManualMonotonicTime()
    monkeypatch.setattr(hls_stream, "time", fake)
    return fake


@pytest.mark.usefixtures("clock")
def test_the_first_segment_is_answered_at_once() -> None:
    """A player starts at once, also with the short head start of a just-in-time source."""
    assert _hls(60).hold_seconds(0) == 0
    assert _hls(60, head_start=12).hold_seconds(0) == 0
    assert _hls(600).hold_seconds(42) == 0


def test_new_audio_stays_within_the_allowance_however_a_player_seeks(
    clock: ManualMonotonicTime,
) -> None:
    """Seeking from segment to segment pulls no more new audio than the allowance of a file."""
    hls = _hls(600)

    holds = [hls.hold_seconds(index) for index in (10, 20, 30, 40, 50, 60, 70)]

    # six segments fill the head start, the seventh waits for 1.1 seconds a second
    assert holds[:6] == [0] * 6
    assert holds[6] == pytest.approx(10 / 1.1)
    clock.now += 5
    assert hls.hold_seconds(80) == pytest.approx(20 / 1.1 - 5)


@pytest.mark.usefixtures("clock")
def test_a_segment_sent_before_is_free() -> None:
    """Asking a segment again (a resume, a new group leader) costs no allowance."""
    hls = _hls(600)
    for index in (10, 20, 30, 40, 50, 60):
        hls.hold_seconds(index)

    assert hls.hold_seconds(10) == 0
    assert hls.hold_seconds(70) == pytest.approx(10 / 1.1)


def test_a_segment_asked_again_while_it_is_held_waits_for_what_is_left_of_its_hold(
    clock: ManualMonotonicTime,
) -> None:
    """A second request for a held segment, or one after a hang-up or a seek, goes out no sooner."""
    hls = _hls(600)
    for index in (10, 20, 30, 40, 50, 60):
        hls.hold_seconds(index)

    assert hls.hold_seconds(70) == pytest.approx(10 / 1.1)
    assert hls.hold_seconds(70) == pytest.approx(10 / 1.1)
    clock.now += 4
    assert hls.hold_seconds(70) == pytest.approx(10 / 1.1 - 4)
    hls.hold_seconds(10)
    assert hls.hold_seconds(70) == pytest.approx(10 / 1.1 - 4)


def test_a_segment_asked_again_after_its_hold_is_free(clock: ManualMonotonicTime) -> None:
    """A held segment counts once against the allowance, and is free once its hold is over."""
    hls = _hls(600)
    for index in (10, 20, 30, 40, 50, 60, 70):
        hls.hold_seconds(index)
    clock.now += 10 / 1.1

    assert hls.hold_seconds(70) == 0
    assert hls.hold_seconds(80) == pytest.approx(10 / 1.1)


def test_a_segment_waits_until_it_is_close_to_where_the_player_plays(
    clock: ManualMonotonicTime,
) -> None:
    """A player that reads every listed segment at once gets them as it plays on."""
    hls = _hls(600, head_start=1000)

    # the player plays somewhere in the first segment it asks for
    assert [hls.hold_seconds(index) for index in range(6)] == [0, 0, 0, 0, 0, 10]
    clock.now += 15
    assert hls.hold_seconds(6) == 5
    assert hls.hold_seconds(4) == 0


def test_a_seek_moves_where_the_player_is_estimated_to_play(clock: ManualMonotonicTime) -> None:
    """A request that does not follow the one before starts a new run of playback there."""
    hls = _hls(600, head_start=1000)
    for index in range(4):
        hls.hold_seconds(index)
    clock.now += 1

    assert [hls.hold_seconds(index) for index in range(30, 36)] == [0, 0, 0, 0, 0, 10]


def test_the_pacing_of_short_segments_counts_in_seconds(clock: ManualMonotonicTime) -> None:
    """Short segments get the allowance and the lead cap of long ones, in seconds."""
    hls = _hls(600, head_start=REALTIME_HEAD_START, realtime=True)
    capped = _hls(600, head_start=1000, realtime=True)

    holds = [hls.hold_seconds(index) for index in range(7)]

    # six segments fill the head start of a just-in-time source, the seventh waits for 1.1
    # seconds a second
    assert holds[:6] == [0] * 6
    assert holds[6] == pytest.approx(2 / 1.1)
    # a segment starts within 30 seconds of the end of the first one the player asked for
    assert [capped.hold_seconds(index) for index in range(18)] == [0] * 17 + [2]
    clock.now += 1
    assert hls.hold_seconds(7) == pytest.approx(4 / 1.1 - 1)
    assert capped.hold_seconds(18) == 3


@pytest.mark.parametrize("into_segment", [0, 0.5, 1.0, 1.9])
async def test_a_seek_past_the_source_has_the_next_segment_in_hand(
    into_segment: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A speaker that seeks past what the source delivered has every segment when it needs it."""
    _, fragment = await encode_silence(FLAC_16)
    _pace_on_the_loop_clock(monkeypatch)
    with virtual_loop_clock():
        hls = _hls(300, head_start=REALTIME_HEAD_START, realtime=True)
        encodes = _PacedEncodes(hls, fragment, SOURCE_BURST)
        # the speaker plays from the start for 12 seconds, and seeks to a minute and a bit
        await _play_from(hls, encodes, 0, 5)
        took, late = await _play_from(hls, encodes, 60 + into_segment, 10)
        await _close(hls)

    assert max(late) <= 0
    # the source opens at the seek, and the first segment comes with the one after it
    assert took == pytest.approx(SOURCE_OPENS + 5)
    assert took < SONOS_SEGMENT_WAIT
    assert encodes.opened == [0, 30]


async def test_a_segment_that_waits_long_for_its_audio_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A seek past a source at playback pace waits for the source, and the log tells."""
    _, fragment = await encode_silence(FLAC_16)
    _pace_on_the_loop_clock(monkeypatch)
    with caplog.at_level(logging.DEBUG, logger=_LOGGER.name), virtual_loop_clock():
        hls = _hls(300, head_start=REALTIME_HEAD_START, realtime=True)
        encodes = _PacedEncodes(hls, fragment, SOURCE_BURST)
        # the start and the segments at playback pace each wait less than the threshold
        await _play_from(hls, encodes, 0, 5)
        took, _ = await _play_from(hls, encodes, 61, 1)
        await _close(hls)

    assert took == pytest.approx(SOURCE_OPENS + 5)
    assert [r.getMessage() for r in caplog.records if r.name == _LOGGER.name] == [
        f"Segment 30 of 150 of Long Run waited 6.0 seconds for its audio ({len(fragment)} bytes)"
    ]


async def test_a_segment_of_a_read_out_source_that_is_slow_to_encode_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With the source read out, the next segment is made before its hold, and the log tells."""
    _, fragment = await encode_silence(FLAC_16)
    _pace_on_the_loop_clock(monkeypatch)

    async def _stalls_after_the_first(
        _index: int, _wanted: Callable[[], bool]
    ) -> AsyncGenerator[bytes]:
        yield fragment
        # the encode stands still before its second fragment
        await asyncio.sleep(6)
        for _ in range(20):
            yield fragment

    with caplog.at_level(logging.DEBUG, logger=_LOGGER.name), virtual_loop_clock():
        hls = _hls(30)
        assert await hls.segment(0, _stalls_after_the_first, always_connected) is not None
        assert await hls.segment(1, _stalls_after_the_first, always_connected) is not None
        await _close(hls)

    assert [r.getMessage() for r in caplog.records if r.name == _LOGGER.name] == [
        f"Segment 1 of {hls.segment_count} of Long Run waited 6.0 seconds for its audio "
        f"({len(fragment)} bytes)"
    ]


@pytest.mark.parametrize(
    ("played", "took"), [(20, 2), (17, 4)], ids=["a repeat", "a seek back to the start"]
)
async def test_a_play_of_the_item_from_its_start_needs_no_segment_in_hand(
    played: int, took: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first segment of a stream, and of a repeat of its item, plays from its start."""
    _, fragment = await encode_silence(FLAC_16)
    _pace_on_the_loop_clock(monkeypatch)
    with virtual_loop_clock():
        hls = _hls(40, head_start=REALTIME_HEAD_START, realtime=True)
        start, late = await _play_from(
            hls, _PacedEncodes(hls, fragment, SOURCE_BURST), 0, played - 1
        )
        # the start is no longer kept, and the source opens there again
        again, late_again = await _play_from(hls, _PacedEncodes(hls, fragment, SOURCE_BURST), 0, 5)
        await _close(hls)

    # the first segment once the source delivered it and the second after it, less its burst
    assert start == 2
    assert again == took
    assert max(late + late_again) <= 0


async def test_a_seek_into_audio_the_source_delivered_is_answered_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A seek, back or ahead, or a resume within what the buffer holds waits for no source."""
    _, fragment = await encode_silence(FLAC_16)
    _pace_on_the_loop_clock(monkeypatch)
    with virtual_loop_clock():
        hls = _hls(300, head_start=REALTIME_HEAD_START, realtime=True)
        encodes = _PacedEncodes(hls, fragment, 200)
        # the speaker starts the stream at a position by itself: a seek like any other
        await _play_from(hls, encodes, 100, 5)
        back, late_back = await _play_from(hls, encodes, 31.5, 5)
        # a pause that outlasts the encode, and a resume at a segment that is not kept
        await asyncio.sleep(2 * hls_stream.RUN_IDLE_TIMEOUT)
        resumed, late_resumed = await _play_from(hls, encodes, 45.9, 5)
        await _close(hls)

    assert back == resumed == 0
    assert max(late_back + late_resumed) <= 0
    assert encodes.opened == [50, 15, 22]


async def test_a_player_that_leaves_while_the_segment_in_hand_is_made_gets_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its segment is not lost, and the one after it is kept for the player that asks next."""
    _, fragment = await encode_silence(FLAC_16)
    _pace_on_the_loop_clock(monkeypatch)
    with virtual_loop_clock():
        loop = asyncio.get_running_loop()
        hls = _hls(60, head_start=REALTIME_HEAD_START, realtime=True)
        encodes = _PacedEncodes(hls, fragment, SOURCE_BURST)
        assert await hls.segment(0, encodes, always_connected) is not None
        there = True
        asked = asyncio.ensure_future(hls.segment(10, encodes, lambda: there))
        # the source opens at the seek: segment 10 is made after four seconds, 11 after six
        await asyncio.sleep(SOURCE_OPENS + 4)
        there = False
        segment = await asked
        at = loop.time()
        following = await hls.segment(11, encodes, always_connected)
        answered_after = loop.time() - at
        await _close(hls)

    assert segment is not None
    assert following is not None
    assert answered_after == 0
    assert encodes.opened == [0, 10]


@pytest.mark.parametrize("realtime", [True, False], ids=["2-second segments", "10-second segments"])
async def test_listed_segments_past_the_audio_are_answered_at_once(
    realtime: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A track that ends short of its declared length (a mix into the next) holds back no silence.

    A Sonos speaker asks for the next item only once it has every listed segment, so it gets
    them as soon as the audio ends, and the segments with audio at the pace of the allowance.
    """
    _, fragment = await encode_silence(FLAC_16)
    _pace_on_the_loop_clock(monkeypatch)
    hls = _hls(60, head_start=REALTIME_HEAD_START, realtime=realtime)
    # the player fetches the init segment first, which encodes the silence of the end segments
    await hls.init_segment()
    with virtual_loop_clock():
        encodes = _PacedEncodes(hls, fragment, 60, length=30.25)
        times = await _fetch_listed(hls, encodes)
        await _close(hls)

    seconds = hls.segment_seconds
    audio_end = math.ceil(30.25 / seconds)
    assert hls.audio_end == audio_end
    first_request = times[0][0]
    for index, (asked, answered) in enumerate(times[:audio_end]):
        allowed = ((index + 1) * seconds - REALTIME_HEAD_START) / 1.1
        held = max(allowed - (asked - first_request), 0)
        assert answered - asked == pytest.approx(held, abs=1e-6)
    assert [answered - asked for asked, answered in times[audio_end:]] == pytest.approx(
        [0] * (hls.segment_count - audio_end), abs=1e-6
    )
    assert encodes.opened == [0]


async def test_listed_segments_past_the_audio_of_a_source_at_playback_pace_are_answered_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source is read out with the last segment that has audio, and the rest follows."""
    _, fragment = await encode_silence(FLAC_16)
    _pace_on_the_loop_clock(monkeypatch)
    hls = HlsStream(
        PCM_16,
        FLAC_16,
        60 * 44100,
        REALTIME_HEAD_START,
        lambda: encodes.read_out(),
        "Long Run",
        _LOGGER,
        realtime=True,
    )
    # the player fetches the init segment first, which encodes the silence of the end segments
    await hls.init_segment()
    with virtual_loop_clock():
        encodes = _PacedEncodes(hls, fragment, SOURCE_BURST, length=30.25)
        times = await _fetch_listed(hls, encodes)
        await _close(hls)

    assert hls.audio_end == 16
    # the speaker has every listed segment as soon as it can ask for them
    assert times[-1][1] - times[15][1] == pytest.approx(14 * SONOS_NEXT_REQUEST, abs=1e-6)
    assert [answered - asked for asked, answered in times[16:]] == pytest.approx([0] * 14, abs=1e-6)
