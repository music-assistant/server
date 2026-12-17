"""Tests for the Snapcast control script that passes Snapcast controls on to Music Assistant."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import MagicMock

import pytest

from music_assistant.providers.snapcast import control
from music_assistant.providers.snapcast.control import MusicAssistantControl


def _control(monkeypatch: pytest.MonkeyPatch) -> tuple[MusicAssistantControl, MagicMock]:
    """Return a control script for queue living_room, with its requests to the server mocked."""
    # the script sets up its logger and its socket thread only when run as a script
    monkeypatch.setattr(control, "logger", logging.getLogger(__name__), raising=False)
    monkeypatch.setattr(control, "send", MagicMock())
    script = object.__new__(MusicAssistantControl)
    script.queue_id = "living_room"
    send_request = MagicMock()
    script.send_request = send_request  # type: ignore[method-assign]
    return script, send_request


@pytest.mark.parametrize(
    ("snapcast_command", "params", "api_command", "args"),
    [
        ("next", {}, "players/cmd/next", {"player_id": "living_room"}),
        ("previous", {}, "players/cmd/previous", {"player_id": "living_room"}),
        ("play", {}, "players/cmd/play", {"player_id": "living_room"}),
        ("pause", {}, "players/cmd/pause", {"player_id": "living_room"}),
        ("playPause", {}, "players/cmd/play_pause", {"player_id": "living_room"}),
        ("stop", {}, "player_queues/stop", {"queue_id": "living_room"}),
        (
            "setPosition",
            {"position": 12.0},
            "player_queues/seek",
            {"queue_id": "living_room", "position": 12.0},
        ),
    ],
)
def test_a_control_from_snapcast_runs_its_command(
    monkeypatch: pytest.MonkeyPatch,
    snapcast_command: str,
    params: dict[str, Any],
    api_command: str,
    args: dict[str, Any],
) -> None:
    """Transport buttons use the player commands; stop and seek keep using the queue."""
    script, send_request = _control(monkeypatch)

    script.handle_snapcast_request(
        {
            "id": "1",
            "method": "Plugin.Stream.Player.Control",
            "params": {"command": snapcast_command, "params": params},
        }
    )

    send_request.assert_called_once_with(api_command, **args)
