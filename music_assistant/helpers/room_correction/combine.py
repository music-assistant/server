"""Combine spots into one room result: averaging, outlier spots and confidence."""

from __future__ import annotations

from dataclasses import replace
from typing import Literal

import numpy as np
import scipy.signal as sig

from .analysis import LEVEL_DEPENDENT_DB, LINEAR_FULL_DB, LINEAR_MAX_DB, smooth_power
from .models import (
    FREQ_HZ,
    ChannelResult,
    FloatArray,
    Mode,
    RoomChannel,
    RoomResult,
    SpotResult,
)
from .target import TRANSITION_HZ, BoolArray

type MicPath = Literal["native", "calibrated", "ignore_mic_limits"]

AVERAGE_OCT = 1 / 6
# A session measures the seat as its first spot.
SEAT_SPOT = 0
# A seat measurement favors the listening spot, a room measurement weighs every spot alike.
SEAT_WEIGHTS: dict[Mode, float] = {"seat": 2.0, "room": 1.0}
TRIM_MIN_SPOTS = 5
QUICK_RESULT_HI_HZ = TRANSITION_HZ
SHAPE_REF_HZ = (500.0, 2000.0)
OUTLIER_BAND_HZ = (100.0, 5000.0)
OUTLIER_DB = 1.5
OUTLIER_MEDIAN_FACTOR = 2.0
OUTLIER_BAND_OFF_DB = 4.0
OUTLIER_BAND_FRACTION = 0.25
THIRD_OCTAVE_HZ = 1000 * 2 ** (np.arange(-16, 13) / 3)
# The linearity of a band whose quieter sweep changed shape by more than `LEVEL_DEPENDENT_DB`.
LEVEL_DEPENDENT_LINEARITY = (LINEAR_MAX_DB - LEVEL_DEPENDENT_DB) / (LINEAR_MAX_DB - LINEAR_FULL_DB)
# The speaker's own bass processing is marked this far past each level dependent bass bin.
OWN_BASS_MARGIN_OCT = 1 / 6

SNR_FLOOR_DB, SNR_FULL_DB = 10.0, 25.0
SPREAD_FULL_DB, SPREAD_ZERO_DB = 3.0, 6.0
# How far the microphone is trusted at each frequency per capture path, as (frequency, trust)
# points. Each frequency's confidence is scaled by this trust, so nothing is corrected where the
# mic cannot measure.
MIC_PRIORS: dict[MicPath, tuple[tuple[float, float], ...]] = {
    "native": (
        (20, 0.3),
        (30, 0.5),
        (60, 1.0),
        (4000, 1.0),
        (6000, 0.3),
        (8000, 0.0),
        (20000, 0.0),
    ),
    "calibrated": ((20, 0.8), (30, 1.0), (16000, 1.0), (20000, 0.7)),
    "ignore_mic_limits": ((20, 1.0), (20000, 1.0)),
}
# A phone that stayed put changes these by at most 0.07 dB, 0.94 and 1 us, a 1 cm move by more.
SAME_SPOT_SHAPE_DB = 0.12
SAME_SPOT_REFLECTIONS_CORR = 0.9
SAME_SPOT_ARRIVAL_S = 5e-6
SAME_SPOT_SHAPE_HZ = (200.0, 8000.0)
EARLY_REFLECTIONS_S = (0.7e-3, 15e-3)
EARLY_REFLECTIONS_BAND_HZ = (500.0, 8000.0)
EARLY_REFLECTIONS_MAX_LAG_S = 0.5e-3


