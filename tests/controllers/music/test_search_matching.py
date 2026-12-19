"""Tests for shared fuzzy library search."""

from __future__ import annotations

import sqlite3
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import Album, Artist, Track

from music_assistant.controllers.music.helpers import (
    MAX_FUZZY_SEARCH_CANDIDATES,
    fuzzy_search_clause,
    fuzzy_search_items,
    normalize_number_words,
    number_search_variants,
)
from music_assistant.controllers.music.media.albums import AlbumsController
from music_assistant.controllers.music.media.artists import ArtistsController
from music_assistant.controllers.music.media.tracks import TracksController


def test_fuzzy_search_clause_ranks_and_caps_candidates_by_trigram_overlap() -> None:
    """Candidate lookup prioritizes overlapping rows and applies a fixed upper bound."""
    params: dict[str, object] = {}
    clause = fuzzy_search_clause("artists", ["Nirvna"], params)
    assert clause is not None
    assert "artists_fts MATCH :fuzzy_0_fts" in clause
    assert "+" in clause
    assert ">= 2" in clause
    assert "ORDER BY" in clause
    assert "DESC, artists_fts.rowid" in clause
    assert f"LIMIT {MAX_FUZZY_SEARCH_CANDIDATES}" in clause
    assert params["fuzzy_0_fts"] == '"nir" OR "irv" OR "rvn" OR "vna"'


def test_fuzzy_search_clause_caps_candidates_in_fts_query() -> None:
    """The FTS query returns no more candidates than its configured bound."""
    params: dict[str, object] = {}
    clause = fuzzy_search_clause("artists", ["Nirvna"], params)
    assert clause is not None
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE artists (item_id INTEGER)")
        connection.execute(
            "CREATE VIRTUAL TABLE artists_fts USING fts5(search_name, tokenize='trigram')"
        )
        candidates = [
            (item_id, "nirvna artist") for item_id in range(MAX_FUZZY_SEARCH_CANDIDATES + 1)
        ]
        connection.executemany(
            "INSERT INTO artists (item_id) VALUES (?)", [(item_id,) for item_id, _ in candidates]
        )
        connection.executemany(
            "INSERT INTO artists_fts (rowid, search_name) VALUES (?, ?)", candidates
        )

        rows = connection.execute(
            f"SELECT artists.item_id FROM artists WHERE {clause}", params
        ).fetchall()

    assert len(rows) == MAX_FUZZY_SEARCH_CANDIDATES


def test_fuzzy_search_clause_applies_filters_before_candidate_limit() -> None:
    """The candidate cap is applied after scoped filters, preserving eligible rows."""
    params: dict[str, object] = {}
    clause = fuzzy_search_clause("artists", ["Nirvna"], params, ["artists.allowed = 1"])
    assert clause is not None
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE artists (item_id INTEGER, allowed INTEGER)")
        connection.execute(
            "CREATE VIRTUAL TABLE artists_fts USING fts5(search_name, tokenize='trigram')"
        )
        candidates = [
            (item_id, "nirvna artist", int(item_id == MAX_FUZZY_SEARCH_CANDIDATES))
            for item_id in range(MAX_FUZZY_SEARCH_CANDIDATES + 1)
        ]
        connection.executemany(
            "INSERT INTO artists (item_id, allowed) VALUES (?, ?)",
            [(item_id, allowed) for item_id, _, allowed in candidates],
        )
        connection.executemany(
            "INSERT INTO artists_fts (rowid, search_name) VALUES (?, ?)",
            [(item_id, name) for item_id, name, _ in candidates],
        )

        rows = connection.execute(
            f"SELECT artists.item_id FROM artists WHERE {clause}", params
        ).fetchall()

    assert rows == [(MAX_FUZZY_SEARCH_CANDIDATES,)]


