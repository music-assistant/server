"""Tests for the source-specific artist playlist endpoint."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import Playlist, ProviderMapping

from music_assistant.controllers.webserver.helpers.auth_middleware import user_auth_context
from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


@pytest.mark.parametrize(("available", "supported"), [(False, True), (True, False)])
async def test_unsupported_artist_playlists(
    music_mass_with_cache: MusicAssistant, available: bool, supported: bool
) -> None:
    """Unavailable and unsupported sources are never queried."""
    provider = MagicMock(spec=MusicProvider)
    provider.available = available
    provider.supports_feature.return_value = supported
    with patch.object(music_mass_with_cache.music, "get_visible_provider", return_value=provider):
        assert await music_mass_with_cache.music.artists.playlists("123", "soundcloud") == []
    provider.get_artist_playlists.assert_not_awaited()


async def test_artist_playlists_passes_exact_source_id(
    music_mass_with_cache: MusicAssistant,
) -> None:
    """Library artist IDs are not substituted for provider user IDs."""
    provider = MagicMock(spec=MusicProvider)
    provider.instance_id = "soundcloud--1"
    provider.available = True
    provider.supports_feature.return_value = True
    playlist = Playlist(
        item_id="1",
        provider="soundcloud",
        name="Set",
        provider_mappings={
            ProviderMapping(
                item_id="1", provider_domain="soundcloud", provider_instance="soundcloud--1"
            )
        },
    )
    provider.get_artist_playlists.return_value = [playlist]
    with patch.object(music_mass_with_cache.music, "get_visible_provider", return_value=provider):
        assert await music_mass_with_cache.music.artists.playlists("123", "soundcloud--1") == [
            playlist
        ]
    provider.get_artist_playlists.assert_awaited_once_with("123")


async def test_artist_playlist_controller_caps_provider_results(
    music_mass_with_cache: MusicAssistant,
) -> None:
    """The public endpoint bounds a provider returning more than its advertised limit."""
    provider = MagicMock(spec=MusicProvider)
    provider.instance_id = "soundcloud--1"
    provider.available = True
    provider.supports_feature.return_value = True
    provider.get_artist_playlists.return_value = [
        Playlist(item_id=str(index), provider="soundcloud", name="Set", provider_mappings=set())
        for index in range(125)
    ]
    with patch.object(music_mass_with_cache.music, "get_visible_provider", return_value=provider):
        items = await music_mass_with_cache.music.artists.playlists("123", "soundcloud")
    assert len(items) == 100
    assert [item.item_id for item in items] == [str(index) for index in range(100)]


async def test_artist_playlists_show_only_the_callers_favorite(
    music_mass_with_cache: MusicAssistant,
) -> None:
    """A shared provider result shows each caller's own state without mutating the cache."""
    music = music_mass_with_cache.music
    provider = MagicMock(spec=MusicProvider)
    provider.instance_id = "soundcloud--1"
    provider.available = True
    provider.supports_feature.return_value = True
    playlist = Playlist(
        item_id="set",
        provider="soundcloud",
        name="Set",
        provider_mappings={
            ProviderMapping(
                item_id="set", provider_domain="soundcloud", provider_instance="soundcloud--1"
            )
        },
    )
    provider.get_artist_playlists.return_value = [playlist]
    library_item = await music.playlists.add_item_to_library(playlist)
    liker = User(user_id="liker", username="Liker", role=UserRole.USER)
    disliker = User(user_id="disliker", username="Disliker", role=UserRole.USER)
    await music.favorites.set(MediaType.PLAYLIST, int(library_item.item_id), True, [liker.user_id])
    await music.favorites.set(
        MediaType.PLAYLIST, int(library_item.item_id), False, [disliker.user_id]
    )

    with patch.object(music, "get_visible_provider", return_value=provider):
        with user_auth_context(liker):
            (liked,) = await music.artists.playlists("123", "soundcloud--1")
        with user_auth_context(disliker):
            (disliked,) = await music.artists.playlists("123", "soundcloud--1")
        (internal,) = await music.artists.playlists("123", "soundcloud--1")

    assert liked.favorite is True
    assert disliked.favorite is False
    assert internal.favorite is None
    assert playlist.favorite is None


async def test_artist_playlists_prefer_library_copies_from_the_selected_account(
    music_mass_with_cache: MusicAssistant,
) -> None:
    """Library substitution uses the selected account and keeps provider order."""
    music = music_mass_with_cache.music
    provider = MagicMock(spec=MusicProvider)
    provider.instance_id = "soundcloud--1"
    provider.available = True
    provider.supports_feature.return_value = True

    def make_playlist(item_id: str, instance: str, in_library: bool = False) -> Playlist:
        return Playlist(
            item_id=item_id,
            provider="soundcloud",
            name=item_id,
            provider_mappings={
                ProviderMapping(
                    item_id=item_id,
                    provider_domain="soundcloud",
                    provider_instance=instance,
                    in_library=in_library,
                )
            },
        )

    first = make_playlist("other-account", "soundcloud--1")
    second = make_playlist("selected-account", "soundcloud--1")
    provider.get_artist_playlists.return_value = [first, second]
    await music.playlists.add_item_to_library(make_playlist(first.item_id, "soundcloud--2", True))
    library_item = await music.playlists.add_item_to_library(
        make_playlist(second.item_id, "soundcloud--1", True)
    )
    user = User(user_id="listener", username="Listener", role=UserRole.USER)
    await music.favorites.set(MediaType.PLAYLIST, int(library_item.item_id), True, [user.user_id])

    with (
        patch.object(music, "get_visible_provider", return_value=provider),
        user_auth_context(user),
    ):
        provider_result, library_result = await music.artists.playlists("123", "soundcloud--1")

    assert provider_result.uri == first.uri
    assert provider_result.favorite is None
    assert library_result.uri == library_item.uri
    assert library_result.favorite is True
