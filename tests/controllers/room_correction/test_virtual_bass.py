"""Tests for the virtual bass of a room correction, on speakers that play little low bass."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import pytest
from music_assistant_models.enums import ChannelLayout, EventType, PlaybackState
from music_assistant_models.room_correction import RoomCorrectionProfile, RoomCorrectionVariant
from music_assistant_models.room_correction import RoomCorrectionSession as SessionModel

from music_assistant.controllers.room_correction import blind_session as blind_session_module
from music_assistant.controllers.room_correction.profiles import equalizer_apo
from music_assistant.controllers.streams.audio import LiveDspAnswer
from music_assistant.helpers.dsp import RoomCorrectionPreview, RoomCorrectionStage, VirtualBass
from music_assistant.helpers.json import json_dumps, json_loads
from music_assistant.helpers.room_correction.target import TARGET_PRESETS, TargetCurve
from tests.controllers.room_correction.common import (
    BASS_TIMING,
    DETAILED,
    DIP_LIFT,
    OFF,
    PARAMETRIC,
    PLAYER_ID,
    VIRTUAL_BASS,
    FakeEngine,
    PlayerDouble,
    correction_taps,
    measure_to_result,
    start_session,
)

if TYPE_CHECKING:
    from music_assistant.controllers.room_correction.controller import RoomCorrectionController
    from music_assistant.controllers.room_correction.session import RoomCorrectionSession
    from music_assistant.mass import MusicAssistant


@pytest.fixture(autouse=True)
def follow_dsp_change(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Let playback follow every change at once."""
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock())


async def _measured(
    controller: RoomCorrectionController, bass_limit: float = 120.0
) -> RoomCorrectionSession:
    """Return a session at the result of speakers that play down to `bass_limit`."""
    cast("FakeEngine", controller.engine).bass_limit = bass_limit
    session = await start_session(controller)
    await measure_to_result(session)
    return session


def _stage(controller: RoomCorrectionController) -> RoomCorrectionStage:
    """Return the correction the player plays."""
    profile = controller.playing_profile(PLAYER_ID)
    assert profile is not None
    return controller.correction_stage(profile)


async def _save_as_before_virtual_bass(
    controller: RoomCorrectionController, session: RoomCorrectionSession
) -> RoomCorrectionProfile:
    """Save a result, with its profile.json as a server without virtual bass wrote it."""
    saved = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    path = Path(controller.profiles._profile_path(saved.profile_id))
    stored = json_loads(path.read_text())
    del stored["options"][VIRTUAL_BASS], stored["virtual_bass_cutoff_hz"]
    path.write_text(json_dumps(stored))
    assert await controller.profiles.load() == {}
    return next(p for p in controller.list_profiles(PLAYER_ID) if p.profile_id == saved.profile_id)


@pytest.mark.parametrize(
    ("bass_limit", "cutoff"),
    [(25.0, None), (79.9, None), (80.0, 80.0), (126.24, 126.2), (510.0, 250.0)],
)
async def test_virtual_bass_starts_on_for_speakers_without_low_bass_only(
    controller: RoomCorrectionController, bass_limit: float, cutoff: float | None
) -> None:
    """Speakers that end at 80 Hz or higher are offered virtual bass and start with it."""
    session = await _measured(controller, bass_limit)
    # as a client on the released models reads it
    result = SessionModel.from_dict(json_loads(json_dumps(session.snapshot().to_dict()))).result
    await controller.preview(session.session_id, PARAMETRIC)
    preview = session.mass.streams.audio._room_correction_previews[PLAYER_ID]
    await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")

    assert result is not None
    assert result.default_options[VIRTUAL_BASS] is (cutoff is not None)
    assert result.design.options == result.default_options
    assert (VIRTUAL_BASS in result.available_options) is (cutoff is not None)
    virtual_bass = None if cutoff is None else VirtualBass(cutoff)
    assert preview.stage is not None
    assert (preview.stage.virtual_bass, _stage(controller).virtual_bass) == (
        virtual_bass,
        virtual_bass,
    )


async def test_switching_virtual_bass_keeps_the_correction_and_its_level(
    controller: RoomCorrectionController, overrides: list[Any]
) -> None:
    """Virtual bass goes on and off at once in every version, none is designed again."""
    session = await _measured(controller)
    await controller.preview(session.session_id, DETAILED)
    on = overrides[-1]
    engine = cast("FakeEngine", controller.engine)
    engine.designed.clear()

    off_data = await controller.design(session.session_id, options={VIRTUAL_BASS: False})
    off = overrides[-1]
    await controller.preview(session.session_id, BASS_TIMING)
    await controller.design(session.session_id, options={VIRTUAL_BASS: True})

    assert (on.stage.virtual_bass, off.stage.virtual_bass) == (VirtualBass(120.0), None)
    assert overrides[-1].stage.virtual_bass == VirtualBass(120.0)
    assert on.gain_db == off.gain_db
    assert off_data.result is not None
    assert off_data.result.design.options[VIRTUAL_BASS] is False
    assert set(off_data.result.quieter_db) == {
        variant.value for variant in RoomCorrectionVariant if variant != "unknown"
    }
    # only the other presets are designed ahead for the version that was picked meanwhile
    assert TargetCurve() not in [target for _, target, _ in engine.designed]


