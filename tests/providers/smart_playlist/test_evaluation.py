"""Tests for the Smart Playlist plugin provider."""

from __future__ import annotations

import time
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import (
    AlbumType,
)
from music_assistant_models.media_items import (
    ProviderMapping,
    Track,
)

from music_assistant.providers.smart_playlist import (
    SmartPlaylistProvider,
)
from music_assistant.providers.smart_playlist.helpers import (
    LOGIC_AND,
    LOGIC_OR,
    SmartPlaylistRules,
)
from tests.providers.smart_playlist.helpers import (
    _make_mock_track,
)


@pytest.mark.asyncio
async def test_evaluate_and_no_filters_returns_library() -> None:
    """With no filters, AND logic returns the entire library."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    tracks = [_make_mock_track(str(i), f"library://track/{i}") for i in range(10)]
    cast("Any", plugin)._get_library_tracks = AsyncMock(return_value=tracks)

    rules = SmartPlaylistRules(logic=LOGIC_AND, limit=10)
    result = await plugin._evaluate_and(rules)
    assert len(result) == 10


@pytest.mark.asyncio
async def test_evaluate_and_artist_filter() -> None:
    """AND logic filters tracks to only those from the specified artists."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    artist_a = _make_mock_track("1", artist_ids=["10"])
    artist_b = _make_mock_track("2", artist_ids=["20"])
    cast("Any", plugin)._get_library_tracks = AsyncMock(return_value=[artist_a, artist_b])

    rules = SmartPlaylistRules(artist_ids=[10], logic=LOGIC_AND, limit=10)
    result = await plugin._evaluate_and(rules)
    assert len(result) == 1
    assert result[0].item_id == "1"


@pytest.mark.asyncio
async def test_evaluate_or_genre_and_artist_union() -> None:
    """OR logic returns union of genre tracks and artist tracks."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    genre_track = _make_mock_track("1", uri="library://track/1", artist_ids=["99"])
    artist_track = _make_mock_track("2", uri="library://track/2", artist_ids=["10"])

    async def mock_get_library(**kwargs: Any) -> list[MagicMock]:
        if kwargs.get("genre_ids"):
            return [genre_track]
        return [genre_track, artist_track]

    cast("Any", plugin)._get_library_tracks = mock_get_library

    rules = SmartPlaylistRules(
        genre_ids=[5],
        artist_ids=[10],
        logic=LOGIC_OR,
        limit=10,
    )
    result = await plugin._evaluate_or(rules)
    uris = {t.uri for t in result}
    assert "library://track/1" in uris
    assert "library://track/2" in uris


@pytest.mark.asyncio
async def test_popularity_filter_applied() -> None:
    """Tracks below min_popularity are filtered out."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    low_pop = _make_mock_track("1", uri="library://track/1", popularity=30)
    high_pop = _make_mock_track("2", uri="library://track/2", popularity=80)
    cast("Any", plugin)._get_library_tracks = AsyncMock(return_value=[low_pop, high_pop])

    rules = SmartPlaylistRules(min_popularity=50, logic=LOGIC_AND, limit=10)
    result = await plugin._evaluate_rules(rules)
    assert all(t.metadata.popularity is None or t.metadata.popularity >= 50 for t in result)
    uris = [t.uri for t in result]
    assert "library://track/1" not in uris
    assert "library://track/2" in uris


