"""Tests for the WebSocket through which viewers get the frames of the visualizer source."""

from __future__ import annotations

import asyncio
import json
import struct
import sys
from contextlib import asynccontextmanager
from functools import partial
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from music_assistant_models.auth import Scope, User, UserRole
from music_assistant_models.enums import PlaybackState

from music_assistant.controllers.streams.visualizer import (
    VisualizerColors,
    VisualizerFrame,
    VisualizerMessage,
    VisualizerRelay,
    VisualizerReset,
    VisualizerSource,
    VisualizerTrack,
    VisualizerType,
)
from music_assistant.controllers.streams.visualizer.relay import (
    RELAY_ROUTE,
    VIEWER_QUEUE_FRAMES,
    ViewerQueue,
    wire_message,
)
from music_assistant.controllers.webserver.controller import WebserverController
from music_assistant.controllers.webserver.helpers import auth_middleware, ws_handshake

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from aiohttp import ClientWebSocketResponse

FEATURES_AVAILABLE = "music_assistant.controllers.streams.visualizer.relay.features_available"
UNRESTRICTED = User(user_id="1", username="guest", role=UserRole.GUEST)
RESTRICTED = User(
    user_id="2", username="child", role=UserRole.USER, player_filter=["chromecast-kitchen"]
)
SPECTRUM_BANDS = {"n_disp_bins": 64, "scale": "mel", "f_min": 40, "f_max": 16000}


def _relay(players: list[Mock], queues: dict[str, Mock] | None = None) -> VisualizerRelay:
    """Return a relay whose mass exposes the given players and their active queues."""
    mass = Mock()
    mass.players.__iter__ = lambda _self: iter(players)
    mass.players.get_player = Mock(side_effect={player.player_id: player for player in players}.get)
    mass.player_queues.get_active_queue = Mock(side_effect=(queues or {}).get)
    mass.webserver.clients = set()
    mass.webserver.auth.authenticate_with_token = AsyncMock(return_value=UNRESTRICTED)
    mass.webserver.auth.get_token_id_from_token = AsyncMock(side_effect="id of {}".format)
    mass.webserver._route_connections = set()
    mass.webserver.route_connection = partial(WebserverController.route_connection, mass.webserver)
    return VisualizerRelay(mass, Mock(), Mock(spec=VisualizerSource))


def _player(player_id: str) -> Mock:
    """Build a player-shaped mock."""
    player = Mock()
    player.player_id = player_id
    player.display_name = player_id
    player.attached_protocols = {}
    return player


def _queue(playing: bool) -> Mock:
    """Build a queue-shaped mock in the given playback state."""
    queue = Mock()
    queue.state = PlaybackState.PLAYING if playing else PlaybackState.IDLE
    return queue


@asynccontextmanager
async def _connection(
    relay: VisualizerRelay, url: str = RELAY_ROUTE
) -> AsyncGenerator[ClientWebSocketResponse]:
    """Connect to the relay."""
    app = web.Application()
    app.router.add_get(RELAY_ROUTE, relay.handle_ws)
    async with (
        # a viewer that is let in where it should not be would wait for frames forever
        asyncio.timeout(10),
        TestClient(TestServer(app)) as client,
        client.ws_connect(url) as ws,
    ):
        yield ws


@asynccontextmanager
async def _viewer(
    relay: VisualizerRelay, url: str = RELAY_ROUTE, **auth: Any
) -> AsyncGenerator[ClientWebSocketResponse]:
    """Connect a viewer that sends its auth message, with the given fields next to the token."""
    async with _connection(relay, url) as ws:
        await ws.send_json({"type": "auth", "token": "t", **auth})
        yield ws


async def _started(ws: ClientWebSocketResponse) -> dict[str, Any]:
    """Return what the relay tells a viewer it gets, right after the sign-in."""
    assert await ws.receive_json(timeout=5) == {"type": "auth_ok"}
    start = await ws.receive_json(timeout=5)
    assert start["type"] == "stream/start"
    return cast("dict[str, Any]", start["payload"]["visualizer"])


