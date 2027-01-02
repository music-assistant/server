"""Analysis of one recording at one spot: timing, drift, deconvolution and repeat checks."""

from __future__ import annotations

import functools
import itertools
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace

import numpy as np
import numpy.typing as npt
import scipy.fft
import scipy.signal as sig
from scipy.fft import next_fast_len
from scipy.ndimage import maximum_filter1d

from .checks import (
    CLIP_LEVEL,
    MARKER_PNR_MIN_DB,
    MAX_LATENCY_S,
    PILOT_RATE_SPREAD_MAX_PPM,
    PILOT_SPAN_COMPENSATED_DB,
    compensate_pilots,
    faded_before_sweeps_only,
    matched_envelope,
    unusable_recording,
    without_pilot_response,
)
from .models import (
    FFT_WORKERS,
    FREQ_HZ,
    ChannelResult,
    ComplexArray,
    FloatArray,
    Issue,
    PilotGate,
    Schedule,
    ScheduleSpec,
    SpotResult,
)
from .stimulus import (
    MARKER_F1,
    MARKER_F2,
    MARKER_S,
    SWEEP_TAIL_S,
    make_marker,
    make_sweep,
    sweep_duration,
    sweep_time,
)
from .warp import undo_rate_steering

RESAMPLE_PAD = 48000
RESAMPLE_SEARCH = 40000
MAX_DRIFT_PPM = 300.0
MARKER_SEARCH_S = 0.02
# A capture that skips or repeats a buffer shifts every later marker by the buffer's length.
DROP_SEARCH_S = 0.25
DROP_MIN_S = 0.002
DROP_MAX_COUNT = 4
DROP_LOCATE_HOP_S = 0.005
DROP_LOCATE_LOWPASS_HZ = 40.0
DROP_LOCATE_SETTLE_S = (0.3, 0.1)
DROP_LOCATE_MIN_GAIN = 0.1
DROP_LOCATE_EDGE = 10
DROP_LOCATE_MIN_SIDE = 0.2
DROP_FALLBACK_BEFORE_MARKER_S = 0.05
FIRST_PEAK_RATIO = 0.5
UPSAMPLE = 8
PEAK_REFINE_SAMPLES = 2
CLOCK_RESIDUAL_MAX_S = 50e-6
# Each sweep is aligned on its own, so its markers may stray this far from the clock line.
SWEEP_TIMING_MAX_S = 2e-3
CLOCK_MAD_FACTOR = 5.0
# A player whose clock rate changes mid-run needs a second slope from that moment on.
HINGE_GRID_S = 0.1
HINGE_REFINE = 20
HINGE_MIN_PPM = 10.0
HINGE_RESIDUAL_FACTOR = 3.0

PRE_S = 0.1
IR_LEN_S = 0.5
# The bass mode decay reads the IR this long, so a mode ringing over a second still falls 25 dB.
DECAY_IR_LEN_S = 1.0
IR_ONSET_S = 0.01
DECONV_REG = 1e-6
DECONV_LO_HZ = (8.0, 12.0)
DECONV_HI_HZ = (19500.0, 20500.0)

FDW_RISE_S = 0.002
FDW_CYCLES = 15.0
FDW_MIN_S = 0.003
FDW_MAX_S = 0.5

ONSET_BAND_HZ = (500.0, 8000.0)
LEVEL_BAND_HZ = (500.0, 4000.0)
SNR_SMOOTH_OCT = 1 / 3

IMPULSE_BANDS_HZ = (63, 125, 250, 500, 1000, 2000, 4000, 8000)
IMPULSE_NOISE_FACTOR = 10.0
IMPULSE_SIGNAL_FACTOR = 0.01
# A capture whose gain wobbles between repeats leaves a residual in step with the signal.
IMPULSE_WOBBLE_FACTOR = 10.0
IMPULSE_DOMINANCE = 2.5
IMPULSE_MERGE_S = 0.1
IMPULSE_GUARD_S = 0.01
IMPULSE_MASK_GUARD_S = 0.02
# A quieter sweep that differs from the full ones by over twice their energy holds another sound.
QUIET_IMPULSE_FACTOR = 2.0

PHASE_SPREAD_MAX_S = 0.1e-3
# Each sweep is timed by matching its direct sound to the first sweep's.
ALIGN_WINDOW_S = 1e-3
ALIGN_TAPER = 0.3
ALIGN_MAX_S = 5e-3
# A quieter sweep must give the same response, where the full level sweeps are clean enough.
LINEAR_SMOOTH_OCT = 1 / 3
LINEAR_BAND_HZ = (80.0, 8000.0)
LINEAR_MIN_SNR_DB = 40.0
LINEAR_FULL_DB = 1.0
LINEAR_MAX_DB = 3.0
LEVEL_DEPENDENT_DB = 2.0
# A response that drifts from the first to the last repeat over 1/6 octave comes from a speaker
# that re-tunes itself during the run.
TREND_SMOOTH_OCT = 1 / 3
TREND_BAND_HZ = (80.0, 8000.0)
TREND_MIN_DB = 1.5
TREND_MIN_BINS = 8
TREND_BETWEEN_TOL_DB = 0.5
TREND_MIN_SNR_DB = 30.0
MOVED_SPREAD_MAX_S = 0.3e-3
# The 1-8 kHz shape of a phone held at one spot changes by up to 1.3 dB between sweeps, and by
# 2.4 dB or more from one spot to the next.
MOVED_SHAPE_DB = 2.0
MOVED_SHAPE_HZ = (1000.0, 8000.0)
MOVED_SMOOTH_OCT = 1 / 6
# A limiter that ducks the first speaker this far flattens the bass peaks it should measure.
SPEAKER_LIMITER_REPEAT_DB = 6.0
NOISY_SNR_DB = 10.0
NOISY_BAND_HZ = (63.0, 5000.0)
NOISY_FRACTION = 0.25
# A too noisy band this far below the speaker's own 200 Hz-2 kHz level is a speaker that plays
# little there, not a noisy room.
WEAK_SPEAKER_DB = 15.0
WEAK_SPEAKER_REFERENCE_HZ = (200.0, 2000.0)


def analyze_spot(
    recording: npt.ArrayLike, fs: int, schedule: Schedule, faded_before: bool = False
) -> SpotResult:
    """
    Analyze one continuous recording of `schedule` at one spot.

    A speaker that steers its own playback rate, or whose markers miss the clock fit, is
    measured again on the recording with that steering undone.

    :param recording: Mono microphone recording, any start offset up to `MAX_LATENCY_S`.
    :param fs: Sample rate of `recording`. Other rates than the schedule's are resampled.
    :param schedule: The schedule the player played.
    :param faded_before: The pilots faded before the sweeps at the last attempt of this spot.
    """
    spec = schedule.spec
    samples = np.asarray(recording).reshape(-1)
    if (issue := unusable_recording(samples, 0)) is not None:
        return _refused(spec, [issue])
    # Each pass converts the recording itself, so no copy is held here for the rare second pass.
    result = _analyze_recording(
        _at_schedule_rate(samples, fs, spec), schedule, faded_before=faded_before
    )
    rate_unsteady = result.pilot_gate.rate_spread_ppm > PILOT_RATE_SPREAD_MAX_PPM
    hiccup = any(i.code == "recording_hiccup" for i in result.issues)
    if not spec.pilots or not result.channels or not (rate_unsteady or hiccup):
        return result
    # Pilot levels that followed the steering stay unreadable after the warp, so that gate stands.
    warped = _analyze_recording(
        _without_rate_steering(
            _at_schedule_rate(samples, fs, spec), schedule, list(result.channels)
        ),
        schedule,
        result.pilot_gate if rate_unsteady else None,
        faded_before,
    )
    return replace(warped, drift_ppm=result.drift_ppm, time_warped=True)


