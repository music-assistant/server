"""Tests for stored room correction profiles on a running server."""

from __future__ import annotations

import asyncio
import io
import json
import re
import shutil
import threading
from dataclasses import replace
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
from music_assistant_models.dsp import (
    AudioChannel,
    DSPConfig,
    GainFilter,
    ParametricEQBand,
    ParametricEQBandType,
    SafetyLimiterFilter,
)
from music_assistant_models.enums import EventType
from music_assistant_models.errors import InsufficientPermissions, InvalidCommand, InvalidDataError
from music_assistant_models.room_correction import (
    RoomCorrectionErrorCode,
    RoomCorrectionProfile,
    RoomCorrectionSetting,
    RoomCorrectionVariant,
)

from music_assistant.constants import CONF_PLAYERS
from music_assistant.controllers.room_correction import controller as controller_module
from music_assistant.controllers.room_correction import profiles as profiles_module
from music_assistant.controllers.room_correction.constants import TRANSLATION_OWNER
from music_assistant.controllers.room_correction.models import (
    ProfileCorrection,
    ProfileDetails,
    ProfilePeq,
    StoredProfile,
)
from music_assistant.controllers.room_correction.profiles import ProfileStore
from music_assistant.controllers.streams.audio import LiveDspAnswer
from tests.common import as_user

if TYPE_CHECKING:
    from music_assistant_models.event import MassEvent

    from music_assistant.controllers.room_correction.controller import RoomCorrectionController
    from music_assistant.mass import MusicAssistant
    from tests.controllers.room_correction.common import PlayerDouble

PLAYER_ID = "player-1"
DETAILS = ProfileDetails(
    session_id="session-1",
    correction=ProfileCorrection(sample_rate=48000, channels=1, delay_samples=0),
    level_match_db=-1.0,
)


def _wav(taps: np.ndarray) -> bytes:
    """Return taps at 48 kHz as WAV file contents."""
    buffer = io.BytesIO()
    sf.write(buffer, taps, 48000, subtype="FLOAT", format="WAV")
    return buffer.getvalue()


def _identity_wav() -> bytes:
    """Return a one tap impulse response as WAV file contents."""
    return _wav(np.ones((1, 1), dtype=np.float32))


async def _add(
    mass: MusicAssistant, name: str = "Sofa", player_id: str = PLAYER_ID
) -> StoredProfile:
    """Store a profile of a player."""
    return await mass.room_correction.profiles.add(player_id, name, DETAILS, _identity_wav())


def _hold_profile_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[threading.Event, threading.Event]:
    """Hold the next write of a profile.json until released, telling when it has started."""
    started, release = threading.Event(), threading.Event()
    write_json = profiles_module.write_json

    def _write_held(path: str, data: dict[str, Any]) -> None:
        started.set()
        release.wait()
        write_json(path, data)

    monkeypatch.setattr(profiles_module, "write_json", _write_held)
    return started, release


def _broken_off_taps() -> bytes:
    """Return taps whose header reads but whose audio breaks off, as file contents."""
    buffer = io.BytesIO()
    noise = np.random.default_rng(0).standard_normal((48000, 1)).astype(np.float32) * 0.1
    sf.write(buffer, noise, 48000, format="FLAC")
    content = bytearray(buffer.getvalue())
    middle = len(content) // 2
    content[middle : middle + 200] = bytes(200)
    return bytes(content)


def _stored(content: bytes | None, **changes: Any) -> tuple[str | None, bytes | None]:
    """Return the profile.json and the correction.wav of a profile folder to load."""
    profile = {
        **DETAILS.to_dict(),
        "player_id": PLAYER_ID,
        "name": "Other",
        "created_at": 1.0,
    } | changes
    return json.dumps({key: value for key, value in profile.items() if value is not None}), content


