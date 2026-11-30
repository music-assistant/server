"""Data types shared by the room correction engine."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Literal

import numpy as np
import numpy.typing as npt

type FloatArray = npt.NDArray[np.float64]
type ComplexArray = npt.NDArray[np.complex128]

type Severity = Literal["info", "repeat", "refuse"]
type IssueCode = Literal[
    "speaker_not_heard",
    "clipping",
    "impulse_noise",
    "recording_hiccup",
    "recording_repaired",
    "phone_moved",
    "too_noisy",
    "sudden_sound",
    "gain_control_uncorrectable",
    "gain_control_compensated",
    "gain_control_unchecked",
    "phone_unsteady",
    "speaker_rate_unsteady",
    "speaker_limiter",
    "level_dependent",
    "speaker_changed",
    "same_spot",
]
type EventKind = Literal["marker", "sweep", "end_marker", "noise_step"]
type LevelHint = Literal["not_heard", "too_quiet", "good", "too_loud"]
type FIRVariant = Literal["detailed", "bass_timing", "full_timing"]
type Mode = Literal["seat", "room"]

# 1/48 octave analysis grid, decimated by 4 to 1/12 octave for the UI.
FREQ_HZ: FloatArray = np.geomspace(20.0, 20000.0, 481)
# Threads per FFT, at most half the cores so an analysis leaves cores to the rest of the server.
FFT_WORKERS = min(max(1, (os.cpu_count() or 1) // 2), 4)
UI_DECIMATION = 4


@dataclass
class Issue:
    """A finding of the engine. The UI maps `code` to text."""

    code: IssueCode
    severity: Severity
    channel: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-safe data."""
        return {
            "code": self.code,
            "severity": self.severity,
            "channel": self.channel,
            "detail": self.detail,
        }


@dataclass
class ScheduleSpec:
    """What to measure and how loud."""

    channels: list[str]
    repeats: int = 3
    sweep_l: float = 0.5
    f1: float = 10.0
    f2: float = 20000.0
    # the sweep peak level
    level_dbfs: float = -6.0
    pilots: bool = True
    fs: int = 48000
    lead_silence_s: float = 1.6
    # adds one sweep per speaker that many dB quieter after the repeats, to tell a chain that
    # changes its tone with level
    level_check_db: float | None = None
    # the silence before those sweeps, in which the player's volume can be lowered instead
    level_check_gap_s: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-safe data."""
        return dict(vars(self))


@dataclass
class ScheduleEvent:
    """One scheduled signal in the stimulus timeline. The level check's repeat is -2."""

    kind: EventKind
    channel: str
    start_s: float
    repeat: int
    level_db: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-safe data."""
        return dict(vars(self))


@dataclass
class PilotSegment:
    """One steady pilot tone, played on the first output channel."""

    pilot: str
    freq_hz: float
    start_s: float
    end_s: float

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-safe data."""
        return dict(vars(self))


@dataclass
class Schedule:
    """A rendered stimulus with its timeline."""

    spec: ScheduleSpec
    audio: npt.NDArray[np.float32]
    events: list[ScheduleEvent]
    duration_s: float
    pilots: list[PilotSegment] = field(default_factory=list)
    pilot_freqs: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-safe data, without the audio (`build_schedule` renders it again)."""
        return {
            "spec": self.spec.to_dict(),
            "events": [e.to_dict() for e in self.events],
            "duration_s": self.duration_s,
            "pilots": [p.to_dict() for p in self.pilots],
            "pilot_freqs": self.pilot_freqs,
        }


@dataclass
class PilotGate:
    """Gain-control detection and compensation from the pilot tones."""

    # False when the pilots were too weak to judge, or their levels follow the speaker's rate
    checked: bool = False
    # how much the two pilots' gain traces, averaged over 0.25 s, disagree during the sweeps
    # beyond noise, in the way that repeats with each channel's sweeps
    ratio_rms_db: float = 0.0
    # how much they disagree beyond noise in the way that does not repeat, which a phone that
    # moves causes
    movement_db: float = 0.0
    # the largest mean drift beyond noise of the two-tone level ratio over one pilot's hops in
    # one direction
    stitch_drift_db: float = 0.0
    # the first pilot's level change minus the nearby noise change in the lead silence
    preroll_index_db: float = 0.0
    # the 5th to 95th percentile spread of the gain trace beyond noise
    span_db: float = 0.0
    # per channel, how far the pilots drop during its sweeps
    duck_db: dict[str, float] = field(default_factory=dict)
    passed: bool = True
    unsteady: bool = False
    # only the first speaker's own sweeps duck the pilots
    speaker_limiter: bool = False
    compensated: bool = False
    # the SNR of each pilot frequency
    snr_db: dict[str, float] = field(default_factory=dict)
    # how much louder the measurement needs to be when the pilots were too weak to judge
    level_increase_db: float = 0.0
    # the 5th to 95th percentile spread of the playback rate the high pilots' phase shows over
    # 0.2 s, above 400 ppm their levels follow the speaker's rate instead of the phone's gain
    rate_spread_ppm: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-safe data."""
        return {
            k: (round(v, 3) if isinstance(v, float) else v)
            for k, v in vars(self).items()
            if k != "duck_db"
        } | {"duck_db": {ch: round(v, 3) for ch, v in self.duck_db.items()}}


