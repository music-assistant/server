"""Capture checks: quiet check, level step self-test, and the pilot-tone gain gates."""

from __future__ import annotations

import itertools
import math
from functools import partial

import numpy as np
import numpy.typing as npt
import scipy.fft
import scipy.signal as sig
import scipy.stats
from scipy.fft import next_fast_len
from scipy.ndimage import uniform_filter1d

from .models import (
    FFT_WORKERS,
    FloatArray,
    Issue,
    LevelHint,
    LevelStepCheck,
    LiveLevel,
    PilotGate,
    QuietCheck,
    Schedule,
)
from .stimulus import (
    DEFAULT_PILOT_FREQS,
    LEAD_SILENCE_S,
    LEVEL_STEP_S,
    LEVEL_STEPS_DB,
    PILOT_RAMP_S,
    make_marker,
    sweep_duration,
)

OCTAVE_BANDS_HZ = (63, 125, 250, 500, 1000, 2000, 4000, 8000)

PILOT_LOWPASS_HZ = 20.0
# The lock-ins are traced at this rate, wide enough for all the low-pass lets through.
PILOT_TRACE_HZ = 1000
PILOT_SETTLE_S = 0.25
PILOT_LOW_SETTLE_S = 0.5
PILOT_LOW_HZ = 1000.0
PILOT_STITCH_S = 0.15
PILOT_FIRST_SETTLE_S = 0.05
PILOT_END_GUARD_S = 0.05
PILOT_TAIL_S = 0.3
PILOT_DECAY_S = 1.0
PILOT_RATIO_MAX_DB = 0.8
PILOT_STITCH_MAX_DB = 0.3
PILOT_PREROLL_MIN_DB = -1.0
PILOT_SPAN_COMPENSATED_DB = 2.0
# 5th to 95th percentile span of a Gaussian level trace, in standard deviations.
PILOT_SPAN_NOISE_SIGMAS = 3.29
PILOT_MOVEMENT_MAX_DB = 0.5
PILOT_DUCK_REF_S = 0.1
PILOT_DUCK_SKIP_S = 0.3
PILOT_DUCK_SPEAKER_MIN_DB = 2.0
PILOT_DUCK_PHONE_MAX_DB = 1.0
# A moving phone changes the drop of every speaker, by up to 1.5 dB more in the first one
# (simulated). A deep drop this much deeper than the others' is still the speaker's own.
PILOT_DUCK_MOVING_MIN_DB = 6.0
PILOT_DUCK_MOVING_MARGIN_DB = 3.0
PILOT_SMOOTH_S = 0.25
PILOT_RATE_WINDOW_S = 0.2
PILOT_RATE_SPREAD_MAX_PPM = 400.0
# Share of the lock-in noise variance left after the PILOT_SMOOTH_S average, 1 / (2 B T).
PILOT_SMOOTH_NOISE_SHARE = 1 / (2 * PILOT_LOWPASS_HZ * PILOT_SMOOTH_S)
# Two-sided chance that noise alone moves one direction's mean stitch drift past its bound.
PILOT_DRIFT_FALSE_ALARM = 0.01
PILOT_MIN_SNR_DB = 12.0
PILOT_NOISE_OFFSET_HZ = 40.0
PILOT_SNR_FLOOR = 1e-3
# Variance in dB squared of a tone's level at a power SNR of 1, scaled by 1/SNR: (20/ln 10)^2 / 2.
LEVEL_VAR_PER_INVERSE_SNR = 37.7
# Seconds before the end of the lead silence, so the room has settled on the first pilot.
PREROLL_EARLY_S = (0.9, 0.55)
PREROLL_LATE_S = (0.4, 0.1)
PREROLL_PILOT_HZ = 15.0
PREROLL_NOISE_RISE_MAX_DB = 3.0
PREROLL_NOISE_HZ = (60.0, 400.0)
SWEEP_GATE_SKIP_S = 0.1

QUIET_FRAME_S = 0.05
# The phone hears the tap that starts the check at the start of the recording.
QUIET_SKIP_S = 0.4
QUIET_MIN_S = 0.5
QUIET_SILENCE_DBFS = -120.0
QUIET_TRANSIENT_DB = 20.0
# Loud frames in one run no longer than this are one sudden sound, like a knock.
QUIET_SUDDEN_MAX_S = 0.5

STEP_SETTLE_S = 0.3
STEP_END_GUARD_S = 0.1
STEP_HALF_S = 0.5
STEP_BAND_HZ = (100.0, 8000.0)
STEP_ERROR_MAX_DB = 3.0
STEP_SETTLE_MAX_DB = 1.5
STEP_HYSTERESIS_MAX_DB = 1.5
STEP_SHAPE_MIN_SNR_DB = 10.0
STEP_SHAPE_MIN_BANDS = 3
STEP_SHAPE_MAX_DB = 2.0
# Power factor by which the room noise during a step may differ from the lead silence.
STEP_NOISE_FACTOR = 2.0
LOUDEST_STEP = LEVEL_STEPS_DB.index(0.0)
TARGET_SNR_DB = 30.0
# A capture path that gates silence to zero reads as an endless SNR.
SWEEP_OFFSET_MIN_DB = -20.0
NOISY_ROOM_SNR_DB = 20.0
# SNR the long sweeps reach above the pink noise's, 10th percentile of real spots.
LONG_SWEEP_SNR_GAIN_DB = {63: 17.9, 125: 12.6}
SNR_BANDS_HZ = (125, 250, 500, 1000, 2000, 4000)
HEADROOM_DBFS = -1.0
SWEEP_PEAK_OVER_RMS_DB = 12.0
PILOT_PICK_SPAN = 0.04
WELCH_SEG = 8192
# the live level step calls the noise loud enough from this SNR in its worst octave
LIVE_LEVEL_GOOD_SNR_DB = 20.0
LIVE_LEVEL_HEARD_SNR_DB = 6.0
LIVE_LEVEL_LOUD_PEAK_DBFS = -3.0
# The long sweeps reach the bass with far more SNR than the noise, see LONG_SWEEP_SNR_GAIN_DB.
LIVE_LEVEL_BANDS_HZ = (250, 500, 1000, 2000, 4000)
# Octaves more than this under the loudest one are ones the speaker barely plays, like a small speaker's bass.
LIVE_LEVEL_RANGE_DB = 20.0
CLIP_LEVEL = 0.99
MARKER_PNR_MIN_DB = 20.0
MAX_LATENCY_S = 12.0


