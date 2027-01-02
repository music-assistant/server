"""Tests for the source of visualizer data."""

from __future__ import annotations

import asyncio
import struct
import sys
from dataclasses import replace
from itertools import pairwise
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
import pytest
from music_assistant_models.enums import MediaType, PlaybackState
from music_assistant_models.media_items import AudioFormat, MediaItemPalette

from music_assistant.controllers.player_queues.state import ReportedPosition
from music_assistant.controllers.streams.audio_buffer import (
    AudioBuffer,
    AudioBufferDiscarded,
    AudioBufferEOF,
)
from music_assistant.controllers.streams.constants import BufferMode
from music_assistant.controllers.streams.visualizer import (
    VisualizerColors,
    VisualizerFrame,
    VisualizerMessage,
    VisualizerReset,
    VisualizerSource,
    VisualizerTrack,
    VisualizerType,
)
from music_assistant.controllers.streams.visualizer.tap import (
    BACKLOG_PAST_SECONDS,
    DRAWING_LOUDNESS,
    GAIN_STEP_DB,
    HELD_SECONDS,
    LEAD_SECONDS,
    RESYNC_THRESHOLD_SECONDS,
    RING_PAST_SECONDS,
    SAMPLE_BYTES,
    WAVE_SAMPLES,
    Subscriber,
    Tap,
    TrackCursor,
    palette_payload,
    pcm_to_mono,
    pcm_to_visualizer_audio,
    server_now_us,
    visualizer_sample_rate,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    user_auth_context,
)
from music_assistant.models.audio_analysis import AudioAnalysisData

if TYPE_CHECKING:
    from collections.abc import Iterator

PCM_FORMAT = AudioFormat(sample_rate=44100, bit_depth=16, channels=2)
FRAMES_PER_SECOND = 44100 // WAVE_SAMPLES
IDLE_POLL_SECONDS = "music_assistant.controllers.streams.visualizer.tap.IDLE_POLL_SECONDS"
ANALYSIS_RETRY_SECONDS = "music_assistant.controllers.streams.visualizer.tap.ANALYSIS_RETRY_SECONDS"
SERVER_NOW_US = "music_assistant.controllers.streams.visualizer.tap.server_now_us"


@pytest.fixture
def clock() -> Iterator[Mock]:
    """Hold the server's clock still, at its return value."""
    with patch(SERVER_NOW_US, return_value=1_000_000_000) as now_us:
        yield now_us


@pytest.fixture
def without_features() -> Iterator[None]:
    """Run as a server without aiosendspin, so only waveform frames come out of the audio."""
    with patch.dict(sys.modules, {"aiosendspin": None}):
        yield


def _stereo_pcm(mono_values: list[int], *, dangling_sample: bool = False) -> bytes:
    """Build interleaved 16-bit stereo PCM from mono values, duplicated across L/R."""
    samples: list[int] = []
    for value in mono_values:
        samples.extend((value, value))
    if dangling_sample:
        # One unpaired sample: the reshape would fail without the drop guard.
        samples.append(0)
    return struct.pack(f"<{len(samples)}h", *samples)


def _source() -> VisualizerSource:
    """Return a source in an inert server, that looks for no analysis."""
    source = VisualizerSource(Mock(), Mock())
    source._schedule_analysis = Mock()  # type: ignore[method-assign]
    # no player, so a palette sync has nothing to fan out
    source.mass.players.get_player = Mock(return_value=None)  # type: ignore[method-assign]
    source.mass.player_queues.reported_position = Mock(return_value=None)  # type: ignore[method-assign]
    source.mass.streams.audio.get_source_loudness = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda streamdetails: streamdetails.loudness
    )
    return source


def _item(loudness: float | None = None, item_id: str = "item-1") -> Mock:
    """Return a track of 200 seconds in a queue, with its loudness in LUFS when that is known."""
    streamdetails = Mock(loudness=loudness, media_type=MediaType.TRACK)
    return Mock(queue_item_id=item_id, duration=200, streamdetails=streamdetails)


def _buffer(**fields: Any) -> Mock:
    """Return the buffer of a track, with the given fields."""
    defaults: dict[str, Any] = {
        "first_readable_chunk": 0,
        "is_live_stream": False,
        "pcm_format": PCM_FORMAT,
        "read_chunk_for_analysis": AsyncMock(return_value=_stereo_pcm([0] * 44100)),
    }
    return Mock(spec=AudioBuffer, **{**defaults, **fields})


class _PlayingQueue:
    """A queue that plays on from the position it is given."""

    queue_id = "queue-1"
    playback_speed = 1.0

    def __init__(self, position: float) -> None:
        self._start_us = server_now_us() - int(position * 1_000_000)

    @property
    def corrected_elapsed_time(self) -> float:
        """Return the position as of now."""
        return (server_now_us() - self._start_us) / 1_000_000


def _play(source: VisualizerSource, buffer: Any, position: float, item: Mock | None = None) -> None:
    """Let the source find a player that plays an item from the given buffer."""
    found = (_PlayingQueue(position), item or _item(), buffer)
    source._playing_source = Mock(return_value=found)  # type: ignore[method-assign]


def _watch(tap: Tap, *types: VisualizerType) -> list[VisualizerMessage]:
    """Return the list that collects what a subscriber of the given types gets."""
    messages: list[VisualizerMessage] = []
    tap.subscribers.append(Subscriber(frozenset(types or VisualizerType), messages.append))
    return messages


def _cursor(next_chunk: int = 0, anchor_us: int = 0, speed: float = 1.0) -> TrackCursor:
    """Return a cursor positioned at the start of a chunk."""
    return TrackCursor(
        item_id="item-1",
        anchor_us=anchor_us,
        next_chunk=next_chunk,
        sample_rate=44100,
        speed=speed,
    )


def _audio(value: int = 0, seconds: float = 1) -> bytes:
    """Return audio of one level, as a tap holds it."""
    return struct.pack("<h", value) * int(44100 * seconds)


def _wave(timestamp_us: int) -> VisualizerFrame:
    """Return a waveform frame that is heard at the given time."""
    return VisualizerFrame(VisualizerType.WAVEFORM, timestamp_us, b"\x80" * WAVE_SAMPLES)


def _frames(messages: list[VisualizerMessage], kind: VisualizerType) -> list[VisualizerFrame]:
    """Return the frames of one type out of the messages a subscriber got."""
    return [m for m in messages if isinstance(m, VisualizerFrame) and m.type is kind]


def test_mono_fold_averages_channels() -> None:
    """A stereo chunk folds to one sample per frame, scaled into -1.0..1.0."""
    mono = pcm_to_mono(_stereo_pcm([0, 16384, -16384]), PCM_FORMAT)
    assert mono.size == 3
    assert mono[0] == 0.0
    assert round(float(mono[1]), 3) == 0.5
    assert round(float(mono[2]), 3) == -0.5


def test_mono_fold_drops_a_dangling_sample() -> None:
    """A truncated chunk loses its unpaired sample instead of failing the reshape."""
    assert pcm_to_mono(_stereo_pcm([0, 0], dangling_sample=True), PCM_FORMAT).size == 2


def test_mono_fold_reads_packed_24_bit() -> None:
    """24-bit PCM has no numpy dtype, so its sign handling is worth pinning down."""
    fmt = AudioFormat(sample_rate=44100, bit_depth=24, channels=1)
    # 0, +full scale - 1, -full scale
    data = b"\x00\x00\x00" + b"\xff\xff\x7f" + b"\x00\x00\x80"
    mono = pcm_to_mono(data, fmt)
    assert mono[0] == 0.0
    assert round(float(mono[1]), 3) == 1.0
    assert round(float(mono[2]), 3) == -1.0


