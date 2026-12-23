"""Doubles and helpers the room correction session tests share."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import numpy as np
import orjson
import soundfile as sf
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from music_assistant_models.auth import UserRole
from music_assistant_models.enums import EventType, MediaType, PlaybackState
from music_assistant_models.room_correction import (
    RoomCorrectionCapture,
    RoomCorrectionCapturePlatform,
    RoomCorrectionCentering,
    RoomCorrectionChannelTiming,
    RoomCorrectionIssue,
    RoomCorrectionOption,
    RoomCorrectionProfile,
    RoomCorrectionReflection,
    RoomCorrectionRingingMode,
    RoomCorrectionSound,
    RoomCorrectionVariant,
)
from music_assistant_models.room_correction import RoomCorrectionSession as SessionModel

from music_assistant.controllers.room_correction import blind_session as blind_session_module
from music_assistant.controllers.room_correction import measuring as measuring_module
from music_assistant.controllers.room_correction import player_control as player_control_module
from music_assistant.controllers.room_correction import result as result_module
from music_assistant.controllers.room_correction.constants import CAPTURE_ROUTE, SessionState
from music_assistant.controllers.room_correction.engine import (
    DesignOptions,
    FIRDesign,
    LevelStepResult,
    RoomResult,
    StepResult,
    StimulusSignal,
    SweepEvent,
    VersionDesign,
)
from music_assistant.controllers.room_correction.models import ResultChannel, ResultData
from music_assistant.helpers.room_correction.models import LiveLevel, PEQBand
from music_assistant.helpers.room_correction.target import TargetCurve

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    import pytest
    from aiohttp import ClientWebSocketResponse
    from music_assistant_models.event import MassEvent

    from music_assistant.controllers.room_correction.controller import RoomCorrectionController
    from music_assistant.controllers.room_correction.session import RoomCorrectionSession
    from music_assistant.mass import MusicAssistant


PLAYER_ID = "player-1"


# the modules the session is made of, a test patches a name in each one that uses it
SESSION_MODULES = (
    player_control_module,
    measuring_module,
    result_module,
    blind_session_module,
)


OFF, PARAMETRIC, DETAILED, BASS_TIMING, FULL_TIMING = (
    RoomCorrectionVariant.OFF,
    RoomCorrectionVariant.PARAMETRIC,
    RoomCorrectionVariant.DETAILED,
    RoomCorrectionVariant.BASS_TIMING,
    RoomCorrectionVariant.FULL_TIMING,
)


FULL_RANGE, DIP_LIFT, PAIR_CANCEL, RINGING_CORRECTION, IGNORE_MIC_LIMITS = (
    RoomCorrectionOption.FULL_RANGE.value,
    RoomCorrectionOption.DIP_LIFT.value,
    RoomCorrectionOption.PAIR_CANCEL.value,
    RoomCorrectionOption.RINGING_CORRECTION.value,
    RoomCorrectionOption.IGNORE_MIC_LIMITS.value,
)
VIRTUAL_BASS = "virtual_bass"


ORIGINAL_VOLUME = 30


FREQS = [100.0, 1000.0, 5000.0]


# the level of each version of the engine double, before the treble of the sound setting
VERSION_LEVEL_DB = {
    OFF: 0.0,
    PARAMETRIC: -1.0,
    DETAILED: -2.0,
    BASS_TIMING: -3.0,
    FULL_TIMING: -3.0,
}


def patch_session(monkeypatch: pytest.MonkeyPatch, name: str, value: Any) -> None:
    """Set a name in every module of the session that uses it."""
    for module in SESSION_MODULES:
        if hasattr(module, name):
            monkeypatch.setattr(module, name, value)


def skip_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let a session wait for no signal, player or recording."""
    for name in (
        "SIGNAL_LEAD_IN_SECONDS",
        "SIGNAL_TAIL_SECONDS",
        "SIGNAL_FETCH_WAIT_SECONDS",
        "SIGNAL_HEAD_MARGIN_SECONDS",
        "LIVE_LEVEL_LEAD_IN_SECONDS",
        "QUIET_CHECK_SECONDS",
        "RESUMED_CHECK_SECONDS",
        "LIVE_LEVEL_FLOOR_SECONDS",
        "LIVE_LEVEL_WINDOW_SECONDS",
    ):
        patch_session(monkeypatch, name, 0.0)


