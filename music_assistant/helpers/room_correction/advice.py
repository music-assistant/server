"""Plain advice for what a correction filter cannot fix: ringing modes, reflections and bass processing."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

import numpy as np
import scipy.signal as sig
from scipy.ndimage import median_filter

if TYPE_CHECKING:
    from .models import FloatArray, RoomResult, SpotResult

DECAY_WINDOW_S = 0.2
DECAY_HOP_S = 0.01
BASS_BAND_HZ = (60.0, 300.0)
BASS_STEP_HZ = 5.0
RINGING_MIN_HZ = 63.0
RINGING_BOOST_DB = 6.0
RINGING_FALL_DB = 30.0
RINGING_RATIO = 1.5
RINGING_SPOT_SHARE = 2 / 3
SAME_FREQ_SHARE = 0.03
# fewer spots cannot tell a mode of the room from what one place in it does
RINGING_MIN_SPOTS = 3

REFLECTION_BAND_HZ = (500.0, 8000.0)
REFLECTION_SPAN_S = (0.0007, 0.020)
REFLECTION_MIN_DB = -10.0
REFLECTION_PROMINENCE_DB = 6.0
REFLECTION_SAME_DELAY_MS = 0.3
# how far the echo of one surface may shift between spots
REFLECTION_DRIFT_MS = 1.2
REFLECTION_MIN_SPOTS = 3
REFLECTION_SPOT_SHARE = 0.5
REFLECTION_MAX_SURFACES = 4
REFLECTION_SIDE_DB = 6.0
# The median energy between 0.7 and 20 ms must stay this far below the direct sound.
DIRECT_DOMINANCE_DB = 15.0
SPEED_OF_SOUND_M_S = 343.0
CM_PER_MS = SPEED_OF_SOUND_M_S / 10
# Gaps between parallel surfaces that a home room can hold.
SPACING_RANGE_M = (1.0, 8.0)
MAX_SPACINGS = 3
REFLECTION_PLATFORMS = ("desktop", "android", "ios")
EARLY_SOUND_SPAN_MS = 25.0
EARLY_SOUND_STEP_MS = 0.1
EARLY_SOUND_FLOOR_DB = -60.0


def room_advice(spots: list[SpotResult], platform: str | None) -> list[dict[str, Any]]:
    """
    Return advice on room modes that keep ringing and on strong early reflections.

    :param spots: The spots the result was combined from.
    :param platform: The capture platform. Reflections come only from the desktop and phone apps.
    """
    reflections = _reflection_advice(spots) if platform in REFLECTION_PLATFORMS else []
    return _ringing_advice(spots) + reflections


def early_sound(spot: SpotResult) -> dict[str, dict[str, list[float]]]:
    """Return per channel the energy over the first 25 ms in dB relative to the direct sound."""
    ms = np.arange(0.0, EARLY_SOUND_SPAN_MS + EARLY_SOUND_STEP_MS / 2, EARLY_SOUND_STEP_MS)
    out = {}
    for channel, result in spot.channels.items():
        if len(result.ir) < result.onset_index + int((REFLECTION_SPAN_S[1] + 0.01) * spot.fs):
            continue
        etc, i0 = _energy_time(result.ir, result.onset_index, spot.fs)
        db = np.interp(i0 + ms * spot.fs / 1000, np.arange(len(etc)), etc)
        out[channel] = {
            "ms": [round(float(t), 1) for t in ms],
            "db": [round(float(v), 1) for v in np.maximum(db, EARLY_SOUND_FLOOR_DB)],
        }
    return out


def speaker_bass_advice(room: RoomResult) -> list[dict[str, Any]]:
    """Return advice to turn off the speaker's own bass processing, when the room shows it."""
    if any(rc.own_bass is not None and rc.own_bass.any() for rc in room.channels.values()):
        return [{"code": "speaker_bass"}]
    return []


