"""The measurement engine as seen by the session: test signals, checks, analysis and designs."""

from __future__ import annotations

import base64
from dataclasses import asdict, dataclass, field, fields, replace
from typing import TYPE_CHECKING, Any, Protocol, cast, override

import numpy as np
from mashumaro import DataClassDictMixin
from music_assistant_models.room_correction import (
    RoomCorrectionCentering,
    RoomCorrectionChannelTiming,
    RoomCorrectionEarlySound,
    RoomCorrectionIssue,
    RoomCorrectionIssueCode,
    RoomCorrectionIssueSeverity,
    RoomCorrectionNoiseCause,
    RoomCorrectionReflection,
    RoomCorrectionRingingMode,
    RoomCorrectionSelfTest,
    RoomCorrectionVariant,
)

from music_assistant.helpers.room_correction.advice import (
    early_sound,
    room_advice,
    speaker_bass_advice,
)
from music_assistant.helpers.room_correction.analysis import analyze_spot
from music_assistant.helpers.room_correction.checks import (
    faded_before_sweeps_only,
    level_step_check,
    live_level_check,
    quiet_check,
)
from music_assistant.helpers.room_correction.combine import (
    QUICK_RESULT_HI_HZ,
    SEAT_SPOT,
    MicPath,
    combine_spots,
    same_spot,
    with_mic_prior,
)
from music_assistant.helpers.room_correction.fir import design_firs
from music_assistant.helpers.room_correction.models import (
    FREQ_HZ,
    UI_DECIMATION,
    FIRVariant,
    FloatArray,
    Issue,
    LiveLevel,
    PEQBand,
    RoomChannel,
    ScheduleSpec,
)
from music_assistant.helpers.room_correction.models import FIRDesign as FIRVariantDesign
from music_assistant.helpers.room_correction.models import RoomResult as CombinedRoom
from music_assistant.helpers.room_correction.modes import ModalBand, ringing, room_modes
from music_assistant.helpers.room_correction.pair_cancel import (
    SAME_MODE_HZ,
    PairCancel,
    cancellable_modes,
    cross_feed_change_db,
    cross_feed_taps,
    joint_modes,
)
from music_assistant.helpers.room_correction.peq import fit_peq
from music_assistant.helpers.room_correction.stimulus import (
    build_level_step,
    build_live_noise,
    build_schedule,
)
from music_assistant.helpers.room_correction.target import (
    SPREAD_MIN_SPOTS,
    TARGET_PRESETS,
    WEIGHT_FLOOR,
    TargetCurve,
    bass_limit_hz,
    desired_corrections,
    stereo_centering,
)

from .audio_utils import fir_response_db, peq_response_db
from .constants import ANALYSIS_SAMPLE_RATE, FIR_VARIANTS, PHASE_VARIANTS, VARIANTS
from .models import ResultChannel, ResultData

if TYPE_CHECKING:
    from collections.abc import Callable

    import numpy.typing as npt

# sweep rate L in seconds for a room the level step found noisy
NOISY_ROOM_SWEEP_L = 1.0
# the silence before the sweep that checks the chain for level dependence, the session lowers
# the player's volume in it
LEVEL_CHECK_GAP_S = 3.0
# the top of the corrected range, raised when a calibration makes the mic trustworthy higher up
RANGE_HI_HZ = 8000.0
CALIBRATED_RANGE_HI_HZ = 16000.0
UNLIMITED_RANGE_HI_HZ = 20000.0
RANGE_HI_HZ_BY_MIC: dict[MicPath, float] = {
    "calibrated": CALIBRATED_RANGE_HI_HZ,
    "ignore_mic_limits": UNLIMITED_RANGE_HI_HZ,
}
# a phone's own tilt reads as the speaker's slope, so only these follow it
SPEAKER_SLOPE_MICS: frozenset[MicPath] = frozenset(("calibrated", "ignore_mic_limits"))
# a frequency counts as corrected when every channel gets at least this share of its correction
CORRECTED_SHARE = 0.5
# a seat result holds the earlier speaker back by an arrival difference within these bounds
ARRIVAL_ALIGN_MIN_S = 0.0001
ARRIVAL_ALIGN_MAX_S = 0.003
# the format of the room state `dump_room` writes
ROOM_ENGINE_FORMAT_VERSION = 1

ISSUE_SEVERITIES_TO_REPEAT = (
    RoomCorrectionIssueSeverity.REPEAT,
    RoomCorrectionIssueSeverity.REFUSE,
)
# the FIR versions as the design helpers name them
FIR_NAMES: dict[RoomCorrectionVariant, FIRVariant] = {
    RoomCorrectionVariant.DETAILED: "detailed",
    RoomCorrectionVariant.BASS_TIMING: "bass_timing",
    RoomCorrectionVariant.FULL_TIMING: "full_timing",
}
# the speakers a reflection follows, by the side the room advice names
REFLECTION_CHANNELS = {"left": ["FL"], "right": ["FR"]}


@dataclass
class SweepEvent:
    """One sweep in a schedule."""

    # seconds from the start of the signal
    start_s: float
    channel: str
    repeat: int
    # the seat's quieter sweep after the repeats of the first spot
    level_check: bool = False


