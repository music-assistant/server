"""Tests for the FIR versions of a correction."""

from __future__ import annotations

import numpy as np
import pytest
import scipy.signal as sig

from music_assistant.helpers.room_correction.fir import design_fir
from music_assistant.helpers.room_correction.models import (
    FREQ_HZ,
    RoomChannel,
    RoomResult,
)
from music_assistant.helpers.room_correction.target import (
    TargetCurve,
    sound_target,
)

from .common import FS
from .test_target import _sloped_room

ONSET_N = 480


def test_detailed_taps_play_the_predicted_correction() -> None:
    """The detailed taps change the level by what `predicted_db` says, up to one gain for the headroom."""
    room = _sloped_room({"A": -1.2})
    design = design_fir(room, "detailed", sound_target("neutral", 4.0, 0.0))

    _, response = sig.freqz(design.taps[:, 0].astype(np.float64), worN=FREQ_HZ, fs=FS)
    change = 20 * np.log10(np.abs(response))
    predicted = design.predicted_db["A"] - room.channels["A"].mag_db

    assert predicted.max() - predicted.min() > 3.0
    assert np.ptp(change - predicted) < 0.1


def _ringing_ir(reflection_n: int) -> np.ndarray:
    """Return a 0.5 s IR: 40 Hz 4th-order high-pass, one reflection and a 42 Hz room mode."""
    h = np.zeros(FS // 2)
    t = np.arange(len(h) - ONSET_N) / FS
    h[ONSET_N] = 1.0
    h[ONSET_N + reflection_n] = 0.3
    h[ONSET_N:] += 0.05 * np.exp(-t / 0.3) * np.sin(2 * np.pi * 42 * t)
    ir: np.ndarray = sig.lfilter(*sig.butter(4, 40, "highpass", fs=FS), h)
    return ir


def test_phase_variants_keep_level_magnitude() -> None:
    """The timing versions change only phase: their magnitude matches detailed within 0.05 dB at 1/6 octave."""
    irs = [_ringing_ir(reflection_n) for reflection_n in (150, 230, 400)]
    channel = RoomChannel(np.zeros(len(FREQ_HZ)), np.ones(len(FREQ_HZ)), 0.0, 0.0, irs, ONSET_N)
    room = RoomResult(FREQ_HZ, {"A": channel}, [0, 1, 2], [])
    level = design_fir(room, "detailed", TargetCurve())
    n = 1 << 17
    f = np.fft.rfftfreq(n, 1 / FS)
    band = (f > 30) & (f < 16000)
    edges = np.searchsorted(f, np.outer(f[band], 2 ** np.array([-1 / 12, 1 / 12])))

    for variant in ("bass_timing", "full_timing"):
        phase = design_fir(room, variant, TargetCurve())
        ratio = np.abs(np.fft.rfft(phase.taps[:, 0], n) / np.fft.rfft(level.taps[:, 0], n)) ** 2
        # each variant carries the headroom for its own peak
        ratio /= np.median(ratio[band])
        csum = np.concatenate([[0.0], np.cumsum(ratio)])
        smoothed = (csum[edges[:, 1] + 1] - csum[edges[:, 0]]) / (edges[:, 1] + 1 - edges[:, 0])
        assert np.max(np.abs(10 * np.log10(smoothed))) < 0.05
        assert phase.latency_s == pytest.approx(0.06)


def test_bass_variant_removes_most_of_the_bass_delay() -> None:
    """Bass timing brings the bass, late behind a high-pass and a ringing mode, closer to the treble."""
    irs = [_ringing_ir(reflection_n) for reflection_n in (150, 230, 400)]
    channel = RoomChannel(np.zeros(len(FREQ_HZ)), np.ones(len(FREQ_HZ)), 0.0, 0.0, irs, ONSET_N)
    room = RoomResult(FREQ_HZ, {"A": channel}, [0, 1, 2], [])

    before_s, after_s = design_fir(room, "bass_timing", TargetCurve()).bass_delay_s["A"]

    assert before_s > 0.01
    assert abs(after_s) < 0.5 * before_s


def _stereo_room(delay_b_s: float = 0.0) -> RoomResult:
    """Return a stereo room whose speakers roll off at different frequencies in the low bass."""
    channels = {}
    for name, corner_hz, reflections in (("A", 40, (150, 230, 400)), ("B", 55, (190, 310, 470))):
        irs = []
        for reflection_n in reflections:
            h = np.zeros(FS // 2)
            h[ONSET_N] = 1.0
            h[ONSET_N + reflection_n] = 0.3
            irs.append(sig.lfilter(*sig.butter(4, corner_hz, "highpass", fs=FS), h))
        delay = delay_b_s if name == "B" else 0.0
        mag = np.zeros(len(FREQ_HZ))
        channels[name] = RoomChannel(mag, np.ones(len(FREQ_HZ)), delay, 0.0, irs, ONSET_N)
    return RoomResult(FREQ_HZ, channels, [0, 1, 2], [])


def test_phase_variants_keep_the_channels_in_phase() -> None:
    """The timing versions add the same phase to every channel, so sound both speakers play adds up as before."""
    room = _stereo_room()
    level = design_fir(room, "detailed", TargetCurve())
    n = 1 << 17
    f = np.fft.rfftfreq(n, 1 / FS)
    band = (f > 50) & (f < 8000)

    for variant in ("bass_timing", "full_timing"):
        taps = design_fir(room, variant, TargetCurve()).taps
        added = [
            np.fft.rfft(taps[:, col], n) / np.fft.rfft(level.taps[:, col], n) for col in (0, 1)
        ]
        between = np.degrees(np.abs(np.angle(added[0][band] / added[1][band])))
        assert np.max(between) < 5
