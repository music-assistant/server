"""Tests for the timeline polls of Plex controllers, over HTTP."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from music_assistant_models.enums import EventType, PlaybackState
from music_assistant_models.event import MassEvent

from music_assistant.providers.plex_connect import timeline
from music_assistant.providers.plex_connect.server import PlexRemoteControlServer

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

PLAYER_ID = "player1"
# long enough to tell a held poll from one that is answered at once
HELD_SECONDS = 0.2


@pytest.fixture
def server() -> PlexRemoteControlServer:
    """Return a remote control server for an idle player."""
    provider = MagicMock()
    provider.instance_id = "plex_instance_1"
    provider.mass.players.get_player.return_value = MagicMock(group_volume=20)
    provider.mass.players.get_active_queue.return_value = MagicMock(
        state=PlaybackState.IDLE, current_item=None, shuffle_enabled=False
    )
    return PlexRemoteControlServer(provider, port=0, ma_player_id=PLAYER_ID)


@pytest.fixture
async def client(server: PlexRemoteControlServer) -> AsyncGenerator[TestClient[Any, Any]]:
    """Return an HTTP client of the remote control server."""
    async with TestClient(TestServer(server.app)) as test_client:
        yield test_client


async def _poll(client: TestClient[Any, Any], wait: str = "1", controller: str = "phone") -> str:
    """Poll the timeline as a controller and return the answer."""
    async with client.get(
        "/player/timeline/poll",
        params={"wait": wait, "commandID": "7"},
        headers={"X-Plex-Client-Identifier": controller},
    ) as response:
        assert response.status == 200
        return await response.text()


async def _held_poll(client: TestClient[Any, Any]) -> asyncio.Task[str]:
    """Start a long poll of a controller that is up to date, and check that it is held."""
    await _poll(client)
    poll = asyncio.create_task(_poll(client))
    await asyncio.sleep(HELD_SECONDS)
    assert not poll.done()
    return poll


def _set_volume(server: PlexRemoteControlServer, volume: int) -> None:
    """Change the volume of the player."""
    server.provider.mass.players.get_player.return_value.group_volume = volume  # type: ignore[attr-defined]


@pytest.mark.parametrize("updating_from_plex", [False, True])
async def test_long_poll_is_answered_when_the_player_changes(
    server: PlexRemoteControlServer, client: TestClient[Any, Any], updating_from_plex: bool
) -> None:
    """A long poll is held until the player changes, also during a command from Plex."""
    poll = await _held_poll(client)

    server._updating_from_plex = updating_from_plex
    _set_volume(server, 55)
    await server._handle_state_event(MassEvent(EventType.PLAYER_UPDATED, PLAYER_ID))

    answer = await asyncio.wait_for(poll, 5)
    assert 'volume="55"' in answer
    assert 'commandID="7"' in answer


async def test_change_between_two_long_polls_is_answered_at_once(
    server: PlexRemoteControlServer, client: TestClient[Any, Any]
) -> None:
    """Each controller hears of a change that came while it had no poll open."""
    await _poll(client, controller="phone")
    await _poll(client, controller="tablet")

    _set_volume(server, 55)
    await server._broadcast_timeline()

    for controller in ("phone", "tablet"):
        answer = await asyncio.wait_for(_poll(client, controller=controller), 5)
        assert 'volume="55"' in answer


async def test_poll_without_wait_is_answered_at_once(client: TestClient[Any, Any]) -> None:
    """A plain poll gets the current timeline, however often it is asked."""
    for _ in range(3):
        await asyncio.wait_for(_poll(client, wait="0"), 5)


@pytest.mark.parametrize(
    ("state", "hold"),
    [
        (PlaybackState.IDLE, "POLL_HOLD_SECONDS"),
        (PlaybackState.PLAYING, "POLL_HOLD_SECONDS_PLAYING"),
    ],
)
async def test_long_poll_is_answered_after_its_hold_time(
    server: PlexRemoteControlServer,
    client: TestClient[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    state: PlaybackState,
    hold: str,
) -> None:
    """Without a change a long poll is answered after a while, sooner during playback."""
    monkeypatch.setattr(timeline, "POLL_HOLD_SECONDS", 3600)
    monkeypatch.setattr(timeline, "POLL_HOLD_SECONDS_PLAYING", 3600)
    monkeypatch.setattr(timeline, hold, HELD_SECONDS * 2)
    server.provider.mass.players.get_active_queue.return_value.state = state  # type: ignore[attr-defined]

    poll = await _held_poll(client)

    await asyncio.wait_for(poll, 5)


async def test_shutdown_answers_a_held_long_poll(
    client: TestClient[Any, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The HTTP server does not wait for the hold time of a long poll when it stops."""
    monkeypatch.setattr(timeline, "POLL_HOLD_SECONDS", 3600)
    poll = await _held_poll(client)

    assert client.server.runner is not None
    await asyncio.wait_for(client.server.runner.cleanup(), 5)

    await asyncio.wait_for(poll, 5)