@dataclass
class ChannelResult:
    """One speaker measured at one spot."""

    # 0.5 s long, with the direct sound at index `onset_index`
    ir: FloatArray
    onset_index: int
    # the 1/48 octave grid of `mag_db` and `snr_db`
    freq_hz: FloatArray
    mag_db: FloatArray
    snr_db: FloatArray
    # `delay_s` and `level_db` are relative to the first channel
    delay_s: float
    level_db: float
    onset_spread_s: float = 0.0
    repeats_used: int = 0
    # per frequency how far, from 0 to 1, a quieter sweep gave the same response, None when none
    # was played
    linearity: FloatArray | None = None
    # how much quieter in dB the quieter sweep arrived over the whole band, None when none was
    # played or none of it was clean enough
    quiet_gain_db: float | None = None
    # the same IR 1 s long for the bass mode decay, None when not measured
    decay_ir: FloatArray | None = None

    def to_dict(self, full: bool = False) -> dict[str, Any]:
        """
        Return JSON-safe data.

        :param full: Keep full resolution curves and the IR.
        """
        out: dict[str, Any] = {
            "freq_hz": _curve(self.freq_hz, full),
            "mag_db": _curve(self.mag_db, full),
            "snr_db": _curve(self.snr_db, full),
            "delay_s": self.delay_s,
            "level_db": round(self.level_db, 3),
            "onset_spread_s": self.onset_spread_s,
            "repeats_used": self.repeats_used,
            "linearity": None if self.linearity is None else _curve(self.linearity, full),
            "quiet_gain_db": None if self.quiet_gain_db is None else round(self.quiet_gain_db, 2),
        }
        if full:
            out["ir"] = [float(v) for v in self.ir]
            out["onset_index"] = self.onset_index
            if self.decay_ir is not None:
                out["decay_ir"] = [float(v) for v in self.decay_ir]
        return out


@dataclass
class SpotResult:
    """All speakers measured at one spot."""

    channels: dict[str, ChannelResult]
    fs: int
    drift_ppm: float
    issues: list[Issue]
    phase_usable: bool
    pilot_gate: PilotGate
    clock_residual_us: float = 0.0
    # the speaker's own playback rate steering was undone first
    time_warped: bool = False
    # how much later than scheduled the first marker of a heard speaker arrived in the recording,
    # None when no speaker was heard
    marker_offset_s: float | None = None

    def to_dict(self, full: bool = False) -> dict[str, Any]:
        """
        Return JSON-safe data.

        :param full: Keep full resolution curves and IRs.
        """
        return {
            "channels": {ch: r.to_dict(full) for ch, r in self.channels.items()},
            "fs": self.fs,
            "drift_ppm": round(self.drift_ppm, 4),
            "issues": [i.to_dict() for i in self.issues],
            "phase_usable": self.phase_usable,
            "pilot_gate": self.pilot_gate.to_dict(),
            "clock_residual_us": round(self.clock_residual_us, 2),
            "time_warped": self.time_warped,
            "marker_offset_s": (
                None if self.marker_offset_s is None else round(self.marker_offset_s, 3)
            ),
        }

    @property
    def refused(self) -> bool:
        """Whether an issue makes this spot unusable."""
        return any(i.severity in ("repeat", "refuse") for i in self.issues)


