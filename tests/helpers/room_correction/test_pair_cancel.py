"""Tests for cancelling a ringing bass mode with the other speaker."""

from __future__ import annotations

import numpy as np
import scipy.signal as sig

from music_assistant.helpers.room_correction.fir import design_fir, design_firs
from music_assistant.helpers.room_correction.models import (
    FREQ_HZ,
    RoomChannel,
    RoomResult,
)
from music_assistant.helpers.room_correction.modes import room_modes
from music_assistant.helpers.room_correction.pair_cancel import (
    PAIR,
    cancellable_modes,
    cross_feed_change_db,
    cross_feed_taps,
    joint_modes,
)
from music_assistant.helpers.room_correction.peq import fit_peq
from music_assistant.helpers.room_correction.target import TargetCurve, biquad_db

FS = 48000
SPOTS = 4
ONSET = 480
MODE_HZ = 129.0
# FR arrives 3 ms after FL, so the correction delays FL by 144 samples
FR_ARRIVAL_N = [144 + 5 * spot for spot in range(SPOTS)]


def _ir(seed: int, gain: float, phase: float) -> np.ndarray:
    """Return an IR with its onset at 10 ms and a 129 Hz mode of the given gain and phase."""
    rng = np.random.default_rng(seed)
    t = np.arange(FS // 2) / FS
    ir: np.ndarray = rng.standard_normal(len(t)) * 0.02 * np.exp(-6.91 * t / 0.12)
    ir[0] += 1.0
    ir += gain * 0.05 * np.exp(-6.91 * t / 0.7) * np.sin(2 * np.pi * 129.0 * t + phase)
    return np.concatenate([np.zeros(ONSET), ir])


def _room(stable: bool, fr_level: float = 0.8) -> RoomResult:
    rng = np.random.default_rng(7)
    spot_gain = 1.0 + 0.2 * np.arange(SPOTS)
    spot_phase = rng.uniform(0, 2 * np.pi, SPOTS)
    fr_gain = fr_level * np.ones(SPOTS) if stable else rng.uniform(0.3, 1.5, SPOTS)
    fr_phase = np.full(SPOTS, 1.0) if stable else rng.uniform(0, 2 * np.pi, SPOTS)
    irs = {
        "FL": [_ir(i, spot_gain[i], spot_phase[i]) for i in range(SPOTS)],
        "FR": [
            _ir(10 + i, spot_gain[i] * fr_gain[i], spot_phase[i] + fr_phase[i])
            for i in range(SPOTS)
        ],
    }
    channels = {
        ch: RoomChannel(
            np.zeros(len(FREQ_HZ)),
            np.ones(len(FREQ_HZ)),
            0.0,
            0.0,
            irs[ch],
            onset_index=ONSET,
            spot_delays_s=[0.0] * SPOTS,
        )
        for ch in irs
    }
    return RoomResult(
        freq_hz=FREQ_HZ,
        channels=channels,
        spots_used=list(range(SPOTS)),
        spots_dropped=[],
        fs=FS,
    )


def test_mode_in_a_stable_pair_ratio_gets_cancelled_and_unstable_does_not() -> None:
    """A mode with the same FL over FR ratio at every spot is cancelled, a scattered ratio is refused."""
    room = _room(stable=True)
    [design] = cancellable_modes(room, room_modes(room))
    assert abs(design.freq_hz - 129.0) < 1.0
    assert max(design.fraction.values()) > 0
    assert max(design.spread_db.values()) <= 1.0
    room = _room(stable=False)
    assert cancellable_modes(room, room_modes(room)) == []


def test_mode_the_other_speaker_barely_plays_is_not_cancelled() -> None:
    """Cancelling a mode FR plays 20 dB quieter would drive FR far louder than the music."""
    room = _room(stable=True, fr_level=0.1)
    assert cancellable_modes(room, room_modes(room)) == []


def _played_ir(seed: int, gain: float, phase: float, arrival_n: int) -> np.ndarray:
    """Return a speaker's IR as played, its direct sound at its arrival and its mode from playback."""
    rng = np.random.default_rng(seed)
    t = np.arange(FS // 2) / FS
    ir: np.ndarray = rng.standard_normal(len(t)) * 0.02 * np.exp(-6.91 * t / 0.12)
    ir = np.roll(ir, arrival_n)
    ir[arrival_n] += 1.0
    ir += gain * 0.05 * np.exp(-6.91 * t / 0.7) * np.sin(2 * np.pi * MODE_HZ * t + phase)
    return np.concatenate([np.zeros(ONSET), ir])


def _mode_tail_db(y: np.ndarray) -> float:
    """Return the energy at the mode from 0.15 to 0.35 s after the onset."""
    t = np.arange(len(y)) / FS
    lp = sig.butter(4, 8.0, fs=FS, output="sos")
    a = sig.sosfiltfilt(lp, y * np.exp(-2j * np.pi * MODE_HZ * t))
    start = ONSET + int(0.15 * FS)
    return float(10 * np.log10(np.sum(np.abs(a[start : start + int(0.2 * FS)]) ** 2)))


def _pair_room(mode_scale: float) -> tuple[RoomResult, dict[str, list[np.ndarray]]]:
    """
    Return a stereo room with one shared mode, and each speaker's IR as played at every spot.

    :param mode_scale: Level of the mode, 1 for a mode far above the direct sound.
    """
    phases = np.random.default_rng(7).uniform(0, 2 * np.pi, SPOTS)
    played = {
        "FL": [_played_ir(i, mode_scale * (1 + 0.2 * i), phases[i], 0) for i in range(SPOTS)],
        "FR": [
            _played_ir(10 + i, mode_scale * 0.8 * (1 + 0.2 * i), phases[i] + 1.0, FR_ARRIVAL_N[i])
            for i in range(SPOTS)
        ],
    }
    arrival_n = {"FL": [0] * SPOTS, "FR": FR_ARRIVAL_N}
    channels = {
        ch: RoomChannel(
            10 * np.log10(np.mean([_power(h, FREQ_HZ) for h in played[ch]], axis=0)),
            np.ones(len(FREQ_HZ)),
            arrival_n[ch][0] / FS,
            0.0,
            [
                np.concatenate([h[n:], np.zeros(n)])
                for h, n in zip(played[ch], arrival_n[ch], strict=True)
            ],
            onset_index=ONSET,
            spot_delays_s=[n / FS for n in arrival_n[ch]],
        )
        for ch in played
    }
    room = RoomResult(
        freq_hz=FREQ_HZ,
        channels=channels,
        spots_used=list(range(SPOTS)),
        spots_dropped=[],
        fs=FS,
    )
    return room, played


def _power(h: np.ndarray, freq_hz: np.ndarray) -> np.ndarray:
    """Return the power of `h` at `freq_hz`."""
    kernel = np.exp(-2j * np.pi * np.outer(freq_hz, np.arange(len(h))) / FS)
    return np.asarray(np.abs(kernel @ h) ** 2)


def test_cross_feed_after_the_correction_cancels_the_mode() -> None:
    """The cross-feed taken after the correction cancels at every spot."""
    room, played = _pair_room(1.0)
    modes = room_modes(room)
    designs = cancellable_modes(room, modes)
    correction = design_fir(room, "detailed", TargetCurve(), modes=joint_modes(modes, designs))
    cross = cross_feed_taps(designs)
    for src, oth, cross_col in (("FL", "FR", 3), ("FR", "FL", 2)):
        corrected = correction.taps[:, correction.channels.index(src)].astype(np.float64)
        fed = sig.fftconvolve(corrected, cross[:, cross_col])
        for spot in range(SPOTS):
            direct = sig.fftconvolve(corrected, played[src][spot])
            both = direct + sig.fftconvolve(fed, played[oth][spot])[: len(direct)]
            assert _mode_tail_db(both) < _mode_tail_db(direct) - 15


def test_versions_with_the_cross_feed_stay_at_or_below_full_scale() -> None:
    """A speaker of the pair gets at most 0 dB from its own correction and the other's feed."""
    room, _ = _pair_room(1.0)
    modes = room_modes(room)
    designs = cancellable_modes(room, modes)
    joint = joint_modes(modes, designs)
    cross = cross_feed_taps(designs)
    n = 1 << 17
    f = np.fft.rfftfreq(n, 1 / FS).astype(np.float64)

    fir_designs = design_firs(
        room,
        ["detailed", "bass_timing"],
        TargetCurve(),
        modes=joint,
        offset_modes=modes,
        cross_feed=cross,
    )
    peq = fit_peq(room, TargetCurve(), modes=joint, offset_modes=modes, cross_feed=cross)

    def peq_gain(ch: str) -> np.ndarray:
        db = [
            biquad_db(b.type, b.frequency, b.gain, b.q, f, FS) for b in peq.bands if b.channel == ch
        ]
        return np.asarray(10 ** ((peq.preamp_db + np.sum(db, axis=0)) / 20))

    gains = [
        {
            ch: np.abs(np.fft.rfft(d.taps[:, d.channels.index(ch)].astype(np.float64), n))
            for ch in PAIR
        }
        for d in fir_designs.values()
    ]
    gains.append({ch: peq_gain(ch) for ch in PAIR})
    feed = np.abs(np.fft.rfft(cross, n, axis=0))
    for gain in gains:
        assert np.max(gain["FL"] + gain["FR"] * feed[:, 2]) <= 1.0 + 1e-4
        assert np.max(gain["FR"] + gain["FL"] * feed[:, 3]) <= 1.0 + 1e-4


def test_cross_feed_change_is_a_cut_at_the_mode_only() -> None:
    """The reported change of the cross-feed lowers the cancelled mode and leaves the mids alone."""
    room, _ = _pair_room(1.0)
    designs = cancellable_modes(room, room_modes(room))

    change = cross_feed_change_db(room, designs, FREQ_HZ)

    for ch in PAIR:
        assert np.interp(MODE_HZ, FREQ_HZ, change[ch]) < -10
        assert abs(np.interp(1000.0, FREQ_HZ, change[ch])) < 0.1
