"""
Ringing bass modes: find modes that ring at every spot and the narrow cut that shortens them.

A mode is a bass note the room itself makes boom and linger, set by the distance between walls.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
import scipy.signal as sig

from .analysis import smooth_power
from .models import FloatArray, RoomResult
from .target import FIT_SMOOTH_HZ, FIT_SMOOTH_OCT

MODE_RANGE_HZ = (30.0, 300.0)
GRID_STEP_HZ = 0.05
LONG_FFT = 1 << 18
LONG_TAIL_S = 0.2
PEAK_PROMINENCE_DB = 6.0
PEAK_DISTANCE_HZ = 3.0
SAME_F0_HZ = 0.3
SAME_F0_BANDWIDTH = 0.25
# spots meters apart move a mode's peak within its bandwidth
ROOM_SAME_F0_BANDWIDTH = 1.0
F0_SEARCH_HZ = 2.0
T60_AGREEMENT = 0.25
MIN_T60_S = 0.3
TARGET_T60_S = 0.2
MAX_CUT_DB = -12.0
# A low peak must stand out from the bass median at every spot, or a seat-specific dip
# next to it reads as a mode.
LOW_MODE_HZ = 70.0
LOW_MODE_OVER_MEDIAN_DB = 6.0
DECAY_WINDOW_S = 0.1
DECAY_STEP_S = 0.01
DECAY_SPAN_S = 1.0
SLOPE_FIT_DB = (-5.0, -25.0)
RING_DROP_DB = 20.0
# A mode found at one or two spots is often a seat-specific peak.
MIN_SPOTS = 3


@dataclass
class ModalBand:
    """One peaking cut that replaces a mode's decay with the target decay, within the cut limit."""

    freq_hz: float
    q: float
    gain_db: float
    # how long the mode rings before it falls 60 dB
    t60_s: float

    def response(self, freq_hz: FloatArray, fs: int) -> FloatArray:
        """Return the complex response of the cut at `freq_hz`."""
        b, a = _biquad(self.freq_hz, self.q, self.gain_db, fs)
        _, h = sig.freqz(b, a, worN=freq_hz, fs=fs)
        return np.asarray(h)


def room_modes(room: RoomResult) -> dict[str, list[ModalBand]]:
    """
    Return the modal cuts per channel, empty where no mode rings at every spot.

    A mode found for one channel needs no frequency agreement between the spots of another.
    """
    irs = {ch: rc.decay_irs or rc.irs for ch, rc in room.channels.items()}
    spread = room.mode == "room"
    modes = {ch: find_modes(ch_irs, room.fs, spread=spread) for ch, ch_irs in irs.items()}
    found = [band.freq_hz for bands in modes.values() for band in bands]
    for ch, bands in modes.items():
        if any(all(abs(f0 - band.freq_hz) > F0_SEARCH_HZ for band in bands) for f0 in found):
            modes[ch] = find_modes(irs[ch], room.fs, found, spread=spread)
    return modes


