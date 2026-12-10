
"""Tests for local media search matching."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import Artist

from music_assistant.providers.filesystem_local import (
    _fuzzy_search_items,
    _number_search_variants,
)
from tests.providers.filesystem_local.conftest import make_provider

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


def test_fuzzy_search_matches_names_at_the_eighty_percent_threshold() -> None:
    """A one-character typo in an artist name is included by the fuzzy matcher."""
    artist = Artist(item_id="1", provider="library", name="Nirvana")

    assert _fuzzy_search_items("Nirvna", [artist], 5) == [artist]


@pytest.mark.parametrize(
    ("search_query", "item_name"),
    [
        ("21 pilots", "Twenty One Pilots"),
        ("five seconds of summer", "5 Seconds of Summer"),
        ("blink one eighty two", "Blink 182"),
        ("blink one", "Blink-182"),
    ],
)
def test_fuzzy_search_normalizes_number_words(search_query: str, item_name: str) -> None:
    """Number words and digits compare bidirectionally, including partial numbers."""
    artist = Artist(item_id="1", provider="library", name=item_name)

    assert _fuzzy_search_items(search_query, [artist], 5, normalize_numbers=True) == [artist]


def test_number_search_variants_are_bidirectional_and_bounded() -> None:
    """Numeric queries produce indexed word-form variants without scanning the library."""
    assert "twenty-one pilots" in _number_search_variants("21 pilots")
    assert "5 seconds of summer" in _number_search_variants("five seconds of summer")
    assert "blink 182" in _number_search_variants("blink one eighty two")
    assert "blink one eighty-two" in _number_search_variants("blink 182")


@pytest.mark.parametrize(
    ("search_query", "item_name", "required_trigram"),
    [
        ("21 pilots", "Twenty One Pilots", '"twe"'),
        ("blink one", "Blink 182", '"nk1"'),
    ],
)
@pytest.mark.parametrize(
    ("media_type", "controller_name", "result_field"),
    [
        (MediaType.ARTIST, "artists", "artists"),
        (MediaType.ALBUM, "albums", "albums"),
    ],
)
async def test_search_uses_number_normalization_after_literal_miss(
    search_query: str,
    item_name: str,
    required_trigram: str,
    media_type: MediaType,
    controller_name: str,
    result_field: str,
    tmp_path: Path,
    mass_minimal: MusicAssistant,
) -> None:
    """Artist and album number normalization retries only when the literal search misses."""
    normalized_item = SimpleNamespace(item_id="1", name=item_name)
    full_item = SimpleNamespace(item_id="1", name=item_name)
    controller = Mock(db_table=controller_name)

    async def get_items(**kwargs: Any) -> list[SimpleNamespace]:
        if kwargs.get("search") == search_query:
            return []
        query_params = kwargs.get("extra_query_params", {})
        if required_trigram in query_params.get("fuzzy_search", ""):
            return [normalized_item]
        return []

    controller.get_library_items_by_query = AsyncMock(side_effect=get_items)
    controller.get_library_item = AsyncMock(return_value=full_item)
    other_controllers = {
        name: Mock(db_table=name, get_library_items_by_query=AsyncMock(return_value=[]))
        for name in ("tracks", "albums", "artists", "playlists", "audiobooks", "podcasts")
    }
    other_controllers[controller_name] = controller
    provider = make_provider(mass_minimal, tmp_path)
    provider.mass = SimpleNamespace(music=SimpleNamespace(**other_controllers))

    results = await provider.search(search_query, [media_type], limit=5)

    assert getattr(results, result_field) == [full_item]
    assert any(
        required_trigram in call.kwargs.get("extra_query_params", {}).get("fuzzy_search", "")
        for call in controller.get_library_items_by_query.await_args_list
    )
    assert all(
        call.kwargs.get("limit") != 0
        for call in controller.get_library_items_by_query.await_args_list
    )
    controller.get_library_item.assert_awaited_once_with("1")


async def test_search_uses_fuzzy_matching_for_tracks(
    tmp_path: Path,
    mass_minimal: MusicAssistant,
) -> None:
    """Local track searches also include RapidFuzz matches."""
    fuzzy_item = SimpleNamespace(item_id="1", name="Nirvana")
    full_item = SimpleNamespace(item_id="1", name="Nirvana")
    controllers = {
        name: Mock(db_table=name, get_library_items_by_query=AsyncMock(return_value=[]))
        for name in ("tracks", "albums", "artists", "playlists", "audiobooks", "podcasts")
    }

    async def get_tracks(**kwargs: Any) -> list[SimpleNamespace]:
        if kwargs.get("search"):
            return []
        return [fuzzy_item] if kwargs.get("extra_query_parts") else []

    controllers["tracks"].get_library_items_by_query = AsyncMock(side_effect=get_tracks)
    controllers["tracks"].get_library_item = AsyncMock(return_value=full_item)
    provider = make_provider(mass_minimal, tmp_path)
    provider.mass = SimpleNamespace(music=SimpleNamespace(**controllers))

    results = await provider.search("Nirvna", [MediaType.TRACK], limit=5)

    assert results.tracks == [full_item]
    controllers["tracks"].get_library_item.assert_awaited_once_with("1")


async def test_search_does_not_number_normalize_tracks(
    tmp_path: Path,
    mass_minimal: MusicAssistant,
) -> None:
    """Number normalization is reserved for artist and album searches."""
    controllers = {
        name: Mock(db_table=name, get_library_items_by_query=AsyncMock(return_value=[]))
        for name in ("tracks", "albums", "artists", "playlists", "audiobooks", "podcasts")
    }
    provider = make_provider(mass_minimal, tmp_path)
    provider.mass = SimpleNamespace(music=SimpleNamespace(**controllers))

    await provider.search("21 pilots", [MediaType.TRACK], limit=5)

    track_calls = controllers["tracks"].get_library_items_by_query.await_args_list
    assert any(call.kwargs.get("extra_query_parts") for call in track_calls)
    assert all(
        '"twe"' not in call.kwargs.get("extra_query_params", {}).get("fuzzy_search", "")
        for call in track_calls
    )
