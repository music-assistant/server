"""
Tests for the id of a queue of its own: the link to its player, and the stored data that follows it.

A player's queue gets an id of its own (``mq_`` and 16 hex characters) at the player's first
registration while the switch is on; what an older server stored under the player id moves to it
then. The switch is set by each test, so they run the same with and without the test mode.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import sqlite3
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import IdentifierType, RepeatMode

from music_assistant.constants import (
    CONF_LEGACY_IDS,
    CONF_PLAYER_QUEUE_IDS,
    CONF_PLAYER_QUEUES,
    CONF_PLAYERS,
    DB_TABLE_CACHE,
)
from music_assistant.controllers.cache import CacheController
from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.constants import (
    CACHE_CATEGORY_PLAYER_QUEUE_ITEMS,
    CACHE_CATEGORY_PLAYER_QUEUE_STATE,
    CONF_SMART_SHUFFLE_ENABLED,
    QUEUE_ID_PATTERN,
)
from music_assistant.helpers.database import DatabaseConnection
from tests.common import bare_queue_controller
from tests.controllers.player_queues.saved_queue_rows import ITEMS_2_11, STATE_2_11

# the real server with fake providers, which stores its config and cache in a folder of the test
from tests.scenarios.conftest import scenario  # noqa: F401
from tests.scenarios.players import WEB_PLAYER

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from tests.scenarios.harness import Scenario

STATE = CACHE_CATEGORY_PLAYER_QUEUE_STATE
ITEMS = CACHE_CATEGORY_PLAYER_QUEUE_ITEMS
# the provider the rows of the saved queues are stored under
QUEUES = "player_queues"
TEN_YEARS = 10 * 365 * 24 * 3600


@dataclass
class _Durable:
    """What a server has on disk at one moment: the settings file and the saved queue rows."""

    settings: str
    rows: list[dict[str, Any]]


@pytest.fixture
def mint_queue_ids(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], None]:
    """Return what turns the switch that gives a registering player's queue an id on or off."""

    def _set(on: bool) -> None:
        monkeypatch.setattr(PlayerQueuesController, "_mint_queue_ids", on)

    return _set


# --- The link ---


async def test_a_player_that_registers_gets_a_queue_id_that_is_stored_at_once(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
) -> None:
    """The queue of a new player has an id of its own, linked to it on disk before any save."""
    mint_queue_ids(True)
    player_id = await _kitchen(scenario)

    queue_id = scenario.mass.player_queues.queue_id_for(player_id)

    assert QUEUE_ID_PATTERN.fullmatch(queue_id)
    assert scenario.mass.player_queues.player_id_for(queue_id) == player_id
    queue = scenario.mass.player_queues.get(queue_id)
    assert queue is not None
    assert queue.queue_id == queue_id
    assert _stored(scenario)[CONF_PLAYER_QUEUE_IDS] == {player_id: queue_id}


async def test_a_player_keeps_its_queue_id_across_a_restart_a_disable_and_a_reload(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
) -> None:
    """The link holds when the server restarts, the player is disabled, or its provider reloads."""
    mint_queue_ids(True)
    player_id = await _kitchen(scenario)
    queues = scenario.mass.player_queues
    queue_id = queues.queue_id_for(player_id)

    await scenario.restart()
    await scenario.idle()
    assert scenario.mass.player_queues.queue_id_for(player_id) == queue_id

    await scenario.disable(player_id)
    assert scenario.mass.player_queues.get(queue_id) is None
    assert scenario.mass.player_queues.queue_id_for(player_id) == queue_id
    await scenario.enable(player_id)
    await scenario.idle()
    assert scenario.mass.player_queues.get(queue_id) is not None

    await scenario.reload_provider(scenario.provider("sonos"))
    await scenario.idle()
    assert scenario.mass.player_queues.queue_id_for(player_id) == queue_id
    assert scenario.mass.player_queues.get(queue_id) is not None
    assert _stored(scenario)[CONF_PLAYER_QUEUE_IDS] == {player_id: queue_id}


