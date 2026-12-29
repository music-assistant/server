"""Tests for handing the next item to the player and preparing its audio."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType, PlaybackState, QueueOption, RepeatMode
from music_assistant_models.errors import MediaNotFoundError, QueueEmpty
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem

import music_assistant.controllers.streams.audio_buffer as buffer_mod
from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.controller import _NEXT_ITEM_LOOKAHEAD
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.players import locks as players_locks
from music_assistant.controllers.players.constants import PlayerLockPurpose
from music_assistant.controllers.streams.constants import STREAM_SLOT_WAIT_TIMEOUT
from music_assistant.models.music_provider import (
    MusicProvider,
    ProviderStreamLimitError,
    ProviderSubscriptionError,
)
from tests.common import bare_player_controller, bare_queue_controller
from tests.controllers.player_queues import player_kinds
from tests.controllers.streams.stream_slot_rig import (
    QUEUE_ID,
    SESSION_ID,
    SlotRig,
    allow_starts,
    given_up,
    realtime_capture,
)

if TYPE_CHECKING:
    from music_assistant.controllers.players import PlayerController
    from music_assistant.mass import MusicAssistant


@pytest.mark.parametrize(
    "index_in_buffer",
    [0, 1],
    ids=["aligned-buffer-index", "dynamic-queue-reindexed"],
)
async def test_enqueue_next_item_waits_for_playing_player_update(index_in_buffer: int) -> None:
    """Enqueue the expected next item after an update, even if its buffered index is stale."""
    controller = bare_queue_controller()
    controller.logger = MagicMock()

    wait_entered = asyncio.Event()
    release_wait = asyncio.Event()

    @asynccontextmanager
    async def wait_for_player_update(*_args: object, **_kwargs: object) -> AsyncIterator[None]:
        wait_entered.set()
        await release_wait.wait()
        yield

    player = SimpleNamespace(
        playback_state=PlaybackState.IDLE,
        fake_paused=False,
        active_source="q1",
    )

    mass = MagicMock()
    mass.players = MagicMock()
    mass.players.wait_for_player_update = MagicMock(side_effect=wait_for_player_update)
    mass.players.get_player = MagicMock(return_value=player)
    mass.players.get_playback_protocol = MagicMock(return_value=player_kinds.gapless_player_queue())
    mass.players.enqueue_next_media = AsyncMock()
    controller.mass = mass

    current_item = _make_queue_item("q1", "nerin")
    next_item = _make_queue_item("q1", "another-love")
    future_item = _make_queue_item("q1", "future-track")
    queue_items = [current_item, next_item, future_item]
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=len(queue_items),
        state=PlaybackState.IDLE,
        current_index=0,
        index_in_buffer=index_in_buffer,
        current_item=current_item,
    )
    controller._queue_data = {
        "q1": PlayerQueueData(
            queue=queue,
            items=queue_items,
            session_id="session-1",
        )
    }

    controller._enqueue_next_item("q1", next_item)
    enqueue_callback = mass.call_later.call_args.args[1]
    enqueue_task = asyncio.create_task(enqueue_callback(next_item))
    await asyncio.sleep(0)

    assert wait_entered.is_set()
    mass.players.enqueue_next_media.assert_not_awaited()

    player.playback_state = PlaybackState.PLAYING
    release_wait.set()
    await enqueue_task

    mass.players.wait_for_player_update.assert_called_once_with(
        "q1",
        attribute_name="playback_state",
        attribute_value=PlaybackState.PLAYING,
    )
    mass.players.enqueue_next_media.assert_awaited_once()
    assert mass.players.enqueue_next_media.await_args.kwargs["player_id"] == "q1"
    assert (
        mass.players.enqueue_next_media.await_args.kwargs["media"].queue_item_id
        == next_item.queue_item_id
    )
    assert controller._queue_data["q1"].next_item_id_enqueued == next_item.queue_item_id


@asynccontextmanager
async def _already_playing(*_args: object, **_kwargs: object) -> AsyncIterator[None]:
    """Stand in for the wait for the player to report playing, which it already does."""
    yield


def _handover_controller() -> tuple[
    PlayerQueuesController, MagicMock, PlayerController, list[QueueItem]
]:
    """Build a bare controller whose player is playing, with the real playback lock in place."""
    controller = bare_queue_controller()
    controller.logger = MagicMock()
    players = bare_player_controller()
    player = SimpleNamespace(
        playback_state=PlaybackState.PLAYING, fake_paused=False, active_source="q1"
    )
    mass = MagicMock()
    mass.players.wait_for_player_update = MagicMock(side_effect=_already_playing)
    mass.players.get_player = MagicMock(return_value=player)
    mass.players.get_playback_protocol = MagicMock(return_value=player_kinds.gapless_player_queue())
    mass.players.get_player_lock = players.get_player_lock
    mass.players.enqueue_next_media = AsyncMock()
    controller.mass = mass
    items = [_make_queue_item("q1", name) for name in ("nerin", "another-love", "future-track")]
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=len(items),
        state=PlaybackState.PLAYING,
        current_index=0,
        index_in_buffer=0,
        current_item=items[0],
    )
    controller._queue_data = {
        "q1": PlayerQueueData(queue=queue, items=items, session_id="session-1")
    }
    return controller, mass, players, items


def _start_scheduled_handover(mass: MagicMock) -> asyncio.Task[None]:
    """Start the handover scheduled last in its own task, as call_later would."""
    enqueue_callback, next_item = mass.call_later.call_args.args[1:3]
    return asyncio.create_task(enqueue_callback(next_item))


def _scheduled_handover(
    controller: PlayerQueuesController, mass: MagicMock, next_item: QueueItem
) -> asyncio.Task[None]:
    """Schedule the handover of the next item and start it in its own task, as call_later would."""
    controller._enqueue_next_item("q1", next_item)
    return _start_scheduled_handover(mass)


async def test_enqueue_next_item_waits_for_the_playback_lock() -> None:
    """The handover runs after the play action holding the lock, never alongside it."""
    controller, mass, players, items = _handover_controller()

    async with players.get_player_lock("q1", PlayerLockPurpose.PLAYBACK):
        handover = _scheduled_handover(controller, mass, items[1])
        await asyncio.sleep(0)
        mass.players.enqueue_next_media.assert_not_awaited()
    await handover

    mass.players.enqueue_next_media.assert_awaited_once()
    assert controller._queue_data["q1"].next_item_id_enqueued == items[1].queue_item_id


async def test_enqueue_next_item_rechecks_the_queue_once_it_holds_the_lock() -> None:
    """A handover that waited must not push a track the play action meanwhile replaced."""
    controller, mass, players, items = _handover_controller()

    async with players.get_player_lock("q1", PlayerLockPurpose.PLAYBACK):
        handover = _scheduled_handover(controller, mass, items[1])
        await asyncio.sleep(0)
        # the play action holding the lock changes what follows the playing track
        controller._queue_data["q1"].items = [items[0], items[2]]
    await handover

    mass.players.enqueue_next_media.assert_not_awaited()


async def test_enqueue_next_item_gives_up_on_a_player_that_stays_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handover that cannot get the lock in time is dropped quietly."""
    monkeypatch.setattr(players_locks, "PLAYER_LOCK_SLOW_THRESHOLD", 0.01)
    monkeypatch.setattr(players_locks, "PLAYER_LOCK_TIMEOUT", 0.05)
    controller, mass, players, items = _handover_controller()

    async with players.get_player_lock("q1", PlayerLockPurpose.PLAYBACK):
        await _scheduled_handover(controller, mass, items[1])

    mass.players.enqueue_next_media.assert_not_awaited()
    assert "busy" in cast("MagicMock", controller.logger).debug.call_args.args[0]