@pytest.mark.asyncio
async def test_favorites_only_filter() -> None:
    """favorites_only=True passes favorite=True to the DB query layer."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    fav = _make_mock_track("1", uri="library://track/1", favorite=True)
    not_fav = _make_mock_track("2", uri="library://track/2", favorite=False)
    all_tracks = [fav, not_fav]

    async def mock_get_library(**kwargs: Any) -> list[MagicMock]:
        if kwargs.get("favorite") is True:
            return [t for t in all_tracks if t.favorite]
        return all_tracks

    cast("Any", plugin)._get_library_tracks = mock_get_library

    rules = SmartPlaylistRules(favorites_only=True, logic=LOGIC_AND, limit=10)
    result = await plugin._evaluate_rules(rules)
    uris = [t.uri for t in result]
    assert "library://track/1" in uris
    assert "library://track/2" not in uris


@pytest.mark.asyncio
async def test_explicit_only_filter() -> None:
    """explicit=True passes explicit=True to _get_library_tracks for SQL filtering."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    explicit_track = _make_mock_track("1", uri="library://track/1", explicit=True)
    clean_track = _make_mock_track("2", uri="library://track/2", explicit=False)
    unknown_track = _make_mock_track("3", uri="library://track/3", explicit=None)

    async def mock_get_library(**kwargs: Any) -> list[MagicMock]:
        explicit_filter = kwargs.get("explicit")
        all_tracks = [explicit_track, clean_track, unknown_track]
        if explicit_filter is True:
            # Simulate SQL filter: json_extract(...) = 1
            return [t for t in all_tracks if t.metadata.explicit is True]
        if explicit_filter is False:
            # Simulate SQL filter: IS NULL OR = 0
            return [t for t in all_tracks if t.metadata.explicit is not True]
        return all_tracks

    cast("Any", plugin)._get_library_tracks = mock_get_library

    # Test explicit only
    rules = SmartPlaylistRules(explicit=True, logic=LOGIC_AND, limit=10)
    result = await plugin._evaluate_rules(rules)
    uris = [t.uri for t in result]
    assert "library://track/1" in uris
    assert "library://track/2" not in uris
    assert "library://track/3" not in uris


@pytest.mark.asyncio
async def test_no_explicit_filter() -> None:
    """explicit=False excludes explicit tracks via SQL filtering."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    explicit_track = _make_mock_track("1", uri="library://track/1", explicit=True)
    clean_track = _make_mock_track("2", uri="library://track/2", explicit=False)
    unknown_track = _make_mock_track("3", uri="library://track/3", explicit=None)

    async def mock_get_library(**kwargs: Any) -> list[MagicMock]:
        explicit_filter = kwargs.get("explicit")
        all_tracks = [explicit_track, clean_track, unknown_track]
        if explicit_filter is True:
            return [t for t in all_tracks if t.metadata.explicit is True]
        if explicit_filter is False:
            # Simulate SQL filter: IS NULL OR = 0
            return [t for t in all_tracks if t.metadata.explicit is not True]
        return all_tracks

    cast("Any", plugin)._get_library_tracks = mock_get_library

    # Test no explicit
    rules = SmartPlaylistRules(explicit=False, logic=LOGIC_AND, limit=10)
    result = await plugin._evaluate_rules(rules)
    uris = [t.uri for t in result]
    assert "library://track/1" not in uris
    assert "library://track/2" in uris
    assert "library://track/3" in uris


@pytest.mark.asyncio
async def test_allow_explicit_filter() -> None:
    """explicit=None returns all tracks regardless of explicit flag."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    explicit_track = _make_mock_track("1", uri="library://track/1", explicit=True)
    clean_track = _make_mock_track("2", uri="library://track/2", explicit=False)
    unknown_track = _make_mock_track("3", uri="library://track/3", explicit=None)

    all_tracks = [explicit_track, clean_track, unknown_track]
    cast("Any", plugin)._get_library_tracks = AsyncMock(return_value=all_tracks)

    # Test allow explicit (no filter)
    rules = SmartPlaylistRules(explicit=None, logic=LOGIC_AND, limit=10)
    result = await plugin._evaluate_rules(rules)
    uris = [t.uri for t in result]
    assert "library://track/1" in uris
    assert "library://track/2" in uris
    assert "library://track/3" in uris


