"""Tests for changing a saved room correction profile in an edit session."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, call

import numpy as np
import pytest
from music_assistant_models.enums import EventType, PlaybackState
from music_assistant_models.errors import (
    ActionUnavailable,
    InvalidCommand,
    PlayerCommandFailed,
    PlayerUnavailableError,
)

from music_assistant.controllers.room_correction import controller as controller_module
from music_assistant.controllers.room_correction.constants import (
    ERROR_MESSAGES,
    ErrorCode,
    SessionState,
)
from tests.controllers.room_correction.common import (
    DETAILED,
    DIP_LIFT,
    OFF,
    PARAMETRIC,
    PLAYER_ID,
    FakeCapture,
    FakeEngine,
    PlayerDouble,
    add_second_player,
    correction_taps,
    measure_step,
    measure_to_result,
    next_event,
    sound_setting,
    start_session,
)

if TYPE_CHECKING:
    from music_assistant_models.room_correction import RoomCorrectionVariant

    from music_assistant.controllers.room_correction.controller import RoomCorrectionController
    from music_assistant.mass import MusicAssistant


@pytest.mark.parametrize("plays_at", ["opening", "later"])
@pytest.mark.parametrize(("variant", "selected"), [(DETAILED, DETAILED), (OFF, PARAMETRIC)])
async def test_edit_plays_music_as_its_profile_was_saved(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
    variant: RoomCorrectionVariant,
    selected: RoomCorrectionVariant,
    plays_at: str,
) -> None:
    """An open profile sounds as saved, also as off, whether music plays already or starts later."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())
    session = await start_session(controller)
    await measure_to_result(session)
    saved = await controller.save_profile(session.session_id, variant, "Sofa")
    if plays_at == "opening":
        player.state.playback_state = PlaybackState.PLAYING

    edited = await controller.edit_profile(saved.profile_id)
    if plays_at == "later":
        assert edited.preview is None
        previewed = next_event(mass, lambda data: data.preview is not None)
        player.state.playback_state = PlaybackState.PLAYING
        mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
        edited = await previewed

    assert edited.preview == variant
    assert edited.result is not None
    assert edited.result.selected == selected


async def test_edit_opens_what_the_profile_plays_and_saves_it_in_place(
    controller: RoomCorrectionController,
) -> None:
    """A profile opens with its sound, options and version, and saving changes that profile."""
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.design(session.session_id, sound_setting(treble_db=1.5), {DIP_LIFT: True})
    saved = await controller.save_profile(session.session_id, DETAILED, "Sofa")

    data = await controller.edit_profile(saved.profile_id)
    edit = controller.sessions[data.session_id]
    await controller.design(edit.session_id, sound=sound_setting(bass_db=-3.0, treble_db=1.5))
    updated = await controller.save_profile(edit.session_id, DETAILED)

    assert (data.state, data.profile_id) == (SessionState.RESULT, saved.profile_id)
    assert data.result is not None
    assert data.result.design.sound.treble_db == 1.5
    assert (data.result.design.options[DIP_LIFT], data.result.selected) == (True, DETAILED)
    assert controller.list_profiles(PLAYER_ID) == [updated]
    assert (updated.profile_id, updated.name) == (saved.profile_id, "Sofa")
    assert (updated.sound.bass_db, updated.sound.treble_db) == (-3.0, 1.5)
    assert edit.state == SessionState.APPLIED
    playing = controller.playing_profile(PLAYER_ID)
    assert playing is not None
    assert playing.profile_id == saved.profile_id


async def test_edit_of_a_player_whose_stream_plays_5_1_or_7_1_is_refused(
    controller: RoomCorrectionController, player: PlayerDouble
) -> None:
    """A profile is not opened while its player's own stream plays 5.1 or 7.1, and stays chosen."""
    session = await start_session(controller)
    await measure_to_result(session)
    saved = await controller.save_profile(session.session_id, DETAILED, "Sofa")
    player.fresh_start_protocol = SimpleNamespace(
        protocol_id="protocol-1", layout_channel_count=lambda: 6
    )

    with pytest.raises(ActionUnavailable, match=ERROR_MESSAGES[ErrorCode.MULTI_CHANNEL_OUTPUT]):
        await controller.edit_profile(saved.profile_id)

    assert controller.sessions == {}
    assert controller.list_profiles(PLAYER_ID) == [saved]
    assert controller.get_room_correction(PLAYER_ID).profile_id == saved.profile_id


