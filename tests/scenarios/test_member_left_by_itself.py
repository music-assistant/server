"""A member that leaves the leader of a sync group outside Music Assistant."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from music_assistant_models.constants import PLAYER_CONTROL_FAKE
from music_assistant_models.enums import IdentifierType, PlaybackState, PlayerFeature
from music_assistant_models.errors import PlayerUnavailableError
from music_assistant_models.player import PlayerSource

from music_assistant.models.player_protocol import PlayerProtocol

from .harness import DEFAULT_FEATURES, FakeProtocol, Scenario

if TYPE_CHECKING:
    from music_assistant_models.player import Player as PlayerState

GROUPING = frozenset({*DEFAULT_FEATURES, PlayerFeature.SET_MEMBERS})


def _device(number: int) -> dict[IdentifierType, str]:
    """Return the identifiers of one device of the scenario."""
    return {
        IdentifierType.MAC_ADDRESS: f"00:11:22:33:44:{number:02x}",
        IdentifierType.IP_ADDRESS: f"192.168.1.{number}",
    }


def _player_id(scenario: Scenario, protocol: FakeProtocol) -> str:
    """Return the id of the player a protocol is attached to."""
    player_id = scenario.player_of(protocol)
    assert player_id is not None
    return player_id


def _state(scenario: Scenario, player_id: str) -> PlayerState:
    """Return the state a player publishes."""
    state = scenario.player(player_id)
    assert state is not None
    return state


async def _playing_group(
    scenario: Scenario, domain: str = "sonos", *, dynamic: bool = True
) -> tuple[FakeProtocol, FakeProtocol, FakeProtocol, str]:
    """
    Play a sync group of the speakers Kitchen, Office and Den of one make.

    Kitchen leads.

    :param domain: The provider of the speakers.
    :param dynamic: Whether the members of the group can change.
    :return: The protocols of Kitchen, Office and Den, and the id of the group.
    """
    provider = await scenario.add_provider(domain)
    ids = [f"{domain}_kitchen", f"{domain}_office", f"{domain}_den"]
    kitchen, office, den = (
        provider.protocol(
            protocol_id,
            name,
            identifiers=_device(number),
            supported_features=set(GROUPING),
            can_group_with={other for other in ids if other != protocol_id},
        )
        for number, (protocol_id, name) in enumerate(
            zip(ids, ["Kitchen", "Office", "Den"], strict=True), start=10
        )
    )
    for speaker in (kitchen, office, den):
        await scenario.register(speaker)
    await scenario.idle()
    group = await scenario.mass.players.create_group_player(
        "sync_group",
        "Downstairs",
        [_player_id(scenario, x) for x in (kitchen, office, den)],
        dynamic=dynamic,
    )
    group_id = group.player_id
    await scenario.play(group_id)
    await scenario.idle()
    assert _state(scenario, group_id).group_members == [
        _player_id(scenario, x) for x in (kitchen, office, den)
    ]
    return kitchen, office, den, group_id


async def _leave_at_the_device(
    scenario: Scenario, leader: FakeProtocol, member: FakeProtocol, **member_state: object
) -> None:
    """
    Let a member leave its leader at the device, the way the vendor's app takes it out.

    :param leader: The protocol of the leader, which reports its group without the member.
    :param member: The protocol of the member.
    :param member_state: What the member reports after it left; by default it stops.
    """
    await scenario.report(
        leader, group_members=[x for x in leader.group_members if x != member.protocol_id]
    )
    await scenario.report(
        member, **(member_state or {"playback_state": PlaybackState.IDLE, "current_media": None})
    )
    # past any debounce of the group
    await scenario.advance(5)
    await scenario.idle()


async def _come_back(scenario: Scenario, speaker: FakeProtocol, **state: object) -> None:
    """
    Let a speaker that dropped off the network come back, and let its group take it.

    :param speaker: The protocol of the speaker.
    :param state: What it reports once it is back; by default it is at rest.
    """
    await scenario.report(
        speaker,
        available=True,
        group_members=[],
        **(state or {"playback_state": PlaybackState.IDLE, "current_media": None}),
    )
    # past any debounce of the group
    await scenario.advance(5)
    await scenario.idle()


async def _switch_on_at_rest(scenario: Scenario, group_id: str) -> None:
    """Switch a group on that plays and has Fake power control, and stop what it plays."""
    await scenario.configure_player(group_id, power_control=PLAYER_CONTROL_FAKE)
    await scenario.mass.players.cmd_power(group_id, True)
    await _stop(scenario, group_id)


async def _switch_off(scenario: Scenario, group_id: str) -> None:
    """Switch a group off that was switched on, and let that run out."""
    switch_off = await scenario.command(scenario.mass.players.cmd_power(group_id, False))
    await scenario.advance(10)
    await switch_off
    await scenario.idle()


async def _stop(scenario: Scenario, player_id: str) -> None:
    """Stop a player and let the stop run out."""
    stop = await scenario.command(scenario.mass.players.cmd_stop(player_id))
    await scenario.advance(10)
    await stop
    await scenario.idle()


async def _playing_group_whose_soundbar_left_for_its_tv(
    scenario: Scenario,
) -> tuple[FakeProtocol, FakeProtocol, FakeProtocol, str]:
    """
    Play a dynamic sync group of Kitchen, Office and the soundbar Den, which leaves for its TV.

    Kitchen leads. Den switches to its TV input at the device and leaves the group of Kitchen
    by itself, as a Sonos soundbar does when its TV turns on. A Home Assistant automation
    ungroups it afterwards.

    :return: The protocols of Kitchen, Office and Den, and the id of the group.
    """
    kitchen, office, den, group_id = await _playing_group(scenario)
    den.supported_features.add(PlayerFeature.SELECT_SOURCE)
    await scenario.report(den, source_list=[PlayerSource(id="tv", name="TV", is_input=True)])
    await _leave_at_the_device(
        scenario, kitchen, den, playback_state=PlaybackState.PLAYING, active_source="tv"
    )
    await scenario.mass.players.cmd_ungroup(_player_id(scenario, den))
    await scenario.idle()
    for speaker in (kitchen, office, den):
        speaker.commands.clear()
    return kitchen, office, den, group_id


async def test_a_soundbar_that_left_for_its_tv_stays_on_it_when_the_group_plays_again(
    scenario: Scenario,
) -> None:
    """Playing the group again leaves the soundbar on its TV, out of the group."""
    kitchen, _office, den, group_id = await _playing_group_whose_soundbar_left_for_its_tv(scenario)

    await scenario.play(group_id)
    await scenario.idle()

    assert ("set_members", ["sonos_den"], None) not in kitchen.commands
    assert den.commands == []
    assert (den.playback_state, den.active_source) == (PlaybackState.PLAYING, "tv")
    assert _player_id(scenario, den) not in _state(scenario, group_id).group_members
    await _stop(scenario, group_id)


async def test_a_group_whose_other_members_are_ungrouped_ends_without_the_soundbar(
    scenario: Scenario,
) -> None:
    """
    Ungrouping the other members, the leader last, ends the group; the soundbar plays its TV on.

    Ungrouping the soundbar afterwards leaves it on its TV as well.
    """
    kitchen, office, den, group_id = await _playing_group_whose_soundbar_left_for_its_tv(scenario)
    players = scenario.mass.players

    await players.cmd_ungroup(_player_id(scenario, office))
    await scenario.idle()
    await players.cmd_ungroup(_player_id(scenario, kitchen))
    await scenario.advance(10)
    await scenario.idle()

    assert _player_id(scenario, den) not in _state(scenario, group_id).group_members
    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE
    await players.cmd_ungroup(_player_id(scenario, den))
    await scenario.idle()
    assert den.commands == []
    assert (den.playback_state, den.active_source) == (PlaybackState.PLAYING, "tv")


@pytest.mark.parametrize("domain", ["sonos", "sendspin"])
async def test_a_member_taken_out_at_the_device_is_not_taken_back_on_a_new_play(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, domain: str
) -> None:
    """
    A member taken out of its leader in the vendor's app stays out when the group plays again.

    A Sendspin speaker that leaves its group says so itself.

    :param domain: The make of the speakers.
    """
    kitchen, office, _den, group_id = await _playing_group(scenario, domain)
    monkeypatch.setattr(
        FakeProtocol,
        "left_group_by_itself",
        property(lambda protocol: domain == "sendspin" and protocol is office),
    )
    await _leave_at_the_device(scenario, kitchen, office)
    kitchen.commands.clear()
    office.commands.clear()

    await scenario.play(group_id)
    await scenario.idle()

    assert ("set_members", [office.protocol_id], None) not in kitchen.commands
    assert office.commands == []
    assert _player_id(scenario, office) not in _state(scenario, group_id).group_members
    await _stop(scenario, group_id)


async def test_a_member_taken_out_at_the_device_does_not_lead_once_the_leader_leaves(
    scenario: Scenario,
) -> None:
    """
    The group plays on under a member that is still in it once its leader is taken out.

    The member that was taken out in the vendor's app stays out and silent.
    """
    kitchen, office, den, group_id = await _playing_group(scenario)
    await _leave_at_the_device(scenario, kitchen, office)
    office.commands.clear()

    await scenario.mass.players.cmd_ungroup(_player_id(scenario, kitchen))
    await scenario.advance(10)
    await scenario.idle()

    assert office.commands == []
    assert office.playback_state == PlaybackState.IDLE
    assert den.playback_state == PlaybackState.PLAYING
    assert _state(scenario, group_id).group_members == [_player_id(scenario, den)]
    await _stop(scenario, group_id)


async def test_a_member_taken_out_at_the_device_joins_again_once_the_user_adds_it(
    scenario: Scenario,
) -> None:
    """A member taken out of its leader in the vendor's app joins it again when added."""
    kitchen, office, _den, group_id = await _playing_group(scenario)
    office_id = _player_id(scenario, office)
    await _leave_at_the_device(scenario, kitchen, office)
    kitchen.commands.clear()

    await scenario.mass.players.cmd_set_members(group_id, player_ids_to_add=[office_id])
    await scenario.idle()

    assert kitchen.commands == [("set_members", ["sonos_office"], None)]
    assert _state(scenario, office_id).synced_to == _player_id(scenario, kitchen)
    assert office_id in _state(scenario, group_id).group_members
    await _stop(scenario, group_id)


