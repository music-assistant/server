"""Tests for undoing a speaker's own playback rate changes in a room correction recording."""

from __future__ import annotations

import numpy as np
import pytest
import scipy.signal as sig

from music_assistant.helpers.room_correction.models import ScheduleSpec
from music_assistant.helpers.room_correction.stimulus import build_schedule
from music_assistant.helpers.room_correction.warp import HOP_S, _fit_delay, _pilot_delays

RATE_PLATEAUS_PPM = (400.0, -300.0, 600.0, -500.0, 100.0, -600.0, 300.0)


@pytest.mark.parametrize("fs", [44100, 48000])
def test_pilot_delays_follow_a_stepping_playback_rate_at_any_sample_rate(fs: int) -> None:
    """The delay the pilots give stays within a few microseconds of the speaker's own."""
    schedule = build_schedule(ScheduleSpec(["A", "B"], fs=fs))
    played = schedule.audio[:, 0].astype(np.float64)
    t = np.arange(len(played)) / fs
    plateau = (t / (schedule.duration_s / len(RATE_PLATEAUS_PPM))).astype(int)
    rate = np.array(RATE_PLATEAUS_PPM)[np.minimum(plateau, len(RATE_PLATEAUS_PPM) - 1)] * 1e-6
    delay_s = np.cumsum(rate) / fs
    # interpolating at 4 times the rate keeps the treble
    fine = sig.resample_poly(played, 4, 1)
    rec = np.interp(t - delay_s, np.arange(len(fine)) / (4 * fs), fine)
    rec += 1e-4 * np.random.default_rng(0).standard_normal(len(rec))

    knots, delay_us = _fit_delay(_pilot_delays(rec, schedule, 0.0), schedule.duration_s)

    true_us = np.interp(knots, t, delay_s) * 1e6
    error_us = (delay_us - delay_us[0]) - (true_us - true_us[0])
    inner = slice(int(2 / HOP_S), int((schedule.duration_s - 1) / HOP_S))
    assert np.max(np.abs(error_us[inner])) < 5.0
