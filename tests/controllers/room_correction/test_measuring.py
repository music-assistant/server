"""Tests for the measuring steps of a room correction session and what they do with the player."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock

import numpy as np
import pytest
import soundfile as sf
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from music_assistant_models.dsp import AudioChannel
from music_assistant_models.enums import (
    ChannelLayout,
    ContentType,
    EventType,
    PlaybackState,
    PlayerType,
)
from music_assistant_models.errors import ActionUnavailable, InvalidCommand, PlayerCommandFailed
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import PlayerMedia
from music_assistant_models.room_correction import (
    RoomCorrectionIssue,
    RoomCorrectionIssueCode,
    RoomCorrectionIssueSeverity,
    RoomCorrectionMode,
    RoomCorrectionSpot,
    RoomCorrectionSpotStatus,
    RoomCorrectionSweep,
)

from music_assistant.controllers.room_correction import controller as controller_module
from music_assistant.controllers.room_correction.constants import (
    ANALYSIS_SAMPLE_RATE,
    ERROR_MESSAGES,
    MOVE_SECONDS,
    PLAYING_SIGNAL_FILENAME,
    SIGNAL_HEAD_MARGIN_SECONDS,
    SIGNAL_LEAD_IN_SECONDS,
    SIGNAL_ROUTE_PREFIX,
    SIGNAL_TAIL_SECONDS,
    ErrorCode,
    SessionState,
)
from music_assistant.controllers.room_correction.engine import RoomCorrectionEngine, StepResult
from music_assistant.controllers.room_correction.measuring import whole_seconds
from music_assistant.controllers.room_correction.session_base import StepError
from music_assistant.helpers.room_correction.checks import MAX_LATENCY_S
from music_assistant.helpers.room_correction.models import LiveLevel
from music_assistant.models.player_protocol import PlaybackQuirk
from tests.controllers.room_correction.common import (
    ORIGINAL_VOLUME,
    PLAYER_ID,
    FakeCapture,
    FakeEngine,
    PlayerDouble,
    add_second_player,
    measure_step,
    music_queue,
    next_event,
    patch_session,
    record_spot,
    start_session,
)
from tests.helpers.room_correction.test_checks import _record_level_step

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant.controllers.room_correction.controller import RoomCorrectionController
    from music_assistant.mass import MusicAssistant


PHONE_MOVED = RoomCorrectionIssue(
    code=RoomCorrectionIssueCode.PHONE_MOVED, severity=RoomCorrectionIssueSeverity.REPEAT
)
RECORDING_HICCUP = RoomCorrectionIssue(
    code=RoomCorrectionIssueCode.RECORDING_HICCUP, severity=RoomCorrectionIssueSeverity.REPEAT
)
SPEAKER_NOT_HEARD = RoomCorrectionIssue(
    code=RoomCorrectionIssueCode.SPEAKER_NOT_HEARD, severity=RoomCorrectionIssueSeverity.REFUSE
)
CLIPPING = RoomCorrectionIssue(
    code=RoomCorrectionIssueCode.CLIPPING, severity=RoomCorrectionIssueSeverity.REPEAT
)
SPEAKER_NOT_HEARD_REPEAT = RoomCorrectionIssue(
    code=RoomCorrectionIssueCode.SPEAKER_NOT_HEARD, severity=RoomCorrectionIssueSeverity.REPEAT
)
SPEAKER_LIMITER = RoomCorrectionIssue(
    code=RoomCorrectionIssueCode.SPEAKER_LIMITER, severity=RoomCorrectionIssueSeverity.REPEAT
)


async def test_test_signal_is_sent_in_the_codec_its_extension_names(
    controller: RoomCorrectionController, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signal is encoded to the codec its URL names, to another one asked for, or sent as WAV."""
    path = tmp_path / "signal.wav"
    sf.write(path, np.zeros((480, 1), dtype=np.float32), 48000, subtype="PCM_24")
    wav_format = AudioFormat(
        content_type=ContentType.WAV, sample_rate=48000, bit_depth=24, channels=1
    )
    signals = [
        controller.publish_signal(PLAYER_ID, str(path), wav_format, ContentType.MP3)
        for _ in range(4)
    ]
    encoded: list[AudioFormat] = []

    async def _encode(
        audio_input: Any, output_format: AudioFormat, **_kwargs: Any
    ) -> AsyncGenerator[bytes]:
        assert audio_input == str(path)
        encoded.append(output_format)
        yield output_format.content_type.value.encode()

    monkeypatch.setattr(controller_module, "get_ffmpeg_stream", _encode)
    app = web.Application()
    app.router.add_get(f"{SIGNAL_ROUTE_PREFIX}/{{name}}", controller._serve_signal)
    responses = []
    async with TestClient(TestServer(app)) as client:
        for name in (
            signals[0].url.rpartition("/")[2],
            f"{signals[1].token}.aac",
            f"{signals[2].token}.mp4",
            f"{signals[3].token}.wav",
        ):
            response = await client.get(f"{SIGNAL_ROUTE_PREFIX}/{name}")
            responses.append((response.headers["Content-Type"], await response.read()))

    assert signals[0].url.endswith(f"/{signals[0].token}.mp3")
    assert responses == [
        ("audio/mpeg", b"mp3"),
        ("audio/aac", b"aac"),
        ("audio/mpeg", b"mp3"),
        ("audio/wav", path.read_bytes()),
    ]
    assert encoded == [
        AudioFormat(content_type=codec, sample_rate=48000, bit_depth=24, channels=1)
        for codec in (ContentType.MP3, ContentType.AAC, ContentType.MP3)
    ]