def _ringing_advice(spots: list[SpotResult]) -> list[dict[str, Any]]:
    """Return advice on bass notes that keep ringing at most spots, and wall gaps that fit them."""
    if not spots:
        return []
    found: list[tuple[float, float, float]] = []
    for channel in spots[0].channels:
        measured = [(p.channels[channel], p.fs) for p in spots if channel in p.channels]
        if len(measured) < RINGING_MIN_SPOTS:
            continue
        peaks = [_ringing_peaks(ch.ir, ch.onset_index, fs) for ch, fs in measured]
        need = math.ceil(RINGING_SPOT_SHARE * len(peaks))
        for freq, _, _ in sorted({peak for found_at in peaks for peak in found_at}):
            matches = [
                [q for q in found_at if abs(q[0] - freq) <= SAME_FREQ_SHARE * freq]
                for found_at in peaks
            ]
            hits = [max(m, key=lambda q: q[2]) for m in matches if m]
            if len(hits) < need:
                continue
            row = tuple(float(np.median([h[k] for h in hits])) for k in range(3))
            if all(abs(row[0] - f[0]) > SAME_FREQ_SHARE * f[0] for f in found):
                found.append(row)  # type: ignore[arg-type]
    return [
        {
            "code": "ringing",
            "freq_hz": round(freq, 1),
            "boost_db": round(boost, 1),
            "ratio": round(ratio, 1),
            "spacing_m": _spacings(freq),
        }
        for freq, boost, ratio in sorted(found)
    ]


def _spacings(freq_hz: float) -> list[float]:
    """Return the gaps between two parallel surfaces that resonate at `freq_hz`, smallest first."""
    half_wave_m = SPEED_OF_SOUND_M_S / (2 * freq_hz)
    lo, hi = SPACING_RANGE_M
    first = max(1, math.ceil(lo / half_wave_m))
    gaps = [n * half_wave_m for n in range(first, first + MAX_SPACINGS)]
    return [round(gap, 1) for gap in gaps if gap <= hi]


def _ringing_peaks(ir: FloatArray, onset: int, fs: int) -> list[tuple[float, float, float]]:
    """Return (frequency, boost over the bass median, decay time over the median) per ringing peak."""
    n = int(DECAY_WINDOW_S * fs)
    starts = range(onset, len(ir) - n + 1, int(DECAY_HOP_S * fs))
    if len(starts) < 2:
        return []
    freqs = np.arange(BASS_BAND_HZ[0], BASS_BAND_HZ[1] + BASS_STEP_HZ / 2, BASS_STEP_HZ)
    nfft = 1 << 16
    bins = np.round(freqs * nfft / fs).astype(int)
    win = np.hanning(n)
    levels = np.array(
        [
            20 * np.log10(np.abs(np.fft.rfft(ir[s : s + n] * win, nfft))[bins] + 1e-12)
            for s in starts
        ]
    )
    median = float(np.median(levels[0]))
    times = np.array([_fall_time(curve, median - RINGING_FALL_DB) for curve in levels.T])
    median_time = float(np.median(times))
    if not 0 < median_time < np.inf:
        return []
    boost = levels[0] - median
    peaks, _ = sig.find_peaks(boost)
    return [
        (float(freqs[i]), float(boost[i]), float(times[i] / median_time))
        for i in peaks
        if freqs[i] >= RINGING_MIN_HZ
        and boost[i] >= RINGING_BOOST_DB
        and times[i] >= RINGING_RATIO * median_time
    ]


def _fall_time(curve: FloatArray, level: float) -> float:
    """Return when a line fitted to a decay reaches a level, inf when it does not fall."""
    below = np.flatnonzero(curve < level)
    end = max(int(below[0]) + 1, 2) if len(below) else len(curve)
    slope, start = np.polyfit(np.arange(end) * DECAY_HOP_S, curve[:end], 1)
    return float((level - start) / slope) if slope < 0 else np.inf


