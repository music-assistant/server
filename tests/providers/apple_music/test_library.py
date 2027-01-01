"""Unit tests for Apple Music library track streaming and windowed enrichment."""

import asyncio
import copy
from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import CollectionType, MediaType
from music_assistant_models.errors import MediaNotFoundError, MusicAssistantError, RetriesExhausted
from music_assistant_models.media_items import (
    Album,
    Artist,
    ItemMapping,
    MediaItemCollection,
    Playlist,
    ProviderMapping,
    Track,
    UniqueList,
)

from music_assistant.providers.apple_music.library import (
    _DETAIL_BATCH_SIZE,
    _MAX_SEARCH_FALLBACK_PER_WINDOW,
    _TRACK_SYNC_WINDOW,
    AppleMusicLibraryManager,
)


def _library_song(idx: int, *, catalog_id: str | None) -> dict[str, Any]:
    """Build a minimal me/library/songs listing item, optionally with its nested catalog song."""
    play_params: dict[str, Any] = {"id": f"i.{idx}"}
    item: dict[str, Any] = {
        "id": f"i.{idx}",
        "type": "library-songs",
        "attributes": {"name": f"Track {idx}", "playParams": play_params},
    }
    if catalog_id is not None:
        play_params["catalogId"] = catalog_id
        item["relationships"] = {"catalog": {"data": [_catalog_song(catalog_id)]}}
    return item


def _library_song_with_metadata(
    idx: int,
    *,
    catalog_id: str | None,
    artist_name: str | None = None,
    album_name: str | None = None,
) -> dict[str, Any]:
    """Build a library song item with artist/album metadata."""
    play_params: dict[str, Any] = {"id": f"i.{idx}"}
    if catalog_id is not None:
        play_params["catalogId"] = catalog_id

    attributes: dict[str, Any] = {"name": f"Track {idx}", "playParams": play_params}
    if artist_name:
        attributes["artistName"] = artist_name
    if album_name:
        attributes["albumName"] = album_name

    return {
        "id": f"i.{idx}",
        "type": "library-songs",
        "attributes": attributes,
    }


def _catalog_song(catalog_id: str) -> dict[str, Any]:
    """Build a minimal catalog/songs response item."""
    return {
        "id": catalog_id,
        "type": "songs",
        "attributes": {"name": f"Catalog {catalog_id}", "playParams": {"id": catalog_id}},
    }


def _make_test_track(
    track_id: str,
    track_name: str,
    artist_id: str,
    artist_name: str,
    album_id: str | None = None,
    album_name: str | None = None,
    instance_id: str = "apple_music--test",
) -> Track:
    """Build a real Track instance with Artist and optional Album for testing."""
    artists = UniqueList(
        [
            Artist(
                provider="apple_music",
                item_id=artist_id,
                name=artist_name,
                provider_mappings={
                    ProviderMapping(
                        item_id=artist_id,
                        provider_domain="apple_music",
                        provider_instance=instance_id,
                    )
                },
            )
        ]
    )

    album = None
    if album_id and album_name:
        album = Album(
            provider="apple_music",
            item_id=album_id,
            name=album_name,
            provider_mappings={
                ProviderMapping(
                    item_id=album_id,
                    provider_domain="apple_music",
                    provider_instance=instance_id,
                )
            },
        )

    return Track(
        provider="apple_music",
        item_id=track_id,
        name=track_name,
        artists=cast("UniqueList[Artist | ItemMapping]", artists),
        album=album,
        provider_mappings={
            ProviderMapping(
                item_id=track_id,
                provider_domain="apple_music",
                provider_instance=instance_id,
            )
        },
    )


def _make_test_provider() -> MagicMock:
    """Build a mock provider for search replacement tests."""
    provider = MagicMock()
    provider.domain = "apple_music"
    provider.instance_id = "apple_music--test"
    return provider


def _make_manager(
    stream_items: list[dict[str, Any]],
) -> tuple[AppleMusicLibraryManager, MagicMock, dict[str, Any]]:
    """
    Build a library manager whose api streams ``stream_items`` and answers the ratings batches.

    The returned ``state`` dict tracks how many listing items have been streamed and at what
    point the first ratings request fired, so tests can assert streaming/windowing behaviour.
    """
    provider = MagicMock()
    provider.domain = "apple_music"
    provider.instance_id = "apple_music--test"
    provider.storefront = "us"
    api = provider.api_client
    state: dict[str, Any] = {"streamed": 0, "first_enrich_at": None}

    async def _iter(*_args: Any, **_kwargs: Any) -> Any:
        for item in stream_items:
            state["streamed"] += 1
            yield item

    async def _get_ratings(ids: list[str], _media_type: MediaType) -> dict[str, bool]:
        if state["first_enrich_at"] is None:
            state["first_enrich_at"] = state["streamed"]
        assert len(ids) <= _TRACK_SYNC_WINDOW
        return {}

    api.iter_all_items = _iter
    api.get_data = AsyncMock()
    api.get_ratings = AsyncMock(side_effect=_get_ratings)
    return AppleMusicLibraryManager(provider), api, state


@pytest.mark.asyncio
async def test_catalog_enrichment_is_windowed() -> None:
    """Catalog tracks are rated per window, without a separate catalog request."""
    count = _TRACK_SYNC_WINDOW * 2 + 20
    items = [_library_song(i, catalog_id=f"c{i}") for i in range(count)]
    manager, api, _ = _make_manager(items)
    tracks = [track async for track in manager.get_library_tracks()]
    assert len(tracks) == count
    # 320 catalog ids -> ceil(320 / 150) = 3 ratings requests.
    assert api.get_ratings.call_count == 3
    api.get_data.assert_not_called()


