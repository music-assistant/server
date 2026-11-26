"""Test signals: synchronized sweep, timing marker, pilot tones and the measurement schedule."""

from __future__ import annotations

import numpy as np
import numpy.typing as npt
import scipy.signal as sig

from .models import FloatArray, PilotSegment, Schedule, ScheduleEvent, ScheduleSpec

LEAD_SILENCE_S = 1.0
MARKER_TO_SWEEP_S = 0.4
SWEEP_TAIL_S = 1.2
END_MARKER_GAP_S = 0.6
END_PAD_S = 0.5

MARKER_F1 = 1000.0
MARKER_F2 = 8000.0
MARKER_S = 0.2
MARKER_TUKEY = 0.2
FADE_OUT_START_HZ = 19000.0

PILOT_LEVEL_DB = -15.0
PILOT_OVERLAP_S = 0.4
PILOT_RAMP_S = 0.01
# Pilot A hops down when the sweep reaches 1 kHz, pilot B at 1.6 kHz.
PILOT_HOP_HZ = {"A": 1000.0, "B": 1600.0}
# A low pilot starts once the sweep is this far above it, so the room has settled at its frequency.
PILOT_LOW_START_RATIO = 1.6
PILOT_LEAD_LOW_START_S = 0.25
PILOT_MARKER_GUARD_S = 0.05
DEFAULT_PILOT_FREQS = {"a_high": 5000.0, "a_low": 150.0, "b_high": 8000.0, "b_low": 250.0}

LEVEL_STEPS_DB = (-24.0, -12.0, 0.0, -12.0, -24.0)
LEVEL_STEP_S = 2.0
LEVEL_STEP_FADE_S = 0.02
PINK_LO_HZ = 20.0
PINK_HI_HZ = 20000.0
PINK_SEED = 7
LIVE_NOISE_FADE_S = 0.5
# noise at the RMS of a sweep peaks this high, its spectrum and RMS as they were
NOISE_PEAK = 10 ** (-1.0 / 20)
NOISE_PEAK_PASSES = 8


def sweep_duration(spec: ScheduleSpec) -> float:
    """Return the sweep length T = L ln(f2/f1) in seconds."""
    return spec.sweep_l * float(np.log(spec.f2 / spec.f1))


def sweep_amplitude(spec: ScheduleSpec) -> float:
    """Return the sweep peak amplitude."""
    return float(10 ** (spec.level_dbfs / 20))


def sweep_time(spec: ScheduleSpec, freq_hz: npt.ArrayLike) -> FloatArray:
    """Return when the sweep passes each frequency, in seconds after its start."""
    return spec.sweep_l * np.log(np.asarray(freq_hz, dtype=np.float64) / spec.f1)


def make_sweep(spec: ScheduleSpec) -> FloatArray:
    """
    Return the synchronized exponential sweep, a tone that glides up from `f1` to `f2`.

    It fades in over its first octave and out over the top 1 kHz, so the same stimulus works at
    44.1 and 48 kHz.
    """
    n = int(np.floor(sweep_duration(spec) * spec.fs))
    t = np.arange(n) / spec.fs
    x = np.sin(2 * np.pi * spec.f1 * spec.sweep_l * np.exp(t / spec.sweep_l))
    n_in = int(spec.sweep_l * np.log(2) * spec.fs)
    x[:n_in] *= 0.5 - 0.5 * np.cos(np.pi * np.arange(n_in) / n_in)
    n_out = int(spec.sweep_l * np.log(spec.f2 / FADE_OUT_START_HZ) * spec.fs)
    x[-n_out:] *= 0.5 + 0.5 * np.cos(np.pi * np.arange(n_out) / n_out)
    return sweep_amplitude(spec) * x


def make_marker(spec: ScheduleSpec) -> FloatArray:
    """Return the timing marker, a short 1-8 kHz chirp the analysis finds to time each sweep."""
    n = int(MARKER_S * spec.fs)
    t = np.arange(n) / spec.fs
    chirp = sig.chirp(t, MARKER_F1, MARKER_S, MARKER_F2, method="logarithmic", phi=-90)
    marker: FloatArray = sweep_amplitude(spec) * chirp * sig.windows.tukey(n, MARKER_TUKEY)
    return marker