@pytest.mark.parametrize("other_selected", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
async def test_saved_edit_leaves_what_the_player_is_set_to_as_it_was(
    mass: MusicAssistant, controller: RoomCorrectionController, enabled: bool, other_selected: bool
) -> None:
    """Saving an edit switches no room correction on or off and selects no other profile."""
    saved = []
    for name in ("Sofa", "Couch"):
        session = await start_session(controller)
        await measure_to_result(session)
        saved.append(await controller.save_profile(session.session_id, PARAMETRIC, name))
    edited, other = saved
    selected = other if other_selected else edited
    before = await controller.set_room_correction(PLAYER_ID, enabled, selected.profile_id)

    data = await controller.edit_profile(edited.profile_id)
    await controller.preview(data.session_id, DETAILED)
    updated = await controller.save_profile(data.session_id, DETAILED)

    assert (updated.profile_id, updated.variant) == (edited.profile_id, DETAILED)
    assert controller.get_room_correction(PLAYER_ID) == before
    assert (before.enabled, before.profile_id) == (enabled, selected.profile_id)
    playing = controller.playing_profile(PLAYER_ID)
    assert (playing.profile_id if playing else None) == (selected.profile_id if enabled else None)
    # the player goes back to that from the preview
    assert PLAYER_ID not in mass.streams.audio._room_correction_previews


async def test_unchanged_edit_saves_the_same_correction_at_the_same_level(
    controller: RoomCorrectionController,
) -> None:
    """Saving an edit without changes plays exactly what the profile played before."""
    session = await start_session(controller)
    await measure_to_result(session)
    saved = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    taps = correction_taps(controller, saved)
    level_match_db = controller._get_profile(saved.profile_id).level_match_db

    data = await controller.edit_profile(saved.profile_id)
    updated = await controller.save_profile(data.session_id, PARAMETRIC)

    np.testing.assert_array_equal(correction_taps(controller, updated), taps)
    assert controller._get_profile(saved.profile_id).level_match_db == level_match_db


async def test_edit_saved_while_its_profile_is_deleted_stays_deleted(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A profile deleted while its edit is designed is not brought back by the save."""
    session = await start_session(controller)
    await measure_to_result(session)
    saved = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    data = await controller.edit_profile(saved.profile_id)
    edit = controller.sessions[data.session_id]
    design = edit.profile

    async def _deleted_meanwhile(*args: Any) -> Any:
        stored = await design(*args)
        await controller.delete_profile(saved.profile_id)
        return stored

    monkeypatch.setattr(edit, "profile", _deleted_meanwhile)

    with pytest.raises(InvalidCommand, match=ERROR_MESSAGES[ErrorCode.UNKNOWN_PROFILE]):
        await controller.save_profile(edit.session_id, PARAMETRIC)

    assert controller.list_profiles(PLAYER_ID) == []
    assert not Path(controller.profiles.correction_path(saved.profile_id)).exists()


@pytest.mark.parametrize("enabled", [True, False])
async def test_deleting_a_profile_ends_its_edit_and_the_preview_that_plays(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
) -> None:
    """The deleted correction is not heard any more, and playback switches once for that."""
    session = await start_session(controller)
    await measure_to_result(session)
    saved = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    await controller.set_room_correction(PLAYER_ID, enabled)
    follow = AsyncMock()
    monkeypatch.setattr(mass.config, "follow_dsp_change", follow)
    player.state.playback_state = PlaybackState.PLAYING
    data = await controller.edit_profile(saved.profile_id)
    edit = controller.sessions[data.session_id]
    assert data.preview == PARAMETRIC
    follow.reset_mock()

    await controller.delete_profile(saved.profile_id)

    assert (edit.state, edit.error) == (SessionState.CANCELLED, ErrorCode.UNKNOWN_PROFILE)
    assert controller.sessions == {}
    assert PLAYER_ID not in mass.streams.audio._room_correction_previews
    assert controller.get_room_correction(PLAYER_ID).profile_id is None
    assert [made for made in follow.await_args_list if made.kwargs.get("plays_changed", True)] == [
        call(PLAYER_ID)
    ]
    assert not Path(edit.session_dir).exists()


@pytest.mark.parametrize("gone", ["deleted", "removed", "merged"])
async def test_edit_whose_profile_goes_while_it_opens_is_refused(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch, gone: str
) -> None:
    """A profile deleted, or whose player is gone, by the time it is designed opens no session."""
    session = await start_session(controller)
    await measure_to_result(session)
    saved = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    engine = cast("FakeEngine", controller.engine)
    load_room = FakeEngine.load_room
    loading = threading.Event()

    def _load_room(data: Any) -> Any:
        loading.set()
        return load_room(engine, data)

    monkeypatch.setattr(engine, "load_room", _load_room)
    async with controller.engine_lock:
        editing = asyncio.create_task(controller.edit_profile(saved.profile_id))
        await asyncio.to_thread(loading.wait)
        if gone == "deleted":
            await controller.delete_profile(saved.profile_id)
        elif gone == "removed":
            controller.remove_player_profiles(PLAYER_ID)
        else:
            controller.move_player_profiles(PLAYER_ID, "player-2")

    with pytest.raises(PlayerUnavailableError if gone == "merged" else InvalidCommand):
        await editing

    assert controller.sessions == {}
    assert not list(Path(controller._edits_dir()).iterdir())


async def test_edit_takes_commands_as_soon_as_clients_hear_of_it(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client that hears of the edit while its preview still starts can end it."""
    session = await start_session(controller)
    await measure_to_result(session)
    saved = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    switching, switched = asyncio.Event(), asyncio.Event()

    async def _slow_switch(*_args: Any, **_kwargs: Any) -> None:
        switching.set()
        await switched.wait()

    monkeypatch.setattr(mass.config, "follow_dsp_change", _slow_switch)
    player.state.playback_state = PlaybackState.PLAYING
    announced = next_event(mass, lambda data: data.profile_id == saved.profile_id)
    editing = asyncio.create_task(controller.edit_profile(saved.profile_id))
    data = await announced
    await switching.wait()

    assert controller.get_session(data.session_id).state == SessionState.RESULT
    ending = asyncio.create_task(controller.discard_session(data.session_id))
    await asyncio.sleep(0)
    switched.set()
    await asyncio.gather(editing, ending)

    assert controller.sessions == {}
    assert PLAYER_ID not in mass.streams.audio._room_correction_previews


@pytest.mark.parametrize(
    "error", [PlayerCommandFailed("no stream"), asyncio.CancelledError()], ids=["raised", "lost"]
)
async def test_edit_saved_while_playback_fails_to_follow_ends_its_session(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
) -> None:
    """A profile that is changed keeps its change, also when the player would not play it."""
    session = await start_session(controller)
    await measure_to_result(session)
    saved = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    edited = await controller.edit_profile(saved.profile_id)
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock(side_effect=error))

    with pytest.raises(PlayerCommandFailed):
        await controller.save_profile(edited.session_id, DETAILED)

    (profile,) = controller.list_profiles(PLAYER_ID)
    assert (profile.variant, list(controller.sessions)) == (DETAILED, [])


async def test_edit_that_waits_for_its_design_holds_up_no_other_player(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A design can take long, and only the player it is for waits for it."""
    add_second_player(mass, player, monkeypatch)
    session = await start_session(controller)
    await measure_to_result(session)
    engine = cast("FakeEngine", controller.engine)
    saved = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    loading = threading.Event()
    load_room = FakeEngine.load_room

    def _load_room(data: Any) -> Any:
        loading.set()
        return load_room(engine, data)

    monkeypatch.setattr(engine, "load_room", _load_room)
    await controller.engine_lock.acquire()
    editing = asyncio.create_task(controller.edit_profile(saved.profile_id))
    await asyncio.to_thread(loading.wait)

    other = await asyncio.wait_for(controller.start_session("player-2"), 1)
    controller.engine_lock.release()
    edited = await editing

    assert (other.player_id, edited.profile_id) == ("player-2", saved.profile_id)


async def test_failed_edit_stops_following_the_player(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An edit whose design fails leaves no listener behind on the player."""
    session = await start_session(controller)
    await measure_to_result(session)
    engine = controller.engine
    saved = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    monkeypatch.setattr(engine, "design_versions", MagicMock(side_effect=ValueError("broken")))

    with pytest.raises(ActionUnavailable, match=ERROR_MESSAGES[ErrorCode.NOT_ADJUSTABLE]):
        await controller.edit_profile(saved.profile_id)

    callbacks = [listener[0] for listener in mass._subscribers]
    assert not any(
        getattr(callback, "__name__", "") == "_on_player_event" for callback in callbacks
    )


@pytest.mark.parametrize(
    "room",
    [None, "not json", '{"format_version": 1, "channels": ["FL", "FR"], "engine": {}}'],
)
async def test_profile_without_a_usable_room_is_not_adjustable(
    controller: RoomCorrectionController, room: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    """A profile whose room.json is missing or unreadable plays on but cannot be changed."""
    session = await start_session(controller)
    await measure_to_result(session)
    saved = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    room_path = Path(controller.profiles.room_path(saved.profile_id))
    if room is None:
        room_path.unlink()
    else:
        room_path.write_text(room)

    with pytest.raises(ActionUnavailable, match=ERROR_MESSAGES[ErrorCode.NOT_ADJUSTABLE]):
        await controller.edit_profile(saved.profile_id)

    assert controller.list_profiles(PLAYER_ID) == [saved]
    assert (f"Cannot read {room_path}" in caplog.text) is (room is not None)


async def test_unsaved_result_refuses_an_edit_until_saved_or_discarded(
    controller: RoomCorrectionController,
) -> None:
    """Opening another result of the player would replace the unsaved one, so it is refused."""
    past = await start_session(controller)
    await measure_to_result(past)
    saved = await controller.save_profile(past.session_id, PARAMETRIC, "Sofa")
    unsaved = await start_session(controller)
    await measure_to_result(unsaved)

    with pytest.raises(InvalidCommand, match=ERROR_MESSAGES[ErrorCode.UNSAVED_RESULT]):
        await controller.edit_profile(saved.profile_id)


async def test_edit_is_refused_while_the_player_measures(
    controller: RoomCorrectionController,
) -> None:
    """Opening a profile of the player leaves the measurement that runs alone."""
    past = await start_session(controller)
    await measure_to_result(past)
    saved = await controller.save_profile(past.session_id, PARAMETRIC, "Sofa")
    capture = FakeCapture()
    measuring = await start_session(controller, capture)
    await measure_step(measuring)
    capture.block.clear()
    capture.recording.clear()
    measuring.measure()
    await capture.recording.wait()

    with pytest.raises(InvalidCommand, match=ERROR_MESSAGES[ErrorCode.INVALID_STATE]):
        await controller.edit_profile(saved.profile_id)
    capture.block.set()
    assert measuring._task is not None
    await asyncio.wait([measuring._task])
    await asyncio.wait(list(measuring._analyses))

    assert list(controller.sessions) == [measuring.session_id]
    assert measuring.spots[0].status == "ok"


@pytest.mark.parametrize("same_profile", [False, True])
async def test_opening_another_edit_ends_the_one_the_player_has(
    controller: RoomCorrectionController, same_profile: bool
) -> None:
    """A player has one edit at a time, and the changes of the first one are not kept."""
    saved = []
    for name in ("Sofa", "Couch"):
        session = await start_session(controller)
        await measure_to_result(session)
        saved.append(await controller.save_profile(session.session_id, PARAMETRIC, name))
    first = controller.sessions[(await controller.edit_profile(saved[0].profile_id)).session_id]
    await controller.design(first.session_id, sound=sound_setting(bass_db=-3.0))

    second = await controller.edit_profile(saved[0 if same_profile else 1].profile_id)

    assert (first.state, first.error) == (SessionState.CANCELLED, ErrorCode.REPLACED)
    assert list(controller.sessions) == [second.session_id]
    assert second.result is not None
    assert second.result.design.sound.bass_db == 0.0
    assert {profile.profile_id for profile in controller.list_profiles(PLAYER_ID)} == {
        profile.profile_id for profile in saved
    }


async def test_profile_stored_with_an_unknown_option_opens_with_the_others(
    controller: RoomCorrectionController,
) -> None:
    """An edit of a profile that names an option this version does not know keeps the others."""
    session = await start_session(controller)
    await measure_to_result(session)
    await controller.design(session.session_id, options={DIP_LIFT: True})
    saved = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    stored = controller.profiles.get(saved.profile_id)
    assert stored is not None
    stored.options["room_eq"] = True

    data = await controller.edit_profile(saved.profile_id)

    assert data.result is not None
    assert data.result.design.options[DIP_LIFT] is True


async def test_reference_profile_opens_as_neutral_without_a_trusted_mic(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An edit of a Reference profile whose targets cannot follow the speaker shows Neutral."""
    session = await start_session(controller)
    await measure_to_result(session)
    engine = controller.engine
    monkeypatch.setattr(engine, "follows_speaker", lambda *_args: True)
    await controller.design(session.session_id, sound_setting(preset="reference"))
    saved = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    monkeypatch.setattr(engine, "follows_speaker", lambda *_args: False)

    data = await controller.edit_profile(saved.profile_id)

    assert data.result is not None
    assert (saved.sound.preset, data.result.design.sound.preset) == ("reference", "neutral")


async def test_edited_taps_are_stored_under_another_file_than_the_ones_they_replace(
    controller: RoomCorrectionController,
) -> None:
    """A stream that plays an edited profile gets a stage that differs, so it loads the new taps."""
    session = await start_session(controller)
    await measure_to_result(session)
    saved = await controller.save_profile(session.session_id, DETAILED, "Sofa")
    first = controller.correction_stage(controller._get_profile(saved.profile_id))

    stages = []
    for _ in range(2):
        edit = await controller.edit_profile(saved.profile_id)
        await controller.save_profile(edit.session_id, DETAILED)
        stages.append(controller.correction_stage(controller._get_profile(saved.profile_id)))
    await controller.profiles.load()
    reloaded = controller.correction_stage(controller._get_profile(saved.profile_id))

    assert len({first.ir_path, stages[0].ir_path, stages[1].ir_path}) == 3
    # the taps before the last change stay for a stream that is about to open them
    assert [Path(stage.ir_path).is_file() for stage in (first, *stages)] == [False, True, True]
    assert reloaded == stages[1]


async def test_preview_sent_while_an_edit_save_switches_the_player_is_refused(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preview that comes in while a changed profile is switched to leaves the profile playing."""
    session = await start_session(controller)
    await measure_to_result(session)
    saved = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    data = await controller.edit_profile(saved.profile_id)
    edit = controller.sessions[data.session_id]
    await controller.preview(edit.session_id, DETAILED)
    switching = asyncio.Event()
    switched = asyncio.Event()

    async def _slow_switch(*_args: Any, **_kwargs: Any) -> None:
        if not switching.is_set():
            switching.set()
            await switched.wait()

    monkeypatch.setattr(mass.config, "follow_dsp_change", _slow_switch)
    saving = asyncio.create_task(controller.save_profile(edit.session_id, DETAILED))
    await switching.wait()
    try:
        late = await asyncio.gather(
            controller.preview(edit.session_id, PARAMETRIC), return_exceptions=True
        )
    finally:
        switched.set()
    await saving

    assert PLAYER_ID not in mass.streams.audio._room_correction_previews
    assert isinstance(late[0], InvalidCommand)
    assert edit.state == SessionState.APPLIED


async def test_idle_edit_closes_and_leaves_its_profile_as_it_was(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An edit nobody sends a command to ends with its preview, and its changes are lost."""
    # following the save for real would keep the DSP live for minutes after it
    follow = AsyncMock()
    monkeypatch.setattr(mass.config, "follow_dsp_change", follow)
    session = await start_session(controller)
    await measure_to_result(session)
    saved = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    folder = Path(controller.profiles.correction_path(saved.profile_id)).parent
    files = {path.name: path.read_bytes() for path in folder.iterdir()}
    data = await controller.edit_profile(saved.profile_id)
    edit = controller.sessions[data.session_id]
    await controller.design(edit.session_id, sound=sound_setting(bass_db=-3.0))
    await controller.preview(edit.session_id, DETAILED)
    previewing = PLAYER_ID in mass.streams.audio._room_correction_previews
    held = mass.streams.audio.is_dsp_live(PLAYER_ID)
    follow.reset_mock()
    # idle only once the preview plays, which can take longer than the idle time
    monkeypatch.setattr(controller_module, "IDLE_CLOSE_SECONDS", 0.01)
    closed = next_event(mass, lambda data: data.state == SessionState.CANCELLED)
    controller._arm_idle_close(edit.session_id)

    assert (await closed).error == ErrorCode.IDLE_CLOSED
    # the session is told as ended before its folder is deleted
    async with edit.lock:
        pass

    assert (previewing, held, Path(edit.session_dir).parent.name) == (True, True, "edits")
    assert controller.sessions == {}
    assert PLAYER_ID not in mass.streams.audio._room_correction_previews
    follow.assert_awaited_once()
    assert not mass.streams.audio.is_dsp_live(PLAYER_ID)
    assert not Path(edit.session_dir).exists()
    assert controller.list_profiles(PLAYER_ID) == [saved]
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == files
    playing = controller.playing_profile(PLAYER_ID)
    assert playing is not None
    assert playing.profile_id == saved.profile_id