async def test_a_repeat_handed_over_after_a_seek_starts_the_item_over() -> None:
    """Repeat one turned on after a seek plays the next pass from the start of the item."""
    controller, mass, _players, items = _handover_controller()
    controller.signal_update = MagicMock()  # type: ignore[method-assign]
    queue_data = controller._queue_data["q1"]
    queue_data.queue.repeat_mode = RepeatMode.ONE
    items[0].streamdetails = cast("Any", SimpleNamespace(seek_position=412))
    load_item = AsyncMock()
    controller._load_item = load_item  # type: ignore[method-assign]
    controller.player_media_from_queue_item = AsyncMock()  # type: ignore[method-assign]

    await _scheduled_handover(controller, mass, items[0])

    load_item.assert_awaited_once_with(items[0])
    mass.players.enqueue_next_media.assert_awaited_once()


async def test_enqueue_next_item_follows_an_edit_made_during_the_handover() -> None:
    """A track taken back out of the queue while it is handed over does not stay on the player."""
    controller, mass, _players, items = _handover_controller()
    controller.signal_update = MagicMock()  # type: ignore[method-assign]
    queue_data = controller._queue_data["q1"]
    # the player already holds the track that follows the playing one
    queue_data.next_item_id_enqueued = items[1].queue_item_id
    call_started = asyncio.Event()
    finish_call = asyncio.Event()

    async def _slow_enqueue(**_kwargs: object) -> None:
        call_started.set()
        await finish_call.wait()

    mass.players.enqueue_next_media.side_effect = _slow_enqueue
    # "play next" on the last track gets it handed to the player
    controller.move_item("q1", items[2].queue_item_id, 0)
    handover = _start_scheduled_handover(mass)
    await call_started.wait()
    # the user takes it back out while the player is still being given it
    controller.delete_item("q1", items[2].queue_item_id)
    finish_call.set()
    await handover

    await _start_scheduled_handover(mass)
    handed_over = mass.players.enqueue_next_media.await_args.kwargs["media"]
    assert handed_over.queue_item_id == items[1].queue_item_id
    assert queue_data.next_item_id_enqueued == items[1].queue_item_id


async def test_a_stale_handover_hands_over_the_item_that_follows_now() -> None:
    """A handover that lost its place to an edit still gets the new next item to the player."""
    controller, mass, _players, items = _handover_controller()
    controller.signal_update = MagicMock()  # type: ignore[method-assign]
    # an edit moved the last item up while the handover of the old next item was scheduled
    controller._queue_data["q1"].items = [items[0], items[2], items[1]]

    await _scheduled_handover(controller, mass, items[1])
    await _start_scheduled_handover(mass)

    handed_over = mass.players.enqueue_next_media.await_args.kwargs["media"]
    assert handed_over.queue_item_id == items[2].queue_item_id


def _queue_with_skipped_items(
    controller: PlayerQueuesController, items: list[QueueItem], skipped: int
) -> QueueItem:
    """Put a run of unavailable items between the current item and a playable one; return it."""
    unavailable = [_make_queue_item("q1", f"skipped-{index}") for index in range(skipped)]
    for item in unavailable:
        item.available = False
    playable = _make_queue_item("q1", "playable")
    controller._queue_data["q1"].items = [items[0], *unavailable, playable]
    return playable


