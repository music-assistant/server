"""The measuring steps of a room correction session: phone check, live level, spots and analysis."""

from __future__ import annotations

import asyncio
import math
import os
from contextlib import suppress
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from music_assistant_models.errors import ActionUnavailable, InvalidCommand, MusicAssistantError
from music_assistant_models.room_correction import (
    RoomCorrectionChecks,
    RoomCorrectionIssue,
    RoomCorrectionIssueCode,
    RoomCorrectionLevelCheck,
    RoomCorrectionLevelHint,
    RoomCorrectionLiveLevel,
    RoomCorrectionProgress,
    RoomCorrectionProgressStage,
    RoomCorrectionQuietCheck,
    RoomCorrectionQuietLive,
    RoomCorrectionSpot,
    RoomCorrectionSpotHint,
    RoomCorrectionSpotStatus,
    RoomCorrectionSweep,
)

from music_assistant.helpers.room_correction.analysis import NOISY_SNR_DB
from music_assistant.helpers.room_correction.combine import SEAT_SPOT

from . import audio_utils
from .constants import (
    ANALYSIS_SAMPLE_RATE,
    IDLE_STATES,
    LEVEL_CHECK_SETTLE_SECONDS,
    LEVEL_CHECK_VOLUME_AT_SECONDS,
    LEVEL_CHECK_VOLUME_STEPS,
    LIVE_LEVEL_FLOOR_OFFSET_SECONDS,
    LIVE_LEVEL_FLOOR_SECONDS,
    LIVE_LEVEL_LEAD_IN_SECONDS,
    LIVE_LEVEL_SECONDS,
    LIVE_LEVEL_UPDATE_SECONDS,
    LIVE_LEVEL_WINDOW_SECONDS,
    MOVE_SECONDS,
    PROGRESS_UPDATE_SECONDS,
    QUIET_CHECK_SECONDS,
    REFERENCE_SPOT_ANALYSIS_SECONDS,
    SIGNAL_HEAD_MARGIN_SECONDS,
    SIGNAL_LEAD_IN_SECONDS,
    SIGNAL_TAIL_AFTER_DELAY_SECONDS,
    SIGNAL_TAIL_SECONDS,
    SPOT_HINTS,
    SPOTS_MAX,
    SPOTS_RECOMMENDED,
    VOLUME_LOWER_ADVICE_DB,
    ErrorCode,
    SessionState,
    api_error,
)
from .player_control import PlayerControl
from .profiles import write_json
from .session_base import StepError

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    import numpy as np
    import numpy.typing as npt
    from music_assistant_models.room_correction import RoomCorrectionSession as SessionModel

    from .capture import CaptureConnection
    from .engine import Engine, LevelStepResult, StepResult, StimulusSignal
    from .models import StoredCalibration