async def test_with_the_switch_off_a_register_leaves_the_stored_data_as_it_was(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
) -> None:
    """Without the switch, the settings file and the saved queue rows stay as they were."""
    mint_queue_ids(False)
    player_id = await _kitchen(scenario)
    await _restart_on(
        scenario,
        config={CONF_PLAYER_QUEUES: {player_id: _queue_settings(player_id)}},
        rows=_saved_queue(player_id, "old"),
    )
    await scenario.idle()
    await scenario.mass.config.async_save()
    before = await _durable(scenario)

    await scenario.restart()
    await scenario.idle()
    await scenario.mass.config.async_save()

    after = await _durable(scenario)
    assert _without_clocks(after.settings) == _without_clocks(before.settings)
    # a start saves each queue again, so only the expiry of its rows moves on
    assert [row | {"expires": None} for row in after.rows] == [
        row | {"expires": None} for row in before.rows
    ]
    assert {(row["key"], row["category"]) for row in after.rows} == {
        (player_id, STATE),
        (player_id, ITEMS),
    }
    assert CONF_PLAYER_QUEUE_IDS not in json.loads(after.settings)
    assert scenario.mass.player_queues.queue_id_for(player_id) == player_id


def test_ids_without_a_link_come_back_as_they_are() -> None:
    """A queue id is no player and a player id is no queue; a legacy id is not resolved."""
    queues = bare_queue_controller()
    queues._bind_queue_id("p1", "mq_0123456789abcdef")

    assert queues.queue_id_for("p1") == "mq_0123456789abcdef"
    assert queues.queue_id_for("mq_0123456789abcdef") == "mq_0123456789abcdef"
    assert queues.queue_id_for("legacy_p1") == "legacy_p1"
    assert queues.player_id_for("p1") == "p1"
    assert queues.player_id_for("unknown") == "unknown"


def test_a_dropped_link_maps_both_ways_until_the_player_registers_again(
    mint_queue_ids: Callable[[bool], None],
) -> None:
    """A removed player's queue keeps its id; a player that registers again gets a new one."""
    mint_queue_ids(True)
    queues = bare_queue_controller()
    queues.mass = MagicMock()
    queues.mass.config.get.return_value = None
    queue_id = queues.ensure_queue_id("p1")

    queues.forget_queue_config("p1")

    queues.mass.config.remove.assert_any_call(f"{CONF_PLAYER_QUEUE_IDS}/p1")
    assert queues.queue_id_for("p1") == queue_id
    assert queues.player_id_for(queue_id) == "p1"
    new_queue_id = queues.ensure_queue_id("p1")
    assert new_queue_id != queue_id
    assert queues.queue_id_for("p1") == new_queue_id


