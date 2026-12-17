"""Tests for resolving the player that owns the playback of another player."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from music_assistant.controllers.players import PlayerController


def _controller(*players: SimpleNamespace) -> PlayerController:
    """Build a controller that knows the given players."""
    mass = MagicMock()
    mass.config.get_raw_core_config_value.return_value = "INFO"
    controller = PlayerController(mass)
    controller._players.update({player.player_id: player for player in players})
    return controller


def _player(player_id: str, **attributes: Any) -> Any:
    """Return a player that plays on its own, with the given attributes set."""
    return SimpleNamespace(
        player_id=player_id,
        **{
            "available": True,
            "enabled": True,
            "synced_to": None,
            "active_group": None,
            **attributes,
        },
    )


def test_a_player_that_is_not_synced_or_grouped_owns_its_playback() -> None:
    """A single player plays on its own."""
    player = _player("player")

    assert _controller(player).get_playback_owner(player) is player


def test_a_sync_child_is_owned_by_its_leader() -> None:
    """The leader of a sync group owns the playback of its children."""
    leader = _player("leader")
    child = _player("child", synced_to="leader")

    assert _controller(leader, child).get_playback_owner(child) is leader


def test_a_synced_player_is_owned_by_the_group_that_holds_its_leader() -> None:
    """The group that holds a sync leader owns the playback of the leader and its children."""
    group = _player("group")
    leader = _player("leader", active_group="group")
    child = _player("child", synced_to="leader")
    controller = _controller(group, leader, child)

    assert controller.get_playback_owner(child) is group
    assert controller.get_playback_owner(leader) is group
    assert controller.get_playback_owner(group) is group


def test_the_group_of_the_player_owns_it_when_its_leader_reports_none() -> None:
    """Around a leader switch the new leader reports its group later than its members do."""
    group = _player("group")
    leader = _player("leader")
    child = _player("child", synced_to="leader", active_group="group")

    assert _controller(group, leader, child).get_playback_owner(child) is group


def test_a_player_owns_its_playback_when_its_leader_is_not_known() -> None:
    """A sync child of a leader that is not registered plays on its own."""
    child = _player("child", synced_to="gone")

    assert _controller(child).get_playback_owner(child) is child