def find_modes(
    irs: list[FloatArray], fs: int, known_hz: Sequence[float] = (), spread: bool = False
) -> list[ModalBand]:
    """
    Return a cut for each bass mode that rings alike at every spot, from 3 spots on.

    A mode qualifies when its frequency agrees at every spot (within 0.3 Hz or a quarter of its
    bandwidth, or within 2 Hz of a known mode), its decay from the peak bandwidth and from the
    measured slope agree within 25 %, it rings longer than 0.3 s, and the cut shortens its decay.
    The decay is the median over the spots, as all of them share one cut. Below 70 Hz the mode
    must also stand 6 dB over the bass median at every spot.

    :param irs: Onset-aligned IRs of one channel, one per spot.
    :param fs: Sample rate of the IRs.
    :param known_hz: Modes already found for another channel, which need no frequency agreement.
    :param spread: The spots are spread over a room, so the frequency may differ by a whole
        bandwidth and the bandwidth is taken per spot.
    """
    if len(irs) < MIN_SPOTS:
        return []
    grid = np.arange(*MODE_RANGE_HZ, GRID_STEP_HZ, dtype=np.float64)
    spot_db = np.array([10 * np.log10(_long_power(ir, grid, fs) + 1e-30) for ir in irs])
    mean_db = 10 * np.log10(np.mean(10 ** (spot_db / 10), axis=0))
    peaks, _ = sig.find_peaks(
        mean_db, prominence=PEAK_PROMINENCE_DB, distance=int(PEAK_DISTANCE_HZ / GRID_STEP_HZ)
    )
    spot_median = np.median(spot_db, axis=1)
    bands = []
    for i in peaks:
        f0 = float(grid[i])
        near = np.abs(grid - f0) <= F0_SEARCH_HZ
        spot_peaks = np.flatnonzero(near)[np.argmax(spot_db[:, near], axis=1)]
        spot_f0 = grid[spot_peaks]
        if spread:
            # the peak of the averaged spots widens with the spread of their frequencies
            t60_bw = float(
                np.median(
                    [_bandwidth_t60(db, grid, k) for db, k in zip(spot_db, spot_peaks, strict=True)]
                )
            )
            share = ROOM_SAME_F0_BANDWIDTH
        else:
            t60_bw = _bandwidth_t60(mean_db, grid, i)
            share = SAME_F0_BANDWIDTH
        known = any(abs(f0 - f) <= F0_SEARCH_HZ for f in known_hz)
        if not known and np.ptp(spot_f0) > max(SAME_F0_HZ, share * 2.2 / t60_bw):
            continue
        if f0 < LOW_MODE_HZ and np.any(
            np.max(spot_db[:, near], axis=1) - spot_median < LOW_MODE_OVER_MEDIAN_DB
        ):
            continue
        slopes = [_slope_t60(ir, f0, fs) for ir in irs]
        if any(t is None for t in slopes):
            continue
        t60_slope = float(np.median([t for t in slopes if t is not None]))
        if abs(t60_bw - t60_slope) > T60_AGREEMENT * max(t60_bw, t60_slope):
            continue
        t60 = (t60_bw + t60_slope) / 2
        if t60 <= MIN_T60_S:
            continue
        # cut as deep as it takes to shorten the ring time to the target, within the cut limit
        gain_db = float(max(20 * np.log10(TARGET_T60_S / t60), MAX_CUT_DB))
        band = ModalBand(f0, cut_q(f0, t60, gain_db), gain_db, t60)
        before, after = _ring_times(irs, band, fs)
        if after < before:
            bands.append(band)
    return bands


def response_db(bands: list[ModalBand], freq_hz: FloatArray, fs: int) -> FloatArray:
    """Return the summed level of `bands` at `freq_hz`."""
    total = np.zeros(len(freq_hz))
    for band in bands:
        total += 20 * np.log10(np.abs(band.response(freq_hz, fs)))
    return total


def smoothed_db(bands: list[ModalBand], freq_hz: FloatArray, fs: int) -> FloatArray:
    """Return the level of `bands` smoothed as the desired correction is, for it to leave out."""
    widths = np.interp(np.log2(freq_hz), np.log2(FIT_SMOOTH_HZ), FIT_SMOOTH_OCT)
    power = smooth_power(10 ** (response_db(bands, freq_hz, fs) / 10), widths, freq_hz)
    return np.asarray(10 * np.log10(power), dtype=np.float64)


def ringing(room: RoomResult, modes: dict[str, list[ModalBand]]) -> list[dict[str, Any]]:
    """
    Return the predicted ring time of every cut mode, before and after its cut.

    Each time is the median over spots of the seconds the mode takes to fall 20 dB, with the cut
    applied to the measured IRs.

    :param room: Combined room result with the spot IRs.
    :param modes: Modal cuts per channel, as `room_modes` returns.
    """
    out: list[dict[str, Any]] = []
    for ch, bands in modes.items():
        rc = room.channels[ch]
        irs = rc.decay_irs or rc.irs
        for band in bands:
            before, after = _ring_times(irs, band, room.fs, bands)
            out.append(
                {
                    "channel": ch,
                    "freq_hz": round(band.freq_hz, 1),
                    "before_s": round(before, 2),
                    "after_s": round(after, 2),
                }
            )
    return out


def apply_cuts(ir: FloatArray, bands: list[ModalBand], fs: int) -> FloatArray:
    """Return `ir` filtered by the cuts of `bands`."""
    y = np.asarray(ir, dtype=np.float64)
    for band in bands:
        y = sig.lfilter(*_biquad(band.freq_hz, band.q, band.gain_db, fs), y)
    return np.asarray(y, dtype=np.float64)


