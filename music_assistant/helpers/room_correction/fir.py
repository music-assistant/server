"""
FIR correction versions: detailed (level only, minimum phase), bass timing and full timing.

An all-pass is a filter that changes only when each frequency arrives, never its level.

The timing versions add an all-pass for the bass or for the whole range. Every version keeps its
frequency response at or below 0 dB, yet audio at full scale can leave it above full scale:
measured on hard limited noise and a 50 Hz square wave up to +1.5 dBFS for detailed, +2.8 dBFS
for bass timing and +4.4 dBFS for full timing. The playback stage limits after the correction.
"""

from __future__ import annotations

import numpy as np
import scipy.fft
import scipy.signal as sig

from .analysis import band_onset
from .models import FFT_WORKERS, ComplexArray, FIRDesign, FIRVariant, FloatArray, RoomResult
from .modes import ModalBand, response_db, room_modes, smoothed_db
from .pair_cancel import peak_gain
from .target import TargetCurve, desired_corrections

N_FFT = 1 << 17
LEVEL_TAPS = 16384
LEVEL_TAIL_FRACTION = 0.1
ALLPASS_TAIL_FRACTION = 0.05
MODELING_DELAY_S = 0.06
# Fade (lo1, lo2, hi1, hi2): 0 below lo1, 1 from lo2 to hi1, 0 above hi2.
ALLPASS_BANDS_HZ: dict[str, tuple[float, float, float, float]] = {
    "bass_timing": (25.0, 35.0, 150.0, 250.0),
    "full_timing": (25.0, 35.0, 16000.0, 20000.0),
}
DESIGN_CYCLES = 3.0
DESIGN_MIN_S = 1e-3
FILTER_PRE_CYCLES = 2.0
FILTER_POST_CYCLES = 30.0
FILTER_PRE_MIN_S = 0.5e-3
FILTER_POST_MIN_S = 5e-3
GD_SMOOTH_OCT = 1 / 3
GD_REF_BAND_HZ = (2000.0, 8000.0)
BASS_DELAY_BAND_HZ = (40.0, 150.0)
LEAD_FRACTION = 0.5
LAG_FACTOR = 4.0
RENORM_SMOOTH_OCT = 1 / 6
RENORM_BAND_HZ = (15.0, 21000.0)
RENORM_PASSES = 2
FDW_POINTS = 56
FDW_MIN_HZ = 10.0
FFT_BATCH = 8
MIN_MAGNITUDE = 1e-8


def design_fir(
    room: RoomResult,
    variant: FIRVariant,
    target: TargetCurve,
    *,
    range_hi_hz: float = 8000.0,
    strong_correction: bool = False,
    modes: dict[str, list[ModalBand]] | None = None,
    offset_modes: dict[str, list[ModalBand]] | None = None,
    channel_gain_db: dict[str, float] | None = None,
) -> FIRDesign:
    """
    Design one FIR version for all channels of `room`.

    `detailed` corrects the level, by the same desired correction the parametric EQ fits.
    `bass_timing` and `full_timing` also take out the delay all spots and channels share, from
    35 to 150 Hz or from 35 Hz to 16 kHz, and play 60 ms late for it. The taps are at the
    sample rate of `room` and carry the headroom for their largest gain. They hold the cuts on
    ringing modes and the bass and treble of the sound setting.

    :param room: Combined room result, with spot IRs for the timing versions.
    :param variant: "detailed", "bass_timing" or "full_timing".
    :param target: Target curve.
    :param range_hi_hz: Top of the corrected range.
    :param strong_correction: Correct low-confidence frequencies too, with wider limits above the bass.
    :param modes: Modal cuts per channel, found from the room when None.
    :param offset_modes: Modal cuts per channel whose smoothed level the rest of the desired
        correction leaves to them, `modes` when None.
    :param channel_gain_db: Gain per channel on top of the correction, 0 dB for a channel left out.
    :raises ValueError: When a timing version is asked for without spot IRs.
    """
    return design_firs(
        room,
        [variant],
        target,
        range_hi_hz=range_hi_hz,
        strong_correction=strong_correction,
        modes=modes,
        offset_modes=offset_modes,
        channel_gain_db=channel_gain_db,
    )[variant]


