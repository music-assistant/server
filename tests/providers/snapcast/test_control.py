"""Tests for the Snapcast control script that passes Snapcast controls on to Music Assistant."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import MagicMock

import pytest

from music_assistant.constants import ATTR_SHOWN_AS, MASS_LOGO_ONLINE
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


@pytest.mark.parametrize(
    ("image", "art_url"),
    [
        ({"image": None}, None),
        ({}, None),
        (
            {"image": {"proxy_id": "cover-1"}},
            "http://192.168.1.10:8097/imageproxy/cover-1?size=512",
        ),
    ],
)
def test_the_properties_of_an_item_have_its_artwork_if_it_has_any(
    monkeypatch: pytest.MonkeyPatch, image: dict[str, Any], art_url: str | None
) -> None:
    """Snapcast gets the art url of an item with artwork, and no art url for one without."""
    script, _ = _control(monkeypatch)
    script.streamserver_ip = "192.168.1.10"
    script.streamserver_port = 8097
    track = {"uri": "test://track/1", "duration": 60, "name": "Tone", "artists": []}

    properties = script._create_properties(
        {
            "state": "playing",
            "repeat_mode": "off",
            "shuffle_enabled": False,
            "elapsed_time": 0,
            "current_index": 0,
            "current_item": {"queue_item_id": "item-1", "name": "Tone", "media_item": track}
            | image,
            "next_item": None,
        }
    )

    assert properties["metadata"]["title"] == "Tone"
    assert properties["metadata"]["artUrl"] == art_url


@pytest.mark.parametrize("shown_as", ["Music Quiz", None])
def test_the_properties_of_a_hidden_item_name_only_its_other_title(
    monkeypatch: pytest.MonkeyPatch, shown_as: str | None
) -> None:
    """Snapcast gets the other title and the logo, and the track itself once it is shown."""
    script, _ = _control(monkeypatch)
    script.streamserver_ip = "192.168.1.10"
    script.streamserver_port = 8097
    named = {"name": "Band", "sort_name": "band"}
    track = {"uri": "test://track/1", "duration": 60, "name": "Tone", "artists": [named]}
    current_item = {
        "queue_item_id": "item-1",
        "name": "Band - Tone",
        "media_item": track | {"album": named},
        "image": {"proxy_id": "cover-1"},
        "extra_attributes": {ATTR_SHOWN_AS: shown_as} if shown_as else {},
    }

    metadata = script._create_properties(
        {
            "state": "playing",
            "repeat_mode": "off",
            "shuffle_enabled": False,
            "elapsed_time": 0,
            "current_index": 0,
            "current_item": current_item,
            "next_item": None,
        }
    )["metadata"]

    assert (metadata["trackId"], metadata["duration"]) == ("test://track/1", 60)
    if shown_as:
        assert set(metadata) == {"trackId", "duration", "title", "artUrl"}
        assert (metadata["title"], metadata["artUrl"]) == ("Music Quiz", MASS_LOGO_ONLINE)
    else:
        assert metadata["title"] == "Tone"
        assert (metadata["artist"], metadata["album"]) == (["Band"], "Band")
