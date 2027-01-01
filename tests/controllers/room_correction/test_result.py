"""Tests for the result of a room correction session: design, preview, level match and saving."""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
import scipy.signal as sig
import soundfile as sf
from music_assistant_models.dsp import (
    AudioChannel,
    DSPConfig,
    LoudnessFilter,
    ToneControlFilter,
)
from music_assistant_models.enums import ContentType, EventType, MediaType, PlaybackState
from music_assistant_models.errors import (
    ActionUnavailable,
    InsufficientPermissions,
    InvalidCommand,
    InvalidDataError,
    PlayerCommandFailed,
)
from music_assistant_models.event import MassEvent
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import PlayerMedia
from music_assistant_models.room_correction import (
    RoomCorrectionCapture,
    RoomCorrectionCapturePlatform,
    RoomCorrectionCentering,
    RoomCorrectionDesign,
    RoomCorrectionIssue,
    RoomCorrectionIssueCode,
    RoomCorrectionIssueSeverity,
    RoomCorrectionMode,
    RoomCorrectionRingingMode,
    RoomCorrectionSetting,
    RoomCorrectionSound,
    RoomCorrectionSoundPreset,
    RoomCorrectionVariant,
    RoomCorrectionVariantInfo,
)

from music_assistant.controllers.room_correction import audio_utils
from music_assistant.controllers.room_correction import controller as controller_module
from music_assistant.controllers.room_correction import result as result_module
from music_assistant.controllers.room_correction.audio_utils import fir_response_db, peq_response_db
from music_assistant.controllers.room_correction.capture import CaptureConnection
from music_assistant.controllers.room_correction.constants import (
    ERROR_MESSAGES,
    PLAYING_SIGNAL_FILENAME,
    VARIANTS,
    ErrorCode,
    SessionState,
)
from music_assistant.controllers.room_correction.engine import DesignOptions, VersionDesign
from music_assistant.controllers.streams.audio import LiveDspAnswer
from music_assistant.controllers.webserver.helpers.ws_handshake import REJECTED_CLOSE_CODE
from music_assistant.helpers.api import APICommandHandler, parse_arguments
from music_assistant.helpers.dsp import ComplexFilter, RoomCorrectionPreview
from music_assistant.helpers.json import json_dumps, json_loads
from music_assistant.helpers.room_correction.analysis import smooth_power
from music_assistant.helpers.room_correction.models import FREQ_HZ
from music_assistant.helpers.room_correction.target import SPREAD_MIN_SPOTS, TargetCurve
from tests.common import as_user
from tests.controllers.room_correction.common import (
    BASS_TIMING,
    DETAILED,
    DIP_LIFT,
    FREQS,
    FULL_RANGE,
    FULL_TIMING,
    IGNORE_MIC_LIMITS,
    OFF,
    ORIGINAL_VOLUME,
    PAIR_CANCEL,
    PARAMETRIC,
    PLAYER_ID,
    RINGING_CORRECTION,
    VERSION_LEVEL_DB,
    FakeCapture,
    FakeEngine,
    PlayerDouble,
    capture_hello,
    capture_server,
    connect_capture,
    correction_taps,
    measure_step,
    measure_to_result,
    music_queue,
    next_event,
    patch_session,
    record_spot,
    sound_setting,
    start_session,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from music_assistant.controllers.room_correction.controller import RoomCorrectionController
    from music_assistant.controllers.room_correction.session import RoomCorrectionSession
    from music_assistant.mass import MusicAssistant


async def start_music(
    session: RoomCorrectionSession, player: PlayerDouble, monkeypatch: pytest.MonkeyPatch
) -> bool:
    """Start the player's music and return whether the session started its own preview, done."""
    started: list[asyncio.Future[None]] = []
    preview_selected = session._preview_selected

    def _preview() -> Coroutine[Any, Any, None]:
        finished = asyncio.get_running_loop().create_future()
        started.append(finished)

        async def _run() -> None:
            try:
                await preview_selected()
            finally:
                finished.set_result(None)

        return _run()

    monkeypatch.setattr(session, "_preview_selected", _preview)
    player.state.playback_state = PlaybackState.PLAYING
    session._on_player_event(MassEvent(EventType.PLAYER_UPDATED, PLAYER_ID, player.state))
    for finished in started:
        await finished
    return bool(started)


FS = 48000


CHANNELS = ["FL", "FR"]


# a phone clock 50 ppm fast, which 20001 / 20000 resamples exactly
DRIFT_UP, DRIFT_DOWN = 20001, 20000


PLAYER_LATENCY_S = 0.35


NETWORK_LATENCY_S = 0.02


PHONE_FRAME = 1920


ROOM_NOISE_RMS = 1e-4


MODE_HZ, MODE_Q, MODE_GAIN_DB = 50.0, 4.0, 12.0


# from the speaker's roll-off, which a correction leaves alone, to the top of a phone's range
# a phone result corrects the broad treble balance to the measured trend, not to the target
CORRECTED_BAND_HZ = (40.0, 1000.0)


def room_ir(channel: int, spot: int) -> np.ndarray:
    """Return a speaker to phone IR: direct sound, two reflections, a room mode and a 40 Hz roll-off."""
    h = np.zeros(FS // 2)
    direct = 96 + 12 * spot + 40 * channel
    h[direct] = 0.1
    h[direct + 960 + 20 * spot] = 0.03
    h[direct + 1300 + 25 * channel] = -0.02
    mode = sig.lfilter(*sig.iirpeak(MODE_HZ, MODE_Q, fs=FS), h)
    h += (10 ** (MODE_GAIN_DB / 20) - 1) * mode
    ir: np.ndarray = sig.lfilter(*sig.butter(2, 40, "highpass", fs=FS), h)
    return ir


class SimulatedPhone:
    """
    A phone in a simulated room, streaming through the capture path on its own clock.

    The phone's sample clock is the session's clock, so a measurement runs as fast as it can be
    computed. It streams only while the session waits for audio.
    """

    def __init__(self, connection: CaptureConnection) -> None:
        """Initialize the phone at server time 0."""
        self.connection = connection
        self.now = 0.0
        self.spot = 0
        self.wanted_until = 0.0
        self._samples = 0
        self._playing: list[tuple[int, np.ndarray]] = []
        self._rng = np.random.default_rng(3)
        record = connection.record

        async def record_spot(start: float, end: float) -> Any:
            self.wanted_until = end
            return await record(start, end)

        connection.record = record_spot  # type: ignore[method-assign]

    def play(self, path: str) -> None:
        """Play a WAV file through the room from now on, after the player's latency."""
        audio, _ = sf.read(path, dtype="float64", always_2d=True)
        acoustic = sum(
            sig.fftconvolve(audio[:, channel], room_ir(channel, self.spot))
            for channel in range(audio.shape[1])
        )
        recorded = sig.resample_poly(acoustic, DRIFT_UP, DRIFT_DOWN)
        start = round((self.now + PLAYER_LATENCY_S) * FS * DRIFT_UP / DRIFT_DOWN)
        self._playing.append((start, recorded))

    async def stream(self) -> None:
        """Send frames while the session waits for audio."""
        while True:
            if self.now < self.wanted_until:
                await self._send_frame()
            await asyncio.sleep(0)

    async def _send_frame(self) -> None:
        first = self._samples
        self._samples += PHONE_FRAME
        frame = ROOM_NOISE_RMS * self._rng.standard_normal(PHONE_FRAME)
        for start, recorded in self._playing:
            lo, hi = max(first, start), min(self._samples, start + len(recorded))
            if lo < hi:
                frame[lo - first : hi - first] += recorded[lo - start : hi - start]
        self.now = self._samples * DRIFT_DOWN / DRIFT_UP / FS + NETWORK_LATENCY_S
        arrival = self.now + self._rng.uniform(0.0, 0.03)
        await self.connection.feed(frame.astype("<f4").tobytes(), arrival)


class _PhoneClock:
    """The asyncio module as the session sees it, with the phone's clock as the loop time."""

    def __init__(self, phone: SimulatedPhone) -> None:
        self._loop = SimpleNamespace(time=lambda: phone.now)

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    def get_running_loop(self) -> SimpleNamespace:
        return self._loop


def deviation_db(response_db: np.ndarray) -> float:
    """Return the RMS deviation from the target in the corrected band, level offset removed."""
    low, high = CORRECTED_BAND_HZ
    band = (low <= FREQ_HZ) & (high >= FREQ_HZ)
    error = (response_db - TargetCurve().response_db(FREQ_HZ, FS))[band]
    return float(np.sqrt(np.mean((error - np.mean(error)) ** 2)))


PHONE_MOVED = RoomCorrectionIssue(
    code=RoomCorrectionIssueCode.PHONE_MOVED, severity=RoomCorrectionIssueSeverity.REPEAT
)
RINGING_MODE = RoomCorrectionRingingMode(
    freq_hz=100.0, channels=[AudioChannel.FL], before_s=0.3, after_s=0.1
)


async def test_session_walks_from_microphone_to_result(
    mass: MusicAssistant, controller: RoomCorrectionController
) -> None:
    """Each step moves the session through its states, every state change is signaled."""
    states: list[str] = []

    def _on_update(event: Any) -> None:
        if states[-1:] != [event.data.state]:
            states.append(event.data.state)

    mass.subscribe(_on_update, EventType.ROOM_CORRECTION_SESSION_UPDATED)
    data = await controller.start_session(PLAYER_ID)
    session = controller.sessions[data.session_id]
    capture = FakeCapture()
    await session.attach_capture(capture)  # type: ignore[arg-type]

    await measure_to_result(session)
    await asyncio.sleep(0)

    assert data.state == SessionState.WAITING_FOR_MIC
    assert states[:4] == ["waiting_for_mic", "ready", "phone_check", "ready"]
    assert states[4:6] == ["measuring", "spot_done"]
    assert states[-2:] == ["computing", "result"]
    assert session.next_spot == session.spots_max
    assert session.result is not None
    assert capture.sent[-1] == {"type": "done"}


async def test_session_with_a_result_reaches_the_capture_client(
    controller: RoomCorrectionController,
) -> None:
    """The capture client gets the session also once it holds a result."""
    capture = FakeCapture()
    session = await start_session(controller, capture)

    await measure_to_result(session)

    sent = [message["session"] for message in capture.sent if message["type"] == "session"]
    assert sent[-1]["state"] == SessionState.RESULT
    assert sent[-1]["result"]["selected"] == PARAMETRIC


async def test_result_encodes_versions_and_speakers_by_name(
    controller: RoomCorrectionController,
) -> None:
    """The session with a result encodes as JSON, its maps keyed by version and speaker names."""
    session = await start_session(controller)
    await measure_to_result(session)

    result = json_loads(json_dumps(session.snapshot().to_dict()))["result"]

    assert list(result["variants"]) == [variant.value for variant in VARIANTS]
    assert set(result["quieter_db"]) <= set(result["variants"])
    assert set(result["timing"]) == set(result["about_room"]["channels"]) == {"FL", "FR"}
    assert set(result["timing"]["FL"]["after_ms"]) == {"bass_timing", "full_timing"}


async def test_only_the_seat_plays_the_level_check(controller: RoomCorrectionController) -> None:
    """The first spot plays the quieter sweeps that check for level dependence, later spots skip them."""
    session = await start_session(controller)
    await measure_step(session)

    await measure_step(session)
    await measure_step(session)

    assert controller.engine.level_checks == [True, False]  # type: ignore[union-attr]


async def test_next_spot_records_while_the_previous_one_is_analyzed(
    controller: RoomCorrectionController,
) -> None:
    """A recorded spot waits for its analysis without holding up the next, analyses keep their order."""
    session = await start_session(controller)
    await measure_step(session)
    await session.controller.engine_lock.acquire()

    await record_spot(session)
    assert session.state == SessionState.SPOT_DONE
    assert session.snapshot().can_finish is True
    await record_spot(session)
    assert [item.status for item in session.spots] == ["analyzing", "analyzing"]
    session.controller.engine_lock.release()
    await asyncio.wait(session._analyses)

    assert [item.status for item in session.spots] == ["ok", "ok"]
    assert controller.engine.analyzed_after == [[], [0]]  # type: ignore[union-attr]


async def test_spot_refused_while_the_next_one_records_is_measured_next(
    controller: RoomCorrectionController,
) -> None:
    """A refusal that arrives during the next recording points the session back at the refused spot."""
    capture = FakeCapture()
    session = await start_session(controller, capture)
    await measure_step(session)
    await session.controller.engine_lock.acquire()
    controller.engine.spot_issues = [PHONE_MOVED]  # type: ignore[union-attr]
    await record_spot(session)
    capture.block.clear()
    capture.recording.clear()
    session.measure()
    await capture.recording.wait()
    session.controller.engine_lock.release()
    await asyncio.wait(session._analyses[:1])
    assert session.next_spot == 1

    controller.engine.spot_issues = []  # type: ignore[union-attr]
    capture.block.set()
    assert session._task is not None
    await asyncio.wait([session._task])
    await asyncio.wait(session._analyses)

    data = session.snapshot()
    assert (data.next_spot, data.can_finish, data.can_continue_anyway) == (0, False, True)
    assert [issue.code for issue in data.issues] == [RoomCorrectionIssueCode.PHONE_MOVED]
    assert [item.status for item in session.spots] == ["repeat", "ok"]


async def test_finish_waits_for_analyses_and_returns_to_a_refused_spot(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A result is computed only from analyzed spots, a late refusal asks for the spot again."""
    queue = music_queue(PlaybackState.PLAYING)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    session = await start_session(controller, volume=35)
    await measure_step(session)
    await measure_step(session)
    await session.controller.engine_lock.acquire()
    controller.engine.spot_issues = [PHONE_MOVED]  # type: ignore[union-attr]
    await record_spot(session)
    computing = next_event(mass, lambda data: data.state == SessionState.COMPUTING)

    session.finish()
    await computing
    session.controller.engine_lock.release()
    assert session._task is not None
    await asyncio.wait([session._task])

    assert (session.state, session.next_spot) == (SessionState.SPOT_DONE, 1)
    assert controller.engine.computed_from == []  # type: ignore[union-attr]
    # the player stays the session's until no spot is left to measure again
    cast("AsyncMock", mass.player_queues.play_index).assert_not_awaited()
    assert player.state.volume_level == 35


async def test_computing_reports_each_stage_in_order(
    mass: MusicAssistant, controller: RoomCorrectionController
) -> None:
    """The progress of a computation moves from the waiting analyses to combining and designing."""
    session = await start_session(controller)
    await measure_step(session)
    await measure_step(session)
    stages: list[str] = []

    def _on_update(event: Any) -> None:
        progress = event.data.progress
        if event.data.state == SessionState.COMPUTING and stages[-1:] != [progress.stage]:
            stages.append(progress.stage)

    mass.subscribe(_on_update, EventType.ROOM_CORRECTION_SESSION_UPDATED)
    session.finish()
    assert session._task is not None
    await asyncio.wait([session._task])

    assert stages == ["analyzing", "combining", "designing"]
    assert session.snapshot().progress is None


async def test_spot_continued_anyway_is_kept_out_of_the_result(
    controller: RoomCorrectionController,
) -> None:
    """A refused spot the user goes past is marked failed and the result uses the other spots."""
    session = await start_session(controller)
    await measure_step(session)
    controller.engine.spot_issues = [PHONE_MOVED]  # type: ignore[union-attr]
    await measure_step(session)

    controller.continue_anyway(session.session_id)
    controller.engine.spot_issues = []  # type: ignore[union-attr]
    await measure_step(session)
    session.finish()
    assert session._task is not None
    await asyncio.wait([session._task])

    assert [item.status for item in session.spots] == ["failed", "ok"]
    assert controller.engine.computed_from == [1]  # type: ignore[union-attr]


async def test_one_measured_spot_is_enough_to_finish(
    controller: RoomCorrectionController,
) -> None:
    """Finishing is offered once the first spot measured, not after the phone check alone."""
    session = await start_session(controller)
    await measure_step(session)
    assert session.snapshot().can_finish is False

    await measure_step(session)
    assert session.snapshot().can_finish is True
    session.finish()
    assert session._task is not None
    await asyncio.wait([session._task])

    assert session.state == SessionState.RESULT


async def test_session_with_every_spot_left_out_tells_why_it_failed(
    controller: RoomCorrectionController,
) -> None:
    """A computation without a spot ends the session, whose error stays once that step is over."""
    session = await start_session(controller)
    await measure_step(session)
    while session.next_spot < session.spots_max:
        session.skip_spot()
    assert session._task is not None
    await asyncio.wait([session._task])

    data = session.snapshot()
    assert (data.state, data.error) == (SessionState.FAILED, ErrorCode.TOO_FEW_SPOTS)


@pytest.mark.parametrize("grouped", [False, True])
async def test_result_tells_that_its_player_was_grouped_while_it_was_computed(
    controller: RoomCorrectionController, player: PlayerDouble, grouped: bool
) -> None:
    """The result says why it has no preview, and nothing of a step that failed before it."""
    capture = FakeCapture()
    session = await start_session(controller, capture)
    await measure_step(session)
    await measure_step(session)
    await session.detach_capture(capture)  # type: ignore[arg-type]
    session.error = ErrorCode.CAPTURE_LOST
    await session.controller.engine_lock.acquire()
    controller.finish_session(session.session_id)
    if grouped:
        player.state.group_members = [PLAYER_ID, "player-2"]
    session.controller.engine_lock.release()
    assert session._task is not None
    await asyncio.wait([session._task])

    data = session.snapshot()
    error = ErrorCode.GROUPED_PLAYER if grouped else None
    assert (data.state, data.error) == (SessionState.RESULT, error)


async def test_error_of_a_step_is_gone_for_every_client_once_the_next_one_starts(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client that did not send the command sees the error go too, before the step gets far."""
    session = await start_session(controller)
    session.error = ErrorCode.PLAYBACK_FAILED
    stopping = asyncio.Event()
    monkeypatch.setattr(mass.players, "cmd_stop", AsyncMock(side_effect=stopping.wait))
    cleared = next_event(mass, lambda data: data.error is None)

    controller.measure(session.session_id)

    async with asyncio.timeout(5):
        await cleared
    stopping.set()
    assert session._task is not None
    await asyncio.wait([session._task])


async def test_quick_result_refuses_timing_variants(
    controller: RoomCorrectionController,
) -> None:
    """A result from fewer than 3 spots refuses the timing versions and shows no bass timing."""
    session = await start_session(controller)
    await measure_step(session)
    await measure_step(session)
    session.finish()
    assert session._task is not None
    await asyncio.wait([session._task])

    with pytest.raises(ActionUnavailable, match=ERROR_MESSAGES[ErrorCode.QUICK]):
        await controller.save_profile(session.session_id, BASS_TIMING, "Sofa")

    result = session.result
    assert result is not None
    assert result.variants[FULL_TIMING].not_allowed == ErrorCode.QUICK
    assert result.timing is None


async def test_full_range_option_allows_timing_variants_from_few_spots(
    controller: RoomCorrectionController,
) -> None:
    """The full range option offers every version from fewer than 3 spots."""
    session = await start_session(controller)
    await measure_step(session)
    await measure_step(session)
    session.finish()
    assert session._task is not None
    await asyncio.wait([session._task])

    data = await controller.design(session.session_id, options={FULL_RANGE: True})

    result = data.result
    assert result is not None
    assert (result.quick, result.design.options[FULL_RANGE]) == (False, True)
    assert result.variants[FULL_TIMING] == RoomCorrectionVariantInfo(not_allowed=None)


async def test_result_without_usable_phase_withholds_timing_variants(
    controller: RoomCorrectionController,
) -> None:
    """A result designed without spot IRs offers the timing versions as unavailable, not as a failure."""
    controller.engine.phase_usable = False  # type: ignore[union-attr]
    session = await start_session(controller)

    await measure_to_result(session)

    result = session.result
    assert result is not None
    assert session.state == SessionState.RESULT
    assert result.variants[BASS_TIMING].not_allowed == ErrorCode.PHASE_UNUSABLE
    assert result.timing is None
    with pytest.raises(ActionUnavailable):
        await controller.save_profile(session.session_id, BASS_TIMING, "Sofa")


@pytest.mark.parametrize("reported", [True, False])
async def test_seat_level_check_plays_ten_volume_steps_lower(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    reported: bool,
) -> None:
    """With a known start delay the seat's quieter sweep plays lower, the next spot at test volume."""
    patch_session(monkeypatch, "LEVEL_CHECK_VOLUME_AT_SECONDS", 0.0)
    patch_session(monkeypatch, "LEVEL_CHECK_SETTLE_SECONDS", 0.0)
    if not reported:
        player = mass.players.get_player(PLAYER_ID)
        assert player is not None

        async def _report_only_the_test_volume(_player_id: str, volume_level: int) -> None:
            if volume_level == 35:
                player.state.volume_level = volume_level

        monkeypatch.setattr(
            mass.players,
            "set_volume_instantly",
            AsyncMock(side_effect=_report_only_the_test_volume),
        )
    controller.engine.marker_offset_s = 0.0  # type: ignore[union-attr]
    capture = FakeCapture()
    session = await start_session(controller, capture, volume=35)
    await measure_step(session)
    capture.block.clear()
    session.measure()
    while mass.players.set_volume_instantly.call_count < 2:  # type: ignore[attr-defined]
        await asyncio.sleep(0)
    capture.block.set()
    assert session._task is not None
    await asyncio.wait([session._task])

    await measure_step(session)

    levels = [call.args[1] for call in mass.players.set_volume_instantly.call_args_list]  # type: ignore[attr-defined]
    assert levels == [35, 25, 35]


@pytest.mark.parametrize(
    ("state", "resumed"), [(PlaybackState.PLAYING, True), (PlaybackState.PAUSED, False)]
)
async def test_music_playing_before_the_first_test_signal_resumes_where_it_was(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    state: PlaybackState,
    resumed: bool,
) -> None:
    """Once measuring ends, the queue item that played resumes at its position, paused music not."""
    queue = SimpleNamespace(
        queue_id="queue-1",
        state=state,
        current_item=SimpleNamespace(queue_item_id="item-1", media_type=MediaType.TRACK),
        corrected_elapsed_time=42.7,
    )
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    session = await start_session(controller)
    await measure_step(session)
    queue.state = PlaybackState.IDLE
    await measure_step(session)

    session.finish()
    assert session._task is not None
    await asyncio.wait([session._task])

    calls = mass.player_queues.play_index.await_args_list  # type: ignore[attr-defined]
    assert [call.args for call in calls] == ([("queue-1", "item-1", 42)] if resumed else [])


@pytest.mark.parametrize(
    ("before", "at_result", "preview"),
    [
        (PlaybackState.PLAYING, PlaybackState.PLAYING, PARAMETRIC),
        (PlaybackState.IDLE, PlaybackState.PLAYING, None),
        (PlaybackState.PLAYING, PlaybackState.PAUSED, None),
    ],
)
async def test_result_previews_the_selected_version_on_the_resumed_music(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    before: PlaybackState,
    at_result: PlaybackState,
    preview: str | None,
) -> None:
    """The result plays the selected version only on resumed music that still plays."""
    restart = AsyncMock()
    monkeypatch.setattr(mass.config, "follow_dsp_change", restart)
    queue = music_queue(before)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    session = await start_session(controller)
    await measure_step(session)
    await measure_step(session)
    queue.state = at_result

    session.finish()
    assert session._task is not None
    await asyncio.wait([session._task])

    assert (session.state, session.preview) == (SessionState.RESULT, preview)
    assert restart.await_count == (1 if preview else 0)


@pytest.mark.parametrize(("resumes", "preview"), [(True, PARAMETRIC), (False, None)])
async def test_result_previews_the_selected_version_on_a_resumed_source(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
    resumes: bool,
    preview: str | None,
) -> None:
    """A source that is no queue gets the preview when it plays again, not when it stays silent."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    queue = music_queue(PlaybackState.IDLE)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    player.state.playback_state = PlaybackState.PLAYING
    player.state.active_source = "line_in"
    player.state.current_media = PlayerMedia(uri="line_in://1")

    async def _stop(_player_id: str) -> None:
        player.state.playback_state = PlaybackState.IDLE

    async def _resume(*_args: Any) -> None:
        if resumes:
            player.state.playback_state = PlaybackState.PLAYING

    monkeypatch.setattr(mass.players, "cmd_stop", AsyncMock(side_effect=_stop))
    monkeypatch.setattr(mass.players, "cmd_resume", AsyncMock(side_effect=_resume))
    session = await start_session(controller)

    await measure_to_result(session)

    assert (session.state, session.preview) == (SessionState.RESULT, preview)


async def test_music_started_on_a_result_plays_the_selected_version(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Music the user starts while the result shows plays the selected version."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    assert controller.get_session(session.session_id).preview is None

    await start_music(session, player, monkeypatch)

    assert session.preview == session.selected


async def test_music_started_after_the_user_ended_the_preview_plays_unchanged(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A preview the user turned off stays off when the music starts again."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.preview(session.session_id, PARAMETRIC)
    await controller.preview(session.session_id, None)

    assert await start_music(session, player, monkeypatch) is False
    assert session.preview is None


async def test_music_started_after_a_preview_failed_to_start_plays_unchanged(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user preview that could not start leaves later music without a preview."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    preview_stage = session._preview_stage
    monkeypatch.setattr(session, "_preview_stage", AsyncMock(side_effect=OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        await controller.preview(session.session_id, DETAILED)
    monkeypatch.setattr(session, "_preview_stage", preview_stage)

    assert await start_music(session, player, monkeypatch) is False
    assert session.preview is None


async def test_music_started_on_a_grouped_player_plays_no_version_it_refuses(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    overrides: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The result previews no selected version that a preview would refuse on a grouped player."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    saved = await controller.save_profile(session.session_id, FULL_TIMING, "Sofa")
    edited = controller.sessions[(await controller.edit_profile(saved.profile_id)).session_id]
    player.state.group_members = [PLAYER_ID, "player-2"]
    sent = len(overrides)

    await start_music(edited, player, monkeypatch)

    assert edited.preview is None
    assert len(overrides) == sent


async def test_user_preview_sent_while_the_result_starts_its_preview_wins(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    overrides: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Off picked while the result still prepares its own preview is what plays."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    queue = music_queue(PlaybackState.PLAYING)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    session = await start_session(controller)
    await measure_step(session)
    await measure_step(session)
    preparing = asyncio.Event()
    prepared = asyncio.Event()
    preview_stage = session._preview_stage
    calls = 0

    async def _first_stage_waits(*args: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            preparing.set()
            await prepared.wait()
        return await preview_stage(*args)

    monkeypatch.setattr(session, "_preview_stage", _first_stage_waits)
    session.finish()
    await preparing.wait()

    await controller.preview(session.session_id, OFF)
    prepared.set()
    assert session._task is not None
    await asyncio.wait([session._task])

    assert (session.preview, session._preview_key) == (OFF, session._key(OFF))
    assert overrides[-1].stage is None


async def test_test_volume_is_set_once_and_the_user_volume_returns_after_measuring(
    mass: MusicAssistant, controller: RoomCorrectionController
) -> None:
    """Every test signal plays at the test volume set once, the result brings the old volume back."""
    session = await start_session(controller, volume=35)

    await measure_step(session)
    await measure_step(session)
    levels = [call.args[1] for call in mass.players.set_volume_instantly.call_args_list]  # type: ignore[attr-defined]
    assert levels == [35]

    session.finish()
    assert session._task is not None
    await asyncio.wait([session._task])
    levels = [call.args[1] for call in mass.players.set_volume_instantly.call_args_list]  # type: ignore[attr-defined]
    assert levels == [35, ORIGINAL_VOLUME]


async def test_user_volume_returns_only_once_the_player_stopped(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player still reporting the test signal keeps the test volume until it reports stopped."""
    session = await start_session(controller, volume=35)
    await measure_step(session)
    await measure_step(session)
    player.state.playback_state = PlaybackState.PLAYING
    set_while: list[PlaybackState] = []

    async def _set_volume(_player_id: str, volume_level: int) -> None:
        set_while.append(player.state.playback_state)
        player.state.volume_level = volume_level

    monkeypatch.setattr(mass.players, "set_volume_instantly", AsyncMock(side_effect=_set_volume))
    computing = next_event(mass, lambda data: data.state == SessionState.COMPUTING)

    session.finish()
    await computing
    player.state.playback_state = PlaybackState.IDLE
    mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
    assert session._task is not None
    await asyncio.wait([session._task])

    assert set_while == [PlaybackState.IDLE]
    assert player.state.volume_level == ORIGINAL_VOLUME


async def test_session_list_shows_the_running_sessions_of_a_player(
    controller: RoomCorrectionController,
) -> None:
    """A client finds a session another client started, and never one that ended or was saved."""
    failed = await start_session(controller)
    controller.engine.level_step_error = RuntimeError("broken")  # type: ignore[union-attr]
    await measure_step(failed)
    assert failed.session_id in controller.sessions
    assert controller.list_sessions() == []
    controller.engine.level_step_error = None  # type: ignore[union-attr]

    running = await start_session(controller)

    assert [s.session_id for s in controller.list_sessions(PLAYER_ID)] == [running.session_id]
    assert controller.list_sessions("player-2") == []
    await measure_to_result(running)
    (listed,) = controller.list_sessions()
    assert (listed.session_id, listed.state, listed.profile_id) == (
        running.session_id,
        SessionState.RESULT,
        None,
    )
    saved = await controller.save_profile(running.session_id, PARAMETRIC, "Sofa")
    assert controller.list_sessions() == []
    edited = await controller.edit_profile(saved.profile_id)
    (listed,) = controller.list_sessions()
    assert (listed.session_id, listed.profile_id) == (edited.session_id, saved.profile_id)


async def test_saved_profile_plays_at_once_and_leaves_the_dsp_alone(
    mass: MusicAssistant, controller: RoomCorrectionController
) -> None:
    """Saving a version stores what the result showed and plays it, the DSP stays as it was."""
    tone = ToneControlFilter(enabled=True, bass_level=3.0)
    await mass.config.save_dsp_config(PLAYER_ID, DSPConfig(enabled=False, filters=[tone]))
    session = await start_session(controller)
    await measure_to_result(session)
    assert session.result is not None

    await controller.design(session.session_id, sound=sound_setting(preset="warm", bass_db=3.0))

    profile = await controller.save_profile(session.session_id, PARAMETRIC, " Sofa ")

    assert profile == controller.list_profiles(PLAYER_ID)[0]
    assert (profile.name, profile.variant) == ("Sofa", PARAMETRIC)
    assert profile.sound == sound_setting(preset="warm", bass_db=3.0)
    assert profile.options == session.result.default_options
    assert (profile.session_id, profile.recordings_kept) == (session.session_id, False)
    assert mass.config.get_player_dsp_config(PLAYER_ID) == DSPConfig(enabled=False, filters=[tone])
    assert controller.get_room_correction(PLAYER_ID) == RoomCorrectionSetting(
        player_id=PLAYER_ID, enabled=True, profile_id=profile.profile_id
    )
    assert session.state == SessionState.APPLIED


@pytest.mark.parametrize(
    "error", [PlayerCommandFailed("no stream"), asyncio.CancelledError()], ids=["raised", "lost"]
)
async def test_profile_saved_while_playback_fails_to_follow_ends_its_session(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
) -> None:
    """A profile that is stored owns its measurement, also when the player would not play it."""
    session = await start_session(controller)
    await measure_to_result(session)
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock(side_effect=error))

    with pytest.raises(PlayerCommandFailed):
        await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")

    (profile,) = controller.list_profiles(PLAYER_ID)
    assert (session.state, list(controller.sessions)) == (SessionState.APPLIED, [])
    assert controller.get_room_correction(PLAYER_ID) == RoomCorrectionSetting(
        player_id=PLAYER_ID, enabled=True, profile_id=profile.profile_id
    )


async def test_profile_saved_without_a_name_is_named_after_its_mode_and_day(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing or blank name becomes the mode and day, with the time once the player has it."""
    moment = datetime(2026, 3, 5, 14, 30, tzinfo=UTC)
    monkeypatch.setattr(controller_module, "LOCAL_TIMEZONE", UTC)
    monkeypatch.setattr(controller_module, "utc_timestamp", moment.timestamp)
    names = []
    for name in (None, " "):
        session = await start_session(controller)
        await measure_to_result(session)
        names.append((await controller.save_profile(session.session_id, PARAMETRIC, name)).name)

    assert names == ["Seat, 5 Mar", "Seat, 5 Mar, 14:30"]


async def test_saved_parametric_version_cuts_the_louder_speaker(
    controller: RoomCorrectionController,
) -> None:
    """The cut that centers a stereo pair at the seat plays on that speaker's taps only."""
    controller.engine.peq_channel_gain_db = {"FL": -2.0, "FR": 0.0}  # type: ignore[union-attr]
    session = await start_session(controller)
    await measure_to_result(session)

    profile = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")

    taps = correction_taps(controller, profile)
    assert taps.shape[1] == 2
    np.testing.assert_allclose(taps[:, 0], taps[:, 1] * 10 ** (-2 / 20), atol=1e-6)


async def test_saved_parametric_version_holds_the_earlier_speaker_back(
    controller: RoomCorrectionController,
) -> None:
    """A seat result whose right speaker arrives 0.5 ms later delays the left one by that much."""
    controller.engine.centering = RoomCorrectionCentering(  # type: ignore[union-attr]
        level_db=0.0, delay_ms=0.5, delay_applied=True
    )
    session = await start_session(controller)
    await measure_to_result(session)

    profile = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")

    taps = correction_taps(controller, profile)
    stored = controller.profiles.get(profile.profile_id)
    assert stored is not None
    shift = round(0.0005 * stored.correction.sample_rate)
    np.testing.assert_allclose(taps[shift:, 0], taps[: len(taps) - shift, 1], atol=1e-6)


async def test_unsaved_result_survives_cancel_and_ends_on_discard_for_every_client(
    mass: MusicAssistant, controller: RoomCorrectionController
) -> None:
    """Cancel leaves a result alone, discarding it ends it and tells every client."""
    states: list[str] = []
    mass.subscribe(
        lambda event: states.append(event.data.state), EventType.ROOM_CORRECTION_SESSION_UPDATED
    )
    session = await start_session(controller)
    await measure_to_result(session)

    with pytest.raises(InvalidCommand, match=ERROR_MESSAGES[ErrorCode.INVALID_STATE]):
        await controller.cancel_session(session.session_id)
    assert controller.get_session(session.session_id).state == SessionState.RESULT

    await controller.discard_session(session.session_id)
    assert session.session_id not in controller.sessions
    assert states[-1] == SessionState.CANCELLED


@pytest.mark.parametrize(
    "error",
    [PlayerCommandFailed("no stream"), RuntimeError("no stream"), asyncio.CancelledError()],
    ids=["raised", "any", "lost"],
)
async def test_result_discarded_while_playback_fails_to_follow_ends_all_the_same(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
) -> None:
    """A preview that playback does not leave keeps no session, file or hold on the DSP."""
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.preview(session.session_id, DETAILED)
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock(side_effect=error))
    cancelled = next_event(mass, lambda data: data.state == SessionState.CANCELLED)

    await controller.discard_session(session.session_id)

    await cancelled
    assert controller.list_sessions() == []
    assert not Path(session.session_dir).exists()
    assert session._release_dsp_live is None


@pytest.mark.parametrize(
    "error", [PlayerCommandFailed("no stream"), asyncio.CancelledError()], ids=["raised", "lost"]
)
async def test_preview_ended_while_playback_fails_to_follow_is_over_for_every_client(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
) -> None:
    """The command tells of the failure, and everyone else that the preview ended."""
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.preview(session.session_id, DETAILED)
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock(side_effect=error))
    ended = next_event(mass, lambda data: data.preview is None)

    with pytest.raises(PlayerCommandFailed):
        await controller.preview(session.session_id, None)

    async with asyncio.timeout(5):
        await ended
    assert session._release_dsp_live is None


async def test_session_whose_player_cannot_be_given_back_still_lets_the_microphone_go(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session that no command reaches any more never goes on recording the room."""
    capture = FakeCapture()
    session = await start_session(controller, capture)
    await measure_step(session)
    monkeypatch.setattr(session, "_end_measuring", AsyncMock(side_effect=RuntimeError("broken")))

    with pytest.raises(RuntimeError, match="broken"):
        await controller.discard_session(session.session_id)

    assert (session.state, capture.closed) == (SessionState.CANCELLED, True)


async def test_idle_unsaved_result_stops_its_preview_and_stays(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The idle close of an unsaved result only ends the preview, the result stays listed."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.preview(session.session_id, PARAMETRIC)
    # idle only once the preview plays, which can take longer than the idle time
    monkeypatch.setattr(controller_module, "IDLE_CLOSE_SECONDS", 0.01)
    preview_ended = next_event(mass, lambda data: data.preview is None)
    controller._arm_idle_close(session.session_id)

    await preview_ended

    assert [listed.state for listed in controller.list_sessions()] == [SessionState.RESULT]


@pytest.mark.parametrize("end", ["save", "discard"])
async def test_session_keeps_the_dsp_of_its_player_live_until_it_is_saved_or_ends(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    end: str,
) -> None:
    """Streams that start during a session follow its switches, and no longer once it is over."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    held = mass.streams.audio.is_dsp_live(PLAYER_ID)

    if end == "save":
        await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    else:
        await controller.discard_session(session.session_id)

    assert (held, mass.streams.audio.is_dsp_live(PLAYER_ID)) == (True, False)


async def test_idle_unsaved_result_lets_the_dsp_go_until_its_next_command(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A result nobody works on stops holding the player's DSP live, a command holds it again."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.preview(session.session_id, PARAMETRIC)
    # idle only once the preview plays, which can take longer than the idle time
    monkeypatch.setattr(controller_module, "IDLE_CLOSE_SECONDS", 0.01)
    preview_ended = next_event(mass, lambda data: data.preview is None)
    controller._arm_idle_close(session.session_id)
    await preview_ended
    idle = mass.streams.audio.is_dsp_live(PLAYER_ID)
    monkeypatch.setattr(controller_module, "IDLE_CLOSE_SECONDS", 60)

    await controller.preview(session.session_id, PARAMETRIC)

    assert (idle, mass.streams.audio.is_dsp_live(PLAYER_ID)) == (False, True)


async def test_preview_shows_as_switching_until_the_player_plays_it(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A switch is heard once the player's applied event has come and its seconds have passed."""
    session = await start_session(controller)
    await measure_to_result(session)

    loop = asyncio.get_running_loop()
    real_time = loop.time
    skipped = 0.0
    monkeypatch.setattr(loop, "time", lambda: real_time() + skipped)

    async def _stream_takes_it(_dsp_config_id: str, _heard_late: bool) -> LiveDspAnswer:
        return LiveDspAnswer(True, loop.time() + 60.0)

    mass.streams.audio.add_live_dsp_handler(_stream_takes_it)
    applied = asyncio.Event()
    mass.subscribe(lambda _event: applied.set(), EventType.PLAYER_DSP_APPLIED, PLAYER_ID)

    data = await controller.preview(session.session_id, PARAMETRIC)
    await applied.wait()
    waiting = session.snapshot().preview_switching
    heard = next_event(mass, lambda data: not data.preview_switching)
    skipped += 61.0
    await heard

    assert (data.preview_switching, waiting) == (True, True)


async def test_saved_variants_play_at_the_preview_level(
    controller: RoomCorrectionController,
) -> None:
    """A saved profile plays as loud as its preview, so saving changes no level."""
    for variant in (PARAMETRIC, DETAILED):
        session = await start_session(controller)
        await measure_to_result(session)
        gain_db = session._preview_gain(session._key(variant))

        profile = await controller.save_profile(session.session_id, variant, variant)

        stage = controller.correction_stage(controller._get_profile(profile.profile_id))
        assert stage.gain_db == pytest.approx(gain_db, abs=0.01)


async def test_quieter_figure_is_what_a_version_loses_against_no_correction_once_saved(
    controller: RoomCorrectionController,
) -> None:
    """Every version plays at the quietest default once saved, 3 dB under no correction."""
    session = await start_session(controller)

    await measure_to_result(session)

    assert session.result is not None
    quieter_db = session.result.quieter_db
    assert (quieter_db[OFF], quieter_db[PARAMETRIC]) == (3.0, 3.0)


@pytest.mark.parametrize("band_hz", [(20.0, 90.0), (9000.0, 20000.0)])
def test_loudness_counts_the_deep_bass_and_the_top_octave(band_hz: tuple[float, float]) -> None:
    """A lift below 100 Hz or above 8 kHz makes a response louder, as on music."""
    freqs = np.geomspace(20.0, 20000.0, 241)
    lifted = np.where((freqs >= band_hz[0]) & (freqs <= band_hz[1]), 6.0, 0.0)

    assert audio_utils.perceived_level_db(lifted, freqs) > (
        audio_utils.perceived_level_db(np.zeros(len(freqs)), freqs) + 0.3
    )


async def test_level_match_stays_while_other_sounds_are_tried(
    controller: RoomCorrectionController,
) -> None:
    """A version plays at the same level however many quieter sounds were tried before."""
    session = await start_session(controller)
    await measure_to_result(session)
    before = session._preview_gain(session._key(PARAMETRIC))

    await controller.design(session.session_id, sound=sound_setting(treble_db=-6.0))
    await controller.design(session.session_id, sound=sound_setting(treble_db=0.0))

    assert session._preview_gain(session._key(PARAMETRIC)) == before


async def test_versions_quieter_than_every_default_still_play_level_matched(
    controller: RoomCorrectionController,
) -> None:
    """Versions a few dB apart, also below the quietest default version, play equally loud."""
    session = await start_session(controller)
    await measure_to_result(session)

    data = await controller.design(session.session_id, sound=sound_setting(treble_db=-4.5))

    assert data.result is not None
    played = {
        variant: VERSION_LEVEL_DB[variant] - 4.5 + session._preview_gain(session._key(variant))
        for variant in map(RoomCorrectionVariant, data.result.quieter_db)
    }
    assert {OFF, PARAMETRIC} <= set(played)
    assert max(played.values()) - min(played.values()) == pytest.approx(0.0, abs=0.01)


async def test_designs_of_earlier_sounds_are_dropped(
    controller: RoomCorrectionController,
) -> None:
    """A session keeps the designs of its current sound and the presets, not every sound tried."""
    session = await start_session(controller)
    await measure_to_result(session)

    for bass_db in (1.5, 3.0, 4.5):
        await controller.design(session.session_id, sound=sound_setting(bass_db=bass_db))

    assert {sound.bass_db for _, sound, _ in session._designs} == {0.0, 4.5}


async def test_design_ahead_skips_what_a_newer_change_made_stale(
    controller: RoomCorrectionController,
) -> None:
    """A background design still waiting for its turn is dropped once the options change."""
    session = await start_session(controller)
    await measure_to_result(session)
    assert session._background is not None
    await asyncio.wait([session._background])
    session.selected = DETAILED
    engine = cast("FakeEngine", controller.engine)
    engine.designed.clear()

    async with session.controller.engine_lock:
        session._design_ahead()
        while not session._design_tasks:
            await asyncio.sleep(0)
        change = asyncio.create_task(
            controller.design(session.session_id, options={DIP_LIFT: True})
        )
        while session._target[1] == DesignOptions():
            await asyncio.sleep(0)
    await change

    assert all(options.dip_lift for _, _, options in engine.designed)


async def test_design_skipped_ahead_as_stale_is_designed_once_asked_for(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preset the background skipped after the user picked another version still designs later."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    assert session._background is not None
    await asyncio.wait([session._background])
    await session._run_ahead(
        [(DETAILED, result_module.Sound(RoomCorrectionSoundPreset.WARM), session.options)]
    )

    await controller.preview(session.session_id, DETAILED)
    data = await controller.design(session.session_id, sound=sound_setting(preset="warm"))

    assert data.result is not None
    assert (data.result.selected, data.result.design.sound.preset) == (DETAILED, "warm")


async def test_designs_of_the_shown_result_stay_while_a_newer_change_is_designed(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change that finishes while a newer one is still designed keeps what the result shows."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.preview(session.session_id, DETAILED)
    # the detailed version with dip lift is then designed, so turning it on only hands the stream over
    await controller.preview(session.session_id, DETAILED, {DIP_LIFT: True})
    switching = asyncio.Event()
    switched = asyncio.Event()

    async def _slow_switch(*_args: Any) -> None:
        switching.set()
        await switched.wait()

    monkeypatch.setattr(mass.config, "follow_dsp_change", _slow_switch)
    dropping = asyncio.Event()
    forget_stale = session._forget_stale

    async def _forget_stale() -> None:
        dropping.set()
        await forget_stale()

    monkeypatch.setattr(session, "_forget_stale", _forget_stale)
    first = asyncio.create_task(controller.design(session.session_id, options={DIP_LIFT: True}))
    await switching.wait()
    async with session.controller.engine_lock:
        second = asyncio.create_task(
            controller.design(session.session_id, options={FULL_RANGE: True})
        )
        while not session._target[1].full_range:
            await asyncio.sleep(0)
        switched.set()
        # the first change drops what it no longer needs, then waits behind the second
        await dropping.wait()
        kept = [variant for variant in (OFF, DETAILED) if session._key(variant) in session._designs]
    results = await asyncio.gather(first, second, return_exceptions=True)

    assert kept == [OFF, DETAILED]
    assert not [result for result in results if isinstance(result, BaseException)]
    assert session.result is not None
    assert session.result.design.options[FULL_RANGE] is True


@pytest.mark.parametrize(
    ("second_change", "expected"),
    [
        # turned back off before the first design is ready
        ({DIP_LIFT: False}, {DIP_LIFT: False, FULL_RANGE: False}),
        # another option turned on meanwhile keeps the first one
        ({FULL_RANGE: True}, {DIP_LIFT: True, FULL_RANGE: True}),
    ],
)
async def test_option_changed_while_an_earlier_change_is_designed_ends_as_the_user_left_it(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    second_change: dict[str, bool],
    expected: dict[str, bool],
) -> None:
    """A change sent while an earlier one is designed builds on it, and the earlier never shows."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)

    async with session.controller.engine_lock:
        first = asyncio.create_task(controller.design(session.session_id, options={DIP_LIFT: True}))
        while not session._target[1].dip_lift:
            await asyncio.sleep(0)
        second = asyncio.create_task(controller.design(session.session_id, options=second_change))
        while not (second.done() or session._design_count > 1):
            await asyncio.sleep(0)
    results = await asyncio.gather(first, second, return_exceptions=True)

    assert not [result for result in results if isinstance(result, BaseException)]
    assert session.result is not None
    assert {
        option: session.result.design.options[option] for option in (DIP_LIFT, FULL_RANGE)
    } == expected


async def test_version_picked_during_a_design_change_is_designed_for_the_new_options(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version picked while the options change becomes the selected one once it is designed."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.preview(session.session_id, DETAILED)
    await controller.preview(session.session_id, OFF)
    switching = asyncio.Event()
    switched = asyncio.Event()

    async def _slow_switch(*_args: Any) -> None:
        if not switching.is_set():
            switching.set()
            await switched.wait()

    monkeypatch.setattr(mass.config, "follow_dsp_change", _slow_switch)
    engine = cast("FakeEngine", controller.engine)
    design_versions = engine.design_versions
    designing = threading.Event()

    def _slow_p(
        state: Any,
        variants: list[RoomCorrectionVariant],
        target: TargetCurve,
        options: DesignOptions,
    ) -> dict[RoomCorrectionVariant, VersionDesign]:
        if variants == [PARAMETRIC] and options.dip_lift:
            designing.wait(5)
        return design_versions(state, variants, target, options)

    monkeypatch.setattr(engine, "design_versions", _slow_p)
    picked = asyncio.create_task(controller.preview(session.session_id, PARAMETRIC))
    await switching.wait()
    try:
        await controller.design(session.session_id, options={DIP_LIFT: True})
        switched.set()
        while not (picked.done() or session._key(PARAMETRIC) in session._asked):
            await asyncio.sleep(0)
    finally:
        designing.set()
    data = await picked

    assert data.result is not None
    assert (data.result.selected, data.result.design.options[DIP_LIFT]) == (PARAMETRIC, True)


async def test_preview_streams_only_the_version_it_plays(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    overrides: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each preview hands the stream a chain with the version that plays, at its level match."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=48000, bit_depth=32, channels=2
    )

    for variant in (PARAMETRIC, DETAILED):
        await controller.preview(session.session_id, variant)

        preview = overrides[-1]
        assert isinstance(preview, RoomCorrectionPreview)
        assert preview.stage is not None
        assert preview.gain_db == pytest.approx(session.level_match_gain(session._key(variant)))
        plan = mass.streams.audio.get_player_output_plan(PLAYER_ID, pcm_format, pcm_format)
        assert [
            item.inputs[0].path for item in plan.filter_params if isinstance(item, ComplexFilter)
        ] == [preview.stage.ir_path]

    await controller.preview(session.session_id, None)

    assert overrides[-1] is None
    plan = mass.streams.audio.get_player_output_plan(PLAYER_ID, pcm_format, pcm_format)
    assert plan.filter_params == []


@pytest.mark.parametrize("dsp_on", [True, False])
async def test_preview_plays_loudness_only_while_the_dsp_switch_is_on(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    dsp_on: bool,
) -> None:
    """A preview plays with the player's DSP as it is, loudness stays as its switch says."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    await mass.config.save_dsp_config(
        PLAYER_ID,
        DSPConfig(enabled=dsp_on, filters=[LoudnessFilter(enabled=True, reference_volume=40)]),
    )
    session = await start_session(controller)
    await measure_to_result(session)
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=48000, bit_depth=32, channels=2
    )

    await controller.preview(session.session_id, DETAILED)

    plan = mass.streams.audio.get_player_output_plan(PLAYER_ID, pcm_format, pcm_format)
    assert (plan.output_details.dsp.loudness_bass_db is not None) is dsp_on


async def test_sound_change_plays_the_selected_version_redesigned(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    overrides: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sound change waits for the selected version only and plays it, the rest follow."""
    restart = AsyncMock()
    monkeypatch.setattr(mass.config, "follow_dsp_change", restart)
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.preview(session.session_id, DETAILED)
    assert session._background is not None
    await session._background
    engine = cast("FakeEngine", controller.engine)
    engine.designed.clear()

    data = await controller.design(session.session_id, sound=sound_setting(treble_db=1.5))

    variants, target, _ = engine.designed[0]
    assert (variants, target.treble_db) == ([OFF], 1.5)
    assert engine.designed[1][0] == [DETAILED]
    assert data.result is not None
    assert DETAILED in data.result.quieter_db
    assert session._preview_key is not None
    assert (session._preview_key[0], restart.await_count) == (DETAILED, 2)
    # the detailed version got 1.5 dB louder with the treble and still plays at the
    # reference, the level of the quietest version
    assert overrides[-1].gain_db == pytest.approx(-3.0 - (-2.0 + 1.5))
    assert session._background is not None
    await session._background
    assert session.result is not None
    assert set(session.result.quieter_db) == set(VARIANTS)


async def test_off_stays_off_through_a_sound_change(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off never becomes the selected version, and a sound change while it plays keeps it."""
    restart = AsyncMock()
    monkeypatch.setattr(mass.config, "follow_dsp_change", restart)
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.preview(session.session_id, DETAILED)
    await controller.preview(session.session_id, OFF)

    data = await controller.design(session.session_id, sound=sound_setting(bass_db=-1.5))

    assert session._preview_key is not None
    assert (session._preview_key[0], restart.await_count) == (OFF, 3)
    assert data.result is not None
    assert (data.preview, data.result.selected) == (OFF, DETAILED)
    assert DETAILED in data.result.quieter_db


async def test_off_follows_the_loudness_of_the_selected_version(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    overrides: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Off plays as loud as the selected version, also once a sound change makes it quieter."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.preview(session.session_id, DETAILED)
    await controller.preview(session.session_id, OFF)

    await controller.design(session.session_id, sound=sound_setting(treble_db=-1.5))

    # the detailed version drops to -3.5, below the reference of -3, and off at -1.5 follows it
    assert overrides[-1].gain_db == pytest.approx(-2.0)


async def test_design_without_a_change_designs_nothing(
    controller: RoomCorrectionController,
) -> None:
    """Sending the setting the result already has returns it as it is."""
    session = await start_session(controller)
    await measure_to_result(session)
    engine = cast("FakeEngine", controller.engine)
    assert session._background is not None
    await session._background
    engine.designed.clear()

    data = await controller.design(
        session.session_id, sound_setting(preset="neutral"), {DIP_LIFT: False}
    )

    assert engine.designed == []
    assert data.result is not None
    assert data.result.design.sound == RoomCorrectionSound()


@pytest.mark.parametrize(
    ("sound", "options"),
    [
        (sound_setting(bass_db=2.0), None),
        (sound_setting(treble_db=16.5), None),
        (sound_setting(preset="loud"), None),
        (None, {"dip_lift": 1}),
    ],
)
async def test_design_refuses_values_off_the_offered_steps(
    controller: RoomCorrectionController,
    sound: RoomCorrectionSound | None,
    options: dict[Any, Any] | None,
) -> None:
    """A sound or option the result does not offer is refused and changes nothing."""
    session = await start_session(controller)
    await measure_to_result(session)

    with pytest.raises(InvalidDataError):
        await controller.design(session.session_id, sound=sound, options=options)

    assert session.result is not None
    assert session.result.design == RoomCorrectionDesign(
        sound=RoomCorrectionSound(), options=session.result.default_options
    )


@pytest.mark.parametrize("command", ["design", "preview", "save"])
async def test_command_refuses_an_option_it_does_not_know(
    controller: RoomCorrectionController, command: str
) -> None:
    """A design option this server does not know is refused and changes nothing."""
    session = await start_session(controller)
    await measure_to_result(session)
    handler = APICommandHandler.parse("room_correction/session/design", controller.design)
    message = {"session_id": session.session_id, "options": {"room_eq": True, DIP_LIFT: True}}
    # the options as the API hands them to a command
    options = parse_arguments(handler.signature, handler.type_hints, message)["options"]
    sends: dict[str, Callable[[], Coroutine[Any, Any, Any]]] = {
        "design": lambda: controller.design(session.session_id, options=options),
        "preview": lambda: controller.preview(session.session_id, PARAMETRIC, options),
        "save": lambda: controller.save_profile(session.session_id, PARAMETRIC, "Sofa", options),
    }

    with pytest.raises(InvalidDataError, match="room_eq"):
        await sends[command]()

    assert session.result is not None
    assert session.result.design.options[DIP_LIFT] is False
    assert session.preview is None
    assert controller.list_profiles(PLAYER_ID) == []


async def test_design_takes_bass_and_treble_up_to_15_db(
    controller: RoomCorrectionController,
) -> None:
    """The bass and treble sliders reach 15 dB either way."""
    session = await start_session(controller)
    await measure_to_result(session)

    data = await controller.design(session.session_id, sound_setting(bass_db=15.0, treble_db=-15.0))

    assert data.result is not None
    assert (data.result.design.sound.bass_db, data.result.design.sound.treble_db) == (15.0, -15.0)


async def test_reference_turns_neutral_once_neutral_stops_following_the_speaker(
    controller: RoomCorrectionController,
) -> None:
    """Reference becomes Neutral, the same curve then, once the microphone limits apply again."""
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.design(
        session.session_id, sound_setting(preset="reference"), {IGNORE_MIC_LIMITS: True}
    )
    assert session.sound.preset == "reference"

    data = await controller.design(session.session_id, options={IGNORE_MIC_LIMITS: False})

    assert data.result is not None
    assert data.result.design.sound.preset == "neutral"


async def test_option_override_plays_and_leaves_the_result(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An option toggled for a preview plays without changing the result."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.preview(session.session_id, PARAMETRIC)

    toggled = await controller.preview(session.session_id, PARAMETRIC, {RINGING_CORRECTION: False})
    playing = session._preview_key
    data = await controller.preview(session.session_id, DETAILED, {})

    assert playing is not None
    assert playing[2].ringing_correction is False
    assert toggled.result is not None
    assert toggled.result.design.options[RINGING_CORRECTION] is True
    assert data.result is not None
    assert data.result.design.options[RINGING_CORRECTION] is True
    assert data.result.selected == PARAMETRIC


async def test_preview_ended_while_it_starts_leaves_the_stored_dsp(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    overrides: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ending a preview that is still being prepared keeps the player on its stored DSP."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    preparing = asyncio.Event()
    prepared = asyncio.Event()
    stage = session._preview_stage

    async def _slow_stage(*args: Any) -> Any:
        preparing.set()
        await prepared.wait()
        return await stage(*args)

    monkeypatch.setattr(session, "_preview_stage", _slow_stage)
    starting = asyncio.create_task(controller.preview(session.session_id, PARAMETRIC))
    await preparing.wait()

    await controller.preview(session.session_id, None)
    prepared.set()
    await starting

    assert session.snapshot().preview is None
    assert overrides[-1] is None


async def test_preview_started_before_a_sound_change_still_plays(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preview whose filters are still prepared when a sound change lands starts anyway."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    preparing = asyncio.Event()
    prepared = asyncio.Event()
    stage = session._preview_stage

    async def _slow_stage(*args: Any) -> Any:
        if not preparing.is_set():
            preparing.set()
            await prepared.wait()
        return await stage(*args)

    monkeypatch.setattr(session, "_preview_stage", _slow_stage)
    starting = asyncio.create_task(controller.preview(session.session_id, OFF))
    await preparing.wait()

    await controller.design(session.session_id, sound=sound_setting(treble_db=1.5))
    prepared.set()
    data = await starting

    assert data.preview == OFF


async def test_version_saved_while_the_design_changes_keeps_its_level(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A design change that ends while the filters of a save are prepared leaves the save alone."""
    session = await start_session(controller)
    await measure_to_result(session)
    await session.set_design(sound=sound_setting(treble_db=1.5))
    gain_db = session.level_match_gain(session._key(PARAMETRIC))
    correction = session._correction

    async def _correction_during_a_change(*args: Any) -> Any:
        taps = await correction(*args)
        await session.set_design(sound=sound_setting(treble_db=3.0))
        return taps

    monkeypatch.setattr(session, "_correction", _correction_during_a_change)

    details, _wav, _room = await session.profile(PARAMETRIC)

    assert session.sound.treble_db == 3.0
    assert details.sound.treble_db == 1.5
    assert details.level_match_db == pytest.approx(gain_db)
    assert not session._asked


@pytest.mark.parametrize("saved", [False, True])
async def test_design_change_that_outlives_its_session_plays_nothing(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    saved: bool,
) -> None:
    """A session that ends while a change is designed neither shows nor designs it further."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    ahead = MagicMock()
    async with session.controller.engine_lock:
        change = asyncio.create_task(session.set_design(sound=sound_setting(treble_db=1.5)))
        while not session._design_tasks:
            await asyncio.sleep(0)
        ending = asyncio.create_task(
            session.close_saved() if saved else controller.discard_session(session.session_id)
        )
        while session.state == SessionState.RESULT:
            await asyncio.sleep(0)
        monkeypatch.setattr(session, "_design_ahead", ahead)
    await asyncio.gather(change, ending)

    assert session.sound.treble_db == 0.0
    ahead.assert_not_called()


async def test_design_that_finishes_late_keeps_the_version_a_newer_preview_selected(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sound change still being designed leaves the selection to the preview sent meanwhile."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.preview(session.session_id, DETAILED)
    await controller.preview(session.session_id, PARAMETRIC)
    await controller.engine_lock.acquire()
    designing = asyncio.create_task(
        controller.design(session.session_id, sound=sound_setting(treble_db=1.5))
    )
    await asyncio.sleep(0)

    await controller.preview(session.session_id, DETAILED)
    controller.engine_lock.release()
    shown = await designing

    assert shown.result is not None
    assert (shown.preview, shown.result.selected) == (DETAILED, DETAILED)


async def test_preview_that_a_newer_one_overtook_does_not_select_its_version(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preview that still waits for its design when another is asked for selects nothing."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    entered = threading.Event()
    release = threading.Event()
    design_versions = FakeEngine.design_versions

    def _design(
        state: Any, variants: list[RoomCorrectionVariant], target: Any, options: Any
    ) -> Any:
        if variants == [DETAILED] and target.treble_db:
            entered.set()
            release.wait()
        return design_versions(
            cast("FakeEngine", controller.engine), state, variants, target, options
        )

    monkeypatch.setattr(controller.engine, "design_versions", _design)
    await controller.design(session.session_id, sound=sound_setting(treble_db=1.5))
    waiting = asyncio.create_task(controller.preview(session.session_id, DETAILED))
    await asyncio.to_thread(entered.wait)
    await asyncio.sleep(0)

    await controller.preview(session.session_id, OFF)
    release.set()
    await waiting

    assert (session.preview, session.selected) == (OFF, PARAMETRIC)


async def test_preview_that_fails_to_start_is_not_reported(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first preview whose filters could not be prepared leaves the session without one."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    monkeypatch.setattr(session, "_preview_stage", AsyncMock(side_effect=OSError("disk full")))

    with pytest.raises(OSError, match="disk full"):
        await controller.preview(session.session_id, PARAMETRIC)

    assert session.snapshot().preview is None


async def test_clients_hear_that_a_preview_they_saw_did_not_start(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An event sent while the filters are prepared is followed by one without the preview."""
    session = await start_session(controller)
    await measure_to_result(session)
    previews: list[Any] = []
    mass.subscribe(
        lambda event: previews.append(event.data.preview),
        EventType.ROOM_CORRECTION_SESSION_UPDATED,
    )

    async def _preview_stage(_key: Any) -> None:
        session._notify()
        raise OSError("disk full")

    monkeypatch.setattr(session, "_preview_stage", _preview_stage)

    with pytest.raises(OSError, match="disk full"):
        await controller.preview(session.session_id, PARAMETRIC)
    await asyncio.sleep(0)

    assert previews == [PARAMETRIC, None]


async def test_clients_hear_of_a_preview_that_playback_failed_to_follow(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The preview is set for what plays next, so clients see it and can end it."""
    session = await start_session(controller)
    await measure_to_result(session)
    follow = AsyncMock(side_effect=PlayerCommandFailed("no answer"))
    monkeypatch.setattr(mass.config, "follow_dsp_change", follow)
    shown = next_event(mass, lambda data: data.preview == PARAMETRIC)

    with pytest.raises(PlayerCommandFailed):
        await controller.preview(session.session_id, PARAMETRIC)

    assert (await asyncio.wait_for(shown, 1)).preview == PARAMETRIC


async def test_grouping_the_player_ends_the_preview_and_says_so(
    mass: MusicAssistant, controller: RoomCorrectionController, player: PlayerDouble
) -> None:
    """A grouped player loses its preview, takes no new one, and gets both back once ungrouped."""
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.preview(session.session_id, DETAILED)

    player.state.group_members = [PLAYER_ID, "player-2"]
    ended = next_event(mass, lambda data: data.preview is None)
    mass.signal_event(EventType.PLAYER_UPDATED, object_id=PLAYER_ID, data=player.state)
    grouped = await ended
    streamed = mass.streams.audio._room_correction_previews.get(PLAYER_ID)
    with pytest.raises(ActionUnavailable, match=ERROR_MESSAGES[ErrorCode.GROUPED_PLAYER]):
        await controller.preview(session.session_id, DETAILED)
    player.state.group_members = []
    cleared = next_event(mass, lambda data: data.error is None)
    mass.signal_event(EventType.PLAYER_UPDATED, object_id=PLAYER_ID, data=player.state)
    await cleared
    alone = await controller.preview(session.session_id, DETAILED)

    assert (grouped.error, streamed) == (ErrorCode.GROUPED_PLAYER, None)
    assert alone.preview == DETAILED


async def test_result_of_a_grouped_player_can_still_be_saved(
    controller: RoomCorrectionController, player: PlayerDouble
) -> None:
    """Grouping keeps no version from being saved, the stream decides where a profile plays."""
    session = await start_session(controller)
    await measure_to_result(session)
    player.state.group_members = [PLAYER_ID, "player-2"]

    profile = await controller.save_profile(session.session_id, BASS_TIMING, "Sofa")

    assert profile.variant == BASS_TIMING


async def test_save_checks_the_access_again_once_the_version_is_designed(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A player that went under a leader the user may not use meanwhile gets no profile there."""
    session = await start_session(controller)
    await measure_to_result(session)
    design = session.profile

    async def _grouped_while_designed(*args: Any, **kwargs: Any) -> Any:
        saved = await design(*args, **kwargs)
        monkeypatch.setattr(
            controller.mass.config, "get_player_dsp_config_id", lambda _player_id: "leader"
        )
        return saved

    monkeypatch.setattr(session, "profile", _grouped_while_designed)

    with as_user([PLAYER_ID]), pytest.raises(InsufficientPermissions):
        await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")

    assert controller.profiles.player_profiles("leader") == []
    assert controller.profiles.player_profiles(PLAYER_ID) == []


async def test_a_user_whose_player_went_under_a_leader_they_may_not_use_can_discard_its_result(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Giving the result up only needs the session's own player, a preview the leader too."""
    session = await start_session(controller)
    await measure_to_result(session)
    monkeypatch.setattr(
        controller.mass.config, "get_player_dsp_config_id", lambda _player_id: "leader"
    )

    with as_user([PLAYER_ID]):
        with pytest.raises(InsufficientPermissions):
            await controller.preview(session.session_id, PARAMETRIC)
        await controller.discard_session(session.session_id)

    assert session.session_id not in controller.sessions


async def test_room_session_offers_only_level_variants(
    controller: RoomCorrectionController,
) -> None:
    """The timing versions are refused for a room measurement, with the reason clients show."""
    session = await start_session(controller, mode=RoomCorrectionMode.ROOM)
    await measure_to_result(session)

    with pytest.raises(ActionUnavailable, match=ERROR_MESSAGES[ErrorCode.ROOM_MODE]):
        await controller.save_profile(session.session_id, FULL_TIMING, "Sofa")

    assert session.result is not None
    assert session.result.variants[BASS_TIMING].not_allowed == ErrorCode.ROOM_MODE


async def test_real_engine_session_corrects_a_simulated_room(
    mass: MusicAssistant, player: PlayerDouble, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A whole session on a simulated room yields a parametric version that brings the room closer to target and plays as designed."""
    monkeypatch.setattr(
        mass.players,
        "get_player",
        lambda player_id, *_args, **_kwargs: player if player_id == PLAYER_ID else None,
    )
    monkeypatch.setattr(mass.players, "get_fresh_start_protocol", lambda _player: None)
    monkeypatch.setattr(mass.players, "set_volume_instantly", AsyncMock())
    monkeypatch.setattr(mass.players, "cmd_stop", AsyncMock())
    monkeypatch.setattr(mass.players, "get_active_queue", lambda _player: None)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: None)
    controller = mass.room_correction
    data = await controller.start_session(PLAYER_ID)
    session = controller.sessions[data.session_id]
    phone = SimulatedPhone(
        CaptureConnection(
            MagicMock(closed=True, close=AsyncMock()),
            FS,
            "f32le",
            RoomCorrectionCapturePlatform.ANDROID,
            "Pixel 8",
        )
    )
    patch_session(monkeypatch, "SIGNAL_FETCH_WAIT_SECONDS", 0.0)
    patch_session(monkeypatch, "asyncio", _PhoneClock(phone))
    monkeypatch.setattr(
        mass.players,
        "play_media",
        AsyncMock(
            side_effect=lambda *_: phone.play(
                str(Path(session.session_dir) / PLAYING_SIGNAL_FILENAME)
            )
        ),
    )
    await session.attach_capture(phone.connection)
    streaming = asyncio.create_task(phone.stream())
    try:
        await measure_step(session)
        # the simulated room's fifth spot is too close to its fourth and gets refused
        for spot in range(4):
            phone.spot = spot
            await measure_step(session)
        session.finish()
        assert session._task is not None
        await asyncio.wait([session._task])
    finally:
        streaming.cancel()

    assert session.state == SessionState.RESULT, (session.error, session.issues)
    # the fixed target is the one `deviation_db` measures against
    await controller.design(session.session_id, sound_setting(preset="reference"))
    assert session._data is not None
    design = session._designs[session._key(PARAMETRIC)]
    for index, channel in enumerate(CHANNELS):
        power = np.mean(
            [
                np.abs(sig.freqz(room_ir(index, spot), worN=FREQ_HZ, fs=FS)[1]) ** 2
                for spot in range(session.spots_recommended)
            ],
            axis=0,
        )
        room_db = 10 * np.log10(smooth_power(power, 1 / 6))
        corrected_db = room_db + peq_response_db(
            design.peq_bands, design.peq_preamp_db, channel, FREQ_HZ, FS
        )
        assert deviation_db(corrected_db) < 0.6 * deviation_db(room_db)
    profile = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    taps = correction_taps(controller, profile)
    stored = controller.profiles.get(profile.profile_id)
    assert stored is not None
    assert session._data is not None
    sample_rate = stored.correction.sample_rate
    freqs = np.asarray(session._data.freq_hz)
    for index, channel in enumerate(CHANNELS):
        np.testing.assert_allclose(
            fir_response_db(taps[:, index], freqs, sample_rate),
            np.subtract(design.after_db[channel], session._data.channels[channel].before_db),
            atol=0.05,
        )


async def test_pair_cancel_is_refused_when_no_mode_qualifies(
    controller: RoomCorrectionController,
) -> None:
    """Without a mode the pair can cancel, a preview or save with pair cancel is refused."""
    session = await start_session(controller)
    await measure_to_result(session)

    with pytest.raises(ActionUnavailable, match=ERROR_MESSAGES[ErrorCode.NO_PAIR_CANCEL]):
        await controller.save_profile(session.session_id, DETAILED, "Sofa", {PAIR_CANCEL: True})
    with pytest.raises(ActionUnavailable, match=ERROR_MESSAGES[ErrorCode.NO_PAIR_CANCEL]):
        await controller.preview(session.session_id, DETAILED, {PAIR_CANCEL: True})
    with pytest.raises(ActionUnavailable, match=ERROR_MESSAGES[ErrorCode.NO_PAIR_CANCEL]):
        await controller.design(session.session_id, options={PAIR_CANCEL: True})


async def test_pair_cancel_plays_the_joint_design_then_the_cross_feed(
    controller: RoomCorrectionController,
) -> None:
    """Each true stereo path carries the correction of the side it starts from."""
    controller.engine.pair_cancel = True  # type: ignore[union-attr]
    saved = []
    for variant in (DETAILED, OFF):
        session = await start_session(controller)
        await measure_to_result(session)
        await controller.design(session.session_id, options={PAIR_CANCEL: True})
        saved.append(await controller.save_profile(session.session_id, variant, variant))
    profile, off = saved

    # left 1 and right 2 from the joint design, through FL>FL 1, FR>FR 1, FR>FL 0.25, FL>FR 0.5
    np.testing.assert_allclose(correction_taps(controller, profile), [[1.0, 2.0, 0.5, 0.5]])
    assert profile.options[PAIR_CANCEL] is True
    # off plays nothing at all, also with the pair cancel option on
    np.testing.assert_allclose(correction_taps(controller, off), [[1.0]])


async def test_pair_cancel_and_sound_change_while_grouped(
    controller: RoomCorrectionController, player: PlayerDouble
) -> None:
    """Grouping stops only the preview: pair cancel is still offered and the design still changes."""
    controller.engine.pair_cancel = True  # type: ignore[union-attr]
    session = await start_session(controller)
    await measure_to_result(session)
    player.state.group_members = [PLAYER_ID, "player-2"]
    assert session.result is not None
    offered = PAIR_CANCEL in session.result.available_options

    await controller.design(session.session_id, options={PAIR_CANCEL: True})
    data = await controller.design(session.session_id, sound=sound_setting(bass_db=1.5))

    assert offered
    assert data.result is not None
    assert (data.result.design.options[PAIR_CANCEL], data.result.design.sound.bass_db) == (
        True,
        1.5,
    )


async def test_ending_a_pair_cancel_preview_removes_its_taps(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The taps written for a preview, pair cancel ones too, go with the session."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    controller.engine.pair_cancel = True  # type: ignore[union-attr]
    session = await start_session(controller)
    await measure_to_result(session)

    await controller.preview(session.session_id, DETAILED, {PAIR_CANCEL: True})

    assert list(Path(session.session_dir).glob("preview_*.wav")) != []

    await controller.discard_session(session.session_id)

    assert list(Path(session.session_dir).glob("preview_*.wav")) == []


async def test_failed_switch_of_a_running_preview_to_pair_cancel_leaves_no_override(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    overrides: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A preview that cannot add pair cancel ends, so the player plays its stored DSP again."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    controller.engine.pair_cancel = True  # type: ignore[union-attr]
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.preview(session.session_id, DETAILED)
    monkeypatch.setattr(audio_utils, "write_wav", MagicMock(side_effect=OSError("disk full")))

    with pytest.raises(OSError, match="disk full"):
        await controller.preview(session.session_id, DETAILED, {PAIR_CANCEL: True})

    assert overrides[-1] is None
    assert session.preview is None


async def test_measurement_survives_a_preview_the_disk_has_no_room_for(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The result stays, without a preview, when the taps for the resumed music cannot be written."""
    queue = music_queue(PlaybackState.PLAYING)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    write = sf.write
    refused = []

    def _write(path: str, *args: Any, **kwargs: Any) -> None:
        if Path(path).name.startswith("preview_"):
            refused.append(path)
            Path(path).touch()
            raise sf.LibsndfileError(2)
        write(path, *args, **kwargs)

    monkeypatch.setattr(sf, "write", _write)

    await measure_to_result(session)

    assert refused
    assert not Path(refused[0]).exists()
    assert (session.state, session.preview) == (SessionState.RESULT, None)


async def test_about_room_leaves_the_overall_level_change_of_the_version_out(
    controller: RoomCorrectionController,
) -> None:
    """The after curve of the room view meets the before curve where the version changes nothing."""
    session = await start_session(controller)
    await measure_to_result(session)
    design = session._designs[session._key(PARAMETRIC)]
    design.after_offset_db = {"FL": VERSION_LEVEL_DB[PARAMETRIC]}

    about_room = session.snapshot().result.about_room  # type: ignore[union-attr]

    assert about_room.channels[AudioChannel.FL].after_db == [0.0] * len(FREQS)
    assert about_room.channels[AudioChannel.FR].after_db == [VERSION_LEVEL_DB[PARAMETRIC]] * len(
        FREQS
    )


@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize(
    ("finding", "value", "option"),
    [
        ("ringing", [RINGING_MODE], "ringing_correction"),
        ("pair_cancel", True, "pair_cancel"),
        ("speaker_bass", True, "respect_speaker_bass"),
    ],
)
async def test_result_offers_an_option_only_with_what_it_changes(
    controller: RoomCorrectionController, finding: str, value: Any, option: str, present: bool
) -> None:
    """Ringing correction, pair cancel and speaker bass are offered only with their finding."""
    if present:
        setattr(controller.engine, finding, value)
    session = await start_session(controller)

    await measure_to_result(session)

    assert session.result is not None
    assert (option in session.result.available_options) is present


@pytest.mark.parametrize(
    ("spots", "offered", "left_out"),
    [
        (SPREAD_MIN_SPOTS - 1, "full_range", "dip_lift"),
        (SPREAD_MIN_SPOTS, "dip_lift", "full_range"),
    ],
)
async def test_result_offers_dip_lift_from_enough_spots_and_full_range_below(
    controller: RoomCorrectionController, spots: int, offered: str, left_out: str
) -> None:
    """Dip lift needs the spots the spread needs, and full range matters only below them."""
    session = await start_session(controller)
    for _ in range(spots + 1):
        await measure_step(session)
    session.finish()
    assert session._task is not None
    await asyncio.wait([session._task])

    assert session.result is not None
    assert offered in session.result.available_options
    assert left_out not in session.result.available_options


@pytest.mark.parametrize("ending", ["result", "cancelled"])
async def test_end_of_measuring_closes_the_capture_client_and_keeps_what_it_showed(
    controller: RoomCorrectionController, ending: str
) -> None:
    """Once nothing is left to record, the client is closed and its audio let go."""
    capture = FakeCapture()
    session = await start_session(controller, capture)
    if ending == "result":
        await measure_to_result(session)
    else:
        await controller.discard_session(session.session_id)

    assert (capture.closed, capture.connected, session.capture) == (True, False, None)
    assert session.snapshot().capture == RoomCorrectionCapture(
        connected=False, platform=RoomCorrectionCapturePlatform.ANDROID, model="Pixel 8"
    )


async def test_merged_player_ends_its_sessions(
    mass: MusicAssistant, controller: RoomCorrectionController
) -> None:
    """A player that is merged into another leaves no session and no hold on its old id."""
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.preview(session.session_id, DETAILED)

    controller.move_player_profiles(PLAYER_ID, "player-2")
    await asyncio.gather(*controller._file_tasks)

    assert (session.state, controller.sessions) == (SessionState.CANCELLED, {})
    assert PLAYER_ID not in mass.streams.audio._dsp_live_holds
    assert PLAYER_ID not in mass.streams.audio._room_correction_previews


async def test_result_is_computed_after_the_microphone_went_away(
    controller: RoomCorrectionController,
) -> None:
    """Finish works on the spots recorded so far once the capture client has disconnected."""
    capture = FakeCapture()
    session = await start_session(controller, capture)
    await measure_step(session)
    await measure_step(session)
    await session.detach_capture(capture)  # type: ignore[arg-type]
    waiting = session.snapshot()

    controller.finish_session(session.session_id)
    assert session._task is not None
    await asyncio.wait([session._task])

    assert (waiting.state, waiting.can_finish) == (SessionState.WAITING_FOR_MIC, True)
    assert session.state == SessionState.RESULT


async def test_cancel_while_the_volume_returns_still_gives_the_player_back(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session cancelled while Finish restores the volume restores it and the music anyway."""
    queue = music_queue(PlaybackState.PLAYING)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    session = await start_session(controller, volume=35)
    await measure_step(session)
    await measure_step(session)
    queue.state = PlaybackState.IDLE
    restoring = asyncio.Event()

    async def _set_volume(_player_id: str, volume_level: int) -> None:
        if not restoring.is_set():
            restoring.set()
            await asyncio.Event().wait()
        player.state.volume_level = volume_level

    monkeypatch.setattr(mass.players, "set_volume_instantly", AsyncMock(side_effect=_set_volume))
    session.finish()
    await restoring.wait()

    await controller.discard_session(session.session_id)

    assert player.state.volume_level == ORIGINAL_VOLUME
    resumed = cast("AsyncMock", mass.player_queues.play_index).await_args_list
    assert [call.args for call in resumed] == [("queue-1", "item-1", 42)]


async def test_save_that_is_overtaken_by_a_discard_stores_nothing(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A discard that comes in while a save still designs wins, and the save is refused."""
    session = await start_session(controller)
    await measure_to_result(session)
    designed = asyncio.Event()
    discarded = asyncio.Event()
    profile = session.profile

    async def _designs_slowly(*args: Any) -> Any:
        stored = await profile(*args)
        designed.set()
        await discarded.wait()
        return stored

    monkeypatch.setattr(session, "profile", _designs_slowly)
    saving = asyncio.create_task(controller.save_profile(session.session_id, PARAMETRIC, "Sofa"))
    await designed.wait()

    await controller.discard_session(session.session_id)
    discarded.set()

    with pytest.raises(InvalidCommand, match=ERROR_MESSAGES[ErrorCode.UNKNOWN_SESSION]):
        await saving
    assert controller.list_profiles(PLAYER_ID) == []


async def test_saved_session_is_closed_for_every_command(
    mass: MusicAssistant, controller: RoomCorrectionController
) -> None:
    """A saved result takes no more commands, holds nothing live and is not closed as idle later."""
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.preview(session.session_id, DETAILED)

    await controller.save_profile(session.session_id, DETAILED, "Sofa")

    with pytest.raises(InvalidCommand, match=ERROR_MESSAGES[ErrorCode.UNKNOWN_SESSION]):
        await controller.preview(session.session_id, OFF)
    with pytest.raises(InvalidCommand, match=ERROR_MESSAGES[ErrorCode.UNKNOWN_SESSION]):
        controller.get_session(session.session_id)
    assert session.state == SessionState.APPLIED
    assert f"room_correction_idle_{session.session_id}" not in mass._tracked_timers
    assert PLAYER_ID not in mass.streams.audio._room_correction_previews


async def test_preview_sent_while_a_save_switches_the_player_is_refused(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preview that comes in while a save switches to its profile leaves the profile playing."""
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.preview(session.session_id, DETAILED)
    switching = asyncio.Event()
    switched = asyncio.Event()

    async def _slow_switch(*_args: Any, **_kwargs: Any) -> None:
        if not switching.is_set():
            switching.set()
            await switched.wait()

    monkeypatch.setattr(mass.config, "follow_dsp_change", _slow_switch)
    saving = asyncio.create_task(controller.save_profile(session.session_id, DETAILED, "Sofa"))
    await switching.wait()
    try:
        late = await asyncio.gather(
            controller.preview(session.session_id, PARAMETRIC), return_exceptions=True
        )
    finally:
        switched.set()
    await saving

    assert PLAYER_ID not in mass.streams.audio._room_correction_previews
    assert isinstance(late[0], InvalidCommand)
    assert session.state == SessionState.APPLIED


async def test_save_forgets_a_switch_that_is_not_heard_yet(
    mass: MusicAssistant, controller: RoomCorrectionController
) -> None:
    """A saved result is not sent as still switching, and no timer of its preview is left."""
    session = await start_session(controller)
    await measure_to_result(session)

    async def _stream_takes_it(_dsp_config_id: str, _heard_late: bool) -> LiveDspAnswer:
        return LiveDspAnswer(True, mass.loop.time() + 60.0)

    mass.streams.audio.add_live_dsp_handler(_stream_takes_it)
    applied = asyncio.Event()
    mass.subscribe(lambda _event: applied.set(), EventType.PLAYER_DSP_APPLIED, PLAYER_ID)
    await controller.preview(session.session_id, PARAMETRIC)
    await applied.wait()
    switching = session.snapshot().preview_switching
    closed = next_event(mass, lambda data: data.state == SessionState.APPLIED)

    await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")

    assert (switching, (await closed).preview_switching) == (True, False)
    assert f"room_correction_switch_{session.session_id}" not in mass._tracked_timers


async def test_ending_the_preview_of_an_unsaved_result_lets_the_dsp_go(
    mass: MusicAssistant, controller: RoomCorrectionController
) -> None:
    """An unsaved result whose preview was ended holds the player's DSP live no longer."""
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.preview(session.session_id, DETAILED)

    holds = mass.streams.audio._dsp_live_holds
    previewing = PLAYER_ID in holds
    await controller.preview(session.session_id, None)

    assert (previewing, PLAYER_ID in holds) == (True, False)
    assert PLAYER_ID not in mass.streams.audio._room_correction_previews
    assert session.state == SessionState.RESULT


@pytest.mark.parametrize(("mono", "stereo_only"), [(False, True), (True, False)])
async def test_preview_tells_the_stream_whether_its_versions_need_two_channels(
    controller: RoomCorrectionController,
    overrides: list[Any],
    mono: bool,
    stereo_only: bool,
) -> None:
    """The version without correction stays out of a stream the stereo versions cannot play on."""
    session = await start_session(controller, mono=mono)
    await measure_to_result(session)

    await controller.preview(session.session_id, OFF)

    assert (overrides[-1].stage, overrides[-1].stereo_only) == (None, stereo_only)


async def test_spot_refused_during_finish_leaves_the_player_ready_to_measure(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Music and volume come back only once no analysis asks for another recording."""
    queue = music_queue(PlaybackState.PLAYING)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    session = await start_session(controller, volume=35)
    await measure_step(session)
    await measure_step(session)
    await session.controller.engine_lock.acquire()
    controller.engine.spot_issues = [PHONE_MOVED]  # type: ignore[union-attr]
    await record_spot(session)
    computing = next_event(mass, lambda data: data.state == SessionState.COMPUTING)

    session.finish()
    await computing
    session.controller.engine_lock.release()
    assert session._task is not None
    await asyncio.wait([session._task])

    assert session.state == SessionState.SPOT_DONE
    assert player.state.volume_level == 35
    cast("AsyncMock", mass.player_queues.play_index).assert_not_awaited()


async def test_finish_is_refused_while_a_spot_waits_to_be_measured_again(
    controller: RoomCorrectionController,
) -> None:
    """A result is not computed around a spot whose analysis asked for another recording."""
    session = await start_session(controller)
    await measure_step(session)
    await measure_step(session)
    controller.engine.spot_issues = [PHONE_MOVED]  # type: ignore[union-attr]
    await measure_step(session)

    with pytest.raises(InvalidCommand, match=ERROR_MESSAGES[ErrorCode.INVALID_STATE]):
        controller.finish_session(session.session_id)

    assert session.snapshot().can_finish is False


async def test_radio_that_played_before_measuring_resumes_live(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A radio station has no position to return to, so it resumes from its live stream."""
    queue = music_queue(PlaybackState.PLAYING)
    queue.current_item.media_type = MediaType.RADIO
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    session = await start_session(controller)
    await measure_step(session)
    queue.state = PlaybackState.IDLE
    await measure_step(session)

    session.finish()
    assert session._task is not None
    await asyncio.wait([session._task])

    resumed = cast("AsyncMock", mass.player_queues.play_index).await_args_list
    assert [call.args for call in resumed] == [("queue-1", "item-1", 0)]


@pytest.mark.parametrize(
    ("ending", "reason"), [("failed", "unknown_session"), ("result", "invalid_state")]
)
async def test_session_that_measures_no_more_takes_no_capture_client(
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    ending: str,
    reason: str,
) -> None:
    """A session that ended, or that holds a result, has nothing left for a microphone."""
    session = await start_session(controller)
    if ending == "failed":
        controller.engine.level_step_error = RuntimeError("no level")  # type: ignore[union-attr]
        await measure_step(session)
    else:
        await measure_to_result(session)

    async with capture_server(controller, monkeypatch) as client:
        ws = await connect_capture(client, capture_hello(session.session_id))
        closing = await ws.receive()

    assert (closing.data, closing.extra) == (REJECTED_CLOSE_CODE, reason)
    assert session.capture is None


async def test_source_that_is_no_queue_resumes_after_measuring(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plugin source that played before the first test signal plays again once measuring ends."""
    media = PlayerMedia(uri="spotify://connect")
    player.state.playback_state = PlaybackState.PLAYING
    player.state.active_source = "spotify_connect"
    player.state.current_media = media

    async def _stop(_player_id: str) -> None:
        player.state.playback_state = PlaybackState.IDLE

    monkeypatch.setattr(mass.players, "cmd_stop", AsyncMock(side_effect=_stop))
    session = await start_session(controller)
    await measure_step(session)
    await measure_step(session)

    session.finish()
    assert session._task is not None
    await asyncio.wait([session._task])

    resumed = cast("AsyncMock", mass.players.cmd_resume).await_args_list
    assert [call.args for call in resumed] == [(PLAYER_ID, "spotify_connect", media)]


@pytest.mark.parametrize("resumed", ["queue", "source"])
async def test_music_measuring_stopped_resumes_as_playback_the_server_continues(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
    resumed: str,
) -> None:
    """The resume stops no other player to take over the stream of a one-stream account."""
    continued: list[bool] = []

    async def _resume(*_args: Any) -> None:
        continued.append(mass.players.continues_playback())

    if resumed == "queue":
        queue = music_queue(PlaybackState.PLAYING)
        monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
        monkeypatch.setattr(mass.player_queues, "play_index", AsyncMock(side_effect=_resume))
    else:
        player.state.playback_state = PlaybackState.PLAYING
        player.state.active_source = "spotify_connect"
        player.state.current_media = PlayerMedia(uri="spotify://connect")
        monkeypatch.setattr(mass.players, "cmd_resume", AsyncMock(side_effect=_resume))

    async def _stop(_player_id: str) -> None:
        player.state.playback_state = PlaybackState.IDLE
        if resumed == "queue":
            queue.state = PlaybackState.IDLE

    monkeypatch.setattr(mass.players, "cmd_stop", AsyncMock(side_effect=_stop))
    session = await start_session(controller)
    await measure_step(session)
    await measure_step(session)

    session.finish()
    assert session._task is not None
    await asyncio.wait([session._task])

    assert continued == [True]