@pytest.mark.parametrize("skipped", [6, _NEXT_ITEM_LOOKAHEAD - 1])
async def test_the_next_track_is_handed_over_past_a_run_of_unavailable_items(
    skipped: int,
) -> None:
    """The item a load settled on past unavailable items is handed to the player."""
    controller, mass, _players, items = _handover_controller()
    playable = _queue_with_skipped_items(controller, items, skipped)

    await _scheduled_handover(controller, mass, playable)

    mass.players.enqueue_next_media.assert_awaited_once()
    handed_over = mass.players.enqueue_next_media.await_args.kwargs["media"]
    assert handed_over.queue_item_id == playable.queue_item_id


async def test_handover_skips_a_track_without_subscription_access() -> None:
    """The player gets the playable successor even though the skipped track stays available."""
    controller, mass, _players, items = _handover_controller()
    playable = _queue_with_skipped_items(controller, items, 1)
    blocked = controller._queue_data["q1"].items[1]
    blocked.available = True
    controller._load_item = AsyncMock(  # type: ignore[method-assign]
        side_effect=[ProviderSubscriptionError("Subscription expired"), None]
    )
    controller._get_resume_position = AsyncMock(return_value=0)  # type: ignore[method-assign]
    controller.update_items = MagicMock()  # type: ignore[method-assign]

    loaded = await controller.load_next_queue_item("q1", items[0].queue_item_id)
    await _scheduled_handover(controller, mass, loaded)

    assert blocked.available
    mass.players.enqueue_next_media.assert_awaited_once()
    handed_over = mass.players.enqueue_next_media.await_args.kwargs["media"]
    assert handed_over.queue_item_id == playable.queue_item_id


@pytest.mark.parametrize("skipped", [_NEXT_ITEM_LOOKAHEAD - 1, _NEXT_ITEM_LOOKAHEAD])
async def test_the_next_item_lookup_finds_the_item_the_load_settled_on(skipped: int) -> None:
    """Loading the next item and looking it up skip as many unplayable items."""
    controller, _mass, _players, items = _handover_controller()
    playable = _queue_with_skipped_items(controller, items, skipped)
    for item in controller._queue_data["q1"].items[1:-1]:
        item.available = True

    async def _load(queue_item: QueueItem, **_kwargs: object) -> None:
        if queue_item is not playable:
            raise MediaNotFoundError("not found")

    controller._load_item = AsyncMock(side_effect=_load)  # type: ignore[method-assign]
    controller._get_resume_position = AsyncMock(return_value=0)  # type: ignore[method-assign]
    controller.update_items = MagicMock()  # type: ignore[method-assign]

    if skipped < _NEXT_ITEM_LOOKAHEAD:
        assert await controller.load_next_queue_item("q1", items[0].queue_item_id) is playable
        assert controller.get_next_item("q1", items[0].queue_item_id) is playable
    else:
        with pytest.raises(QueueEmpty):
            await controller.load_next_queue_item("q1", items[0].queue_item_id)
        assert controller.get_next_item("q1", items[0].queue_item_id) is None


async def test_a_handover_with_no_playable_track_following_is_logged() -> None:
    """A handover that finds no playable track after the current one leaves a trace."""
    controller, mass, _players, items = _handover_controller()
    playable = _queue_with_skipped_items(controller, items, 0)
    playable.available = False

    await _scheduled_handover(controller, mass, playable)

    mass.players.enqueue_next_media.assert_not_awaited()
    logger = cast("MagicMock", controller.logger)
    assert any("no playable track follows" in call.args[0] for call in logger.debug.call_args_list)


@pytest.mark.parametrize(
    ("player_kind", "flow_mode", "hands_over"),
    [
        (player_kinds.gapless_player_queue, False, True),
        (player_kinds.player_queue_without_gapless, False, True),
        (player_kinds.player_queue_set_to_continuous, True, False),
        (player_kinds.continuous_only, True, False),
        (player_kinds.dlna_renderer, False, True),
        (lambda: player_kinds.sync_group(player_kinds.gapless_player_queue()), False, True),
        (lambda: player_kinds.sync_group(None), False, True),
        (player_kinds.universal_group, True, False),
    ],
    ids=[
        "gapless player queue",
        "player queue without gapless",
        "player queue set to the continuous stream",
        "continuous stream only",
        "DLNA renderer",
        "sync group led by a gapless player queue",
        "sync group without a leader",
        "universal group",
    ],
)
async def test_every_kind_of_player_that_ships_is_handed_its_next_track_by_kind(
    player_kind: Callable[[], Any], flow_mode: bool, hands_over: bool
) -> None:
    """A player that plays from its own queue gets its next track, a continuous stream does not."""
    controller, mass, _players, items = _handover_controller()
    mass.players.get_playback_protocol.return_value = player_kind()
    controller._queue_data["q1"].queue.flow_mode = flow_mode

    controller._enqueue_next_item("q1", items[1])

    assert mass.call_later.called is hands_over
    if hands_over:
        await _start_scheduled_handover(mass)
        mass.players.enqueue_next_media.assert_awaited_once()