def _reflection_advice(spots: list[SpotResult]) -> list[dict[str, Any]]:
    """Return advice on surfaces whose strong echo reaches half the spots or more."""
    if len(spots) < REFLECTION_MIN_SPOTS:
        return []
    need = math.ceil(REFLECTION_SPOT_SHARE * len(spots))
    per_channel = {
        channel: _echoes(
            [
                _reflections(p.channels[channel].ir, p.channels[channel].onset_index, p.fs)
                for p in spots
                if channel in p.channels
            ],
            need,
        )
        for channel in spots[0].channels
    }
    surfaces: list[dict[str, Any]] = []
    for channel, echoes in per_channel.items():
        for delay, level, seen in echoes:
            match = next(
                (s for s in surfaces if abs(s["delay"] - delay) <= REFLECTION_SAME_DELAY_MS), None
            )
            if match is None:
                surfaces.append({"delay": delay, "levels": {channel: level}, "spots": seen})
            else:
                match["levels"][channel] = level
                match["spots"] = max(match["spots"], seen)
    left, right = "FL", "FR"
    advice = []
    for surface in sorted(surfaces, key=lambda s: -max(s["levels"].values())):
        levels = surface["levels"]
        where = "both"
        if left in per_channel and right in per_channel:
            diff = levels.get(left, -np.inf) - levels.get(right, -np.inf)
            if diff >= REFLECTION_SIDE_DB:
                where = "left"
            elif diff <= -REFLECTION_SIDE_DB:
                where = "right"
        advice.append(
            {
                "code": "reflection",
                "extra_cm": round(CM_PER_MS * surface["delay"]),
                "where": where,
                "level_db": round(max(levels.values()), 1),
                "spots": surface["spots"],
                "spots_total": len(spots),
            }
        )
    return advice[:REFLECTION_MAX_SURFACES]


def _echoes(spots: list[list[tuple[float, float]]], need: int) -> list[tuple[float, float, int]]:
    """
    Return (delay in ms, level in dB, spots) per echo that `need` spots or more show.

    A reflection whose delay shifts a little between spots, as the microphone moves, counts as
    one echo.

    :param spots: The reflections of each spot, as `_reflections` returns them.
    :param need: The fewest spots an echo must show at.
    """
    remaining = [list(spot) for spot in spots]
    echoes: list[tuple[float, float, int]] = []
    while True:
        best: list[tuple[float, float]] = []
        best_start = 0.0
        for start in sorted({r[0] for spot in remaining for r in spot}):
            hits = [
                max(m, key=lambda r: r[1])
                for spot in remaining
                if (m := [r for r in spot if start <= r[0] <= start + REFLECTION_DRIFT_MS])
            ]
            if len(hits) >= need and (
                len(hits),
                np.median([h[1] for h in hits]),
            ) > (len(best), np.median([h[1] for h in best]) if best else -np.inf):
                best, best_start = hits, start
        if not best:
            return echoes
        echoes.append(
            (
                float(np.median([h[0] for h in best])),
                float(np.median([h[1] for h in best])),
                len(best),
            )
        )
        remaining = [
            [r for r in spot if not best_start <= r[0] <= best_start + REFLECTION_DRIFT_MS]
            for spot in remaining
        ]


def _reflections(ir: FloatArray, onset: int, fs: int) -> list[tuple[float, float]]:
    """Return (delay in ms, level in dB relative to the direct sound) per strong reflection."""
    if len(ir) < onset + int((REFLECTION_SPAN_S[1] + 0.01) * fs):
        return []
    etc, i0 = _energy_time(ir, onset, fs)
    lo, hi = i0 + int(REFLECTION_SPAN_S[0] * fs), i0 + int(REFLECTION_SPAN_S[1] * fs)
    seg = etc[lo:hi]
    if np.median(seg) > -DIRECT_DOMINANCE_DB:
        return []
    floor = median_filter(etc[i0 : hi + int(0.005 * fs)], int(0.003 * fs))[lo - i0 : hi - i0]
    peaks, _ = sig.find_peaks(seg, distance=int(0.0003 * fs))
    return [
        ((lo + p - i0) / fs * 1000, float(seg[p]))
        for p in peaks
        if seg[p] >= REFLECTION_MIN_DB and seg[p] - floor[p] >= REFLECTION_PROMINENCE_DB
    ]


def _energy_time(ir: FloatArray, onset: int, fs: int) -> tuple[FloatArray, int]:
    """Return the energy over time in dB relative to the direct sound, and the direct sound's index."""
    sos = sig.butter(4, REFLECTION_BAND_HZ, "bandpass", fs=fs, output="sos")
    energy = np.abs(sig.hilbert(sig.sosfiltfilt(sos, ir))) ** 2
    smooth = max(int(0.0001 * fs), 1)
    etc = 10 * np.log10(np.convolve(energy, np.ones(smooth) / smooth, "same") + 1e-30)
    lo_search, hi_search = max(onset - int(0.003 * fs), 0), onset + int(0.01 * fs)
    i0 = lo_search + int(np.argmax(etc[lo_search:hi_search]))
    return np.asarray(etc - etc[i0], dtype=np.float64), i0
