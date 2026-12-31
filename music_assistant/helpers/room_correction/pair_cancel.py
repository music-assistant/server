"""Cancel one room mode with the other speaker of a sample-synced pair, designed jointly with the on-mode cut."""

from __future__ import annotations

from dataclasses import dataclass, replace

import numpy as np
import scipy.signal as sig

from .combine import AVERAGE_OCT
from .models import FloatArray, RoomResult
from .modes import MAX_CUT_DB, TARGET_T60_S, ModalBand, apply_cuts, cut_q

FRACTIONS = (0.0, 0.5, 0.7, 0.85, 1.0)
BP_Q = 4.0
TAIL_S = (0.15, 0.35)
DEMOD_LP_HZ = 8.0
FEED_LEN_S = 0.25
MAX_SPREAD_DB = 1.0
MAX_SPREAD_DEG = 10.0
MIN_SPOTS = 3
SAME_MODE_HZ = 2.0
PAIR = ("FL", "FR")
# One point of first-20 ms share is worth 10 ms of ring time.
EARLY_WEIGHT_S = 0.01
# a cross-feed louder than this needs more headroom than the cancelled mode is worth
MAX_FEED_GAIN_DB = 3.0


@dataclass
class PairCancel:
    """Cross-feed taps per source channel and the matching shallower cut per channel."""

    freq_hz: float
    # per input channel, the taps that play it through the other speaker to cancel the mode
    feed: dict[str, np.ndarray]
    # per channel, the cut as (frequency, Q, gain)
    cut: dict[str, tuple[float, float, float]]
    # per input channel, how much of the full cancellation the feed plays, from 0 to 1
    fraction: dict[str, float]
    # per input channel, how much the needed feed varies between spots, in level and phase
    spread_db: dict[str, float]
    spread_deg: dict[str, float]
    # the feed varies little enough between spots to cancel the mode at all of them
    stable: bool


def cancellable_modes(room: RoomResult, modes: dict[str, list[ModalBand]]) -> list[PairCancel]:
    """
    Return the design of every mode the FL and FR pair can cancel together, empty when none qualifies.

    :param room: Combined room response with the per-spot arrival gaps.
    :param modes: Modal cuts per channel, as `room_modes` returns them.
    """
    if not all(ch in room.channels for ch in PAIR):
        return []
    fl, fr = (room.channels[ch] for ch in PAIR)
    if min(len(fl.irs), len(fr.irs)) < MIN_SPOTS or len(fl.irs) != len(fr.irs):
        return []
    if len(fl.spot_delays_s) != len(fl.irs) or len(fr.spot_delays_s) != len(fr.irs):
        return []
    irs = {ch: room.channels[ch].irs for ch in PAIR}
    delays = {ch: room.channels[ch].spot_delays_s for ch in PAIR}
    out = []
    for band in modes.get("FL", []):
        if not any(abs(b.freq_hz - band.freq_hz) <= SAME_MODE_HZ for b in modes.get("FR", [])):
            continue
        design = design_pair_cancel(
            irs, delays, band.freq_hz, band.t60_s, room.fs, fl.onset_index / room.fs
        )
        feed_gain = max(np.max(np.abs(np.fft.rfft(k))) for k in design.feed.values())
        if (
            design.stable
            and max(design.fraction.values()) > 0
            and feed_gain <= 10 ** (MAX_FEED_GAIN_DB / 20)
        ):
            out.append(design)
    return out


def joint_modes(
    modes: dict[str, list[ModalBand]], designs: list[PairCancel]
) -> dict[str, list[ModalBand]]:
    """
    Return the modal cuts with the cut of every cancelled mode replaced by its joint cut.

    :param modes: Modal cuts per channel, as `room_modes` returns them.
    :param designs: The cancellable modes, as `cancellable_modes` returns them.
    """
    out: dict[str, list[ModalBand]] = {}
    for ch, bands in modes.items():
        out[ch] = []
        for band in bands:
            design = next(
                (
                    d
                    for d in designs
                    if ch in d.cut and abs(d.freq_hz - band.freq_hz) <= SAME_MODE_HZ
                ),
                None,
            )
            if design is None:
                out[ch].append(band)
            elif (cut := design.cut[ch])[2] < 0:
                out[ch].append(replace(band, freq_hz=cut[0], q=cut[1], gain_db=cut[2]))
    return out


def cross_feed_taps(designs: list[PairCancel]) -> np.ndarray:
    """
    Return the true stereo taps that play the feed of every cancelled mode through the other speaker.

    The columns are FL to FL, FR to FR, FR to FL and FL to FR. The direct paths are a unit impulse.
    """
    taps = np.zeros((max(len(k) for d in designs for k in d.feed.values()), 4))
    taps[0, :2] = 1.0
    for design in designs:
        for col, src in ((2, "FR"), (3, "FL")):
            taps[: len(design.feed[src]), col] += design.feed[src]
    return taps