def test_fuzzy_search_clause_matches_short_numeric_variants_with_like() -> None:
    """Short numeric LIKE matching applies scope before enforcing the candidate cap."""
    params: dict[str, object] = {}
    clause = fuzzy_search_clause("albums", ["twenty one", "21"], params, ["albums.allowed = 1"])

    assert clause is not None
    assert "albums.search_name LIKE :fuzzy_1_short" in clause
    assert f"LIMIT {MAX_FUZZY_SEARCH_CANDIDATES}" in clause
    assert params["fuzzy_1_short"] == "%21%"
    with sqlite3.connect(":memory:") as connection:
        connection.execute(
            "CREATE TABLE albums (item_id INTEGER, search_name TEXT, allowed INTEGER)"
        )
        connection.execute(
            "CREATE VIRTUAL TABLE albums_fts USING fts5(search_name, tokenize='trigram')"
        )
        candidates = [
            (item_id, "21 album", int(item_id == MAX_FUZZY_SEARCH_CANDIDATES))
            for item_id in range(MAX_FUZZY_SEARCH_CANDIDATES + 1)
        ]
        connection.executemany("INSERT INTO albums VALUES (?, ?, ?)", candidates)
        connection.executemany(
            "INSERT INTO albums_fts (rowid, search_name) VALUES (?, ?)",
            [(item_id, name) for item_id, name, _ in candidates],
        )

        rows = connection.execute(
            f"SELECT albums.item_id FROM albums WHERE {clause}", params
        ).fetchall()

    assert rows == [(MAX_FUZZY_SEARCH_CANDIDATES,)]


def test_fuzzy_search_supports_typos_and_number_forms() -> None:
    """RapidFuzz matches typos and number words in either direction."""
    examples = (
        ("Nirvna", "Nirvana", False),
        ("21 pilots", "Twenty One Pilots", True),
        ("five seconds of summer", "5 Seconds of Summer", True),
        ("blink one eighty two", "Blink 182", True),
        ("blink one", "Blink-182", True),
        ("nineteen seventy", "1970", True),
    )
    for query, name, normalize_numbers in examples:
        artist = Artist(item_id="1", provider="library", name=name, provider_mappings=set())
        assert fuzzy_search_items(query, [artist], 5, normalize_numbers=normalize_numbers) == [
            artist
        ]


@pytest.mark.parametrize(
    ("query", "candidate_name"),
    [
        ("21 Pilots", "Twenty One Pilots"),
        ("twenty one pilots", "Twenty One Pilots"),
        ("21 Pilot", "Twenty One Pilots"),
        ("Hoodie Ellen", "Hoodie Allen"),
        ("bedy rays", "beddy rays"),
        ("betty rays", "beddy rays"),
        ("beddy reys", "beddy rays"),
    ],
)
def test_whole_name_fuzzy_search_matches_artist_typos(query: str, candidate_name: str) -> None:
    """Whole-name fuzzy matching tolerates numeric forms and close artist typos."""
    artist = Artist(item_id="1", provider="library", name=candidate_name, provider_mappings=set())

    assert fuzzy_search_items(
        query, [artist], 5, normalize_numbers=True, whole_name_match=True, score_cutoff=80
    ) == [artist]


def test_whole_name_fuzzy_search_rejects_partial_artist_matches() -> None:
    """Whole-name fuzzy matching rejects title substrings of longer artist names."""
    yellowcard = Artist(item_id="2", provider="library", name="Yellowcard", provider_mappings=set())

    assert (
        fuzzy_search_items("Yellow", [yellowcard], 5, whole_name_match=True, score_cutoff=80) == []
    )


def test_number_search_variants_cover_both_directions() -> None:
    """Digit queries expand to word forms and word queries normalize to digits."""
    assert "twenty-one pilots" in number_search_variants("21 pilots")
    assert "5 seconds of summer" in number_search_variants("five seconds of summer")
    assert "blink 182" in number_search_variants("blink one eighty two")
    assert "blink one eighty-two" in number_search_variants("blink 182")
    assert normalize_number_words("two forty thousand") == "240000"


