"""Tests for the helpers of players that mix an announcement into their audio."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from music_assistant.helpers.announcements import (
    announcement_volume_around_clip,
    announcement_volume_levels,
    apply_announcement_volume,
    restore_announcement_volume,
    shared_announcement_instant,
)

LOGGER = logging.getLogger("test.announcements")


def _make_mass() -> MagicMock:
    """Build a Music Assistant mock whose volume scaling follows the default limits."""
    mass = MagicMock()
    mass.players.set_volume_instantly = AsyncMock()
    mass.players.scale_volume_to_device = MagicMock(side_effect=lambda _player_id, level: level)
    return mass


def _make_target(player_id: str, volume_level: int | None) -> MagicMock:
    """Build a mock player the announcement volume is set on."""
    target = MagicMock()
    target.player_id = player_id
    target.name = player_id
    target.volume_level = volume_level
    target.logger = LOGGER
    return target


def test_members_of_a_group_share_the_instant_the_first_call_planned() -> None:
    """The first call for an announcement plans the instant, the other members reuse it."""
    plans: dict[tuple[str, str], int] = {}
    plan_instant = MagicMock(side_effect=[5000, 9000])

    first = shared_announcement_instant(plans, "group", "clip", 1000, plan_instant)
    second = shared_announcement_instant(plans, "group", "clip", 1200, plan_instant)

    assert first == second == 5000
    plan_instant.assert_called_once()


def test_another_announcement_or_group_plans_its_own_instant() -> None:
    """An instant is only shared between calls for the same audio on the same group."""
    plans: dict[tuple[str, str], int] = {}

    assert shared_announcement_instant(plans, "group", "clip", 1000, lambda: 5000) == 5000
    assert shared_announcement_instant(plans, "group", "other clip", 1000, lambda: 6000) == 6000
    assert shared_announcement_instant(plans, "other group", "clip", 1000, lambda: 7000) == 7000


def test_a_plan_that_passed_is_planned_again() -> None:
    """A plan whose instant passed is dropped, so the registry holds running plans only."""
    plans: dict[tuple[str, str], int] = {("old group", "clip"): 4000}

    assert shared_announcement_instant(plans, "group", "clip", 1000, lambda: 5000) == 5000
    assert shared_announcement_instant(plans, "group", "clip", 5000, lambda: 9000) == 9000
    assert plans == {("group", "clip"): 9000}


def test_volume_levels_are_the_levels_the_device_gets() -> None:
    """The levels follow the volume limits configured on the player."""
    mass = _make_mass()
    # max_volume 60: logical 30 lands on device 18, logical 55 on device 33
    mass.players.scale_volume_to_device = MagicMock(
        side_effect=lambda _player_id, level: (level * 60) // 100
    )

    assert announcement_volume_levels(mass, _make_target("player", 30), 55) == (18, 33)


def test_no_volume_levels_when_the_volume_is_left_alone() -> None:
    """Without a level to set, a player to set it on or a current level, nothing moves."""
    mass = _make_mass()

    assert announcement_volume_levels(mass, _make_target("player", 30), None) is None
    assert announcement_volume_levels(mass, None, 55) is None
    assert announcement_volume_levels(mass, _make_target("player", None), 55) is None


@pytest.mark.asyncio
async def test_volume_is_raised_and_restored_at_the_given_instants() -> None:
    """The volume goes up at the first instant and back to what it was at the second."""
    mass = _make_mass()
    events: list[tuple[str, float]] = []
    mass.players.set_volume_instantly = AsyncMock(
        side_effect=lambda _player_id, level: events.append(("volume", level))
    )

    async def hold_until(instant: float) -> None:
        events.append(("hold", instant))

    bumped: dict[str, int] = {}
    await announcement_volume_around_clip(
        mass, [_make_target("player", 30)], 55, bumped, hold_until, 1200, 4500, LOGGER
    )

    assert events == [("hold", 1200), ("volume", 55), ("hold", 4500), ("volume", 30)]
    assert bumped == {}


@pytest.mark.asyncio
async def test_apply_records_only_the_players_it_moves() -> None:
    """A player without a level, already on the level or already bumped is left alone."""
    mass = _make_mass()
    bumped = {"bumped": 10}
    targets = [
        _make_target("moved", 30),
        _make_target("no level", None),
        _make_target("on level", 55),
        _make_target("bumped", 40),
    ]

    await apply_announcement_volume(mass, targets, 55, bumped)

    assert bumped == {"bumped": 10, "moved": 30}
    mass.players.set_volume_instantly.assert_awaited_once_with("moved", 55)


@pytest.mark.asyncio
async def test_apply_keeps_a_failed_player_for_the_restore(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A player whose command failed is still restored: the command may have landed."""
    mass = _make_mass()
    mass.players.set_volume_instantly = AsyncMock(side_effect=RuntimeError("device unreachable"))
    bumped: dict[str, int] = {}

    with caplog.at_level(logging.WARNING):
        await apply_announcement_volume(mass, [_make_target("player", 30)], 55, bumped)

    assert bumped == {"player": 30}
    assert "Could not set the announcement volume on player" in caplog.text


@pytest.mark.asyncio
async def test_failed_restore_keeps_its_level_for_a_retry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A level that could not be restored stays behind for a later call, and is logged."""
    mass = _make_mass()
    mass.players.set_volume_instantly = AsyncMock(
        side_effect=[RuntimeError("device unreachable"), None]
    )
    bumped = {"first": 30, "second": 40}

    with caplog.at_level(logging.WARNING):
        await restore_announcement_volume(mass, bumped, LOGGER)

    assert bumped == {"first": 30}
    assert "Could not restore the volume of first" in caplog.text
