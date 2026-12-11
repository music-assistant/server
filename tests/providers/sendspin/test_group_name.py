"""Tests for the name a Sendspin group has while a group player holds its players."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import pytest
from music_assistant_models.constants import PLAYER_CONTROL_FAKE

from music_assistant.constants import CONF_POWER_CONTROL

from .test_multi_channel import _add_speaker, _player_id, _sendspin, _wait_for

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player
    from music_assistant.providers.sendspin.provider import SendspinProvider
    from music_assistant.providers.sync_group.player import SyncGroupPlayer

PHONE = "client-phone"
TABLET = "client-tablet"
LAPTOP = "client-laptop"
OWN_NAMES = {PHONE: "Phone", TABLET: "Tablet", LAPTOP: "Laptop"}

pytestmark = pytest.mark.usefixtures("virtual_clock")


def _name(sendspin: SendspinProvider, client_id: str) -> str:
    """Return the name of the Sendspin group a client is in."""
    client = sendspin.server_api.get_client(client_id)
    assert client is not None
    return client.group.group_name


async def _wait_for_names(sendspin: SendspinProvider, **names: str) -> None:
    """
    Wait until the group of each client has a name.

    :param names: The name per client, by the last part of its id.
    """
    expected = {f"client-{client}": name for client, name in names.items()}
    try:
        await _wait_for(
            lambda: all(_name(sendspin, client) == name for client, name in expected.items())
        )
    except TimeoutError:
        assert {client: _name(sendspin, client) for client in expected} == expected


async def _create_group(mass: MusicAssistant, *client_ids: str, dynamic: bool = True) -> Player:
    """
    Create a sync group of Sendspin players.

    :param client_ids: The client ids of its members.
    :param dynamic: Whether other players can join it.
    """
    sendspin = _sendspin(mass)
    return await mass.players.create_group_player(
        "sync_group", "Musiccontrols", [_player_id(sendspin, x) for x in client_ids], dynamic
    )


async def _create_universal_group(mass: MusicAssistant, *player_ids: str) -> Player:
    """Create a fixed universal group that is powered on."""
    await mass.config._create_provider_instance("universal_group", {})
    group = await mass.players.create_group_player(
        "universal_group", "Everywhere", list(player_ids), dynamic=False
    )
    await mass.config.save_player_config(group.player_id, {CONF_POWER_CONTROL: PLAYER_CONTROL_FAKE})
    await mass.players.cmd_power(group.player_id, True)
    return group


def _protocol(group: Player) -> SyncGroupPlayer:
    """Return the protocol of a sync group."""
    return cast("SyncGroupPlayer", group.own_protocol)


def _leader(sendspin: SendspinProvider, group: Player) -> str:
    """Return the client id of the player that leads a sync group."""
    leader = _protocol(group).sync_leader
    assert leader is not None
    return next(x for x in OWN_NAMES if _player_id(sendspin, x) == leader.player_id)


async def _add_players(mass: MusicAssistant, *client_ids: str) -> SendspinProvider:
    """Let Sendspin players connect that can be grouped with each other."""
    sendspin = _sendspin(mass)
    for client_id in client_ids:
        await _add_speaker(sendspin, client_id, OWN_NAMES[client_id])
    for client_id in client_ids:
        player = mass.players.get_player(_player_id(sendspin, client_id))
        assert player is not None
        # what a player can be grouped with follows its peers with a delay
        player.refresh_state()
    return sendspin


async def test_a_group_has_the_name_of_its_sync_group_while_that_is_formed(
    mass: MusicAssistant,
) -> None:
    """Every member shows the name of the sync group, and its own name again afterwards."""
    sendspin = await _add_players(mass, PHONE, TABLET)
    group = await _create_group(mass, PHONE, TABLET)
    assert (_name(sendspin, PHONE), _name(sendspin, TABLET)) == ("Phone", "Tablet")

    await _protocol(group)._form_syncgroup()
    await _wait_for_names(sendspin, phone="Musiccontrols", tablet="Musiccontrols")

    await _protocol(group)._dissolve_syncgroup()
    await _wait_for_names(sendspin, phone="Phone", tablet="Tablet")


async def test_a_group_follows_a_rename_of_its_sync_group(mass: MusicAssistant) -> None:
    """A rename of the sync group reaches the Sendspin group it formed."""
    sendspin = await _add_players(mass, PHONE, TABLET)
    group = await _create_group(mass, PHONE, TABLET)
    await _protocol(group)._form_syncgroup()
    await _wait_for_names(sendspin, phone="Musiccontrols", tablet="Musiccontrols")

    await mass.config.save_player_config(group.player_id, {"name": "Downstairs"})
    await _wait_for_names(sendspin, phone="Downstairs", tablet="Downstairs")


async def test_a_member_takes_the_name_when_it_joins_and_drops_it_when_it_leaves(
    mass: MusicAssistant,
) -> None:
    """A member that joins a formed sync group shows its name until it leaves."""
    sendspin = await _add_players(mass, PHONE, TABLET, LAPTOP)
    group = await _create_group(mass, PHONE, TABLET)
    await _protocol(group)._form_syncgroup()
    await _wait_for_names(sendspin, phone="Musiccontrols", tablet="Musiccontrols")

    laptop = _player_id(sendspin, LAPTOP)
    await mass.players.cmd_set_members(group.player_id, player_ids_to_add=[laptop])
    await _wait_for_names(sendspin, laptop="Musiccontrols", phone="Musiccontrols")
    # a removal is ignored until the group has taken the member in
    await _wait_for(lambda: laptop in group.group_members)

    await mass.players.cmd_set_members(group.player_id, player_ids_to_remove=[laptop])
    await _wait_for_names(sendspin, laptop="Laptop", phone="Musiccontrols", tablet="Musiccontrols")


async def test_the_name_goes_with_the_leader_that_leaves(mass: MusicAssistant) -> None:
    """The sync group goes on with its leader, and the members it lost drop its name."""
    sendspin = await _add_players(mass, PHONE, TABLET, LAPTOP)
    group = await _create_group(mass, PHONE, TABLET, LAPTOP)
    await _protocol(group)._form_syncgroup()
    await _wait_for_names(
        sendspin, phone="Musiccontrols", tablet="Musiccontrols", laptop="Musiccontrols"
    )
    leader = _leader(sendspin, group)
    others = [x for x in OWN_NAMES if x != leader]
    client = sendspin.server_api.get_client(leader)
    assert client is not None

    await client.handle_leave()
    players = [mass.players.get_player(_player_id(sendspin, x)) for x in others]
    await _wait_for(lambda: all(x is not None and x.active_group is None for x in players))
    await _wait_for(lambda: all(_name(sendspin, x) != "Musiccontrols" for x in others))
    assert group.group_members == [_player_id(sendspin, leader)]
    assert _name(sendspin, leader) == "Musiccontrols"


async def test_a_member_that_leaves_by_itself_drops_the_name(mass: MusicAssistant) -> None:
    """A client that leaves its group gets the default name for its own Sendspin group."""
    sendspin = await _add_players(mass, PHONE, TABLET, LAPTOP)
    group = await _create_group(mass, PHONE, TABLET, LAPTOP)
    await _protocol(group)._form_syncgroup()
    await _wait_for_names(
        sendspin, phone="Musiccontrols", tablet="Musiccontrols", laptop="Musiccontrols"
    )
    member = next(x for x in OWN_NAMES if x != _leader(sendspin, group))
    client = sendspin.server_api.get_client(member)
    player = mass.players.get_player(_player_id(sendspin, member))
    assert client is not None
    assert player is not None

    await client.handle_leave()
    await _wait_for(lambda: player.active_group is None)
    names = dict.fromkeys((x.removeprefix("client-") for x in OWN_NAMES), "Musiccontrols")
    names[member.removeprefix("client-")] = OWN_NAMES[member]
    await _wait_for_names(sendspin, **names)


async def test_a_member_that_joins_does_not_change_the_name_meanwhile(
    mass: MusicAssistant,
) -> None:
    """The other members do not see another name until the new member is known to be in."""
    sendspin = await _add_players(mass, PHONE, TABLET, LAPTOP)
    group = await _create_group(mass, PHONE, TABLET)
    await _protocol(group)._form_syncgroup()
    await _wait_for_names(sendspin, phone="Musiccontrols", tablet="Musiccontrols")
    client = sendspin.server_api.get_client(PHONE)
    assert client is not None
    names: list[str] = []
    set_group_name = client.group.set_group_name

    def _record(name: str | None) -> None:
        set_group_name(name)
        names.append(client.group.group_name)

    with patch.object(client.group, "set_group_name", _record):
        laptop = _player_id(sendspin, LAPTOP)
        await mass.players.cmd_set_members(group.player_id, player_ids_to_add=[laptop])
        player = mass.players.get_player(laptop)
        assert player is not None
        await _wait_for(lambda: player.active_group == group.player_id)
    assert set(names) == {"Musiccontrols"}


async def test_a_member_that_fell_out_of_a_fixed_group_still_shows_its_name(
    mass: MusicAssistant,
) -> None:
    """A fixed sync group keeps a member that fell out, whose own Sendspin group shows that."""
    sendspin = await _add_players(mass, PHONE, TABLET)
    group = await _create_group(mass, PHONE, TABLET, dynamic=False)
    await _protocol(group)._form_syncgroup()
    await _wait_for_names(sendspin, phone="Musiccontrols", tablet="Musiccontrols")
    member = next(x for x in (PHONE, TABLET) if x != _leader(sendspin, group))
    client = sendspin.server_api.get_client(member)
    assert client is not None

    await client.ungroup()
    player = mass.players.get_player(_player_id(sendspin, member))
    assert player is not None
    await _wait_for(lambda: player.synced_to is None)
    assert player.active_group == group.player_id
    await _wait_for(lambda: _name(sendspin, member) == "Musiccontrols", timeout=1)
    assert [x.client_id for x in client.group.clients] == [member]


async def test_a_player_that_attaches_again_takes_the_name_of_the_group_that_holds_it(
    mass: MusicAssistant,
) -> None:
    """A group player that held the player all along names the Sendspin group it returns in."""
    sendspin = await _add_players(mass, PHONE, TABLET)
    group = await _create_group(mass, PHONE, TABLET, dynamic=False)
    await _protocol(group)._form_syncgroup()
    await _wait_for_names(sendspin, phone="Musiccontrols", tablet="Musiccontrols")
    member = next(x for x in (PHONE, TABLET) if x != _leader(sendspin, group))
    protocol = sendspin.get_protocol(member)
    client = sendspin.server_api.get_client(member)
    assert protocol is not None
    assert protocol.player is not None
    assert client is not None
    player = protocol.player
    await client.ungroup()
    await _wait_for(lambda: player.active_group == group.player_id and player.synced_to is None)
    client.group.set_group_name(None)

    await protocol.on_attach(player)
    assert _name(sendspin, member) == "Musiccontrols"


async def test_a_player_that_detaches_drops_the_name(mass: MusicAssistant) -> None:
    """A client that stays connected without its player has the default name."""
    sendspin = await _add_players(mass, PHONE, TABLET)
    group = await _create_group(mass, PHONE)
    await _protocol(group)._form_syncgroup()
    await _wait_for_names(sendspin, phone="Musiccontrols")

    await mass.players.unregister(PHONE)
    assert sendspin.server_api.get_client(PHONE) is not None
    await _wait_for_names(sendspin, phone="Phone")


async def test_a_leader_that_is_disabled_does_not_keep_the_name_with_the_others(
    mass: MusicAssistant,
) -> None:
    """The name goes with the sync group also when the first client has no player anymore."""
    sendspin = await _add_players(mass, PHONE, TABLET, LAPTOP)
    group = await _create_group(mass, PHONE, TABLET, LAPTOP)
    await _protocol(group)._form_syncgroup()
    await _wait_for_names(
        sendspin, phone="Musiccontrols", tablet="Musiccontrols", laptop="Musiccontrols"
    )
    leader = _leader(sendspin, group)
    other = next(x for x in OWN_NAMES if x != leader)
    player = mass.players.get_player(_player_id(sendspin, other))
    assert player is not None

    await mass.config.save_player_config(_player_id(sendspin, leader), {"enabled": False})
    await _wait_for(lambda: player.active_group is None)
    await _wait_for(lambda: _name(sendspin, other) != "Musiccontrols")


async def test_a_player_enabled_again_takes_the_name_of_the_group_that_holds_it(
    mass: MusicAssistant,
) -> None:
    """A player that is new to the server has the name of the group from the start."""
    sendspin = await _add_players(mass, PHONE)
    phone = _player_id(sendspin, PHONE)
    group = await _create_universal_group(mass, phone)
    await _wait_for_names(sendspin, phone="Everywhere")

    await mass.config.save_player_config(phone, {"enabled": False})
    await _wait_for_names(sendspin, phone="Phone")
    await mass.config.save_player_config(phone, {"enabled": True})
    await _wait_for(
        lambda: (
            (player := mass.players.get_player(phone)) is not None
            and player.active_group == group.player_id
        )
    )
    await _wait_for_names(sendspin, phone="Everywhere")


async def test_a_group_has_the_name_of_the_universal_group_that_holds_its_player(
    mass: MusicAssistant,
) -> None:
    """Each Sendspin group a universal group plays on has its name until it lets go."""
    sendspin = await _add_players(mass, PHONE, TABLET)
    group = await _create_universal_group(
        mass, _player_id(sendspin, PHONE), _player_id(sendspin, TABLET)
    )
    await _wait_for_names(sendspin, phone="Everywhere", tablet="Everywhere")

    await mass.players.cmd_power(group.player_id, False)
    await _wait_for_names(sendspin, phone="Phone", tablet="Tablet")


async def test_players_grouped_without_a_group_player_keep_the_default_name(
    mass: MusicAssistant,
) -> None:
    """Players synced to one another have no group player to take a name from."""
    sendspin = await _add_players(mass, PHONE, TABLET)
    await mass.players.cmd_set_members(
        _player_id(sendspin, PHONE), player_ids_to_add=[_player_id(sendspin, TABLET)]
    )
    await _wait_for_names(sendspin, phone="Phone", tablet="Phone")


async def test_a_sync_group_that_is_not_formed_names_nothing(mass: MusicAssistant) -> None:
    """The members of a sync group that is not in use keep their own names."""
    sendspin = await _add_players(mass, PHONE, TABLET)
    group = await _create_group(mass, PHONE, TABLET)

    await mass.config.save_player_config(group.player_id, {"name": "Downstairs"})
    await _wait_for(lambda: group.name == "Downstairs")
    assert (_name(sendspin, PHONE), _name(sendspin, TABLET)) == ("Phone", "Tablet")
