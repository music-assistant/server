"""Tests for the volume normalization gain of an item and the stage that applies it."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from typing import TYPE_CHECKING

import numpy as np
import pytest
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.constants import (
    NORMALIZATION_CORRECTION_MUSIC_SECONDS,
    NORMALIZATION_CORRECTION_SPOKEN_SECONDS,
    BufferMode,
)
from music_assistant.controllers.streams.item_gain import (
    GainStage,
    ItemGain,
    corrected_gain,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

RATE = 8000
TARGET = -14.0


def _format(content_type: ContentType, bit_depth: int, channels: int = 2) -> AudioFormat:
    return AudioFormat(
        content_type=content_type, sample_rate=RATE, bit_depth=bit_depth, channels=channels
    )


S16 = _format(ContentType.PCM_S16LE, 16)


def _noise_second(pcm_format: AudioFormat, seed: int) -> bytes:
    """Return one second of noise at half scale in the given format."""
    rng = np.random.default_rng(seed)
    values = rng.uniform(-0.5, 0.5, RATE * pcm_format.channels)
    if pcm_format.content_type == ContentType.PCM_F32LE:
        return values.astype("<f4").tobytes()
    if pcm_format.content_type == ContentType.PCM_S16LE:
        return (values * 2**15).astype("<i2").tobytes()
    ints = (values * 2**23).astype("<i4") if pcm_format.bit_depth == 24 else None
    if ints is not None:
        return b"".join(int(v).to_bytes(3, "little", signed=True) for v in ints)
    return (values * 2**31).astype("<i4").tobytes()


def test_the_gain_moves_once_at_the_correction_rate() -> None:
    """The gain holds, then moves at 0.2 dB per second to the corrected gain and stays there."""
    gain = ItemGain(-4.0)
    gain.mark_served(9)
    gain.correct(-6.0)

    assert [gain.gain_at(t) for t in (0, 10, 15, 20, 30)] == pytest.approx(
        [-4.0, -4.0, -5.0, -6.0, -6.0]
    )
    # one correction at most
    gain.correct(-1.0)
    assert gain.gain_at(30) == -6.0


def test_a_correction_goes_where_the_measurement_asks_also_past_zero() -> None:
    """An item that started under 0 dB is raised above it when its measurement asks for that."""
    gain = ItemGain(-6.0)

    assert gain.correct(4.0) is True
    assert gain.gain_at(10) == pytest.approx(-4.0)
    assert gain.gain_at(100) == 4.0


def test_a_correction_that_changes_nothing_leaves_the_one_correction() -> None:
    """A measurement that confirms the estimate does not use up the one correction."""
    gain = ItemGain(-4.0)

    assert gain.correct(-4.001) is False
    assert not gain.corrected
    assert gain.correction is None
    assert gain.correct(-7.0) is True
    assert gain.gain_at(100) == -7.0
    assert gain.correct(-1.0) is False


def test_the_ramp_of_the_last_chunk_ends_where_the_chunk_ends() -> None:
    """A last chunk shorter than a second gets the part of the ramp it covers."""
    item_gain = ItemGain(-4.0)
    item_gain.correct(-10.0)
    mono = _format(ContentType.PCM_F32LE, 32, channels=1)
    frames = RATE // 2
    chunk = np.full(frames, 0.5, dtype="<f4").tobytes()

    out = np.frombuffer(GainStage(item_gain, mono).apply(2, chunk), dtype="<f4")

    factors = out / np.float32(0.5)
    assert 20 * np.log10(factors[0]) == pytest.approx(item_gain.gain_at(2), abs=1e-4)
    last = 2 + (frames - 1) / RATE
    assert 20 * np.log10(factors[-1]) == pytest.approx(item_gain.gain_at(last), abs=1e-4)


@pytest.mark.parametrize(
    ("measured", "running", "spoken", "expected"),
    [
        # the whole item is measured: either way
        pytest.param(-20.0, None, False, 6.0, id="measured quieter"),
        pytest.param(-8.0, None, False, -6.0, id="measured louder"),
        # music: down only, after a minute, beyond the deadband
        pytest.param(None, (-8.0, NORMALIZATION_CORRECTION_MUSIC_SECONDS), False, -6.0, id="down"),
        pytest.param(
            None, (-8.0, NORMALIZATION_CORRECTION_MUSIC_SECONDS - 1), False, None, id="early"
        ),
        pytest.param(None, (-20.0, 120), False, None, id="music never up"),
        pytest.param(None, (-9.0, 120), False, None, id="within deadband"),
        # stations and spoken word: either way, after 45 seconds, beyond the deadband
        pytest.param(None, (-20.0, NORMALIZATION_CORRECTION_SPOKEN_SECONDS), True, 6.0, id="up"),
        pytest.param(
            None, (-8.0, NORMALIZATION_CORRECTION_SPOKEN_SECONDS), True, -6.0, id="spoken down"
        ),
        pytest.param(
            None,
            (-20.0, NORMALIZATION_CORRECTION_SPOKEN_SECONDS - 1),
            True,
            None,
            id="spoken early",
        ),
        pytest.param(None, (-11.0, 60), True, None, id="spoken within deadband"),
        pytest.param(None, None, True, None, id="nothing measured"),
    ],
)
def test_what_calls_for_a_correction(
    measured: float | None,
    running: tuple[float, float] | None,
    spoken: bool,
    expected: float | None,
) -> None:
    """The estimate assumed -10 LUFS (a -4 dB gain at a -14 LUFS target)."""
    gain = ItemGain(-4.0)

    assert corrected_gain(gain, TARGET, measured, running, spoken) == expected


@pytest.mark.parametrize(
    "pcm_format",
    [
        _format(ContentType.PCM_S16LE, 16),
        _format(ContentType.PCM_S24LE, 24),
        _format(ContentType.PCM_S32LE, 32),
        _format(ContentType.PCM_F32LE, 32),
    ],
    ids=["s16", "s24", "s32", "f32"],
)
async def test_the_stage_matches_the_ffmpeg_volume_filter(pcm_format: AudioFormat) -> None:
    """A constant gain from the stage is the gain the ffmpeg volume filter applies."""
    chunk = _noise_second(pcm_format, 1)
    stage = GainStage(ItemGain(-4.5), pcm_format)
    sample_format = {16: "s16le", 24: "s24le", 32: "s32le"}[pcm_format.bit_depth]
    if pcm_format.content_type == ContentType.PCM_F32LE:
        sample_format = "f32le"
    proc = await asyncio.create_subprocess_exec(
        *("ffmpeg", "-hide_banner", "-loglevel", "error", "-f", sample_format),
        *("-ar", str(RATE), "-ac", "2", "-i", "-", "-af", "volume=-4.5dB"),
        *("-f", "f32le", "-"),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    reference, _ = await proc.communicate(chunk)

    ours = np.frombuffer(stage.apply(0, chunk), dtype="<f4")
    theirs = np.frombuffer(reference, dtype="<f4")
    assert ours.shape == theirs.shape
    # within one step of 16-bit audio
    assert np.max(np.abs(ours - theirs)) < 2**-15


async def test_interleaved_readers_and_a_re_read_get_the_same_samples_at_the_same_position() -> (
    None
):
    """One reader ahead and one behind across a correction, then a re-read, agree everywhere."""
    seconds = 40
    buffer = AudioBuffer(S16)
    for second in range(seconds):
        await buffer._put(_noise_second(S16, second))
    await buffer._set_eof()
    item_gain = ItemGain(-4.0)
    calls = 0

    def _correct_on_the_twelfth_chunk() -> None:
        nonlocal calls
        calls += 1
        if calls == 12:
            item_gain.correct(-8.0)

    def _reader(start_ms: int, correcting: bool) -> AsyncGenerator[bytes]:
        stage = GainStage(item_gain, S16, _correct_on_the_twelfth_chunk if correcting else None)
        return buffer.get_stream(
            output_format=stage.output_format, seek_position_ms=start_ms, gain_stage=stage
        )

    ahead, behind = _reader(0, True), _reader(0, True)
    got_ahead: list[bytes] = []
    got_behind: list[bytes] = []
    # the one ahead reads two seconds for every one of the one behind
    while len(got_behind) < seconds:
        for _ in range(2):
            if len(got_ahead) < seconds:
                got_ahead.append(await anext(ahead))
        got_behind.append(await anext(behind))
    assert item_gain.correction is not None
    # installed after what the one ahead had: it read 8 seconds by the twelfth chunk
    assert item_gain.correction.start == 8.0

    re_read = [chunk async for chunk in _reader(0, False)]
    from_seven_and_a_half = b"".join([chunk async for chunk in _reader(7500, False)])

    assert got_behind == got_ahead == re_read
    assert from_seven_and_a_half == b"".join(re_read)[int(7.5 * RATE) * 2 * 4 :]


async def test_every_reader_gets_the_same_gain_at_the_same_position() -> None:
    """A second reader and a re-read after the correction get the samples the first one got."""
    buffer = AudioBuffer(S16)
    for second in range(30):
        await buffer._put(_noise_second(S16, second))
    await buffer._set_eof()
    item_gain = ItemGain(-4.0)
    corrections = iter([None] * 10 + [-7.0] + [None] * 100)

    def _maybe_correct() -> None:
        if (gain := next(corrections)) is not None:
            item_gain.correct(gain)

    async def _read(start_ms: int, stage: GainStage) -> bytes:
        data = [
            chunk
            async for chunk in buffer.get_stream(
                output_format=stage.output_format, seek_position_ms=start_ms, gain_stage=stage
            )
        ]
        return b"".join(data)

    first = await _read(0, GainStage(item_gain, S16, _maybe_correct))
    # the correction starts after what the first reader had when it was decided
    assert item_gain.correction is not None
    assert item_gain.correction.start == 10.0
    again = await _read(0, GainStage(item_gain, S16))
    second_from_5 = await _read(5000, GainStage(item_gain, S16))
    seek_into_ramp = await _read(12500, GainStage(item_gain, S16))

    assert again == first
    assert second_from_5 == first[5 * RATE * 2 * 4 :]
    assert seek_into_ramp == first[int(12.5 * RATE) * 2 * 4 :]


@pytest.mark.parametrize(
    ("served_until", "expected"),
    [
        # 5 s into the ramp from -4 dB, at 0.2 dB/s: -5 dB, and on to -7 dB
        pytest.param(64, [-5.0, -6.0, -7.0, -7.0], id="under way"),
        pytest.param(59, [-4.0, -5.0, -6.0, -7.0], id="not started"),
        pytest.param(90, [-7.0, -7.0, -7.0, -7.0], id="reached"),
    ],
)
async def test_a_new_rolling_buffer_goes_on_at_the_gain_the_station_reached(
    served_until: int, expected: list[float]
) -> None:
    """A station counts positions from the start of each buffer; its gain carries over."""
    item_gain = ItemGain(-4.0)
    item_gain.follow_rolling_buffer(AudioBuffer(S16, mode=BufferMode.ROLLING))
    item_gain.mark_served(59)
    item_gain.correct(-7.0)
    item_gain.mark_served(served_until)

    item_gain.follow_rolling_buffer(AudioBuffer(S16, mode=BufferMode.ROLLING))

    assert [item_gain.gain_at(t) for t in (0, 5, 10, 20)] == pytest.approx(expected)
    # still one correction
    assert item_gain.correct(-1.0) is False


async def test_the_gain_tells_the_loudness_it_takes_the_item_to_have() -> None:
    """That is the estimate at first, and what the one correction goes by from then on."""
    # an estimate can ask for more gain than the item gets
    assert ItemGain(0.0, TARGET, estimate=8.0).loudness == TARGET - 8.0
    # a fixed gain follows from no loudness
    item_gain = ItemGain(-4.0, TARGET)
    told = [item_gain.loudness]
    item_gain.follow_rolling_buffer(AudioBuffer(S16, mode=BufferMode.ROLLING))
    item_gain.correct(-7.0)
    told.append(item_gain.loudness)
    # a new buffer plays on at the gain it went to
    item_gain.mark_served(59)
    item_gain.follow_rolling_buffer(AudioBuffer(S16, mode=BufferMode.ROLLING))
    told.append(item_gain.loudness)
    assert item_gain.correction is None
    assert told == [None, TARGET + 7.0, TARGET + 7.0]


def test_the_stage_loads_numpy_off_the_loop_before_its_first_chunk() -> None:
    """In a server that has not loaded numpy yet, the first chunk of a stage finds it loaded."""
    code = """
import asyncio, math, struct, sys, threading
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat
from music_assistant.controllers.streams.item_gain import GainStage, ItemGain

assert "numpy" not in sys.modules
import_threads = []

class Watch:
    def find_spec(self, name, path=None, target=None):
        if name == "numpy":
            import_threads.append(threading.current_thread() is threading.main_thread())

sys.meta_path.insert(0, Watch())

async def main():
    pcm_format = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=8000, bit_depth=16)
    stage = GainStage(ItemGain(-20 * math.log10(2)), pcm_format)
    await GainStage.load()
    loaded = "numpy" in sys.modules
    out = stage.apply(0, struct.pack("<2h", 16384, -16384))
    print(loaded, import_threads, [round(sample, 6) for sample in struct.unpack("<2f", out)])

asyncio.run(main())
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    # loaded once, from a thread other than the one of the event loop
    assert result.stdout.split("\n")[0] == "True [False] [0.25, -0.25]"
