"""
Tests for the id of a queue of its own: the link to its player, and the stored data that follows it.

A player's queue gets an id of its own (``mq_`` and 16 hex characters) at the player's first
registration while the switch is on; what an older server stored under the player id moves to it
then. The switch is set by each test, so they run the same with and without the test mode.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import IdentifierType, RepeatMode
from music_assistant_models.errors import InvalidDataError

from music_assistant.constants import (
    CONF_LEGACY_IDS,
    CONF_MAX_VOLUME,
    CONF_MIN_VOLUME,
    CONF_PLAYER_QUEUE_IDS,
    CONF_PLAYER_QUEUES,
    CONF_PLAYERS,
    DB_TABLE_CACHE,
)
from music_assistant.controllers.cache import CacheController
from music_assistant.controllers.config import ConfigController
from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.constants import (
    CACHE_CATEGORY_PLAYER_QUEUE_ITEMS,
    CACHE_CATEGORY_PLAYER_QUEUE_STATE,
    CONF_SMART_SHUFFLE_ENABLED,
    QUEUE_CACHE_SAVE_DELAY,
    QUEUE_ID_PATTERN,
)
from music_assistant.controllers.player_queues.queue_ids import valid_queue_id_links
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
    stored: dict[str, Any] = {CONF_PLAYERS: {"p1": {}}}
    queues.mass.config.get.side_effect = stored.get
    queues.mass.config.set.side_effect = stored.__setitem__
    queues.mass.config.remove.side_effect = stored.pop
    queue_id = queues.ensure_queue_id("p1")
    assert stored[CONF_PLAYER_QUEUE_IDS] == {"p1": queue_id}

    queues.forget_queue_config("p1")

    assert CONF_PLAYER_QUEUE_IDS not in stored
    assert queues.queue_id_for("p1") == queue_id
    assert queues.player_id_for(queue_id) == "p1"
    new_queue_id = queues.ensure_queue_id("p1")
    assert new_queue_id != queue_id
    assert queues.queue_id_for("p1") == new_queue_id


def test_a_player_without_a_stored_config_gets_its_queue_id_back(
    mint_queue_ids: Callable[[bool], None],
) -> None:
    """The queue id of a player without a stored config follows from its id, and is not stored."""
    mint_queue_ids(True)
    queues = bare_queue_controller()
    queues.mass = MagicMock()
    queues.mass.config.get.side_effect = lambda _key, default=None: default
    queue_id = queues.ensure_queue_id("web_1")
    assert queue_id == _derived_queue_id("web_1")

    queues.forget_queue_config("web_1")

    assert queues.ensure_queue_id("web_1") == queue_id
    assert queues.player_id_for(queue_id) == "web_1"
    queues.mass.config.set.assert_not_called()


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

    Its state and items replace those of the queue id; a state without items replaces the state
    when the queue id holds no items either.
    """
    mint_queue_ids(True)
    player_id = await _kitchen(scenario)
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    new_queue = _saved_queue(queue_id, "new", RepeatMode.OFF)
    old_queue = _saved_queue(player_id, "old", RepeatMode.ONE)
    if not with_items:
        new_queue.pop((queue_id, ITEMS))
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
    queue = _assert_queue(scenario, queue_id, ["old_1", "old_2"] if with_items else [])
    assert queue.repeat_mode == RepeatMode.ONE
    assert {key for key, _category in await _rows(scenario)} == {queue_id}
    assert _queue_settings_of(scenario, player_id, queue_id) == (None, "enabled")


@pytest.mark.parametrize("old_items", ["no items row", "an empty list"])
async def test_an_empty_queue_an_older_server_saved_leaves_the_queue_as_it_is(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    old_items: str,
) -> None:
    """
    A queue without items under the player id is dropped when the queue id holds items.

    An older server saves such a queue when it starts on the data of a newer one, whose queue
    it does not see: at its first stop a state alone, at its next stop also an empty list.
    """
    mint_queue_ids(True)
    player_id = await _kitchen(scenario)
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    await _restart_on(scenario, rows=_saved_queue(queue_id, "new"))
    old_queue = _saved_queue(player_id, "old", RepeatMode.ONE)
    old_queue[player_id, ITEMS] = [] if old_items == "an empty list" else None

    await _restart_on(scenario, rows=old_queue)
    await scenario.idle()

    queue = _assert_queue(scenario, queue_id, ["new_1", "new_2"])
    assert queue.repeat_mode == RepeatMode.ALL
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