def _watched(relay: VisualizerRelay) -> tuple[str, list[VisualizerType]]:
    """Return the player and the types the relay subscribed its viewer to."""
    subscribe = cast("Mock", relay._source.subscribe)
    subscribe.assert_called_once()
    player_id, types, _callback = subscribe.call_args.args
    return player_id, types


def test_resolves_the_named_player() -> None:
    """Any player id resolves to that player, whatever protocol it plays over."""
    chromecast = _player("chromecast-kitchen")
    relay = _relay([_player("dlna_box"), chromecast])
    assert relay._resolve_target(UNRESTRICTED, "chromecast-kitchen") is chromecast


def test_unknown_player_resolves_to_none() -> None:
    """A query naming no player at all is reported back rather than guessed at."""
    relay = _relay([_player("dlna_box")])
    assert relay._resolve_target(UNRESTRICTED, "gone-away") is None


def test_no_query_auto_picks_a_playing_player() -> None:
    """With no query, a player that is playing wins over an idle one."""
    idle = _player("dlna_box")
    playing = _player("chromecast-kitchen")
    relay = _relay(
        [idle, playing],
        {"dlna_box": _queue(playing=False), "chromecast-kitchen": _queue(playing=True)},
    )
    assert relay._resolve_target(UNRESTRICTED, None) is playing


def test_no_query_and_nothing_playing_resolves_to_none() -> None:
    """With nothing playing there is no audio to pick up, so no target."""
    relay = _relay([_player("dlna_box")], {"dlna_box": _queue(playing=False)})
    assert relay._resolve_target(UNRESTRICTED, None) is None


def test_the_auto_pick_passes_over_a_player_the_user_may_not_use() -> None:
    """A restricted user is shown a player of their own, whatever else plays."""
    forbidden = _player("dlna_box")
    allowed = _player("chromecast-kitchen")
    queues = {"dlna_box": _queue(playing=True), "chromecast-kitchen": _queue(playing=True)}
    relay = _relay([forbidden, allowed], queues)
    assert relay._resolve_target(UNRESTRICTED, None) is forbidden
    assert relay._resolve_target(RESTRICTED, None) is allowed
    queues["chromecast-kitchen"] = _queue(playing=False)
    assert relay._resolve_target(RESTRICTED, None) is None


def test_a_restricted_user_may_watch_the_player_in_their_own_browser() -> None:
    """The private player of a browser or app is its user's, although it is not in the filter."""
    browser = _player("browser")
    relay = _relay([browser])
    mine = Mock(authenticated_user=RESTRICTED)
    mine.is_own_private_player = Mock(side_effect=lambda player_id: player_id == "browser")
    of_someone_else = Mock(authenticated_user=UNRESTRICTED)
    of_someone_else.is_own_private_player = Mock(return_value=True)
    clients = relay.mass.webserver.clients
    clients.add(of_someone_else)
    clients.add(Mock(authenticated_user=None))
    assert relay._resolve_target(RESTRICTED, "browser") is None
    clients.add(mine)
    assert relay._resolve_target(RESTRICTED, "browser") is browser


async def test_a_player_without_access_is_answered_like_an_unknown_one() -> None:
    """A user can not find out which players there are that it may not use."""
    answers = []
    for player_id in ("dlna_box", "gone-away"):
        relay = _relay([_player("dlna_box")])
        relay.mass.webserver.auth.authenticate_with_token = AsyncMock(  # type: ignore[method-assign]
            return_value=RESTRICTED
        )
        async with _viewer(relay, player=player_id) as ws:
            answers.append(([msg.data async for msg in ws], ws.close_code))
        cast("Mock", relay._source.subscribe).assert_not_called()
    assert answers[0] == answers[1]
    assert json.loads(answers[0][0][1]) == {"type": "error", "message": "no such player"}