@pytest.mark.parametrize(
    ("spoken_year", "expected"),
    [
        ("nineteen eighty four", "1984"),
        ("nineteen eighty nine", "1989"),
        ("nineteen sixty nine", "1969"),
        ("nineteen fourteen", "1914"),
        ("nineteen sixty four", "1964"),
        ("zero zero seven", "007"),
        ("two thousand seventeen", "2017"),
        ("one eightytwo", "182"),
        ("one eighty-two", "182"),
        ("one two thousand", "12000"),
        ("one eighty two thousand", "182000"),
        ("one hundred twenty three", "123"),
        ("one hundred eighty two", "182"),
        ("one hundred eighty two thousand", "182000"),
        ("one hundred twenty three thousand four", "123004"),
        ("one thousand two hundred three", "1203"),
        ("one million six thousand eight hundred seventy two", "1006872"),
        ("one million six eight seven two", "10000006872"),
        ("one million zero six eight seven two", "100000006872"),
        (
            "one million two thousand three",
            "1002003",
        ),
        ("one billion two million three thousand four", "1002003004"),
        ("one trillion", "1000000000000"),
    ],
)
def test_normalize_number_words_concatenates_spoken_numbers(
    spoken_year: str, expected: str
) -> None:
    """Spoken number components normalize as their digit sequence."""
    assert normalize_number_words(spoken_year) == expected


def test_normalize_number_words_concatenates_consecutive_units() -> None:
    """Consecutive unit words normalize as consecutive digits."""
    assert normalize_number_words("one two three") == "123"


def test_normalize_number_words_groups_tens_with_following_unit() -> None:
    """A tens word and following unit form one two-digit component."""
    assert normalize_number_words("one eighty two") == "182"


@pytest.mark.parametrize(
    ("query", "candidate_name"),
    [
        ("21 pilots", "Twenty One Pilots"),
        ("five seconds of summer", "5 Seconds of Summer"),
        ("blink one eighty two", "Blink 182"),
        ("blink one", "Blink-182"),
        ("Hoodie Ellen", "Hoodie Allen"),
        ("bedy rays", "beddy rays"),
        ("betty rays", "beddy rays"),
        ("beddy reys", "beddy rays"),
    ],
)
async def test_artist_search_fuzzy_matches_number_variants(query: str, candidate_name: str) -> None:
    """Artist fallback preserves local provider scope when matching typos and number forms."""
    controller = cast("Any", ArtistsController.__new__(ArtistsController))
    controller.media_type = MediaType.ARTIST
    controller.db_table = "artists"
    candidate = Artist(
        item_id="1", provider="library", name=candidate_name, provider_mappings=set()
    )
    full_item = Artist(
        item_id="1", provider="library", name=candidate_name, provider_mappings=set()
    )
    controller.library_items = AsyncMock(return_value=[])
    controller.get_library_items_by_query = AsyncMock(side_effect=[[candidate], [full_item]])
    controller._ensure_provider_filter = Mock(return_value=["filesystem_local"])
    controller.listing_filter = Mock(return_value=[])

    results = await controller.search_library_items(query, 5, ["filesystem_local"])

    assert results == [full_item]
    query_call = controller.get_library_items_by_query.await_args
    assert query_call is not None
    assert query_call.kwargs["limit"] == 0
    assert query_call.kwargs["provider_filter"] == ["filesystem_local"]
    hydration_call = controller.get_library_items_by_query.await_args_list[1]
    assert hydration_call.kwargs["extra_query_parts"][0] == "artists.item_id IN :search_item_ids"
    assert hydration_call.kwargs["extra_query_params"]["search_item_ids"] == ["1"]
    assert hydration_call.kwargs["summary"] is False


async def test_related_title_fuzzy_search_matches_spoken_short_number() -> None:
    """Artist-constrained fuzzy title search expands and normalizes spoken numbers."""
    artist = Artist(item_id="42", provider="library", name="Adele", provider_mappings=set())
    candidate = Album(item_id="5", provider="library", name="21", provider_mappings=set())
    controller = cast("Any", AlbumsController.__new__(AlbumsController))
    controller.media_type = MediaType.ALBUM
    controller.db_table = "albums"
    controller.get_library_items_by_query = AsyncMock(side_effect=[[], [candidate], [candidate]])
    controller._ensure_provider_filter = Mock(return_value=None)
    controller._provider_filter_clause = Mock(return_value="provider_scope")
    controller.listing_filter = Mock(return_value=[])
    fuzzy_search = Mock(side_effect=lambda _query, candidates, limit, **_kwargs: candidates[:limit])

    with patch("music_assistant.controllers.music.media.base.fuzzy_search_items", fuzzy_search):
        results = await controller._search_library_items_by_artists("twenty one", [artist], 5)

    assert results == [candidate]
    candidate_call = controller.get_library_items_by_query.await_args_list[1]
    assert "albums.search_name LIKE :fuzzy_1_short" in candidate_call.kwargs["extra_query_parts"][0]
    assert candidate_call.kwargs["extra_query_params"]["fuzzy_1_short"] == "%21%"
    assert any(
        "related_artist.artist_id = :search_artist_id_0" in part
        for part in candidate_call.kwargs["extra_query_parts"]
    )
    assert fuzzy_search.call_args.kwargs["normalize_numbers"] is True