@pytest.mark.asyncio
async def test_explicit_filter_generates_sql_query_parts() -> None:
    """_get_library_tracks passes explicit parameter correctly to library_items."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    # Mock tracks.library_items to capture kwargs
    library_items_mock = AsyncMock(return_value=[])
    mass.music.tracks.library_items = library_items_mock

    # Test explicit=True passes correctly
    await plugin._get_library_tracks(explicit=True, limit=10)
    call_kwargs = library_items_mock.call_args.kwargs
    assert call_kwargs["explicit"] is True

    # Test explicit=False passes correctly
    library_items_mock.reset_mock()
    await plugin._get_library_tracks(explicit=False, limit=10)
    call_kwargs = library_items_mock.call_args.kwargs
    assert call_kwargs["explicit"] is False

    # Test explicit=None passes correctly
    library_items_mock.reset_mock()
    await plugin._get_library_tracks(explicit=None, limit=10)
    call_kwargs = library_items_mock.call_args.kwargs
    assert call_kwargs["explicit"] is None


@pytest.mark.asyncio
async def test_folder_rule_is_the_base_in_and_and_a_source_in_or(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Folder tracks are the base in AND logic and add a source in OR logic."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    folders = ["filesystem_local--abc://Rock"]

    folder_track = _make_mock_track("1", uri="library://track/1", favorite=True)
    other_folder_track = _make_mock_track("3", uri="library://track/3")
    fav_track = _make_mock_track("2", uri="library://track/2", favorite=True)
    folder_mock = AsyncMock(return_value=[folder_track, other_folder_track])
    library_mock = AsyncMock(return_value=[fav_track])
    cast("Any", plugin)._folder_tracks = folder_mock
    cast("Any", plugin)._get_library_tracks = library_mock

    result = await plugin._evaluate_and(SmartPlaylistRules(folder_paths=folders, limit=10))
    assert result == [folder_track, other_folder_track]
    library_mock.assert_not_called()

    # favorites narrow the folder tracks down instead of querying the library
    result = await plugin._evaluate_and(
        SmartPlaylistRules(folder_paths=folders, favorites_only=True, limit=10)
    )
    assert result == [folder_track]
    library_mock.assert_not_called()

    result = await plugin._evaluate_or(
        SmartPlaylistRules(folder_paths=folders, favorites_only=True, logic=LOGIC_OR, limit=10)
    )
    assert {t.uri for t in result} == {
        "library://track/1",
        "library://track/2",
        "library://track/3",
    }

    # a folder holding more tracks than the cap keeps a sparse favorite
    monkeypatch.setattr("music_assistant.providers.smart_playlist.evaluator.FETCH_LIMIT", 1)
    result = await plugin._evaluate_and(
        SmartPlaylistRules(folder_paths=folders, favorites_only=True, limit=10)
    )
    assert result == [folder_track]

    # the genres are looked up a batch up to the cap at a time
    genres_mock = AsyncMock(
        side_effect=lambda tracks, _genre_ids: [t for t in tracks if t.favorite]
    )
    cast("Any", plugin)._filter_tracks_with_all_genres = genres_mock
    result = await plugin._evaluate_and(
        SmartPlaylistRules(folder_paths=folders, genre_ids=[1], limit=10)
    )
    assert result == [folder_track]
    assert all(len(call.args[0]) == 1 for call in genres_mock.call_args_list)

    # a track the artist filter keeps is found after the genre matches in earlier batches
    genres_mock.side_effect = lambda tracks, _genre_ids: tracks
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.evaluator.random.shuffle", lambda _x: None
    )
    artist_track = _make_mock_track("4", uri="library://track/4", artist_ids=["7"])
    folder_mock.return_value = [folder_track, other_folder_track, artist_track]
    result = await plugin._evaluate_and(
        SmartPlaylistRules(folder_paths=folders, genre_ids=[1], artist_ids=[7], limit=1)
    )
    assert result == [artist_track]


@pytest.mark.asyncio
async def test_limit_is_respected() -> None:
    """Result is capped at rules.limit."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    tracks = [_make_mock_track(str(i), f"library://track/{i}") for i in range(50)]
    cast("Any", plugin)._get_library_tracks = AsyncMock(return_value=tracks)

    rules = SmartPlaylistRules(limit=5)
    result = await plugin._evaluate_rules(rules)
    assert len(result) <= 5


@pytest.mark.asyncio
async def test_duration_filter_min_only() -> None:
    """Tracks shorter than min_duration are filtered out."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    short_track = _make_mock_track("1", uri="library://track/1", duration=120)  # 2 minutes
    long_track = _make_mock_track("2", uri="library://track/2", duration=300)  # 5 minutes
    cast("Any", plugin)._get_library_tracks = AsyncMock(return_value=[short_track, long_track])

    rules = SmartPlaylistRules(min_duration=180, logic=LOGIC_AND, limit=10)  # 3 minutes min
    result = await plugin._evaluate_rules(rules)
    uris = [t.uri for t in result]
    assert "library://track/1" not in uris  # too short
    assert "library://track/2" in uris


@pytest.mark.asyncio
async def test_duration_filter_max_only() -> None:
    """Tracks longer than max_duration are filtered out."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    short_track = _make_mock_track("1", uri="library://track/1", duration=120)  # 2 minutes
    long_track = _make_mock_track("2", uri="library://track/2", duration=600)  # 10 minutes
    cast("Any", plugin)._get_library_tracks = AsyncMock(return_value=[short_track, long_track])

    rules = SmartPlaylistRules(max_duration=300, logic=LOGIC_AND, limit=10)  # 5 minutes max
    result = await plugin._evaluate_rules(rules)
    uris = [t.uri for t in result]
    assert "library://track/1" in uris
    assert "library://track/2" not in uris  # too long