async def test_a_user_without_the_scope_is_refused() -> None:
    """A role that may do anything but see players does not get to watch one."""
    relay = _relay([_player("dlna_box")])
    role = cast("UserRole", "no-players")
    relay.mass.webserver.auth.authenticate_with_token = AsyncMock(  # type: ignore[method-assign]
        return_value=User(user_id="3", username="x", role=role)
    )
    scopes = frozenset(Scope) - {Scope.ALL, Scope.PLAYERS_READ}
    with patch.dict(auth_middleware._custom_role_scopes, {role: scopes}):
        async with _viewer(relay, player="dlna_box") as ws:
            assert [msg async for msg in ws] == []
            assert ws.close_code == 4001


async def test_a_viewer_through_ingress_starts_without_an_auth_message() -> None:
    """Home Assistant signed it in already, so it is not asked to and told nothing about it."""
    relay = _relay([_player("player1")])
    with (
        patch.object(ws_handshake, "is_request_from_ingress_proxy", return_value=True),
        patch.object(ws_handshake, "get_authenticated_user", AsyncMock(return_value=UNRESTRICTED)),
    ):
        async with _connection(relay, f"{RELAY_ROUTE}?player=player1") as ws:
            assert (await ws.receive_json(timeout=5))["type"] == "stream/start"
            assert _watched(relay)[0] == "player1"
            [connection] = relay.mass.webserver._route_connections
            assert (connection.user, connection.token_id) == (UNRESTRICTED, None)


async def test_the_webserver_can_end_a_viewer_whose_access_changes() -> None:
    """It knows the user and the token of a viewer for as long as that is connected."""
    relay = _relay([_player("player1")])
    connections = relay.mass.webserver._route_connections
    async with _viewer(relay, player="player1") as ws:
        await _started(ws)
        [connection] = connections
        assert (connection.user, connection.token_id) == (UNRESTRICTED, "id of t")
        closing = asyncio.create_task(connection.ws.close())
        assert [msg async for msg in ws] == []
        # not the code of a refusal, so that the viewer signs in again
        assert ws.close_code == 1000
        await closing
    assert not connections
    cast("Mock", relay._source.subscribe).return_value.assert_called_once_with()


@pytest.mark.parametrize(
    ("url", "auth_player", "expected"),
    [
        (RELAY_ROUTE, "remote-player", "remote-player"),
        (f"{RELAY_ROUTE}?player=local-player", "remote-player", "local-player"),
        (RELAY_ROUTE, None, "playing-player"),
    ],
)
async def test_the_viewed_player_comes_from_the_url_or_the_auth_message(
    url: str, auth_player: str | None, expected: str
) -> None:
    """A remote viewer names its player in the auth message; a player on the URL wins."""
    players = [_player(name) for name in ("remote-player", "local-player", "playing-player")]
    relay = _relay(players, {"playing-player": _queue(playing=True)})
    async with _viewer(relay, url, **({"player": auth_player} if auth_player else {})) as ws:
        await _started(ws)
        assert _watched(relay)[0] == expected


@pytest.mark.parametrize("wanted", [{"player": ["player1"]}, {"types": "waveform"}, {"types": 7}])
async def test_a_wish_that_is_not_of_the_right_kind_is_rejected(wanted: dict[str, Any]) -> None:
    """An auth message with a player or types of the wrong kind is refused."""
    relay = _relay([_player("player1")])
    async with _viewer(relay, **wanted) as ws:
        assert [msg async for msg in ws] == []
        assert ws.close_code == 4001
    cast("Mock", relay._source.subscribe).assert_not_called()


