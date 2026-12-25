"""Target curve and the desired correction shared by the PEQ and FIR designs."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Literal

import numpy as np
import numpy.typing as npt

from .analysis import smooth_power
from .models import FREQ_HZ, FloatArray, RoomResult

# Below the transition frequency room modes dominate, so cuts may be deep and boosts stay small.
TRANSITION_HZ = 300.0
LOW_CUT_DB, LOW_BOOST_DB = -12.0, 3.0
HIGH_CUT_DB, HIGH_BOOST_DB = -3.0, 2.0
STRONG_HIGH_CUT_DB, STRONG_HIGH_BOOST_DB = -8.0, 3.0
BASS_SHELF_HZ = 100.0
TREBLE_SHELF_HZ = 8000.0
SOUND_SHELF_Q = 0.7
# A bass boost is undone by a steeper shelf at the low limit.
BASS_STOP_Q = 1.0
# A tilt on top is a low shelf cut and a high shelf boost of this gain per dB per octave.
TILT_SHELF_HZ = (150.0, 3000.0)
TILT_SHELF_Q = 0.5
TILT_SHELF_DB_PER_SLOPE = 4.25
OFFSET_BAND_HZ = (300.0, 3000.0)
# A phone's capture path can read the broad treble a few dB off, a narrow peak or dip it reads well.
TREND_OFFSET_BAND_HZ = (300.0, 1000.0)
TREND_FADE_HZ = (1000.0, 1600.0)
TREND_OCT = 1.0
# A roll-off is told against the level of the decade above it.
RANGE_REF_SPAN = 10.0
RANGE_FLOOR_HZ = 25.0
RANGE_DROP_DB = 6.0
# A roll-off stays down, a notch from a reflection recovers within an octave.
RANGE_DROP_SPAN_OCT = 1.0
# Phones read the treble up to 18 dB too loud, next to which everything below looks like a
# roll-off. So the search leaves the treble out, unless the speaker is down already at its start.
RANGE_SEARCH_TOP_HZ = 2000.0
# Smoothing for the fit: 1/6 octave up to 300 Hz, widening to 1/2 octave from 1 kHz.
FIT_SMOOTH_HZ = (300.0, 1000.0)
FIT_SMOOTH_OCT = (1 / 6, 1 / 2)
WEIGHT_FLOOR = 1e-3
CENTER_CHANNELS = ("FL", "FR")
# A dip this far below the mean of the 2 octaves around it, this broad and with this much
# confidence may be lifted past the normal boost limit.
DIP_LIFT_BOOST_DB = 6.0
DIP_LIFT_DEPTH_DB = 3.0
DIP_LIFT_CONTEXT_OCT = 2.0
DIP_LIFT_MIN_OCT = 1 / 3
DIP_LIFT_CONFIDENCE = 0.8
# Below 3 spots the spread cannot tell a seat-specific peak or dip from a room mode.
SPREAD_MIN_SPOTS = 3
# A following target takes the speaker's slope over this band, within these limits.
FOLLOW_FIT_HZ = (400.0, 4000.0)
FOLLOW_SLOPE_DB_PER_OCTAVE = (-1.5, 0.0)
# Peaks are heard more than dips: above the transition the fit smooths with a cubic mean of the
# magnitude, and a fitted response above the target counts double.
PEAK_SMOOTH_ORDER = 1.5
PEAK_WEIGHT = 2.0

type BoolArray = npt.NDArray[np.bool_]
type BiquadKind = Literal["peak", "low_shelf", "high_shelf"]
type Shelf = tuple[BiquadKind, float, float, float]


@dataclass
class TargetCurve:
    """The response the correction aims for, up to a level offset."""

    low_shelf_db: float = 3.0
    low_shelf_hz: float = 105.0
    low_shelf_q: float = 0.7
    # the slope above the transition when the speaker's own slope is not known
    tilt_db_per_octave: float = -0.6
    tilt_pivot_hz: float = 1000.0
    # above the transition the curve takes the speaker's own slope, this much steeper or
    # flatter, and None keeps the fixed tilt always
    follow_offset_db_per_octave: float | None = 0.0
    # shelves on top of the correction, not part of the response it aims for
    bass_db: float = 0.0
    treble_db: float = 0.0
    # take the level from 300 Hz to 1 kHz and follow the measured response's 1 octave mean above
    # 1 kHz, so only what is narrower than about an octave is corrected there
    follow_treble_trend: bool = False
    # tilts the sound on top of the correction like `bass_db` and `treble_db`
    tilt_on_top_db_per_octave: float = 0.0

    def response_db(
        self,
        freq_hz: FloatArray = FREQ_HZ,
        fs: int = 48000,
        speaker_slope_db_per_octave: float | None = None,
    ) -> FloatArray:
        """
        Return the target in dB at `freq_hz`.

        :param speaker_slope_db_per_octave: The speaker's own slope above the transition, which
            a following curve takes. None keeps the fixed tilt.
        """
        shelf = biquad_db(
            "low_shelf", self.low_shelf_hz, self.low_shelf_db, self.low_shelf_q, freq_hz, fs
        )
        tilt: FloatArray = self.tilt_db_per_octave * np.log2(freq_hz / self.tilt_pivot_hz)
        if self.follow_offset_db_per_octave is not None and speaker_slope_db_per_octave is not None:
            slope = speaker_slope_db_per_octave + self.follow_offset_db_per_octave
            at_transition = self.tilt_db_per_octave * np.log2(TRANSITION_HZ / self.tilt_pivot_hz)
            followed = at_transition + slope * np.log2(freq_hz / TRANSITION_HZ)
            tilt = np.where(freq_hz > TRANSITION_HZ, followed, tilt)
        return shelf + tilt


# Toole: in-room curves of well-liked speakers fall about 0 to 8 dB from bass to treble,
# less in a dead room and more in a reflective one. Reference stays within about 1 dB of the
# in-room curve Olive's listeners preferred from 50 Hz to 10 kHz (Toole 2015, Fig. 14).
TARGET_PRESETS: dict[str, TargetCurve] = {
    "neutral": TargetCurve(),
    "warm": TargetCurve(tilt_db_per_octave=-1.0, follow_offset_db_per_octave=-0.4),
    "bright": TargetCurve(tilt_db_per_octave=-0.2, follow_offset_db_per_octave=0.4),
    "reference": TargetCurve(follow_offset_db_per_octave=None),
}


def sound_target(preset: str, bass_db: float = 0.0, treble_db: float = 0.0) -> TargetCurve:
    """
    Return the target of a sound setting.

    :param preset: A key of `TARGET_PRESETS`.
    :param bass_db: Gain of a low shelf at 100 Hz on top of the correction.
    :param treble_db: Gain of a high shelf at 8 kHz on top of the correction.
    """
    return replace(TARGET_PRESETS[preset], bass_db=bass_db, treble_db=treble_db)


@dataclass
class Correction:
    """The correction one channel wants, before it is fitted to filters."""

    # already limited, and pulled toward 0 dB where confidence is low (unless
    # `strong_correction`) or outside `corrected_range_hz`
    desired_db: FloatArray
    # how much each frequency matters to a fit
    weight: FloatArray
    # the smoothed response the correction was derived from
    measured_db: FloatArray
    corrected_range_hz: tuple[float, float]
    # the boost limit per frequency
    boost_db: FloatArray
    strong_correction: bool = False
    # False when the response shows no roll-off, the range then starts at the lowest frequency a
    # correction reaches
    low_limit_found: bool = True
    # the level the target was moved to
    offset_db: float = 0.0
    # where boosts are held off because the speaker processes its own bass, None where none are
    own_bass: BoolArray | None = None
    # the bass and treble of the sound setting as (kind, frequency, gain, Q), on top of
    # `desired_db`, with a bass boost undone again at the low end of `corrected_range_hz`
    shelves: list[Shelf] = field(default_factory=list)

    def takes_no_boost(self, freq_hz: FloatArray) -> BoolArray:
        """
        Return where nothing is boosted: below the speaker's roll-off and in bass it processes itself.

        :param freq_hz: The frequencies the correction is on.
        """
        f_lo = self.corrected_range_hz[0]
        below_roll_off = (freq_hz < f_lo) & (f_lo > RANGE_FLOOR_HZ)
        return below_roll_off if self.own_bass is None else below_roll_off | self.own_bass

    def shelves_db(self, freq_hz: FloatArray, fs: int) -> FloatArray:
        """Return the response of `shelves` at `freq_hz`."""
        return sum(
            (biquad_db(*shelf, freq_hz, fs) for shelf in self.shelves), np.zeros(len(freq_hz))
        )

    def shelves_peak_db(self, fs: int) -> float:
        """Return the highest gain of `shelves` at 0 Hz and at half of `fs`, beyond the grid."""
        return float(np.max(self.shelves_db(np.array([0.0, fs / 2]), fs)))


@dataclass
class Centering:
    """How the right speaker of a stereo pair differs from the left at the seat."""

    # FR minus FL once each is corrected to its own level
    level_db: float
    # FR minus FL arrival
    delay_s: float
    # the cut per channel that brings the louder speaker down to the other
    gain_db: dict[str, float]


def biquad_db(
    kind: BiquadKind,
    f0: float | FloatArray,
    gain_db: float | FloatArray,
    q: float | FloatArray,
    freq_hz: FloatArray,
    fs: int,
) -> FloatArray:
    """
    Return how much one EQ band boosts or cuts each frequency, in the RBJ design MA's DSP uses.

    Given arrays of `f0`, `gain_db` and `q`, return one response per row instead.
    """
    a = 10 ** (np.asarray(gain_db, dtype=np.float64) / 40)
    w0 = 2 * np.pi * np.asarray(f0, dtype=np.float64) / fs
    alpha = np.sin(w0) / (2 * np.asarray(q, dtype=np.float64))
    cw = np.cos(w0)
    if kind == "peak":
        b = (1 + alpha * a, -2 * cw, 1 - alpha * a)
        den = (1 + alpha / a, -2 * cw, 1 - alpha / a)
    else:
        sa = 2 * np.sqrt(a) * alpha
        sign = 1 if kind == "high_shelf" else -1
        b = (
            a * ((a + 1) + sign * (a - 1) * cw + sa),
            -2 * sign * a * ((a - 1) + sign * (a + 1) * cw),
            a * ((a + 1) + sign * (a - 1) * cw - sa),
        )
        den = (
            (a + 1) - sign * (a - 1) * cw + sa,
            2 * sign * ((a - 1) - sign * (a + 1) * cw),
            (a + 1) - sign * (a - 1) * cw - sa,
        )
    s = np.sin(np.pi * np.asarray(freq_hz, dtype=np.float64) / fs) ** 2
    return np.asarray(
        10 * np.log10(quadratic_power(b, s) / quadratic_power(den, s)), dtype=np.float64
    )


def quadratic_power(c: tuple[FloatArray, FloatArray, FloatArray], s: FloatArray) -> FloatArray:
    """
    Return |c0 + c1 z^-1 + c2 z^-2|^2 on the unit circle, one row per coefficient.

    :param c: The coefficients, arrays of one value per row.
    :param s: The sin^2 of half the angle of each point, which keeps the precision of small angles.
    """
    c0, c1, c2 = (np.asarray(x, dtype=np.float64)[..., None] for x in c)
    power: FloatArray = (
        (c0 + c1 + c2) ** 2 - 4 * s * (c1 * (c0 + c2) + 4 * c0 * c2) + 16 * c0 * c2 * s**2
    )
    return power


def desired_corrections(
    room: RoomResult,
    target: TargetCurve,
    range_hi_hz: float,
    *,
    strong_correction: bool = False,
    dip_lift: bool = False,
    favor_peaks: bool = True,
    respect_speaker_bass: bool = True,
) -> dict[str, Correction]:
    """
    Return what each channel of `room` should be corrected by.

    The target is offset to the confidence-weighted mean of 300 Hz-3 kHz (300 Hz-1 kHz when it
    follows the treble trend). A following target takes the slope all channels share from 400 Hz
    to 4 kHz, limited to -1.5 to 0 dB per octave, once the room has 3 or more spots. The low
    limit is where the speaker rolls off, at least 25 Hz. A response without a roll-off is
    corrected from 25 Hz, which `low_limit_found` tells. The bass and treble of
    `target` come on top as shelves, outside the limits and the trusted range. A bass boost stops at the low limit, and there is none where the speaker
    processes its own bass or its low limit lies above the bass shelf.

    :param room: Combined room result.
    :param target: Target curve.
    :param range_hi_hz: Top of the corrected range.
    :param strong_correction: Correct every measured frequency fully, whatever its confidence, and cut
        deeper and boost more above the bass.
    :param dip_lift: Lift broad dips where confidence is high by up to `DIP_LIFT_BOOST_DB`.
    :param favor_peaks: Let peaks above the transition count more than dips in the smoothing.
    :param respect_speaker_bass: Boost nothing and lift no dip where the speaker processes its
        own bass.
    :raises ValueError: When a response or confidence of `room` holds a value that is no number.
    """
    for ch, rc in room.channels.items():
        if not (np.isfinite(rc.mag_db).all() and np.isfinite(rc.confidence).all()):
            raise ValueError(f"The response or the confidence of channel {ch} holds no number")
    widths = _fit_widths(room.freq_hz)
    measured = {
        ch: _smoothed_db(rc.mag_db, widths, room.freq_hz, favor_peaks)
        for ch, rc in room.channels.items()
    }
    slope = None
    if target.follow_offset_db_per_octave is not None and len(room.spots_used) >= SPREAD_MIN_SPOTS:
        slope = _shared_slope(
            measured, {ch: rc.confidence for ch, rc in room.channels.items()}, room.freq_hz
        )
    target_db = target.response_db(room.freq_hz, room.fs, slope)
    sound: list[Shelf] = [
        ("low_shelf", BASS_SHELF_HZ, target.bass_db, SOUND_SHELF_Q),
        ("high_shelf", TREBLE_SHELF_HZ, target.treble_db, SOUND_SHELF_Q),
    ]
    if tilt := target.tilt_on_top_db_per_octave * TILT_SHELF_DB_PER_SLOPE:
        sound += [
            ("low_shelf", TILT_SHELF_HZ[0], -tilt, TILT_SHELF_Q),
            ("high_shelf", TILT_SHELF_HZ[1], tilt, TILT_SHELF_Q),
        ]
    shelves = [shelf for shelf in sound if shelf[2]]
    return {
        ch: _channel_correction(
            measured[ch],
            rc.confidence,
            target_db,
            range_hi_hz,
            room.freq_hz,
            strong_correction=strong_correction,
            dip_lift=dip_lift,
            own_bass=rc.own_bass if respect_speaker_bass else None,
            shelves=shelves,
            follow_trend=target.follow_treble_trend,
        )
        for ch, rc in room.channels.items()
    }


def bass_limit_hz(room: RoomResult) -> float:
    """
    Return the frequency the channel of `room` with the deepest bass plays down to.

    A channel without a roll-off counts as playing down to `RANGE_FLOOR_HZ`.

    :param room: Combined room result.
    """
    return min(
        _low_limit(
            _smoothed_db(rc.mag_db, _fit_widths(room.freq_hz), room.freq_hz, favor_peaks=False),
            room.freq_hz,
            RANGE_SEARCH_TOP_HZ,
        )[0]
        for rc in room.channels.values()
    )


def stereo_centering(
    room: RoomResult, target: TargetCurve, range_hi_hz: float, favor_peaks: bool = True
) -> Centering | None:
    """
    Return how far a stereo pair sits off center, None unless the room holds just FL and FR.

    :param room: Combined room result.
    :param target: Target curve.
    :param range_hi_hz: Top of the corrected range.
    :param favor_peaks: Let peaks above the transition count more than dips in the smoothing.
    """
    if set(room.channels) != set(CENTER_CHANNELS):
        return None
    corrections = desired_corrections(room, target, range_hi_hz, favor_peaks=favor_peaks)
    offsets = {ch: corr.offset_db for ch, corr in corrections.items()}
    quieter = min(offsets.values())
    left, right = CENTER_CHANNELS
    return Centering(
        level_db=offsets[right] - offsets[left],
        delay_s=room.channels[right].delay_s - room.channels[left].delay_s,
        gain_db={ch: quieter - offset for ch, offset in offsets.items()},
    )


def gain_limits(freq: float, strong_correction: bool = False) -> tuple[float, float]:
    """Return the allowed cut and boost at `freq`."""
    if freq < TRANSITION_HZ:
        cut, boost = LOW_CUT_DB, LOW_BOOST_DB
    else:
        cut, boost = (
            (STRONG_HIGH_CUT_DB, STRONG_HIGH_BOOST_DB)
            if strong_correction
            else (HIGH_CUT_DB, HIGH_BOOST_DB)
        )
    return cut, boost


def _fit_widths(freq_hz: FloatArray) -> FloatArray:
    """Return the smoothing of a fit at each frequency, in octaves."""
    return np.asarray(
        np.interp(np.log2(freq_hz), np.log2(FIT_SMOOTH_HZ), FIT_SMOOTH_OCT), dtype=np.float64
    )


def _smoothed_db(
    mag_db: FloatArray, widths: FloatArray, freq_hz: FloatArray, favor_peaks: bool
) -> FloatArray:
    """Return a response smoothed for the fit, peaks weighted above the transition if asked."""
    power = 10 ** (mag_db / 10)
    smoothed = smooth_power(power, widths, freq_hz)
    if favor_peaks:
        peaks = smooth_power(power, widths, freq_hz, PEAK_SMOOTH_ORDER)
        smoothed = np.where(freq_hz < TRANSITION_HZ, smoothed, peaks)
    return np.asarray(10 * np.log10(smoothed), dtype=np.float64)


def _shared_slope(
    measured_db: dict[str, FloatArray], confidence: dict[str, FloatArray], freq_hz: FloatArray
) -> float:
    """Return how fast the channels' responses fall per octave, one slope fitted to all of them."""
    band = (freq_hz >= FOLLOW_FIT_HZ[0]) & (freq_hz <= FOLLOW_FIT_HZ[1])
    octaves = np.log2(freq_hz[band])
    covariance = variance = 0.0
    for ch, db in measured_db.items():
        weight = confidence[ch][band] + WEIGHT_FLOOR
        dx = octaves - np.average(octaves, weights=weight)
        dy = db[band] - np.average(db[band], weights=weight)
        covariance += float(np.sum(weight * dx * dy))
        variance += float(np.sum(weight * dx * dx))
    return float(np.clip(covariance / variance, *FOLLOW_SLOPE_DB_PER_OCTAVE))