@pytest.mark.asyncio
async def test_duration_filter_between() -> None:
    """Only tracks within min_duration and max_duration pass."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    too_short = _make_mock_track("1", uri="library://track/1", duration=120)  # 2 min
    just_right = _make_mock_track("2", uri="library://track/2", duration=240)  # 4 min
    too_long = _make_mock_track("3", uri="library://track/3", duration=600)  # 10 min
    cast("Any", plugin)._get_library_tracks = AsyncMock(
        return_value=[too_short, just_right, too_long]
    )

    rules = SmartPlaylistRules(
        min_duration=180, max_duration=300, logic=LOGIC_AND, limit=10
    )  # 3-5 minutes
    result = await plugin._evaluate_rules(rules)
    uris = [t.uri for t in result]
    assert "library://track/1" not in uris  # too short
    assert "library://track/2" in uris  # perfect
    assert "library://track/3" not in uris  # too long


@pytest.mark.asyncio
async def test_duration_filter_skips_tracks_without_duration() -> None:
    """Tracks with duration=None are excluded when duration filter is active."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    no_duration = _make_mock_track("1", uri="library://track/1", duration=None)
    has_duration = _make_mock_track("2", uri="library://track/2", duration=240)
    cast("Any", plugin)._get_library_tracks = AsyncMock(return_value=[no_duration, has_duration])

    rules = SmartPlaylistRules(min_duration=180, logic=LOGIC_AND, limit=10)
    result = await plugin._evaluate_rules(rules)
    uris = [t.uri for t in result]
    assert "library://track/1" not in uris  # no duration
    assert "library://track/2" in uris


@pytest.mark.asyncio
async def test_last_played_filter() -> None:
    """Tracks played recently are filtered out."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    now = int(time.time())
    never_played = _make_mock_track("1", uri="library://track/1", last_played=0)
    played_recently = _make_mock_track(
        "2", uri="library://track/2", last_played=now - 86400
    )  # 1 day ago
    played_long_ago = _make_mock_track(
        "3", uri="library://track/3", last_played=now - (60 * 86400)
    )  # 60 days ago
    cast("Any", plugin)._get_library_tracks = AsyncMock(
        return_value=[never_played, played_recently, played_long_ago]
    )

    # Test with days unit
    rules = SmartPlaylistRules(
        last_played_before_value=30, last_played_before_unit="days", logic=LOGIC_AND, limit=10
    )  # Not played in last 30 days
    result = await plugin._evaluate_rules(rules)
    uris = [t.uri for t in result]
    assert "library://track/1" in uris  # never played = included
    assert "library://track/2" not in uris  # played 1 day ago = excluded
    assert "library://track/3" in uris  # played 60 days ago = included

    # Test with hours unit
    rules = SmartPlaylistRules(
        last_played_before_value=12, last_played_before_unit="hours", logic=LOGIC_AND, limit=10
    )  # Not played in last 12 hours
    result = await plugin._evaluate_rules(rules)
    uris = [t.uri for t in result]
    assert "library://track/1" in uris  # never played = included
    assert "library://track/2" in uris  # played 1 day ago = included
    assert "library://track/3" in uris  # played 60 days ago = included

    # Test with weeks unit
    rules = SmartPlaylistRules(
        last_played_before_value=2, last_played_before_unit="weeks", logic=LOGIC_AND, limit=10
    )  # Not played in last 2 weeks
    result = await plugin._evaluate_rules(rules)
    uris = [t.uri for t in result]
    assert "library://track/1" in uris  # never played = included
    assert "library://track/2" not in uris  # played 1 day ago = excluded
    assert "library://track/3" in uris  # played 60 days ago = included


@pytest.mark.asyncio
async def test_exclusion_filters_out_excluded_artist() -> None:
    """Tracks from excluded artists are removed from the result."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    included = _make_mock_track("1", "library://track/1", artist_ids=["10"])
    excluded = _make_mock_track("2", "library://track/2", artist_ids=["99"])
    cast("Any", plugin)._get_library_tracks = AsyncMock(return_value=[included, excluded])

    rules = SmartPlaylistRules(excluded_artist_ids=[99], limit=10)
    result = await plugin._evaluate_rules(rules)
    uris = [t.uri for t in result]
    assert "library://track/1" in uris
    assert "library://track/2" not in uris