async def test_the_version_without_correction_never_plays_virtual_bass(
    controller: RoomCorrectionController, overrides: list[Any]
) -> None:
    """Off is the plain sound of the speakers, in a preview and saved."""
    session = await _measured(controller)

    await controller.preview(session.session_id, OFF)
    preview = overrides[-1]
    saved = await controller.save_profile(session.session_id, OFF, "Plain")

    assert preview == RoomCorrectionPreview(None, preview.gain_db, stereo_only=True)
    assert _stage(controller).virtual_bass is None
    assert saved.options[VIRTUAL_BASS] is False


async def test_a_correction_saved_before_virtual_bass_plays_as_it_did(
    controller: RoomCorrectionController,
) -> None:
    """A profile without the option plays none, whatever the speakers."""
    session = await _measured(controller)

    await _save_as_before_virtual_bass(controller, session)

    assert _stage(controller).virtual_bass is None


async def test_changing_a_correction_saved_before_virtual_bass_leaves_it_off(
    controller: RoomCorrectionController, overrides: list[Any]
) -> None:
    """It opens without virtual bass, and plays none in its previews and once saved again."""
    session = await _measured(controller)
    saved = await _save_as_before_virtual_bass(controller, session)
    before = _stage(controller), correction_taps(controller, saved)

    data = await controller.edit_profile(saved.profile_id)
    await controller.preview(data.session_id, PARAMETRIC)
    preview = overrides[-1]
    await controller.save_profile(data.session_id, PARAMETRIC)

    assert data.result is not None
    assert data.result.design.options[VIRTUAL_BASS] is False
    assert VIRTUAL_BASS in data.result.available_options
    assert preview.stage.virtual_bass is None
    after = _stage(controller)
    assert (after.virtual_bass, after.gain_db) == (None, before[0].gain_db)
    assert (correction_taps(controller, saved) == before[1]).all()


async def test_a_reset_to_the_defaults_brings_virtual_bass_to_an_older_correction(
    controller: RoomCorrectionController,
) -> None:
    """The defaults of an older correction are those a new measurement of the speakers gets."""
    session = await _measured(controller)
    saved = await _save_as_before_virtual_bass(controller, session)

    data = await controller.edit_profile(saved.profile_id)
    assert data.result is not None
    await controller.design(data.session_id, options=data.result.default_options)
    updated = await controller.save_profile(data.session_id, PARAMETRIC)

    assert updated.options[VIRTUAL_BASS] is True
    assert _stage(controller).virtual_bass == VirtualBass(120.0)


@pytest.mark.parametrize("cutoff", [None, "120", True, 0, 79, 251, float("nan"), [120.0], {}])
async def test_a_stored_cutoff_that_is_none_plays_no_virtual_bass(
    controller: RoomCorrectionController, cutoff: Any
) -> None:
    """A damaged value costs the virtual bass, not the correction."""
    session = await _measured(controller)
    saved = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    path = Path(controller.profiles._profile_path(saved.profile_id))
    stored = json_loads(path.read_text())
    path.write_text(json_dumps({**stored, "virtual_bass_cutoff_hz": cutoff}))

    assert await controller.profiles.load() == {}

    assert _stage(controller).virtual_bass is None
    # nor does it say that it plays any, listed or opened
    assert controller.list_profiles(PLAYER_ID)[0].options[VIRTUAL_BASS] is False
    data = await controller.edit_profile(saved.profile_id)
    assert data.result is not None
    assert data.result.design.options[VIRTUAL_BASS] is False


async def test_virtual_bass_survives_a_restart(controller: RoomCorrectionController) -> None:
    """A saved correction reads back with its cutoff, and its bands export without it."""
    session = await _measured(controller, 510.0)
    await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    before = _stage(controller)

    await controller.profiles.load()

    assert _stage(controller) == before
    assert before.virtual_bass == VirtualBass(250.0)
    profile = controller.playing_profile(PLAYER_ID)
    assert profile is not None
    exported = equalizer_apo(profile)
    assert exported is not None
    assert len(exported.splitlines()) == 2