async def test_the_members_follow_the_member_that_leads_once_the_leader_is_taken_out(
    scenario: Scenario,
) -> None:
    """Taking the leader out in Music Assistant re-forms the group on all of its other members."""
    kitchen, office, den, group_id = await _playing_group(scenario)
    office_id, den_id = _player_id(scenario, office), _player_id(scenario, den)

    await scenario.mass.players.cmd_ungroup(_player_id(scenario, kitchen))
    await scenario.advance(10)
    await scenario.idle()

    assert _state(scenario, group_id).group_members == [office_id, den_id]
    assert _state(scenario, den_id).synced_to == office_id
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)
    assert kitchen.playback_state == PlaybackState.IDLE


async def test_a_member_that_follows_its_leader_onto_airplay_stays_in_the_group(
    scenario: Scenario,
) -> None:
    """
    Members that move from the native group to AirPlay with their leader stay in the group.

    Kitchen leads Office natively. Patio, which only has AirPlay, joins: Kitchen hands its
    output over to AirPlay, Office follows over its own AirPlay receiver and its native
    group is released.
    """
    sonos = await scenario.add_provider("sonos")
    airplay = await scenario.add_provider("airplay")
    kitchen = sonos.protocol(
        "sonos_kitchen",
        "Kitchen",
        identifiers=_device(80),
        supported_features=set(GROUPING),
        can_group_with={"sonos_office"},
        native_grouping_requires_own_stream=True,
    )
    office = sonos.protocol(
        "sonos_office",
        "Office",
        identifiers=_device(81),
        supported_features=set(GROUPING),
        can_group_with={"sonos_kitchen"},
        native_grouping_requires_own_stream=True,
    )
    kitchen_airplay = airplay.protocol(
        "airplay_kitchen",
        "Kitchen",
        role="audio",
        identifiers=_device(80),
        supported_features=set(GROUPING),
        can_group_with={"airplay_office", "airplay_patio"},
    )
    office_airplay = airplay.protocol(
        "airplay_office", "Office", role="audio", identifiers=_device(81)
    )
    patio = airplay.protocol("airplay_patio", "Patio", identifiers=_device(82))
    for protocol in (kitchen, office, kitchen_airplay, office_airplay, patio):
        await scenario.register(protocol)
    await scenario.idle()
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    patio_id = _player_id(scenario, patio)
    group = await scenario.mass.players.create_group_player(
        "sync_group", "Downstairs", [kitchen_id, office_id], dynamic=True
    )
    group_id = group.player_id
    await scenario.play(group_id)
    await scenario.idle()

    await scenario.mass.players.cmd_set_members(group_id, player_ids_to_add=[patio_id])
    await scenario.advance(5)
    await scenario.idle()
    assert kitchen.group_members == []
    assert _state(scenario, office_id).synced_to == kitchen_id
    await _stop(scenario, group_id)
    await scenario.play(group_id)
    await scenario.idle()

    assert set(_state(scenario, group_id).group_members) == {kitchen_id, office_id, patio_id}
    assert _state(scenario, office_id).synced_to == kitchen_id
    await _stop(scenario, group_id)