@pytest.mark.parametrize(
    ("url", "auth_types", "expected"),
    [
        ("", None, {"types": ["waveform", "beat", "color"]}),
        ("&types=beat,laser", ["loudness"], {"types": ["beat"]}),
        ("&types=track,beat", None, {"types": ["beat", "track"]}),
        ("", ["peak", "nonsense", 3], {"types": ["peak"]}),
        ("", ["loudness"], {"types": ["loudness"], "rate_max": 30}),
        (
            "&types=spectrum,waveform",
            None,
            {"types": ["waveform", "spectrum"], "rate_max": 30, "spectrum": SPECTRUM_BANDS},
        ),
    ],
)
async def test_a_viewer_is_told_and_given_the_types_it_asks_for(
    url: str, auth_types: list[Any] | None, expected: dict[str, Any]
) -> None:
    """The types come from the URL or the auth message, and unknown ones are left out."""
    relay = _relay([_player("player1")])
    auth = {"types": auth_types} if auth_types else {}
    with patch(FEATURES_AVAILABLE, return_value=True):
        async with _viewer(relay, f"{RELAY_ROUTE}?player=player1{url}", **auth) as ws:
            assert await _started(ws) == expected
            assert _watched(relay) == ("player1", expected["types"])


async def test_a_server_without_aiosendspin_offers_what_it_can_make() -> None:
    """The types that take aiosendspin are left out, so a viewer knows not to wait for them."""
    relay = _relay([_player("player1")])
    with patch.dict(sys.modules, {"aiosendspin": None}):
        async with _viewer(relay, player="player1", types=[*VisualizerType]) as ws:
            assert await _started(ws) == {"types": ["waveform", "beat", "color", "track"]}


async def test_a_viewer_gets_the_messages_of_the_source() -> None:
    """Each message of the source travels as the README documents it, in the order it came."""
    relay = _relay([_player("player1")])
    async with _viewer(relay, player="player1") as ws:
        await _started(ws)
        callback = cast("Mock", relay._source.subscribe).call_args.args[2]
        callback(VisualizerReset(playing=True, sample_rate=48000))
        callback(VisualizerFrame(VisualizerType.WAVEFORM, 1_234_567, b"\x80" * 1024))
        callback(VisualizerColors({"primary": [1, 2, 3], "accent": None}))
        callback(VisualizerTrack(start_us=5, duration=215.3, key="F#", energy=b"\x00\xff"))
        callback(VisualizerReset(playing=False, sample_rate=None))
        clear = await ws.receive_json(timeout=5)
        assert clear == {"type": "stream/clear", "payload": {"sample_rate": 48000}}
        frame = await ws.receive_bytes(timeout=5)
        assert struct.unpack(">Bq", frame[:9]) == (22, 1_234_567)
        assert frame[9:] == b"\x80" * 1024
        color = await ws.receive_json(timeout=5)
        assert color == {"type": "color", "payload": {"primary": [1, 2, 3], "accent": None}}
        track = await ws.receive_json(timeout=5)
        assert track["type"] == "track"
        assert track["payload"] == {
            "start_us": 5,
            "duration": 215.3,
            "bpm": None,
            "beats_per_bar": None,
            "key": "F#",
            "mode": None,
            "energy": [0, 255],
            "bass": None,
            "vocals": None,
        }
        assert await ws.receive_json(timeout=5) == {"type": "stream/end"}


async def test_a_viewer_learns_the_clock_and_leaves() -> None:
    """The relay answers a time request, and lets go of the source when the viewer is gone."""
    relay = _relay([_player("player1")])
    async with _viewer(relay, player="player1") as ws:
        await _started(ws)
        await ws.send_str("no json")
        await ws.send_json({"type": "client/time", "payload": {"client_transmitted": 5}})
        answer = await ws.receive_json(timeout=5)
        assert answer["type"] == "server/time"
        assert answer["payload"]["client_transmitted"] == 5
        assert answer["payload"]["server_received"] <= answer["payload"]["server_transmitted"]
        await ws.send_json({"type": "client/goodbye"})
        assert [msg async for msg in ws] == []
    cast("Mock", relay._source.subscribe).return_value.assert_called_once_with()


