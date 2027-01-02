"""Tests for the playlist folders and nested series of the test provider."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from music_assistant_models.media_items import MediaCollection

from music_assistant.constants import CONF_LOG_LEVEL, CONF_PROVIDERS
from music_assistant.providers.test import (
    CONF_KEY_NUM_AUDIOBOOKS,
    CONF_KEY_NUM_PLAYLISTS,
    SUPPORTED_FEATURES,
)
from music_assistant.providers.test import TestProvider as FakeMusicProvider

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

INSTANCE_ID = "test--1"


@pytest.fixture(name="provider")
def provider_fixture(music_mass: MusicAssistant) -> FakeMusicProvider:
    """Return the test provider with six playlists and three audiobooks besides the nested ones."""
    music_mass.config.set(f"{CONF_PROVIDERS}/{INSTANCE_ID}", {"domain": "test"})
    values = {
        CONF_LOG_LEVEL: "GLOBAL",
        CONF_KEY_NUM_PLAYLISTS: 6,
        CONF_KEY_NUM_AUDIOBOOKS: 3,
    }
    config = MagicMock(instance_id=INSTANCE_ID, domain="test")
    config.get_value.side_effect = values.get
    return FakeMusicProvider(music_mass, MagicMock(domain="test"), config, set(SUPPORTED_FEATURES))


async def test_playlist_folders(music_mass: MusicAssistant, provider: FakeMusicProvider) -> None:
    """The library shows the playlists in folders, which can hold other folders."""
    playlists = music_mass.music.playlists
    await provider._sync_library_playlists()

    library = await playlists.library_items(collapse_collections=True)
    folder = await playlists.get_collection(f"playlist___{INSTANCE_ID}___Folder 1")

    assert [x.name for x in library] == [
        "Folder 1",
        "Folder 2",
        "Test Playlist 0",
        "Test Playlist 5",
    ]
    assert [x.name for x in folder.items] == ["Subfolder 1", "Subfolder 2", "Test Playlist 1"]


async def test_nested_series(music_mass: MusicAssistant, provider: FakeMusicProvider) -> None:
    """The library shows a series with others at their place in it, next to the plain ones."""
    audiobooks = music_mass.music.audiobooks
    await provider._sync_library_audiobooks()

    library = await audiobooks.library_items(collapse_collections=True)
    series = await audiobooks.get_collection(f"audiobook___{INSTANCE_ID}___Nested Series")

    assert [x.name for x in library if isinstance(x, MediaCollection)] == [
        "Collection 1",
        "Collection 2",
        "Nested Series",
    ]
    assert [x.name.partition("Test Audiobook ")[2] or x.name for x in series.items] == [
        "nested_1",
        "Inner Series 1",
        "Inner Series 2",
        "nested_6",
    ]
