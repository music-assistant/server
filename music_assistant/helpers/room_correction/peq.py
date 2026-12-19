"""Parametric EQ fit: the default correction, mapping 1:1 to `ParametricEQFilter`."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import scipy.signal as sig
from scipy.optimize import least_squares

from .models import FloatArray, PEQBand, PEQDesign, RoomResult
from .modes import ModalBand, response_db, room_modes, smoothed_db
from .pair_cancel import peak_gain
from .target import (
    LOW_BOOST_DB,
    PEAK_WEIGHT,
    RANGE_FLOOR_HZ,
    TRANSITION_HZ,
    Correction,
    TargetCurve,
    biquad_db,
    desired_corrections,
    gain_limits,
    quadratic_power,
)

MAX_BANDS = 10
PEAK_CANDIDATES = 6
MIN_IMPROVEMENT = 0.01
MIN_BAND_GAIN_DB = 0.5
CENTER_RANGE_OCT = 1 / 3
MIN_BANDWIDTH_OCT = 1 / 12
SCORE_SMOOTH_POINTS = 9
BOOST_PENALTY = 3.0
GAIN_PULL = 0.05
# the refinement converges well within this, some targets crawl on for thousands of steps
MAX_REFINE_EVALUATIONS = 200
CROSS_FEED_FFT = 1 << 17
# Q limits: narrow cuts are allowed for room modes, boosts and anything above the transition stay broad.
Q_LOW_CUT = (0.5, 8.0)
Q_LOW_BOOST = (0.5, 2.0)
Q_HIGH = (0.4, 1.4)


def fit_peq(
    room: RoomResult,
    target: TargetCurve,
    *,
    range_hi_hz: float = 8000.0,
    strong_correction: bool = False,
    modes: dict[str, list[ModalBand]] | None = None,
    offset_modes: dict[str, list[ModalBand]] | None = None,
    dip_lift: bool = False,
    favor_peaks: bool = True,
    respect_speaker_bass: bool = True,
    cross_feed: FloatArray | None = None,
) -> PEQDesign:
    """
    Fit peaking bands per channel to the desired correction.

    Bands are placed greedily at the peak of the weighted error (kept only when they cut the
    error by 1% or more), then refined jointly with bounds on frequency, gain and Q. Bands under
    0.5 dB are dropped. The cuts on ringing modes come first, with the Q their decay asks for, and
    the other bands fit what their smoothed level leaves. The bass and treble shelves of the sound
    setting come on top as they are. The preamp cancels the largest summed boost over all channels.

    :param room: Combined room result.
    :param target: Target curve.
    :param range_hi_hz: Top of the corrected range (8 kHz for phones, 16 kHz with calibration).
    :param strong_correction: Correct low-confidence frequencies too, with wider limits above the bass.
    :param modes: Modal cuts per channel, found from the room when None.
    :param offset_modes: Modal cuts per channel whose smoothed level the other bands leave to
        them, `modes` when None.
    :param dip_lift: Lift broad dips where confidence is high past the normal boost limit.
    :param favor_peaks: Weigh peaks the fit leaves over dips, in the fit and its input.
    :param respect_speaker_bass: Boost at most a fraction of a dB where the speaker processes its
        own bass.
    :param cross_feed: The `cross_feed_taps` of a pair cancel that follow the bands, whose gain the
        preamp covers too.
    """
    if modes is None:
        modes = room_modes(room)
    if offset_modes is None:
        offset_modes = modes
    bands: list[PEQBand] = []
    predicted: dict[str, FloatArray] = {}
    ranges: dict[str, tuple[float, float]] = {}
    max_boost = 0.0
    corrections = desired_corrections(
        room,
        target,
        range_hi_hz,
        strong_correction=strong_correction,
        dip_lift=dip_lift,
        favor_peaks=favor_peaks,
        respect_speaker_bass=respect_speaker_bass,
    )
    for ch, rc in room.channels.items():
        corr = corrections[ch]
        modal = modes.get(ch, [])
        offset_db = smoothed_db(offset_modes.get(ch, []), room.freq_hz, room.fs)
        corr = replace(corr, desired_db=corr.desired_db - offset_db)
        fitted = _fit_channel(corr, room.freq_hz, room.fs, favor_peaks)
        response = (
            _response_db(fitted, room.freq_hz, room.fs)
            + response_db(modal, room.freq_hz, room.fs)
            + corr.shelves_db(room.freq_hz, room.fs)
        )
        bands += [PEQBand(ch, "peak", b.freq_hz, b.q, b.gain_db) for b in modal]
        bands += [PEQBand(ch, "peak", f0, q, gain) for f0, gain, q in fitted]
        bands += [PEQBand(ch, kind, f0, q, gain) for kind, f0, gain, q in corr.shelves]
        predicted[ch] = rc.mag_db + response
        ranges[ch] = corr.corrected_range_hz
        max_boost = max(max_boost, float(np.max(response)), corr.shelves_peak_db(room.fs))
    if cross_feed is not None:
        # the cross-feed meets the narrow modal cuts, which the analysis grid can miss
        f = np.fft.rfftfreq(CROSS_FEED_FFT, 1 / room.fs).astype(np.float64)
        gain = {}
        for ch in room.channels:
            db = [
                biquad_db(b.type, b.frequency, b.gain, b.q, f, room.fs)
                for b in bands
                if b.channel == ch
            ]
            gain[ch] = 10 ** (np.sum(db, axis=0) / 20)
        feed = np.abs(np.fft.rfft(cross_feed, CROSS_FEED_FFT, axis=0))
        max_boost = max(max_boost, 20 * np.log10(peak_gain(gain, feed)))
    return PEQDesign(
        preamp_db=-max_boost, bands=bands, predicted_db=predicted, corrected_range_hz=ranges
    )


def _response_db(bands: list[tuple[float, float, float]], freqs: FloatArray, fs: int) -> FloatArray:
    if not bands:
        return np.zeros(len(freqs))
    f0, gain, q = np.array(bands, dtype=np.float64).T
    return np.asarray(np.sum(biquad_db("peak", f0, gain, q, freqs, fs), axis=0), dtype=np.float64)


def _q_limits(f0: float, gain: float) -> tuple[float, float]:
    if f0 < TRANSITION_HZ:
        return Q_LOW_CUT if gain < 0 else Q_LOW_BOOST
    return Q_HIGH


def _band_at(
    err: FloatArray, i: int, freqs: FloatArray, corr: Correction
) -> tuple[float, float, float]:
    """Return the band that cuts or fills the error around `i`, as (frequency, gain, Q)."""
    f0 = float(freqs[i])
    cut = gain_limits(f0, corr.strong_correction)[0]
    gain = float(np.clip(err[i], cut, corr.boost_db[i]))
    same = (np.abs(err) >= abs(err[i]) / 2) & (np.sign(err) == np.sign(err[i]))
    j0, j1 = i, i
    while j0 > 0 and same[j0 - 1]:
        j0 -= 1
    while j1 < len(err) - 1 and same[j1 + 1]:
        j1 += 1
    bw = max(float(np.log2(freqs[j1] / freqs[j0])), MIN_BANDWIDTH_OCT)
    return f0, gain, float(np.clip(np.sqrt(2**bw) / (2**bw - 1), *_q_limits(f0, gain)))


def _fit_channel(
    corr: Correction, freqs: FloatArray, fs: int, favor_peaks: bool
) -> list[tuple[float, float, float]]:
    """Return the EQ bands that best follow the desired correction, as (frequency, gain, Q)."""
    f_lo, f_hi = corr.corrected_range_hz
    in_range = (freqs >= f_lo) & (freqs <= f_hi)
    peak_weight = PEAK_WEIGHT if favor_peaks else 1.0
    target = corr.desired_db

    def weight(err: FloatArray) -> FloatArray:
        # an error below 0 is a response the bands leave above the target
        return np.asarray(corr.weight * np.where(err < 0, peak_weight, 1.0), dtype=np.float64)

    err = target.copy()
    sse = start_sse = float(np.sum(weight(err) * err**2))
    bands: list[tuple[float, float, float]] = []
    # add one band at a time at the largest errors left, until a band no longer helps enough
    for _ in range(MAX_BANDS):
        score = np.abs(sig.savgol_filter(weight(err) * err, SCORE_SMOOTH_POINTS, 2)) * in_range
        peaks, _ = sig.find_peaks(np.concatenate([[0.0], score, [0.0]]))
        best: tuple[float, FloatArray, tuple[float, float, float]] | None = None
        for i in peaks[np.argsort(score[peaks - 1])[::-1][:PEAK_CANDIDATES]] - 1:
            band = _band_at(err, int(i), freqs, corr)
            new_err = err - biquad_db("peak", *band, freqs, fs)
            new_sse = float(np.sum(weight(new_err) * new_err**2))
            if best is None or new_sse < best[0]:
                best = (new_sse, new_err, band)
        if best is None or sse - best[0] < MIN_IMPROVEMENT * start_sse:
            break
        sse, err = best[0], best[1]
        bands.append(best[2])
    if not bands:
        return []
    max_boost = np.maximum(LOW_BOOST_DB, corr.boost_db)
    if corr.own_bass is not None:
        max_boost = np.where(corr.own_bass, corr.boost_db, max_boost)
    max_boost = np.where((freqs < f_lo) & (f_lo > RANGE_FLOOR_HZ), 0.0, max_boost)

    def unpack(v: FloatArray) -> list[tuple[float, float, float]]:
        return [
            (float(np.exp(v[3 * k])), float(v[3 * k + 1]), float(np.exp(v[3 * k + 2])))
            for k in range(len(bands))
        ]

    def residual(v: FloatArray) -> FloatArray:
        response = _response_db(unpack(v), freqs, fs)
        over = np.clip(response - max_boost, 0, None)
        err = target - response
        return np.concatenate(
            [np.sqrt(weight(err)) * err, BOOST_PENALTY * over, GAIN_PULL * v[1::3]]
        )

    x0, lo, hi = _refine_bounds(bands, corr, freqs)

    def jacobian(v: FloatArray) -> FloatArray:
        slopes = _peak_slopes_db(np.exp(v[0::3]), v[1::3], np.exp(v[2::3]), freqs, fs)
        response = _response_db(unpack(v), freqs, fs)
        boosted = response > max_boost
        root_weight = np.sqrt(weight(target - response))
        n = len(freqs)
        jac = np.zeros((2 * n + len(bands), len(v)))
        for p in range(3):
            jac[:n, p::3] = -root_weight[:, None] * slopes[p].T
            jac[n : 2 * n, p::3] = BOOST_PENALTY * boosted[:, None] * slopes[p].T
        jac[2 * n :, 1::3] = GAIN_PULL * np.eye(len(bands))
        return jac

    # then tune all bands together, each within its limits
    start = np.clip(x0, np.array(lo) + 1e-9, np.array(hi) - 1e-9)
    solution = least_squares(
        residual, start, jac=jacobian, bounds=(lo, hi), max_nfev=MAX_REFINE_EVALUATIONS
    )
    return [b for b in unpack(solution.x) if abs(b[1]) >= MIN_BAND_GAIN_DB]


def _refine_bounds(
    bands: list[tuple[float, float, float]], corr: Correction, freqs: FloatArray
) -> tuple[list[float], list[float], list[float]]:
    """Return the refinement's start and its lower and upper bounds, as log f0, gain and log Q."""
    f_lo, f_hi = corr.corrected_range_hz
    x0: list[float] = []
    lo: list[float] = []
    hi: list[float] = []
    for f0, gain, q in bands:
        q_lo, q_hi = _q_limits(f0, gain)
        g_lo, g_hi = gain_limits(f0, corr.strong_correction)
        g_hi = max(g_hi, float(np.interp(f0, freqs, corr.boost_db)))
        f_min, f_max = max(f0 * 2**-CENTER_RANGE_OCT, f_lo), min(f0 * 2**CENTER_RANGE_OCT, f_hi)
        # the limits hold on the band's side of the transition, the Q of a bass cut only for a cut
        if f0 < TRANSITION_HZ:
            f_max = min(f_max, np.nextafter(TRANSITION_HZ, 0.0))
            if gain < 0:
                g_hi = 0.0
        else:
            f_min = max(f_min, TRANSITION_HZ)
        x0 += [np.log(f0), gain, np.log(q)]
        lo += [np.log(f_min), g_lo, np.log(q_lo)]
        hi += [np.log(f_max), g_hi, np.log(q_hi)]
    return x0, lo, hi