@pytest.mark.parametrize(
    ("entry", "stored", "reason"),
    [
        ("0123456789abcdef", _stored(None), "correction.wav is missing"),
        ("0123456789abcdef", _stored(b""), "correction.wav is no readable audio"),
        ("0123456789abcdef", _stored(b"RIFF"), "correction.wav is no readable audio"),
        ("0123456789abcdef", _stored(_broken_off_taps()), "correction.wav is no readable audio"),
        (
            "0123456789abcdef",
            _stored(_wav(np.zeros((0, 1), dtype=np.float32))),
            "correction.wav holds no taps",
        ),
        (
            "0123456789abcdef",
            _stored(_wav(np.ones((1, 2), dtype=np.float32))),
            "correction.wav does not fit the format in profile.json",
        ),
        (
            "0123456789abcdef",
            _stored(_wav(np.full((4, 1), np.nan, dtype=np.float32))),
            "correction.wav holds taps that are no numbers",
        ),
        (
            "0123456789abcdef",
            _stored(_wav(np.zeros((4, 1), dtype=np.float32))),
            "correction.wav holds only silence",
        ),
        (
            "0123456789abcdef",
            _stored(_wav(np.ones((31 * 48000, 1), dtype=np.float32))),
            "correction.wav is longer than 20 s",
        ),
        (
            "0123456789abcdef",
            _stored(_identity_wav(), format_version=2),
            "profile.json has format version 2, newer than this server",
        ),
        ("0123456789abcdef", ("{", _identity_wav()), "profile.json is not valid JSON"),
        ("0123456789abcdef", (None, _identity_wav()), "profile.json cannot be read"),
        ("0123456789abcdef", _stored(_identity_wav(), session_id=None), "session_id"),
        ("notes", (None, None), "it is not the folder of a profile"),
    ],
    ids=[
        "no taps file",
        "empty taps file",
        "taps file cut in its header",
        "taps file that breaks off in its audio",
        "taps file without a frame",
        "taps of another format",
        "taps that are no numbers",
        "silent taps",
        "taps too long to play",
        "newer format version",
        "broken json",
        "no json",
        "no session id",
        "stray folder",
    ],
)
async def test_stored_profiles_are_found_again_and_what_cannot_play_is_skipped_with_its_reason(
    mass: MusicAssistant, entry: str, stored: tuple[str | None, bytes | None], reason: str
) -> None:
    """A restart finds every stored profile, and tells why it leaves an entry out."""
    profile = await _add(mass)
    store = mass.room_correction.profiles
    folder = Path(store.profiles_dir, entry)
    folder.mkdir()
    profile_json, correction = stored
    if profile_json is not None:
        (folder / "profile.json").write_text(profile_json)
    if correction is not None:
        (folder / "correction.wav").write_bytes(correction)

    reloaded = ProfileStore(store.profiles_dir)
    skipped = await reloaded.load()

    assert reloaded.player_profiles(PLAYER_ID) == [profile]
    assert list(skipped) == [entry]
    assert reason in skipped[entry]


