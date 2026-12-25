"""Tests for PlayerController.handle_session_leader_loss, for a leader that lost its stream."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from music_assistant.controllers.players import PlayerController
from tests.common import bare_player_controller


def _players(group: MagicMock) -> tuple[PlayerController, MagicMock, AsyncMock]:
    """
    Return a players controller, plus its player lookup and its member change.

    :param group: The player every lookup returns.
    """
    players = bare_player_controller()
    get_player = MagicMock(return_value=group)
    set_members = AsyncMock()
    players.get_player = get_player  # type: ignore[method-assign]
    players._handle_set_members = set_members  # type: ignore[method-assign]
    return players, get_player, set_members


def _group_player(*, hands_over: bool) -> MagicMock:
    """
    Return a group player that can be asked to take over the session of a lost leader.

    :param hands_over: Whether it hands the session to a member.
    """
    group = MagicMock()
    group.own_protocol.on_session_leader_lost = AsyncMock(return_value=hands_over)
    return group


async def test_a_group_player_that_hands_the_session_over_keeps_the_leader() -> None:
    """The group player passes the session to a member, so the leader stays in its group."""
    group = _group_player(hands_over=True)
    players, get_player, set_members = _players(group)
    leader, protocol = MagicMock(player_id="leader", active_group="group_player"), MagicMock()

    await players.handle_session_leader_loss(leader, protocol)

    get_player.assert_called_once_with("group_player")
    group.own_protocol.on_session_leader_lost.assert_awaited_once_with(protocol)
    set_members.assert_not_called()


async def test_a_leader_whose_group_player_cannot_hand_over_leaves_its_group() -> None:
    """A group player that cannot pass the session on lets the leader leave its group."""
    group = _group_player(hands_over=False)
    players, _, set_members = _players(group)
    leader, protocol = MagicMock(player_id="leader", active_group="group_player"), MagicMock()

    await players.handle_session_leader_loss(leader, protocol)

    group.own_protocol.on_session_leader_lost.assert_awaited_once_with(protocol)
    set_members.assert_awaited_once_with(leader, player_ids_to_remove=["leader"])


@pytest.mark.parametrize(
    ("active_group", "own_protocol"),
    [(None, MagicMock()), ("group_player", None)],
    ids=["ad-hoc group", "group player without a protocol of its own"],
)
async def test_a_leader_without_a_group_player_to_ask_leaves_its_group(
    active_group: str | None, own_protocol: MagicMock | None
) -> None:
    """A leader that no group player can take over from leaves its group."""
    group = MagicMock(own_protocol=own_protocol)
    players, _, set_members = _players(group)
    leader = MagicMock(player_id="leader", active_group=active_group)

    await players.handle_session_leader_loss(leader, MagicMock())

    set_members.assert_awaited_once_with(leader, player_ids_to_remove=["leader"])