@pytest.mark.asyncio
async def test_exclusion_filters_out_excluded_uri() -> None:
    """Tracks whose URI is in excluded_track_uris are removed."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    t1 = _make_mock_track("1", "library://track/1")
    t2 = _make_mock_track("2", "library://track/2")
    cast("Any", plugin)._get_library_tracks = AsyncMock(return_value=[t1, t2])

    rules = SmartPlaylistRules(excluded_track_uris=["library://track/2"], limit=10)
    result = await plugin._evaluate_rules(rules)
    assert all(t.uri != "library://track/2" for t in result)


@pytest.mark.asyncio
async def test_evaluate_rules_removes_duplicate_track_uris() -> None:
    """Smart playlist evaluation should not return the same track URI multiple times."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    provider_mapping = ProviderMapping(
        item_id="1",
        provider_domain="library",
        provider_instance="library",
        available=True,
    )
    dup_a_1 = Track(
        item_id="1",
        provider="library",
        name="Track 1",
        uri="library://track/dup",
        provider_mappings={provider_mapping},
    )
    dup_a_2 = Track(
        item_id="2",
        provider="library",
        name="Track 2",
        uri="library://track/dup",
        provider_mappings={provider_mapping},
    )
    dup_a_3 = Track(
        item_id="3",
        provider="library",
        name="Track 3",
        uri="library://track/dup",
        provider_mappings={provider_mapping},
    )
    uniq_b = Track(
        item_id="4",
        provider="library",
        name="Track 4",
        uri="library://track/unique",
        provider_mappings={provider_mapping},
    )
    cast("Any", plugin)._get_library_tracks = AsyncMock(
        return_value=[dup_a_1, dup_a_2, dup_a_3, uniq_b]
    )
    cast("Any", plugin)._enrich_tracks_with_db_genres = AsyncMock(return_value=None)

    rules = SmartPlaylistRules(limit=10, logic=LOGIC_AND)
    result = await plugin._evaluate_rules(rules)

    uris = [track.uri for track in result]
    assert uris.count("library://track/dup") == 1
    assert "library://track/unique" in uris


@pytest.mark.asyncio
async def test_evaluate_rules_dedup_skips_unavailable_tracks() -> None:
    """Dedup should skip unavailable tracks before adding to the result set."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    available_track = _make_mock_track("1", "library://track/available")
    available_track.available = True
    unavailable_track = _make_mock_track("2", "library://track/unavailable")
    unavailable_track.available = False
    cast("Any", plugin)._get_library_tracks = AsyncMock(
        return_value=[available_track, unavailable_track]
    )

    rules = SmartPlaylistRules(limit=10, logic=LOGIC_AND)
    result = await plugin._evaluate_rules(rules)

    assert len(result) == 1
    assert result[0].uri == "library://track/available"


@pytest.mark.asyncio
async def test_count_tracks_returns_count_and_duration(tmp_path: Any) -> None:
    """count_tracks returns a dict with count and duration_seconds."""
    mass = MagicMock()
    mass.storage_path = str(tmp_path)
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    await plugin.handle_async_init()

    tracks = []
    for i in range(3):
        t = _make_mock_track(str(i), f"library://track/{i}")
        t.duration = 200
        t.last_played = 0  # never played
        tracks.append(t)

    cast("Any", plugin)._get_library_tracks = AsyncMock(return_value=tracks)

    result = await plugin.count_tracks(SmartPlaylistRules(limit=10).to_dict())
    assert result["count"] == 3
    assert result["duration_seconds"] == 600

    # durations with a fraction add up to a total in whole seconds
    for track in tracks:
        track.duration = 200.4
    result = await plugin.count_tracks(SmartPlaylistRules(limit=10).to_dict())
    assert result["duration_seconds"] == 601
    assert type(result["duration_seconds"]) is int


def _make_mock_track_with_album_type(
    item_id: str,
    uri: str,
    album_type: str = "unknown",
) -> MagicMock:
    """Build a minimal mock Track with a unique album.item_id per item_id."""
    track = _make_mock_track(item_id, uri)
    track.album = MagicMock()
    # Unique album ID per track (item_id "1" → album "1000") so library_items mocks are precise.
    track.album.item_id = str(int(item_id) * 1000)
    track.album.year = None
    track.album.album_type = AlbumType(album_type)
    return track


@pytest.mark.asyncio
async def test_evaluate_rules_album_types_filter() -> None:
    """album_types filter keeps only tracks whose album ID is in the allowed set."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    album_track = _make_mock_track_with_album_type("1", "library://track/1", "album")
    single_track = _make_mock_track_with_album_type("2", "library://track/2", "single")
    unknown_track = _make_mock_track_with_album_type("3", "library://track/3", "unknown")

    for t in (album_track, single_track, unknown_track):
        t.available = True
        t.last_played = 0
        t.metadata = MagicMock()
        t.metadata.genres = None

    cast("Any", plugin)._get_library_tracks = AsyncMock(
        return_value=[album_track, single_track, unknown_track]
    )
    cast("Any", plugin)._enrich_tracks_with_db_genres = AsyncMock(return_value=None)
    # albums.library_items returns only the "album" type album (album_track.album.item_id = "1000")
    mock_album = MagicMock()
    mock_album.item_id = "1000"
    mass.music.albums.library_items = AsyncMock(return_value=[mock_album])

    rules = SmartPlaylistRules(album_types=["album"], limit=10)
    result = await plugin._evaluate_rules(rules)
    uris = [t.uri for t in result]
    assert "library://track/1" in uris  # album → included
    assert "library://track/2" not in uris  # single → excluded
    assert "library://track/3" not in uris  # unknown album type → excluded


