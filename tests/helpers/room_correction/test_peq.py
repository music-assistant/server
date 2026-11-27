"""Tests for the parametric EQ fit."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest
import scipy.signal as sig
from scipy.optimize import least_squares

from music_assistant.helpers.room_correction import peq
from music_assistant.helpers.room_correction.models import (
    FREQ_HZ,
    RoomChannel,
    RoomResult,
)
from music_assistant.helpers.room_correction.peq import (
    _fit_channel,
    _peak_slopes_db,
    _response_db,
    fit_peq,
)
from music_assistant.helpers.room_correction.target import (
    HIGH_BOOST_DB,
    Correction,
    TargetCurve,
    biquad_db,
    desired_corrections,
    gain_limits,
)

from .common import FS


def test_peq_stays_within_gain_limits() -> None:
    """Bands never boost or cut past the limits at their final frequency, deep nulls included."""
    mag = (
        biquad_db("peak", 55, 12, 4, FREQ_HZ, FS)
        + biquad_db("peak", 120, -20, 6, FREQ_HZ, FS)
        + biquad_db("peak", 290, -6, 2, FREQ_HZ, FS)
        + biquad_db("peak", 2500, -8, 1, FREQ_HZ, FS)
    )
    channel = RoomChannel(mag, np.ones(len(FREQ_HZ)), 0.0, 0.0)
    room = RoomResult(FREQ_HZ, {"A": channel}, [0], [])

    design = fit_peq(room, TargetCurve())

    assert design.bands
    for band in design.bands:
        low, high = gain_limits(band.frequency)
        assert low <= band.gain <= high
    boost = sum(biquad_db("peak", b.frequency, b.gain, b.q, FREQ_HZ, FS) for b in design.bands)
    assert design.preamp_db <= -float(np.max(boost)) + 1e-9


@pytest.mark.parametrize(("f0", "gain", "q"), [(310, 10, 5), (330, 8, 4), (350, 12, 3)])
def test_peq_bands_keep_the_q_limits_of_where_they_end(f0: float, gain: float, q: float) -> None:
    """A band that moves across 300 Hz or would turn a cut into a boost keeps to its Q limits."""
    mag = biquad_db("peak", f0, gain, q, FREQ_HZ, FS)
    room = RoomResult(
        FREQ_HZ, {"A": RoomChannel(mag, np.ones(len(FREQ_HZ)), 0.0, 0.0)}, [0, 1, 2], []
    )

    for band in fit_peq(room, TargetCurve(), modes={}).bands:
        if band.type == "peak":
            q_lo, q_hi = peq._q_limits(band.frequency, band.gain)
            assert q_lo - 1e-9 <= band.q <= q_hi + 1e-9


def test_peq_boosts_nothing_below_the_speakers_low_limit() -> None:
    """A dip filled just above the roll-off leaves the bass the speaker cannot play as it was."""
    roll_off = np.clip(np.log2(FREQ_HZ / 60) * 24, -30, 0)
    dip = -4 * np.exp(-0.5 * (np.log2(FREQ_HZ / 80) / 0.3) ** 2)
    room = RoomResult(
        FREQ_HZ,
        {"A": RoomChannel(roll_off + dip, np.ones(len(FREQ_HZ)), 0.0, 0.0)},
        [0, 1, 2],
        [],
    )
    f_lo = desired_corrections(room, TargetCurve(), 8000.0)["A"].corrected_range_hz[0]

    gain = fit_peq(room, TargetCurve(), modes={}).predicted_db["A"] - room.channels["A"].mag_db

    assert gain[f_lo / 1.26 >= FREQ_HZ].max() < 0.3


def test_peq_corrects_mode_below_reflection_notch() -> None:
    """A seat notch from an early reflection does not end the range above a bass mode."""
    reflection = 20 * np.log10(np.abs(1 + 0.7 * np.exp(-2j * np.pi * FREQ_HZ / 300)))
    _, roll_off = sig.freqz(*sig.butter(2, 35, "highpass", fs=FS), worN=FREQ_HZ, fs=FS)
    mag = reflection + biquad_db("peak", 50, 12, 5, FREQ_HZ, FS) + 20 * np.log10(np.abs(roll_off))
    channel = RoomChannel(mag, np.ones(len(FREQ_HZ)), 0.0, 0.0)
    room = RoomResult(FREQ_HZ, {"A": channel}, [0], [])

    design = fit_peq(room, TargetCurve())

    assert any(40 <= b.frequency <= 63 and b.gain < -3 for b in design.bands)


def test_peq_cuts_a_mode_among_treble_ripple() -> None:
    """A weak first band does not end the fit before it reaches a bass mode."""
    ripple = 2.5 * np.sin(2 * np.pi * np.log2(FREQ_HZ) * 3) * (FREQ_HZ > 500)
    mag = biquad_db("peak", 50, 8, 8, FREQ_HZ, FS) + ripple
    channel = RoomChannel(mag, np.ones(len(FREQ_HZ)), 0.0, 0.0)
    room = RoomResult(FREQ_HZ, {"A": channel}, [0], [])

    design = fit_peq(room, TargetCurve())

    assert any(45 <= b.frequency <= 56 and b.gain < -3 for b in design.bands)


def test_peq_slopes_match_the_peak_response() -> None:
    """The fit's derivatives by log frequency, gain and log Q follow `biquad_db`."""
    f0, gain, q = np.array([55.0, 2500.0]), np.array([-10.0, 2.0]), np.array([6.0, 0.7])
    slopes = _peak_slopes_db(f0, gain, q, FREQ_HZ, FS)

    step = 1e-5
    for k, p in np.ndindex(2, 3):
        up, down = (
            biquad_db(
                "peak",
                f0[k] * np.exp(d[0]),
                gain[k] + d[1],
                q[k] * np.exp(d[2]),
                FREQ_HZ,
                FS,
            )
            for d in (np.eye(3)[p] * step, -np.eye(3)[p] * step)
        )
        numeric = (up - down) / (2 * step)
        np.testing.assert_allclose(slopes[p, k], numeric, atol=1e-4 * np.max(np.abs(numeric)))


