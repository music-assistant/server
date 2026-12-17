"""Tests for the playback commands a Plex controller sends to the player."""

from __future__ import annotations

from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest

from music_assistant.providers.plex_connect.playback import PlaybackMixin


class _PlaybackHandler(PlaybackMixin):
    """PlaybackMixin with the host-class attributes mocked."""

    def __init__(self) -> None:
        self.provider = Mock()
        self._ma_player_id = "player1"
        self._updating_from_plex = False
        self.play_queue_id = None
        self.play_queue_item_ids: dict[int, int] = {}
        self._broadcast_timeline = AsyncMock()  # type: ignore[method-assign]


@pytest.mark.parametrize(
    ("handler_name", "command"),
    [
        ("handle_skip_next", "cmd_next_track"),
        ("handle_skip_previous", "cmd_previous_track"),
    ],
)
async def test_a_skip_goes_through_the_player_command(handler_name: str, command: str) -> None:
    """Plex skip buttons use the player commands rather than the queue."""
    handler = _PlaybackHandler()
    mass = cast("Mock", handler.provider.mass)
    mass.players.cmd_next_track = AsyncMock()
    mass.players.cmd_previous_track = AsyncMock()
    mass.player_queues.next = AsyncMock()
    mass.player_queues.previous = AsyncMock()

    response = await getattr(handler, handler_name)(Mock())

    assert response.status == 200
    getattr(mass.players, command).assert_awaited_once_with("player1")
    other = "cmd_previous_track" if command == "cmd_next_track" else "cmd_next_track"
    getattr(mass.players, other).assert_not_called()
    mass.player_queues.next.assert_not_called()
    mass.player_queues.previous.assert_not_called()