async def test_search_skips_fuzzy_lookup_when_exact_results_fill_limit() -> None:
    """A full exact result page avoids candidate lookup."""
    controller = cast("Any", ArtistsController.__new__(ArtistsController))
    controller.media_type = MediaType.ARTIST
    controller.db_table = "artists"
    exact_items = [
        Artist(
            item_id=str(index),
            provider="library",
            name=f"Artist {index}",
            provider_mappings=set(),
        )
        for index in range(5)
    ]
    controller.library_items = AsyncMock(return_value=exact_items)
    controller.get_library_items_by_query = AsyncMock()

    results = await controller.search_library_items("Artist", 5)

    assert results == exact_items
    controller.get_library_items_by_query.assert_not_awaited()


@pytest.mark.parametrize(
    ("query", "artist_queries", "artist_name", "title_query"),
    [
        ("21 Pilots - Blurryface", ["21 Pilots"], "Twenty One Pilots", "Blurryface"),
        ("Artist - Live - EP", ["Artist", "Artist - Live"], "Artist - Live", "EP"),
    ],
)
async def test_compound_search_resolves_artist_before_fuzzy_title_matching(
    query: str, artist_queries: list[str], artist_name: str, title_query: str
) -> None:
    """Each spaced-dash boundary is validated through its related artist and title."""
    artist = Artist(item_id="42", provider="library", name=artist_name, provider_mappings=set())
    related_album = Album(
        item_id="related", provider="library", name="Fuzzy title", provider_mappings=set()
    )
    controller = cast("Any", AlbumsController.__new__(AlbumsController))
    controller.media_type = MediaType.ALBUM
    controller.library_items = AsyncMock()
    controller.mass = Mock()
    artist_controller = controller.mass.music.artists
    artist_controller.library_items = AsyncMock(return_value=[])
    artist_controller.search_library_items = AsyncMock(
        side_effect=lambda value, *_args: [artist] if value == artist_queries[-1] else []
    )
    controller._search_library_items_by_artists = AsyncMock(
        side_effect=lambda value, matched, _limit, *_args: (
            [related_album] if value == title_query and matched == [artist] else []
        )
    )

    results = await controller.search_library_items(query, 5)

    assert [item.item_id for item in results] == ["related"]
    assert artist_controller.search_library_items.await_args_list[-1].args[0] == artist_queries[-1]
    assert any(
        call.args[0] == title_query and call.args[1] == [artist]
        for call in controller._search_library_items_by_artists.await_args_list
    )
    controller.library_items.assert_not_awaited()


async def test_compound_search_uses_literal_artist_matches_only() -> None:
    """A fuzzy partial artist cannot contribute unrelated title matches beside a literal match."""
    coldplay = Artist(
        item_id="coldplay", provider="library", name="Coldplay", provider_mappings=set()
    )
    cold = Artist(item_id="cold", provider="library", name="Cold", provider_mappings=set())
    related_track = Track(
        item_id="track", provider="library", name="Yellow", provider_mappings=set()
    )
    controller = cast("Any", TracksController.__new__(TracksController))
    controller.media_type = MediaType.TRACK
    controller.library_items = AsyncMock()
    controller.mass = Mock()
    artist_controller = controller.mass.music.artists
    artist_controller.library_items = AsyncMock(return_value=[coldplay])
    artist_controller.search_library_items = AsyncMock(return_value=[coldplay, cold])
    controller._search_library_items_by_artists = AsyncMock(return_value=[related_track])

    results = await controller.search_library_items("Coldplay - Yellow", 5)

    assert results == [related_track]
    artist_controller.library_items.assert_awaited_once_with(
        search="Coldplay", limit=5, provider=None, summary=False
    )
    artist_controller.search_library_items.assert_not_awaited()
    controller._search_library_items_by_artists.assert_awaited_once_with(
        "Yellow", [coldplay], 5, None
    )