@pytest.mark.parametrize("broken", ["settings", "values", "saved queue"])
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
    elif broken == "values":
        settings = {"queue_id": player_id, "values": 42}
        scenario.expect_log(f"Dropping the queue settings of {player_id}")
    else:
        rows[player_id, STATE] = "no mapping"
        scenario.expect_log("Failed to restore the queue(items) for")

    mint_queue_ids(True)
    await _restart_on(scenario, config={CONF_PLAYER_QUEUES: {player_id: settings}}, rows=rows)
    await scenario.idle()

    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    assert scenario.player(player_id) is not None
    if broken in ("settings", "values"):
        _assert_queue(scenario, queue_id, ["old_1", "old_2"])
        assert _queue_settings_of(scenario, player_id, queue_id) == (None, None)
        scenario.mass.config.get_player_queue_config(queue_id)
    else:
        _assert_queue(scenario, queue_id, [])
        assert _queue_settings_of(scenario, player_id, queue_id) == (None, "enabled")
    assert {key for key, _category in await _rows(scenario)} <= {queue_id}


@pytest.mark.parametrize(
    ("stored_ids", "log"),
    [
        ("no mapping", "Dropping the stored queue ids"),
        (None, None),
        ({"{player}": 5}, "Dropping the stored queue id 5"),
        ({"{player}": "mq_p1"}, "Dropping the stored queue id 'mq_p1'"),
        (
            {"{player}": "mq_0123456789abcdef", "other": "mq_0123456789abcdef"},
            "Dropping the stored queue id 'mq_0123456789abcdef'",
        ),
        ({"a/b": 42, "a": None}, "Dropping the stored queue id 42 of a/b"),
        ({"a/b": "mq_000000000000000a"}, "Dropping the stored queue id 'mq_000000000000000a'"),
    ],
)
async def test_a_stored_queue_id_that_is_not_valid_is_replaced(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    stored_ids: Any,
    log: str | None,
) -> None:
    """
    A link of the wrong type or shape, or one of two to one queue id, is dropped and redone.

    So is a key that reads as a path in the settings, and a tree that is null or no mapping.
    """
    mint_queue_ids(True)
    player_id = await _kitchen(scenario)
    if isinstance(stored_ids, dict):
        stored_ids = {
            key.replace("{player}", player_id): value for key, value in stored_ids.items()
        }
    if log:
        scenario.expect_log(log)
    await _restart_on(scenario, raw={CONF_PLAYER_QUEUE_IDS: stored_ids})
    await scenario.idle()

    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    assert QUEUE_ID_PATTERN.fullmatch(queue_id)
    assert queue_id not in ("mq_0123456789abcdef", "mq_000000000000000a")
    assert scenario.mass.player_queues.get(queue_id) is not None
    await scenario.mass.config.async_save()
    assert _stored(scenario)[CONF_PLAYER_QUEUE_IDS] == {player_id: queue_id}


@pytest.mark.parametrize("links", ["to itself", "to the player of another link"])
async def test_a_stored_link_that_names_the_id_of_another_link_is_dropped(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    links: str,
) -> None:
    """
    A link whose queue id is the player id of a link, or the other way round, is not used.

    The settings stored under those ids stay where they are; a player of such a link gets a new
    queue id and its own settings move there.
    """
    mint_queue_ids(True)
    player_id = await _kitchen(scenario)
    other = "mq_000000000000000b"
    stored_ids = (
        {other: other} if links == "to itself" else {player_id: other, other: "mq_000000000000000c"}
    )
    scenario.expect_log("Dropping the stored queue id")
    await _restart_on(
        scenario,
        config={
            CONF_PLAYER_QUEUES: {
                player_id: _queue_settings(player_id, "enabled"),
                other: _queue_settings(other, "disabled"),
            }
        },
        raw={CONF_PLAYER_QUEUE_IDS: stored_ids},
    )
    await scenario.idle()

    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    assert queue_id not in (other, "mq_000000000000000c")
    assert _queue_settings_of(scenario, player_id, queue_id) == (None, "enabled")
    queue_configs = scenario.mass.config.get(CONF_PLAYER_QUEUES)
    assert queue_configs[other]["values"][CONF_SMART_SHUFFLE_ENABLED] == "disabled"
    assert "mq_000000000000000c" not in queue_configs
    await scenario.mass.config.async_save()
    assert _stored(scenario)[CONF_PLAYER_QUEUE_IDS] == {player_id: queue_id}


@pytest.mark.parametrize(
    "no_link",
    [{"other": "kitchen"}, {"a/b": "mq_0123456789abcdef"}],
    ids=["its queue id is a player id", "its player id is a path"],
)
def test_an_entry_that_is_no_link_leaves_the_link_of_another_player(
    no_link: dict[str, str],
) -> None:
    """An entry that is no link itself, but names an id of a link, does not cost that link."""
    link = {"kitchen": "mq_0123456789abcdef"}

    assert valid_queue_id_links({**no_link, **link}, ()) == link