async def test_a_profile_whose_reading_fails_in_another_way_is_skipped_with_its_reason(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unexpected error while reading one profile skips only that profile."""
    profile = await _add(mass)
    broken = await _add(mass, "Kitchen")
    read_profile = profiles_module._read_profile

    def _read_failing(folder: Path) -> StoredProfile:
        if folder.name == broken.profile_id:
            raise RuntimeError("numpy is missing")
        return read_profile(folder)

    monkeypatch.setattr(profiles_module, "_read_profile", _read_failing)
    reloaded = ProfileStore(mass.room_correction.profiles.profiles_dir)
    skipped = await reloaded.load()

    assert reloaded.player_profiles(PLAYER_ID) == [profile]
    assert list(skipped) == [broken.profile_id]
    assert "numpy is missing" in skipped[broken.profile_id]


async def test_room_correction_starts_without_profiles_when_their_folder_cannot_be_listed(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A profiles folder the server may not list is logged, and room correction still starts."""

    def _unlistable(profiles_dir: str) -> None:
        raise PermissionError(f"no access to {profiles_dir}")

    monkeypatch.setattr(profiles_module, "_read_profiles", _unlistable)
    controller = mass.room_correction
    await controller.close()

    await controller.setup(controller.config)

    assert controller.profiles.player_profiles(PLAYER_ID) == []
    assert "no access to" in caplog.text


async def test_a_stop_waits_only_so_long_for_a_profile_file_change(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A profile file change that hangs is logged, and the server stops without it."""
    await _add(mass)
    started, release = _hold_profile_writes(monkeypatch)
    monkeypatch.setattr(controller_module, "SHUTDOWN_FILES_TIMEOUT", 0.1)
    mass.players._merge_player_config("player-new", PLAYER_ID, set())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        await asyncio.wait_for(mass.room_correction.close(), 5)
    finally:
        release.set()

    assert "1 room correction profile file changes" in caplog.text


async def test_a_second_profile_of_the_same_name_gets_the_date(mass: MusicAssistant) -> None:
    """Two profiles of one player never share a name, other players may use it."""
    first = await _add(mass)
    second = await _add(mass)
    other = await _add(mass, player_id="player-2")

    assert first.name == other.name == "Sofa"
    assert re.fullmatch(r"Sofa \(\d{4}-\d{2}-\d{2}\)", second.name)


async def test_removing_a_player_deletes_its_profiles(mass: MusicAssistant) -> None:
    """The profiles of a removed player go with its config, those of others stay."""
    removed = await _add(mass)
    kept = await _add(mass, player_id="player-2")
    folder = Path(mass.room_correction.profiles.correction_path(removed.profile_id)).parent

    mass.config.set(f"{CONF_PLAYERS}/{PLAYER_ID}", {"player_id": PLAYER_ID, "values": {}})
    await mass.players.remove(PLAYER_ID)
    await mass.room_correction.close()

    assert mass.room_correction.profiles.get(removed.profile_id) is None
    assert mass.room_correction.profiles.get(kept.profile_id) == kept
    assert not folder.exists()


async def test_a_merged_player_hands_over_its_profiles(mass: MusicAssistant) -> None:
    """A player merged into another one hands it its profiles and setting, on disk by the stop."""
    profile = await _add(mass)
    await mass.room_correction.set_room_correction(PLAYER_ID, True, profile.profile_id)
    store = mass.room_correction.profiles

    mass.players._merge_player_config("player-new", PLAYER_ID, set())
    await mass.room_correction.close()

    assert [item.profile_id for item in store.player_profiles("player-new")] == [profile.profile_id]
    assert _owner_on_disk(store, profile.profile_id) == "player-new"
    assert mass.room_correction.get_room_correction("player-new").enabled
    assert mass.config.get(f"room_correction/{PLAYER_ID}") is None


async def test_a_player_switches_between_its_own_profiles(mass: MusicAssistant) -> None:
    """Room correction plays the chosen profile of the player, switching off keeps the choice."""
    controller = mass.room_correction
    first = await _add(mass)
    second = await _add(mass, name="Couch")
    foreign = await _add(mass, player_id="player-2")

    await controller.set_room_correction(PLAYER_ID, True, first.profile_id)
    await controller.set_room_correction(PLAYER_ID, True, second.profile_id)
    setting = await controller.set_room_correction(PLAYER_ID, False)
    with pytest.raises(InvalidCommand):
        await controller.set_room_correction(PLAYER_ID, True, foreign.profile_id)
    renamed = await controller.rename_profile(first.profile_id, " Sofa left ")

    assert setting == RoomCorrectionSetting(
        player_id=PLAYER_ID, enabled=False, profile_id=second.profile_id
    )
    assert controller.get_room_correction(PLAYER_ID) == setting
    assert mass.config.get_player_dsp_config(PLAYER_ID) == DSPConfig(
        enabled=False, filters=[GainFilter(enabled=True), SafetyLimiterFilter(enabled=True)]
    )
    assert controller.list_profiles(PLAYER_ID) == [
        RoomCorrectionProfile.from_dict({**second.to_dict(), "options": {"virtual_bass": False}}),
        renamed,
    ]
    assert renamed.name == "Sofa left"


async def test_a_user_limited_to_other_players_cannot_reach_the_profiles(
    mass: MusicAssistant,
) -> None:
    """The commands refuse a player the user may not use, playback still reads its profile."""
    controller = mass.room_correction
    profile = await _add(mass)
    await controller.set_room_correction(PLAYER_ID, True, profile.profile_id)

    with as_user(["player-2"]):
        with pytest.raises(InsufficientPermissions):
            controller.list_profiles(PLAYER_ID)
        with pytest.raises(InsufficientPermissions):
            controller.get_room_correction(PLAYER_ID)
        with pytest.raises(InsufficientPermissions):
            await controller.set_room_correction(PLAYER_ID, False)
        with pytest.raises(InsufficientPermissions):
            await controller.rename_profile(profile.profile_id, "Desk")
        with pytest.raises(InsufficientPermissions):
            await controller.delete_profile(profile.profile_id)
        playing = controller.playing_profile(PLAYER_ID)
    with as_user([PLAYER_ID]):
        listed = controller.list_profiles(PLAYER_ID)

    assert playing is not None
    assert playing.profile_id == profile.profile_id
    assert [item.profile_id for item in listed] == [profile.profile_id]
    assert controller.get_room_correction(PLAYER_ID).enabled


def _dsp_events(mass: MusicAssistant) -> list[tuple[EventType, Any]]:
    """Collect the DSP events of the player with their data."""
    events: list[tuple[EventType, Any]] = []
    mass.subscribe(
        lambda event: events.append((event.event, event.data)),
        (EventType.PLAYER_DSP_CONFIG_UPDATED, EventType.PLAYER_DSP_APPLIED),
        PLAYER_ID,
    )
    return events


async def test_a_profile_switched_on_is_applied_as_a_dsp_save(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The streams of the player hand over, and the clients are told when that is heard."""
    profile = await _add(mass)
    player = MagicMock(player_id=PLAYER_ID)
    player.resolve_output_protocol.return_value = None
    monkeypatch.setattr(mass.players, "get_player", lambda _player_id: player)
    monkeypatch.setattr(mass.players, "get_active_queue", lambda _player: None)
    monkeypatch.setattr(mass.loop, "time", lambda: 1000.0)
    handed_over: list[str] = []

    async def _stream_takes_it(dsp_config_id: str, _heard_late: bool) -> LiveDspAnswer:
        handed_over.append(dsp_config_id)
        return LiveDspAnswer(True, 1002.5)

    mass.streams.audio.add_live_dsp_handler(_stream_takes_it)
    events = _dsp_events(mass)

    await mass.room_correction.set_room_correction(PLAYER_ID, True, profile.profile_id)
    for _ in range(3):
        await asyncio.sleep(0)

    assert handed_over == [PLAYER_ID]
    assert events == [
        (EventType.PLAYER_DSP_CONFIG_UPDATED, mass.config.get_player_dsp_config(PLAYER_ID)),
        (EventType.PLAYER_DSP_APPLIED, 2.5),
    ]
    assert mass.streams.audio.is_dsp_live(PLAYER_ID)


async def test_a_setting_that_changes_nothing_that_plays_is_told_as_applied_at_once(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A profile chosen while room correction is off reaches no stream, the clients hear of it."""
    profile = await _add(mass)
    follow = AsyncMock()
    monkeypatch.setattr(mass.players, "on_player_dsp_change", follow)
    events = _dsp_events(mass)

    await mass.room_correction.set_room_correction(PLAYER_ID, False, profile.profile_id)
    await asyncio.sleep(0)

    assert events == [
        (EventType.PLAYER_DSP_CONFIG_UPDATED, mass.config.get_player_dsp_config(PLAYER_ID)),
        (EventType.PLAYER_DSP_APPLIED, 0.0),
    ]
    follow.assert_not_awaited()
    assert mass.streams.audio.is_dsp_live(PLAYER_ID)


async def test_deleting_the_active_profile_clears_it_from_the_player(
    mass: MusicAssistant,
) -> None:
    """A deleted profile switches its player's room correction off and is gone after a restart."""
    controller = mass.room_correction
    profile = await _add(mass)
    await controller.set_room_correction(PLAYER_ID, True, profile.profile_id)

    await controller.delete_profile(profile.profile_id)

    assert controller.get_room_correction(PLAYER_ID) == RoomCorrectionSetting(player_id=PLAYER_ID)
    reloaded = ProfileStore(controller.profiles.profiles_dir)
    await reloaded.load()
    assert controller.list_profiles(PLAYER_ID) == []
    assert reloaded.player_profiles(PLAYER_ID) == []


async def test_a_setting_repeated_while_playback_follows_the_first_one_keeps_its_applied_event(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second set that plays nothing new sends no event, the first one tells when it is heard."""
    profile = await _add(mass)
    monkeypatch.setattr(mass.loop, "time", lambda: 1000.0)
    following, heard = asyncio.Event(), asyncio.Event()

    async def _heard_later(_player_id: str) -> asyncio.Future[float]:
        following.set()
        await heard.wait()
        told: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        told.set_result(1002.5)
        return told

    monkeypatch.setattr(mass.players, "on_player_dsp_change", _heard_later)
    events = _dsp_events(mass)

    first = asyncio.create_task(
        mass.room_correction.set_room_correction(PLAYER_ID, True, profile.profile_id)
    )
    await following.wait()
    await mass.room_correction.set_room_correction(PLAYER_ID, True, profile.profile_id)
    await asyncio.sleep(0)
    pending = [event for event, _ in events]
    heard.set()
    await first
    for _ in range(3):
        await asyncio.sleep(0)

    assert pending == [EventType.PLAYER_DSP_CONFIG_UPDATED]
    assert events[1:] == [(EventType.PLAYER_DSP_APPLIED, 2.5)]


async def test_a_profile_cannot_be_chosen_again_while_it_is_deleted(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A set that comes in while the playing profile is deleted is refused, the setting stays off."""
    controller = mass.room_correction
    profile = await _add(mass)
    await controller.set_room_correction(PLAYER_ID, True, profile.profile_id)
    following, release = asyncio.Event(), asyncio.Event()

    async def _follow_later(_player_id: str, **_kwargs: Any) -> None:
        following.set()
        await release.wait()

    monkeypatch.setattr(mass.config, "follow_dsp_change", _follow_later)

    deleting = asyncio.create_task(controller.delete_profile(profile.profile_id))
    await following.wait()
    with pytest.raises(InvalidCommand):
        await controller.set_room_correction(PLAYER_ID, True, profile.profile_id)
    release.set()
    await deleting

    assert mass.config.get(f"room_correction/{PLAYER_ID}/setting") == {
        "enabled": False,
        "profile_id": None,
    }


async def test_a_profile_is_deleted_also_when_playback_fails_to_follow(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A playing profile whose switching off fails is still gone, also after a restart."""
    controller = mass.room_correction
    profile = await _add(mass)
    await controller.set_room_correction(PLAYER_ID, True, profile.profile_id)
    monkeypatch.setattr(
        mass.config, "follow_dsp_change", AsyncMock(side_effect=RuntimeError("no playback"))
    )

    with pytest.raises(RuntimeError):
        await controller.delete_profile(profile.profile_id)

    reloaded = ProfileStore(controller.profiles.profiles_dir)
    await reloaded.load()
    assert reloaded.player_profiles(PLAYER_ID) == []


async def test_profile_files_that_cannot_be_deleted_are_logged(
    mass: MusicAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A folder that stays is logged and does not stop the others, one already gone is fine."""
    controller = mass.room_correction
    stuck, gone, deleted = [await _add(mass, name) for name in ("Sofa", "Couch", "Desk")]
    folders = {
        profile.profile_id: Path(controller.profiles.correction_path(profile.profile_id)).parent
        for profile in (stuck, gone, deleted)
    }
    # a link is refused by every user, also by one that may delete anything
    target = folders[stuck.profile_id].rename(folders[stuck.profile_id].with_name("elsewhere"))
    folders[stuck.profile_id].symlink_to(target)
    shutil.rmtree(folders[gone.profile_id])

    controller.remove_player_profiles(PLAYER_ID)
    await controller.close()

    assert not folders[deleted.profile_id].exists()
    errors = [record.getMessage() for record in caplog.records if record.levelname == "ERROR"]
    assert len(errors) == 1
    assert stuck.profile_id in errors[0]


async def test_a_failed_deletion_does_not_hide_that_playback_failed_to_follow(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The command fails with the error of playback, the folder that stays is logged."""
    controller = mass.room_correction
    profile = await _add(mass)
    await controller.set_room_correction(PLAYER_ID, True, profile.profile_id)
    monkeypatch.setattr(
        mass.config, "follow_dsp_change", AsyncMock(side_effect=RuntimeError("no playback"))
    )
    folder = Path(controller.profiles.correction_path(profile.profile_id)).parent
    folder.symlink_to(folder.rename(folder.with_name("elsewhere")))

    with pytest.raises(RuntimeError, match="no playback"):
        await controller.delete_profile(profile.profile_id)

    assert f"Could not delete the files of room correction profile {profile.profile_id}" in (
        caplog.text
    )


async def test_a_setting_that_names_a_profile_that_is_not_stored_counts_as_off(
    mass: MusicAssistant,
) -> None:
    """A player whose chosen profile is gone plays no room correction and reports none."""
    mass.config.set(
        f"room_correction/{PLAYER_ID}/setting", {"enabled": True, "profile_id": "0123456789abcdef"}
    )

    assert mass.room_correction.get_room_correction(PLAYER_ID) == RoomCorrectionSetting(
        player_id=PLAYER_ID
    )
    assert mass.room_correction.playing_profile(PLAYER_ID) is None


async def test_the_setting_says_when_the_output_of_its_player_plays_no_correction(
    mass: MusicAssistant, controller: RoomCorrectionController, player: PlayerDouble
) -> None:
    """While its player's own stream plays 5.1 or 7.1 a setting says so, and keeps its profile."""
    profile = await _add(mass)
    mass.config.set(
        f"room_correction/{PLAYER_ID}/setting", {"enabled": True, "profile_id": profile.profile_id}
    )
    stereo = controller.get_room_correction(PLAYER_ID)
    sent: asyncio.Future[RoomCorrectionSetting] = asyncio.get_running_loop().create_future()

    def _on_setting(event: MassEvent) -> None:
        if not sent.done():
            sent.set_result(event.data)

    mass.subscribe(_on_setting, EventType.ROOM_CORRECTION_SETTING_UPDATED, PLAYER_ID)

    player.fresh_start_protocol = SimpleNamespace(layout_channel_count=lambda: 6)
    mass.signal_event(EventType.PLAYER_CONFIG_UPDATED, object_id=PLAYER_ID)
    async with asyncio.timeout(1):
        await sent

    wide = replace(stereo, unavailable_reason=RoomCorrectionErrorCode.MULTI_CHANNEL_OUTPUT)
    assert stereo == RoomCorrectionSetting(
        player_id=PLAYER_ID, enabled=True, profile_id=profile.profile_id
    )
    assert controller.get_room_correction(PLAYER_ID) == wide
    assert sent.result() == wide
    selected = controller.selected_profile(PLAYER_ID)
    assert selected is not None
    assert selected.profile_id == profile.profile_id


async def test_a_kept_player_that_chose_no_profile_plays_the_correction_of_the_merged_one(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The setting of a merged player follows its profiles, playback and the clients follow it."""
    profile = await _add(mass)
    await mass.room_correction.set_room_correction(PLAYER_ID, True, profile.profile_id)
    mass.config.set("room_correction/player-new/setting", {"enabled": False, "profile_id": None})
    follow = AsyncMock()
    monkeypatch.setattr(mass.config, "follow_dsp_change", follow)
    settings: list[RoomCorrectionSetting] = []
    mass.subscribe(
        lambda event: settings.append(event.data),
        EventType.ROOM_CORRECTION_SETTING_UPDATED,
        "player-new",
    )

    mass.players._merge_player_config("player-new", PLAYER_ID, set())
    await mass.room_correction.close()

    moved = RoomCorrectionSetting(
        player_id="player-new", enabled=True, profile_id=profile.profile_id
    )
    assert mass.room_correction.get_room_correction("player-new") == moved
    assert settings == [moved]
    follow.assert_awaited_once_with("player-new")


async def test_rename_to_a_blank_name_is_refused_with_a_translated_message(
    mass: MusicAssistant,
) -> None:
    """The refusal names a text of the strings file and leaves the profile its name."""
    controller = mass.room_correction
    profile = await _add(mass)
    strings = json.loads(Path(controller_module.__file__).with_name("strings.json").read_text())

    with pytest.raises(InvalidDataError) as refused:
        await controller.rename_profile(profile.profile_id, "  ")

    assert refused.value.translation_owner == TRANSLATION_OWNER
    assert strings["errors"][refused.value.translation_key] == str(refused.value)
    assert [item.name for item in controller.list_profiles(PLAYER_ID)] == [profile.name]


async def test_a_rename_during_a_merge_keeps_the_player_the_profile_moved_to(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A profile renamed while its player is merged ends with the new name at the kept player."""
    store = mass.room_correction.profiles
    profile = await _add(mass)
    started, release = _hold_profile_writes(monkeypatch)

    renaming = asyncio.create_task(store.rename(profile.profile_id, "Couch"))
    await asyncio.to_thread(started.wait)
    mass.room_correction.move_player_profiles(PLAYER_ID, "player-new")
    release.set()
    renamed = await renaming
    await mass.room_correction.close()

    assert (renamed.player_id, renamed.name) == ("player-new", "Couch")
    reloaded = ProfileStore(store.profiles_dir)
    await reloaded.load()
    assert reloaded.get(profile.profile_id) == renamed


async def test_a_profile_deleted_while_it_is_renamed_leaves_no_folder(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delete waits for the rename that writes the profile, then removes its folder."""
    store = mass.room_correction.profiles
    profile = await _add(mass)
    folder = Path(store.correction_path(profile.profile_id)).parent
    started, release = _hold_profile_writes(monkeypatch)

    renaming = asyncio.create_task(store.rename(profile.profile_id, "Couch"))
    await asyncio.to_thread(started.wait)
    deleting = asyncio.create_task(mass.room_correction.delete_profile(profile.profile_id))
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(KeyError):
        await renaming
    await deleting

    assert not folder.exists()


async def test_renaming_the_profile_that_plays_renames_it_in_the_playback_details(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a rename of the chosen profile reaches the playback details of the player."""
    chosen = await _add(mass)
    other = await _add(mass, name="Couch")
    await mass.room_correction.set_room_correction(PLAYER_ID, True, chosen.profile_id)
    update = MagicMock()
    monkeypatch.setattr(mass.streams.audio_processing, "update_player_room_correction_name", update)

    await mass.room_correction.rename_profile(other.profile_id, "Desk")
    await mass.room_correction.rename_profile(chosen.profile_id, "Sofa left")

    update.assert_called_once_with(PLAYER_ID, "Sofa left")


PEQ = ProfilePeq(
    bands=[
        ParametricEQBand(
            channel=AudioChannel.ALL,
            type=ParametricEQBandType.LOW_SHELF,
            frequency=105.0,
            q=0.7,
            gain=3.0,
        ),
        ParametricEQBand(
            channel=AudioChannel.FR,
            type=ParametricEQBandType.PEAK,
            frequency=129.5,
            q=23.7,
            gain=-12.0,
        ),
    ],
    preamp_db=-3.5,
    channel_gain_db={"FL": -1.25, "FR": 0.0},
)


async def test_profile_files_download_with_the_bands_as_equalizer_apo_reads_them(
    mass: MusicAssistant,
) -> None:
    """Every profile serves its taps to a user who may use its player, only a PEQ one its bands."""
    peq_profile = await mass.room_correction.profiles.add(
        PLAYER_ID,
        "Sofa",
        replace(DETAILS, variant=RoomCorrectionVariant.PARAMETRIC, peq=PEQ),
        _identity_wav(),
    )
    # a float WAV carries the second it was written in, so the stored one is compared
    stored_taps = _identity_wav()
    detailed_profile = await mass.room_correction.profiles.add(
        PLAYER_ID, "Desk", replace(DETAILS, variant=RoomCorrectionVariant.DETAILED), stored_taps
    )
    true_stereo_profile = await mass.room_correction.profiles.add(
        PLAYER_ID,
        "Couch",
        replace(
            DETAILS,
            variant=RoomCorrectionVariant.PARAMETRIC,
            peq=PEQ,
            correction=replace(DETAILS.correction, channels=4),
        ),
        _wav(np.ones((1, 4), dtype=np.float32)),
    )
    user = await mass.webserver.auth.create_user(username="listener", role=UserRole.USER)
    token = await mass.webserver.auth.create_token(user, "Test", is_long_lived=False)
    limited_user = await mass.webserver.auth.create_user(
        username="guest", role=UserRole.USER, player_filter=["player-2"]
    )
    limited_token = await mass.webserver.auth.create_token(
        limited_user, "Test", is_long_lived=False
    )
    app = web.Application()
    app["mass"] = mass
    app.router.add_get(
        "/room_correction/profiles/{profile_id}/{name}",
        mass.room_correction._serve_profile_file,
    )

    headers = {"Authorization": f"Bearer {token}"}
    async with TestClient(TestServer(app)) as client:
        taps = await client.get(
            f"/room_correction/profiles/{detailed_profile.profile_id}/correction.wav",
            headers=headers,
        )
        apo = await client.get(
            f"/room_correction/profiles/{peq_profile.profile_id}/equalizer_apo.txt",
            headers=headers,
        )
        no_apo = await client.get(
            f"/room_correction/profiles/{detailed_profile.profile_id}/equalizer_apo.txt",
            headers=headers,
        )
        true_stereo_apo = await client.get(
            f"/room_correction/profiles/{true_stereo_profile.profile_id}/equalizer_apo.txt",
            headers=headers,
        )
        anonymous = await client.get(
            f"/room_correction/profiles/{detailed_profile.profile_id}/correction.wav"
        )
        other_player = await client.get(
            f"/room_correction/profiles/{detailed_profile.profile_id}/correction.wav",
            headers={"Authorization": f"Bearer {limited_token}"},
        )
        assert (taps.status, await taps.read()) == (200, stored_taps)
        assert taps.headers["Content-Disposition"] == 'attachment; filename="Desk.wav"'
        assert await apo.text() == (
            "Preamp: -3.50 dB\n"
            "Filter 1: ON LSC Fc 105.00 Hz Gain 3.00 dB Q 0.700\n"
            "Channel: L\n"
            "Preamp: -1.25 dB\n"
            "Channel: R\n"
            "Filter 2: ON PK Fc 129.50 Hz Gain -12.00 dB Q 23.700\n"
        )
        assert (no_apo.status, true_stereo_apo.status, anonymous.status) == (404, 404, 401)
        assert other_player.status == 403
    listed = {
        profile.name: profile.equalizer_apo
        for profile in mass.room_correction.list_profiles(PLAYER_ID)
    }
    assert listed == {"Sofa": True, "Desk": False, "Couch": False}


async def test_profile_that_cannot_be_written_leaves_no_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A save on a full disk fails and leaves nothing for the next start to skip."""
    store = ProfileStore(str(tmp_path))
    monkeypatch.setattr(profiles_module, "json_dumps", MagicMock(side_effect=OSError("disk full")))

    with pytest.raises(OSError, match="disk full"):
        await store.add(PLAYER_ID, "Sofa", DETAILS, _identity_wav())

    assert list(tmp_path.iterdir()) == []
    assert store.player_profiles(PLAYER_ID) == []


def _owner_on_disk(store: ProfileStore, profile_id: str) -> str:
    """Return the player a profile belongs to in its stored profile.json."""
    path = Path(store.correction_path(profile_id)).with_name("profile.json")
    return str(json.loads(path.read_text())["player_id"])