@pytest.mark.asyncio
async def test_evaluate_rules_excluded_album_types_filter() -> None:
    """excluded_album_types removes tracks whose album.album_type is in the exclusion list."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    album_track = _make_mock_track_with_album_type("1", "library://track/1", "album")
    single_track = _make_mock_track_with_album_type("2", "library://track/2", "single")

    for t in (album_track, single_track):
        t.available = True
        t.last_played = 0
        t.metadata = MagicMock()
        t.metadata.genres = None

    cast("Any", plugin)._get_library_tracks = AsyncMock(return_value=[album_track, single_track])
    cast("Any", plugin)._enrich_tracks_with_db_genres = AsyncMock(return_value=None)
    # albums.library_items returns only the "single" type album (single_track.album.item_id = "2000")
    mock_album = MagicMock()
    mock_album.item_id = "2000"
    mass.music.albums.library_items = AsyncMock(return_value=[mock_album])

    rules = SmartPlaylistRules(excluded_album_types=["single"], limit=10)
    result = await plugin._evaluate_rules(rules)
    uris = [t.uri for t in result]
    assert "library://track/1" in uris  # album → kept
    assert "library://track/2" not in uris  # single → excluded


@pytest.mark.asyncio
async def test_seed_mode_album_types_filter_is_applied() -> None:
    """album_types filter is enforced in seed mode via _apply_seed_post_filters."""
    mass = MagicMock()
    mass.music.genres.get_library_item = AsyncMock(side_effect=Exception("not called"))
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())

    album_track = _make_mock_track_with_album_type("1", "library://track/1", "album")
    single_track = _make_mock_track_with_album_type("2", "library://track/2", "single")

    for t in (album_track, single_track):
        t.available = True
        t.last_played = 0
        t.metadata = MagicMock()
        t.metadata.popularity = None
        t.metadata.genres = None
        t.favorite = False

    # Seed mode is triggered when seed_track_uris is non-empty.
    # Mock _tracks_from_seeds to return mixed album types.
    cast("Any", plugin)._tracks_from_seeds = AsyncMock(return_value=[album_track, single_track])
    cast("Any", plugin)._enrich_tracks_with_db_genres = AsyncMock(return_value=None)
    # albums.library_items returns only the "album" type album (album_track.album.item_id = "1000")
    mock_album = MagicMock()
    mock_album.item_id = "1000"
    mass.music.albums.library_items = AsyncMock(return_value=[mock_album])

    rules = SmartPlaylistRules(
        seed_track_uris=["library://track/99"],
        album_types=["album"],
        limit=10,
    )
    result = await plugin._evaluate_rules(rules)
    uris = [t.uri for t in result]
    assert "library://track/1" in uris  # album → kept
    assert "library://track/2" not in uris  # single → filtered out by _apply_seed_post_filters