async def test_a_member_that_rejoins_by_itself_is_taken_back_on_a_new_play(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    An AirPlay member that lost its stream and is on its way back stays in the group.

    Its leader lets it go; playing the group again takes it back.
    """
    kitchen, office, _den, group_id = await _playing_group(scenario, "airplay")
    monkeypatch.setattr(
        FakeProtocol, "rejoins_group", lambda protocol, _group_id: protocol is office
    )
    await _leave_at_the_device(scenario, kitchen, office)
    kitchen.commands.clear()

    await scenario.play(group_id)
    await scenario.idle()

    assert ("set_members", ["airplay_office"], None) in kitchen.commands
    assert _player_id(scenario, office) in _state(scenario, group_id).group_members
    await _stop(scenario, group_id)


@pytest.mark.parametrize("still_listed", [True, False])
async def test_a_member_that_drops_off_the_network_is_taken_back_once_it_is_back(
    scenario: Scenario, still_listed: bool
) -> None:
    """
    A member that drops off the network stays in the group, and joins it once it is back.

    The group plays on meanwhile. It goes the same way when the member drops off once more.

    :param still_listed: Whether its leader still holds the member when that reports it is gone.
    """
    kitchen, office, _den, group_id = await _playing_group(scenario)
    office_id = _player_id(scenario, office)
    for _outage in range(2):
        if not still_listed:
            await scenario.report(
                kitchen, group_members=[x for x in kitchen.group_members if x != office.protocol_id]
            )
            await scenario.advance(0.5)
        await scenario.report(office, available=False)
        await scenario.advance(5)
        await scenario.idle()
        assert office_id not in _state(scenario, group_id).group_members
        kitchen.commands.clear()

        await _come_back(scenario, office)

        assert kitchen.commands == [("set_members", ["sonos_office"], None)]
        assert _state(scenario, office_id).synced_to == _player_id(scenario, kitchen)
        assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)


async def test_a_member_that_is_back_but_switched_off_joins_once_it_is_switched_on(
    scenario: Scenario,
) -> None:
    """A group does not switch a member on that was away, but takes it back once it is on."""
    kitchen, office, _den, group_id = await _playing_group(scenario)
    office_id = _player_id(scenario, office)
    await scenario.report(office, supported_features={*GROUPING, PlayerFeature.POWER}, powered=True)
    await scenario.report(office, available=False)
    await scenario.advance(5)
    kitchen.commands.clear()

    await _come_back(
        scenario, office, playback_state=PlaybackState.IDLE, current_media=None, powered=False
    )
    await scenario.report(kitchen, volume_level=20)
    await scenario.advance(5)
    assert kitchen.commands == []
    assert _state(scenario, office_id).powered is False

    await scenario.report(office, powered=True)
    await scenario.report(kitchen, volume_level=21)
    await scenario.advance(5)
    assert kitchen.commands == [("set_members", ["sonos_office"], None)]
    assert _state(scenario, office_id).synced_to == _player_id(scenario, kitchen)
    await _stop(scenario, group_id)


@pytest.mark.parametrize("dynamic", [True, False])
@pytest.mark.parametrize("restarted", [True, False])
async def test_a_member_its_leader_let_go_is_judged_once_it_tells_itself_what_happened(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, dynamic: bool, restarted: bool
) -> None:
    """
    A member that restarted plays along again; one that was taken out at the device stays out.

    The leader lets it go in both cases, seconds before the member itself says anything: it
    loses its old connection and comes back, or reports that it follows no one any more.

    :param dynamic: Whether the members of the group can change.
    :param restarted: Whether the device of the member restarted.
    """
    silent: set[str] = set()
    derived = PlayerProtocol.synced_to
    monkeypatch.setattr(
        FakeProtocol,
        "synced_to",
        property(
            lambda protocol: (
                "sonos_kitchen"
                if protocol.protocol_id in silent
                else derived.__get__(protocol, FakeProtocol)
            )
        ),
    )
    kitchen, office, den, group_id = await _playing_group(scenario, dynamic=dynamic)
    office_id = _player_id(scenario, office)
    silent.add(office.protocol_id)
    await scenario.report(kitchen, group_members=[kitchen.protocol_id, den.protocol_id])
    await scenario.advance(10)
    kitchen.commands.clear()

    silent.clear()
    if restarted:
        await scenario.report(office, available=False)
        await scenario.advance(5)
        await _come_back(scenario, office)
    else:
        await scenario.report(office, playback_state=PlaybackState.IDLE, current_media=None)
        await scenario.advance(5)
        # the leader reports on, as at a change of volume or track
        await scenario.report(kitchen, volume_level=30)
        await scenario.advance(5)
        await scenario.idle()

    assert (("set_members", ["sonos_office"], None) in kitchen.commands) is restarted
    leader_id = _player_id(scenario, kitchen) if restarted else None
    assert _state(scenario, office_id).synced_to == leader_id
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)
    is_member = office_id in _state(scenario, group_id).group_members
    assert is_member is (restarted or not dynamic)


@pytest.mark.parametrize("plays_on", [True, False])
async def test_a_leader_that_drops_off_the_network_is_taken_back_once_it_is_back(
    scenario: Scenario, plays_on: bool
) -> None:
    """
    A leader that drops off the network follows the member that leads by then once it is back.

    :param plays_on: Whether it plays the music of the group by itself then, as on Snapcast.
    """
    kitchen, office, den, group_id = await _playing_group(scenario)
    office_id = _player_id(scenario, office)
    media = kitchen.current_media
    assert media is not None
    scenario.expect_log("is not available")
    await scenario.report(kitchen, available=False)
    await scenario.advance(5)
    await scenario.idle()
    assert _state(scenario, group_id).group_members == [office_id, _player_id(scenario, den)]

    playing: dict[str, object] = {
        "playback_state": PlaybackState.PLAYING,
        "current_media": media,
        "active_source": media.source_id,
    }
    await _come_back(scenario, kitchen, **(playing if plays_on else {}))

    assert _state(scenario, _player_id(scenario, kitchen)).synced_to == office_id
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)


async def test_a_leader_that_can_not_hand_over_any_more_keeps_its_place(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leader whose protocol takes no command once it is off the network stays in the group."""
    monkeypatch.setattr(FakeProtocol, "can_hand_over_session", property(lambda _: True))
    kitchen, office, den, group_id = await _playing_group(scenario)
    refused = AsyncMock(side_effect=PlayerUnavailableError("Kitchen is not available"))
    scenario.expect_log("is not available")
    with monkeypatch.context() as patch:
        patch.setattr(kitchen, "set_members", refused)
        await scenario.report(kitchen, available=False)
        # past the end of what the group plays
        await scenario.advance(30)
    refused.assert_any_await(player_ids_to_remove=[kitchen.protocol_id])
    await _come_back(scenario, kitchen)

    await scenario.play(group_id)
    await scenario.idle()

    assert set(_state(scenario, group_id).group_members) == {
        _player_id(scenario, x) for x in (kitchen, office, den)
    }
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)


