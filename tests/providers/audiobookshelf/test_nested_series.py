"""Tests for series the Audiobookshelf provider nests in a larger one."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aioaudiobookshelf.schema.shelf import SeriesShelf, ShelfSeries
from aioaudiobookshelf.schema.shelf import ShelfId as AbsShelfId
from aioaudiobookshelf.schema.shelf import ShelfType as AbsShelfType
from music_assistant_models.media_items import MediaItemCollection, MediaItemType

from music_assistant.providers.audiobookshelf import Audiobookshelf
from music_assistant.providers.audiobookshelf.constants import CONF_NEST_SERIES
from music_assistant.providers.audiobookshelf.helpers import LibraryHelper, get_series_ancestors

from .abs_items import expanded_book

INSTANCE_ID = "audiobookshelf--test123"
COSMERE = {
    "Cosmere": ["elantris", "mistborn_1", "mistborn_2", "wax_1"],
    "Mistborn": ["mistborn_1", "mistborn_2", "wax_1"],
    "Wax and Wayne": ["wax_1"],
    "Discworld": ["mort"],
}


def _series(books_by_series: dict[str, list[str]]) -> list[SimpleNamespace]:
    """Return abs series whose id is their name in lower case, "ebook" having no audio."""
    return [
        SimpleNamespace(
            id_=name.lower(),
            name=name,
            books=[
                SimpleNamespace(id_=x, media=SimpleNamespace(num_tracks=int(x != "ebook")))
                for x in books
            ],
        )
        for name, books in books_by_series.items()
    ]


def _nest_series(provider: Audiobookshelf, enabled: bool = True) -> Mock:
    """Set the option and serve the series in pages, return the mock counting the listings."""
    provider.config.get_value.side_effect = (  # type: ignore[attr-defined]
        lambda key, default=None: enabled if key == CONF_NEST_SERIES else default
    )

    async def _pages(**_kwargs: str) -> AsyncGenerator[SimpleNamespace]:
        series = _series(COSMERE)
        yield SimpleNamespace(results=series[:2])
        yield SimpleNamespace(results=series[2:])

    listing = Mock(side_effect=_pages)
    provider._client.get_library_series = listing  # type: ignore[method-assign]
    return listing


@pytest.mark.parametrize(
    ("books_by_series", "expected"),
    [
        (
            COSMERE,
            {
                "cosmere": [],
                "mistborn": ["Cosmere"],
                "wax and wayne": ["Cosmere", "Mistborn"],
            },
        ),
        ({"A": ["1", "2"], "B": ["1", "2"]}, {}),
        ({"A": ["1", "2"], "B": ["2", "3"]}, {}),
        (
            {"A": ["1", "2", "3"], "B": ["1", "2"], "C": ["1"], "D": ["3"]},
            {"a": [], "b": ["A"], "c": ["A", "B"], "d": ["A"]},
        ),
        ({"A": ["1", "ebook"], "B": ["1"], "C": ["ebook"], "D": []}, {}),
    ],
    ids=["chain", "same books", "overlap", "siblings", "ebooks do not count"],
)
def test_series_ancestors(
    books_by_series: dict[str, list[str]], expected: dict[str, list[str]]
) -> None:
    """A series is nested in the smallest one that has all its audiobooks and more."""
    ancestors = get_series_ancestors(_series(books_by_series))  # type: ignore[arg-type]

    assert {x: [y.name for y in above] for x, above in ancestors.items()} == expected


@pytest.mark.parametrize(
    ("enabled", "expected", "listings"),
    [
        (
            True,
            [
                MediaItemCollection(
                    title="Mistborn",
                    parents=["Cosmere"],
                    provider_instance=INSTANCE_ID,
                    sequence="2",
                    parent_sequences=["5"],
                ),
                MediaItemCollection(title="Discworld", sequence="4"),
            ],
            1,
        ),
        (
            False,
            [
                MediaItemCollection(title="Cosmere", sequence="5"),
                MediaItemCollection(title="Mistborn", sequence="2"),
                MediaItemCollection(title="Discworld", sequence="4"),
            ],
            0,
        ),
    ],
)
async def test_audiobook_series(
    provider: Audiobookshelf, enabled: bool, expected: list[MediaItemCollection], listings: int
) -> None:
    """A nested book is only in its innermost series, and the option costs one listing."""
    listing = _nest_series(provider, enabled)
    provider.get_setup_value = Mock(return_value="http://abs")  # type: ignore[method-assign]
    provider._client.get_my_media_progress = AsyncMock(return_value=None)  # type: ignore[method-assign]
    provider._get_abs_expanded_audiobook = AsyncMock(  # type: ignore[method-assign]
        return_value=expanded_book(
            series=[
                {"id": "cosmere", "name": "Cosmere", "sequence": "5"},
                {"id": "mistborn", "name": "Mistborn", "sequence": "2"},
                {"id": "discworld", "name": "Discworld", "sequence": "4"},
            ]
        )
    )

    for _ in range(2):
        book = await provider.get_audiobook("book1")
        assert book.metadata.collections == expected
    assert listing.call_count == listings


async def test_discover_lists_no_series_of_podcast_libraries(provider: Audiobookshelf) -> None:
    """The rows on Discover only ask for the series of the audiobook library."""
    listing = _nest_series(provider)
    provider.libraries.podcasts["lib2"] = LibraryHelper(name="Podcasts")
    provider.mass.music.audiobooks.library_items = AsyncMock(return_value=[])  # type: ignore[method-assign]
    provider._client.get_library_personalized_view = AsyncMock(return_value=[])  # type: ignore[method-assign]

    await provider._fetch_recommendation_payload()

    assert [x.kwargs for x in listing.call_args_list] == [{"library_id": "lib1"}]


async def test_shelf_with_a_nested_series(provider: Audiobookshelf) -> None:
    """A series shelf also shows a nested series, which the collapsed listing does not have."""
    _nest_series(provider)
    top_level = SimpleNamespace(item_id=f"audiobook___{INSTANCE_ID}___Cosmere")
    nested = SimpleNamespace(item_id=f"audiobook___{INSTANCE_ID}___Cosmere/Mistborn")
    provider.mass.music.audiobooks.get_collection = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda item_id: {nested.item_id: nested}[item_id]
    )
    shelf = Mock(spec=ShelfSeries, id_=AbsShelfId.CONTINUE_SERIES, type_=AbsShelfType.SERIES)
    shelf.entities = []
    for name in ("Mistborn", "Cosmere"):
        entity = Mock(spec=SeriesShelf, id_=name.lower())
        entity.name = name
        shelf.entities.append(entity)
    items_by_shelf_id: dict[AbsShelfId, list[list[MediaItemType]]] = {}

    await provider._recommendations_iter_shelves(
        [shelf],
        items_by_shelf_id,
        {top_level.item_id: top_level},  # type: ignore[dict-item]
        await provider._get_series_ancestors("lib1"),
    )

    assert items_by_shelf_id == {AbsShelfId.CONTINUE_SERIES: [[nested, top_level]]}