@pytest.mark.parametrize(
    "player_kind",
    [
        player_kinds.track_by_track,
        player_kinds.asks_for_its_next_track,
        lambda: player_kinds.sync_group(player_kinds.track_by_track()),
    ],
    ids=[
        "track by track",
        "asks for its next track",
        "sync group led by a player that plays track by track",
    ],
)
async def test_a_player_that_plays_track_by_track_is_handed_no_next_track(
    player_kind: Callable[[], Any],
) -> None:
    """It gets its next track once the current one ended, never ahead of time."""
    controller, mass, _players, items = _handover_controller()
    mass.players.get_playback_protocol.return_value = player_kind()

    controller._enqueue_next_item("q1", items[1])
    controller.update_next_item_on_player("q1", force=True)

    mass.call_later.assert_not_called()
    mass.players.enqueue_next_media.assert_not_awaited()


async def test_a_radio_station_on_a_continuous_stream_player_is_handed_its_next_track() -> None:
    """A station plays as a stream of its own there, and what follows it is handed over."""
    controller, mass, _players, items = _handover_controller()
    mass.players.get_playback_protocol.return_value = player_kinds.player_queue_set_to_continuous()
    # a radio station or a live source is no flow stream, on any player
    controller._queue_data["q1"].queue.flow_mode = False

    controller._enqueue_next_item("q1", items[1])

    await _start_scheduled_handover(mass)
    mass.players.enqueue_next_media.assert_awaited_once()


async def test_a_handover_for_a_leader_that_now_plays_track_by_track_is_dropped() -> None:
    """A group re-led while the handover waited hands nothing to its new leader."""
    controller, mass, _players, items = _handover_controller()

    controller._enqueue_next_item("q1", items[1])
    mass.players.get_playback_protocol.return_value = player_kinds.sync_group(
        player_kinds.track_by_track()
    )
    await _start_scheduled_handover(mass)

    mass.players.enqueue_next_media.assert_not_awaited()
    assert "Not enqueuing" in cast("MagicMock", controller.logger).debug.call_args.args[0]


def _make_queue_item(queue_id: str, item_id: str) -> QueueItem:
    """Build a minimal playable queue item."""
    return QueueItem(
        queue_id=queue_id,
        queue_item_id=item_id,
        name=item_id,
        duration=60,
    )


def _controller_with_next_item() -> tuple[PlayerQueuesController, SimpleNamespace, MagicMock]:
    """Build a bare controller whose streamed item is followed by an unprepared next item."""
    controller = bare_queue_controller()
    controller.logger = MagicMock()
    current_item = SimpleNamespace(
        queue_item_id="current",
        media_type=MediaType.TRACK,
        streamdetails=None,
        name="Current",
        available=True,
    )
    next_item = SimpleNamespace(
        queue_item_id="next",
        media_type=MediaType.TRACK,
        streamdetails=SimpleNamespace(buffer=None),
        name="Next",
        available=True,
    )
    queue = SimpleNamespace(
        current_item=current_item,
        next_item=next_item,
        current_index=0,
        index_in_buffer=0,
        repeat_mode=RepeatMode.OFF,
        display_name="Queue",
    )
    controller.get = MagicMock(return_value=queue)  # type: ignore[method-assign]
    controller._queue_data = {
        "queue-1": cast(
            "Any",
            SimpleNamespace(
                queue=queue,
                items=[current_item, next_item],
                session_id="session-1",
                next_item_id_preparing=None,
                subscription_skips=None,
                last_served_item_id=None,
                sleep_timer_target=None,
            ),
        )
    }

    async def _load_next(queue_id: str, item_id: str) -> Any:
        if (item := controller.get_next_item(queue_id, item_id)) is None:
            raise QueueEmpty
        return item

    controller.load_next_queue_item = AsyncMock(side_effect=_load_next)  # type: ignore[method-assign]
    mass = MagicMock()
    controller.mass = mass
    return controller, next_item, mass


def _streamed_item(controller: PlayerQueuesController) -> SimpleNamespace:
    """Return the item whose stream precedes the next item."""
    return cast("SimpleNamespace", controller._queue_data["queue-1"].items[0])


async def test_reusing_a_warm_buffer_claims_it_for_the_current_session() -> None:
    """
    A prewarm that is already warm still becomes this session's audio.

    Without the claim the buffer keeps the session that filled it, and that session's stop
    releases audio the current one is relying on.
    """
    controller, next_item, mass = _controller_with_next_item()
    warm = MagicMock()
    warm.is_valid.return_value = True
    next_item.streamdetails = SimpleNamespace(buffer=warm, queue_session_id="session-0")

    controller.prepare_next_audio_buffer("queue-1", "current")

    assert next_item.streamdetails.queue_session_id == "session-1"
    mass.create_task.assert_not_called()


async def test_prepare_next_uses_the_speculative_capacity_budget() -> None:
    """Warming the next track never waits longer for capacity than a speculative attempt may."""
    controller, next_item, mass = _controller_with_next_item()
    mass.streams.audio.get_audio_buffer = AsyncMock()

    controller.prepare_next_audio_buffer("queue-1", "current")
    await mass.create_task.call_args.args[0]

    mass.streams.audio.get_audio_buffer.assert_awaited_once_with(
        next_item,
        reason="prepare_next",
        capacity_wait_timeout=STREAM_SLOT_WAIT_TIMEOUT,
        allow_provider_match=False,
        take_over_slots=False,
    )
    assert mass.create_task.call_args.kwargs == {
        "task_id": "prepare_next_audio_buffer_queue-1",
        "task_name": "prepare_next_audio_buffer_queue-1",
        "abort_existing": True,
    }


