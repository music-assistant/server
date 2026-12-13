"""Tests for the microphone capture ring and connection."""

from __future__ import annotations

from unittest.mock import MagicMock

import numpy as np
import pytest
from music_assistant_models.room_correction import RoomCorrectionCapturePlatform

from music_assistant.controllers.room_correction.capture import CaptureConnection, CaptureRing
from music_assistant.controllers.room_correction.constants import (
    ANALYSIS_SAMPLE_RATE,
    CAPTURE_ANCHORS_MAX,
    CAPTURE_RING_SECONDS,
    ErrorCode,
)
from music_assistant.controllers.room_correction.session_base import StepError

ANDROID = RoomCorrectionCapturePlatform.ANDROID
FRAME = 480


def test_cut_finds_audio_by_server_time_despite_network_jitter() -> None:
    """The earliest frame arrival anchors the timeline, so later, jittered frames do not shift it."""
    ring = CaptureRing(ANALYSIS_SAMPLE_RATE)
    audio = np.zeros(ANALYSIS_SAMPLE_RATE, dtype=np.float32)
    impulse_index = 24_000
    audio[impulse_index] = 1.0
    recorded_at = 1000.0
    min_latency = 0.02
    rng = np.random.default_rng(1)
    for start in range(0, len(audio), FRAME):
        latency = min_latency if start == 4800 else min_latency + rng.uniform(0.001, 0.08)
        arrival = recorded_at + (start + FRAME) / ANALYSIS_SAMPLE_RATE + latency
        ring.append(audio[start : start + FRAME], arrival)

    impulse_time = recorded_at + min_latency + impulse_index / ANALYSIS_SAMPLE_RATE
    segment = ring.cut(impulse_time - 0.1, impulse_time + 0.1)

    assert int(np.argmax(segment)) == round(0.1 * ANALYSIS_SAMPLE_RATE)


async def test_record_converts_s16_at_another_rate_to_float_at_analysis_rate() -> None:
    """A 44.1 kHz s16le client is scaled to -1..1 floats and resampled to 48 kHz."""
    sample_rate = 44_100
    connection = CaptureConnection(MagicMock(closed=True), sample_rate, "s16le", ANDROID, "")
    samples = np.full(sample_rate, 16_384, dtype="<i2")
    await connection.feed(samples.tobytes(), 10.0 + 1.0)

    audio = await connection.record(10.25, 10.75)

    assert len(audio) == ANALYSIS_SAMPLE_RATE // 2
    assert np.allclose(audio[1000:-1000], 0.5, atol=1e-3)


async def test_packed_s24_samples_keep_sign_and_scale_also_split_between_frames() -> None:
    """Three byte samples become floats in -1..1, also one whose bytes span two frames."""
    rate = ANALYSIS_SAMPLE_RATE
    connection = CaptureConnection(MagicMock(closed=True), rate, "s24le", ANDROID, "")
    values = np.array([-(2**23), -0x123456, -1, 0, 1, 2**22, 2**23 - 1], dtype="<i4")
    packed = values.view(np.uint8).reshape(-1, 4)[:, :3].tobytes()
    await connection.feed(packed[:4], 10.0 + 1 / rate)
    await connection.feed(packed[4:], 10.0 + len(values) / rate)

    audio = connection.ring.cut(10.0, 10.0 + len(values) / rate)

    np.testing.assert_array_equal(audio, values / 2**23)


async def test_client_that_is_gone_holds_no_audio() -> None:
    """A disconnected client gives up the audio it sent, also a frame that arrives after it."""
    connection = CaptureConnection(
        MagicMock(closed=True), ANALYSIS_SAMPLE_RATE, "f32le", ANDROID, ""
    )
    second = np.zeros(ANALYSIS_SAMPLE_RATE, dtype="<f4").tobytes()
    await connection.feed(second, 11.0)

    connection.disconnect()
    await connection.feed(second, 12.0)

    with pytest.raises(StepError) as lost:
        await connection.record(10.25, 10.75)
    assert lost.value.code == ErrorCode.CAPTURE_LOST