@dataclass
class StimulusSignal:
    """A rendered signal that the player plays and whose recording the engine analyzes."""

    # float32 samples, one column per output channel
    audio: npt.NDArray[np.float32]
    sample_rate: int
    # JSON-safe description, stored next to the recording
    description: dict[str, Any]
    # the engine's own object for this signal, handed back for the analysis
    handle: Any = None
    sweeps: list[SweepEvent] = field(default_factory=list)
    repeats: int = 0
    # seconds from the start of the signal to the silence before the level check, if it has one
    level_check_s: float | None = None

    @property
    def duration(self) -> float:
        """Return the length of the signal in seconds."""
        return len(self.audio) / self.sample_rate


@dataclass
class StepResult:
    """The outcome of one check or one measured spot."""

    data: dict[str, Any]
    issues: list[RoomCorrectionIssue]
    handle: Any = None
    # the pilots faded in the silence before the sweeps
    faded: bool = False
    # how much later than scheduled the signal arrived in the recording, None when not heard
    marker_offset_s: float | None = None

    @property
    def ok(self) -> bool:
        """Return True when the step needs no repeat."""
        return not self.needs_repeat

    @property
    def needs_repeat(self) -> bool:
        """Return True when an issue asks to measure this step again."""
        return any(issue.severity in ISSUE_SEVERITIES_TO_REPEAT for issue in self.issues)


@dataclass
class LevelStepResult(StepResult):
    """The outcome of the level step, which also sets the sweep level."""

    sweep_level_dbfs: float | None = None
    # the change to the sweep level that reaches the wanted SNR, never above 0
    sweep_level_offset_db: float | None = None
    # the phone's gain control self-test
    self_test: RoomCorrectionSelfTest | None = None


@dataclass
class FIRDesign:
    """A designed FIR correction, ready to be stored as an impulse response."""

    # one column of taps per channel
    taps: npt.NDArray[np.float64]
    sample_rate: int
    latency_s: float


@dataclass(frozen=True)
class DesignOptions:
    """The design options of a result, which every version is designed with."""

    # correct above the bass even from fewer than 3 spots
    full_range: bool = False
    # correct every measured frequency whatever its confidence, with wider limits
    strong_correction: bool = False
    # trust the microphone fully from 20 Hz to 20 kHz
    ignore_mic_limits: bool = False
    # cut the bass modes that ring alike at every spot
    ringing_correction: bool = True
    # lift broad dips every spot agrees on by up to 6 dB
    dip_lift: bool = False
    # let the stereo pair cancel the modes it can
    pair_cancel: bool = False
    # boost no bass where the speaker was seen to process its own bass
    respect_speaker_bass: bool = True
    # play overtones of the notes too deep for the speakers, next to the correction, which is
    # the same with and without it
    virtual_bass: bool = False

    @classmethod
    def names(cls) -> list[str]:
        """Return the names of the options."""
        return [option.name for option in fields(cls)]

    def by_option(self) -> dict[str, bool]:
        """Return the value of every option as the API names it."""
        return asdict(self)


@dataclass
class VersionDesign:
    """One version designed for a target and design options."""

    # on the result's frequencies, per channel
    after_db: dict[str, FloatArray]
    # the first and last corrected frequency, and the runs between them left unchanged as the
    # corrected frequencies around each run
    corrected_range_hz: list[float] | None = None
    unchanged_ranges_hz: list[list[float]] = field(default_factory=list)
    # the broadband gain in `after_db` per channel, which shows outside the corrected range
    after_offset_db: dict[str, float] = field(default_factory=dict)
    peq_preamp_db: float = 0.0
    peq_bands: list[PEQBand] = field(default_factory=list)
    peq_channel_gain_db: dict[str, float] = field(default_factory=dict)
    # the FIR of the detailed and timing versions
    fir: FIRDesign | None = None
    # true stereo taps that follow the correction when the pair cancels modes:
    # FL to FL, FR to FR, FR to FL and FL to FR
    cross_feed: FIRDesign | None = None


@dataclass
class RoomResult:
    """Everything the session needs from the combined spots."""

    # the session's result without what depends on the design
    data: ResultData
    # every version the room allows, designed for the default target and options
    designs: dict[RoomCorrectionVariant, VersionDesign]
    # indexes into the spots that were combined, in index order
    spots_dropped: list[int]
    # what design_versions designs from and dump_room stores
    state: Any = None


def arrival_delays_s(centering: RoomCorrectionCentering | None) -> dict[str, float]:
    """Return how long a result holds the earlier speaker back, by speaker."""
    if not centering or not centering.delay_applied:
        return {}
    delay_s = centering.delay_ms / 1000
    return {"FL": delay_s} if delay_s > 0 else {"FR": -delay_s}


def is_quick(spots: int, options: DesignOptions) -> bool:
    """Return True when a result of this many spots corrects only the bass with these options."""
    return spots < SPREAD_MIN_SPOTS and not (options.full_range or options.strong_correction)


