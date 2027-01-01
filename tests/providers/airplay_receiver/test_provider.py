"""Unit tests for the AirPlay Receiver provider (ports + daemon reconciliation)."""

from __future__ import annotations

import asyncio
import re
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, patch
from weakref import WeakKeyDictionary

import ifaddr
import pytest
from music_assistant_models.enums import ContentType, EventType, MediaType, PlayerType
from music_assistant_models.errors import AudioError, PlayerCommandFailed, PlayerUnavailableError
from music_assistant_models.event import MassEvent
from music_assistant_models.media_items import AudioFormat
from zeroconf import NonUniqueNameException

from music_assistant.helpers.config_entries import (
    CONF_CONNECTED_PLAYERS,
    CONF_PUBLISH_NAME_TEMPLATE,
)
from music_assistant.helpers.player import PlayerAvailabilityTracker
from music_assistant.helpers.timeline_clock import TimelineClock
from music_assistant.models.player import Player
from music_assistant.providers.airplay_receiver import (
    AirPlayReceiverProvider,
    airplay_receiver_ports,
)
from music_assistant.providers.airplay_receiver.block_audio import PcmFormat
from music_assistant.providers.airplay_receiver.helpers import (
    ShairportSyncCapabilities,
    get_shairport_sync_capabilities,
)
from music_assistant.providers.airplay_receiver.metadata import MdnsService
from tests.common import use_queue_id_binding

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant_models.config_entries import ConfigValueType

    from music_assistant.helpers.live_timing import LiveTiming
from music_assistant.providers.airplay_receiver.provider import _ReceiverDaemon

MODULE = "music_assistant.providers.airplay_receiver.provider"
HELPERS = "music_assistant.providers.airplay_receiver.helpers"

# --- Port derivation -----------------------------------------------------------


def test_airplay_receiver_ports_are_deterministic() -> None:
    """The port derivation must be stable across processes/restarts (unlike ``hash()``)."""
    # pinned expectations guard against accidental changes to the derivation:
    # the AirPlay provider relies on reproducing these ports from config alone
    assert airplay_receiver_ports("airplay_receiver", ["player-a", "player-b"]) == {
        "player-a": 7765,
        "player-b": 7158,
    }


def test_airplay_receiver_ports_stay_in_expected_range_and_unique() -> None:
    """Derived ports stay within the 7000-7999 AirPlay range and never collide."""
    ports = airplay_receiver_ports("airplay_receiver", [f"player{index}" for index in range(50)])
    assert all(7000 <= port <= 7999 for port in ports.values())
    assert len(set(ports.values())) == 50


def test_airplay_receiver_ports_deduplicates_player_ids() -> None:
    """A duplicated player id claims a single port instead of probing extra slots."""
    ports = airplay_receiver_ports("airplay_receiver", ["player-a", "player-a"])
    assert ports == {"player-a": 7765}


def test_airplay_receiver_ports_collision_probing_is_order_independent() -> None:
    """Colliding derivations probe deterministically regardless of the input order."""
    # player22 and player23 both derive base port 7525 for this instance id
    colliding = ["player22", "player23"]
    ports = airplay_receiver_ports("airplay_receiver", colliding)
    assert ports == {"player22": 7525, "player23": 7526}
    assert airplay_receiver_ports("airplay_receiver", list(reversed(colliding))) == ports


# --- Daemon reconciliation -----------------------------------------------------


@dataclass
class _ReconcileMocks:
    """The mocked collaborators of a reconcile-test provider."""

    mass: MagicMock
    start_receiver: MagicMock
    stop_receiver: AsyncMock


def _reconcile_provider(
    assigned: tuple[str, ...],
    registered: dict[str, str],
    unavailable: set[str] | None = None,
    legacy_ids: dict[str, str] | None = None,
    corrections: dict[str, int] | None = None,
    groups: dict[str, list[str]] | None = None,
    player_types: dict[str, PlayerType] | None = None,
) -> tuple[AirPlayReceiverProvider, _ReconcileMocks]:
    """
    Build a bare provider with the real reconcile logic and mocked daemon control.

    :param assigned: The connected player ids the provider was loaded with.
    :param registered: Currently registered player ids mapped to their display name.
    :param unavailable: Registered player ids that are currently unavailable.
    :param legacy_ids: The ids of merged players, mapped to the player they went into;
        the caller may change it afterwards.
    :param corrections: The lip sync correction set for a connected player, by its id;
        the caller may change it afterwards.
    :param groups: Registered group player ids mapped to their members.
    :param player_types: The type of registered players that are no plain player or group.
    """
    prov = AirPlayReceiverProvider.__new__(AirPlayReceiverProvider)
    prov.logger = MagicMock()
    prov.config = MagicMock()
    prov.manifest = MagicMock(domain="airplay_receiver")
    prov.mass = mass = MagicMock()
    use_queue_id_binding(mass.player_queues)
    prov._daemons = {}
    prov._failed_player_ids = set()
    prov._reconcile_lock = asyncio.Lock()
    prov._unload_called = False
    prov._unsubscribe = None
    prov._assigned_player_ids = assigned
    values: dict[str, ConfigValueType] = {
        CONF_CONNECTED_PLAYERS: list(assigned),
        CONF_PUBLISH_NAME_TEMPLATE: "player_mass",
    }
    corrected = corrections if corrections is not None else {}

    def get_config_value(
        key: str, default: ConfigValueType = None, **_kwargs: object
    ) -> ConfigValueType:
        if key.startswith("lip_sync_correction_"):
            return corrected.get(key.removeprefix("lip_sync_correction_"), default)
        return values.get(key, default)

    prov.get_config_value = MagicMock(  # type: ignore[method-assign]
        side_effect=get_config_value
    )

    legacy = legacy_ids if legacy_ids is not None else {}

    def get_player(player_id: str) -> MagicMock | None:
        player_id = legacy.get(player_id, player_id)
        if player_id not in registered:
            return None
        player = MagicMock()
        player.player_id = player_id
        player.name = registered[player_id]
        player.available = player_id not in (unavailable or set())
        player.type = (player_types or {}).get(player_id, PlayerType.PLAYER)
        if groups and player_id in groups:
            player.type = PlayerType.GROUP
            player.group_members = groups[player_id]
        return player

    mass.players.get_player.side_effect = get_player
    mass.players.resolve_player_id.side_effect = lambda player_id: legacy.get(player_id, player_id)
    prov._availability = PlayerAvailabilityTracker(mass)

    def start_receiver(player_id: str, _player: MagicMock, airplay_name: str) -> None:
        # stop_called / active_player_id are spelled out: a bare MagicMock attribute is
        # truthy, which would trip the stopped-daemon guard and the deselect path
        prov._daemons[player_id] = MagicMock(
            player_id=player_id,
            airplay_name=airplay_name,
            lip_sync_correction_ms=corrected.get(player_id, 0),
            stop_called=False,
            active_player_id=None,
        )

    start_mock = MagicMock(side_effect=start_receiver)
    stop_mock = AsyncMock()
    prov._start_receiver = start_mock  # type: ignore[method-assign]
    prov._stop_receiver = stop_mock  # type: ignore[method-assign]
    return prov, _ReconcileMocks(mass=mass, start_receiver=start_mock, stop_receiver=stop_mock)


async def test_reconcile_starts_daemon_when_assigned_player_registers() -> None:
    """A daemon starts only once its connected player has actually registered."""
    registered: dict[str, str] = {}
    prov, mocks = _reconcile_provider(("p1",), registered)

    # cold boot: the player has not registered yet, so nothing starts
    await prov._reconcile()
    mocks.start_receiver.assert_not_called()

    registered["p1"] = "Kitchen"
    await prov._reconcile()
    mocks.start_receiver.assert_called_once()
    assert mocks.start_receiver.call_args.args[2] == "Kitchen | Music Assistant"
    assert "p1" in prov._daemons


async def test_reconcile_restarts_daemon_on_advertised_name_drift() -> None:
    """A renamed player gets its daemon restarted with the new advertised name."""
    registered = {"p1": "Kitchen"}
    prov, mocks = _reconcile_provider(("p1",), registered)
    await prov._reconcile()
    old_daemon = prov._daemons["p1"]

    # a second pass without changes is a no-op
    await prov._reconcile()
    mocks.stop_receiver.assert_not_awaited()
    assert mocks.start_receiver.call_count == 1

    # a live session on the old daemon is released before the daemon is replaced
    old_daemon.active_player_id = "consumer"
    registered["p1"] = "Cellar"
    await prov._reconcile()
    mocks.stop_receiver.assert_awaited_once_with(old_daemon)
    assert prov._daemons["p1"].airplay_name == "Cellar | Music Assistant"
    mocks.mass.players.deselect_source.assert_called_once()
    assert mocks.mass.players.deselect_source.call_args.args[0] == "consumer"


async def test_a_changed_lip_sync_correction_restarts_only_its_own_receiver() -> None:
    """Saving a new correction restarts the receiver of that player, not the provider."""
    corrections: dict[str, int] = {}
    prov, mocks = _reconcile_provider(
        ("p1", "p2"), {"p1": "Kitchen", "p2": "Office"}, corrections=corrections
    )
    await prov._reconcile()
    old_daemon, other_daemon = prov._daemons["p1"], prov._daemons["p2"]

    corrections["p1"] = 500
    new_config = MagicMock()
    await prov.update_config(new_config, {"values/lip_sync_correction_p1"})

    mocks.stop_receiver.assert_awaited_once_with(old_daemon)
    assert prov._daemons["p1"].lip_sync_correction_ms == 500
    assert prov._daemons["p2"] is other_daemon
    assert prov.config is new_config
    mocks.mass.call_later.assert_not_called()


async def test_other_settings_changed_with_a_lip_sync_correction_reload_the_provider() -> None:
    """A correction saved together with another setting takes the regular reload."""
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"})
    await prov._reconcile()

    await prov.update_config(
        MagicMock(),
        {"values/lip_sync_correction_p1", f"values/{CONF_PUBLISH_NAME_TEMPLATE}"},
    )

    mocks.stop_receiver.assert_not_awaited()
    mocks.mass.call_later.assert_called_once()