@pytest.mark.parametrize("at_rest", [False, True])
@pytest.mark.parametrize("leader_first", [True, False])
@pytest.mark.parametrize("still_grouped", [True, False])
async def test_a_group_whose_speakers_all_drop_off_the_network_plays_once_they_are_back(
    scenario: Scenario, at_rest: bool, leader_first: bool, still_grouped: bool
) -> None:
    """
    A group keeps its speakers when they all drop off the network, as when a router restarts.

    The same speaker leads it again.

    :param at_rest: Whether the group is switched on and at rest then, or plays.
    :param leader_first: Whether the leader is the first to drop off, or the last.
    :param still_grouped: Whether the leader's device holds the others again once they are back.
    """
    kitchen, office, den, group_id = await _playing_group(scenario)
    if at_rest:
        await _switch_on_at_rest(scenario, group_id)
    speakers = [kitchen, office, den] if leader_first else [den, office, kitchen]
    scenario.expect_log("is not available")
    for speaker in speakers:
        await scenario.report(speaker, available=False)
    await scenario.advance(5)
    await scenario.idle()
    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE
    for speaker in speakers:
        await _come_back(scenario, speaker)
    if still_grouped:
        await scenario.report(
            kitchen, group_members=[x.protocol_id for x in (kitchen, office, den)]
        )

    await scenario.play(group_id)
    await scenario.idle()

    assert _state(scenario, group_id).group_members == [
        _player_id(scenario, x) for x in (kitchen, office, den)
    ]
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await (_switch_off if at_rest else _stop)(scenario, group_id)


