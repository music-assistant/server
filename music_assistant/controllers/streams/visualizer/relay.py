"""
WebSocket relay serving the frames of the visualizer source to viewers.

Fans the frames of a player (see tap.py) out to browsers and apps over a route
on the MA webserver. Remote access clients reach the same route over a
ws:visualizer:<unique id> data channel. README.md describes the wire format.
"""

from __future__ import annotations

import asyncio
import struct
from collections import deque
from contextlib import suppress
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from aiohttp import WSMsgType, web
from music_assistant_models.auth import Scope
from music_assistant_models.enums import PlaybackState
from orjson import dumps, loads

from music_assistant.controllers.webserver.helpers.auth_middleware import has_player_access
from music_assistant.controllers.webserver.helpers.ws_handshake import WebsocketHandshake

from .features import FEATURE_RATE, FEATURE_TYPES, SPECTRUM_BANDS, features_available
from .messages import (
    VisualizerColors,
    VisualizerFrame,
    VisualizerMessage,
    VisualizerTrack,
    VisualizerType,
)
from .tap import server_now_us

if TYPE_CHECKING:
    import logging
    from collections.abc import Callable

    from music_assistant_models.auth import User

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player

    from .tap import VisualizerSource

RELAY_ROUTE: Final = "/visualizer"
RELAY_WEBRTC_CHANNEL: Final = "visualizer"
# What a viewer that names no types gets.
DEFAULT_TYPES: Final = (VisualizerType.WAVEFORM, VisualizerType.BEAT, VisualizerType.COLOR)
# The numbers of the Sendspin visualizer role; waveform is ours, on a number that is reserved there.
FRAME_TAGS: Final = {
    VisualizerType.LOUDNESS: 16,
    VisualizerType.BEAT: 17,
    VisualizerType.SPECTRUM: 19,
    VisualizerType.PEAK: 20,
    VisualizerType.WAVEFORM: 22,
}
# Ceiling on one viewer's outbound queue. A viewer that joins gets the whole lead at once, with
# every beat of the rest of the track: thousands in a mix of half an hour.
VIEWER_QUEUE_FRAMES: Final = 16384


def wire_message(message: VisualizerMessage) -> bytes | str:
    """Return a message as it travels to a viewer: a frame as bytes, any other as JSON text."""
    if isinstance(message, VisualizerFrame):
        return struct.pack(">Bq", FRAME_TAGS[message.type], message.timestamp_us) + message.data
    if isinstance(message, VisualizerColors):
        return dumps({"type": "color", "payload": message.palette}).decode()
    if isinstance(message, VisualizerTrack):
        # the curves are bytes, and travel as lists of numbers
        return dumps({"type": "track", "payload": message}, default=list).decode()
    if message.playing:
        payload = {"sample_rate": message.sample_rate}
        return dumps({"type": "stream/clear", "payload": payload}).decode()
    return '{"type": "stream/end"}'


class Viewer(NamedTuple):
    """Who watches, and what."""

    user: User
    # the token the user signed in with, if any
    token_id: str | None
    player_id: str
    types: list[VisualizerType]


class ViewerQueue:
    """
    Outbound queue for one viewer.

    Bounded so a stalled browser cannot pile up frames, but control messages
    (stream/clear, stream/end) are never dropped: losing one would leave the
    viewer animating stale audio after a seek or track change.
    """

    def __init__(self, capacity: int = VIEWER_QUEUE_FRAMES) -> None:
        """
        Initialize the queue.

        :param capacity: Maximum number of pending items before eviction kicks in.
        """
        self._items: deque[bytes | str] = deque()
        self._capacity = capacity
        self._wakeup = asyncio.Event()

    def push(self, item: bytes | str) -> None:
        """Enqueue an item, evicting the oldest frame when full."""
        if len(self._items) >= self._capacity:
            for index, queued in enumerate(self._items):
                if isinstance(queued, bytes):
                    del self._items[index]
                    break
            else:
                self._items.popleft()
        self._items.append(item)
        self._wakeup.set()

    async def get(self) -> bytes | str:
        """Wait for and return the next item."""
        while not self._items:
            self._wakeup.clear()
            await self._wakeup.wait()
        return self._items.popleft()