@pytest.mark.parametrize(
    ("sample_rate", "expected"),
    [(44100, 44100), (48000, 48000), (88200, 44100), (96000, 48000), (192000, 48000)],
)
def test_hi_res_audio_is_brought_down_to_48_khz(sample_rate: int, expected: int) -> None:
    """A higher rate is divided by a whole number, each sample the average of those it replaces."""
    fmt = AudioFormat(sample_rate=sample_rate, bit_depth=16, channels=1)
    divider = sample_rate // expected
    # one second that climbs by one step per sample that is left
    second = np.repeat(np.arange(expected) % 1000, divider)
    second += np.tile(np.arange(divider), expected)
    audio = np.frombuffer(pcm_to_visualizer_audio(second.astype("<i2").tobytes(), fmt), "<i2")
    assert visualizer_sample_rate(sample_rate) == expected
    assert audio.size == expected
    wanted = np.arange(expected) % 1000 + (divider - 1) / 2
    assert np.abs(audio - wanted).max() <= 1


def test_renders_one_frame_per_1024_samples() -> None:
    """A second of audio yields a frame per full window, keeping the remainder back."""
    cursor = _cursor()
    frames = _source()._render_second(cursor, 0, _audio(), False)
    assert len(frames) == FRAMES_PER_SECOND
    assert all(len(frame.data) == WAVE_SAMPLES for frame in frames)
    assert len(cursor.carry) == 44100 % WAVE_SAMPLES * SAMPLE_BYTES


def test_frame_is_stamped_at_the_end_of_its_window() -> None:
    """A frame plays out at the anchor plus the media time its last sample sits at."""
    cursor = _cursor(next_chunk=10, anchor_us=1_000_000)
    (frame,) = _source()._render_second(cursor, 10, _audio(seconds=WAVE_SAMPLES / 44100), False)
    assert frame.type is VisualizerType.WAVEFORM
    # chunk 10 is media second 10, plus one 1024-sample window
    expected_media = 10 + WAVE_SAMPLES / 44100
    assert frame.timestamp_us == 1_000_000 + int(expected_media * 1_000_000)


def test_carry_continues_into_the_next_chunk() -> None:
    """Samples left over from a chunk complete the first window of the next one."""
    source = _source()
    cursor = _cursor()
    frames = source._render_second(cursor, 0, _audio(), False)
    frames += source._render_second(cursor, 1, _audio(), False)
    # windows tile the two seconds end to end, rather than restarting per chunk
    assert len(frames) == (2 * 44100) // WAVE_SAMPLES
    assert frames[-1].timestamp_us == int(len(frames) * WAVE_SAMPLES / 44100 * 1_000_000)


def test_carry_is_dropped_when_the_next_chunk_is_elsewhere() -> None:
    """After a hole the leftover belongs to audio we are no longer continuing from."""
    source = _source()
    cursor = _cursor()
    source._render_second(cursor, 0, _audio(), False)
    assert cursor.carry
    frames = source._render_second(cursor, 60, _audio(), False)
    assert frames[0].timestamp_us == int((60 + WAVE_SAMPLES / 44100) * 1_000_000)


@pytest.mark.parametrize(("value", "expected"), [(0, 0x80), (32767, 0xFF), (-32767, 0x01)])
def test_waveform_samples_are_offset_binary(value: int, expected: int) -> None:
    """Silence sits at 0x80, so a viewer reads the waveform without knowing the scale."""
    frames = _source()._render_second(_cursor(), 0, _audio(value), False)
    assert set(frames[0].data) == {expected}


@pytest.mark.parametrize("speed", [1.0, 1.5])
def test_features_follow_the_audio_at_any_speed(speed: float) -> None:
    """Spectrum and loudness come 30 times per second of audio, each at the moment it is heard."""
    pytest.importorskip("aiosendspin")
    source = _source()
    cursor = _cursor(anchor_us=5_000_000, speed=speed)
    tone = np.sin(2 * np.pi * 1000 * np.arange(44100 * 3) / 44100) * 16384
    frames: list[VisualizerFrame] = []
    for chunk in range(3):
        audio = tone[chunk * 44100 : (chunk + 1) * 44100].astype("<i2").tobytes()
        second = source._render_second(cursor, chunk, audio, True)
        # in the order they are heard, whatever their type
        assert [f.timestamp_us for f in second] == sorted(f.timestamp_us for f in second)
        frames += second

    spectra = [frame for frame in frames if frame.type is VisualizerType.SPECTRUM]
    loudness = [frame for frame in frames if frame.type is VisualizerType.LOUDNESS]
    # an extractor that starts over every second would miss a frame or more at each start
    assert len(spectra) == len(loudness) == 89
    steps = np.diff([frame.timestamp_us for frame in spectra])
    assert np.abs(steps - 1_000_000 / 30 / speed).max() < 10
    assert frames[-1].timestamp_us <= 5_000_000 + 3_000_000 / speed
    # the tone lands in the same band all the time, and in the lower half of the mel scale
    levels = [np.frombuffer(frame.data, ">u2") for frame in spectra]
    assert {level.size for level in levels} == {64}
    assert len({int(level.argmax()) for level in levels}) == 1
    assert 10 < int(levels[0].argmax()) < 32
    assert all(len(frame.data) == 2 for frame in loudness)


def test_an_onset_gives_a_peak_at_its_moment() -> None:
    """The first peak frame comes when a sound starts, and it is the strongest."""
    pytest.importorskip("aiosendspin")
    source = _source()
    cursor = _cursor()
    frames = source._render_second(cursor, 0, _audio(), True)
    assert not [frame for frame in frames if frame.type is VisualizerType.PEAK]
    onset = _audio(seconds=0.5) + _audio(20000, seconds=0.5)
    frames = source._render_second(cursor, 1, onset, True)
    first, *others = [frame for frame in frames if frame.type is VisualizerType.PEAK]
    assert abs(first.timestamp_us - 1_500_000) < 50_000
    assert len(first.data) == 1
    assert all(1 <= peak.data[0] < first.data[0] for peak in others)


@pytest.mark.usefixtures("without_features")
def test_only_the_waveform_comes_out_of_the_audio_without_aiosendspin() -> None:
    """A server without aiosendspin still draws the waveform."""
    frames = _source()._render_second(_cursor(), 0, _audio(), True)
    assert {frame.type for frame in frames} == {VisualizerType.WAVEFORM}


async def test_features_are_only_made_while_someone_asks_for_them() -> None:
    """Who only wants the waveform costs no analysis, and one who joins gets it on time."""
    pytest.importorskip("aiosendspin")
    source = _source()
    tap = Tap("player-1")
    cursor = _cursor(anchor_us=server_now_us())
    tap.held.extend((chunk, _audio()) for chunk in range(4))
    waves = _watch(tap, VisualizerType.WAVEFORM)
    await source._render_due(tap, cursor, _item())
    assert waves
    assert cursor.features is None

    for joined_in in (1, 3):
        levels = _watch(tap, VisualizerType.LOUDNESS)
        await source._render_due(tap, cursor, _item())
        media = [
            (f.timestamp_us - cursor.anchor_us) / 1e6
            for f in _frames(levels, VisualizerType.LOUDNESS)
        ]
        assert media[0] >= joined_in
        assert media[-1] <= joined_in + 1
        tap.subscribers.pop()
        await source._render_due(tap, cursor, _item())