def resample_drift(rec: FloatArray, slope: float) -> FloatArray:
    """Undo a clock rate error: resample by 1/`slope`, zero-padded so the factor stays exact."""
    if slope == 1.0:
        return rec
    base = len(rec) + RESAMPLE_PAD
    candidates = np.arange(base, base + RESAMPLE_SEARCH)
    frac = np.abs(candidates / slope - np.round(candidates / slope))
    n_pad = int(candidates[int(np.argmin(frac))])
    # Single precision rounds far below the noise floor of any recording.
    padded = np.concatenate([rec, np.zeros(n_pad - len(rec))]).astype(np.float32)
    with scipy.fft.set_workers(FFT_WORKERS):
        out = sig.resample(padded, round(n_pad / slope))
    return np.asarray(out[: int(len(rec) / slope)], dtype=np.float64)


def frac_shift(x: FloatArray, shift: float) -> FloatArray:
    """Delay `x` circularly by `shift` samples (may be fractional or negative)."""
    spectrum = scipy.fft.rfft(x, workers=FFT_WORKERS) * _shift_spectrum(len(x), shift)
    out: FloatArray = scipy.fft.irfft(spectrum, len(x), workers=FFT_WORKERS)
    return out


def fdw_spectrum(h: FloatArray, center: int, fs: int) -> ComplexArray:
    """
    Return the response of `h` on `FREQ_HZ`, each frequency read over a set number of periods.

    The bass then includes the room and the treble leaves out late reflections. The window rises
    over 2 ms before `center` and falls over `FDW_CYCLES` periods after it, clipped to 3-500 ms.
    The phase is relative to `center`.

    :param h: One impulse response, or one per row, which gives one spectrum per row.
    """
    rows = np.atleast_2d(h)
    n_pre = int(FDW_RISE_S * fs)
    out = np.empty((len(rows), len(FREQ_HZ)), dtype=np.complex128)
    for i, kernel in enumerate(_fdw_kernels(fs)):
        seg = rows[:, center - n_pre : center - n_pre + len(kernel)]
        parts = seg @ kernel[: seg.shape[1]]
        out[:, i] = parts[:, 0] + 1j * parts[:, 1]
    return out if np.ndim(h) > 1 else out[0]


def smooth_power(
    power: FloatArray,
    width_oct: float | FloatArray,
    freqs: FloatArray = FREQ_HZ,
    order: float = 1.0,
) -> FloatArray:
    """
    Average `power` over a band `width_oct` octaves wide around each frequency.

    :param order: The order of the power mean, above 1 peaks count more than dips.
    """
    lf = np.log2(freqs)
    widths = np.broadcast_to(np.asarray(width_oct, dtype=np.float64), lf.shape)
    band = (np.abs(lf[None, :] - lf[:, None]) <= widths[:, None] / 2).astype(np.float64)
    out: FloatArray = (band @ power**order / band.sum(axis=1)) ** (1 / order)
    return out


def band_onset(h: FloatArray, fs: int, search: slice | None = None) -> float:
    """
    Return the fractional index where the direct sound arrives in `h`.

    It is the first 500 Hz-8 kHz envelope peak within 6 dB of the maximum.
    """
    sos = sig.butter(4, ONSET_BAND_HZ, "bandpass", fs=fs, output="sos")
    # Zero-padded to a fast FFT length, which changes the envelope only near the ends of `h`.
    env = np.abs(sig.hilbert(sig.sosfiltfilt(sos, h), next_fast_len(len(h), real=False)))[: len(h)]
    lo_lim = 0 if search is None else search.start
    hi_lim = len(env) if search is None else search.stop
    i_max = lo_lim + int(np.argmax(env[lo_lim:hi_lim]))
    return _env_peak(env, _first_peak(env, max(i_max - int(0.005 * fs), 1), i_max))


def direct_center(h: FloatArray, limit: int, fs: int) -> int:
    """Return the first local peak of |h| within 6 dB of its maximum in `h[:limit]`."""
    a = np.abs(h[:limit])
    i_max = int(np.argmax(a))
    return _first_peak(a, max(i_max - int(0.005 * fs), 1), i_max)


@dataclass
class _MarkerHit:
    channel: str
    sched_n: int
    arrival: float
    pnr_db: float


@dataclass
class _ClockFit:
    offsets: dict[str, float]
    slope: float
    residual_max_s: float
    # schedule sample from which `slope_after` holds instead of `slope`
    break_n: float | None = None
    slope_after: float = 1.0


