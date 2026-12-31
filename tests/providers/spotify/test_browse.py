"""Unit tests for the Spotify provider's curated browse implementation."""

from collections.abc import Generator
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ProviderFeature
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import (
    Album,
    BrowseFolder,
    Playlist,
    RecommendationFolder,
    Track,
    UniqueList,
)

from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.spotify import SUPPORTED_FEATURES
from music_assistant.providers.spotify.provider import SpotifyProvider
from tests.common import use_real_create_task


def _make_album_obj(album_id: str, name: str) -> dict[str, Any]:
    return {
        "id": album_id,
        "name": name,
        "album_type": "album",
        "external_ids": {},
        "external_urls": {"spotify": f"https://open.spotify.com/album/{album_id}"},
        "artists": [
            {
                "id": "artist1",
                "name": "Test Artist",
                "external_urls": {"spotify": "https://open.spotify.com/artist/artist1"},
            }
        ],
        "images": [],
    }


def _make_playlist_obj(playlist_id: str, name: str) -> dict[str, Any]:
    return {
        "id": playlist_id,
        "name": name,
        "collaborative": False,
        "owner": {"id": "spotify", "display_name": "Spotify"},
        "external_urls": {"spotify": f"https://open.spotify.com/playlist/{playlist_id}"},
        "images": [],
    }


