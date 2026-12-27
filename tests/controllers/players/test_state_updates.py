"""Tests for when the players controller updates the state of related players."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from music_assistant_models.enums import IdentifierType, PlayerFeature

from music_assistant.controllers.players.state_updates import (
    GROUPING_UPDATE_DELAY,
    PLAYER_UPDATE_DEBOUNCE,
)
from tests.scenarios.harness import CLOCK_START, DEFAULT_FEATURES, FakeProtocol, Scenario

if TYPE_CHECKING:
    from music_assistant.models.player import Player


async def _grouping_speakers(scenario: Scenario, *protocol_ids: str) -> list[FakeProtocol]:
    """Attach speakers of one provider instance that can all group with each other."""
    sonos = await scenario.add_provider("sonos")
    speakers = [
        sonos.protocol(
            protocol_id,
            protocol_id,
            identifiers={IdentifierType.MAC_ADDRESS: f"00:11:22:33:44:{number:02x}"},
            supported_features={*DEFAULT_FEATURES, PlayerFeature.SET_MEMBERS},
            can_group_with={other for other in protocol_ids if other != protocol_id},
        )
        for number, protocol_id in enumerate(protocol_ids, start=10)
    ]
    for speaker in speakers:
        await scenario.register(speaker)
    await scenario.idle()
    return speakers


def _player(scenario: Scenario, protocol: FakeProtocol) -> Player:
    """Return the player a protocol is attached to."""
    player_id = scenario.player_of(protocol)
    assert player_id is not None
    player = scenario.mass.players.get_player(player_id)
    assert player is not None
    return player


def _record_recalculations(scenario: Scenario, player: Player) -> list[float]:
    """Record the clock times at which the state of a player is recalculated."""
    times: list[float] = []
    collect = player._collect_state_inputs

    def _recording(*args: Any, **kwargs: Any) -> Any:
        times.append(scenario.mass.loop.time())
        return collect(*args, **kwargs)

    player._collect_state_inputs = _recording  # type: ignore[method-assign]
    return times


async def test_a_member_that_joins_updates_its_leader_before_the_grouping_refresh(
    scenario: Scenario,
) -> None:
    """
    A member that joins a leader of its own provider updates itself and the leader quickly.

    The grouping refresh that follows the change still recalculates the leader as well.
    """
    leader, member = await _grouping_speakers(scenario, "sonos_a", "sonos_b")
    leader_player, member_player = _player(scenario, leader), _player(scenario, member)
    leader_recalculations = _record_recalculations(scenario, leader_player)
    joined_at: list[float] = []

    def _on_update(player: Player, changed_values: dict[str, tuple[Any, Any]]) -> None:
        if player is member_player and "synced_to" in changed_values:
            joined_at.append(scenario.mass.loop.time())

    scenario.mass.players.subscribe_player_state_update(_on_update)
    grouped_at = scenario.mass.loop.time()
    await scenario.report(leader, group_members=["sonos_a", "sonos_b"])
    await scenario.advance(2 * GROUPING_UPDATE_DELAY + 1)

    assert len(joined_at) == 1
    after_join = [
        round(time - joined_at[0], 3) for time in leader_recalculations if time > joined_at[0]
    ]
    assert after_join[0] < GROUPING_UPDATE_DELAY, after_join
    assert GROUPING_UPDATE_DELAY in after_join, after_join
    assert round(joined_at[0] - grouped_at, 3) == PLAYER_UPDATE_DEBOUNCE


async def test_polling_continues_after_a_protocols_poll_is_cancelled(scenario: Scenario) -> None:
    """A poll cancelled by its speaker does not stop the controller from polling the rest."""
    sonos = await scenario.add_provider("sonos")
    broken = sonos.protocol("sonos_broken", "Broken")
    healthy = sonos.protocol("sonos_healthy", "Healthy")
    for speaker in (broken, healthy):
        speaker._attr_needs_poll = True
        speaker._attr_poll_interval = 1
    broken_polls = 0
    healthy_polls: list[float] = []

    async def _broken_poll() -> None:
        nonlocal broken_polls
        broken_polls += 1
        raise asyncio.CancelledError

    async def _healthy_poll() -> None:
        healthy_polls.append(scenario.mass.loop.time())

    broken.poll = _broken_poll  # type: ignore[method-assign]
    healthy.poll = _healthy_poll  # type: ignore[method-assign]
    await scenario.register(broken)
    await scenario.register(healthy)
    await scenario.advance(2)

    assert broken_polls == 2
    assert healthy_polls == [CLOCK_START + 1, CLOCK_START + 2]


async def test_polling_loop_still_stops_with_its_own_cancellation(scenario: Scenario) -> None:
    """The poll loop propagates the cancellation that stops the server."""
    sonos = await scenario.add_provider("sonos")
    speaker = sonos.protocol("sonos_speaker", "Speaker")
    speaker._attr_needs_poll = True
    started = asyncio.Event()

    async def _blocked_poll() -> None:
        started.set()
        await asyncio.Event().wait()

    speaker.poll = _blocked_poll  # type: ignore[method-assign]
    await scenario.register(speaker)
    await scenario.advance(1)

    task = scenario.mass.players._poll_task
    assert task is not None
    assert started.is_set()
    task.cancel()
    await scenario.settle()

    assert task.done()
    assert task.cancelled()