async def test_prepare_next_waits_for_capacity_as_long_as_the_caller_allows() -> None:
    """A caller that knows when the next item is due can let the preparation wait longer."""
    controller, next_item, mass = _controller_with_next_item()
    mass.streams.audio.get_audio_buffer = AsyncMock()

    controller.prepare_next_audio_buffer("queue-1", "current", capacity_wait_timeout=30.0)
    await mass.create_task.call_args.args[0]

    mass.streams.audio.get_audio_buffer.assert_awaited_once_with(
        next_item,
        reason="prepare_next",
        capacity_wait_timeout=30.0,
        allow_provider_match=False,
        take_over_slots=False,
    )


async def _prepare_and_hold(
    rig: SlotRig, playing: QueueItem
) -> tuple[asyncio.Task[None], asyncio.Event]:
    """
    Start the preparation of "track 1" and hold the first audio of its source back.

    :param rig: The rig whose queue plays.
    :param playing: The track that plays before "track 1".
    :return: The preparation, which waits for that audio with its source open, and the event
        that lets the audio through.
    """
    opened = asyncio.Event()
    first_audio = asyncio.Event()

    async def _held_back() -> AsyncGenerator[bytes]:
        opened.set()
        await first_audio.wait()
        async for chunk in realtime_capture():
            yield chunk

    rig.sources["track 1"] = _held_back
    preparation = rig.queues.prepare_next_audio_buffer(QUEUE_ID, playing.queue_item_id)
    assert preparation is not None
    await asyncio.wait_for(opened.wait(), 1)
    return preparation, first_audio


@pytest.mark.parametrize(
    ("still_next", "expect_released"),
    [(False, True), (True, False)],
    ids=["no_longer_next", "still_next"],
)
async def test_an_aborted_prepare_releases_its_half_filled_source(
    rig: SlotRig, still_next: bool, expect_released: bool
) -> None:
    """An aborted prewarm frees its slot when its track no longer plays next, and only then."""
    playing, prepared, later = rig.play("track 0", "track 1", "track 2")
    preparation, _first_audio = await _prepare_and_hold(rig, playing)
    half_filled = rig.buffer(prepared)
    if not still_next:
        # the track leaves the queue behind its back, so only the abort can release its audio
        rig.queues._queue_data[QUEUE_ID].items = [playing, later]

    rig.mass.cancel_task(f"prepare_next_audio_buffer_{QUEUE_ID}")
    with pytest.raises(asyncio.CancelledError):
        await preparation

    assert await given_up(half_filled) is expect_released
    assert rig.fills(half_filled) is not expect_released
    assert rig.slot_free() is expect_released


async def test_prepare_next_gives_up_softly_on_a_capacity_failure() -> None:
    """A speculative source-capacity miss leaves the next item playable."""
    controller, next_item, mass = _controller_with_next_item()
    provider = MagicMock(spec=MusicProvider)
    provider.max_concurrent_streams = 1
    provider.name = "Limited"
    provider.instance_id = "limited--1"
    mass.streams.audio.get_audio_buffer = AsyncMock(
        side_effect=ProviderStreamLimitError(provider, STREAM_SLOT_WAIT_TIMEOUT)
    )

    controller.prepare_next_audio_buffer("queue-1", "current")
    await mass.create_task.call_args.args[0]

    assert next_item.available


async def test_prepare_next_defers_while_the_streamed_item_holds_the_only_source_slot() -> None:
    """A preload for the same single-slot source waits for the boundary, not for a timeout."""
    controller, next_item, mass = _controller_with_next_item()
    next_item.streamdetails = SimpleNamespace(buffer=None, provider="limited--1")
    playing = MagicMock()
    playing.eof = False
    _streamed_item(controller).streamdetails = SimpleNamespace(
        provider="limited--1", buffer=playing, is_realtime=True
    )
    # the audible item trails the stream and holds no source
    cast("Any", controller.get("queue-1")).current_item = SimpleNamespace(streamdetails=None)
    provider = MagicMock(spec=MusicProvider)
    provider.max_concurrent_streams = 1
    provider.has_available_stream_slot = False
    mass.get_provider = MagicMock(return_value=provider)
    mass.streams.audio.get_audio_buffer = AsyncMock()

    controller.prepare_next_audio_buffer("queue-1", "current")
    await mass.create_task.call_args.args[0]

    mass.streams.audio.get_audio_buffer.assert_not_awaited()


def _controller_with_a_capturing_item(
    *, eof: bool, max_streams: int, next_provider: str
) -> tuple[PlayerQueuesController, MagicMock]:
    """
    Build a bare controller whose streamed item has a realtime source that holds a slot.

    :param eof: Whether that source has delivered all of its audio.
    :param max_streams: How many source streams its provider allows.
    :param next_provider: The provider instance the next item streams from.
    :return: The controller and the mass stand-in.
    """
    controller, next_item, mass = _controller_with_next_item()
    next_item.streamdetails = SimpleNamespace(buffer=None, provider=next_provider)
    capture = MagicMock()
    capture.eof = eof
    _streamed_item(controller).streamdetails = SimpleNamespace(
        provider="limited--1", buffer=capture, is_realtime=True
    )
    provider = MagicMock(spec=MusicProvider)
    provider.max_concurrent_streams = max_streams
    provider.has_available_stream_slot = max_streams > 1
    mass.get_provider = MagicMock(return_value=provider)
    mass.streams.audio.get_audio_buffer = AsyncMock()
    return controller, mass