def design_firs(  # noqa: PLR0913
    room: RoomResult,
    variants: list[FIRVariant],
    target: TargetCurve,
    *,
    range_hi_hz: float = 8000.0,
    strong_correction: bool = False,
    modes: dict[str, list[ModalBand]] | None = None,
    offset_modes: dict[str, list[ModalBand]] | None = None,
    channel_gain_db: dict[str, float] | None = None,
    cross_feed: FloatArray | None = None,
    allpasses: dict[FIRVariant, FloatArray] | None = None,
    dip_lift: bool = False,
    favor_peaks: bool = True,
    respect_speaker_bass: bool = True,
) -> dict[FIRVariant, FIRDesign]:
    """
    Return `design_fir` of each of `variants`, sharing the work they have in common.

    :param cross_feed: The `cross_feed_taps` of a pair cancel that follow the taps, whose gain the
        headroom covers too.
    :param allpasses: An all-pass per variant to use instead of designing it from the IRs, which
        leaves out the bass delay.
    :param dip_lift: Lift broad dips where confidence is high past the normal boost limit.
    :param favor_peaks: Let peaks above the transition count more than dips in the smoothing.
    :param respect_speaker_bass: Boost nothing where the speaker processes its own bass.
    """
    if allpasses is None:
        allpasses = {}
    if modes is None:
        modes = room_modes(room)
    if offset_modes is None:
        offset_modes = modes
    if channel_gain_db is None:
        channel_gain_db = {}
    f = np.fft.rfftfreq(N_FFT, 1 / room.fs).astype(np.float64)
    channels = list(room.channels)
    levels, predicted = {}, {}
    corrections = desired_corrections(
        room,
        target,
        range_hi_hz,
        strong_correction=strong_correction,
        dip_lift=dip_lift,
        favor_peaks=favor_peaks,
        respect_speaker_bass=respect_speaker_bass,
    )
    for ch in channels:
        rc = room.channels[ch]
        corr = corrections[ch]
        modal = modes.get(ch, [])
        rest_db = corr.desired_db - smoothed_db(offset_modes.get(ch, []), room.freq_hz, room.fs)
        # a desired boost only fades out below the low limit, and beside a narrow cut the rest
        # lifts what the smoothed cut takes too much; the EQ holds its bands at 0 dB there
        rest_db = np.where(corr.takes_no_boost(room.freq_hz), np.minimum(rest_db, 0.0), rest_db)
        gain_db = (
            np.interp(
                np.log(np.maximum(f, 1.0)), np.log(room.freq_hz), rest_db, left=0.0, right=0.0
            )
            + response_db(modal, f, room.fs)
            + corr.shelves_db(f, room.fs)
            + channel_gain_db.get(ch, 0.0)
        )
        levels[ch] = _taper_tail(
            np.fft.irfft(_min_phase(10 ** (gain_db / 20)), N_FFT)[:LEVEL_TAPS], LEVEL_TAIL_FRACTION
        )
        predicted[ch] = rc.mag_db + np.interp(
            np.log(room.freq_hz), np.log(np.maximum(f, 1.0)), gain_db
        )
    feed = None if cross_feed is None else np.abs(np.fft.rfft(cross_feed, N_FFT, axis=0))
    designs: dict[FIRVariant, FIRDesign] = {}
    spectra: dict[str, list[ComplexArray]] = {}
    for variant in variants:
        filters = [levels[ch] for ch in channels]
        bass_delay: dict[str, tuple[float, float]] = {}
        allpass = allpasses.get(variant)
        if variant != "detailed" and allpass is None:
            if not spectra:
                corrected = {
                    ch: [sig.fftconvolve(ir, levels[ch]) for ir in room.channels[ch].irs]
                    for ch in channels
                }
                if missing := [ch for ch, irs in corrected.items() if not irs]:
                    raise ValueError(f"no spot IRs for {', '.join(missing)}")
                spectra = {
                    ch: [_ir_spectrum(ir, room.fs) for ir in irs] for ch, irs in corrected.items()
                }
            # One all-pass for all channels keeps them in phase with each other.
            allpass = _design_allpass(
                np.mean([s for ch_spectra in spectra.values() for s in ch_spectra], axis=0),
                ALLPASS_BANDS_HZ[variant],
                room.fs,
            )
            allpass_spectrum = np.fft.rfft(allpass, N_FFT)
            for ch in spectra:
                mean = np.mean(spectra[ch], axis=0)
                bass_delay[ch] = (
                    _bass_delay(*_relative_group_delay(mean, f), f),
                    _bass_delay(*_relative_group_delay(mean * allpass_spectrum, f), f),
                )
        if allpass is not None:
            filters = [sig.fftconvolve(levels[ch], allpass) for ch in channels]
        latency = 0.0 if variant == "detailed" else MODELING_DELAY_S
        taps = np.column_stack(filters)
        gain = np.abs(scipy.fft.rfft(taps, N_FFT, axis=0, workers=FFT_WORKERS))
        taps /= max(1.0, peak_gain(dict(zip(channels, gain.T, strict=True)), feed))
        taps32 = taps.astype(np.float32)
        norm = float(np.max(np.sum(np.abs(taps32.astype(np.float64)), axis=0)))
        designs[variant] = FIRDesign(
            taps=taps32,
            channels=channels,
            fs=room.fs,
            latency_s=latency,
            irnorm_gain_db=float(20 * np.log10(norm)),
            variant=variant,
            predicted_db=predicted,
            bass_delay_s=bass_delay,
            allpass=allpass,
        )
    return designs


