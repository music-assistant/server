"""Tests for the Smart Playlist plugin provider."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

from music_assistant_models.media_items import (
    ProviderMapping,
    Track,
)

from music_assistant.providers.smart_playlist import (
    CONF_AI_DESCRIPTIONS,
    CONF_AI_ENGINE,
    SmartPlaylistProvider,
)


def _make_mock_track(
    item_id: str = "1",
    uri: str = "library://track/1",
    artist_ids: list[str] | None = None,
    album_id: str | None = None,
    favorite: bool = False,
    popularity: int | None = None,
    provider_instance: str = "library",
    duration: int | None = None,
    last_played: int = 0,
    explicit: bool | None = None,
) -> MagicMock:
    """Build a minimal mock Track object."""
    track = MagicMock()
    track.item_id = item_id
    track.uri = uri
    track.name = f"Track {item_id}"
    track.favorite = favorite
    track.duration = duration
    track.last_played = last_played

    mapping = MagicMock()
    mapping.provider_instance = provider_instance
    mapping.item_id = item_id
    track.provider_mappings = [mapping]

    artist = MagicMock()
    artist.item_id = (artist_ids or ["100"])[0]
    artist.name = "Artist"
    track.artists = [artist]

    album = MagicMock()
    album.item_id = album_id or "200"
    track.album = album

    track.metadata = MagicMock()
    track.metadata.popularity = popularity
    track.metadata.explicit = explicit

    return track


def _library_track(item_id: str) -> Track:
    """Build a library track as browse returns it."""
    mapping = ProviderMapping(
        item_id=item_id, provider_domain="library", provider_instance="library", available=True
    )
    return Track(
        item_id=item_id,
        provider="library",
        name=f"Track {item_id}",
        uri=f"library://track/{item_id}",
        provider_mappings={mapping},
    )


def _make_ai_plugin(
    tmp_path: Any,
    *,
    ai_enabled: bool = True,
    ai_provider: Any = None,
    ai_engine: str | None = None,
) -> SmartPlaylistProvider:
    """
    Build a SmartPlaylistProvider wired for AI-description tests.

    :param ai_engine: The stored engine selection; defaults to the given provider's engine.
        Pass "" to follow the default engine.
    """
    mass = MagicMock()
    mass.storage_path = str(tmp_path)
    mass.cache.clear = AsyncMock()
    mass.metadata.locale = "en_US"
    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(return_value=None)
    providers = [ai_provider] if ai_provider is not None else []
    mass.get_providers_supporting_feature = MagicMock(return_value=providers)
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    if ai_engine is None and ai_provider is not None:
        ai_engine = f"{ai_provider.instance_id}/engine"
    config_values: dict[str, Any] = {
        CONF_AI_DESCRIPTIONS: ai_enabled,
        CONF_AI_ENGINE: ai_engine or None,
    }
    config.get_value.side_effect = lambda key, *_args: config_values.get(key, "GLOBAL")
    mass.config.get_raw_provider_config_value.side_effect = lambda _instance_id, key, default=None: (
        config_values.get(key, default)
    )
    mass.config.set_raw_provider_config_value.side_effect = (
        lambda _instance_id, key, value, **_kwargs: config_values.__setitem__(key, value)
    )
    return SmartPlaylistProvider(mass, manifest, config, set())


def _make_library_item(plugin: SmartPlaylistProvider, prov_id: str, db_id: int = 7) -> MagicMock:
    """Build a mock library playlist item mapped back to the given provider id."""
    mapping = MagicMock()
    mapping.provider_instance = plugin.instance_id
    mapping.item_id = prov_id
    library_item = MagicMock()
    library_item.item_id = db_id
    library_item.provider_mappings = [mapping]
    return library_item


def _capture_scheduled(names: list[str]) -> Any:
    """Return a create_task side-effect that records scheduled coroutine names and closes them."""

    def _side_effect(coro: Any, **_: Any) -> None:
        names.append(coro.cr_code.co_name)
        coro.close()

    return _side_effect
