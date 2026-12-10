"""Tests for shared fuzzy library search."""

from __future__ import annotations

import sqlite3
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import Artist, Track

from music_assistant.controllers.music.helpers import (
    MAX_FUZZY_SEARCH_CANDIDATES,
    fuzzy_search_clause,
    fuzzy_search_items,
    number_search_variants,
)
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
    assert "DESC, rowid" in clause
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


def test_fuzzy_search_supports_typos_and_number_forms() -> None:
    """RapidFuzz matches typos and number words in either direction."""
    examples = (
        ("Nirvna", "Nirvana", False),
        ("21 pilots", "Twenty One Pilots", True),
        ("five seconds of summer", "5 Seconds of Summer", True),
        ("blink one eighty two", "Blink 182", True),
        ("blink one", "Blink-182", True),
    )
    for query, name, normalize_numbers in examples:
        artist = Artist(item_id="1", provider="library", name=name, provider_mappings=set())
        assert fuzzy_search_items(query, [artist], 5, normalize_numbers=normalize_numbers) == [
            artist
        ]


def test_number_search_variants_cover_both_directions() -> None:
    """Digit queries expand to word forms and word queries normalize to digits."""
    assert "twenty-one pilots" in number_search_variants("21 pilots")
    assert "5 seconds of summer" in number_search_variants("five seconds of summer")
    assert "blink 182" in number_search_variants("blink one eighty two")
    assert "blink one eighty-two" in number_search_variants("blink 182")


@pytest.mark.parametrize(
    ("query", "candidate_name"),
    [
        ("21 pilots", "Twenty One Pilots"),
        ("five seconds of summer", "5 Seconds of Summer"),
        ("blink one eighty two", "Blink 182"),
        ("blink one", "Blink-182"),
    ],
)
async def test_artist_search_fuzzy_matches_number_variants(query: str, candidate_name: str) -> None:
    """Artist fallback preserves local provider scope when matching number forms."""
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
    controller.get_library_items_by_query = AsyncMock(return_value=[candidate])
    controller.get_library_item = AsyncMock(return_value=full_item)
    controller._ensure_provider_filter = Mock(return_value=["filesystem_local"])
    controller.listing_filter = Mock(return_value=[])

    results = await controller.search_library_items(query, 5, ["filesystem_local"])

    assert results == [full_item]
    query_call = controller.get_library_items_by_query.await_args
    assert query_call is not None
    assert query_call.kwargs["limit"] == 0
    assert query_call.kwargs["provider_filter"] == ["filesystem_local"]
    controller.get_library_item.assert_awaited_once_with("1")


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


async def test_number_variants_are_not_added_for_track_search() -> None:
    """Only artist and album matching adds number-normalized candidate terms."""
    controller = cast("Any", TracksController.__new__(TracksController))
    controller.media_type = MediaType.TRACK
    controller.db_table = "tracks"
    candidate = Track(
        item_id="1", provider="library", name="Twenty One Pilots", provider_mappings=set()
    )
    controller.library_items = AsyncMock(return_value=[])
    controller.get_library_items_by_query = AsyncMock(return_value=[candidate])
    controller.get_library_item = AsyncMock(return_value=candidate)
    controller._ensure_provider_filter = Mock(return_value=None)
    controller.listing_filter = Mock(return_value=[])
    clause_builder = Mock(return_value="candidate_clause")

    with patch("music_assistant.controllers.music.media.base.fuzzy_search_clause", clause_builder):
        await controller.search_library_items("21 pilots", 5)

    assert clause_builder.call_args.args[1] == ["21 pilots"]
