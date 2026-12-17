"""Tests for the Smart Playlist plugin provider."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.media_items import (
    Genre,
    ProviderMapping,
    Track,
)
from music_assistant_models.media_items.metadata import MediaItemMetadata

from music_assistant.providers.smart_playlist import (
    SmartPlaylistProvider,
)
from music_assistant.providers.smart_playlist.helpers import (
    SmartPlaylistRules,
)
from tests.providers.smart_playlist.helpers import (
    _library_track,
    _make_mock_track,
)

if TYPE_CHECKING:
    from music_assistant_models.enums import (
        MediaType,
    )

# ---------------------------------------------------------------------------
# Database genre enrichment tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enrich_tracks_with_db_genres_adds_missing_genres() -> None:
    """_enrich_tracks_with_db_genres should query DB and add genres to tracks without them."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    # Track with no metadata.genres
    track_no_genres = Track(
        item_id="123",
        provider="library",
        name="Track Without Genres",
        uri="library://track/123",
        provider_mappings={
            ProviderMapping(
                item_id="123",
                provider_domain="library",
                provider_instance="library",
                available=True,
            )
        },
    )
    track_no_genres.metadata = MediaItemMetadata()
    track_no_genres.metadata.genres = None

    # Mock genre controller response: track 123 has genres "Rock" and "Alternative"
    rock_genre = Genre(item_id="1", provider="library", name="Rock", provider_mappings=set())
    alternative_genre = Genre(
        item_id="2", provider="library", name="Alternative", provider_mappings=set()
    )
    mass.music.genres.get_genres_for_media_item = AsyncMock(
        return_value=[rock_genre, alternative_genre]
    )

    await plugin._enrich_tracks_with_db_genres([track_no_genres])

    genres = track_no_genres.metadata.genres
    assert genres == {"Rock", "Alternative"}
    mass.music.genres.get_genres_for_media_item.assert_called_once()  # type: ignore[unreachable]


@pytest.mark.asyncio
async def test_enrich_tracks_with_db_genres_looks_up_up_to_the_cap_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The genres of more tracks than the cap are looked up a batch at a time."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    monkeypatch.setattr("music_assistant.providers.smart_playlist.evaluator.FETCH_LIMIT", 2)
    tracks = [_library_track(str(i)) for i in range(5)]
    rock_genre = Genre(item_id="1", provider="library", name="Rock", provider_mappings=set())
    running = 0
    most_running = 0

    async def get_genres(_media_type: MediaType, _track_id: int) -> list[Genre]:
        nonlocal running, most_running
        running += 1
        most_running = max(most_running, running)
        await asyncio.sleep(0)
        running -= 1
        return [rock_genre]

    mass.music.genres.get_genres_for_media_item = AsyncMock(side_effect=get_genres)

    await plugin._enrich_tracks_with_db_genres(tracks)

    assert all(t.metadata.genres == {"Rock"} for t in tracks)
    assert most_running == 2


@pytest.mark.asyncio
async def test_enrich_tracks_with_db_genres_skips_tracks_with_existing_genres() -> None:
    """Tracks that already have genres should not be queried."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    # Track with existing genres
    track_with_genres = Track(
        item_id="456",
        provider="library",
        name="Track With Genres",
        uri="library://track/456",
        provider_mappings={
            ProviderMapping(
                item_id="456",
                provider_domain="library",
                provider_instance="library",
                available=True,
            )
        },
    )
    track_with_genres.metadata = MediaItemMetadata()
    track_with_genres.metadata.genres = {"Pop", "Dance"}

    mass.music.genres.get_genres_for_media_item = AsyncMock()

    await plugin._enrich_tracks_with_db_genres([track_with_genres])

    # Should not query genres controller since track already has genres
    mass.music.genres.get_genres_for_media_item.assert_not_called()
    assert track_with_genres.metadata.genres == {"Pop", "Dance"}


@pytest.mark.asyncio
async def test_enrich_tracks_with_db_genres_only_queries_library_tracks() -> None:
    """Non-library tracks (streaming) should not be queried."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    # Streaming track (item_id is not a digit string)
    streaming_track = Track(
        item_id="spotify:track:abc123",
        provider="spotify",
        name="Streaming Track",
        uri="spotify://track/abc123",
        provider_mappings={
            ProviderMapping(
                item_id="spotify:track:abc123",
                provider_domain="spotify",
                provider_instance="spotify_instance",
                available=True,
            )
        },
    )

    mass.music.genres.get_genres_for_media_item = AsyncMock()
    mass.music.tracks.get_library_item_by_prov_id = AsyncMock(return_value=None)

    await plugin._enrich_tracks_with_db_genres([streaming_track])

    # Should not query genres controller for non-library tracks
    mass.music.genres.get_genres_for_media_item.assert_not_called()


