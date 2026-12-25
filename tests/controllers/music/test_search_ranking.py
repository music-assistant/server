"""Tests for the order of search results: the closest matches for the query go first."""

from __future__ import annotations

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import Artist, ItemMapping, ProviderMapping, Track
from music_assistant_models.unique_list import UniqueList

from music_assistant.controllers.music.library_search import (
    is_near_exact_match,
    sort_search_result,
)


def _mapping(item_id: str, name: str, provider: str = "spotify") -> ItemMapping:
    """Build a minimal track ItemMapping for sort tests."""
    return ItemMapping(media_type=MediaType.TRACK, item_id=item_id, provider=provider, name=name)


def _track(item_id: str, name: str, provider: str = "spotify", artist: str | None = None) -> Track:
    """Build a minimal Track (optionally with a single artist) for sort tests."""
    artists: UniqueList[Artist | ItemMapping] = UniqueList()
    if artist is not None:
        artists.append(
            ItemMapping(
                media_type=MediaType.ARTIST, item_id=f"ar_{item_id}", provider=provider, name=artist
            )
        )
    return Track(
        item_id=item_id,
        provider=provider,
        name=name,
        artists=artists,
        provider_mappings={
            ProviderMapping(item_id=item_id, provider_domain=provider, provider_instance=provider)
        },
    )


def test_empty_input_returns_empty_uniquelist() -> None:
    """An empty input yields an empty UniqueList."""
    items: list[ItemMapping] = []
    result = sort_search_result("anything", items)
    assert isinstance(result, UniqueList)
    assert result == []


def test_no_name_match_keeps_original_order() -> None:
    """Items whose name does not match the query are returned in their original order."""
    items = [
        _mapping("1", "Foo", provider="library"),
        _mapping("2", "Bar"),
        _mapping("3", "Baz", provider="library"),
        _mapping("4", "Qux"),
    ]
    assert sort_search_result("totally different", items) == items


def test_exact_name_match_ranked_first() -> None:
    """An item whose name matches the query is placed before non-matching items."""
    other = _mapping("1", "Something else")
    match = _mapping("2", "Hello")
    result = sort_search_result("hello", [other, match])
    assert result[0] is match
    assert other in result


def test_match_is_case_insensitive() -> None:
    """Name matching ignores case (and surrounding noise)."""
    match = _mapping("1", "HELLO")
    assert sort_search_result("hello", [match])[0] is match


def test_library_item_prioritized_over_streaming() -> None:
    """Between two exact name matches, the library item ranks first."""
    streaming = _mapping("1", "Hello", provider="spotify")
    library = _mapping("2", "Hello", provider="library")
    result = sort_search_result("hello", [streaming, library])
    assert result[0] is library


def test_artist_query_ranks_the_track_of_that_artist_first() -> None:
    """For an 'artist - title' query the title by that artist goes before the title alone."""
    other = _track("1", "Something else", artist="Adele")
    library_by_other = _track("2", "Hello", provider="library", artist="Lionel Richie")
    by_adele = _track("3", "Hello", artist="Adele")
    result = sort_search_result("Adele - Hello", [other, library_by_other, by_adele])
    assert list(result) == [by_adele, library_by_other, other]


def test_matching_artist_ranked_before_library_item_of_another_artist() -> None:
    """For an 'artist - title' query the asked artist counts for more than the library."""
    library_by_other = _track("1", "Hello", provider="library", artist="Adela")
    by_adele = _track("2", "Hello", artist="Adele")
    library_by_adele = _track("3", "Hello", provider="library", artist="Adele")
    result = sort_search_result("Adele - Hello", [library_by_other, by_adele, library_by_adele])
    assert list(result) == [library_by_adele, by_adele, library_by_other]


def test_duplicate_items_are_deduplicated() -> None:
    """Equal items appearing more than once collapse to a single entry."""
    item = _mapping("1", "Hello")
    duplicate = _mapping("1", "Hello")
    result = sort_search_result("hello", [item, duplicate])
    assert len(result) == 1


def test_all_items_preserved_with_matches_first() -> None:
    """Every unique item is preserved; scored matches come before the rest."""
    library_match = _mapping("1", "Hello", provider="library")
    streaming_match = _mapping("2", "Hello", provider="spotify")
    non_match = _mapping("3", "Goodbye")
    result = sort_search_result("hello", [non_match, streaming_match, library_match])
    assert result[0] is library_match
    assert result[1] is streaming_match
    assert non_match in result
    assert len(result) == 3


def test_exact_match_ranked_before_near_exact_library_match() -> None:
    """A name with a spelling error follows the exact name, also when it is in the library."""
    other = _mapping("1", "Killers of the Flower Moon", provider="library")
    near_streaming = _mapping("2", "The Kilers")
    near_library = _mapping("3", "The Killerz", provider="library")
    exact = _mapping("4", "The Killers")
    result = sort_search_result("the killers", [other, near_streaming, near_library, exact])
    assert list(result) == [exact, near_library, near_streaming, other]


