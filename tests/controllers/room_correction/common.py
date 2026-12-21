"""Doubles and helpers the room correction session tests share."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import orjson
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from music_assistant_models.auth import UserRole
from music_assistant_models.enums import EventType, PlaybackState
from music_assistant_models.room_correction import (
    RoomCorrectionCapture,
    RoomCorrectionCapturePlatform,
)

from music_assistant.controllers.room_correction.constants import CAPTURE_ROUTE

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    import pytest
    from aiohttp import ClientWebSocketResponse
    from music_assistant_models.event import MassEvent
    from music_assistant_models.room_correction import RoomCorrectionSession as SessionModel

    from music_assistant.controllers.room_correction.controller import RoomCorrectionController
    from music_assistant.controllers.room_correction.session import RoomCorrectionSession
    from music_assistant.mass import MusicAssistant


PLAYER_ID = "player-1"


ORIGINAL_VOLUME = 30


class FakeCapture:
    """Capture client double that records silence and keeps what the server sends."""

    def __init__(self) -> None:
        """Initialize the double."""
        self.connected = True
        self.platform = RoomCorrectionCapturePlatform.ANDROID
        self.model = "Pixel 8"
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    def snapshot(self) -> RoomCorrectionCapture:
        """Return the client as the session sends it."""
        return RoomCorrectionCapture(
            connected=self.connected, platform=self.platform, model=self.model
        )

    async def send(self, message: dict[str, Any]) -> None:
        """Keep a sent message as the client receives it."""
        self.sent.append(orjson.loads(orjson.dumps(message)))

    def disconnect(self) -> None:
        """Mark the double as gone."""
        self.connected = False

    async def close(self) -> None:
        """Close the double."""
        self.closed = True


class PlayerDouble(SimpleNamespace):
    """A player that reports what its state holds."""

    @property
    def playback_state(self) -> PlaybackState:
        """Return the playback state the player published."""
        return cast("PlaybackState", self.state.playback_state)


async def start_session(
    controller: RoomCorrectionController, capture: FakeCapture | None = None, **kwargs: Any
) -> RoomCorrectionSession:
    """Start a session with a capture client attached, ending the one the player has."""
    data = await controller.start_session(PLAYER_ID, **{"replace": True, **kwargs})
    session = controller.sessions[data.session_id]
    await session.attach_capture(capture or FakeCapture())  # type: ignore[arg-type]
    return session


def next_event(
    mass: MusicAssistant, wanted: Callable[[SessionModel], bool]
) -> asyncio.Future[SessionModel]:
    """Return a future of the next session event whose session fits."""
    found: asyncio.Future[SessionModel] = asyncio.get_running_loop().create_future()

    def _on_update(event: MassEvent) -> None:
        if not found.done() and wanted(event.data):
            found.set_result(event.data)
            unsubscribe()

    unsubscribe = mass.subscribe(_on_update, EventType.ROOM_CORRECTION_SESSION_UPDATED)
    return found


def capture_hello(session_id: str, **changes: Any) -> dict[str, Any]:
    """Return the hello of a capture client, with the given fields changed."""
    return {
        "type": "hello",
        "session_id": session_id,
        "sample_rate": 48000,
        "channels": 1,
        "format": "f32le",
        "platform": "android",
        "device": {"model": "Pixel 8"},
        **changes,
    }


@asynccontextmanager
async def capture_server(
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    role: UserRole | None = UserRole.ADMIN,
    player_filter: list[str] | None = None,
) -> AsyncIterator[TestClient[Any, Any]]:
    """
    Serve the capture route to a user of a role, None for a token that names no user.

    :param controller: The room correction controller.
    :param monkeypatch: Replaces the token check.
    :param role: The role of the user.
    :param player_filter: The players the user is limited to, none means all of them.
    """
    user = (
        None
        if role is None
        else SimpleNamespace(role=role, username="someone", player_filter=player_filter or [])
    )
    monkeypatch.setattr(
        controller.mass.webserver.auth, "authenticate_with_token", AsyncMock(return_value=user)
    )
    app = web.Application()
    app.router.add_get(CAPTURE_ROUTE, controller._handle_capture)
    async with TestClient(TestServer(app)) as client:
        yield client


async def connect_capture(
    client: TestClient[Any, Any], hello: dict[str, Any] | None
) -> ClientWebSocketResponse:
    """Open a capture connection, log in and say hello unless there is none to say."""
    ws = await client.ws_connect(CAPTURE_ROUTE)
    await ws.send_json({"type": "auth", "token": "token"})
    if hello is not None:
        await ws.send_json(hello)
    return ws


def add_second_player(
    mass: MusicAssistant, player: PlayerDouble, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Let the server know a second player, "player-2", that is like the first."""
    other = PlayerDouble(
        **vars(player) | {"player_id": "player-2", "state": SimpleNamespace(**vars(player.state))}
    )
    get_player = mass.players.get_player
    monkeypatch.setattr(
        mass.players,
        "get_player",
        lambda player_id, *args, **kwargs: (
            other if player_id == "player-2" else get_player(player_id, *args, **kwargs)
        ),
    )