async def test_a_blind_comparison_tells_a_version_with_virtual_bass_from_the_same_without(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    overrides: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One version is compared with and without virtual bass, both at the same level."""

    async def _follow(player_id: str, **_kwargs: Any) -> None:
        mass.signal_event(EventType.PLAYER_DSP_APPLIED, object_id=player_id, data=0.0)

    async def _takes_it(_dsp_config_id: str, _heard_late: bool) -> LiveDspAnswer:
        return LiveDspAnswer(taken=True)

    monkeypatch.setattr(mass.config, "follow_dsp_change", _follow)
    monkeypatch.setattr(blind_session_module, "BLIND_MIN_LISTEN_SECONDS", 0.0)
    session = await _measured(controller)
    mass.streams.audio.add_live_dsp_handler(_takes_it, lambda _dsp_config_id: True)
    player = mass.players.get_player(PLAYER_ID)
    assert player is not None
    player.state.playback_state = PlaybackState.PLAYING
    sounds = [{"variant": "parametric", "options": {VIRTUAL_BASS: on}} for on in (True, False)]

    await controller.start_blind(session.session_id, sounds)
    played = []
    for label in ("1", "2"):
        await controller.play_blind(session.session_id, label)
        played.append(overrides[-1])

    assert {preview.stage.virtual_bass is None for preview in played} == {True, False}
    assert played[0].gain_db == played[1].gain_db


async def test_virtual_bass_of_one_preview_leaves_the_result_alone(
    controller: RoomCorrectionController, overrides: list[Any]
) -> None:
    """An override plays for its preview, next to the options of the result."""
    session = await _measured(controller)
    await controller.design(session.session_id, options={DIP_LIFT: True})

    data = await controller.preview(session.session_id, PARAMETRIC, {VIRTUAL_BASS: False})

    assert overrides[-1].stage.virtual_bass is None
    assert data.result is not None
    assert (data.result.design.options[VIRTUAL_BASS], data.result.design.options[DIP_LIFT]) == (
        True,
        True,
    )


@pytest.mark.parametrize("now", [79.0, 25.0, 140.0])
async def test_an_edit_keeps_the_cutoff_whatever_the_speakers_read_as_now(
    controller: RoomCorrectionController, overrides: list[Any], now: float
) -> None:
    """A version that reads the limit of the speakers differently changes no saved correction."""
    session = await _measured(controller)
    saved = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    before = _stage(controller)
    cast("FakeEngine", controller.engine).bass_limit = now

    data = await controller.edit_profile(saved.profile_id)
    await controller.preview(data.session_id, PARAMETRIC)
    preview = overrides[-1]
    await controller.save_profile(data.session_id, PARAMETRIC)

    assert data.result is not None
    assert VIRTUAL_BASS in data.result.available_options
    assert data.result.design.options[VIRTUAL_BASS] is True
    assert preview.stage.virtual_bass == VirtualBass(120.0)
    assert _stage(controller).virtual_bass == before.virtual_bass == VirtualBass(120.0)


async def test_a_set_with_a_subwoofer_is_not_offered_virtual_bass(
    controller: RoomCorrectionController, player: PlayerDouble
) -> None:
    """The switch hides where it would do nothing, and an edit there loses no virtual bass."""
    session = await _measured(controller)
    saved = await controller.save_profile(session.session_id, PARAMETRIC, "Sofa")
    player.state.channel_layout = ChannelLayout.LAYOUT_2_1

    data = await controller.edit_profile(saved.profile_id)
    await controller.save_profile(data.session_id, PARAMETRIC)

    assert data.result is not None
    assert VIRTUAL_BASS not in data.result.available_options
    assert data.result.default_options[VIRTUAL_BASS] is False
    assert _stage(controller).virtual_bass == VirtualBass(120.0)


async def test_a_version_asked_for_with_and_without_virtual_bass_is_designed_once(
    controller: RoomCorrectionController,
) -> None:
    """A design that still runs serves both."""
    session = await _measured(controller)
    engine = cast("FakeEngine", controller.engine)
    keys = [
        session._key(DETAILED, {"strong_correction": True, VIRTUAL_BASS: virtual_bass})
        for virtual_bass in (True, False)
    ]

    designs = await asyncio.gather(*(session._design(key) for key in keys))

    assert designs[0] is designs[1]
    assert len([d for d in engine.designed if d[0] == [DETAILED] and d[2].strong_correction]) == 1


async def test_switching_virtual_bass_keeps_the_designs_there_are(
    controller: RoomCorrectionController,
) -> None:
    """The presets and the versions are ready ahead, and the versions stay so after a switch."""
    session = await _measured(controller)
    background = session._background
    assert background is not None
    await background
    presets = {sound.preset for version, sound, _ in session._designs if version == PARAMETRIC}
    designs = {key: d for key, d in session._designs.items() if key[1] == session.sound}

    await controller.design(session.session_id, options={VIRTUAL_BASS: False})

    assert presets == set(TARGET_PRESETS)
    assert len(designs) == 5
    assert {key: session._designs.get(key) for key in designs} == designs
