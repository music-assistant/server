"""Tests for the blind comparison of a room correction result."""

from __future__ import annotations

import asyncio
import itertools
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import numpy as np
import pytest
import soundfile as sf
from music_assistant_models.enums import ContentType, EventType, PlaybackState
from music_assistant_models.errors import ActionUnavailable, InvalidCommand, PlayerCommandFailed
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.room_correction import RoomCorrectionVariant

from music_assistant.constants import ROOM_CORRECTION_BLIND_EVENT_ID
from music_assistant.controllers.room_correction import blind_session as blind_session_module
from music_assistant.controllers.room_correction.blind import Trial
from music_assistant.controllers.room_correction.constants import ErrorCode
from music_assistant.controllers.room_correction.engine import DesignOptions, VersionDesign
from music_assistant.controllers.streams.audio import LiveDspAnswer
from music_assistant.helpers.dsp import room_correction_params
from music_assistant.helpers.room_correction.target import TargetCurve
from tests.controllers.room_correction.common import (
    BASS_TIMING,
    DETAILED,
    PARAMETRIC,
    PLAYER_ID,
    FakeEngine,
    PlayerDouble,
    measure_to_result,
    next_event,
    sound_setting,
    start_session,
)

if TYPE_CHECKING:
    from music_assistant.controllers.room_correction.controller import RoomCorrectionController
    from music_assistant.controllers.room_correction.session import RoomCorrectionSession
    from music_assistant.mass import MusicAssistant


SOUNDS = [{"variant": "parametric"}, {"variant": "detailed"}]


async def _blind_result(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    min_listen_s: float = 0.0,
) -> tuple[RoomCorrectionSession, list[float]]:
    """
    Return a session at its result whose player tells each switch as heard, and in how long.

    The list holds the seconds until the next switches are heard. Blind blocks wait
    `min_listen_s` per label.
    """
    heard_in = [0.0]

    async def _follow(player_id: str, **_kwargs: Any) -> None:
        mass.signal_event(EventType.PLAYER_DSP_APPLIED, object_id=player_id, data=heard_in[0])

    async def _stream_takes_it(_dsp_config_id: str, _heard_late: bool) -> LiveDspAnswer:
        return LiveDspAnswer(taken=True)

    monkeypatch.setattr(mass.config, "follow_dsp_change", _follow)
    monkeypatch.setattr(blind_session_module, "BLIND_MIN_LISTEN_SECONDS", min_listen_s)
    session = await start_session(controller)
    await measure_to_result(session)
    # music plays through a stream that follows a switch without a restart
    mass.streams.audio.add_live_dsp_handler(_stream_takes_it, lambda _dsp_config_id: True)
    player = mass.players.get_player(PLAYER_ID)
    assert player is not None
    player.state.playback_state = PlaybackState.PLAYING
    return session, heard_in


async def _told() -> None:
    """Let the session take the event that tells when its last switch is heard."""
    await asyncio.sleep(0)


