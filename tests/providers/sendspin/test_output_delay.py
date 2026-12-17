"""Tests for the Sendspin player's output delay handling."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from aiosendspin.models.types import PlayerCommand
from aiosendspin.server.roles.player.events import OutputDelayChangedEvent
from aiosendspin.server.roles.player.v1 import PlayerPersistentState
from music_assistant_models.config_entries import ConfigEntry, PlayerConfig
from music_assistant_models.enums import ConfigEntryType, ProtocolRole

from music_assistant.models.troubleshoot import PROBLEM_OUT_OF_SYNC
from music_assistant.providers.sendspin.calibration_session import CalibrationPlayer
from music_assistant.providers.sendspin.constants import (
    CONF_SENDSPIN_STATIC_DELAY,
    TROUBLESHOOT_SENDSPIN_SYNC_STEP_ID,
)
from music_assistant.providers.sendspin.player import SendspinBasePlayer, SendspinPlayer

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


def _player(configured_delay: int) -> MagicMock:
    player = MagicMock()
    player.protocol_id = "p1"
    player.static_delay_default_ms = 0
    player.config.values = {CONF_SENDSPIN_STATIC_DELAY: MagicMock()}
    player.config.get_value.return_value = configured_delay
    return player


def _unregistered_player(mass: MusicAssistant) -> SendspinPlayer:
    """
    Return a player that holds the base config it is constructed with.

    :param mass: The Music Assistant instance the player belongs to.
    """
    player = object.__new__(SendspinPlayer)
    player.mass = mass
    player._provider = MagicMock()
    player.logger = logging.getLogger("test.sendspin")
    player._protocol_id = "p1"
    player._player = None
    player._config = mass.config.get_base_protocol_config("p1", "sendspin")
    mass.players = MagicMock()
    mass.players.get_protocol.return_value = player
    return player


def _load_config(mass: MusicAssistant, player: SendspinPlayer) -> PlayerConfig:
    """
    Return the player's config with its static delay entry, as registration loads it.

    :param mass: The Music Assistant instance holding the stored config.
    :param player: The player to load the config for.
    """
    entry = ConfigEntry(
        key=CONF_SENDSPIN_STATIC_DELAY,
        type=ConfigEntryType.INTEGER,
        default_value=player.static_delay_default_ms,
    )
    return cast(
        "PlayerConfig",
        PlayerConfig.parse([entry], mass.config._get_raw_protocol_config("p1", "sendspin")),
    )


def _create_record(mass: MusicAssistant) -> None:
    """
    Store the config of the protocol, as its first attach does.

    :param mass: The Music Assistant instance to store it in.
    """
    mass.config.create_protocol_record(
        "p1", provider="sendspin", player_id=None, role=ProtocolRole.AUDIO, default_name=None
    )


def _delay_role(delay_ms: int) -> MagicMock:
    """
    Return the player role of a native client that accepts a static delay and reports one.

    :param delay_ms: The delay the client reports.
    """
    return MagicMock(
        state_supported_commands=[PlayerCommand.SET_OUTPUT_DELAY],
        get_output_delay_ms=MagicMock(return_value=delay_ms),
    )


async def _run_config_hook(player: SendspinPlayer, player_role: MagicMock) -> None:
    """
    Run the hook registration calls once the config is loaded.

    :param player: The player to run the hook on.
    :param player_role: The player role of its client.
    """
    with (
        patch.object(SendspinPlayer, "_apply_preferred_format", AsyncMock()),
        patch.object(SendspinPlayer, "_player_role", new_callable=PropertyMock) as role,
    ):
        role.return_value = player_role
        await player.on_config_updated()


def _entries_player() -> SendspinPlayer:
    """Return a player of a regular client with only what its config entries read."""
    player = object.__new__(SendspinPlayer)
    player._protocol_id = "p1"
    player._provider = MagicMock(is_virtual_player=lambda _client_id: False)
    player.mass = MagicMock()
    return player


def test_device_reported_delay_is_stored() -> None:
    """A delay the device reports becomes the player's stored delay setting."""
    player = _player(configured_delay=0)

    SendspinPlayer.event_cb(player, MagicMock(), OutputDelayChangedEvent(output_delay_ms=120))

    player.mass.config.set_protocol_value.assert_called_once_with(
        "p1", CONF_SENDSPIN_STATIC_DELAY, 120
    )