@pytest.mark.parametrize(
    ("loudness", "level", "drawn"),
    [
        (DRAWING_LOUDNESS, 8192, 8192),
        # a tenth of the power or ten times as much is a factor 3.16 in the samples
        (DRAWING_LOUDNESS - 10, 2591, 8192),
        (DRAWING_LOUDNESS + 10, 25905, 8192),
        # no one knows how loud it is
        (None, 8192, 8192),
        # what no longer fits is cut off
        (DRAWING_LOUDNESS - 10, 16384, 32767),
        (DRAWING_LOUDNESS - 10, -16384, -32767),
    ],
)
async def test_every_track_is_drawn_at_the_same_level(
    loudness: float | None, level: int, drawn: int
) -> None:
    """A quiet track looks like a loud one, and one of unknown loudness is left as it is."""
    source = _source()
    tap = Tap("player-1")
    messages = _watch(tap, VisualizerType.WAVEFORM)
    audio = _stereo_pcm([level] * 44100)
    buffer = _buffer(read_chunk_for_analysis=AsyncMock(return_value=audio))
    _play(source, buffer, 0.0, _item(loudness))
    await source._read_once(tap, await source._read_once(tap, None))
    (sample,) = {
        sample for frame in _frames(messages, VisualizerType.WAVEFORM) for sample in frame.data
    }
    assert sample == round(drawn / 32767 * 127 + 128)


@pytest.mark.parametrize("off", [2.5, -2.5])
async def test_the_level_moves_slowly_once_the_loudness_gets_known(off: float) -> None:
    """A measurement that comes in while a track plays does not make the picture jump."""
    source = _source()
    tap = Tap("player-1")
    messages = _watch(tap, VisualizerType.WAVEFORM)
    cursor = _cursor(anchor_us=server_now_us())
    tap.held.extend((chunk, _audio(8192)) for chunk in range(5))
    item = _item()
    gains = []
    for _ in range(5):
        await source._render_due(tap, cursor, item)
        gains.append(cursor.gain)
        item.streamdetails.loudness = DRAWING_LOUDNESS - off
    step = GAIN_STEP_DB if off > 0 else -GAIN_STEP_DB
    assert gains == [0.0, step, 2 * step, off, off]
    last = _frames(messages, VisualizerType.WAVEFORM)[-1].data[-1]
    assert last == round(8192 * 10 ** (off / 20) / 32767 * 127 + 128)


def test_spectrum_and_loudness_are_those_of_the_level_it_is_drawn_at() -> None:
    """Ten decibels is a sixth of their scale."""
    pytest.importorskip("aiosendspin")
    source = _source()
    tone = np.sin(2 * np.pi * 1000 * np.arange(44100) / 44100) * 3277
    audio = tone.astype("<i2").tobytes()
    as_it_is = source._render_second(_cursor(), 0, audio, True)
    raised = source._render_second(_cursor(), 0, audio, True, 10.0)
    for kind in (VisualizerType.SPECTRUM, VisualizerType.LOUDNESS):
        before = np.array([np.frombuffer(f.data, ">u2").max() for f in as_it_is if f.type is kind])
        after = np.array([np.frombuffer(f.data, ">u2").max() for f in raised if f.type is kind])
        assert before.size
        assert (after - before.astype(float)) / 65535 == pytest.approx(1 / 6, abs=0.01)


def test_align_keeps_a_cursor_that_still_matches() -> None:
    """A cursor on the same track, in step with the queue, is left alone."""
    source = _source()
    tap = Tap("player-1")
    item = Mock(queue_item_id="item-1")
    buffer = _buffer()
    cursor = source._align(tap, None, item, 5.0, buffer)
    assert source._align(tap, cursor, item, 5.0, buffer) is cursor


def test_align_re_anchors_on_a_track_change() -> None:
    """A new queue item drops what was scheduled from the old track's timeline."""
    source = _source()
    tap = Tap("player-1")
    buffer = _buffer()
    cursor = source._align(tap, None, Mock(queue_item_id="item-1"), 30.0, buffer)
    tap.ring.append(_wave(0))
    tap.held.append((30, _audio()))
    messages = _watch(tap)
    new_cursor = source._align(tap, cursor, Mock(queue_item_id="item-2"), 0.0, buffer)
    assert new_cursor is not cursor
    assert new_cursor.next_chunk == 0
    assert not tap.ring
    assert not tap.held
    assert messages == [VisualizerReset(playing=True, sample_rate=44100)]


def test_align_re_anchors_on_a_seek() -> None:
    """A playhead that jumps away from the anchored timeline restarts the cursor."""
    source = _source()
    tap = Tap("player-1")
    item = Mock(queue_item_id="item-1")
    buffer = _buffer()
    cursor = source._align(tap, None, item, 5.0, buffer)
    new_cursor = source._align(tap, cursor, item, 120.0, buffer)
    assert new_cursor is not cursor
    assert new_cursor.playhead() == pytest.approx(120.0, abs=0.1)


def test_align_tells_the_sample_rate_the_waveform_has() -> None:
    """A hi-res buffer announces the rate it is brought down to, and a new rate a new timeline."""
    source = _source()
    tap = Tap("player-1")
    item = Mock(queue_item_id="item-1")
    messages = _watch(tap)
    cursor = source._align(tap, None, item, 5.0, _buffer())
    hi_res = _buffer(pcm_format=AudioFormat(sample_rate=192000, bit_depth=24, channels=2))
    assert source._align(tap, cursor, item, 5.0, hi_res) is not cursor
    assert messages == [
        VisualizerReset(playing=True, sample_rate=44100),
        VisualizerReset(playing=True, sample_rate=48000),
    ]


def test_align_starts_inside_the_retained_window() -> None:
    """A rolling buffer that has discarded the playhead is picked up where it starts."""
    source = _source()
    item = Mock(queue_item_id="item-1")
    cursor = source._align(Tap("player-1"), None, item, 5.0, _buffer(first_readable_chunk=90))
    assert cursor.next_chunk == 90


@pytest.mark.usefixtures("clock")
def test_align_catches_up_without_resetting_when_eviction_overtakes_the_cursor() -> None:
    """A cursor still on the same timeline just catches up to eviction, no reset."""
    source = _source()
    tap = Tap("player-1")
    item = Mock(queue_item_id="item-1")
    cursor = source._align(tap, None, item, 5.0, _buffer())
    kept = _wave(0)
    tap.ring.append(kept)
    messages = _watch(tap)
    caught_up = source._align(tap, cursor, item, 5.0, _buffer(first_readable_chunk=50))
    assert caught_up is cursor
    assert caught_up.next_chunk == 50
    assert kept in tap.ring
    assert not messages


def test_align_starts_over_when_a_station_is_joined_again() -> None:
    """A station that is asked for or opened again starts a new timeline at any position."""
    source = _source()
    tap = Tap("player-1")
    item = Mock(queue_item_id="item-1")
    station = _buffer(is_live_stream=True, reader_start=0)
    cursor = source._align(tap, None, item, 1.0, station)
    assert source._align(tap, cursor, item, 1.0, station) is cursor
    # asked for again after a second: less than the jitter in a reported position
    station.reader_start = 2
    station.first_readable_chunk = 2
    joined = source._align(tap, cursor, item, 0.0, station)
    assert joined is not cursor
    assert joined.next_chunk == 2
    # another connection to the station numbers its chunks from zero again
    reopened = _buffer(is_live_stream=True, reader_start=2, first_readable_chunk=2)
    assert source._align(tap, joined, item, 0.0, reopened) is not joined


