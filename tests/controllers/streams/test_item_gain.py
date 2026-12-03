"""Tests for the volume normalization gain of an item and the stage that applies it."""

from __future__ import annotations

import asyncio
import shutil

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
    gain = ItemGain(-4.0, may_exceed_zero=True)
    gain.mark_served(9)
    gain.correct(-6.0)

    assert [gain.gain_at(t) for t in (0, 10, 15, 20, 30)] == pytest.approx(
        [-4.0, -4.0, -5.0, -6.0, -6.0]
    )
    # one correction at most
    gain.correct(-1.0)
    assert gain.gain_at(30) == -6.0


def test_a_correction_up_moves_up_and_stops_at_zero_where_it_is_not_limited() -> None:
    """An item that started without a limiter is never raised above 0 dB."""
    limited = ItemGain(-2.0, may_exceed_zero=True)
    limited.correct(3.0)
    unlimited = ItemGain(-2.0, may_exceed_zero=False)
    unlimited.correct(3.0)

    assert limited.gain_at(100) == 3.0
    assert limited.max_gain == 3.0
    assert unlimited.gain_at(100) == 0.0
    assert unlimited.max_gain == 0.0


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
    gain = ItemGain(-4.0, may_exceed_zero=True)

    assert corrected_gain(gain, TARGET, measured, running, spoken) == expected


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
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
    stage = GainStage(ItemGain(-4.5, may_exceed_zero=False), pcm_format)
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


async def test_every_reader_gets_the_same_gain_at_the_same_position() -> None:
    """A second reader and a re-read after the correction get the samples the first one got."""
    buffer = AudioBuffer(S16)
    for second in range(30):
        await buffer._put(_noise_second(S16, second))
    await buffer._set_eof()
    item_gain = ItemGain(-4.0, may_exceed_zero=False)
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


async def test_a_new_rolling_buffer_plays_on_at_the_gain_the_item_reached() -> None:
    """A station counts positions from the start of each buffer, so a new one starts settled."""
    item_gain = ItemGain(-4.0, may_exceed_zero=False)
    first = AudioBuffer(S16, mode=BufferMode.ROLLING)
    item_gain.follow_rolling_buffer(first)
    item_gain.mark_served(59)
    item_gain.correct(-7.0)
    assert item_gain.gain_at(60) == -4.0

    second = AudioBuffer(S16, mode=BufferMode.ROLLING)
    item_gain.follow_rolling_buffer(second)

    assert item_gain.gain_at(0) == -7.0
    assert item_gain.corrected
    item_gain.correct(-1.0)
    assert item_gain.gain_at(100) == -7.0