def quiet_check(recording: npt.ArrayLike, fs: int) -> QuietCheck:
    """
    Measure the background noise in a recording of silence.

    The noise levels are those of the median 50 ms frame, so a short sound does not raise them.
    `transient_db` is the loudest frame over the median frame. A large value means someone
    talked or something knocked during the check: one run of loud frames up to
    `QUIET_SUDDEN_MAX_S` long is a sudden sound, more is noise. The first `QUIET_SKIP_S` are left
    out.
    """
    x = np.asarray(recording, dtype=np.float64).reshape(-1)[int(QUIET_SKIP_S * fs) :]
    if (issue := unusable_recording(x, int(QUIET_MIN_S * fs))) is not None:
        return QuietCheck(
            0.0, 0.0, dict.fromkeys(map(str, OCTAVE_BANDS_HZ), 0.0), False, 0.0, [issue]
        )
    # an offset of the microphone input is no noise
    x = x - x.mean()
    rms = float(np.sqrt(np.mean(x**2)))
    frame = int(QUIET_FRAME_S * fs)
    n_frames = len(x) // frame
    energy = np.mean(x[: n_frames * frame].reshape(n_frames, frame) ** 2, axis=1)
    median = float(np.median(energy))
    transient_db = float(10 * np.log10((energy.max() + 1e-30) / (median + 1e-30)))
    issues = []
    if transient_db > QUIET_TRANSIENT_DB:
        loud = np.flatnonzero(energy > median * 10 ** (QUIET_TRANSIENT_DB / 10))
        one_run = loud[-1] - loud[0] + 1 == len(loud)
        sudden = one_run and len(loud) * QUIET_FRAME_S <= QUIET_SUDDEN_MAX_S
        detail = {"transient_db": round(transient_db, 1)}
        issues.append(Issue("sudden_sound" if sudden else "too_noisy", "info", detail=detail))
    return QuietCheck(
        noise_dbfs=_db(median),
        peak_dbfs=_db(float(np.max(np.abs(x))) ** 2),
        band_dbfs={
            str(fc): v for fc, v in zip(OCTAVE_BANDS_HZ, _typical_band_levels(x, fs), strict=True)
        },
        digital_silence=_db(rms**2) < QUIET_SILENCE_DBFS,
        transient_db=transient_db,
        issues=issues,
    )