async def test_every_receiver_has_a_lip_sync_correction_setting() -> None:
    """The settings hold one correction per receiver, named after the player it plays on."""
    prov, mocks = _reconcile_provider(
        ("p_old", "p_new", "p_offline"), {"p_new": "Kitchen"}, legacy_ids={"p_old": "p_new"}
    )
    mocks.mass.players.all_players.return_value = []

    entries = [
        entry
        for entry in await prov.get_config_entries()
        if entry.key.startswith("lip_sync_correction")
    ]

    # two connected players that were merged share one receiver, and so one setting
    assert {entry.key: entry.translation_params for entry in entries} == {
        "lip_sync_correction_p_new": ["Kitchen"],
        "lip_sync_correction_p_offline": ["p_offline"],
    }
    assert {(entry.default_value, entry.range) for entry in entries} == {(0, (0, 700))}


async def test_reconcile_keeps_daemon_for_temporarily_unavailable_player() -> None:
    """A temporarily unregistered player keeps its running daemon (stable identity)."""
    registered = {"p1": "Kitchen"}
    prov, mocks = _reconcile_provider(("p1",), registered)
    await prov._reconcile()
    daemon = prov._daemons["p1"]

    registered.clear()
    await prov._reconcile()
    mocks.stop_receiver.assert_not_awaited()
    assert prov._daemons["p1"] is daemon


async def test_reconcile_keeps_daemon_for_a_registered_player_turning_unavailable() -> None:
    """A registered player that turns unavailable keeps its running receiver (stable identity)."""
    unavailable: set[str] = set()
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"}, unavailable)
    await prov._reconcile()
    daemon = prov._daemons["p1"]

    unavailable.add("p1")
    await prov._on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="p1"))
    mocks.stop_receiver.assert_not_awaited()
    assert prov._daemons["p1"] is daemon


async def test_player_removed_event_stops_daemon() -> None:
    """A permanently removed player gets its daemon stopped and dropped."""
    registered = {"p1": "Kitchen"}
    prov, mocks = _reconcile_provider(("p1",), registered)
    await prov._reconcile()
    daemon = prov._daemons["p1"]

    await prov._on_player_event(MassEvent(event=EventType.PLAYER_REMOVED, object_id="p1"))
    mocks.stop_receiver.assert_awaited_once_with(daemon)
    assert not prov._daemons


async def test_receiver_of_a_merged_player_runs_once_under_its_stored_id() -> None:
    """A connected player merged before the load gets one receiver, on the player it went into."""
    prov, mocks = _reconcile_provider(
        ("p_old",), {"p_new": "Kitchen"}, legacy_ids={"p_old": "p_new"}
    )

    await prov._reconcile()
    await prov._reconcile()

    mocks.start_receiver.assert_called_once()
    assert mocks.start_receiver.call_args.args[1].player_id == "p_new"
    # the receiver keeps the port the AirPlay provider derives from the stored id
    assert list(prov._daemons) == ["p_old"]
    assert prov.get_player_audio_sources("p_new") == [prov._daemons["p_old"].audio_source]


async def test_receiver_follows_a_connected_player_that_is_merged_into_another() -> None:
    """A merge of the connected player keeps its receiver, which plays on the kept player."""
    registered = {"p_old": "Kitchen"}
    legacy_ids: dict[str, str] = {}
    prov, mocks = _reconcile_provider(("p_old",), registered, legacy_ids=legacy_ids)
    await prov.loaded_in_mass()
    daemon = prov._daemons["p_old"]

    registered.pop("p_old")
    registered["p_new"] = "Kitchen"
    legacy_ids["p_old"] = "p_new"
    await prov._on_player_event(MassEvent(event=EventType.PLAYER_REMOVED, object_id="p_old"))

    mocks.stop_receiver.assert_not_awaited()
    assert prov._daemons == {"p_old": daemon}
    # the events of the player it went into are followed from now on
    assert mocks.mass.subscribe.call_args.kwargs["id_filter"] == ("p_new",)
    await prov._on_player_event(MassEvent(event=EventType.PLAYER_REMOVED, object_id="p_new"))
    mocks.stop_receiver.assert_awaited_once_with(daemon)


async def test_merge_of_two_connected_players_keeps_the_receiver_of_the_one_that_stays() -> None:
    """Two connected players turn out to be one: one receiver stays, that of the kept player."""
    registered = {"p_old": "Kitchen", "p_new": "Kitchen"}
    legacy_ids: dict[str, str] = {}
    prov, mocks = _reconcile_provider(("p_old", "p_new"), registered, legacy_ids=legacy_ids)
    await prov.loaded_in_mass()
    absorbed = prov._daemons["p_old"]
    kept = prov._daemons["p_new"]

    registered.pop("p_old")
    legacy_ids["p_old"] = "p_new"
    await prov._on_player_event(MassEvent(event=EventType.PLAYER_REMOVED, object_id="p_old"))
    await prov._reconcile()

    assert prov._daemons == {"p_new": kept}
    mocks.stop_receiver.assert_awaited_once_with(absorbed)
    assert prov.get_player_audio_sources("p_new") == [kept.audio_source]

    restarted, restarted_mocks = _reconcile_provider(
        ("p_old", "p_new"), registered, legacy_ids=legacy_ids
    )
    await restarted._reconcile()
    assert list(restarted._daemons) == ["p_new"]
    restarted_mocks.start_receiver.assert_called_once()


async def test_player_added_event_triggers_reconcile() -> None:
    """A player registering (cold boot path) starts its daemon via the event handler."""
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"})

    await prov._on_player_event(MassEvent(event=EventType.PLAYER_ADDED, object_id="p1"))
    mocks.start_receiver.assert_called_once()


async def test_loaded_in_mass_with_empty_connected_players_is_idle() -> None:
    """An empty connected-players selection loads the provider fully idle."""
    prov, mocks = _reconcile_provider((), {})

    await prov.loaded_in_mass()
    mocks.mass.subscribe.assert_not_called()
    mocks.start_receiver.assert_not_called()
    assert not prov._daemons


async def test_loaded_in_mass_subscribes_to_assigned_players_only() -> None:
    """Player events are only watched for the connected players."""
    prov, mocks = _reconcile_provider(("p1", "p2"), {})

    await prov.loaded_in_mass()
    mocks.mass.subscribe.assert_called_once()
    assert mocks.mass.subscribe.call_args.kwargs["id_filter"] == ("p1", "p2")


async def test_get_player_audio_sources_scopes_to_the_daemon_player() -> None:
    """Each receiver's source is bound to its own connected player only."""
    prov, _mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"})
    await prov._reconcile()
    daemon = prov._daemons["p1"]

    assert prov.get_player_audio_sources("p1") == [daemon.audio_source]
    assert prov.get_player_audio_sources("p2") == []


async def test_unload_stops_all_daemons() -> None:
    """Unload stops every running daemon and stops watching player events."""
    registered = {"p1": "Kitchen", "p2": "Garage"}
    prov, mocks = _reconcile_provider(("p1", "p2"), registered)
    await prov._reconcile()
    unsubscribe = MagicMock()
    prov._unsubscribe = unsubscribe

    await prov.unload()
    unsubscribe.assert_called_once()
    assert mocks.stop_receiver.await_count == 2
    assert not prov._daemons


async def test_give_up_receiver_stops_only_the_failed_daemon() -> None:
    """A permanently failed receiver is dropped while the other receivers keep running."""
    prov, mocks = _reconcile_provider(("p1", "p2"), {"p1": "Kitchen", "p2": "Garage"})
    await prov._reconcile()
    daemon = prov._daemons["p1"]
    daemon.active_player_id = "consumer"

    await prov._give_up_receiver(daemon, "shairport-sync daemon failed to start multiple times.")

    assert "p1" not in prov._daemons
    assert "p2" in prov._daemons
    mocks.stop_receiver.assert_awaited_once_with(daemon)
    assert prov._failed_player_ids == {"p1"}
    mocks.mass.players.trigger_player_update.assert_called_with("p1")
    mocks.mass.players.deselect_source.assert_called_once()
    cast("MagicMock", prov.logger).warning.assert_called_once()


async def test_reconcile_skips_a_given_up_receiver() -> None:
    """A receiver that gave up permanently is not relaunched by an ordinary reconcile."""
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"})
    prov._failed_player_ids = {"p1"}

    await prov._reconcile()

    mocks.start_receiver.assert_not_called()
    assert "p1" not in prov._daemons


async def test_player_added_gives_a_failed_receiver_a_fresh_start() -> None:
    """A player re-registering lifts the block and starts its receiver again."""
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"})
    prov._failed_player_ids = {"p1"}

    await prov._on_player_event(MassEvent(event=EventType.PLAYER_ADDED, object_id="p1"))

    assert "p1" not in prov._failed_player_ids
    mocks.start_receiver.assert_called_once()
    assert "p1" in prov._daemons


async def test_reconcile_waits_for_an_unavailable_player() -> None:
    """A registered but unavailable player gets its receiver once it turns available."""
    unavailable = {"p1"}
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"}, unavailable)

    await prov._reconcile()
    mocks.start_receiver.assert_not_called()

    unavailable.clear()
    await prov._reconcile()
    mocks.start_receiver.assert_called_once()
    assert "p1" in prov._daemons


async def test_player_turning_available_gives_a_failed_receiver_a_fresh_start() -> None:
    """A registered player that comes back lifts the block and starts its receiver again."""
    unavailable = {"p1"}
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"}, unavailable)
    prov._failed_player_ids = {"p1"}

    await prov._on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="p1"))
    assert prov._failed_player_ids == {"p1"}

    unavailable.clear()
    await prov._on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="p1"))

    assert "p1" not in prov._failed_player_ids
    mocks.start_receiver.assert_called_once()
    assert "p1" in prov._daemons