def combine_spots(
    spots: list[SpotResult],
    seat_index: int | None = 0,
    mic: MicPath = "native",
    mode: Mode = "seat",
    calibration_db: FloatArray | None = None,
) -> RoomResult:
    """
    Combine the spots of one session into one room result.

    Spots with a blocking issue are skipped, and only spots with usable phase keep their
    IRs. A spot whose response shape is far from the others is dropped as an outlier, unless
    that leaves fewer than two, as then they all count. The rest are aligned to the same 500 Hz-2 kHz
    level and power averaged at 1/6 octave, the seat weighted double in seat mode,
    trimmed (lowest and highest dropped per frequency, never the seat in seat mode) from 5 spots
    on. Each frequency skips the spots whose SNR there is under the floor, unless no spot reaches
    it. Where a spot's quieter sweep found the
    chain to change its tone with level, every spot's confidence drops with it, and such bass
    bins, or the whole bass of a speaker whose limiter ducked the pilots, are marked as the
    speaker's own bass processing. This holds for an outlier spot too, as each spot tells it from
    its own sweeps alone.

    :param spots: One result per spot, in measurement order.
    :param seat_index: Index of the main listening spot, None when it was not measured.
    :param mic: Capture path, which sets how far the mic is trusted per frequency.
    :param mode: "seat" to correct for the main listening spot, "room" for the whole room.
    :param calibration_db: The microphone's own response on FREQ_HZ, taken out of every spot.
    :raises ValueError: When no spot is usable or the mode is unknown.
    """
    if mode not in SEAT_WEIGHTS:
        raise ValueError(f"Unknown room correction mode {mode!r}, it is seat or room")
    usable = [i for i, p in enumerate(spots) if not p.refused]
    if not usable:
        raise ValueError("no usable spot")
    channels = [
        ch for ch in spots[usable[0]].channels if all(ch in spots[i].channels for i in usable)
    ]
    mic_db = np.zeros(len(FREQ_HZ)) if calibration_db is None else calibration_db
    power = {
        ch: np.array(
            [
                smooth_power(10 ** ((spots[i].channels[ch].mag_db - mic_db) / 10), AVERAGE_OCT)
                for i in usable
            ]
        )
        for ch in channels
    }
    outliers: set[int] = set()
    for ch in channels:
        for k in _outliers(power[ch]):
            outliers.add(usable[k])
    used = [i for i in usable if i not in outliers]
    # each speaker can rule out other spots, and one left alone would count as if all agreed
    if len(used) < 2:
        used = usable
    keep = [usable.index(i) for i in used]
    weights = np.array([SEAT_WEIGHTS[mode] if i == seat_index else 1.0 for i in used])
    ref = (SHAPE_REF_HZ[0] <= FREQ_HZ) & (SHAPE_REF_HZ[1] >= FREQ_HZ)
    spot_db = 10 * np.log10(np.mean([power[ch][keep][:, ref].mean(axis=1) for ch in channels], 0))
    align = 10 ** ((spot_db.mean() - spot_db) / 10)
    seat_row = used.index(seat_index) if mode == "seat" and seat_index in used else None
    room_channels = {}
    for ch in channels:
        p = power[ch][keep] * align[:, None]
        spot_snr = np.nan_to_num(
            np.array([spots[i].channels[ch].snr_db for i in used]), nan=SNR_FULL_DB
        )
        heard = spot_snr >= SNR_FLOOR_DB
        heard[:, ~heard.any(axis=0)] = True
        w = weights[:, None] * _trimmed(p, heard, seat_row)
        mag_db = 10 * np.log10(np.sum(p * w, axis=0) / np.sum(w, axis=0))
        # trust a frequency less where the noise comes close or the spots disagree
        snr = np.min(np.where(heard, spot_snr, np.inf), axis=0)
        c_snr = np.clip((snr - SNR_FLOOR_DB) / (SNR_FULL_DB - SNR_FLOOR_DB), 0, 1)
        spread = (
            np.nanstd(np.where(heard, _shapes(p), np.nan), axis=0)
            if len(used) > 1
            else np.zeros(len(FREQ_HZ))
        )
        c_spatial = np.clip((SPREAD_ZERO_DB - spread) / (SPREAD_ZERO_DB - SPREAD_FULL_DB), 0, 1)
        confidence = c_snr * c_spatial
        linearity = [lin for i in usable if (lin := spots[i].channels[ch].linearity) is not None]
        if linearity:
            confidence = confidence * np.min(linearity, axis=0)
        seat_order = sorted(used, key=lambda i: i != seat_index)
        seat_first = [spots[i].channels[ch] for i in seat_order]
        if seat_index in used:
            delay_s, level_db = seat_first[0].delay_s, seat_first[0].level_db
        else:
            delay_s = float(np.median([r.delay_s for r in seat_first]))
            level_db = float(np.median([r.level_db for r in seat_first]))
        room_channels[ch] = RoomChannel(
            mag_db=mag_db,
            confidence=confidence,
            delay_s=delay_s,
            level_db=level_db,
            irs=[spots[i].channels[ch].ir for i in seat_order if spots[i].phase_usable],
            onset_index=seat_first[0].onset_index,
            decay_irs=[r.ir if r.decay_ir is None else r.decay_ir for r in seat_first],
            spot_delays_s=[
                spots[i].channels[ch].delay_s for i in seat_order if spots[i].phase_usable
            ],
            own_bass=_own_bass(linearity, [spots[i] for i in usable], ch),
        )
    room = RoomResult(
        freq_hz=FREQ_HZ,
        channels=room_channels,
        spots_used=used,
        spots_dropped=[i for i in range(len(spots)) if i not in used],
        fs=spots[usable[0]].fs,
        mode=mode,
        phase_usable=any(spots[i].phase_usable for i in used),
    )
    return with_mic_prior(room, mic)


