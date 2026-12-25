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
    CONF_STORAGE_SHARES,
)
from music_assistant.controllers.diagnostics.personal_data import get_personal_data
from music_assistant.controllers.storage.models import StorageKind, StorageLocation, StorageUsage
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
        _get_location("/data/mounts/tunes", share_name="alices_tunes", username="aliceshare"),
        _get_location("/data/mounts/nfs", server="nas.example", share="/volume1/alicenfs"),
        _get_location("/data/mounts/our", server="homenas", share="our tunes"),
        StorageLocation(
            path="/",
            name="Data",
            usage=StorageUsage.DATA,
            kind=StorageKind.LOCAL_DISK,
            available=True,
        ),
    ]
    mass_minimal.config.set(
        f"{CONF_STORAGE_SHARES}/alices_tunes",
        {"password": mass_minimal.config.encrypt_string("share-secret")},
    )
    mass_minimal.webserver = MagicMock()
    mass_minimal.webserver.auth.list_users = AsyncMock(
        return_value=[
            User(user_id="1", username="alice", role=UserRole.ADMIN, display_name="Alice Example"),
            User(user_id="2", username="admin", role=UserRole.ADMIN),
        ]
    )
    return mass_minimal


def _get_location(
    path: str,
    *,
    share_name: str | None = None,
    server: str = "alicesnas",
    share: str = "Alices Music",
    username: str | None = None,
) -> StorageLocation:
    """Return the location of a network share that could not be mounted."""
    return StorageLocation(
        path=path,
        name="Share",
        usage=StorageUsage.MEDIA,
        kind=StorageKind.NETWORK_SHARE,
        available=False,
        managed=True,
        share_name=share_name,
        server=server,
        share=share,
        username=username,
    )


async def test_player_names(mass: MusicAssistant) -> None:
    """The names of players are replaced, also of one that is gone, but no make or model."""
    provider = MockProvider("test_players", mass=cast("MagicMock", mass))
    attach_mock(provider, "own_1", "Living Room", player_id="player_1")
    attach_mock(provider, "own_2", "Test Model", player_id="player_2")
    mass.config.set(f"{CONF_PLAYERS}/player_3", {"name": "Bobs Den", "default_name": "Den Speaker"})
    mass.config.set(f"{CONF_PLAYER_PROTOCOLS}/proto_1", {"default_name": "Bobs iPad"})
    mass.config.set(f"{CONF_PLAYERS}/player_4", {"name": "Manu"})
    mass.config.set(f"{CONF_PLAYERS}/player_5", {"name": "Radio"})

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
    # a word that logs are full of does not go, whatever it names
    assert sanitize_text("the radio stopped", personal_data) == "the radio stopped"


async def test_player_settings(mass: MusicAssistant) -> None:
    """The entity that controls a player and the passwords in its setup are replaced."""
    mass.config.set(
        f"{CONF_PLAYERS}/player_1",
        {
            "values": {
                "power_control": "switch.bobs_plug",
                "password": mass.config.encrypt_string("s3same!"),
            },
            "setup_data": {"password": mass.config.encrypt_string("0pen-up")},
        },
    )
    mass.config.set(
        f"{CONF_PLAYER_PROTOCOLS}/proto_1",
        {"setup_data": {"airplay_credentials": mass.config.encrypt_string("a1b2:c3d4")}},
    )

    personal_data = await get_personal_data(mass)

    assert sanitize_text("switch.bobs_plug is off", personal_data) == (
        f"switch.{get_placeholder('entity', 'bobs_plug')} is off"
    )
    for secret in ("s3same!", "0pen-up", "a1b2:c3d4"):
        assert secret not in sanitize_text(f"rejected {secret} here", personal_data)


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
                "other_url": "http://[my-server",
            },
            "setup_data": {
                "username": "bob99",
                "password": mass.config.encrypt_string("open sesame/1"),
                "session": mass.config.encrypt_string(json_dumps({"token": "tok-1234"})),
            },
        },
    )
    mass.config.set(f"{CONF_CORE}/streams", {"values": {"publish_host": "stream.bob.example"}})
    # the URI of a media item, a version and a folder right below the root say nothing on their own
    mass.config.set(
        f"{CONF_CORE}/player_queues",
        {
            "values": {
                "autoplay_playlist": "library://playlist/1",
                "model": "gpt-4.1-mini",
                "books_path": "/audiobooks",
            }
        },
    )

    personal_data = await get_personal_data(mass)

    for private in (
        "/data/tunes/Artist",
        "music.bob.example",
        "https://feeds.example/private/bob",
        "https://feeds.example/private/bob/Artist",
        "http://[my-server",
        "BOB99",
        "bob99",
        "open sesame/1",
        "open%20sesame%2F1",
        "tok-1234",
        "stream.bob.example",
    ):
        assert private not in sanitize_text(f"It said {private} here", personal_data)
    for public in ("quality lossless", "a playlist", "gpt-4.1-mini", "/audiobooks"):
        assert sanitize_text(public, personal_data) == public
    assert "King" not in sanitize_text("cannot read /audiobooks/Stephen King", personal_data)


async def test_users_and_shares(mass: MusicAssistant) -> None:
    """The names of users and the account, server and folder of a network share are replaced."""
    personal_data = await get_personal_data(mass)

    for private in (
        "alice",
        "Alice Example",
        "aliceshare",
        "alices_tunes",
        "alicesnas",
        "Alices Music",
        "nas.example",
        "/volume1/alicenfs",
        "/data/mounts/tunes",
        "share-secret",
    ):
        assert private not in sanitize_text(f"It said {private} here", personal_data)
    warning = sanitize_text("Unable to mount network share alices_tunes: no route", personal_data)
    assert warning == (
        f"Unable to mount network share {get_placeholder('share', 'alices_tunes')}: no route"
    )
    # the path of a share goes as a whole, also when its name has a space and no capitals
    warning = sanitize_text("special device //homenas/our tunes does not exist", personal_data)
    assert warning == (
        f"special device {get_placeholder('path', '//homenas/our tunes')} does not exist"
    )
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