@pytest.mark.parametrize(
    ("eof", "max_streams", "next_provider"),
    [(True, 1, "limited--1"), (False, 3, "limited--1"), (False, 1, "other--1")],
    ids=["source_done", "more_slots", "other_provider"],
)
async def test_prepare_next_only_defers_for_the_only_slot_of_its_provider(
    eof: bool, max_streams: int, next_provider: str
) -> None:
    """A preload only waits for a realtime source that still holds the only slot it needs."""
    controller, mass = _controller_with_a_capturing_item(
        eof=eof, max_streams=max_streams, next_provider=next_provider
    )

    controller.prepare_next_audio_buffer("queue-1", "current")
    await mass.create_task.call_args.args[0]

    mass.streams.audio.get_audio_buffer.assert_awaited_once()


async def test_prepare_next_only_defers_for_a_realtime_source() -> None:
    """A source that fills ahead of playback frees its slot in time and gets no deferral."""
    controller, next_item, mass = _controller_with_next_item()
    next_item.streamdetails = SimpleNamespace(buffer=None, provider="limited--1")
    playing = MagicMock()
    playing.eof = False
    _streamed_item(controller).streamdetails = SimpleNamespace(
        provider="limited--1", buffer=playing, is_realtime=False
    )
    provider = MagicMock(spec=MusicProvider)
    provider.max_concurrent_streams = 1
    provider.has_available_stream_slot = False
    mass.get_provider = MagicMock(return_value=provider)
    mass.streams.audio.get_audio_buffer = AsyncMock()

    controller.prepare_next_audio_buffer("queue-1", "current")
    await mass.create_task.call_args.args[0]

    mass.streams.audio.get_audio_buffer.assert_awaited_once()


async def test_prepare_next_skips_an_item_that_left_the_queue_while_it_was_fetched() -> None:
    """
    A replace that lands while the stream details are still being fetched ends the prewarm.

    The item the prewarm was scheduled for is no longer on the queue, so warming its audio
    would decode a track nobody will play and pin a source slot on an orphaned buffer.
    """
    controller, next_item, mass = _controller_with_next_item()
    next_item.streamdetails = None

    async def _replace_queue_meanwhile(*_args: object) -> SimpleNamespace:
        controller._queue_data["queue-1"].items.clear()
        next_item.streamdetails = SimpleNamespace(buffer=None)
        return next_item

    controller.load_next_queue_item = _replace_queue_meanwhile  # type: ignore[method-assign, assignment]
    mass.streams.audio.get_audio_buffer = AsyncMock()

    controller.prepare_next_audio_buffer("queue-1", "current")
    await mass.create_task.call_args.args[0]

    mass.streams.audio.get_audio_buffer.assert_not_awaited()


@pytest.mark.parametrize("edit", ["delete", "replace_next"])
async def test_prepare_next_releases_a_buffer_whose_item_left_the_queue_mid_fill(
    rig: SlotRig, edit: str
) -> None:
    """
    A removal that lands while the buffer fills still releases the warmed audio.

    Replace-next and delete do not cancel the prewarm: the queue gives the audio up at the
    change, and the prewarm ends without it.
    """
    playing, prepared, _later = rig.play("track 0", "track 1", "track 2")
    preparation, first_audio = await _prepare_and_hold(rig, playing)
    filling = rig.buffer(prepared)

    if edit == "delete":
        rig.queues.delete_item(QUEUE_ID, prepared.queue_item_id)
    else:
        await rig.queues._enqueue_with_option(
            QUEUE_ID, [rig.track("track 5")], QueueOption.REPLACE_NEXT
        )

    assert await given_up(filling)
    await asyncio.wait_for(preparation, 1)
    first_audio.set()
    await rig.settle()
    assert rig.slot_free()
    assert rig.opened["track 1"] == 1


async def test_prepare_next_leaves_the_buffer_of_an_item_still_on_the_queue(rig: SlotRig) -> None:
    """A fill that raced nothing keeps its buffer attached for the upcoming track."""
    playing, prepared, _later = rig.play("track 0", "track 1", "track 2")
    preparation, first_audio = await _prepare_and_hold(rig, playing)
    filling = rig.buffer(prepared)

    first_audio.set()
    await asyncio.wait_for(preparation, 1)

    assert rig.buffer(prepared) is filling
    assert not filling.cancelled
    assert rig.fills(filling)


async def test_prepare_next_creates_no_buffer_once_the_session_ended() -> None:
    """
    A stop that lands while the next item is resolved ends the prewarm.

    The stop already released its session's audio, so a buffer warmed now would stay attached
    to a stopped queue that nothing cleans up any more.
    """
    controller, next_item, mass = _controller_with_next_item()

    async def _stop_meanwhile(*_args: object) -> SimpleNamespace:
        controller._queue_data["queue-1"].session_id = None
        return next_item

    controller.load_next_queue_item = _stop_meanwhile  # type: ignore[method-assign, assignment]
    mass.streams.audio.get_audio_buffer = AsyncMock()

    controller.prepare_next_audio_buffer("queue-1", "current")
    await mass.create_task.call_args.args[0]

    mass.streams.audio.get_audio_buffer.assert_not_awaited()