def build_schedule(spec: ScheduleSpec, pilot_freqs: dict[str, float] | None = None) -> Schedule:
    """
    Render the measurement stimulus for one spot.

    Each speaker plays `repeats` marker plus sweep pairs, interleaved across speakers, then one end
    marker each, then after `level_check_gap_s` one more marker plus sweep pair each at
    `level_check_db` when the spec asks for it. The pilot tones play on the first output channel.

    :param spec: What to measure.
    :param pilot_freqs: Pilot frequencies by key (`a_high`, `a_low`, `b_high`, `b_low`), from
        the level step. Missing keys use the defaults.
    """
    fs = spec.fs
    slot_s = MARKER_TO_SWEEP_S + len(make_sweep(spec)) / fs + SWEEP_TAIL_S
    events: list[ScheduleEvent] = []
    t = spec.lead_silence_s
    for repeat in range(spec.repeats):
        for channel in spec.channels:
            marker_n = round(t * fs)
            stimulus_n0 = round((t + MARKER_TO_SWEEP_S) * fs)
            events.append(ScheduleEvent("marker", channel, marker_n / fs, repeat))
            events.append(ScheduleEvent("sweep", channel, stimulus_n0 / fs, repeat))
            t += slot_s
    for channel in spec.channels:
        events.append(ScheduleEvent("end_marker", channel, round(t * fs) / fs, -1))
        t += END_MARKER_GAP_S
    if spec.level_check_db is not None:
        t += spec.level_check_gap_s
        for channel in spec.channels:
            marker_n = round(t * fs)
            stimulus_n0 = round((t + MARKER_TO_SWEEP_S) * fs)
            events.append(ScheduleEvent("marker", channel, marker_n / fs, -2, spec.level_check_db))
            events.append(
                ScheduleEvent("sweep", channel, stimulus_n0 / fs, -2, spec.level_check_db)
            )
            t += slot_s
    duration_s = round((t + END_PAD_S) * fs) / fs
    freqs = DEFAULT_PILOT_FREQS | (pilot_freqs or {})
    pilots = _pilot_segments(spec, events, duration_s, freqs) if spec.pilots else []
    audio = _render(spec, events, pilots, duration_s)
    return Schedule(spec, audio, events, duration_s, pilots, freqs if spec.pilots else {})


def build_level_step(fs: int) -> Schedule:
    """
    Render the mono level step: silence, a marker, then pink noise at each of `LEVEL_STEPS_DB`.

    Every step plays the same stretch of noise, so the room answers each step alike. The 0 dB
    step has the RMS of a sweep at the default level. Play it on all speakers together.
    """
    spec = ScheduleSpec(channels=[], pilots=False, fs=fs, lead_silence_s=LEAD_SILENCE_S)
    marker_n = round(LEAD_SILENCE_S * fs)
    first_step_n = marker_n + round((MARKER_S + MARKER_TO_SWEEP_S) * fs)
    step_n = round(LEVEL_STEP_S * fs)
    events = [ScheduleEvent("marker", "ALL", marker_n / fs, 0)]
    for k, level_db in enumerate(LEVEL_STEPS_DB):
        events.append(
            ScheduleEvent("noise_step", "ALL", (first_step_n + k * step_n) / fs, k, level_db)
        )
    total_n = first_step_n + len(LEVEL_STEPS_DB) * step_n + round(END_PAD_S * fs)
    mono = np.zeros(total_n)
    marker = make_marker(spec)
    mono[marker_n : marker_n + len(marker)] = marker
    noise = pink_noise(step_n, fs)
    noise *= sweep_amplitude(spec) / np.sqrt(2) / np.sqrt(np.mean(noise**2))
    noise = np.tile(_limit_peaks(noise), len(LEVEL_STEPS_DB))
    gain_db = np.repeat(np.asarray(LEVEL_STEPS_DB), step_n)
    fade = round(LEVEL_STEP_FADE_S * fs)
    gain_db = np.convolve(np.pad(gain_db, fade, mode="edge"), np.ones(fade) / fade, mode="same")
    gain_db = gain_db[fade:-fade]
    envelope = np.ones(len(noise))
    envelope[:fade] = np.linspace(0, 1, fade)
    envelope[-fade:] = np.linspace(1, 0, fade)
    mono[first_step_n : first_step_n + len(noise)] = noise * 10 ** (gain_db / 20) * envelope
    return Schedule(spec, mono[:, None].astype(np.float32), events, total_n / fs)


def build_live_noise(fs: int, seconds: float) -> FloatArray:
    """Return mono pink noise as loud as the level step's loudest step, faded in and out."""
    spec = ScheduleSpec(channels=[], pilots=False, fs=fs)
    noise = _limit_peaks(pink_noise(round(seconds * fs), fs) * sweep_amplitude(spec) / np.sqrt(2))
    fade = round(LIVE_NOISE_FADE_S * fs)
    noise[:fade] *= np.linspace(0, 1, fade)
    noise[-fade:] *= np.linspace(1, 0, fade)
    return noise