def _min_phase(mag: FloatArray) -> np.ndarray:
    """
    Return the spectrum of magnitude `mag` that delays the sound the least, the minimum-phase one.

    Both are on the rfft grid of length N_FFT.
    """
    log_mag = np.log(np.maximum(mag, MIN_MAGNITUDE))
    cep = np.fft.ifft(np.concatenate([log_mag, log_mag[-2:0:-1]])).real
    fold = np.zeros(N_FFT)
    fold[0] = 1
    fold[1 : N_FFT // 2] = 2
    fold[N_FFT // 2] = 1
    return np.exp(np.fft.fft(cep * fold))[: N_FFT // 2 + 1]


def _taper_tail(h: FloatArray, fraction: float) -> FloatArray:
    m = int(len(h) * fraction)
    out = h.copy()
    out[len(h) - m :] *= 0.5 + 0.5 * np.cos(np.pi * np.arange(m) / m)
    return out


def _smooth(x: FloatArray, width_oct: float, f: FloatArray) -> FloatArray:
    """Average `x` on the linear grid `f` over a band `width_oct` octaves wide."""
    csum = np.concatenate([[0.0], np.cumsum(x)])
    df = f[1]
    lo = np.clip(np.floor(f * 2 ** (-width_oct / 2) / df).astype(int), 0, len(f) - 1)
    hi = np.maximum(np.clip(np.ceil(f * 2 ** (width_oct / 2) / df).astype(int), 0, len(f) - 1), lo)
    return np.asarray((csum[hi + 1] - csum[lo]) / (hi - lo + 1), dtype=np.float64)


def _fade(band: tuple[float, float, float, float], f: FloatArray) -> FloatArray:
    lo1, lo2, hi1, hi2 = band
    lf = np.log(np.maximum(f, 1e-3))
    rise = np.clip((lf - np.log(lo1)) / (np.log(lo2) - np.log(lo1)), 0, 1)
    fall = np.clip((np.log(hi2) - lf) / (np.log(hi2) - np.log(hi1)), 0, 1)
    return np.asarray(
        (0.5 - 0.5 * np.cos(np.pi * rise)) * (0.5 - 0.5 * np.cos(np.pi * fall)), dtype=np.float64
    )


def _fdw(
    h: FloatArray, t0: int, pre: tuple[float, float], post: tuple[float, float], fs: int
) -> ComplexArray:
    """
    Return the spectrum of `h` with a window per frequency around sample `t0`, phase relative to `t0`.

    :param pre: (cycles, minimum seconds) before `t0`.
    :param post: (cycles, minimum seconds) after `t0`.
    """
    f = np.fft.rfftfreq(N_FFT, 1 / fs)
    centers = np.geomspace(FDW_MIN_HZ, fs / 2, FDW_POINTS)
    pos = np.clip(
        np.log(np.maximum(f, FDW_MIN_HZ) / FDW_MIN_HZ)
        / np.log(centers[-1] / FDW_MIN_HZ)
        * (FDW_POINTS - 1),
        0,
        FDW_POINTS - 1,
    )
    i = np.minimum(np.floor(pos).astype(int), FDW_POINTS - 2)
    frac = pos - i
    # Each bin blends the spectra of the two centers around it.
    edges = np.searchsorted(i, np.arange(FDW_POINTS))
    out = np.zeros(len(f), dtype=np.complex128)
    spans = [
        (min(max(pre[0] / fc, pre[1]) * fs, t0), max(post[0] / fc, post[1]) * fs) for fc in centers
    ]
    unique = list(dict.fromkeys(spans))
    spectra: dict[tuple[float, float], ComplexArray] = {}
    # Batches of windows share each FFT call while their copies stay small.
    for c in range(0, len(unique), FFT_BATCH):
        batch = unique[c : c + FFT_BATCH]
        windowed = np.array([_windowed(h, t0, n_pre, n_post) for n_pre, n_post in batch])
        spectra.update(zip(batch, scipy.fft.rfft(windowed, workers=FFT_WORKERS), strict=True))
    for j, span in enumerate(spans):
        spectrum = spectra[span]
        below = slice(edges[j - 1], edges[j]) if j else slice(0, 0)
        above = slice(edges[j], edges[j + 1]) if j < FDW_POINTS - 1 else slice(0, 0)
        out[below] += spectrum[below] * frac[below]
        out[above] += spectrum[above] * (1 - frac[above])
    out *= np.exp(2j * np.pi * f * t0 / fs)
    return out


def _windowed(h: FloatArray, t0: int, n_pre: float, n_post: float) -> FloatArray:
    """Return `h` windowed from `n_pre` samples before `t0` to `n_post` after it, zero-padded."""
    n = np.arange(int(np.ceil(t0 - n_pre)), min(int(np.floor(t0 + n_post)) + 1, len(h)))
    win = np.where(
        n < t0,
        0.5 - 0.5 * np.cos(np.pi * (n - (t0 - n_pre)) / max(n_pre, 1e-30)),
        0.5 + 0.5 * np.cos(np.pi * (n - t0) / n_post),
    )
    windowed = np.zeros(N_FFT)
    windowed[n] = h[n] * win
    return windowed


def _design_allpass(
    mean_spectrum: ComplexArray, band: tuple[float, float, float, float], fs: int
) -> FloatArray:
    """
    Return an all-pass that makes all frequencies arrive together in the level-corrected IRs.

    Minus the group delay of the IRs' mean spectrum (re the 2-8 kHz median) is integrated to phase
    with a 60 ms modeling delay. The phase is 0 above the band, and what is left at 0 Hz becomes
    extra delay below the band. The filter is windowed per frequency to limit pre-ringing to 2
    cycles, and its magnitude restored to flat.

    :param mean_spectrum: The complex mean of the IRs' spectra from `_ir_spectrum`.
    :param band: The fade (lo1, lo2, hi1, hi2) of the corrected band.
    :param fs: Sample rate.
    """
    f = np.fft.rfftfreq(N_FFT, 1 / fs).astype(np.float64)
    w = 2 * np.pi * f
    gd, _ = _relative_group_delay(mean_spectrum, f)
    gd_corr = -_fade(band, f) * gd
    lead_cap = LEAD_FRACTION * np.minimum(FILTER_PRE_CYCLES / np.maximum(f, 1.0), MODELING_DELAY_S)
    gd_corr = np.clip(gd_corr, -lead_cap, LAG_FACTOR * lead_cap)
    phase = -np.concatenate([[0.0], np.cumsum(0.5 * (gd_corr[1:] + gd_corr[:-1]) * np.diff(w))])
    # The integral from 0 Hz carries the noisy phase below the band into every frequency above it.
    top = phase[min(int(np.searchsorted(f, band[3] * 1.05)), len(f) - 1)]
    excess = top % (2 * np.pi)
    lo, hi = band[0] / 2, band[1]
    x = np.clip(np.log(np.maximum(f, 1e-3) / lo) / np.log(hi / lo), 0.0, 1.0)
    phase = phase - top + excess * (0.5 + 0.5 * np.cos(np.pi * x))
    d_n = round(MODELING_DELAY_S * fs)
    a = np.fft.irfft(np.exp(1j * (phase - w * d_n / fs)), N_FFT)
    windowed = _fdw(
        a, d_n, (FILTER_PRE_CYCLES, FILTER_PRE_MIN_S), (FILTER_POST_CYCLES, FILTER_POST_MIN_S), fs
    ) * np.exp(-1j * w * d_n / fs)
    in_band = (f > RENORM_BAND_HZ[0]) & (f < RENORM_BAND_HZ[1])
    allpass = np.fft.irfft(windowed, N_FFT)
    # Renormalizing again after truncation removes the ripple the truncation adds in the bass.
    for _ in range(RENORM_PASSES):
        spectrum = np.fft.rfft(allpass, N_FFT)
        mag = np.sqrt(_smooth(np.abs(spectrum) ** 2, RENORM_SMOOTH_OCT, f))
        allpass = _taper_tail(
            np.fft.irfft(spectrum / _min_phase(np.where(in_band, mag, 1.0)), N_FFT)[
                : d_n + LEVEL_TAPS
            ],
            ALLPASS_TAIL_FRACTION,
        )
    return allpass


def _ir_spectrum(h: FloatArray, fs: int) -> ComplexArray:
    """Return the spectrum of `h` windowed 3 cycles after its arrival."""
    padded = np.zeros(N_FFT)
    padded[: min(len(h), N_FFT)] = h[:N_FFT]
    t0 = round(band_onset(padded[: len(h)], fs))
    return _fdw(padded, t0, (0.0, DESIGN_MIN_S), (DESIGN_CYCLES, DESIGN_MIN_S), fs)


def _relative_group_delay(spectrum: ComplexArray, f: FloatArray) -> tuple[FloatArray, FloatArray]:
    """
    Return how much later each frequency arrives than 2-8 kHz, and the power.

    The delay is the power-weighted 1/3 octave group delay re its 2-8 kHz median.
    """
    gd = -np.gradient(np.unwrap(np.angle(spectrum)), 2 * np.pi * f)
    power = np.abs(spectrum) ** 2 + 1e-30
    gd = _smooth(power * gd, GD_SMOOTH_OCT, f) / _smooth(power, GD_SMOOTH_OCT, f)
    ref = (f > GD_REF_BAND_HZ[0]) & (f < GD_REF_BAND_HZ[1])
    return np.asarray(gd - np.median(gd[ref]), dtype=np.float64), power


def _bass_delay(gd: FloatArray, power: FloatArray, f: FloatArray) -> float:
    """Return the mean of `gd` over the bass band, each bin weighted by its power per octave."""
    band = (f >= BASS_DELAY_BAND_HZ[0]) & (f <= BASS_DELAY_BAND_HZ[1])
    weight = power[band] / f[band]
    return float(np.sum(weight * gd[band]) / np.sum(weight))