def cut_q(f0: float, t60: float, gain_db: float) -> float:
    """Return the Q of a peaking cut of `gain_db` whose zero sits on the pole of a mode."""
    return float(10 ** (gain_db / 40) * f0 * t60 / 2.2)


def _biquad(f0: float, q: float, gain_db: float, fs: int) -> tuple[FloatArray, FloatArray]:
    a = 10 ** (gain_db / 40)
    w0 = 2 * np.pi * f0 / fs
    alpha = np.sin(w0) / (2 * q)
    cw = np.cos(w0)
    b = np.array([1 + alpha * a, -2 * cw, 1 - alpha * a])
    den = np.array([1 + alpha / a, -2 * cw, 1 - alpha / a])
    return b / den[0], den / den[0]


def _long_power(ir: FloatArray, freq_hz: FloatArray, fs: int) -> FloatArray:
    """Return the power of the whole IR at `freq_hz`, with a faded tail."""
    h = np.asarray(ir[:fs], dtype=np.float64).copy()
    m = min(int(LONG_TAIL_S * fs), len(h))
    h[-m:] *= 0.5 + 0.5 * np.cos(np.pi * np.arange(m) / m)
    spectrum = np.fft.rfft(h, LONG_FFT)
    return np.asarray(
        np.interp(freq_hz, np.fft.rfftfreq(LONG_FFT, 1 / fs), np.abs(spectrum) ** 2),
        dtype=np.float64,
    )


def _bandwidth_t60(level_db: FloatArray, grid: FloatArray, i: int) -> float:
    """Return the ring time of the peak at `i` from its width, a narrower peak rings longer."""
    lo, hi = i, i
    while lo > 0 and level_db[lo] > level_db[i] - 3:
        lo -= 1
    while hi < len(level_db) - 1 and level_db[hi] > level_db[i] - 3:
        hi += 1
    return float(2.2 / max(grid[hi] - grid[lo], GRID_STEP_HZ))


def _decay(ir: FloatArray, f0: float, fs: int) -> tuple[FloatArray, FloatArray]:
    """Return times and the level at `f0` in a sliding window, relative to its peak."""
    win = int(DECAY_WINDOW_S * fs)
    step = int(DECAY_STEP_S * fs)
    h = np.concatenate([np.zeros(win // 2), np.asarray(ir, dtype=np.float64), np.zeros(win)])
    n = min(int(DECAY_SPAN_S * fs), len(ir)) // step
    kernel = np.hanning(win) * np.exp(-2j * np.pi * f0 * np.arange(win) / fs)
    level = np.array([abs(np.dot(h[k * step : k * step + win], kernel)) for k in range(n)])
    level_db = 20 * np.log10(level + 1e-30)
    return np.arange(n, dtype=np.float64) * DECAY_STEP_S, np.asarray(
        level_db - level_db.max(), dtype=np.float64
    )


def _slope_t60(ir: FloatArray, f0: float, fs: int) -> float | None:
    """Return the ring time at `f0` from how fast its level falls, None when it does not fall."""
    t, level = _decay(ir, f0, fs)
    peak = int(np.argmax(level))
    t, level = t[peak:], level[peak:]
    start = np.flatnonzero(level <= SLOPE_FIT_DB[0])
    end = np.flatnonzero(level <= SLOPE_FIT_DB[1])
    if not len(start) or not len(end) or end[0] - start[0] < 3:
        return None
    slope = np.polyfit(t[start[0] : end[0]], level[start[0] : end[0]], 1)[0]
    return float(-60 / slope) if slope < 0 else None


def _ring_times(
    irs: list[FloatArray], band: ModalBand, fs: int, cuts: list[ModalBand] | None = None
) -> tuple[float, float]:
    """Return the median seconds the mode takes to fall 20 dB, without and with `cuts`."""
    cut = [apply_cuts(ir, cuts or [band], fs) for ir in irs]
    before = np.median([_ring_time(ir, band.freq_hz, fs) for ir in irs])
    after = np.median([_ring_time(ir, band.freq_hz, fs) for ir in cut])
    return float(before), float(after)


def _ring_time(ir: FloatArray, f0: float, fs: int) -> float:
    t, level = _decay(ir, f0, fs)
    peak = int(np.argmax(level))
    below = np.flatnonzero(level[peak:] <= -RING_DROP_DB)
    return float(t[peak + below[0]] - t[peak]) if len(below) else float(t[-1] - t[peak])
