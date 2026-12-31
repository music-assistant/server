"""What a stop does with a group, also one that plays nothing but still holds its members."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from music_assistant_models.constants import PLAYER_CONTROL_FAKE
from music_assistant_models.enums import PlaybackState, PlayerType

from music_assistant.controllers.streams.audio import StreamsAudio

from .harness import TEST_TRACK_URI, FakeProtocol, Scenario
from .test_grouping import (
    _group,
    _load_music,
    _player_id,
    _report_releases_late,
    _speakers,
    _state,
    _stop,
)

if TYPE_CHECKING:
    from collections.abc import Coroutine
    from typing import Any

    from music_assistant_models.queue_item import QueueItem

# how long (in seconds) the group played before its leader left
PLAYED_SECONDS = 30
# another track of the server's test music provider than the one play() plays
OTHER_TRACK_URI = "test://track/1_1_1"


async def _run(scenario: Scenario, command: Coroutine[Any, Any, None]) -> None:
    """Run a command, which is done within a second."""
    task = await scenario.command(command)
    await scenario.advance(1)
    assert task.done()
    await task


async def _group_without_its_leader(
    scenario: Scenario, *, fake_power: bool = False
) -> tuple[str, list[str]]:
    """
    Let Kitchen leave the playing sync group it leads, which then plays on two seconds later.

    Until then the group is silent, and holds Office and Den.

    :param fake_power: Whether the group has fake power control, and is on.
    :return: The id of the group, and those of Office and Den.
    """
    _, speakers = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id, *member_ids = (_player_id(scenario, speaker) for speaker in speakers)
    group_id = await _group(scenario, "sync_group", kitchen_id, *member_ids)
    if fake_power:
        await scenario.configure_player(group_id, power_control=PLAYER_CONTROL_FAKE)
    await scenario.play(group_id)
    await scenario.advance(PLAYED_SECONDS)
    await _run(scenario, scenario.mass.players.cmd_ungroup(kitchen_id))
    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE
    for member_id in member_ids:
        assert _state(scenario, member_id).active_group == group_id
    scenario.timeline.clear()
    return group_id, member_ids


def _command(
    scenario: Scenario, command: str, group_id: str, member_id: str
) -> Coroutine[Any, Any, None]:
    """
    Return a command that ends what a group plays.

    :param command: Which command, and what it is sent to.
    :param group_id: The group.
    :param member_id: A member of the group.
    """
    players, queues = scenario.mass.players, scenario.mass.player_queues
    match command:
        case "stop of the group":
            return players.cmd_stop(group_id)
        case "stop of a member":
            return players.cmd_stop(member_id)
        case "stop of the queue":
            return queues.stop(group_id)
        case _:
            return players.cmd_ungroup(group_id)


@pytest.mark.parametrize(
    "command", ["stop of the group", "stop of a member", "stop of the queue", "ungroup"]
)
async def test_a_sync_group_that_is_stopped_between_two_leaders_stays_silent(
    scenario: Scenario, command: str
) -> None:
    """
    A sync group that is stopped or released before it plays on with its new leader stays silent.

    Its members are free again.

    :param command: The command that ends what the group plays.
    """
    group_id, member_ids = await _group_without_its_leader(scenario)

    await _run(scenario, _command(scenario, command, group_id, member_ids[0]))
    await scenario.advance(60)

    assert scenario.timeline == []
    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE
    for member_id in member_ids:
        assert _state(scenario, member_id).active_group is None


@pytest.mark.parametrize("command", ["stop of the group", "stop of a member", "stop of the queue"])
async def test_a_powered_sync_group_that_is_stopped_between_two_leaders_stays_on_and_silent(
    scenario: Scenario, command: str
) -> None:
    """
    A sync group with fake power control that is stopped between two leaders stays silent.

    It is still on and keeps its members, as after any stop.

    :param command: The command that ends what the group plays.
    """
    group_id, member_ids = await _group_without_its_leader(scenario, fake_power=True)

    await _run(scenario, _command(scenario, command, group_id, member_ids[0]))
    await scenario.advance(60)

    assert scenario.timeline == []
    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE
    assert _state(scenario, group_id).powered
    for member_id in member_ids:
        assert _state(scenario, member_id).active_group == group_id


async def test_a_sync_group_stopped_between_two_leaders_plays_on_from_there_when_it_is_played(
    scenario: Scenario,
) -> None:
    """A play on a sync group stopped between two leaders plays on where the music stopped."""
    group_id, (office_id, den_id) = await _group_without_its_leader(scenario)
    await _run(scenario, scenario.mass.players.cmd_stop(group_id))
    await scenario.advance(60)
    queue = scenario.queue(group_id)
    assert queue is not None
    assert queue.state == PlaybackState.IDLE

    await _run(scenario, scenario.mass.players.cmd_play(group_id))

    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, den_id).synced_to == office_id
    assert queue.elapsed_time == pytest.approx(PLAYED_SECONDS, abs=1)
    await _stop(scenario, group_id)


async def _ended_group(
    scenario: Scenario, group_type: str, *, dynamic: bool
) -> tuple[str, list[str], list[FakeProtocol]]:
    """
    Play a group of Kitchen and Office until both speakers have stopped playing it.

    The group is idle within a second and holds its members for 10 s more: a sync group
    after its music has ended, a universal group while its stream still runs.

    :param group_type: ``"sync_group"`` or ``"universal_group"``.
    :param dynamic: Whether its members can change; else it has a fixed member list.
    :return: The id of the group, and the ids and the protocols of Kitchen and Office.
    """
    _, speakers = await _speakers(scenario, "Kitchen", "Office")
    member_ids = [_player_id(scenario, speaker) for speaker in speakers]
    group_id = await _group(scenario, group_type, *member_ids, dynamic=dynamic)
    await scenario.play(group_id)
    await scenario.advance(PLAYED_SECONDS)
    for speaker in speakers:
        await scenario.report(speaker, playback_state=PlaybackState.IDLE, current_media=None)
    await scenario.advance(1)
    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE
    for member_id in member_ids:
        assert _state(scenario, member_id).active_group == group_id
    scenario.timeline.clear()
    return group_id, member_ids, speakers


@pytest.mark.parametrize("command", ["stop of the group", "stop of a member", "ungroup"])
@pytest.mark.parametrize("group_type", ["sync_group", "universal_group"])
async def test_a_group_that_is_stopped_after_its_music_ended_frees_its_members(
    scenario: Scenario, group_type: str, command: str
) -> None:
    """
    A group whose music just ended lets its members go at once when it is stopped or released.

    :param group_type: The type of the group.
    :param command: The command.
    """
    group_id, member_ids, _ = await _ended_group(scenario, group_type, dynamic=True)

    await _run(scenario, _command(scenario, command, group_id, member_ids[1]))

    for member_id in member_ids:
        assert _state(scenario, member_id).active_group is None
        assert _state(scenario, member_id).synced_to is None


@pytest.mark.parametrize("dynamic", [False, True], ids=["fixed", "dynamic"])
async def test_a_stopped_sync_group_frees_its_members_when_its_leader_reports_late(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, dynamic: bool
) -> None:
    """
    The members are free once Kitchen reported, one by one, that it let go of them.

    Kitchen reports that it stopped before that, while the group still waits for them.

    :param dynamic: Whether the members of the group can change.
    """
    _, speakers = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen = speakers[0]
    player_ids = [_player_id(scenario, speaker) for speaker in speakers]
    group_id = await _group(scenario, "sync_group", *player_ids, dynamic=dynamic)
    await scenario.play(group_id)
    await scenario.idle()
    _report_releases_late(scenario, monkeypatch, kitchen, interval=0.1)

    async def _report_stop_late() -> None:
        scenario.mass.loop.call_later(
            0.05, lambda: scenario.mass.create_task(FakeProtocol.stop(kitchen))
        )

    monkeypatch.setattr(kitchen, "stop", _report_stop_late)

    await _run(scenario, scenario.mass.players.cmd_stop(group_id))

    assert [_state(scenario, x).active_group for x in player_ids] == [None] * 3
    await scenario.idle()


async def test_a_member_of_a_fixed_group_whose_music_ended_plays_its_own_music_at_once(
    scenario: Scenario,
) -> None:
    """
    Music played on a member of a fixed group whose own music just ended starts at once.

    The group lets its members go first: a speaker that still follows another one refuses it.
    """
    _, (kitchen_id, office_id), (_, office) = await _ended_group(
        scenario, "sync_group", dynamic=False
    )

    await _run(scenario, scenario.mass.player_queues.play_media(office_id, TEST_TRACK_URI))

    assert [(protocol_id, command[0]) for protocol_id, command in scenario.timeline] == [
        ("sonos_kitchen", "set_members"),
        ("sonos_office", "play_media"),
    ]
    assert office.playback_state == PlaybackState.PLAYING
    for player_id in (kitchen_id, office_id):
        assert _state(scenario, player_id).active_group is None
    await _stop(scenario, office_id)


async def _playing_group(
    scenario: Scenario,
    group_type: str,
    *names: str,
    dynamic: bool = True,
    screens: tuple[str, ...] = (),
) -> tuple[str, list[str]]:
    """
    Play a group of the given speakers for PLAYED_SECONDS, with a second track after the first.

    :param group_type: ``"sync_group"`` or ``"universal_group"``.
    :param names: The names of the speakers, which become its members.
    :param dynamic: Whether its members can change; else it has a fixed member list.
    :param screens: The names of the speakers that are screens, which follow a group but
        never lead it.
    :return: The id of the group, and those of its members.
    """
    _, speakers = await _speakers(scenario, *names)
    for name, speaker in zip(names, speakers, strict=True):
        if name in screens:
            await scenario.report(speaker, type=PlayerType.DISPLAY)
    member_ids = [_player_id(scenario, speaker) for speaker in speakers]
    group_id = await _group(scenario, group_type, *member_ids, dynamic=dynamic)
    await _load_music(scenario)
    queues = scenario.mass.player_queues
    await _run(
        scenario,
        queues.play_media(queues.queue_id_for(group_id), [TEST_TRACK_URI, OTHER_TRACK_URI]),
    )
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await scenario.advance(PLAYED_SECONDS)
    scenario.timeline.clear()
    return group_id, member_ids


async def _prepares_next_track(scenario: Scenario, group_id: str) -> bool:
    """
    Return whether the queue of a group prepares the audio of its next track.

    Asks it the way the source of the current track does once all of its audio has arrived,
    which a live source such as Spotify delivers at the speed it plays.

    :param group_id: The group.
    """
    queues = scenario.mass.player_queues
    queue_id = queues.queue_id_for(group_id)
    queue = queues.get(queue_id)
    assert queue is not None
    assert queue.current_item is not None
    reasons: list[str] = []

    async def _get_audio_buffer(
        _audio: StreamsAudio, _item: QueueItem, *_args: Any, reason: str = "", **_kwargs: Any
    ) -> None:
        reasons.append(reason)

    with patch.object(StreamsAudio, "get_audio_buffer", _get_audio_buffer):
        preparation = queues.prepare_next_audio_buffer(queue_id, queue.current_item.queue_item_id)
        if preparation is not None:
            await preparation
    return "prepare_next" in reasons


@pytest.mark.parametrize(
    ("command", "hands_over", "commands_sent"),
    [
        ("ungroup of its last member", True, [("sonos_kitchen", "stop")]),
        ("ungroup of its last member", False, [("sonos_kitchen", "stop")]),
        (
            "removal of all its members",
            True,
            [("sonos_kitchen", "set_members"), ("sonos_kitchen", "stop")],
        ),
        (
            "removal of all its members",
            False,
            [("sonos_kitchen", "stop"), ("sonos_kitchen", "set_members")],
        ),
    ],
)
async def test_a_sync_group_whose_last_member_leaves_while_it_plays_stops_its_queue(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    hands_over: bool,
    commands_sent: list[tuple[str, str]],
) -> None:
    """
    A sync group whose members all leave while it plays stops its queue along with its leader.

    The queue prepares no next track anymore, and no speaker gets a command for that stop.

    :param command: How the members leave.
    :param hands_over: Whether the protocol the group plays on can hand its session over to
        another leader, so the group looks for one; else it would form anew.
    :param commands_sent: The commands the speakers get, in order.
    """
    monkeypatch.setattr(FakeProtocol, "can_hand_over_session", property(lambda _: hands_over))
    names = ["Kitchen"] if command == "ungroup of its last member" else ["Kitchen", "Office"]
    group_id, member_ids = await _playing_group(scenario, "sync_group", *names)
    players = scenario.mass.players

    if command == "ungroup of its last member":
        await _run(scenario, players.cmd_ungroup(member_ids[0]))
    else:
        await _run(scenario, players.cmd_set_members(group_id, player_ids_to_remove=member_ids))

    assert [(protocol_id, sent[0]) for protocol_id, sent in scenario.timeline] == commands_sent
    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE
    assert _state(scenario, group_id).group_members == []
    assert not await _prepares_next_track(scenario, group_id)


async def test_a_sync_group_whose_last_members_leave_before_it_plays_on_stops_its_queue(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A sync group whose members all leave before it plays on with a new leader stops its queue.

    Its protocol can not hand the session over, so the group would form anew two seconds after
    its leader left. The queue prepares no next track anymore, and no speaker gets a command
    for that stop.
    """
    monkeypatch.setattr(FakeProtocol, "can_hand_over_session", property(lambda _: False))
    group_id, (kitchen_id, office_id) = await _playing_group(
        scenario, "sync_group", "Kitchen", "Office"
    )
    players = scenario.mass.players

    await _run(scenario, players.cmd_ungroup(kitchen_id))
    await _run(scenario, players.cmd_ungroup(office_id))
    await scenario.advance(60)

    assert [(protocol_id, sent[0]) for protocol_id, sent in scenario.timeline] == [
        ("sonos_kitchen", "stop"),
        ("sonos_kitchen", "set_members"),
    ]
    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE
    assert _state(scenario, group_id).group_members == []
    assert not await _prepares_next_track(scenario, group_id)