@pytest.mark.parametrize(
    ("saved_delay", "reported_delay"),
    [(None, 180), (120, 180), (180, 0)],
    ids=["nothing_saved", "older_delay_saved", "calibration_restore_saved"],
)
async def test_a_client_registers_with_the_delay_it_keeps(
    mass_minimal: MusicAssistant, saved_delay: int | None, reported_delay: int
) -> None:
    """
    A native client keeps its delay, also one another server set, and gets no delay sent.

    Music Assistant takes the delay it reports in place of the default or what it saved,
    also a zero over the delay a calibration stored while the client was away.
    """
    player = _unregistered_player(mass_minimal)
    _create_record(mass_minimal)
    if saved_delay is not None:
        mass_minimal.config.set_protocol_value("p1", CONF_SENDSPIN_STATIC_DELAY, saved_delay)
    player._config = _load_config(mass_minimal, player)
    player_role = _delay_role(reported_delay)

    await _run_config_hook(player, player_role)

    assert (
        mass_minimal.config.get_protocol_value("p1", CONF_SENDSPIN_STATIC_DELAY) == reported_delay
    )
    player_role.set_output_delay.assert_not_called()


async def test_a_bridge_registers_with_the_delay_music_assistant_keeps(
    mass_minimal: MusicAssistant,
) -> None:
    """The delay of a bridge belongs to Music Assistant, which sends it what it saved."""
    player = _unregistered_player(mass_minimal)
    player._attr_underlying_protocol_id = "airplay_carrier"
    _create_record(mass_minimal)
    mass_minimal.config.set_protocol_value("p1", CONF_SENDSPIN_STATIC_DELAY, 120)
    player._config = _load_config(mass_minimal, player)
    player_role = _delay_role(0)

    await _run_config_hook(player, player_role)

    assert mass_minimal.config.get_protocol_value("p1", CONF_SENDSPIN_STATIC_DELAY) == 120
    player_role.set_output_delay.assert_called_once_with(120)


async def test_a_client_that_accepts_no_delay_keeps_what_music_assistant_saved(
    mass_minimal: MusicAssistant,
) -> None:
    """A client without the delay command has no delay of its own for the config to take."""
    player = _unregistered_player(mass_minimal)
    _create_record(mass_minimal)
    mass_minimal.config.set_protocol_value("p1", CONF_SENDSPIN_STATIC_DELAY, 120)
    player._config = _load_config(mass_minimal, player)
    player_role = _delay_role(180)
    player_role.state_supported_commands = []

    await _run_config_hook(player, player_role)

    assert mass_minimal.config.get_protocol_value("p1", CONF_SENDSPIN_STATIC_DELAY) == 120


async def test_a_bridge_gets_its_delay_when_the_entry_is_loaded_late(
    mass_minimal: MusicAssistant,
) -> None:
    """A bridge that accepts a delay only after it registered still gets what was saved."""
    player = _unregistered_player(mass_minimal)
    player._attr_underlying_protocol_id = "airplay_carrier"
    _create_record(mass_minimal)
    mass_minimal.config.set_protocol_value("p1", CONF_SENDSPIN_STATIC_DELAY, 120)
    player._config = _load_config(mass_minimal, player)
    player._agreed_static_delay = 120
    player_role = _delay_role(0)

    await _run_config_hook(player, player_role)

    assert mass_minimal.config.get_protocol_value("p1", CONF_SENDSPIN_STATIC_DELAY) == 120
    player_role.set_output_delay.assert_called_once_with(120)


async def test_a_delay_the_user_sets_reaches_the_client(mass_minimal: MusicAssistant) -> None:
    """Once registered, a delay the user sets is sent to the client, also a zero."""
    player = _unregistered_player(mass_minimal)
    _create_record(mass_minimal)
    mass_minimal.config.set_protocol_value("p1", CONF_SENDSPIN_STATIC_DELAY, 0)
    player._config = _load_config(mass_minimal, player)
    # registration took the 180 ms the client reported
    player._agreed_static_delay = 180
    player_role = _delay_role(180)

    await _run_config_hook(player, player_role)

    player_role.set_output_delay.assert_called_once_with(0)
    assert player._agreed_static_delay == 0


async def test_a_config_load_that_leaves_the_delay_alone_takes_the_clients(
    mass_minimal: MusicAssistant,
) -> None:
    """
    A pairing, or a save of another setting, loads the config again and sends no delay.

    The client keeps a delay it moved to while Music Assistant did not follow it, such as
    one another server set before a pairing recreated its roles.
    """
    player = _unregistered_player(mass_minimal)
    _create_record(mass_minimal)
    mass_minimal.config.set_protocol_value("p1", CONF_SENDSPIN_STATIC_DELAY, 180)
    player._config = _load_config(mass_minimal, player)
    player.unsub_event_cb = MagicMock()
    player._agreed_static_delay = 180
    player_role = _delay_role(240)

    await _run_config_hook(player, player_role)

    assert mass_minimal.config.get_protocol_value("p1", CONF_SENDSPIN_STATIC_DELAY) == 240
    player_role.set_output_delay.assert_not_called()