class Engine(Protocol):
    """The engine operations a session runs."""

    def build_schedule(
        self, channels: list[str], level_step: LevelStepResult, level_check: bool
    ) -> StimulusSignal:
        """
        Render the measurement schedule for the given speakers, at the level the level step set.

        :param channels: The speakers to measure.
        :param level_step: The phone check's level step result.
        :param level_check: Add one quieter sweep per speaker, to tell a chain whose tone
            depends on the level.
        """

    def build_level_step(self, channels: list[str]) -> StimulusSignal:
        """Render the pink noise level step of the phone check, the same on every speaker."""

    def build_live_noise(self, channels: list[str], seconds: float) -> StimulusSignal:
        """Render pink noise for setting the test volume, the same on every speaker."""

    def live_level(
        self, floor: npt.NDArray[np.float32], recording: npt.NDArray[np.float32], sample_rate: int
    ) -> LiveLevel:
        """Judge how well the phone hears the live pink noise over the room's own noise."""

    def quiet_check(self, recording: npt.NDArray[np.float32], sample_rate: int) -> StepResult:
        """Judge the background noise in a recording of silence."""

    def level_step_check(
        self, recording: npt.NDArray[np.float32], sample_rate: int, signal: StimulusSignal
    ) -> LevelStepResult:
        """Judge the recording of the level step."""

    def analyze_spot(
        self,
        recording: npt.NDArray[np.float32],
        sample_rate: int,
        schedule: StimulusSignal,
        earlier: dict[int, StepResult],
        faded_before: bool = False,
    ) -> StepResult:
        """
        Analyze the recording of one spot.

        :param earlier: The spots measured before, by index, to tell whether the phone moved.
        :param faded_before: The pilots faded before the sweeps at the last attempt of this spot.
        """

    def compute_result(
        self,
        spots: dict[int, StepResult],
        platform: str | None,
        mode: str,
        *,
        calibration: list[tuple[float, float]] | None = None,
        on_designing: Callable[[], None] | None = None,
    ) -> RoomResult:
        """
        Combine the spots of a "seat" or "room" session by index and design every version.

        :param spots: The analyzed spots by index.
        :param platform: The capture platform the spots were recorded with.
        :param mode: "seat" or "room".
        :param calibration: The (frequency in Hz, dB) points of the microphone calibration.
        :param on_designing: Called from the worker thread when the versions start to be designed.
        """

    def design_versions(
        self,
        state: Any,
        variants: list[RoomCorrectionVariant],
        target: TargetCurve,
        options: DesignOptions,
    ) -> dict[RoomCorrectionVariant, VersionDesign]:
        """
        Design versions for a target and design options from the room state of a result.

        The timing versions keep the all-pass designed for the default target with the same
        options.

        :param state: `RoomResult.state`, or what `load_room` returned.
        :param variants: The versions to design.
        :param target: The target to correct to.
        :param options: The design options.
        :raises ValueError: When a timing version is asked for without usable phase, or the pair
            cancel without modes to cancel.
        """

    def dump_room(self, state: Any, options: DesignOptions) -> dict[str, Any]:
        """
        Return the room state of a result as JSON-safe data.

        :param state: `RoomResult.state`, or what `load_room` returned.
        :param options: The design options whose all-passes to keep, the others are left out.
        """

    def forget(self, state: Any, options: DesignOptions) -> None:
        """
        Drop what the room state keeps for other design options than these and the defaults.

        :param state: `RoomResult.state`, or what `load_room` returned.
        :param options: The design options the result is designed for now.
        """

    def load_room(self, data: dict[str, Any]) -> Any:
        """Return the room state `dump_room` stored, raising ValueError when it is unusable."""

    def bass_limit_hz(self, state: Any) -> float:
        """
        Return the frequency the deepest of the speakers plays down to.

        :param state: `RoomResult.state`, or what `load_room` returned.
        """

    def follows_speaker(self, state: Any, options: DesignOptions) -> bool:
        """
        Return True when Neutral, Warm and Bright follow the speaker's own slope.

        :param state: `RoomResult.state`, or what `load_room` returned.
        :param options: The design options.
        """