@pytest.mark.parametrize("away_before", [False, True])
async def test_a_speaker_off_the_network_is_taken_out_of_a_group_that_is_switched_on(
    scenario: Scenario, away_before: bool
) -> None:
    """
    A speaker the user takes out while it is off the network stays out once it is back.

    :param away_before: Whether it was gone, as all speakers, before the group was switched on.
    """
    kitchen, office, den, group_id = await _playing_group(scenario)
    kitchen_id = _player_id(scenario, kitchen)
    scenario.expect_log("is not available")
    if away_before:
        await _stop(scenario, group_id)
        for speaker in (kitchen, office, den):
            await scenario.report(speaker, available=False)
        await scenario.configure_player(group_id, power_control=PLAYER_CONTROL_FAKE)
        await scenario.mass.players.cmd_power(group_id, True)
    else:
        await _switch_on_at_rest(scenario, group_id)
        await scenario.report(kitchen, available=False)
    await scenario.advance(5)
    await scenario.idle()
    assert kitchen_id in _state(scenario, group_id).group_members

    await scenario.mass.players.cmd_set_members(group_id, player_ids_to_remove=[kitchen_id])
    await scenario.idle()
    assert kitchen_id not in _state(scenario, group_id).group_members
    for speaker in (kitchen, office, den):
        await _come_back(scenario, speaker)
    await scenario.play(group_id)
    await scenario.idle()

    assert _state(scenario, group_id).group_members == [
        _player_id(scenario, x) for x in (office, den)
    ]
    await _switch_off(scenario, group_id)