class VisualizerRelay:
    """WebSocket relay serving the frames of the visualizer source to viewers."""

    def __init__(
        self, mass: MusicAssistant, logger: logging.Logger, source: VisualizerSource
    ) -> None:
        """
        Initialize the relay.

        :param mass: The MusicAssistant instance.
        :param logger: Logger of the streams controller this relay belongs to.
        :param source: The source of the frames.
        """
        self.mass = mass
        self.logger = logger.getChild("visualizer")
        self._source = source
        # A rejected viewer gives up, so the log tells why: it shows no picture and no reason.
        self._handshake = WebsocketHandshake(mass, self.logger, "visualizer")
        self._unregister: Callable[[], None] | None = None
        self._sessions: set[web.WebSocketResponse] = set()

    def setup(self) -> None:
        """Register the WebSocket route on the MA webserver."""
        self._unregister = self.mass.webserver.register_dynamic_route(
            RELAY_ROUTE, self.handle_ws, "GET", webrtc_channel=RELAY_WEBRTC_CHANNEL
        )

    async def close(self) -> None:
        """Unregister the route and close live viewers."""
        if self._unregister is not None:
            self._unregister()
            self._unregister = None
        # Close viewers explicitly: on a reload they would otherwise
        # freeze on a dead route until they happened to reconnect.
        for ws in list(self._sessions):
            with suppress(Exception):
                await ws.close()

    async def handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        """Serve one viewer: stream the frames of the player it watches until it leaves."""
        ws = web.WebSocketResponse(heartbeat=25)
        await ws.prepare(request)
        self._sessions.add(ws)
        try:
            if (viewer := await self._sign_in(request, ws)) is not None:
                with self.mass.webserver.route_connection(ws, viewer.user, viewer.token_id):
                    await self._serve_session(ws, viewer.player_id, viewer.types)
        finally:
            self._sessions.discard(ws)
            if not ws.closed:
                await ws.close()
        return ws

    async def _sign_in(self, request: web.Request, ws: web.WebSocketResponse) -> Viewer | None:
        """
        Sign a viewer in and find out what it wants to watch.

        The player and the types are on the URL or, for remote access, in the auth
        message; the URL wins.

        :param request: The incoming HTTP request.
        :param ws: The prepared WebSocket response.
        :return: The viewer, None when it was refused.
        """
        signed_in = await self._handshake.sign_in(
            request, ws, Scope.PLAYERS_READ, "Not allowed to see players"
        )
        if signed_in is None:
            return None
        user, auth = signed_in
        player_id = request.query.get("player") or auth.get("player")
        if player_id is not None and not isinstance(player_id, str):
            await self._handshake.reject(request, ws, "Player must be a string")
            return None
        url_types = request.query.get("types")
        types = url_types.split(",") if url_types else auth.get("types")
        if types is not None and not isinstance(types, list):
            await self._handshake.reject(request, ws, "Types must be a list")
            return None
        if auth:
            await ws.send_str('{"type": "auth_ok"}')
        target = self._resolve_target(user, player_id)
        if target is None:
            self.logger.warning("No player to visualize for %s", player_id or "any player")
            await ws.send_str('{"type": "error", "message": "no such player"}')
            return None
        self.logger.debug("Viewer session: query=%r -> target %s", player_id, target.name)
        token = auth.get("token")
        return Viewer(
            user=user,
            token_id=await self.mass.webserver.auth.get_token_id_from_token(str(token))
            if token
            else None,
            player_id=target.player_id,
            types=[
                kind
                for kind in VisualizerType
                if kind in (types or DEFAULT_TYPES)
                and (kind not in FEATURE_TYPES or features_available())
            ],
        )

    async def _serve_session(
        self, ws: web.WebSocketResponse, player_id: str, types: list[VisualizerType]
    ) -> None:
        """
        Pump messages to a viewer and answer its time-sync pings.

        :param ws: The connection of the viewer.
        :param player_id: The player it watches.
        :param types: What it gets of that player.
        """
        await ws.send_str(_stream_start(types))
        queue = ViewerQueue()

        async def pump() -> None:
            while True:
                item = await queue.get()
                if isinstance(item, str):
                    await ws.send_str(item)
                else:
                    await ws.send_bytes(item)

        unsubscribe = self._source.subscribe(
            player_id, types, lambda message: queue.push(wire_message(message))
        )
        pump_task = asyncio.create_task(pump())
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                # A malformed frame from an (authenticated) client must not read
                # as a server crash: log it and keep the session alive.
                try:
                    data = loads(msg.data)
                    await self._handle_client_message(ws, data)
                except ValueError, KeyError, TypeError:
                    self.logger.debug("Ignoring malformed viewer message", exc_info=True)
                    continue
                if data.get("type") == "client/goodbye":
                    break
        finally:
            unsubscribe()
            pump_task.cancel()
            # The pump raises if the socket died mid-send; awaiting it here keeps
            # that from surfacing later as "Task exception was never retrieved".
            with suppress(asyncio.CancelledError, ConnectionError, RuntimeError):
                await pump_task

    async def _handle_client_message(self, ws: web.WebSocketResponse, data: dict[str, Any]) -> None:
        """Answer a single text frame from a viewer."""
        if data.get("type") == "client/time":
            now_us = server_now_us()
            await ws.send_str(
                dumps(
                    {
                        "type": "server/time",
                        "payload": {
                            "client_transmitted": data["payload"]["client_transmitted"],
                            "server_received": now_us,
                            "server_transmitted": now_us,
                        },
                    }
                ).decode()
            )

    def _resolve_target(self, user: User, query: str | None) -> Player | None:
        """
        Pick the player whose audio to visualize, out of those the user may use.

        :param user: The user behind the viewer.
        :param query: MA player id of the viewed player. A player that is idle,
            or playing a source Music Assistant does not decode itself, is still
            a valid target: the tap produces frames as soon as there are any.
            Auto-pick applies only when no player was named at all.
        """
        if query:
            player = self.mass.players.get_player(query)
            return player if player is not None and self._may_watch(user, player) else None
        for player in self.mass.players:
            queue = self.mass.player_queues.get_active_queue(player.player_id)
            if (
                queue is not None
                and queue.state == PlaybackState.PLAYING
                and self._may_watch(user, player)
            ):
                return player
        return None

    def _may_watch(self, user: User, player: Player) -> bool:
        """Return whether a user may use a player, or it is the one in their own browser or app."""
        return has_player_access(user, player.player_id, player) or any(
            client.is_own_private_player(player.player_id)
            for client in self.mass.webserver.clients
            if client.authenticated_user and client.authenticated_user.user_id == user.user_id
        )


def _stream_start(types: list[VisualizerType]) -> str:
    """Return the message that tells a viewer what it gets."""
    visualizer: dict[str, Any] = {"types": types}
    if VisualizerType.SPECTRUM in types or VisualizerType.LOUDNESS in types:
        visualizer["rate_max"] = FEATURE_RATE
    if VisualizerType.SPECTRUM in types:
        visualizer["spectrum"] = SPECTRUM_BANDS
    return dumps({"type": "stream/start", "payload": {"visualizer": visualizer}}).decode()