class RoomCorrectionEngine(Engine):
    """The engine of `music_assistant.helpers.room_correction`."""

    @override
    def build_schedule(
        self, channels: list[str], level_step: LevelStepResult, level_check: bool
    ) -> StimulusSignal:
        check = level_step.handle
        spec = ScheduleSpec(
            channels=channels, level_dbfs=check.sweep_level_dbfs, fs=ANALYSIS_SAMPLE_RATE
        )
        if level_check:
            # the session plays it quieter by lowering the player's volume
            spec.level_check_db = 0.0
            spec.level_check_gap_s = LEVEL_CHECK_GAP_S
        if check.noisy_room:
            spec.sweep_l = NOISY_ROOM_SWEEP_L
        schedule = build_schedule(spec, check.pilot_freqs)
        return StimulusSignal(
            audio=schedule.audio,
            sample_rate=ANALYSIS_SAMPLE_RATE,
            description=schedule.to_dict(),
            handle=schedule,
            sweeps=[
                SweepEvent(
                    event.start_s,
                    event.channel,
                    max(event.repeat, 0),
                    level_check=event.repeat == -2,
                )
                for event in schedule.events
                if event.kind == "sweep"
            ],
            repeats=spec.repeats,
            level_check_s=min(
                (e.start_s - LEVEL_CHECK_GAP_S for e in schedule.events if e.repeat == -2),
                default=None,
            ),
        )

    @override
    def build_level_step(self, channels: list[str]) -> StimulusSignal:
        schedule = build_level_step(ANALYSIS_SAMPLE_RATE)
        return StimulusSignal(
            audio=np.tile(schedule.audio, (1, len(channels))),
            sample_rate=ANALYSIS_SAMPLE_RATE,
            description=schedule.to_dict(),
            handle=schedule,
        )

    @override
    def build_live_noise(self, channels: list[str], seconds: float) -> StimulusSignal:
        noise = build_live_noise(ANALYSIS_SAMPLE_RATE, seconds).astype(np.float32)
        return StimulusSignal(
            audio=np.tile(noise[:, None], (1, len(channels))),
            sample_rate=ANALYSIS_SAMPLE_RATE,
            description={"kind": "live_noise", "seconds": seconds},
        )

    @override
    def live_level(
        self, floor: npt.NDArray[np.float32], recording: npt.NDArray[np.float32], sample_rate: int
    ) -> LiveLevel:
        return live_level_check(floor, recording, sample_rate)

    @override
    def quiet_check(self, recording: npt.NDArray[np.float32], sample_rate: int) -> StepResult:
        check = quiet_check(recording, sample_rate)
        data = check.to_dict()
        return StepResult(data=data, issues=_issues(check.issues), handle=check)

    @override
    def level_step_check(
        self, recording: npt.NDArray[np.float32], sample_rate: int, signal: StimulusSignal
    ) -> LevelStepResult:
        check = level_step_check(recording, sample_rate, signal.handle)
        data = check.to_dict()
        return LevelStepResult(
            data=data,
            issues=_issues(check.issues),
            handle=check,
            sweep_level_dbfs=data["sweep_level_dbfs"],
            sweep_level_offset_db=data["sweep_level_offset_db"],
            # only the pilots of a spot recording show whether gain control was undone
            self_test=RoomCorrectionSelfTest(ok=not check.gain_control_detected)
            if check.gain_control_checked
            else None,
            marker_offset_s=check.marker_offset_s,
        )

    @override
    def analyze_spot(
        self,
        recording: npt.NDArray[np.float32],
        sample_rate: int,
        schedule: StimulusSignal,
        earlier: dict[int, StepResult],
        faded_before: bool = False,
    ) -> StepResult:
        spot = analyze_spot(recording, sample_rate, schedule.handle, faded_before)
        same_as = next(
            (index for index, step in sorted(earlier.items()) if same_spot(step.handle, spot)),
            None,
        )
        if same_as is not None:
            spot.issues.append(Issue("same_spot", "repeat", detail={"spot": same_as}))
        data = spot.to_dict()
        return StepResult(
            data=data,
            issues=_issues(spot.issues),
            handle=spot,
            faded=not spot.pilot_gate.passed and faded_before_sweeps_only(spot.pilot_gate),
            marker_offset_s=spot.marker_offset_s,
        )

    @override
    def compute_result(
        self,
        spots: dict[int, StepResult],
        platform: str | None,
        mode: str,
        *,
        calibration: list[tuple[float, float]] | None = None,
        on_designing: Callable[[], None] | None = None,
    ) -> RoomResult:
        handles = [spots[index].handle for index in sorted(spots)]
        combined = combine_spots(
            handles,
            seat_index=0 if SEAT_SPOT in spots else None,
            mic="ignore_mic_limits",
            mode="room" if mode == "room" else "seat",
            calibration_db=_calibration_db(calibration),
        )
        advice = room_advice([handles[i] for i in combined.spots_used], platform)
        return self._result(
            combined,
            "calibrated" if calibration is not None else "native",
            advice,
            on_designing,
            early_sound(handles[combined.spots_used[0]]),
        )

    @override
    def design_versions(
        self,
        state: Any,
        variants: list[RoomCorrectionVariant],
        target: TargetCurve,
        options: DesignOptions,
    ) -> dict[RoomCorrectionVariant, VersionDesign]:
        designs, _ = _design(state, variants, target, options)
        return designs

    @override
    def dump_room(self, state: Any, options: DesignOptions) -> dict[str, Any]:
        room = cast("_RoomState", state)
        return room.dump(room.allpass_prefix(options)).to_dict()

    @override
    def forget(self, state: Any, options: DesignOptions) -> None:
        cast("_RoomState", state).forget([options, DesignOptions()])

    @override
    def load_room(self, data: dict[str, Any]) -> Any:
        try:
            stored = StoredRoomState.from_dict(data)
        except LookupError as err:
            raise ValueError("unreadable room") from err
        return _RoomState.load(stored)

    @override
    def bass_limit_hz(self, state: Any) -> float:
        return bass_limit_hz(cast("_RoomState", state).room)

    @override
    def follows_speaker(self, state: Any, options: DesignOptions) -> bool:
        room = cast("_RoomState", state)
        return (
            room.mic_path(options) in SPEAKER_SLOPE_MICS
            and len(room.room.spots_used) >= SPREAD_MIN_SPOTS
        )

    def _result(
        self,
        combined: CombinedRoom,
        mic: MicPath,
        advice: list[dict[str, Any]],
        on_designing: Callable[[], None] | None = None,
        early: dict[str, dict[str, list[float]]] | None = None,
    ) -> RoomResult:
        """Design every version of a room combined with full microphone trust."""
        modes = room_modes(combined)
        state = _RoomState(combined, mic, modes, cancellable_modes(combined, modes))
        options = DesignOptions()
        view = state.view(options)
        if on_designing is not None:
            on_designing()
        variants = [v for v in VARIANTS if view.phase_usable or v not in PHASE_VARIANTS]
        designs, fir_designs = _design(state, variants, TargetCurve(), options)
        if state.pairs and view.phase_usable:
            # the pair's all-pass takes longest to design, so it is ready before anyone asks
            _design(state, list(PHASE_VARIANTS), TargetCurve(), replace(options, pair_cancel=True))
        room_data = view.room.to_dict()
        centering = stereo_centering(view.room, view.target(TargetCurve()), view.range_hi_hz)
        timing = (
            {
                channel: RoomCorrectionChannelTiming(
                    before_ms=round(fir_designs["bass_timing"].bass_delay_s[channel][0] * 1000, 1),
                    after_ms={
                        variant.value: round(
                            fir_designs[FIR_NAMES[variant]].bass_delay_s[channel][1] * 1000, 1
                        )
                        for variant in PHASE_VARIANTS
                    },
                )
                for channel in combined.channels
            }
            if view.phase_usable
            else None
        )
        return RoomResult(
            data=ResultData(
                freq_hz=room_data["freq_hz"],
                channels={
                    channel: ResultChannel(before_db=channel_data["mag_db"])
                    for channel, channel_data in room_data["channels"].items()
                },
                spots=len(combined.spots_used),
                phase_usable=view.phase_usable,
                timing=timing,
                ringing=_merged_ringing(ringing(combined, modes)),
                pair_cancel=bool(state.pairs),
                centering=(
                    RoomCorrectionCentering(
                        level_db=round(float(centering.level_db), 2),
                        delay_ms=round(float(centering.delay_s) * 1000, 3),
                        # a larger arrival difference is taken as a measuring error
                        delay_applied=combined.mode == "seat"
                        and ARRIVAL_ALIGN_MIN_S <= abs(centering.delay_s) <= ARRIVAL_ALIGN_MAX_S,
                    )
                    if centering is not None
                    else None
                ),
                reflections=[
                    RoomCorrectionReflection(
                        extra_cm=float(item["extra_cm"]),
                        channels=REFLECTION_CHANNELS.get(item["where"], list(combined.channels)),
                        spots=int(item["spots"]),
                        spots_total=int(item["spots_total"]),
                    )
                    for item in advice
                    if item["code"] == "reflection"
                ],
                speaker_bass=bool(speaker_bass_advice(combined)),
                early_sound={
                    channel: RoomCorrectionEarlySound(ms=curve["ms"], db=curve["db"])
                    for channel, curve in (early or {}).items()
                },
            ),
            designs=designs,
            spots_dropped=room_data["spots_dropped"],
            state=state,
        )