def peak_gain(gain: dict[str, FloatArray], feed: FloatArray | None = None) -> float:
    """
    Return the highest linear gain into any speaker, summed over the inputs that feed it.

    :param gain: Linear gain of each channel's correction.
    :param feed: Linear gain of each `cross_feed_taps` column at the same frequencies, None
        without a cross-feed.
    """
    peak = max(float(np.max(g)) for g in gain.values())
    if feed is not None:
        for out, src, col in (("FL", "FR", 2), ("FR", "FL", 3)):
            peak = max(peak, float(np.max(gain[out] + gain[src] * feed[:, col])))
    return peak


def cross_feed_change_db(
    room: RoomResult, designs: list[PairCancel], freq_hz: FloatArray
) -> dict[str, FloatArray]:
    """
    Return how the cross-feed of `designs` changes each speaker of the pair at the measured spots.

    The change is the power over all spots, smoothed at 1/6 octave, empty without the spots' IRs.

    :param room: Combined room response with the per-spot IRs and arrival gaps.
    :param designs: The cancellable modes, as `cancellable_modes` returns them.
    :param freq_hz: Frequencies to return the change at.
    """
    if not designs or not all(room.channels[ch].irs for ch in PAIR):
        return {}
    taps = cross_feed_taps(designs)
    n = max(len(h) for ch in PAIR for h in room.channels[ch].irs) + len(taps)
    spectra = {
        ch: [
            np.fft.rfft(_shift(h, d * room.fs), n)
            for h, d in zip(room.channels[ch].irs, room.channels[ch].spot_delays_s, strict=True)
        ]
        for ch in PAIR
    }
    f = np.fft.rfftfreq(n, 1 / room.fs)
    lo = np.searchsorted(f, freq_hz * 2 ** (-AVERAGE_OCT / 2))
    hi = np.maximum(np.searchsorted(f, freq_hz * 2 ** (AVERAGE_OCT / 2)), lo + 1)

    def banded(power: FloatArray) -> FloatArray:
        total = np.concatenate([[0.0], np.cumsum(power)])
        return np.asarray(total[hi] - total[lo], dtype=np.float64)

    out = {}
    for src, oth, col in (("FL", "FR", 3), ("FR", "FL", 2)):
        feed = np.fft.rfft(taps[:, col], n)
        alone = np.sum([np.abs(h) ** 2 for h in spectra[src]], axis=0)
        fed = np.sum(
            [np.abs(h + feed * ho) ** 2 for h, ho in zip(spectra[src], spectra[oth], strict=True)],
            axis=0,
        )
        out[src] = 10 * np.log10(banded(fed) / banded(alone))
    return out


def design_pair_cancel(
    irs: dict[str, list[np.ndarray]],
    delays_s: dict[str, list[float]],
    f0: float,
    t60: float,
    fs: int,
    onset_s: float,
) -> PairCancel:
    """
    Design the cross-feed that cancels a mode and the cut that shortens what is left.

    :param irs: Per channel of the pair, the onset-aligned IR of every spot.
    :param delays_s: Per channel, each spot's arrival relative to the first channel at that spot.
    :param f0: Mode frequency in Hz.
    :param t60: Mode decay time in seconds.
    :param fs: Sample rate.
    :param onset_s: Onset time of the direct sound in the IRs.
    """
    chans = list(irs)
    common = {
        ch: [_shift(h, d * fs) for h, d in zip(irs[ch], delays_s[ch], strict=True)] for ch in chans
    }
    bp = _bandpass(f0, fs)
    kernel = _ring_kernel(f0, fs)
    feed, cut, frac, s_db, s_deg = {}, {}, {}, {}, {}
    for src in chans:
        oth = next(c for c in chans if c != src)
        a = [_tail(h, f0, fs, onset_s) for h in common[src]]
        o = [_tail(sig.lfilter(*bp, h), f0, fs, onset_s) for h in common[oth]]
        # how loud and in which phase the other speaker must play the mode to cancel it, per spot
        ratios = np.array(
            [np.sum(x * np.conj(y)) / np.sum(np.abs(y) ** 2) for x, y in zip(a, o, strict=True)]
        )
        s_db[src] = float(np.std(20 * np.log10(np.abs(ratios))))
        s_deg[src] = float(np.degrees(np.std(np.angle(ratios / ratios.mean()))))
        c = -np.sum(np.concatenate(a) * np.conj(np.concatenate(o))) / np.sum(
            np.abs(np.concatenate(o)) ** 2
        )
        best: tuple[float, float, np.ndarray, tuple[float, float, float]] | None = None
        for fr in FRACTIONS:
            k = _feed(fr * c, f0, fs)
            band = _cut_band(f0, t60, fr)
            ys = [
                apply_cuts(h + sig.fftconvolve(ho, k)[: len(h)], [ModalBand(*band, t60)], fs)
                for h, ho in zip(common[src], common[oth], strict=True)
            ]
            score = float(
                np.mean(
                    [
                        _ring20(y, kernel, fs, onset_s) - EARLY_WEIGHT_S * _early(y, fs, onset_s)
                        for y in ys
                    ]
                )
            )
            if best is None or score < best[0] - 0.005:
                best = (score, fr, k, band)
        assert best is not None
        _, frac[src], feed[src], cut[src] = best
    stable = all(s_db[c] <= MAX_SPREAD_DB and s_deg[c] <= MAX_SPREAD_DEG for c in chans)
    return PairCancel(f0, feed, cut, frac, s_db, s_deg, stable)