def with_mic_prior(room: RoomResult, mic: MicPath) -> RoomResult:
    """
    Return a room combined with full microphone trust, its confidence limited to what `mic` trusts.

    :param room: A room from `combine_spots` with `mic="ignore_mic_limits"`.
    :param mic: Capture path, which sets how far the mic is trusted per frequency.
    """
    prior = _mic_prior(mic)
    channels = {
        ch: replace(rc, confidence=rc.confidence * prior) for ch, rc in room.channels.items()
    }
    return replace(room, channels=channels)


def same_spot(first: SpotResult, second: SpotResult) -> bool:
    """Return True when both spots were measured with the phone in the same place."""
    channels = [ch for ch in first.channels if ch in second.channels]
    if not channels:
        return False
    a, b = first.channels, second.channels
    if any(abs(a[ch].delay_s - b[ch].delay_s) > SAME_SPOT_ARRIVAL_S for ch in channels):
        return False
    band = (SAME_SPOT_SHAPE_HZ[0] <= FREQ_HZ) & (SAME_SPOT_SHAPE_HZ[1] >= FREQ_HZ)
    for ch in channels:
        db_a, db_b = (
            10 * np.log10(smooth_power(10 ** (r.mag_db / 10), AVERAGE_OCT)) for r in (a[ch], b[ch])
        )
        diff = (db_a - db_b)[band]
        if np.sqrt(np.mean((diff - diff.mean()) ** 2)) > SAME_SPOT_SHAPE_DB:
            return False
        if _reflections_corr(a[ch], b[ch], first.fs) < SAME_SPOT_REFLECTIONS_CORR:
            return False
    return True


def _reflections_corr(a: ChannelResult, b: ChannelResult, fs: int) -> float:
    """Return how alike the first echoes off nearby surfaces are in two IRs, 1 when they match."""
    sos = sig.butter(4, EARLY_REFLECTIONS_BAND_HZ, "bandpass", fs=fs, output="sos")
    start, end = (round(t * fs) for t in EARLY_REFLECTIONS_S)
    early_a, early_b = (
        sig.sosfiltfilt(sos, r.ir)[r.onset_index + start : r.onset_index + end] for r in (a, b)
    )
    lag = round(EARLY_REFLECTIONS_MAX_LAG_S * fs)
    xc = sig.correlate(early_a, early_b, mode="full")[len(early_b) - 1 - lag : len(early_b) + lag]
    return float(np.max(xc) / np.sqrt(np.sum(early_a**2) * np.sum(early_b**2) + 1e-30))