def _channel_correction(
    measured: FloatArray,
    confidence: FloatArray,
    target_db: FloatArray,
    range_hi_hz: float,
    freq_hz: FloatArray,
    *,
    strong_correction: bool,
    dip_lift: bool,
    own_bass: BoolArray | None,
    shelves: list[Shelf],
    follow_trend: bool,
) -> Correction:
    """Return `desired_corrections` of one channel from its smoothed response."""
    # move the target up or down to the response's own level in the midrange
    lo, hi = TREND_OFFSET_BAND_HZ if follow_trend else OFFSET_BAND_HZ
    mid = (freq_hz >= lo) & (freq_hz <= hi)
    offset = np.average((measured - target_db)[mid], weights=confidence[mid] + WEIGHT_FLOOR)
    if follow_trend:
        fade = np.log2(freq_hz / TREND_FADE_HZ[0]) / np.log2(TREND_FADE_HZ[1] / TREND_FADE_HZ[0])
        trend = _octave_mean_db(measured - target_db - offset, TREND_OCT, freq_hz)
        target_db = target_db + np.clip(fade, 0, 1) * trend
    f_lo, low_limit_found = _low_limit(measured, freq_hz, range_hi_hz)
    # fade the correction out below the speaker's low limit and above the top of the range
    taper = np.clip(np.log2(freq_hz / f_lo) * 3 + 1, 0, 1) * np.clip(
        np.log2(range_hi_hz / freq_hz) * 2 + 1, 0, 1
    )
    low = freq_hz < TRANSITION_HZ
    high_cut, high_boost = gain_limits(TRANSITION_HZ, strong_correction)
    wanted = target_db + offset - measured
    boost = np.where(low, LOW_BOOST_DB, high_boost)
    if dip_lift:
        # how far the response lies below its mean over the octaves around each point
        depth = _octave_mean_db(measured, DIP_LIFT_CONTEXT_OCT, freq_hz) - measured
        lifted = _broad_runs(
            (depth > DIP_LIFT_DEPTH_DB) & (confidence >= DIP_LIFT_CONFIDENCE), freq_hz
        )
        # the limit grows with the depth, so it meets the normal limit at the edges of the dip
        boost = np.where(
            lifted, np.minimum(DIP_LIFT_BOOST_DB, boost + depth - DIP_LIFT_DEPTH_DB), boost
        )
    if own_bass is not None:
        boost = np.where(own_bass, 0.0, boost)
    raw = np.clip(wanted, np.where(low, LOW_CUT_DB, high_cut), boost)
    held = own_bass is not None and bool(own_bass.any())
    sound = [
        s for s in shelves if not (s[0] == "low_shelf" and s[2] > 0 and (held or f_lo >= s[1]))
    ]
    sound += [
        ("low_shelf", f_lo, -s[2], BASS_STOP_Q) for s in sound if s[0] == "low_shelf" and s[2] > 0
    ]
    applied = (confidence > 0).astype(np.float64) if strong_correction else confidence
    return Correction(
        desired_db=applied * taper * raw,
        weight=applied * taper + WEIGHT_FLOOR,
        measured_db=measured,
        corrected_range_hz=(f_lo, range_hi_hz),
        low_limit_found=low_limit_found,
        strong_correction=strong_correction,
        boost_db=boost,
        offset_db=float(offset),
        own_bass=own_bass,
        shelves=sound,
    )