def test_a_new_queue_id_is_not_a_player_id_or_a_queue_id_already_known(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new id skips the ids of stored players and of live and dropped links."""
    queues = bare_queue_controller()
    queues.mass = MagicMock()
    queues.mass.config.get.return_value = {"mq_000000000000000a": {}}
    queues._bind_queue_id("p1", "mq_000000000000000b")
    queues._retired_queue_id_by_player["p2"] = "mq_000000000000000c"
    queues._retired_player_by_queue_id["mq_000000000000000c"] = "p2"
    candidates = iter(
        ["000000000000000a", "000000000000000b", "000000000000000c", "00000000000000ff"]
    )
    monkeypatch.setattr(
        "music_assistant.controllers.player_queues.controller.secrets.token_hex",
        lambda _length: next(candidates),
    )

    assert queues._new_queue_id() == "mq_00000000000000ff"


# --- What moves to the queue id ---


async def test_the_saved_queue_and_settings_of_a_player_move_to_its_queue_id(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
) -> None:
    """At the first start with the switch on, the queue comes back under its new id, whole."""
    mint_queue_ids(False)
    player_id = await _kitchen(scenario)
    await _restart_on(
        scenario,
        config={CONF_PLAYER_QUEUES: {player_id: _queue_settings(player_id)}},
        rows=_saved_queue(player_id, "old"),
    )
    old_rows = await _rows(scenario)

    mint_queue_ids(True)
    await scenario.restart()
    await scenario.idle()

    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    assert QUEUE_ID_PATTERN.fullmatch(queue_id)
    _assert_queue(scenario, queue_id, ["old_1", "old_2"])
    rows = await _rows(scenario)
    assert set(rows) == {(queue_id, STATE), (queue_id, ITEMS)}
    # the restored queue is saved again under its id, persistent and for years
    for category in (STATE, ITEMS):
        expires, persistent, _data = rows[queue_id, category]
        assert persistent == old_rows[player_id, category][1] == 1
        assert expires >= old_rows[player_id, category][0]
    assert _queue_settings_of(scenario, player_id, queue_id) == (None, "enabled")
    stored = _stored(scenario)
    assert stored[CONF_PLAYER_QUEUE_IDS] == {player_id: queue_id}
    assert set(stored[CONF_PLAYER_QUEUES]) == {queue_id}


@pytest.mark.parametrize("with_items", [True, False])
async def test_what_an_older_server_saved_replaces_the_queue(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    with_items: bool,
) -> None:
    """
    After a downgrade and an upgrade, the queue and settings an older server saved win, whole.

    Its state and items replace those of the queue id; a state without items empties the queue
    when the queue id holds no items either.
    """
    mint_queue_ids(True)
    player_id = await _kitchen(scenario)
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    new_queue = _saved_queue(queue_id, "new")
    if not with_items:
        new_queue.pop((queue_id, ITEMS))
    old_queue = _saved_queue(player_id, "old")
    if not with_items:
        old_queue.pop((player_id, ITEMS))
    await _restart_on(
        scenario,
        config={CONF_PLAYER_QUEUES: {queue_id: _queue_settings(queue_id, "disabled")}},
        rows=new_queue,
    )

    await _restart_on(
        scenario,
        config={CONF_PLAYER_QUEUES: {player_id: _queue_settings(player_id, "enabled")}},
        rows=old_queue,
    )
    await scenario.idle()

    assert scenario.mass.player_queues.queue_id_for(player_id) == queue_id
    _assert_queue(scenario, queue_id, ["old_1", "old_2"] if with_items else [])
    assert {key for key, _category in await _rows(scenario)} == {queue_id}
    assert _queue_settings_of(scenario, player_id, queue_id) == (None, "enabled")


async def test_a_queue_an_older_server_only_started_leaves_the_queue_as_it_is(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
) -> None:
    """A state without items under the player id is dropped when the queue id holds items."""
    mint_queue_ids(True)
    player_id = await _kitchen(scenario)
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    await _restart_on(scenario, rows=_saved_queue(queue_id, "new"))
    old_queue = _saved_queue(player_id, "old")
    old_queue.pop((player_id, ITEMS))

    await _restart_on(scenario, rows=old_queue)
    await scenario.idle()

    _assert_queue(scenario, queue_id, ["new_1", "new_2"])
    assert set(await _rows(scenario)) == {(queue_id, STATE), (queue_id, ITEMS)}


async def test_items_without_a_state_under_the_player_id_stay_until_the_player_goes(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
) -> None:
    """Items an older server left without a state do not move; a removal deletes them."""
    mint_queue_ids(True)
    player_id = await _kitchen(scenario)
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    old_queue = _saved_queue(player_id, "old")
    old_queue.pop((player_id, STATE))

    await _restart_on(scenario, rows=old_queue)
    await scenario.idle()

    _assert_queue(scenario, queue_id, [])
    assert (player_id, ITEMS) in await _rows(scenario)

    scenario.set_present("RINCON_KITCHEN", False)
    await scenario.remove(player_id)
    await scenario.idle()

    assert await _rows(scenario) == {}


@pytest.mark.parametrize("broken", ["settings", "saved queue"])
async def test_broken_stored_data_gives_defaults_or_an_empty_queue_and_never_fails(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    broken: str,
) -> None:
    """Settings that are no mapping give default settings, an unreadable queue an empty one."""
    mint_queue_ids(False)
    player_id = await _kitchen(scenario)
    settings: Any = _queue_settings(player_id)
    rows: dict[tuple[str, int], Any] = _saved_queue(player_id, "old")
    if broken == "settings":
        settings = "no mapping"
        scenario.expect_log(f"Dropping the queue settings of {player_id}")
    else:
        rows[player_id, STATE] = "no mapping"
        scenario.expect_log("Failed to restore the queue(items) for")

    mint_queue_ids(True)
    await _restart_on(scenario, config={CONF_PLAYER_QUEUES: {player_id: settings}}, rows=rows)
    await scenario.idle()

    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    assert scenario.player(player_id) is not None
    if broken == "settings":
        _assert_queue(scenario, queue_id, ["old_1", "old_2"])
        assert _queue_settings_of(scenario, player_id, queue_id) == (None, None)
    else:
        _assert_queue(scenario, queue_id, [])
        assert _queue_settings_of(scenario, player_id, queue_id) == (None, "enabled")
    assert {key for key, _category in await _rows(scenario)} <= {queue_id}


@pytest.mark.parametrize(
    ("stored_ids", "log"),
    [
        ("no mapping", "Dropping the stored queue ids"),
        ({"{player}": 5}, "Dropping the stored queue id 5"),
        ({"{player}": "mq_p1"}, "Dropping the stored queue id 'mq_p1'"),
        (
            {"{player}": "mq_0123456789abcdef", "other": "mq_0123456789abcdef"},
            "Dropping the stored queue id 'mq_0123456789abcdef'",
        ),
    ],
)
async def test_a_stored_queue_id_that_is_not_valid_is_replaced(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    stored_ids: Any,
    log: str,
) -> None:
    """A link of the wrong type or shape, or one of two to one queue id, is dropped and redone."""
    mint_queue_ids(True)
    player_id = await _kitchen(scenario)
    if isinstance(stored_ids, dict):
        stored_ids = {
            key.replace("{player}", player_id): value for key, value in stored_ids.items()
        }
    scenario.expect_log(log)
    await scenario.seed_config({CONF_PLAYER_QUEUE_IDS: None})
    await scenario.seed_config({CONF_PLAYER_QUEUE_IDS: stored_ids})
    await scenario.idle()

    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    assert QUEUE_ID_PATTERN.fullmatch(queue_id)
    assert queue_id != "mq_0123456789abcdef"
    assert scenario.mass.player_queues.get(queue_id) is not None
    await scenario.mass.config.async_save()
    assert _stored(scenario)[CONF_PLAYER_QUEUE_IDS] == {player_id: queue_id}


# --- A crash during the move ---


@pytest.mark.parametrize(
    "boundary",
    [
        "before the link is saved",
        "before the move",
        "between the delete and the update",
        "after the move",
    ],
)
async def test_a_start_after_a_crash_during_the_move_finishes_it(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
) -> None:
    """
    A start from what was on disk at any step of the move ends with the whole queue under its id.

    A user change after that start stays: nothing left under the player id comes back over it.
    """
    mint_queue_ids(False)
    player_id = await _kitchen(scenario)
    await _restart_on(
        scenario,
        config={CONF_PLAYER_QUEUES: {player_id: _queue_settings(player_id)}},
        rows=_saved_queue(player_id, "old"),
    )
    mint_queue_ids(True)
    durable: list[_Durable] = []
    if boundary == "before the link is saved":
        await scenario._shutdown()
        durable.append(_Durable(scenario._settings_file.read_text(), await _rows_on_disk(scenario)))
        await scenario._boot()
    else:
        _crash_at(scenario, monkeypatch, boundary, durable)
        scenario.expect_log(f"Failed to move the saved queue of {player_id}")
        await scenario.restart()
    await scenario.idle()
    assert durable

    await _restart_from(scenario, durable[0])
    await scenario.idle()

    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    assert QUEUE_ID_PATTERN.fullmatch(queue_id)
    _assert_queue(scenario, queue_id, ["old_1", "old_2"])
    assert set(await _rows(scenario)) == {(queue_id, STATE), (queue_id, ITEMS)}
    assert _queue_settings_of(scenario, player_id, queue_id) == (None, "enabled")

    await scenario.mass.player_queues.set_repeat(queue_id, RepeatMode.ONE)
    await scenario.mass.config.save_player_queue_config(
        queue_id, {CONF_SMART_SHUFFLE_ENABLED: "disabled"}
    )
    await scenario.restart()
    await scenario.idle()

    assert scenario.mass.player_queues.queue_id_for(player_id) == queue_id
    queue = _assert_queue(scenario, queue_id, ["old_1", "old_2"])
    assert queue.repeat_mode == RepeatMode.ONE
    assert _queue_settings_of(scenario, player_id, queue_id) == (None, "disabled")
    assert set(await _rows(scenario)) == {(queue_id, STATE), (queue_id, ITEMS)}


async def test_a_start_after_a_crash_once_an_older_state_was_dropped_keeps_the_queue(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crash right after the state an older server only started was dropped leaves the queue."""
    mint_queue_ids(True)
    player_id = await _kitchen(scenario)
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    await _restart_on(scenario, rows=_saved_queue(queue_id, "new"))
    old_queue = _saved_queue(player_id, "old")
    old_queue.pop((player_id, ITEMS))
    durable: list[_Durable] = []
    delete = CacheController.delete

    async def crash(self: CacheController, key: str | None, *args: Any, **kwargs: Any) -> None:
        await delete(self, key, *args, **kwargs)
        if key == player_id and not durable:
            durable.append(await _durable(scenario, self.database))
            raise _CrashError

    monkeypatch.setattr(CacheController, "delete", crash)
    scenario.expect_log(f"Failed to move the saved queue of {player_id}")
    await _restart_on(scenario, rows=old_queue)
    await scenario.idle()

    await _restart_from(scenario, durable[0])
    await scenario.idle()

    _assert_queue(scenario, queue_id, ["new_1", "new_2"])
    assert set(await _rows(scenario)) == {(queue_id, STATE), (queue_id, ITEMS)}


# --- Removal ---


async def test_removing_a_player_deletes_its_saved_queue_settings_and_link(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
) -> None:
    """A removed player's queue goes under both ids, with its settings and its link."""
    mint_queue_ids(True)
    player_id = await _kitchen(scenario)
    queues = scenario.mass.player_queues
    queue_id = queues.queue_id_for(player_id)
    old_items = _saved_queue(player_id, "old")
    old_items.pop((player_id, STATE))
    await _restart_on(
        scenario,
        config={CONF_PLAYER_QUEUES: {queue_id: _queue_settings(queue_id)}},
        rows=_saved_queue(queue_id, "new") | old_items,
    )
    await scenario.idle()

    scenario.set_present("RINCON_KITCHEN", False)
    await scenario.remove(player_id)
    await scenario.idle()
    await scenario.mass.config.async_save()

    assert await _rows(scenario) == {}
    stored = _stored(scenario)
    assert stored.get(CONF_PLAYER_QUEUE_IDS, {}) == {}
    assert stored.get(CONF_PLAYER_QUEUES, {}) == {}
    assert scenario.mass.player_queues.queue_id_for(player_id) == queue_id
    assert scenario.mass.player_queues.player_id_for(queue_id) == player_id


@pytest.mark.parametrize("mint", [True, False])
async def test_removing_a_player_that_another_one_lists_leaves_the_other_queue_alone(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    mint: bool,
) -> None:
    """The removal deletes by the exact id, also once that id has become a legacy id of another."""
    mint_queue_ids(mint)
    sonos = await scenario.add_provider("sonos")
    kitchen = sonos.protocol("RINCON_KITCHEN", "Kitchen")
    bedroom = sonos.protocol("RINCON_BEDROOM", "Bedroom")
    for protocol in (kitchen, bedroom):
        await scenario.register(protocol)
    await scenario.idle()
    kitchen_id = scenario.single_player(kitchen).player_id
    bedroom_id = scenario.single_player(bedroom).player_id
    queues = scenario.mass.player_queues
    kitchen_queue, bedroom_queue = queues.queue_id_for(kitchen_id), queues.queue_id_for(bedroom_id)
    await _restart_on(
        scenario,
        config={
            CONF_PLAYERS: {kitchen_id: {"values": {CONF_LEGACY_IDS: [bedroom_id]}}},
            CONF_PLAYER_QUEUES: {
                kitchen_queue: _queue_settings(kitchen_queue),
                bedroom_queue: _queue_settings(bedroom_queue),
            },
        },
        rows=_saved_queue(kitchen_queue, "kitchen") | _saved_queue(bedroom_queue, "bedroom"),
    )
    await scenario.idle()

    scenario.set_present("RINCON_BEDROOM", False)
    await scenario.remove(bedroom_id)
    await scenario.idle()

    assert scenario.mass.players.resolve_player_id(bedroom_id) == kitchen_id
    _assert_queue(scenario, kitchen_queue, ["kitchen_1", "kitchen_2"])
    assert set(await _rows(scenario)) == {(kitchen_queue, STATE), (kitchen_queue, ITEMS)}
    await scenario.mass.config.async_save()
    assert set(_stored(scenario)[CONF_PLAYER_QUEUES]) == {kitchen_queue}


async def test_a_merge_deletes_the_queue_of_the_absorbed_player_and_keeps_the_other(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
) -> None:
    """A merge deletes the absorbed queue under both ids and its link; the kept queue stays."""
    mint_queue_ids(True)
    airplay = await scenario.add_provider("airplay")
    chromecast = await scenario.add_provider("chromecast")
    tv_airplay = airplay.protocol("ap_tv", "Living TV", role="audio", identifiers=TV_AIRPLAY)
    tv_cast = chromecast.protocol("cast_tv", "Living TV", role="audio", identifiers=TV_CAST)
    await scenario.register(tv_airplay)
    await scenario.advance(15)
    await scenario.register(tv_cast)
    await scenario.advance(15)
    await scenario.idle()
    keep_id = scenario.single_player(tv_airplay).player_id
    absorb_id = scenario.single_player(tv_cast).player_id
    queues = scenario.mass.player_queues
    keep_queue, absorb_queue = queues.queue_id_for(keep_id), queues.queue_id_for(absorb_id)
    leftover = _saved_queue(absorb_id, "left")
    leftover.pop((absorb_id, STATE))
    await _restart_on(
        scenario,
        config={
            CONF_PLAYER_QUEUES: {
                keep_queue: _queue_settings(keep_queue),
                absorb_queue: _queue_settings(absorb_queue, "disabled"),
            }
        },
        rows=_saved_queue(keep_queue, "keep") | _saved_queue(absorb_queue, "gone") | leftover,
    )
    await scenario.idle()

    await scenario.mass.players.merge_players(keep_id, absorb_id)
    await scenario.idle()
    await scenario.mass.config.async_save()

    _assert_queue(scenario, keep_queue, ["keep_1", "keep_2"])
    assert set(await _rows(scenario)) == {(keep_queue, STATE), (keep_queue, ITEMS)}
    stored = _stored(scenario)
    assert stored[CONF_PLAYER_QUEUE_IDS] == {keep_id: keep_queue}
    assert set(stored[CONF_PLAYER_QUEUES]) == {keep_queue}
    assert _queue_settings_of(scenario, keep_id, keep_queue) == (None, "enabled")


@pytest.mark.parametrize("with_settings", [True, False])
async def test_a_browser_that_goes_keeps_its_link_only_with_queue_settings(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    with_settings: bool,
) -> None:
    """
    The saved queue of a browser player goes with it; its link stays only for its settings.

    A browser that comes back then has its queue settings again, under the same queue id.
    """
    mint_queue_ids(True)
    sendspin = await scenario.add_provider("sendspin")
    browser = sendspin.protocol("sendspin_web_3f2a", "Web Browser", session_only=True, **WEB_PLAYER)
    await scenario.register(browser)
    await scenario.idle()
    player_id = scenario.single_player(browser).player_id
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    await scenario.mass.player_queues.set_repeat(queue_id, RepeatMode.ALL)
    if with_settings:
        await scenario.mass.config.save_player_queue_config(
            queue_id, {CONF_SMART_SHUFFLE_ENABLED: "enabled"}
        )
    await scenario.saved_queue(queue_id)
    assert (queue_id, STATE) in await _rows(scenario)

    await scenario.unregister(browser)
    await scenario.idle()
    await scenario.mass.config.async_save()

    assert await _rows(scenario) == {}
    stored = _stored(scenario)
    if with_settings:
        assert stored[CONF_PLAYER_QUEUE_IDS] == {player_id: queue_id}
        await scenario.register(scenario.protocol("sendspin_web_3f2a"))
        await scenario.idle()
        assert scenario.mass.player_queues.queue_id_for(player_id) == queue_id
        assert _queue_settings_of(scenario, player_id, queue_id) == (None, "enabled")
    else:
        assert stored.get(CONF_PLAYER_QUEUE_IDS, {}) == {}
        await scenario.register(scenario.protocol("sendspin_web_3f2a"))
        await scenario.idle()
        assert scenario.mass.player_queues.queue_id_for(player_id) not in (queue_id, player_id)


class _CrashError(Exception):
    """Stands for the server stopping at once, at a step of a move of stored data."""


# what the AirPlay and the Cast receiver of one TV report: nothing they share
TV_AIRPLAY = {IdentifierType.AIRPLAY_ID: "C0:FF:EE:00:00:01"}
TV_CAST = {IdentifierType.CAST_UUID: "6f0c1a2b-3c4d-4e5f-8a9b-0c1d2e3f4a5b"}


async def _kitchen(scene: Scenario) -> str:
    """Add a Sonos speaker in the kitchen and return the id of its player."""
    sonos = await scene.add_provider("sonos")
    speaker = sonos.protocol("RINCON_KITCHEN", "Kitchen")
    await scene.register(speaker)
    await scene.idle()
    return scene.single_player(speaker).player_id


def _saved_queue(queue_id: str, name: str) -> dict[tuple[str, int], Any]:
    """
    Return the rows of a saved queue of two items, the second one current, by key and category.

    :param queue_id: The key the rows are stored under, and the queue id they hold.
    :param name: The name of the queue: its items have the ids ``<name>_1`` and ``<name>_2``.
    """
    state = copy.deepcopy(STATE_2_11)
    state["queue"].update(
        queue_id=queue_id, items=2, current_index=1, active=False, is_dynamic=False, sources=[]
    )
    state.update(enqueued_media_items=[], source_items=[])
    items = []
    for index, row in enumerate(ITEMS_2_11, start=1):
        item = copy.deepcopy(row)
        item.update(queue_id=queue_id, queue_item_id=f"{name}_{index}")
        items.append(item)
    return {(queue_id, STATE): state, (queue_id, ITEMS): items}


def _queue_settings(queue_id: str, smart_shuffle: str = "enabled") -> dict[str, Any]:
    """
    Return the stored settings of a queue that has Smart Shuffle set.

    :param queue_id: The id of the queue.
    :param smart_shuffle: The value of its Smart Shuffle setting.
    """
    return {"queue_id": queue_id, "values": {CONF_SMART_SHUFFLE_ENABLED: smart_shuffle}}


def _queue_settings_of(scene: Scenario, player_id: str, queue_id: str) -> tuple[Any, Any]:
    """
    Return the Smart Shuffle setting stored under the player id and under the queue id.

    :param scene: The running scenario.
    :param player_id: The id of the player.
    :param queue_id: The id of its queue.
    """
    queue_configs = scene.mass.config.get(CONF_PLAYER_QUEUES) or {}
    found = []
    for key in (player_id, queue_id):
        node = queue_configs.get(key)
        if node is not None and key == queue_id:
            assert node["queue_id"] == queue_id
        found.append(None if node is None else node["values"].get(CONF_SMART_SHUFFLE_ENABLED))
    return found[0], found[1]


def _assert_queue(scene: Scenario, queue_id: str, item_ids: list[str]) -> Any:
    """
    Check that a queue holds the given items, each carrying the queue's id, and return it.

    :param scene: The running scenario.
    :param queue_id: The id of the queue.
    :param item_ids: The ids of the items the queue holds, in order.
    """
    queue = scene.mass.player_queues.get(queue_id)
    assert queue is not None
    assert queue.queue_id == queue_id
    items = scene.mass.player_queues.items(queue_id)
    assert [item.queue_item_id for item in items] == item_ids
    assert {item.queue_id for item in items} <= {queue_id}
    if item_ids:
        assert queue.current_index == 1
    return queue


def _without_clocks(settings: str) -> dict[str, Any]:
    """
    Return a settings file without what a restart changes by the clock alone.

    That is when each player was last seen and the state of the scheduled tasks.

    :param settings: The content of the settings file.
    """
    data: dict[str, Any] = json.loads(settings)
    for player in data.get(CONF_PLAYERS, {}).values():
        player.get("values", {}).pop("last_seen", None)
    data.get("core", {}).get("tasks", {}).pop("scheduled_task_states", None)
    return data


def _stored(scene: Scenario) -> dict[str, Any]:
    """Return the settings file of the scenario's server as it is on disk."""
    result: dict[str, Any] = json.loads(scene._settings_file.read_text())
    return result


async def _rows(scene: Scenario) -> dict[tuple[str, int], tuple[int, int, str]]:
    """
    Return the committed rows of the saved queues: expiry, persistent flag and data, by key.

    :param scene: The running scenario.
    """
    return {
        (row["key"], row["category"]): (row["expires"], row["persistent"], row["data"])
        for row in (await _durable(scene)).rows
    }


async def _durable(scene: Scenario, database: DatabaseConnection | None = None) -> _Durable:
    """
    Return what the running server has on disk: its settings file and committed queue rows.

    :param scene: The running scenario.
    :param database: The cache database of the server, for a server that is still booting
        (scene.mass is the stopped one then).
    """
    database = database or scene.mass.cache.database
    assert database is not None
    rows = await database.get_rows_from_query(
        f"SELECT * FROM {DB_TABLE_CACHE} WHERE provider = :provider ORDER BY key, category",
        {"provider": QUEUES},
    )
    return _Durable(
        scene._settings_file.read_text(),
        [{name: value for name, value in dict(row).items() if name != "id"} for row in rows],
    )


async def _rows_on_disk(scene: Scenario) -> list[dict[str, Any]]:
    """
    Return the queue rows in the cache database of a stopped server.

    :param scene: The scenario, whose server is stopped.
    """

    def read() -> list[dict[str, Any]]:
        with sqlite3.connect(_cache_file(scene)) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                f"SELECT * FROM {DB_TABLE_CACHE} WHERE provider = ? ORDER BY key, category",
                (QUEUES,),
            ).fetchall()
        return [{name: value for name, value in dict(row).items() if name != "id"} for row in rows]

    return await asyncio.to_thread(read)


