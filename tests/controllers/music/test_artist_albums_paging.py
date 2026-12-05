"""Tests for scrolling a provider artist's albums past the releases its service listed first."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, call, patch

import pytest
from music_assistant_models.enums import AlbumType, SortDirection, SortField

from music_assistant.controllers.music.listing_cache import Listing

from .helpers import create_album

if TYPE_CHECKING:
    from collections.abc import Iterator

    from music_assistant_models.media_items import Album

    from music_assistant.mass import MusicAssistant

# the service pages a discography of this many releases, newest first, by this many at a time
RELEASES = 250
PAGE = 100


@pytest.fixture(name="mass")
def mass_fixture(music_mass_with_cache: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance with a cache store: provider listings are cached."""
    return music_mass_with_cache


def _album(index: int, album_type: AlbumType = AlbumType.ALBUM) -> Album:
    """Return the release that is the given number of releases older than the newest."""
    album = create_album("qobuz_1", f"a{index}", name=f"Episode {RELEASES - index}")
    album.album_type = album_type
    album.metadata.release_date = datetime(2026, 1, 1, tzinfo=UTC) - timedelta(days=index)
    return album


def _service(types: dict[int, AlbumType] | None = None) -> AsyncMock:
    """Return a provider albums fetch that pages the discography as a music service does."""

    async def _fetch(
        _item_id: str, _instance: str, page_token: str | None = None
    ) -> Listing[Album]:
        await asyncio.sleep(0)
        start = int(page_token or 0)
        end = min(start + PAGE, RELEASES)
        albums = [
            _album(index, (types or {}).get(index // PAGE, AlbumType.ALBUM))
            for index in range(start, end)
        ]
        return Listing(albums, next_page=str(end) if end < RELEASES else None)

    return AsyncMock(side_effect=_fetch)


@pytest.fixture(name="service")
def service_fixture(mass: MusicAssistant) -> Iterator[AsyncMock]:
    """Serve the test artist's albums from a paging music service."""
    fetch = _service()
    with (
        patch.object(
            mass,
            "get_provider",
            return_value=SimpleNamespace(instance_id="qobuz_1", available=True),
        ),
        patch.object(mass.music.artists, "get_provider_artist_albums", fetch),
    ):
        yield fetch


async def _newest_first(mass: MusicAssistant, offset: int, **kwargs: Any) -> list[str]:
    """Return the ids of a page of 50 of the artist's albums, newest first."""
    albums = await mass.music.artists.albums(
        "artist_x",
        "qobuz_1",
        sort_field=SortField.RELEASE_DATE,
        sort_direction=SortDirection.DESC,
        limit=50,
        offset=offset,
        **kwargs,
    )
    return [album.item_id for album in albums]


def _pages(*page_tokens: str) -> list[Any]:
    """Return the expected provider fetches: the first page, then the given pages."""
    return [call("artist_x", "qobuz_1"), *(call("artist_x", "qobuz_1", t) for t in page_tokens)]


async def test_scrolling_newest_first_loads_the_next_releases_once(
    mass: MusicAssistant, service: AsyncMock
) -> None:
    """Scrolling on loads each next page of the service once, up to the oldest release."""
    scrolled = [
        album_id for offset in range(0, 300, 50) for album_id in await _newest_first(mass, offset)
    ]
    # scrolling back up is served from what was loaded
    assert await _newest_first(mass, 100) == [f"a{index}" for index in range(100, 150)]

    assert scrolled == [f"a{index}" for index in range(RELEASES)]
    assert service.await_args_list == _pages("100", "200")


async def test_the_first_page_and_whole_listings_stay_at_the_first_releases(
    mass: MusicAssistant, service: AsyncMock
) -> None:
    """The first page, the whole listing and its count never load more from the service."""
    artists = mass.music.artists
    first = [f"a{index}" for index in range(PAGE)]

    assert len(await _newest_first(mass, 0)) == 50
    assert [album.item_id for album in await artists.albums("artist_x", "qobuz_1")] == sorted(
        first, key=lambda album_id: f"Episode {RELEASES - int(album_id[1:])}"
    )
    for limit in (None, 500):
        whole = await artists.albums(
            "artist_x",
            "qobuz_1",
            sort_field=SortField.RELEASE_DATE,
            sort_direction=SortDirection.DESC,
            limit=limit,
        )
        assert [album.item_id for album in whole] == first
    assert await artists.albums_count("artist_x", "qobuz_1") == PAGE

    assert service.await_args_list == _pages()


@pytest.mark.parametrize(
    ("sort_field", "sort_direction"),
    [
        (SortField.SORT_NAME, SortDirection.ASC),
        (SortField.YEAR, SortDirection.DESC),
        (SortField.RELEASE_DATE, SortDirection.ASC),
    ],
)
async def test_other_orders_page_the_releases_loaded(
    mass: MusicAssistant,
    service: AsyncMock,
    sort_field: SortField,
    sort_direction: SortDirection,
) -> None:
    """In any other order a later page comes from the releases loaded, without loading more."""
    albums = await mass.music.artists.albums(
        "artist_x",
        "qobuz_1",
        sort_field=sort_field,
        sort_direction=sort_direction,
        limit=50,
        offset=PAGE,
    )

    assert albums == []
    assert service.await_args_list == _pages()


async def test_concurrent_requests_load_a_next_page_once(
    mass: MusicAssistant, service: AsyncMock
) -> None:
    """Two requests running past the loaded releases at once load the next page once."""
    await _newest_first(mass, 0)

    pages = await asyncio.gather(_newest_first(mass, 100), _newest_first(mass, 150))

    assert list(pages) == [
        [f"a{index}" for index in range(100, 150)],
        [f"a{index}" for index in range(150, 200)],
    ]
    assert service.await_args_list == _pages("100")


async def test_a_page_the_filter_empties_loads_one_more(mass: MusicAssistant) -> None:
    """A next page without a release of the asked type loads the page after it too."""
    fetch = _service(types={1: AlbumType.SINGLE})
    with (
        patch.object(
            mass,
            "get_provider",
            return_value=SimpleNamespace(instance_id="qobuz_1", available=True),
        ),
        patch.object(mass.music.artists, "get_provider_artist_albums", fetch),
    ):
        await _newest_first(mass, 0, album_types=[AlbumType.ALBUM])
        page = await _newest_first(mass, PAGE, album_types=[AlbumType.ALBUM])

    assert page == [f"a{index}" for index in range(200, RELEASES)]
    assert fetch.await_args_list == _pages("100", "200")