async def test_a_sync_group_left_without_a_member_that_can_lead_stops_its_queue(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A sync group whose leader leaves while only a screen is left stops its queue.

    Its protocol can not hand the session over, so the group would form anew two seconds after
    its leader left, but a screen never leads a group. The screen stays a member, the queue
    prepares no next track anymore, and no speaker gets a command for that stop.
    """
    monkeypatch.setattr(FakeProtocol, "can_hand_over_session", property(lambda _: False))
    group_id, (kitchen_id, screen_id) = await _playing_group(
        scenario, "sync_group", "Kitchen", "Screen", screens=("Screen",)
    )

    await _run(scenario, scenario.mass.players.cmd_ungroup(kitchen_id))
    await scenario.advance(60)

    assert [(protocol_id, sent[0]) for protocol_id, sent in scenario.timeline] == [
        ("sonos_kitchen", "stop"),
        ("sonos_kitchen", "set_members"),
    ]
    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE
    assert _state(scenario, group_id).group_members == [screen_id]
    assert not await _prepares_next_track(scenario, group_id)


@pytest.mark.parametrize("hands_over", [True, False])
async def test_a_sync_group_whose_last_member_left_plays_on_from_there_when_it_is_played(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, hands_over: bool
) -> None:
    """
    A play on a sync group whose last member left, and came back, plays on where it stopped.

    :param hands_over: Whether the protocol the group plays on can hand its session over to
        another leader.
    """
    monkeypatch.setattr(FakeProtocol, "can_hand_over_session", property(lambda _: hands_over))
    group_id, (kitchen_id, office_id) = await _playing_group(
        scenario, "sync_group", "Kitchen", "Office"
    )
    players = scenario.mass.players
    queues = scenario.mass.player_queues
    queue = queues.get(queues.queue_id_for(group_id))
    assert queue is not None
    await _run(scenario, players.cmd_ungroup(office_id))
    stopped_at = queue.corrected_elapsed_time
    await _run(scenario, players.cmd_ungroup(kitchen_id))
    await scenario.advance(60)
    await _run(scenario, players.cmd_set_members(group_id, player_ids_to_add=[kitchen_id]))

    await _run(scenario, players.cmd_play(group_id))

    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    assert queue.current_index == 0
    # it played on from there for the second the play took
    assert queue.corrected_elapsed_time == pytest.approx(stopped_at + 1, abs=0.5)
    await _stop(scenario, group_id)


@pytest.mark.parametrize(
    ("group_type", "dynamic", "ungrouped"),
    [
        ("sync_group", True, "the group"),
        ("universal_group", True, "the group"),
        ("sync_group", False, "a member"),
    ],
)
async def test_a_group_whose_session_is_released_while_it_plays_stops_its_queue(
    scenario: Scenario, group_type: str, dynamic: bool, ungrouped: str
) -> None:
    """
    A playing group that is ungrouped stops its queue, as does a fixed one a member leaves.

    The queue prepares no next track anymore.

    :param group_type: The type of the group.
    :param dynamic: Whether its members can change; else it has a fixed member list.
    :param ungrouped: What is ungrouped.
    """
    group_id, member_ids = await _playing_group(
        scenario, group_type, "Kitchen", "Office", dynamic=dynamic
    )

    target_id = group_id if ungrouped == "the group" else member_ids[1]
    await _run(scenario, scenario.mass.players.cmd_ungroup(target_id))

    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE
    assert not await _prepares_next_track(scenario, group_id)
