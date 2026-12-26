"""A live source that plays on a group follows the volume of the group."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from .harness import FakeProtocol, Scenario
from .test_grouping import _group
from .test_paused_live_source import SOURCE_ID, LiveSource, _speakers, _state


async def _playing_group(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[FakeProtocol], list[str], str, AsyncMock]:
    """
    Play a live source on the sync group of Kitchen (at 60) and Office (at 50).

    Return both speakers, the ids of their players and that of the group, and the mock the
    source is told a volume through.
    """
    live_source = LiveSource(scenario, monkeypatch)
    speakers, player_ids = await _speakers(scenario, "Kitchen", "Office")
    for speaker, volume_level in zip(speakers, (60, 50), strict=True):
        await scenario.report(speaker, volume_level=volume_level)
    group_id = await _group(scenario, "sync_group", *player_ids)
    await live_source.play(group_id)
    await scenario.advance(5)
    assert _state(scenario, group_id).group_volume == 60
    told = live_source.provider.on_volume_change = AsyncMock()
    return speakers, player_ids, group_id, told


@pytest.mark.parametrize("by_command", [True, False], ids=["command", "on the device"])
async def test_a_live_source_is_told_the_group_volume_after_a_member_changed(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, by_command: bool
) -> None:
    """The source gets the new level of the loudest member, and nothing while that stays."""
    speakers, player_ids, group_id, told = await _playing_group(scenario, monkeypatch)

    async def _set_office(volume_level: int) -> None:
        if by_command:
            await scenario.mass.players.cmd_volume_set(player_ids[1], volume_level)
        else:
            await scenario.report(speakers[1], volume_level=volume_level)
        await scenario.advance(5)

    await _set_office(40)
    told.assert_not_awaited()

    await _set_office(80)
    assert _state(scenario, group_id).group_volume == 80
    told.assert_awaited_once_with(SOURCE_ID, 80)


async def test_a_live_source_is_not_told_a_level_in_between(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a slow speaker still has to follow a group command, the source keeps its level."""
    (_, office), _, group_id, told = await _playing_group(scenario, monkeypatch)
    volume_set = office.volume_set

    async def _slow_volume_set(volume_level: int) -> None:
        await asyncio.sleep(1)
        await volume_set(volume_level)

    monkeypatch.setattr(office, "volume_set", _slow_volume_set)

    command = await scenario.command(scenario.mass.players.cmd_volume_set(group_id, 30))
    await scenario.advance(0.5)
    assert _state(scenario, group_id).group_volume == 50
    await scenario.advance(5)
    await command

    assert _state(scenario, group_id).group_volume == 30
    assert {call.args for call in told.await_args_list} == {(SOURCE_ID, 30)}
