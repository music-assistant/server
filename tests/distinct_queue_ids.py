"""
The ``--distinct-queue-ids`` test mode: the queue of a player gets an id of its own.

Code that goes from a queue to its player or back maps the id through the binding of the queue
controller (``queue_id_for``, ``player_id_for``). The binding returns the id it is given, so a
place that skips it, or maps the wrong way, works and passes every test. In this mode the queue of
player ``X`` has the id ``queueof_X``, and two detectors watch where the ids end up:

- A key shaped like a queue id in the player registry or the player locks of the players
  controller is a queue id used as a player id. The test fails at teardown, with the stack of
  each such key.
- A lookup of a queue by the id of a player whose queue has another id, from code outside
  ``tests/``, is listed in a summary at the end of the run. It needs triage: a few lookups take a
  player id on purpose (``queue_data_or_none``, ``_resolve_queue_id`` and the play action).

The ids differ for a player that the binding finds in the player registry it reaches through
``mass.players``: on a real server, and in a stand-in that holds a players controller with a
registry of its own. A stand-in is not rekeyed, so one that keeps its queue records under the
player id no longer finds them. Any other stand-in keeps the ids equal, because the binding there
knows of no player.

The mode sees a crossing only when a test reaches it with an id that came from the binding. Code
that is tested with a mocked players controller alone, or with ids the test wrote out itself, is
not checked by it.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import itertools
import pathlib
import sys
from asyncio import events
from collections import defaultdict
from collections.abc import Callable, Generator, Iterable, Iterator
from types import FrameType, MethodType
from typing import Any, cast

import pytest

from music_assistant import mass
from music_assistant.controllers import player_queues
from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.players import PlayerController
from music_assistant.controllers.players.constants import PlayerLockPurpose

# every id of a queue starts with it, so a queue id is recognised by its shape alone
QUEUE_ID_PREFIX = "queueof_"

_REPO_ROOT = pathlib.Path(__file__).parents[1]
_TESTS_DIR = f"{_REPO_ROOT / 'tests'}/"
_QUEUES_DIR = f"{pathlib.Path(player_queues.__file__).parent}/"
_PLAYERS_DIR = f"{pathlib.Path(inspect.getfile(PlayerController)).parent}/"
# where the loop runs a task or a callback: the calls before it are those of the task's creator
_LOOP_FILE = events.__file__
# code that only passes a call on, such as a context manager or a task that starts eagerly
_PASS_THROUGH = (
    f"{pathlib.Path(asyncio.__file__).parent}/",
    contextlib.__file__,
    functools.__file__,
    mass.__file__,
)
# deep enough to get from where a task's coroutine is made to the code that asked for it
_COROUTINE_ORIGIN_DEPTH = 16
# answers for any id whether a player has it, so asking it about a queue id is no mistake
_RESOLVE_PLAYER_ID = PlayerController.resolve_player_id.__code__
# taken here, before the mode puts its own check on the class
_HOLDS_PLAYER_LOCK = PlayerController.holds_player_lock
_REGISTRY_HITS = "distinct_queue_ids_registry_hits"
_LOOKUP_HITS = "distinct_queue_ids_lookup_hits"
_TEST_LOOKUPS = "distinct_queue_ids_lookups_by_tests"
# the file, line and function of a call
type _Call = tuple[str, int, str]


def looks_like_queue_id(value: object) -> bool:
    """
    Return whether a value has the shape of a queue id.

    :param value: The value to check, such as a key of a registry.
    """
    return isinstance(value, str) and value.startswith(QUEUE_ID_PREFIX)


def distinct_queue_id_for(self: Any, player_id: str) -> str:
    """
    Return the id of the queue that belongs to a player, which differs from the player's id.

    An id that is not a player, or no longer has a queue, is returned as it is.

    :param self: The queue controller, or a stand-in for it.
    :param player_id: The id of the player.
    """
    if not _has_queue_binding(self, player_id):
        return player_id
    return f"{QUEUE_ID_PREFIX}{player_id}"


def distinct_player_id_for(self: Any, queue_id: str) -> str:  # noqa: ARG001 - a method
    """
    Return the id of the player that a queue belongs to.

    An id that is not a queue is returned as it is.

    :param self: The queue controller, or a stand-in for it.
    :param queue_id: The id of the queue.
    """
    return queue_id.removeprefix(QUEUE_ID_PREFIX)


class QueueIdHits:
    """The hits of both detectors in the running test."""

    def __init__(self) -> None:
        """Start without hits."""
        # (key, the place that used it, the stack)
        self.registry: list[tuple[str, str, str]] = []
        # (key, the lookup, the caller of the queue controller, whether that caller is a test)
        self.lookups: list[tuple[str, str, str, bool]] = []

    def clear(self) -> None:
        """Forget all hits."""
        self.registry.clear()
        self.lookups.clear()


def watch_player_registries(players: Any, hits: QueueIdHits) -> None:
    """
    Record a queue id that reaches the player registry or the player locks of one controller.

    :param players: The players controller.
    :param hits: Where to record the hits.
    """
    on_player_key, on_lock_key = _player_key_watchers(hits)
    players._players = _KeyWatchingDict(players._players, on_player_key)
    players._player_command_locks = _KeyWatchingDict(players._player_command_locks, on_lock_key)
    players.holds_player_lock = MethodType(_lock_owner_check(hits), players)


def watch_queue_lookups(queues: Any, hits: QueueIdHits) -> None:
    """
    Record a lookup of a queue by the id of a player whose queue has another id.

    A lookup made by code under tests/ itself is left out.

    :param queues: The queue controller, or a stand-in with its queue records.
    :param hits: Where to record the hits.
    """

    def on_queue_key(key: object, frame: FrameType) -> None:
        if (
            isinstance(key, str)
            and queues.queue_id_for(key) != key
            and not frame.f_code.co_filename.startswith(_TESTS_DIR)
        ):
            calls = _calls_before(frame)
            lookup = _site(next(calls))
            entry, from_tests = _caller_from_outside(calls, _QUEUES_DIR)
            hits.lookups.append((key, lookup, entry, from_tests))

    queues._queue_data = _KeyWatchingDict(queues._queue_data, on_queue_key)


class DistinctQueueIdsPlugin:
    """Runs the test session with distinct queue ids and both detectors."""

    def __init__(self) -> None:
        """Prepare the mode; it is installed when pytest configures the plugin."""
        self._hits = QueueIdHits()
        self._patches = pytest.MonkeyPatch()
        self._origin_depth = 0
        # (the place that used a queue id as a player id, the test)
        self._registry_hits: list[tuple[str, str]] = []
        # (the lookup by a player id and the server code that asked for it, the test)
        self._lookup_hits: list[tuple[str, str]] = []
        self._lookups_by_tests = 0

    def pytest_configure(self, config: pytest.Config) -> None:
        """Patch the binding, and watch the registries of every controller created from now on."""
        hits = self._hits
        self._origin_depth = sys.get_coroutine_origin_tracking_depth()
        sys.set_coroutine_origin_tracking_depth(max(self._origin_depth, _COROUTINE_ORIGIN_DEPTH))
        self._patches.setattr(PlayerQueuesController, "queue_id_for", distinct_queue_id_for)
        self._patches.setattr(PlayerQueuesController, "player_id_for", distinct_player_id_for)
        # on the class, so a controller that a test builds around its constructor, or whose
        # registry a test replaces, is watched like one of a server
        on_player_key, on_lock_key = _player_key_watchers(hits)
        for name, on_key in (
            ("_players", on_player_key),
            ("_player_command_locks", on_lock_key),
        ):
            self._patches.setattr(
                PlayerController, name, _WatchedRegistry(name, on_key), raising=False
            )
        self._patches.setattr(PlayerController, "holds_player_lock", _lock_owner_check(hits))
        self._patches.setattr(
            PlayerQueuesController,
            "__init__",
            _then(
                PlayerQueuesController.__init__, lambda queues: watch_queue_lookups(queues, hits)
            ),
        )

    def pytest_unconfigure(self, config: pytest.Config) -> None:
        """Restore the binding and the controllers."""
        self._patches.undo()
        sys.set_coroutine_origin_tracking_depth(self._origin_depth)

    @pytest.fixture(autouse=True)
    def distinct_queue_ids_detectors(self, request: pytest.FixtureRequest) -> Generator[None]:
        """Fail the test when a queue id reached a player registry; pass on the lookup hits."""
        self._hits.clear()
        yield
        registry_hits = list(self._hits.registry)
        lookup_hits = list(self._hits.lookups)
        self._hits.clear()
        request.node.user_properties.append(
            (_REGISTRY_HITS, [site for _key, site, _stack in registry_hits])
        )
        request.node.user_properties.append(
            (_LOOKUP_HITS, [hit[1:3] for hit in lookup_hits if not hit[3]])
        )
        tests_own_lookups = sum(1 for hit in lookup_hits if hit[3])
        request.node.user_properties.append((_TEST_LOOKUPS, tests_own_lookups))
        if registry_hits:
            stacks = "\n".join(
                f"queue id {key!r} used as a player id at {site}:\n{stack}"
                for key, site, stack in registry_hits
            )
            pytest.fail(f"a queue id reached the players controller\n{stacks}", pytrace=False)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        """Collect the hits of a test, also from the report of an xdist worker."""
        if report.when != "teardown":
            return
        for name, value in report.user_properties:
            if name == _REGISTRY_HITS:
                sites = cast("list[str]", value)
                self._registry_hits.extend((site, report.nodeid) for site in sites)
            elif name == _LOOKUP_HITS:
                lookups = cast("list[tuple[str, str]]", value)
                self._lookup_hits.extend(
                    (f"{lookup} <- {entry}", report.nodeid) for lookup, entry in lookups
                )
            elif name == _TEST_LOOKUPS:
                self._lookups_by_tests += cast("int", value)

    def pytest_terminal_summary(self, terminalreporter: pytest.TerminalReporter) -> None:
        """List where a queue id was used as a player id, and where a player id found a queue."""
        terminalreporter.section("distinct queue ids")
        terminalreporter.write_line(
            f"queue ids used as a player id: {len(self._registry_hits)} (each fails its test)"
        )
        _write_groups(terminalreporter, self._registry_hits)
        terminalreporter.write_line(
            f"lookups of a queue by a player id: {len(self._lookup_hits)} from server code, "
            f"{self._lookups_by_tests} from a call made by a test"
        )
        _write_groups(terminalreporter, self._lookup_hits)


class _KeyWatchingDict(dict[Any, Any]):
    """A dict that passes every key it is asked for, with the asking frame, to a callback."""

    def __init__(self, items: dict[Any, Any], on_key: Callable[[object, FrameType], None]) -> None:
        """
        Copy the items of a dict.

        :param items: The dict to copy.
        :param on_key: Called with each key the dict is asked for and the frame that asks.
        """
        super().__init__(items)
        self._on_key = on_key

    def __getitem__(self, key: Any) -> Any:
        """Return the value of a key."""
        self._on_key(key, _caller())
        return super().__getitem__(key)

    def __setitem__(self, key: Any, value: Any) -> None:
        """Set the value of a key."""
        self._on_key(key, _caller())
        super().__setitem__(key, value)

    def __delitem__(self, key: Any) -> None:
        """Delete a key."""
        self._on_key(key, _caller())
        super().__delitem__(key)

    def __contains__(self, key: object) -> bool:
        """Return whether the dict has a key."""
        self._on_key(key, _caller())
        return super().__contains__(key)

    def get(self, key: Any, default: Any = None) -> Any:
        """Return the value of a key, or the default."""
        self._on_key(key, _caller())
        return super().get(key, default)

    def pop(self, key: Any, *default: Any) -> Any:
        """Remove a key and return its value, or the default."""
        self._on_key(key, _caller())
        return super().pop(key, *default)

    def setdefault(self, key: Any, default: Any = None) -> Any:
        """Return the value of a key, set to the default when missing."""
        self._on_key(key, _caller())
        return super().setdefault(key, default)


class _WatchedRegistry:
    """A class attribute that watches the keys of the dict each object holds under its name."""

    def __init__(self, name: str, on_key: Callable[[object, FrameType], None]) -> None:
        """
        Watch the dicts held under a name.

        :param name: The name of the attribute.
        :param on_key: Called with each key such a dict is asked for and the frame that asks.
        """
        self._name = name
        self._on_key = on_key

    def __get__(self, holder: Any, owner: type | None = None) -> Any:
        """Return the dict an object holds, or this attribute itself on the class."""
        if holder is None:
            return self
        try:
            return holder.__dict__[self._name]
        except KeyError:
            raise AttributeError(self._name) from None

    def __set__(self, holder: Any, registry: dict[Any, Any]) -> None:
        """Hold a dict, watched; one that a test watches itself is held as it is."""
        if not isinstance(registry, _KeyWatchingDict):
            registry = _KeyWatchingDict(registry, self._on_key)
        holder.__dict__[self._name] = registry


def _player_key_watchers(
    hits: QueueIdHits,
) -> tuple[Callable[[object, FrameType], None], Callable[[object, FrameType], None]]:
    """
    Return what records a queue id among the keys of the player registry, and of the player locks.

    :param hits: Where to record the hits.
    """

    def on_player_key(key: object, frame: FrameType) -> None:
        if looks_like_queue_id(key) and frame.f_code is not _RESOLVE_PLAYER_ID:
            hits.registry.append(_registry_hit(str(key), frame))

    def on_lock_key(key: object, frame: FrameType) -> None:
        if _lock_key_names_a_queue(key):
            hits.registry.append(_registry_hit(str(key), frame))

    return on_player_key, on_lock_key


def _lock_owner_check(hits: QueueIdHits) -> Callable[..., bool]:
    """
    Return a ``holds_player_lock`` that records a queue id it is asked about.

    The locks a task holds are kept per task, so this question never reaches the watched locks.

    :param hits: Where to record the hits.
    """

    def holds_player_lock(self: Any, player_id: str, *args: Any, **kwargs: Any) -> bool:
        if looks_like_queue_id(player_id):
            hits.registry.append(_registry_hit(player_id, sys._getframe(1)))
        return _HOLDS_PLAYER_LOCK(self, player_id, *args, **kwargs)

    return holds_player_lock


def _has_queue_binding(queues: Any, player_id: str) -> bool:
    """
    Return whether a player id has a queue: a registered player, or a removed one whose queue lives.

    The registries are read past the detectors, as the binding's own reads are no lookups.

    :param queues: The queue controller, or a stand-in for it.
    :param player_id: The id to check.
    """
    registry = getattr(getattr(getattr(queues, "mass", None), "players", None), "_players", None)
    queue_data = getattr(queues, "_queue_data", None)
    return (isinstance(registry, dict) and dict.__contains__(registry, player_id)) or (
        isinstance(queue_data, dict)
        and dict.__contains__(queue_data, f"{QUEUE_ID_PREFIX}{player_id}")
    )


def _lock_key_names_a_queue(lock_key: object) -> bool:
    """
    Return whether the key of a player lock names a queue id where the player id belongs.

    :param lock_key: A key of the player locks, ``<purpose>_<player id>``.
    """
    return isinstance(lock_key, str) and any(
        lock_key.startswith(f"{purpose.value}_")
        and looks_like_queue_id(lock_key.removeprefix(f"{purpose.value}_"))
        for purpose in PlayerLockPurpose
    )


def _registry_hit(key: str, frame: FrameType) -> tuple[str, str, str]:
    """
    Describe a queue id found in a players registry: the key, who passed it, and the stack.

    :param key: The key shaped like a queue id.
    :param frame: The frame that used the key.
    """
    calls = list(itertools.islice(_calls_before(frame), 40))
    stack = "".join(f"  {_site(call)}\n" for call in calls)
    return key, _caller_from_outside(calls, _PLAYERS_DIR)[0], stack


def _calls_before(frame: FrameType) -> Iterator[_Call]:
    """
    Yield the calls that led to a frame, innermost first, on to where its task was created.

    :param frame: The frame to start from.
    """
    current: FrameType | None = frame
    while current is not None and current.f_code.co_filename != _LOOP_FILE:
        yield current.f_code.co_filename, current.f_lineno, current.f_code.co_name
        current = current.f_back
    if current is None:
        return
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return
    if task is not None:
        origin: tuple[_Call, ...] = getattr(task.get_coro(), "cr_origin", None) or ()
        # a task made by a callback, such as a timer, goes back to the loop and no further
        yield from itertools.takewhile(lambda call: call[0] != _LOOP_FILE, origin)


def _caller_from_outside(calls: Iterable[_Call], folder: str) -> tuple[str, bool]:
    """
    Return where the code in a folder was called from, and whether that is a test.

    That is the innermost call outside the folder, past the code that only passes calls on.

    :param calls: The calls that led to the code, innermost first.
    :param folder: The folder, with a trailing slash.
    """
    last_call = None
    for call in calls:
        if not call[0].startswith((folder, *_PASS_THROUGH)):
            return _site(call), call[0].startswith(_TESTS_DIR)
        last_call = call
    return (f"not known, after {_site(last_call)}" if last_call else "not known"), False


def _site(call: _Call) -> str:
    """
    Return where a call is, as ``path:line in function`` with a path from the repository.

    :param call: The file, line and function of the call.
    """
    filename, lineno, function = call
    path = pathlib.Path(filename)
    shown = path.relative_to(_REPO_ROOT) if path.is_relative_to(_REPO_ROOT) else path
    return f"{shown}:{lineno} in {function}"


def _caller() -> FrameType:
    """Return the frame of the code that asked a watched dict for a key."""
    # this function, then the dict method, then its caller
    return sys._getframe(2)


def _then(init: Callable[..., None], after: Callable[[Any], None]) -> Callable[..., None]:
    """
    Return an initializer that runs another one, then a function on the new object.

    :param init: The initializer to run first.
    :param after: The function to run on the initialized object.
    """

    def run_then(self: Any, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        after(self)

    return run_then


def _write_groups(
    terminalreporter: pytest.TerminalReporter, hits: Iterable[tuple[str, str]]
) -> None:
    """
    Write one line per place, the place with the most hits first.

    :param terminalreporter: The reporter to write to.
    :param hits: A (place, test id) pair per hit.
    """
    tests_by_place: defaultdict[str, list[str]] = defaultdict(list)
    for place, nodeid in hits:
        tests_by_place[place].append(nodeid)
    for place, nodeids in sorted(tests_by_place.items(), key=lambda item: -len(item[1])):
        terminalreporter.write_line(
            f"  {place}: {len(nodeids)}x in {len(set(nodeids))} test(s), e.g. {nodeids[0]}"
        )
