"""Tests for the live HLS stream a stream without a length is served as."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import numpy as np
import pytest
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams import live_hls_stream
from music_assistant.controllers.streams.hls_stream import (
    Mp4Splitter,
    encode_format_of,
    encoder_args,
)
from music_assistant.controllers.streams.live_hls_stream import (
    LIVE_SEGMENT_SECONDS,
    LiveHlsStream,
)
from music_assistant.helpers.ffmpeg import check_ffmpeg_version, get_ffmpeg_stream

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

PCM_16 = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16)
FLAC_16 = AudioFormat(content_type=ContentType.FLAC, sample_rate=44100, bit_depth=16)
LOGGER = logging.getLogger("test.live_hls")
# the encodes made for these tests, by their length
_ENCODES: dict[float, bytes] = {}


def _tone(seconds: float) -> bytes:
    """
    Make 16 bit stereo audio at 44.1 kHz that differs from one moment to the next.

    :param seconds: Length of the audio.
    """
    time = np.arange(round(seconds * 44100)) / 44100
    signal = 0.3 * np.sin(2 * np.pi * 440 * time) + 0.1 * np.sin(2 * np.pi * 3001 * time)
    return (np.stack([signal, signal[::-1]], axis=1) * 32767).astype("<i2").tobytes()


async def _encoded(seconds: float) -> bytes:
    """
    Return audio of a length encoded as a live HLS stream is, in fragments of a segment each.

    :param seconds: Length of the audio.
    """
    if seconds not in _ENCODES:

        async def _pcm() -> AsyncGenerator[bytes]:
            yield _tone(seconds)

        _ENCODES[seconds] = b"".join(
            [
                chunk
                async for chunk in get_ffmpeg_stream(
                    audio_input=_pcm(),
                    input_format=PCM_16,
                    output_format=encode_format_of(FLAC_16),
                    extra_output_args=encoder_args(44100, LIVE_SEGMENT_SECONDS),
                )
            ]
        )
    return _ENCODES[seconds]


class _Encode:
    """An encode that hands over its bytes as they are read, and can hold back its end."""

    def __init__(self, data: bytes, hold_after: int | None = None) -> None:
        """
        Initialize the encode.

        :param data: The bytes of the encode.
        :param hold_after: The fragments after which it waits until `go_on` is set.
        """
        self._data = data
        self._hold_after = hold_after
        self.go_on = asyncio.Event()
        self.closed = False
        self.fragments_handed = 0

    async def run(self) -> AsyncGenerator[bytes]:
        """Hand over the encode one fragment at a time, then end."""
        splitter = Mp4Splitter()
        try:
            for start in range(0, len(self._data), 4096):
                chunk = self._data[start : start + 4096]
                self.fragments_handed += len(splitter.feed(chunk))
                yield chunk
                if self._hold_after is not None and self.fragments_handed >= self._hold_after:
                    await self.go_on.wait()
        finally:
            self.closed = True


def _connected() -> bool:
    """Report a player that stays."""
    return True


def _gone() -> bool:
    """Report a player that left: a request waits for nothing."""
    return False


async def _settle() -> None:
    """Let the encode cut what it may cut."""
    for _ in range(20):
        await asyncio.sleep(0.01)


async def _close(live: LiveHlsStream) -> None:
    """
    Close a live stream, and wait until its encode has ended.

    :param live: The stream.
    """
    task = live._task
    live.close()
    if task is not None:
        await asyncio.gather(task, return_exceptions=True)


def _reference_playlist(durations: list[float], window: bool, ended: bool) -> str:
    """
    Return the playlist a live stream gives for the segments cut so far, built line by line.

    :param durations: The length of every segment cut, by number.
    :param window: Whether the stream lists only its last minute.
    :param ended: Whether the encode ended.
    """
    first = max(len(durations) - 20, 0) if window else 0
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-TARGETDURATION:3"]
    lines.append(f"#EXT-X-MEDIA-SEQUENCE:{first}")
    if not window:
        lines.append("#EXT-X-PLAYLIST-TYPE:EVENT")
    lines += ["#EXT-X-INDEPENDENT-SEGMENTS", '#EXT-X-MAP:URI="init.mp4"']
    for index in range(first, len(durations)):
        lines += [f"#EXTINF:{durations[index]:.6f},", f"{index}.m4s"]
    if ended:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


@pytest.fixture(autouse=True)
async def _ffmpeg() -> None:
    """Check ffmpeg before an encode is started."""
    await check_ffmpeg_version()


async def test_the_first_playlist_lists_the_first_segment_once_it_is_cut() -> None:
    """A player only ever gets a segment whose audio exists."""
    data = await _encoded(25)
    encode = _Encode(data, hold_after=0)
    live = LiveHlsStream(44100, 3, lambda: True, LOGGER)
    live.start(encode.run())

    playlist = asyncio.create_task(live.playlist(_connected))
    await _settle()
    assert not playlist.done()
    encode.go_on.set()

    lines = (await playlist).splitlines()
    assert lines[:7] == [
        "#EXTM3U",
        "#EXT-X-VERSION:7",
        "#EXT-X-TARGETDURATION:3",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:EVENT",
        "#EXT-X-INDEPENDENT-SEGMENTS",
        '#EXT-X-MAP:URI="init.mp4"',
    ]
    assert lines[7:9] == ["#EXTINF:3.000000,", "0.m4s"]
    assert "#EXT-X-ENDLIST" not in lines
    splitter = Mp4Splitter()
    splitter.feed(data)
    assert await live.init_segment(_connected) == bytes(splitter.init)
    await _close(live)


@pytest.mark.parametrize(("head_start", "cut_at_once"), [(3, 1), (10, 4), (13, 5)])
async def test_the_encode_waits_for_its_player(head_start: float, cut_at_once: int) -> None:
    """It runs its head start, in whole segments, past the newest segment a player asked for."""
    encode = _Encode(await _encoded(25))
    live = LiveHlsStream(44100, head_start, lambda: True, LOGGER)
    live.start(encode.run())

    await _settle()
    assert len(live._durations) == cut_at_once
    assert await live.segment(0, _connected) is not None
    await _settle()
    assert len(live._durations) == cut_at_once + 1
    assert await live.segment(1, _connected) is not None
    await _settle()
    assert len(live._durations) == cut_at_once + 2
    assert not live.ended
    await _close(live)
    assert encode.closed


async def test_a_paused_player_resumes_in_the_segments_kept_for_it() -> None:
    """The segments a player may resume in are kept; older ones are given up."""
    live = LiveHlsStream(44100, 3, lambda: True, LOGGER)
    live.start(_Encode(await _encoded(40)).run())
    await _settle()

    for index in range(13):
        assert await live.segment(index, _connected) is not None
        await _settle()

    # the segments of 30 seconds before the newest one asked for
    assert await live.segment(1, _connected) is None
    assert await live.segment(2, _connected) is not None
    assert await live.segment(5, _connected) is not None
    await _close(live)


async def test_the_playlist_of_a_window_lists_its_last_minute() -> None:
    """A stream with a window runs with its source and lists its last segments of 3 seconds."""
    live = LiveHlsStream(44100, 5, lambda: True, LOGGER, window=True)
    assert live.head_start_seconds == 6
    live.start(_Encode(await _encoded(75.5)).run())
    await _settle()

    lines = (await live.playlist(_connected)).splitlines()

    assert len(live._durations) == 26
    assert "#EXT-X-MEDIA-SEQUENCE:6" in lines
    assert "#EXT-X-PLAYLIST-TYPE:EVENT" not in lines
    assert [line for line in lines if line.endswith(".m4s")] == [f"{i}.m4s" for i in range(6, 26)]
    assert await live.segment(5, _connected) is None
    assert await live.segment(6, _connected) is not None
    await _close(live)


async def test_the_end_of_the_encode_ends_the_playlist() -> None:
    """The last segment has its own length, and a player that got the end asks no more."""
    live = LiveHlsStream(44100, 3, lambda: True, LOGGER)
    live.start(_Encode(await _encoded(5.37)).run())
    await _settle()
    assert await live.segment(0, _connected) is not None
    await _settle()
    # the encode reads on to its end once the player asked for its last segment
    ended_before_the_last_ask = live.ended
    assert await live.segment(1, _connected) is not None
    await _settle()

    assert not ended_before_the_last_ask
    assert live.ended
    assert not live.in_use
    played_out_before_the_end_was_listed = live.played_out
    lines = (await live.playlist(_connected)).splitlines()
    assert lines[-5:] == [
        "#EXTINF:3.000000,",
        "0.m4s",
        "#EXTINF:2.370000,",
        "1.m4s",
        "#EXT-X-ENDLIST",
    ]
    assert not played_out_before_the_end_was_listed
    assert live.played_out
    # the player plays out what it holds
    assert await live.segment(1, _connected) is not None
    await _close(live)


@pytest.mark.parametrize("window", [False, True])
async def test_the_playlist_lists_the_segments_cut_so_far(
    monkeypatch: pytest.MonkeyPatch, window: bool
) -> None:
    """The playlist lists the segments cut, before the first one, while it runs and at its end."""
    # a fragment stands for its number of samples here
    monkeypatch.setattr(live_hls_stream, "fragment_samples", lambda fragment: len(fragment))
    live = LiveHlsStream(44100, 3, lambda: True, LOGGER, window=window)
    durations: list[float] = []

    for index in range(25):
        assert await live.playlist(_gone) == _reference_playlist(durations, window, ended=False)
        samples = 132300 - index * 7
        live._add(bytes(samples))
        durations.append(samples / 44100)
    live.ended = True

    assert await live.playlist(_gone) == _reference_playlist(durations, window, ended=True)


async def test_a_segment_that_is_being_cut_is_waited_for() -> None:
    """A request for the next segment waits for it; one further on is not there."""
    encode = _Encode(await _encoded(11), hold_after=1)
    live = LiveHlsStream(44100, 3, lambda: True, LOGGER)
    live.start(encode.run())
    await _settle()

    assert await live.segment(3, _connected) is None
    request = asyncio.create_task(live.segment(1, _connected))
    await _settle()
    assert not request.done()
    encode.go_on.set()

    assert await request is not None
    await _close(live)


async def test_a_player_that_holds_every_listed_segment_waits_for_the_next_one() -> None:
    """A Sonos speaker that resumed a pause takes a playlist without a new segment as the end."""
    encode = _Encode(await _encoded(11), hold_after=1)
    live = LiveHlsStream(44100, 3, lambda: True, LOGGER)
    live.start(encode.run())
    await _settle()

    # a player that did not ask for every listed segment yet gets the playlist at once
    assert (await live.playlist(_connected)).endswith("\n0.m4s\n")
    assert await live.segment(0, _connected) is not None
    reload = asyncio.create_task(live.playlist(_connected))
    await _settle()
    assert not reload.done()
    encode.go_on.set()

    assert (await reload).endswith("\n0.m4s\n#EXTINF:3.000000,\n1.m4s\n")
    await _close(live)


async def test_a_stream_that_is_no_longer_wanted_ends() -> None:
    """A stream whose playback session moved on ends its encode and gives up its segments."""
    wanted = True
    encode = _Encode(await _encoded(35))
    live = LiveHlsStream(44100, 10, lambda: wanted, LOGGER)
    live.start(encode.run())
    await _settle()

    wanted = False
    assert await live.segment(0, _connected) is not None
    await _settle()

    assert encode.closed
    assert live.ended
    assert live._segments == {}
    assert not live.wanted()


async def test_a_stream_nobody_asks_for_goes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A player that left, or paused longer than the pause timeout, asks for nothing."""
    monkeypatch.setattr(live_hls_stream, "IDLE_TIMEOUT", 0.1)
    monkeypatch.setattr(live_hls_stream, "_CHECK_INTERVAL", 0.02)
    encode = _Encode(await _encoded(35))
    live = LiveHlsStream(44100, 10, lambda: True, LOGGER)
    live.start(encode.run())

    await asyncio.sleep(0.3)

    assert encode.closed
    assert not live.in_use
    assert live._segments == {}


async def test_closing_the_stream_ends_its_encode() -> None:
    """A stream that is released ends its encode at once, also one that waits for audio."""
    encode = _Encode(await _encoded(35), hold_after=1)
    live = LiveHlsStream(44100, 10, lambda: True, LOGGER)
    live.start(encode.run())
    await _settle()

    await _close(live)

    assert encode.closed
    assert await live.segment(0, _connected) is None


async def test_an_encode_that_fails_ends_the_stream(caplog: pytest.LogCaptureFixture) -> None:
    """The player gets the end of what was cut, as with any other end of its audio."""
    data = await _encoded(35)

    async def _failing() -> AsyncGenerator[bytes]:
        async for chunk in _Encode(data[: len(data) // 2]).run():
            yield chunk
        raise RuntimeError("the source broke")

    live = LiveHlsStream(44100, 30, lambda: True, LOGGER)
    with caplog.at_level(logging.ERROR, logger="test.live_hls"):
        live.start(_failing())
        await _settle()

    assert live.ended
    assert (await live.playlist(_connected)).endswith("#EXT-X-ENDLIST\n")
    assert "The encode of a live HLS stream failed" in caplog.text
    await _close(live)