@dataclass
class _View:
    """A room as the trust options see it: confidence, corrected range and whether it is quick."""

    key: tuple[MicPath, bool, bool]
    room: CombinedRoom
    range_hi_hz: float
    quick: bool
    phase_usable: bool

    def centering_gain_db(self, target: TargetCurve) -> dict[str, float]:
        """Return the cut per channel that centers a stereo pair at the seat."""
        centering = stereo_centering(self.room, target, self.range_hi_hz)
        if centering is None or self.room.mode != "seat":
            return {}
        return {channel: round(gain, 2) for channel, gain in centering.gain_db.items()}

    def target(self, target: TargetCurve) -> TargetCurve:
        """Return `target`, for a phone's mic with the treble trend and its tilt on top."""
        if self.key[0] in SPEAKER_SLOPE_MICS:
            return target
        neutral_tilt = TARGET_PRESETS["neutral"].tilt_db_per_octave
        return replace(
            target,
            tilt_db_per_octave=neutral_tilt,
            tilt_on_top_db_per_octave=target.tilt_db_per_octave - neutral_tilt,
            follow_offset_db_per_octave=None,
            follow_treble_trend=True,
        )


@dataclass
class _RoomState:
    """What every version of a result is designed from, and the all-passes designed so far."""

    # combined with full microphone trust, the options weigh it by `mic`
    room: CombinedRoom
    mic: MicPath
    modes: dict[str, list[ModalBand]]
    pairs: list[PairCancel]
    # by view key, the design options that change the corrected IRs, and variant
    allpasses: dict[tuple[Any, ...], FloatArray] = field(default_factory=dict)
    views: dict[tuple[MicPath, bool, bool], _View] = field(default_factory=dict)

    def mic_path(self, options: DesignOptions) -> MicPath:
        """Return the mic path `options` trust the room as."""
        return "ignore_mic_limits" if options.ignore_mic_limits else self.mic

    def view(self, options: DesignOptions) -> _View:
        """Return the room as the trust options of `options` see it."""
        mic = self.mic_path(options)
        quick = is_quick(len(self.room.spots_used), options)
        key = (mic, quick, options.strong_correction)
        if key not in self.views:
            room = with_mic_prior(self.room, mic)
            if quick:
                room = replace(
                    room,
                    channels={
                        channel: replace(
                            data,
                            confidence=np.where(
                                room.freq_hz > QUICK_RESULT_HI_HZ, 0.0, data.confidence
                            ),
                        )
                        for channel, data in room.channels.items()
                    },
                )
            self.views[key] = _View(
                key,
                room,
                RANGE_HI_HZ_BY_MIC.get(mic, RANGE_HI_HZ),
                quick,
                all(channel.irs for channel in room.channels.values()),
            )
        return self.views[key]

    def allpass_prefix(self, options: DesignOptions) -> tuple[Any, ...]:
        """Return the key of the all-passes designed with `options`, without the variant."""
        view = self.view(options)
        dip_lift = options.dip_lift and len(view.room.spots_used) >= SPREAD_MIN_SPOTS
        return (
            *view.key,
            options.ringing_correction,
            dip_lift,
            options.pair_cancel,
            options.respect_speaker_bass,
        )

    def forget(self, kept: list[DesignOptions]) -> None:
        """Drop the views and all-passes of every design option but `kept`."""
        prefixes = {self.allpass_prefix(options) for options in kept}
        views = {prefix[:3] for prefix in prefixes}
        self.views = {key: view for key, view in self.views.items() if key in views}
        self.allpasses = {key: taps for key, taps in self.allpasses.items() if key[:-1] in prefixes}

    def cuts(
        self, options: DesignOptions
    ) -> tuple[dict[str, list[ModalBand]], dict[str, list[ModalBand]]]:
        """Return the modal cuts of `options`, and those whose level the rest leaves to them."""
        if not options.ringing_correction:
            return {}, {}
        if options.pair_cancel:
            return joint_modes(self.modes, self.pairs), self.modes
        return self.modes, self.modes

    def dump(self, allpass_prefix: tuple[Any, ...]) -> StoredRoomState:
        """Return the state as it is stored, IRs as 32 bit floats, with some all-passes."""
        return StoredRoomState(
            mic=self.mic,
            room=StoredCombinedRoom(
                freq_hz=_pack(self.room.freq_hz),
                fs=self.room.fs,
                mode=self.room.mode,
                spots_used=self.room.spots_used,
                channels={
                    channel: StoredRoomChannel(
                        mag_db=_pack(data.mag_db),
                        confidence=_pack(data.confidence),
                        delay_s=data.delay_s,
                        level_db=data.level_db,
                        onset_index=data.onset_index,
                        irs=[_pack(ir, "f4") for ir in data.irs],
                        spot_delays_s=data.spot_delays_s,
                        own_bass=None if data.own_bass is None else _pack(data.own_bass, "f4"),
                    )
                    for channel, data in self.room.channels.items()
                },
            ),
            modes=self.modes,
            pairs=[
                StoredPairCancel(
                    freq_hz=pair.freq_hz,
                    feed={channel: _pack(feed) for channel, feed in pair.feed.items()},
                    cut=pair.cut,
                    fraction=pair.fraction,
                    spread_db=pair.spread_db,
                    spread_deg=pair.spread_deg,
                    stable=pair.stable,
                )
                for pair in self.pairs
            ],
            allpasses=[
                StoredAllpass(key=list(key), taps=_pack(taps))
                for key, taps in self.allpasses.items()
                if key[:-1] == allpass_prefix
            ],
        )

    @classmethod
    def load(cls, stored: StoredRoomState) -> _RoomState:
        """Rebuild the state `dump` stored, raising ValueError when it is unusable."""
        if stored.format_version != ROOM_ENGINE_FORMAT_VERSION:
            raise ValueError("unknown room format")
        freq_hz = _unpack(stored.room.freq_hz)
        channels = {
            channel: RoomChannel(
                mag_db=_checked(_unpack(item.mag_db), len(freq_hz)),
                confidence=_checked(_unpack(item.confidence), len(freq_hz)),
                delay_s=item.delay_s,
                level_db=item.level_db,
                irs=[_unpack(ir) for ir in item.irs],
                onset_index=item.onset_index,
                spot_delays_s=item.spot_delays_s,
                own_bass=(
                    None
                    if item.own_bass is None
                    else _checked(_unpack(item.own_bass), len(freq_hz)) > 0
                ),
            )
            for channel, item in stored.room.channels.items()
        }
        if not channels:
            raise ValueError("a room without channels")
        room = CombinedRoom(
            freq_hz=freq_hz,
            channels=channels,
            spots_used=stored.room.spots_used,
            spots_dropped=[],
            fs=stored.room.fs,
            mode="room" if stored.room.mode == "room" else "seat",
            phase_usable=all(channel.irs for channel in channels.values()),
        )
        return cls(
            room=room,
            mic=stored.mic,
            modes=stored.modes,
            pairs=[
                PairCancel(
                    freq_hz=pair.freq_hz,
                    feed={channel: _unpack(feed) for channel, feed in pair.feed.items()},
                    cut=pair.cut,
                    fraction=pair.fraction,
                    spread_db=pair.spread_db,
                    spread_deg=pair.spread_deg,
                    stable=pair.stable,
                )
                for pair in stored.pairs
            ],
            allpasses={tuple(item.key): _unpack(item.taps) for item in stored.allpasses},
        )