class FakeEngine:
    """Engine double with instant, fixed results."""

    def __init__(self) -> None:
        """Initialize the double."""
        self.spot_issues: list[RoomCorrectionIssue] = []
        self.level_step_error: Exception | None = None
        self.level_offset_db: float | None = None
        self.level_issues: list[RoomCorrectionIssue] = []
        self.computed_from: list[int] = []
        self.phase_usable = True
        self.level_checks: list[bool] = []
        self.calibrations: list[list[tuple[float, float]] | None] = []
        self.pair_cancel = False
        self.ringing: list[RoomCorrectionRingingMode] = []
        self.reflections: list[RoomCorrectionReflection] = []
        self.speaker_bass = False
        self.bass_limit = 50.0
        self.peq_channel_gain_db: dict[str, float] = {}
        self.centering: RoomCorrectionCentering | None = None
        self.designed: list[tuple[list[RoomCorrectionVariant], TargetCurve, DesignOptions]] = []
        self.marker_offset_s: float | None = None
        self.spot_marker_offset_s: float | None = None
        self.analyzed_after: list[list[int]] = []
        self.faded = False
        self.faded_before: list[bool] = []

    def build_schedule(
        self, channels: list[str], level_step: LevelStepResult, level_check: bool
    ) -> StimulusSignal:
        """Return a tiny schedule with one sweep per channel."""
        return StimulusSignal(
            np.zeros((10, len(channels)), dtype=np.float32),
            48000,
            {"level_check": level_check},
            sweeps=[SweepEvent(0.0, channel, 0) for channel in channels],
            repeats=1,
            level_check_s=0.0 if level_check else None,
        )

    def build_level_step(self, channels: list[str]) -> StimulusSignal:
        """Return a tiny level step."""
        return StimulusSignal(np.zeros((10, len(channels)), dtype=np.float32), 48000, {})

    def build_live_noise(self, channels: list[str], seconds: float) -> StimulusSignal:
        """Return silence of the asked length."""
        return StimulusSignal(
            np.zeros((round(seconds * 48000), len(channels)), dtype=np.float32), 48000, {}
        )

    def live_level(self, floor: Any, recording: Any, sample_rate: int) -> LiveLevel:
        """Hear the noise well."""
        return LiveLevel(snr_db=30.0, hint="good", level_dbfs=-30.0, peak_dbfs=-18.0)

    def quiet_check(self, recording: Any, sample_rate: int) -> StepResult:
        """Pass the quiet check."""
        return StepResult(data={}, issues=[])

    def level_step_check(self, recording: Any, sample_rate: int, signal: Any) -> LevelStepResult:
        """Pass the level step, or fail it when told to."""
        if self.level_step_error is not None:
            raise self.level_step_error
        return LevelStepResult(
            data={},
            issues=self.level_issues,
            sweep_level_dbfs=-9.0,
            sweep_level_offset_db=self.level_offset_db,
            marker_offset_s=self.marker_offset_s,
        )

    def analyze_spot(
        self,
        recording: Any,
        sample_rate: int,
        schedule: Any,
        earlier: dict[int, StepResult],
        faded_before: bool = False,
    ) -> StepResult:
        """Return the configured issues, noting whether the schedule carried the level check."""
        self.level_checks.append(schedule.description["level_check"])
        self.analyzed_after.append(sorted(earlier))
        self.faded_before.append(faded_before)
        return StepResult(
            data={"pilot_gate": {}},
            issues=self.spot_issues,
            faded=self.faded,
            marker_offset_s=self.spot_marker_offset_s,
        )

    def compute_result(
        self,
        spots: dict[int, StepResult],
        platform: str | None,
        mode: str,
        *,
        calibration: list[tuple[float, float]] | None = None,
        on_designing: Callable[[], None] | None = None,
    ) -> RoomResult:
        """Return a flat result designed for the defaults."""
        self.computed_from = sorted(spots)
        self.calibrations.append(calibration)
        if on_designing is not None:
            on_designing()
        return self._result(len(spots))

    def design_versions(
        self,
        state: Any,
        variants: list[RoomCorrectionVariant],
        target: TargetCurve,
        options: DesignOptions,
    ) -> dict[RoomCorrectionVariant, VersionDesign]:
        """
        Return flat versions, louder by the treble of the target.

        With pair cancel, the sides get a distinct gain and a cross-feed follows.
        """
        self.designed.append((variants, target, options))
        fir_taps = np.array([[1.0, 2.0]]) if options.pair_cancel else np.ones((1, 2))
        cross_feed = (
            FIRDesign(np.array([[1.0, 1.0, 0.25, 0.5]]), 48000, 0.0)
            if options.pair_cancel
            else None
        )
        band = PEQBand(channel="ALL", type="peak", frequency=45.0, q=4.0, gain=-6.0)
        designs = {}
        for variant in variants:
            level = VERSION_LEVEL_DB[variant] + target.treble_db
            curve = np.full(len(FREQS), level)
            designs[variant] = VersionDesign(
                after_db={"FL": curve, "FR": curve},
                corrected_range_hz=None if variant == OFF else [FREQS[0], FREQS[-1]],
                peq_preamp_db=-2.0 if options.pair_cancel else -1.0,
                peq_bands=[band] if variant == PARAMETRIC else [],
                peq_channel_gain_db=self.peq_channel_gain_db if variant == PARAMETRIC else {},
                fir=FIRDesign(fir_taps, 48000, 0.0)
                if variant in (DETAILED, BASS_TIMING, FULL_TIMING)
                else None,
                cross_feed=cross_feed if variant != OFF else None,
            )
        return designs

    def dump_room(self, state: Any, options: DesignOptions) -> dict[str, Any]:
        """Return the room state as it is stored."""
        return {"spots": state}

    def forget(self, state: Any, options: DesignOptions) -> None:
        """Keep everything, the double holds nothing per design option."""

    def bass_limit_hz(self, state: Any) -> float:
        """Return the configured limit."""
        return self.bass_limit

    def follows_speaker(self, state: Any, options: DesignOptions) -> bool:
        """Return whether the targets follow the speaker, here only when the mic limits are off."""
        return options.ignore_mic_limits

    def load_room(self, data: dict[str, Any]) -> Any:
        """Return a stored room state, refusing anything but what dump_room returned."""
        try:
            return int(data["spots"])
        except (KeyError, TypeError) as err:
            raise ValueError("unusable room") from err

    def _result(self, spots: int) -> RoomResult:
        """Return a result of this many spots, every version it allows designed."""
        channel = ResultChannel(before_db=[0.0, 0.0, 0.0])
        variants = [
            OFF,
            PARAMETRIC,
            DETAILED,
            *((BASS_TIMING, FULL_TIMING) if self.phase_usable else ()),
        ]
        return RoomResult(
            data=ResultData(
                freq_hz=FREQS,
                channels={"FL": channel, "FR": channel},
                spots=spots,
                phase_usable=self.phase_usable,
                timing={
                    ch: RoomCorrectionChannelTiming(
                        before_ms=8.0, after_ms={BASS_TIMING.value: 2.0, FULL_TIMING.value: 2.0}
                    )
                    for ch in ("FL", "FR")
                }
                if self.phase_usable
                else None,
                ringing=self.ringing,
                pair_cancel=self.pair_cancel,
                centering=self.centering,
                reflections=self.reflections,
                speaker_bass=self.speaker_bass,
                early_sound={},
            ),
            designs=self.design_versions(spots, variants, TargetCurve(), DesignOptions()),
            spots_dropped=[],
            state=spots,
        )


