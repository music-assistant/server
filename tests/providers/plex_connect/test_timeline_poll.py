"""Tests for the timeline poll of the Plex remote control server."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from music_assistant_models.enums import EventType
from music_assistant_models.event import MassEvent

from music_assistant.providers.plex_connect.server import PlexRemoteControlServer
from tests.common import bind_queue_id, use_queue_id_binding

PLAYER_ID = "player1"


def _server() -> tuple[PlexRemoteControlServer, str]:
    """
    Return a remote control server for PLAYER_ID, without HTTP, and the id of its queue.

    The timeline it answers with and its broadcast to subscribers are stand-ins.
    """
    provider = MagicMock()
    provider.instance_id = "plex_connect_instance_1"
    use_queue_id_binding(provider.mass.player_queues)
    queue_id = bind_queue_id(provider.mass.player_queues, PLAYER_ID)
    server = PlexRemoteControlServer(provider, port=0, ma_player_id=PLAYER_ID)
    server._build_timeline_xml = AsyncMock(return_value="<MediaContainer/>")  # type: ignore[method-assign]
    server._broadcast_timeline = AsyncMock()  # type: ignore[method-assign]
    return server, queue_id


def _poll(query: dict[str, str]) -> Any:
    request = Mock()
    request.query = query
    request.headers = {}
    return request


async def test_poll_without_wait_answers_at_once() -> None:
    """A poll with wait=0 gets the timeline right away."""
    server, _queue_id = _server()

    response = await asyncio.wait_for(server.handle_poll(_poll({"wait": "0"})), 1)

    assert response.status == 200


async def test_long_poll_waits_for_a_change_of_the_timeline() -> None:
    """A poll with wait=1 is answered once the player or its queue changes, not before."""
    server, queue_id = _server()

    poll = asyncio.ensure_future(server.handle_poll(_poll({"wait": "1", "commandID": "5"})))
    await asyncio.sleep(0.05)
    assert not poll.done()

    await server._handle_state_event(MassEvent(EventType.QUEUE_TIME_UPDATED, queue_id, 12))
    response = await asyncio.wait_for(poll, 1)

    assert response.status == 200
    server._build_timeline_xml.assert_awaited_once_with(  # type: ignore[attr-defined]
        include_metadata=False, command_id="5"
    )


async def test_long_poll_is_answered_after_the_timeout() -> None:
    """A poll with wait=1 gets the timeline after the timeout when nothing changes."""
    server, _queue_id = _server()

    with patch("music_assistant.providers.plex_connect.server.POLL_WAIT_TIMEOUT", 0.05):
        response = await asyncio.wait_for(server.handle_poll(_poll({"wait": "1"})), 1)

    assert response.status == 200


async def test_long_poll_is_answered_when_the_server_stops() -> None:
    """A held poll does not keep the server from stopping."""
    server, _queue_id = _server()

    poll = asyncio.ensure_future(server.handle_poll(_poll({"wait": "1"})))
    await asyncio.sleep(0.05)
    await server.stop()

    response = await asyncio.wait_for(poll, 1)
    assert response.status == 200