def _cut_band(f0: float, t60: float, fraction: float) -> tuple[float, float, float]:
    """Pole-replacing peaking cut, made shallower by what the cancellation already removed."""
    a2 = TARGET_T60_S / t60
    full_db = max(20 * np.log10(a2), MAX_CUT_DB)
    left_db = 20 * np.log10(max(1 - fraction, 1e-3))
    gain = min(0.0, full_db - left_db)
    return (f0, cut_q(f0, t60, gain), float(gain))


def _shift(h: np.ndarray, n: float) -> np.ndarray:
    m = len(h) + 4096
    spec = np.fft.rfft(h, m) * np.exp(-2j * np.pi * np.fft.rfftfreq(m) * n)
    return np.fft.irfft(spec, m)[: len(h)]


def _tail(h: np.ndarray, f0: float, fs: int, onset_s: float) -> np.ndarray:
    """Return the level and phase at `f0` from 0.15 to 0.35 s after the onset, the late ring."""
    t = np.arange(len(h)) / fs
    lp = sig.butter(4, DEMOD_LP_HZ, fs=fs, output="sos")
    a = sig.sosfiltfilt(lp, h * np.exp(-2j * np.pi * f0 * t))
    on = int(onset_s * fs)
    return np.asarray(a[on + int(TAIL_S[0] * fs) : on + int(TAIL_S[1] * fs)])


def _bandpass(f0: float, fs: int) -> tuple[np.ndarray, np.ndarray]:
    w0 = 2 * np.pi * f0 / fs
    al = np.sin(w0) / (2 * BP_Q)
    return np.array([al, 0, -al]) / (1 + al), np.array([1 + al, -2 * np.cos(w0), 1 - al]) / (1 + al)


def _feed(c: complex, f0: float, fs: int) -> np.ndarray:
    """Return the band-pass scaled by the size of `c` and delayed so its phase at f0 turns by that of `c`."""
    imp = np.zeros(int(FEED_LEN_S * fs))
    imp[0] = 1.0
    tau = float((-np.angle(c)) % (2 * np.pi)) / (2 * np.pi * f0) * fs
    return abs(c) * _shift(sig.lfilter(*_bandpass(f0, fs), imp), tau)


def _ring_kernel(f0: float, fs: int) -> np.ndarray:
    """Return the Hann-windowed 0.2 s tones at f0 and at 70-300 Hz in 5 Hz steps, one per row."""
    n = int(0.2 * fs)
    grid = np.arange(70.0, 301.0, 5.0)
    tones = np.exp(-2j * np.pi * np.outer(np.r_[f0, grid], np.arange(n)) / fs)
    kernel: np.ndarray = tones * np.hanning(n)
    return kernel


def _ring20(h: np.ndarray, kernel: np.ndarray, fs: int, onset_s: float) -> float:
    """
    Return the seconds until the level at f0 stays 20 dB under the higher of its early peak and the early bass level.

    :param kernel: The tones of `_ring_kernel`, f0 first.
    """
    n = kernel.shape[1]
    on = int(onset_s * fs)
    taus = np.arange(0.0, 0.8, 0.005)
    starts = on + (taus * fs).astype(int) - n // 2
    left = max(-int(starts.min()), 0)
    padded = np.concatenate([np.zeros(left), h, np.zeros(max(int(starts.max()) + n - len(h), 0))])
    segs = np.lib.stride_tricks.sliding_window_view(padded, n)[starts + left]
    early_taus = taus <= 0.1
    # Only f0 is followed past the early part, so the bass tones see just the early segments.
    lv_f0 = _level_db(segs, kernel[:1])[:, 0]
    early_bass = _level_db(segs[early_taus], kernel[1:]).max(axis=0)
    ref = max(float(lv_f0[early_taus].max()), float(np.median(early_bass)))
    above = np.flatnonzero(lv_f0 > ref - 20)
    return float(taus[above[-1]] + 0.005) if len(above) else 0.0


def _level_db(segs: np.ndarray, kernel: np.ndarray) -> np.ndarray:
    """Return the level of each segment at each tone of `kernel`, one row per segment."""
    level: np.ndarray = 20 * np.log10(np.hypot(segs @ kernel.real.T, segs @ kernel.imag.T) + 1e-20)
    return level


def _early(h: np.ndarray, fs: int, onset_s: float) -> float:
    """Percent of the 20-300 Hz energy from 5 ms before to 20 ms after the onset."""
    hp = sig.butter(2, 20.0, "highpass", fs=fs, output="sos")
    lp = sig.butter(4, 300.0, fs=fs, output="sos")
    e = sig.sosfiltfilt(lp, sig.sosfiltfilt(hp, h)) ** 2
    on = int(onset_s * fs)
    return float(100 * np.sum(e[on - int(0.005 * fs) : on + int(0.02 * fs)]) / np.sum(e))
