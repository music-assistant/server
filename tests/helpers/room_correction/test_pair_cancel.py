"""Tests for cancelling a ringing bass mode with the other speaker."""

from __future__ import annotations

import json
from typing import Any

import numpy as np
import pytest
import scipy.signal as sig
from music_assistant_models.room_correction import RoomCorrectionVariant

from music_assistant.controllers.room_correction.engine import DesignOptions, RoomCorrectionEngine
from music_assistant.helpers.room_correction.fir import design_fir, design_firs
from music_assistant.helpers.room_correction.models import (
    FREQ_HZ,
    UI_DECIMATION,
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

PARAMETRIC = RoomCorrectionVariant.PARAMETRIC
DETAILED = RoomCorrectionVariant.DETAILED
BASS_TIMING = RoomCorrectionVariant.BASS_TIMING
FULL_TIMING = RoomCorrectionVariant.FULL_TIMING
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


def test_fully_cancelled_mode_is_not_cut_by_the_rest_of_the_correction() -> None:
    """With the mode cancelled and no cut left, the corrected sum shows no dip at the mode."""
    room, played = _pair_room(0.2)
    assert [d.cut[ch][2] for d in cancellable_modes(room, room_modes(room)) for ch in d.cut] == [
        0.0,
        0.0,
    ]
    engine = RoomCorrectionEngine()
    state = engine._result(room, "native", []).state
    options = DesignOptions(full_range=True, pair_cancel=True)
    design = engine.design_versions(state, [DETAILED], TargetCurve(), options)[DETAILED]
    assert design.fir is not None
    assert design.cross_feed is not None
    correction = design.fir.taps[:, 0]
    fed = sig.fftconvolve(correction, design.cross_feed.taps[:, 3])
    freqs = np.linspace(MODE_HZ - 40, MODE_HZ + 40, 161)
    power = np.zeros(len(freqs))
    for spot in range(SPOTS):
        direct = sig.fftconvolve(correction, played["FL"][spot])
        both = direct + sig.fftconvolve(fed, played["FR"][spot])[: len(direct)]
        power += _power(both, freqs)
    level_db = 10 * np.log10(np.convolve(power, np.ones(9) / 9, mode="same"))
    around = (np.abs(freqs - MODE_HZ) > 15) & (np.abs(freqs - MODE_HZ) < 36)
    assert level_db[np.argmin(np.abs(freqs - MODE_HZ))] > np.median(level_db[around]) - 2


def test_predicted_response_shows_what_the_cross_feed_does_at_the_mode() -> None:
    """The response pair cancel predicts at the mode is the one the spots hear, against detailed."""
    room, played = _pair_room(1.0)
    engine = RoomCorrectionEngine()
    state = engine._result(room, "native", []).state
    pair = engine.design_versions(
        state, [DETAILED], TargetCurve(), DesignOptions(pair_cancel=True)
    )[DETAILED]
    plain = engine.design_versions(state, [DETAILED], TargetCurve(), DesignOptions())[DETAILED]
    assert pair.fir is not None
    assert pair.cross_feed is not None
    assert plain.fir is not None
    freqs = np.linspace(MODE_HZ * 2 ** (-1 / 12), MODE_HZ * 2 ** (1 / 12), 41)
    at_mode = int(np.argmin(np.abs(FREQ_HZ[::UI_DECIMATION] - MODE_HZ)))
    for col, (src, oth, cross_col) in enumerate((("FL", "FR", 3), ("FR", "FL", 2))):
        correction = pair.fir.taps[:, col].astype(np.float64)
        fed = sig.fftconvolve(correction, pair.cross_feed.taps[:, cross_col])
        heard = plain_heard = 0.0
        for spot in range(SPOTS):
            direct = sig.fftconvolve(correction, played[src][spot])
            both = direct + sig.fftconvolve(fed, played[oth][spot])[: len(direct)]
            heard += float(np.mean(_power(both, freqs)))
            alone = sig.fftconvolve(plain.fir.taps[:, col].astype(np.float64), played[src][spot])
            plain_heard += float(np.mean(_power(alone, freqs)))

        predicted = pair.after_db[src][at_mode] - plain.after_db[src][at_mode]
        assert predicted == pytest.approx(10 * np.log10(heard / plain_heard), abs=2.5)


@pytest.mark.parametrize("pair_cancel", [False, True])
def test_one_variant_redesigned_for_the_default_target_matches_the_result(
    pair_cancel: bool,
) -> None:
    """Designing one variant again from the kept room state gives what the full design gave."""
    room, _ = _pair_room(1.0)
    engine = RoomCorrectionEngine()
    result = engine._result(room, "native", [])
    options = DesignOptions(pair_cancel=pair_cancel)
    full = (
        engine.design_versions(
            result.state, [PARAMETRIC, DETAILED, BASS_TIMING, FULL_TIMING], TargetCurve(), options
        )
        if pair_cancel
        else result.designs
    )

    for variant in (PARAMETRIC, DETAILED, BASS_TIMING, FULL_TIMING):
        alone = engine.design_versions(result.state, [variant], TargetCurve(), options)[variant]
        if variant == PARAMETRIC:
            assert alone.peq_bands == full[PARAMETRIC].peq_bands
            continue
        fir, full_fir = alone.fir, full[variant].fir
        assert fir is not None
        assert full_fir is not None
        np.testing.assert_array_equal(fir.taps, full_fir.taps)


def test_ringing_list_shows_a_mode_both_speakers_share_once() -> None:
    """The mode both speakers ring at is one entry that names both speakers."""
    room, _ = _pair_room(1.0)

    ringing = RoomCorrectionEngine()._result(room, "native", []).data.ringing

    (at_mode,) = [entry for entry in ringing if abs(entry.freq_hz - MODE_HZ) <= 2]
    assert sorted(at_mode.channels) == ["FL", "FR"]


def test_stored_room_state_designs_what_the_result_designed() -> None:
    """A room state written to JSON and read back designs every version as before."""
    room, _ = _pair_room(1.0)
    engine = RoomCorrectionEngine()
    state = engine._result(room, "native", []).state
    options = DesignOptions(pair_cancel=True)

    stored = engine.dump_room(state, options)
    loaded = engine.load_room(json.loads(json.dumps(stored)))

    # the result designed the all-passes of the defaults too, only those of the options are kept
    assert {tuple(item["key"][:-1]) for item in stored["allpasses"]} == {
        state.allpass_prefix(options)
    }

    for variant in (PARAMETRIC, DETAILED, BASS_TIMING, FULL_TIMING):
        before = engine.design_versions(state, [variant], TargetCurve(), options)[variant]
        after = engine.design_versions(loaded, [variant], TargetCurve(), options)[variant]
        for channel in ("FL", "FR"):
            np.testing.assert_allclose(after.after_db[channel], before.after_db[channel], atol=0.01)


@pytest.mark.parametrize(
    ("part", "broken"), [("pairs", [{"freq_hz": "x"}]), ("room", {"freq_hz": "f8:AAAA"})]
)
def test_stored_room_state_with_an_unreadable_part_is_refused_whole(part: str, broken: Any) -> None:
    """A room state that does not read back in full is not designed from."""
    room, _ = _pair_room(1.0)
    engine = RoomCorrectionEngine()
    stored = engine.dump_room(engine._result(room, "native", []).state, DesignOptions())

    with pytest.raises(ValueError, match=part):
        engine.load_room({**stored, part: broken})