async def test_blind_block_never_tells_which_sound_a_label_plays(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a block runs, clients see the block's progress and the label only."""
    session, _ = await _blind_result(mass, controller, monkeypatch)

    await controller.start_blind(
        session.session_id,
        [{"variant": "detailed", "options": {"dip_lift": True}}, {"variant": "parametric"}],
    )
    asked = await controller.play_blind(session.session_id, "2")
    await _told()
    blind = controller.get_blind(session.session_id)
    shown = controller.get_session(session.session_id)

    assert shown.preview == RoomCorrectionVariant.UNKNOWN
    assert shown.result is not None
    assert shown.result.selected == PARAMETRIC
    assert asked is not None
    # the command returns once the player told when the switch is heard
    assert (asked["playing_label"], asked["can_answer"]) == ("2", True)
    assert blind == {
        "block_id": asked["block_id"],
        "trial_index": 0,
        "block_size": 9,
        "playing_label": "2",
        "min_listen_s": 0.0,
        "done": False,
        "result": None,
        "switching": False,
        "can_answer": True,
    }


async def test_blind_block_reaches_clients_through_its_own_event(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every change of a block sends it with its session, its end sends none."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    sent: list[Any] = []
    mass.subscribe(
        lambda event: sent.append(event.data),
        EventType.PROVIDER_EVENT,
        ROOM_CORRECTION_BLIND_EVENT_ID,
    )

    await controller.start_blind(
        session.session_id, [{"variant": "parametric"}, {"variant": "detailed"}]
    )
    await asyncio.sleep(0)
    started = sent[-1]
    await controller.preview(session.session_id, None)
    await asyncio.sleep(0)

    assert (started["session_id"], started["blind"]["playing_label"]) == (session.session_id, "1")
    assert sent[-1] == {"session_id": session.session_id, "player_id": PLAYER_ID, "blind": None}


async def test_last_answer_ends_the_block_with_its_result(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The block reveals its result and previews the selected version once every trial is answered."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    blind = await controller.start_blind(
        session.session_id, [{"variant": "detailed"}, {"variant": "bass_timing"}]
    )

    while blind is not None and not blind["done"]:
        await _told()
        blind = await controller.answer_blind(session.session_id, "1")

    assert blind is not None
    assert blind["result"]["verdict"] != "incomplete"
    assert controller.get_session(session.session_id).preview == PARAMETRIC
    with pytest.raises(InvalidCommand):
        await controller.stop_blind(session.session_id)


async def test_blind_block_plays_both_sounds_as_loud_as_the_quieter(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    overrides: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The louder sound is cut to the quieter one, also below the preview level."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    # parametric plays at the preview level, bass_timing is 1 dB quieter than that
    await controller.design(session.session_id, sound=sound_setting(treble_db=-6.0))

    await controller.start_blind(
        session.session_id, [{"variant": "parametric"}, {"variant": "bass_timing"}]
    )
    gains = {}
    for label in ("1", "2"):
        await controller.play_blind(session.session_id, label)
        assert session._preview_key is not None
        gains[session._preview_key[0]] = overrides[-1].gain_db

    assert gains == {PARAMETRIC: pytest.approx(-9.0 - (-7.0)), BASS_TIMING: pytest.approx(0.0)}


@pytest.mark.parametrize("variant", ["off", "no_such_version"])
async def test_blind_block_never_compares_against_off(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
) -> None:
    """A blind block compares two corrections, Off and a name that is no version are refused."""
    session, _ = await _blind_result(mass, controller, monkeypatch)

    with pytest.raises(InvalidCommand) as refused:
        await controller.start_blind(
            session.session_id, [{"variant": variant}, {"variant": "parametric"}]
        )

    assert refused.value.data == {"code": ErrorCode.UNKNOWN_VARIANT}


async def test_blind_answer_waits_until_each_label_played_long_enough(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`can_answer` says when an answer is taken and the block is sent once it turns true."""
    session, _ = await _blind_result(mass, controller, monkeypatch, min_listen_s=5.0)
    loop = asyncio.get_running_loop()
    real_time = loop.time
    skipped = 0.0
    monkeypatch.setattr(loop, "time", lambda: real_time() + skipped)
    answerable = asyncio.Event()

    def _on_blind(event: Any) -> None:
        if (blind := event.data["blind"]) is not None and blind["can_answer"]:
            answerable.set()

    mass.subscribe(_on_blind, EventType.PROVIDER_EVENT, ROOM_CORRECTION_BLIND_EVENT_ID)
    # a background design that ends later would send the block too
    assert session._background is not None
    await session._background
    await controller.start_blind(
        session.session_id, [{"variant": "parametric"}, {"variant": "detailed"}]
    )
    await _told()
    skipped += 6.0
    await controller.play_blind(session.session_id, "2")
    await _told()
    switched = controller.get_blind(session.session_id)

    with pytest.raises(InvalidCommand) as refused:
        await controller.answer_blind(session.session_id, "1")
    assert not answerable.is_set()
    skipped += 6.0
    async with asyncio.timeout(1):
        await answerable.wait()
    blind = await controller.answer_blind(session.session_id, "1")

    assert switched is not None
    assert switched["can_answer"] is False
    assert refused.value.data == {"code": "listen_longer"}
    assert blind is not None
    assert blind["trial_index"] == 1


async def test_blind_block_whose_session_ended_while_designing_never_plays(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    overrides: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A blind block whose designs finish after the session was discarded is refused."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    engine = cast("FakeEngine", controller.engine)
    design_versions = engine.design_versions
    designing = threading.Event()
    released = threading.Event()

    def _slow(
        state: Any,
        variants: list[RoomCorrectionVariant],
        target: TargetCurve,
        options: DesignOptions,
    ) -> dict[RoomCorrectionVariant, VersionDesign]:
        if options.dip_lift:
            designing.set()
            released.wait(5)
        return design_versions(state, variants, target, options)

    monkeypatch.setattr(engine, "design_versions", _slow)
    blind = asyncio.create_task(
        controller.start_blind(
            session.session_id,
            [{"variant": "parametric", "options": {"dip_lift": True}}, {"variant": "detailed"}],
        )
    )
    await asyncio.to_thread(designing.wait, 5)
    await controller.discard_session(session.session_id)
    sent = len(overrides)
    released.set()

    with pytest.raises(InvalidCommand):
        await blind
    assert len(overrides) == sent


async def test_overlapping_label_switches_show_the_label_that_plays(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A label asked for while another switch is on its way counts from when its own is heard."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    await controller.start_blind(
        session.session_id, [{"variant": "parametric"}, {"variant": "detailed"}]
    )
    # a paused player takes a switch at once, so nothing else orders the two
    player.state.playback_state = PlaybackState.PAUSED
    switches = [asyncio.Event(), asyncio.Event()]
    heard_in = [0.0, 100.0]

    async def _follow(player_id: str, **_kwargs: Any) -> None:
        await switches[len(switches) - len(heard_in)].wait()
        # the player tells when a switch is heard only after the switch was handed to it
        mass.loop.call_soon(
            mass.signal_event, EventType.PLAYER_DSP_APPLIED, player_id, heard_in.pop(0)
        )

    monkeypatch.setattr(mass.config, "follow_dsp_change", _follow)
    commands = [
        asyncio.create_task(controller.play_blind(session.session_id, label))
        for label in ("2", "1")
    ]
    # both commands are sent before the player tells of the first switch
    await asyncio.sleep(0)
    for switch in switches:
        switch.set()
    await asyncio.gather(*commands)

    blind = controller.get_blind(session.session_id)
    assert blind is not None
    assert (blind["playing_label"], blind["switching"], blind["can_answer"]) == ("1", True, False)


async def test_blind_listening_time_starts_once_the_switch_is_heard(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A label counts from when the player tells it is heard, and shows as switching until then."""
    session, heard_in = await _blind_result(mass, controller, monkeypatch, min_listen_s=5.0)
    loop = asyncio.get_running_loop()
    real_time = loop.time
    skipped = 0.0
    monkeypatch.setattr(loop, "time", lambda: real_time() + skipped)
    await controller.start_blind(
        session.session_id, [{"variant": "parametric"}, {"variant": "detailed"}]
    )
    await _told()
    skipped += 10.0
    heard_in[0] = 4.0
    await controller.play_blind(session.session_id, "2")
    await _told()
    blind = controller.get_blind(session.session_id)
    preview_switching = controller.get_session(session.session_id).preview_switching

    skipped += 7.0
    with pytest.raises(InvalidCommand):
        await controller.answer_blind(session.session_id, "1")
    skipped += 2.0
    await controller.answer_blind(session.session_id, "1")

    assert blind is not None
    assert (blind["switching"], preview_switching) == (True, True)


async def test_sound_change_ends_the_blind_block(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A block never goes on comparing designs of an earlier sound setting."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    await controller.start_blind(
        session.session_id, [{"variant": "parametric"}, {"variant": "detailed"}]
    )

    data = await controller.design(session.session_id, sound=sound_setting(bass_db=1.5))

    assert controller.get_blind(session.session_id) is None
    assert data.preview in (PARAMETRIC, DETAILED)


async def test_stopped_blind_block_reveals_its_answers_and_what_plays(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stopping shows the result per sound and previews the selected version as it is saved."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    await controller.start_blind(
        session.session_id,
        [{"variant": "detailed", "options": {"dip_lift": True}}, {"variant": "bass_timing"}],
    )
    await controller.play_blind(session.session_id, "2")

    blind = await controller.stop_blind(session.session_id)

    assert controller.get_session(session.session_id).preview == PARAMETRIC
    assert session._preview_key == session._key(PARAMETRIC)
    assert blind is not None
    assert blind["result"]["sounds"] == [
        {"variant": DETAILED, "options": {"dip_lift": True}},
        {"variant": BASS_TIMING, "options": {}},
    ]
    assert blind["result"]["verdict"] == "incomplete"


async def test_every_blind_label_switch_hands_the_stream_another_filter(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    overrides: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A label that plays the same sound as the one before switches the stream as any other does."""
    trials = [Trial("preference", (0, 1)), Trial("identical", (1, 1)), Trial("preference", (1, 0))]
    monkeypatch.setattr(blind_session_module, "build_trials", lambda *_args: trials)
    session, _ = await _blind_result(mass, controller, monkeypatch)
    await controller.preview(session.session_id, PARAMETRIC)
    before = len(overrides) - 1

    await controller.start_blind(
        session.session_id, [{"variant": "parametric"}, {"variant": "detailed"}]
    )
    for answer in ("1", "same"):
        await controller.play_blind(session.session_id, "2")
        await controller.play_blind(session.session_id, "1")
        await controller.answer_blind(session.session_id, answer)

    streamed = overrides[before:]
    pcm_format = AudioFormat(content_type=ContentType.PCM_F32LE, sample_rate=48000, channels=2)
    filters = [room_correction_params(preview.stage, pcm_format) for preview in streamed]
    assert len(streamed) == 1 + 7
    assert all(earlier != later for earlier, later in itertools.pairwise(filters))
    # label 1 and label 2 of the identical trial hold the same taps at the same level
    first, second = streamed[4], streamed[5]
    assert first.gain_db == second.gain_db
    # the samples, not the files: a WAV file with float samples holds the time it was written
    first_taps, _ = sf.read(first.stage.ir_path, dtype="float32")
    second_taps, _ = sf.read(second.stage.ir_path, dtype="float32")
    assert np.array_equal(first_taps, second_taps)


async def test_blind_label_is_listened_to_only_while_the_player_plays(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A paused player lets no listening time pass, so silence answers no trial."""
    session, _ = await _blind_result(mass, controller, monkeypatch, min_listen_s=5.0)
    loop = asyncio.get_running_loop()
    real_time = loop.time
    skipped = 0.0
    monkeypatch.setattr(loop, "time", lambda: real_time() + skipped)
    await controller.start_blind(
        session.session_id, [{"variant": "parametric"}, {"variant": "detailed"}]
    )
    skipped += 6.0
    player.state.playback_state = PlaybackState.PAUSED
    mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
    await _told()
    await controller.play_blind(session.session_id, "2")
    skipped += 60.0

    paused = controller.get_blind(session.session_id)
    player.state.playback_state = PlaybackState.PLAYING
    mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
    await _told()
    skipped += 6.0
    playing = controller.get_blind(session.session_id)

    assert paused is not None
    assert playing is not None
    assert (paused["can_answer"], playing["can_answer"]) == (False, True)


async def test_grouping_during_a_blind_label_switch_drops_the_block_and_its_sound(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player grouped while a label is on its way ends up with no block and no preview."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    await controller.start_blind(
        session.session_id, [{"variant": "parametric"}, {"variant": "detailed"}]
    )
    follow = mass.config.follow_dsp_change
    switching = asyncio.Event()
    grouped = asyncio.Event()

    async def _slow_once(player_id: str, **kwargs: Any) -> None:
        if not switching.is_set():
            switching.set()
            await grouped.wait()
        await follow(player_id, **kwargs)

    monkeypatch.setattr(mass.config, "follow_dsp_change", _slow_once)
    label = asyncio.create_task(controller.play_blind(session.session_id, "2"))
    await switching.wait()

    player.state.group_members = [PLAYER_ID, "player-2"]
    ended = next_event(mass, lambda data: data.preview is None)
    mass.signal_event(EventType.PLAYER_UPDATED, object_id=PLAYER_ID, data=player.state)
    await ended
    grouped.set()
    await label

    assert controller.get_blind(session.session_id) is None
    assert controller.get_session(session.session_id).preview is None
    assert PLAYER_ID not in mass.streams.audio._room_correction_previews


def _play_queue(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, session_id: str = "queue-session"
) -> None:
    """Let the player play a session of its queue."""
    queue = SimpleNamespace(queue_id="queue-1")
    data = SimpleNamespace(queue=queue, session_id=session_id)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: queue)
    monkeypatch.setattr(mass.player_queues, "queue_data_or_none", lambda _queue_id: data)


@pytest.mark.parametrize("turns_to", [None, "track", "source", "session"])
async def test_blind_block_ends_on_a_player_that_restarts_to_switch(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    turns_to: str | None,
) -> None:
    """A stream that takes no change while it plays would pause at every label, so the block ends."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    _play_queue(mass, monkeypatch)
    audio = mass.streams.audio
    live = [turns_to is not None]
    monkeypatch.setattr(audio, "has_live_dsp_stage", lambda _dsp_config_id: live[0])
    await controller.start_blind(
        session.session_id, [{"variant": "parametric"}, {"variant": "detailed"}]
    )
    live[0] = False
    if turns_to == "track":
        monkeypatch.setattr(audio, "plays_without_stage", lambda _dsp_config_id: True)
    elif turns_to == "source":
        monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: None)
    elif turns_to == "session":
        _play_queue(mass, monkeypatch, "newer-session")

    with pytest.raises(InvalidCommand) as refused:
        await controller.play_blind(session.session_id, "2")

    assert refused.value.data == {"code": "restarting_player"}
    assert controller.get_blind(session.session_id) is None
    assert controller.get_session(session.session_id).preview is None


async def test_blind_block_goes_on_after_the_end_of_a_track_refused_a_switch(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A player that has all of its track takes no switch, which costs none of the answers."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    _play_queue(mass, monkeypatch)
    stream_open = [True]
    monkeypatch.setattr(
        mass.streams.audio, "has_live_dsp_stage", lambda _dsp_config_id: stream_open[0]
    )
    await controller.start_blind(session.session_id, SOUNDS)
    await _told()
    await controller.play_blind(session.session_id, "2")
    await _told()
    before = await controller.answer_blind(session.session_id, "1")
    await _told()
    await controller.play_blind(session.session_id, "2")
    await _told()

    stream_open[0] = False
    refused = []
    for command, choice in ((controller.play_blind, "1"), (controller.answer_blind, "2")):
        with pytest.raises(InvalidCommand) as error:
            await command(session.session_id, choice)
        refused.append(error.value.data)
    between = controller.get_blind(session.session_id)
    stream_open[0] = True
    after = await controller.answer_blind(session.session_id, "2")

    assert refused == [{"code": "between_tracks"}] * 2
    assert before is not None
    assert between is not None
    assert after is not None
    assert [block["trial_index"] for block in (before, between, after)] == [1, 1, 2]
    assert (between["block_id"], between["playing_label"]) == (before["block_id"], "2")
    assert between["can_answer"]
    assert session._blind is not None
    assert session._blind.answers == ["1", "2"]


async def test_blind_answer_sent_while_an_earlier_one_switches_does_not_count(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An answer sent twice answers one trial, not also the one nobody listened to."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    await controller.start_blind(session.session_id, SOUNDS)
    await _told()
    await controller.play_blind(session.session_id, "2")
    await _told()

    answers = await asyncio.gather(
        *(controller.answer_blind(session.session_id, "1") for _ in range(2)),
        return_exceptions=True,
    )

    assert [getattr(answer, "data", None) for answer in answers] == [
        None,
        {"code": "listen_longer"},
    ]
    assert session._blind is not None
    assert session._blind.answers == ["1"]


async def test_blind_block_does_not_start_on_a_grouped_player(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A block plays its sounds as previews, which a grouped player takes none of."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    player.state.group_members = [PLAYER_ID, "player-2"]

    with pytest.raises(ActionUnavailable) as refused:
        await controller.start_blind(
            session.session_id, [{"variant": "parametric"}, {"variant": "detailed"}]
        )

    assert refused.value.data == {"code": "grouped_player"}
    assert controller.get_blind(session.session_id) is None
    assert PLAYER_ID not in mass.streams.audio._room_correction_previews


async def test_result_measured_in_stereo_is_not_compared_once_the_output_plays_5_1(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A result left unsaved plays nothing on a 5.1 output, and is compared again on stereo."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    await controller.preview(session.session_id, PARAMETRIC)
    await controller.preview(session.session_id, None)
    player.fresh_start_protocol = SimpleNamespace(layout_channel_count=lambda: 6)

    with pytest.raises(ActionUnavailable) as preview_refused:
        await controller.preview(session.session_id, PARAMETRIC)
    with pytest.raises(ActionUnavailable) as blind_refused:
        await controller.start_blind(session.session_id, SOUNDS)
    blind = controller.get_blind(session.session_id)
    designed = await controller.design(session.session_id, sound=sound_setting(treble_db=-6.0))
    ended = await controller.preview(session.session_id, None)
    previewed_wide = PLAYER_ID in mass.streams.audio._room_correction_previews
    player.fresh_start_protocol = None
    stereo = await controller.preview(session.session_id, PARAMETRIC)
    await controller.discard_session(session.session_id)

    assert preview_refused.value.data == {"code": "multi_channel_output"}
    assert blind_refused.value.data == {"code": "multi_channel_output"}
    assert blind is None
    assert (designed.preview, ended.preview, previewed_wide) == (None, None, False)
    assert stereo.preview == PARAMETRIC
    assert controller.sessions == {}


@pytest.mark.parametrize("blind", [False, True])
async def test_output_going_to_5_1_ends_what_plays_and_keeps_the_result(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
    blind: bool,
) -> None:
    """A preview or blind block ends on a 5.1 output, which says why until it is stereo again."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    if blind:
        await controller.start_blind(session.session_id, SOUNDS)
    else:
        await controller.preview(session.session_id, PARAMETRIC)

    player.fresh_start_protocol = SimpleNamespace(layout_channel_count=lambda: 6)
    ended = next_event(mass, lambda data: data.preview is None)
    mass.signal_event(EventType.PLAYER_CONFIG_UPDATED, object_id=PLAYER_ID)
    wide = await asyncio.wait_for(ended, 1)
    block = controller.get_blind(session.session_id)
    previewed_wide = PLAYER_ID in mass.streams.audio._room_correction_previews
    player.fresh_start_protocol = None
    cleared = next_event(mass, lambda data: data.error is None)
    mass.signal_event(EventType.PLAYER_CONFIG_UPDATED, object_id=PLAYER_ID)
    stereo = await asyncio.wait_for(cleared, 1)

    assert (wide.state, wide.error) == ("result", ErrorCode.MULTI_CHANNEL_OUTPUT)
    assert wide.result is not None
    assert (block, previewed_wide) == (None, False)
    assert (stereo.state, stereo.preview) == ("result", None)
    assert stereo.result is not None


def _pause_first_taps(
    session: RoomCorrectionSession, monkeypatch: pytest.MonkeyPatch
) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold the first blind taps back, returning the events of it waiting and of its release."""
    waiting, released = asyncio.Event(), asyncio.Event()
    blind_stage = session._blind_stage

    async def _slow(*args: Any) -> Any:
        first = not waiting.is_set()
        waiting.set()
        if first:
            await released.wait()
        return await blind_stage(*args)

    monkeypatch.setattr(session, "_blind_stage", _slow)
    return waiting, released


async def test_blind_block_does_not_start_on_a_player_grouped_while_it_is_prepared(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player that joins a group before the first label gets none, and the taps go."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    waiting, released = _pause_first_taps(session, monkeypatch)
    starting = asyncio.create_task(controller.start_blind(session.session_id, SOUNDS))
    await waiting.wait()
    player.state.group_members = [PLAYER_ID, "player-2"]
    released.set()

    with pytest.raises(ActionUnavailable) as refused:
        await starting

    assert refused.value.data == {"code": "grouped_player"}
    assert controller.get_blind(session.session_id) is None
    assert PLAYER_ID not in mass.streams.audio._room_correction_previews
    await controller.preview(session.session_id, None)
    assert list(Path(session.session_dir).glob("preview_*.wav")) == []


@pytest.mark.parametrize("command", ["preview", "stop", "design", "blind"])
async def test_newer_command_wins_over_a_blind_block_that_is_prepared(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    """The block that is ready later refuses to start over what the user chose meanwhile."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    waiting, released = _pause_first_taps(session, monkeypatch)
    starting = asyncio.create_task(controller.start_blind(session.session_id, SOUNDS))
    await waiting.wait()
    if command == "preview":
        await controller.preview(session.session_id, DETAILED)
    elif command == "stop":
        await controller.preview(session.session_id, None)
    elif command == "design":
        await controller.design(session.session_id, sound=sound_setting(treble_db=1.5))
    else:
        await controller.start_blind(session.session_id, SOUNDS[::-1])
    newer = (controller.get_blind(session.session_id) or {}).get("block_id")
    preview = controller.get_session(session.session_id).preview
    released.set()

    with pytest.raises(InvalidCommand) as refused:
        await starting

    assert refused.value.data == {"code": ErrorCode.INVALID_STATE}
    assert (controller.get_blind(session.session_id) or {}).get("block_id") == newer
    assert controller.get_session(session.session_id).preview == preview
    assert (newer is not None) == (command == "blind")


async def test_blind_block_does_not_start_in_a_session_that_ends(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A block that is ready while the preview ends would leave its deleted taps on the player."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    await controller.preview(session.session_id, DETAILED)
    waiting, released = _pause_first_taps(session, monkeypatch)
    starting = asyncio.create_task(controller.start_blind(session.session_id, SOUNDS))
    await waiting.wait()
    following, followed = asyncio.Event(), asyncio.Event()

    async def _slow_follow(_player_id: str, **_kwargs: Any) -> None:
        following.set()
        await followed.wait()

    monkeypatch.setattr(mass.config, "follow_dsp_change", _slow_follow)
    ending = asyncio.create_task(controller.discard_session(session.session_id))
    await following.wait()
    released.set()
    done, _ = await asyncio.wait([starting], timeout=1.0)
    followed.set()
    await ending

    assert done
    assert isinstance(starting.exception(), InvalidCommand)
    assert PLAYER_ID not in mass.streams.audio._room_correction_previews


async def test_music_that_starts_while_a_blind_block_is_prepared_does_not_refuse_it(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The preview that new music gets by itself is no newer choice of the user."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    player.state.playback_state = PlaybackState.IDLE
    mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
    await asyncio.sleep(0)
    session._auto_preview = True
    waiting, released = _pause_first_taps(session, monkeypatch)
    starting = asyncio.create_task(controller.start_blind(session.session_id, SOUNDS))
    await waiting.wait()

    player.state.playback_state = PlaybackState.PLAYING
    mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
    while session.preview is None:
        await asyncio.sleep(0)
    released.set()
    await starting

    assert controller.get_blind(session.session_id) is not None
    assert controller.get_session(session.session_id).preview == RoomCorrectionVariant.UNKNOWN


async def test_blind_block_starts_over_a_label_switch_that_was_still_waiting(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A switch asked for in the block before is older than the start, however late it plays."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    await controller.start_blind(session.session_id, SOUNDS)
    before = session.blind_state()
    waiting, released = _pause_first_taps(session, monkeypatch)
    async with session._label_lock:
        switching = asyncio.create_task(controller.play_blind(session.session_id, "2"))
        await asyncio.sleep(0)
        starting = asyncio.create_task(controller.start_blind(session.session_id, SOUNDS[::-1]))
        await waiting.wait()
    await switching
    released.set()
    await starting

    after = session.blind_state()
    assert before is not None
    assert after is not None
    assert after["block_id"] != before["block_id"]


async def test_blind_block_is_refused_while_a_design_change_is_prepared(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The change would replay the preview once it is ready, which a block shows as unknown."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    await controller.preview(session.session_id, DETAILED)
    async with controller.engine_lock:
        changing = asyncio.create_task(
            controller.design(session.session_id, sound=sound_setting(treble_db=1.5))
        )
        while session._target == (session.sound, session.options):
            await asyncio.sleep(0)
        with pytest.raises(InvalidCommand) as refused:
            await controller.start_blind(session.session_id, SOUNDS)
    data = await changing

    assert refused.value.data == {"code": ErrorCode.INVALID_STATE}
    assert data.preview == DETAILED
    assert data.result is not None
    assert data.result.design.sound.treble_db == 1.5


async def test_blind_block_that_waits_for_an_earlier_label_leaves_a_newer_preview_alone(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A block whose first label waits behind a switch, and is dropped by then, ends no preview."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    async with session._label_lock:
        starting = asyncio.create_task(controller.start_blind(session.session_id, SOUNDS))
        while session._blind is None:
            await asyncio.sleep(0)
        await controller.preview(session.session_id, DETAILED)

    with pytest.raises(InvalidCommand):
        await starting

    assert controller.get_session(session.session_id).preview == DETAILED
    assert PLAYER_ID in mass.streams.audio._room_correction_previews


async def test_blind_block_whose_first_label_fails_leaves_no_sound_of_it(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A block that could not play its first label is gone, with what it put on the player."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    follow = mass.config.follow_dsp_change
    failed: list[bool] = []

    async def _fail_once(player_id: str, **kwargs: Any) -> None:
        if not failed:
            failed.append(True)
            raise PlayerCommandFailed("no stream")
        await follow(player_id, **kwargs)

    monkeypatch.setattr(mass.config, "follow_dsp_change", _fail_once)

    with pytest.raises(PlayerCommandFailed):
        await controller.start_blind(
            session.session_id, [{"variant": "parametric"}, {"variant": "detailed"}]
        )

    assert controller.get_blind(session.session_id) is None
    assert controller.get_session(session.session_id).preview is None
    assert PLAYER_ID not in mass.streams.audio._room_correction_previews


async def test_failed_cleanup_of_a_blind_block_is_logged_next_to_the_first_error(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The command fails with the error of the first label, and the log tells of the second."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    errors = [PlayerCommandFailed("no first label"), PlayerCommandFailed("no way back")]
    monkeypatch.setattr(mass.config, "follow_dsp_change", AsyncMock(side_effect=errors))

    with pytest.raises(PlayerCommandFailed, match="no first label"):
        await controller.start_blind(
            session.session_id, [{"variant": "parametric"}, {"variant": "detailed"}]
        )

    logged = [record for record in caplog.records if "Could not end the preview" in record.message]
    assert [str(record.exc_info[1]) for record in logged if record.exc_info] == ["no way back"]


async def test_taps_of_a_dropped_blind_block_go_when_the_preview_ends(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The files a block played from are deleted once nothing of the block plays any more."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    await controller.start_blind(
        session.session_id, [{"variant": "parametric"}, {"variant": "detailed"}]
    )
    written = len(list(Path(session.session_dir).glob("preview_*.wav")))

    await controller.preview(session.session_id, None)

    assert (written, len(list(Path(session.session_dir).glob("preview_*.wav")))) == (4, 0)


async def test_blind_block_sent_while_a_save_switches_the_player_is_refused(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A block that comes in while a save switches to its profile leaves the profile playing."""
    session, _ = await _blind_result(mass, controller, monkeypatch)
    follow = mass.config.follow_dsp_change
    switching = asyncio.Event()
    switched = asyncio.Event()

    async def _slow_switch(player_id: str, **kwargs: Any) -> None:
        if not switching.is_set():
            switching.set()
            await switched.wait()
        await follow(player_id, **kwargs)

    monkeypatch.setattr(mass.config, "follow_dsp_change", _slow_switch)
    saving = asyncio.create_task(controller.save_profile(session.session_id, DETAILED, "Sofa"))
    await switching.wait()
    try:
        late = await asyncio.gather(
            controller.start_blind(
                session.session_id, [{"variant": "detailed"}, {"variant": "parametric"}]
            ),
            return_exceptions=True,
        )
    finally:
        switched.set()
    await saving

    assert PLAYER_ID not in mass.streams.audio._room_correction_previews
    assert isinstance(late[0], InvalidCommand)