@dataclass(kw_only=True)
class StoredRoomChannel(DataClassDictMixin):
    """A speaker of a stored room, its arrays packed by `_pack`."""

    mag_db: str
    confidence: str
    delay_s: float
    level_db: float
    onset_index: int
    irs: list[str]
    spot_delays_s: list[float]
    own_bass: str | None


@dataclass(kw_only=True)
class StoredCombinedRoom(DataClassDictMixin):
    """A stored room as its spots combined, its arrays packed by `_pack`."""

    freq_hz: str
    fs: int
    mode: str
    spots_used: list[int]
    channels: dict[str, StoredRoomChannel]


@dataclass(kw_only=True)
class StoredPairCancel(DataClassDictMixin):
    """A stored pair cancel design, its feed packed by `_pack`."""

    freq_hz: float
    feed: dict[str, str]
    cut: dict[str, tuple[float, float, float]]
    fraction: dict[str, float]
    spread_db: dict[str, float]
    spread_deg: dict[str, float]
    stable: bool


@dataclass(kw_only=True)
class StoredAllpass(DataClassDictMixin):
    """A stored all-pass, by its key in `_RoomState.allpasses`."""

    key: list[str | bool]
    taps: str


@dataclass(kw_only=True)
class StoredRoomState(DataClassDictMixin):
    """The room state `dump_room` stores."""

    format_version: int = ROOM_ENGINE_FORMAT_VERSION
    mic: MicPath
    room: StoredCombinedRoom
    modes: dict[str, list[ModalBand]]
    pairs: list[StoredPairCancel]
    allpasses: list[StoredAllpass]


