"""Tests for the running loudness the loudness analysis provider reports while it measures."""

from __future__ import annotations

import math
import shutil
import struct
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.media_items import AudioFormat

from music_assistant.constants import VERBOSE_LOG_LEVEL
from music_assistant.helpers.audio import parse_ebur128_metrics
from music_assistant.providers.loudness_analysis.provider import (
    LoudnessAnalysisProvider,
    RunningLoudness,
)

PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE, sample_rate=8000, bit_depth=16, channels=1
)
FRAME_LINE = (
    "[Parsed_ebur128_0 @ 0x7c61018c00] t: 2.999977   TARGET:-23 LUFS    M: -21.8 S: -21.8"
    "     I: -21.8 LUFS       LRA:  20.0 LU  FTPK: -18.1 dBFS  TPK: -18.1 dBFS"
)
SECONDS = 30


def _tone_second(amplitude: float) -> bytes:
    """Return one second of a 440 Hz tone as 16-bit mono PCM."""
    rate = PCM_FORMAT.sample_rate
    return b"".join(
        struct.pack("<h", int(amplitude * 32767 * math.sin(2 * math.pi * 440 * i / rate)))
        for i in range(rate)
    )


def _make_provider() -> LoudnessAnalysisProvider:
    """Construct a LoudnessAnalysisProvider with mocked MA infrastructure."""
    mass = MagicMock()
    mass.streams.audio_analysis.get_audio_analysis = AsyncMock(return_value=None)
    manifest = MagicMock()
    manifest.domain = "loudness_analysis"
    config = MagicMock()
    config.instance_id = "loudness_analysis_test"
    config.get_value = MagicMock(return_value="GLOBAL")
    config.values = {}
    return LoudnessAnalysisProvider(mass, manifest, config, set())


def test_a_frame_line_is_taken_and_keeps_only_the_latest_value() -> None:
    """A frame line updates the running value and is taken; any other line is left alone."""
    running = RunningLoudness()

    # nothing above the gate measured yet
    assert running.take_line(FRAME_LINE.replace("I: -21.8", "I: -70.0")) is True
    assert RunningLoudness().value == running.value
    assert running.take_line(FRAME_LINE) is True
    assert running.value == (-21.8, 2.999977)
    assert running.take_line("  Integrated loudness:") is False
    assert running.take_line("    I:         -21.8 LUFS") is False
    assert running.value == (-21.8, 2.999977)


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
async def test_the_measurement_reports_its_running_loudness_and_still_stores_the_whole(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    The frame log feeds the running value, and is neither kept nor logged.

    Kept stderr stays the size of the final summary however long the item is, the summary
    still parses, and no frame line reaches the log, also with verbose logging.
    """
    caplog.set_level(VERBOSE_LOG_LEVEL)
    provider = _make_provider()
    streamdetails = MagicMock()
    streamdetails.media_type = MediaType.TRACK
    assert await provider._start_analysis("session", streamdetails, PCM_FORMAT)
    data = provider._data["session"]
    second = _tone_second(0.3)
    try:
        for _ in range(SECONDS):
            await data.ffmpeg.write(second)
        await provider._send_eof(data)
        await data.ffmpeg.wait()
    finally:
        await data.ffmpeg.close()

    running = provider.running_loudness("session")
    assert running is not None
    loudness, measured = running
    assert measured == pytest.approx(SECONDS, abs=0.2)
    history = list(data.ffmpeg.log_history)
    assert not any("TARGET:" in line for line in history)
    assert len(history) < 60
    integrated, _, _ = parse_ebur128_metrics(history)
    assert integrated == pytest.approx(loudness, abs=0.1)
    assert data.ffmpeg.logger.isEnabledFor(VERBOSE_LOG_LEVEL)
    assert not any("TARGET:" in record.getMessage() for record in caplog.records)