async def test_a_member_off_the_network_is_left_alone_when_another_member_takes_the_lead(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The member that leads once the leader is taken out does not get a member that is gone.

    It takes that member once it is back.
    """
    monkeypatch.setattr(FakeProtocol, "can_hand_over_session", property(lambda _: True))
    kitchen, office, den, group_id = await _playing_group(scenario, "airplay")
    den_id, office_id = _player_id(scenario, den), _player_id(scenario, office)
    await scenario.report(office, available=False)
    await scenario.advance(5)
    await scenario.idle()
    den.commands.clear()

    await scenario.mass.players.cmd_ungroup(_player_id(scenario, kitchen))
    await scenario.advance(5)
    await scenario.idle()

    assert den.commands == []
    assert _state(scenario, group_id).group_members == [den_id]
    await _come_back(scenario, office)
    assert den.commands == [("set_members", ["airplay_office"], None)]
    assert _state(scenario, office_id).synced_to == den_id
    await _stop(scenario, group_id)


@pytest.mark.parametrize("domain", ["sonos", "sendspin"])
async def test_a_member_taken_out_of_a_fixed_group_at_the_device_stays_out_until_it_plays_again(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, domain: str
) -> None:
    """
    A member of a fixed group taken out in the vendor's app stays out while the group plays on.

    It stays a member: playing the group again after a stop takes it back.

    :param domain: The make of the speakers.
    """
    kitchen, office, _den, group_id = await _playing_group(scenario, domain, dynamic=False)
    office_id = _player_id(scenario, office)
    monkeypatch.setattr(
        FakeProtocol,
        "left_group_by_itself",
        property(lambda protocol: domain == "sendspin" and protocol is office),
    )
    await _leave_at_the_device(scenario, kitchen, office)
    kitchen.commands.clear()

    # the leader reports on, as at a change of volume or track
    await scenario.report(kitchen, volume_level=30)
    await scenario.advance(30)
    await scenario.idle()

    assert ("set_members", [office.protocol_id], None) not in kitchen.commands
    assert _state(scenario, office_id).synced_to is None
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)
    kitchen.commands.clear()
    await scenario.play(group_id)
    await scenario.idle()
    assert ("set_members", [office.protocol_id, f"{domain}_den"], None) in kitchen.commands
    assert _state(scenario, office_id).synced_to == _player_id(scenario, kitchen)
    await _stop(scenario, group_id)


async def test_a_member_taken_out_of_a_fixed_group_stays_out_when_it_plays_another_item(
    scenario: Scenario,
) -> None:
    """A member of a fixed group taken out in the vendor's app stays out at the next item."""
    kitchen, office, _den, group_id = await _playing_group(scenario, dynamic=False)
    await _leave_at_the_device(scenario, kitchen, office)
    kitchen.commands.clear()

    await scenario.play(group_id)
    await scenario.idle()

    assert ("set_members", ["sonos_office"], None) not in kitchen.commands
    assert _state(scenario, _player_id(scenario, office)).synced_to is None
    await _stop(scenario, group_id)


async def test_a_member_taken_out_of_a_fixed_group_stays_out_when_its_queue_plays_on_after_idle(
    scenario: Scenario,
) -> None:
    """
    A member of a fixed group taken out in the vendor's app stays out when the queue plays on.

    The leader reports idle at the end of an item, and the queue starts the next one while the
    group is still formed.
    """
    kitchen, office, den, group_id = await _playing_group(scenario, dynamic=False)
    kitchen_id = _player_id(scenario, kitchen)
    await _leave_at_the_device(scenario, kitchen, office)
    await scenario.report(kitchen, playback_state=PlaybackState.IDLE)
    await scenario.advance(1)
    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE
    assert _state(scenario, _player_id(scenario, den)).synced_to == kitchen_id
    kitchen.commands.clear()

    await scenario.play(group_id)
    await scenario.idle()

    assert ("set_members", ["sonos_office"], None) not in kitchen.commands
    assert _state(scenario, _player_id(scenario, office)).synced_to is None
    await _stop(scenario, group_id)


async def test_a_member_taken_out_of_a_fixed_group_stays_out_once_it_is_back_on_the_network(
    scenario: Scenario,
) -> None:
    """
    A member of a fixed group taken out in the vendor's app stays out after a network drop.

    Den is taken out as well while Office is gone.
    """
    kitchen, office, den, group_id = await _playing_group(scenario, dynamic=False)
    await _leave_at_the_device(scenario, kitchen, office)
    await scenario.report(office, available=False)
    await scenario.advance(5)
    await _leave_at_the_device(scenario, kitchen, den)
    kitchen.commands.clear()

    await scenario.report(office, available=True)
    await scenario.report(kitchen, volume_level=30)
    await scenario.advance(30)
    await scenario.idle()

    assert ("set_members", ["sonos_office"], None) not in kitchen.commands
    assert _state(scenario, _player_id(scenario, office)).synced_to is None
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)


async def test_a_soundbar_of_a_fixed_group_whose_tv_turns_off_stays_out_while_the_group_plays(
    scenario: Scenario,
) -> None:
    """A soundbar that left a fixed group for its TV is not taken back once its TV turns off."""
    kitchen, _office, den, group_id = await _playing_group(scenario, dynamic=False)
    den.supported_features.add(PlayerFeature.SELECT_SOURCE)
    await scenario.report(den, source_list=[PlayerSource(id="tv", name="TV", is_input=True)])
    await _leave_at_the_device(
        scenario, kitchen, den, playback_state=PlaybackState.PLAYING, active_source="tv"
    )
    kitchen.commands.clear()

    await scenario.report(den, playback_state=PlaybackState.IDLE)
    await scenario.report(kitchen, volume_level=30)
    await scenario.advance(30)
    await scenario.idle()

    assert ("set_members", ["sonos_den"], None) not in kitchen.commands
    assert _state(scenario, _player_id(scenario, den)).synced_to is None
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)


@pytest.mark.parametrize("dynamic", [True, False])
async def test_a_soundbar_on_its_tv_is_left_to_it_when_the_group_plays(
    scenario: Scenario, dynamic: bool
) -> None:
    """
    A play of the group leaves a member that plays its TV on it, for the whole playback.

    A dynamic group drops it as a member. A group with fixed members takes it back at the next
    play after its TV turned off.

    :param dynamic: Whether the members of the group can change.
    """
    kitchen, _office, den, group_id = await _playing_group(scenario, dynamic=dynamic)
    den_id = _player_id(scenario, den)
    await _stop(scenario, group_id)
    den.supported_features.add(PlayerFeature.SELECT_SOURCE)
    await scenario.report(
        den,
        source_list=[PlayerSource(id="tv", name="TV", is_input=True)],
        playback_state=PlaybackState.PLAYING,
        active_source="tv",
    )
    kitchen.commands.clear()
    den.commands.clear()

    await scenario.play(group_id)
    await scenario.idle()
    await scenario.report(den, playback_state=PlaybackState.IDLE)
    await scenario.report(kitchen, volume_level=30)
    await scenario.advance(30)
    await scenario.idle()

    assert kitchen.commands.count(("set_members", ["sonos_office"], None)) == 1
    assert ("set_members", ["sonos_den"], None) not in kitchen.commands
    assert den.commands == []
    assert _state(scenario, den_id).synced_to is None
    await _stop(scenario, group_id)
    await scenario.play(group_id)
    await scenario.idle()
    expected_leader = None if dynamic else _player_id(scenario, kitchen)
    assert _state(scenario, den_id).synced_to == expected_leader
    await _stop(scenario, group_id)