def test_playhead_tracks_playback_speed() -> None:
    """At 2x, media time advances two seconds per wall-clock second from the anchor."""
    cursor = _cursor(anchor_us=server_now_us() - 10_000_000)
    cursor.speed = 2.0
    assert abs(cursor.playhead() - 20.0) < 0.1
    # and the inverse mapping stamps media second 20 at (roughly) now
    assert abs(cursor.media_to_clock_us(20.0) - server_now_us()) < 100_000


def test_align_keeps_a_speed_aware_cursor_in_step() -> None:
    """A cursor anchored at 2x stays matched against a queue advancing in media-time."""
    source = _source()
    tap = Tap("player-1")
    item = Mock(queue_item_id="item-1")
    buffer = _buffer()
    cursor = source._align(tap, None, item, 10.0, buffer, 2.0)
    assert cursor.speed == 2.0
    assert source._align(tap, cursor, item, 10.0, buffer, 2.0) is cursor


@pytest.mark.usefixtures("clock")
def test_align_scales_the_resync_threshold_by_speed() -> None:
    """At 2x, the time a player takes to start inflates by the speed factor in media time."""
    source = _source()
    tap = Tap("player-1")
    item = Mock(queue_item_id="item-1")
    buffer = _buffer()
    cursor = source._align(tap, None, item, 20.0, buffer, 2.0)
    # as far back as the player can turn out to be
    assert cursor.next_chunk == 14
    # a 5s media-time gap is within the scaled 6s threshold, not a seek
    assert source._align(tap, cursor, item, 15.0, buffer, 2.0) is cursor
    # beyond the scaled threshold it is a seek and re-anchors
    assert source._align(tap, cursor, item, 8.0, buffer, 2.0) is not cursor


def test_align_re_anchors_on_a_speed_change() -> None:
    """A playback speed change remaps media time to the clock, so the cursor restarts."""
    source = _source()
    tap = Tap("player-1")
    item = Mock(queue_item_id="item-1")
    buffer = _buffer()
    cursor = source._align(tap, None, item, 10.0, buffer)
    new_cursor = source._align(tap, cursor, item, 10.0, buffer, 1.5)
    assert new_cursor is not cursor
    assert new_cursor.speed == 1.5


def test_a_player_that_started_later_moves_all_that_is_scheduled(clock: Mock) -> None:
    """Everything goes out again for the moment it is heard, and what was read ahead is kept."""
    source = _source()
    tap = Tap("player-1")
    item = Mock(queue_item_id="item-1")
    cursor = source._align(tap, None, item, 5.0, _buffer())
    wave = _wave(clock.return_value + 1_000_000)
    beat = VisualizerFrame(VisualizerType.BEAT, clock.return_value + 9_000_000, b"\x01")
    track = VisualizerTrack(start_us=clock.return_value - 5_000_000, bpm=128.0)
    tap.release([wave])
    tap.beats.append(beat)
    tap.track = track
    tap.held.append((10, _audio()))
    messages = _watch(tap)
    # asked to play 5 seconds ago, and heard since 4.4 seconds
    moved = source._align(tap, cursor, item, 5.0, _buffer(), reported=ReportedPosition(4.4, 0))
    assert moved is cursor
    assert cursor.playhead() == pytest.approx(4.4)
    assert messages == [
        VisualizerReset(playing=True, sample_rate=44100),
        replace(track, start_us=clock.return_value - 4_400_000),
        replace(wave, timestamp_us=wave.timestamp_us + 600_000),
        replace(beat, timestamp_us=beat.timestamp_us + 600_000),
    ]
    assert tap.backlog() == messages
    assert [chunk for chunk, _ in tap.held] == [10]


def test_a_timeline_that_moves_later_leaves_no_hole(clock: Mock) -> None:
    """What was heard already on the old timeline is due again, however far that moves."""
    source = _source()
    tap = Tap("player-1")
    item = Mock(queue_item_id="item-1")
    now_us = clock.return_value
    cursor = source._align(tap, None, item, 10.0, _buffer())
    for second in range(-10, int(LEAD_SECONDS)):
        tap.release([_wave(now_us + second * 1_000_000 + ms * 1000) for ms in range(0, 1000, 20)])
    messages = _watch(tap)
    position = 10.0 - RESYNC_THRESHOLD_SECONDS
    source._align(tap, cursor, item, 10.0, _buffer(), reported=ReportedPosition(position, 0))
    heard_at = [frame.timestamp_us for frame in _frames(messages, VisualizerType.WAVEFORM)]
    assert heard_at[0] == now_us - int(BACKLOG_PAST_SECONDS * 1_000_000)
    assert {later - sooner for sooner, later in pairwise(heard_at)} == {20_000}


@pytest.mark.usefixtures("clock")
@pytest.mark.parametrize(
    ("position", "margin", "expected"),
    [
        # one that seems behind can have taken a while to get here
        (4.8, 0, 5.0),
        (4.7, 0, 4.7),
        (5.05, 0, 5.0),
        (5.2, 0, 5.2),
        # within the margin the player can be right where the timeline says it is
        (4.3, 0.5, 5.0),
        (4.1, 0.5, 4.6),
        (5.55, 0.5, 5.0),
        (5.9, 0.5, 5.4),
    ],
)
def test_a_later_report_moves_the_timeline_as_far_as_it_proves_it_wrong(
    position: float, margin: float, expected: float
) -> None:
    """Reports that differ a little from each other leave the timeline alone."""
    source = _source()
    tap = Tap("player-1")
    item = Mock(queue_item_id="item-1")
    buffer = _buffer()
    cursor = source._align(tap, None, item, 5.3, buffer, reported=ReportedPosition(5.0, 0))
    assert cursor.playhead() == pytest.approx(5.0)
    messages = _watch(tap)
    source._align(tap, cursor, item, 5.3, buffer, reported=ReportedPosition(position, margin))
    assert cursor.playhead() == pytest.approx(expected)
    assert bool(messages) is (expected != 5.0)


@pytest.mark.usefixtures("clock")
def test_the_first_report_counts_in_full() -> None:
    """The position of the queue is no reason to doubt the player, whatever its margin."""
    source = _source()
    tap = Tap("player-1")
    item = Mock(queue_item_id="item-1")
    cursor = source._align(tap, None, item, 5.0, _buffer())
    source._align(tap, cursor, item, 5.0, _buffer(), reported=ReportedPosition(4.8, 0.5))
    assert cursor.playhead() == pytest.approx(4.8)


@pytest.mark.usefixtures("clock")
def test_the_position_of_the_queue_counts_until_the_player_reports_one() -> None:
    """A queue that corrects itself moves the timeline, unless the player told where it is."""
    source = _source()
    tap = Tap("player-1")
    item = Mock(queue_item_id="item-1")
    buffer = _buffer()
    cursor = source._align(tap, None, item, 5.0, buffer)
    source._align(tap, cursor, item, 4.5, buffer)
    assert cursor.playhead() == pytest.approx(4.5)
    source._align(tap, cursor, item, 4.5, buffer, reported=ReportedPosition(4.2, 0))
    source._align(tap, cursor, item, 4.5, buffer)
    assert cursor.playhead() == pytest.approx(4.2)