def _peak_slopes_db(
    f0: FloatArray, gain: FloatArray, q: FloatArray, freqs: FloatArray, fs: int
) -> FloatArray:
    """Return how each band's response in dB changes with its log `f0`, `gain` and log `q`."""
    a = 10 ** (gain / 40)
    w0 = 2 * np.pi * f0 / fs
    alpha = np.sin(w0) / (2 * q)
    cw = np.cos(w0)
    s = np.sin(np.pi * freqs / fs) ** 2
    num = (1 + alpha * a, -2 * cw, 1 - alpha * a)
    den = (1 + alpha / a, -2 * cw, 1 - alpha / a)
    zero = np.zeros(len(f0))
    d_a = (zero, a * np.log(10) / 40, zero)
    d_alpha = (np.cos(w0) * w0 / (2 * q), zero, -alpha)
    d_cw = (-np.sin(w0) * w0, zero, zero)
    out = np.empty((3, len(f0), len(freqs)))
    for p in range(3):
        d_num0 = a * d_alpha[p] + alpha * d_a[p]
        d_den0 = d_alpha[p] / a - alpha * d_a[p] / a**2
        out[p] = (10 / np.log(10)) * (
            _power_slope(num, (d_num0, -2 * d_cw[p], -d_num0), s) / quadratic_power(num, s)
            - _power_slope(den, (d_den0, -2 * d_cw[p], -d_den0), s) / quadratic_power(den, s)
        )
    return out


def _power_slope(
    c: tuple[FloatArray, FloatArray, FloatArray],
    d: tuple[FloatArray, FloatArray, FloatArray],
    s: FloatArray,
) -> FloatArray:
    """Return the change of `quadratic_power(c, s)` when the coefficients change by `d`."""
    c0, c1, c2 = (x[:, None] for x in c)
    d0, d1, d2 = (x[:, None] for x in d)
    total = 2 * (c0 + c1 + c2)
    slope: FloatArray = (
        (total - 4 * s * (c1 + 4 * c2) + 16 * c2 * s**2) * d0
        + (total - 4 * s * (c0 + c2)) * d1
        + (total - 4 * s * (c1 + 4 * c0) + 16 * c0 * s**2) * d2
    )
    return slope