async def test_merged_player_turning_available_gives_its_failed_receiver_a_fresh_start() -> None:
    """The player a connected one was merged into coming back lifts the block of its receiver."""
    unavailable = {"p_new"}
    prov, mocks = _reconcile_provider(
        ("p_old",), {"p_new": "Kitchen"}, unavailable, legacy_ids={"p_old": "p_new"}
    )
    prov._failed_player_ids = {"p_old"}
    await prov._on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="p_new"))

    unavailable.clear()
    await prov._on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="p_new"))

    assert not prov._failed_player_ids
    mocks.start_receiver.assert_called_once()


async def test_update_of_an_available_player_keeps_a_failed_receiver_blocked() -> None:
    """A player that stayed available does not lift the block of its failed receiver."""
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"})
    mocks.mass.players.iter_players.return_value = [mocks.mass.players.get_player("p1")]
    prov._availability = PlayerAvailabilityTracker(mocks.mass)
    prov._failed_player_ids = {"p1"}

    await prov._on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="p1"))

    assert prov._failed_player_ids == {"p1"}
    mocks.start_receiver.assert_not_called()


async def test_give_up_on_a_replaced_receiver_is_a_noop() -> None:
    """A give-up landing after the receiver was replaced leaves the replacement running."""
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"})
    await prov._reconcile()
    old_daemon = prov._daemons["p1"]
    replacement = MagicMock(player_id="p1", airplay_name="Kitchen | Music Assistant")
    prov._daemons["p1"] = replacement

    await prov._give_up_receiver(old_daemon, "boom")

    mocks.stop_receiver.assert_not_awaited()
    assert not prov._failed_player_ids
    assert prov._daemons["p1"] is replacement


async def test_runner_exit_retries_before_the_restart_budget_is_spent() -> None:
    """A daemon exit within the restart budget schedules a delayed restart."""
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"})
    await prov._reconcile()
    daemon = prov._daemons["p1"]
    daemon.started = asyncio.Event()
    daemon.started.set()
    daemon.runner_error_count = 0
    daemon.client_connected = True

    prov._handle_runner_exit(daemon)

    assert daemon.runner_error_count == 1
    # the exit ended the client's session without shairport-sync telling so
    assert not daemon.client_connected
    mocks.mass.call_later.assert_called_once_with(2, prov._setup_shairport_daemon, daemon)


async def test_runner_exit_gives_up_once_the_restart_budget_is_spent() -> None:
    """Exhausting the restart budget gives up this receiver instead of unloading."""
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"})
    unload_with_error = MagicMock()
    prov.unload_with_error = unload_with_error  # type: ignore[method-assign]
    await prov._reconcile()
    daemon = prov._daemons["p1"]
    daemon.started = asyncio.Event()
    daemon.started.set()
    daemon.runner_error_count = 5

    prov._handle_runner_exit(daemon)
    # the give-up runs as a deferred task so it never stops its own runner task
    assert mocks.mass.create_task.call_args.kwargs == {"eager_start": False}
    await mocks.mass.create_task.call_args.args[0]

    assert "p1" not in prov._daemons
    assert prov._failed_player_ids == {"p1"}
    unload_with_error.assert_not_called()


async def test_runner_exit_without_any_output_unloads_the_provider() -> None:
    """A daemon that never produced any output is an environment-level provider failure."""
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"})
    unload_with_error = MagicMock()
    prov.unload_with_error = unload_with_error  # type: ignore[method-assign]
    await prov._reconcile()
    daemon = prov._daemons["p1"]
    daemon.started = asyncio.Event()

    prov._handle_runner_exit(daemon)

    unload_with_error.assert_called_once()
    mocks.mass.create_task.assert_not_called()


async def test_runner_exit_after_a_deliberate_stop_does_nothing() -> None:
    """A deliberately stopped receiver never restarts, gives up or unloads."""
    prov, mocks = _reconcile_provider(("p1",), {"p1": "Kitchen"})
    unload_with_error = MagicMock()
    prov.unload_with_error = unload_with_error  # type: ignore[method-assign]
    await prov._reconcile()
    daemon = prov._daemons["p1"]
    daemon.started = asyncio.Event()
    daemon.stop_called = True

    prov._handle_runner_exit(daemon)

    unload_with_error.assert_not_called()
    mocks.mass.create_task.assert_not_called()
    mocks.mass.call_later.assert_not_called()


def test_a_fatal_log_line_marks_the_daemon_started() -> None:
    """A fatal-error log line still proves the binary runs, routing exits to the restart path."""
    prov, _mocks = _reconcile_provider(("p1",), {})
    daemon = MagicMock(started=asyncio.Event())

    prov._process_shairport_log_line(daemon, "fatal error: Could not bind any listening ports")

    assert daemon.started.is_set()


# --- AirPlay client sessions ----------------------------------------------------


def _session_provider(
    connected: str,
    registered: dict[str, str],
    unavailable: set[str] | None = None,
    groups: dict[str, list[str]] | None = None,
    player_types: dict[str, PlayerType] | None = None,
) -> tuple[AirPlayReceiverProvider, _ReconcileMocks]:
    """
    Build a provider with a real receiver for one connected player and mocked playback.

    :param connected: The connected player of the receiver.
    :param registered: Currently registered player ids mapped to their display name.
    :param unavailable: Registered player ids that are currently unavailable.
    :param groups: Registered group player ids mapped to their members.
    :param player_types: The type of registered players that are no plain player or group.
    """
    prov, mocks = _reconcile_provider(
        (connected,), registered, unavailable, groups=groups, player_types=player_types
    )
    mocks.mass.runtime_path = "/ma-runtime"
    prov.config.instance_id = "airplay_receiver"
    prov.config.name = "AirPlay Receiver"
    prov.manifest = MagicMock(domain="airplay_receiver")
    prov._ports = {connected: 7000}
    prov._setup_shairport_daemon = MagicMock()  # type: ignore[method-assign]
    AirPlayReceiverProvider._start_receiver(
        prov, connected, mocks.mass.players.get_player(connected), "Receiver | Music Assistant"
    )
    mocks.mass.create_task.side_effect = lambda coro, **_kwargs: asyncio.ensure_future(coro)
    mocks.mass.player_queues.play_media = AsyncMock()
    mocks.mass.players.cmd_stop = AsyncMock()
    mocks.mass.players.deselect_source = AsyncMock()
    return prov, mocks


async def test_source_is_selectable_while_an_airplay_client_streams() -> None:
    """A player can switch back to the receiver for as long as the AirPlay client streams."""
    prov, mocks = _session_provider("p1", {"p1": "Kitchen"})
    daemon = prov._daemons["p1"]
    trigger_player_update = mocks.mass.players.trigger_player_update
    assert not prov.get_player_audio_sources("p1")[0].can_initiate

    prov._handle_play_state_change(daemon, "playing")
    await asyncio.sleep(0.01)
    # the player's cached source list follows
    trigger_player_update.assert_called_once_with("p1")
    await prov.on_source_selected("p1", "p1", "p1", "session1")
    # the player switches to its own queue: its standing source entry stays selectable
    await prov.on_source_unselected("p1", "p1", "session1")
    assert prov.get_player_audio_sources("p1")[0].can_initiate
    # and back to the source
    await prov.on_source_selected("p1", "p1", "p1", "session2")
    assert daemon.in_use_by_player == "p1"

    trigger_player_update.reset_mock()
    prov._handle_play_state_change(daemon, "stopped")
    assert not prov.get_player_audio_sources("p1")[0].can_initiate
    trigger_player_update.assert_called_once_with("p1")


async def test_selecting_the_source_without_a_streaming_client_is_refused() -> None:
    """Without an AirPlay client streaming there is nothing to play, so a selection fails."""
    prov, mocks = _session_provider("p1", {"p1": "Kitchen"})
    daemon = prov._daemons["p1"]
    # left over from a session the player switched away from
    daemon.active_player_id = "p1"

    with pytest.raises(RuntimeError):
        await prov.on_source_selected("p1", "p1", "p1", "session1")
    with pytest.raises(AudioError):
        await prov.get_stream_details("p1", MediaType.AUDIO_SOURCE)
    assert daemon.in_use_by_player is None
    mocks.mass.players.cmd_stop.assert_not_awaited()


async def test_selecting_the_source_stops_only_a_player_still_streaming_it() -> None:
    """A player that switched away from the source keeps playing when another one selects it."""
    prov, mocks = _session_provider("p1", {"p1": "Kitchen", "p2": "Bedroom"})
    daemon = prov._daemons["p1"]
    prov._handle_play_state_change(daemon, "playing")
    await asyncio.sleep(0.01)
    await prov.on_source_selected("p1", "p1", "p1", "session1")
    # p1 switches to its own queue
    await prov.on_source_unselected("p1", "p1", "session1")

    await prov.on_source_selected("p1", "p2", "p2", "session2")
    mocks.mass.players.cmd_stop.assert_not_awaited()

    await prov.on_source_selected("p1", "p1", "p1", "session3")
    mocks.mass.players.cmd_stop.assert_awaited_once_with("p2")


@pytest.mark.parametrize(
    ("codec", "pcm_format", "source", "decoded"),
    [
        pytest.param(
            "ALAC", PcmFormat(44100, 2, 16), ContentType.ALAC, ContentType.PCM_S16LE, id="realtime"
        ),
        pytest.param(
            "ALAC", PcmFormat(48000, 2, 24), ContentType.ALAC, ContentType.PCM_S24LE, id="lossless"
        ),
        pytest.param(
            "AAC", PcmFormat(48000, 2, 24), ContentType.AAC, ContentType.PCM_S24LE, id="aac"
        ),
    ],
)
async def test_stream_has_the_format_the_client_sends(
    codec: str, pcm_format: PcmFormat, source: ContentType, decoded: ContentType
) -> None:
    """A stream opens in the rate and depth of the arriving audio, and names its codec."""
    prov, _ = _session_provider("p1", {"p1": "Kitchen"})
    daemon = prov._daemons["p1"]
    daemon.client_active = True
    daemon.audio_reader = MagicMock(wait_for_format=AsyncMock(return_value=pcm_format))
    prov._on_metadata_update(daemon, {"source_codec": codec})

    streamdetails = await prov.get_stream_details("p1", MediaType.AUDIO_SOURCE)

    rate, _, depth = pcm_format
    assert streamdetails.audio_format == AudioFormat(
        content_type=source, sample_rate=rate, bit_depth=depth
    )
    assert streamdetails.decoded_audio_format == AudioFormat(
        content_type=decoded, sample_rate=rate, bit_depth=depth
    )