class FakeCapture:
    """Capture client double that records silence and keeps what the server sends."""

    def __init__(self) -> None:
        """Initialize the double."""
        self.connected = True
        self.platform = RoomCorrectionCapturePlatform.ANDROID
        self.model = "Pixel 8"
        self.sent: list[dict[str, Any]] = []
        self.block = asyncio.Event()
        self.block.set()
        # set whenever a recording is asked for
        self.recording = asyncio.Event()
        self.closed = False
        self.windows: list[tuple[float, float]] = []

    def snapshot(self) -> RoomCorrectionCapture:
        """Return the client as the session sends it."""
        return RoomCorrectionCapture(
            connected=self.connected, platform=self.platform, model=self.model
        )

    async def record(self, start: float, end: float) -> Any:
        """Return silence, once recording is allowed to finish."""
        self.windows.append((start, end))
        self.recording.set()
        await self.block.wait()
        return np.zeros(10, dtype=np.float32)

    async def send(self, message: dict[str, Any]) -> None:
        """Keep a sent message as the client receives it."""
        self.sent.append(orjson.loads(orjson.dumps(message)))

    def disconnect(self) -> None:
        """Mark the double as gone."""
        self.connected = False

    async def close(self) -> None:
        """Close the double."""
        self.closed = True


class PlayerDouble(SimpleNamespace):
    """A player that reports what its state holds."""

    @property
    def playback_state(self) -> PlaybackState:
        """Return the playback state the player published."""
        return cast("PlaybackState", self.state.playback_state)


def sound_setting(**values: Any) -> RoomCorrectionSound:
    """Return a sound setting with the given values, the others at their defaults."""
    return RoomCorrectionSound.from_dict(values)