async def test_level_meter_updates_at_most_once_per_second() -> None:
    """Frames arriving ten times a second move the session's level meter once per second."""
    connection = CaptureConnection(
        MagicMock(closed=True), ANALYSIS_SAMPLE_RATE, "f32le", ANDROID, ""
    )
    connection.on_level = MagicMock()
    frame = np.full(ANALYSIS_SAMPLE_RATE // 10, 0.5, dtype="<f4").tobytes()

    for index in range(25):
        await connection.feed(frame, 10.0 + index / 10)

    assert connection.on_level.call_count == 2
    assert connection.level_dbfs == pytest.approx(-6.02, abs=0.01)


async def test_jittering_timestamps_neither_pad_nor_cut() -> None:
    """Frame timestamps that jitter by a few ms around steady audio keep every sample as it came."""
    connection = CaptureConnection(
        MagicMock(closed=True), ANALYSIS_SAMPLE_RATE, "f32le", ANDROID, "", timestamps=True
    )
    frame_s = FRAME / ANALYSIS_SAMPLE_RATE
    jitter = np.random.default_rng(0).uniform(-0.004, 0.004, 300)
    audio = np.random.default_rng(1).standard_normal(FRAME * 300).astype(np.float32)
    for index in range(300):
        header = np.array([7.0 + index * frame_s + jitter[index]], dtype="<f8").tobytes()
        await connection.feed(header + audio[index * FRAME : (index + 1) * FRAME].tobytes(), 1000.0)

    recorded = connection.ring.cut(1000.0 - 300 * frame_s, 1000.0)

    assert np.array_equal(recorded, audio)


async def test_timestamped_frames_fill_a_dropped_buffer_with_silence() -> None:
    """A gap between frame timestamps puts silence back, so later audio keeps its server time."""
    connection = CaptureConnection(
        MagicMock(closed=True), ANALYSIS_SAMPLE_RATE, "f32le", ANDROID, "", timestamps=True
    )
    frame_s = FRAME / ANALYSIS_SAMPLE_RATE
    audio = np.zeros(FRAME * 100, dtype=np.float32)
    impulse_index = FRAME * 60 + 7
    audio[impulse_index] = 1.0
    dropped = 4
    for index in range(100):
        if 50 <= index < 50 + dropped:
            continue
        capture_time = 7.0 + index * frame_s
        header = np.array([capture_time], dtype="<f8").tobytes()
        await connection.feed(header + audio[index * FRAME : (index + 1) * FRAME].tobytes(), 1000.0)

    recorded = connection.ring.cut(1000.0 - 100 * frame_s, 1000.0)

    assert len(recorded) == FRAME * 100
    assert int(np.argmax(recorded)) == impulse_index
    assert not recorded[FRAME * 50 : FRAME * (50 + dropped)].any()


async def test_frame_without_a_capture_time_counts_toward_the_next_one() -> None:
    """A frame whose capture time is unknown does not make the frame after it look late."""
    connection = CaptureConnection(
        MagicMock(closed=True), ANALYSIS_SAMPLE_RATE, "f32le", ANDROID, "", timestamps=True
    )
    frame_s = FRAME / ANALYSIS_SAMPLE_RATE
    frame = np.ones(FRAME, dtype="<f4").tobytes()

    for index in range(10):
        timestamp = float("nan") if index == 5 else 7.0 + index * frame_s
        await connection.feed(np.array([timestamp], dtype="<f8").tobytes() + frame, 1000.0)

    assert connection.ring.total_samples == 10 * FRAME


async def test_capture_clock_that_jumps_or_breaks_pads_at_most_the_ring() -> None:
    """A frame stamped minutes late pads no more than the ring holds, and a NaN stamp is ignored."""
    connection = CaptureConnection(
        MagicMock(closed=True), ANALYSIS_SAMPLE_RATE, "f32le", ANDROID, "", timestamps=True
    )
    frame = np.ones(FRAME, dtype="<f4").tobytes()

    for timestamp in (7.0, 7.0 + 10 * CAPTURE_RING_SECONDS, float("nan")):
        await connection.feed(np.array([timestamp], dtype="<f8").tobytes() + frame, 1000.0)

    ring_samples = round(CAPTURE_RING_SECONDS * ANALYSIS_SAMPLE_RATE)
    assert connection.ring.total_samples == ring_samples + 3 * FRAME


def test_only_the_frames_of_the_last_ten_seconds_anchor_the_timeline() -> None:
    """A capture that fell a second behind is followed once the frames from before are 10 s old."""
    ring = CaptureRing(ANALYSIS_SAMPLE_RATE)
    frame = np.zeros(ANALYSIS_SAMPLE_RATE // 10, dtype=np.float32)
    arrival = 100.0
    for _ in range(50):
        arrival += 0.1
        ring.append(frame, arrival)
    arrival += 1.0
    starts = []
    for _ in range(110):
        arrival += 0.1
        ring.append(frame, arrival)
        starts.append(ring.start_time)

    assert starts[50] == pytest.approx(100.0)
    assert starts[-1] == pytest.approx(101.0)


def test_tiny_frames_anchor_the_timeline_with_a_bounded_number_of_them() -> None:
    """A client that sends a sample per frame cannot grow what the ring keeps of its frames."""
    ring = CaptureRing(ANALYSIS_SAMPLE_RATE)
    sample = np.zeros(1, dtype=np.float32)

    for index in range(3 * CAPTURE_ANCHORS_MAX):
        ring.append(sample, 100.0 + (index + 1) / ANALYSIS_SAMPLE_RATE)

    assert len(ring._anchors) == CAPTURE_ANCHORS_MAX
    assert ring.start_time == pytest.approx(100.0)


def test_silence_for_missing_audio_wraps_around_the_ring() -> None:
    """Silence that runs past the end of the ring continues at its start, between the audio."""
    ring = CaptureRing(100, seconds=1.0)
    ring.append(np.ones(80, dtype=np.float32), 0.8)

    ring.append_silence(50)
    ring.append(np.ones(10, dtype=np.float32), 1.4)

    assert ring.cut(0.4, 1.4).tolist() == [1.0] * 40 + [0.0] * 50 + [1.0] * 10
