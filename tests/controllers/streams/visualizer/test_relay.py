"""Tests for the MilkDrop visualizer relay."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from music_assistant_models.enums import PlaybackState

from music_assistant.controllers.streams.visualizer.relay import RELAY_ROUTE, MilkdropRelay


def _relay(players: list[Mock], queues: dict[str, Mock] | None = None) -> MilkdropRelay:
    """Return a relay whose mass exposes the given players and their active queues."""
    provider = Mock()
    provider.mass.players.__iter__ = lambda _self: iter(players)
    provider.mass.players.get_player = Mock(
        side_effect={player.player_id: player for player in players}.get
    )
    provider.mass.player_queues.get_active_queue = Mock(side_effect=(queues or {}).get)
    provider.logger.getChild.return_value = Mock()
    return MilkdropRelay(provider)


def _player(player_id: str) -> Mock:
    """Build a player-shaped mock."""
    player = Mock()
    player.player_id = player_id
    player.display_name = player_id
    return player


def _queue(playing: bool) -> Mock:
    """Build a queue-shaped mock in the given playback state."""
    queue = Mock()
    queue.state = PlaybackState.PLAYING if playing else PlaybackState.IDLE
    return queue


def test_resolves_the_named_player() -> None:
    """Any player id resolves to that player, whatever protocol it plays over."""
    chromecast = _player("chromecast-kitchen")
    relay = _relay([_player("dlna_box"), chromecast])
    assert relay._resolve_target("chromecast-kitchen") is chromecast


def test_unknown_player_resolves_to_none() -> None:
    """A query naming no player at all is reported back rather than guessed at."""
    relay = _relay([_player("dlna_box")])
    assert relay._resolve_target("gone-away") is None


def test_no_query_auto_picks_a_playing_player() -> None:
    """With no query, a player that is playing wins over an idle one."""
    idle = _player("dlna_box")
    playing = _player("chromecast-kitchen")
    relay = _relay(
        [idle, playing],
        {"dlna_box": _queue(playing=False), "chromecast-kitchen": _queue(playing=True)},
    )
    assert relay._resolve_target(None) is playing


def test_no_query_and_nothing_playing_resolves_to_none() -> None:
    """With nothing playing there is no audio to pick up, so no target."""
    relay = _relay([_player("dlna_box")], {"dlna_box": _queue(playing=False)})
    assert relay._resolve_target(None) is None


async def _connect_viewer(
    relay: MilkdropRelay, url: str, auth: dict[str, str]
) -> tuple[list[Any], str | None]:
    """Connect one viewer and return what it received and the player id it asked for."""
    cast("Mock", relay.mass.webserver).auth.authenticate_with_token = AsyncMock(return_value=Mock())
    app = web.Application()
    app.router.add_get(RELAY_ROUTE, relay._handle_ws)
    with patch.object(relay, "_resolve_target", return_value=None) as resolve:
        async with TestClient(TestServer(app)) as client, client.ws_connect(url) as ws:
            await ws.send_json(auth)
            received = [msg.data async for msg in ws]
    return received, resolve.call_args.args[0]


@pytest.mark.parametrize(
    ("url", "auth_player", "expected"),
    [
        (RELAY_ROUTE, "remote-player", "remote-player"),
        (f"{RELAY_ROUTE}?player=local-player", "remote-player", "local-player"),
        (RELAY_ROUTE, None, None),
    ],
)
async def test_the_viewed_player_comes_from_the_url_or_the_auth_message(
    url: str, auth_player: str | None, expected: str | None
) -> None:
    """A remote viewer names its player in the auth message; a player on the URL wins."""
    auth = {"type": "auth", "token": "t"}
    if auth_player:
        auth["player"] = auth_player
    received, requested = await _connect_viewer(_relay([]), url, auth)
    assert received[0] == '{"type": "auth_ok"}'
    assert requested == expected


async def test_a_player_that_is_not_a_string_is_rejected() -> None:
    """An auth message naming its player with anything but a string is refused."""
    relay = _relay([])
    cast("Mock", relay.mass.webserver).auth.authenticate_with_token = AsyncMock(return_value=Mock())
    app = web.Application()
    app.router.add_get(RELAY_ROUTE, relay._handle_ws)
    with patch.object(relay, "_resolve_target") as resolve:
        async with TestClient(TestServer(app)) as client, client.ws_connect(RELAY_ROUTE) as ws:
            await ws.send_json({"type": "auth", "token": "t", "player": ["player1"]})
            received = [msg async for msg in ws]
            assert ws.close_code == 4001
    assert received == []
    resolve.assert_not_called()


async def test_the_relay_route_is_open_to_remote_access_until_unload() -> None:
    """The relay registers its route as a WebRTC channel and removes it when closed."""
    relay = _relay([])
    register = cast("Mock", relay.mass.webserver.register_dynamic_route)
    with patch.object(relay.taps, "close", new=AsyncMock()):
        relay.setup()
        register.assert_called_once_with(
            RELAY_ROUTE, relay._handle_ws, "GET", webrtc_channel="milkdrop_visualizer"
        )
        await relay.close()
    unregister = register.return_value
    unregister.assert_called_once_with()