async def test_settings_of_a_queue_id_that_are_no_mapping_give_defaults(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
) -> None:
    """Broken settings stored under a queue id are dropped at the start; the queue stays."""
    mint_queue_ids(True)
    player_id = await _kitchen(scenario)
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    scenario.expect_log(f"Dropping the queue settings of {queue_id}")

    await _restart_on(
        scenario,
        config={CONF_PLAYER_QUEUES: {queue_id: [1, 2]}},
        rows=_saved_queue(queue_id, "new"),
    )
    await scenario.idle()

    _assert_queue(scenario, queue_id, ["new_1", "new_2"])
    config = scenario.mass.config.get_player_queue_config(queue_id)
    assert config.get_value(CONF_SMART_SHUFFLE_ENABLED) == "global"
    assert queue_id not in scenario.mass.config.get(CONF_PLAYER_QUEUES)


async def test_null_settings_trees_do_not_stop_a_removal(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
) -> None:
    """A player whose queue settings tree is null can still be removed, with its saved queue."""
    mint_queue_ids(True)
    player_id = await _kitchen(scenario)
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    await _restart_on(scenario, raw={CONF_PLAYER_QUEUES: None}, rows=_saved_queue(queue_id, "new"))
    await scenario.idle()

    scenario.set_present("RINCON_KITCHEN", False)
    await scenario.remove(player_id)
    await scenario.idle()

    assert scenario.player(player_id) is None
    assert await _rows(scenario) == {}


# --- A crash during the move ---


@pytest.mark.parametrize("target", ["empty", "with a queue of its own"])
@pytest.mark.parametrize(
    "boundary", ["before the move", "between the delete and the update", "after the move"]
)
async def test_a_start_after_a_crash_during_the_move_finishes_it(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
    target: str,
) -> None:
    """
    A start from what was on disk at any step of the move ends with the whole queue under its id.

    Also when the queue id held a queue of its own, which the move replaces. A user change after
    that start stays: nothing left under the player id comes back over it.
    """
    mint_queue_ids(target != "empty")
    player_id = await _kitchen(scenario)
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    rows = _saved_queue(player_id, "old")
    if target != "empty":
        rows |= _saved_queue(queue_id, "new", RepeatMode.OFF)
    mint_queue_ids(True)
    durable: list[_Durable] = []
    _crash_at(scenario, monkeypatch, boundary, durable)
    scenario.expect_log(f"Failed to move the saved queue of {player_id}")
    await _restart_on(
        scenario, config={CONF_PLAYER_QUEUES: {player_id: _queue_settings(player_id)}}, rows=rows
    )
    await scenario.idle()
    assert durable
    _assert_rows_have_links(durable[0])

    await _restart_from(scenario, durable[0])
    await scenario.idle()

    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    assert QUEUE_ID_PATTERN.fullmatch(queue_id)
    queue = _assert_queue(scenario, queue_id, ["old_1", "old_2"])
    assert queue.repeat_mode == RepeatMode.ALL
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


@pytest.mark.parametrize("old_items", ["no items row", "an empty list"])
async def test_a_start_after_a_crash_once_an_empty_older_queue_was_dropped_keeps_the_queue(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
    old_items: str,
) -> None:
    """A crash at any step of dropping an empty queue an older server saved leaves the queue."""
    mint_queue_ids(True)
    player_id = await _kitchen(scenario)
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    await _restart_on(scenario, rows=_saved_queue(queue_id, "new"))
    old_queue = _saved_queue(player_id, "old")
    old_queue[player_id, ITEMS] = [] if old_items == "an empty list" else None
    durable: list[_Durable] = []
    delete = CacheController.delete

    async def snapshot(self: CacheController, key: str | None, *args: Any, **kwargs: Any) -> None:
        await delete(self, key, *args, **kwargs)
        if key == player_id:
            durable.append(await _durable(scenario))

    monkeypatch.setattr(CacheController, "delete", snapshot)
    await _restart_on(scenario, rows=old_queue)
    await scenario.idle()
    monkeypatch.setattr(CacheController, "delete", delete)
    assert durable

    for moment in durable:
        await _restart_from(scenario, moment)
        await scenario.idle()

        _assert_queue(scenario, queue_id, ["new_1", "new_2"])
        assert set(await _rows(scenario)) == {(queue_id, STATE), (queue_id, ITEMS)}