async def test_stream_names_the_codec_that_arrives_with_the_first_audio() -> None:
    """The codec of the previous client doesn't stick when the new one is reported late."""
    prov, _ = _session_provider("p1", {"p1": "Kitchen"})
    daemon = prov._daemons["p1"]
    daemon.client_active = True
    prov._on_metadata_update(daemon, {"source_codec": "ALAC"})

    async def _first_audio() -> PcmFormat:
        prov._on_metadata_update(daemon, {"source_codec": "AAC"})
        return PcmFormat(48000, 2, 24)

    daemon.audio_reader = MagicMock(wait_for_format=_first_audio)

    streamdetails = await prov.get_stream_details("p1", MediaType.AUDIO_SOURCE)

    assert streamdetails.audio_format.content_type is ContentType.AAC


async def test_codec_reported_during_a_stream_reaches_its_player() -> None:
    """A client that switches codec during a stream updates what the player shows."""
    prov, mocks = _session_provider("p1", {"p1": "Kitchen", "p2": "Bedroom"})
    daemon = prov._daemons["p1"]
    daemon.client_active = True
    update_codec = mocks.mass.players.audio_sources.update_codec

    prov._on_metadata_update(daemon, {"source_codec": "ALAC"})
    update_codec.assert_not_called()

    await prov.on_source_selected("p1", "p2", "p2", "session1")
    prov._on_metadata_update(daemon, {"source_codec": "AAC"})

    update_codec.assert_called_with("p2", "p1", "airplay_receiver", ContentType.AAC)


async def test_codec_changed_during_a_pause_reaches_the_player_on_resume() -> None:
    """A source that plays on shows the codec the client switched to while it was paused."""
    prov, mocks = _session_provider("p1", {"p1": "Kitchen"})
    daemon = prov._daemons["p1"]
    daemon.client_active = True
    update_codec = mocks.mass.players.audio_sources.update_codec
    prov._on_metadata_update(daemon, {"source_codec": "ALAC"})
    await prov.on_source_selected("p1", "p1", "p1", "session1")
    await prov.on_source_unselected("p1", "p1", "session1")
    update_codec.reset_mock()

    prov._on_metadata_update(daemon, {"source_codec": "AAC"})
    update_codec.assert_not_called()
    await prov.on_source_selected("p1", "p1", "p1", "session2")

    update_codec.assert_called_once_with("p1", "p1", "airplay_receiver", ContentType.AAC)


@pytest.mark.parametrize(
    ("protocol", "max_lead_ms"),
    [
        pytest.param(MagicMock(follows_source_play_times=True), None, id="at-its-play-times"),
        pytest.param(MagicMock(follows_source_play_times=False), 1000, id="as-it-arrives"),
        pytest.param(None, 1000, id="unknown"),
    ],
)
async def test_player_that_plays_audio_as_it_arrives_gets_it_at_a_fixed_lead(
    protocol: MagicMock | None, max_lead_ms: int | None
) -> None:
    """Only a player that follows the play times gets the audio as early as it can."""
    prov, mocks = _session_provider("p1", {"p1": "Kitchen"})
    daemon = prov._daemons["p1"]
    daemon.client_active = True
    get_output_protocol = mocks.mass.players.get_output_protocol
    get_output_protocol.return_value = protocol
    pcm_format = PcmFormat(44100, 2, 16)
    prov._stream_timings = WeakKeyDictionary()
    leads: list[int | None] = []

    async def _iter_audio(
        _timing: LiveTiming, _pcm_format: PcmFormat, max_lead_ms: int | None
    ) -> AsyncGenerator[bytes]:
        leads.append(max_lead_ms)
        yield b"audio"

    daemon.audio_reader = MagicMock(
        wait_for_format=AsyncMock(return_value=pcm_format), iter_audio=_iter_audio
    )

    await prov.on_source_selected("p1", "protocol1", "p1", "session1")
    streamdetails = await prov.get_stream_details("p1", MediaType.AUDIO_SOURCE)
    assert [chunk async for chunk in prov.get_audio_stream(streamdetails)] == [b"audio"]

    get_output_protocol.assert_called_once_with("protocol1")
    assert leads == [max_lead_ms]


async def test_stream_opens_without_audio_in_the_usual_format() -> None:
    """A client that connects without sending audio doesn't hold up the stream."""
    prov, _ = _session_provider("p1", {"p1": "Kitchen"})
    daemon = prov._daemons["p1"]
    daemon.client_active = True
    daemon.audio_reader = MagicMock(wait_for_format=asyncio.Event().wait)

    with patch(f"{MODULE}.AUDIO_FORMAT_TIMEOUT", 0.01):
        streamdetails = await prov.get_stream_details("p1", MediaType.AUDIO_SOURCE)

    assert streamdetails.decoded_audio_format == AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16
    )


async def test_playback_restarts_when_the_client_switches_format() -> None:
    """A format change plays the source again on its player, after a start still in flight."""
    prov, mocks = _session_provider("p1", {"p1": "Kitchen", "p2": "Bedroom"})
    daemon = prov._daemons["p1"]
    play_media = mocks.mass.player_queues.play_media
    in_flight = asyncio.Event()

    async def _play_media(*_args: str) -> None:
        await in_flight.wait()

    play_media.side_effect = _play_media
    prov._handle_play_state_change(daemon, "playing")
    await asyncio.sleep(0.01)
    # the user moved the source to another player
    await prov.on_source_selected("p1", "p2", "p2", "session1")
    streamdetails = await prov.get_stream_details("p1", MediaType.AUDIO_SOURCE)
    daemon.audio_stream = (streamdetails, MagicMock())

    prov._on_format_change(daemon, PcmFormat(48000, 2, 24))
    await asyncio.sleep(0.01)
    assert play_media.call_count == 1
    in_flight.set()
    await asyncio.sleep(0.01)
    assert [call.args for call in play_media.await_args_list] == [
        ("p1", str(daemon.audio_source.uri)),
        ("p2", str(daemon.audio_source.uri)),
    ]
    # the source keeps its stream details, so they have to carry the new format
    assert streamdetails.audio_format == AudioFormat(
        content_type=ContentType.ALAC, sample_rate=48000, bit_depth=24
    )
    assert streamdetails.decoded_audio_format == AudioFormat(
        content_type=ContentType.PCM_S24LE, sample_rate=48000, bit_depth=24
    )


async def test_format_change_starts_nothing_once_the_source_stopped() -> None:
    """A format change right before the end of the playback doesn't start it again."""
    prov, mocks = _session_provider("p1", {"p1": "Kitchen"})
    daemon = prov._daemons["p1"]
    daemon.client_active = True
    daemon.audio_stream = (MagicMock(), MagicMock())
    prov._on_format_change(daemon, PcmFormat(48000, 2, 24))
    await prov.on_source_selected("p1", "p1", "p1", "session1")
    prov._on_format_change(daemon, PcmFormat(48000, 2, 24))
    prov._handle_play_state_change(daemon, "stopped")
    await asyncio.sleep(0.01)
    mocks.mass.player_queues.play_media.assert_not_awaited()


async def test_playback_starts_once_an_unavailable_player_comes_back() -> None:
    """An AirPlay client that starts while the player is off is heard once the player is back."""
    unavailable = {"p1"}
    prov, mocks = _session_provider("p1", {"p1": "Kitchen"}, unavailable)
    daemon = prov._daemons["p1"]
    play_media = mocks.mass.player_queues.play_media
    play_media.side_effect = [PlayerUnavailableError("Player p1 is not available"), None]

    prov._handle_play_state_change(daemon, "playing")
    await asyncio.sleep(0.01)
    on_player_event = mocks.mass.subscribe.call_args.args[0]
    on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="p1"))
    await asyncio.sleep(0.01)
    assert play_media.await_count == 1

    unavailable.clear()
    on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="p1"))
    on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="p1"))
    await asyncio.sleep(0.01)
    assert play_media.await_count == 2
    play_media.assert_awaited_with("p1", str(daemon.audio_source.uri))
    mocks.mass.subscribe.return_value.assert_called_once()


async def test_playback_on_a_group_starts_once_one_of_its_speakers_comes_back() -> None:
    """A session on a group whose speakers are all off is heard once one speaker is back."""
    unavailable = {"m1", "m2"}
    prov, mocks = _session_provider(
        "g1",
        {"g1": "Living", "m1": "Left", "m2": "Right", "l1": "Lamp"},
        unavailable,
        {"g1": ["m1", "m2", "l1"]},
        {"l1": PlayerType.LIGHT},
    )
    daemon = prov._daemons["g1"]
    play_media = mocks.mass.player_queues.play_media
    play_media.side_effect = [
        PlayerCommandFailed("An empty group cannot play media, consider adding members first"),
        None,
    ]

    prov._handle_play_state_change(daemon, "playing")
    await asyncio.sleep(0.01)
    on_player_event = mocks.mass.subscribe.call_args.args[0]
    # a light that is on follows the group but cannot play it
    on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="l1"))
    await asyncio.sleep(0.01)
    assert play_media.await_count == 1

    unavailable.discard("m2")
    on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="m2"))
    await asyncio.sleep(0.01)
    assert play_media.await_count == 2
    play_media.assert_awaited_with("g1", str(daemon.audio_source.uri))


