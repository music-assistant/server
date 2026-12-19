"""
Tests for the ``--distinct-queue-ids`` test mode itself: its switch and its two detectors.

They run without the option, on stand-ins, so the mode is checked in every run.
"""

from __future__ import annotations

import asyncio
import inspect
import sys
import threading
from collections.abc import Generator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.players import PlayerController
from music_assistant.mass import MusicAssistant
from tests.common import (
    bare_player_controller,
    bare_queue_controller,
    bind_queue_id,
    use_queue_id_binding,
)
from tests.distinct_queue_ids import (
    DistinctQueueIdsPlugin,
    QueueIdHits,
    looks_like_queue_id,
    watch_player_registries,
    watch_queue_lookups,
)

# the queue id that _queues gives the queue of player p1
QUEUE_ID = "mq_0123456789abcdef"


def _queues(players: Any, queue_data: dict[str, Any] | None = None) -> PlayerQueuesController:
    """
    Return a bare queue controller over a players controller, where p1 has queue QUEUE_ID.

    :param players: The players controller its mass holds.
    :param queue_data: The queue records it holds, by queue id.
    """
    queues = bare_queue_controller()
    queues.mass = SimpleNamespace(players=players)  # type: ignore[assignment]
    queues._queue_data = queue_data or {}
    queues._bind_queue_id("p1", QUEUE_ID)
    return queues


def _players(*player_ids: str) -> PlayerController:
    """
    Return a bare players controller with the given players registered.

    :param player_ids: The ids of the players.
    """
    players = bare_player_controller()
    for player_id in player_ids:
        players._players[player_id] = MagicMock(player_id=player_id, available=True, enabled=True)
    return players


def _detectors(plugin: DistinctQueueIdsPlugin) -> Generator[None]:
    """
    Return the detectors fixture of a plugin, set up as for a test; the next step tears it down.

    :param plugin: The plugin whose fixture to run.
    """
    request = MagicMock()
    request.node.user_properties = []
    fixture = inspect.unwrap(DistinctQueueIdsPlugin.distinct_queue_ids_detectors)
    detectors: Generator[None] = fixture(plugin, request)
    next(detectors)
    return detectors


@pytest.mark.parametrize(
    ("value", "is_queue_id"),
    [
        (QUEUE_ID, True),
        ("p1", False),
        ("mq_p1", False),
        ("mq_0123456789ABCDEF", False),
        ("mq_0123456789abcdef0", False),
        ("playback_mq_0123456789abcdef", False),
        (None, False),
    ],
)
def test_a_queue_id_is_known_by_its_shape(value: object, is_queue_id: bool) -> None:
    """Only the prefix and 16 lowercase hex characters, and nothing around them, is a queue id."""
    assert looks_like_queue_id(value) is is_queue_id


def test_an_id_that_is_no_player_or_no_queue_comes_back_as_it_is() -> None:
    """Ids the binding does not know pass unchanged, so mapping twice changes nothing."""
    players = _players("p1")
    queues = _queues(players)
    players.mass = SimpleNamespace(player_queues=queues)  # type: ignore[assignment]

    assert queues.queue_id_for("airplay_receiver--source") == "airplay_receiver--source"
    assert queues.player_id_for("p1") == "p1"
    assert queues.queue_id_for(queues.queue_id_for("p1")) == queues.queue_id_for("p1")
    assert players.queue_id_for_source("p1", None) == QUEUE_ID
    assert players.queue_id_for_source("p1", "p1") == QUEUE_ID
    assert players.queue_id_for_source("p1", "mq_fedcba9876543210") == "mq_fedcba9876543210"


def test_a_hand_built_queue_gets_an_id_of_its_own_in_the_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """bind_queue_id gives a stand-in's player a new queue id while the switch is on, else none."""
    monkeypatch.setattr(PlayerQueuesController, "_mint_queue_ids", False)
    queues = MagicMock()
    use_queue_id_binding(queues)
    assert bind_queue_id(queues, "p1") == "p1"
    assert queues.queue_id_for("p1") == "p1"

    monkeypatch.setattr(PlayerQueuesController, "_mint_queue_ids", True)
    queues = MagicMock()
    use_queue_id_binding(queues)
    queue_id = bind_queue_id(queues, "p1")

    assert looks_like_queue_id(queue_id)
    assert queues.queue_id_for("p1") == queue_id
    assert queues.player_id_for(queue_id) == "p1"
    assert bind_queue_id(queues, "p1") == queue_id


