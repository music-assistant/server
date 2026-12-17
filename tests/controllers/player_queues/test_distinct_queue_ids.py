"""
Tests for the ``--distinct-queue-ids`` test mode itself: its binding and its two detectors.

They run without the option, on stand-ins, so the mode is checked in every run.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from types import MethodType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.players import PlayerController
from music_assistant.mass import MusicAssistant
from tests.common import bare_player_controller
from tests.distinct_queue_ids import (
    QUEUE_ID_PREFIX,
    DistinctQueueIdsPlugin,
    QueueIdHits,
    distinct_player_id_for,
    distinct_queue_id_for,
    looks_like_queue_id,
    watch_player_registries,
    watch_queue_lookups,
)


def _queues(players: Any, queue_data: dict[str, Any] | None = None) -> PlayerQueuesController:
    """
    Return a bare queue controller with the mode's binding, over a players controller.

    :param players: The players controller its mass holds.
    :param queue_data: The queue records it holds, by queue id.
    """
    queues = PlayerQueuesController.__new__(PlayerQueuesController)
    queues.mass = SimpleNamespace(players=players)  # type: ignore[assignment]
    queues._queue_data = queue_data or {}
    queues.queue_id_for = MethodType(distinct_queue_id_for, queues)  # type: ignore[method-assign]
    queues.player_id_for = MethodType(distinct_player_id_for, queues)  # type: ignore[method-assign]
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


def test_the_queue_of_a_player_gets_an_id_of_its_own() -> None:
    """The binding maps a player to a queue id of another shape, and back."""
    queues = _queues(_players("p1"))

    queue_id = queues.queue_id_for("p1")

    assert queue_id == f"{QUEUE_ID_PREFIX}p1"
    assert looks_like_queue_id(queue_id)
    assert not looks_like_queue_id("p1")
    assert queues.player_id_for(queue_id) == "p1"


def test_an_id_that_is_no_player_or_no_queue_comes_back_as_it_is() -> None:
    """Ids the binding does not know pass unchanged, so mapping twice changes nothing."""
    players = _players("p1")
    queues = _queues(players)
    players.mass = SimpleNamespace(player_queues=queues)  # type: ignore[assignment]

    assert queues.queue_id_for("airplay_receiver--source") == "airplay_receiver--source"
    assert queues.player_id_for("p1") == "p1"
    assert queues.queue_id_for(queues.queue_id_for("p1")) == queues.queue_id_for("p1")
    assert players.queue_id_for_source("p1", None) == queues.queue_id_for("p1")
    assert players.queue_id_for_source("p1", "p1") == queues.queue_id_for("p1")
    assert players.queue_id_for_source("p1", "queueof_p2") == "queueof_p2"


def test_a_removed_player_keeps_its_queue_id_while_its_queue_is_there() -> None:
    """The queue of a player that left the registry is still found until it is removed."""
    queue_id = f"{QUEUE_ID_PREFIX}p1"
    queues = _queues(_players(), {queue_id: MagicMock()})

    assert queues.queue_id_for("p1") == queue_id

    queues._queue_data.pop(queue_id)
    assert queues.queue_id_for("p1") == "p1"


def test_a_stand_in_without_a_player_registry_keeps_the_ids_equal() -> None:
    """A mocked queue controller knows of no player, so its binding stays the identity."""
    queues = MagicMock()
    queues.queue_id_for = MethodType(distinct_queue_id_for, queues)

    assert queues.queue_id_for("p1") == "p1"


def test_the_plugin_patches_the_binding_until_it_is_unconfigured() -> None:
    """The mode puts its binding and its detectors on the classes and takes them off again."""
    patched = {
        PlayerQueuesController: ("queue_id_for", "player_id_for", "__init__"),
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
        assert PlayerQueuesController.queue_id_for is distinct_queue_id_for
        assert PlayerQueuesController.player_id_for is distinct_player_id_for
    finally:
        plugin.pytest_unconfigure(MagicMock())

    assert all(
        getattr(owner, name, None) is original for (owner, name), original in originals.items()
    )
    assert sys.get_coroutine_origin_tracking_depth() == depth


def test_the_plugin_watches_a_controller_that_a_test_builds_itself() -> None:
    """A controller that a test builds itself is watched, also once its registry is replaced."""
    plugin = DistinctQueueIdsPlugin()
    queue_id = f"{QUEUE_ID_PREFIX}p1"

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
    queues = _queues(_players("p1"), {f"{QUEUE_ID_PREFIX}p1": queue_data})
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
    queues = _queues(_players("p1"), {f"{QUEUE_ID_PREFIX}p1": MagicMock()})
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