async def test_no_playback_starts_once_the_client_stopped_while_waiting() -> None:
    """A player that comes back after the AirPlay client stopped starts nothing."""
    unavailable = {"p1"}
    prov, mocks = _session_provider("p1", {"p1": "Kitchen"}, unavailable)
    daemon = prov._daemons["p1"]
    play_media = mocks.mass.player_queues.play_media
    play_media.side_effect = PlayerUnavailableError("Player p1 is not available")
    prov._handle_play_state_change(daemon, "playing")
    await asyncio.sleep(0.01)
    on_player_event = mocks.mass.subscribe.call_args.args[0]

    prov._handle_play_state_change(daemon, "stopped")
    unavailable.clear()
    on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="p1"))
    await asyncio.sleep(0.01)

    assert play_media.await_count == 1
    mocks.mass.subscribe.return_value.assert_called_once()


async def test_no_playback_starts_once_another_player_took_the_source_while_waiting() -> None:
    """A player that comes back does not take the source back from another player."""
    unavailable = {"p1"}
    prov, mocks = _session_provider("p1", {"p1": "Kitchen", "p2": "Bedroom"}, unavailable)
    daemon = prov._daemons["p1"]
    play_media = mocks.mass.player_queues.play_media
    play_media.side_effect = PlayerUnavailableError("Player p1 is not available")
    prov._handle_play_state_change(daemon, "playing")
    await asyncio.sleep(0.01)
    on_player_event = mocks.mass.subscribe.call_args.args[0]

    await prov.on_source_selected("p1", "p2", "p2", "session1")
    unavailable.clear()
    on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="p1"))
    await asyncio.sleep(0.01)

    assert play_media.await_count == 1
    mocks.mass.subscribe.return_value.assert_called_once()


async def test_a_start_failing_after_the_client_stopped_leaves_nothing_waiting() -> None:
    """A start that only fails once the AirPlay client stopped does not wait for the player."""
    prov, mocks = _session_provider("p1", {"p1": "Kitchen"}, {"p1"})
    daemon = prov._daemons["p1"]
    release = asyncio.Event()

    async def play_media(_player_id: str, _uri: str) -> None:
        await release.wait()
        raise PlayerUnavailableError("Player p1 is not available")

    mocks.mass.player_queues.play_media = play_media
    prov._handle_play_state_change(daemon, "playing")
    await asyncio.sleep(0.01)
    prov._handle_play_state_change(daemon, "stopped")
    release.set()
    await asyncio.sleep(0.01)

    assert daemon.pending_start_task is not None
    assert daemon.pending_start_task.exception() is None
    mocks.mass.subscribe.assert_not_called()


async def test_a_start_failing_after_another_player_took_over_leaves_nothing_waiting() -> None:
    """A start that only fails once another player took the source does not wait for the player."""
    prov, mocks = _session_provider("p1", {"p1": "Kitchen", "p2": "Bedroom"}, {"p1"})
    daemon = prov._daemons["p1"]
    release = asyncio.Event()

    async def play_media(_player_id: str, _uri: str) -> None:
        await release.wait()
        raise PlayerUnavailableError("Player p1 is not available")

    mocks.mass.player_queues.play_media = play_media
    prov._handle_play_state_change(daemon, "playing")
    await asyncio.sleep(0.01)
    await prov.on_source_selected("p1", "p2", "p2", "session1")
    release.set()
    await asyncio.sleep(0.01)

    assert daemon.pending_start_task is not None
    assert daemon.pending_start_task.exception() is None
    assert daemon.in_use_by_player == "p2"
    mocks.mass.subscribe.assert_not_called()


async def test_no_playback_starts_once_the_receiver_stopped_while_waiting() -> None:
    """A player that comes back after its receiver was stopped starts nothing."""
    unavailable = {"p1"}
    prov, mocks = _session_provider("p1", {"p1": "Kitchen"}, unavailable)
    daemon = prov._daemons["p1"]
    play_media = mocks.mass.player_queues.play_media
    play_media.side_effect = PlayerUnavailableError("Player p1 is not available")
    prov._handle_play_state_change(daemon, "playing")
    await asyncio.sleep(0.01)
    on_player_event = mocks.mass.subscribe.call_args.args[0]

    await AirPlayReceiverProvider._stop_receiver(prov, daemon)
    unavailable.clear()
    on_player_event(MassEvent(event=EventType.PLAYER_UPDATED, object_id="p1"))
    await asyncio.sleep(0.01)

    assert play_media.await_count == 1
    mocks.mass.subscribe.return_value.assert_called_once()


async def test_a_failed_start_on_a_player_that_can_play_is_not_retried() -> None:
    """A start that fails while the player can play has another cause, so nothing waits."""
    prov, mocks = _session_provider("p1", {"p1": "Kitchen"})
    daemon = prov._daemons["p1"]
    mocks.mass.player_queues.play_media.side_effect = PlayerCommandFailed("boom")

    prov._handle_play_state_change(daemon, "playing")
    await asyncio.sleep(0.01)

    assert daemon.pending_start_task is not None
    assert isinstance(daemon.pending_start_task.exception(), PlayerCommandFailed)
    mocks.mass.subscribe.assert_not_called()


# --- Receiver config ------------------------------------------------------------


async def test_receiver_config_starts_at_the_volume_of_the_player(tmp_path: Path) -> None:
    """The receiver's default volume is the level the player's state shows."""
    prov = AirPlayReceiverProvider.__new__(AirPlayReceiverProvider)
    prov.mass = MagicMock()
    player = MagicMock(spec=Player)
    player.volume_level = 40
    prov.mass.players.get_player.return_value = player
    daemon = MagicMock(
        player_id="pl0123456789ab",
        airplay_name="Player A",
        lip_sync_correction_ms=0,
        port=7000,
        config_file=str(tmp_path / "shairport.conf"),
    )
    daemon.metadata_pipe.path = str(tmp_path / "metadata")
    daemon.audio_pipe.path = str(tmp_path / "audio")

    await prov._create_config_file(daemon)

    prov.mass.players.get_player.assert_called_once_with("pl0123456789ab")
    # 40 % of the -30.0 to 0.0 dB range
    config = (tmp_path / "shairport.conf").read_text(encoding="utf-8")
    assert "default_airplay_volume = -18.0;" in config


@pytest.mark.parametrize(
    ("correction_ms", "offset", "lead"),
    [(0, "0.000", "1.500"), (500, "-0.500", "1.200"), (700, "-0.700", "1.000")],
)
async def test_receiver_config_plays_earlier_by_the_lip_sync_correction(
    tmp_path: Path, correction_ms: int, offset: str, lead: str
) -> None:
    """The correction is taken off the delay the AirPlay client asks for, and fits in it."""
    prov = AirPlayReceiverProvider.__new__(AirPlayReceiverProvider)
    prov.mass = MagicMock()
    prov.mass.players.get_player.return_value = None
    daemon = MagicMock(
        player_id="pl0123456789ab",
        airplay_name="Player A",
        lip_sync_correction_ms=correction_ms,
        port=7000,
        config_file=str(tmp_path / "shairport.conf"),
    )
    daemon.metadata_pipe.path = str(tmp_path / "metadata")
    daemon.audio_pipe.path = str(tmp_path / "audio")

    await prov._create_config_file(daemon)

    config = (tmp_path / "shairport.conf").read_text(encoding="utf-8")
    general_section = config.split("metadata =", 1)[0]
    assert f"audio_backend_latency_offset_in_seconds = {offset};" in general_section
    assert f"audio_backend_buffer_desired_length_in_seconds = {lead};" in general_section


async def test_receiver_config_hands_the_mdns_service_over(tmp_path: Path) -> None:
    """shairport-sync advertises nothing itself: the provider publishes its service."""
    prov = AirPlayReceiverProvider.__new__(AirPlayReceiverProvider)
    prov.mass = MagicMock()
    prov.mass.players.get_player.return_value = None
    daemon = MagicMock(
        player_id="pl0123456789ab",
        airplay_name="Player A",
        lip_sync_correction_ms=0,
        port=7000,
        config_file=str(tmp_path / "shairport.conf"),
    )
    daemon.metadata_pipe.path = str(tmp_path / "metadata")
    daemon.audio_pipe.path = str(tmp_path / "audio")

    await prov._create_config_file(daemon)

    config = (tmp_path / "shairport.conf").read_text(encoding="utf-8")
    general_section = config.split("metadata =", 1)[0]
    assert '\tmdns_backend = "metadata";\n};' in general_section
    # every placeholder of the template is filled in
    assert not re.search(r"\{[A-Z_]+\}", config)


async def test_receiver_config_receives_classic_airplay_as_the_provider_reads_it(
    tmp_path: Path,
) -> None:
    """A shairport-sync built for AirPlay 2 gets told what it does not do by itself."""
    prov = AirPlayReceiverProvider.__new__(AirPlayReceiverProvider)
    prov.mass = MagicMock()
    prov.mass.players.get_player.return_value = None
    daemon = MagicMock(
        player_id="pl0123456789ab",
        airplay_name="Player A",
        lip_sync_correction_ms=0,
        port=7000,
        config_file=str(tmp_path / "shairport.conf"),
    )
    daemon.metadata_pipe.path = str(tmp_path / "metadata")
    daemon.audio_pipe.path = str(tmp_path / "audio")

    await prov._create_config_file(daemon)

    config = (tmp_path / "shairport.conf").read_text(encoding="utf-8")
    general_section = config.split("metadata =", 1)[0]
    assert 'service_type = "classic";' in general_section
    audio_section = config.split("\nblockaudio =", 1)[1].split("};", 1)[0]
    # what AirPlay clients send, so shairport-sync converts nothing
    assert 'output_format = ( "S16_LE", "S24_3LE" );' in audio_section
    assert "output_rate = ( 44100, 48000 );" in audio_section
    assert "output_channels = 2;" in audio_section


# --- mDNS publishing -------------------------------------------------------------

_PROVIDER = "music_assistant.providers.airplay_receiver.provider"

_SERVICE = MdnsService(
    service_type="_raop._tcp",
    name="0A1B2C3D4E5F@Kitchen | Music Assistant",
    port=7000,
    txt={"am": "ShairportSync", "sf": "0x4"},
)