def test_the_plugin_turns_the_switch_on_until_it_is_unconfigured() -> None:
    """The mode turns the switch on and puts its detectors on the classes, and takes all off."""
    patched = {
        PlayerQueuesController: ("_mint_queue_ids", "__init__"),
        PlayerController: ("holds_player_lock", "_players", "_player_command_locks"),
    }
    originals = {
        (owner, name): getattr(owner, name, None)
        for owner, names in patched.items()
        for name in names
    }
    depth = sys.get_coroutine_origin_tracking_depth()
    plugin = DistinctQueueIdsPlugin()

    plugin.pytest_configure(MagicMock())
    try:
        assert PlayerQueuesController._mint_queue_ids is True
    finally:
        plugin.pytest_unconfigure(MagicMock())

    assert all(
        getattr(owner, name, None) is original for (owner, name), original in originals.items()
    )
    assert sys.get_coroutine_origin_tracking_depth() == depth


def test_the_plugin_watches_a_controller_that_a_test_builds_itself() -> None:
    """A controller that a test builds itself is watched, also once its registry is replaced."""
    plugin = DistinctQueueIdsPlugin()
    queue_id = QUEUE_ID

    plugin.pytest_configure(MagicMock())
    try:
        players = _players("p1")
        assert players.get_player(queue_id) is None
        players._players = {"p1": MagicMock()}
        assert players.get_player(queue_id) is None
        players._player_command_locks = {}
        assert not players.is_player_locked(queue_id)
        hits = [key for key, _site, _stack in plugin._hits.registry]
    finally:
        plugin.pytest_unconfigure(MagicMock())

    assert hits == [queue_id, queue_id, f"playback_{queue_id}"]


def test_a_queue_id_looked_up_as_a_player_is_a_hit() -> None:
    """Detector 1 catches a queue id that skipped the binding on its way to get_player."""
    players = _players("p1")
    queues = _queues(players)
    hits = QueueIdHits()
    watch_player_registries(players, hits)
    queue_id = queues.queue_id_for("p1")

    assert players.get_player(queues.player_id_for(queue_id)) is not None
    assert players.resolve_player_id(queue_id) == queue_id
    assert hits.registry == []

    assert players.get_player(queue_id) is None
    assert [key for key, _site, _stack in hits.registry] == [queue_id]
    assert "test_a_queue_id_looked_up_as_a_player_is_a_hit" in hits.registry[0][1]


async def test_a_queue_id_used_for_a_player_lock_is_a_hit() -> None:
    """Detector 1 catches a queue id that skipped the binding on its way to a player lock."""
    players = _players("p1")
    queues = _queues(players)
    hits = QueueIdHits()
    watch_player_registries(players, hits)
    queue_id = queues.queue_id_for("p1")

    async with players.get_player_lock(queues.player_id_for(queue_id)):
        pass
    assert hits.registry == []

    async with players.get_player_lock(queue_id):
        pass
    assert [key for key, _site, _stack in hits.registry] == [f"playback_{queue_id}"]


async def test_a_queue_id_asked_for_a_held_lock_is_a_hit() -> None:
    """Detector 1 catches a queue id in the question whether the running task holds a lock."""
    players = _players("p1")
    queues = _queues(players)
    hits = QueueIdHits()
    watch_player_registries(players, hits)
    queue_id = queues.queue_id_for("p1")

    async with players.get_player_lock("p1"):
        assert players.holds_player_lock(queues.player_id_for(queue_id))
        assert hits.registry == []

        assert not players.holds_player_lock(queue_id)

    [(key, site, _stack)] = hits.registry
    assert key == queue_id
    assert "test_a_queue_id_asked_for_a_held_lock_is_a_hit" in site


def test_a_queue_looked_up_by_its_player_id_is_a_hit() -> None:
    """Detector 2 lists a lookup by player id, and who made it, but not one by queue id."""
    queue_data = MagicMock()
    queues = _queues(_players("p1"), {QUEUE_ID: queue_data})
    hits = QueueIdHits()
    watch_queue_lookups(queues, hits)

    assert queues.get(queues.queue_id_for("p1")) is queue_data.queue
    assert queues._queue_data.get("p1") is None
    assert hits.lookups == []

    # found all the same: queue_data_or_none accepts a player id on purpose
    assert queues.get("p1") is queue_data.queue

    [(key, lookup, entry, from_tests)] = hits.lookups
    assert (key, from_tests) == ("p1", True)
    assert lookup.endswith("in queue_data_or_none")
    assert entry.endswith("in test_a_queue_looked_up_by_its_player_id_is_a_hit")


