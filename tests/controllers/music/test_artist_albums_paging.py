"""Tests for scrolling a provider artist's albums past the releases its service listed first."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, call, patch

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import AlbumType, MediaType, SortDirection, SortField
from music_assistant_models.media_items import ItemMapping

from music_assistant.controllers.music.listing_cache import Listing, invalidate_listings
from music_assistant.models.music_provider import MusicProvider

from .helpers import create_album

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from music_assistant_models.media_items import Album

    from music_assistant.mass import MusicAssistant

LISTING_CACHE = "music_assistant.controllers.music.listing_cache"

# the service pages a discography of this many releases, newest first, by this many at a time
RELEASES = 250
PAGE = 100


@pytest.fixture(name="mass")
def mass_fixture(music_mass_with_cache: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance with a cache store: provider listings are cached."""
    return music_mass_with_cache


class _PagingService(MusicProvider):
    """A music service that pages an artist's albums; the tests patch the fetch itself."""

    async def get_artist_albums_page(
        self, prov_artist_id: str, page_token: str | None
    ) -> tuple[list[Album], str | None]:
        """Get one page of the albums of the given artist."""
        raise NotImplementedError


def _days_ago(index: int) -> datetime | None:
    """Return the release date of the release this many releases older than the newest."""
    return datetime(2026, 1, 1, tzinfo=UTC) - timedelta(days=index)


def _album(
    index: int,
    album_type: AlbumType = AlbumType.ALBUM,
    released: Callable[[int], datetime | None] = _days_ago,
) -> Album:
    """Return the release that is the given number of releases older than the newest."""
    album = create_album("qobuz_1", f"a{index}", name=f"Episode {RELEASES - index}")
    album.album_type = album_type
    album.metadata.release_date = released(index)
    return album


def _service(
    types: dict[int, AlbumType] | None = None,
    released: Callable[[int], datetime | None] = _days_ago,
) -> AsyncMock:
    """Return a provider albums fetch that pages the discography as a music service does."""

    async def _fetch(
        _item_id: str, _instance: str, page_token: str | None = None
    ) -> Listing[Album]:
        await asyncio.sleep(0)
        start = int(page_token or 0)
        end = min(start + PAGE, RELEASES)
        albums = [
            _album(index, (types or {}).get(index // PAGE, AlbumType.ALBUM), released)
            for index in range(start, end)
        ]
        return Listing(albums, next_page=str(end) if end < RELEASES else None)

    return AsyncMock(side_effect=_fetch)


@contextmanager
def _serving(mass: MusicAssistant, fetch: AsyncMock, *, paged: bool = True) -> Iterator[None]:
    """Serve the test artist's albums with the fetch, from a service that pages them or not."""
    provider: Any = SimpleNamespace(instance_id="qobuz_1", available=True)
    if paged:
        provider = _PagingService.__new__(_PagingService)
        provider.config = SimpleNamespace(instance_id="qobuz_1")
        provider.available = True
    with (
        patch.object(mass, "get_provider", return_value=provider),
        patch.object(mass.music.artists, "get_provider_artist_albums", fetch),
    ):
        yield


@pytest.fixture(name="service")
def service_fixture(mass: MusicAssistant) -> Iterator[AsyncMock]:
    """Serve the test artist's albums from a paging music service."""
    fetch = _service()
    with _serving(mass, fetch):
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
    with _serving(mass, fetch):
        await _newest_first(mass, 0, album_types=[AlbumType.ALBUM])
        page = await _newest_first(mass, PAGE, album_types=[AlbumType.ALBUM])

    assert page == [f"a{index}" for index in range(200, RELEASES)]
    assert fetch.await_args_list == _pages("100", "200")


@pytest.mark.parametrize(
    "released",
    [
        # a series released on one day across the end of the first page
        lambda index: datetime(2020, 1, 1, tzinfo=UTC) if 70 <= index < 140 else _days_ago(index),
        # releases without a date among the newest, dated ones after them
        lambda index: None if 90 <= index < 100 else _days_ago(index),
    ],
    ids=["shared date", "undated"],
)
async def test_scrolling_keeps_the_service_order(
    mass: MusicAssistant, released: Callable[[int], datetime | None]
) -> None:
    """Every release is served once, in the service's order, whatever dates they carry."""
    fetch = _service(released=released)
    with _serving(mass, fetch):
        scrolled = [
            album_id
            for offset in range(0, 300, 50)
            for album_id in await _newest_first(mass, offset)
        ]

    assert scrolled == [f"a{index}" for index in range(RELEASES)]


async def test_a_service_that_does_not_page_keeps_its_releases_sorted(
    mass: MusicAssistant,
) -> None:
    """A service that lists its releases in one go is sorted as asked and never extended."""
    fetch = _service(released=lambda index: None if index == 0 else _days_ago(index))
    with _serving(mass, fetch, paged=False):
        first = await _newest_first(mass, 0)
        later = await _newest_first(mass, PAGE)

    # sorted by date, the undated newest release goes last
    assert first == [f"a{index}" for index in range(1, 51)]
    assert later == []
    assert fetch.await_args_list == _pages()


async def test_a_next_page_overtaken_by_an_invalidation_is_not_kept(
    mass: MusicAssistant, service: AsyncMock
) -> None:
    """A listing dropped while it is extended is served but loaded again on the next request."""
    await _newest_first(mass, 0)
    artist = ItemMapping(
        media_type=MediaType.ARTIST, item_id="artist_x", provider="qobuz_1", name="Artist"
    )
    cache_get = mass.cache.get

    async def _invalidate_during_read(key: str, *args: Any, **kwargs: Any) -> Any:
        value = await cache_get(key, *args, **kwargs)
        if key.endswith("|next_page"):
            await invalidate_listings(mass, artist)
        return value

    with patch.object(mass.cache, "get", side_effect=_invalidate_during_read):
        assert await _newest_first(mass, PAGE) == [f"a{index}" for index in range(100, 150)]
    assert await _newest_first(mass, PAGE) == [f"a{index}" for index in range(100, 150)]

    assert service.await_args_list == [*_pages("100"), *_pages("100")]


async def test_a_member_kept_from_explicit_content_scrolls_on_past_hidden_releases(
    mass: MusicAssistant,
) -> None:
    """Scrolling on as a member kept from explicit releases loads on, without showing them."""
    fetch = _service()
    serve_page = fetch.side_effect

    async def _with_explicit(*args: Any) -> Listing[Album]:
        page: Listing[Album] = await serve_page(*args)
        for album in page.items:
            album.metadata.explicit = int(album.item_id[1:]) % 4 == 0
        return page

    fetch.side_effect = _with_explicit
    kid = User(user_id="kid", username="kid", role=UserRole.USER, allow_explicit=False)

    with (
        _serving(mass, fetch),
        # the cached listings are narrowed for the member who reads them
        patch(f"{LISTING_CACHE}.get_current_user", return_value=kid),
    ):
        scrolled = [
            album_id
            for offset in range(0, 200, 50)
            for album_id in await _newest_first(mass, offset)
        ]

    assert scrolled == [f"a{index}" for index in range(RELEASES) if index % 4][:200]
    assert fetch.await_args_list == _pages("100", "200")