# a host with a LAN interface, a second LAN interface, a Docker bridge and a VPN tunnel
_HOST_ADAPTERS = [
    ifaddr.Adapter("lo", "lo", [ifaddr.IP("127.0.0.1", 8, "lo")]),
    ifaddr.Adapter("docker0", "docker0", [ifaddr.IP("172.17.0.1", 16, "docker0")]),
    ifaddr.Adapter(
        "eth0",
        "eth0",
        [ifaddr.IP("192.168.1.10", 24, "eth0"), ifaddr.IP(("2001:db8::10", 0, 2), 64, "eth0")],
    ),
    ifaddr.Adapter("eth1", "eth1", [ifaddr.IP("192.168.2.10", 24, "eth1")]),
    ifaddr.Adapter("wg0", "wg0", [ifaddr.IP("10.8.0.2", 24, "wg0")]),
]


@pytest.fixture
def mdns_receiver() -> Iterator[tuple[AirPlayReceiverProvider, MagicMock, MagicMock]]:
    """
    Yield a provider whose receiver's shairport-sync runs, with a mocked zeroconf.

    Yields the provider, the running shairport-sync process and the zeroconf mock, on a host
    with the interfaces of _HOST_ADAPTERS.
    """
    prov, mocks = _session_provider("p1", {"p1": "Kitchen"})
    mocks.mass.server_id = "0123456789abcdef0123456789abcdef"
    mocks.mass.streams.get_source_ip = AsyncMock(return_value=None)
    mocks.mass.streams.publish_ip = "192.168.1.10"
    aiozc = mocks.mass.discovery.aiozc
    for method in ("async_register_service", "async_update_service", "async_unregister_service"):
        # zeroconf hands back the broadcast of the announcements (or goodbyes) to await
        setattr(aiozc, method, AsyncMock(side_effect=lambda *_args, **_kwargs: asyncio.sleep(0)))
    aiozc.async_get_service_info = AsyncMock(return_value=None)
    proc = MagicMock(closed=False)
    prov._daemons["p1"].shairport_proc = proc
    with patch("music_assistant.helpers.util.ifaddr.get_adapters", return_value=_HOST_ADAPTERS):
        yield prov, proc, aiozc


async def test_the_handed_over_mdns_service_is_published(
    mdns_receiver: tuple[AirPlayReceiverProvider, MagicMock, MagicMock],
) -> None:
    """The service shairport-sync hands over is announced with its records."""
    prov, _proc, aiozc = mdns_receiver
    daemon = prov._daemons["p1"]

    prov._on_metadata_update(daemon, {"mdns_service": _SERVICE})

    async with asyncio.timeout(2):
        while not aiozc.async_register_service.await_count:
            await asyncio.sleep(0.01)
    info = aiozc.async_register_service.await_args.args[0]
    assert info.name == "0A1B2C3D4E5F@Kitchen | Music Assistant._raop._tcp.local."
    assert (info.port, info.parsed_addresses()) == (7000, ["192.168.1.10"])
    assert info.decoded_properties == {"am": "ShairportSync", "sf": "0x4"}
    assert info.server == "ma-airplay-receiver-01234567.local."
    # no probing: a restart re-registers the name right after the previous goodbye
    assert aiozc.async_register_service.await_args.kwargs == {"cooperating_responders": True}


@pytest.mark.parametrize(
    ("bind_ip", "publish_ip", "expected"),
    [
        pytest.param(None, "192.168.1.10", ["192.168.1.10"], id="publish-ip-when-binding-all"),
        pytest.param(None, "2001:DB8::10", ["2001:db8::10"], id="ipv6-publish-ip"),
        pytest.param("192.168.2.10", "192.168.1.10", ["192.168.2.10"], id="explicit-bind-ip"),
        # e.g. a port-forwarded address configured as publish IP
        pytest.param(
            None, "203.0.113.5", ["192.168.1.10", "192.168.2.10"], id="publish-ip-not-on-this-host"
        ),
    ],
)
async def test_the_service_is_announced_on_the_address_music_assistant_is_reached_on(
    mdns_receiver: tuple[AirPlayReceiverProvider, MagicMock, MagicMock],
    bind_ip: str | None,
    publish_ip: str,
    expected: list[str],
) -> None:
    """Senders learn the bind or publish IP, or this host's LAN addresses when it is not local."""
    prov, proc, aiozc = mdns_receiver
    streams = cast("MagicMock", prov.mass).streams
    streams.get_source_ip = AsyncMock(return_value=bind_ip)
    streams.publish_ip = publish_ip
    lan_addresses = AsyncMock(return_value=("192.168.1.10", "192.168.2.10"))

    with patch(f"{_PROVIDER}.get_publish_ip_candidates", lan_addresses):
        await prov._publish_mdns_service(prov._daemons["p1"], proc, _SERVICE)

    assert aiozc.async_register_service.await_args.args[0].parsed_addresses() == expected


async def test_a_new_hand_over_refreshes_the_published_service(
    mdns_receiver: tuple[AirPlayReceiverProvider, MagicMock, MagicMock],
) -> None:
    """shairport-sync hands its service over again when its TXT records change."""
    prov, proc, aiozc = mdns_receiver
    daemon = prov._daemons["p1"]
    await prov._publish_mdns_service(daemon, proc, _SERVICE)

    session_active = replace(_SERVICE, txt={"am": "ShairportSync", "sf": "0x20004"})
    await prov._publish_mdns_service(daemon, proc, session_active)

    aiozc.async_register_service.assert_awaited_once()
    assert aiozc.async_update_service.await_args.args[0].decoded_properties["sf"] == "0x20004"


async def test_an_airplay_2_build_gets_both_of_its_services_published(
    mdns_receiver: tuple[AirPlayReceiverProvider, MagicMock, MagicMock],
) -> None:
    """Each service type is registered on its own, refreshed on its own and withdrawn."""
    prov, proc, aiozc = mdns_receiver
    daemon = prov._daemons["p1"]
    airplay = replace(_SERVICE, service_type="_airplay._tcp", name="Kitchen | Music Assistant")

    await prov._publish_mdns_service(daemon, proc, _SERVICE)
    await prov._publish_mdns_service(daemon, proc, airplay)
    await prov._publish_mdns_service(daemon, proc, replace(airplay, txt={"flags": "0x20404"}))

    registered = [call.args[0].name for call in aiozc.async_register_service.await_args_list]
    assert registered == [
        "0A1B2C3D4E5F@Kitchen | Music Assistant._raop._tcp.local.",
        "Kitchen | Music Assistant._airplay._tcp.local.",
    ]
    updated = aiozc.async_update_service.await_args.args[0]
    assert updated.type == "_airplay._tcp.local."
    assert updated.decoded_properties == {"flags": "0x20404"}

    await prov._unpublish_mdns_service(daemon)
    withdrawn = {call.args[0].type for call in aiozc.async_unregister_service.await_args_list}
    assert withdrawn == {"_raop._tcp.local.", "_airplay._tcp.local."}
    assert not daemon.mdns_infos


@pytest.mark.parametrize(
    ("taken_by", "expected"),
    [
        pytest.param("another server", "Kitchen (2)", id="another-server"),
        pytest.param("this server", "Kitchen", id="itself-before-a-restart"),
    ],
)
async def test_an_airplay_2_service_gets_a_name_of_its_own(
    mdns_receiver: tuple[AirPlayReceiverProvider, MagicMock, MagicMock],
    taken_by: str,
    expected: str,
) -> None:
    """A receiver steps aside for one of another server with the same name."""
    prov, proc, aiozc = mdns_receiver
    daemon = prov._daemons["p1"]
    service = replace(_SERVICE, service_type="_airplay._tcp", name="Kitchen")
    taken = "Kitchen._airplay._tcp.local."
    host = "01234567" if taken_by == "this server" else "89abcdef"
    in_use = MagicMock(server=f"ma-airplay-receiver-{host}.local.")
    aiozc.async_get_service_info.side_effect = lambda _type, name, _timeout: (
        in_use if name == taken else None
    )

    await prov._publish_mdns_service(daemon, proc, service)
    # shairport-sync hands the service over again when its TXT records change
    await prov._publish_mdns_service(daemon, proc, service)

    names = [
        call.await_args.args[0].name
        for call in (aiozc.async_register_service, aiozc.async_update_service)
    ]
    assert names == [f"{expected}._airplay._tcp.local."] * 2


async def test_players_with_the_same_name_get_an_airplay_2_service_each(
    mdns_receiver: tuple[AirPlayReceiverProvider, MagicMock, MagicMock],
) -> None:
    """Receivers of one server that start at the same moment do not pick the same name."""
    prov, proc, aiozc = mdns_receiver
    first = prov._daemons["p1"]
    second = prov._daemons["p2"] = replace(
        first, player_id="p2", mdns_infos={}, mdns_names={}, mdns_lock=asyncio.Lock()
    )

    async def _nothing_found(*_args: object) -> None:
        await asyncio.sleep(0)

    aiozc.async_get_service_info.side_effect = _nothing_found
    service = replace(_SERVICE, service_type="_airplay._tcp", name="Kitchen")

    await asyncio.gather(
        *(prov._publish_mdns_service(daemon, proc, service) for daemon in (first, second))
    )

    names = [call.args[0].name for call in aiozc.async_register_service.await_args_list]
    assert names == ["Kitchen._airplay._tcp.local.", "Kitchen (2)._airplay._tcp.local."]


@pytest.mark.parametrize("ended", ["exited", "replaced"])
async def test_a_hand_over_from_a_process_that_is_gone_is_not_published(
    mdns_receiver: tuple[AirPlayReceiverProvider, MagicMock, MagicMock], ended: str
) -> None:
    """A hand-over handled after its process exited, or was restarted, announces nothing."""
    prov, proc, aiozc = mdns_receiver
    daemon = prov._daemons["p1"]
    if ended == "exited":
        proc.closed = True
    else:
        daemon.shairport_proc = MagicMock(closed=False)

    await prov._publish_mdns_service(daemon, proc, _SERVICE)

    aiozc.async_register_service.assert_not_awaited()
    assert not daemon.mdns_infos