@pytest.mark.usefixtures("clock")
def test_a_report_from_before_a_seek_does_not_count() -> None:
    """A player can take a moment to go where it is sent, and tells where it was until then."""
    source = _source()
    tap = Tap("player-1")
    item = Mock(queue_item_id="item-1")
    buffer = _buffer()
    before = ReportedPosition(5.0, 0)
    cursor = source._align(tap, None, item, 5.0, buffer, reported=before)
    after_seek = source._align(tap, cursor, item, 100.0, buffer, reported=before)
    assert after_seek is not cursor
    source._align(tap, after_seek, item, 100.0, buffer, reported=before)
    assert after_seek.playhead() == pytest.approx(100.0)
    source._align(tap, after_seek, item, 100.0, buffer, reported=ReportedPosition(99.3, 0))
    assert after_seek.playhead() == pytest.approx(99.3)


def test_a_reported_position_in_a_station_counts_from_where_its_reader_joined(clock: Mock) -> None:
    """A station that plays later than asked moves too, and keeps the seconds it let go of."""
    source = _source()
    tap = Tap("player-1")
    item = Mock(queue_item_id="item-1")
    station = _buffer(is_live_stream=True, reader_start=98, first_readable_chunk=98)
    cursor = source._align(tap, None, item, 1.0, station)
    wave = _wave(clock.return_value)
    tap.release([wave])
    cursor.next_chunk = station.first_readable_chunk = 120
    source._align(tap, cursor, item, 1.0, station, reported=ReportedPosition(0.3, 0))
    assert cursor.playhead() == pytest.approx(98.3)
    assert cursor.next_chunk == 120
    assert [frame.timestamp_us for frame in tap.ring] == [wave.timestamp_us + 700_000]


def test_a_timeline_moves_on_the_clock_at_any_speed(clock: Mock) -> None:
    """At 2x, a player that is four media seconds behind is heard two seconds later."""
    source = _source()
    tap = Tap("player-1")
    item = Mock(queue_item_id="item-1")
    cursor = source._align(tap, None, item, 20.0, _buffer(), 2.0)
    wave = _wave(clock.return_value)
    tap.release([wave])
    source._align(tap, cursor, item, 20.0, _buffer(), 2.0, ReportedPosition(16.0, 0))
    assert [frame.timestamp_us for frame in tap.ring] == [wave.timestamp_us + 2_000_000]
    # of the two seconds it then seems behind, one can be the margin of its report
    source._align(tap, cursor, item, 20.0, _buffer(), 2.0, ReportedPosition(14.0, 1))
    assert [frame.timestamp_us for frame in tap.ring] == [wave.timestamp_us + 2_500_000]


async def test_the_source_asks_the_player_where_it_is(clock: Mock) -> None:
    """The report of the player of the queue that plays decides where a timeline starts."""
    source = _source()
    tap = Tap("player-1")
    queue = Mock(queue_id="queue-1", corrected_elapsed_time=5.0, playback_speed=1.0)
    source._playing_source = Mock(  # type: ignore[method-assign]
        return_value=(queue, Mock(queue_item_id="item-1"), _buffer())
    )
    source.mass.player_queues.reported_position = Mock(  # type: ignore[method-assign]
        return_value=ReportedPosition(4.0, 0)
    )
    cursor = await source._read_once(tap, None)
    assert cursor is not None
    assert cursor.anchor_us == clock.return_value - 4_000_000
    assert [chunk for chunk, _ in tap.held] == [4]
    source.mass.player_queues.reported_position.assert_called_once_with("queue-1")


@pytest.mark.usefixtures("without_features")
async def test_the_start_of_a_track_is_seen_when_its_player_starts_late(clock: Mock) -> None:
    """What the queue has in the past already is still to come until the player plays it."""
    source = _source()
    tap = Tap("player-1")
    messages = _watch(tap, VisualizerType.WAVEFORM)
    queue = Mock(queue_id="queue-1", corrected_elapsed_time=2.5, playback_speed=1.0)
    source._playing_source = Mock(  # type: ignore[method-assign]
        return_value=(queue, _item(), _buffer())
    )
    now_us = clock.return_value
    cursor: TrackCursor | None = None
    for _ in range(6):
        cursor = await source._read_once(tap, cursor)
    # nobody has any use for what was heard more than a second ago
    assert min(frame.timestamp_us for frame in _frames(messages, VisualizerType.WAVEFORM)) >= (
        now_us - int(BACKLOG_PAST_SECONDS * 1_000_000)
    )
    messages.clear()
    source.mass.player_queues.reported_position = Mock(  # type: ignore[method-assign]
        return_value=ReportedPosition(0.0, 0)
    )
    await source._read_once(tap, cursor)
    heard_at = [frame.timestamp_us for frame in _frames(messages, VisualizerType.WAVEFORM)]
    window_us = WAVE_SAMPLES / 44100 * 1_000_000
    assert heard_at[0] == pytest.approx(now_us + window_us, abs=2)
    assert np.diff(heard_at) == pytest.approx(window_us, abs=2)
    assert len(heard_at) >= 4 * FRAMES_PER_SECOND


def test_schedule_analysis_rebuilds_from_cached_analysis() -> None:
    """A re-anchor of an item whose analysis is cached reschedules in place, without a task."""
    source = VisualizerSource(Mock(), Mock())
    tap = Tap("player-1")
    tap.analysis = ("item-1", AudioAnalysisData(beats=[1.0, 2.0], downbeats=[1.0]))
    anchor_us = server_now_us()
    source._schedule_analysis(tap, _item(), _cursor(anchor_us=anchor_us))
    source.mass.create_task.assert_not_called()  # type: ignore[attr-defined]
    # the downbeat flag survives the rebuild
    assert tap.beats == [
        VisualizerFrame(VisualizerType.BEAT, anchor_us + 1_000_000, b"\x01"),
        VisualizerFrame(VisualizerType.BEAT, anchor_us + 2_000_000, b"\x00"),
    ]


def test_beats_scale_media_time_by_speed() -> None:
    """At 2x a beat at media second 2 sounds one wall-clock second after the anchor."""
    source = VisualizerSource(Mock(), Mock())
    tap = Tap("player-1")
    anchor_us = server_now_us()
    cursor = _cursor(anchor_us=anchor_us, speed=2.0)
    source._fan_out_analysis(tap, _item(), AudioAnalysisData(beats=[2.0]), cursor)
    assert [beat.timestamp_us for beat in tap.beats] == [anchor_us + 1_000_000]


@pytest.mark.usefixtures("clock")
def test_a_beat_that_seemed_past_is_due_again_when_the_timeline_moves_later() -> None:
    """Only the beats ahead go out, and when the player turns out to be behind those are more."""
    source = _source()
    tap = Tap("player-1")
    messages = _watch(tap, VisualizerType.BEAT)
    item = _item()
    cursor = source._align(tap, None, item, 2.0, _buffer())
    source._fan_out_analysis(tap, item, AudioAnalysisData(beats=[0.5, 1.5, 2.5]), cursor)
    assert len(_frames(messages, VisualizerType.BEAT)) == 1
    messages.clear()
    source._align(tap, cursor, item, 2.0, _buffer(), reported=ReportedPosition(1.0, 0))
    expected = [cursor.media_to_clock_us(beat) for beat in (1.5, 2.5)]
    assert [f.timestamp_us for f in _frames(messages, VisualizerType.BEAT)] == expected


def test_reset_cancels_an_in_flight_hydration() -> None:
    """A timeline reset stops a pending hydration from landing beats for a dead track."""
    tap = Tap("player-1")
    task = Mock()
    tap.analysis_task = task
    tap.reset(VisualizerReset(playing=False, sample_rate=None))
    task.cancel.assert_called_once()
    assert tap.analysis_task is None