async def _restart_on(
    scene: Scenario,
    *,
    config: Mapping[str, Any] | None = None,
    rows: Mapping[tuple[str, int], Any] | None = None,
) -> None:
    """
    Restart the server on its stored data with the given changes, as another version wrote them.

    :param scene: The running scenario.
    :param config: Nested settings to merge into the settings file; None deletes a key.
    :param rows: Data of saved queue rows to write, by key and category; None deletes a row.
    """
    await scene._shutdown()
    if config:
        data = json.loads(scene._settings_file.read_text())
        _merge(data, config)
        scene._settings_file.write_text(json.dumps(data))
    if rows:

        def write() -> None:
            with sqlite3.connect(_cache_file(scene)) as connection:
                for (key, category), data in rows.items():
                    connection.execute(
                        f"DELETE FROM {DB_TABLE_CACHE} "
                        "WHERE provider = ? AND key = ? AND category = ?",
                        (QUEUES, key, category),
                    )
                    if data is None:
                        continue
                    connection.execute(
                        f"INSERT INTO {DB_TABLE_CACHE} "
                        "(category, key, provider, expires, data, persistent) "
                        "VALUES (?, ?, ?, ?, ?, 1)",
                        (category, key, QUEUES, int(time.time()) + TEN_YEARS, json.dumps(data)),
                    )

        await asyncio.to_thread(write)
    await scene._boot()