async def test_prepare_next_makes_no_buffer_once_the_session_ended_while_it_waited(
    rig: SlotRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Playback that ends while the prewarm waits to make its buffer gets no audio any more.

    Nothing cancels the prewarm here, as when a start fails on a player that plays along with
    a group: the queue is asked again before the buffer is made.
    """
    playing, prepared, _later = rig.play("track 0", "track 1", "track 2")
    probing = asyncio.Event()
    probed = asyncio.Event()

    async def _probe(*_args: object) -> None:
        probing.set()
        await probed.wait()

    monkeypatch.setattr(buffer_mod, "_needs_format_probe", lambda _details: True)
    monkeypatch.setattr(buffer_mod, "_probe_source_format", _probe)
    preparation = rig.queues.prepare_next_audio_buffer(QUEUE_ID, playing.queue_item_id)
    assert preparation is not None
    await asyncio.wait_for(probing.wait(), 1)

    rig.queues._end_session(rig.queues._queue_data[QUEUE_ID], SESSION_ID)
    probed.set()
    await asyncio.wait_for(preparation, 1)

    assert prepared.streamdetails is not None
    assert prepared.streamdetails.buffer is None
    assert rig.opened["track 1"] == 0


async def test_prepare_next_releases_a_buffer_that_fills_when_the_queue_is_stopped(
    rig: SlotRig,
) -> None:
    """A stop that lands while the buffer fills releases the warmed audio and its slot."""
    playing, prepared, _later = rig.play("track 0", "track 1", "track 2")
    preparation, _first_audio = await _prepare_and_hold(rig, playing)
    filling = rig.buffer(prepared)

    # what a stop does around its command to the player
    rig.queues._cancel_pending_playback(QUEUE_ID)
    rig.queues._end_session(rig.queues._queue_data[QUEUE_ID], SESSION_ID)
    await rig.settle()

    assert preparation.cancelled()
    assert filling.cancelled
    assert filling.seconds_available == 0
    assert not rig.fills(filling)
    assert rig.slot_free()


async def test_prepare_next_keeps_the_buffer_when_the_session_rotated_mid_fill(
    rig: SlotRig,
) -> None:
    """A skip that starts a new session while the buffer fills keeps the audio for that session."""
    playing, prepared, _later = rig.play("track 0", "track 1", "track 2")
    preparation, first_audio = await _prepare_and_hold(rig, playing)
    filling = rig.buffer(prepared)
    allow_starts(rig)

    async def _load(queue_item: QueueItem, **_kwargs: object) -> None:
        # what the start of a track does: stop the sources in its way, then get its audio
        await rig.queues._abort_superseded_source_buffers(queue_item)
        first_audio.set()
        await rig.audio.get_audio_buffer(queue_item, reason="prepare", capacity_wait_timeout=0)

    rig.queues._load_item = AsyncMock(side_effect=_load)  # type: ignore[method-assign]

    await rig.queues.play_index(QUEUE_ID, 1)
    await asyncio.wait_for(preparation, 1)

    assert rig.queues._queue_data[QUEUE_ID].session_id != SESSION_ID
    assert rig.buffer(prepared) is filling
    assert not filling.cancelled
    assert rig.fills(filling)
    assert rig.opened["track 1"] == 1


async def test_prepare_next_follows_the_streamed_item_not_the_audible_one() -> None:
    """
    The item after the streamed one is prepared while the player still plays an earlier one.

    A player that reads a whole track ahead reports an audible item that trails the stream,
    so the queue's next item is the streamed item itself.
    """
    controller, next_item, mass = _controller_with_next_item()
    audible_item = SimpleNamespace(
        queue_item_id="audible",
        media_type=MediaType.TRACK,
        streamdetails=None,
        name="Audible",
        available=True,
    )
    queue_data = controller._queue_data["queue-1"]
    streamed_item = _streamed_item(controller)
    queue_data.items.insert(0, cast("Any", audible_item))
    queue = cast("Any", queue_data.queue)
    queue.current_item = audible_item
    queue.next_item = streamed_item
    mass.streams.audio.get_audio_buffer = AsyncMock()

    controller.prepare_next_audio_buffer("queue-1", "current")
    await mass.create_task.call_args.args[0]

    cast("AsyncMock", controller.load_next_queue_item).assert_awaited_once_with(
        "queue-1", "current"
    )
    mass.streams.audio.get_audio_buffer.assert_awaited_once()
    assert mass.streams.audio.get_audio_buffer.await_args.args[0] is next_item


async def test_a_prepare_aborted_while_resolving_the_item_just_stops() -> None:
    """Aborting a prewarm before its item is resolved has no source to release."""
    controller, _next_item, mass = _controller_with_next_item()
    started = asyncio.Event()

    async def _hang(*_args: object) -> None:
        started.set()
        await asyncio.Event().wait()

    controller.load_next_queue_item = _hang  # type: ignore[method-assign, assignment]
    mass.streams.audio.get_audio_buffer = AsyncMock()

    controller.prepare_next_audio_buffer("queue-1", "current")
    prepare_task = asyncio.create_task(mass.create_task.call_args.args[0])
    await started.wait()
    prepare_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await prepare_task

    mass.streams.audio.get_audio_buffer.assert_not_awaited()


async def test_prepare_next_does_nothing_when_the_item_repeats_itself() -> None:
    """With repeat-one the streamed item follows itself, and its own audio is not prepared."""
    controller, _next_item, mass = _controller_with_next_item()
    cast("Any", controller._queue_data["queue-1"].queue).repeat_mode = RepeatMode.ONE

    controller.prepare_next_audio_buffer("queue-1", "current")

    mass.create_task.assert_not_called()


def _fully_buffered_controller(
    *, is_realtime: bool, served: str | None
) -> tuple[PlayerQueuesController, MagicMock]:
    """
    Build a controller whose streamed item has fully arrived, with a stubbed preparation.

    :param is_realtime: Whether the streamed item's source hands over its audio just-in-time.
    :param served: The item the player is fetching, or None when it fetched nothing yet.
    """
    controller, _next_item, _mass = _controller_with_next_item()
    _streamed_item(controller).streamdetails = SimpleNamespace(
        is_realtime=is_realtime, media_type=MediaType.TRACK
    )
    controller._queue_data["queue-1"].last_served_item_id = served
    prepare = MagicMock()
    controller.prepare_next_audio_buffer = prepare  # type: ignore[method-assign]
    return controller, prepare


async def test_a_fully_arrived_realtime_track_prepares_its_successor() -> None:
    """A realtime track the player is fetching chains into preparing the next item."""
    controller, prepare = _fully_buffered_controller(is_realtime=True, served="current")

    controller.track_fully_buffered("queue-1", "current")

    prepare.assert_called_once_with("queue-1", "current")


async def test_a_fully_arrived_source_that_fills_ahead_prepares_nothing() -> None:
    """A source that fills ahead of playback leaves its successor to the end of its stream."""
    controller, prepare = _fully_buffered_controller(is_realtime=False, served="current")

    controller.track_fully_buffered("queue-1", "current")

    prepare.assert_not_called()


async def test_a_fully_arrived_track_the_player_has_not_fetched_prepares_nothing() -> None:
    """
    The fills do not chain ahead of what the player has fetched.

    The crossfade path raises the buffered index to the incoming track before the player
    asks for it, so that index does not count as the player fetching the track.
    """
    controller, prepare = _fully_buffered_controller(is_realtime=True, served="audible")
    queue_data = controller._queue_data["queue-1"]
    queue_data.items.insert(
        0, cast("Any", SimpleNamespace(queue_item_id="audible", available=True))
    )
    queue = cast("Any", queue_data.queue)
    queue.current_index = 0
    queue.index_in_buffer = 1

    controller.track_fully_buffered("queue-1", "current")

    prepare.assert_not_called()


async def test_a_fully_arrived_track_without_a_served_item_prepares_nothing() -> None:
    """A queue whose player fetched nothing yet gives the fills nothing to chain on."""
    controller, prepare = _fully_buffered_controller(is_realtime=True, served=None)

    controller.track_fully_buffered("queue-1", "current")

    prepare.assert_not_called()


async def test_a_repeated_prepare_for_the_same_item_joins_the_running_one() -> None:
    """Asking again for the audio of the same next item does not restart its preparation."""
    controller, _next_item, mass = _controller_with_next_item()

    controller.prepare_next_audio_buffer("queue-1", "current")
    controller.prepare_next_audio_buffer("queue-1", "current")

    assert [call.kwargs["abort_existing"] for call in mass.create_task.call_args_list] == [
        True,
        False,
    ]
    for call in mass.create_task.call_args_list:
        call.args[0].close()


async def test_a_prepare_for_another_item_replaces_the_running_one() -> None:
    """A queue that changed under a preparation gets the new next item prepared instead."""
    controller, _next_item, mass = _controller_with_next_item()
    other_item = SimpleNamespace(
        queue_item_id="other",
        media_type=MediaType.TRACK,
        streamdetails=None,
        name="Other",
        available=True,
    )

    controller.prepare_next_audio_buffer("queue-1", "current")
    # the item following the streamed one changes before the second call
    controller._queue_data["queue-1"].items.insert(1, cast("Any", other_item))
    controller.prepare_next_audio_buffer("queue-1", "current")

    assert [call.kwargs["abort_existing"] for call in mass.create_task.call_args_list] == [
        True,
        True,
    ]
    for call in mass.create_task.call_args_list:
        call.args[0].close()


async def test_a_repeated_prepare_hands_back_the_preparation_already_running(
    mass_minimal: MusicAssistant,
) -> None:
    """The second call for the same item returns the running preparation, uncancelled."""
    controller, _next_item, _mass = _controller_with_next_item()
    controller.mass = mass_minimal
    resolving = asyncio.Event()

    async def _hang(*_args: object) -> None:
        resolving.set()
        await asyncio.Event().wait()

    controller.load_next_queue_item = _hang  # type: ignore[method-assign, assignment]

    first = controller.prepare_next_audio_buffer("queue-1", "current")
    await resolving.wait()
    second = controller.prepare_next_audio_buffer("queue-1", "current")

    assert first is not None
    assert second is first
    assert not first.cancelled()
    assert not first.done()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first


async def test_a_repeated_prepare_joins_a_preparation_that_skipped_ahead() -> None:
    """A preparation that skipped an unplayable item is joined, not restarted."""
    controller, next_item, mass = _controller_with_next_item()
    later_item = SimpleNamespace(
        queue_item_id="later",
        media_type=MediaType.TRACK,
        streamdetails=None,
        name="Later",
        available=True,
    )
    controller._queue_data["queue-1"].items.append(cast("Any", later_item))
    filling = asyncio.Event()

    async def _skip_unplayable(*_args: object) -> SimpleNamespace:
        next_item.available = False
        return later_item

    async def _hang(*_args: object, **_kwargs: object) -> None:
        # no buffer is attached yet while the source is being opened
        filling.set()
        await asyncio.Event().wait()

    controller.load_next_queue_item = _skip_unplayable  # type: ignore[method-assign, assignment]
    mass.streams.audio.get_audio_buffer = _hang

    controller.prepare_next_audio_buffer("queue-1", "current")
    preparation = asyncio.create_task(mass.create_task.call_args.args[0])
    await filling.wait()
    controller.prepare_next_audio_buffer("queue-1", "current")

    assert [call.kwargs["abort_existing"] for call in mass.create_task.call_args_list] == [
        True,
        False,
    ]
    mass.create_task.call_args.args[0].close()
    preparation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await preparation
