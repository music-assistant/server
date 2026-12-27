"""Tests for the timeline poll of the Plex remote control server."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from music_assistant_models.enums import EventType
from music_assistant_models.event import MassEvent
from plexapi.playqueue import PlayQueue

from music_assistant.providers.plex_connect import queue_sync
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


def _poll(query: dict[str, str], client_id: str | None = None) -> Any:
    request = Mock()
    request.query = query
    request.headers = {"X-Plex-Client-Identifier": client_id} if client_id else {}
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


async def test_change_between_two_polls_answers_the_next_poll_at_once() -> None:
    """A change while no poll of a controller is held is answered by its next poll."""
    server, queue_id = _server()
    first = asyncio.ensure_future(server.handle_poll(_poll({"wait": "1"}, "plexamp")))
    await asyncio.wait_for(first, 1)

    # e.g. the last of several quick volume changes, after the answer and before the next poll
    await server._handle_state_event(MassEvent(EventType.PLAYER_UPDATED, PLAYER_ID))
    response = await asyncio.wait_for(server.handle_poll(_poll({"wait": "1"}, "plexamp")), 1)
    assert response.status == 200

    # with nothing new since that answer, the next poll waits again
    held = asyncio.ensure_future(server.handle_poll(_poll({"wait": "1"}, "plexamp")))
    await asyncio.sleep(0.05)
    assert not held.done()
    await server._handle_state_event(MassEvent(EventType.QUEUE_TIME_UPDATED, queue_id, 12))
    await asyncio.wait_for(held, 1)


async def test_queue_rebuild_answers_held_polls_with_the_new_queue() -> None:
    """A held poll learns the new Plex play queue once it is created, not only the MA change."""
    server, _queue_id = _server()
    player_queues: Any = server.provider.mass.player_queues
    player_queues.get = Mock(return_value=SimpleNamespace(current_index=0))
    player_queues.items = Mock(return_value=[SimpleNamespace(media_item=n) for n in range(2)])
    server.plex_server = Mock(fetchItem=lambda key: key)
    server.play_queue_id = "11"
    answered_queue_ids: list[str | None] = []

    def build_timeline(**_kwargs: Any) -> str:
        answered_queue_ids.append(server.play_queue_id)
        return "<MediaContainer/>"

    server._build_timeline_xml = AsyncMock(side_effect=build_timeline)  # type: ignore[method-assign]
    created = SimpleNamespace(
        playQueueID=88,
        playQueueVersion=1,
        playQueueTotalCount=2,
        playQueueSelectedItemID=500,
        playQueueSelectedItemOffset=0,
        items=[SimpleNamespace(key=f"/m/{n}", playQueueItemID=500 + n) for n in range(2)],
    )

    poll = asyncio.ensure_future(server.handle_poll(_poll({"wait": "1"})))
    await asyncio.sleep(0.05)
    with (
        patch.object(queue_sync, "plex_key_for_item", side_effect=lambda n, _id: f"/m/{n}"),
        patch.object(PlayQueue, "create", return_value=created),
    ):
        await server._create_plex_playqueue_from_ma()

    await asyncio.wait_for(poll, 1)
    assert answered_queue_ids == ["88"]
    assert server.play_queue_item_ids == {0: 500, 1: 501}


async def test_long_poll_of_a_synced_player_wakes_on_the_leader_queue() -> None:
    """A synced player shows the leader's queue, so a change of that queue answers its poll."""
    server, _queue_id = _server()
    players: Any = server.provider.mass.players
    players.get_player = Mock(return_value=SimpleNamespace(player_id=PLAYER_ID))
    players.get_active_queue = Mock(return_value=SimpleNamespace(queue_id="leader_queue"))

    poll = asyncio.ensure_future(server.handle_poll(_poll({"wait": "1"})))
    await asyncio.sleep(0.05)
    assert not poll.done()

    await server._handle_state_event(MassEvent(EventType.QUEUE_UPDATED, "leader_queue"))
    response = await asyncio.wait_for(poll, 1)

    assert response.status == 200