def test_schedule_analysis_does_not_serve_another_item_from_cache() -> None:
    """A cached analysis belongs to one item; any other item hydrates freshly."""
    source = VisualizerSource(Mock(), Mock())
    source._hydrate_analysis = Mock()  # type: ignore[method-assign]
    tap = Tap("player-1")
    tap.analysis = ("item-1", AudioAnalysisData(beats=[1.0]))
    source._schedule_analysis(tap, _item(item_id="item-2"), _cursor())
    source.mass.create_task.assert_called_once()  # type: ignore[attr-defined]
    assert not tap.beats


async def test_hydrate_analysis_caches_the_fetched_analysis() -> None:
    """The fetched analysis is kept on the tap so the next re-anchor skips the query."""
    source = VisualizerSource(Mock(), Mock())
    analysis = AudioAnalysisData(beats=[1.0])
    source.mass.streams.audio_analysis.get_audio_analysis = AsyncMock(  # type: ignore[method-assign]
        return_value=analysis
    )
    tap = Tap("player-1")
    _watch(tap, VisualizerType.BEAT)
    cursor = _cursor(anchor_us=server_now_us())
    await source._hydrate_analysis(tap, _item(), cursor)
    assert tap.analysis == ("item-1", analysis)
    assert len(tap.beats) == 1


async def test_an_analysis_is_waited_for_until_it_is_there() -> None:
    """It needs all audio of the track, which takes minutes when that outgrows the buffer."""
    source = VisualizerSource(Mock(), Mock())
    analysis = AudioAnalysisData(rms_energy=[1.0])
    fetch = AsyncMock(side_effect=[*[None] * 200, analysis])
    source.mass.streams.audio_analysis.get_audio_analysis = fetch  # type: ignore[method-assign]
    tap = Tap("player-1")
    messages = _watch(tap, VisualizerType.TRACK)
    with patch(ANALYSIS_RETRY_SECONDS, 0):
        await source._hydrate_analysis(tap, _item(), _cursor(anchor_us=5))
    assert messages == [VisualizerTrack(start_us=5, duration=200, energy=b"\xff")]


@pytest.mark.parametrize("media_type", [MediaType.RADIO, MediaType.PODCAST_EPISODE])
async def test_only_a_track_waits_for_an_analysis(media_type: MediaType) -> None:
    """Anything else never gets one, and a station plays for hours."""
    source = VisualizerSource(Mock(), Mock())
    fetch = AsyncMock(return_value=None)
    source.mass.streams.audio_analysis.get_audio_analysis = fetch  # type: ignore[method-assign]
    tap = Tap("player-1")
    _watch(tap, VisualizerType.TRACK)
    item = _item()
    item.streamdetails.media_type = media_type
    async with asyncio.timeout(1):
        await source._hydrate_analysis(tap, item, _cursor())
    fetch.assert_not_awaited()


async def test_nothing_waits_for_an_analysis_once_nobody_is_left() -> None:
    """The last subscriber can drop out on the very message that starts a timeline."""
    source = VisualizerSource(Mock(), Mock())
    fetch = AsyncMock(return_value=None)
    source.mass.streams.audio_analysis.get_audio_analysis = fetch  # type: ignore[method-assign]
    async with asyncio.timeout(1):
        await source._hydrate_analysis(Tap("player-1"), _item(), _cursor())
    fetch.assert_not_awaited()


async def test_beats_that_come_after_a_move_are_on_the_moved_timeline(clock: Mock) -> None:
    """The analysis can land long after the player told where it is."""
    analysed = asyncio.Event()

    async def analyse(*_args: Any, **_kwargs: Any) -> AudioAnalysisData:
        await analysed.wait()
        return AudioAnalysisData(beats=[9.0])

    source = _source()
    source.mass.streams.audio_analysis.get_audio_analysis = analyse  # type: ignore[method-assign]
    tap = Tap("player-1")
    _watch(tap, VisualizerType.BEAT)
    item = _item()
    cursor = source._align(tap, None, item, 5.0, _buffer())
    hydrating = asyncio.create_task(source._hydrate_analysis(tap, item, cursor))
    await asyncio.sleep(0)
    source._align(tap, cursor, item, 5.0, _buffer(), reported=ReportedPosition(4.0, 0))
    analysed.set()
    await hydrating
    assert [beat.timestamp_us for beat in tap.beats] == [clock.return_value + 5_000_000]


def test_what_is_known_of_a_track_comes_with_the_moment_it_started(clock: Mock) -> None:
    """The curves are brought to bytes, and the analysis knows the length best."""
    source = VisualizerSource(Mock(), Mock())
    tap = Tap("player-1")
    tap.analysis = (
        "item-1",
        AudioAnalysisData(
            duration=215.3,
            bpm=128.0,
            beats_per_bar=3,
            key="F#",
            mode="minor",
            rms_energy=[0.0, 0.5, 1.0],
            band_rms_low=[0.0, 0.1, 0.2],
            vocal_activity=[1.0, 0.0, 0.75],
        ),
    )
    messages = _watch(tap)
    source._align(tap, None, _item(), 5.0, _buffer())
    assert messages == [
        VisualizerReset(playing=True, sample_rate=44100),
        VisualizerTrack(
            start_us=clock.return_value - 5_000_000,
            duration=215.3,
            bpm=128.0,
            beats_per_bar=3,
            key="F#",
            mode="minor",
            energy=bytes([0, 128, 255]),
            bass=bytes([0, 26, 51]),
            vocals=bytes([255, 0, 191]),
        ),
    ]


@pytest.mark.parametrize("speed", [1.0, 2.0])
def test_what_was_known_ends_where_another_item_starts(clock: Mock, speed: float) -> None:
    """Until its analysis is there, only the length of an item is known, at any speed."""
    source = VisualizerSource(Mock(), Mock())
    source._hydrate_analysis = Mock()  # type: ignore[method-assign]
    tap = Tap("player-1")
    tap.analysis = ("item-1", AudioAnalysisData(bpm=128.0))
    messages = _watch(tap, VisualizerType.TRACK)
    source._align(tap, None, _item(item_id="item-2"), 10.0, _buffer(), speed)
    started_us = clock.return_value - int(10_000_000 / speed)
    assert messages == [
        VisualizerReset(playing=True, sample_rate=44100),
        VisualizerTrack(start_us=started_us, duration=200 / speed),
    ]


@pytest.mark.usefixtures("clock")
def test_nothing_is_known_of_a_station() -> None:
    """A live stream has no start and no length, also when its timeline moves."""
    source = VisualizerSource(Mock(), Mock())
    source._hydrate_analysis = Mock()  # type: ignore[method-assign]
    tap = Tap("player-1")
    messages = _watch(tap, VisualizerType.TRACK)
    station = _buffer(is_live_stream=True, reader_start=98)
    cursor = source._align(tap, None, _item(), 5.0, station)
    source._align(tap, cursor, _item(), 5.0, station, reported=ReportedPosition(4.0, 0))
    timeline = [VisualizerReset(playing=True, sample_rate=44100), VisualizerTrack()]
    assert messages == timeline * 2


async def test_a_second_is_rendered_once_all_of_it_is_within_the_lead() -> None:
    """Held audio becomes frames one second at a time, and never ahead of the lead."""
    source = _source()
    tap = Tap("player-1")
    messages = _watch(tap, VisualizerType.WAVEFORM)
    cursor = _cursor(anchor_us=server_now_us())
    lead = int(LEAD_SECONDS)
    tap.held.extend((chunk, _audio()) for chunk in (lead - 2, lead - 1, lead))
    assert await source._render_due(tap, cursor, _item())
    assert len(tap.held) == 2
    assert len(messages) == FRAMES_PER_SECOND
    assert await source._render_due(tap, cursor, _item())
    # the second after it only ends beyond the lead
    assert not await source._render_due(tap, cursor, _item())
    assert [chunk for chunk, _ in tap.held] == [lead]
    latest_us = server_now_us() + int(LEAD_SECONDS * 1_000_000)
    assert all(frame.timestamp_us <= latest_us for frame in tap.ring)
    assert messages == list(tap.ring)