async def test_a_member_of_a_fixed_group_that_drops_off_the_network_is_taken_back_once_back(
    scenario: Scenario,
) -> None:
    """A member of a fixed group that drops off the network joins the playing group once back."""
    kitchen, office, _den, group_id = await _playing_group(scenario, dynamic=False)
    await scenario.report(
        kitchen, group_members=[x for x in kitchen.group_members if x != office.protocol_id]
    )
    # the member reports it is gone a moment after its leader let it go
    await scenario.advance(0.5)
    await scenario.report(office, available=False)
    await scenario.advance(5)
    await scenario.idle()
    kitchen.commands.clear()

    await scenario.report(office, available=True)
    await scenario.report(kitchen, volume_level=30)
    await scenario.advance(5)
    await scenario.idle()

    assert kitchen.commands == [("set_members", ["sonos_office"], None)]
    assert _state(scenario, _player_id(scenario, office)).synced_to == _player_id(scenario, kitchen)
    await _stop(scenario, group_id)


async def test_a_member_that_reconnects_before_the_fixed_group_reforms_rejoins(
    scenario: Scenario,
) -> None:
    """A Sendspin speaker that restarts quickly rejoins while the group plays on."""
    kitchen, office, den, group_id = await _playing_group(scenario, "sendspin", dynamic=False)
    office_id = _player_id(scenario, office)
    kitchen.commands.clear()

    await scenario.report(kitchen, group_members=[kitchen.protocol_id, den.protocol_id])
    await scenario.unregister(office)
    await scenario.advance(1)
    await scenario.register(office)
    await scenario.advance(5)
    await scenario.idle()

    assert _state(scenario, office_id).synced_to == _player_id(scenario, kitchen)
    assert ("set_members", [office.protocol_id], None) in kitchen.commands
    await _stop(scenario, group_id)


async def _take_out_a_member_and_its_leader(
    scenario: Scenario, *, dynamic: bool
) -> tuple[FakeProtocol, FakeProtocol, str]:
    """
    Take Office out of a playing group in the vendor's app, and Kitchen, which leads, right after.

    Den holds the session then. Returns the protocols of Office and Den, and the group's player id.

    :param dynamic: Whether the group's members can change.
    """
    kitchen, office, den, group_id = await _playing_group(scenario, dynamic=dynamic)
    await scenario.report(kitchen, group_members=["sonos_kitchen", "sonos_den"])
    await scenario.report(office, playback_state=PlaybackState.IDLE, current_media=None)
    group = scenario.mass.players.get_player(group_id)
    assert group is not None
    assert (sync_group := group.own_protocol) is not None
    den.commands.clear()

    async with scenario.mass.players.get_player_lock(group_id):
        assert await sync_group.on_session_moved(kitchen, den)
    await scenario.report(kitchen, group_members=[])
    await scenario.advance(5)
    await scenario.report(den, volume_level=30)
    await scenario.advance(30)
    await scenario.idle()
    return office, den, group_id


async def test_a_member_taken_out_of_a_fixed_group_stays_out_when_another_member_leads(
    scenario: Scenario,
) -> None:
    """A fixed group that follows another member leaves out one that left before its leader did."""
    office, den, group_id = await _take_out_a_member_and_its_leader(scenario, dynamic=False)

    assert ("set_members", ["sonos_office"], None) not in den.commands
    assert _state(scenario, _player_id(scenario, office)).synced_to is None
    assert _state(scenario, _player_id(scenario, den)).synced_to is None
    await _stop(scenario, group_id)


async def test_a_member_taken_out_at_the_device_right_before_its_leader_is_no_member_any_more(
    scenario: Scenario,
) -> None:
    """A dynamic group that follows another member does not take it back, on a new play neither."""
    _, den, group_id = await _take_out_a_member_and_its_leader(scenario, dynamic=True)

    assert ("set_members", ["sonos_office"], None) not in den.commands
    await _stop(scenario, group_id)
    await scenario.play(group_id)
    await scenario.idle()
    assert _state(scenario, group_id).group_members == [_player_id(scenario, den)]
    await _stop(scenario, group_id)