def _box_cut_fit(favor_peaks: bool) -> tuple[float, float]:
    """Return the RMS of what a fit leaves above and below a 2 dB cut wanted from 800 Hz to 2 kHz."""
    desired = np.where((FREQ_HZ > 800) & (FREQ_HZ < 2000), -2.0, 0.0)
    ones = np.ones(len(FREQ_HZ))
    corr = Correction(desired, ones, np.zeros(len(FREQ_HZ)), (20.0, 8000.0), HIGH_BOOST_DB * ones)
    bands = _fit_channel(corr, FREQ_HZ, FS, favor_peaks)
    left = (_response_db(bands, FREQ_HZ, FS) - desired)[(FREQ_HZ >= 300) & (FREQ_HZ <= 5000)]
    return (
        float(np.sqrt(np.mean(np.clip(left, 0, None) ** 2))),
        float(np.sqrt(np.mean(np.clip(left, None, 0) ** 2))),
    )


def test_peq_fit_leaves_less_peak_than_dip_when_favoring_peaks() -> None:
    """A fit that weighs peaks double leaves the response less above the target than below it."""
    plain_peak, plain_dip = _box_cut_fit(favor_peaks=False)
    peak, dip = _box_cut_fit(favor_peaks=True)

    assert plain_peak > plain_dip
    assert peak < 0.7 * dip


def test_peq_refinement_jacobian_follows_the_peak_weighted_residual(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fit's analytic Jacobian matches the numeric one, peak weight included."""
    calls: list[tuple[Any, Any, np.ndarray]] = []

    def spy(fun: Any, x0: np.ndarray, *, jac: Any, **kwargs: Any) -> Any:
        calls.append((fun, jac, x0))
        return least_squares(fun, x0, jac=jac, **kwargs)

    monkeypatch.setattr(peq, "least_squares", spy)
    mag = biquad_db("peak", 1200, 5, 1.0, FREQ_HZ, FS) + biquad_db("peak", 80, 8, 4, FREQ_HZ, FS)
    channel = RoomChannel(mag, np.ones(len(FREQ_HZ)), 0.0, 0.0)

    fit_peq(RoomResult(FREQ_HZ, {"A": channel}, [0, 1, 2], []), TargetCurve(), modes={})

    fun, jac, x0 = calls[0]
    # off the start, where a band placed on a grid point leaves a residual of exactly 0
    x = x0 + 0.01
    n = len(FREQ_HZ)
    assert (fun(x)[:n] < 0).any()
    step = 1e-6
    numeric = np.column_stack(
        [(fun(x + step * e) - fun(x - step * e)) / (2 * step) for e in np.eye(len(x))]
    )
    np.testing.assert_allclose(jac(x)[:n], numeric[:n], atol=1e-3 * np.max(np.abs(numeric[:n])))


def test_favoring_peaks_lets_a_narrow_notch_pull_the_fit_input_down_less() -> None:
    """The cubic mean above the bass keeps a narrow treble notch from dragging the smoothed curve."""
    mag = biquad_db("peak", 2000, -20, 8, FREQ_HZ, FS)
    room = RoomResult(FREQ_HZ, {"A": RoomChannel(mag, np.ones(len(FREQ_HZ)), 0.0, 0.0)}, [0], [])
    at = int(np.argmin(np.abs(FREQ_HZ - 2000)))

    plain, favored = (
        desired_corrections(room, TargetCurve(), 8000.0, favor_peaks=favor)["A"].measured_db[at]
        for favor in (False, True)
    )

    assert favored > plain + 0.4