def _design(
    state: _RoomState,
    variants: list[RoomCorrectionVariant],
    target: TargetCurve,
    options: DesignOptions,
) -> tuple[dict[RoomCorrectionVariant, VersionDesign], dict[FIRVariant, FIRVariantDesign]]:
    """Return `design_versions`, and the FIR designs as the helpers return them."""
    view = state.view(options)
    if options.pair_cancel and not state.pairs:
        raise ValueError("the pair cancels no mode")
    if not view.phase_usable and any(v in PHASE_VARIANTS for v in variants):
        raise ValueError("the timing versions need usable phase")
    modes, offset_modes = state.cuts(options)
    allpass_key = state.allpass_prefix(options)
    # with fewer spots the spread cannot tell a dip every spot shares
    dip_lift = allpass_key[4]
    target = view.target(target)
    channel_gain_db = view.centering_gain_db(target)
    ui = slice(None, None, UI_DECIMATION)
    freqs = view.room.freq_hz[ui]
    before = {channel: data.mag_db[ui] for channel, data in view.room.channels.items()}
    corrections = desired_corrections(
        view.room,
        target,
        view.range_hi_hz,
        strong_correction=options.strong_correction,
    )
    shares = [correction.weight - WEIGHT_FLOOR for correction in corrections.values()]
    corrected = np.min(shares, axis=0)[ui] >= CORRECTED_SHARE
    ranges = _corrected_ranges(freqs, corrected)
    # what changes outside the corrected range without the shelves on top
    unchanged = {
        channel: before[channel] + correction.shelves_db(freqs, view.room.fs)
        for channel, correction in corrections.items()
    }

    def after_offset_db(after_db: dict[str, FloatArray]) -> dict[str, float]:
        if corrected.all():
            return {}
        return {
            channel: float(np.median((after - unchanged[channel])[~corrected]))
            for channel, after in after_db.items()
        }

    cross_feed = None
    taps = None
    feed_db: dict[str, FloatArray] = {}
    if options.pair_cancel:
        feed_db = cross_feed_change_db(view.room, state.pairs, freqs)
        taps = cross_feed_taps(state.pairs)
        cross_feed = FIRDesign(
            taps=taps,
            sample_rate=view.room.fs,
            latency_s=0.0,
        )
    out: dict[RoomCorrectionVariant, VersionDesign] = {}
    if RoomCorrectionVariant.OFF in variants:
        out[RoomCorrectionVariant.OFF] = VersionDesign(after_db=before)
    if RoomCorrectionVariant.PARAMETRIC in variants:
        peq = fit_peq(
            view.room,
            target,
            range_hi_hz=view.range_hi_hz,
            strong_correction=options.strong_correction,
            modes=modes,
            offset_modes=offset_modes,
            dip_lift=dip_lift,
            respect_speaker_bass=options.respect_speaker_bass,
            cross_feed=taps,
        ).to_dict()
        # rounded as the helpers report them
        bands = [PEQBand(**band) for band in peq["bands"]]
        after_db = {
            channel: mag_db
            + peq_response_db(bands, peq["preamp_db"], channel, freqs, ANALYSIS_SAMPLE_RATE)
            + channel_gain_db.get(channel, 0.0)
            + feed_db.get(channel, 0.0)
            for channel, mag_db in before.items()
        }
        out[RoomCorrectionVariant.PARAMETRIC] = VersionDesign(
            after_db=after_db,
            **ranges,
            after_offset_db=after_offset_db(after_db),
            peq_preamp_db=peq["preamp_db"],
            peq_bands=bands,
            peq_channel_gain_db=channel_gain_db,
            cross_feed=cross_feed,
        )
    fir_variants: list[FIRVariant] = [FIR_NAMES[v] for v in FIR_VARIANTS if v in variants]
    if not fir_variants:
        return out, {}
    kwargs: dict[str, Any] = {
        "range_hi_hz": view.range_hi_hz,
        "strong_correction": options.strong_correction,
        "modes": modes,
        "offset_modes": offset_modes,
        "dip_lift": dip_lift,
        "respect_speaker_bass": options.respect_speaker_bass,
        "cross_feed": taps,
    }
    allpasses = {
        variant: allpass
        for variant in fir_variants
        if (allpass := state.allpasses.get((*allpass_key, variant))) is not None
    }
    missing: list[FIRVariant] = [v for v in fir_variants if v != "detailed" and v not in allpasses]
    default = view.target(TargetCurve())
    if missing and target != default:
        for variant, design in design_firs(
            view.room,
            missing,
            default,
            channel_gain_db=view.centering_gain_db(default),
            **kwargs,
        ).items():
            if design.allpass is not None:
                allpasses[variant] = state.allpasses[(*allpass_key, variant)] = design.allpass
    fir_designs = design_firs(
        view.room,
        fir_variants,
        target,
        channel_gain_db=channel_gain_db,
        allpasses=allpasses,
        **kwargs,
    )
    for variant, design in fir_designs.items():
        if design.allpass is not None:
            state.allpasses.setdefault((*allpass_key, variant), design.allpass)
        after_db = {
            channel: mag_db
            + fir_response_db(
                design.taps[:, design.channels.index(channel)].astype(np.float64),
                freqs,
                design.fs,
            )
            + feed_db.get(channel, 0.0)
            for channel, mag_db in before.items()
        }
        out[RoomCorrectionVariant(variant)] = VersionDesign(
            after_db=after_db,
            **ranges,
            after_offset_db=after_offset_db(after_db),
            fir=_fir_design(design),
            cross_feed=cross_feed,
        )
    return out, fir_designs