@pytest.mark.asyncio
async def test_enrich_tracks_with_db_genres_handles_empty_list() -> None:
    """Empty track list should return immediately without querying."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    mass.music.genres.get_genres_for_media_item = AsyncMock()

    await plugin._enrich_tracks_with_db_genres([])

    mass.music.genres.get_genres_for_media_item.assert_not_called()


@pytest.mark.asyncio
async def test_seed_mode_checks_genre_links_when_excluded_genres_present() -> None:
    """Seed mode checks excluded genres by the library links, without enriching genres."""
    mass = MagicMock()
    mass.music.genres.tracks_in_genres = AsyncMock(return_value=set())
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    # Create a library track without genres
    track = MagicMock()
    track.item_id = "123"
    track.uri = "library://track/123"
    track.provider = "library"
    track.available = True
    track.metadata = MagicMock()
    track.metadata.genres = None
    track.metadata.popularity = 50

    # Mock _tracks_from_seeds to return our test track
    cast("Any", plugin)._tracks_from_seeds = AsyncMock(return_value=[track])

    # Mock _enrich_tracks_with_db_genres to verify it is not called
    enrich_mock = AsyncMock()
    cast("Any", plugin)._enrich_tracks_with_db_genres = enrich_mock

    # Mock required methods
    cast("Any", plugin)._resolve_excluded_genre_names = AsyncMock(return_value={"rock"})
    cast("Any", plugin)._get_album_ids_for_types = AsyncMock(return_value=[])
    cast("Any", plugin)._apply_exclusions = MagicMock(return_value=[track])
    cast("Any", plugin)._deduplicate_tracks = MagicMock(return_value=[track])

    # Test with excluded_genre_ids only (no included genres)
    rules = SmartPlaylistRules(
        seed_track_uris=["library://track/99"],
        excluded_genre_ids=[1],
        limit=10,
    )
    await plugin._evaluate_rules(rules)

    enrich_mock.assert_not_called()
    mass.music.genres.tracks_in_genres.assert_awaited_once_with([1], [track])


@pytest.mark.asyncio
async def test_enrich_tracks_with_db_genres_handles_duplicate_item_ids() -> None:
    """Multiple Track objects with the same item_id should all be enriched."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    # Create two different Track objects with the same library item_id
    mapping1 = ProviderMapping(
        item_id="123",
        provider_domain="library",
        provider_instance="library",
        available=True,
    )
    track1 = Track(
        item_id="spotify:track:abc",
        provider="spotify",
        name="Track 1",
        uri="spotify://track/abc",
        provider_mappings={mapping1},
    )
    track1.metadata = MediaItemMetadata()
    track1.metadata.genres = None

    mapping2 = ProviderMapping(
        item_id="123",
        provider_domain="library",
        provider_instance="library",
        available=True,
    )
    track2 = Track(
        item_id="spotify:track:def",
        provider="spotify",
        name="Track 2",
        uri="spotify://track/def",
        provider_mappings={mapping2},
    )
    track2.metadata = MediaItemMetadata()
    track2.metadata.genres = None

    # Mock genre controller response
    rock_genre = Genre(item_id="1", provider="library", name="Rock", provider_mappings=set())
    alternative_genre = Genre(
        item_id="2", provider="library", name="Alternative", provider_mappings=set()
    )
    mass.music.genres.get_genres_for_media_item = AsyncMock(
        return_value=[rock_genre, alternative_genre]
    )
    library_track = MagicMock()
    library_track.item_id = "123"
    mass.music.tracks.get_library_item_by_prov_id = AsyncMock(return_value=library_track)

    await plugin._enrich_tracks_with_db_genres([track1, track2])

    # Both tracks should have been enriched
    assert track1.metadata.genres == {"Rock", "Alternative"}
    genres2 = track2.metadata.genres  # type: ignore[unreachable]
    assert genres2 == {"Rock", "Alternative"}