async def _restart_from(scene: Scenario, durable: _Durable) -> None:
    """
    Start the server on what was on disk at an earlier moment, as after a crash at that moment.

    :param scene: The running scenario.
    :param durable: The settings file and the queue rows on disk at that moment.
    """
    await scene._shutdown()
    scene._settings_file.write_text(durable.settings)

    def write() -> None:
        with sqlite3.connect(_cache_file(scene)) as connection:
            connection.execute(f"DELETE FROM {DB_TABLE_CACHE} WHERE provider = ?", (QUEUES,))
            for row in durable.rows:
                connection.execute(
                    f"INSERT INTO {DB_TABLE_CACHE} ({', '.join(row)}) "
                    f"VALUES ({', '.join('?' for _ in row)})",
                    tuple(row.values()),
                )

    await asyncio.to_thread(write)
    await scene._boot()


def _crash_at(
    scene: Scenario, monkeypatch: pytest.MonkeyPatch, boundary: str, durable: list[_Durable]
) -> None:
    """
    Stop the first move of saved queue rows at a step, keeping what was on disk at that step.

    :param scene: The running scenario.
    :param monkeypatch: Undoes the stop after the test.
    :param boundary: The step: before the move, between its delete and its update, or after it.
    :param durable: Gets what was on disk at that step.
    """
    move = CacheController.move_entries
    execute_write = DatabaseConnection.execute_write

    async def crash_once(database: DatabaseConnection | None) -> None:
        if durable:
            return
        durable.append(await _durable(scene, database))
        raise _CrashError

    async def move_with_crash(self: CacheController, *args: Any, **kwargs: Any) -> None:
        if boundary == "before the move":
            await crash_once(self.database)
        await move(self, *args, **kwargs)
        if boundary == "after the move":
            await crash_once(self.database)

    async def write_with_crash(self: DatabaseConnection, query: str, *args: Any) -> Any:
        if boundary == "between the delete and the update" and query.startswith(
            f"UPDATE {DB_TABLE_CACHE} SET key"
        ):
            await crash_once(self)
        return await execute_write(self, query, *args)

    monkeypatch.setattr(CacheController, "move_entries", move_with_crash)
    monkeypatch.setattr(DatabaseConnection, "execute_write", write_with_crash)


def _cache_file(scene: Scenario) -> str:
    """Return the path of the cache database of the scenario's server."""
    return os.path.join(scene.mass.cache_path, "cache.db")


def _merge(data: dict[str, Any], values: Mapping[str, Any]) -> None:
    """
    Merge nested values into a dict; a None value deletes the key.

    :param data: The dict to change.
    :param values: The values to merge in.
    """
    for key, value in values.items():
        if value is None:
            data.pop(key, None)
        elif isinstance(value, dict) and isinstance(data.get(key), dict):
            _merge(data[key], value)
        else:
            data[key] = copy.deepcopy(value)
