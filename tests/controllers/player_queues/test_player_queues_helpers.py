"""Tests for the player queues controller helpers."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import TYPE_CHECKING, Any, Self, cast

import pytest
from music_assistant_models.enums import ImageType, MediaType, PlaybackState, PlayerType
from music_assistant_models.errors import PlayerUnavailableError
from music_assistant_models.media_items import (
    Album,
    Artist,
    ItemMapping,
    MediaItemImage,
    MediaItemMetadata,
    Playlist,
    Radio,
    Track,
)
from music_assistant_models.media_items.provider_mapping import ProviderMapping
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem, QueueItemOrigin
from music_assistant_models.unique_list import UniqueList

from music_assistant.constants import ATTR_PLAY_ACTION_IN_PROGRESS
from music_assistant.controllers.player_queues.controller import PlayerQueuesController
from music_assistant.controllers.player_queues.helpers import (
    build_queue_item,
    find_dynamic_source,
    get_current_playback_speed,
    handle_play_action,
    has_dynamic_source,
    is_dynamic_source,
    is_finite_radio,
    space_by_artist,
)
from music_assistant.controllers.player_queues.state import PlayAction, PlayerQueueData
from music_assistant.controllers.players.constants import SwitchedOffAction
from tests.common import UnlinkedQueueIds, use_queue_id_binding

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterator

    from music_assistant_models.media_items import MediaItemType


_PROVIDER_MAPPINGS = {
    ProviderMapping(item_id="x", provider_domain="test", provider_instance="test")
}


def _playlist(*, is_dynamic: bool, name: str = "PL") -> Playlist:
    return Playlist(
        item_id=name.lower(),
        provider="test",
        name=name,
        provider_mappings=_PROVIDER_MAPPINGS,
        is_dynamic=is_dynamic,
    )


def _radio(*, is_dynamic: bool, is_endless: bool = True, name: str = "R") -> Radio:
    return Radio(
        item_id=name.lower(),
        provider="test",
        name=name,
        provider_mappings=_PROVIDER_MAPPINGS,
        is_dynamic=is_dynamic,
        is_endless=is_endless,
    )


def _track(name: str) -> Track:
    return Track(
        item_id=name.lower(),
        provider="test",
        name=name,
        duration=100,
        artists=UniqueList(),
        provider_mappings=_PROVIDER_MAPPINGS,
    )


def _queue_item(name: str, *, item_id: str | None = None, **extra_attributes: Any) -> QueueItem:
    return QueueItem(
        queue_id="q1",
        queue_item_id=item_id or name.lower(),
        name=name,
        duration=100,
        extra_attributes=extra_attributes,
    )


def _queue() -> PlayerQueue:
    return PlayerQueue(queue_id="q1", active=True, display_name="Q1", available=True, items=0)


def _queue_data(
    *,
    source_items: list[MediaItemType] | None = None,
    enqueued_media_items: list[MediaItemType] | None = None,
) -> PlayerQueueData:
    queue_data = PlayerQueueData(queue=_queue())
    queue_data.source_items = source_items or []
    queue_data.enqueued_media_items = enqueued_media_items or []
    return queue_data


class TestHasDynamicSource:
    """Tests for has_dynamic_source."""

    def test_single_dynamic_playlist(self) -> None:
        """A single dynamic playlist puts the queue in dynamic mode."""
        assert has_dynamic_source([_playlist(is_dynamic=True)]) is True

    def test_single_non_dynamic_playlist(self) -> None:
        """A single non-dynamic playlist is not a dynamic source."""
        assert has_dynamic_source([_playlist(is_dynamic=False)]) is False

    def test_empty_source(self) -> None:
        """An empty source list is not dynamic."""
        assert has_dynamic_source([]) is False

    def test_multiple_dynamic_playlists(self) -> None:
        """Any dynamic playlist among the sources puts the queue in dynamic mode."""
        source: list[MediaItemType] = [
            _playlist(is_dynamic=True, name="A"),
            _playlist(is_dynamic=True, name="B"),
        ]
        assert has_dynamic_source(source) is True

    def test_dynamic_playlist_mixed_with_finite_source(self) -> None:
        """A dynamic playlist mixed with a finite source still counts as dynamic."""
        source: list[MediaItemType] = [_track("Song"), _playlist(is_dynamic=True)]
        assert has_dynamic_source(source) is True

    def test_non_playlist_item(self) -> None:
        """A non-playlist media item is not a dynamic source."""
        assert has_dynamic_source([_track("Song")]) is False


class TestIsDynamicSource:
    """Tests for is_dynamic_source."""

    def test_dynamic_playlist(self) -> None:
        """A dynamic playlist supplies its own on-demand feed."""
        assert is_dynamic_source(_playlist(is_dynamic=True)) is True

    def test_non_dynamic_playlist(self) -> None:
        """A non-dynamic playlist is not a dynamic source."""
        assert is_dynamic_source(_playlist(is_dynamic=False)) is False

    def test_dynamic_radio(self) -> None:
        """A dynamic radio station supplies its own on-demand feed."""
        assert is_dynamic_source(_radio(is_dynamic=True)) is True

    def test_non_dynamic_radio(self) -> None:
        """A non-dynamic (live-stream) radio is not a dynamic source."""
        assert is_dynamic_source(_radio(is_dynamic=False)) is False

    def test_finite_radio(self) -> None:
        """A finite radio station (e.g. an AI Radio show) does not feed the pool."""
        assert is_dynamic_source(_radio(is_dynamic=False, is_endless=False)) is False

    def test_stream_radio(self) -> None:
        """A live-stream radio does not feed the pool."""
        assert is_dynamic_source(_radio(is_dynamic=False, is_endless=True)) is False

    def test_track(self) -> None:
        """A track is never a dynamic source."""
        assert is_dynamic_source(_track("Song")) is False


class TestIsFiniteRadio:
    """Tests for is_finite_radio."""

    def test_finite_radio(self) -> None:
        """A non-dynamic, non-endless station is a fixed tracklist."""
        assert is_finite_radio(_radio(is_dynamic=False, is_endless=False)) is True

    def test_stream_radio(self) -> None:
        """A live stream never ends, so it is not finite."""
        assert is_finite_radio(_radio(is_dynamic=False, is_endless=True)) is False

    def test_dynamic_radio(self) -> None:
        """A dynamic station (endless or finite) is fed on demand, not played as a tracklist."""
        assert is_finite_radio(_radio(is_dynamic=True, is_endless=True)) is False
        assert is_finite_radio(_radio(is_dynamic=True, is_endless=False)) is False

    def test_non_radio(self) -> None:
        """Only radio stations can be finite radios."""
        assert is_finite_radio(_track("Song")) is False
        assert is_finite_radio(_playlist(is_dynamic=False)) is False


class TestFindDynamicSource:
    """Tests for find_dynamic_source."""

    def test_dynamic_radio_source(self) -> None:
        """A dynamic radio station is found, so an idle queue can refill from it."""
        station = _radio(is_dynamic=True)
        queue_data = _queue_data(source_items=[station])
        assert find_dynamic_source(queue_data) is station

    def test_dynamic_playlist_source(self) -> None:
        """A dynamic playlist is found the same way."""
        playlist = _playlist(is_dynamic=True)
        queue_data = _queue_data(source_items=[playlist])
        assert find_dynamic_source(queue_data) is playlist

    def test_prefers_the_last_added_source(self) -> None:
        """The most recently added dynamic source wins."""
        first = _playlist(is_dynamic=True, name="A")
        last = _radio(is_dynamic=True, name="B")
        queue_data = _queue_data(source_items=[first, _track("Song"), last])
        assert find_dynamic_source(queue_data) is last

    def test_falls_back_to_enqueued_items(self) -> None:
        """A queue without dynamic sources falls back to what was enqueued on it."""
        station = _radio(is_dynamic=True)
        queue_data = _queue_data(source_items=[_track("Song")], enqueued_media_items=[station])
        assert find_dynamic_source(queue_data) is station

    def test_no_dynamic_source(self) -> None:
        """A queue of finite items has nothing to refill from."""
        queue_data = _queue_data(
            source_items=[_playlist(is_dynamic=False)], enqueued_media_items=[_track("Song")]
        )
        assert find_dynamic_source(queue_data) is None


class TestGetCurrentPlaybackSpeed:
    """Tests for get_current_playback_speed."""

    def test_no_current_item(self) -> None:
        """Defaults to 1.0 when the queue has no current item."""
        assert get_current_playback_speed(_queue()) == 1.0

    def test_speed_from_extra_attributes(self) -> None:
        """Reads the playback_speed from the current item's extra attributes."""
        queue = _queue()
        queue.current_item = _queue_item("Song", playback_speed=1.5)
        assert get_current_playback_speed(queue) == 1.5

    def test_unset_speed_defaults_to_one(self) -> None:
        """Defaults to 1.0 when the current item has no playback_speed set."""
        queue = _queue()
        queue.current_item = _queue_item("Song")
        assert get_current_playback_speed(queue) == 1.0

    def test_zero_speed_falls_back_to_one(self) -> None:
        """A falsy playback_speed falls back to 1.0."""
        queue = _queue()
        queue.current_item = _queue_item("Song", playback_speed=0)
        assert get_current_playback_speed(queue) == 1.0