async def test_dots_in_the_receiver_name_stay_within_its_dns_label(
    mdns_receiver: tuple[AirPlayReceiverProvider, MagicMock, MagicMock],
) -> None:
    """A dot would split the instance name in two labels: a look-alike takes its place."""
    prov, proc, aiozc = mdns_receiver
    service = replace(_SERVICE, name="0A1B2C3D4E5F@Living Rm. Speaker 2.0")

    await prov._publish_mdns_service(prov._daemons["p1"], proc, service)

    name = aiozc.async_register_service.await_args.args[0].name
    assert name == "0A1B2C3D4E5F@Living Rm\u2024 Speaker 2\u20240._raop._tcp.local."


async def test_a_long_receiver_name_is_cut_to_a_single_dns_label(
    mdns_receiver: tuple[AirPlayReceiverProvider, MagicMock, MagicMock],
) -> None:
    """A name over the 63-byte DNS label limit is shortened instead of not announced."""
    prov, proc, aiozc = mdns_receiver
    long_name = "0A1B2C3D4E5F@Woonkamer Sonos Arc Ultra (links) | Music Assistant"
    service = replace(_SERVICE, name=long_name)

    await prov._publish_mdns_service(prov._daemons["p1"], proc, service)

    instance = aiozc.async_register_service.await_args.args[0].name.removesuffix(
        "._raop._tcp.local."
    )
    assert len(instance.encode()) == 63
    assert service.name.startswith(instance)


async def test_a_failed_announcement_leaves_the_receiver_running(
    mdns_receiver: tuple[AirPlayReceiverProvider, MagicMock, MagicMock],
) -> None:
    """A service that cannot be announced is logged, not raised."""
    prov, proc, aiozc = mdns_receiver
    aiozc.async_register_service.side_effect = NonUniqueNameException
    daemon = prov._daemons["p1"]

    await prov._publish_mdns_service(daemon, proc, _SERVICE)

    assert not daemon.mdns_infos
    cast("MagicMock", prov.logger).warning.assert_called_once()


async def test_withdrawing_the_service_says_goodbye_once(
    mdns_receiver: tuple[AirPlayReceiverProvider, MagicMock, MagicMock],
) -> None:
    """The published service is withdrawn once, however often the receiver stops."""
    prov, proc, aiozc = mdns_receiver
    daemon = prov._daemons["p1"]
    await prov._publish_mdns_service(daemon, proc, _SERVICE)
    info = daemon.mdns_infos["_raop._tcp"]

    await prov._unpublish_mdns_service(daemon)
    await prov._unpublish_mdns_service(daemon)

    aiozc.async_unregister_service.assert_awaited_once_with(info)
    assert not daemon.mdns_infos


async def test_stopping_a_receiver_withdraws_its_service(
    mdns_receiver: tuple[AirPlayReceiverProvider, MagicMock, MagicMock],
) -> None:
    """A stop withdraws the service, also when it cuts the runner's own teardown short."""
    prov, proc, aiozc = mdns_receiver
    daemon = prov._daemons["p1"]
    await prov._publish_mdns_service(daemon, proc, _SERVICE)
    # a runner cancelled while closing its process never reaches its own withdrawal
    daemon.runner_task = asyncio.ensure_future(asyncio.sleep(10))

    await AirPlayReceiverProvider._stop_receiver(prov, daemon)

    aiozc.async_unregister_service.assert_awaited_once()
    assert not daemon.mdns_infos


async def test_stopping_a_receiver_stops_reading_its_audio(
    mdns_receiver: tuple[AirPlayReceiverProvider, MagicMock, MagicMock],
) -> None:
    """A stop closes the audio pipe, also when it cuts the runner's own teardown short."""
    prov, _, _ = mdns_receiver
    daemon = prov._daemons["p1"]
    audio_reader = daemon.audio_reader = MagicMock(stop=AsyncMock())
    # a runner cancelled while closing its process never gets to the reader
    daemon.runner_task = asyncio.ensure_future(asyncio.sleep(10))

    await AirPlayReceiverProvider._stop_receiver(prov, daemon)

    audio_reader.stop.assert_awaited_once()
    assert daemon.audio_reader is None


async def test_the_goodbye_follows_the_announcements_in_flight(
    mdns_receiver: tuple[AirPlayReceiverProvider, MagicMock, MagicMock],
) -> None:
    """A receiver stopped while it is announced says goodbye once the announcements are out."""
    prov, proc, aiozc = mdns_receiver
    daemon = prov._daemons["p1"]
    announced = asyncio.Event()
    aiozc.async_register_service.side_effect = lambda *_args, **_kwargs: announced.wait()
    publishing = asyncio.ensure_future(prov._publish_mdns_service(daemon, proc, _SERVICE))
    async with asyncio.timeout(2):
        while not aiozc.async_register_service.await_count:
            await asyncio.sleep(0.01)

    withdrawing = asyncio.ensure_future(prov._unpublish_mdns_service(daemon))
    await asyncio.sleep(0.05)
    aiozc.async_unregister_service.assert_not_awaited()

    announced.set()
    await asyncio.gather(publishing, withdrawing)
    aiozc.async_unregister_service.assert_awaited_once()
    assert not daemon.mdns_infos


def test_receiver_pipes_and_config_live_in_the_runtime_dir() -> None:
    """The receiver's FIFOs and shairport-sync config are created in the runtime dir."""
    prov, mocks = _reconcile_provider(("p1",), {})
    mocks.mass.runtime_path = "/ma-runtime"
    prov.config.instance_id = "airplay_receiver"
    prov.config.name = "AirPlay Receiver"
    prov.manifest = MagicMock(domain="airplay_receiver")
    prov._ports = {"p1": 7000}
    prov._setup_shairport_daemon = MagicMock()  # type: ignore[method-assign]
    player = MagicMock(player_id="p1")
    player.name = "Player A"

    AirPlayReceiverProvider._start_receiver(prov, "p1", player, "Player A | Music Assistant")

    daemon = prov._daemons["p1"]
    assert {
        daemon.audio_pipe.path,
        daemon.metadata_pipe.path,
        daemon.config_file,
    } == {
        "/ma-runtime/ma_airplay_audio_airplay_receiver_p1",
        "/ma-runtime/ma_airplay_metadata_airplay_receiver_p1",
        "/ma-runtime/ma_shairport_sync_airplay_receiver_p1.conf",
    }


def test_receiver_source_is_named_by_the_provider_until_a_track_plays() -> None:
    """The source carries the provider's name and its player, and no title of its own."""
    prov, mocks = _reconcile_provider(("p1",), {})
    mocks.mass.runtime_path = "/ma-runtime"
    prov.config.instance_id = "airplay_receiver"
    prov.config.name = "AirPlay Receiver"
    prov.manifest = MagicMock(domain="airplay_receiver")
    prov._ports = {"p1": 7000}
    prov._setup_shairport_daemon = MagicMock()  # type: ignore[method-assign]
    player = MagicMock(player_id="p1")
    player.name = "Player A"

    AirPlayReceiverProvider._start_receiver(prov, "p1", player, "Player A | Music Assistant")

    daemon = prov._daemons["p1"]
    assert (daemon.audio_source.name, daemon.audio_source.owner_player_id) == (
        "AirPlay Receiver",
        "p1",
    )
    # the server shows the source by its name while the title is empty
    assert daemon.stream_metadata.title == ""


def test_receiver_of_a_merged_player_keeps_the_port_and_pipes_of_its_stored_id() -> None:
    """A connected player merged into another keeps its port, pipes and config file."""
    prov, mocks = _reconcile_provider(
        ("p_old",), {"p_new": "Player A"}, legacy_ids={"p_old": "p_new"}
    )
    mocks.mass.runtime_path = "/ma-runtime"
    prov.config.instance_id = "airplay_receiver"
    prov.config.name = "AirPlay Receiver"
    prov.manifest = MagicMock(domain="airplay_receiver")
    prov._ports = {"p_old": 7000}
    prov._setup_shairport_daemon = MagicMock()  # type: ignore[method-assign]

    AirPlayReceiverProvider._start_receiver(
        prov, "p_old", mocks.mass.players.get_player("p_old"), "Player A | Music Assistant"
    )

    daemon = prov._daemons["p_old"]
    assert daemon.port == 7000
    assert {
        daemon.audio_pipe.path,
        daemon.metadata_pipe.path,
        daemon.config_file,
    } == {
        "/ma-runtime/ma_airplay_audio_airplay_receiver_p_old",
        "/ma-runtime/ma_airplay_metadata_airplay_receiver_p_old",
        "/ma-runtime/ma_shairport_sync_airplay_receiver_p_old.conf",
    }
    # the server resolves the stored id of the merged player to the player it is now
    assert (daemon.audio_source.name, daemon.audio_source.owner_player_id) == (
        "AirPlay Receiver",
        "p_old",
    )


async def test_an_airplay_2_receiver_is_announced_over_ipv4_only(
    mdns_receiver: tuple[AirPlayReceiverProvider, MagicMock, MagicMock],
) -> None:
    """The PTP daemon follows AirPlay 2 senders over IPv4, so they must not connect over IPv6."""
    prov, proc, aiozc = mdns_receiver
    daemon = prov._daemons["p1"]
    daemon.smi_name = "/ma-0123456789ab"
    cast("MagicMock", prov.mass).streams.publish_ip = "203.0.113.5"
    lan_addresses = AsyncMock(return_value=("192.168.1.10", "2001:db8::10"))

    with patch(f"{_PROVIDER}.get_publish_ip_candidates", lan_addresses):
        await prov._publish_mdns_service(daemon, proc, _SERVICE)

    assert aiozc.async_register_service.await_args.args[0].parsed_addresses() == ["192.168.1.10"]