async def start_session(
    controller: RoomCorrectionController, capture: FakeCapture | None = None, **kwargs: Any
) -> RoomCorrectionSession:
    """Start a session with a capture client attached, ending the one the player has."""
    data = await controller.start_session(PLAYER_ID, **{"replace": True, **kwargs})
    session = controller.sessions[data.session_id]
    await session.attach_capture(capture or FakeCapture())  # type: ignore[arg-type]
    return session


async def measure_step(session: RoomCorrectionSession) -> None:
    """Run the next step to its end, with the analysis of its spot."""
    session.measure()
    assert session._task is not None
    await asyncio.wait([session._task])
    if session._analyses:
        await asyncio.wait(session._analyses)


async def record_spot(session: RoomCorrectionSession) -> None:
    """Record the next spot, leaving its analysis to run."""
    session.measure()
    assert session._task is not None
    await asyncio.wait([session._task])


def correction_taps(
    controller: RoomCorrectionController, profile: RoomCorrectionProfile
) -> np.ndarray:
    """Return the taps a profile plays, one column per channel."""
    taps, _ = sf.read(controller.profiles.correction_path(profile.profile_id), always_2d=True)
    return np.asarray(taps)


async def measure_to_result(session: RoomCorrectionSession) -> None:
    """Run the phone check and every position."""
    while session.state not in (SessionState.RESULT, SessionState.FAILED):
        await measure_step(session)


def next_event(
    mass: MusicAssistant, wanted: Callable[[SessionModel], bool]
) -> asyncio.Future[SessionModel]:
    """Return a future of the next session event whose session fits."""
    found: asyncio.Future[SessionModel] = asyncio.get_running_loop().create_future()

    def _on_update(event: MassEvent) -> None:
        if not found.done() and wanted(event.data):
            found.set_result(event.data)
            unsubscribe()

    unsubscribe = mass.subscribe(_on_update, EventType.ROOM_CORRECTION_SESSION_UPDATED)
    return found


def music_queue(state: PlaybackState) -> SimpleNamespace:
    """Return a queue double that plays a track, or holds it in another state."""
    return SimpleNamespace(
        queue_id="queue-1",
        state=state,
        current_item=SimpleNamespace(queue_item_id="item-1", media_type=MediaType.TRACK),
        corrected_elapsed_time=42.7,
    )


def capture_hello(session_id: str, **changes: Any) -> dict[str, Any]:
    """Return the hello of a capture client, with the given fields changed."""
    return {
        "type": "hello",
        "session_id": session_id,
        "sample_rate": 48000,
        "channels": 1,
        "format": "f32le",
        "platform": "android",
        "device": {"model": "Pixel 8"},
        **changes,
    }


@asynccontextmanager
async def capture_server(
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    role: UserRole | None = UserRole.ADMIN,
    player_filter: list[str] | None = None,
) -> AsyncIterator[TestClient[Any, Any]]:
    """
    Serve the capture route to a user of a role, None for a token that names no user.

    :param controller: The room correction controller.
    :param monkeypatch: Replaces the token check.
    :param role: The role of the user.
    :param player_filter: The players the user is limited to, none means all of them.
    """
    user = (
        None
        if role is None
        else SimpleNamespace(role=role, username="someone", player_filter=player_filter or [])
    )
    monkeypatch.setattr(
        controller.mass.webserver.auth, "authenticate_with_token", AsyncMock(return_value=user)
    )
    app = web.Application()
    app.router.add_get(CAPTURE_ROUTE, controller._handle_capture)
    async with TestClient(TestServer(app)) as client:
        yield client


async def connect_capture(
    client: TestClient[Any, Any], hello: dict[str, Any] | None
) -> ClientWebSocketResponse:
    """Open a capture connection, log in and say hello unless there is none to say."""
    ws = await client.ws_connect(CAPTURE_ROUTE)
    await ws.send_json({"type": "auth", "token": "token"})
    if hello is not None:
        await ws.send_json(hello)
    return ws


def add_second_player(
    mass: MusicAssistant, player: PlayerDouble, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Let the server know a second player, "player-2", that is like the first."""
    other = PlayerDouble(
        **vars(player) | {"player_id": "player-2", "state": SimpleNamespace(**vars(player.state))}
    )
    get_player = mass.players.get_player
    monkeypatch.setattr(
        mass.players,
        "get_player",
        lambda player_id, *args, **kwargs: (
            other if player_id == "player-2" else get_player(player_id, *args, **kwargs)
        ),
    )