@pytest.mark.parametrize("old_rows", [True, False])
async def test_nothing_is_saved_under_a_queue_id_before_its_link_is_on_disk(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
    old_rows: bool,
) -> None:
    """
    While the settings can not be saved, a new queue lives in memory and its old rows stay.

    A start from what is on disk then has the old queue. Once a save works, the link is stored
    first and the queue is saved under its id.
    """
    mint_queue_ids(False)
    player_id = await _kitchen(scenario)
    if old_rows:
        await _restart_on(scenario, rows=_saved_queue(player_id, "old"))
    await scenario.disable(player_id)
    before = await _durable(scenario)
    mint_queue_ids(True)
    failing = _fail_settings_saves_with_links(monkeypatch)
    scenario.expect_log("Failed to store the queue id of")
    scenario.expect_log("No space left on device")

    await scenario.enable(player_id)
    await scenario.idle()
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    await scenario.mass.player_queues.set_repeat(queue_id, RepeatMode.ONE)
    await scenario.saved_queue(queue_id)

    queue = _assert_queue(scenario, queue_id, ["old_1", "old_2"] if old_rows else [])
    assert queue.repeat_mode == RepeatMode.ONE
    on_disk = await _durable(scenario)
    assert CONF_PLAYER_QUEUE_IDS not in json.loads(on_disk.settings)
    assert {row["key"] for row in on_disk.rows} == {player_id}
    if old_rows:
        assert on_disk.rows == before.rows

    failing.clear()
    await scenario.saved_queue(queue_id)

    on_disk = await _durable(scenario)
    assert json.loads(on_disk.settings)[CONF_PLAYER_QUEUE_IDS] == {player_id: queue_id}
    assert set(await _rows(scenario)) == {(queue_id, STATE), (queue_id, ITEMS)}
    await scenario.restart()
    await scenario.idle()
    queue = _assert_queue(scenario, queue_id, ["old_1", "old_2"] if old_rows else [])
    assert queue.repeat_mode == RepeatMode.ONE


