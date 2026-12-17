"""Tests for the Music Assistant events the Plex remote control server follows."""

from __future__ import annotations

import asyncio
from types import CoroutineType, MethodType
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from music_assistant_models.enums import EventType

from music_assistant.mass import MusicAssistant
from music_assistant.providers.plex_connect.server import PlexRemoteControlServer
from tests.common import bind_queue_id, use_queue_id_binding

PLAYER_ID = "player1"
OTHER_PLAYER_ID = "player2"


async def _started_server() -> tuple[PlexRemoteControlServer, MagicMock, list[str]]:
    """
    Start a remote control server for PLAYER_ID on the server's event bus, without HTTP.

    :return: The server, its mass, and the names of the handlers it started a task for.
    """
    mass = MagicMock()
    mass.closing = False
    mass.loop = asyncio.get_running_loop()
    mass._subscribers = set()
    mass.subscribe = MethodType(MusicAssistant.subscribe, mass)
    mass.signal_event = MethodType(MusicAssistant.signal_event, mass)
    use_queue_id_binding(mass.player_queues)
    mass.player_queues.items.return_value = []
    handled: list[str] = []

    def create_task(coro: CoroutineType[Any, Any, Any], **_kwargs: Any) -> None:
        handled.append(coro.__name__)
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
    handled.clear()
    return server, mass, handled


async def test_events_of_a_queue_that_got_its_id_after_the_start_are_handled() -> None:
    """The queue of the player gets its id once the server runs; its events still reach it."""
    _server, mass, handled = await _started_server()
    queue_id = bind_queue_id(mass.player_queues, PLAYER_ID)

    mass.signal_event(EventType.QUEUE_UPDATED, queue_id)
    mass.signal_event(EventType.QUEUE_TIME_UPDATED, queue_id)
    mass.signal_event(EventType.QUEUE_ITEMS_UPDATED, queue_id)
    mass.signal_event(EventType.PLAYER_UPDATED, PLAYER_ID)
    await asyncio.sleep(0)

    assert handled == [
        "_handle_state_event",
        "_handle_state_event",
        "_handle_queue_items_updated",
        "_handle_state_event",
    ]


async def test_events_of_another_player_and_its_queue_start_no_task() -> None:
    """The events of another player and of its queue are dropped before any task is made."""
    _server, mass, handled = await _started_server()
    bind_queue_id(mass.player_queues, PLAYER_ID)
    other_queue_id = bind_queue_id(mass.player_queues, OTHER_PLAYER_ID)

    mass.signal_event(EventType.QUEUE_UPDATED, other_queue_id)
    mass.signal_event(EventType.QUEUE_TIME_UPDATED, other_queue_id)
    mass.signal_event(EventType.QUEUE_ITEMS_UPDATED, other_queue_id)
    mass.signal_event(EventType.PLAYER_UPDATED, OTHER_PLAYER_ID)
    await asyncio.sleep(0)

    assert handled == []
