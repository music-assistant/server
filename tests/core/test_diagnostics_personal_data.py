"""Tests for the collection of the personal data that diagnostics may not hold."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.provider import ProviderManifest

from music_assistant.constants import (
    CONF_CORE,
    CONF_PLAYER_PROTOCOLS,
    CONF_PLAYERS,
    CONF_PROVIDERS,
)
from music_assistant.controllers.diagnostics.personal_data import get_personal_data
from music_assistant.helpers.diagnostics import get_placeholder, sanitize_text
from music_assistant.helpers.json import json_dumps
from tests.common import MockProvider, attach_mock, use_player_registry

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

INSTANCE_ID = "test_music--aaaa"


@pytest.fixture
def mass(mass_minimal: MusicAssistant) -> MusicAssistant:
    """Provide a server with a player registry, a user and a network share."""
    use_player_registry(mass_minimal)
    mass_minimal._provider_manifests["test_music"] = MagicMock(
        spec=ProviderManifest, domain="test_music"
    )
    mass_minimal._provider_manifests["test_music"].name = "Test Music"
    mass_minimal.storage = MagicMock()
    mass_minimal.storage.get_locations.return_value = [
        MagicMock(
            managed=True, path="/data/mounts/tunes", username="aliceshare", server="nas.example"
        ),
        MagicMock(managed=False, path="/", username=None, server=None),
    ]
    mass_minimal.webserver = MagicMock()
    mass_minimal.webserver.auth.list_users = AsyncMock(
        return_value=[
            User(user_id="1", username="alice", role=UserRole.ADMIN, display_name="Alice Example"),
            User(user_id="2", username="admin", role=UserRole.ADMIN),
        ]
    )
    return mass_minimal


async def test_player_names(mass: MusicAssistant) -> None:
    """The names of players are replaced, also of one that is gone, but no make or model."""
    provider = MockProvider("test_players", mass=cast("MagicMock", mass))
    attach_mock(provider, "own_1", "Living Room", player_id="player_1")
    attach_mock(provider, "own_2", "Test Model", player_id="player_2")
    mass.config.set(f"{CONF_PLAYERS}/player_3", {"name": "Bobs Den", "default_name": "Den Speaker"})
    mass.config.set(f"{CONF_PLAYER_PROTOCOLS}/proto_1", {"default_name": "Bobs iPad"})
    mass.config.set(f"{CONF_PLAYERS}/player_4", {"name": "Manu"})

    personal_data = await get_personal_data(mass)

    living_room = get_placeholder("player", "Living Room")
    assert sanitize_text("Living Room left", personal_data) == f"{living_room} left"
    assert sanitize_text("living-room and living_room", personal_data) == (
        f"{living_room} and {living_room}"
    )
    # a name that is only a part of a word in a model is personal
    for name in ("Bobs Den", "Den Speaker", "Bobs iPad", "Manu"):
        assert sanitize_text(name, personal_data) == get_placeholder("player", name)
    assert sanitize_text("a Test Model", personal_data) == "a Test Model"


async def test_player_settings(mass: MusicAssistant) -> None:
    """The entity that controls a player and its password are replaced."""
    mass.config.set(
        f"{CONF_PLAYERS}/player_1",
        {
            "values": {
                "power_control": "switch.bobs_plug",
                "password": mass.config.encrypt_string("s3same!"),
            }
        },
    )

    personal_data = await get_personal_data(mass)

    assert sanitize_text("switch.bobs_plug is off", personal_data) == (
        f"switch.{get_placeholder('entity', 'bobs_plug')} is off"
    )
    assert "s3same!" not in sanitize_text("rejected s3same!", personal_data)


async def test_provider_names(mass: MusicAssistant) -> None:
    """The name of a provider is replaced by its id, unless it is the one of its type."""
    mass.config.set(
        f"{CONF_PROVIDERS}/{INSTANCE_ID}",
        {"instance_id": INSTANCE_ID, "name": "Bobs songs", "default_name": "Test Music [bob99]"},
    )
    mass.config.set(f"{CONF_PROVIDERS}/other", {"instance_id": "other", "name": "Test Music"})

    personal_data = await get_personal_data(mass)

    assert sanitize_text("Bobs songs", personal_data) == f"<{INSTANCE_ID}>"
    assert sanitize_text("Test Music [bob99]: failed", personal_data) == f"<{INSTANCE_ID}>: failed"
    assert "bob99" not in sanitize_text("no session of bob99", personal_data)
    assert sanitize_text("Test Music failed", personal_data) == "Test Music failed"


async def test_provider_setup(mass: MusicAssistant) -> None:
    """What a user entered to set up a provider is replaced, also when it is stored encrypted."""
    mass.config.set(
        f"{CONF_PROVIDERS}/{INSTANCE_ID}",
        {
            "instance_id": INSTANCE_ID,
            "values": {
                "music_path": "/data/tunes",
                "server_url": "https://music.bob.example:8096/",
                "feed_url": "https://feeds.example/private/bob",
                "quality": "lossless",
            },
            "setup_data": {
                "username": "bob99",
                "password": mass.config.encrypt_string("open sesame/1"),
                "session": mass.config.encrypt_string(json_dumps({"token": "tok-1234"})),
            },
        },
    )
    mass.config.set(f"{CONF_CORE}/streams", {"values": {"publish_host": "stream.bob.example"}})

    personal_data = await get_personal_data(mass)

    for private in (
        "/data/tunes/Artist",
        "music.bob.example",
        "https://feeds.example/private/bob",
        "bob99",
        "open sesame/1",
        "open%20sesame%2F1",
        "tok-1234",
        "stream.bob.example",
    ):
        assert private not in sanitize_text(f"It said {private} here", personal_data)
    assert sanitize_text("quality lossless", personal_data) == "quality lossless"


async def test_users_and_shares(mass: MusicAssistant) -> None:
    """The names of users and the account, server and folder of a network share are replaced."""
    personal_data = await get_personal_data(mass)

    for private in ("alice", "Alice Example", "aliceshare", "nas.example", "/data/mounts/tunes"):
        assert private not in sanitize_text(f"It said {private} here", personal_data)
    # a name that anyone could have says nothing about the user
    assert sanitize_text("admin signed in", personal_data) == "admin signed in"


async def test_provider_domains_stay(mass: MusicAssistant) -> None:
    """An account named after a provider does not hide where an error comes from."""
    mass.config.set(
        f"{CONF_PROVIDERS}/{INSTANCE_ID}",
        {"instance_id": INSTANCE_ID, "setup_data": {"username": "test_music"}},
    )

    personal_data = await get_personal_data(mass)

    text = 'File "music_assistant/providers/test_music/player.py", line 1'
    assert sanitize_text(text, personal_data) == text