# ---------------------------------------------------------------------------
# Genre AND logic filtering tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_filter_tracks_with_all_genres_filters_correctly() -> None:  # noqa: PLR0915
    """_filter_tracks_with_all_genres returns only tracks that have ALL required genres."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    # Create mock tracks:
    # Track 1: Library track (direct)
    track_1 = _make_mock_track("1", uri="library://track/101")
    track_1.provider = "library"
    track_1.item_id = "101"

    # Track 2: Spotify track with library mapping
    track_2 = _make_mock_track("2", uri="spotify://track/abc")
    track_2.provider = "spotify"
    track_2.item_id = "abc"
    track_2_mapping = MagicMock()
    track_2_mapping.provider_domain = "spotify"
    track_2_mapping.provider_instance = None
    track_2_mapping.item_id = "abc"  # Provider's item ID
    track_2.provider_mappings = [track_2_mapping]

    # Track 3: Apple Music track with library mapping
    track_3 = _make_mock_track("3", uri="apple_music://track/xyz")
    track_3.provider = "apple_music"
    track_3.item_id = "xyz"
    track_3_mapping = MagicMock()
    track_3_mapping.provider_domain = "apple_music"
    track_3_mapping.provider_instance = None
    track_3_mapping.item_id = "xyz"  # Provider's item ID
    track_3.provider_mappings = [track_3_mapping]

    tracks = [track_1, track_2, track_3]

    # Mock get_library_item_by_prov_id to resolve provider items to library items
    async def mock_get_library_item(
        item_id: str, provider_instance_id_or_domain: str
    ) -> MagicMock | None:
        if provider_instance_id_or_domain == "spotify" and item_id == "abc":
            lib_track = MagicMock()
            lib_track.item_id = "102"  # Library DB ID
            return lib_track
        if provider_instance_id_or_domain == "apple_music" and item_id == "xyz":
            lib_track = MagicMock()
            lib_track.item_id = "103"  # Library DB ID
            return lib_track
        return None

    cast("Any", plugin.mass.music.tracks).get_library_item_by_prov_id = mock_get_library_item

    # Mock genres for each track:
    # Track 101: has genres 10 and 20 (matches requirement)
    # Track 102: has only genre 10 (missing 20, should be filtered out)
    # Track 103: has genres 10, 20, and 30 (matches requirement with extra genre)
    async def mock_get_genres(_media_type: Any, media_id: int) -> list[MagicMock]:
        genre_10 = MagicMock()
        genre_10.item_id = "10"
        genre_20 = MagicMock()
        genre_20.item_id = "20"
        genre_30 = MagicMock()
        genre_30.item_id = "30"

        if media_id == 101:
            return [genre_10, genre_20]
        if media_id == 102:
            return [genre_10]
        if media_id == 103:
            return [genre_10, genre_20, genre_30]
        return []

    cast("Any", plugin.mass.music.genres).get_genres_for_media_item = mock_get_genres

    # Require genres 10 AND 20
    result = await plugin._filter_tracks_with_all_genres(cast("Any", tracks), [10, 20])

    # Only tracks 1 and 3 should be returned (have both genres 10 and 20)
    assert len(result) == 2
    result_uris = {t.uri for t in result}
    assert "library://track/101" in result_uris
    assert "apple_music://track/xyz" in result_uris
    assert "spotify://track/abc" not in result_uris


@pytest.mark.asyncio
async def test_filter_tracks_with_all_genres_preserves_order() -> None:
    """_filter_tracks_with_all_genres preserves the original track order."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    # Create tracks in specific order: 103, 101, 102
    track_3 = _make_mock_track("3", uri="library://track/103")
    track_3.provider = "library"
    track_3.item_id = "103"

    track_1 = _make_mock_track("1", uri="spotify://track/abc")
    track_1.provider = "spotify"
    track_1.item_id = "abc"
    track_1_mapping = MagicMock()
    track_1_mapping.provider_domain = "spotify"
    track_1_mapping.provider_instance = None
    track_1_mapping.item_id = "abc"  # Provider's item ID
    track_1.provider_mappings = [track_1_mapping]

    track_2 = _make_mock_track("2", uri="apple_music://track/xyz")
    track_2.provider = "apple_music"
    track_2.item_id = "xyz"
    track_2_mapping = MagicMock()
    track_2_mapping.provider_domain = "apple_music"
    track_2_mapping.provider_instance = None
    track_2_mapping.item_id = "xyz"  # Provider's item ID
    track_2.provider_mappings = [track_2_mapping]

    tracks = [track_3, track_1, track_2]

    # Mock get_library_item_by_prov_id to resolve provider items to library items
    async def mock_get_library_item(
        item_id: str, provider_instance_id_or_domain: str
    ) -> MagicMock | None:
        if provider_instance_id_or_domain == "spotify" and item_id == "abc":
            lib_track = MagicMock()
            lib_track.item_id = "101"  # Library DB ID
            return lib_track
        if provider_instance_id_or_domain == "apple_music" and item_id == "xyz":
            lib_track = MagicMock()
            lib_track.item_id = "102"  # Library DB ID
            return lib_track
        return None

    cast("Any", plugin.mass.music.tracks).get_library_item_by_prov_id = mock_get_library_item

    # All three tracks have both required genres
    async def mock_get_genres(_media_type: Any, _media_id: int) -> list[MagicMock]:
        genre_10 = MagicMock()
        genre_10.item_id = "10"
        genre_20 = MagicMock()
        genre_20.item_id = "20"
        return [genre_10, genre_20]

    cast("Any", plugin.mass.music.genres).get_genres_for_media_item = mock_get_genres

    result = await plugin._filter_tracks_with_all_genres(cast("Any", tracks), [10, 20])

    # Order should be preserved: track 3, track 1, track 2
    assert len(result) == 3
    assert result[0].uri == "library://track/103"
    assert result[1].uri == "spotify://track/abc"
    assert result[2].uri == "apple_music://track/xyz"


@pytest.mark.asyncio
async def test_filter_tracks_with_all_genres_handles_non_numeric_genre_ids() -> None:
    """_filter_tracks_with_all_genres ignores genres with non-numeric IDs."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    track_1 = _make_mock_track("1", uri="library://track/101")
    track_1.provider = "library"
    track_1.item_id = "101"

    tracks = [track_1]

    # Return a mix of numeric and non-numeric genre IDs
    async def mock_get_genres(_media_type: Any, _media_id: int) -> list[MagicMock]:
        genre_10 = MagicMock()
        genre_10.item_id = "10"
        genre_20 = MagicMock()
        genre_20.item_id = "20"
        genre_invalid = MagicMock()
        genre_invalid.item_id = "bandcamp:123-456"  # non-numeric
        return [genre_10, genre_20, genre_invalid]

    cast("Any", plugin.mass.music.genres).get_genres_for_media_item = mock_get_genres

    # Should still match because track has genres 10 and 20 (ignoring the invalid one)
    result = await plugin._filter_tracks_with_all_genres(cast("Any", tracks), [10, 20])

    assert len(result) == 1
    assert result[0].uri == "library://track/101"