async def test_a_lookup_in_a_task_is_traced_to_where_the_task_was_made() -> None:
    """Detector 2 follows a task to the code that made it; a timer or a callback has none."""
    queues = _queues(_players("p1"), {QUEUE_ID: MagicMock()})
    added = asyncio.Event()
    queues.mass.music = MagicMock(
        playlists=MagicMock(add_playlist_tracks=AsyncMock(side_effect=lambda *_: added.set()))
    )
    queues._playlist_uris = MagicMock(return_value=[])  # type: ignore[method-assign]
    server = MusicAssistant.__new__(MusicAssistant)
    server.loop = asyncio.get_running_loop()
    server.loop_thread_id = threading.get_ident()
    server._tracked_tasks = {}
    server._tracked_timers = {}
    hits = QueueIdHits()
    watch_queue_lookups(queues, hits)
    depth = sys.get_coroutine_origin_tracking_depth()
    sys.set_coroutine_origin_tracking_depth(16)
    try:
        await asyncio.create_task(queues.add_to_playlist("p1", 1))
        added.clear()
        server.call_later(0, queues.add_to_playlist, "p1", 1)
        await asyncio.wait_for(added.wait(), 1)
    finally:
        sys.set_coroutine_origin_tracking_depth(depth)
    asyncio.get_running_loop().call_soon(queues.get, "p1")
    await asyncio.sleep(0)

    [
        (_, _, task_entry, task_from_tests),
        (_, _, timer_entry, timer_from_tests),
        (_, _, callback_entry, callback_from_tests),
    ] = hits.lookups
    assert task_from_tests
    assert task_entry.endswith("in test_a_lookup_in_a_task_is_traced_to_where_the_task_was_made")
    assert not timer_from_tests
    assert timer_entry.startswith("not known")
    assert not callback_from_tests
    assert callback_entry.startswith("not known")


def test_a_lookup_by_a_player_id_for_server_code_fails_the_test() -> None:
    """Detector 2 fails the test at teardown, naming the id, the lookup and the code that asked."""
    players = _players("p1")
    queues = _queues(players, {QUEUE_ID: MagicMock()})
    players.mass = SimpleNamespace(player_queues=queues)  # type: ignore[assignment]
    plugin = DistinctQueueIdsPlugin()
    watch_queue_lookups(queues, plugin._hits)
    detectors = _detectors(plugin)
    # the active source names a queue, here by the id of its player instead
    listener = MagicMock(player_id="p2", synced_to=None, active_group=None, active_source="p1")

    assert players.get_active_queue(listener) is not None

    with pytest.raises(pytest.fail.Exception) as failure:
        next(detectors, None)
    [header, lookup] = str(failure.value).splitlines()
    assert header == "server code looked up a queue by a player id"
    assert lookup.startswith("player id 'p1' used for a queue lookup at ")
    assert "in queue_data_or_none, asked by music_assistant/controllers/players/" in lookup
    assert lookup.endswith("in get_active_queue")


def test_a_lookup_by_a_player_id_for_a_test_does_not_fail_it() -> None:
    """Detector 2 only counts a lookup by a player id for a call made by a test."""
    plugin = DistinctQueueIdsPlugin()
    queues = _queues(_players("p1"), {QUEUE_ID: MagicMock()})
    watch_queue_lookups(queues, plugin._hits)
    detectors = _detectors(plugin)

    queues.get("p1")
    assert [from_tests for *_, from_tests in plugin._hits.lookups] == [True]

    assert next(detectors, None) is None


def test_a_test_without_a_hit_passes() -> None:
    """The detectors fail no test in which no id crossed without the binding."""
    plugin = DistinctQueueIdsPlugin()
    players = _players("p1")
    queues = _queues(players, {QUEUE_ID: MagicMock()})
    watch_player_registries(players, plugin._hits)
    watch_queue_lookups(queues, plugin._hits)
    detectors = _detectors(plugin)

    assert players.get_player(queues.player_id_for(QUEUE_ID)) is not None
    assert queues.get(queues.queue_id_for("p1")) is not None

    assert next(detectors, None) is None
