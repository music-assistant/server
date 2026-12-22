"""
Tests that the member a Sendspin leader hands its session to is the one the controller elects.

When the leader of a playing group steps out of its session, the players controller elects the
new leader (elect_ad_hoc_leader), and the Sendspin leader passes its session on to a member of its
own choice (_group_leader_id). The controller hands a session over only while every member that
stays can play on Sendspin, so that is the case in which both have to pick the same member.
"""

from __future__ import annotations

import itertools
from types import SimpleNamespace
from typing import TYPE_CHECKING, NamedTuple, cast

import pytest
from music_assistant_models.enums import PlayerType, ProtocolRole

from music_assistant.controllers.players.grouping_plan import (
    GroupingSnapshot,
    OutputView,
    PlayerView,
    ProtocolView,
    elect_ad_hoc_leader,
)
from music_assistant.helpers.config_entries import PLAYBACK_TARGET_TYPES
from music_assistant.providers.sendspin.player import _group_leader_id

if TYPE_CHECKING:
    from aiosendspin.server.client import SendspinClient


class _Member(NamedTuple):
    """A kind of group member, as the Sendspin provider builds it for a client."""

    # the roles its client negotiated
    roles: tuple[str, ...]
    type: PlayerType
    # the protocol domain of each output of its player, its own protocol first
    domains: tuple[str, ...]


# every kind of member the Sendspin provider builds; a client without a player role is a player
# of its own, never linked to another player
MEMBERS = {
    "linked_speaker": _Member(("player@v1",), PlayerType.PLAYER, ("esphome", "sendspin")),
    "speaker": _Member(("player@v1",), PlayerType.PLAYER, ("sendspin",)),
    "virtual_player": _Member(("player@_bridge",), PlayerType.PLAYER, ("sendspin",)),
    "multi_channel": _Member(("player@_bridge",), PlayerType.MULTI_CHANNEL, ("sendspin",)),
    "web_player": _Member(("player@v1", "metadata@v1"), PlayerType.PLAYER, ("sendspin",)),
    "visualizer": _Member(("visualizer@v1",), PlayerType.VISUALIZER, ("sendspin",)),
    "display": _Member(("metadata@v1",), PlayerType.DISPLAY, ("sendspin",)),
    "artwork_display": _Member(("artwork@v1",), PlayerType.DISPLAY, ("sendspin",)),
    "light": _Member(("color@v1",), PlayerType.LIGHT, ("sendspin",)),
    "controller": _Member(("controller@v1",), PlayerType.CONTROLLER, ("sendspin",)),
}


def _picks(names: tuple[str, ...], leader_output: str) -> tuple[str, str | None]:
    """
    Return the member the controller elects and the one the Sendspin leader hands its session to.

    :param names: The members that stay, in the order of the Sendspin group's clients.
    :param leader_output: The output the leader plays through.
    """
    players = {
        "leader": PlayerView(
            player_id="leader",
            own_queue_id="leader",
            name="leader",
            type=PlayerType.PLAYER,
            active_output=leader_output,
        )
    }
    for name in names:
        member = MEMBERS[name]
        players[name] = PlayerView(
            player_id=name,
            own_queue_id=name,
            name=name,
            type=member.type,
            outputs=tuple(
                OutputView(
                    output_id=f"{name}_{domain}" if index else "native",
                    protocol_id=f"{name}_{domain}",
                    domain=domain,
                    available=True,
                    is_native=not index,
                )
                for index, domain in enumerate(member.domains)
            ),
        )
    leader_sendspin = ProtocolView(
        protocol_id="leader_sendspin",
        player_id="leader",
        domain="sendspin",
        provider_id="sendspin",
        provider_name="Sendspin",
        role=ProtocolRole.AUDIO,
        features=frozenset(),
        available_for_playback=True,
        group_members=(),
        synced_to=None,
        can_group_with=frozenset(),
    )
    snapshot = GroupingSnapshot(players=players, protocols={"leader_sendspin": leader_sendspin})
    clients = [
        SimpleNamespace(client_id=name, negotiated_role_ids=list(MEMBERS[name].roles))
        for name in names
    ]
    return (
        elect_ad_hoc_leader(snapshot, "leader", list(names)),
        _group_leader_id(cast("list[SendspinClient]", clients)),
    )


@pytest.mark.parametrize("leader_output", ["leader_sendspin", "native"], ids=["linked", "native"])
def test_the_leader_hands_its_session_to_the_member_the_controller_elects(
    leader_output: str,
) -> None:
    """
    For every order of up to five kinds of members, both pick the same member.

    :param leader_output: The output the leader plays through: a linked Sendspin protocol, or
        Sendspin as its own protocol.
    """
    differing = [
        (names, picks)
        for size in range(1, 6)
        for names in itertools.permutations(MEMBERS, size)
        # without a member that plays audio the group dissolves, and nobody takes it over
        if any(MEMBERS[name].type in PLAYBACK_TARGET_TYPES for name in names)
        and (picks := _picks(names, leader_output))[0] != picks[1]
    ]

    assert differing == []