def test_release_keeps_what_a_subscriber_that_joins_can_still_use(clock: Mock) -> None:
    """The ring holds the lead and some of the past, of which one that joins gets a second."""
    tap = Tap("player-1")
    now_us = clock.return_value
    # 200 frames/s, well above what the audio gives
    frames = [_wave(now_us + ms * 1000) for ms in range(-6000, 4000, 5)]
    messages = _watch(tap)
    tap.release(frames)
    assert tap.ring[0].timestamp_us == now_us - int(RING_PAST_SECONDS * 1_000_000)
    assert tap.ring[-1] == frames[-1]
    backlog = _frames(tap.backlog(), VisualizerType.WAVEFORM)
    assert backlog[0].timestamp_us == now_us - int(BACKLOG_PAST_SECONDS * 1_000_000)
    assert backlog[-1] == frames[-1]
    # one that was there already gets the same
    assert messages == backlog


async def test_read_once_reads_whatever_is_buffered() -> None:
    """A cursor far ahead of the playhead still reads as long as the buffer already has it."""
    source = _source()
    tap = Tap("player-1")
    buffer = _buffer(first_readable_chunk=100)
    _play(source, buffer, 100.0)
    # far beyond the release lead, but still inside the retained window
    pinned = _cursor(next_chunk=150, anchor_us=server_now_us() - 100_000_000)
    cursor = await source._read_once(tap, pinned)
    assert cursor is pinned
    buffer.read_chunk_for_analysis.assert_awaited_once_with(150)
    assert cursor.next_chunk == 151
    assert [chunk for chunk, _ in tap.held] == [150]


async def test_read_once_gets_a_second_at_the_moment_it_comes() -> None:
    """A station lets go of a second soon after it came, so the tap waits for it."""
    source = _source()
    tap = Tap("player-1")
    station = AudioBuffer(PCM_FORMAT, mode=BufferMode.ROLLING, is_live_stream=True)
    _play(source, station, 0.0)
    with patch(IDLE_POLL_SECONDS, 60):
        reading = asyncio.create_task(source._read_once(tap, None))
        await asyncio.sleep(0)
        assert not reading.done()
        await station._put(_stereo_pcm([0] * 44100))
        async with asyncio.timeout(10):
            cursor = await reading
    assert cursor is not None
    assert cursor.next_chunk == 1
    assert [chunk for chunk, _ in tap.held] == [0]


async def test_read_once_does_not_wait_longer_than_a_poll_for_audio_to_come() -> None:
    """A cursor caught up to what the buffer has gets back to colors, seeks and due frames."""

    async def still_to_come(_chunk: int) -> bytes:
        await asyncio.Event().wait()
        return b""

    source = _source()
    tap = Tap("player-1")
    buffer = _buffer(read_chunk_for_analysis=AsyncMock(side_effect=still_to_come))
    _play(source, buffer, 5.0)
    pinned = _cursor(next_chunk=5, anchor_us=server_now_us() - 5_000_000)
    async with asyncio.timeout(5):
        cursor = await source._read_once(tap, pinned)
    assert cursor is pinned
    assert cursor.next_chunk == 5
    assert not tap.held
    source.logger.debug.assert_not_called()  # type: ignore[attr-defined]


async def test_read_once_does_not_read_when_enough_is_held() -> None:
    """A tap that holds its maximum of audio stops reading instead of growing further."""
    source = _source()
    tap = Tap("player-1")
    tap.held.extend((1000 + second, _audio(seconds=0)) for second in range(HELD_SECONDS))
    buffer = _buffer()
    _play(source, buffer, 5.0)
    # a matching cursor, so _align does not reset the tap (and what it holds) under us
    await source._read_once(tap, _cursor(next_chunk=5, anchor_us=server_now_us() - 5_000_000))
    buffer.read_chunk_for_analysis.assert_not_awaited()
    assert len(tap.held) == HELD_SECONDS


async def test_read_once_keeps_the_cursor_on_discarded() -> None:
    """A discarded read leaves the cursor in place for _align to catch up next pass."""
    source = _source()
    buffer = _buffer(read_chunk_for_analysis=AsyncMock(side_effect=AudioBufferDiscarded))
    _play(source, buffer, 5.0)
    cursor_in = _cursor(next_chunk=5, anchor_us=server_now_us() - 5_000_000)
    assert await source._read_once(Tap("player-1"), cursor_in) is cursor_in


async def test_read_once_resumes_on_a_replacement_buffer_after_cancellation() -> None:
    """A cancelled buffer keeps the cursor, and reading carries on once the item has a new one."""
    source = _source()
    tap = Tap("player-1")
    cancelled = _buffer(read_chunk_for_analysis=AsyncMock(side_effect=AudioBufferDiscarded))
    replacement = _buffer()
    cursor_in = _cursor(next_chunk=5, anchor_us=server_now_us() - 5_000_000)
    _play(source, cancelled, 5.0)
    cursor = await source._read_once(tap, cursor_in)
    _play(source, replacement, 5.0)
    cursor = await source._read_once(tap, cursor)
    assert cursor is cursor_in
    replacement.read_chunk_for_analysis.assert_awaited_once_with(5)
    assert cursor.next_chunk == 6


@pytest.mark.parametrize(
    ("error", "logged"), [(AudioBufferEOF(), 0), (TimeoutError("source gone"), 2)]
)
async def test_what_is_held_plays_on_when_the_source_ends_or_fails(
    error: Exception, logged: int
) -> None:
    """The player still plays what it has, so the tap keeps its timeline and frames go on."""
    source = _source()
    tap = Tap("player-1")
    _play(source, _buffer(read_chunk_for_analysis=AsyncMock(side_effect=error)), 5.0)
    cursor_in = _cursor(next_chunk=7, anchor_us=server_now_us() - 5_000_000)
    cursor_in.carry_media = 5.0
    tap.held.extend(((5, _audio()), (6, _audio())))
    messages = _watch(tap, VisualizerType.WAVEFORM)
    cursor = await source._read_once(tap, cursor_in)
    cursor = await source._read_once(tap, cursor)
    assert cursor is cursor_in
    assert not tap.held
    assert len(messages) == 2 * 44100 // WAVE_SAMPLES
    # only a failure leaves a trace
    assert source.logger.debug.call_count == logged  # type: ignore[attr-defined]


async def test_radio_is_seen_although_the_player_takes_each_second_as_it_comes() -> None:
    """The tap gets every second of a station whose player empties the buffer all the time."""
    source = _source()
    tap = Tap("player-1")
    messages = _watch(tap, VisualizerType.WAVEFORM)
    station = AudioBuffer(
        PCM_FORMAT, mode=BufferMode.ROLLING, ready_threshold=2, is_live_stream=True
    )
    _play(source, station, 0.0)
    player = station.get_raw_stream()
    cursor = None
    for second in range(4):
        await station._put(_stereo_pcm([second * 1000] * 44100))
        await anext(player)
        assert station.seconds_available == 0
        cursor = await source._read_once(tap, cursor)
    await source._read_once(tap, cursor)
    await player.aclose()
    waves = _frames(messages, VisualizerType.WAVEFORM)
    assert len(waves) == 4 * 44100 // WAVE_SAMPLES
    # each second has a level of its own, so none was missed or read twice
    assert len({wave.data[-1] for wave in waves}) == 4