def _trimmed(power: FloatArray, heard: BoolArray, keep_row: int | None) -> BoolArray:
    """Return `heard` less the lowest and highest spot where 5 or more are heard, never `keep_row`."""
    kept = heard.copy()
    trim = heard.sum(axis=0) >= TRIM_MIN_SPOTS
    cols = np.flatnonzero(trim)
    trimmable = heard.copy()
    if keep_row is not None:
        trimmable[keep_row] = False
    kept[np.argmin(np.where(trimmable, power, np.inf), axis=0)[trim], cols] = False
    kept[np.argmax(np.where(trimmable, power, -np.inf), axis=0)[trim], cols] = False
    return kept


def _shapes(power: FloatArray) -> FloatArray:
    """Return each spot's response in dB, normalized to its 500 Hz-2 kHz mean."""
    db = 10 * np.log10(power)
    ref = (SHAPE_REF_HZ[0] <= FREQ_HZ) & (SHAPE_REF_HZ[1] >= FREQ_HZ)
    return np.asarray(db - db[:, ref].mean(axis=1, keepdims=True), dtype=np.float64)


def _third_octaves(shape_db: FloatArray) -> FloatArray:
    out = []
    for fc in THIRD_OCTAVE_HZ:
        band = (fc * 2 ** (-1 / 6) <= FREQ_HZ) & (fc * 2 ** (1 / 6) > FREQ_HZ)
        out.append(10 * np.log10(np.mean(10 ** (shape_db[..., band] / 10), axis=-1)))
    return np.asarray(np.stack(out, axis=-1), dtype=np.float64)


def _outliers(power: FloatArray) -> list[int]:
    """Return the indexes of spots whose shape deviates from the median shape."""
    if len(power) < 3:
        return []
    thirds = _third_octaves(_shapes(power))
    median = _third_octaves(np.median(_shapes(power), axis=0))
    band = (OUTLIER_BAND_HZ[0] <= THIRD_OCTAVE_HZ) & (OUTLIER_BAND_HZ[1] >= THIRD_OCTAVE_HZ)
    dev = np.abs(thirds - median)[:, band]
    typical = np.median(dev, axis=1)
    limit = max(OUTLIER_DB, OUTLIER_MEDIAN_FACTOR * float(np.median(typical)))
    return [
        k
        for k in range(len(power))
        if typical[k] > limit or np.mean(dev[k] > OUTLIER_BAND_OFF_DB) > OUTLIER_BAND_FRACTION
    ]


def _own_bass(linearity: list[FloatArray], spots: list[SpotResult], channel: str) -> BoolArray:
    """Return where the bass of `channel` shows the speaker's own processing at some spot."""
    bass = FREQ_HZ < TRANSITION_HZ
    for spot in spots:
        ducked = spot.pilot_gate.duck_db
        if spot.pilot_gate.speaker_limiter and max(ducked, key=ducked.__getitem__) == channel:
            return bass
    if not linearity:
        return np.zeros(len(FREQ_HZ), dtype=bool)
    flagged = FREQ_HZ[bass & (np.min(linearity, axis=0) < LEVEL_DEPENDENT_LINEARITY)]
    near = np.abs(np.log2(FREQ_HZ[:, None] / flagged[None, :])) <= OWN_BASS_MARGIN_OCT
    own_bass: BoolArray = bass & near.any(axis=1)
    return own_bass


def _mic_prior(mic: MicPath) -> FloatArray:
    points = MIC_PRIORS[mic]
    prior: FloatArray = np.interp(
        np.log2(FREQ_HZ), np.log2([p[0] for p in points]), [p[1] for p in points]
    )
    return prior
