"""Tests for the ringing bass mode cut."""

from __future__ import annotations

import numpy as np
import pytest
import scipy.signal as sig

from music_assistant.helpers.room_correction.analysis import analyze_spot
from music_assistant.helpers.room_correction.checks import _pick_pilot_freqs
from music_assistant.helpers.room_correction.combine import combine_spots
from music_assistant.helpers.room_correction.fir import design_fir
from music_assistant.helpers.room_correction.models import (
    FREQ_HZ,
    RoomChannel,
    RoomResult,
    ScheduleSpec,
)
from music_assistant.helpers.room_correction.modes import find_modes, ringing, room_modes
from music_assistant.helpers.room_correction.peq import fit_peq
from music_assistant.helpers.room_correction.stimulus import build_schedule
from music_assistant.helpers.room_correction.target import TargetCurve

FS = 48000
SPOTS = 5


def _spot_ir(seed: int, modes: list[tuple[float, float, float]]) -> np.ndarray:
    """Return a 0.5 s IR: an impulse, a short diffuse tail and damped sines (Hz, T60 s, gain)."""
    rng = np.random.default_rng(seed)
    t = np.arange(FS // 2) / FS
    ir: np.ndarray = rng.standard_normal(len(t)) * 0.02 * np.exp(-6.91 * t / 0.12)
    ir[0] += 1.0
    for f0, t60, gain in modes:
        phase = rng.uniform(0, 2 * np.pi)
        ir += gain * 0.05 * np.exp(-6.91 * t / t60) * np.sin(2 * np.pi * f0 * t + phase)
    return ir


def test_ringing_mode_gets_a_cut_that_shortens_its_decay() -> None:
    """A mode ringing alike at every spot gets a narrow cut that shortens its decay."""
    irs = [_spot_ir(seed, [(129.0, 0.7, 1.0 + 0.2 * seed)]) for seed in range(SPOTS)]
    bands = find_modes(irs, FS)
    assert len(bands) == 1
    assert abs(bands[0].freq_hz - 129.0) < 0.5
    assert -12.0 <= bands[0].gain_db < -6.0
    room = RoomResult(
        freq_hz=FREQ_HZ,
        channels={"FL": RoomChannel(np.zeros(len(FREQ_HZ)), np.ones(len(FREQ_HZ)), 0.0, 0.0, irs)},
        spots_used=list(range(SPOTS)),
        spots_dropped=[],
        fs=FS,
    )
    [result] = ringing(room, {"FL": bands})
    assert result["channel"] == "FL"
    assert result["after_s"] < 0.6 * result["before_s"]
    peq = fit_peq(room, TargetCurve(), modes={"FL": bands})
    assert any(abs(b.frequency - bands[0].freq_hz) < 0.01 and b.q > 8 for b in peq.bands)
    taps = design_fir(room, "detailed", TargetCurve(), modes={"FL": bands}).taps[:, 0]
    level_db = 20 * np.log10(np.abs(np.fft.rfft(taps, FS)))
    assert level_db[round(bands[0].freq_hz)] - level_db[100] < bands[0].gain_db / 2


def test_mode_that_rings_very_long_is_cut_by_12_db_at_most() -> None:
    """The cut that would shorten a decay of about a second to the target is limited."""
    irs = [_spot_ir(seed, [(129.0, 1.0, 1.0 + 0.2 * seed)]) for seed in range(SPOTS)]

    [band] = find_modes(irs, FS)

    assert band.gain_db == -12.0


def test_mode_whose_peak_moves_across_a_room_is_cut_only_in_a_room_session() -> None:
    """Spots spread over a room move a mode's peak within its bandwidth, seat spots may not."""
    irs = [_spot_ir(seed, [(129.0 + 0.5 * seed, 0.7, 1.0 + 0.2 * seed)]) for seed in range(SPOTS)]

    assert find_modes(irs, FS) == []
    [band] = find_modes(irs, FS, spread=True)
    assert 129.0 <= band.freq_hz <= 131.0


def test_mode_that_rings_at_most_spots_is_cut_for_all_of_them() -> None:
    """One spot where the mode fades fast does not keep the ringing at the other spots."""
    irs = [_spot_ir(seed, [(129.0, t60, 1.0)]) for seed, t60 in enumerate((0.7, 0.7, 0.2))]

    [band] = find_modes(irs, FS)

    assert abs(band.freq_hz - 129.0) < 0.5


def test_mode_from_fewer_than_three_spots_gets_no_cut() -> None:
    """A ringing mode measured at only two spots gets no cut."""
    irs = [_spot_ir(seed, [(129.0, 0.7, 1.0 + 0.2 * seed)]) for seed in range(2)]
    assert find_modes(irs, FS) == []


def test_room_without_a_ringing_mode_gets_no_cut() -> None:
    """A peak that decays as fast as the target gets no cut."""
    irs = [_spot_ir(seed, [(129.0, 0.2, 1.0)]) for seed in range(SPOTS)]
    assert find_modes(irs, FS) == []


def test_weak_low_peak_on_a_speaker_rolling_off_gets_no_cut() -> None:
    """A low peak that does not stand over the bass median gets no cut."""
    rolloff = sig.butter(4, 80.0, "highpass", fs=FS, output="sos")
    irs = [sig.sosfilt(rolloff, _spot_ir(seed, [(45.0, 0.7, 0.1)])) for seed in range(SPOTS)]
    assert find_modes(irs, FS) == []


def test_mode_one_speaker_rings_alike_is_cut_for_the_other_speaker_too() -> None:
    """A speaker whose spots disagree on a mode's frequency gets the cut the other speaker found."""
    fl = [_spot_ir(seed, [(129.0, 0.7, 1.0 + 0.2 * seed)]) for seed in range(SPOTS)]
    fr = [
        _spot_ir(seed + SPOTS, [(128.55 + 0.225 * seed, 0.7, 1.0 + 0.2 * seed)])
        for seed in range(SPOTS)
    ]
    assert find_modes(fr, FS) == []
    modes = room_modes(_stereo_room(fl, fr))
    assert [round(band.freq_hz) for band in modes["FR"]] == [129]


def test_mode_one_speaker_rings_is_not_cut_where_the_other_speaker_does_not_ring() -> None:
    """A speaker that hears the other speaker's mode decay as fast as the target gets no cut."""
    fl = [_spot_ir(seed, [(129.0, 0.7, 1.0 + 0.2 * seed)]) for seed in range(SPOTS)]
    fr = [_spot_ir(seed + SPOTS, [(129.0, 0.2, 1.0)]) for seed in range(SPOTS)]
    modes = room_modes(_stereo_room(fl, fr))
    assert [round(band.freq_hz) for band in modes["FL"]] == [129]
    assert modes["FR"] == []


def _stereo_room(fl: list[np.ndarray], fr: list[np.ndarray]) -> RoomResult:
    return RoomResult(
        freq_hz=FREQ_HZ,
        channels={
            ch: RoomChannel(np.zeros(len(FREQ_HZ)), np.ones(len(FREQ_HZ)), 0.0, 0.0, irs)
            for ch, irs in (("FL", fl), ("FR", fr))
        },
        spots_used=list(range(SPOTS)),
        spots_dropped=[],
        fs=FS,
    )


def _mode_irs(freq_hz: float, t60_s: float) -> list[np.ndarray]:
    """Return the decay IRs of a room with one mode, measured at 3 spots."""
    mono = build_schedule(ScheduleSpec(["ALL"], level_dbfs=-18.0))
    t = np.arange(2 * FS) / FS
    spots = []
    for seed in range(3):
        ir = np.zeros(len(t))
        ir[0] = 1.0
        # The mode peaks about 20 dB over the direct sound.
        gain = (1.0 + 0.2 * seed) * 20 * 6.91 / (t60_s * FS)
        ir += gain * np.exp(-6.91 * t / t60_s) * np.sin(2 * np.pi * freq_hz * t + seed)
        rec = np.concatenate([np.zeros(int(0.3 * FS)), sig.fftconvolve(mono.audio[:, 0], ir)])
        rec += 1e-6 * np.random.default_rng(seed).standard_normal(len(rec))
        spots.append(analyze_spot(rec, FS, mono))
    return combine_spots(spots).channels["ALL"].decay_irs


def test_mode_next_to_a_low_pilot_keeps_its_decay() -> None:
    """A mode 15 Hz above a low pilot gets the ringing cut its decay asks for."""
    [band] = find_modes(_mode_irs(165.0, 0.7), FS)

    assert band.t60_s == pytest.approx(0.7, abs=0.1)


def test_mode_ringing_over_a_second_gets_a_cut() -> None:
    """A mode that takes 1.2 s to fall 60 dB is found with its decay."""
    [band] = find_modes(_mode_irs(110.0, 1.2), FS)

    assert band.t60_s == pytest.approx(1.2, abs=0.1)


def test_mode_just_below_a_low_pilot_gets_a_cut() -> None:
    """A mode 1.5 Hz under the bin of the low pilot, picked in its room, gets its cut."""
    t = np.arange(2 * FS) / FS
    irs = []
    for seed in range(SPOTS):
        ir = np.zeros(len(t))
        ir[0] = 1.0
        # The mode peaks about 9 dB over the median of 100-300 Hz.
        gain = (1.0 + 0.2 * seed) * 2.7 * 6.91 / (0.8 * FS)
        ir += gain * np.exp(-6.91 * t / 0.8) * np.cos(2 * np.pi * 150.8 * t + 0.3 * seed)
        irs.append(ir)
    pink = np.fft.rfft(np.random.default_rng(0).standard_normal(10 * FS))
    pink[1:] /= np.sqrt(np.fft.rfftfreq(10 * FS, 1 / FS)[1:])
    pink[0] = 0
    noise = sig.fftconvolve(np.fft.irfft(pink, 10 * FS), irs[0])[: 10 * FS]
    schedule = build_schedule(ScheduleSpec(["ALL"], level_dbfs=-18.0), _pick_pilot_freqs(noise, FS))
    spots = []
    for seed, ir in enumerate(irs):
        rec = np.concatenate([np.zeros(int(0.3 * FS)), sig.fftconvolve(schedule.audio[:, 0], ir)])
        rec += 1e-6 * np.random.default_rng(seed).standard_normal(len(rec))
        spots.append(analyze_spot(rec, FS, schedule))

    [band] = find_modes(combine_spots(spots).channels["ALL"].decay_irs, FS)

    assert band.freq_hz == pytest.approx(150.8, abs=0.5)