async def test_radio_is_seen_at_the_right_moment_when_its_player_asks_again() -> None:
    """The player starts over at position zero, while the station goes on in its buffer."""
    source = _source()
    tap = Tap("player-1")
    messages = _watch(tap, VisualizerType.WAVEFORM)
    station = AudioBuffer(
        PCM_FORMAT, mode=BufferMode.ROLLING, ready_threshold=2, is_live_stream=True
    )
    first_request = station.get_raw_stream()
    for _ in range(100):
        await station._put(_stereo_pcm([0]))
        await anext(first_request)
    await first_request.aclose()
    second_request = station.get_raw_stream()
    await anext(second_request)
    assert station.reader_start == 98
    await station._put(_stereo_pcm([0] * 44100))
    # the player is one second into what it got
    _play(source, station, 1.0)
    now_us = server_now_us()
    cursor = None
    for _ in range(4):
        cursor = await source._read_once(tap, cursor)
    await second_request.aclose()
    waves = _frames(messages, VisualizerType.WAVEFORM)
    assert len(waves) == FRAMES_PER_SECOND
    # position one is chunk 99, so chunk 100 is heard from one second ahead
    assert abs(waves[0].timestamp_us - now_us - 1_000_000) < 100_000


async def test_subscribers_share_one_reader_that_stops_with_the_last() -> None:
    """The audio of a player is read once, and only while someone watches it."""
    source = _source()
    source.mass.create_task = asyncio.create_task  # type: ignore[method-assign,assignment]
    source._playing_source = Mock(return_value=None)  # type: ignore[method-assign]
    leave = source.subscribe("player-1", {VisualizerType.WAVEFORM}, Mock())
    also_leave = source.subscribe("player-1", {VisualizerType.BEAT}, Mock())
    (tap,) = source._taps.values()
    reader = tap.task
    assert reader is not None
    leave()
    # once is enough: a second call does not take the place of the other subscriber
    leave()
    await asyncio.sleep(0)
    assert not reader.done()
    also_leave()
    await asyncio.wait([reader], timeout=5)
    assert reader.cancelled()
    assert not source._taps


async def test_a_subscriber_that_joins_gets_what_is_still_ahead() -> None:
    """The timeline comes first, then all of the asked types that is still of use."""
    source = _source()
    source.mass.create_task = Mock()  # type: ignore[method-assign]
    source.subscribe("player-1", set(VisualizerType), Mock())
    (tap,) = source._taps.values()
    now_us = server_now_us()
    clear = VisualizerReset(playing=True, sample_rate=48000)
    wave = _wave(now_us + 1_000_000)
    heard = VisualizerFrame(VisualizerType.BEAT, now_us - 1_000_000, b"\x01")
    beat = VisualizerFrame(VisualizerType.BEAT, now_us + 60_000_000, b"\x01")
    peak = VisualizerFrame(VisualizerType.PEAK, now_us + 1_000_000, b"\x01")
    colors = VisualizerColors({"primary": [1, 2, 3]})
    track = VisualizerTrack(start_us=now_us, bpm=128.0)
    tap.reset(clear)
    tap.ring.extend((wave, peak))
    tap.beats.extend((heard, beat))
    tap.colors = colors
    tap.track = track

    everything: list[VisualizerMessage] = []
    source.subscribe("player-1", set(VisualizerType), everything.append)
    assert everything == [clear, track, wave, peak, beat, colors]
    some: list[VisualizerMessage] = []
    source.subscribe("player-1", {VisualizerType.PEAK}, some.append)
    assert some == [clear, peak]


async def test_a_subscriber_that_joins_an_idle_player_gets_nothing_yet() -> None:
    """Without a timeline there is nothing to hand over."""
    source = _source()
    source.mass.create_task = Mock()  # type: ignore[method-assign]
    messages: list[VisualizerMessage] = []
    source.subscribe("player-1", set(VisualizerType), messages.append)
    assert messages == []


async def test_a_subscriber_that_fails_is_dropped_without_harm_to_the_others() -> None:
    """An error in one visualizer is logged once and ends that one only."""
    source = _source()
    source.mass.create_task = Mock()  # type: ignore[method-assign]
    failing = Mock(side_effect=ValueError)
    messages: list[VisualizerMessage] = []
    source.subscribe("player-1", set(VisualizerType), failing)
    source.subscribe("player-1", set(VisualizerType), messages.append)
    (tap,) = source._taps.values()
    frames = [_wave(server_now_us()), _wave(server_now_us())]
    tap.release(frames)
    assert messages == frames
    failing.assert_called_once()
    source.logger.exception.assert_called_once()  # type: ignore[attr-defined]


async def test_the_reader_does_not_run_as_the_user_that_came_first() -> None:
    """The reader is shared, so the restrictions of one viewer do not apply to it."""
    source = _source()
    users: list[Any] = []
    source._playing_source = Mock(side_effect=lambda _: users.append(get_current_user()))  # type: ignore[method-assign]
    source.mass.create_task = asyncio.create_task  # type: ignore[method-assign,assignment]
    with user_auth_context(Mock()):
        leave = source.subscribe("player-1", {VisualizerType.WAVEFORM}, Mock())
    await asyncio.sleep(0)
    leave()
    assert users == [None]


async def test_the_tap_tells_when_the_player_stops() -> None:
    """A player that no longer plays ends the timeline, once."""
    source = _source()
    tap = Tap("player-1")
    messages = _watch(tap)
    _play(source, _buffer(), 0.0)
    cursor = await source._read_once(tap, None)
    tap.track = VisualizerTrack(bpm=128.0)
    source.mass.player_queues.get_active_queue = Mock(  # type: ignore[method-assign]
        return_value=Mock(state=PlaybackState.PAUSED)
    )
    del source._playing_source
    cursor = await source._read_once(tap, cursor)
    assert cursor is None
    await source._read_once(tap, cursor)
    assert [m for m in messages if isinstance(m, VisualizerReset)] == [
        VisualizerReset(playing=True, sample_rate=44100),
        VisualizerReset(playing=False, sample_rate=None),
    ]
    assert not tap.scheduled()
    assert not tap.held


def test_colors_go_out_when_they_change() -> None:
    """The palette of the artwork is handed over once, and again for other artwork."""
    source = _source()
    tap = Tap("player-1")
    messages = _watch(tap, VisualizerType.COLOR)
    media = Mock(palette=MediaItemPalette(primary=(1, 2, 3)))
    source.mass.players.get_player = Mock(  # type: ignore[method-assign]
        return_value=Mock(current_media=media)
    )
    source._sync_color(tap)
    source._sync_color(tap)
    media.palette = None
    source._sync_color(tap)
    palettes = [m.palette["primary"] for m in messages if isinstance(m, VisualizerColors)]
    assert palettes == [[1, 2, 3], None]


def test_palette_payload_maps_every_field() -> None:
    """A palette becomes the color@v1 payload the wire format documents."""
    payload = palette_payload(MediaItemPalette(primary=(1, 2, 3)))
    assert payload["primary"] == [1, 2, 3]
    assert payload["accent"] is None


def test_palette_payload_nulls_everything_without_a_palette() -> None:
    """A track with no palette clears the previous track's tint."""
    payload = palette_payload(None)
    assert payload
    assert all(value is None for value in payload.values())