def level_step_check(  # noqa: PLR0915
    recording: npt.ArrayLike, fs: int, schedule: Schedule
) -> LevelStepCheck:
    """
    Check that the phone records quieter sound as quieter, from a recording of `build_level_step`.

    Checks that recorded levels follow the played steps (a phone gain control flattens them or
    drifts within a step), measures SNR per octave, advises the sweep level and picks the pilot
    frequencies at local maxima of the response. A step is judged only by how far it misses the
    played level beyond what an uncertain room noise explains, and the self-test stays unchecked
    when every quieter step is buried in that uncertainty. An expander gates the silence too, so
    the level advice then ignores the SNR it measured against it. A step whose octave band levels
    change by a different amount than its broadband level reports `level_dependent`, since
    something in the chain shapes the sound by level.
    """
    spec = schedule.spec
    x = np.asarray(recording, dtype=np.float64).reshape(-1)
    if (issue := unusable_recording(x, round(len(schedule.audio) * fs / spec.fs))) is not None:
        return _unjudged_level_step(schedule, issue)
    if fs != spec.fs:
        x = sig.resample_poly(x, spec.fs, fs)
    fs = spec.fs
    issues: list[Issue] = []
    marker_event = next(e for e in schedule.events if e.kind == "marker")
    marker = make_marker(spec)
    search = x[: int((MAX_LATENCY_S + marker_event.start_s + 1.0) * fs)]
    env = matched_envelope(search, marker)
    arrival = int(np.argmax(env))
    pnr_db = _db(env[arrival] ** 2) - _db(float(np.median(env)) ** 2)
    heard = pnr_db >= MARKER_PNR_MIN_DB
    if not heard:
        issues.append(
            Issue("speaker_not_heard", "refuse", detail={"marker_pnr_db": round(pnr_db, 1)})
        )
    offset = arrival - round(marker_event.start_s * fs) if heard else 0
    noise = x[max(offset + int(0.1 * fs), 0) : max(offset + int((LEAD_SILENCE_S - 0.1) * fs), 0)]
    sos = sig.butter(4, STEP_BAND_HZ, "bandpass", fs=fs, output="sos")
    noise_power = float(np.mean(sig.sosfiltfilt(sos, noise) ** 2)) if len(noise) else 0.0
    steps = [e for e in schedule.events if e.kind == "noise_step"]
    last_end = offset + round((steps[-1].start_s + LEVEL_STEP_S) * fs)
    if (issue := unusable_recording(x, last_end)) is not None:
        return _unjudged_level_step(schedule, issue, offset / fs if heard else None)
    step_power, settle_db, segs = [], [], []
    for k, event in enumerate(steps):
        start = offset + round(event.start_s * fs)
        seg = x[
            start + int(STEP_SETTLE_S * fs) : start + int((LEVEL_STEP_S - STEP_END_GUARD_S) * fs)
        ]
        if np.max(np.abs(seg), initial=0.0) >= CLIP_LEVEL:
            issues.append(Issue("clipping", "repeat", detail={"step": k}))
        band = sig.sosfiltfilt(sos, seg) ** 2
        half = int(STEP_HALF_S * fs)
        step_power.append(max(float(np.mean(band)) - noise_power, 1e-30))
        settle_db.append(_db(float(np.mean(band[-half:]))) - _db(float(np.mean(band[:half]))))
        segs.append(seg)
    loud = segs[LOUDEST_STEP]
    loud_db = _db(step_power[LOUDEST_STEP])
    step_db = [_db(p) - loud_db for p in step_power]
    step_error = [m - played for m, played in zip(step_db, LEVEL_STEPS_DB, strict=True)]
    # Each step's level range, relative to the loudest, that the uncertain noise leaves open.
    lo = [_db(max(p - (STEP_NOISE_FACTOR - 1) * noise_power, 0.0)) - loud_db for p in step_power]
    hi = [_db(p + (1 - 1 / STEP_NOISE_FACTOR) * noise_power) - loud_db for p in step_power]
    settle_noise_db = [
        _db(p + STEP_NOISE_FACTOR * noise_power) - _db(p + noise_power) for p in step_power
    ]
    # An expander reads quiet steps too low, and gates the silence the SNR is measured against.
    expander = any(
        high - played < -STEP_ERROR_MAX_DB for high, played in zip(hi, LEVEL_STEPS_DB, strict=True)
    )
    gain_control = (
        expander
        or any(
            low - played > STEP_ERROR_MAX_DB for low, played in zip(lo, LEVEL_STEPS_DB, strict=True)
        )
        or any(
            abs(s) > STEP_SETTLE_MAX_DB + n for s, n in zip(settle_db, settle_noise_db, strict=True)
        )
        or any(
            max(lo[k] - hi[-1 - k], lo[-1 - k] - hi[k]) > STEP_HYSTERESIS_MAX_DB
            for k in range(LOUDEST_STEP)
        )
    )
    # A step at or below the noise uncertainty cannot show that it reads too loud.
    checked = gain_control or any(
        p > (STEP_NOISE_FACTOR - 1) * noise_power
        for k, p in enumerate(step_power)
        if k != LOUDEST_STEP
    )
    signal_bands = _band_levels(loud, fs)
    noise_bands = _band_levels(noise, fs)
    snr = {
        str(fc): s - n for fc, s, n in zip(OCTAVE_BANDS_HZ, signal_bands, noise_bands, strict=True)
    }
    step_shape = _step_shapes(segs, noise_bands, fs, issues)
    snr_min = min(snr[str(fc)] for fc in SNR_BANDS_HZ)
    loud_rms_dbfs = _db(float(np.mean(loud**2)))
    offset_db = max(
        min(
            0.0,
            HEADROOM_DBFS - SWEEP_PEAK_OVER_RMS_DB - loud_rms_dbfs,
            *([] if expander else [TARGET_SNR_DB - snr_min]),
        ),
        SWEEP_OFFSET_MIN_DB,
    )
    if not heard:
        offset_db = 0.0
    return LevelStepCheck(
        step_db=step_db,
        step_error_db=step_error,
        settle_db=settle_db,
        step_snr_db=[_db(p) - _db(noise_power) for p in step_power],
        step_shape_db=step_shape,
        gain_control_checked=checked,
        gain_control_detected=gain_control,
        snr_db=snr,
        sweep_level_offset_db=offset_db,
        sweep_level_dbfs=spec.level_dbfs + offset_db,
        noisy_room=min(snr[str(fc)] + gain for fc, gain in LONG_SWEEP_SNR_GAIN_DB.items())
        + offset_db
        < NOISY_ROOM_SNR_DB,
        pilot_freqs=_pick_pilot_freqs(loud, fs),
        issues=issues,
        marker_offset_s=offset / fs if heard else None,
    )


def live_level_check(floor: npt.ArrayLike, recording: npt.ArrayLike, fs: int) -> LiveLevel:
    """
    Judge how well the phone hears pink noise over the room's own noise.

    Returns the worst octave's SNR from 250 Hz to 4 kHz, leaving out octaves the speaker barely
    plays, the recording's level and peak in dBFS, and a hint: "not_heard" when no octave rises
    above the room noise, "too_quiet", "good" or "too_loud". The room noise is the typical level of
    `floor`, so a short sound in it does not count. A floor without room noise, empty or digitally
    silent, leaves nothing to compare with: the SNR is then 0 and the noise counts as not heard.

    :param floor: A recording of the room before the noise started.
    :param recording: A recent part of the recording while the noise plays.
    :param fs: Sample rate of both recordings.
    """
    x = np.asarray(recording, dtype=np.float64).reshape(-1)
    noise = np.asarray(floor, dtype=np.float64).reshape(-1)
    if not len(x) or unusable_recording(x, 0) or unusable_recording(noise, 0):
        return LiveLevel(0.0, "not_heard", -200.0, -200.0)
    level_dbfs = round(_db(float(np.mean(x**2))), 1)
    peak_dbfs = round(_db(float(np.max(x**2))), 1)
    too_loud = peak_dbfs > LIVE_LEVEL_LOUD_PEAK_DBFS
    bands = [
        (s, s - n)
        for fc, s, n in zip(
            OCTAVE_BANDS_HZ, _band_levels(x, fs), _typical_band_levels(noise, fs), strict=True
        )
        if fc in LIVE_LEVEL_BANDS_HZ
    ]
    # judged by the levels the noise is compared with, which an offset or one knock leaves silent
    if min(level - snr for level, snr in bands) < QUIET_SILENCE_DBFS:
        return LiveLevel(0.0, "too_loud" if too_loud else "not_heard", level_dbfs, peak_dbfs)
    snrs = [snr for _, snr in bands]
    loudest = max(level for level, _ in bands)
    snr_db = min(snr for level, snr in bands if level >= loudest - LIVE_LEVEL_RANGE_DB)
    hint: LevelHint
    if too_loud:
        hint = "too_loud"
    elif max(snrs) < LIVE_LEVEL_HEARD_SNR_DB:
        hint = "not_heard"
    elif snr_db < LIVE_LEVEL_GOOD_SNR_DB:
        hint = "too_quiet"
    else:
        hint = "good"
    return LiveLevel(round(snr_db, 1), hint, level_dbfs, peak_dbfs)