async def test_a_start_after_a_crash_before_the_link_is_on_disk_has_the_old_queue(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crash while the link could not be saved yet leaves the old queue under the player id."""
    mint_queue_ids(False)
    player_id = await _kitchen(scenario)
    await _restart_on(
        scenario,
        config={CONF_PLAYER_QUEUES: {player_id: _queue_settings(player_id)}},
        rows=_saved_queue(player_id, "old"),
    )
    await scenario.disable(player_id)
    mint_queue_ids(True)
    failing = _fail_settings_saves_with_links(monkeypatch)
    scenario.expect_log("Failed to store the queue id of")
    scenario.expect_log("No space left on device")
    await scenario.enable(player_id)
    await scenario.idle()
    await scenario.saved_queue(scenario.mass.player_queues.queue_id_for(player_id))
    durable = await _durable(scenario)
    failing.clear()

    await _restart_from(scenario, durable)
    await scenario.idle()

    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    _assert_queue(scenario, queue_id, ["old_1", "old_2"])
    assert set(await _rows(scenario)) == {(queue_id, STATE), (queue_id, ITEMS)}
    assert _queue_settings_of(scenario, player_id, queue_id) == (None, "enabled")


async def test_the_first_save_of_a_new_queue_finds_its_link_on_disk(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While the save of the link waits, nothing is saved under the new queue id."""
    mint_queue_ids(True)
    durable: list[_Durable] = []
    set_entry = CacheController.set

    async def snapshot(self: CacheController, key: str, *args: Any, **kwargs: Any) -> None:
        if QUEUE_ID_PATTERN.fullmatch(key):
            durable.append(await _durable(scenario))
        await set_entry(self, key, *args, **kwargs)

    monkeypatch.setattr(CacheController, "set", snapshot)
    sonos = await scenario.add_provider("sonos")
    speaker = sonos.protocol("RINCON_KITCHEN", "Kitchen")
    held = _hold_settings_saves(monkeypatch)
    registration = asyncio.create_task(scenario.register(speaker))
    await scenario.settle()
    player_id = scenario.single_player(speaker).player_id
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    await scenario.saved_queue(queue_id)
    assert not durable

    held.release_all()
    await registration
    await scenario.idle()
    await scenario.mass.player_queues.set_repeat(queue_id, RepeatMode.ONE)
    await scenario.saved_queue(queue_id)

    assert durable
    for moment in durable:
        assert json.loads(moment.settings)[CONF_PLAYER_QUEUE_IDS] == {player_id: queue_id}


# --- Registrations and removals that overlap the move ---


async def test_two_registrations_of_one_player_during_its_move_keep_its_saved_queue(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player disabled and enabled again while its queue moves keeps its old queue, whole."""
    mint_queue_ids(False)
    player_id = await _kitchen(scenario)
    await _restart_on(scenario, rows=_saved_queue(player_id, "old"))
    await scenario.disable(player_id)
    mint_queue_ids(True)
    held = _hold_settings_saves(monkeypatch)

    config = scenario.mass.config
    first = asyncio.create_task(config.save_player_config(player_id, {"enabled": True}))
    await scenario.settle()
    await config.save_player_config(player_id, {"enabled": False})
    second = asyncio.create_task(config.save_player_config(player_id, {"enabled": True}))
    await scenario.settle()
    # the first registration moves the rows before the second one goes on
    while held.waiting and (player_id, STATE) in await _rows(scenario):
        held.release_next()
        await scenario.settle()
    held.release_all()
    await asyncio.gather(first, second)
    await scenario.idle()

    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    _assert_queue(scenario, queue_id, ["old_1", "old_2"])
    assert set(await _rows(scenario)) == {(queue_id, STATE), (queue_id, ITEMS)}


async def test_a_player_removed_while_its_queue_moves_leaves_nothing_behind(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A removal while the link is being saved deletes the queue under both ids, and the link."""
    mint_queue_ids(False)
    player_id = await _kitchen(scenario)
    await _restart_on(
        scenario,
        config={CONF_PLAYER_QUEUES: {player_id: _queue_settings(player_id)}},
        rows=_saved_queue(player_id, "old"),
    )
    await scenario.disable(player_id)
    mint_queue_ids(True)
    held = _hold_settings_saves(monkeypatch)
    enable = asyncio.create_task(
        scenario.mass.config.save_player_config(player_id, {"enabled": True})
    )
    await scenario.settle()

    scenario.set_present("RINCON_KITCHEN", False)
    removal = asyncio.create_task(scenario.mass.players.remove(player_id))
    await scenario.settle()
    held.release_all()
    await removal
    # the enable returns the config of the player at its end, which the removal deleted
    with pytest.raises(KeyError, match=f"No config found for player id {player_id}"):
        await enable
    await scenario.idle()
    await scenario.mass.config.async_save()

    assert await _rows(scenario) == {}
    stored = _stored(scenario)
    assert stored.get(CONF_PLAYER_QUEUE_IDS, {}) == {}
    assert stored.get(CONF_PLAYER_QUEUES, {}) == {}


async def test_a_player_enabled_again_during_a_slow_move_keeps_its_saved_queue(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player disabled and enabled again while its first move waits keeps its queue, whole."""
    mint_queue_ids(False)
    player_id = await _kitchen(scenario)
    await _restart_on(scenario, rows=_saved_queue(player_id, "old"))
    await scenario.disable(player_id)
    mint_queue_ids(True)
    move = _hold_first_move(monkeypatch)

    config = scenario.mass.config
    first = asyncio.create_task(config.save_player_config(player_id, {"enabled": True}))
    await scenario.settle()
    assert move.waiting
    await config.save_player_config(player_id, {"enabled": False})
    second = asyncio.create_task(config.save_player_config(player_id, {"enabled": True}))
    await scenario.settle()
    # the first move waits past the delay after which a restored queue is saved
    await scenario.advance(QUEUE_CACHE_SAVE_DELAY)
    move.release.set()
    await asyncio.gather(first, second)
    await scenario.idle()

    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    assert set(await _rows(scenario)) == {(queue_id, STATE), (queue_id, ITEMS)}
    await scenario.restart()
    await scenario.idle()
    _assert_queue(scenario, queue_id, ["old_1", "old_2"])


async def test_a_merge_while_the_absorbed_player_saves_its_link_moves_no_rows_to_its_queue_id(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The saved queue of a player merged away during its link save stays off its queue id."""
    mint_queue_ids(False)
    keep_id, absorb_id = await _living_tv(scenario)
    await _restart_on(scenario, rows=_saved_queue(absorb_id, "old"))
    await scenario.idle()
    await scenario.disable(absorb_id)
    mint_queue_ids(True)
    held = _hold_settings_saves(monkeypatch)
    enable = asyncio.create_task(
        scenario.mass.config.save_player_config(absorb_id, {"enabled": True})
    )
    await scenario.settle()
    absorb_queue = scenario.mass.player_queues.queue_id_for(absorb_id)
    merge = asyncio.create_task(scenario.mass.players.merge_players(keep_id, absorb_id))
    await scenario.settle()
    assert len(held.waiting) == 2

    # the link save goes first: it writes the settings as the merge left them, without the link
    held.release_next()
    await scenario.settle()
    between = await _durable(scenario)
    held.release_all()
    await asyncio.gather(enable, merge)
    await scenario.idle()

    _assert_rows_have_links(between)
    assert not {key for key, _category in await _rows(scenario)} & {absorb_id, absorb_queue}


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
    keep_id, absorb_id = await _living_tv(scenario)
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
async def test_a_browser_finds_its_queue_by_its_player_id_with_nothing_stored_for_it(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    with_settings: bool,
) -> None:
    """
    The queue of a player without a stored config has an id that follows from its player id.

    No link is stored for it. A browser that comes back gets that id again, so it finds its
    saved queue after a crash and its queue settings after it left; its saved queue goes
    when it leaves.
    """
    mint_queue_ids(True)
    sendspin = await scenario.add_provider("sendspin")
    browser = sendspin.protocol("sendspin_web_3f2a", "Web Browser", session_only=True, **WEB_PLAYER)
    await scenario.register(browser)
    await scenario.idle()
    player_id = scenario.single_player(browser).player_id
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)
    assert queue_id == _derived_queue_id(player_id)
    await scenario.mass.player_queues.set_repeat(queue_id, RepeatMode.ONE)
    if with_settings:
        await scenario.mass.config.save_player_queue_config(
            queue_id, {CONF_SMART_SHUFFLE_ENABLED: "enabled"}
        )
    await scenario.saved_queue(queue_id)
    assert (queue_id, STATE) in await _rows(scenario)
    assert await scenario.stored_config_mentioning(player_id) == []
    assert CONF_PLAYER_QUEUE_IDS not in _stored(scenario)

    # the server stops at once, so nothing drops the browser
    await _restart_from(scenario, await _durable(scenario))
    await scenario.register(scenario.protocol("sendspin_web_3f2a"))
    await scenario.idle()

    assert scenario.mass.player_queues.queue_id_for(player_id) == queue_id
    queue = scenario.mass.player_queues.get(queue_id)
    assert queue is not None
    assert queue.repeat_mode == RepeatMode.ONE

    await scenario.unregister(scenario.protocol("sendspin_web_3f2a"))
    await scenario.idle()

    assert await _rows(scenario) == {}
    assert await scenario.stored_config_mentioning(player_id) == []
    assert CONF_PLAYER_QUEUE_IDS not in _stored(scenario)
    await scenario.register(scenario.protocol("sendspin_web_3f2a"))
    await scenario.idle()
    assert scenario.mass.player_queues.queue_id_for(player_id) == queue_id
    assert _queue_settings_of(scenario, player_id, queue_id) == (
        None,
        "enabled" if with_settings else None,
    )


@pytest.mark.parametrize("with_settings", [True, False])
async def test_a_browser_whose_queue_id_is_taken_gets_a_stored_one_until_it_goes(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    with_settings: bool,
) -> None:
    """
    A browser whose queue id another player has gets a new one, which is stored.

    It goes again when the browser leaves without queue settings; with them it stays.
    """
    mint_queue_ids(True)
    player_id = await _kitchen(scenario)
    taken = _derived_queue_id("sendspin_web_3f2a")
    await _restart_on(scenario, raw={CONF_PLAYER_QUEUE_IDS: {player_id: taken}})
    await scenario.idle()
    sendspin = await scenario.add_provider("sendspin")
    browser = sendspin.protocol("sendspin_web_3f2a", "Web Browser", session_only=True, **WEB_PLAYER)
    await scenario.register(browser)
    await scenario.idle()
    browser_id = scenario.single_player(browser).player_id
    queue_id = scenario.mass.player_queues.queue_id_for(browser_id)

    assert QUEUE_ID_PATTERN.fullmatch(queue_id)
    assert queue_id != taken
    assert _stored(scenario)[CONF_PLAYER_QUEUE_IDS] == {player_id: taken, browser_id: queue_id}
    if with_settings:
        await scenario.mass.config.save_player_queue_config(
            queue_id, {CONF_SMART_SHUFFLE_ENABLED: "enabled"}
        )

    await scenario.unregister(browser)
    await scenario.idle()
    await scenario.mass.config.async_save()

    expected = {player_id: taken} | ({browser_id: queue_id} if with_settings else {})
    assert _stored(scenario)[CONF_PLAYER_QUEUE_IDS] == expected


@pytest.mark.parametrize(
    "how", ["first save", "store session player", "played on and left", "rejected first save"]
)
async def test_a_browser_that_gets_a_stored_config_gets_its_link_stored_with_it(
    scenario: Scenario,  # noqa: F811
    mint_queue_ids: Callable[[bool], None],
    how: str,
) -> None:
    """
    A browser whose config is stored keeps its queue id: the link is stored with the config.

    A first save that is refused stores neither.
    """
    mint_queue_ids(True)
    sendspin = await scenario.add_provider("sendspin")
    browser = sendspin.protocol("sendspin_web_3f2a", "Web Browser", session_only=True, **WEB_PLAYER)
    await scenario.register(browser)
    await scenario.idle()
    player_id = scenario.single_player(browser).player_id
    queue_id = scenario.mass.player_queues.queue_id_for(player_id)

    if how == "first save":
        await scenario.configure_player(player_id, name="Study browser")
    elif how == "store session player":
        scenario.mass.config.store_session_player(player_id)
    elif how == "played on and left":
        await scenario.play(player_id)
        await scenario.mass.player_queues.stop(queue_id)
        await scenario.unregister(browser)
    else:
        with pytest.raises(InvalidDataError):
            await scenario.mass.config.save_player_config(
                player_id, {CONF_MIN_VOLUME: 80, CONF_MAX_VOLUME: 20}
            )
    await scenario.settle()
    await scenario.mass.config.async_save()

    if how == "rejected first save":
        assert await scenario.stored_config_mentioning(player_id) == []
        assert CONF_PLAYER_QUEUE_IDS not in _stored(scenario)
        return
    assert _stored(scenario)[CONF_PLAYER_QUEUE_IDS] == {player_id: queue_id}
    await scenario.restart()
    await scenario.register(scenario.protocol("sendspin_web_3f2a"))
    await scenario.idle()
    assert scenario.mass.player_queues.queue_id_for(player_id) == queue_id


@dataclass
class _HeldSaves:
    """The settings saves that wait, in the order they were made."""

    waiting: list[asyncio.Event] = field(default_factory=list)
    released: bool = False

    def release_next(self) -> None:
        """Let the save that waits longest go on."""
        self.waiting.pop(0).set()

    def release_all(self) -> None:
        """Let every save go on, also those made later."""
        self.released = True
        for waiting in self.waiting:
            waiting.set()


@dataclass
class _HeldMove:
    """The first move of saved queue rows, which waits until it is released."""

    release: asyncio.Event = field(default_factory=asyncio.Event)
    waiting: bool = False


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


async def _living_tv(scene: Scenario) -> tuple[str, str]:
    """Add the AirPlay and the Cast receiver of one TV, and return the ids of their players."""
    airplay = await scene.add_provider("airplay")
    chromecast = await scene.add_provider("chromecast")
    tv_airplay = airplay.protocol("ap_tv", "Living TV", role="audio", identifiers=TV_AIRPLAY)
    tv_cast = chromecast.protocol("cast_tv", "Living TV", role="audio", identifiers=TV_CAST)
    await scene.register(tv_airplay)
    await scene.advance(15)
    await scene.register(tv_cast)
    await scene.advance(15)
    await scene.idle()
    return scene.single_player(tv_airplay).player_id, scene.single_player(tv_cast).player_id


def _saved_queue(
    queue_id: str, name: str, repeat: RepeatMode = RepeatMode.ALL
) -> dict[tuple[str, int], Any]:
    """
    Return the rows of a saved queue of two items, the second one current, by key and category.

    :param queue_id: The key the rows are stored under, and the queue id they hold.
    :param name: The name of the queue: its items have the ids ``<name>_1`` and ``<name>_2``.
    :param repeat: The repeat mode of the queue, which tells one saved state from another.
    """
    state = copy.deepcopy(STATE_2_11)
    state["queue"].update(
        queue_id=queue_id,
        items=2,
        current_index=1,
        active=False,
        is_dynamic=False,
        sources=[],
        repeat_mode=repeat.value,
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


async def _durable(scene: Scenario) -> _Durable:
    """
    Return what the server has on disk: its settings file and the committed queue rows.

    The rows are read through a connection of their own to a copy of the database files, so
    nothing the server has not committed shows; the server keeps the database to itself.

    :param scene: The scenario, whose server runs, boots or is stopped.
    """
    settings = scene._settings_file.read_text()

    def read() -> list[dict[str, Any]]:
        with tempfile.TemporaryDirectory() as folder:
            copy_file = os.path.join(folder, "cache.db")
            for suffix in ("", "-wal"):
                if Path(source := _cache_file(scene) + suffix).exists():
                    shutil.copyfile(source, copy_file + suffix)
            connection = sqlite3.connect(copy_file)
            try:
                connection.row_factory = sqlite3.Row
                rows = connection.execute(
                    f"SELECT * FROM {DB_TABLE_CACHE} WHERE provider = ? ORDER BY key, category",
                    (QUEUES,),
                ).fetchall()
            finally:
                connection.close()
        return [{name: value for name, value in dict(row).items() if name != "id"} for row in rows]

    return _Durable(settings, await asyncio.to_thread(read))


def _assert_rows_have_links(durable: _Durable) -> None:
    """
    Check that every saved queue on disk under a queue id has the link to its player on disk.

    :param durable: What was on disk at one moment.
    """
    links = json.loads(durable.settings).get(CONF_PLAYER_QUEUE_IDS) or {}
    for row in durable.rows:
        if QUEUE_ID_PATTERN.fullmatch(row["key"]):
            assert row["key"] in links.values(), f"rows under {row['key']} without a link"


async def _restart_on(
    scene: Scenario,
    *,
    config: Mapping[str, Any] | None = None,
    raw: Mapping[str, Any] | None = None,
    rows: Mapping[tuple[str, int], Any] | None = None,
) -> None:
    """
    Restart the server on its stored data with the given changes, as another version wrote them.

    :param scene: The running scenario.
    :param config: Nested settings to merge into the settings file; None deletes a key.
    :param raw: Top-level settings to store as they are, None as null.
    :param rows: Data of saved queue rows to write, by key and category; None deletes a row.
    """
    await scene._shutdown()
    if config or raw:
        data = json.loads(scene._settings_file.read_text())
        _merge(data, config or {})
        data.update(copy.deepcopy(dict(raw or {})))
        scene._settings_file.write_text(json.dumps(data))
    if rows:

        def write() -> None:
            # closed before the server starts, which opens the database for itself alone
            with contextlib.closing(sqlite3.connect(_cache_file(scene))) as connection, connection:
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
        # closed before the server starts, which opens the database for itself alone
        with contextlib.closing(sqlite3.connect(_cache_file(scene))) as connection, connection:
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

    async def crash_once() -> None:
        if durable:
            return
        durable.append(await _durable(scene))
        raise _CrashError

    async def move_with_crash(self: CacheController, *args: Any, **kwargs: Any) -> None:
        if boundary == "before the move":
            await crash_once()
        await move(self, *args, **kwargs)
        if boundary == "after the move":
            await crash_once()

    async def write_with_crash(self: DatabaseConnection, query: str, *args: Any) -> Any:
        if boundary == "between the delete and the update" and query.startswith(
            f"UPDATE {DB_TABLE_CACHE} SET key"
        ):
            await crash_once()
        return await execute_write(self, query, *args)

    monkeypatch.setattr(CacheController, "move_entries", move_with_crash)
    monkeypatch.setattr(DatabaseConnection, "execute_write", write_with_crash)


def _fail_settings_saves_with_links(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """
    Make every write of a settings file that holds links between players and queues fail.

    Returns what stops the failures once it is cleared.

    :param monkeypatch: Undoes the failures after the test.
    """
    failing = asyncio.Event()
    failing.set()
    save_to_disk = ConfigController._save_to_disk

    def save_or_fail(self: ConfigController, json_data: str) -> None:
        if failing.is_set() and CONF_PLAYER_QUEUE_IDS in json_data:
            raise OSError("No space left on device")
        save_to_disk(self, json_data)

    monkeypatch.setattr(ConfigController, "_save_to_disk", save_or_fail)
    return failing


def _hold_settings_saves(monkeypatch: pytest.MonkeyPatch) -> _HeldSaves:
    """
    Hold every awaited save of the settings until it is released.

    :param monkeypatch: Undoes the hold after the test.
    """
    held = _HeldSaves()
    async_save = ConfigController.async_save

    async def held_save(self: ConfigController) -> None:
        if not held.released:
            waiting = asyncio.Event()
            held.waiting.append(waiting)
            await waiting.wait()
        await async_save(self)

    monkeypatch.setattr(ConfigController, "async_save", held_save)
    return held


def _hold_first_move(monkeypatch: pytest.MonkeyPatch) -> _HeldMove:
    """
    Hold the first move of saved queue rows until it is released; later moves go on at once.

    :param monkeypatch: Undoes the hold after the test.
    """
    held = _HeldMove()
    move = CacheController.move_entries
    moves = 0

    async def held_move(self: CacheController, *args: Any, **kwargs: Any) -> None:
        nonlocal moves
        moves += 1
        if moves == 1:
            held.waiting = True
            await held.release.wait()
            held.waiting = False
        await move(self, *args, **kwargs)

    monkeypatch.setattr(CacheController, "move_entries", held_move)
    return held


def _derived_queue_id(player_id: str) -> str:
    """Return the queue id that follows from the id of a player without a stored config."""
    return f"mq_{hashlib.sha256(player_id.encode()).hexdigest()[:16]}"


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