class _FakeLock:
    """No-op re-entrant async context manager standing in for the player lock."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


class _FakePlayer:
    def __init__(self, player_id: str) -> None:
        self.player_id = player_id
        self.name = player_id
        self.offline_by_power_control = False
        self.type = PlayerType.PLAYER
        # for a group player: its members that are switched off at their power control
        self.switched_off_members: list[str] = []


class _FakePlayers:
    def __init__(self, player_ids: set[str]) -> None:
        self._players = {player_id: _FakePlayer(player_id) for player_id in player_ids}
        self.translation_owner = "core.players"
        self.locks_held = 0
        # the player of every lock that was asked for
        self.locked: list[str] = []
        # (player_id, whether a lock was held) for every power on
        self.powered_on: list[tuple[str, bool]] = []
        # runs while a power on waits for the player (or the members of the group) to start up
        self.during_wait: Callable[[str], Awaitable[None]] | None = None
        # runs while a command waits for the lock of a player
        self.during_lock_wait: Callable[[str], Awaitable[None]] | None = None

    @contextlib.asynccontextmanager
    async def get_group_and_player_lock(self, player_id: str) -> AsyncIterator[None]:
        self.locked.append(player_id)
        if self.during_lock_wait is not None:
            await self.during_lock_wait(player_id)
        self.locks_held += 1
        try:
            yield
        finally:
            self.locks_held -= 1

    def resolve_player_id(self, player_id: str) -> str:
        return player_id

    async def _power_on_switched_off_player(self, player_id: str) -> _FakePlayer:
        self.powered_on.append((player_id, self.locks_held > 0))
        if self.during_wait is not None:
            await self.during_wait(player_id)
        player = self._players[player_id]
        player.offline_by_power_control = False
        return player

    def _resolve_play_media_target(self, player: _FakePlayer) -> _FakePlayer:
        return player

    def _members_to_power_on(self, owner: _FakePlayer) -> list[str]:
        return owner.switched_off_members

    async def _power_on_members(self, owner: _FakePlayer) -> set[str]:
        self.powered_on.append((owner.player_id, self.locks_held > 0))
        if self.during_wait is not None:
            await self.during_wait(owner.player_id)
        return set()

    def get_player(self, player_id: str) -> _FakePlayer | None:
        return self._players.get(player_id)


class _FakeMass:
    def __init__(self, player_ids: set[str]) -> None:
        self.players = _FakePlayers(player_ids)


class _FakeQueue:
    def __init__(self, state: PlaybackState = PlaybackState.IDLE) -> None:
        self.extra_attributes: dict[str, Any] = {}
        self.state = state
        self.active = True


class _FakeController(UnlinkedQueueIds):
    """Minimal stand-in exposing only what handle_play_action touches."""

    def __init__(self, queues: dict[str, _FakeQueue], with_players: bool = True) -> None:
        self.mass = _FakeMass(set(queues) if with_players else set())
        self._queue_data = {
            queue_id: PlayerQueueData(queue=cast("PlayerQueue", queue))
            for queue_id, queue in queues.items()
        }
        self._play_actions: dict[asyncio.Task[Any] | None, PlayAction] = {}
        self.calls: list[str] = []
        # the queues whose pending step was dropped
        self.dropped: list[str] = []

    def signal_update(self, queue_id: str, items_changed: bool = False) -> None:
        self.calls.append(f"signal:{queue_id}")

    def on_player_update(
        self, player: _FakePlayer, changed_values: dict[str, tuple[Any, Any]]
    ) -> None:
        self.calls.append(f"refresh:{player.player_id}")

    @contextlib.contextmanager
    def _in_place_of_step(self, queue_id: str) -> Iterator[None]:
        self.dropped.append(queue_id)
        yield

    _as_play_action = PlayerQueuesController._as_play_action
    _show_play_action = PlayerQueuesController._show_play_action


def _flag_value(ctrl: PlayerQueuesController, queue_id: str) -> bool:
    """Return the current in-progress flag for a queue (False if unknown)."""
    data = ctrl._queue_data.get(queue_id)
    if data is None:
        return False
    return bool(data.queue.extra_attributes.get(ATTR_PLAY_ACTION_IN_PROGRESS, False))


@handle_play_action
async def _flag_during(self: PlayerQueuesController, queue_id: str, sink: list[bool]) -> str:
    """Record the in-progress flag while running."""
    sink.append(_flag_value(self, queue_id))
    return "done"


@handle_play_action
async def _nested(self: PlayerQueuesController, queue_id: str, sink: list[bool]) -> str:
    """Invoke a nested decorated action on the same queue."""
    await _flag_during(self, queue_id, sink)
    sink.append(_flag_value(self, queue_id))
    return "outer"


@handle_play_action
async def _boom(self: PlayerQueuesController, queue_id: str) -> str:  # noqa: ARG001
    """Raise to exercise the cleanup path."""
    raise RuntimeError("boom")


@handle_play_action(switched_off=SwitchedOffAction.POWER_ON)
async def _start_playback(self: PlayerQueuesController, queue_id: str) -> str:  # noqa: ARG001
    """Stand in for an action that starts playback."""
    return "playing"


@handle_play_action(switched_off=SwitchedOffAction.POWER_ON)
async def _record_while_playing(
    self: PlayerQueuesController, queue_id: str, sink: list[tuple[bool, int]]
) -> str:
    """Stand in for an action that starts playback, recording the flag and refcount of its queue."""
    sink.append((_flag_value(self, queue_id), self._queue_data[queue_id].play_action_refcount))
    return "playing"


@handle_play_action(switched_off=SwitchedOffAction.POWER_ON)
async def _record_queue(
    self: PlayerQueuesController, queue_id: str, sink: list[tuple[str, dict[str, bool]]]
) -> None:
    """Stand in for an action that starts playback, recording its queue and where it shows."""
    sink.append((queue_id, {other: _flag_value(self, other) for other in self._queue_data}))


@handle_play_action(starts_unless_playing=True)
async def _seek(self: PlayerQueuesController, queue_id: str) -> str:  # noqa: ARG001
    """Stand in for an action that makes a queue that does not play start playing."""
    return "seeked"


@handle_play_action(switched_off=SwitchedOffAction.IGNORE)
async def _ignored(self: PlayerQueuesController, queue_id: str) -> str:  # noqa: ARG001
    """Stand in for an action with nothing to do on a switched off player."""
    return "ran"


@handle_play_action(switched_off=SwitchedOffAction.RUN)
async def _run_as_is(self: PlayerQueuesController, queue_id: str) -> str:  # noqa: ARG001
    """Stand in for an action that handles a switched off player itself."""
    return "ran"


def _switched_off(ctrl: _FakeController, queue_id: str) -> _FakePlayers:
    """Switch the player of the given queue off at its power control."""
    players = ctrl.mass.players
    players._players[queue_id].offline_by_power_control = True
    return players


class TestHandlePlayAction:
    """Tests for the handle_play_action decorator."""

    async def test_runs_without_known_queue(self) -> None:
        """When the queue is unknown the action still runs and nothing is signalled."""
        ctrl = _FakeController({})
        sink: list[bool] = []
        assert await _flag_during(cast("PlayerQueuesController", ctrl), "missing", sink) == "done"
        assert sink == [False]
        assert ctrl.calls == []

    async def test_sets_and_clears_flag(self) -> None:
        """The in-progress flag is set during the action and cleared afterwards."""
        queue = _FakeQueue()
        ctrl = _FakeController({"q1": queue})
        sink: list[bool] = []
        assert await _flag_during(cast("PlayerQueuesController", ctrl), "q1", sink) == "done"
        assert sink == [True]
        assert queue.extra_attributes[ATTR_PLAY_ACTION_IN_PROGRESS] is False
        # signalled once on entry and once on exit, with the queue recalculated
        # from the player in between so the exit signal carries the result
        assert ctrl.calls == ["signal:q1", "refresh:q1", "signal:q1"]
        assert ctrl._queue_data["q1"].play_action_refcount == 0

    async def test_clears_flag_without_player(self) -> None:
        """A queue without a registered player still clears and signals."""
        queue = _FakeQueue()
        ctrl = _FakeController({"q1": queue}, with_players=False)
        sink: list[bool] = []
        assert await _flag_during(cast("PlayerQueuesController", ctrl), "q1", sink) == "done"
        assert queue.extra_attributes[ATTR_PLAY_ACTION_IN_PROGRESS] is False
        assert ctrl.calls == ["signal:q1", "signal:q1"]

    async def test_nested_actions_refcount(self) -> None:
        """Nested actions keep the flag set until the outermost one finishes."""
        queue = _FakeQueue()
        ctrl = _FakeController({"q1": queue})
        sink: list[bool] = []
        assert await _nested(cast("PlayerQueuesController", ctrl), "q1", sink) == "outer"
        # flag stayed True through the inner action and after it returned
        assert sink == [True, True]
        assert queue.extra_attributes[ATTR_PLAY_ACTION_IN_PROGRESS] is False
        # only the outermost entry/exit signal an update (inner sees it already in progress)
        assert ctrl.calls == ["signal:q1", "refresh:q1", "signal:q1"]
        assert ctrl._queue_data["q1"].play_action_refcount == 0

    async def test_flag_cleared_on_exception(self) -> None:
        """The flag is cleared even when the action raises."""
        queue = _FakeQueue()
        ctrl = _FakeController({"q1": queue})
        with pytest.raises(RuntimeError, match="boom"):
            await _boom(cast("PlayerQueuesController", ctrl), "q1")
        assert queue.extra_attributes[ATTR_PLAY_ACTION_IN_PROGRESS] is False
        assert ctrl._queue_data["q1"].play_action_refcount == 0

    async def test_a_switched_off_player_is_refused_by_default(self) -> None:
        """An action on a switched off player is refused before it takes any lock."""
        ctrl = _FakeController({"q1": _FakeQueue()})
        _switched_off(ctrl, "q1")
        sink: list[bool] = []

        with pytest.raises(PlayerUnavailableError, match="switched off") as error:
            await _flag_during(cast("PlayerQueuesController", ctrl), "q1", sink)

        assert error.value.translation_key == "player_switched_off"
        assert error.value.translation_owner == "core.players"
        assert error.value.translation_args == ["q1"]
        assert sink == []
        assert ctrl.calls == []

    async def test_a_switched_off_player_is_powered_on_before_the_locks(self) -> None:
        """An action that starts playback powers the player on before it takes the locks."""
        ctrl = _FakeController({"q1": _FakeQueue()})
        players = _switched_off(ctrl, "q1")

        assert await _start_playback(cast("PlayerQueuesController", ctrl), "q1") == "playing"

        assert players.powered_on == [("q1", False)]

    async def test_a_start_or_a_seek_drops_a_pending_step_when_it_arrives(self) -> None:
        """An action that starts playback or seeks drops a pending step, another one does not."""
        ctrl = _FakeController({"q1": _FakeQueue()})
        host = cast("PlayerQueuesController", ctrl)
        _switched_off(ctrl, "q1")

        assert await _ignored(host, "q1") is None
        assert await _run_as_is(host, "q1") == "ran"
        with pytest.raises(PlayerUnavailableError, match="switched off"):
            await _flag_during(host, "q1", [])
        assert ctrl.dropped == []

        with pytest.raises(PlayerUnavailableError, match="switched off"):
            await _seek(host, "q1")
        assert ctrl.dropped == ["q1"]
        assert await _start_playback(host, "q1") == "playing"
        assert ctrl.dropped == ["q1", "q1"]

    @pytest.mark.parametrize("wait", ["starts up", "fails"])
    async def test_a_queue_registered_anew_during_the_power_on_is_flagged(self, wait: str) -> None:
        """
        An action that waited for the power on flags the queue record that exists by then.

        The record the queue had when the wait began showed the start meanwhile: it is
        cleared without an update, as it is no longer published.

        :param wait: How the wait for the player ends.
        """
        stale_queue, new_queue = _FakeQueue(), _FakeQueue()
        ctrl = _FakeController({"q1": stale_queue})
        players = _switched_off(ctrl, "q1")

        async def _register_anew(player_id: str) -> None:
            ctrl._queue_data[player_id] = PlayerQueueData(queue=cast("PlayerQueue", new_queue))
            if wait == "fails":
                raise PlayerUnavailableError("Player q1 could not be reached")

        players.during_wait = _register_anew
        sink: list[tuple[bool, int]] = []

        if wait == "fails":
            with pytest.raises(PlayerUnavailableError):
                await _record_while_playing(cast("PlayerQueuesController", ctrl), "q1", sink)
            assert sink == []
            assert ctrl.calls == ["signal:q1"], (
                "the record that is no longer published is signalled"
            )
        else:
            result = await _record_while_playing(cast("PlayerQueuesController", ctrl), "q1", sink)
            assert result == "playing"
            assert sink == [(True, 1)], "the queue registered anew does not show the action"
            assert new_queue.extra_attributes[ATTR_PLAY_ACTION_IN_PROGRESS] is False
            assert ctrl._queue_data["q1"].play_action_refcount == 0
            # on for the record the wait began with, on for the new one, cleared on the new one
            assert ctrl.calls == ["signal:q1", "signal:q1", "refresh:q1", "signal:q1"], (
                f"the queue updates are not those of the record that is published: {ctrl.calls}"
            )
        assert stale_queue.extra_attributes[ATTR_PLAY_ACTION_IN_PROGRESS] is False, (
            "the flag is left behind on the queue record that was replaced"
        )

    @pytest.mark.parametrize("state", [PlaybackState.IDLE, PlaybackState.PAUSED])
    async def test_a_queue_that_does_not_play_shows_the_start_while_its_player_starts_up(
        self, state: PlaybackState
    ) -> None:
        """
        A start on a queue that does not play shows from the start of the wait for its player.

        :param state: What the queue does when the start arrives.
        """
        queue = _FakeQueue(state)
        ctrl = _FakeController({"q1": queue})
        players = _switched_off(ctrl, "q1")
        during_wait: list[tuple[bool, list[str]]] = []

        async def _record(_player_id: str) -> None:
            during_wait.append(
                (_flag_value(cast("PlayerQueuesController", ctrl), "q1"), list(ctrl.calls))
            )

        players.during_wait = _record
        sink: list[tuple[bool, int]] = []

        await _record_while_playing(cast("PlayerQueuesController", ctrl), "q1", sink)

        assert during_wait == [(True, ["signal:q1"])], (
            f"the {state.value} queue does not show the start while its player starts up"
        )
        assert sink == [(True, 1)]
        assert queue.extra_attributes[ATTR_PLAY_ACTION_IN_PROGRESS] is False
        assert ctrl._queue_data["q1"].play_action_refcount == 0
        # one update when the flag goes on, one when it is cleared
        assert ctrl.calls == ["signal:q1", "refresh:q1", "signal:q1"]

    @pytest.mark.parametrize("state", [PlaybackState.IDLE, PlaybackState.PLAYING])
    async def test_a_group_shows_the_start_while_it_waits_for_a_member_unless_it_plays(
        self, state: PlaybackState
    ) -> None:
        """
        A start of a group shows during the wait for its members while the group does not play.

        A group that plays shows it only once the action holds the locks, so its pause and
        stop stay usable meanwhile.

        :param state: What the queue of the group does when the start arrives.
        """
        queue = _FakeQueue(state)
        ctrl = _FakeController({"q1": queue})
        players = ctrl.mass.players
        group = players._players["q1"]
        group.type = PlayerType.GROUP
        group.switched_off_members = ["den"]
        during_wait: list[bool] = []

        async def _record(_player_id: str) -> None:
            during_wait.append(_flag_value(cast("PlayerQueuesController", ctrl), "q1"))

        players.during_wait = _record
        sink: list[tuple[bool, int]] = []

        await _record_while_playing(cast("PlayerQueuesController", ctrl), "q1", sink)

        shows = state != PlaybackState.PLAYING
        assert during_wait == [shows], (
            f"the {state.value} group shows the start while it waits for a member: "
            f"{during_wait[0]}, expected {shows}"
        )
        assert sink == [(True, 1)]
        assert queue.extra_attributes[ATTR_PLAY_ACTION_IN_PROGRESS] is False
        assert ctrl._queue_data["q1"].play_action_refcount == 0

    @pytest.mark.parametrize("ending", ["called off", "not reached", "cancelled"])
    async def test_the_start_shows_no_more_once_its_wait_ends_without_it(self, ending: str) -> None:
        """
        A start whose wait for the player is called off, fails or is cancelled shows no more.

        :param ending: How the wait ends.
        """
        queue = _FakeQueue()
        ctrl = _FakeController({"q1": queue})
        players = _switched_off(ctrl, "q1")
        waiting = asyncio.Event()

        async def _end(_player_id: str) -> None:
            waiting.set()
            if ending == "called off":
                raise PlayerUnavailableError("Player q1 is switched off")
            if ending == "not reached":
                raise PlayerUnavailableError("Player q1 could not be reached")
            await asyncio.Event().wait()

        players.during_wait = _end
        start = asyncio.create_task(_start_playback(cast("PlayerQueuesController", ctrl), "q1"))
        await waiting.wait()
        if ending == "cancelled":
            start.cancel()

        with pytest.raises(
            asyncio.CancelledError if ending == "cancelled" else PlayerUnavailableError
        ):
            await start

        assert queue.extra_attributes[ATTR_PLAY_ACTION_IN_PROGRESS] is False, (
            f"the start still shows after its wait was {ending}"
        )
        assert ctrl._queue_data["q1"].play_action_refcount == 0
        assert ctrl.calls == ["signal:q1", "refresh:q1", "signal:q1"]

    async def test_an_action_during_the_wait_leaves_the_start_showing(self) -> None:
        """An action that runs and ends while a start waits for its player leaves it showing."""
        queue = _FakeQueue()
        ctrl = _FakeController({"q1": queue})
        players = _switched_off(ctrl, "q1")
        after_the_other_action: list[tuple[bool, int]] = []

        async def _run_another_action(_player_id: str) -> None:
            await _run_as_is(cast("PlayerQueuesController", ctrl), "q1")
            after_the_other_action.append(
                (
                    _flag_value(cast("PlayerQueuesController", ctrl), "q1"),
                    ctrl._queue_data["q1"].play_action_refcount,
                )
            )

        players.during_wait = _run_another_action

        await _start_playback(cast("PlayerQueuesController", ctrl), "q1")

        assert after_the_other_action == [(True, 1)], (
            "an action that ended during the wait cleared the start that still waits"
        )
        assert queue.extra_attributes[ATTR_PLAY_ACTION_IN_PROGRESS] is False
        assert ctrl._queue_data["q1"].play_action_refcount == 0

    async def test_an_ignored_action_does_nothing_on_a_switched_off_player(self) -> None:
        """An action with nothing to act on returns without running or signalling."""
        ctrl = _FakeController({"q1": _FakeQueue()})
        players = _switched_off(ctrl, "q1")

        assert await _ignored(cast("PlayerQueuesController", ctrl), "q1") is None

        assert ctrl.calls == []
        assert players.powered_on == []

    async def test_an_action_that_handles_it_runs_as_is(self) -> None:
        """An action that handles a switched off player itself runs under the locks as usual."""
        ctrl = _FakeController({"q1": _FakeQueue()})
        players = _switched_off(ctrl, "q1")

        assert await _run_as_is(cast("PlayerQueuesController", ctrl), "q1") == "ran"

        assert players.powered_on == []
        assert ctrl.calls == ["signal:q1", "refresh:q1", "signal:q1"]

    @pytest.mark.parametrize("wait", ["power on", "lock"])
    async def test_an_action_runs_on_the_queue_its_player_holds_after_its_wait(
        self, wait: str
    ) -> None:
        """
        An action waits on the player of its queue and runs on the queue that player holds then.

        :param wait: What the action waits for while the two players exchange their queues.
        """
        ctrl = _FakeController({"mq_a": _FakeQueue(), "mq_b": _FakeQueue()}, with_players=False)
        players = ctrl.mass.players
        players._players = {player_id: _FakePlayer(player_id) for player_id in ("a", "b")}
        use_queue_id_binding(ctrl)
        host = cast("PlayerQueuesController", ctrl)
        host._bind_queue_id("a", "mq_a")
        host._bind_queue_id("b", "mq_b")

        async def _exchange_queues(_player_id: str) -> None:
            host._bind_queue_id("a", "mq_b")
            host._bind_queue_id("b", "mq_a")

        if wait == "power on":
            players._players["a"].offline_by_power_control = True
            players.during_wait = _exchange_queues
        else:
            players.during_lock_wait = _exchange_queues
        sink: list[tuple[str, dict[str, bool]]] = []

        await _record_queue(host, "mq_a", sink)

        assert sink == [("mq_b", {"mq_a": False, "mq_b": True})], (
            f"the action did not run on, or show on, the queue player a holds now: {sink}"
        )
        assert players.locked == ["a"], f"the action locked another player: {players.locked}"
        if wait == "power on":
            assert players.powered_on == [("a", False)]
        for queue_id, queue_data in ctrl._queue_data.items():
            assert not _flag_value(host, queue_id)
            assert queue_data.play_action_refcount == 0


class TestSpaceByArtist:
    """Tests for space_by_artist."""

    def test_separates_adjacent_shared_artist(self) -> None:
        """Adjacent entries sharing an artist are pulled apart (by intersection), dropping nothing."""
        sets = [{"a"}, {"a", "b"}, {"b"}, {"c"}]
        spaced = [sets[index] for index in space_by_artist(sets)]
        assert sorted(spaced, key=sorted) == sorted(sets, key=sorted)
        assert all(not (spaced[i] & spaced[i + 1]) for i in range(len(spaced) - 1))

    def test_honours_preceding_seam(self) -> None:
        """The first entry shares no artist with the preceding (seam) set."""
        sets = [{"a", "b"}, {"c"}, {"d"}]
        order = space_by_artist(sets, preceding={"a"})
        assert not (sets[order[0]] & {"a"})

    def test_identity_when_already_clear(self) -> None:
        """With no clashes and no seam, the order is left untouched."""
        assert space_by_artist([{"a"}, {"b"}, {"c"}]) == [0, 1, 2]

    def test_empty_input(self) -> None:
        """An empty input yields an empty order."""
        assert space_by_artist([]) == []


def _thumb(path: str = "http://img/t.jpg") -> MediaItemImage:
    return MediaItemImage(
        type=ImageType.THUMB, path=path, provider="test", remotely_accessible=True
    )


def _heavy_metadata() -> MediaItemMetadata:
    """Build metadata resembling a fully enriched item (the bulk of a queue item's size)."""
    return MediaItemMetadata(
        description="A long track description. " * 20,
        review="An even longer critical review. " * 20,
        lyrics="\n".join(f"Lyrics line {index}" for index in range(60)),
        lrc_lyrics="\n".join(f"[00:{index:02d}.00] line {index}" for index in range(60)),
        images=UniqueList([_thumb()]),
        genres={"rock", "indie"},
    )


def _heavy_track() -> Track:
    return Track(
        item_id="t1",
        provider="test",
        name="Song",
        duration=210,
        artists=UniqueList(
            [
                Artist(
                    item_id="a1",
                    provider="test",
                    name="Artist",
                    metadata=_heavy_metadata(),
                    provider_mappings=_PROVIDER_MAPPINGS,
                )
            ]
        ),
        album=Album(
            item_id="al1",
            provider="test",
            name="Album",
            metadata=_heavy_metadata(),
            provider_mappings=_PROVIDER_MAPPINGS,
        ),
        metadata=_heavy_metadata(),
        provider_mappings=_PROVIDER_MAPPINGS,
    )


def _heavy_radio() -> Radio:
    return Radio(
        item_id="r1",
        provider="test",
        name="Radio One",
        metadata=_heavy_metadata(),
        provider_mappings=_PROVIDER_MAPPINGS,
    )


class TestBuildQueueItem:
    """Tests for build_queue_item."""

    def test_slims_track_metadata(self) -> None:
        """A track's heavy metadata is dropped while playback-relevant fields are kept."""
        item = build_queue_item("q1", _heavy_track(), userid=None)
        assert isinstance(item.media_item, Track)
        # heavy metadata is dropped
        assert item.media_item.metadata == MediaItemMetadata()
        # provider mappings are kept (needed for stream resolution / failover)
        assert item.media_item.provider_mappings == _PROVIDER_MAPPINGS
        # the identifiers used to re-hydrate on promotion are kept
        assert item.media_item.item_id == "t1"
        assert item.media_item.provider == "test"
        assert item.media_item.media_type is MediaType.TRACK
        # artwork survives on the top-level image and artists/album stay slimmed to mappings
        assert item.image is not None
        assert item.image.type is ImageType.THUMB
        assert all(isinstance(artist, ItemMapping) for artist in item.media_item.artists)
        assert isinstance(item.media_item.album, ItemMapping)
        # name/duration for compact list rows are kept
        assert item.name == "Artist - Song"
        assert item.duration == 210

    def test_reduces_serialized_size(self) -> None:
        """Slimming a track queue item substantially reduces its serialized size."""
        fat = len(json.dumps(QueueItem.from_media_item("q1", _heavy_track()).to_dict()))
        slim = len(json.dumps(build_queue_item("q1", _heavy_track(), userid=None).to_dict()))
        assert slim < fat * 0.6

    def test_leaves_non_track_untouched(self) -> None:
        """Non-track items (e.g. radio) keep their metadata as they are not re-hydrated."""
        item = build_queue_item("q1", _heavy_radio(), userid=None)
        assert isinstance(item.media_item, Radio)
        assert item.media_item.metadata.description
        assert item.media_item.metadata.images

    def test_records_the_origin(self) -> None:
        """The origin handed in is kept on the item and survives the persisted cache."""
        origin = QueueItemOrigin(
            container=ItemMapping(
                media_type=MediaType.ALBUM, item_id="a1", provider="test", name="Album"
            ),
            provider_instance="test",
            item_id="t1",
        )
        item = build_queue_item("q1", _heavy_track(), userid=None, origin=origin)
        assert item.origin == origin
        assert QueueItem.from_cache(item.to_cache()).origin == origin
        assert build_queue_item("q1", _heavy_track(), userid=None).origin is None

    def test_cache_roundtrip_preserves_slim_shape(self) -> None:
        """A slim track queue item round-trips through the persisted cache unchanged."""
        restored = QueueItem.from_cache(
            build_queue_item("q1", _heavy_track(), userid=None).to_cache()
        )
        assert isinstance(restored.media_item, Track)
        assert restored.media_item.metadata == MediaItemMetadata()
        assert restored.media_item.provider_mappings == _PROVIDER_MAPPINGS
        assert restored.media_item.item_id == "t1"
        assert restored.image is not None
        assert restored.image.type is ImageType.THUMB