class Measuring(PlayerControl):
    """The measuring steps of a session: the phone check, the live level and the spots."""

    def __init__(
        self,
        *args: Any,
        engine: Engine,
        channels: list[str],
        calibration: StoredCalibration | None = None,
        keep_recordings: bool = False,
        **kwargs: Any,
    ) -> None:
        """
        Initialize the measuring steps of the session.

        :param engine: The measurement engine.
        :param channels: The speakers to measure.
        :param calibration: The stored calibration of the microphone with its curve, None for a
            microphone without one.
        :param keep_recordings: Keep the recordings with the session folder.
        """
        super().__init__(*args, **kwargs)
        self.engine = engine
        self.channels = channels
        self.calibration = calibration
        self.keep_recordings = keep_recordings
        # the spot to measure next
        self.next_spot = 0
        self.spots_recommended = SPOTS_RECOMMENDED[self.mode]
        self.spots_max = SPOTS_MAX[self.mode]
        self.spots: list[RoomCorrectionSpot] = []
        self.checks = RoomCorrectionChecks()
        self.issues: list[RoomCorrectionIssue] = []
        self.sweep: RoomCorrectionSweep | None = None
        self.live_level: RoomCorrectionLiveLevel | None = None
        self._task: asyncio.Task[None] | None = None
        self._phone_checked = False
        self._level_result: LevelStepResult | None = None
        # how long the player took to start each signal that was heard, the latest last
        self._start_delays: list[float] = []
        self._level_stop = asyncio.Event()
        self._measure_after_level = False
        self._schedule: StimulusSignal | None = None
        self._seat_schedule: StimulusSignal | None = None
        self._spots_ok: dict[int, StepResult] = {}
        # the kept spot the user measures again next
        self._again: int | None = None
        # the spots whose last attempt faded the pilots before the sweeps
        self._faded_spots: set[int] = set()
        # spot analyses run in the background one at a time, in recording order
        self._analyses: list[asyncio.Task[None]] = []
        # the loop times the running step started and its recording ends, and the running
        # analysis of a spot started
        self._measure_start: float | None = None
        self._recording_end: float | None = None
        self._analysis_started: float | None = None
        self._ticker: asyncio.Task[None] | None = None

    @property
    def can_measure(self) -> bool:
        """Return True when `session/measure` can start the next step."""
        return (
            self.state in (SessionState.LEVEL, *IDLE_STATES)
            and self._capture_connected
            and self.next_spot < self.spots_max
        )

    @property
    def can_set_volume(self) -> bool:
        """Return True while the test volume can change, until the first spot is kept."""
        return (
            self.state in (SessionState.WAITING_FOR_MIC, SessionState.LEVEL, *IDLE_STATES)
            and not self._spots_kept
        )

    @property
    def can_start_level(self) -> bool:
        """Return True when the volume step's noise can play, until the first spot is kept."""
        return self.state in IDLE_STATES and not self._spots_kept and self._capture_connected

    @property
    def can_skip(self) -> bool:
        """Return True when the current spot can be left out."""
        return self.state in IDLE_STATES and self._phone_checked and self.next_spot < self.spots_max

    @property
    def can_continue_anyway(self) -> bool:
        """Return True when the user may go past a refused phone check or spot."""
        if self.state not in IDLE_STATES:
            return False
        return self._phone_check_refused or self._current_spot_refused

    def snapshot(self) -> SessionModel:
        """Return the session as the API sends it."""
        return replace(
            super().snapshot(),
            channels=list(self.channels),
            next_spot=self.next_spot,
            spots_recommended=self.spots_recommended,
            spots_max=self.spots_max,
            spot_hint=self._spot_hint(),
            phone_checked=self._phone_checked,
            can_measure=self.can_measure,
            can_set_volume=self.can_set_volume,
            can_start_level=self.can_start_level,
            can_skip=self.can_skip,
            can_continue_anyway=self.can_continue_anyway,
            volume=self.volume,
            measurement_seconds_left=self._measurement_seconds_left(),
            calibration=self.calibration.to_model() if self.calibration else None,
            checks=self.checks,
            issues=self.issues,
            spots=self.spots,
            sweep=self.sweep,
            live_level=self.live_level,
            progress=self._progress(),
            recordings_kept=self.keep_recordings,
        )

    def measure(self) -> None:
        """Start the next step: the phone check first, then each spot."""
        if self.state == SessionState.LEVEL:
            self._measure_after_level = True
            self._level_stop.set()
            return
        self._require_state(IDLE_STATES)
        if self.next_spot >= self.spots_max:
            raise api_error(InvalidCommand, ErrorCode.INVALID_STATE)
        if not self._capture_connected:
            raise api_error(ActionUnavailable, ErrorCode.NO_CAPTURE)
        self._require_playable()
        self._start(self._run_spot if self._phone_checked else self._run_phone_check)

    def set_volume(self, volume: int) -> None:
        """
        Change the test volume, which needs the phone check again.

        :param volume: The new test volume.
        """
        if not self.can_set_volume:
            raise api_error(InvalidCommand, ErrorCode.INVALID_STATE)
        self.volume = volume
        self._phone_checked = False
        self._level_result = None
        self.checks = RoomCorrectionChecks()
        self.issues = []
        # before the noise plays, what the player plays may still be the user's music
        if self.state == SessionState.LEVEL and self._signal_plays:
            # sent also when the player reports it, as an earlier choice may still be on its way
            self.mass.create_task(self._change_volume(volume))
        self._notify()

    def set_calibration(self, calibration: StoredCalibration | None) -> None:
        """
        Change the calibration of the microphone, before the first spot is kept.

        :param calibration: The stored calibration with its curve, None for a microphone without
            one.
        """
        self._require_state((SessionState.WAITING_FOR_MIC, SessionState.LEVEL, *IDLE_STATES))
        if self._spots_kept:
            raise api_error(InvalidCommand, ErrorCode.INVALID_STATE)
        self.calibration = calibration
        self._notify()

    def start_level(self) -> None:
        """Play pink noise for a minute or until stopped, judging live how well the phone hears it."""
        self._require_state(IDLE_STATES)
        if self._spots_kept:
            raise api_error(InvalidCommand, ErrorCode.INVALID_STATE)
        if not self._capture_connected:
            raise api_error(ActionUnavailable, ErrorCode.NO_CAPTURE)
        self._require_playable()
        self.issues = []
        self.live_level = None
        self._level_stop = asyncio.Event()
        self._measure_after_level = False
        self._start(self._run_live_level)

    def stop_level(self) -> None:
        """Stop the pink noise of the live level step."""
        self._require_state((SessionState.LEVEL,))
        self._level_stop.set()

    def measure_again(self, index: int) -> None:
        """
        Make a kept spot the one to measure next, the next measurement replaces its recording.

        :param index: The spot.
        """
        self._require_state(IDLE_STATES)
        if self._spot_to_repeat is not None or not any(
            item.index == index and item.status == RoomCorrectionSpotStatus.OK
            for item in self.spots
        ):
            raise api_error(InvalidCommand, ErrorCode.INVALID_STATE)
        self._again = index
        self.issues = []
        self._advance()
        self._notify()

    def skip_spot(self) -> None:
        """Leave out the current spot, or keep a kept spot asked for again, and move to the next."""
        if not self.can_skip:
            raise api_error(InvalidCommand, ErrorCode.INVALID_STATE)
        if self.next_spot == self._again:
            self._again = None
        else:
            self._record_spot(self.next_spot, RoomCorrectionSpotStatus.DROPPED, [])
        self.issues = []
        self._advance()
        self._spot_done()

    def continue_anyway(self) -> None:
        """
        Go past a refused phone check or spot, keeping its recording.

        A refused spot is marked failed and left out of the result.
        """
        if not self.can_continue_anyway:
            raise api_error(InvalidCommand, ErrorCode.INVALID_STATE)
        self.issues = []
        if self._phone_check_refused:
            self._set_state(SessionState.PHONE_CHECK)
            self._start(self._accept_phone_check)
            return
        entry = next(item for item in self.spots if item.index == self.next_spot)
        self._record_spot(entry.index, RoomCorrectionSpotStatus.FAILED, entry.issues)
        self._advance()
        self._spot_done()

    async def cancel(self, resume_music: bool = True) -> None:
        """
        Stop whatever runs, put the player back as it was and end the session.

        :param resume_music: Also resume the music that measuring stopped.
        """
        try:
            await self._stop(resume_music)
        except Exception:
            # no command reaches the session any more, so it ends and lets the microphone go
            await super().cancel()
            raise
        await super().cancel()

    @property
    def _calibration_curve(self) -> list[tuple[float, float]] | None:
        """Return the (frequency in Hz, dB) points of the microphone calibration, if any."""
        return self.calibration.curve if self.calibration else None

    @property
    def _phone_check_refused(self) -> bool:
        return not self._phone_checked and self._level_result is not None

    @property
    def _current_spot_refused(self) -> bool:
        return any(
            item.index == self.next_spot and item.status == RoomCorrectionSpotStatus.REPEAT
            for item in self.spots
        )

    @property
    def _spot_to_repeat(self) -> int | None:
        """Return the lowest spot whose analysis asked for a repeat, None when there is none."""
        return min(
            (item.index for item in self.spots if item.status == RoomCorrectionSpotStatus.REPEAT),
            default=None,
        )

    @property
    def _start_delay_s(self) -> float | None:
        """Return how long the player took to start the last signal heard, None before one was."""
        return self._start_delays[-1] if self._start_delays else None

    @property
    def _tail_s(self) -> float:
        """Return how long a recording runs past the end of its signal."""
        if not self._start_delays:
            return SIGNAL_TAIL_SECONDS
        slowest = max(self._start_delays)
        # a later start may be slower again by as much as the starts differed so far
        spread = slowest - min(self._start_delays)
        return slowest + spread + SIGNAL_TAIL_AFTER_DELAY_SECONDS

    @property
    def _spots_kept(self) -> int:
        """Return how many spots the result is computed from, those still analyzed included."""
        return sum(
            item.status in (RoomCorrectionSpotStatus.OK, RoomCorrectionSpotStatus.ANALYZING)
            for item in self.spots
        )

    def _start(self, step: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """
        Run a step in the background.

        :raises InvalidCommand: While another step still runs, which the state shows only later.
        """
        if self._task is not None and not self._task.done():
            raise api_error(InvalidCommand, ErrorCode.INVALID_STATE)
        # cleared before the step runs, which may set one of its own and still end normally
        if self.error is not None:
            self.error = None
            self._notify()
        self._task = self.mass.create_task(self._run_step(step))

    async def _run_step(self, step: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """Run a step, turning its failure into the session's error."""
        self._take_over_anew()
        try:
            await step()
        except StepError as err:
            self.error = err.code
            self._advance()
            self._set_state(self._idle_state())
        # a step runs in the background, so any error must still end the session
        except Exception:
            self.logger.exception("Room correction session %s failed", self.session_id)
            await self._fail()

    async def _fail(self) -> None:
        """End the session after an unexpected error, with the player back as it was."""
        self._stop_analyses()
        try:
            await self._end_measuring()
        # the session still has to end and let the microphone go
        except Exception:
            self.logger.exception("Could not give player %s back as it was", self.player_id)
        self.error = ErrorCode.ANALYSIS_FAILED
        self._set_state(SessionState.FAILED)
        await self._end_capture({"type": "error", "code": self.error})

    async def _stop(self, resume_music: bool) -> None:
        """
        Stop whatever runs and put the player back as it was.

        :param resume_music: Also resume the music that measuring stopped.
        """
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.wait([self._task])
        self._stop_analyses()
        if self._ticker is not None:
            self._ticker.cancel()
        await self._end_measuring(resume_music)

    async def _run_phone_check(self) -> None:
        """Run the quiet check and the level step, then render the sweep schedule."""
        self.issues = []
        self.live_level = None
        capture = self._connected_capture()
        level_signal = await asyncio.to_thread(self.engine.build_level_step, self.channels)
        await self._stop_player()
        start = asyncio.get_running_loop().time()
        self._measure_start = start
        self._recording_end = (
            start
            + QUIET_CHECK_SECONDS
            + SIGNAL_LEAD_IN_SECONDS
            + level_signal.duration
            + self._tail_s
        )
        # the mark follows the sweep level of an earlier check, a fixed level would differ per phone
        sweep_dbfs = self._level_result.sweep_level_dbfs if self._level_result else None
        self.checks = replace(
            self.checks,
            quiet_live=RoomCorrectionQuietLive(
                limit_dbfs=None if sweep_dbfs is None else sweep_dbfs - NOISY_SNR_DB
            ),
        )
        self._set_state(SessionState.PHONE_CHECK)
        try:
            quiet_recording = await capture.record(start, start + QUIET_CHECK_SECONDS)
        finally:
            self.checks = replace(self.checks, quiet_live=None)
        self._notify()
        # each kept as soon as it is there, so a later failure costs no recording
        await self._store("check_quiet", quiet_recording)
        level_recording = await self._play_and_record(level_signal)
        await self._store("check_level", level_recording)
        quiet = await self.controller.run_engine(
            partial(self.engine.quiet_check, quiet_recording, ANALYSIS_SAMPLE_RATE)
        )
        await self._store("check_quiet", data=quiet.data)
        level = await self.controller.run_engine(
            partial(
                self.engine.level_step_check, level_recording, ANALYSIS_SAMPLE_RATE, level_signal
            )
        )
        await self._store("check_level", data=level.data)
        self.checks = RoomCorrectionChecks(
            quiet=RoomCorrectionQuietCheck(ok=quiet.ok),
            level=RoomCorrectionLevelCheck(ok=level.ok, hint=_volume_hint(level)),
            self_test=level.self_test,
        )
        self.issues = [*quiet.issues, *level.issues]
        self._level_result = level
        self._note_start_delay(level)
        if quiet.needs_repeat or level.needs_repeat:
            self._phone_checked = False
            self._set_state(self._idle_state())
            return
        await self._accept_phone_check()

    async def _accept_phone_check(self) -> None:
        """Render the sweep schedules at the level the last phone check set, the seat's first."""
        assert self._level_result is not None
        self._phone_checked = True
        self._seat_schedule = await asyncio.to_thread(
            self.engine.build_schedule, self.channels, self._level_result, True
        )
        self._schedule = await asyncio.to_thread(
            self.engine.build_schedule, self.channels, self._level_result, False
        )
        await self._store("schedule", self._seat_schedule.audio, self._seat_schedule.description)
        self._set_state(self._idle_state())

    async def _run_live_level(self) -> None:
        """Play pink noise and report the phone's level until stopped, then run a waiting step."""
        self._set_state(SessionState.LEVEL)
        capture = self._connected_capture()
        loop = asyncio.get_running_loop()
        begin = loop.time()
        noise = await asyncio.to_thread(
            self.engine.build_live_noise, self.channels, LIVE_LEVEL_SECONDS
        )
        curve = []
        heard = False
        async with self._playing(noise, LIVE_LEVEL_LEAD_IN_SECONDS) as start:
            floor_start = start + LIVE_LEVEL_FLOOR_OFFSET_SECONDS
            floor = await capture.record(floor_start, floor_start + LIVE_LEVEL_FLOOR_SECONDS)
            noise_start = start + LIVE_LEVEL_LEAD_IN_SECONDS
            end = noise_start + noise.duration
            while not self._level_stop.is_set() and loop.time() < end:
                with suppress(TimeoutError):
                    async with asyncio.timeout(LIVE_LEVEL_UPDATE_SECONDS):
                        await self._level_stop.wait()
                now = loop.time()
                if now < noise_start + LIVE_LEVEL_WINDOW_SECONDS or self._level_stop.is_set():
                    continue
                try:
                    recording = await capture.record(now - LIVE_LEVEL_WINDOW_SECONDS, now)
                except StepError:
                    # a phone that is gone by now was no longer needed once the noise was to stop
                    if self._level_stop.is_set():
                        break
                    raise
                level = await asyncio.to_thread(
                    self.engine.live_level, floor, recording, ANALYSIS_SAMPLE_RATE
                )
                player = self.mass.players.get_player(self.player_id)
                curve.append(
                    {
                        "t": round(now - noise_start, 2),
                        **asdict(level),
                        "volume": self.volume,
                        "reported": player is not None and player.state.volume_level == self.volume,
                    }
                )
                # a player that still starts is no reason to raise its volume
                heard = heard or level.hint != "not_heard"
                if heard or now >= noise_start + self._tail_s:
                    self.live_level = RoomCorrectionLiveLevel(
                        snr_db=float(level.snr_db),
                        hint=RoomCorrectionLevelHint(level.hint),
                        seconds_left=max(0, round(end - now)),
                    )
                    self._notify()
            stopped = loop.time()
        if self.live_level is not None:
            self.live_level = replace(self.live_level, timed_out=not self._level_stop.is_set())
        if self.keep_recordings:
            # the level stands without its recording, which a phone that is gone by now cannot give
            with suppress(StepError):
                await self._store(
                    "live_level",
                    await capture.record(begin, stopped),
                    {
                        "floor_start": floor_start - begin,
                        "floor_seconds": LIVE_LEVEL_FLOOR_SECONDS,
                        "noise_start": noise_start - begin,
                        "curve": curve,
                    },
                )
        if self._measure_after_level:
            self._measure_after_level = False
            await self._run_phone_check()
            return
        self._set_state(self._idle_state())

    async def _run_spot(self) -> None:
        """Record the current spot, the seat with the level check, and analyze it."""
        self.issues = []
        index = self.next_spot
        schedule = self._seat_schedule if index == SEAT_SPOT else self._schedule
        assert schedule is not None
        self._measure_start = asyncio.get_running_loop().time()
        # an estimate until the signal plays
        self._recording_end = (
            self._measure_start + SIGNAL_LEAD_IN_SECONDS + schedule.duration + self._tail_s
        )
        self._set_state(SessionState.MEASURING)
        recording = await self._play_and_record(schedule)
        await self._store(f"pos{index}", recording)
        if index == self._again:
            self._again = None
        self._record_spot(index, RoomCorrectionSpotStatus.ANALYZING, [])
        self._spots_ok.pop(index, None)
        earlier = self._analyses[-1] if self._analyses else None
        self._analyses.append(
            self.mass.create_task(self._analyze_spot(index, recording, schedule, earlier))
        )
        self._advance()
        self._spot_done()

    def _spot_done(self) -> None:
        """Wait for the next spot to be measured."""
        self._set_state(SessionState.SPOT_DONE)

    async def _analyze_spot(
        self,
        index: int,
        recording: npt.NDArray[np.float32],
        schedule: StimulusSignal,
        earlier: asyncio.Task[None] | None,
    ) -> None:
        """
        Analyze a recorded spot once the spots recorded before it are analyzed.

        :param index: The spot.
        :param recording: Its recording.
        :param schedule: The signal it played.
        :param earlier: The analysis of the spot recorded before it.
        """
        try:
            # the spot before it is kept or refused by then, which this analysis goes by
            if earlier is not None:
                await asyncio.wait([earlier])
            result = await self._analyze(recording, schedule, index in self._faded_spots)
            await self._store(f"pos{index}", data=result.data)
        # an analysis that dies unhandled would leave its spot analyzing for good
        except Exception:
            self.logger.exception("Room correction session %s failed", self.session_id)
            if (step := self._task) is not None and not step.done():
                step.cancel()
                # a step that plays gives the player back before the session ends
                await asyncio.wait([step])
            await self._fail()
            return
        self.logger.debug(
            "Room correction session %s spot %s: issues %s, pilot tones %s",
            self.session_id,
            index,
            [issue.code.value for issue in result.issues],
            result.data["pilot_gate"],
        )
        if result.faded:
            self._faded_spots.add(index)
        else:
            self._faded_spots.discard(index)
        self._note_start_delay(result)
        issues = result.issues
        if result.needs_repeat:
            self._record_spot(index, RoomCorrectionSpotStatus.REPEAT, issues)
        else:
            self._record_spot(index, RoomCorrectionSpotStatus.OK, issues)
            self._spots_ok[index] = result
        # the issues of a refused spot stay in view until it is measured again
        to_repeat = self._spot_to_repeat
        if to_repeat == index or (to_repeat is None and self.state != SessionState.MEASURING):
            self.issues = issues
        if self.state != SessionState.MEASURING:
            self._advance()
        self._notify()

    async def _analyze(
        self,
        recording: npt.NDArray[np.float32],
        schedule: StimulusSignal,
        faded_before: bool = False,
    ) -> StepResult:
        """Analyze the recording of a spot against the spots kept by the time it has its turn."""
        loop = asyncio.get_running_loop()
        earlier: dict[int, StepResult] = {}
        started = 0.0

        def _started() -> None:
            nonlocal started
            earlier.update(self._spots_ok)
            self._analysis_started = started = loop.time()
            self._notify()

        try:
            result = await self.controller.run_engine(
                lambda: self.engine.analyze_spot(
                    recording, ANALYSIS_SAMPLE_RATE, schedule, earlier, faded_before
                ),
                _started,
            )
        finally:
            self._analysis_started = None
        self.controller.spot_analysis_seconds = loop.time() - started
        if (self_test := self.checks.self_test) is not None and any(
            issue.code == RoomCorrectionIssueCode.GAIN_CONTROL_COMPENSATED
            for issue in result.issues
        ):
            self.checks = replace(self.checks, self_test=replace(self_test, compensated=True))
        return result

    async def _play_and_record(self, test_signal: StimulusSignal) -> npt.NDArray[np.float32]:
        """Play a test signal on the player without its DSP and return the recording."""
        capture = self._connected_capture()
        async with self._playing(test_signal) as start:
            signal_start = start + SIGNAL_LEAD_IN_SECONDS
            followers = [
                self.mass.create_task(self._follow_sweeps(signal_start, test_signal)),
                self.mass.create_task(
                    self._lower_volume_for_level_check(signal_start, test_signal)
                ),
            ]
            try:
                end = start + SIGNAL_LEAD_IN_SECONDS + test_signal.duration + self._tail_s
                self._recording_end = end
                return await capture.record(start - SIGNAL_HEAD_MARGIN_SECONDS, end)
            finally:
                for follower in followers:
                    follower.cancel()

    async def _follow_sweeps(self, signal_start: float, test_signal: StimulusSignal) -> None:
        """Show each sweep of the schedule in the session while it plays."""
        loop = asyncio.get_running_loop()
        for sweep in test_signal.sweeps:
            heard_at = signal_start + (self._start_delay_s or 0.0) + sweep.start_s
            await asyncio.sleep(max(0.0, heard_at - loop.time()))
            self.sweep = RoomCorrectionSweep(
                channel=sweep.channel,
                repeat=sweep.repeat,
                repeats=test_signal.repeats,
                level_check=sweep.level_check,
            )
            self._notify()

    async def _lower_volume_for_level_check(
        self, signal_start: float, test_signal: StimulusSignal
    ) -> None:
        """
        Lower the volume in the silence before the level check, so its sweep plays quieter.

        Skipped until the phone check measured when the player starts, the sweep then plays at
        the test volume. The next step sets the test volume again.
        """
        if test_signal.level_check_s is None or self._start_delay_s is None:
            return
        at = (
            signal_start
            + self._start_delay_s
            + test_signal.level_check_s
            + LEVEL_CHECK_VOLUME_AT_SECONDS
        )
        await asyncio.sleep(max(0.0, at - asyncio.get_running_loop().time()))
        volume = max(1, self.volume - LEVEL_CHECK_VOLUME_STEPS)
        self._volume_lowered = True
        try:
            async with self.mass.players.wait_for_player_update(
                self.player_id, "volume_level", volume, LEVEL_CHECK_SETTLE_SECONDS
            ):
                await self._change_volume(volume)
        except MusicAssistantError as err:
            self.logger.warning("Could not lower the volume of %s: %s", self.player_id, err)

    async def _store(
        self, name: str, recording: npt.NDArray[Any] | None = None, data: Any = None
    ) -> None:
        """
        Keep what a step recorded or found with a session that keeps its recordings.

        The measurement goes on without a file that cannot be written.

        :param name: The file name of the step, without extension.
        :param recording: Its audio at the analysis rate, earlier attempts keep theirs.
        :param data: What the engine found in it.
        """
        if not self.keep_recordings:
            return
        base = os.path.join(self.session_dir, name)
        writes: list[Callable[[], None]] = []
        if recording is not None:
            writes.append(partial(_write_recording, base, recording))
        if data is not None:
            writes.append(partial(write_json, f"{base}.json", data))
        for write in writes:
            try:
                await asyncio.to_thread(write)
            except OSError as err:
                self.logger.warning(
                    "Could not keep %s of session %s: %s", name, self.session_id, err
                )

    def _spot_hint(self) -> RoomCorrectionSpotHint:
        """Return the hint that tells the user where to hold the phone next."""
        hints = SPOT_HINTS[self.mode]
        index = min(self.next_spot, self.spots_max - 1)
        return hints[index] if index < len(hints) else RoomCorrectionSpotHint.ROOM_OTHER

    def _advance(self) -> None:
        """
        Point at the spot to measure next: the lowest one to repeat, else the next new one.

        The issues in view become those of the spot to repeat.
        """
        if (index := self._spot_to_repeat) is not None:
            self.issues = next(item.issues for item in self.spots if item.index == index)
        else:
            index = self._again
        if index is None:
            index = max((item.index for item in self.spots), default=-1) + 1
        self.next_spot = index

    def _stop_analyses(self) -> None:
        """Cancel the spot analyses still running, except the one calling."""
        for task in self._analyses:
            if task is not asyncio.current_task():
                task.cancel()
        self._analyses = []

    def _record_spot(
        self, index: int, status: RoomCorrectionSpotStatus, issues: list[RoomCorrectionIssue]
    ) -> None:
        """Set the status of a spot in the session's list of spots."""
        self.spots = [item for item in self.spots if item.index != index]
        self.spots.append(RoomCorrectionSpot(index=index, status=status, issues=issues))
        self.spots.sort(key=lambda item: item.index)

    def _connected_capture(self) -> CaptureConnection:
        """Return the connected capture client, raising when there is none."""
        if not self._capture_connected:
            raise StepError(ErrorCode.CAPTURE_LOST)
        assert self.capture is not None
        return self.capture

    def _idle_state(self) -> SessionState:
        """Return the state to wait in for the next measure command."""
        if not self._capture_connected:
            return SessionState.WAITING_FOR_MIC
        return SessionState.SPOT_DONE if self.spots else SessionState.READY

    def _note_start_delay(self, result: StepResult) -> None:
        """Keep how long the player took to start the signal of a recording that heard it."""
        if result.marker_offset_s is not None:
            self._start_delays.append(
                max(
                    0.0,
                    result.marker_offset_s - SIGNAL_HEAD_MARGIN_SECONDS - SIGNAL_LEAD_IN_SECONDS,
                )
            )

    def _set_state(self, state: SessionState) -> None:
        """Move to a state, which shows a sweep only while one plays."""
        if state != SessionState.MEASURING:
            self.sweep = None
        super()._set_state(state)

    def _notify(self) -> None:
        """Send the session, and again each second while something runs that shows progress."""
        super()._notify()
        if self._progress() is not None and (self._ticker is None or self._ticker.done()):
            self._ticker = self.mass.create_task(self._tick())

    async def _tick(self) -> None:
        """Send the session once a second while something runs that shows progress."""
        while True:
            await asyncio.sleep(PROGRESS_UPDATE_SECONDS)
            if self._progress() is None:
                return
            self._notify()

    def _progress(self) -> RoomCorrectionProgress | None:
        """Return how far the running work is and how long it still takes, None when none runs."""
        measured = self.controller.spot_analysis_seconds is not None
        if self.state in (SessionState.PHONE_CHECK, SessionState.MEASURING):
            now = asyncio.get_running_loop().time()
            if self._measure_start is None or self._recording_end is None:
                return stage_progress(RoomCorrectionProgressStage.MEASURING, 0.0, None, None)
            fraction = (now - self._measure_start) / (self._recording_end - self._measure_start)
            recording_left = self._recording_end - now
            if self.state == SessionState.PHONE_CHECK:
                return stage_progress(
                    RoomCorrectionProgressStage.MEASURING, fraction, recording_left, recording_left
                )
            if not measured:
                return stage_progress(
                    RoomCorrectionProgressStage.MEASURING, fraction, None, recording_left
                )
            end = max(self._recording_end, self._analyses_end(now))
            return stage_progress(
                RoomCorrectionProgressStage.MEASURING,
                fraction,
                end + self._seconds(REFERENCE_SPOT_ANALYSIS_SECONDS) - now,
                recording_left,
            )
        if self._analysis_started is not None:
            now = asyncio.get_running_loop().time()
            spot_s = self._seconds(REFERENCE_SPOT_ANALYSIS_SECONDS)
            left = self._analyses_end(now) - now if measured else None
            return stage_progress(
                RoomCorrectionProgressStage.ANALYZING,
                (now - self._analysis_started) / spot_s,
                left,
                left,
            )
        return None

    def _measurement_seconds_left(self) -> int | None:
        """Return how long measuring the recommended spots still takes, None outside measuring."""
        if (
            not self._phone_checked
            or self._schedule is None
            or self._seat_schedule is None
            or self.state
            not in (SessionState.WAITING_FOR_MIC, SessionState.MEASURING, *IDLE_STATES)
        ):
            return None
        now = asyncio.get_running_loop().time()
        recording_end = self._recording_end if self.state == SessionState.MEASURING else None
        left = 0.0 if recording_end is None else max(0.0, recording_end - now)
        first = self.next_spot if recording_end is None else self.next_spot + 1
        recorded = {
            item.index for item in self.spots if item.status != RoomCorrectionSpotStatus.REPEAT
        }
        for index in range(first, self.spots_recommended):
            if index != self.next_spot and index in recorded:
                continue
            schedule = self._seat_schedule if index == SEAT_SPOT else self._schedule
            left += MOVE_SECONDS + SIGNAL_LEAD_IN_SECONDS + schedule.duration + self._tail_s
        end = now + left
        if left:
            end += self._seconds(REFERENCE_SPOT_ANALYSIS_SECONDS)
        return whole_seconds(max(end, self._analyses_end(now)) - now)

    def _seconds(self, reference_s: float) -> float:
        """Return how long work that takes this long on the reference server takes here."""
        if (spot_s := self.controller.spot_analysis_seconds) is None:
            return reference_s
        return reference_s * max(spot_s, 0.01) / REFERENCE_SPOT_ANALYSIS_SECONDS

    def _analyses_end(self, now: float) -> float:
        """Return the loop time the spot analyses that run or wait are expected to be done."""
        spot_s = self._seconds(REFERENCE_SPOT_ANALYSIS_SECONDS)
        # by the spots, since the task of an analysis still runs while it sends its own end
        waiting = sum(item.status == RoomCorrectionSpotStatus.ANALYZING for item in self.spots)
        end = now
        if self._analysis_started is not None:
            end = max(now, self._analysis_started + spot_s)
            waiting -= 1
        return end + max(0, waiting) * spot_s


def whole_seconds(seconds: float) -> int:
    """Return a time left as the session sends it, a second that has begun counted in full."""
    # to the ms first, since adding to a loop time and taking it off again is not exact
    return max(0, math.ceil(round(seconds, 3)))


def stage_progress(
    stage: RoomCorrectionProgressStage,
    fraction: float,
    seconds_left: float | None,
    step_seconds_left: float | None,
) -> RoomCorrectionProgress:
    """Return the progress of a stage as the session sends it."""
    return RoomCorrectionProgress(
        stage=stage,
        fraction=round(min(1.0, max(0.0, fraction)), 3),
        seconds_left=None if seconds_left is None else whole_seconds(seconds_left),
        step_seconds_left=None if step_seconds_left is None else whole_seconds(step_seconds_left),
    )


def _write_recording(base: str, recording: npt.NDArray[Any]) -> None:
    """
    Write the recording of a step, next to those of its earlier attempts (blocking).

    :param base: The path of the file, without extension.
    :param recording: The audio at the analysis rate.
    :raises OSError: When the file cannot be written.
    """
    _keep_earlier_attempt(base)
    audio_utils.write_flac(f"{base}.flac", recording, ANALYSIS_SAMPLE_RATE)


def _keep_earlier_attempt(base: str) -> None:
    """Rename the files of an earlier attempt at a step to the next free numbered name (blocking)."""
    if not Path(f"{base}.flac").exists():
        return
    attempt = 1
    while Path(f"{base}_try{attempt}.flac").exists():
        attempt += 1
    for extension in ("flac", "json"):
        if (path := Path(f"{base}.{extension}")).exists():
            path.replace(f"{base}_try{attempt}.{extension}")


def _volume_hint(level: LevelStepResult) -> RoomCorrectionLevelHint | None:
    """Return whether another test volume would measure better, None when it is fine."""
    codes = {issue.code for issue in level.issues}
    # a recording with gaps or cut short tells nothing about the volume
    if RoomCorrectionIssueCode.RECORDING_HICCUP in codes:
        return None
    offset_db = level.sweep_level_offset_db
    if RoomCorrectionIssueCode.CLIPPING in codes or (
        offset_db is not None and offset_db <= -VOLUME_LOWER_ADVICE_DB
    ):
        return RoomCorrectionLevelHint.TOO_LOUD
    # the sweeps play at full level and still miss the SNR target
    if RoomCorrectionIssueCode.SPEAKER_NOT_HEARD in codes or offset_db == 0:
        return RoomCorrectionLevelHint.TOO_QUIET
    return None