def _make_category_obj(
    category_id: str, name: str, icons: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    return {"id": category_id, "name": name, "icons": icons or []}


def _make_recently_played_entry(
    track_id: str,
    name: str,
    *,
    is_local: bool = False,
    context_uri: str | None = None,
) -> dict[str, Any]:
    context = None
    if context_uri:
        context = {"type": context_uri.split(":")[1], "uri": context_uri}
    return {
        "played_at": "2026-11-21T06:00:00Z",
        "context": context,
        "track": {
            "id": track_id,
            "name": name,
            "duration_ms": 180000,
            "explicit": False,
            "is_local": is_local,
            "is_playable": True,
            "external_ids": {},
            "external_urls": {"spotify": f"https://open.spotify.com/track/{track_id}"},
            "artists": [
                {
                    "id": "artist1",
                    "name": "Test Artist",
                    "external_urls": {"spotify": "https://open.spotify.com/artist/artist1"},
                }
            ],
            "album": _make_album_obj("album1", "Test Album"),
        },
    }


@pytest.fixture
def get_data() -> AsyncMock:
    """Return an AsyncMock standing in for SpotifyProvider._get_data."""
    return AsyncMock()


@pytest.fixture
def provider(get_data: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> SpotifyProvider:
    """Return a SpotifyProvider with mocked mass/cache, bypassing __init__."""
    prov = object.__new__(SpotifyProvider)
    # instance_id and domain are read-only properties backed by config/manifest
    prov.config = MagicMock(instance_id="spotify--test")
    prov.manifest = MagicMock(domain="spotify")
    prov.logger = MagicMock()
    prov._sp_user = None

    mass = MagicMock()
    mass.metadata.locale = "de_DE"
    # bypass the use_cache decorator: always miss
    mass.cache.get = AsyncMock(return_value=None)
    mass.cache.get_with_freshness = AsyncMock(return_value=(None, False, False))
    mass.cache.set = AsyncMock()
    use_real_create_task(mass)
    prov.mass = mass

    monkeypatch.setattr(prov, "_get_data", get_data)
    return prov


@pytest.fixture
def patch_super_browse() -> Generator[AsyncMock]:
    """Patch MusicProvider.browse so the root listing does not need a full provider."""
    original = MusicProvider.browse
    mock = AsyncMock(return_value=[])
    MusicProvider.browse = mock  # type: ignore[method-assign]
    try:
        yield mock
    finally:
        MusicProvider.browse = original  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_get_new_releases_returns_albums(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """_get_new_releases parses albums fetched on the global session."""
    get_data.return_value = {
        "albums": {"items": [_make_album_obj("a1", "Album 1"), _make_album_obj("a2", "Album 2")]}
    }

    result = await provider._get_new_releases()

    get_data.assert_awaited_once_with("browse/new-releases", limit=50, use_global_session=True)
    assert len(result) == 2
    assert all(isinstance(a, Album) for a in result)


@pytest.mark.asyncio
async def test_get_new_releases_skips_items_without_id(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """_get_new_releases ignores malformed album entries."""
    get_data.return_value = {"albums": {"items": [{"name": "no id"}, None]}}

    result = await provider._get_new_releases()

    assert result == []


@pytest.mark.asyncio
async def test_get_new_releases_handles_not_found(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """_get_new_releases returns an empty list when the endpoint is unavailable."""
    get_data.side_effect = MediaNotFoundError("nope")

    result = await provider._get_new_releases()

    assert result == []


@pytest.mark.asyncio
async def test_get_categories_returns_browse_folders(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """_get_categories maps categories fetched on the global session onto browse folders."""
    get_data.return_value = {
        "categories": {
            "items": [_make_category_obj("pop", "Pop"), _make_category_obj("rock", "Rock")]
        }
    }

    result = await provider._get_categories("de_DE")

    get_data.assert_awaited_once_with(
        "browse/categories", locale="de_DE", limit=50, use_global_session=True
    )
    assert all(isinstance(f, BrowseFolder) for f in result)
    pop = result[0]
    assert pop.item_id == "pop"
    assert pop.name == "Pop"
    assert pop.path == "spotify--test://categories/pop"
    assert pop.is_playable is False


@pytest.mark.asyncio
async def test_get_categories_skips_incomplete(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """_get_categories ignores categories missing an id or name."""
    get_data.return_value = {"categories": {"items": [{"id": "x"}, {"name": "y"}, None]}}

    result = await provider._get_categories("de_DE")

    assert result == []


@pytest.mark.asyncio
async def test_get_categories_handles_not_found(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """_get_categories returns an empty list when the endpoint is unavailable."""
    get_data.side_effect = MediaNotFoundError("nope")

    result = await provider._get_categories("de_DE")

    assert result == []


@pytest.mark.asyncio
async def test_browse_cache_uses_global_session_checksum(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """New releases and categories only reuse cache entries written by the global session."""
    get_data.return_value = {}
    cache_get = cast("AsyncMock", provider.mass.cache.get_with_freshness)

    await provider._get_new_releases()
    await provider._get_categories("de_DE")

    assert cache_get.await_count == 2
    for call in cache_get.await_args_list:
        assert call.kwargs["checksum"] == "global_session_v1"


@pytest.mark.asyncio
async def test_get_category_playlists_returns_playlists(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """_get_category_playlists parses playlists via the grandfathered global session."""
    get_data.return_value = {"playlists": {"items": [_make_playlist_obj("p1", "Playlist 1")]}}

    result = await provider._get_category_playlists("pop", "de_DE")

    get_data.assert_awaited_once_with(
        "browse/categories/pop/playlists",
        locale="de_DE",
        limit=50,
        use_global_session=True,
    )
    assert len(result) == 1
    assert isinstance(result[0], Playlist)


@pytest.mark.asyncio
async def test_get_category_playlists_handles_not_found(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """_get_category_playlists returns an empty list when the endpoint is unavailable."""
    get_data.side_effect = MediaNotFoundError("nope")

    result = await provider._get_category_playlists("pop", "de_DE")

    assert result == []


@pytest.mark.asyncio
async def test_browse_root_prepends_curated_folders(
    provider: SpotifyProvider, patch_super_browse: AsyncMock
) -> None:
    """Browsing the root adds the curated folders before the standard library folders."""
    patch_super_browse.return_value = [
        BrowseFolder(item_id="artists", provider=provider.instance_id, name="Artists")
    ]

    result = await provider.browse("spotify--test://")

    assert [f.item_id for f in result] == [
        "new-releases",
        "categories",
        "recently-played",
        "recently-played-collections",
        "artists",
    ]
    new_releases = next(
        f for f in result if isinstance(f, BrowseFolder) and f.item_id == "new-releases"
    )
    categories = next(
        f for f in result if isinstance(f, BrowseFolder) and f.item_id == "categories"
    )
    recently_played = next(
        f for f in result if isinstance(f, BrowseFolder) and f.item_id == "recently-played"
    )
    assert new_releases.translation_key == "new_releases"
    assert new_releases.path == "spotify--test://new-releases"
    assert new_releases.is_playable is True
    assert categories.translation_key == "genres_and_moods"
    assert categories.path == "spotify--test://categories"
    assert categories.is_playable is False
    assert recently_played.translation_key == "recently_played"
    assert recently_played.path == "spotify--test://recently-played"
    assert recently_played.is_playable is True
    collections = next(
        f
        for f in result
        if isinstance(f, BrowseFolder) and f.item_id == "recently-played-collections"
    )
    assert collections.translation_key == "recently_played_collections"
    assert collections.path == "spotify--test://recently-played-collections"
    assert collections.is_playable is False


@pytest.mark.asyncio
async def test_browse_dispatches_to_helpers(
    provider: SpotifyProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Browse delegates each curated subpath to the matching cached helper."""
    new_releases: list[Album] = []
    folders: list[BrowseFolder] = []
    playlists: list[Playlist] = []
    tracks: list[Track] = []
    collections: list[Album | Playlist] = []
    get_new_releases = AsyncMock(return_value=new_releases)
    get_categories = AsyncMock(return_value=folders)
    get_category_playlists = AsyncMock(return_value=playlists)
    get_recently_played = AsyncMock(return_value=tracks)
    monkeypatch.setattr(provider, "_get_new_releases", get_new_releases)
    monkeypatch.setattr(provider, "_get_categories", get_categories)
    monkeypatch.setattr(provider, "_get_category_playlists", get_category_playlists)
    monkeypatch.setattr(provider, "_get_recently_played", get_recently_played)
    get_recently_played_collections = AsyncMock(return_value=collections)
    monkeypatch.setattr(
        provider, "_get_recently_played_collections", get_recently_played_collections
    )

    assert await provider.browse("spotify--test://new-releases") is new_releases
    get_new_releases.assert_awaited_once_with()

    assert await provider.browse("spotify--test://categories") is folders
    get_categories.assert_awaited_once_with("de_DE")

    assert await provider.browse("spotify--test://categories/pop") is playlists
    get_category_playlists.assert_awaited_once_with("pop", "de_DE")

    assert await provider.browse("spotify--test://recently-played") is tracks
    get_recently_played.assert_awaited_once_with()

    assert await provider.browse("spotify--test://recently-played-collections") is collections
    get_recently_played_collections.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_get_recently_played_returns_deduplicated_tracks(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """_get_recently_played parses tracks in order, skipping local, invalid, and duplicate ids."""
    get_data.return_value = {
        "items": [
            _make_recently_played_entry("t1", "Track 1"),
            _make_recently_played_entry("local-1", "Local Track", is_local=True),
            _make_recently_played_entry("t1", "Track 1"),
            {"track": {"name": "missing id"}},
            None,
            _make_recently_played_entry("t2", "Track 2"),
        ]
    }

    result = await provider._get_recently_played()

    get_data.assert_awaited_once_with("me/player/recently-played", limit=50)
    assert [track.item_id for track in result] == ["t1", "t2"]
    assert all(isinstance(track, Track) for track in result)


@pytest.mark.asyncio
async def test_get_recently_played_handles_not_found(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """_get_recently_played returns an empty list when the endpoint is unavailable."""
    get_data.side_effect = MediaNotFoundError("nope")

    result = await provider._get_recently_played()

    assert result == []


@pytest.mark.asyncio
async def test_get_recently_played_collections_returns_distinct_albums_and_playlists(
    provider: SpotifyProvider, get_data: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Albums and playlists come back once each, in the order they were last played."""
    get_data.return_value = {
        "items": [
            _make_recently_played_entry("t1", "Track 1", context_uri="spotify:playlist:p1"),
            _make_recently_played_entry("t2", "Track 2", context_uri="spotify:playlist:p1"),
            _make_recently_played_entry("t3", "Track 3", context_uri="spotify:album:album1"),
            _make_recently_played_entry("t4", "Track 4"),
            _make_recently_played_entry("t5", "Track 5", context_uri="spotify:artist:artist1"),
            _make_recently_played_entry("t6", "Track 6", context_uri="spotify:playlist:gone"),
            _make_recently_played_entry("t7", "Track 7", context_uri="spotify:album:other"),
            _make_recently_played_entry("t8", "Track 8", context_uri="spotify:playlist:p2"),
        ]
    }

    async def _get_playlist(prov_playlist_id: str) -> Playlist:
        if prov_playlist_id == "gone":
            raise MediaNotFoundError("nope")
        return Playlist(
            item_id=prov_playlist_id,
            provider="spotify--test",
            name=prov_playlist_id,
            provider_mappings=set(),
        )

    get_playlist = AsyncMock(side_effect=_get_playlist)
    get_album = AsyncMock(
        return_value=Album(
            item_id="other", provider="spotify--test", name="Other", provider_mappings=set()
        )
    )
    monkeypatch.setattr(provider, "get_playlist", get_playlist)
    monkeypatch.setattr(provider, "get_album", get_album)

    result = await provider._get_recently_played_collections()

    get_data.assert_awaited_once_with("me/player/recently-played", limit=50)
    assert [(type(item), item.item_id) for item in result] == [
        (Playlist, "p1"),
        (Album, "album1"),
        (Album, "other"),
        (Playlist, "p2"),
    ]
    # each playlist is looked up once, and an album only when the entry does not carry it
    assert [call.args for call in get_playlist.await_args_list] == [("p1",), ("gone",), ("p2",)]
    get_album.assert_awaited_once_with("other")


@pytest.mark.asyncio
async def test_get_recently_played_collections_handles_not_found(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """_get_recently_played_collections returns an empty list when the endpoint is unavailable."""
    get_data.side_effect = MediaNotFoundError("nope")

    assert await provider._get_recently_played_collections() == []


@pytest.mark.asyncio
async def test_get_recommendations_and_items(
    provider: SpotifyProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spotify exposes its recently played tracks, albums and playlists as recommendation rows."""
    assert ProviderFeature.RECOMMENDATIONS in SUPPORTED_FEATURES

    folders = await provider.get_recommendations()
    assert [folder.item_id for folder in folders] == [
        "recently_played",
        "recently_played_collections",
        "new_releases",
        "genres_and_moods",
    ]
    assert not any(folder.enabled_by_default for folder in folders)
    assert folders[1].name == "Recently played albums and playlists on Spotify"
    assert folders[1].translation_key == "recently_played_collections"
    folder = folders[0]
    assert isinstance(folder, RecommendationFolder)
    assert folder.item_id == "recently_played"
    assert folder.name == "Recently played on Spotify"
    assert folder.provider == "spotify--test"
    assert folder.translation_key == "recently_played"
    assert folder.icon == "mdi-history"

    sample_tracks = [
        Track(item_id="t1", provider="spotify--test", name="Track 1", provider_mappings=set()),
        Track(item_id="t2", provider="spotify--test", name="Track 2", provider_mappings=set()),
    ]
    get_recently_played = AsyncMock(return_value=sample_tracks)
    monkeypatch.setattr(provider, "_get_recently_played", get_recently_played)

    items = await provider.get_recommendation_items("recently_played")
    assert isinstance(items, UniqueList)
    assert [item.item_id for item in items] == ["t1", "t2"]
    get_recently_played.assert_awaited_once_with()

    sample_collections: list[Album | Playlist] = [
        Album(item_id="a1", provider="spotify--test", name="Album 1", provider_mappings=set()),
        Playlist(item_id="p1", provider="spotify--test", name="List 1", provider_mappings=set()),
    ]
    get_recently_played_collections = AsyncMock(return_value=sample_collections)
    monkeypatch.setattr(
        provider, "_get_recently_played_collections", get_recently_played_collections
    )

    collection_items = await provider.get_recommendation_items("recently_played_collections")
    assert isinstance(collection_items, UniqueList)
    assert [item.item_id for item in collection_items] == ["a1", "p1"]
    get_recently_played_collections.assert_awaited_once_with()

    unknown_items = await provider.get_recommendation_items("unknown_row")
    assert isinstance(unknown_items, UniqueList)
    assert list(unknown_items) == []


@pytest.mark.asyncio
async def test_get_recommendation_items_new_releases(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """The new_releases row serves the curated new releases albums."""
    get_data.return_value = {"albums": {"items": [_make_album_obj("a1", "Album 1")]}}

    items = await provider.get_recommendation_items("new_releases")

    get_data.assert_awaited_once_with("browse/new-releases", limit=50, use_global_session=True)
    assert [item.item_id for item in items] == ["a1"]
    assert all(isinstance(item, Album) for item in items)


@pytest.mark.asyncio
async def test_get_recommendation_items_genres_and_moods(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """The genres_and_moods row serves the browse categories as folders."""
    get_data.return_value = {
        "categories": {
            "items": [_make_category_obj("pop", "Pop"), _make_category_obj("rock", "Rock")]
        }
    }

    items = await provider.get_recommendation_items("genres_and_moods")

    get_data.assert_awaited_once_with(
        "browse/categories", locale="de_DE", limit=50, use_global_session=True
    )
    assert len(items) == 2
    assert all(isinstance(item, BrowseFolder) for item in items)
    pop = items[0]
    assert isinstance(pop, BrowseFolder)
    assert pop.name == "Pop"
    assert pop.path == "spotify--test://categories/pop"


@pytest.mark.asyncio
async def test_get_recommendation_items_category_artwork(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """A category with icons carries its artwork on the folder."""
    get_data.return_value = {
        "categories": {
            "items": [
                _make_category_obj(
                    "pop",
                    "Pop",
                    icons=[
                        {"url": "https://i.scdn.co/pop_64.png", "height": 64, "width": 64},
                        {"url": "https://i.scdn.co/pop_640.png", "height": 640, "width": 640},
                    ],
                ),
                _make_category_obj("rock", "Rock"),
            ]
        }
    }

    items = await provider.get_recommendation_items("genres_and_moods")

    pop = items[0]
    assert isinstance(pop, BrowseFolder)
    assert pop.image is not None
    assert pop.image.path == "https://i.scdn.co/pop_640.png"
    rock = items[1]
    assert isinstance(rock, BrowseFolder)
    assert rock.image is None


@pytest.mark.asyncio
async def test_get_recommendation_items_new_rows_empty_when_unavailable(
    provider: SpotifyProvider, get_data: AsyncMock
) -> None:
    """The new rows resolve to an empty list when their backend section is unavailable."""
    get_data.return_value = {}

    assert await provider.get_recommendation_items("new_releases") == []
    assert await provider.get_recommendation_items("genres_and_moods") == []