def test_other_number_notation_ranked_after_the_query_as_typed() -> None:
    """A match for the numbers written the other way follows the matches for what was typed."""
    other = _mapping("1", "Pilots United", provider="library")
    digits_library = _mapping("2", "21 Pilots", provider="library")
    digits_near = _mapping("3", "21 Pilotz")
    typed_near = _mapping("4", "Twenty One Pilotz")
    typed = _mapping("5", "Twenty One Pilots")
    result = sort_search_result(
        "twenty one pilots", [other, digits_near, digits_library, typed_near, typed]
    )
    assert list(result) == [typed, typed_near, digits_library, digits_near, other]


@pytest.mark.parametrize(
    ("search_query", "name", "artist", "expected"),
    [
        ("The Killerz", "The Killers", None, True),
        ("The Killers - Mr. Brightsde", "Mr. Brightside", "The Killers", True),
        ("The Killerz - Mr. Brightside", "Mr. Brightside", "The Killers", True),
        ("The Killers - Mr. Brightside", "Mr. Brightside", "The Killers Tribute Band", False),
        ("blink one eighty two", "Blink One Eighty-Two", None, True),
        ("prelude no. 1", "Prelude No. 01", None, True),
        # another number is another name, however close the letters are
        ("Symphony No. 5", "Symphony No. 9", None, False),
        ("Beethoven - Symphony No. 5", "Symphony No. 9", "Beethoven", False),
        ("Sum 41 - Fat Lip", "Fat Lip", "Sum 412", False),
        ("chapter seventy one", "Chapter Seventy Nine", None, False),
        ("My Song", "My Song 2", None, False),
        ("Concerto Op. 1 No. 12", "Concerto Op. 11 No. 2", None, False),
        ("Shrek 2", "Shrek", None, False),
    ],
)
def test_is_near_exact_match(
    search_query: str, name: str, artist: str | None, expected: bool
) -> None:
    """A name is a near exact match apart from a spelling error, with the same numbers."""
    assert is_near_exact_match(_track("1", name, artist=artist), search_query) is expected


def test_artist_and_title_matches_ranked_by_closeness() -> None:
    """An "artist - title" match is ranked like a name: exact, near exact, other notation."""
    other_notation = _track("1", "Stressed Out", provider="library", artist="21 Pilots")
    near = _track("2", "Stressed Out", provider="library", artist="Twenty One Pilotz")
    exact = _track("3", "Stressed Out", artist="Twenty One Pilots")
    result = sort_search_result("Twenty One Pilots - Stressed Out", [other_notation, near, exact])
    assert list(result) == [exact, near, other_notation]


def test_title_by_the_artist_ranked_before_item_named_as_the_query() -> None:
    """Among equal matches the library leads, then the title by the artist that was asked."""
    named_as_query = _track("1", "Nirvana - Come As You Are", artist="Tribute Band")
    by_artist = _track("2", "Come As You Are", artist="Nirvana")
    library = _track("3", "Nirvana - Come As You Are", provider="library", artist="Tribute Band")
    result = sort_search_result("Nirvana - Come As You Are", [named_as_query, by_artist, library])
    assert list(result) == [library, by_artist, named_as_query]


@pytest.mark.parametrize(
    ("search_query", "credited_artist", "title", "other_title"),
    [
        ("Beatles - Help", "The Beatles", "Help!", "With a Little Help from My Friends"),
        ("The Beatles - Help", "Beatles", "Help!", "With a Little Help from My Friends"),
        ("Pearl James - Go", "Pearl Jam", "Go", "Gone"),
        ("Adele - Hello", "Lionel Richie", "Hello", "Hello (Live)"),
    ],
)
def test_title_alone_ranked_before_the_rest(
    search_query: str, credited_artist: str, title: str, other_title: str
) -> None:
    """The title asked goes before a title that only holds it, however its artist is spelled."""
    library_other_title = _track("1", other_title, provider="library", artist=credited_artist)
    streaming = _track("2", title, artist=credited_artist)
    library = _track("3", title, provider="library", artist=credited_artist)
    result = sort_search_result(search_query, [library_other_title, streaming, library])
    assert list(result) == [library, streaming, library_other_title]


def test_title_alone_ranked_after_the_matches() -> None:
    """The title by another artist than the one asked follows every match with that artist."""
    library_by_another = _track("1", "Stressed Out", provider="library", artist="A Tribute Band")
    other_notation = _track("2", "Stressed Out", artist="Twenty One Pilots")
    result = sort_search_result("21 Pilots - Stressed Out", [library_by_another, other_notation])
    assert list(result) == [other_notation, library_by_another]


def test_same_digits_in_other_numbers_are_not_ranked() -> None:
    """A name that divides the digits of the query over other numbers is another name."""
    asked = _track("1", "Concerto Op. 1 No. 12 in D Minor, RV 63: La Folia", artist="Vivaldi")
    another = _track("2", "Concerto Op. 11 No. 2", artist="Vivaldi")
    result = sort_search_result("Vivaldi - Concerto Op. 1 No. 12", [asked, another])
    assert list(result) == [asked, another]


def test_another_number_is_not_ranked() -> None:
    """A name with another number than the query is no match, in either notation."""
    library = _track("1", "Symphony No. 5 in C Minor", provider="library", artist="Beethoven")
    another_number = _track("2", "Symphony No. 9", artist="Beethoven")
    same_number = _track("3", "Symphony No. 5", artist="Beethoven")
    result = sort_search_result(
        "Beethoven - Symphony No. Five", [library, another_number, same_number]
    )
    assert list(result) == [same_number, library, another_number]