async def test_player_that_needs_the_length_is_sent_the_encoded_signal_as_a_whole(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Such a player repeats a signal of unknown length or cuts its end, so it is told the length."""
    encoded_at: list[float] = []

    async def _encode(**_kwargs: Any) -> AsyncGenerator[bytes]:
        yield b"whole "
        encoded_at.append(asyncio.get_running_loop().time())
        yield b"signal"

    monkeypatch.setattr(controller_module, "get_ffmpeg_stream", _encode)
    app = web.Application()
    app.router.add_get(f"{SIGNAL_ROUTE_PREFIX}/protocol-1/{{name}}", controller._serve_signal)
    sent: list[tuple[str | None, bytes]] = []
    fetched_at: list[float] = []

    async def _play(_player_id: str, media: PlayerMedia) -> None:
        # some players, such as MusicCast, tell a stream of the server by the id of their protocol
        path = media.uri.removeprefix(mass.streams.base_url)
        name = path.removeprefix(f"{SIGNAL_ROUTE_PREFIX}/protocol-1/")
        async with TestClient(TestServer(app)) as client:
            response = await client.get(path)
            sent.append((response.headers.get("Content-Length"), await response.read()))
        fetched_at.append(controller._signals[name.partition(".")[0]].fetched.result())

    monkeypatch.setattr(mass.players, "play_media", AsyncMock(side_effect=_play))
    session = await start_session(controller)
    for needs_length in (True, False):
        player.fresh_start_protocol = SimpleNamespace(
            protocol_id="protocol-1",
            get_supported_sample_rates=lambda _codec: [(48000, 24)],
            output_codec=ContentType.FLAC,
            reads_wav_header=True,
            uses_http_streaming=True,
            playable_formats=[],
            playback_quirks={PlaybackQuirk.REQUIRES_CONTENT_LENGTH} if needs_length else set(),
            layout_channel_count=lambda: None,
        )
        await measure_step(session)

    assert sent == [("12", b"whole signal"), (None, b"whole signal")]
    # the player cannot start before it is sent anything
    assert fetched_at[0] >= encoded_at[0]


async def test_spot_with_repeat_issue_is_measured_again(
    controller: RoomCorrectionController,
) -> None:
    """A spot whose analysis asks for a repeat keeps the session at that spot."""
    session = await start_session(controller)
    await measure_step(session)
    controller.engine.spot_issues = [PHONE_MOVED]  # type: ignore[union-attr]

    await measure_step(session)

    assert session.state == SessionState.SPOT_DONE
    assert session.next_spot == 0
    assert session.snapshot().spots == [
        RoomCorrectionSpot(
            index=0,
            status=RoomCorrectionSpotStatus.REPEAT,
            issues=[
                RoomCorrectionIssue(
                    code=RoomCorrectionIssueCode.PHONE_MOVED,
                    severity=RoomCorrectionIssueSeverity.REPEAT,
                )
            ],
        )
    ]


async def test_issues_in_view_are_those_of_the_spot_to_measure_next(
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With two refused spots the reason shown is that of the first, then that of the second."""
    session = await start_session(controller)
    await measure_step(session)
    await controller.engine_lock.acquire()
    engine = cast("FakeEngine", controller.engine)
    refused = iter([[PHONE_MOVED], [CLIPPING], []])
    analyze_spot = engine.analyze_spot

    def _analyze(*args: Any) -> StepResult:
        engine.spot_issues = next(refused)
        return analyze_spot(*args)

    monkeypatch.setattr(engine, "analyze_spot", _analyze)
    await record_spot(session)
    await record_spot(session)
    controller.engine_lock.release()
    await asyncio.wait(session._analyses)
    first = (session.next_spot, session.issues)

    await record_spot(session)
    recorded_again = (session.next_spot, session.issues)
    await asyncio.wait(session._analyses)

    assert first == (0, [PHONE_MOVED])
    assert recorded_again == (1, [CLIPPING])
    assert (session.next_spot, session.issues) == (1, [CLIPPING])


async def test_measuring_a_refused_spot_again_shows_its_old_issues_no_more(
    mass: MusicAssistant, controller: RoomCorrectionController
) -> None:
    """Already the first update of the new measurement leaves out why the last one was refused."""
    session = await start_session(controller)
    await measure_step(session)
    controller.engine.spot_issues = [PHONE_MOVED]  # type: ignore[union-attr]
    await measure_step(session)
    assert session.issues == [PHONE_MOVED]
    shown: list[list[RoomCorrectionIssue]] = []
    mass.subscribe(
        lambda event: shown.append(event.data.issues), EventType.ROOM_CORRECTION_SESSION_UPDATED
    )

    await measure_step(session)

    assert shown[0] == []


async def test_retry_of_a_spot_whose_pilots_faded_is_analyzed_as_faded_before(
    controller: RoomCorrectionController,
) -> None:
    """Only the next attempt of the spot whose pilots faded learns that they faded before."""
    session = await start_session(controller)
    await measure_step(session)
    engine = controller.engine
    engine.spot_issues = [PHONE_MOVED]  # type: ignore[union-attr]
    engine.faded = True  # type: ignore[union-attr]
    await measure_step(session)
    engine.spot_issues = []  # type: ignore[union-attr]
    engine.faded = False  # type: ignore[union-attr]

    await measure_step(session)
    await measure_step(session)

    assert engine.faded_before == [False, True, False]  # type: ignore[union-attr]


async def test_kept_spot_measured_again_replaces_its_recording(
    controller: RoomCorrectionController,
) -> None:
    """Measuring a kept spot again replaces it, compared only with the other spots."""
    session = await start_session(controller)
    await measure_step(session)
    await measure_step(session)
    await measure_step(session)

    data = controller.measure_again(session.session_id, 0)
    assert data.next_spot == 0
    await measure_step(session)

    assert [(item.index, item.status) for item in session.spots] == [(0, "ok"), (1, "ok")]
    assert controller.engine.analyzed_after[-1] == [1]  # type: ignore[union-attr]
    assert session.next_spot == 2


async def test_kept_spot_asked_for_during_an_analysis_is_measured_after_a_refused_spot(
    controller: RoomCorrectionController,
) -> None:
    """A spot refused by an analysis that ends later is measured first, then the kept spot."""
    session = await start_session(controller)
    await measure_step(session)
    await measure_step(session)
    await session.controller.engine_lock.acquire()
    controller.engine.spot_issues = [PHONE_MOVED]  # type: ignore[union-attr]
    await record_spot(session)
    controller.measure_again(session.session_id, 0)
    session.controller.engine_lock.release()
    await asyncio.wait(session._analyses)
    assert session.next_spot == 1
    controller.engine.spot_issues = []  # type: ignore[union-attr]

    await measure_step(session)

    assert session.next_spot == 0


async def test_skip_after_measure_again_keeps_the_spot(
    controller: RoomCorrectionController,
) -> None:
    """Skipping a kept spot the user asked to measure again keeps it and goes to the next new spot."""
    session = await start_session(controller)
    await measure_step(session)
    await measure_step(session)
    await measure_step(session)
    controller.measure_again(session.session_id, 0)

    session.skip_spot()

    assert [(item.index, item.status) for item in session.spots] == [(0, "ok"), (1, "ok")]
    assert session.next_spot == 2


async def test_skip_of_a_refused_spot_keeps_the_choice_to_measure_a_kept_spot_again(
    controller: RoomCorrectionController,
) -> None:
    """Skipping the spot an analysis refused meanwhile leads to the kept spot the user asked for."""
    session = await start_session(controller)
    await measure_step(session)
    await measure_step(session)
    await session.controller.engine_lock.acquire()
    controller.engine.spot_issues = [PHONE_MOVED]  # type: ignore[union-attr]
    await record_spot(session)
    controller.measure_again(session.session_id, 0)
    session.controller.engine_lock.release()
    await asyncio.wait(session._analyses)

    session.skip_spot()

    assert [(item.index, item.status) for item in session.spots] == [(0, "ok"), (1, "dropped")]
    assert session.next_spot == 0


async def test_spot_that_is_not_kept_cannot_be_measured_again(
    controller: RoomCorrectionController,
) -> None:
    """Only a kept spot can be measured again, not one the user skipped."""
    session = await start_session(controller)
    await measure_step(session)
    await measure_step(session)
    session.skip_spot()

    with pytest.raises(InvalidCommand):
        controller.measure_again(session.session_id, 1)


async def test_time_left_while_measuring_includes_the_analyses_still_waiting(
    controller: RoomCorrectionController,
) -> None:
    """A spot is done once the analyses ahead of it and its own are, not when its recording ends."""
    capture = FakeCapture()
    session = await start_session(controller, capture)
    await measure_step(session)
    await session.controller.engine_lock.acquire()
    await record_spot(session)
    controller.spot_analysis_seconds = 10.0
    capture.block.clear()
    capture.recording.clear()

    session.measure()
    await capture.recording.wait()
    progress = session.snapshot().progress
    session.controller.engine_lock.release()
    capture.block.set()
    assert session._task is not None
    await asyncio.wait([session._task])
    await asyncio.wait(session._analyses)

    assert progress is not None
    assert (progress.stage, progress.seconds_left) == ("measuring", 20)


@pytest.mark.parametrize(
    ("seconds", "sent"),
    # what 10 s added twice to a loop time of 504.336299 are once it is taken off again
    [((504.336299 + 10.0) + 10.0 - 504.336299, 20), (20.2, 21), (0.01, 1), (0.0, 0), (-3.0, 0)],
)
def test_time_left_counts_a_begun_second_but_no_rounding_error(seconds: float, sent: int) -> None:
    """A time left is rounded up to whole seconds, one second more only when it takes longer."""
    assert whole_seconds(seconds) == sent


async def test_time_left_ends_with_the_analysis_of_the_last_spot(
    mass: MusicAssistant, controller: RoomCorrectionController
) -> None:
    """The last update of an analyzed spot counts no analysis, as nothing sends another one."""
    session = await start_session(controller, mode=RoomCorrectionMode.ROOM)
    while session.next_spot < session.spots_recommended - 1:
        await measure_step(session)
    updates: list[int | None] = []
    mass.subscribe(
        lambda event: updates.append(event.data.measurement_seconds_left),
        EventType.ROOM_CORRECTION_SESSION_UPDATED,
    )
    await measure_step(session)
    await asyncio.sleep(0)

    assert updates[-1] == 0


async def test_measurement_time_left_counts_the_spots_still_to_measure(
    controller: RoomCorrectionController,
) -> None:
    """Each measured spot takes its move and recording off the time left, which ends at 0."""
    session = await start_session(controller, mode=RoomCorrectionMode.ROOM)
    await measure_step(session)
    await measure_step(session)
    # the estimate follows how long the last analysis really took, which a busy machine stretches
    controller.spot_analysis_seconds = 0.0
    before = session.snapshot().measurement_seconds_left
    await measure_step(session)
    controller.spot_analysis_seconds = 0.0
    after = session.snapshot().measurement_seconds_left
    while session.next_spot < session.spots_recommended:
        await measure_step(session)

    assert session._schedule is not None
    assert before is not None
    assert after is not None
    spot_s = MOVE_SECONDS + session._schedule.duration + session._tail_s
    assert before - after == pytest.approx(spot_s, abs=1)
    assert session.snapshot().measurement_seconds_left == 0


async def test_measurement_time_left_leaves_out_the_kept_spots_after_a_spot_measured_again(
    controller: RoomCorrectionController,
) -> None:
    """Measuring a kept spot again adds only that spot to the time left."""
    session = await start_session(controller, mode=RoomCorrectionMode.ROOM)
    while session.next_spot < session.spots_recommended:
        await measure_step(session)

    session.measure_again(1)

    controller.spot_analysis_seconds = 0.0
    assert session._schedule is not None
    spot_s = MOVE_SECONDS + session._schedule.duration + session._tail_s
    assert session.snapshot().measurement_seconds_left == pytest.approx(spot_s, abs=1)


async def test_phone_check_continued_anyway_lets_spots_be_measured(
    controller: RoomCorrectionController,
) -> None:
    """After a refused phone check the user can go on and measure spots at the level it found."""
    controller.engine.level_issues = [SPEAKER_NOT_HEARD]  # type: ignore[union-attr]
    session = await start_session(controller)
    await measure_step(session)
    assert session.snapshot().can_continue_anyway

    controller.continue_anyway(session.session_id)
    with pytest.raises(InvalidCommand, match=ERROR_MESSAGES[ErrorCode.INVALID_STATE]):
        session.measure()
    assert session._task is not None
    await asyncio.wait([session._task])
    await measure_step(session)

    assert session.spots[0].status == "ok"


async def test_refused_phone_check_ends_the_pass_of_the_one_before(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check repeated from the live level step that is refused has to be repeated or passed over."""
    patch_session(monkeypatch, "LIVE_LEVEL_UPDATE_SECONDS", 0.01)
    session = await start_session(controller)
    await measure_step(session)
    controller.engine.level_issues = [SPEAKER_NOT_HEARD]  # type: ignore[union-attr]
    heard = next_event(mass, lambda data: data.live_level is not None)
    controller.start_level(session.session_id)
    await heard
    await measure_step(session)

    assert session.snapshot().can_continue_anyway
    await measure_step(session)

    assert not session.spots
    assert session.issues == [SPEAKER_NOT_HEARD]


async def test_volume_change_after_a_refused_phone_check_needs_a_new_check(
    controller: RoomCorrectionController,
) -> None:
    """Continue anyway only goes past a check made at the current volume."""
    controller.engine.level_issues = [SPEAKER_NOT_HEARD]  # type: ignore[union-attr]
    session = await start_session(controller, volume=30)
    await measure_step(session)

    controller.set_volume(session.session_id, 35)

    assert not session.snapshot().can_continue_anyway


async def test_measure_clears_the_issues_of_the_previous_step(
    controller: RoomCorrectionController,
) -> None:
    """Issues always belong to the step that runs or ran last."""
    session = await start_session(controller)
    await measure_step(session)
    session.issues = [CLIPPING]

    session.measure()

    assert session.snapshot().issues == []


@pytest.mark.parametrize(("mono", "channels"), [(False, ["FL", "FR"]), (True, ["ALL"])])
async def test_mono_measures_a_stereo_player_as_one_speaker(
    controller: RoomCorrectionController, mono: bool, channels: list[str]
) -> None:
    """A stereo player is measured on one channel only when the start asks for mono."""
    data = await controller.start_session(PLAYER_ID, mono=mono)

    assert data.channels == channels


async def test_speaker_set_to_one_channel_is_measured_as_one_speaker(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The output channels set for the output an idle player will play through count."""
    output = SimpleNamespace(protocol_id="protocol-1", layout_channel_count=lambda: None)
    player.fresh_start_protocol = output
    channels = Mock(return_value="left")
    monkeypatch.setattr(mass.streams.audio, "get_output_channels", channels)

    data = await controller.start_session(PLAYER_ID)

    assert data.channels == ["ALL"]
    channels.assert_called_with(output, "protocol-1")


@pytest.mark.parametrize("output_channels", ["5.1", "7.1"])
async def test_speaker_set_to_5_1_or_7_1_that_gets_a_stereo_stream_is_measured_as_stereo(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
    output_channels: str,
) -> None:
    """A 5.1 or 7.1 choice whose codec does not carry that layout plays stereo, both are measured."""
    player.fresh_start_protocol = SimpleNamespace(
        protocol_id="protocol-1", layout_channel_count=lambda: None
    )
    monkeypatch.setattr(
        mass.streams.audio, "get_output_channels", Mock(return_value=output_channels)
    )

    data = await controller.start_session(PLAYER_ID)

    assert data.channels == ["FL", "FR"]


@pytest.mark.parametrize(("output_channels", "layout"), [("5.1", 6), ("7.1", 8)])
async def test_player_whose_stream_plays_5_1_or_7_1_is_not_measured(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
    output_channels: str,
    layout: int,
) -> None:
    """A player whose own stream plays 5.1 or 7.1 plays no correction, so it plays no signal."""
    player.fresh_start_protocol = SimpleNamespace(
        protocol_id="protocol-1", layout_channel_count=lambda: layout
    )
    monkeypatch.setattr(
        mass.streams.audio, "get_output_channels", Mock(return_value=output_channels)
    )

    with pytest.raises(
        ActionUnavailable, match=ERROR_MESSAGES[ErrorCode.MULTI_CHANNEL_OUTPUT]
    ) as refused:
        await controller.start_session(PLAYER_ID)

    assert refused.value.data == {"code": ErrorCode.MULTI_CHANNEL_OUTPUT.value}
    assert controller.sessions == {}
    cast("AsyncMock", mass.players.play_media).assert_not_awaited()


async def test_room_session_guides_through_room_spots(
    controller: RoomCorrectionController,
) -> None:
    """A room session starts at the seat and leaves every later spot to the user."""
    session = await start_session(controller, mode=RoomCorrectionMode.ROOM)
    assert session.snapshot().spot_hint == "seat"
    await measure_step(session)
    await measure_step(session)

    data = session.snapshot()
    assert (data.spots_recommended, data.spots_max) == (3, 8)
    assert data.spot_hint == "room_other"


async def test_recording_runs_one_second_past_the_measured_start_delay(
    controller: RoomCorrectionController,
) -> None:
    """Once the phone check heard how late the player starts, a spot records that plus a second."""
    controller.engine.marker_offset_s = 2.0  # type: ignore[union-attr]
    capture = FakeCapture()
    session = await start_session(controller, capture)
    await measure_step(session)

    await measure_step(session)

    start, end = capture.windows[-1]
    assert session._seat_schedule is not None
    assert end - start == pytest.approx(session._seat_schedule.duration + 2.0 + 1.0)


async def test_second_measure_before_the_step_shows_is_refused(
    controller: RoomCorrectionController,
) -> None:
    """Two measure commands in a row start one step, the second is refused."""
    session = await start_session(controller)
    session.measure()

    with pytest.raises(InvalidCommand, match=ERROR_MESSAGES[ErrorCode.INVALID_STATE]):
        session.measure()


@pytest.mark.parametrize(("asked", "volume"), [(None, 1), (90, 50)])
async def test_measurement_starts_quiet_and_never_above_the_cap(
    controller: RoomCorrectionController,
    player: PlayerDouble,
    asked: int | None,
    volume: int,
) -> None:
    """Test signals start at the lowest volume, a volume asked for at the start is capped."""
    player.state.volume_level = 90

    session = await start_session(controller, volume=asked)

    assert session.volume == volume


async def test_volume_step_raises_the_test_volume_above_the_cap(
    controller: RoomCorrectionController,
) -> None:
    """The user may play the test signals louder than the cap on the volume step."""
    session = await start_session(controller)

    controller.set_volume(session.session_id, 70)

    assert session.volume == 70


async def test_flags_open_and_close_the_steps_of_a_measurement(
    controller: RoomCorrectionController,
) -> None:
    """Measuring needs the phone, skipping the phone check, volume and level end at the first spot."""
    data = await controller.start_session(PLAYER_ID)
    session = controller.sessions[data.session_id]

    def _flags() -> tuple[bool, ...]:
        shown = controller.get_session(session.session_id)
        return (
            shown.phone_checked,
            shown.can_measure,
            shown.can_set_volume,
            shown.can_start_level,
            shown.can_skip,
        )

    waiting = _flags()
    await session.attach_capture(FakeCapture())  # type: ignore[arg-type]
    connected = _flags()
    await measure_step(session)
    checked = _flags()
    await measure_step(session)

    assert [waiting, connected, checked, _flags()] == [
        (False, False, True, False, False),
        (False, True, True, True, False),
        (True, True, True, True, True),
        (True, True, False, False, True),
    ]


async def test_new_test_volume_needs_the_phone_check_again(
    mass: MusicAssistant, controller: RoomCorrectionController
) -> None:
    """Changing the volume after the phone check runs the check again at the new volume."""
    session = await start_session(controller, volume=30)
    await measure_step(session)
    controller.set_volume(session.session_id, 20)
    mass.players.set_volume_instantly.reset_mock()  # type: ignore[attr-defined]

    await measure_step(session)

    assert session.spots == []
    assert session.checks.level is not None
    levels = [call.args[1] for call in mass.players.set_volume_instantly.call_args_list]  # type: ignore[attr-defined]
    assert levels == [20]


async def test_quiet_check_shows_while_it_records_with_a_mark_from_an_earlier_check(
    controller: RoomCorrectionController,
) -> None:
    """The quiet part has no mark on the first check, the next one marks the sweep level less 10 dB."""
    engine = cast("FakeEngine", controller.engine)
    engine.level_issues = [SPEAKER_NOT_HEARD_REPEAT]
    capture = FakeCapture()
    session = await start_session(controller, capture)
    limits = []
    for _ in range(2):
        capture.block.clear()
        capture.recording.clear()
        session.measure()
        await capture.recording.wait()
        quiet_live = session.snapshot().checks.quiet_live
        assert quiet_live is not None
        limits.append(quiet_live.limit_dbfs)
        capture.block.set()
        assert session._task is not None
        await asyncio.wait([session._task])
        capture.windows.clear()
        assert session.snapshot().checks.quiet_live is None

    assert limits == [None, pytest.approx(-9.0 - 10.0)]


@pytest.mark.parametrize("step", ["level", "phone_check"])
async def test_room_is_sampled_only_once_the_player_reports_it_stopped(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
) -> None:
    """Music that still plays keeps the room sample of the live level and the quiet check waiting."""
    capture = FakeCapture()
    session = await start_session(controller, capture)
    player.state.playback_state = PlaybackState.PLAYING
    told_to_stop = asyncio.Event()
    monkeypatch.setattr(
        mass.players, "cmd_stop", AsyncMock(side_effect=lambda _player_id: told_to_stop.set())
    )
    if step == "level":
        controller.start_level(session.session_id)
    else:
        session.measure()
    await told_to_stop.wait()
    sampled_while_playing = list(capture.windows)

    player.state.playback_state = PlaybackState.IDLE
    mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
    await capture.recording.wait()
    await session.cancel()

    assert sampled_while_playing == []


async def test_live_level_waits_for_a_player_to_start_before_it_reports_not_heard(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A speaker not heard yet gets no hint while the player may still start, then it is told."""
    patch_session(monkeypatch, "LIVE_LEVEL_UPDATE_SECONDS", 0.0)
    patch_session(monkeypatch, "SIGNAL_TAIL_SECONDS", 3600.0)
    loop = asyncio.get_running_loop()
    judged = [asyncio.Event() for _ in range(3)]
    silent = LiveLevel(snr_db=0.0, hint="not_heard", level_dbfs=-60.0, peak_dbfs=-50.0)

    def _live_level(*_args: Any) -> LiveLevel:
        if waiting := [event for event in judged if not event.is_set()]:
            loop.call_soon_threadsafe(waiting[0].set)
        return silent

    monkeypatch.setattr(controller.engine, "live_level", _live_level)
    session = await start_session(controller)
    controller.start_level(session.session_id)
    for event in judged:
        await event.wait()
    still_starting = session.live_level
    told = next_event(mass, lambda data: data.live_level is not None)

    patch_session(monkeypatch, "SIGNAL_TAIL_SECONDS", 0.0)
    await told

    assert still_starting is None
    assert session.live_level is not None
    assert session.live_level.hint == "not_heard"
    await session.cancel()


async def test_measure_during_live_level_runs_the_phone_check(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Continuing from the live level step stops the noise and runs the phone check."""
    patch_session(monkeypatch, "LIVE_LEVEL_UPDATE_SECONDS", 0.01)
    session = await start_session(controller)
    heard = next_event(mass, lambda data: data.live_level is not None)
    controller.start_level(session.session_id)
    await heard

    session.measure()
    assert session._task is not None
    await asyncio.wait([session._task])

    assert session.checks.level is not None
    assert session.snapshot().live_level is None
    assert session.snapshot().state == SessionState.READY


@pytest.mark.parametrize(
    ("command", "error"),
    [
        ("stop_level", None),
        # the measurement that waits for the step needs the phone
        ("measure", ErrorCode.CAPTURE_LOST),
        (None, ErrorCode.CAPTURE_LOST),
    ],
)
async def test_phone_that_goes_while_its_level_is_read_fails_the_step_only_before_the_stop(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    command: str | None,
    error: ErrorCode | None,
) -> None:
    """A stopped live level step has all it needs, also when its last reading never arrives."""
    patch_session(monkeypatch, "LIVE_LEVEL_UPDATE_SECONDS", 0.01)
    capture = FakeCapture()
    session = await start_session(controller, capture)
    record = capture.record

    async def _record(start: float, end: float) -> Any:
        audio = await record(start, end)
        if not capture.connected:
            raise StepError(ErrorCode.CAPTURE_LOST)
        return audio

    monkeypatch.setattr(capture, "record", _record)
    heard = next_event(mass, lambda data: data.live_level is not None)
    controller.start_level(session.session_id)
    await heard
    capture.block.clear()
    capture.recording.clear()
    await capture.recording.wait()

    if command is not None:
        getattr(controller, command)(session.session_id)
    await session.detach_capture(capture)  # type: ignore[arg-type]
    capture.block.set()
    assert session._task is not None
    await asyncio.wait([session._task], timeout=5)

    assert (session.state, session.error) == (SessionState.WAITING_FOR_MIC, error)


async def test_player_lost_while_playing_ends_the_step_with_its_code(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that goes away during a step stops it, so the step can be measured again."""
    patch_session(monkeypatch, "LIVE_LEVEL_UPDATE_SECONDS", 0.01)
    session = await start_session(controller)
    heard = next_event(mass, lambda data: data.live_level is not None)
    controller.start_level(session.session_id)
    await heard

    player.state.available = False
    mass.signal_event(EventType.PLAYER_UPDATED, object_id=PLAYER_ID, data=player.state)
    assert session._task is not None
    await asyncio.wait([session._task], timeout=5)

    assert (session.state, session.error) == (SessionState.READY, ErrorCode.PLAYBACK_FAILED)


async def test_test_volume_can_change_while_every_spot_was_refused(
    controller: RoomCorrectionController,
) -> None:
    """A spot refused for the speaker's own limiter can be measured again at a lower volume."""
    session = await start_session(controller, volume=30)
    await measure_step(session)
    controller.engine.spot_issues = [SPEAKER_LIMITER]  # type: ignore[union-attr]
    await measure_step(session)

    controller.set_volume(session.session_id, 20)

    assert session.volume == 20


async def test_test_volume_stays_once_a_spot_is_measured(
    controller: RoomCorrectionController,
) -> None:
    """Spots of one measurement all play at the same volume."""
    session = await start_session(controller)
    await measure_step(session)
    await measure_step(session)

    with pytest.raises(InvalidCommand, match=ERROR_MESSAGES[ErrorCode.INVALID_STATE]):
        controller.set_volume(session.session_id, 20)


@pytest.mark.parametrize(
    ("level", "hint"),
    [
        (-15.0, "too_loud"),
        (0.0, "too_quiet"),
        (-4.0, None),
    ],
)
async def test_phone_check_advises_on_the_test_volume(
    controller: RoomCorrectionController, level: float, hint: str | None
) -> None:
    """The phone check asks for a lower volume with plenty of margin, a higher one with too little."""
    controller.engine.level_offset_db = level  # type: ignore[union-attr]
    session = await start_session(controller)

    await measure_step(session)

    assert session.checks.level is not None
    assert session.checks.level.hint == hint


async def test_phone_check_with_a_broken_recording_advises_nothing_on_the_test_volume(
    controller: RoomCorrectionController,
) -> None:
    """A recording with gaps is no sign that the player is too quiet."""
    engine = cast("FakeEngine", controller.engine)
    engine.level_offset_db = 0.0
    engine.level_issues = [RECORDING_HICCUP]
    session = await start_session(controller)

    await measure_step(session)

    assert session.checks.level is not None
    assert (session.checks.level.ok, session.checks.level.hint) == (False, None)


async def test_cancel_during_playback_restores_volume_and_dsp(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    overrides: list[Any],
) -> None:
    """Cancelling while a test signal plays stops it and puts volume and DSP back."""
    capture = FakeCapture()
    session = await start_session(controller, capture)
    await measure_step(session)
    mass.players.play_media.reset_mock()  # type: ignore[attr-defined]
    overrides.clear()
    capture.block.clear()
    session.measure()
    while not mass.players.play_media.called:  # type: ignore[attr-defined]
        await asyncio.sleep(0)

    await controller.cancel_session(session.session_id)

    assert session.state == SessionState.CANCELLED
    assert player.state.volume_level == ORIGINAL_VOLUME
    assert overrides == [True, False]
    assert session.session_id not in controller.sessions


async def test_failed_step_restores_volume_and_dsp(
    controller: RoomCorrectionController, player: PlayerDouble, overrides: list[Any]
) -> None:
    """An engine error fails the session after the player got its volume and DSP back."""
    session = await start_session(controller)
    controller.engine.level_step_error = RuntimeError("broken")  # type: ignore[union-attr]

    await measure_step(session)

    assert session.state == SessionState.FAILED
    assert player.state.volume_level == ORIGINAL_VOLUME
    assert overrides[-1] is False


async def test_failed_step_ends_the_session_when_the_player_cannot_be_given_back(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second error while the music resumes keeps neither the error nor the microphone back."""
    queue = music_queue(PlaybackState.PLAYING)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    capture = FakeCapture()
    session = await start_session(controller, capture)
    controller.engine.level_step_error = RuntimeError("broken")  # type: ignore[union-attr]
    resume = AsyncMock(side_effect=RuntimeError("no stream"))
    monkeypatch.setattr(mass.player_queues, "play_index", resume)

    await measure_step(session)

    resume.assert_awaited_once()
    assert (session.state, session.error) == (SessionState.FAILED, ErrorCode.ANALYSIS_FAILED)
    assert capture.closed


async def test_idle_measurement_is_closed_with_its_code(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    player: PlayerDouble,
) -> None:
    """A measurement nobody sends a command to ends as idle closed, its volume back, music off."""
    user_volume = player.state.volume_level
    queue = music_queue(PlaybackState.PLAYING)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    session = await start_session(controller, volume=35)
    await measure_step(session)

    await controller._idle_close(session.session_id)

    assert session.session_id not in controller.sessions
    assert (session.state, session.error) == (SessionState.CANCELLED, ErrorCode.IDLE_CLOSED)
    assert player.state.volume_level == user_volume
    mass.player_queues.play_index.assert_not_awaited()  # type: ignore[attr-defined]


async def test_only_commands_keep_a_session_from_the_idle_close(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command starts the idle time again, reading the session does not."""
    session = await start_session(controller)
    timers = mass._tracked_timers
    task_id = f"room_correction_idle_{session.session_id}"
    first = timers[task_id].when()
    loop = asyncio.get_running_loop()
    real_time = loop.time
    monkeypatch.setattr(loop, "time", lambda: real_time() + 60.0)

    controller.get_session(session.session_id)
    controller.list_sessions()
    assert timers[task_id].when() == first

    controller.set_volume(session.session_id, 40)
    assert timers[task_id].when() > first


async def test_player_grouped_during_a_session_plays_no_test_signal(
    mass: MusicAssistant, controller: RoomCorrectionController, player: PlayerDouble
) -> None:
    """A step that would take the player out of its group is refused until it is ungrouped."""
    session = await start_session(controller)
    player.state.synced_to = "player-2"

    for command in (controller.measure, controller.start_level):
        with pytest.raises(ActionUnavailable, match=ERROR_MESSAGES[ErrorCode.GROUPED_PLAYER]):
            command(session.session_id)

    cast("AsyncMock", mass.players.play_media).assert_not_awaited()
    cast("AsyncMock", mass.players.cmd_stop).assert_not_awaited()


async def test_sweep_progress_is_signaled_while_measuring(
    mass: MusicAssistant, controller: RoomCorrectionController
) -> None:
    """Each sweep shows up in the session while it plays and is gone once the spot is done."""
    sweeps: list[Any] = []
    mass.subscribe(
        lambda event: sweeps.append(event.data.sweep),
        EventType.ROOM_CORRECTION_SESSION_UPDATED,
    )
    capture = FakeCapture()
    session = await start_session(controller, capture)
    await measure_step(session)
    capture.block.clear()
    session.measure()
    while RoomCorrectionSweep(channel=AudioChannel.FR, repeat=0, repeats=1) not in sweeps:
        await asyncio.sleep(0)
    capture.block.set()
    assert session._task is not None
    await asyncio.wait([session._task])
    await asyncio.sleep(0)

    shown = [sweep for sweep in sweeps if sweep is not None]
    assert [sweep.channel for sweep in shown[:2]] == ["FL", "FR"]
    assert session.state == SessionState.SPOT_DONE
    assert sweeps[-1] is None


@pytest.mark.parametrize("dsp_active", [False, True])
async def test_other_media_started_during_a_test_signal_keeps_playing(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    overrides: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    dsp_active: bool,
) -> None:
    """A player that plays other media ends the step, and the session leaves it with its DSP."""
    monkeypatch.setattr(mass.streams.audio, "player_dsp_active", lambda _player_id: dsp_active)
    queue = music_queue(PlaybackState.PLAYING)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    follow_dsp_change = AsyncMock()
    monkeypatch.setattr(mass.config, "follow_dsp_change", follow_dsp_change)
    capture = FakeCapture()
    session = await start_session(controller, capture, volume=35)
    await measure_step(session)
    capture.block.clear()
    capture.recording.clear()
    session.measure()
    await capture.recording.wait()
    stops = cast("AsyncMock", mass.players.cmd_stop).await_count

    player.state.current_media = PlayerMedia(uri="http://server/single/other.flac")
    player.state.playback_state = PlaybackState.PLAYING
    mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
    assert session._task is not None
    await asyncio.wait([session._task])
    error = session.error
    await controller.cancel_session(session.session_id)

    assert error == ErrorCode.PLAYBACK_FAILED
    assert cast("AsyncMock", mass.players.cmd_stop).await_count == stops
    cast("AsyncMock", mass.player_queues.play_index).assert_not_awaited()
    assert player.state.volume_level == 35
    assert overrides[-1] is False
    follow_dsp_change.assert_awaited_once_with(PLAYER_ID, plays_changed=dsp_active)


@pytest.mark.parametrize("error", [PlayerCommandFailed("no stream"), RuntimeError("no stream")])
async def test_step_ended_by_other_media_tells_so_when_playback_does_not_follow_the_dsp(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    """The step fails for what ended it and leaves no signal file, and the session goes on."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock(side_effect=error))
    capture = FakeCapture()
    session = await start_session(controller, capture)
    await measure_step(session)
    capture.block.clear()
    capture.recording.clear()
    session.measure()
    await capture.recording.wait()

    player.state.current_media = PlayerMedia(uri="http://server/single/other.flac")
    player.state.playback_state = PlaybackState.PLAYING
    mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
    assert session._task is not None
    await asyncio.wait([session._task])

    assert (session.state, session.error) == (SessionState.READY, ErrorCode.PLAYBACK_FAILED)
    assert list(Path(session.session_dir).iterdir()) == []


async def test_player_that_joins_a_group_during_a_test_signal_ends_the_step_as_grouped(
    mass: MusicAssistant, controller: RoomCorrectionController, player: PlayerDouble
) -> None:
    """A player that is grouped while its signal plays is not stopped, and the step says why."""
    capture = FakeCapture()
    session = await start_session(controller, capture)
    await measure_step(session)
    capture.block.clear()
    capture.recording.clear()
    session.measure()
    await capture.recording.wait()
    stops = cast("AsyncMock", mass.players.cmd_stop).await_count

    player.state.active_group = "group-1"
    mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
    assert session._task is not None
    await asyncio.wait([session._task])

    assert session.error == ErrorCode.GROUPED_PLAYER
    assert cast("AsyncMock", mass.players.cmd_stop).await_count == stops


@pytest.mark.parametrize(
    ("layout", "mono", "channels"),
    [
        (ChannelLayout.LAYOUT_1_1, False, ["ALL"]),
        (ChannelLayout.LAYOUT_1_1, True, ["ALL"]),
        (ChannelLayout.STEREO, False, ["FL", "FR"]),
    ],
)
async def test_multi_channel_player_is_measured_by_the_speakers_it_has(
    controller: RoomCorrectionController,
    player: PlayerDouble,
    layout: ChannelLayout,
    mono: bool,
    channels: list[str],
) -> None:
    """A center with a subwoofer is one speaker to measure, a stereo pair two."""
    player.type = PlayerType.MULTI_CHANNEL
    player.state.channel_layout = layout

    data = await controller.start_session(PLAYER_ID, mono=mono)

    assert data.channels == channels


async def test_switched_off_player_is_switched_on_to_measure_and_off_again(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that is off takes the test volume only once it is on, and ends as it was."""
    player.state.powered = False
    commands: list[tuple[str, Any]] = []

    async def _power(_player_id: str, powered: bool, skip_auto_play: bool = False) -> None:
        assert skip_auto_play is powered
        commands.append(("power", powered))
        player.state.powered = powered

    async def _set_volume(_player_id: str, volume_level: int) -> None:
        commands.append(("volume", volume_level))
        player.state.volume_level = volume_level

    monkeypatch.setattr(mass.players, "cmd_power", AsyncMock(side_effect=_power))
    monkeypatch.setattr(mass.players, "_handle_cmd_power", AsyncMock(side_effect=_power))
    monkeypatch.setattr(mass.players, "set_volume_instantly", AsyncMock(side_effect=_set_volume))
    session = await start_session(controller, volume=35)
    await measure_step(session)

    await controller.cancel_session(session.session_id)

    assert commands == [
        ("power", True),
        ("volume", 35),
        ("volume", ORIGINAL_VOLUME),
        ("power", False),
    ]


async def test_test_signal_is_played_with_its_length(
    mass: MusicAssistant, controller: RoomCorrectionController
) -> None:
    """The player is told how long the signal is, so it does not treat it as an endless stream."""
    session = await start_session(controller)

    await measure_step(session)

    media = cast("AsyncMock", mass.players.play_media).await_args_list[-1].args[1]
    # a second of silence leads the few samples of the double in
    assert media.duration == 2


async def test_test_signal_is_withdrawn_once_it_was_sent_whole_to_be_played(
    controller: RoomCorrectionController, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A player may look at the signal first, and finds nothing to play a second time."""
    path = tmp_path / "signal.wav"
    sf.write(path, np.zeros((480, 1), dtype=np.float32), 48000, subtype="PCM_24")
    signal = controller.publish_signal(
        PLAYER_ID,
        str(path),
        AudioFormat(content_type=ContentType.WAV, sample_rate=48000, bit_depth=24, channels=1),
        ContentType.WAV,
    )
    app = web.Application()
    app.router.add_get(f"{SIGNAL_ROUTE_PREFIX}/{{name}}", controller._serve_signal)
    url = f"{SIGNAL_ROUTE_PREFIX}/{signal.token}.wav"
    sent_whole = asyncio.Event()
    signal_sent = controller._signal_sent

    def _signal_sent(token: str, asked_to_play: bool) -> None:
        signal_sent(token, asked_to_play)
        sent_whole.set()

    monkeypatch.setattr(controller, "_signal_sent", _signal_sent)

    async with TestClient(TestServer(app)) as client:
        statuses = []
        for playing, method, sent_range in (
            (False, "HEAD", None),
            (False, "GET", "bytes=0-99"),
            # all of it before the play command returned is a look at the file
            (False, "GET", None),
            # so is its end
            (True, "GET", "bytes=100-"),
            (True, "GET", "bytes=0-"),
            (True, "GET", None),
        ):
            signal.playing = playing
            sent_whole.clear()
            headers = {"Range": sent_range} if sent_range else {}
            response = await client.request(method, url, headers=headers)
            await response.read()
            statuses.append(response.status)
            whole = method == "GET" and sent_range in (None, "bytes=0-")
            if whole and response.status != 404:
                await sent_whole.wait()

    assert statuses == [200, 206, 200, 206, 206, 404]


async def test_test_signal_looked_at_until_after_the_play_command_returned_is_still_played(
    controller: RoomCorrectionController, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A look at the signal that ends after the play command returned leaves it for the play."""
    path = tmp_path / "signal.wav"
    sf.write(path, np.zeros((480, 1), dtype=np.float32), 48000, subtype="PCM_24")
    signal = controller.publish_signal(
        PLAYER_ID,
        str(path),
        AudioFormat(content_type=ContentType.WAV, sample_rate=48000, bit_depth=24, channels=1),
        ContentType.FLAC,
    )

    async def _encoded(**_kwargs: Any) -> AsyncGenerator[bytes]:
        yield b"look"
        # the play command returns while the player still reads its first request
        signal.playing = True
        yield b"ed at"

    monkeypatch.setattr(controller_module, "get_ffmpeg_stream", _encoded)
    app = web.Application()
    app.router.add_get(f"{SIGNAL_ROUTE_PREFIX}/{{name}}", controller._serve_signal)
    url = f"{SIGNAL_ROUTE_PREFIX}/{signal.token}.flac"

    async with TestClient(TestServer(app)) as client:
        statuses = []
        for _ in range(3):
            response = await client.get(url)
            await response.read()
            statuses.append(response.status)

    assert statuses == [200, 200, 404]


async def test_a_player_that_closes_the_test_signal_early_is_no_error(
    controller: RoomCorrectionController, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A connection lost while sending ends the response, and the player may ask again."""
    signal = controller.publish_signal(
        PLAYER_ID,
        str(tmp_path / "signal.wav"),
        AudioFormat(content_type=ContentType.WAV, sample_rate=48000, bit_depth=24, channels=1),
        ContentType.FLAC,
    )
    signal.playing = True

    async def _encoded(**_kwargs: Any) -> AsyncGenerator[bytes]:
        yield b"signal"

    monkeypatch.setattr(controller_module, "get_ffmpeg_stream", _encoded)
    # what aiohttp raises when the connection breaks while it waits for the player to read
    write = AsyncMock(side_effect=ConnectionError("Connection lost"))
    monkeypatch.setattr(web.StreamResponse, "write", write)

    response = await controller._serve_signal(
        make_mocked_request("GET", f"{SIGNAL_ROUTE_PREFIX}/{signal.token}.flac")
    )

    assert response.status == 200
    write.assert_awaited_once_with(b"signal")
    assert signal.token in controller._signals


async def test_failed_analysis_gives_the_player_back_before_the_session_ends(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    overrides: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An analysis that dies while the next spot plays lets that step put the DSP back first."""
    capture = FakeCapture()
    session = await start_session(controller, capture, volume=35)
    await measure_step(session)
    await session.controller.engine_lock.acquire()
    await record_spot(session)
    analyses = list(session._analyses)
    monkeypatch.setattr(controller.engine, "analyze_spot", MagicMock(side_effect=RuntimeError))
    capture.block.clear()
    capture.recording.clear()
    session.measure()
    await capture.recording.wait()

    async def _set_volume(_player_id: str, volume_level: int) -> None:
        overrides.append(("volume", volume_level))

    monkeypatch.setattr(mass.players, "set_volume_instantly", AsyncMock(side_effect=_set_volume))

    session.controller.engine_lock.release()
    await asyncio.wait(analyses)

    assert session.state == SessionState.FAILED
    assert overrides[-2:] == [False, ("volume", ORIGINAL_VOLUME)]


async def test_recording_starts_when_the_player_asks_for_the_signal(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The time a player takes until it asks for the signal is no part of the recording."""
    capture = FakeCapture()
    session = await start_session(controller, capture)
    await measure_step(session)
    patch_session(monkeypatch, "SIGNAL_FETCH_WAIT_SECONDS", 5.0)
    loop = asyncio.get_running_loop()
    asked: list[float] = []

    async def _play(_player_id: str, media: PlayerMedia) -> None:
        asked.append(loop.time())
        async with ClientSession() as client, client.get(media.uri) as response:
            await response.read()
        asked.append(loop.time())

    monkeypatch.setattr(mass.players, "play_media", AsyncMock(side_effect=_play))

    await measure_step(session)

    assert asked[0] < capture.windows[-1][0] <= asked[1]


async def test_first_recording_runs_on_for_the_latest_start_the_analysis_finds(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Until a start delay is known, the recording covers every delay the analysis can place."""
    patch_session(monkeypatch, "SIGNAL_TAIL_SECONDS", SIGNAL_TAIL_SECONDS)
    capture = FakeCapture()
    session = await start_session(controller, capture)

    await measure_step(session)

    start, end = capture.windows[-1]
    assert end - start >= MAX_LATENCY_S - SIGNAL_HEAD_MARGIN_SECONDS - SIGNAL_LEAD_IN_SECONDS


async def test_recording_runs_on_for_the_slowest_start_seen_and_the_spread(
    controller: RoomCorrectionController,
) -> None:
    """A spot that started later than the phone check makes the next recording longer by both."""
    engine = cast("FakeEngine", controller.engine)
    engine.marker_offset_s = 2.0
    capture = FakeCapture()
    session = await start_session(controller, capture)
    await measure_step(session)
    engine.spot_marker_offset_s = 3.5
    await measure_step(session)

    await measure_step(session)

    start, end = capture.windows[-1]
    assert session._schedule is not None
    assert end - start == pytest.approx(session._schedule.duration + 3.5 + 1.5 + 1.0)


@pytest.mark.parametrize(
    ("supported", "codec", "playable", "played"),
    [
        ([(44100, 16), (22050, 16)], "mp3", ["mp3"], (44100, "PCM_16", "mp3")),
        ([(44100, 24), (48000, 24), (96000, 24)], "flac", ["flac"], (48000, "PCM_24", "flac")),
        # AirPlay takes PCM from the server, which decodes the signal itself
        ([(44100, 16)], "alac pushed", ["alac", "aac"], (44100, "PCM_16", "flac")),
        ([(44100, 16)], "aac pushed", ["alac", "aac"], (44100, "PCM_16", "flac")),
        ([(48000, 24)], "ogg", ["ogg", "mp3"], (48000, "PCM_24", "mp3")),
        ([(44100, 16), (48000, 24)], "wav", ["flac", "wav"], (44100, "PCM_16", "wav")),
        # a Squeezebox set to WAV would play its header as audio
        ([(44100, 16), (48000, 24)], "wav raw", ["wav", "flac"], (48000, "PCM_24", "flac")),
    ],
    ids=["mp3", "flac", "alac", "aac", "ogg", "wav", "raw_wav"],
)
async def test_test_signal_has_a_format_the_player_takes(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
    supported: list[tuple[int, int]],
    codec: str,
    playable: list[str],
    played: tuple[int, str, str],
) -> None:
    """A player gets the signal at a rate and depth it supports, in a codec it is set to or plays."""
    session = await start_session(controller)
    player.fresh_start_protocol = SimpleNamespace(
        protocol_id="protocol-1",
        get_supported_sample_rates=lambda asked=None: (
            [(44100, 16)] if asked == ContentType.WAV else supported
        ),
        output_codec=ContentType.try_parse(codec.partition(" ")[0]),
        reads_wav_header=not codec.endswith("raw"),
        uses_http_streaming=not codec.endswith("pushed"),
        playable_formats=[SimpleNamespace(codec=ContentType.try_parse(name)) for name in playable],
        playback_quirks=set(),
        layout_channel_count=lambda: None,
    )
    formats: list[tuple[int, str, str]] = []

    async def _play(_player_id: str, media: PlayerMedia) -> None:
        info = sf.info(Path(session.session_dir, PLAYING_SIGNAL_FILENAME))
        formats.append((info.samplerate, info.subtype, media.uri.rpartition(".")[2]))

    monkeypatch.setattr(mass.players, "play_media", AsyncMock(side_effect=_play))

    await measure_step(session)

    assert formats == [played]


async def test_step_that_fails_points_at_the_spot_refused_meanwhile(
    mass: MusicAssistant, controller: RoomCorrectionController, player: PlayerDouble
) -> None:
    """A spot refused while the next one recorded is the next spot once that recording fails."""
    capture = FakeCapture()
    session = await start_session(controller, capture)
    await measure_step(session)
    await session.controller.engine_lock.acquire()
    controller.engine.spot_issues = [PHONE_MOVED]  # type: ignore[union-attr]
    await record_spot(session)
    analyses = list(session._analyses)
    capture.block.clear()
    capture.recording.clear()
    session.measure()
    await capture.recording.wait()
    session.controller.engine_lock.release()
    await asyncio.wait(analyses)
    while_recording = session.next_spot

    player.state.available = False
    mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
    assert session._task is not None
    await asyncio.wait([session._task])

    assert (while_recording, session.next_spot) == (1, 0)
    assert session.error == ErrorCode.PLAYBACK_FAILED


async def test_server_stop_gives_the_volume_back_but_no_music(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A measurement the server stops in restores the player without starting playback."""
    queue = music_queue(PlaybackState.PLAYING)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    session = await start_session(controller, volume=35)
    await measure_step(session)
    queue.state = PlaybackState.IDLE

    await controller.close()

    assert (session.state, player.state.volume_level) == (SessionState.CANCELLED, ORIGINAL_VOLUME)
    cast("AsyncMock", mass.player_queues.play_index).assert_not_awaited()


async def test_a_player_that_fails_to_be_put_back_at_a_stop_leaves_the_others_put_back(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unexpected error while one session ends at a stop is logged, the next one still ends."""
    add_second_player(mass, player, monkeypatch)
    sessions = [
        controller.sessions[(await controller.start_session(player_id)).session_id]
        for player_id in (PLAYER_ID, "player-2")
    ]
    end_session = controller._end_session

    async def _end_failing(session: Any, *args: Any, **kwargs: Any) -> None:
        if session.player_id == PLAYER_ID:
            raise RuntimeError("player broke")
        await end_session(session, *args, **kwargs)

    monkeypatch.setattr(controller, "_end_session", _end_failing)

    await controller.close()

    assert sessions[1].state == SessionState.CANCELLED
    assert "player broke" in caplog.text


async def test_one_analysis_runs_at_a_time_on_the_whole_server(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A spot of a second player waits until the analysis of another session is done."""
    entered = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    def _analyze(*_args: Any) -> StepResult:
        calls.append(len(calls))
        entered.set()
        release.wait()
        return StepResult(data={"pilot_gate": {}}, issues=[])

    sessions = []
    add_second_player(mass, player, monkeypatch)
    for player_id in (PLAYER_ID, "player-2"):
        data = await controller.start_session(player_id)
        session = controller.sessions[data.session_id]
        await session.attach_capture(FakeCapture())  # type: ignore[arg-type]
        await measure_step(session)
        sessions.append(session)
    monkeypatch.setattr(controller.engine, "analyze_spot", _analyze)

    for session in sessions:
        await record_spot(session)
    await asyncio.to_thread(entered.wait)
    started = len(calls)
    release.set()
    await asyncio.wait([task for session in sessions for task in session._analyses])

    assert (started, len(calls)) == (1, 2)


async def test_spot_is_analyzed_against_the_spots_kept_before_it(
    controller: RoomCorrectionController,
) -> None:
    """A spot recorded while the one before it still waits is analyzed once that one is kept."""
    session = await start_session(controller)
    await measure_step(session)
    await controller.engine_lock.acquire()
    await record_spot(session)
    await record_spot(session)

    controller.engine_lock.release()
    await asyncio.wait(session._analyses)

    assert controller.engine.analyzed_after == [[], [0]]  # type: ignore[union-attr]


async def test_cancelled_analysis_keeps_its_turn_until_its_thread_is_done(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing stops the thread of an analysis, so no other starts while it still runs."""
    entered = threading.Event()
    release = threading.Event()

    def _analyze(*_args: Any) -> StepResult:
        entered.set()
        release.wait()
        return StepResult(data={"pilot_gate": {}}, issues=[])

    session = await start_session(controller)
    await measure_step(session)
    monkeypatch.setattr(controller.engine, "analyze_spot", _analyze)
    await record_spot(session)
    await asyncio.to_thread(entered.wait)

    await controller.cancel_session(session.session_id)
    held = controller.engine_lock.locked()
    release.set()
    async with controller.engine_lock:
        pass

    assert held


async def test_phone_check_is_analyzed_in_its_turn(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The checks of the phone check count as an analysis on the server."""
    in_turn: list[bool] = []
    quiet_check = FakeEngine.quiet_check

    def _quiet_check(*args: Any) -> StepResult:
        in_turn.append(controller.engine_lock.locked())
        return quiet_check(cast("FakeEngine", controller.engine), *args)

    monkeypatch.setattr(controller.engine, "quiet_check", _quiet_check)
    session = await start_session(controller)

    await measure_step(session)

    assert in_turn == [True]


async def test_muted_player_is_unmuted_to_measure_and_muted_again(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mute would leave the test signals unheard, so it is lifted until measuring ends."""
    player.state.volume_muted = True
    # the player has no mute of its own, so it is parked at volume 0 while muted
    player.state.volume_level = 0
    commands: list[tuple[str, Any]] = []

    async def _mute(_player_id: str, muted: bool) -> None:
        commands.append(("mute", muted))
        player.state.volume_muted = muted
        player.state.volume_level = 0 if muted else ORIGINAL_VOLUME

    async def _set_volume(_player_id: str, volume_level: int) -> None:
        commands.append(("volume", volume_level))
        player.state.volume_level = volume_level

    async def _stop(_player_id: str) -> None:
        commands.append(("stop", None))

    monkeypatch.setattr(mass.players, "cmd_volume_mute", AsyncMock(side_effect=_mute))
    monkeypatch.setattr(mass.players, "set_volume_instantly", AsyncMock(side_effect=_set_volume))
    monkeypatch.setattr(mass.players, "cmd_stop", AsyncMock(side_effect=_stop))
    session = await start_session(controller, volume=35)
    await measure_step(session)

    await controller.cancel_session(session.session_id)

    # the music of a muted player that plays would burst through an unmute ahead of the stop
    assert commands[0] == ("stop", None)
    assert [command for command in commands if command[0] != "stop"] == [
        ("mute", False),
        ("volume", 35),
        ("volume", ORIGINAL_VOLUME),
        ("mute", True),
    ]


@pytest.mark.parametrize("named_before", [None, "http://server/single/old_track.flac"])
async def test_music_someone_starts_between_spots_is_left_as_it_is(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
    named_before: str | None,
) -> None:
    """
    Whoever plays on the player after a spot keeps it: its music, volume and mute.

    :param named_before: What the player names as playing before the session, which a player
        that never names the test signal goes on naming while it plays it.
    """
    queue = music_queue(PlaybackState.PLAYING)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    if named_before is not None:
        player.state.current_media = PlayerMedia(uri=named_before)
    player.state.volume_muted = True
    muted: list[bool] = []

    async def _mute(_player_id: str, mute: bool) -> None:
        muted.append(mute)
        player.state.volume_muted = mute

    monkeypatch.setattr(mass.players, "cmd_volume_mute", AsyncMock(side_effect=_mute))
    session = await start_session(controller, volume=35)
    await measure_step(session)
    await measure_step(session)
    stops = cast("AsyncMock", mass.players.cmd_stop).await_count

    player.state.current_media = PlayerMedia(uri="http://server/single/other.flac")
    player.state.playback_state = PlaybackState.PLAYING
    mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
    await asyncio.sleep(0)
    await controller.cancel_session(session.session_id)

    assert cast("AsyncMock", mass.players.cmd_stop).await_count == stops
    cast("AsyncMock", mass.player_queues.play_index).assert_not_awaited()
    assert (player.state.volume_level, muted) == (35, [False])


async def test_track_resumed_between_spots_is_left_as_it_is(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The music the session stopped counts as someone else's once it plays again."""
    queue = music_queue(PlaybackState.PLAYING)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    player.state.current_media = PlayerMedia(uri="http://server/single/music.flac")
    session = await start_session(controller, volume=35)
    await measure_step(session)
    await measure_step(session)

    player.state.playback_state = PlaybackState.PLAYING
    mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
    await asyncio.sleep(0.01)
    await controller.cancel_session(session.session_id)

    cast("AsyncMock", mass.player_queues.play_index).assert_not_awaited()
    assert player.state.volume_level == 35


async def test_player_that_reports_its_stopped_music_once_more_gets_everything_back(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A poll the player answered before the stop is no music someone started."""
    patch_session(monkeypatch, "RESUMED_CHECK_SECONDS", 3600.0)
    queue = music_queue(PlaybackState.PLAYING)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    player.state.current_media = PlayerMedia(uri="http://server/single/music.flac")
    session = await start_session(controller, volume=35)
    await measure_step(session)
    await measure_step(session)

    for state in (PlaybackState.PLAYING, PlaybackState.IDLE):
        player.state.playback_state = state
        mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
        await asyncio.sleep(0.01)
    await controller.cancel_session(session.session_id)

    cast("AsyncMock", mass.player_queues.play_index).assert_awaited_once()
    assert player.state.volume_level == ORIGINAL_VOLUME
    assert session._resumed_check is None


async def test_late_report_of_a_source_that_is_no_queue_gives_everything_back(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The player names the source once more after it named something else on the stop."""
    patch_session(monkeypatch, "RESUMED_CHECK_SECONDS", 3600.0)
    source = PlayerMedia(uri="spotify:track:1")
    player.state.current_media = source
    player.state.playback_state = PlaybackState.PLAYING
    player.state.powered = False

    async def _stop(_player_id: str) -> None:
        player.state.current_media = None
        player.state.playback_state = PlaybackState.IDLE

    async def _power(_player_id: str, powered: bool, **_kwargs: Any) -> None:
        player.state.powered = powered
        for media, state in ((source, PlaybackState.PLAYING), (None, PlaybackState.IDLE)):
            player.state.current_media = media
            player.state.playback_state = state
            mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
            await asyncio.sleep(0.01)

    monkeypatch.setattr(mass.players, "cmd_stop", AsyncMock(side_effect=_stop))
    monkeypatch.setattr(mass.players, "_handle_cmd_power", AsyncMock(side_effect=_power))
    session = await start_session(controller, volume=35)

    await measure_step(session)

    assert session.error is None
    assert player.state.volume_level == 35


async def test_music_resumed_at_the_end_of_the_quiet_check_is_not_stopped(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The step waits to see whether the same music goes on before it stops the player again."""
    patch_session(monkeypatch, "RESUMED_CHECK_SECONDS", 0.05)
    player.state.current_media = PlayerMedia(uri="http://server/single/music.flac")
    capture = FakeCapture()
    session = await start_session(controller, capture)
    capture.block.clear()
    session.measure()
    await capture.recording.wait()

    player.state.playback_state = PlaybackState.PLAYING
    mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
    await asyncio.sleep(0)
    capture.block.set()
    assert session._task is not None
    await asyncio.wait([session._task])

    assert session.error == ErrorCode.PLAYBACK_FAILED
    cast("AsyncMock", mass.players.cmd_stop).assert_awaited_once()


async def test_late_report_of_the_signal_before_does_not_end_the_next_step(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The session's own earlier test signal is nothing that someone else plays."""
    session = await start_session(controller)
    await measure_step(session)
    played = cast("AsyncMock", mass.players.play_media).await_args_list[-1].args[1]
    player.state.powered = False

    async def _power(_player_id: str, powered: bool, **_kwargs: Any) -> None:
        player.state.powered = powered
        player.state.current_media = played
        for state in (PlaybackState.PLAYING, PlaybackState.IDLE):
            player.state.playback_state = state
            mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
            await asyncio.sleep(0.01)

    monkeypatch.setattr(mass.players, "_handle_cmd_power", AsyncMock(side_effect=_power))

    await measure_step(session)

    assert session.error is None
    assert cast("AsyncMock", mass.players.play_media).await_args_list[-1].args[1] != played


async def test_player_that_cannot_be_switched_on_fails_only_the_step(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An error of a power control, of whatever kind, leaves the kept spots to go on with."""
    session = await start_session(controller)
    await measure_step(session)
    state = session.state
    player.state.powered = False
    monkeypatch.setattr(
        mass.players, "_handle_cmd_power", AsyncMock(side_effect=RuntimeError("no connection"))
    )

    await measure_step(session)

    assert (session.state, session.error) == (state, ErrorCode.PLAYBACK_FAILED)


@pytest.mark.parametrize(
    "error", [RuntimeError("no connection"), asyncio.CancelledError()], ids=["raised", "lost"]
)
@pytest.mark.parametrize(
    "command", ["cmd_stop", "cmd_volume_mute", "set_volume_instantly", "play_media"]
)
async def test_command_that_fails_with_any_error_fails_only_the_step(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    error: BaseException,
) -> None:
    """A player or a control of Home Assistant that raises its own error leaves the session to go on."""
    player.state.volume_muted = command == "cmd_volume_mute"
    session = await start_session(controller)
    works = getattr(mass.players, command)
    monkeypatch.setattr(mass.players, command, AsyncMock(side_effect=error))

    await measure_step(session)

    failed = (session.state, session.error)
    monkeypatch.setattr(mass.players, command, works)
    player.state.volume_muted = False
    await measure_step(session)
    assert failed == (SessionState.READY, ErrorCode.PLAYBACK_FAILED)
    assert (session.state, session.error, session._phone_checked) == (
        SessionState.READY,
        None,
        True,
    )


async def test_music_started_in_the_quiet_check_ends_the_step_and_plays_on(
    mass: MusicAssistant, controller: RoomCorrectionController, player: PlayerDouble
) -> None:
    """The phone check stops the player once, not again after someone else played on it."""
    capture = FakeCapture()
    session = await start_session(controller, capture, volume=35)
    capture.block.clear()
    session.measure()
    await capture.recording.wait()

    player.state.current_media = PlayerMedia(uri="http://server/single/other.flac")
    player.state.playback_state = PlaybackState.PLAYING
    mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
    await asyncio.sleep(0)
    capture.block.set()
    assert session._task is not None
    await asyncio.wait([session._task])

    assert (session.state, session.error) == (SessionState.READY, ErrorCode.PLAYBACK_FAILED)
    cast("AsyncMock", mass.players.cmd_stop).assert_awaited_once()
    cast("AsyncMock", mass.players.play_media).assert_not_awaited()
    assert player.state.volume_level == ORIGINAL_VOLUME


@pytest.mark.parametrize(
    ("happened", "code"),
    [
        ({"active_group": "group-1"}, ErrorCode.GROUPED_PLAYER),
        ({"available": False}, ErrorCode.PLAYBACK_FAILED),
        (
            {
                "current_media": PlayerMedia(uri="http://server/single/other.flac"),
                "playback_state": PlaybackState.PLAYING,
            },
            ErrorCode.PLAYBACK_FAILED,
        ),
    ],
    ids=["grouped", "gone", "plays_other"],
)
async def test_player_lost_before_the_recording_starts_ends_the_step(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
    happened: dict[str, Any],
    code: ErrorCode,
) -> None:
    """What happens to the player during the play command ends the step without a later update."""
    capture = FakeCapture()
    session = await start_session(controller, capture)
    await measure_step(session)
    recordings = len(capture.windows)

    async def _play(_player_id: str, _media: PlayerMedia) -> None:
        vars(player.state).update(happened)
        mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
        await asyncio.sleep(0)

    monkeypatch.setattr(mass.players, "play_media", AsyncMock(side_effect=_play))

    await measure_step(session)

    assert session.error == code
    assert len(capture.windows) == recordings


async def test_player_grouped_while_it_is_switched_on_keeps_its_volume(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player may take long to start up, and by then belongs to the group it joined."""
    player.state.powered = False
    player.state.volume_muted = True

    async def _power(_player_id: str, powered: bool, **_kwargs: Any) -> None:
        player.state.powered = powered
        player.state.active_group = "group-1"

    monkeypatch.setattr(mass.players, "_handle_cmd_power", AsyncMock(side_effect=_power))
    mute = AsyncMock()
    monkeypatch.setattr(mass.players, "cmd_volume_mute", mute)
    session = await start_session(controller, volume=35)

    await measure_step(session)

    assert session.error == ErrorCode.GROUPED_PLAYER
    mute.assert_not_awaited()
    cast("AsyncMock", mass.players.set_volume_instantly).assert_not_awaited()


async def test_volume_chosen_before_the_noise_plays_leaves_the_music_alone(
    mass: MusicAssistant, controller: RoomCorrectionController, player: PlayerDouble
) -> None:
    """The player is not the session's while the noise is prepared, so its volume stays."""
    player.state.playback_state = PlaybackState.PLAYING
    session = await start_session(controller)
    controller.start_level(session.session_id)
    assert session.state == SessionState.LEVEL

    controller.set_volume(session.session_id, 40)
    await asyncio.sleep(0)
    await controller.cancel_session(session.session_id)

    cast("AsyncMock", mass.players.set_volume_instantly).assert_not_awaited()
    assert session.volume == 40


async def test_volume_chosen_while_the_player_takes_the_one_before_it_is_set_as_well(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The noise starts at the volume the user chose last."""
    session = await start_session(controller, volume=20)

    async def _set_volume(_player_id: str, volume_level: int) -> None:
        if volume_level == 20:
            controller.set_volume(session.session_id, 40)
        player.state.volume_level = volume_level

    played_at: list[int] = []
    monkeypatch.setattr(mass.players, "set_volume_instantly", AsyncMock(side_effect=_set_volume))
    monkeypatch.setattr(
        mass.players,
        "play_media",
        AsyncMock(side_effect=lambda *_args: played_at.append(player.state.volume_level)),
    )
    playing = next_event(mass, lambda data: data.live_level is not None)
    controller.start_level(session.session_id)
    await playing
    await controller.cancel_session(session.session_id)

    assert played_at == [40]


async def test_volume_the_player_takes_slowly_is_not_set_again_after_a_cancel(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The volume the player had is the last one it gets, however late it took an earlier one."""
    session = await start_session(controller, volume=20)
    playing = next_event(mass, lambda data: data.live_level is not None)
    controller.start_level(session.session_id)
    await playing
    taken, commands = asyncio.Event(), []

    async def _set_volume(_player_id: str, volume_level: int) -> None:
        commands.append(volume_level)
        if volume_level == 25:
            await taken.wait()
        player.state.volume_level = volume_level

    monkeypatch.setattr(mass.players, "set_volume_instantly", AsyncMock(side_effect=_set_volume))
    # the last choice is what the player still reports while it takes the first
    for volume in (25, 20):
        controller.set_volume(session.session_id, volume)
        await asyncio.sleep(0)
    await controller.cancel_session(session.session_id)
    taken.set()
    await asyncio.sleep(0.01)

    assert commands == [25, 20, ORIGINAL_VOLUME]


async def test_test_signal_that_cannot_be_stored_fails_only_the_step(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full disk ends the step, and the spot can be measured once there is room again."""
    session = await start_session(controller)
    await measure_step(session)
    error = sf.LibsndfileError(1, "no space left: ")
    with monkeypatch.context() as patch:
        patch.setattr(sf, "write", MagicMock(side_effect=error))
        await measure_step(session)
    failed = (session.state, session.error)

    await measure_step(session)

    assert failed == (SessionState.READY, ErrorCode.PLAYBACK_FAILED)
    assert [item.status for item in session.spots] == [RoomCorrectionSpotStatus.OK]


async def test_music_restarted_during_a_test_signal_is_not_taken_for_the_signal(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that named the signal and then names its earlier music again plays that music."""
    queue = music_queue(PlaybackState.PLAYING)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    follow_dsp_change = AsyncMock()
    monkeypatch.setattr(mass.config, "follow_dsp_change", follow_dsp_change)
    music = PlayerMedia(uri="http://server/single/music.flac")
    player.state.current_media = music
    capture = FakeCapture()
    session = await start_session(controller, capture)
    await measure_step(session)
    capture.block.clear()
    capture.recording.clear()
    session.measure()
    await capture.recording.wait()
    assert session._task is not None

    player.state.playback_state = PlaybackState.PLAYING
    player.state.current_media = (
        cast("AsyncMock", mass.players.play_media).await_args_list[-1].args[1]
    )
    mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
    await asyncio.sleep(0)
    player.state.current_media = music
    mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
    await asyncio.wait([session._task], timeout=1)
    capture.block.set()
    await asyncio.wait([session._task])
    error = session.error
    await controller.cancel_session(session.session_id)

    assert error == ErrorCode.PLAYBACK_FAILED
    cast("AsyncMock", mass.player_queues.play_index).assert_not_awaited()
    follow_dsp_change.assert_awaited_once_with(PLAYER_ID, plays_changed=False)


async def test_recording_starts_at_the_play_command_for_a_player_that_never_asks(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a request for the signal the wait for one is no part of the recording."""
    capture = FakeCapture()
    session = await start_session(controller, capture)
    await measure_step(session)
    wait_s = 0.05
    patch_session(monkeypatch, "SIGNAL_FETCH_WAIT_SECONDS", wait_s)
    loop = asyncio.get_running_loop()
    returned: list[float] = []

    async def _play(_player_id: str, _media: PlayerMedia) -> None:
        returned.append(loop.time())

    monkeypatch.setattr(mass.players, "play_media", AsyncMock(side_effect=_play))

    await measure_step(session)

    assert returned[-1] <= capture.windows[-1][0] < returned[-1] + wait_s


async def test_player_grouped_while_a_step_prepares_is_neither_stopped_nor_played_on(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that joins a group after its command was accepted is left to that group."""
    session = await start_session(controller)
    build_level_step = FakeEngine.build_level_step

    def _build(channels: list[str]) -> Any:
        player.state.active_group = "group-1"
        return build_level_step(cast("FakeEngine", controller.engine), channels)

    monkeypatch.setattr(controller.engine, "build_level_step", _build)

    await measure_step(session)

    assert session.error == ErrorCode.GROUPED_PLAYER
    cast("AsyncMock", mass.players.cmd_stop).assert_not_awaited()
    cast("AsyncMock", mass.players.play_media).assert_not_awaited()


async def test_player_grouped_while_it_is_made_ready_plays_no_test_signal(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Playing would take a player out of the group it joined while its volume was set."""

    async def _set_volume(_player_id: str, volume_level: int) -> None:
        player.state.volume_level = volume_level
        player.state.active_group = "group-1"

    monkeypatch.setattr(mass.players, "set_volume_instantly", AsyncMock(side_effect=_set_volume))
    session = await start_session(controller, volume=35)

    await measure_step(session)

    assert session.error == ErrorCode.GROUPED_PLAYER
    cast("AsyncMock", mass.players.play_media).assert_not_awaited()


async def test_muted_player_that_is_off_is_unmuted_once_it_is_on(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player whose power is cut takes no unmute before it is switched on."""
    player.state.powered = False
    player.state.volume_muted = True
    commands: list[tuple[str, bool]] = []

    async def _power(_player_id: str, powered: bool, skip_auto_play: bool = False) -> None:
        assert skip_auto_play is powered
        commands.append(("power", powered))
        player.state.powered = powered

    async def _mute(_player_id: str, muted: bool) -> None:
        commands.append(("mute", muted))
        player.state.volume_muted = muted

    monkeypatch.setattr(mass.players, "cmd_power", AsyncMock(side_effect=_power))
    monkeypatch.setattr(mass.players, "_handle_cmd_power", AsyncMock(side_effect=_power))
    monkeypatch.setattr(mass.players, "cmd_volume_mute", AsyncMock(side_effect=_mute))
    session = await start_session(controller, volume=ORIGINAL_VOLUME)
    await measure_step(session)

    await controller.cancel_session(session.session_id)

    assert commands == [("power", True), ("mute", False), ("mute", True), ("power", False)]


@pytest.mark.parametrize("fails", [False, True], ids=["cancelled", "failed"])
@pytest.mark.parametrize("command", ["_handle_cmd_power", "cmd_volume_mute"])
async def test_change_that_reached_the_player_goes_back_when_its_command_does_not_finish(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    fails: bool,
) -> None:
    """A player that starts up or unmutes goes back also when that is cancelled or fails."""
    player.state.powered = command != "_handle_cmd_power"
    player.state.volume_muted = command == "cmd_volume_mute"
    reached = asyncio.Event()

    async def _change(*_args: Any, **_kwargs: Any) -> None:
        player.state.powered, player.state.volume_muted = True, False
        if reached.is_set():
            return
        reached.set()
        if fails:
            raise PlayerCommandFailed("not reached")
        await asyncio.Event().wait()

    power, mute = AsyncMock(), AsyncMock()
    monkeypatch.setattr(mass.players, "cmd_power", power)
    monkeypatch.setattr(mass.players, "cmd_volume_mute", mute)
    monkeypatch.setattr(mass.players, command, AsyncMock(side_effect=_change))
    session = await start_session(controller)
    session.measure()
    await reached.wait()
    if fails:
        assert session._task is not None
        await asyncio.wait([session._task])

    await controller.cancel_session(session.session_id)

    if command == "_handle_cmd_power":
        power.assert_awaited_once_with(PLAYER_ID, False)
    else:
        cast("AsyncMock", mass.players.cmd_volume_mute).assert_awaited_with(PLAYER_ID, True)


async def test_player_grouped_after_it_was_switched_on_stays_on(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Switching the player off would take it out of the group it joined."""
    player.state.powered = False
    power = AsyncMock()
    monkeypatch.setattr(mass.players, "cmd_power", power)
    monkeypatch.setattr(mass.players, "_handle_cmd_power", AsyncMock())
    session = await start_session(controller)
    await measure_step(session)
    player.state.active_group = "group-1"

    await controller.cancel_session(session.session_id)

    power.assert_not_awaited()


async def test_player_that_refuses_its_volume_is_still_muted_and_switched_off(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Everything else the session changed on the player goes back when one command fails."""
    player.state.powered = False
    player.state.volume_muted = True
    power, mute = AsyncMock(), AsyncMock()
    monkeypatch.setattr(mass.players, "cmd_power", power)
    monkeypatch.setattr(mass.players, "_handle_cmd_power", AsyncMock())
    monkeypatch.setattr(mass.players, "cmd_volume_mute", mute)
    session = await start_session(controller, volume=20)
    await measure_step(session)
    monkeypatch.setattr(
        mass.players, "set_volume_instantly", AsyncMock(side_effect=PlayerCommandFailed("refused"))
    )

    await controller.cancel_session(session.session_id)

    mute.assert_awaited_with(PLAYER_ID, True)
    power.assert_awaited_with(PLAYER_ID, False)


@pytest.mark.parametrize(
    "error", [RuntimeError("no connection"), asyncio.CancelledError()], ids=["raised", "lost"]
)
async def test_cancel_goes_through_when_every_command_fails_with_any_error(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
) -> None:
    """Each thing to give back is tried, and the session ends and lets the microphone go."""
    queue = music_queue(PlaybackState.PLAYING)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    player.state.powered = False
    player.state.volume_muted = True
    for name in ("cmd_power", "_handle_cmd_power", "cmd_volume_mute"):
        monkeypatch.setattr(mass.players, name, AsyncMock())
    capture = FakeCapture()
    session = await start_session(controller, capture, volume=20)
    await measure_step(session)
    capture.block.clear()
    capture.recording.clear()
    session.measure()
    await capture.recording.wait()
    failing = AsyncMock(side_effect=error)
    commands = {
        name: AsyncMock(side_effect=error)
        for name in ("cmd_stop", "set_volume_instantly", "cmd_volume_mute", "cmd_power")
    }
    for name, command in commands.items():
        monkeypatch.setattr(mass.players, name, command)
    monkeypatch.setattr(mass.player_queues, "play_index", failing)

    await controller.cancel_session(session.session_id)

    assert [name for name, command in commands.items() if not command.await_count] == []
    failing.assert_awaited_once()
    assert (session.state, capture.closed) == (SessionState.CANCELLED, True)
    assert session.session_id not in controller.sessions


async def test_volume_the_session_never_changed_is_not_written_back(
    mass: MusicAssistant, controller: RoomCorrectionController
) -> None:
    """A player that already is at the test volume gets no volume from the session at all."""
    session = await start_session(controller, volume=ORIGINAL_VOLUME)
    await measure_step(session)

    await controller.cancel_session(session.session_id)

    cast("AsyncMock", mass.players.set_volume_instantly).assert_not_awaited()


async def test_last_spot_leaves_nothing_to_measure_or_skip(
    controller: RoomCorrectionController,
) -> None:
    """After the last spot the session offers no further spot."""
    session = await start_session(controller)
    await measure_step(session)
    for _ in range(session.spots_max):
        await measure_step(session)

    shown = controller.get_session(session.session_id)
    with pytest.raises(InvalidCommand):
        controller.measure(session.session_id)
    with pytest.raises(InvalidCommand):
        controller.skip_spot(session.session_id)

    assert (shown.next_spot, shown.can_measure, shown.can_skip) == (shown.spots_max, False, False)


@pytest.mark.parametrize(("noise_db", "self_test"), [(-60.0, True), (-9.0, False)])
def test_level_step_gives_a_self_test_only_when_it_checked_gain_control(
    noise_db: float, self_test: bool
) -> None:
    """A level step whose quieter steps drown in the room noise gives no self test result."""
    engine = RoomCorrectionEngine()
    signal = engine.build_level_step(["FL"])
    recording = _record_level_step(signal.handle, noise_db=noise_db).astype(np.float32)

    level = engine.level_step_check(recording, ANALYSIS_SAMPLE_RATE, signal)

    assert (level.self_test is not None) == self_test