@dataclass
class RoomChannel:
    """One speaker combined over spots."""

    mag_db: FloatArray
    confidence: FloatArray
    delay_s: float
    level_db: float
    # the onset-aligned IR of every used spot, seat first, for the phase variants
    irs: list[FloatArray] = field(default_factory=list)
    onset_index: int = 0
    # the same IRs even when phase is unusable, for the bass mode decay
    decay_irs: list[FloatArray] = field(default_factory=list)
    # the arrival gap of every spot in `irs`, in memory only
    spot_delays_s: list[float] = field(default_factory=list)
    # True where the speaker was seen to process its own bass, None when unknown
    own_bass: npt.NDArray[np.bool_] | None = None

    def to_dict(self, full: bool = False) -> dict[str, Any]:
        """
        Return JSON-safe data.

        :param full: Keep full resolution curves and IRs.
        """
        out: dict[str, Any] = {
            "mag_db": _curve(self.mag_db, full),
            "confidence": _curve(self.confidence, full),
            "delay_s": self.delay_s,
            "level_db": round(self.level_db, 3),
        }
        if full:
            out["irs"] = [[float(v) for v in ir] for ir in self.irs]
            out["onset_index"] = self.onset_index
            out["decay_irs"] = [[float(v) for v in ir] for ir in self.decay_irs]
            out["own_bass"] = None if self.own_bass is None else [bool(v) for v in self.own_bass]
        return out


@dataclass
class RoomResult:
    """All speakers combined over all spots."""

    freq_hz: FloatArray
    channels: dict[str, RoomChannel]
    spots_used: list[int]
    spots_dropped: list[int]
    fs: int = 48000
    mode: Mode = "seat"
    # False when no used spot kept its timing, so only the level can be corrected
    phase_usable: bool = True

    def to_dict(self, full: bool = False) -> dict[str, Any]:
        """
        Return JSON-safe data.

        :param full: Keep full resolution curves and IRs.
        """
        return {
            "freq_hz": _curve(self.freq_hz, full),
            "channels": {ch: r.to_dict(full) for ch, r in self.channels.items()},
            "spots_used": self.spots_used,
            "spots_dropped": self.spots_dropped,
            "fs": self.fs,
            "mode": self.mode,
            "phase_usable": self.phase_usable,
        }


@dataclass
class PEQBand:
    """One band, mapping 1:1 to `ParametricEQBand`."""

    channel: str
    type: Literal["peak", "low_shelf", "high_shelf"]
    frequency: float
    q: float
    gain: float

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-safe data."""
        return {
            "channel": self.channel,
            "type": self.type,
            "frequency": round(self.frequency, 1),
            "q": round(self.q, 3),
            "gain": round(self.gain, 2),
        }


@dataclass
class PEQDesign:
    """A parametric EQ for all channels."""

    preamp_db: float
    bands: list[PEQBand]
    # each channel's combined response with the bands applied, preamp excluded
    predicted_db: dict[str, FloatArray]
    corrected_range_hz: dict[str, tuple[float, float]]

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-safe data."""
        return {
            "preamp_db": round(self.preamp_db, 2),
            "bands": [b.to_dict() for b in self.bands],
            "predicted_db": {ch: _curve(v, False) for ch, v in self.predicted_db.items()},
            "corrected_range_hz": {
                ch: [round(lo, 1), round(hi, 1)] for ch, (lo, hi) in self.corrected_range_hz.items()
            },
        }


