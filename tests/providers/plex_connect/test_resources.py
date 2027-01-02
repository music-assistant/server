"""Tests for the address a Plex app is told to reach a player on."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from aiohttp.test_utils import make_mocked_request
from defusedxml import ElementTree as DefusedET
from music_assistant_models.enums import PlaybackState

from music_assistant.providers.plex_connect.server import PlexRemoteControlServer

PORT = 32500


@pytest.mark.parametrize(
    ("headers", "address", "uri"),
    [
        ({"Host": "10.0.2.10:32500"}, "10.0.2.10", "http://10.0.2.10:32500"),
        ({"Host": "[fd00::5]:32500"}, "fd00::5", "http://[fd00::5]:32500"),
        ({}, "192.168.1.10", "http://192.168.1.10:32500"),
    ],
    ids=["other-network", "ipv6", "no-host-header"],
)
async def test_an_app_is_told_the_address_it_used(
    headers: dict[str, str], address: str, uri: str
) -> None:
    """An app on another network than the players must not get the address of their network."""
    provider = MagicMock()
    provider.instance_id = "plex_instance_1"
    provider.mass.version = "2.12.0"
    provider.mass.streams.publish_ip = "192.168.1.10"
    provider.mass.players.get_player.return_value.name = "Player A"
    provider.mass.players.get_active_queue.return_value = MagicMock(state=PlaybackState.IDLE)
    server = PlexRemoteControlServer(provider, port=PORT, ma_player_id="player1")

    response = await server.handle_resources(
        make_mocked_request("GET", "/resources", headers=headers)
    )

    assert response.text is not None
    player = DefusedET.fromstring(response.text).find("Player")
    assert player is not None
    connection = player.find("Connection")
    assert connection is not None
    assert player.get("address") == address
    assert connection.get("address") == address
    assert connection.get("uri") == uri