def test_unchanged_delay_is_not_stored_again() -> None:
    """A report matching the stored setting writes nothing."""
    player = _player(configured_delay=120)

    SendspinPlayer.event_cb(player, MagicMock(), OutputDelayChangedEvent(output_delay_ms=120))

    player.mass.config.set_protocol_value.assert_not_called()


@pytest.mark.parametrize(
    ("commands", "offered"),
    [
        ([PlayerCommand.SET_OUTPUT_DELAY], True),
        ([PlayerCommand.SET_STATIC_DELAY], True),
        ([PlayerCommand.VOLUME], False),
    ],
)
async def test_delay_setting_follows_the_declared_commands(
    commands: list[PlayerCommand], offered: bool
) -> None:
    """The delay setting shows for either delay command a player declares."""
    player = _entries_player()
    player_role = MagicMock()
    player_role.get_supported_formats.return_value = []
    player_role.state_supported_commands = commands

    with (
        patch.object(SendspinBasePlayer, "get_config_entries", AsyncMock(return_value=[])),
        patch.object(SendspinPlayer, "_player_role", new_callable=PropertyMock) as role,
    ):
        role.return_value = player_role
        entries = await player.get_config_entries()

    assert (CONF_SENDSPIN_STATIC_DELAY in {entry.key for entry in entries}) is offered


@pytest.mark.parametrize(
    ("eligible", "handover_step_id"),
    [
        (["own", "other"], TROUBLESHOOT_SENDSPIN_SYNC_STEP_ID),
        # nothing to measure it against
        (["own"], None),
        # it can not take part itself
        (["other", "third"], None),
    ],
)
async def test_out_of_sync_hands_over_to_sendspin_sync_when_it_can_measure(
    eligible: list[str], handover_step_id: str | None
) -> None:
    """Measuring is offered for a player Sendspin Sync lists, next to another speaker."""
    player = _entries_player()
    player._player = MagicMock(player_id="own")
    cast("MagicMock", player._provider).calibration.get_eligible_players = AsyncMock(
        return_value=[
            CalibrationPlayer(player_id, player_id, busy=False, adjustable=True, silent=False)
            for player_id in eligible
        ]
    )
    player_role = MagicMock(state_supported_commands=[PlayerCommand.SET_STATIC_DELAY])

    with patch.object(SendspinPlayer, "_player_role", new_callable=PropertyMock) as role:
        role.return_value = player_role
        (problem,) = await player.get_troubleshoot_problems()

    assert problem.id == PROBLEM_OUT_OF_SYNC
    assert problem.settings == {CONF_SENDSPIN_STATIC_DELAY: None}
    assert problem.handover_step_id == handover_step_id


async def test_out_of_sync_is_not_declared_for_a_device_that_takes_no_delay() -> None:
    """A device without a delay command gets no out of sync problem, so no hand-over either."""
    player = _entries_player()
    player_role = MagicMock(state_supported_commands=[PlayerCommand.VOLUME])

    with patch.object(SendspinPlayer, "_player_role", new_callable=PropertyMock) as role:
        role.return_value = player_role
        problems = await player.get_troubleshoot_problems()

    assert problems == []
    cast("MagicMock", player._provider).calibration.get_eligible_players.assert_not_called()


@pytest.mark.parametrize(
    ("connected", "commands", "noted"),
    [
        (False, [PlayerCommand.SET_STATIC_DELAY], True),
        (False, [PlayerCommand.VOLUME], False),
        (True, [PlayerCommand.SET_STATIC_DELAY], False),
    ],
)
async def test_a_detached_player_says_when_its_delay_setting_returns(
    connected: bool, commands: list[PlayerCommand], noted: bool
) -> None:
    """The note follows the commands the disconnected device last declared."""
    player = _entries_player()
    player.api = MagicMock()
    player.api.is_connected = connected
    player.api.get_role_state.return_value = PlayerPersistentState(
        state_supported_commands=commands
    )

    with (
        patch.object(SendspinBasePlayer, "get_config_entries", AsyncMock(return_value=[])),
        patch.object(SendspinPlayer, "_player_role", new_callable=PropertyMock) as role,
    ):
        role.return_value = None
        entries = await player.get_config_entries()

    assert ("sendspin_static_delay_disconnected" in {entry.key for entry in entries}) is noted