async def test_compound_search_prefers_longest_artist_prefix() -> None:
    """The longest artist prefix is tried first and takes priority when it has title matches."""
    artist = Artist(item_id="artist", provider="library", name="Artist", provider_mappings=set())
    live_artist = Artist(
        item_id="live-artist", provider="library", name="Artist - Live", provider_mappings=set()
    )
    intended_album = Album(
        item_id="intended", provider="library", name="EP", provider_mappings=set()
    )
    ambiguous_album = Album(
        item_id="ambiguous", provider="library", name="Live - EP", provider_mappings=set()
    )
    controller = cast("Any", AlbumsController.__new__(AlbumsController))
    controller.media_type = MediaType.ALBUM
    controller.library_items = AsyncMock()
    controller.mass = Mock()
    artist_controller = controller.mass.music.artists
    artist_controller.library_items = AsyncMock(
        side_effect=lambda *, search, **_kwargs: {
            "Artist": [artist],
            "Artist - Live": [live_artist],
        }[search]
    )
    artist_controller.search_library_items = AsyncMock()
    controller._search_library_items_by_artists = AsyncMock(
        side_effect=lambda title, matched, *_args: (
            [intended_album]
            if title == "EP" and matched == [live_artist]
            else [ambiguous_album]
            if title == "Live - EP" and matched == [artist]
            else []
        )
    )

    results = await controller.search_library_items("Artist - Live - EP", 5)

    assert results == [intended_album]
    assert controller._search_library_items_by_artists.await_args_list == [
        call("EP", [live_artist], 5, None)
    ]
    artist_controller.library_items.assert_awaited_once_with(
        search="Artist - Live", limit=5, provider=None, summary=False
    )
    artist_controller.search_library_items.assert_not_awaited()
    controller.library_items.assert_not_awaited()


async def test_title_search_does_not_expand_partial_artist_match() -> None:
    """A partial artist-name match does not append that artist's albums to title results."""
    artist = Artist(item_id="42", provider="library", name="Yellowcard", provider_mappings=set())
    controller = cast("Any", AlbumsController.__new__(AlbumsController))
    controller.media_type = MediaType.ALBUM
    controller.db_table = "albums"
    controller.library_items = AsyncMock(return_value=[])
    controller.get_library_items_by_query = AsyncMock(return_value=[])
    controller._ensure_provider_filter = Mock(return_value=None)
    controller._provider_filter_clause = Mock(return_value="provider_scope")
    controller.listing_filter = Mock(return_value=[])
    controller._get_library_items_by_ids = AsyncMock(return_value=[])
    controller.mass = Mock()
    controller.mass.music.artists.search_library_items = AsyncMock(return_value=[artist])
    controller._search_library_items_by_artists = AsyncMock()

    with patch(
        "music_assistant.controllers.music.media.base.fuzzy_search_clause", return_value=None
    ):
        results = await controller.search_library_items("Yellow", 5)

    assert results == []
    controller.mass.music.artists.search_library_items.assert_awaited_once_with("Yellow", 25, None)
    controller._search_library_items_by_artists.assert_not_awaited()


async def test_artist_fallback_is_skipped_when_title_results_exist() -> None:
    """Existing title matches avoid the additional artist search."""
    album = Album(item_id="album", provider="library", name="Yellow", provider_mappings=set())
    controller = cast("Any", AlbumsController.__new__(AlbumsController))
    controller.media_type = MediaType.ALBUM
    controller.db_table = "albums"
    controller.library_items = AsyncMock(return_value=[album])
    controller._get_library_items_by_ids = AsyncMock(return_value=[])
    controller.mass = Mock()
    controller.mass.music.artists.search_library_items = AsyncMock()
    controller._search_library_items_by_artists = AsyncMock()

    with patch(
        "music_assistant.controllers.music.media.base.fuzzy_search_clause", return_value=None
    ):
        results = await controller.search_library_items("Yellow", 5)

    assert results == [album]
    controller.mass.music.artists.search_library_items.assert_not_awaited()
    controller._search_library_items_by_artists.assert_not_awaited()