@pytest.mark.asyncio
async def test_enriches_before_listing_completes() -> None:
    """A window is enriched and yielded as soon as it fills, not after the whole listing."""
    count = _TRACK_SYNC_WINDOW * 2
    items = [_library_song(i, catalog_id=f"c{i}") for i in range(count)]
    manager, _, state = _make_manager(items)
    [track async for track in manager.get_library_tracks()]
    assert state["first_enrich_at"] == _TRACK_SYNC_WINDOW


@pytest.mark.asyncio
async def test_per_window_search_limit_enforced() -> None:
    """Only first N deprecated tracks per window trigger search fallback; rest marked unavailable."""
    # Create library items with missing catalog IDs and full metadata
    missing_count = _MAX_SEARCH_FALLBACK_PER_WINDOW + 5
    library_items = [
        _library_song_with_metadata(
            i, catalog_id=f"c{i}", artist_name=f"Artist {i}", album_name=f"Album {i}"
        )
        for i in range(missing_count)
    ]

    # Setup provider similar to _make_manager
    provider = MagicMock()
    provider.domain = "apple_music"
    provider.instance_id = "apple_music--test"
    provider.storefront = "us"

    # Setup API client
    api = provider.api_client

    async def _iter(*_args: Any, **_kwargs: Any) -> Any:
        for item in library_items:
            yield item

    api.iter_all_items = _iter
    # Return empty data (all catalog IDs "missing")
    api.get_data = AsyncMock(return_value={"data": []})
    api.get_ratings = AsyncMock(return_value={})

    # Track search attempts
    search_call_count = 0

    async def mock_search(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal search_call_count
        search_call_count += 1
        results = MagicMock()
        results.tracks = []
        return results

    # Mock media_manager with search method
    provider.media_manager.search = AsyncMock(side_effect=mock_search)

    manager = AppleMusicLibraryManager(provider)
    tracks = [track async for track in manager.get_library_tracks()]

    # All tracks should be returned
    assert len(tracks) == missing_count

    # Only first _MAX_SEARCH_FALLBACK_PER_WINDOW should trigger search
    assert search_call_count == _MAX_SEARCH_FALLBACK_PER_WINDOW

    # All tracks should be marked unavailable
    for track in tracks:
        provider_mapping = next(
            (m for m in track.provider_mappings if m.provider_instance == provider.instance_id),
            None,
        )
        assert provider_mapping is not None
        assert provider_mapping.available is False


@pytest.mark.asyncio
async def test_search_replacement_finds_exact_match() -> None:
    """Search replacement finds exact match when deprecated catalog ID no longer exists."""
    provider = _make_test_provider()

    # Mock library item with track metadata
    library_item = {
        "id": "i.123",
        "attributes": {
            "name": "Test Track",
            "artistName": "Test Artist",
            "albumName": "Test Album",
        },
    }

    # Create real Track instance for proper isinstance() check
    mock_track = _make_test_track(
        track_id="999",
        track_name="Test Track",
        artist_id="456",
        artist_name="Test Artist",
        album_id="789",
        album_name="Test Album",
    )

    search_results = MagicMock()
    search_results.tracks = [mock_track]

    provider.media_manager.search = AsyncMock(return_value=search_results)

    manager = AppleMusicLibraryManager(provider)

    # Test search replacement
    result = await manager._try_search_replacement_for_deprecated_track(library_item, True)

    assert result is not None
    assert result.name == "Test Track"
    assert result.favorite is True
    provider.media_manager.search.assert_called_once_with(
        "Test Artist Test Track", [MediaType.TRACK], limit=10
    )


@pytest.mark.asyncio
async def test_search_replacement_no_match_wrong_track_name() -> None:
    """Search replacement returns None when track name doesn't match."""
    provider = _make_test_provider()

    library_item = {
        "id": "i.123",
        "attributes": {
            "name": "Test Track",
            "artistName": "Test Artist",
        },
    }

    mock_track = _make_test_track(
        track_id="999",
        track_name="Different Song",  # Wrong name
        artist_id="456",
        artist_name="Test Artist",
    )

    search_results = MagicMock()
    search_results.tracks = [mock_track]

    provider.media_manager.search = AsyncMock(return_value=search_results)

    manager = AppleMusicLibraryManager(provider)
    result = await manager._try_search_replacement_for_deprecated_track(library_item, False)

    assert result is None


@pytest.mark.asyncio
async def test_search_replacement_no_match_wrong_artist() -> None:
    """Search replacement returns None when artist name doesn't match."""
    provider = _make_test_provider()

    library_item = {
        "id": "i.123",
        "attributes": {
            "name": "Test Track",
            "artistName": "Test Artist",
        },
    }

    mock_track = _make_test_track(
        track_id="999",
        track_name="Test Track",
        artist_id="456",
        artist_name="Different Artist",  # Wrong artist
    )

    search_results = MagicMock()
    search_results.tracks = [mock_track]

    provider.media_manager.search = AsyncMock(return_value=search_results)

    manager = AppleMusicLibraryManager(provider)
    result = await manager._try_search_replacement_for_deprecated_track(library_item, False)

    assert result is None


@pytest.mark.asyncio
async def test_search_replacement_album_mismatch_skipped() -> None:
    """Search replacement skips tracks with mismatched album when album info available."""
    provider = _make_test_provider()

    library_item = {
        "id": "i.123",
        "attributes": {
            "name": "Test Track",
            "artistName": "Test Artist",
            "albumName": "Test Album",
        },
    }

    mock_track = _make_test_track(
        track_id="999",
        track_name="Test Track",
        artist_id="456",
        artist_name="Test Artist",
        album_id="789",
        album_name="Different Album",  # Wrong album
    )

    search_results = MagicMock()
    search_results.tracks = [mock_track]

    provider.media_manager.search = AsyncMock(return_value=search_results)

    manager = AppleMusicLibraryManager(provider)
    result = await manager._try_search_replacement_for_deprecated_track(library_item, False)

    assert result is None


@pytest.mark.asyncio
async def test_search_replacement_no_results() -> None:
    """Search replacement returns None when search yields no results."""
    provider = _make_test_provider()

    library_item = {
        "id": "i.123",
        "attributes": {
            "name": "Test Track",
            "artistName": "Test Artist",
        },
    }

    search_results = MagicMock()
    search_results.tracks = []  # Empty results

    provider.media_manager.search = AsyncMock(return_value=search_results)

    manager = AppleMusicLibraryManager(provider)
    result = await manager._try_search_replacement_for_deprecated_track(library_item, False)

    assert result is None


@pytest.mark.asyncio
async def test_search_replacement_handles_exceptions() -> None:
    """Search replacement returns None and logs when search raises exception."""
    provider = _make_test_provider()

    library_item = {
        "id": "i.123",
        "attributes": {
            "name": "Test Track",
            "artistName": "Test Artist",
        },
    }

    provider.media_manager.search = AsyncMock(side_effect=Exception("Network error"))

    manager = AppleMusicLibraryManager(provider)
    result = await manager._try_search_replacement_for_deprecated_track(library_item, False)

    assert result is None


@pytest.mark.asyncio
async def test_search_replacement_missing_metadata() -> None:
    """Search replacement returns None when library item lacks required metadata."""
    provider = _make_test_provider()

    # Missing track name
    library_item = {
        "id": "i.123",
        "attributes": {
            "artistName": "Test Artist",
        },
    }

    manager = AppleMusicLibraryManager(provider)
    result = await manager._try_search_replacement_for_deprecated_track(library_item, False)

    assert result is None

    # Missing artist name
    library_item = {
        "id": "i.123",
        "attributes": {
            "name": "Test Track",
        },
    }

    result = await manager._try_search_replacement_for_deprecated_track(library_item, False)

    assert result is None


@pytest.mark.asyncio
async def test_search_replacement_skips_item_mappings() -> None:
    """Search replacement skips ItemMapping entries and only processes Track objects."""
    provider = _make_test_provider()

    library_item = {
        "id": "i.123",
        "attributes": {
            "name": "Test Track",
            "artistName": "Test Artist",
            "albumName": "Test Album",
        },
    }

    # Create an ItemMapping instead of a Track
    item_mapping = ItemMapping(
        media_type=MediaType.TRACK,
        item_id="999",
        provider="apple_music",
        name="Test Track",
    )

    search_results = MagicMock()
    search_results.tracks = [item_mapping]  # Only ItemMapping, no Track objects

    provider.media_manager.search = AsyncMock(return_value=search_results)

    manager = AppleMusicLibraryManager(provider)
    result = await manager._try_search_replacement_for_deprecated_track(library_item, False)

    # Should return None since ItemMapping should be skipped
    assert result is None


def _make_library_only_manager(
    items: list[dict[str, Any]],
) -> tuple[AppleMusicLibraryManager, MagicMock, list[tuple[str, dict[str, Any]]]]:
    """Build a manager streaming library-only songs, recording every api call it makes."""
    provider = MagicMock()
    provider.domain = "apple_music"
    provider.instance_id = "apple_music--test"
    provider.storefront = "us"
    api = provider.api_client
    calls: list[tuple[str, dict[str, Any]]] = []

    async def _iter(*_args: Any, **_kwargs: Any) -> Any:
        for item in items:
            yield item

    async def _get_data(endpoint: str, **kwargs: Any) -> dict[str, Any]:
        calls.append((endpoint, kwargs))
        requested = kwargs.get("ids", "").split(",") if kwargs.get("ids") else []
        return {
            "data": [
                _library_song_with_metadata(
                    int(item_id.split(".")[1]), catalog_id=None, album_name=f"Album {item_id}"
                )
                for item_id in requested
            ]
        }

    api.iter_all_items = _iter
    api.get_data = AsyncMock(side_effect=_get_data)
    api.get_ratings = AsyncMock(return_value={})
    return AppleMusicLibraryManager(provider), provider, calls


@pytest.mark.asyncio
async def test_library_only_detail_fetches_are_batched() -> None:
    """Weak-mapped library-only tracks are enriched in batches, not one request per track."""
    count = 250
    items = [_library_song(idx, catalog_id=None) for idx in range(count)]
    manager, _provider, calls = _make_library_only_manager(items)

    tracks = [track async for track in manager.get_library_tracks()]

    assert len(tracks) == count
    # two windows (150 + 100), each batching its weak-mapped tracks at _DETAIL_BATCH_SIZE
    assert len(calls) == 3
    assert all(len(kwargs["ids"].split(",")) <= _DETAIL_BATCH_SIZE for _endpoint, kwargs in calls)
    # the batched detail response still resolves the album that the listing lacked
    assert all(track.album is not None for track in tracks)


@pytest.mark.asyncio
async def test_library_only_detail_batch_failure_reports_how_many_lost_detail() -> None:
    """A failed detail batch keeps the listing tracks and warns with the number affected."""
    count = 20
    items = [_library_song(idx, catalog_id=None) for idx in range(count)]
    manager, provider, _calls = _make_library_only_manager(items)
    provider.api_client.get_data = AsyncMock(side_effect=MusicAssistantError("boom"))

    tracks = [track async for track in manager.get_library_tracks()]

    assert len(tracks) == count
    assert all(track.album is None for track in tracks)
    provider.logger.warning.assert_called_once()
    assert count in provider.logger.warning.call_args.args


def _library_album(idx: int, *, date_added: str | None = None) -> dict[str, Any]:
    """Build a minimal me/library/albums listing item, optionally carrying a dateAdded."""
    attributes: dict[str, Any] = {"name": f"Album {idx}"}
    if date_added is not None:
        attributes["dateAdded"] = date_added
    return {"id": f"l.album{idx}", "type": "library-albums", "attributes": attributes}


def _library_playlist(
    idx: int, *, has_catalog: bool, date_added: str | None = None
) -> dict[str, Any]:
    """Build a minimal me/library/playlists listing item, optionally carrying a dateAdded."""
    attributes: dict[str, Any] = {"name": f"Playlist {idx}", "hasCatalog": has_catalog}
    if has_catalog:
        attributes["playParams"] = {"globalId": f"pl.{idx}"}
    if date_added is not None:
        attributes["dateAdded"] = date_added
    return {"id": f"p.{idx}", "type": "library-playlists", "attributes": attributes}


def _make_albums_manager(
    items: list[dict[str, Any]],
) -> tuple[AppleMusicLibraryManager, MagicMock]:
    """Build a manager whose api.get_all_items returns ``items`` for the albums listing."""
    provider = MagicMock()
    provider.domain = "apple_music"
    provider.instance_id = "apple_music--test"
    cache_store: dict[str, Any] = {}

    async def _cache_get(key: str, **_kwargs: Any) -> tuple[Any, bool, bool]:
        return cache_store.get(key), True, key in cache_store

    async def _cache_set(key: str, data: Any, **_kwargs: Any) -> None:
        cache_store[key] = data

    provider.mass.cache.get_with_freshness = AsyncMock(side_effect=_cache_get)
    provider.mass.cache.set = AsyncMock(side_effect=_cache_set)
    provider.mass.create_task = MagicMock(
        side_effect=lambda coro, *_args, **_kwargs: asyncio.ensure_future(coro)
    )
    api = provider.api_client
    api.get_all_items = AsyncMock(return_value=items)
    api.get_ratings = AsyncMock(return_value={})
    return AppleMusicLibraryManager(provider), api


def _make_playlists_manager(
    items: list[dict[str, Any]], *, catalog_playlist: Playlist | None = None
) -> tuple[AppleMusicLibraryManager, MagicMock]:
    """
    Build a manager whose api.get_all_items returns ``items`` for the playlists listing.

    ``catalog_playlist``, if given, is what ``media_manager.get_playlist`` resolves to for
    a ``hasCatalog`` row (mirroring how Apple's catalog fetch replaces the listing row).
    """
    provider = MagicMock()
    provider.domain = "apple_music"
    provider.instance_id = "apple_music--test"
    api = provider.api_client
    api.get_all_items = AsyncMock(return_value=items)
    api.get_ratings = AsyncMock(return_value={})
    if catalog_playlist is not None:
        provider.media_manager.get_playlist = AsyncMock(return_value=catalog_playlist)
    return AppleMusicLibraryManager(provider), api


@pytest.mark.asyncio
async def test_get_library_albums_sets_date_added_from_listing() -> None:
    """A library album listing row's dateAdded ends up on the yielded Album."""
    item = _library_album(1, date_added="2024-02-25T15:01:08Z")
    manager, api = _make_albums_manager([item])

    albums = [album async for album in manager.get_library_albums()]

    assert len(albums) == 1
    assert albums[0].date_added == datetime(2024, 2, 25, 15, 1, 8, tzinfo=UTC)
    assert "dateAdded" in api.get_all_items.call_args.kwargs["extend"].split(",")


@pytest.mark.asyncio
async def test_get_library_albums_without_date_added_stays_none() -> None:
    """Albums added before Apple started returning dateAdded keep date_added=None."""
    item = _library_album(2)
    manager, _api = _make_albums_manager([item])

    albums = [album async for album in manager.get_library_albums()]

    assert len(albums) == 1
    assert albums[0].date_added is None


def _album_song(idx: int, *, catalog_id: str | None, resolves: bool) -> dict[str, Any]:
    """Build a me/library/albums/{id}/tracks item with its (possibly empty) catalog relation."""
    song = _library_song(idx, catalog_id=catalog_id)
    catalog_data = [_catalog_song(catalog_id)] if catalog_id and resolves else []
    song["relationships"] = {"catalog": {"data": catalog_data}}
    return song


def _stream_album_songs(api: MagicMock, songs_by_album: dict[str, list[dict[str, Any]]]) -> None:
    """Make api.iter_all_items stream the songs of each library album."""

    async def _iter(endpoint: str, **_kwargs: Any) -> Any:
        for song in songs_by_album[endpoint.split("/")[3]]:
            yield song

    api.iter_all_items = _iter


@pytest.mark.asyncio
async def test_get_library_albums_skips_album_with_only_withdrawn_songs() -> None:
    """A catalog-less album whose songs all point at withdrawn catalog ids is not yielded."""
    manager, api = _make_albums_manager([_library_album(1), _library_album(2)])
    _stream_album_songs(
        api,
        {
            "l.album1": [
                _album_song(1, catalog_id="100", resolves=False),
                _album_song(2, catalog_id="101", resolves=False),
            ],
            "l.album2": [
                _album_song(3, catalog_id="102", resolves=False),
                _album_song(4, catalog_id="103", resolves=True),
            ],
        },
    )

    albums = [album async for album in manager.get_library_albums()]

    assert [album.item_id for album in albums] == ["l.album2"]


@pytest.mark.asyncio
async def test_get_library_albums_keeps_upload_album() -> None:
    """Uploaded songs have no catalog id at all, so their album stays in the library."""
    manager, api = _make_albums_manager([_library_album(1)])
    _stream_album_songs(api, {"l.album1": [_album_song(1, catalog_id=None, resolves=False)]})

    albums = [album async for album in manager.get_library_albums()]

    assert [album.item_id for album in albums] == ["l.album1"]


@pytest.mark.asyncio
async def test_get_library_albums_keeps_album_when_song_check_fails() -> None:
    """A failing song lookup never drops the album."""
    manager, api = _make_albums_manager([_library_album(1)])
    api.iter_all_items = MagicMock(side_effect=MusicAssistantError("boom"))

    albums = [album async for album in manager.get_library_albums()]

    assert [album.item_id for album in albums] == ["l.album1"]


def _catalog_album(album_id: str) -> dict[str, Any]:
    """Build a catalog album as Apple nests it under a catalog song's albums relation."""
    return {
        "id": album_id,
        "type": "albums",
        "attributes": {
            "name": f"Catalog album {album_id}",
            "artistName": "Nick Cave & The Bad Seeds",
            "releaseDate": "2004-09-20",
            "artwork": {"url": "https://is1-ssl.mzstatic.com/{w}x{h}bb.jpg"},
            "playParams": {"id": album_id, "kind": "album"},
        },
    }


def _album_song_on(idx: int, *, catalog_id: str, catalog_album_id: str) -> dict[str, Any]:
    """Build a resolving me/library/albums/{id}/tracks item whose catalog song sits on an album."""
    song = _album_song(idx, catalog_id=catalog_id, resolves=True)
    song["relationships"]["catalog"]["data"][0]["relationships"] = {
        "albums": {"data": [_catalog_album(catalog_album_id)]}
    }
    return song


@pytest.mark.asyncio
async def test_get_library_albums_resolves_catalog_less_album_via_its_songs() -> None:
    """A catalog-less album whose songs all sit on one catalog album yields that catalog album."""
    manager, api = _make_albums_manager(
        [_library_album(1, date_added="2026-10-02T14:29:00Z"), _library_album(2)]
    )
    _stream_album_songs(
        api,
        {
            "l.album1": [
                _album_song_on(1, catalog_id="100", catalog_album_id="1436115797"),
                _album_song_on(2, catalog_id="101", catalog_album_id="1436115797"),
            ],
            "l.album2": [_album_song_on(3, catalog_id="102", catalog_album_id="1436115797")],
        },
    )

    albums = [album async for album in manager.get_library_albums()]

    assert [album.item_id for album in albums] == ["1436115797", "1436115797"]
    album = albums[0]
    assert [artist.name for artist in album.artists] == ["Nick Cave & The Bad Seeds"]
    assert album.year == 2004
    assert album.metadata.images
    assert album.date_added == datetime(2026, 10, 2, 14, 29, tzinfo=UTC)


@pytest.mark.asyncio
async def test_get_library_albums_keeps_catalog_less_album_spread_over_catalog_albums() -> None:
    """Songs that sit on different catalog albums leave the library album as it is."""
    manager, api = _make_albums_manager([_library_album(1)])
    _stream_album_songs(
        api,
        {
            "l.album1": [
                _album_song_on(1, catalog_id="100", catalog_album_id="200"),
                _album_song_on(2, catalog_id="101", catalog_album_id="201"),
            ]
        },
    )

    albums = [album async for album in manager.get_library_albums()]

    assert [album.item_id for album in albums] == ["l.album1"]


@pytest.mark.asyncio
async def test_get_library_albums_reuses_song_check_of_catalog_less_album() -> None:
    """A second sync takes the catalog album from the cache instead of fetching the songs again."""
    manager, api = _make_albums_manager([_library_album(1)])
    _stream_album_songs(
        api, {"l.album1": [_album_song_on(1, catalog_id="100", catalog_album_id="200")]}
    )
    api.iter_all_items = MagicMock(side_effect=api.iter_all_items)

    first = [album async for album in manager.get_library_albums()]
    await asyncio.sleep(0)  # let the background cache write land
    second = [album async for album in manager.get_library_albums()]

    assert [album.item_id for album in first] == ["200"]
    assert [album.item_id for album in second] == ["200"]
    assert api.iter_all_items.call_count == 1


@pytest.mark.asyncio
async def test_get_library_albums_retries_failed_song_check() -> None:
    """A failed song lookup is not cached, so the next sync checks the songs again."""
    manager, api = _make_albums_manager([_library_album(1)])
    _stream_album_songs(
        api, {"l.album1": [_album_song_on(1, catalog_id="100", catalog_album_id="200")]}
    )
    songs = api.iter_all_items("me/library/albums/l.album1/tracks")
    api.iter_all_items = MagicMock(side_effect=[MusicAssistantError("boom"), songs])

    first = [album async for album in manager.get_library_albums()]
    await asyncio.sleep(0)
    second = [album async for album in manager.get_library_albums()]

    assert [album.item_id for album in first] == ["l.album1"]
    assert [album.item_id for album in second] == ["200"]


@pytest.mark.asyncio
async def test_get_library_playlists_sets_date_added_without_catalog() -> None:
    """A non-catalog library playlist row's dateAdded ends up on the yielded Playlist."""
    item = _library_playlist(1, has_catalog=False, date_added="2024-02-25T15:01:08Z")
    manager, api = _make_playlists_manager([item])

    playlists = [playlist async for playlist in manager.get_library_playlists()]

    assert len(playlists) == 1
    assert playlists[0].date_added == datetime(2024, 2, 25, 15, 1, 8, tzinfo=UTC)
    assert "dateAdded" in api.get_all_items.call_args.kwargs["extend"].split(",")


@pytest.mark.asyncio
async def test_get_library_playlists_carries_date_added_across_catalog_fetch() -> None:
    """The listing row's dateAdded survives the catalog refetch a hasCatalog playlist does."""
    item = _library_playlist(2, has_catalog=True, date_added="2016-01-02T03:04:05Z")
    catalog_playlist = Playlist(
        item_id="pl.2",
        provider="apple_music",
        name="Catalog Playlist",
        owner="me",
        provider_mappings={
            ProviderMapping(
                item_id="pl.2",
                provider_domain="apple_music",
                provider_instance="apple_music--test",
            )
        },
    )
    manager, _api = _make_playlists_manager([item], catalog_playlist=catalog_playlist)

    playlists = [playlist async for playlist in manager.get_library_playlists()]

    assert len(playlists) == 1
    assert playlists[0].date_added == datetime(2016, 1, 2, 3, 4, 5, tzinfo=UTC)
    # at the top level, which the catalog does not know either
    assert playlists[0].metadata.collections == []


@pytest.mark.asyncio
async def test_get_library_playlists_without_date_added_stays_none() -> None:
    """Playlists added before Apple started returning dateAdded keep date_added=None."""
    item = _library_playlist(3, has_catalog=False)
    manager, _api = _make_playlists_manager([item])

    playlists = [playlist async for playlist in manager.get_library_playlists()]

    assert len(playlists) == 1
    assert playlists[0].date_added is None


def _playlist_folder(folder_id: str, name: str) -> dict[str, Any]:
    """Build a folder as listed by its parent folder."""
    return {"id": folder_id, "type": "library-playlist-folders", "attributes": {"name": name}}


def _folder_entry(title: str, parents: list[str], sequence: int) -> MediaItemCollection:
    return MediaItemCollection(
        title=title,
        collection_type=CollectionType.FOLDER,
        parents=parents,
        provider_instance="apple_music--test",
        sequence=sequence,
    )


@pytest.mark.parametrize(
    ("live_folder", "live_collections"),
    [
        ([_library_playlist(4, has_catalog=False)], [_folder_entry("Live", ["Rock"], 1)]),
        # the API client returns a folder that is not found as empty
        ([], None),
        (RetriesExhausted("boom"), None),
    ],
)
async def test_get_library_playlists_sets_the_folders(
    live_folder: list[dict[str, Any]] | Exception,
    live_collections: list[MediaItemCollection] | None,
) -> None:
    """A playlist gets its folder, none at the top level, and None when it was not found."""
    listing = [_library_playlist(idx, has_catalog=False) for idx in (1, 2, 3, 4)]
    top_level, rock_1, rock_2, _ = listing
    responses = {
        "me/library/playlists": listing,
        "me/library/playlist-folders/p.playlistsroot/children": [
            _playlist_folder("p.rock", "Rock"),
            top_level,
        ],
        "me/library/playlist-folders/p.rock/children": [
            rock_2,
            _playlist_folder("p.live", "Live"),
            rock_1,
        ],
        "me/library/playlist-folders/p.live/children": live_folder,
    }
    manager, api = _make_playlists_manager([])
    api.get_all_items = AsyncMock(side_effect=lambda endpoint, **_: _respond(responses[endpoint]))

    playlists = [playlist async for playlist in manager.get_library_playlists()]

    assert {playlist.item_id: playlist.metadata.collections for playlist in playlists} == {
        "p.1": [],
        "p.2": [_folder_entry("Rock", [], 3)],
        "p.3": [_folder_entry("Rock", [], 1)],
        "p.4": live_collections,
    }


def _respond(response: list[dict[str, Any]] | Exception) -> list[dict[str, Any]]:
    if isinstance(response, Exception):
        raise response
    return response


def _library_artist(idx: int, *, date_added: str | None = None) -> dict[str, Any]:
    """Build a minimal me/library/artists listing item, optionally carrying a dateAdded."""
    attributes: dict[str, Any] = {"name": f"Artist {idx}"}
    if date_added is not None:
        attributes["dateAdded"] = date_added
    return {"id": f"l.artist{idx}", "type": "library-artists", "attributes": attributes}


def _make_artists_manager(
    items: list[dict[str, Any]],
) -> tuple[AppleMusicLibraryManager, MagicMock]:
    """Build a manager whose api.get_all_items returns ``items`` for the artists listing."""
    provider = MagicMock()
    provider.domain = "apple_music"
    provider.instance_id = "apple_music--test"
    api = provider.api_client
    api.get_all_items = AsyncMock(return_value=items)
    return AppleMusicLibraryManager(provider), api


@pytest.mark.asyncio
async def test_get_library_artists_sets_date_added_from_listing() -> None:
    """A library artist listing row's dateAdded ends up on the yielded Artist."""
    item = _library_artist(1, date_added="2024-02-25T15:01:08Z")
    manager, api = _make_artists_manager([item])

    artists = [artist async for artist in manager.get_library_artists()]

    assert len(artists) == 1
    assert artists[0].date_added == datetime(2024, 2, 25, 15, 1, 8, tzinfo=UTC)
    assert "dateAdded" in api.get_all_items.call_args.kwargs["extend"].split(",")


@pytest.mark.asyncio
async def test_get_library_artists_without_date_added_stays_none() -> None:
    """Artists added before Apple started returning dateAdded keep date_added=None."""
    item = _library_artist(2)
    manager, _api = _make_artists_manager([item])

    artists = [artist async for artist in manager.get_library_artists()]

    assert len(artists) == 1
    assert artists[0].date_added is None


@pytest.mark.asyncio
async def test_catalog_enriched_track_inherits_date_added_from_library_row() -> None:
    """A catalog-enriched track carries over dateAdded from its library row."""
    item = _library_song(1, catalog_id="c1")
    item["attributes"]["dateAdded"] = "2024-02-25T15:01:08Z"
    manager, _api, _state = _make_manager([item])

    tracks = [track async for track in manager.get_library_tracks()]

    assert len(tracks) == 1
    assert tracks[0].date_added == datetime(2024, 2, 25, 15, 1, 8, tzinfo=UTC)


@pytest.mark.asyncio
async def test_library_only_track_sets_date_added_from_own_row() -> None:
    """A library-only track (no catalog id) gets dateAdded from its own listing row."""
    item = _library_song(1, catalog_id=None)
    item["attributes"]["dateAdded"] = "2024-02-25T15:01:08Z"
    manager, _provider, _calls = _make_library_only_manager([item])

    tracks = [track async for track in manager.get_library_tracks()]

    assert len(tracks) == 1
    assert tracks[0].date_added == datetime(2024, 2, 25, 15, 1, 8, tzinfo=UTC)


@pytest.mark.asyncio
async def test_track_without_date_added_stays_none() -> None:
    """A track whose listing row has no dateAdded keeps date_added=None."""
    item = _library_song(1, catalog_id=None)
    manager, _provider, _calls = _make_library_only_manager([item])

    tracks = [track async for track in manager.get_library_tracks()]

    assert len(tracks) == 1
    assert tracks[0].date_added is None


@pytest.mark.asyncio
async def test_search_replacement_track_inherits_date_added_from_library_row() -> None:
    """A deprecated-catalog-id search replacement still inherits the library row's dateAdded."""
    provider = MagicMock()
    provider.domain = "apple_music"
    provider.instance_id = "apple_music--test"
    provider.storefront = "us"
    api = provider.api_client

    item = {
        "id": "i.1",
        "type": "library-songs",
        "attributes": {
            "name": "Test Track",
            "artistName": "Test Artist",
            "albumName": "Test Album",
            "playParams": {"id": "i.1", "catalogId": "c1"},
            "dateAdded": "2024-02-25T15:01:08Z",
        },
    }

    async def _iter(*_args: Any, **_kwargs: Any) -> Any:
        yield item

    api.iter_all_items = _iter
    # The catalog batch returns nothing for "c1": it is a deprecated catalog id.
    api.get_data = AsyncMock(return_value={"data": []})
    api.get_ratings = AsyncMock(return_value={})

    mock_track = _make_test_track(
        track_id="999",
        track_name="Test Track",
        artist_id="456",
        artist_name="Test Artist",
        album_id="789",
        album_name="Test Album",
    )
    search_results = MagicMock()
    search_results.tracks = [mock_track]
    provider.media_manager.search = AsyncMock(return_value=search_results)

    manager = AppleMusicLibraryManager(provider)
    tracks = [track async for track in manager.get_library_tracks()]

    assert len(tracks) == 1
    # the replacement, not the library-only fallback, which would also carry a date
    assert tracks[0].item_id == "999"
    assert tracks[0].date_added == datetime(2024, 2, 25, 15, 1, 8, tzinfo=UTC)


@pytest.mark.asyncio
async def test_library_only_track_keeps_date_added_after_detail_album_swap() -> None:
    """A weak-mapped library-only track's date_added survives even without dateAdded on detail."""
    item = _library_song(1, catalog_id=None)
    item["attributes"]["dateAdded"] = "2024-02-25T15:01:08Z"
    manager, _provider, _calls = _make_library_only_manager([item])

    tracks = [track async for track in manager.get_library_tracks()]

    assert len(tracks) == 1
    assert tracks[0].album is not None
    assert tracks[0].album.name == "Album i.1"
    assert tracks[0].date_added == datetime(2024, 2, 25, 15, 1, 8, tzinfo=UTC)


def _listing_song_with_nested_catalog(
    idx: int, *, catalog_id: str, withdrawn: bool
) -> dict[str, Any]:
    """Build a me/library/songs row as returned with include[songs]=artists,albums."""
    catalog: list[dict[str, Any]] = []
    if not withdrawn:
        catalog = [
            {
                "id": catalog_id,
                "type": "songs",
                "attributes": {
                    "name": f"Catalog {catalog_id}",
                    "artistName": "Catalog Artist",
                    "albumName": "Catalog Album",
                    "playParams": {"id": catalog_id},
                },
                "relationships": {
                    "artists": {
                        "data": [
                            {
                                "id": "58773161",
                                "type": "artists",
                                "attributes": {"name": "Catalog Artist"},
                            }
                        ]
                    },
                    "albums": {
                        "data": [
                            {
                                "id": "6769475033",
                                "type": "albums",
                                "attributes": {
                                    "name": "Catalog Album",
                                    "artistName": "Catalog Artist",
                                },
                            }
                        ]
                    },
                },
            }
        ]
    return {
        "id": f"i.{idx}",
        "type": "library-songs",
        "attributes": {
            "name": f"Track {idx}",
            "artistName": "Catalog Artist",
            "albumName": "Catalog Album",
            "playParams": {"id": f"i.{idx}", "catalogId": catalog_id},
            "dateAdded": "2024-02-25T15:01:08Z",
        },
        "relationships": {
            "catalog": {"data": catalog},
            "albums": {"data": []},
            "artists": {"data": []},
        },
    }


@pytest.mark.asyncio
async def test_track_sync_reads_catalog_relationships_from_listing() -> None:
    """Catalog artist and album come from the nested listing include, without a catalog batch."""
    provider = MagicMock()
    provider.domain = "apple_music"
    provider.instance_id = "apple_music--test"
    api = provider.api_client
    items = [
        _listing_song_with_nested_catalog(1, catalog_id="6769475071", withdrawn=False),
        _listing_song_with_nested_catalog(2, catalog_id="1111111111", withdrawn=True),
    ]

    async def _iter(*_args: Any, **_kwargs: Any) -> Any:
        for item in items:
            yield item

    api.iter_all_items = _iter
    api.get_data = AsyncMock()
    api.get_ratings = AsyncMock(return_value={"6769475071": True})
    search_results = MagicMock()
    search_results.tracks = []
    provider.media_manager.search = AsyncMock(return_value=search_results)

    manager = AppleMusicLibraryManager(provider)
    tracks = {track.name: track async for track in manager.get_library_tracks()}

    api.get_data.assert_not_called()
    api.get_ratings.assert_awaited_once_with(["6769475071", "1111111111"], MediaType.TRACK)
    catalog_track = tracks["Catalog 6769475071"]
    assert catalog_track.item_id == "6769475071"
    assert catalog_track.album is not None
    assert catalog_track.album.item_id == "6769475033"
    assert [artist.item_id for artist in catalog_track.artists] == ["58773161"]
    assert catalog_track.favorite is True
    assert catalog_track.date_added == datetime(2024, 2, 25, 15, 1, 8, tzinfo=UTC)
    # the withdrawn id still goes through the search fallback, then is marked unavailable
    provider.media_manager.search.assert_awaited_once()
    withdrawn_track = tracks["Track 2"]
    assert all(not mapping.available for mapping in withdrawn_track.provider_mappings)


class _FakeCache:
    """In-memory stand-in for the cache controller."""

    def __init__(self) -> None:
        self.data: dict[tuple[str, int], Any] = {}
        self.get = AsyncMock(side_effect=self._get)
        self.set = AsyncMock(side_effect=self._set)

    async def _get(self, key: str, provider: str = "", category: int = 0, **_: Any) -> Any:
        return self.data.get((key, category))

    async def _set(
        self, key: str, data: Any, provider: str = "", category: int = 0, **_: Any
    ) -> None:
        self.data[(key, category)] = data


def _purchase(idx: int, purchased_id: str, *, library_album: bool = False) -> dict[str, Any]:
    """Build a me/library/songs row of a purchase, optionally with its library album."""
    item = _library_song(idx, catalog_id=None)
    item["attributes"]["playParams"]["purchasedId"] = purchased_id
    if library_album:
        item["attributes"]["albumName"] = "Purchased Album"
        item["relationships"] = {
            "albums": {
                "data": [
                    {
                        "id": "l.album",
                        "type": "library-albums",
                        "attributes": {"name": "Purchased Album"},
                    }
                ]
            }
        }
    return item


def _make_purchases_manager(
    items: list[dict[str, Any]], on_sale: set[str]
) -> tuple[AppleMusicLibraryManager, MagicMock, list[tuple[str, dict[str, Any]]]]:
    """Build a manager streaming library-only songs, where Apple still sells ``on_sale``."""
    manager, provider, calls = _make_library_only_manager(items)
    provider.mass.cache = _FakeCache()
    manager.mass = provider.mass
    items_by_id = {item["id"]: item for item in items}

    async def _get_data(endpoint: str, **kwargs: Any) -> dict[str, Any]:
        calls.append((endpoint, kwargs))
        if not endpoint.startswith("catalog/"):
            details = [copy.deepcopy(items_by_id[item_id]) for item_id in kwargs["ids"].split(",")]
            for detail in details:
                detail["attributes"]["albumName"] = f"Album {detail['id']}"
            return {"data": details}
        found = [{"id": item_id} for item_id in kwargs["ids"].split(",") if item_id in on_sale]
        if not found:
            raise MediaNotFoundError("none of these exist")
        return {"data": found}

    provider.api_client.get_data = AsyncMock(side_effect=_get_data)
    return manager, provider, calls


def _available(track: Track) -> bool:
    return all(mapping.available for mapping in track.provider_mappings)


def _purchase_lookups(calls: list[tuple[str, dict[str, Any]]]) -> list[str]:
    return [kwargs["ids"] for endpoint, kwargs in calls if endpoint.startswith("catalog/")]


@pytest.mark.parametrize("library_album", [False, True])
async def test_sync_marks_only_the_purchases_apple_still_sells(library_album: bool) -> None:
    """A purchase still sold becomes available, a revoked one and uploads keep their state."""
    items = [
        _purchase(1, "397010985", library_album=library_album),
        _purchase(2, "915794195", library_album=library_album),
        _library_song(3, catalog_id=None),
    ]
    manager, _provider, calls = _make_purchases_manager(items, on_sale={"397010985"})

    tracks = {track.item_id: track async for track in manager.get_library_tracks()}

    assert _available(tracks["i.1"])
    assert not _available(tracks["i.2"])
    assert _available(tracks["i.3"])
    assert _purchase_lookups(calls) == ["397010985,915794195"]
    # the listing-only path keeps the parsed track, the other path swaps in the detail
    detail_ids = [
        kwargs["ids"].split(",") for endpoint, kwargs in calls if endpoint == "me/library/songs"
    ]
    assert any("i.1" in ids for ids in detail_ids) is not library_album


async def test_sync_answers_known_purchases_from_the_cache() -> None:
    """Both outcomes are cached, so a second sync asks Apple nothing about the purchases."""
    items = [_purchase(1, "397010985"), _purchase(2, "915794195")]
    manager, _provider, calls = _make_purchases_manager(items, on_sale={"397010985"})
    [track async for track in manager.get_library_tracks()]
    calls.clear()

    tracks = {track.item_id: track async for track in manager.get_library_tracks()}

    assert _purchase_lookups(calls) == []
    assert _available(tracks["i.1"])
    assert not _available(tracks["i.2"])


async def test_sync_survives_a_throttled_purchase_lookup() -> None:
    """A failed lookup leaves the purchases unavailable, is not cached and keeps the sync going."""
    items = [_purchase(1, "397010985"), _library_song(2, catalog_id=None)]
    manager, provider, calls = _make_purchases_manager(items, on_sale={"397010985"})
    library_get_data = provider.api_client.get_data.side_effect

    async def _throttled(endpoint: str, **kwargs: Any) -> dict[str, Any]:
        if endpoint.startswith("catalog/"):
            raise RetriesExhausted("throttled")
        return cast("dict[str, Any]", await library_get_data(endpoint, **kwargs))

    provider.api_client.get_data = AsyncMock(side_effect=_throttled)

    tracks = {track.item_id: track async for track in manager.get_library_tracks()}

    assert not _available(tracks["i.1"])
    assert _available(tracks["i.2"])
    assert provider.mass.cache.data == {}

    provider.api_client.get_data = AsyncMock(side_effect=library_get_data)
    tracks = {track.item_id: track async for track in manager.get_library_tracks()}

    assert _available(tracks["i.1"])
    assert _purchase_lookups(calls) == ["397010985"]


async def test_sync_without_purchases_makes_no_lookup() -> None:
    """A library without purchases costs no extra request."""
    manager, _provider, calls = _make_purchases_manager(
        [_library_song(1, catalog_id=None)], on_sale=set()
    )

    [track async for track in manager.get_library_tracks()]

    assert _purchase_lookups(calls) == []