@pytest.mark.parametrize(
    ("kind", "tag"),
    [("loudness", 16), ("beat", 17), ("spectrum", 19), ("peak", 20), ("waveform", 22)],
)
def test_frames_carry_the_number_of_their_type(kind: str, tag: int) -> None:
    """The numbers are part of the wire format, and those of Sendspin where it has the type."""
    packed = wire_message(VisualizerFrame(VisualizerType(kind), -1, b"\x07"))
    assert packed == struct.pack(">Bq", tag, -1) + b"\x07"


async def test_the_route_is_open_to_remote_access_until_the_relay_closes() -> None:
    """The relay registers its route as a WebRTC channel, and closing ends its viewers."""
    relay = _relay([_player("player1")])
    register = cast("Mock", relay.mass.webserver.register_dynamic_route)
    relay.setup()
    register.assert_called_once_with(
        "/visualizer", relay.handle_ws, "GET", webrtc_channel="visualizer"
    )
    async with _viewer(relay, player="player1") as ws:
        await _started(ws)
        closing = asyncio.create_task(relay.close())
        assert [msg async for msg in ws] == []
        await closing
    register.return_value.assert_called_once_with()


async def test_a_viewer_loses_nothing_of_what_it_gets_at_once_when_it_joins() -> None:
    """The lead of every type and the beats of a long mix fit in the queue of a viewer."""
    messages: list[VisualizerMessage] = [VisualizerReset(playing=True, sample_rate=48000)]
    # six seconds of every type, and half an hour of a fast mix
    messages += [VisualizerFrame(VisualizerType.WAVEFORM, i, bytes(1024)) for i in range(6 * 47)]
    messages += [VisualizerFrame(VisualizerType.SPECTRUM, i, bytes(128)) for i in range(6 * 30)]
    messages += [VisualizerFrame(VisualizerType.LOUDNESS, i, bytes(2)) for i in range(6 * 30)]
    messages += [VisualizerFrame(VisualizerType.BEAT, i, bytes(1)) for i in range(30 * 200)]

    def join(_player_id: str, _types: Any, callback: Any) -> Mock:
        for message in messages:
            callback(message)
        return Mock()

    relay = _relay([_player("player1")])
    cast("Mock", relay._source.subscribe).side_effect = join
    async with _viewer(relay, player="player1") as ws:
        await _started(ws)
        received = [(await ws.receive(timeout=5)).data for _ in messages]
    assert received == [wire_message(message) for message in messages]


def test_a_stalled_viewer_holds_a_bounded_number_of_frames() -> None:
    """A viewer that reads nothing never makes the source wait, and does not pile up frames."""
    queue = ViewerQueue()
    for index in range(VIEWER_QUEUE_FRAMES + 500):
        queue.push(index.to_bytes(4))
    assert len(queue._items) == VIEWER_QUEUE_FRAMES
    # the oldest are the ones that go
    assert queue._items[0] == (500).to_bytes(4)


def test_viewer_queue_evicts_oldest_binary_frame_when_full() -> None:
    """A stalled viewer loses frames, and still learns that they no longer apply."""
    queue = ViewerQueue(capacity=2)
    queue.push(b"first")
    queue.push(b"second")
    queue.push('{"type": "stream/clear"}')
    drained = [queue._items[index] for index in range(len(queue._items))]
    assert drained == [b"second", '{"type": "stream/clear"}']


def test_viewer_queue_evicts_control_only_when_no_binary_left() -> None:
    """Control messages are kept while any frame can be dropped instead."""
    queue = ViewerQueue(capacity=2)
    queue.push('{"type": "stream/start"}')
    queue.push('{"type": "stream/clear"}')
    queue.push(b"frame")
    drained = [queue._items[index] for index in range(len(queue._items))]
    assert len(drained) == 2
    assert '{"type": "stream/clear"}' in drained
