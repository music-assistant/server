"""Tests for the AirPlay Receiver setup flow (players step on setup and reconfigure)."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest import mock

from music_assistant_models.enums import FlowStepType, PlayerType

from music_assistant.helpers.config_entries import CONF_CONNECTED_PLAYERS
from music_assistant.models.setup_flow import SetupFlowContext, SetupFlowError, SetupSession
from music_assistant.providers.airplay_receiver import setup_flow as airplay_receiver_flow

if TYPE_CHECKING:
    from music_assistant_models.setup_flow import SetupFlowStep

_PLAYERS = [
    SimpleNamespace(player_id=player_id, name=name, type=PlayerType.PLAYER, session_only=False)
    for player_id, name in (("player_b", "Player B"), ("player_a", "Player A"))
]


def _make_session(
    *,
    kind: str = "setup",
    values: dict[str, Any] | None = None,
    finish: Any | None = None,
    players: list[Any] | None = None,
) -> tuple[SetupSession, dict[str, Any]]:
    """Return a real setup session and the setup data collected by its finish handler."""
    mass = mock.Mock()
    mass.players.all_players.return_value = players or []
    collected: dict[str, Any] = {}

    async def _default_finish(_session: SetupSession, submitted: dict[str, Any]) -> dict[str, str]:
        collected.update(submitted)
        return {"instance_id": "airplay_receiver"}

    context = SetupFlowContext(
        kind="reconfigure" if kind == "reconfigure" else "setup",
        reason="user",
        domain="airplay_receiver",
        instance_id="airplay_receiver" if kind == "reconfigure" else None,
        values=values or {},
    )
    return SetupSession(mass, "flow-test", context, finish or _default_finish), collected


async def _wait_for_form(
    session: SetupSession, previous: SetupFlowStep | None = None
) -> SetupFlowStep:
    """Wait until a (new) form step is published and return it."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        step = session.current_step
        if step is not None and step.type == FlowStepType.FORM and step is not previous:
            return step
        await asyncio.sleep(0.01)
    raise AssertionError("form step not published")


async def _wait_finished(session: SetupSession) -> None:
    """Wait for a setup session to finish."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if session.finished:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("setup flow did not finish")


def _players_entry(step: SetupFlowStep) -> Any:
    """Return the connected players entry from a step."""
    return next(entry for entry in step.entries if entry.key == CONF_CONNECTED_PLAYERS)


async def test_setup_stores_picked_players_as_options() -> None:
    """Adding the plugin asks for the players and stores the pick as the option."""
    session, collected = _make_session(players=_PLAYERS)
    task = asyncio.create_task(airplay_receiver_flow.run_setup(session))
    step = await _wait_for_form(session)

    assert step.step_id == "players"
    assert step.last_step is True
    entry = _players_entry(step)
    assert [option.value for option in entry.options] == ["player_a", "player_b"]
    assert entry.value == []

    session.handle_submit({CONF_CONNECTED_PLAYERS: ["player_a"]})
    await _wait_finished(session)
    await task

    assert collected == {}
    assert session.finish_options == {CONF_CONNECTED_PLAYERS: ["player_a"]}


async def test_reconfigure_prefills_current_players_and_stores_new_pick() -> None:
    """Reconfigure shows the current players and stores the new pick."""
    session, collected = _make_session(
        kind="reconfigure", values={CONF_CONNECTED_PLAYERS: ["player_b"]}, players=_PLAYERS
    )
    task = asyncio.create_task(airplay_receiver_flow.run_setup(session))
    step = await _wait_for_form(session)

    assert step.step_id == "players"
    assert _players_entry(step).value == ["player_b"]

    session.handle_submit({CONF_CONNECTED_PLAYERS: ["player_a", "player_b"]})
    await _wait_finished(session)
    await task

    assert collected == {}
    assert session.finish_options == {CONF_CONNECTED_PLAYERS: ["player_a", "player_b"]}


async def test_setup_without_players_finishes_without_step() -> None:
    """Without a player to pick the flow finishes right away and stores no players."""
    session, collected = _make_session()

    await airplay_receiver_flow.run_setup(session)

    assert session.finished
    assert collected == {}
    assert session.finish_options == {}


async def test_finish_failure_shows_players_step_again_with_error() -> None:
    """A failed finish re-renders the players step with the error and the pick; a retry succeeds."""
    failures = iter([True, False])

    async def finish(_session: SetupSession, _submitted: dict[str, Any]) -> dict[str, str]:
        if next(failures):
            raise SetupFlowError("boom")
        return {"instance_id": "airplay_receiver"}

    session, _unused = _make_session(finish=finish, players=_PLAYERS)
    task = asyncio.create_task(airplay_receiver_flow.run_setup(session))
    step = await _wait_for_form(session)

    session.handle_submit({CONF_CONNECTED_PLAYERS: ["player_b"]})
    step = await _wait_for_form(session, step)
    assert step.step_id == "players"
    assert step.errors == {"base": "boom"}
    assert _players_entry(step).value == ["player_b"]

    session.handle_submit({CONF_CONNECTED_PLAYERS: ["player_b"]})
    await _wait_finished(session)
    await task

    assert session.finish_options == {CONF_CONNECTED_PLAYERS: ["player_b"]}