def matched_envelope(rec: FloatArray, template: FloatArray) -> FloatArray:
    """Return how strongly `template` shows in `rec` at each lag, their correlation's envelope."""
    size = next_fast_len(len(rec) + len(template) - 1, real=False)
    # Single precision rounds far below the noise floor of any recording.
    spectrum = scipy.fft.rfft(rec.astype(np.float32), size, workers=FFT_WORKERS)
    spectrum *= np.conj(scipy.fft.rfft(template.astype(np.float32), size, workers=FFT_WORKERS))
    # the analytic signal keeps the positive frequencies, doubled
    spectrum[1 : (size + 1) // 2] *= 2
    analytic = np.zeros(size, dtype=np.complex64)
    analytic[: len(spectrum)] = spectrum
    env = np.abs(scipy.fft.ifft(analytic, workers=FFT_WORKERS)[: len(rec)])
    return np.asarray(env, dtype=np.float64)


def unusable_recording(x: FloatArray, min_len: int) -> Issue | None:
    """
    Return the issue that refuses a recording with broken samples or too little audio.

    :param x: The recording.
    :param min_len: The fewest samples the caller can judge.
    """
    if not np.isfinite(x).all():
        return Issue("recording_hiccup", "repeat", detail={"samples": "not_finite"})
    if len(x) < min_len:
        return Issue("recording_hiccup", "repeat", detail={"samples": "too_few"})
    return None


def compensate_pilots(  # noqa: PLR0915
    rec: FloatArray, schedule: Schedule, offset: float, slope: float
) -> tuple[FloatArray, PilotGate, FloatArray | None]:
    """
    Remove the pilot tones, and return the capture gain they trace when the gates pass.

    The pilots play at a steady level under the sweeps, so a change in their recorded level is
    the phone changing its own gain.

    The gain, in dB per sample, is returned only when it moved by more than 2 dB beyond what
    noise explains, with the phone steady and the ducking not confined to the first speaker's own
    sweeps. Pilot frequencies under 12 dB SNR are left out of the gates. The gate stays unchecked
    when a pilot's first frequency is left out, when the high pilots show a wavering playback
    rate, or when the gain moved and any frequency is left out. The pilots are judged up to the
    level check only, the player's volume may change ahead of it.

    :param rec: Recording on the schedule's clock.
    :param schedule: The played schedule, with pilot segments.
    :param offset: Recording sample where schedule time 0 arrives.
    :param slope: Remaining clock slope of `rec` against the schedule.
    """
    fs = schedule.spec.fs
    tones = PilotTones(rec, fs, max(fs // PILOT_TRACE_HZ, 1))
    rate = fs / tones.step

    to_rec = partial(_schedule_sample, offset=offset, slope=slope, fs=fs)

    def to_trace(n: int) -> int:
        return -(-n // tones.step)

    lockins = {f: tones.lock_in(f) for f in {p.freq_hz for p in schedule.pilots}}
    clean = tones.without_pilots(
        [(p.freq_hz, to_rec(p.start_s), to_rec(p.end_s + PILOT_TAIL_S)) for p in schedule.pilots]
    )
    judged_until_s = min(
        (e.start_s - schedule.spec.level_check_gap_s for e in schedule.events if e.repeat == -2),
        default=schedule.duration_s,
    )

    sweeps: dict[str, list[tuple[int, int]]] = {}
    sweep_s = sweep_duration(schedule.spec)
    for e in schedule.events:
        if e.kind == "sweep" and e.repeat >= 0:
            sweeps.setdefault(e.channel, []).append(
                (
                    to_trace(max(to_rec(e.start_s + SWEEP_GATE_SKIP_S), 0)),
                    to_trace(max(to_rec(e.start_s + sweep_s), 0)),
                )
            )
    n_trace = to_trace(len(rec))
    sweep_mask = np.zeros(n_trace, dtype=bool)
    for on, off in itertools.chain.from_iterable(sweeps.values()):
        sweep_mask[on:off] = True
    windows = {
        pilot: [
            (f, slice(to_trace(w.start), to_trace(w.stop)))
            for f, w in _pilot_windows(
                [
                    (p.freq_hz, to_rec(p.start_s), to_rec(min(p.end_s, judged_until_s)))
                    for p in schedule.pilots
                    if p.pilot == pilot and p.start_s < judged_until_s
                ],
                len(rec),
                fs,
            )
        ]
        for pilot in ("A", "B")
    }
    snr_db = {
        f: _pilot_snr_db(
            tones, f, lockins[f], [w for ws in windows.values() for g, w in ws if g == f]
        )
        for f in lockins
    }
    usable = {f for f, v in snr_db.items() if v >= PILOT_MIN_SNR_DB}
    gate = PilotGate(
        snr_db={str(round(f, 1)): round(v, 1) for f, v in snr_db.items()},
        rate_spread_ppm=_rate_spread_ppm(
            [(f, w) for ws in windows.values() for f, w in ws if f in usable and f >= PILOT_LOW_HZ],
            lockins,
            rate,
        ),
    )
    first = {pilot: ws[0][0] for pilot, ws in windows.items()}
    if not all(f in usable for f in first.values()):
        gate.level_increase_db = PILOT_MIN_SNR_DB - min(snr_db[f] for f in first.values())
        return clean, gate, None
    if gate.rate_spread_ppm > PILOT_RATE_SPREAD_MAX_PPM:
        return clean, gate, None
    traces, covered, noise_var = {}, {}, {}
    drift = 0.0
    for pilot, ws in windows.items():
        kept = [(f, w) for f, w in ws if f in usable]
        traces[pilot], covered[pilot], noise_var[pilot], seg_drifts = _stitched_trace(
            {f: lockins[f] for f in usable}, kept, {f: snr_db[f] for f in usable}, n_trace, rate
        )
        # Hops alternate high to low and low to high. Noise averages out over hops, a processor
        # that reacts to the new tone drifts the same way at every hop.
        for group in (seg_drifts[0::2], seg_drifts[1::2]):
            if len(group) >= 2:
                # keep only the part of the mean drift that noise alone would rarely reach
                t = scipy.stats.t.ppf(1 - PILOT_DRIFT_FALSE_ALARM / 2, len(group) - 1)
                excess = abs(np.mean(group)) - t * np.std(group, ddof=1) / np.sqrt(len(group))
                drift = max(drift, float(excess))
    # A gain control moves the ratio on the sweep's time scale, noise mostly averages out.
    smooth = int(PILOT_SMOOTH_S * rate)
    smoothed = {
        pilot: uniform_filter1d(trace, smooth, mode="constant") for pilot, trace in traces.items()
    }
    ratio_var, movement_var = _ratio_parts(
        smoothed["A"] - smoothed["B"],
        covered["A"] & covered["B"],
        PILOT_SMOOTH_NOISE_SHARE * (noise_var["A"] + noise_var["B"]),
        list(sweeps.values()),
    )
    gate.checked = True
    gate.ratio_rms_db = float(np.sqrt(max(ratio_var, 0.0)))
    gate.movement_db = float(np.sqrt(max(movement_var, 0.0)))
    gate.stitch_drift_db = drift
    gate.preroll_index_db = _preroll_index(rec, schedule, to_rec(0.0), fs)
    gate.span_db = _span(smoothed["A"], noise_var["A"], sweep_mask & covered["A"])
    gate.duck_db = {ch: _ducking(smoothed["A"], segs, rate) for ch, segs in sweeps.items()}
    gate.passed = (
        gate.ratio_rms_db < PILOT_RATIO_MAX_DB
        and gate.stitch_drift_db < PILOT_STITCH_MAX_DB
        and gate.preroll_index_db > PILOT_PREROLL_MIN_DB
    )
    gate.unsteady = gate.movement_db > PILOT_MOVEMENT_MAX_DB
    gate.speaker_limiter = _speaker_side(gate.duck_db, schedule.spec.channels, gate.unsteady)
    if (
        not gate.passed
        or gate.unsteady
        or gate.speaker_limiter
        or gate.span_db <= PILOT_SPAN_COMPENSATED_DB
    ):
        return clean, gate, None
    if usable != set(lockins):
        # The gain moved, but a pilot too weak to follow it leaves gaps the trace cannot fill.
        gate.checked = False
        gate.level_increase_db = PILOT_MIN_SNR_DB - min(snr_db.values())
        return clean, gate, None
    gate.compensated = True
    gain_db = traces["A"] - np.median(traces["A"][sweep_mask])
    return clean, gate, np.interp(np.arange(len(rec)), np.arange(n_trace) * tones.step, gain_db)


def faded_before_sweeps_only(gate: PilotGate) -> bool:
    """Return True when the fade in the lead silence is the only gain control check that failed."""
    return (
        gate.preroll_index_db <= PILOT_PREROLL_MIN_DB
        and gate.ratio_rms_db < PILOT_RATIO_MAX_DB
        and gate.stitch_drift_db < PILOT_STITCH_MAX_DB
    )


def without_pilot_response(
    rec: FloatArray, schedule: Schedule, offset: float, slope: float, response: FloatArray
) -> FloatArray:
    """
    Remove the pilot tones, the low ones together with the ringing they start in the room.

    A low pilot is taken out as played through `response`, with the gain and phase the
    recording gives it once the room's own decay around it is over, so that decay stays. The
    high pilots are taken out as `compensate_pilots` does.

    :param rec: Recording on the schedule's clock, with the capture gain undone.
    :param schedule: The played schedule, with pilot segments.
    :param offset: Recording sample where schedule time 0 arrives through `response`.
    :param slope: Remaining clock slope of `rec` against the schedule.
    :param response: Response of the speaker that plays the pilots.
    """
    fs = schedule.spec.fs

    to_rec = partial(_schedule_sample, offset=offset, slope=slope, fs=fs)

    low = [p for p in schedule.pilots if p.freq_hz < PILOT_LOW_HZ]
    out = PilotTones(rec, fs, max(fs // PILOT_TRACE_HZ, 1)).without_pilots(
        [
            (p.freq_hz, to_rec(p.start_s), to_rec(p.end_s + PILOT_TAIL_S))
            for p in schedule.pilots
            if p not in low
        ]
    )
    ramp = round(PILOT_RAMP_S * fs)
    fade = 0.5 - 0.5 * np.cos(np.pi * np.arange(ramp) / ramp)
    for p in low:
        on = to_rec(p.start_s)
        envelope = np.ones(to_rec(p.end_s) - on)
        envelope[:ramp] = fade
        envelope[-ramp:] = fade[::-1]
        tone = envelope * np.exp(2j * np.pi * p.freq_hz * np.arange(len(envelope)) / fs)
        played = sig.fftconvolve(tone, response)
        start, end = max(on, 0), min(on + len(played), len(rec))
        # The room's own decay at the pilot frequency is over by then.
        fit = slice(
            max(on + min(round(PILOT_DECAY_S * fs), len(tone) // 2), 0),
            min(on + len(tone), len(rec)),
        )
        if fit.stop <= fit.start:
            continue
        carrier = np.conj(tone[fit.start - on : fit.stop - on])
        heard = np.sum(rec[fit] * carrier)
        gain = 2 * heard / np.sum(played[fit.start - on : fit.stop - on] * carrier)
        out[start:end] -= np.real(gain * played[start - on : end - on])
    return out


class PilotTones:
    """
    The spectrum of a recording, from which every pilot's lock-in and band-pass is taken.

    A lock-in is the complex amplitude of the tone at a frequency over time: the recording mixed
    down by it and low-passed at 20 Hz by a zero-phase 4th order Butterworth. Only the bins near
    the frequency pass that low-pass, so the lock-in comes out decimated.
    """

    def __init__(self, x: FloatArray, fs: int, step: int) -> None:
        """
        Take the spectrum of `x`.

        :param x: The recording.
        :param fs: Sample rate of `x`.
        :param step: The lock-ins are taken every `step` samples, which leaves out what lies
            over `fs` / `step` / 2 from their frequency.
        """
        self.x = x
        self.fs = fs
        self.n = len(x)
        self.step = step
        self.size = next_fast_len(-(-len(x) // step), real=False) * step
        # Single precision rounds far below the noise floor of any recording.
        self.spectrum = scipy.fft.rfft(x.astype(np.float32), self.size, workers=FFT_WORKERS)

    def lock_in(self, freq: float) -> npt.NDArray[np.complex128]:
        """Return the lock-in of the tone at `freq`, at every `step`th sample."""
        m = self.size // self.step
        k0, k, gain = self._band(freq)
        band = np.zeros(m, dtype=np.complex64)
        band[(k - k0) % m] = self.spectrum[k] * gain
        z = scipy.fft.ifft(band, workers=FFT_WORKERS).astype(np.complex128) * (2 * m / self.size)
        z *= np.exp(-2j * np.pi * np.arange(m) * (freq * self.size / self.fs - k0) / m)
        out: npt.NDArray[np.complex128] = z[: -(-self.n // self.step)]
        return out

    def band_pass(self, freq: float) -> FloatArray:
        """Return the part of the recording that the lock-in at `freq` traces, at every sample."""
        _, k, gain = self._band(freq)
        spectrum = np.zeros(len(self.spectrum), dtype=np.complex64)
        spectrum[k] = self.spectrum[k] * gain
        band = scipy.fft.irfft(spectrum, self.size, workers=FFT_WORKERS)[: self.n]
        out: FloatArray = band.astype(np.float64)
        return out

    def without_pilots(self, segments: list[tuple[float, int, int]]) -> FloatArray:
        """Return the recording without each (frequency, first sample, end sample) pilot segment."""
        out = self.x.copy()
        for freq in {f for f, _, _ in segments}:
            band = self.band_pass(freq)
            for f, on, off in segments:
                if f == freq:
                    out[max(on, 0) : min(off, self.n)] -= band[max(on, 0) : min(off, self.n)]
            # as long as the recording, so it goes before the next band is taken
            del band
        return out

    def _band(self, freq: float) -> tuple[int, npt.NDArray[np.int64], FloatArray]:
        """Return the bin nearest `freq`, the bins the trace rate holds around it, and their gain."""
        m = self.size // self.step
        k0 = round(freq * self.size / self.fs)
        k = np.arange(max(k0 - m // 2, 0), min(k0 + (m + 1) // 2, len(self.spectrum)))
        ratio = np.tan(np.pi * (k * self.fs / self.size - freq) / self.fs) / np.tan(
            np.pi * PILOT_LOWPASS_HZ / self.fs
        )
        return k0, k, 1 / (1 + ratio**8)


def _unjudged_level_step(
    schedule: Schedule, issue: Issue, marker_offset_s: float | None = None
) -> LevelStepCheck:
    """Return the result of a level step recording that cannot be judged, with why."""
    steps = len(LEVEL_STEPS_DB)
    return LevelStepCheck(
        step_db=[0.0] * steps,
        step_error_db=[0.0] * steps,
        settle_db=[0.0] * steps,
        step_snr_db=[0.0] * steps,
        step_shape_db=[[None] * len(OCTAVE_BANDS_HZ) for _ in range(steps)],
        gain_control_checked=False,
        gain_control_detected=False,
        snr_db=dict.fromkeys(map(str, OCTAVE_BANDS_HZ), 0.0),
        sweep_level_offset_db=0.0,
        sweep_level_dbfs=schedule.spec.level_dbfs,
        noisy_room=False,
        pilot_freqs=dict(DEFAULT_PILOT_FREQS),
        issues=[issue],
        marker_offset_s=marker_offset_s,
    )


def _schedule_sample(t_s: float, offset: float, slope: float, fs: int) -> int:
    """Return the recording sample at which a time of the schedule arrives."""
    return round(offset + slope * t_s * fs)


def _pilot_windows(
    segs: list[tuple[float, int, int]], n: int, fs: int
) -> list[tuple[float, slice]]:
    """Return each segment's settled part, in time order."""
    windows = []
    for freq, on, off in sorted(segs, key=lambda s: s[1]):
        if on <= 0:
            settle = PILOT_FIRST_SETTLE_S
        else:
            settle = PILOT_SETTLE_S if freq >= PILOT_LOW_HZ else PILOT_LOW_SETTLE_S
        windows.append(
            (freq, slice(max(on + int(settle * fs), 0), min(off - int(PILOT_END_GUARD_S * fs), n)))
        )
    return windows


def _pilot_snr_db(
    tones: PilotTones, freq: float, tone: npt.NDArray[np.complex128], windows: list[slice]
) -> float:
    """Return the pilot's power over the noise beside it, both in the lock-in bandwidth."""
    mask = np.zeros(len(tone), dtype=bool)
    for w in windows:
        mask[w] = True
    noise = np.mean(
        [
            np.mean(np.abs(tones.lock_in(freq + side)[mask]) ** 2)
            for side in (-PILOT_NOISE_OFFSET_HZ, PILOT_NOISE_OFFSET_HZ)
        ]
    )
    pilot = np.mean(np.abs(tone[mask]) ** 2) - noise
    return _db(float(max(pilot, PILOT_SNR_FLOOR * noise) / noise))


def _rate_spread_ppm(
    windows: list[tuple[float, slice]],
    lockins: dict[float, npt.NDArray[np.complex128]],
    fs: float,
) -> float:
    """Return the 5th to 95th percentile spread of the playback rate the pilots' phase traces."""
    n = int(PILOT_RATE_WINDOW_S * fs)
    rates = []
    for freq, w in windows:
        phase = np.cumsum(np.unwrap(np.angle(lockins[freq][w])))
        mean = (phase[n:] - phase[:-n]) / n
        if len(mean) > n:
            rates.append((mean[n:] - mean[:-n]) * fs / (n * 2 * np.pi * freq) * 1e6)
    if not rates:
        return 0.0
    rate = np.concatenate(rates)
    return float(np.percentile(rate, 95) - np.percentile(rate, 5))


def _stitched_trace(
    lockins: dict[float, npt.NDArray[np.complex128]],
    windows: list[tuple[float, slice]],
    snr_db: dict[float, float],
    n: int,
    fs: float,
) -> tuple[FloatArray, npt.NDArray[np.bool_], FloatArray, list[float]]:
    """
    Join the level traces of one pilot's windows into one gain trace in dB.

    The room response at each pilot frequency is a constant, taken as the median level difference
    over the last 0.15 s of every overlap, so errors do not add up from hop to hop. Also returns
    where the trace is measured rather than interpolated, its noise variance in dB squared, and
    how much the two-tone level ratio moved within each overlap.
    """
    stitch = int(PILOT_STITCH_S * fs)
    levels = {f: 20 * np.log10(np.abs(z) + 1e-12) for f, z in lockins.items()}
    diffs: dict[float, list[float]] = {}
    drifts = []
    for (f_prev, prev), (f_new, new) in itertools.pairwise(windows):
        end = min(prev.stop, new.stop)
        shared = slice(max(prev.start, new.start, end - stitch), end)
        if f_prev == f_new or shared.stop - shared.start < stitch // 2:
            continue
        ratio = levels[f_new][shared] - levels[f_prev][shared]
        sign = 1.0 if f_prev == windows[0][0] else -1.0
        diffs.setdefault(f_new if sign > 0 else f_prev, []).append(sign * float(np.median(ratio)))
        half = len(ratio) // 2
        drifts.append(float(np.mean(ratio[half:]) - np.mean(ratio[:half])))
    offset = {windows[0][0]: 0.0} | {f: float(np.median(d)) for f, d in diffs.items()}
    acc = np.zeros(n)
    acc_var = np.zeros(n)
    count = np.zeros(n)
    for freq, valid in windows:
        acc[valid] += levels[freq][valid] - offset[freq]
        acc_var[valid] += LEVEL_VAR_PER_INVERSE_SNR / 10 ** (snr_db[freq] / 10)
        count[valid] += 1
    have = np.nonzero(count)[0]
    trace = np.interp(np.arange(n), have, acc[have] / count[have])
    noise_var = np.zeros(n)
    noise_var[have] = acc_var[have] / count[have] ** 2
    return trace, count > 0, noise_var, drifts


def _ratio_parts(
    ratio: FloatArray,
    valid: npt.NDArray[np.bool_],
    noise_var: FloatArray,
    channels: list[list[tuple[int, int]]],
) -> tuple[float, float]:
    """
    Split the two-tone ratio during the sweeps into what repeats with them and what does not.

    A gain control follows the sweep and so repeats with it, a phone that moves does not. Returns
    the variance over sweep time of the part common to each channel's repeats, and the variance of
    the rest net of the lock-in noise, both in dB squared.

    :param ratio: Smoothed level ratio of the two pilots over the recording, in dB.
    :param valid: Where both pilots were measured.
    :param noise_var: Noise variance of `ratio` per sample, in dB squared.
    :param channels: The sweeps of each channel as pilot trace index ranges.
    """
    repeating, moving, weights = [], [], []
    for sweeps in channels:
        n = min(off - on for on, off in sweeps)
        if n <= 0:
            continue
        ok = np.all([valid[on : on + n] for on, _ in sweeps], axis=0)
        if not ok.any():
            continue
        rows = np.array([ratio[on : on + n][ok] for on, _ in sweeps])
        mean = rows.mean(axis=0)
        noise = float(np.mean([noise_var[on : on + n][ok] for on, _ in sweeps]))
        if len(rows) > 1:
            spread = float(np.mean((rows - mean) ** 2)) * len(rows) / (len(rows) - 1)
            repeating.append(float(np.var(mean)) - spread / len(rows))
            moving.append(spread - noise)
        else:
            repeating.append(float(np.var(mean)) - noise)
            moving.append(0.0)
        weights.append(int(ok.sum()))
    if not weights:
        return 0.0, 0.0
    return float(np.average(repeating, weights=weights)), float(np.average(moving, weights=weights))


def _span(trace: FloatArray, noise_var: FloatArray, valid: npt.NDArray[np.bool_]) -> float:
    """Return the 5th to 95th percentile span of the gain trace beyond what its noise makes."""
    span = float(np.percentile(trace[valid], 95) - np.percentile(trace[valid], 5))
    noise = PILOT_SPAN_NOISE_SIGMAS * np.sqrt(PILOT_SMOOTH_NOISE_SHARE * np.max(noise_var[valid]))
    return float(np.sqrt(max(span**2 - noise**2, 0.0)))


def _ducking(trace: FloatArray, sweeps: list[tuple[int, int]], fs: float) -> float:
    """
    Return how far the pilot level drops during the sweeps against just before them, in dB.

    :param trace: Smoothed pilot level over the recording, in dB.
    :param sweeps: Each sweep's start and end as pilot trace indexes.
    """
    ducks = []
    for on, off in sweeps:
        before = trace[max(on - int(PILOT_DUCK_REF_S * fs), 0) : on]
        during = trace[on + int(PILOT_DUCK_SKIP_S * fs) : off]
        if len(before) and len(during):
            ducks.append(float(np.median(before) - np.percentile(during, 5)))
    return float(np.median(ducks)) if ducks else 0.0


def _speaker_side(duck_db: dict[str, float], channels: list[str], unsteady: bool) -> bool:
    """
    Return whether only the first speaker's own sweeps duck the pilots it plays.

    :param duck_db: How far the pilots drop during the sweeps of each speaker.
    :param channels: The measured speakers, the first one plays the pilots.
    :param unsteady: The phone moved, which changes the drop of every speaker.
    """
    first, *others = channels
    if not others:
        return False
    own = duck_db.get(first, 0.0)
    other = max(duck_db.get(ch, 0.0) for ch in others)
    if unsteady and own >= PILOT_DUCK_MOVING_MIN_DB:
        return own - other >= PILOT_DUCK_MOVING_MARGIN_DB
    return own >= PILOT_DUCK_SPEAKER_MIN_DB and other < PILOT_DUCK_PHONE_MAX_DB


def _preroll_index(rec: FloatArray, schedule: Schedule, start: int, fs: int) -> float:
    """
    Return the first pilot's level change minus the nearby noise change over the lead silence.

    A noise suppressor learns a steady pilot as noise and lowers it over time. Returns 0 when the
    room got louder meanwhile, which a suppressor never does and which hides its effect.
    """
    first = min((p for p in schedule.pilots if p.pilot == "A"), key=lambda p: p.start_s)
    others = [p.freq_hz for p in schedule.pilots]
    lead = schedule.spec.lead_silence_s
    early, late = (
        rec[max(start + int((lead - a) * fs), 0) : max(start + int((lead - b) * fs), 0)]
        for a, b in (PREROLL_EARLY_S, PREROLL_LATE_S)
    )
    if min(len(early), len(late)) < 1024:
        return 0.0
    f, p_early = sig.welch(early, fs, nperseg=4096)
    _, p_late = sig.welch(late, fs, nperseg=4096)
    dist = np.abs(f - first.freq_hz)
    pilot_bins = dist < PREROLL_PILOT_HZ
    noise_bins = (dist > PREROLL_NOISE_HZ[0]) & (dist < PREROLL_NOISE_HZ[1])
    for other in others:
        noise_bins &= np.abs(f - other) > PREROLL_NOISE_HZ[0]
    d_pilot = _db(float(p_late[pilot_bins].sum())) - _db(float(p_early[pilot_bins].sum()))
    d_noise = _db(float(p_late[noise_bins].mean())) - _db(float(p_early[noise_bins].mean()))
    if d_noise > PREROLL_NOISE_RISE_MAX_DB:
        return 0.0
    return d_pilot - d_noise


def _step_shapes(
    segs: list[FloatArray], noise_bands: list[float], fs: int, issues: list[Issue]
) -> list[list[float | None]]:
    """
    Return per step and octave band its level over the loudest step, minus the broadband change.

    Bands under 10 dB SNR in either step are None, as is a step with fewer than three bands left.
    The band that strays the most reports `level_dependent` when it strays over 2 dB.
    """
    levels = np.array([_band_levels(seg, fs) for seg in segs])
    power = np.maximum(10 ** (levels / 10) - 10 ** (np.asarray(noise_bands) / 10), 1e-30)
    usable = (10 * np.log10(power) - noise_bands >= STEP_SHAPE_MIN_SNR_DB) & np.array(
        [STEP_BAND_HZ[0] <= fc <= STEP_BAND_HZ[1] for fc in OCTAVE_BANDS_HZ]
    )
    relative = 10 * np.log10(power) - 10 * np.log10(power[LOUDEST_STEP])
    shapes: list[list[float | None]] = []
    for rel, ok in zip(relative, usable & usable[LOUDEST_STEP], strict=True):
        if ok.sum() < STEP_SHAPE_MIN_BANDS:
            shapes.append([None] * len(OCTAVE_BANDS_HZ))
            continue
        shape = rel - np.median(rel[ok])
        shapes.append([round(float(v), 2) if o else None for v, o in zip(shape, ok, strict=True)])
    worst = max(
        (
            (abs(v), v, fc, LEVEL_STEPS_DB[k])
            for k, row in enumerate(shapes)
            for v, fc in zip(row, OCTAVE_BANDS_HZ, strict=True)
            if v is not None
        ),
        default=None,
    )
    if worst is not None and worst[0] > STEP_SHAPE_MAX_DB:
        # NumPy's square root would leave NumPy numbers, which `json_dumps` refuses
        octave = [round(worst[2] / math.sqrt(2), 1), round(worst[2] * math.sqrt(2), 1)]
        detail = {"shape_db": worst[1], "ranges_hz": [octave], "step_db": worst[3]}
        issues.append(Issue("level_dependent", "info", detail=detail))
    return shapes


def _pick_pilot_freqs(x: FloatArray, fs: int) -> dict[str, float]:
    """Pick each pilot at the strongest response within 4% of nominal, off a peak, from pink noise."""
    if len(x) < WELCH_SEG:
        return dict(DEFAULT_PILOT_FREQS)
    f, p = sig.welch(x, fs, nperseg=WELCH_SEG)
    response = p * np.maximum(f, 1.0)
    # a pilot on the bin of a room mode leaves the mode's ringing in the sweeps, so it gets no cut
    peak = np.zeros(len(f), dtype=bool)
    peak[1:-1] = (response[1:-1] > response[:-2]) & (response[1:-1] > response[2:])
    picked = {}
    for key, nominal in DEFAULT_PILOT_FREQS.items():
        near = (f >= nominal * (1 - PILOT_PICK_SPAN)) & (f <= nominal * (1 + PILOT_PICK_SPAN))
        candidates = near & ~peak if (near & ~peak).any() else near
        picked[key] = float(f[candidates][np.argmax(response[candidates])])
    return picked


def _band_levels(x: FloatArray, fs: int) -> list[float]:
    if len(x) < WELCH_SEG:
        return [-200.0] * len(OCTAVE_BANDS_HZ)
    f, p = sig.welch(x, fs, nperseg=WELCH_SEG)
    df = f[1] - f[0]
    return [
        _db(float(p[(f >= fc / np.sqrt(2)) & (f < fc * np.sqrt(2))].sum() * df))
        for fc in OCTAVE_BANDS_HZ
    ]


def _typical_band_levels(x: FloatArray, fs: int) -> list[float]:
    """Return per octave the median level of short frames, in dBFS."""
    frame = int(QUIET_FRAME_S * fs)
    n_frames = len(x) // frame
    if not n_frames:
        return [-200.0] * len(OCTAVE_BANDS_HZ)
    levels = []
    for fc in OCTAVE_BANDS_HZ:
        sos = sig.butter(
            4, [fc / np.sqrt(2), min(fc * np.sqrt(2), 0.45 * fs)], "bandpass", fs=fs, output="sos"
        )
        energy = np.mean(
            sig.sosfilt(sos, x)[: n_frames * frame].reshape(n_frames, frame) ** 2, axis=1
        )
        levels.append(_db(float(np.median(energy))))
    return levels


def _db(power: float) -> float:
    return float(10 * np.log10(power + 1e-30))