# --- AirPlay 2 -----------------------------------------------------------------


def _airplay2_provider(*, airplay2: bool, source_ip: str | None = None) -> AirPlayReceiverProvider:
    """Build a bare provider that can start receivers, in AirPlay 1 or AirPlay 2 mode."""
    prov = AirPlayReceiverProvider.__new__(AirPlayReceiverProvider)
    prov.logger = MagicMock()
    prov.mass = MagicMock()
    prov.mass.streams.get_source_ip = AsyncMock(return_value=source_ip)
    prov.config = MagicMock()
    prov.config.instance_id = "airplay_receiver"
    prov.config.name = "AirPlay Receiver"
    prov.manifest = MagicMock(domain="airplay_receiver")
    prov._daemons = {}
    prov._ports = {"media_player.kitchen": 7123}
    prov._ptp_daemon = MagicMock() if airplay2 else None
    prov._setup_shairport_daemon = MagicMock()  # type: ignore[method-assign]
    return prov


def _started(prov: AirPlayReceiverProvider, name: str = "Kitchen") -> _ReceiverDaemon:
    player = MagicMock(player_id="media_player.kitchen", display_name=name)
    prov._start_receiver(player.player_id, player, name)
    return prov._daemons["media_player.kitchen"]


async def test_airplay1_receiver_is_pinned_to_classic() -> None:
    """Without AirPlay 2, the receiver never turns itself into one (service_type "auto")."""
    prov = _airplay2_provider(airplay2=False)
    daemon = _started(prov)
    assert not daemon.smi_name
    assert await prov._get_service_lines(daemon) == '\tservice_type = "classic";\n'


async def test_airplay2_receiver_config() -> None:
    """An AirPlay 2 receiver is timed by the PTP daemon, on the address MA is reached on."""
    prov = _airplay2_provider(airplay2=True, source_ip="192.168.1.5")
    daemon = _started(prov)
    lines = await prov._get_service_lines(daemon)
    assert lines.splitlines() == [
        '\tservice_type = "airplay2";',
        f'\tnqptp_shared_memory_interface_name = "{daemon.smi_name}";',
        f"\tairplay_device_id = 0x{daemon.device_id}L;",
        '\taddress = "192.168.1.5";',
    ]

    # without a bound stream ip, it listens on every address
    unbound = _airplay2_provider(airplay2=True)
    assert "address" not in await unbound._get_service_lines(_started(unbound))


async def test_airplay2_identity_survives_a_rename() -> None:
    """IOS keeps knowing a renamed receiver: its device id follows the player, not the name."""
    prov = _airplay2_provider(airplay2=True)
    first = _started(prov, "Kitchen")
    renamed = _started(prov, "Cuisine")
    assert (renamed.smi_name, renamed.device_id) == (first.smi_name, first.device_id)

    # a valid nqptp interface name: "/" and at most 62 more characters
    assert first.smi_name.startswith("/ma-")
    assert len(first.smi_name) <= 63
    assert "/" not in first.smi_name[1:]
    # a locally administered, unicast MAC address
    assert len(first.device_id) == 12
    first_octet = int(first.device_id[:2], 16)
    assert first_octet & 0x02
    assert not first_octet & 0x01


async def test_airplay2_identity_differs_between_servers() -> None:
    """Two servers offering the same player show up as two devices."""
    ours, theirs = _airplay2_provider(airplay2=True), _airplay2_provider(airplay2=True)
    cast("MagicMock", ours.mass).server_id = "server-a"
    cast("MagicMock", theirs.mass).server_id = "server-b"
    assert _started(ours).device_id != _started(theirs).device_id


def _enable_provider(*, ready: bool, nqptp: bool) -> tuple[AirPlayReceiverProvider, MagicMock]:
    prov = AirPlayReceiverProvider.__new__(AirPlayReceiverProvider)
    prov.logger = MagicMock()
    prov.mass = MagicMock()
    prov.mass.timeline_clock = TimelineClock()
    prov.config = MagicMock()
    prov.config.instance_id = "airplay_receiver"
    prov._shairport_bin = "/bin/shairport-sync"
    prov._daemons = {}
    ptp_daemon = MagicMock(nqptp_active=nqptp)
    ptp_daemon.acquire = AsyncMock()
    ptp_daemon.release = AsyncMock()
    ptp_daemon.wait_ready = AsyncMock(return_value=ready)
    return prov, ptp_daemon


async def _enable(
    capabilities: ShairportSyncCapabilities,
    *,
    ready: bool = True,
    nqptp: bool = True,
    load_error: Exception | None = None,
) -> tuple[bool, AirPlayReceiverProvider, MagicMock]:
    prov, ptp_daemon = _enable_provider(ready=ready, nqptp=nqptp)
    with (
        patch(f"{MODULE}.get_shairport_sync_capabilities", AsyncMock(return_value=capabilities)),
        patch(f"{MODULE}.load_provider_module", AsyncMock(side_effect=load_error)),
        patch(
            "music_assistant.providers.airplay.ptp_daemon.PtpDaemon.get", return_value=ptp_daemon
        ),
    ):
        enabled = await prov._enable_airplay2()
    return enabled, prov, ptp_daemon


async def test_airplay2_enabled_when_everything_is_there() -> None:
    """AirPlay 2 runs with a capable binary and a daemon that stands in for nqptp."""
    enabled, prov, ptp_daemon = await _enable(ShairportSyncCapabilities(True, True))
    assert enabled
    assert prov._ptp_daemon is ptp_daemon
    ptp_daemon.acquire.assert_awaited_once_with("airplay_receiver", prov.logger, nqptp_compat=True)


async def test_airplay2_falls_back_without_a_capable_binary() -> None:
    """A shairport-sync without AirPlay 2 or the metadata backend stays AirPlay 1."""
    for capabilities in (
        ShairportSyncCapabilities(False, True),
        ShairportSyncCapabilities(True, False),
    ):
        enabled, prov, ptp_daemon = await _enable(capabilities)
        assert not enabled
        assert prov._ptp_daemon is None
        ptp_daemon.acquire.assert_not_awaited()


async def test_airplay2_falls_back_when_the_airplay_provider_does_not_load() -> None:
    """The clock comes from the AirPlay provider; without it the receivers stay AirPlay 1."""
    enabled, prov, ptp_daemon = await _enable(
        ShairportSyncCapabilities(True, True), load_error=ImportError("No module named 'pyatv'")
    )
    assert not enabled
    assert prov._ptp_daemon is None
    ptp_daemon.acquire.assert_not_awaited()


def test_the_receiver_loads_without_the_airplay_provider() -> None:
    """Classic AirPlay needs nothing of the AirPlay provider, or of what that installs."""
    code = (
        "import sys, music_assistant.providers.airplay_receiver;"
        "sys.exit('music_assistant.providers.airplay' in sys.modules)"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)  # noqa: S603


async def test_airplay2_falls_back_without_nqptp_compat() -> None:
    """A daemon that is not ready, or not standing in for nqptp, is released again."""
    for ready, nqptp in ((False, False), (True, False)):
        enabled, prov, ptp_daemon = await _enable(
            ShairportSyncCapabilities(True, True), ready=ready, nqptp=nqptp
        )
        assert not enabled
        assert prov._ptp_daemon is None
        ptp_daemon.release.assert_awaited_once_with("airplay_receiver")


async def test_an_airplay_2_session_pins_the_timeline_rate() -> None:
    """The PTP daemon restarts on a new rate, so it waits for the end of an AirPlay 2 session."""
    enabled, prov, _ = await _enable(ShairportSyncCapabilities(True, True))
    assert enabled
    clock: TimelineClock = prov.mass.timeline_clock
    classic = MagicMock(smi_name="", client_connected=True)
    airplay2 = MagicMock(
        smi_name="/ma-0123456789ab", client_connected=False, client_active=False, stop_called=False
    )
    prov._daemons = {"p1": classic, "p2": airplay2}

    pinned = [clock.rate_pinned]
    prov._on_metadata_update(airplay2, {"client_connected": True})
    # also while the client is paused, which ends the active state of the receiver
    pinned.append(clock.rate_pinned)
    prov._on_metadata_update(airplay2, {"client_connected": False})
    pinned.append(clock.rate_pinned)
    assert pinned == [False, True, False]
    prov._on_metadata_update(airplay2, {"client_connected": True})

    # an unloaded receiver no longer holds the rate back, nor the daemon
    prov._unsubscribe = None
    prov._reconcile_lock = asyncio.Lock()
    with patch.object(prov, "_stop_receiver", AsyncMock()):
        await prov.unload()
    assert not clock.rate_pinned
    assert prov._ptp_daemon is None


async def test_shairport_sync_capabilities() -> None:
    """AirPlay 2 and the metadata mDNS backend are read from the binary itself."""
    usage = (
        b"Usage: shairport-sync [options...]\n"
        b"Available mDNS backends: \n    tinysvcmdns\n    metadata\n\n"
        b"Available audio backends: \n    pipe\n"
    )
    version = b"5.8.2-AirPlay2-smi11-OpenSSL-pipe-blockaudio-metadata\n"
    outputs = {"-V": (0, version), "-h": (0, usage)}

    async def check_output(_binary: str, arg: str) -> tuple[int, bytes]:
        return outputs[arg]

    with patch(f"{HELPERS}.check_output", side_effect=check_output):
        assert (await get_shairport_sync_capabilities("ssp")).can_receive_airplay2

        outputs["-h"] = (0, usage.replace(b"    metadata\n", b""))
        assert not (await get_shairport_sync_capabilities("ssp")).mdns_metadata

        # "metadata" elsewhere in the usage text is not the backend
        outputs["-h"] = (0, usage.replace(b"    metadata\n", b"") + b"    metadata\n")
        assert not (await get_shairport_sync_capabilities("ssp")).mdns_metadata

        outputs["-V"] = (0, b"5.8.2-OpenSSL-pipe-blockaudio-metadata\n")
        assert not (await get_shairport_sync_capabilities("ssp")).airplay2