def pink_noise(n: int, fs: int) -> FloatArray:
    """Return deterministic pink noise, band-limited to 20 Hz-20 kHz, unit RMS."""
    rng = np.random.default_rng(PINK_SEED)
    spectrum = np.fft.rfft(rng.standard_normal(n))
    f = np.fft.rfftfreq(n, 1 / fs)
    shape = np.zeros(len(f))
    band = (f >= PINK_LO_HZ) & (f <= PINK_HI_HZ)
    shape[band] = 1 / np.sqrt(f[band])
    x: FloatArray = np.fft.irfft(spectrum * shape, n)
    return x / float(np.sqrt(np.mean(x**2)))


def pilot_amplitude(spec: ScheduleSpec) -> float:
    """Return the peak amplitude of one pilot tone."""
    return sweep_amplitude(spec) * float(10 ** (PILOT_LEVEL_DB / 20))


def _pilot_segments(
    spec: ScheduleSpec, events: list[ScheduleEvent], duration_s: float, freqs: dict[str, float]
) -> list[PilotSegment]:
    """
    Plan both pilots, steady tones under the sweeps whose level shows the phone's gain control.

    Each pilot plays high in the lead silence (the pre-roll check) and from each marker's end
    until the sweep reaches the hop frequency, and low during markers and after the sweep has
    passed well above it. Every hop overlaps both tones (make before break).
    """
    markers = [e.start_s for e in events if e.kind == "marker"]
    sweeps = [e.start_s for e in events if e.kind == "sweep"]
    segments: list[PilotSegment] = []
    for pilot, high_key, low_key in (("A", "a_high", "a_low"), ("B", "b_high", "b_low")):
        segments.append(
            PilotSegment(pilot, freqs[high_key], 0.0, markers[0] - PILOT_MARKER_GUARD_S)
        )
        low_start = PILOT_LEAD_LOW_START_S
        for marker_s, sweep_s in zip(markers, sweeps, strict=True):
            high_start = marker_s + MARKER_S
            segments.append(
                PilotSegment(pilot, freqs[low_key], low_start, high_start + PILOT_OVERLAP_S)
            )
            hop_s = sweep_s + float(sweep_time(spec, PILOT_HOP_HZ[pilot]))
            segments.append(PilotSegment(pilot, freqs[high_key], high_start, hop_s))
            low_start = sweep_s + float(sweep_time(spec, PILOT_LOW_START_RATIO * freqs[low_key]))
        segments.append(PilotSegment(pilot, freqs[low_key], low_start, duration_s))
    return sorted(segments, key=lambda s: (s.pilot, s.start_s))


def _render(
    spec: ScheduleSpec, events: list[ScheduleEvent], pilots: list[PilotSegment], duration_s: float
) -> npt.NDArray[np.float32]:
    fs = spec.fs
    total_n = round(duration_s * fs)
    audio = np.zeros((total_n, len(spec.channels)))
    sweep = make_sweep(spec)
    marker = make_marker(spec)
    for event in events:
        x = sweep if event.kind == "sweep" else marker
        col = spec.channels.index(event.channel)
        n0 = round(event.start_s * fs)
        audio[n0 : n0 + len(x), col] += x * 10 ** (event.level_db / 20)
    amp = pilot_amplitude(spec)
    ramp = round(PILOT_RAMP_S * fs)
    for seg in pilots:
        n0, n1 = round(seg.start_s * fs), min(round(seg.end_s * fs), total_n)
        tone = amp * np.sin(2 * np.pi * seg.freq_hz * np.arange(n1 - n0) / fs)
        if n0 > 0:
            tone[:ramp] *= 0.5 - 0.5 * np.cos(np.pi * np.arange(ramp) / ramp)
        if n1 < total_n:
            tone[-ramp:] *= 0.5 + 0.5 * np.cos(np.pi * np.arange(ramp) / ramp)
        audio[n0:n1, 0] += tone
    return audio.astype(np.float32)


def _limit_peaks(noise: FloatArray) -> FloatArray:
    """Return noise of the same spectrum whose peaks stay at or below `NOISE_PEAK`."""
    magnitude = np.abs(np.fft.rfft(noise))
    for _ in range(NOISE_PEAK_PASSES):
        phase = np.angle(np.fft.rfft(np.clip(noise, -NOISE_PEAK, NOISE_PEAK)))
        noise = np.fft.irfft(magnitude * np.exp(1j * phase), len(noise))
    limited: FloatArray = np.clip(noise, -NOISE_PEAK, NOISE_PEAK)
    return limited