def _low_limit(measured: FloatArray, freq_hz: FloatArray, range_hi_hz: float) -> tuple[float, bool]:
    """
    Return the frequency below which a speaker stops playing, and whether its roll-off was found.

    :param measured: The smoothed response in dB.
    :param freq_hz: The frequencies of `measured`.
    :param range_hi_hz: Top of the corrected range.
    """
    top = min(range_hi_hz, float(freq_hz[-1]))
    search_top = min(top, RANGE_SEARCH_TOP_HZ)
    i_lo = _roll_off_index(measured, freq_hz, search_top)
    if i_lo is not None and freq_hz[i_lo] >= search_top / 2:
        # the speaker stops playing at the start of the search or above it
        i_lo = _roll_off_index(measured, freq_hz, top) or i_lo
    if i_lo is None:
        return RANGE_FLOOR_HZ, False
    return max(float(freq_hz[i_lo]), RANGE_FLOOR_HZ), True


def _roll_off_index(measured: FloatArray, freq_hz: FloatArray, top_hz: float) -> int | None:
    """
    Return the index where the response rolls off, None when it does not.

    :param measured: The smoothed response in dB.
    :param freq_hz: The frequencies of `measured`.
    :param top_hz: The highest frequency looked at, the search starts an octave below it.
    """
    for i_lo in range(int(np.searchsorted(freq_hz, top_hz / 2)), 0, -1):
        here = freq_hz[i_lo]
        played = measured[(freq_hz >= here) & (freq_hz <= min(here * RANGE_REF_SPAN, top_hz))]
        span = (freq_hz >= freq_hz[i_lo - 1] * 2**-RANGE_DROP_SPAN_OCT) & (freq_hz < here)
        if (measured[span] < np.mean(played) - RANGE_DROP_DB).all():
            return i_lo
    return None


def _octave_mean_db(db: FloatArray, width_oct: float, freq_hz: FloatArray) -> FloatArray:
    """Return the mean of `db` over `width_oct` octaves around each point of the log grid `freq_hz`."""
    half = round(width_oct / 2 / np.log2(freq_hz[1] / freq_hz[0]))
    padded = np.pad(db, half, mode="edge")
    mean = np.convolve(padded, np.ones(2 * half + 1) / (2 * half + 1), mode="valid")
    return np.asarray(mean, dtype=np.float64)


def _broad_runs(run: BoolArray, freq_hz: FloatArray) -> BoolArray:
    """Return the runs of `run` that span at least `DIP_LIFT_MIN_OCT`."""
    edges = np.flatnonzero(np.diff(np.concatenate([[0], run.astype(np.int8), [0]])))
    out = np.zeros(len(run), dtype=bool)
    for start, end in zip(edges[::2], edges[1::2], strict=True):
        if np.log2(freq_hz[end - 1] / freq_hz[start]) >= DIP_LIFT_MIN_OCT:
            out[start:end] = True
    return out