@dataclass
class FIRDesign:
    """A convolution filter for all channels."""

    taps: npt.NDArray[np.float32]
    channels: list[str]
    fs: int
    latency_s: float
    # the gain that undoes the normalization FFmpeg's `afir=irnorm=1` applies
    irnorm_gain_db: float
    variant: FIRVariant
    predicted_db: dict[str, FloatArray] = field(default_factory=dict)
    # per channel, (before, after) seconds the bass arrives after 2-8 kHz, timing versions only
    bass_delay_s: dict[str, tuple[float, float]] = field(default_factory=dict)
    # the all-pass shared by all channels, timing versions only
    allpass: FloatArray | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-safe data, without the taps."""
        return {
            "channels": self.channels,
            "n_taps": int(self.taps.shape[0]),
            "fs": self.fs,
            "latency_s": self.latency_s,
            "irnorm_gain_db": round(self.irnorm_gain_db, 3),
            "variant": self.variant,
            "predicted_db": {ch: _curve(v, False) for ch, v in self.predicted_db.items()},
            "bass_delay_ms": {
                ch: [round(d * 1000, 1) for d in delays] for ch, delays in self.bass_delay_s.items()
            },
        }


@dataclass
class QuietCheck:
    """Background noise before measuring."""

    noise_dbfs: float
    peak_dbfs: float
    band_dbfs: dict[str, float]
    digital_silence: bool
    transient_db: float
    issues: list[Issue]

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-safe data."""
        return {
            "noise_dbfs": round(self.noise_dbfs, 2),
            "peak_dbfs": round(self.peak_dbfs, 2),
            "band_dbfs": {k: round(v, 2) for k, v in self.band_dbfs.items()},
            "digital_silence": self.digital_silence,
            "transient_db": round(self.transient_db, 2),
            "issues": [i.to_dict() for i in self.issues],
        }


@dataclass
class LiveLevel:
    """How well the microphone hears the test noise over the room's own noise."""

    # the SNR of the worst octave
    snr_db: float
    hint: LevelHint
    # the level and peak of the recording
    level_dbfs: float
    peak_dbfs: float


@dataclass
class LevelStepCheck:
    """Level step result: capture linearity, gain-control self-test and sweep level advice."""

    step_db: list[float]
    # each step's recorded level change minus the played change, relative to the loudest step
    step_error_db: list[float]
    settle_db: list[float]
    # each step's level over the room noise
    step_snr_db: list[float]
    # per step and octave band how far the step's level change from the loudest step strays from
    # its broadband change, None where the band is too close to the noise
    step_shape_db: list[list[float | None]]
    # False when too few steps stand above the noise to judge
    gain_control_checked: bool
    gain_control_detected: bool
    snr_db: dict[str, float]
    # the change to the sweep level that reaches the wanted SNR, never above 0
    sweep_level_offset_db: float
    # the resulting sweep level
    sweep_level_dbfs: float
    noisy_room: bool
    pilot_freqs: dict[str, float]
    issues: list[Issue]
    # how much later than scheduled the marker arrived in the recording, None when it was not heard
    marker_offset_s: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-safe data."""
        return {
            "step_db": [round(v, 2) for v in self.step_db],
            "step_shape_db": self.step_shape_db,
            "self_test": {
                "ok": not self.gain_control_detected,
                "checked": self.gain_control_checked,
                "gain_control_detected": self.gain_control_detected,
                "step_error_db": [round(v, 2) for v in self.step_error_db],
                "settle_db": [round(v, 2) for v in self.settle_db],
                "step_snr_db": [round(v, 1) for v in self.step_snr_db],
            },
            "snr_db": {k: round(v, 1) for k, v in self.snr_db.items()},
            "sweep_level_offset_db": round(self.sweep_level_offset_db, 1),
            "sweep_level_dbfs": round(self.sweep_level_dbfs, 1),
            "noisy_room": self.noisy_room,
            "pilot_freqs": {k: round(v, 1) for k, v in self.pilot_freqs.items()},
            "marker_offset_s": (
                None if self.marker_offset_s is None else round(self.marker_offset_s, 3)
            ),
            "issues": [i.to_dict() for i in self.issues],
        }


def _curve(values: npt.ArrayLike, full: bool) -> list[float | None]:
    arr = np.asarray(values, dtype=np.float64)
    if not full:
        arr = arr[::UI_DECIMATION]
    # a value that was not measured is no number in JSON
    return [round(float(v), 3) if np.isfinite(v) else None for v in arr]
