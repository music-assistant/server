"""Who a universal group plays on: its configured members, and speakers that join and leave it."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NamedTuple
from unittest.mock import patch

import pytest
from music_assistant_models.constants import PLAYER_CONTROL_FAKE
from music_assistant_models.enums import MediaType, PlaybackState, QueueOption
from music_assistant_models.errors import PlayerCommandFailed, UnsupportedFeaturedException

from music_assistant.constants import CONF_GROUP_MEMBERS
from music_assistant.controllers.players.power import EXTERNAL_POWER_OFF_STOP_DELAY

from .test_group_power_on import _announce, _clips_play_out, _plays_along, _starts
from .test_grouping import _come_back, _group, _player_id, _speakers, _state, _stop
from .test_paused_queue import OTHER_TRACK_URI

if TYPE_CHECKING:
    from collections.abc import Coroutine

    from music_assistant_models.player import PlayerMedia

    from .harness import FakePowerControl, FakeProtocol, Scenario

KITCHEN, OFFICE, DEN = SPEAKERS = ("Kitchen", "Office", "Den")

# what makes a group that plays hand its members a new stream
NEXT_STARTS = ["next track", "other music", "pause and play", "stop and play", "announcement"]
# how a user takes a speaker out of a group; Home Assistant's unjoin is an ungroup
WAYS_OUT = ["member list", "ungroup"]


class _Downstairs(NamedTuple):
    """The group Downstairs, and the speakers a scenario has, by their names."""

    group_id: str
    speakers: dict[str, FakeProtocol]
    player_ids: dict[str, str]


async def _downstairs(
    scenario: Scenario,
    *members: str,
    dynamic: bool = True,
    group_type: str = "universal_group",
) -> _Downstairs:
    """
    Attach the speakers Kitchen, Office and Den, and create the group Downstairs.

    :param members: The names of the members it is configured with.
    :param dynamic: Whether its members can change; else it has a fixed member list.
    :param group_type: The type of the group.
    """
    _, protocols = await _speakers(scenario, *SPEAKERS)
    speakers = dict(zip(SPEAKERS, protocols, strict=True))
    player_ids = {name: _player_id(scenario, speaker) for name, speaker in speakers.items()}
    group_id = await _group(
        scenario, group_type, *(player_ids[name] for name in members), dynamic=dynamic
    )
    return _Downstairs(group_id, speakers, player_ids)


async def _run(scenario: Scenario, command: Coroutine[Any, Any, None]) -> None:
    """Run a command and let what follows from it settle."""
    task = await scenario.command(command)
    await scenario.advance(10)
    await task


async def _play(scenario: Scenario, downstairs: _Downstairs) -> None:
    """Let the group play a queue of two tracks."""
    # the speakers of a scenario take no next track, which the queue logs when it hands one over
    scenario.expect_log("does not support enqueueing")
    await scenario.play(downstairs.group_id)
    await scenario.mass.player_queues.play_media(
        downstairs.group_id, OTHER_TRACK_URI, option=QueueOption.ADD
    )
    await scenario.idle()


async def _start_anew(scenario: Scenario, downstairs: _Downstairs, start: str) -> dict[str, int]:
    """
    Let a group that plays start anew.

    :param start: What makes it start, one of NEXT_STARTS.
    :return: How many streams each speaker was handed for it: one, or two for an announcement,
        which is followed by the music it interrupted.
    """
    players, queues = scenario.mass.players, scenario.mass.player_queues
    group_id, speakers = downstairs.group_id, downstairs.speakers
    before = {name: _starts(speaker) for name, speaker in speakers.items()}
    if start == "announcement":
        await _announce(scenario, group_id, group_id, list(speakers.values()))
    elif start == "next track":
        await _run(scenario, queues.next(group_id))
    elif start == "other music":
        await _run(scenario, queues.play_media(group_id, OTHER_TRACK_URI))
    else:
        await _run(
            scenario,
            players.cmd_pause(group_id)
            if start == "pause and play"
            else players.cmd_stop(group_id),
        )
        await _run(scenario, players.cmd_play(group_id))
    return {name: _starts(speaker) - before[name] for name, speaker in speakers.items()}


async def _join(scenario: Scenario, downstairs: _Downstairs, name: str) -> None:
    """Add a speaker to the group."""
    await _run(
        scenario,
        scenario.mass.players.cmd_set_members(
            downstairs.group_id, player_ids_to_add=[downstairs.player_ids[name]]
        ),
    )


async def _leave(
    scenario: Scenario, downstairs: _Downstairs, name: str, way_out: str = "member list"
) -> None:
    """
    Take a speaker out of the group.

    :param way_out: How that is done, one of WAYS_OUT.
    """
    players, player_id = scenario.mass.players, downstairs.player_ids[name]
    await _run(
        scenario,
        players.cmd_ungroup(player_id)
        if way_out == "ungroup"
        else players.cmd_set_members(downstairs.group_id, player_ids_to_remove=[player_id]),
    )


async def _put_on_a_plug(
    scenario: Scenario, downstairs: _Downstairs, name: str
) -> FakePowerControl:
    """Put a speaker on a smart plug that cuts its power, and return the plug, which is on."""
    plug = await scenario.add_power_control(f"switch.{name}_plug", f"{name} plug", powered=True)
    player_id = downstairs.player_ids[name]
    await scenario.configure_player(player_id, power_control=plug.control_id)
    # this setting is offered once the plug is the power control of the player
    await scenario.configure_player(player_id, power_control_cuts_power=True)
    return plug


def _members(scenario: Scenario, downstairs: _Downstairs) -> set[str]:
    """Return the names of the members the group lists."""
    listed = _state(scenario, downstairs.group_id).group_members
    return {name for name, player_id in downstairs.player_ids.items() if player_id in listed}


def _playing(scenario: Scenario, downstairs: _Downstairs) -> set[str]:
    """Return the names of the speakers that play what the group plays."""
    return {
        name
        for name, player_id in downstairs.player_ids.items()
        if _plays_along(scenario, downstairs.group_id, player_id)
    }


@pytest.mark.parametrize("start", NEXT_STARTS)
@pytest.mark.parametrize("group", ["idle", "playing"])
async def test_a_speaker_that_joined_a_universal_group_plays_along_at_every_start(
    scenario: Scenario, group: str, start: str
) -> None:
    """
    A speaker that joins a universal group stays in it, next to its configured members.

    Den joins Downstairs, which is configured with Kitchen and Office, while it is idle or
    plays. Den plays along, and gets everything Downstairs starts afterwards as well.

    :param group: What Downstairs does when Den joins.
    :param start: What makes Downstairs start anew.
    """
    downstairs = await _downstairs(scenario, KITCHEN, OFFICE)
    if group == "playing":
        await _play(scenario, downstairs)
        await _join(scenario, downstairs, DEN)
    else:
        await _join(scenario, downstairs, DEN)
        await _play(scenario, downstairs)
    assert _playing(scenario, downstairs) == {KITCHEN, OFFICE, DEN}

    streams = await _start_anew(scenario, downstairs, start)

    assert streams == dict.fromkeys(SPEAKERS, 2 if start == "announcement" else 1)
    assert _members(scenario, downstairs) == {KITCHEN, OFFICE, DEN}
    await _stop(scenario, downstairs.group_id)


@pytest.mark.parametrize("start", NEXT_STARTS)
@pytest.mark.parametrize("way_out", WAYS_OUT)
async def test_a_speaker_that_left_a_universal_group_stays_out_at_every_start(
    scenario: Scenario, way_out: str, start: str
) -> None:
    """
    A configured member leaves a universal group, which plays on without it and leaves it out.

    Downstairs plays on Kitchen, Office and Den, and any of them can leave it. Den is taken out
    and stops, while Kitchen and Office play on. Den gets nothing of what Downstairs starts
    afterwards.

    :param way_out: How Den is taken out.
    :param start: What makes Downstairs start anew.
    """
    downstairs = await _downstairs(scenario, *SPEAKERS)
    await _play(scenario, downstairs)
    others = [downstairs.speakers[name] for name in (KITCHEN, OFFICE)]
    for speaker in others:
        speaker.commands.clear()

    await _leave(scenario, downstairs, DEN, way_out)

    assert _state(scenario, downstairs.player_ids[DEN]).playback_state == PlaybackState.IDLE
    assert _playing(scenario, downstairs) == {KITCHEN, OFFICE}
    assert [speaker.commands for speaker in others] == [[], []]

    streams = await _start_anew(scenario, downstairs, start)

    played = 2 if start == "announcement" else 1
    assert streams == {KITCHEN: played, OFFICE: played, DEN: 0}
    assert _members(scenario, downstairs) == {KITCHEN, OFFICE}
    assert _state(scenario, downstairs.group_id).static_group_members == []
    await _stop(scenario, downstairs.group_id)


@pytest.mark.parametrize("way_out", WAYS_OUT)
async def test_a_speaker_that_leaves_an_idle_universal_group_plays_its_own_music_on(
    scenario: Scenario, way_out: str
) -> None:
    """
    A speaker that plays music of its own plays on when it leaves a universal group.

    :param way_out: How Den is taken out of Downstairs, which is idle.
    """
    downstairs = await _downstairs(scenario, *SPEAKERS)
    den_id = downstairs.player_ids[DEN]
    await scenario.play(den_id)

    await _leave(scenario, downstairs, DEN, way_out)

    assert _members(scenario, downstairs) == {KITCHEN, OFFICE}
    assert _state(scenario, den_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, den_id)


async def test_a_universal_group_created_without_members_plays_on_those_that_joined(
    scenario: Scenario,
) -> None:
    """A universal group that is configured without members plays once speakers joined it."""
    downstairs = await _downstairs(scenario)
    await _join(scenario, downstairs, KITCHEN)
    await _join(scenario, downstairs, DEN)

    await _play(scenario, downstairs)

    assert _playing(scenario, downstairs) == {KITCHEN, DEN}
    await _stop(scenario, downstairs.group_id)


async def test_a_universal_group_with_a_fixed_member_list_keeps_its_configured_members(
    scenario: Scenario,
) -> None:
    """
    No speaker joins or leaves a universal group with a fixed member list.

    Downstairs plays on Kitchen and Office. Den can not join it and Office can not be taken
    out. An ungroup of Office stops Downstairs, which plays on both again at its next start.
    """
    downstairs = await _downstairs(scenario, KITCHEN, OFFICE, dynamic=False)
    group_id, player_ids = downstairs.group_id, downstairs.player_ids
    await _play(scenario, downstairs)
    players = scenario.mass.players

    with pytest.raises(UnsupportedFeaturedException):
        await players.cmd_set_members(group_id, player_ids_to_add=[player_ids[DEN]])
    with pytest.raises(UnsupportedFeaturedException):
        await players.cmd_set_members(group_id, player_ids_to_remove=[player_ids[OFFICE]])
    assert _playing(scenario, downstairs) == {KITCHEN, OFFICE}

    await _leave(scenario, downstairs, OFFICE, "ungroup")
    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE
    assert _playing(scenario, downstairs) == set()

    await _run(scenario, players.cmd_play(group_id))
    assert _playing(scenario, downstairs) == {KITCHEN, OFFICE}
    assert _state(scenario, group_id).static_group_members == [
        player_ids[KITCHEN],
        player_ids[OFFICE],
    ]
    await _stop(scenario, group_id)


@pytest.mark.parametrize("dynamic", [True, False], ids=["members can change", "fixed member list"])
@pytest.mark.parametrize("away", ["offline", "drops off", "is switched off"])
async def test_a_member_that_can_not_be_reached_keeps_its_place_in_a_universal_group(
    scenario: Scenario, away: str, dynamic: bool
) -> None:
    """
    A universal group plays without a member that can not be reached, and on it once it is back.

    Den is offline when Downstairs starts, or goes while Downstairs plays: it drops off the
    network, or the smart plug that cuts its power is switched off. Downstairs plays on Kitchen
    and Office. Den comes back, and plays along from the next start of Downstairs on.

    :param away: Why Den can not be reached.
    :param dynamic: Whether the members of Downstairs can change.
    """
    downstairs = await _downstairs(scenario, *SPEAKERS, dynamic=dynamic)
    den = downstairs.speakers[DEN]
    plug = None
    if away == "is switched off":
        plug = await _put_on_a_plug(scenario, downstairs, DEN)
    if away == "offline":
        await scenario.report(den, available=False)
    await _play(scenario, downstairs)
    if plug is not None:
        await scenario.switch(plug, False)
        await scenario.unregister(den)
        await scenario.advance(EXTERNAL_POWER_OFF_STOP_DELAY)
    elif away == "drops off":
        await scenario.report(den, available=False)
    await scenario.idle()
    # a fixed group goes on listing Den, which last reported that it plays
    assert _playing(scenario, downstairs) >= {KITCHEN, OFFICE}

    if plug is not None:
        await scenario.switch(plug, True)
        await _come_back(scenario, den)
    else:
        await scenario.report(den, available=True)
    await scenario.idle()
    streams = await _start_anew(scenario, downstairs, "next track")

    assert streams == dict.fromkeys(SPEAKERS, 1)
    assert _playing(scenario, downstairs) == {KITCHEN, OFFICE, DEN}
    await _stop(scenario, downstairs.group_id)


async def test_a_member_that_drops_off_a_universal_group_that_is_on_keeps_its_place(
    scenario: Scenario,
) -> None:
    """
    A universal group that is switched on keeps the place of a member while it plays nothing.

    Downstairs has a power control, and is on when Den drops off the network. Den comes back,
    and plays along when Downstairs is played.
    """
    downstairs = await _downstairs(scenario, *SPEAKERS)
    await scenario.configure_player(downstairs.group_id, power_control=PLAYER_CONTROL_FAKE)
    await _run(scenario, scenario.mass.players.cmd_power(downstairs.group_id, True))
    await scenario.report(downstairs.speakers[DEN], available=False)
    await scenario.idle()
    assert _members(scenario, downstairs) == {KITCHEN, OFFICE}

    await scenario.report(downstairs.speakers[DEN], available=True)
    await _play(scenario, downstairs)

    assert _playing(scenario, downstairs) == {KITCHEN, OFFICE, DEN}
    await _run(scenario, scenario.mass.players.cmd_power(downstairs.group_id, False))


async def test_an_offline_member_that_is_taken_out_of_a_universal_group_stays_out(
    scenario: Scenario,
) -> None:
    """
    A member the user takes out while it is offline is not back once it can be reached again.

    Den is offline when it is taken out of Downstairs, which is idle. Den comes back, and
    Downstairs plays on Kitchen and Office.
    """
    downstairs = await _downstairs(scenario, *SPEAKERS)
    await scenario.report(downstairs.speakers[DEN], available=False)
    await _leave(scenario, downstairs, DEN)

    await scenario.report(downstairs.speakers[DEN], available=True)
    await _play(scenario, downstairs)

    assert _playing(scenario, downstairs) == _members(scenario, downstairs) == {KITCHEN, OFFICE}
    await _stop(scenario, downstairs.group_id)


@pytest.mark.parametrize("change", ["restart", "saved settings"])
async def test_a_universal_group_is_back_to_its_configured_members(
    scenario: Scenario, change: str
) -> None:
    """
    A restart of the server or a save of its settings undoes who joined and left.

    Den joined Downstairs, which is configured with Kitchen and Office, and Office left it.

    :param change: What brings the configured members back.
    """
    downstairs = await _downstairs(scenario, KITCHEN, OFFICE)
    await _join(scenario, downstairs, DEN)
    await _leave(scenario, downstairs, OFFICE)
    assert _members(scenario, downstairs) == {KITCHEN, DEN}

    if change == "restart":
        await scenario.restart()
    else:
        await scenario.configure_player(downstairs.group_id, name="Ground floor")
    await scenario.idle()

    assert _members(scenario, downstairs) == {KITCHEN, OFFICE}
    await _play(scenario, downstairs)
    assert _playing(scenario, downstairs) == {KITCHEN, OFFICE}
    await _stop(scenario, downstairs.group_id)


async def test_settings_saved_while_a_universal_group_plays_only_change_members_that_were_edited(
    scenario: Scenario,
) -> None:
    """
    A save of the settings of a universal group that plays only changes members the user edited.

    Den joined Downstairs, which plays on Kitchen and Den. The user renames Downstairs: Den
    still plays along, also at the next start. The user then configures Office as the only
    member: Downstairs plays on as it does, and on Office alone from its next start on.
    """
    downstairs = await _downstairs(scenario, KITCHEN)
    await _join(scenario, downstairs, DEN)
    await _play(scenario, downstairs)

    await scenario.configure_player(downstairs.group_id, name="Ground floor")
    await scenario.idle()
    await _start_anew(scenario, downstairs, "other music")
    assert _playing(scenario, downstairs) == {KITCHEN, DEN}

    await scenario.configure_player(
        downstairs.group_id, **{CONF_GROUP_MEMBERS: [downstairs.player_ids[OFFICE]]}
    )
    await scenario.idle()
    assert _playing(scenario, downstairs) == {KITCHEN, DEN}
    await _start_anew(scenario, downstairs, "other music")
    assert _playing(scenario, downstairs) == {OFFICE}
    await _stop(scenario, downstairs.group_id)


async def test_a_universal_group_that_is_switched_on_has_its_configured_members_back(
    scenario: Scenario,
) -> None:
    """
    A power on of a universal group brings back the configured members that left it.

    Downstairs has a power control. While it is on, Den joins it and Office, a configured
    member, leaves it. It plays without Office, and lists it again once it is switched off.
    Switched on again, it has Office back next to Den.
    """
    downstairs = await _downstairs(scenario, KITCHEN, OFFICE)
    group_id, players = downstairs.group_id, scenario.mass.players
    await scenario.configure_player(group_id, power_control=PLAYER_CONTROL_FAKE)
    await _run(scenario, players.cmd_power(group_id, True))
    await _join(scenario, downstairs, DEN)
    await _leave(scenario, downstairs, OFFICE)

    await _play(scenario, downstairs)
    assert _playing(scenario, downstairs) == {KITCHEN, DEN}
    await _run(scenario, players.cmd_power(group_id, False))
    assert _members(scenario, downstairs) == {KITCHEN, OFFICE, DEN}

    await _run(scenario, players.cmd_power(group_id, True))
    assert _members(scenario, downstairs) == {KITCHEN, OFFICE, DEN}
    await _run(scenario, players.cmd_power(group_id, False))


async def test_a_universal_group_that_is_switched_on_switches_on_a_configured_member_that_left(
    scenario: Scenario,
) -> None:
    """
    A power on of a universal group switches on the plug of a configured member that left it.

    Downstairs has a power control, and Office is on a smart plug that cuts its power. The user
    switches Office off while Downstairs plays: Office leaves it, and Kitchen plays on. The user
    then switches Downstairs off and on again. That switches the plug on, and Office plays along
    when Downstairs is played.
    """
    downstairs = await _downstairs(scenario, KITCHEN, OFFICE)
    group_id, players = downstairs.group_id, scenario.mass.players
    office = downstairs.speakers[OFFICE]
    plug = await _put_on_a_plug(scenario, downstairs, OFFICE)
    await scenario.configure_player(group_id, power_control=PLAYER_CONTROL_FAKE)
    await _play(scenario, downstairs)
    await _run(scenario, players.cmd_power(downstairs.player_ids[OFFICE], False))
    await scenario.unregister(office)
    await scenario.idle()
    assert _playing(scenario, downstairs) == _members(scenario, downstairs) == {KITCHEN}

    await _run(scenario, players.cmd_power(group_id, False))
    power_on = await scenario.command(players.cmd_power(group_id, True))
    assert plug.commands == [False, True]
    await _come_back(scenario, office)
    await power_on
    await _play(scenario, downstairs)

    assert _playing(scenario, downstairs) == _members(scenario, downstairs) == {KITCHEN, OFFICE}
    await _run(scenario, players.cmd_power(group_id, False))


async def test_a_universal_group_plays_on_without_a_speaker_another_group_takes(
    scenario: Scenario,
) -> None:
    """
    A universal group only lets go of the speaker that another group starts to play on.

    Downstairs plays on Kitchen, Office and Den, and Upstairs, a universal group of Den, starts.
    Kitchen and Office play on, and Den has left Downstairs.
    """
    downstairs = await _downstairs(scenario, *SPEAKERS)
    await _play(scenario, downstairs)
    others = [downstairs.speakers[name] for name in (KITCHEN, OFFICE)]
    for speaker in others:
        speaker.commands.clear()
    upstairs = await scenario.mass.players.create_group_player(
        "universal_group", "Upstairs", [downstairs.player_ids[DEN]]
    )

    await scenario.play(upstairs.player_id)
    await scenario.advance(10)

    assert _plays_along(scenario, upstairs.player_id, downstairs.player_ids[DEN])
    assert _playing(scenario, downstairs) == _members(scenario, downstairs) == {KITCHEN, OFFICE}
    assert [speaker.commands for speaker in others] == [[], []]
    await _stop(scenario, upstairs.player_id)
    await _stop(scenario, downstairs.group_id)


@pytest.mark.parametrize("group_type", ["universal_group", "sync_group"])
async def test_a_group_keeps_its_speakers_when_a_universal_group_takes_all_of_them(
    scenario: Scenario, group_type: str
) -> None:
    """
    A group whose members can change is not left empty by a universal group that takes them all.

    Downstairs plays on Kitchen and Office when Everywhere, a universal group of all speakers,
    starts. Downstairs stops and keeps both as its members, and plays on both again later.

    :param group_type: The type of Downstairs.
    """
    downstairs = await _downstairs(scenario, KITCHEN, OFFICE, group_type=group_type)
    if group_type == "sync_group":
        await scenario.mass.config._create_provider_instance("universal_group", {})
    everywhere = await scenario.mass.players.create_group_player(
        "universal_group", "Everywhere", list(downstairs.player_ids.values())
    )
    await scenario.play(downstairs.group_id)
    await scenario.idle()

    await scenario.play(everywhere.player_id)
    await scenario.idle()

    assert _state(scenario, downstairs.group_id).playback_state == PlaybackState.IDLE
    assert _members(scenario, downstairs) == {KITCHEN, OFFICE}
    await _stop(scenario, everywhere.player_id)
    await scenario.play(downstairs.group_id)
    await scenario.idle()
    assert _playing(scenario, downstairs) == {KITCHEN, OFFICE}
    await _stop(scenario, downstairs.group_id)


@pytest.mark.parametrize("clip", ["plays", "fails"])
async def test_a_member_returns_to_its_universal_group_after_an_announcement(
    scenario: Scenario, clip: str
) -> None:
    """
    An announcement to a member of a universal group plays on that member alone.

    Downstairs plays on Kitchen, Office and Den. Office leaves it for the announcement, while
    Kitchen and Den play on, and is a member again afterwards, also when the clip fails.

    :param clip: What the clip does.
    """
    downstairs = await _downstairs(scenario, *SPEAKERS)
    office, office_id = downstairs.speakers[OFFICE], downstairs.player_ids[OFFICE]
    await _play(scenario, downstairs)
    others = [downstairs.speakers[name] for name in (KITCHEN, DEN)]
    for speaker in downstairs.speakers.values():
        speaker.commands.clear()
    play_media = office.play_media

    async def _refuse_a_clip(media: PlayerMedia) -> None:
        if media.media_type == MediaType.ANNOUNCEMENT and clip == "fails":
            raise PlayerCommandFailed("The speaker refuses the clip")
        await play_media(media)

    with (
        patch.object(office, "play_media", side_effect=_refuse_a_clip),
        _clips_play_out(scenario, None, [office]),
    ):
        announcement = await scenario.command(
            scenario.mass.players.play_announcement(
                office_id, url="http://clip.invalid/announcement.wav", pre_announce=False
            )
        )
        await scenario.advance(20)
        if clip == "fails":
            with pytest.raises(PlayerCommandFailed):
                await announcement
        else:
            await announcement
    await scenario.idle()

    played = [command[1].media_type for command in office.commands if command[0] == "play_media"]
    assert played == [
        *([MediaType.ANNOUNCEMENT] if clip == "plays" else []),
        MediaType.FLOW_STREAM,
    ]
    assert [speaker.commands for speaker in others] == [[], []]
    assert _playing(scenario, downstairs) == {KITCHEN, OFFICE, DEN}
    await _start_anew(scenario, downstairs, "next track")
    assert _playing(scenario, downstairs) == {KITCHEN, OFFICE, DEN}
    await _stop(scenario, downstairs.group_id)
