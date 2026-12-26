"""Tests for switching a player on to measure it, and off again, with the real player controller."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from music_assistant.constants import (
    CONF_POWER_CONTROL_CUTS_POWER,
    DEFAULT_POWER_ON_STARTUP_TIME,
)
from music_assistant.controllers.players.power import EXTERNAL_POWER_OFF_STOP_DELAY
from music_assistant.controllers.room_correction.constants import SessionState
from tests.controllers.room_correction.common import FakeCapture, FakeEngine
from tests.scenarios.harness import Scenario

if TYPE_CHECKING:
    import pathlib
    from collections.abc import AsyncGenerator

    from tests.scenarios.harness import FakePowerControl, FakeProtocol


@pytest.fixture
async def scenario(tmp_path: pathlib.Path) -> AsyncGenerator[Scenario]:
    """Boot a real server with fake player providers and an instant room correction engine."""
    scenario = Scenario(tmp_path)
    try:
        await scenario.start()
        scenario.mass.room_correction.engine = FakeEngine()
        yield scenario
    finally:
        await scenario.close()


async def _player_on_a_plug(
    scenario: Scenario, *, cuts_power: bool
) -> tuple[FakeProtocol, FakePowerControl, str]:
    """Return a speaker, the switched-off plug it is on and the id of its player."""
    provider = await scenario.add_provider("sonos")
    speaker = provider.protocol("sonos_den", "Den", role="native")
    await scenario.register(speaker)
    await scenario.idle()
    player_id = scenario.single_player(speaker).player_id
    plug = await scenario.add_power_control("switch.den", "Plug", powered=True)
    await scenario.configure_player(player_id, power_control=plug.control_id)
    await scenario.configure_player(player_id, **{CONF_POWER_CONTROL_CUTS_POWER: cuts_power})
    await scenario.switch(plug, False)
    await scenario.advance(EXTERNAL_POWER_OFF_STOP_DELAY)
    await scenario.idle()
    return speaker, plug, player_id


async def _measure(scenario: Scenario, player_id: str) -> str:
    """Start the phone check of a new session on a player, returning the session's id."""
    controller = scenario.mass.room_correction
    start = await scenario.command(controller.start_session(player_id))
    session_id = (await start).session_id
    session = controller.sessions[session_id]
    await session.attach_capture(FakeCapture())  # type: ignore[arg-type]
    session.measure()
    await scenario.settle()
    return session_id


async def test_player_that_reports_it_on_only_after_the_cancel_is_switched_off(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel right after the switch on waits for the player to come on, to switch it off."""
    _, plug, player_id = await _player_on_a_plug(scenario, cuts_power=False)
    set_power = scenario._set_power
    # the plug reports a switch only a moment after the command
    monkeypatch.setattr(scenario, "_set_power", lambda *_args: None)
    session_id = await _measure(scenario, player_id)
    assert plug.commands == [True]

    cancel = await scenario.command(scenario.mass.room_correction.cancel_session(session_id))
    await scenario.advance(1)
    monkeypatch.setattr(scenario, "_set_power", set_power)
    await scenario.switch(plug, True)
    await scenario.advance(1)

    await cancel
    assert plug.commands == [True, False]


@pytest.mark.parametrize("starts_up", [False, True], ids=["never_back", "cancelled"])
async def test_player_whose_plug_was_switched_on_is_switched_off_at_it(
    scenario: Scenario, starts_up: bool
) -> None:
    """The plug goes off again after a cancel, and when the speaker never comes back on it."""
    speaker, plug, player_id = await _player_on_a_plug(scenario, cuts_power=True)
    session_id = await _measure(scenario, player_id)
    session = scenario.mass.room_correction.sessions[session_id]
    if not starts_up:
        scenario.expect_log("Could not switch on player")
        scenario.expect_log("Could not stop player")
        await scenario.report(speaker, available=False)
        await scenario.advance(DEFAULT_POWER_ON_STARTUP_TIME + 1)
        assert session.error is not None

    cancel = await scenario.command(scenario.mass.room_correction.cancel_session(session_id))
    await scenario.advance(5)

    await cancel
    assert session.state == SessionState.CANCELLED
    assert plug.commands == [True, False]
