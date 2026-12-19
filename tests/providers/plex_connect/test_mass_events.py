"""Tests for the Music Assistant events the Plex remote control server follows."""

from __future__ import annotations

import asyncio
from types import MethodType
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

from music_assistant_models.enums import EventType

from music_assistant.mass import MusicAssistant
from music_assistant.providers.plex_connect.server import PlexRemoteControlServer
from tests.common import bind_queue_id, use_queue_id_binding

if TYPE_CHECKING:
    from collections.abc import Coroutine

PLAYER_ID = "player1"
OTHER_PLAYER_ID = "player2"


async def _started_server() -> tuple[MagicMock, AsyncMock, list[asyncio.Future[Any]]]:
    """
    Start a remote control server for PLAYER_ID on the server's event bus, without HTTP.

    :return: Its mass, the timeline broadcast of the server, and the tasks of its handlers.
    """
    mass = MagicMock()
    mass.closing = False
    mass.loop = asyncio.get_running_loop()
    mass._subscribers = set()
    mass.subscribe = MethodType(MusicAssistant.subscribe, mass)
    mass.signal_event = MethodType(MusicAssistant.signal_event, mass)
    use_queue_id_binding(mass.player_queues)
    mass.player_queues.items.return_value = []
    tasks: list[asyncio.Future[Any]] = []
    started = False

    def create_task(coro: Coroutine[Any, Any, Any], **_kwargs: Any) -> None:
        if started:
            tasks.append(asyncio.ensure_future(coro))
        else:
            # the sync of the queue to Plex at the start is no part of these tests
            coro.close()

    mass.create_task.side_effect = create_task
    provider = MagicMock()
    provider.mass = mass
    provider.instance_id = "plex_connect_instance_1"
    server = PlexRemoteControlServer(provider, port=0, ma_player_id=PLAYER_ID)
    with (
        patch("music_assistant.providers.plex_connect.server.web.AppRunner") as runner,
        patch("music_assistant.providers.plex_connect.server.web.TCPSite") as site,
    ):
        runner.return_value.setup = AsyncMock()
        site.return_value.start = AsyncMock()
        await server.start()
    started = True
    broadcast = AsyncMock()
    server._broadcast_timeline = broadcast  # type: ignore[method-assign]
    return mass, broadcast, tasks


async def test_events_of_a_queue_that_got_its_id_after_the_start_are_handled() -> None:
    """The queue of the player gets its id once the server runs; its events still reach it."""
    mass, broadcast, tasks = await _started_server()
    queue_id = bind_queue_id(mass.player_queues, PLAYER_ID)

    mass.signal_event(EventType.QUEUE_UPDATED, queue_id)
    mass.signal_event(EventType.QUEUE_TIME_UPDATED, queue_id)
    mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
    mass.signal_event(EventType.QUEUE_ITEMS_UPDATED, queue_id)
    await asyncio.gather(*tasks)

    assert broadcast.await_count == 3
    # the items handler reads the queue once it took the event for its own
    mass.player_queues.items.assert_called_once_with(queue_id)


async def test_events_of_another_player_and_its_queue_are_left_alone() -> None:
    """The events of another player and of its queue change nothing for this one."""
    mass, broadcast, tasks = await _started_server()
    bind_queue_id(mass.player_queues, PLAYER_ID)
    other_queue_id = bind_queue_id(mass.player_queues, OTHER_PLAYER_ID)

    mass.signal_event(EventType.QUEUE_UPDATED, other_queue_id)
    mass.signal_event(EventType.QUEUE_TIME_UPDATED, other_queue_id)
    mass.signal_event(EventType.PLAYER_UPDATED, OTHER_PLAYER_ID)
    mass.signal_event(EventType.QUEUE_ITEMS_UPDATED, other_queue_id)
    await asyncio.gather(*tasks)

    broadcast.assert_not_awaited()
    mass.player_queues.items.assert_not_called()