@pytest.mark.parametrize(
    ("query", "artist_name"),
    [
        ("21 Pilots", "Twenty One Pilots"),
        ("twenty one pilots", "Twenty One Pilots"),
        ("21 Pilot", "Twenty One Pilots"),
        ("Hoodie Ellen", "Hoodie Allen"),
        ("bedy rays", "beddy rays"),
        ("betty rays", "beddy rays"),
        ("beddy reys", "beddy rays"),
    ],
)
async def test_artist_typo_search_adds_related_albums(query: str, artist_name: str) -> None:
    """Close whole-name artist matches append related albums, including numeric forms."""
    artist = Artist(item_id="42", provider="library", name=artist_name, provider_mappings=set())
    album = Album(item_id="album", provider="library", name="Blurryface", provider_mappings=set())
    controller = cast("Any", AlbumsController.__new__(AlbumsController))
    controller.media_type = MediaType.ALBUM
    controller.db_table = "albums"
    controller.library_items = AsyncMock(return_value=[])
    controller._get_library_items_by_ids = AsyncMock(return_value=[])
    controller._ensure_provider_filter = Mock(return_value=None)
    controller._provider_filter_clause = Mock(return_value="provider_scope")
    controller.listing_filter = Mock(return_value=[])
    controller.mass = Mock()
    controller.mass.music.artists.search_library_items = AsyncMock(return_value=[artist])
    controller._search_library_items_by_artists = AsyncMock(return_value=[album])

    with patch(
        "music_assistant.controllers.music.media.base.fuzzy_search_clause", return_value=None
    ):
        results = await controller.search_library_items(query, 5, ["filesystem_local"])

    assert results == [album]
    controller.mass.music.artists.search_library_items.assert_awaited_once_with(
        query, 25, ["filesystem_local"]
    )
    controller._search_library_items_by_artists.assert_awaited_once_with(
        None, [artist], 5, ["filesystem_local"]
    )


async def test_related_title_fuzzy_search_is_scoped_to_artist_id_and_name() -> None:
    """Fuzzy title candidates are constrained to the resolved artist relationship."""
    artist = Artist(
        item_id="42", provider="library", name="Twenty One Pilots", provider_mappings=set()
    )
    candidate = Album(item_id="5", provider="library", name="Blurryface", provider_mappings=set())
    controller = cast("Any", AlbumsController.__new__(AlbumsController))
    controller.media_type = MediaType.ALBUM
    controller.db_table = "albums"
    controller.get_library_items_by_query = AsyncMock(side_effect=[[], [candidate], [candidate]])
    controller._ensure_provider_filter = Mock(return_value=None)
    controller.listing_filter = Mock(return_value=[])

    results = await controller._search_library_items_by_artists("Blurryfce", [artist], 5)

    assert results == [candidate]
    fuzzy_call = controller.get_library_items_by_query.await_args_list[1]
    assert (
        fuzzy_call.kwargs["extra_query_parts"][1].find(
            "related_artist.artist_id = :search_artist_id_0"
        )
        >= 0
    )
    assert fuzzy_call.kwargs["extra_query_params"]["artist_name_0"] == '"twentyonepilots"'
    hydration_call = controller.get_library_items_by_query.await_args_list[2]
    assert hydration_call.kwargs["extra_query_parts"][0] == "albums.item_id IN :search_item_ids"
    assert hydration_call.kwargs["extra_query_params"]["search_item_ids"] == ["5"]
    assert any(
        "related_artist.artist_id = :search_artist_id_0" in part
        for part in hydration_call.kwargs["extra_query_parts"]
    )
    assert hydration_call.kwargs["summary"] is False