def _corrected_ranges(freqs: FloatArray, corrected: npt.NDArray[np.bool_]) -> dict[str, Any]:
    """Return the corrected range and the runs left unchanged in it as `VersionDesign` fields."""
    indexes = np.flatnonzero(corrected)
    if not len(indexes):
        return {}
    low, high = int(indexes[0]), int(indexes[-1])
    unchanged = ~corrected[low : high + 1]
    edges = np.flatnonzero(np.diff(np.concatenate([[0], unchanged.astype(int), [0]])))
    return {
        "corrected_range_hz": [float(freqs[low]), float(freqs[high])],
        "unchanged_ranges_hz": [
            [float(freqs[low + start - 1]), float(freqs[low + end])]
            for start, end in zip(edges[::2], edges[1::2], strict=True)
        ],
    }


def _merged_ringing(entries: list[dict[str, Any]]) -> list[RoomCorrectionRingingMode]:
    """Return one ringing entry per mode, the same mode of other channels merged in."""
    merged: list[dict[str, Any]] = []
    for entry in sorted(entries, key=lambda item: float(item["freq_hz"])):
        same = next(
            (
                item
                for item in merged
                if entry["channel"] not in item["channels"]
                and abs(item["freq_hz"] - entry["freq_hz"]) <= SAME_MODE_HZ
            ),
            None,
        )
        if same is None:
            merged.append(
                {
                    "freq_hz": entry["freq_hz"],
                    "channels": [entry["channel"]],
                    "before_s": entry["before_s"],
                    "after_s": entry["after_s"],
                }
            )
            continue
        same["channels"].append(entry["channel"])
        if entry["before_s"] > same["before_s"]:
            same["freq_hz"], same["before_s"] = entry["freq_hz"], entry["before_s"]
        same["after_s"] = max(same["after_s"], entry["after_s"])
    return [
        RoomCorrectionRingingMode(
            freq_hz=float(item["freq_hz"]),
            channels=item["channels"],
            before_s=float(item["before_s"]),
            after_s=float(item["after_s"]),
        )
        for item in merged
    ]


def _pack(values: npt.ArrayLike, kind: str = "f8") -> str:
    """Return an array as base64 of little endian floats, prefixed with their kind."""
    raw = np.asarray(values, dtype=f"<{kind}").tobytes()
    return f"{kind}:{base64.b64encode(raw).decode()}"


def _unpack(text: str) -> FloatArray:
    """Return an array `_pack` stored, raising ValueError when it is not one."""
    kind, payload = text.split(":", 1)
    if kind not in ("f4", "f8"):
        raise ValueError(f"unknown array kind {kind}")
    values = np.frombuffer(base64.b64decode(payload, validate=True), dtype=f"<{kind}")
    if not np.all(np.isfinite(values)):
        raise ValueError("array with non-finite values")
    return values.astype(np.float64)


def _checked(values: FloatArray, length: int) -> FloatArray:
    """Return `values`, raising ValueError when it does not have `length` entries."""
    if len(values) != length:
        raise ValueError(f"{len(values)} values where {length} were expected")
    return values


def _fir_design(design: FIRVariantDesign) -> FIRDesign:
    """Return a designed FIR variant as the session stores it."""
    return FIRDesign(
        taps=np.asarray(design.taps, dtype=np.float64),
        sample_rate=design.fs,
        latency_s=design.latency_s,
    )


def _issues(issues: list[Issue]) -> list[RoomCorrectionIssue]:
    """Return engine issues as the session sends them."""
    sent = []
    for issue in issues:
        spot = issue.detail.get("spot")
        cause = issue.detail.get("cause")
        ranges_hz = issue.detail.get("ranges_hz")
        sent.append(
            RoomCorrectionIssue(
                code=RoomCorrectionIssueCode(issue.code),
                severity=RoomCorrectionIssueSeverity(issue.severity),
                channel=issue.channel,
                spot=None if spot is None else int(spot),
                cause=None if cause is None else RoomCorrectionNoiseCause(cause),
                ranges_hz=(
                    None
                    if ranges_hz is None
                    else [[float(hz) for hz in band] for band in ranges_hz]
                ),
            )
        )
    return sent


def _calibration_db(
    calibration: list[tuple[float, float]] | None,
) -> npt.NDArray[np.float64] | None:
    """Return a microphone calibration on FREQ_HZ, held flat outside the range it covers."""
    if calibration is None:
        return None
    freq_hz, db = np.asarray(calibration, dtype=np.float64).T
    curve: npt.NDArray[np.float64] = np.interp(np.log2(FREQ_HZ), np.log2(freq_hz), db)
    return curve
