"""Tests for the kept recordings of a room correction measurement and their download."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import shutil
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
import soundfile as sf
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from music_assistant_models.auth import UserRole
from music_assistant_models.room_correction import (
    RoomCorrectionIssue,
    RoomCorrectionIssueCode,
    RoomCorrectionIssueSeverity,
)

from music_assistant.controllers.room_correction import controller as controller_module
from music_assistant.controllers.room_correction import measuring as measuring_module
from music_assistant.controllers.room_correction import profiles as profiles_module
from music_assistant.controllers.room_correction.constants import (
    ANALYSIS_SAMPLE_RATE,
    ENDED_FILENAME,
    PLAYING_SIGNAL_FILENAME,
    ErrorCode,
    SessionState,
)
from music_assistant.controllers.room_correction.engine import RoomCorrectionEngine
from music_assistant.controllers.room_correction.session_base import StepError
from music_assistant.helpers.datetime import utc_timestamp
from tests.controllers.room_correction.common import (
    ORIGINAL_VOLUME,
    PARAMETRIC,
    PLAYER_ID,
    FakeCapture,
    PlayerDouble,
    measure_step,
    measure_to_result,
    next_event,
    patch_session,
    start_session,
)
from tests.helpers.room_correction.test_checks import _record_level_step

if TYPE_CHECKING:
    from music_assistant.controllers.room_correction.controller import RoomCorrectionController
    from music_assistant.mass import MusicAssistant

PHONE_MOVED = RoomCorrectionIssue(
    code=RoomCorrectionIssueCode.PHONE_MOVED, severity=RoomCorrectionIssueSeverity.REPEAT
)


def dropped_keys(sent: Any, read: Any, path: str = "") -> set[str]:
    """Return the dotted path of every key of `sent`, at any depth, that `read` lacks."""
    if isinstance(sent, dict) and isinstance(read, dict):
        dropped = {f"{path}{key}" for key in sent if key not in read}
        for key, value in sent.items():
            if key in read:
                dropped |= dropped_keys(value, read[key], f"{path}{key}.")
        return dropped
    if isinstance(sent, list) and isinstance(read, list):
        return set().union(*(dropped_keys(a, b, path) for a, b in zip(sent, read, strict=False)))
    return set()


async def download_recordings(
    controller: RoomCorrectionController, session_id: str
) -> tuple[int, bytes, str | None]:
    """Fetch the zip route of a session, returning the status, the body and the file name."""
    app = web.Application()
    app.router.add_get("/room_correction/sessions/{name}", controller._serve_recordings)
    async with TestClient(TestServer(app)) as client:
        response = await client.get(f"/room_correction/sessions/{session_id}.zip")
        return (
            response.status,
            await response.read(),
            response.headers.get("Content-Disposition"),
        )


async def test_repeated_spot_keeps_the_recording_of_each_attempt(
    controller: RoomCorrectionController,
) -> None:
    """A spot measured again keeps the earlier recording next to the new one."""
    session = await start_session(controller, keep_recordings=True)
    await measure_step(session)
    controller.engine.spot_issues = [PHONE_MOVED]  # type: ignore[union-attr]
    await measure_step(session)
    controller.engine.spot_issues = []  # type: ignore[union-attr]

    await measure_step(session)

    folder = Path(session.session_dir)
    assert (folder / "pos0.flac").exists()
    assert (folder / "pos0_try1.flac").exists()
    assert (folder / "pos0_try1.json").exists()


@pytest.mark.parametrize(
    ("failing", "kept"),
    [
        ("level recording", ["check_quiet.flac"]),
        ("quiet analysis", ["check_level.flac", "check_quiet.flac"]),
        ("level analysis", ["check_level.flac", "check_quiet.flac", "check_quiet.json"]),
    ],
)
async def test_phone_check_that_fails_keeps_what_was_there_by_then(
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
    kept: list[str],
) -> None:
    """Each recording is kept once the phone made it, whatever fails after it."""
    capture = FakeCapture()
    session = await start_session(controller, capture, keep_recordings=True)
    broken = MagicMock(side_effect=RuntimeError("broken"))
    if failing == "level recording":
        silence = await capture.record(0.0, 1.0)
        monkeypatch.setattr(
            capture, "record", AsyncMock(side_effect=[silence, StepError(ErrorCode.CAPTURE_LOST)])
        )
    elif failing == "quiet analysis":
        monkeypatch.setattr(controller.engine, "quiet_check", broken)
    else:
        monkeypatch.setattr(controller.engine, "level_step_check", broken)

    await measure_step(session)

    assert session.error is not None
    assert sorted(path.name for path in Path(session.session_dir).iterdir()) == kept


async def test_what_the_engine_finds_in_a_phone_check_is_kept(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bass that varies with the volume is only information, which the session saves."""
    engine = RoomCorrectionEngine()
    signal = engine.build_level_step(["FL"])
    recording = _record_level_step(signal.handle, noise_db=-50.0, quiet_bass=1.0)
    level = engine.level_step_check(recording.astype(np.float32), ANALYSIS_SAMPLE_RATE, signal)
    monkeypatch.setattr(controller.engine, "level_step_check", lambda *_args: level)
    session = await start_session(controller, keep_recordings=True)

    await measure_step(session)

    assert session.state == SessionState.READY
    assert "level_dependent" in [issue.code for issue in session.issues]
    stored = json.loads(Path(session.session_dir, "check_level.json").read_text())
    assert "level_dependent" in [issue["code"] for issue in stored["issues"]]