async def test_batch_item_lookup_preserves_requested_order() -> None:
    """Full items loaded in one query retain their fuzzy ranking order."""
    first = Album(item_id="1", provider="library", name="First", provider_mappings=set())
    second = Album(item_id="2", provider="library", name="Second", provider_mappings=set())
    controller = cast("Any", AlbumsController.__new__(AlbumsController))
    controller.media_type = MediaType.ALBUM
    controller.db_table = "albums"
    controller.get_library_items_by_query = AsyncMock(return_value=[first, second])
    controller._ensure_provider_filter = Mock(return_value=None)
    controller.listing_filter = Mock(return_value=[])

    results = await controller._get_library_items_by_ids(["2", "1"])

    assert results == [second, first]
    controller.get_library_items_by_query.assert_awaited_once()


async def test_number_variants_are_skipped_when_literal_search_has_results() -> None:
    """Number expansion is reserved for searches with no literal results."""
    controller = cast("Any", ArtistsController.__new__(ArtistsController))
    controller.media_type = MediaType.ARTIST
    controller.db_table = "artists"
    controller.library_items = AsyncMock(
        return_value=[
            Artist(item_id="1", provider="library", name="21 Pilots", provider_mappings=set())
        ]
    )
    controller.get_library_items_by_query = AsyncMock(return_value=[])
    controller._ensure_provider_filter = Mock(return_value=None)
    controller.listing_filter = Mock(return_value=[])
    clause_builder = Mock(return_value="candidate_clause")

    with patch("music_assistant.controllers.music.media.base.fuzzy_search_clause", clause_builder):
        await controller.search_library_items("21 pilots", 5)

    assert clause_builder.call_args.args[1] == ["21 pilots"]


async def test_track_artist_title_search_resolves_artist_before_title_lookup() -> None:
    """An unmatched artist prevents title-only fallback for a compound query."""
    controller = cast("Any", TracksController.__new__(TracksController))
    controller.media_type = MediaType.TRACK
    controller.db_table = "tracks"
    controller.mass = Mock()
    artist_controller = controller.mass.music.artists
    artist_controller.library_items = AsyncMock(return_value=[])
    artist_controller.search_library_items = AsyncMock(return_value=[])
    controller._search_library_items_by_artists = AsyncMock(return_value=[])
    controller.library_items = AsyncMock(return_value=[])

    assert await controller.search_library_items("Coldplay - Yellow", 5) == []

    artist_controller.library_items.assert_awaited_once_with(
        search="Coldplay", limit=5, provider=None, summary=False
    )
    artist_controller.search_library_items.assert_awaited_once_with("Coldplay", 25, None)
    controller._search_library_items_by_artists.assert_awaited_once_with("Yellow", [], 5, None)
    controller.library_items.assert_awaited_once_with(
        search="Coldplay - Yellow", limit=5, provider=None, summary=False
    )


async def test_spoken_year_search_matches_numeric_track_title() -> None:
    """Spoken year queries add digit candidates and normalize track names for scoring."""
    controller = cast("Any", TracksController.__new__(TracksController))
    controller.media_type = MediaType.TRACK
    controller.db_table = "tracks"
    candidate = Track(item_id="1", provider="library", name="1970", provider_mappings=set())
    controller.library_items = AsyncMock(return_value=[])
    controller.get_library_items_by_query = AsyncMock(return_value=[candidate])
    controller._get_library_items_by_ids = AsyncMock(return_value=[candidate])
    controller._ensure_provider_filter = Mock(return_value=None)
    controller.listing_filter = Mock(return_value=[])
    clause_builder = Mock(return_value="candidate_clause")
    fuzzy_search = Mock(return_value=[candidate])

    with (
        patch("music_assistant.controllers.music.media.base.fuzzy_search_clause", clause_builder),
        patch("music_assistant.controllers.music.media.base.fuzzy_search_items", fuzzy_search),
    ):
        results = await controller.search_library_items("nineteen seventy", 5)

    assert results == [candidate]
    assert clause_builder.call_args.args[1] == ["nineteen seventy", "1970"]
    assert fuzzy_search.call_args.kwargs["normalize_numbers"] is True