@functools.lru_cache(maxsize=1)
def _fdw_kernels(fs: int) -> tuple[FloatArray, ...]:
    """Return the windowed cosine and sine that `fdw_spectrum` takes at each frequency."""
    n_pre = int(FDW_RISE_S * fs)
    rise = 0.5 - 0.5 * np.cos(np.pi * np.arange(n_pre) / n_pre)
    kernels = []
    for f in FREQ_HZ:
        n_win = int(np.clip(FDW_CYCLES / f, FDW_MIN_S, FDW_MAX_S) * fs)
        m = n_pre + n_win
        win = np.concatenate([rise, 0.5 + 0.5 * np.cos(np.pi * np.arange(n_win) / n_win)])
        # exp(-2j pi f n / fs) from n = -n_pre on, as the outer product of a coarse and a fine step
        w = -2 * np.pi * f / fs
        b = int(np.ceil(np.sqrt(m)))
        coarse = np.exp(1j * w * (np.arange(-(-m // b)) * b - n_pre))
        kernel = np.outer(coarse, np.exp(1j * w * np.arange(b))).ravel()[:m] * win
        kernels.append(np.stack([kernel.real, kernel.imag], axis=1))
    return tuple(kernels)


def _at_schedule_rate(samples: npt.ArrayLike, fs: int, spec: ScheduleSpec) -> FloatArray:
    """Return the `samples` recorded at `fs` as float64 at the schedule's sample rate."""
    rec: FloatArray = np.asarray(samples, dtype=np.float64)
    if fs != spec.fs:
        rec = sig.resample_poly(rec, spec.fs, fs)
    return rec


def _analyze_recording(  # noqa: PLR0915
    rec: FloatArray, schedule: Schedule, gate: PilotGate | None = None, faded_before: bool = False
) -> SpotResult:
    """Analyze `rec` on the schedule's sample rate, with `gate` in place of the pilots' own."""
    spec = schedule.spec
    issues: list[Issue] = []

    env = matched_envelope(rec, make_marker(spec))
    rec, drops, unplaced = _repair_drops(rec, schedule, env)
    if drops:
        issues.append(
            Issue(
                "recording_repaired",
                "info",
                detail={
                    "at_s": [round(at / spec.fs, 3) for at, _ in drops],
                    "gap_ms": [round(n / spec.fs * 1e3, 2) for _, n in drops],
                },
            )
        )
    hits = _detect_markers(rec, schedule, env=None if drops else env)
    # as long as the recording, and of no use once the markers are found
    del env
    skipped = _sweeps_to_skip(schedule, hits, drops, unplaced)
    # judged first, as a recording that ends early misses markers of speakers that did play
    if _ends_early(rec, schedule, hits):
        issues.append(Issue("recording_hiccup", "repeat", detail={"samples": "too_few"}))
        return _refused(spec, issues, _marker_offset_s(_found(hits), spec.fs))
    heard = _heard_channels(hits, spec, issues)
    if not heard:
        return _refused(spec, issues)
    full_level = [e for e in schedule.events if e.kind == "sweep" and e.repeat >= 0]
    if any(
        all((e.channel, e.repeat) in skipped for e in full_level if e.channel == channel)
        for channel in heard
    ):
        # drops the markers could not place took every sweep of a speaker
        issues.append(Issue("recording_hiccup", "repeat"))
        return _refused(spec, issues)
    # put the recording on the player's clock, since the phone's runs at a slightly different rate
    clock = _fit_clock([h for h in hits if h.channel in heard], heard, spec.fs)
    drift_ppm = (clock.slope - 1) * 1e6
    if clock.break_n is None:
        rec = resample_drift(rec, clock.slope)
    else:
        cut = round(clock.offsets[heard[0]] + clock.slope * clock.break_n)
        head = resample_drift(rec[:cut], clock.slope)
        tail = resample_drift(rec[cut:], clock.slope_after)
        rec = np.concatenate([head, frac_shift(tail, cut / clock.slope - len(head))])
    hits = [h for h in _detect_markers(rec, schedule) if h.channel in heard]
    clock = _fit_clock(hits, heard, spec.fs, hinge=False)
    if clock.residual_max_s > SWEEP_TIMING_MAX_S:
        issues.append(
            Issue(
                "recording_hiccup",
                "repeat",
                detail={"residual_us": round(clock.residual_max_s * 1e6, 1)},
            )
        )
    _check_clipping(rec, schedule, clock, heard, issues)

    pilot_gate, gain_db, recorded = PilotGate(), None, rec
    # the pilots play at a steady level, so their recorded level traces the phone's gain control
    if spec.pilots:
        rec, pilot_gate, gain_db = compensate_pilots(
            rec, schedule, clock.offsets[heard[0]], clock.slope
        )
        if gate is not None:
            pilot_gate, gain_db = gate, None
    gain = 1.0 if gain_db is None else 10 ** (gain_db / 20)
    # without a gain to undo the recording serves as it is, which saves a copy of it each time
    undone = rec if gain_db is None else rec / gain
    if spec.pilots and (player := spec.channels[0]) in heard:
        # The band the pilots were taken out with also took the room's decay around them.
        first = _analyze_channels(undone, schedule, [player], clock, skipped)[0][player]
        undone = without_pilot_response(
            recorded if gain_db is None else recorded / gain,
            schedule,
            first.arrival - round(IR_ONSET_S * spec.fs),
            clock.slope,
            first.decay_ir,
        )
        rec = undone if gain_db is None else undone * gain
    raw, channel_issues, phase_usable = _analyze_channels(undone, schedule, heard, clock, skipped)
    if gain_db is not None and any(i.code == "speaker_changed" for i in channel_issues):
        # The pilots traced the speaker's own change, which the other speaker never saw.
        pilot_gate.compensated = False
        raw, channel_issues, phase_usable = _analyze_channels(rec, schedule, heard, clock, skipped)
    if (
        spec.pilots
        and (pilot_issue := _pilot_issue(pilot_gate, spec.channels[0], phase_usable, faded_before))
        is not None
    ):
        issues.append(pilot_issue)
    issues += channel_issues
    ref = raw[heard[0]]
    channels = {
        ch: ChannelResult(
            ir=r.ir,
            onset_index=round(IR_ONSET_S * spec.fs),
            freq_hz=FREQ_HZ,
            mag_db=r.mag_db,
            snr_db=r.snr_db,
            delay_s=(r.arrival - ref.arrival) / spec.fs,
            level_db=r.level_db - ref.level_db,
            onset_spread_s=r.onset_spread_s,
            repeats_used=r.repeats_used,
            linearity=r.linearity,
            quiet_gain_db=r.quiet_gain_db,
            decay_ir=r.decay_ir,
        )
        for ch, r in raw.items()
    }
    return SpotResult(
        channels,
        spec.fs,
        drift_ppm,
        issues,
        phase_usable,
        pilot_gate,
        clock.residual_max_s * 1e6,
        marker_offset_s=_marker_offset_s([h for h in hits if h.channel in heard], spec.fs),
    )


def _refused(
    spec: ScheduleSpec, issues: list[Issue], marker_offset_s: float | None = None
) -> SpotResult:
    """Return the result of a recording that measures no speaker."""
    return SpotResult({}, spec.fs, 0.0, issues, False, PilotGate(), marker_offset_s=marker_offset_s)


def _found(hits: list[_MarkerHit]) -> list[_MarkerHit]:
    """Return the markers that stand out of the recording."""
    return [h for h in hits if h.pnr_db >= MARKER_PNR_MIN_DB]


def _ends_early(rec: FloatArray, schedule: Schedule, hits: list[_MarkerHit]) -> bool:
    """Return True when `rec` stops before the last marker or before the last sweep's tail."""
    spec = schedule.spec
    # the quieter sweeps of the level check come after the last marker
    end_n = max(
        hits[-1].sched_n + MARKER_S * spec.fs,
        *(
            (e.start_s + sweep_duration(spec) + SWEEP_TAIL_S) * spec.fs
            for e in schedule.events
            if e.kind == "sweep"
        ),
    )
    if not (found := _found(hits)):
        return len(rec) < schedule.duration_s * spec.fs
    return found[-1].arrival - found[-1].sched_n + end_n > len(rec)


def _marker_offset_s(hits: list[_MarkerHit], fs: int) -> float | None:
    """Return how much later than scheduled the first of the markers arrived, None without one."""
    return float((hits[0].arrival - hits[0].sched_n) / fs) if hits else None


def _without_rate_steering(rec: FloatArray, schedule: Schedule, heard: list[str]) -> FloatArray:
    """Return `rec` on the schedule's clock, with the playback rate the pilots trace undone."""
    spec = schedule.spec
    hits = [h for h in _detect_markers(rec, schedule) if h.channel in heard]
    rec = resample_drift(rec, _fit_clock(hits, heard, spec.fs, hinge=False).slope)
    hits = [h for h in _detect_markers(rec, schedule) if h.channel in heard]
    clock = _fit_clock(hits, heard, spec.fs, hinge=False)
    return undo_rate_steering(rec, schedule, clock.offsets[heard[0]])


@dataclass
class _RawChannel:
    ir: FloatArray
    decay_ir: FloatArray
    mag_db: FloatArray
    snr_db: FloatArray
    arrival: float
    level_db: float
    onset_spread_s: float
    repeats_used: int
    linearity: FloatArray | None = None
    quiet_gain_db: float | None = None
    # The phone moved between the repeats about as far as to another spot.
    moved: bool = False


def _analyze_channels(
    rec: FloatArray,
    schedule: Schedule,
    heard: list[str],
    clock: _ClockFit,
    skipped: Collection[tuple[str, int]],
) -> tuple[dict[str, _RawChannel], list[Issue], bool]:
    """Analyze every heard channel, returning the issues found and whether the phase is usable."""
    spec = schedule.spec
    lead0 = clock.offsets[heard[0]]
    noise = rec[
        max(int(lead0 + 0.1 * spec.fs), 0) : max(
            int(lead0 + (spec.lead_silence_s - 0.1) * spec.fs), 0
        )
    ]
    issues: list[Issue] = []
    raw: dict[str, _RawChannel] = {}
    phase_usable = clock.residual_max_s <= CLOCK_RESIDUAL_MAX_S
    for channel in heard:
        raw[channel] = _analyze_channel(rec, schedule, channel, clock, noise, issues, skipped)
        spread = raw[channel].onset_spread_s
        if raw[channel].moved:
            issues.append(
                Issue("phone_moved", "repeat", channel, {"spread_ms": round(spread * 1e3, 3)})
            )
        if spread > PHASE_SPREAD_MAX_S:
            phase_usable = False
    return raw, issues, phase_usable


def _analyze_channel(  # noqa: PLR0915
    rec: FloatArray,
    schedule: Schedule,
    channel: str,
    clock: _ClockFit,
    noise: FloatArray,
    issues: list[Issue],
    skipped: Collection[tuple[str, int]] = (),
) -> _RawChannel:
    """Turn the recorded sweeps of one speaker into its response, averaged over the repeats."""
    spec = schedule.spec
    fs = spec.fs
    sweep = make_sweep(spec)
    pre = int(PRE_S * fs)
    n_seg = int((sweep_duration(spec) + SWEEP_TAIL_S + PRE_S) * fs)
    inverse = _inverse_spectrum(sweep, fs, n_seg)
    offset = clock.offsets[channel]
    # the full level sweeps first, then the quieter one
    events = sorted(
        (
            e
            for e in schedule.events
            if e.kind == "sweep" and e.channel == channel and (channel, e.repeat) not in skipped
        ),
        key=lambda e: e.repeat < 0,
    )
    n_full = sum(e.repeat >= 0 for e in events)
    # Noise from the lead silence, since the spread between repeats also grows with a real change.
    rows = np.zeros((len(events) + 1, n_seg))
    rows[-1] = np.resize(noise, n_seg)
    shifts = np.ones((len(events) + 1, n_seg // 2 + 1), dtype=np.complex128)
    for k, event in enumerate(events):
        exact = offset + clock.slope * event.start_s * fs - pre
        start = round(exact)
        avail = rec[max(start, 0) : start + n_seg]
        rows[k, max(-start, 0) : max(-start, 0) + len(avail)] = avail
        # A sweep played g times quieter deconvolves by 1/g times the regularized inverse.
        shifts[k] = _shift_spectrum(n_seg, start - exact) / 10 ** (event.level_db / 20)
    segs = rows[:n_full]
    # undo the sweep, which leaves how the room answers a single click: the impulse response (IR)
    spectra = scipy.fft.rfft(rows, workers=FFT_WORKERS) * inverse * shifts
    irs = scipy.fft.irfft(spectra, n_seg, workers=FFT_WORKERS)
    search = pre + int(0.05 * fs)
    # a recording that hiccupped may put a sweep's direct sound anywhere, even outside its segment
    lags = (
        _direct_lags(irs[:-1], fs, search)
        if clock.residual_max_s <= SWEEP_TIMING_MAX_S
        else np.zeros(len(events))
    )
    lags -= np.median(lags[:n_full])
    aligned_irs = scipy.fft.irfft(
        spectra[:-1] * np.array([_shift_spectrum(n_seg, -lag) for lag in lags]),
        n_seg,
        workers=FFT_WORKERS,
    )
    irs_arr = aligned_irs[:n_full]
    spread = float(np.ptp(lags[:n_full]) / fs)
    steady = spread <= PHASE_SPREAD_MAX_S and clock.residual_max_s <= CLOCK_RESIDUAL_MAX_S
    mean_ir = np.mean(irs_arr, axis=0)
    center = direct_center(mean_ir, search, fs)
    windowed = fdw_spectrum(np.vstack([irs_arr, irs[-1:], aligned_irs[n_full:]]), center, fs)
    specs, room_noise = windowed[:n_full], windowed[n_full]
    mask, impulse_hit = _impulse_mask(segs, noise, spec, channel, issues)
    _check_repeat_trend(specs, mask, room_noise, channel, issues)
    n_inc = mask.sum(axis=0)
    if steady:
        h_avg = np.sum(specs * mask, axis=0) / n_inc
        dev = specs - h_avg
    else:
        # Repeats whose timing moved agree only in magnitude, so they average as power.
        mags = np.abs(specs)
        h_avg = np.sqrt(np.sum(mags**2 * mask, axis=0) / n_inc)
        # Noise puts half its power into the magnitude.
        dev = np.sqrt(2) * (mags - np.sum(mags * mask, axis=0) / n_inc)
    var = np.sum(np.abs(dev * mask) ** 2, axis=0) / np.maximum(n_inc - 1, 1)
    # one clean repeat has no spread to tell its noise, so the room's noise stands in
    var = np.where(n_inc >= 2, var, np.abs(room_noise) ** 2)
    # the SNR is how far the average stands above the scatter between the repeats
    if n_full >= 2:
        p_sig = smooth_power(np.abs(h_avg) ** 2, SNR_SMOOTH_OCT)
        p_noise = smooth_power(var / n_inc, SNR_SMOOTH_OCT)
        snr_db = 10 * np.log10((p_sig + 1e-30) / (p_noise + 1e-30))
    else:
        snr_db = np.full(len(FREQ_HZ), np.nan)
    linearity = None
    quiet_gain_db = None
    # a quieter sweep tells whether the speaker sounds the same at a lower volume, unless the
    # phone moved before it, which changes the response as well
    if len(events) > n_full and abs(lags[n_full]) / fs <= max(spread, PHASE_SPREAD_MAX_S):
        full = np.mean(segs, axis=0)
        quiet_clean = ~_swept_during(_quiet_impulses(rows[n_full], full, noise, fs), spec)
        h_quiet = windowed[n_full + 1]
        linearity, quiet_gain_db = _linearity(h_avg, h_quiet, snr_db, quiet_clean, channel, issues)
    band = (NOISY_BAND_HZ[0] <= FREQ_HZ) & (NOISY_BAND_HZ[1] >= FREQ_HZ)
    failing = band & (snr_db < NOISY_SNR_DB)
    if np.mean(failing[band]) > NOISY_FRACTION:
        issues.append(_noise_issue(h_avg, snr_db, band, failing, impulse_hit, channel))

    clean = [k for k in range(n_full) if mask[k].all()]
    ir_mean = np.mean(irs_arr[clean] if len(clean) >= 2 else irs_arr, axis=0)
    onset = band_onset(ir_mean, fs, slice(0, search))
    onset_n = round(IR_ONSET_S * fs)
    aligned = frac_shift(ir_mean, onset_n - onset)[: int(DECAY_IR_LEN_S * fs)]
    lvl_band = (LEVEL_BAND_HZ[0] <= FREQ_HZ) & (LEVEL_BAND_HZ[1] >= FREQ_HZ)
    return _RawChannel(
        ir=aligned[: int(IR_LEN_S * fs)],
        decay_ir=aligned,
        mag_db=20 * np.log10(np.abs(h_avg) + 1e-30),
        snr_db=snr_db,
        arrival=float(offset - pre + onset),
        level_db=float(10 * np.log10(np.mean(np.abs(h_avg[lvl_band]) ** 2) + 1e-30)),
        onset_spread_s=spread,
        repeats_used=int(n_inc.min()),
        linearity=linearity,
        quiet_gain_db=quiet_gain_db,
        moved=spread > MOVED_SPREAD_MAX_S and _shape_change_db(specs, mask) > MOVED_SHAPE_DB,
    )


def _inverse_spectrum(stimulus: FloatArray, fs: int, n: int) -> ComplexArray:
    """Return the regularized inverse of `stimulus` on the rfft grid of length `n`, band-limited."""
    big_x = scipy.fft.rfft(stimulus, n, workers=FFT_WORKERS)
    f = scipy.fft.rfftfreq(n, 1 / fs)
    reg = DECONV_REG * np.max(np.abs(big_x) ** 2)
    lo, hi = DECONV_LO_HZ, DECONV_HI_HZ
    band = np.clip((f - lo[0]) / (lo[1] - lo[0]), 0, 1) * np.clip(
        (hi[1] - f) / (hi[1] - hi[0]), 0, 1
    )
    inverse: ComplexArray = np.conj(big_x) / (np.abs(big_x) ** 2 + reg) * band
    return inverse


def _shift_spectrum(n: int, shift: float) -> ComplexArray:
    """Return what delays a signal of length `n` circularly by `shift` samples, on its rfft grid."""
    out: ComplexArray = np.exp(-2j * np.pi * scipy.fft.rfftfreq(n) * shift)
    return out


def _linearity(
    h_avg: ComplexArray,
    h_quiet: ComplexArray,
    snr_db: FloatArray,
    clean: npt.NDArray[np.bool_],
    channel: str,
    issues: list[Issue],
) -> tuple[FloatArray, float | None]:
    """
    Return per frequency how far the quieter sweep gave the same response, from 0 to 1.

    The two responses may differ by one broadband gain, which a limiter or a level error
    leaves. Where they differ in shape, the chain changes its tone with level, so the response
    is only right at the test level and the band reports `level_dependent`.

    Also returns that broadband gain in dB, None when no frequency was clean enough to tell.
    """
    ratio = 10 * np.log10(smooth_power(np.abs(h_quiet) ** 2, LINEAR_SMOOTH_OCT)) - 10 * np.log10(
        smooth_power(np.abs(h_avg) ** 2, LINEAR_SMOOTH_OCT)
    )
    band = (LINEAR_BAND_HZ[0] <= FREQ_HZ) & (LINEAR_BAND_HZ[1] >= FREQ_HZ)
    band &= (np.nan_to_num(snr_db, nan=np.inf) >= LINEAR_MIN_SNR_DB) & clean
    if not band.any():
        return np.ones(len(FREQ_HZ)), None
    flat = float(np.median(ratio[band]))
    shape = np.where(band, ratio - flat, 0.0)
    runs = _runs(np.abs(shape) > LEVEL_DEPENDENT_DB)
    if runs:
        detail = {
            "ranges_hz": [
                [round(float(FREQ_HZ[a]), 1), round(float(FREQ_HZ[b - 1]), 1)] for a, b in runs
            ],
            "shape_max_db": round(float(shape[np.argmax(np.abs(shape))]), 2),
            "flat_db": round(flat, 2),
        }
        issues.append(Issue("level_dependent", "info", channel, detail))
    linearity: FloatArray = np.clip(
        (LINEAR_MAX_DB - np.abs(shape)) / (LINEAR_MAX_DB - LINEAR_FULL_DB), 0.0, 1.0
    )
    return linearity, flat


def _runs(flags: npt.NDArray[np.bool_], min_len: int = 1) -> list[tuple[int, int]]:
    """Return the (start, stop) index pairs of every run of True at least `min_len` long."""
    edges = np.flatnonzero(np.diff(np.concatenate([[0], flags.astype(int), [0]])))
    return [(a, b) for a, b in zip(edges[::2], edges[1::2], strict=True) if b - a >= min_len]


def _check_repeat_trend(
    specs: ComplexArray,
    mask: npt.NDArray[np.bool_],
    room_noise: ComplexArray,
    channel: str,
    issues: list[Issue],
) -> None:
    """Report `speaker_changed` where the response moves from the first to the last repeat."""
    if len(specs) < 3:
        return
    db = np.array([10 * np.log10(smooth_power(np.abs(s) ** 2, TREND_SMOOTH_OCT)) for s in specs])
    noise_db = 10 * np.log10(smooth_power(np.abs(room_noise) ** 2, TREND_SMOOTH_OCT) + 1e-30)
    clear = db.min(axis=0) - noise_db >= TREND_MIN_SNR_DB
    first, last, mid = db[0], db[-1], db[1:-1].mean(axis=0)
    between = (mid >= np.minimum(first, last) - TREND_BETWEEN_TOL_DB) & (
        mid <= np.maximum(first, last) + TREND_BETWEEN_TOL_DB
    )
    band = (TREND_BAND_HZ[0] <= FREQ_HZ) & (TREND_BAND_HZ[1] >= FREQ_HZ)
    trend = np.where(between & band & clear & mask.all(axis=0), last - first, 0.0)
    runs = _runs(np.abs(trend) > TREND_MIN_DB, TREND_MIN_BINS)
    if runs:
        detail = {
            "ranges_hz": [
                [round(float(FREQ_HZ[a]), 1), round(float(FREQ_HZ[b - 1]), 1)] for a, b in runs
            ],
            "max_db": round(float(np.max(np.abs(trend))), 2),
        }
        issues.append(Issue("speaker_changed", "info", channel, detail))


def _shape_change_db(specs: ComplexArray, mask: npt.NDArray[np.bool_]) -> float:
    """Return the largest RMS change in 1-8 kHz response shape between two repeats."""
    db = [10 * np.log10(smooth_power(np.abs(s) ** 2, MOVED_SMOOTH_OCT)) for s in specs]
    band = (MOVED_SHAPE_HZ[0] <= FREQ_HZ) & (MOVED_SHAPE_HZ[1] >= FREQ_HZ)
    changes = [
        float(np.std((db[i] - db[j])[both]))
        for i, j in itertools.combinations(range(len(specs)), 2)
        if (both := band & mask[i] & mask[j]).any()
    ]
    return max(changes, default=0.0)


def _pilot_issue(
    gate: PilotGate, pilot_channel: str, phase_usable: bool, faded_before: bool = False
) -> Issue | None:
    """Return what the pilot gate found, the finding that decides the spot first."""
    detail = gate.to_dict()
    if gate.rate_spread_ppm > PILOT_RATE_SPREAD_MAX_PPM:
        return Issue("speaker_rate_unsteady", "info", detail=detail)
    if not gate.passed:
        # A moving mic can also fade the pilots in the lead silence, and it moves their levels
        # apart during the sweeps. A fade that comes back at the same spot is a gain control.
        if gate.unsteady and faded_before_sweeps_only(gate) and not faded_before:
            return Issue("phone_moved", "repeat", detail=detail)
        return Issue("gain_control_uncorrectable", "refuse", detail=detail)
    deep = gate.speaker_limiter and gate.duck_db[pilot_channel] >= SPEAKER_LIMITER_REPEAT_DB
    # the note on the phone lets the spot count, which flattened bass peaks must not
    unsteady = gate.unsteady and not phase_usable and gate.span_db > PILOT_SPAN_COMPENSATED_DB
    if unsteady and not deep:
        return Issue("phone_unsteady", "info", detail=detail)
    if gate.speaker_limiter:
        return Issue("speaker_limiter", "repeat" if deep else "info", pilot_channel, detail)
    if gate.compensated:
        return Issue("gain_control_compensated", "info", detail=detail)
    if not gate.checked:
        return Issue("gain_control_unchecked", "info", detail=detail)
    return None


def _noise_issue(
    h_avg: ComplexArray,
    snr_db: FloatArray,
    band: npt.NDArray[np.bool_],
    failing: npt.NDArray[np.bool_],
    impulse_hit: npt.NDArray[np.bool_],
    channel: str,
) -> Issue:
    """Return the issue of a channel too noisy to measure, naming the likely cause."""
    power_db = 10 * np.log10(np.abs(h_avg) ** 2 + 1e-30)
    mid = (WEAK_SPEAKER_REFERENCE_HZ[0] <= FREQ_HZ) & (WEAK_SPEAKER_REFERENCE_HZ[1] >= FREQ_HZ)
    if (impulse_hit & failing).any():
        cause = "sudden_sounds"
    elif np.median(power_db[mid]) - np.median(power_db[failing]) >= WEAK_SPEAKER_DB:
        cause = "weak_speaker"
    else:
        cause = "steady_noise"
    failing_hz = FREQ_HZ[failing]
    detail = {
        "median_snr_db": round(float(np.median(snr_db[band])), 1),
        "cause": cause,
        "ranges_hz": [[round(float(failing_hz.min()), 1), round(float(failing_hz.max()), 1)]],
    }
    return Issue("too_noisy", "info" if cause == "weak_speaker" else "repeat", channel, detail)


def _impulse_mask(
    segs: FloatArray, noise: FloatArray, spec: ScheduleSpec, channel: str, issues: list[Issue]
) -> tuple[npt.NDArray[np.bool_], npt.NDArray[np.bool_]]:
    """
    Return per repeat and frequency whether that sweep is free of a sudden sound such as a cough.

    Also returns per frequency whether impulse noise hit any repeat.
    """
    mask = np.ones((len(segs), len(FREQ_HZ)), dtype=bool)
    if len(segs) < 3:
        return mask, np.zeros(len(FREQ_HZ), dtype=bool)
    for k, k_spans in _detect_impulses(segs, noise, spec.fs).items():
        mask[k] = ~_swept_during(k_spans, spec)
    if not mask.all():
        masked = FREQ_HZ[~mask.all(axis=0)]
        detail = {
            "repeats": [k for k in range(len(segs)) if not mask[k].all()],
            "ranges_hz": [[round(float(masked.min()), 1), round(float(masked.max()), 1)]],
        }
        # the per-frequency SNR lowers the confidence where too few clean repeats are left
        issues.append(Issue("impulse_noise", "info", channel, detail))
    hit = mask.sum(axis=0) < len(mask)
    # a frequency every repeat was hit at keeps them all, its SNR then shows the noise
    mask[:, ~mask.any(axis=0)] = True
    return mask, hit


def _swept_during(
    spans: Sequence[tuple[float, float, float | None]], spec: ScheduleSpec
) -> npt.NDArray[np.bool_]:
    """
    Return per frequency whether the sweep played it during `spans`, so a sound then spoils it.

    :param spans: Start and end in s from the segment start, and the octave band the sound was
        found in, or None for any band.
    :param spec: The schedule's sweep.
    """
    win_s = np.clip(FDW_CYCLES / FREQ_HZ, FDW_MIN_S, FDW_MAX_S)
    t_sweep = sweep_time(spec, FREQ_HZ) + PRE_S
    hit = np.zeros(len(FREQ_HZ), dtype=bool)
    for t0, t1, band_hz in spans:
        in_band = (
            (band_hz / np.sqrt(2) <= FREQ_HZ) & (band_hz * np.sqrt(2) >= FREQ_HZ)
            if band_hz
            else True
        )
        hit |= (
            (t_sweep >= t0 - win_s - IMPULSE_MASK_GUARD_S)
            & (t_sweep <= t1 + IMPULSE_MASK_GUARD_S)
            & in_band
        )
    return hit


def _quiet_impulses(
    seg: FloatArray, full: FloatArray, noise: FloatArray, fs: int
) -> list[tuple[float, float, None]]:
    """Return the spans in s from the segment start where `seg` holds a sound `full` does not."""
    spans: list[tuple[float, float, None]] = []
    for fc in IMPULSE_BANDS_HZ:
        hop = max(int(0.01 * fs), int(3 / fc * fs))
        res = _band_energy(seg - full, fc, hop, fs)
        floor = float(np.median(res))
        if len(noise) > 2 * hop:
            floor = max(floor, float(np.mean(_band_energy(noise, fc, hop, fs))))
        thr = np.maximum(
            IMPULSE_NOISE_FACTOR * floor, QUIET_IMPULSE_FACTOR * _band_energy(full, fc, hop, fs)
        )
        spans += [
            (fr * hop / fs - IMPULSE_GUARD_S, (fr + 1) * hop / fs + IMPULSE_GUARD_S, None)
            for fr in np.flatnonzero(res > thr)
        ]
    return spans


def _first_peak(env: FloatArray, lo: int, i_max: int) -> int:
    """Return the first local maximum in `env[lo:i_max+1]` within 6 dB of `env[i_max]`."""
    for i in range(lo, i_max + 1):
        if (
            env[i] >= FIRST_PEAK_RATIO * env[i_max]
            and env[i] >= env[i - 1]
            and env[i] >= env[min(i + 1, len(env) - 1)]
        ):
            return i
    return i_max


def _env_peak(env: FloatArray, i: int) -> float:
    lo = max(i - 32, 0)
    seg = env[lo : i + 32]
    up = np.abs(sig.resample(seg, len(seg) * UPSAMPLE))
    # A reflection as strong as the direct sound may lie within the window, so stay near `i`.
    c = (i - lo) * UPSAMPLE
    a, b = (
        max(c - PEAK_REFINE_SAMPLES * UPSAMPLE, 1),
        min(c + PEAK_REFINE_SAMPLES * UPSAMPLE, len(up) - 2),
    )
    j = a + int(np.argmax(up[a : b + 1]))
    y0, y1, y2 = np.log(up[j - 1 : j + 2] + 1e-30)
    den = y0 - 2 * y1 + y2
    frac = 0.5 * (y0 - y2) / den if den != 0 else 0.0
    return lo + (j + frac) / UPSAMPLE


def _detect_markers(
    rec: FloatArray,
    schedule: Schedule,
    search_s: float = MARKER_SEARCH_S,
    env: FloatArray | None = None,
) -> list[_MarkerHit]:
    """
    Find every marker: coarse lag from all markers together, then per-marker fine timing.

    :param env: The envelope of `rec` matched to the marker, computed here when None.
    """
    spec = schedule.spec
    fs = spec.fs
    marker = make_marker(spec)
    markers = [
        (e.channel, round(e.start_s * fs))
        for e in schedule.events
        if e.kind in ("marker", "end_marker")
    ]
    if env is None:
        env = matched_envelope(rec, marker)
    last_n = markers[-1][1]
    pool = maximum_filter1d(env, 2 * int(MAX_DRIFT_PPM * 1e-6 * last_n) + 1)
    train = np.zeros(int(MAX_LATENCY_S * fs) + 1)
    for _, n0 in markers:
        part = pool[n0 : n0 + len(train)]
        train[: len(part)] += part
    # Pooling widens every peak into a plateau, so take its middle.
    plateau = np.flatnonzero(train >= train.max() * (1 - 1e-9))
    coarse = int((plateau[0] + plateau[-1]) // 2)
    sos = sig.butter(4, [MARKER_F1 * 0.8, MARKER_F2 * 1.2], "bandpass", fs=fs, output="sos")
    pre, post = int(0.01 * fs), len(marker) + int(0.06 * fs)
    pad = 256
    refs: dict[str, tuple[FloatArray, float, int]] = {}
    hits = []
    for channel, n0 in markers:
        pred = n0 + coarse
        tol = int(search_s * fs + MAX_DRIFT_PPM * 1e-6 * n0)
        lo, hi = max(pred - tol, pre + pad + 1), min(pred + tol, len(env) - post - pad - 2)
        if hi <= lo:
            hits.append(_MarkerHit(channel, n0, float(pred), 0.0))
            continue
        win = env[lo:hi]
        i_max = int(np.argmax(win))
        i = lo + _first_peak(win, 1, i_max) if i_max >= 1 else lo + i_max
        pnr_db = float(20 * np.log10((win[i_max] + 1e-30) / (np.median(win) + 1e-30)))
        seg = sig.sosfiltfilt(sos, rec[i - pre - pad : i + post + pad])[pad:-pad]
        if channel not in refs:
            arrival = _env_peak(env, i)
            refs[channel] = (seg, arrival, i)
            hits.append(_MarkerHit(channel, n0, arrival, pnr_db))
            continue
        ref_seg, ref_arrival, ref_i = refs[channel]
        lag = _xc_peak(sig.correlate(seg, ref_seg, mode="full")) - (len(ref_seg) - 1)
        hits.append(_MarkerHit(channel, n0, ref_arrival + (i - ref_i) + lag, pnr_db))
    return hits


def _xc_peak(xc: FloatArray) -> float:
    """Return the fractional index where two signals line up best, their cross-correlation peak."""
    k = int(np.argmax(xc))
    lo_k = max(k - 16, 0)
    up = sig.resample(xc[lo_k : k + 17], (k + 17 - lo_k) * UPSAMPLE)
    j = int(np.clip(np.argmax(up), 1, len(up) - 2))
    y0, y1, y2 = up[j - 1 : j + 2]
    den = y0 - 2 * y1 + y2
    frac = 0.5 * (y0 - y2) / den if den != 0 else 0.0
    return float(lo_k + (j + frac) / UPSAMPLE)


def _direct_lags(irs: FloatArray, fs: int, limit: int) -> FloatArray:
    """
    Return how many samples later each IR's direct sound arrives than the first IR's.

    :param irs: Impulse responses on one time base.
    :param fs: Sample rate.
    :param limit: The first IR's direct sound comes before this sample.
    """
    sos = sig.butter(4, ONSET_BAND_HZ, "bandpass", fs=fs, output="sos")
    band = sig.sosfiltfilt(sos, irs, axis=1)
    center = direct_center(irs[0], limit, fs)
    lo, hi = center - int(ALIGN_WINDOW_S * fs), center + int(ALIGN_WINDOW_S * fs)
    reach = int(ALIGN_MAX_S * fs)
    template = band[0, lo:hi] * sig.windows.tukey(hi - lo, ALIGN_TAPER)
    return np.array(
        [
            _xc_peak(sig.correlate(b[lo - reach : hi + reach], template, mode="valid")) - reach
            for b in band
        ]
    )


def _heard_channels(hits: list[_MarkerHit], spec: ScheduleSpec, issues: list[Issue]) -> list[str]:
    heard = []
    for channel in spec.channels:
        pnr = [h.pnr_db for h in hits if h.channel == channel]
        if np.median(pnr) >= MARKER_PNR_MIN_DB:
            heard.append(channel)
        else:
            issues.append(
                Issue(
                    "speaker_not_heard",
                    "refuse",
                    channel,
                    {"marker_pnr_db": round(float(np.median(pnr)), 1)},
                )
            )
    return heard


def _fit_clock(
    hits: list[_MarkerHit], channels: list[str], fs: int, hinge: bool = True
) -> _ClockFit:
    """
    Fit how fast the phone's clock runs and each speaker's delay to the marker arrivals.

    Least squares `arrival = offset[channel] + slope * scheduled`, dropping outliers.

    A clock that changes its rate once mid-run gets a second slope from `break_n` on, unless
    `hinge` is False.
    """
    rows = np.array(
        [[1.0 if h.channel == ch else 0.0 for ch in channels] + [h.sched_n] for h in hits]
    )
    y = np.array([h.arrival for h in hits])
    keep = np.ones(len(hits), dtype=bool)
    coef, *_ = np.linalg.lstsq(rows, y, rcond=None)
    res = y - rows @ coef
    for _ in range(3):
        mad = 1.4826 * np.median(np.abs(res[keep] - np.median(res[keep])))
        new_keep = np.abs(res) <= max(CLOCK_MAD_FACTOR * mad, CLOCK_RESIDUAL_MAX_S * fs)
        if np.array_equal(new_keep, keep) or new_keep.sum() < len(channels) + 1:
            break
        keep = new_keep
        coef, *_ = np.linalg.lstsq(rows[keep], y[keep], rcond=None)
        res = y - rows @ coef
    fit = _ClockFit(
        offsets={ch: float(coef[i]) for i, ch in enumerate(channels)},
        slope=float(coef[-1]),
        residual_max_s=float(np.max(np.abs(res)) / fs),
    )
    if not hinge or fit.residual_max_s <= CLOCK_RESIDUAL_MAX_S:
        return fit
    sched = np.sort(rows[:, -1])
    if sched[1] >= sched[-2]:
        # Three markers leave no room for a rate change between them.
        return fit
    grid = HINGE_GRID_S * fs
    residual, break_n, coef = _best_hinge(rows, y, np.arange(sched[1], sched[-2], grid))
    residual, break_n, coef = _best_hinge(
        rows, y, np.arange(break_n - grid, break_n + grid, grid / HINGE_REFINE)
    )
    if (
        residual / fs > fit.residual_max_s / HINGE_RESIDUAL_FACTOR
        or abs(coef[-1]) < HINGE_MIN_PPM * 1e-6
        or not _hinge_holds(rows, y, break_n, coef[-1])
    ):
        return fit
    return _ClockFit(
        offsets={ch: float(coef[i]) for i, ch in enumerate(channels)},
        slope=float(coef[-2]),
        residual_max_s=residual / fs,
        break_n=break_n,
        slope_after=float(coef[-2] + coef[-1]),
    )


def _best_hinge(
    rows: FloatArray, y: FloatArray, breaks: npt.ArrayLike
) -> tuple[float, float, FloatArray]:
    """Return the largest residual, breakpoint and coefficients of the best two-slope fit."""
    best: tuple[float, float, FloatArray] | None = None
    for break_n in np.asarray(breaks, dtype=np.float64):
        hinged = np.column_stack([rows, np.maximum(rows[:, -1] - break_n, 0.0)])
        coef, *_ = np.linalg.lstsq(hinged, y, rcond=None)
        residual = float(np.max(np.abs(y - hinged @ coef)))
        if best is None or residual < best[0]:
            best = (residual, float(break_n), coef)
    assert best is not None
    return best


def _hinge_holds(rows: FloatArray, y: FloatArray, break_n: float, change: float) -> bool:
    """Return whether the slope change at `break_n` survives leaving out any one hit."""
    hinged = np.column_stack([rows, np.maximum(rows[:, -1] - break_n, 0.0)])
    # A lone late marker bends the two-slope fit only while that marker is part of it.
    for k in range(len(y)):
        rest = np.arange(len(y)) != k
        if np.linalg.matrix_rank(hinged[rest]) < hinged.shape[1]:
            return False
        coef, *_ = np.linalg.lstsq(hinged[rest], y[rest], rcond=None)
        if coef[-1] * np.sign(change) < HINGE_MIN_PPM * 1e-6:
            return False
    return True


def _check_clipping(
    rec: FloatArray, schedule: Schedule, clock: _ClockFit, heard: list[str], issues: list[Issue]
) -> None:
    fs = schedule.spec.fs
    n_sweep = int(sweep_duration(schedule.spec) * fs)
    for event in schedule.events:
        if event.kind != "sweep" or event.channel not in heard:
            continue
        start = int(clock.offsets[event.channel] + clock.slope * event.start_s * fs)
        if np.max(np.abs(rec[max(start, 0) : start + n_sweep]), initial=0.0) >= CLIP_LEVEL:
            issues.append(Issue("clipping", "repeat", event.channel, {"repeat": event.repeat}))
            return


def _band_energy(x: FloatArray, fc: float, hop: int, fs: int) -> FloatArray:
    return _frame_energy(_octave_band(x, fc, fs), hop)


def _octave_band(x: FloatArray, fc: float, fs: int) -> FloatArray:
    """Return `x` filtered to the octave band around `fc`, along its last axis."""
    band: FloatArray = sig.sosfiltfilt(_octave_sos(fc, fs), x, axis=-1)
    return band


@functools.cache
def _octave_sos(fc: float, fs: int) -> FloatArray:
    sos: FloatArray = sig.butter(
        3, [fc / np.sqrt(2), min(fc * np.sqrt(2), 0.48 * fs)], "bandpass", fs=fs, output="sos"
    )
    return sos


def _frame_energy(y: FloatArray, hop: int) -> FloatArray:
    """Return the mean square of `y` per frame of `hop` samples, along its last axis."""
    n_frames = y.shape[-1] // hop
    framed = y[..., : n_frames * hop].reshape(*y.shape[:-1], n_frames, hop)
    energy: FloatArray = (framed**2).mean(axis=-1)
    return energy


def _detect_impulses(
    segs: FloatArray, noise: FloatArray, fs: int
) -> dict[int, list[tuple[float, float, float]]]:
    """
    Return per repeat the spans where only that repeat has energy, such as a cough in one sweep.

    Each span is its start and end in s from the segment start and the octave band it was found in.

    The noise floor is the lead silence or the typical residual between repeats, whichever is
    higher, since a capture may gate silence. A residual that follows the signal in every
    repeat is a gain wobble, so the signal threshold rises with the typical residual share.
    """
    k_rep = len(segs)
    flags: dict[tuple[int, int], list[tuple[float, float]]] = {}
    for fc in IMPULSE_BANDS_HZ:
        hop = max(int(0.01 * fs), int(3 / fc * fs))
        floor = (
            np.mean(_band_energy(noise, fc, hop, fs)) * (1 + 1 / (k_rep - 1))
            if len(noise) > 2 * hop
            else 0.0
        )
        # The band filter is linear, so each repeat is filtered once.
        filtered = _octave_band(segs, fc, fs)
        mean_sig = _frame_energy(np.mean(filtered, axis=0), hop)
        others = (np.sum(filtered, axis=0) - filtered) / (k_rep - 1)
        res = _frame_energy(filtered - others, hop)
        floor = max(floor, float(np.median(res)))
        loud = mean_sig > IMPULSE_NOISE_FACTOR * floor
        share = float(np.median(res[:, loud] / mean_sig[loud])) if loud.any() else 0.0
        thr = np.maximum(
            IMPULSE_NOISE_FACTOR * floor,
            max(IMPULSE_SIGNAL_FACTOR, IMPULSE_WOBBLE_FACTOR * share) * mean_sig,
        )
        for fr in np.nonzero((res > thr).any(axis=0))[0]:
            col = res[:, fr]
            k = int(np.argmax(col))
            if col[k] > IMPULSE_DOMINANCE * np.sort(col)[-2]:
                flags.setdefault((k, fc), []).append((fr * hop / fs, (fr + 1) * hop / fs))
    spans: dict[int, list[tuple[float, float, float]]] = {}
    for (k, band), intervals in flags.items():
        intervals.sort()
        merged = [list(intervals[0])]
        for t0, t1 in intervals[1:]:
            if t0 <= merged[-1][1] + IMPULSE_MERGE_S:
                merged[-1][1] = max(merged[-1][1], t1)
            else:
                merged.append([t0, t1])
        spans.setdefault(k, []).extend(
            (t0 - IMPULSE_GUARD_S, t1 + IMPULSE_GUARD_S, band) for t0, t1 in merged
        )
    return spans


def _sweeps_to_skip(
    schedule: Schedule,
    hits: list[_MarkerHit],
    drops: list[tuple[int, int]],
    unplaced: list[tuple[_MarkerHit, _MarkerHit]],
) -> set[tuple[str, int]]:
    """Return the channel and repeat of each sweep that repaired drops leave unfit to measure by."""
    fs = schedule.spec.fs
    sweeps = [e for e in schedule.events if e.kind == "sweep"]
    skipped = {
        (e.channel, e.repeat)
        for e in sweeps
        for before, after in unplaced
        if before.sched_n <= round(e.start_s * fs) < after.sched_n
    }
    last_full_n = max(round(e.start_s * fs) for e in sweeps if e.repeat >= 0)
    last_full = max((h.arrival for h in hits if h.sched_n <= last_full_n), default=0.0)
    if any(at > last_full for at, _ in drops):
        # a phone taken away ahead of the quieter sweeps looks like a drop there
        skipped |= {(e.channel, e.repeat) for e in sweeps if e.repeat < 0}
    return skipped


def _repair_drops(
    rec: FloatArray, schedule: Schedule, env: FloatArray
) -> tuple[FloatArray, list[tuple[int, int]], list[tuple[_MarkerHit, _MarkerHit]]]:
    """
    Put back the audio a capture dropped, as silence.

    Markers are searched wide enough to follow the shifts. A step in the marker timing that a
    clock drift cannot explain is a drop, sized by a clock fit with one step per drop and placed
    by the phase of the pilot tone playing at the time, or just before the next marker when no
    pilot can place it. Returns the repaired recording, each drop as (sample, length), and the
    marker pairs that enclose a drop the pilots could not place. `env` is the envelope of `rec`
    matched to the marker.
    """
    spec = schedule.spec
    fs = spec.fs
    markers = [
        h
        for h in _detect_markers(rec, schedule, DROP_SEARCH_S, env)
        if h.pnr_db >= MARKER_PNR_MIN_DB
    ]
    hits = sorted(markers, key=lambda h: h.sched_n)
    groups = sorted({h.channel for h in hits})
    if len(hits) < len(groups) + 2:
        return rec, [], []
    rates = [
        (b.arrival - a.arrival) / (b.sched_n - a.sched_n) - 1
        for group in groups
        for a, b in itertools.pairwise(h for h in hits if h.channel == group)
    ]
    steady = [r for r in rates if abs(r) <= MAX_DRIFT_PPM * 1e-6]
    slope = 1 + float(np.median(steady)) if steady else 1.0
    offsets = np.array([[1.0 if h.channel == g else 0.0 for g in groups] for h in hits])
    sched = np.array([float(h.sched_n) for h in hits])
    y = np.array([h.arrival for h in hits])

    def fit(chosen: list[int], free_slope: bool) -> tuple[FloatArray, FloatArray] | None:
        rows = np.column_stack(
            [offsets, *([sched] if free_slope else [])] + [np.arange(len(hits)) > j for j in chosen]
        )
        target = y if free_slope else y - slope * sched
        if np.linalg.matrix_rank(rows) < rows.shape[1]:
            return None
        coef, *_ = np.linalg.lstsq(rows, target, rcond=None)
        return coef, target - rows @ coef

    steps: list[int] = []
    fitted = fit(steps, False)
    assert fitted is not None
    _, res = fitted
    while np.max(np.abs(res)) > DROP_MIN_S * fs / 2 and len(steps) < DROP_MAX_COUNT:
        trials = [
            (trial, j)
            for j in range(len(hits) - 1)
            if j not in steps and (trial := fit([*steps, j], False)) is not None
        ]
        if not trials:
            break
        (_, res), best = min(trials, key=lambda t: float(np.sum(t[0][1] ** 2)))
        steps.append(best)
    if not steps or (fitted := fit(steps, True)) is None:
        return rec, [], []
    coef, _ = fitted
    drops: list[tuple[int, int]] = []
    unplaced: list[tuple[_MarkerHit, _MarkerHit]] = []
    for j, size in zip(steps, coef[len(groups) + 1 :], strict=True):
        n_drop = -round(size)
        if abs(n_drop) < DROP_MIN_S * fs:
            continue
        at = _locate_drop(rec, schedule, hits[j], hits[j + 1], n_drop, slope)
        if at is None:
            # a repeated stretch is cut from there on, so it has to end before the marker too
            at = int(hits[j + 1].arrival) - int(DROP_FALLBACK_BEFORE_MARKER_S * fs)
            at += min(n_drop, 0)
            unplaced.append((hits[j], hits[j + 1]))
        drops.append((at, n_drop))
    drops.sort()
    out = rec
    for at, n_drop in reversed(drops):
        if n_drop > 0:
            out = np.concatenate([out[:at], np.zeros(n_drop), out[at:]])
        else:
            out = np.concatenate([out[:at], out[at - n_drop :]])
    return out, drops, unplaced


def _locate_drop(
    rec: FloatArray,
    schedule: Schedule,
    before: _MarkerHit,
    after: _MarkerHit,
    n_drop: int,
    slope: float,
) -> int | None:
    """
    Return the recording sample between two marker hits where `n_drop` samples went missing.

    Every pilot tone playing in between steps its phase by its frequency times the drop. The
    sample where undoing that step makes the pilots most coherent is the drop, when undoing it
    gains enough coherence to stand out from noise. `slope` is the recording's clock rate
    against the schedule, which detunes the pilots.
    """
    fs = schedule.spec.fs
    offset = before.arrival - before.sched_n
    t0, t1 = before.sched_n / fs, after.sched_n / fs
    hop = int(DROP_LOCATE_HOP_S * fs)
    grid = np.arange(int(offset + t0 * fs), int(offset + t1 * fs), hop)
    sos = sig.butter(4, DROP_LOCATE_LOWPASS_HZ, "low", fs=fs, output="sos")
    coherence = np.zeros(len(grid))
    reachable = np.zeros(len(grid))
    for p in schedule.pilots:
        on = max(p.start_s + DROP_LOCATE_SETTLE_S[0], t0)
        off = min(p.end_s - DROP_LOCATE_SETTLE_S[1], t1)
        lo, hi = int(offset + on * fs), int(offset + off * fs)
        if hi - lo < 2 * DROP_LOCATE_EDGE * hop or lo < 0 or hi > len(rec):
            continue
        n = np.arange(lo, hi)
        freq = p.freq_hz / slope
        z = sig.sosfiltfilt(sos, rec[lo:hi] * np.exp(-2j * np.pi * freq * n / fs))[::hop]
        step = np.exp(-2j * np.pi * freq * n_drop / fs)
        cum = np.concatenate([[0.0], np.cumsum(z)])
        cum_abs = np.concatenate([[0.0], np.cumsum(np.abs(z))])
        # Index of the first phasor at or after each grid sample.
        k = np.clip(np.searchsorted(n[::hop], grid), 0, len(z))
        inside = (k >= DROP_LOCATE_EDGE) & (k <= len(z) - DROP_LOCATE_EDGE)
        gain = np.abs(cum[k] + step * (cum[-1] - cum[k])) - np.abs(cum[-1])
        coherence += np.where(inside, gain, 0.0)
        reachable += np.where(inside, 2 * np.minimum(cum_abs[k], cum_abs[-1] - cum_abs[k]), 0.0)
    if not reachable.any():
        return None
    ratio = coherence / np.maximum(reachable, DROP_LOCATE_MIN_SIDE * reachable.max())
    j = int(np.argmax(ratio))
    return int(grid[j]) if ratio[j] > DROP_LOCATE_MIN_GAIN else None