async def test_measurement_goes_on_without_recordings_the_disk_has_no_room_for(
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A result that is computed is not lost to a file about it that cannot be written."""
    session = await start_session(controller, keep_recordings=True)
    write = sf.write

    def _write(path: str | Path, *args: Any, **kwargs: Any) -> None:
        if ".flac" in str(path):
            Path(path).touch()
            raise sf.LibsndfileError(2)
        write(path, *args, **kwargs)

    monkeypatch.setattr(sf, "write", _write)
    monkeypatch.setattr(
        measuring_module, "write_json", MagicMock(side_effect=OSError("no space left"))
    )

    await measure_to_result(session)

    assert session.state == SessionState.RESULT
    assert list(Path(session.session_dir).iterdir()) == []
    assert "Could not keep pos0" in caplog.text
    assert "Could not keep result" in caplog.text


@pytest.mark.parametrize("keep", [False, True])
@pytest.mark.parametrize(
    ("command", "error"), [("stop_level", None), ("measure", ErrorCode.CAPTURE_LOST)]
)
async def test_live_level_stands_when_the_phone_goes_as_the_noise_stops(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    error: ErrorCode | None,
    keep: bool,
) -> None:
    """Only a measurement that waits for the step needs the phone, not the recording to keep."""
    patch_session(monkeypatch, "LIVE_LEVEL_UPDATE_SECONDS", 0.01)
    capture = FakeCapture()
    session = await start_session(controller, capture, keep_recordings=keep)
    record = capture.record

    async def _record(start: float, end: float) -> Any:
        if session._level_stop.is_set():
            raise StepError(ErrorCode.CAPTURE_LOST)
        return await record(start, end)

    monkeypatch.setattr(capture, "record", _record)
    heard = next_event(mass, lambda data: data.live_level is not None)
    controller.start_level(session.session_id)
    await heard

    getattr(controller, command)(session.session_id)
    await session.detach_capture(capture)  # type: ignore[arg-type]
    assert session._task is not None
    await asyncio.wait([session._task])

    assert (session.state, session.error) == (SessionState.WAITING_FOR_MIC, error)
    assert (session.live_level is None) is (command == "measure")
    assert not Path(session.session_dir, "live_level.flac").exists()


async def test_live_level_follows_the_volume_until_stopped(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The noise plays at each volume the user picks, reports the phone's level and stops."""
    patch_session(monkeypatch, "LIVE_LEVEL_UPDATE_SECONDS", 0.01)
    session = await start_session(controller, volume=30, keep_recordings=True)
    heard = next_event(mass, lambda data: data.live_level is not None)
    controller.start_level(session.session_id)
    await heard
    at_35 = asyncio.Event()

    async def _set_volume(_player_id: str, volume_level: int) -> None:
        if volume_level == 35:
            at_35.set()

    monkeypatch.setattr(mass.players, "set_volume_instantly", AsyncMock(side_effect=_set_volume))

    controller.set_volume(session.session_id, 35)
    await at_35.wait()
    controller.stop_level(session.session_id)
    assert session._task is not None
    await asyncio.wait([session._task])

    assert session.state == SessionState.READY
    assert session.live_level is not None
    assert (session.live_level.hint, session.live_level.timed_out) == ("good", False)
    assert (Path(session.session_dir) / "live_level.flac").exists()


async def test_the_api_model_carries_every_key_of_a_profile(
    controller: RoomCorrectionController,
) -> None:
    """What a stored profile holds reaches clients that list it, except what is kept back."""
    session = await start_session(controller)
    await measure_to_result(session)
    saved = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    stored = controller.profiles.get(saved.profile_id)
    assert stored is not None

    # the API lists a profile without what only playing and editing it need
    assert dropped_keys(stored.to_dict(), controller._listed(stored).to_dict()) == {
        "correction",
        "virtual_bass_cutoff_hz",
        "format_version",
        "level_match_db",
        "peq",
        "player_id",
        "test_volume",
    }


@pytest.mark.parametrize("ending", ["save", "discard"])
@pytest.mark.parametrize("keep", [False, True])
async def test_recordings_go_with_the_result_unless_the_player_keeps_them(
    controller: RoomCorrectionController, ending: str, keep: bool
) -> None:
    """The keep setting keeps the recordings of a result, saved or discarded."""
    session = await start_session(controller, keep_recordings=keep)
    await measure_to_result(session)
    assert Path(session.session_dir, "pos0.flac").is_file() is keep

    if ending == "save":
        profile = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
        assert profile.recordings_kept is keep
    else:
        await controller.discard_session(session.session_id)

    assert Path(session.session_dir).is_dir() is keep
    assert session.session_dir.startswith(controller.mass.storage_path) is keep


async def test_test_signal_goes_also_when_giving_the_player_back_fails(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kept session folder keeps no test signal after a step that failed to end."""
    session = await start_session(controller, keep_recordings=True)
    monkeypatch.setattr(session, "_restore_player", AsyncMock(side_effect=RuntimeError))

    await measure_step(session)

    assert session.state == SessionState.FAILED
    assert not Path(session.session_dir, PLAYING_SIGNAL_FILENAME).exists()


async def test_saved_kept_recordings_hold_no_test_signal(
    controller: RoomCorrectionController,
) -> None:
    """A test signal left in a kept session folder goes when its result is saved."""
    session = await start_session(controller, keep_recordings=True)
    await measure_to_result(session)
    signal = Path(session.session_dir, PLAYING_SIGNAL_FILENAME)
    signal.write_bytes(b"")

    await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")

    assert not signal.exists()
    assert Path(session.session_dir, "pos0.flac").is_file()


async def test_kept_recordings_go_with_the_profile_saved_from_them(
    controller: RoomCorrectionController,
) -> None:
    """Deleting the profile of a kept measurement deletes the measurement's folder."""
    session = await start_session(controller, keep_recordings=True)
    await measure_to_result(session)
    profile = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")

    await controller.delete_profile(profile.profile_id)

    assert not Path(session.session_dir).exists()


async def test_kept_recordings_go_with_their_player(controller: RoomCorrectionController) -> None:
    """A removed player takes the folders of its kept measurements along, saved or not."""
    saved = await start_session(controller, keep_recordings=True)
    await measure_to_result(saved)
    await controller.save_profile(saved.session_id, PARAMETRIC, "Sofa")
    unsaved = await start_session(controller)
    await measure_to_result(unsaved)

    controller.remove_player_profiles(PLAYER_ID)
    await controller.close()

    assert not Path(saved.session_dir).exists()
    assert not Path(unsaved.session_dir).exists()
    assert controller.sessions == {}


@pytest.mark.parametrize("keep", [False, True])
async def test_measurement_folder_without_a_profile_is_swept_at_start(
    controller: RoomCorrectionController, keep: bool
) -> None:
    """A folder a crash left behind is deleted at start, the kept one of a saved profile stays."""
    saved = await start_session(controller, keep_recordings=True)
    await measure_to_result(saved)
    await controller.save_profile(saved.session_id, PARAMETRIC, "Sofa")
    orphan = Path(controller._sessions_dir(kept=keep), "orphan")
    orphan.mkdir(parents=True)
    (orphan / "pos0.flac").write_bytes(b"")
    await controller.close()

    await controller.setup(MagicMock())

    assert not orphan.exists()
    assert Path(saved.session_dir, "pos0.flac").is_file()


async def test_unsaved_kept_measurement_stays_until_the_next_one_of_its_player_ends(
    controller: RoomCorrectionController,
) -> None:
    """A kept measurement that ends unsaved keeps its recordings, the newest per player."""
    first = await start_session(controller, keep_recordings=True)
    await measure_step(first)
    assert first.snapshot().recordings_kept

    second = await start_session(controller, keep_recordings=True)
    replaced_kept = Path(first.session_dir, ENDED_FILENAME).is_file()
    await measure_step(second)
    await controller.discard_session(second.session_id)

    assert replaced_kept

    assert not Path(first.session_dir).exists()
    assert Path(second.session_dir, "check_level.flac").is_file()
    assert Path(second.session_dir, ENDED_FILENAME).is_file()


async def test_session_that_ends_before_it_recorded_keeps_the_recordings_of_the_one_before(
    controller: RoomCorrectionController,
) -> None:
    """Starting once more and cancelling costs nothing of the measurement that went wrong."""
    failed = await start_session(controller, keep_recordings=True)
    await measure_step(failed)
    empty = await start_session(controller, keep_recordings=True)

    await controller.cancel_session(empty.session_id)

    assert Path(failed.session_dir, "check_level.flac").is_file()
    assert not Path(empty.session_dir).exists()
    assert empty.session_id not in controller._kept_sessions


async def test_session_that_cannot_be_marked_as_ended_still_lets_go_of_player_and_microphone(
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A full disk costs the recordings, never the player or a microphone that goes on recording."""
    capture = FakeCapture()
    session = await start_session(controller, capture, volume=20, keep_recordings=True)
    await measure_step(session)
    volume_while_measuring = player.state.volume_level
    monkeypatch.setattr(
        controller_module, "write_json", MagicMock(side_effect=OSError("No space left on device"))
    )

    await controller.discard_session(session.session_id)

    assert (volume_while_measuring, player.state.volume_level) == (20, ORIGINAL_VOLUME)
    assert (session.state, capture.closed) == (SessionState.CANCELLED, True)
    assert "No space left on device" in caplog.text


async def test_unsaved_kept_measurement_goes_after_a_week_or_with_its_player(
    controller: RoomCorrectionController,
) -> None:
    """At start a kept measurement that ended unsaved stays for a week, the newest per player."""
    sessions_dir = Path(controller._sessions_dir(kept=True))
    now = utc_timestamp()
    for name, player_id, days_ago in (
        ("newest", PLAYER_ID, 6),
        ("older", PLAYER_ID, 6.5),
        ("expired", "player-2", 8),
        ("other", "player-3", 1),
    ):
        (sessions_dir / name).mkdir(parents=True)
        (sessions_dir / name / "pos0.flac").write_bytes(b"")
        (sessions_dir / name / ENDED_FILENAME).write_text(
            json.dumps({"player_id": player_id, "ended_at": now - days_ago * 24 * 3600})
        )
    await controller.close()

    await controller.setup(MagicMock())

    assert (sessions_dir / "newest").is_dir()
    assert not (sessions_dir / "older").exists()
    assert not (sessions_dir / "expired").exists()
    controller.remove_player_profiles(PLAYER_ID)
    await controller.close()
    assert not (sessions_dir / "newest").exists()
    assert (sessions_dir / "other").is_dir()


async def test_kept_recordings_that_cannot_be_deleted_are_logged_and_deleted_later(
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Recordings of a room that stay on disk are never taken as gone, whatever deletes them."""
    saved = await start_session(controller, keep_recordings=True)
    await measure_to_result(saved)
    profile = await controller.save_profile(saved.session_id, PARAMETRIC, "Sofa")
    earlier = await start_session(controller, keep_recordings=True)
    await measure_step(earlier)
    await controller.cancel_session(earlier.session_id)
    latest = await start_session(controller, keep_recordings=True)
    await measure_step(latest)
    folders = [Path(session.session_dir) for session in (saved, earlier)]
    rmtree = shutil.rmtree

    def _in_use(path: Any, ignore_errors: bool = False, *, onexc: Any = None) -> None:
        if Path(path) not in folders:
            rmtree(path, ignore_errors=ignore_errors, onexc=onexc)
        elif onexc is not None:
            # it gets as far as the mark of an ended session
            Path(path, ENDED_FILENAME).unlink(missing_ok=True)
            onexc(os.unlink, path, PermissionError(f"in use: {path}"))

    monkeypatch.setattr(shutil, "rmtree", _in_use)

    await controller.delete_profile(profile.profile_id)
    await controller.cancel_session(latest.session_id)

    kept = {session.session_id for session in (saved, earlier, latest)}
    assert controller._kept_sessions == kept
    assert [f"in use: {folder}" in caplog.text for folder in folders] == [True, True]

    caplog.clear()
    await controller.close()
    await controller.setup(MagicMock())
    assert controller._kept_sessions == kept
    assert [f"in use: {folder}" in caplog.text for folder in folders] == [True, True]

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    await controller._prune_unsaved()
    assert controller._kept_sessions == {latest.session_id}
    assert [folder.exists() for folder in folders] == [False, False]


async def test_kept_measurement_open_at_shutdown_stays_when_its_player_is_not_given_back(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server stop that cannot restore the player in time keeps the recordings past a restart."""
    session = await start_session(controller, keep_recordings=True)
    await measure_step(session)
    monkeypatch.setattr(controller_module, "SHUTDOWN_RESTORE_TIMEOUT", 0.01)

    async def _player_not_given_back(_resume_music: bool) -> None:
        await asyncio.sleep(1)

    monkeypatch.setattr(session, "cancel", _player_not_given_back)

    await controller.close()
    await controller.setup(MagicMock())

    assert Path(session.session_dir, "check_level.flac").is_file()


async def test_kept_recordings_stay_at_start_while_a_profile_cannot_be_read(
    controller: RoomCorrectionController,
) -> None:
    """A profile a newer server wrote may own a kept folder, so the start deletes none."""
    orphan = Path(controller._sessions_dir(kept=True), "orphan")
    orphan.mkdir(parents=True)
    newer = Path(controller.profiles.profiles_dir, "0123456789abcdef")
    newer.mkdir(parents=True)
    (newer / "profile.json").write_text('{"format_version": 999, "session_id": "orphan"}')
    await controller.close()

    await controller.setup(MagicMock())

    assert orphan.is_dir()


async def test_kept_recordings_stay_at_start_while_the_profiles_cannot_be_listed(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the list of profiles any kept folder may belong to one, so the start deletes none."""
    orphan = Path(controller._sessions_dir(kept=True), "orphan")
    orphan.mkdir(parents=True)
    await controller.close()

    def _unlistable(_profiles_dir: str) -> None:
        raise PermissionError("no access to the profiles")

    monkeypatch.setattr(profiles_module, "_read_profiles", _unlistable)

    await controller.setup(MagicMock())

    assert orphan.is_dir()


@pytest.mark.parametrize(
    "ended",
    [
        b"",
        b"\xff\xfe",
        b"[" * 5000,
        b"[]",
        b'{"player_id": null, "ended_at": 1.0}',
        b'{"player_id": "player-1", "ended_at": "today"}',
        b'{"player_id": "player-1", "ended_at": 1e999}',
        b'{"player_id": "player-1", "ended_at": 1e300}',
        b'{"player_id": "player-1", "ended_at": -1e300}',
        b'{"player_id": "player-1", "ended_at": 123456789012345678901234567890}',
    ],
)
async def test_room_correction_starts_with_a_damaged_mark_of_an_ended_session(
    controller: RoomCorrectionController, ended: bytes
) -> None:
    """Nothing a kept folder can hold keeps the routes from coming."""
    folder = Path(controller._sessions_dir(kept=True), "damaged")
    folder.mkdir(parents=True)
    (folder / ENDED_FILENAME).write_bytes(ended)
    # a file where a session folder belongs, and a folder where the mark belongs
    (folder.parent / "stray").write_bytes(b"")
    (folder.parent / "nested" / ENDED_FILENAME).mkdir(parents=True)
    await controller.close()

    await controller.setup(MagicMock())

    assert controller._unregister


@pytest.mark.parametrize("failing", ["_delete_folders_without_profile", "_folder_names"])
async def test_room_correction_starts_when_the_kept_recordings_cannot_be_cleaned_up(
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failing: str,
) -> None:
    """A step of the start that fails on the kept folders is logged, and the routes still come."""
    session = await start_session(controller, keep_recordings=True)
    await measure_step(session)
    await controller.close()

    def _fail(*_args: Any) -> None:
        raise PermissionError("no access to the kept recordings")

    monkeypatch.setattr(controller_module, failing, _fail)

    await controller.setup(MagicMock())

    assert controller._unregister
    assert Path(session.session_dir, "check_level.flac").is_file()
    assert "no access to the kept recordings" in caplog.text


async def test_kept_recordings_download_as_a_zip_of_the_session_folder(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user who may change players gets the recordings of a kept session, nothing of another."""
    admin = SimpleNamespace(role=UserRole.ADMIN, username="admin")
    monkeypatch.setattr(controller_module, "get_authenticated_user", AsyncMock(return_value=admin))
    gone = await start_session(controller)
    await measure_to_result(gone)
    await controller.discard_session(gone.session_id)
    kept = await start_session(controller, keep_recordings=True)
    await measure_to_result(kept)

    status, body, disposition = await download_recordings(controller, kept.session_id)

    assert status == 200
    assert disposition == f'attachment; filename="room-correction-{kept.session_id}.zip"'
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        assert set(archive.namelist()) == {path.name for path in Path(kept.session_dir).iterdir()}
    assert (await download_recordings(controller, gone.session_id))[0] == 404


async def test_download_from_an_open_session_holds_only_its_recordings(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Files the session plays or still writes stay out, and so does one that is gone by then."""
    admin = SimpleNamespace(role=UserRole.ADMIN, username="admin")
    monkeypatch.setattr(controller_module, "get_authenticated_user", AsyncMock(return_value=admin))
    session = await start_session(controller, keep_recordings=True)
    await measure_step(session)
    folder = Path(session.session_dir)
    recorded = {path.name for path in folder.iterdir()}
    for name in (PLAYING_SIGNAL_FILENAME, "preview_1.wav", "pos0.flac.tmp", "pos0.json.tmp"):
        (folder / name).write_bytes(b"x")
    kept_files = controller_module._kept_files
    monkeypatch.setattr(
        controller_module, "_kept_files", lambda path: [path / "gone.flac", *kept_files(path)]
    )

    status, body, _ = await download_recordings(controller, session.session_id)

    assert status == 200
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        assert archive.testzip() is None
        assert set(archive.namelist()) == recorded


async def test_recordings_download_ends_its_response_cleanly(
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A zip download leaves its connection open for the next request and logs no error."""
    admin = SimpleNamespace(role=UserRole.ADMIN, username="admin")
    monkeypatch.setattr(controller_module, "get_authenticated_user", AsyncMock(return_value=admin))
    session = await start_session(controller, keep_recordings=True)
    app = web.Application()
    app.router.add_get("/room_correction/sessions/{name}", controller._serve_recordings)

    async with TestClient(TestServer(app)) as client:
        statuses = []
        for _ in range(2):
            response = await client.get(f"/room_correction/sessions/{session.session_id}.zip")
            await response.read()
            statuses.append(response.status)

    assert statuses == [200, 200]
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


@pytest.mark.parametrize(("role", "status"), [(None, 401), (UserRole.GUEST, 403)])
async def test_recordings_download_needs_a_user_who_may_change_players(
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    role: UserRole | None,
    status: int,
) -> None:
    """Without a login or without the player settings scope the zip is refused."""
    user = None if role is None else SimpleNamespace(role=role, username="someone")
    monkeypatch.setattr(controller_module, "get_authenticated_user", AsyncMock(return_value=user))
    session = await start_session(controller, keep_recordings=True)

    assert (await download_recordings(controller, session.session_id))[0] == status


async def test_recordings_download_needs_access_to_the_player(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user limited to other players gets the recordings of no session or profile of this one."""
    limited = SimpleNamespace(role=UserRole.SERVICE, username="limited", player_filter=["player-2"])
    allowed = SimpleNamespace(role=UserRole.SERVICE, username="allowed", player_filter=[PLAYER_ID])
    open_session = await start_session(controller, keep_recordings=True)
    await measure_to_result(open_session)
    statuses = []
    for user in (limited, allowed):
        monkeypatch.setattr(
            controller_module, "get_authenticated_user", AsyncMock(return_value=user)
        )
        statuses.append((await download_recordings(controller, open_session.session_id))[0])
    await controller.save_profile(open_session.session_id, PARAMETRIC, "Sofa")
    for user in (limited, allowed):
        monkeypatch.setattr(
            controller_module, "get_authenticated_user", AsyncMock(return_value=user)
        )
        statuses.append((await download_recordings(controller, open_session.session_id))[0])
    unsaved = await start_session(controller, keep_recordings=True)
    await measure_step(unsaved)
    await controller.discard_session(unsaved.session_id)
    for user in (limited, allowed):
        monkeypatch.setattr(
            controller_module, "get_authenticated_user", AsyncMock(return_value=user)
        )
        statuses.append((await download_recordings(controller, unsaved.session_id))[0])

    assert statuses == [403, 200, 403, 200, 403, 200]


async def test_kept_recordings_of_a_merged_player_go_with_the_player_that_stays(
    controller: RoomCorrectionController,
) -> None:
    """The recordings a profile was saved from follow it to another player and go with that one."""
    session = await start_session(controller, keep_recordings=True)
    await measure_to_result(session)
    await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    controller.move_player_profiles(PLAYER_ID, "player-2")
    kept_after_the_merge = Path(session.session_dir).is_dir()

    controller.remove_player_profiles("player-2")
    await controller.close()

    assert kept_after_the_merge
    assert not Path(session.session_dir).exists()


async def test_recordings_download_serves_no_folder_outside_the_kept_sessions(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a plain session id with .zip names a download, no path to it and no other file."""
    admin = SimpleNamespace(role=UserRole.ADMIN, username="admin")
    monkeypatch.setattr(controller_module, "get_authenticated_user", AsyncMock(return_value=admin))
    session = await start_session(controller, keep_recordings=True)
    app = web.Application()
    app.router.add_get("/room_correction/sessions/{name}", controller._serve_recordings)

    async with TestClient(TestServer(app)) as client:
        statuses = [
            (await client.get(f"/room_correction/sessions/{name}")).status
            for name in (
                f"{session.session_id}.zip",
                f"..%2Fsessions%2F{session.session_id}.zip",
                f"{session.session_id}.txt",
            )
        ]

    assert statuses == [200, 404, 404]