async def _put_on_its_tv(scenario: Scenario, *speakers: FakeProtocol) -> None:
    """Let speakers play their TV input, as soundbars whose TV is on."""
    for speaker in speakers:
        speaker.supported_features.add(PlayerFeature.SELECT_SOURCE)
        await scenario.report(
            speaker,
            source_list=[PlayerSource(id="tv", name="TV", is_input=True)],
            playback_state=PlaybackState.PLAYING,
            active_source="tv",
        )


@pytest.mark.parametrize("dynamic", [True, False])
async def test_a_soundbar_on_its_tv_does_not_lead_the_group_when_it_plays(
    scenario: Scenario, dynamic: bool
) -> None:
    """
    A play of the group leaves the member that would lead it on its TV, and another one leads.

    A dynamic group drops it as a member. A group with fixed members takes it in again at the
    next play after its TV turned off.

    :param dynamic: Whether the members of the group can change.
    """
    kitchen, office, den, group_id = await _playing_group(scenario, dynamic=dynamic)
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    await _stop(scenario, group_id)
    await _put_on_its_tv(scenario, kitchen)
    kitchen.commands.clear()
    office.commands.clear()

    await scenario.play(group_id)
    await scenario.idle()
    await scenario.report(kitchen, playback_state=PlaybackState.IDLE)
    await scenario.report(office, volume_level=30)
    await scenario.advance(30)
    await scenario.idle()

    assert kitchen.commands == []
    assert ("set_members", ["sonos_den"], None) in office.commands
    assert ("set_members", ["sonos_kitchen"], None) not in office.commands
    assert _state(scenario, kitchen_id).synced_to is None
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)
    await scenario.play(group_id)
    await scenario.idle()
    expected_members = {office_id, _player_id(scenario, den)}
    if not dynamic:
        expected_members.add(kitchen_id)
    assert set(_state(scenario, group_id).group_members) == expected_members
    await _stop(scenario, group_id)


async def test_a_dynamic_group_that_changes_its_leader_leaves_a_soundbar_on_its_tv(
    scenario: Scenario,
) -> None:
    """
    A dynamic group whose leader leaves it by itself does not take in a soundbar on its TV.

    Kitchen is taken out in the vendor's app, and Office holds the session.
    """
    kitchen, office, den, group_id = await _playing_group(scenario)
    await _stop(scenario, group_id)
    await _put_on_its_tv(scenario, den)
    await scenario.play(group_id)
    await scenario.idle()
    group = scenario.mass.players.get_player(group_id)
    assert group is not None
    assert (sync_group := group.own_protocol) is not None
    office.commands.clear()

    await scenario.report(
        office,
        group_members=["sonos_office"],
        playback_state=PlaybackState.PLAYING,
        current_media=kitchen.current_media,
    )
    async with scenario.mass.players.get_player_lock(group_id):
        assert await sync_group.on_session_moved(kitchen, office)
    await scenario.report(
        kitchen, group_members=[], playback_state=PlaybackState.IDLE, current_media=None
    )
    await scenario.report(office, volume_level=30)
    await scenario.advance(30)
    await scenario.idle()

    assert ("set_members", ["sonos_den"], None) not in office.commands
    assert _state(scenario, _player_id(scenario, den)).synced_to is None
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)


async def test_a_group_whose_members_all_play_their_tv_takes_the_first_one_to_lead(
    scenario: Scenario,
) -> None:
    """A play of a group whose members all play their TV lets the first one lead it."""
    kitchen, office, den, group_id = await _playing_group(scenario, dynamic=False)
    await _stop(scenario, group_id)
    await _put_on_its_tv(scenario, kitchen, office, den)
    kitchen.commands.clear()

    await scenario.play(group_id)
    await scenario.idle()

    assert any(command[0] == "play_media" for command in kitchen.commands)
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)


async def test_the_leader_that_leaves_a_fixed_group_by_itself_stays_out_until_it_plays_again(
    scenario: Scenario,
) -> None:
    """
    A fixed group plays on without its leader once that is taken out in the vendor's app.

    Den holds the session and leads. Playing the group again after a stop takes Kitchen back.
    """
    kitchen, _office, den, group_id = await _playing_group(scenario, dynamic=False)
    kitchen_id = _player_id(scenario, kitchen)
    group = scenario.mass.players.get_player(group_id)
    assert group is not None
    assert (sync_group := group.own_protocol) is not None
    den.commands.clear()

    # Den holds the session, with Office, and plays on what Kitchen played
    await scenario.report(
        den,
        group_members=["sonos_den", "sonos_office"],
        playback_state=PlaybackState.PLAYING,
        current_media=kitchen.current_media,
    )
    async with scenario.mass.players.get_player_lock(group_id):
        assert await sync_group.on_session_moved(kitchen, den)
    await scenario.report(
        kitchen, group_members=[], playback_state=PlaybackState.IDLE, current_media=None
    )
    await scenario.report(den, volume_level=30)
    await scenario.advance(30)
    await scenario.idle()

    assert ("set_members", ["sonos_kitchen"], None) not in den.commands
    assert _state(scenario, kitchen_id).synced_to is None
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)
    await scenario.play(group_id)
    await scenario.idle()
    assert _state(scenario, _player_id(scenario, den)).synced_to == kitchen_id
    await _stop(scenario, group_id)
