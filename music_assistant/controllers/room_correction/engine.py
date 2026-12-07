"""The measurement engine as seen by the session: test signals, checks and analysis."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, override

import numpy as np
from music_assistant_models.dsp import AudioChannel
from music_assistant_models.room_correction import (
    RoomCorrectionIssue,
    RoomCorrectionIssueCode,
    RoomCorrectionIssueSeverity,
    RoomCorrectionNoiseCause,
    RoomCorrectionSelfTest,
)

from music_assistant.helpers.room_correction.analysis import analyze_spot
from music_assistant.helpers.room_correction.checks import (
    faded_before_sweeps_only,
    level_step_check,
    live_level_check,
    quiet_check,
)
from music_assistant.helpers.room_correction.combine import same_spot
from music_assistant.helpers.room_correction.models import Issue, LiveLevel, ScheduleSpec
from music_assistant.helpers.room_correction.stimulus import (
    build_level_step,
    build_live_noise,
    build_schedule,
)

from .constants import ANALYSIS_SAMPLE_RATE

if TYPE_CHECKING:
    import numpy.typing as npt

# sweep rate L in seconds for a room the level step found noisy
NOISY_ROOM_SWEEP_L = 1.0
# the silence before the sweep that checks the chain for level dependence, the session lowers
# the player's volume in it
LEVEL_CHECK_GAP_S = 3.0

ISSUE_SEVERITIES_TO_REPEAT = (
    RoomCorrectionIssueSeverity.REPEAT,
    RoomCorrectionIssueSeverity.REFUSE,
)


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
            self_test=RoomCorrectionSelfTest(ok=not check.gain_control_detected),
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
                channel=None if issue.channel is None else AudioChannel(issue.channel),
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
