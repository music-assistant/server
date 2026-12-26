"""Tests for the Spotify library listings, read again after a change in the library."""

from __future__ import annotations

import math
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from music_assistant.providers.spotify import provider as spotify_provider
from music_assistant.providers.spotify.constants import LIBRARY_FULL_READ_INTERVAL
from music_assistant.providers.spotify.provider import SpotifyProvider
from tests.common import use_real_create_task

PAGE = 50
TRACKS = "me/tracks"
DAY = 24 * 3600


class _Clock:
    """A clock that only moves when a test moves it."""

    def __init__(self) -> None:
        """Start the clock at a fixed time."""
        self.now = 1_000_000.0

    def time(self) -> float:
        """Return the current time, as time.time does."""
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """Let time.time follow a clock the test moves."""
    fake_clock = _Clock()
    monkeypatch.setattr(time, "time", fake_clock.time)
    return fake_clock


class _Cache:
    """
    Stand-in for the cache controller.

    It holds one entry per key, served only for its checksum and until it expires.
    """

    def __init__(self) -> None:
        """Initialize an empty cache."""
        self.entries: dict[tuple[str, str], tuple[str | None, float, Any]] = {}
        self.written: list[str] = []
        self.get = AsyncMock(side_effect=self._get)
        self.set = AsyncMock(side_effect=self._set)
        # @use_cache never gets a hit, so every decorated method runs its body
        self.get_with_freshness = AsyncMock(return_value=(None, False, False))

    def page_writes(self, endpoint: str) -> list[str]:
        """Return the keys of the pages of the given listing written so far."""
        return [key for key in self.written if key.startswith(f"{endpoint}.limit{PAGE}")]

    async def _get(
        self, key: str, *, provider: str, checksum: str | None = None, **_kwargs: Any
    ) -> Any:
        stored = self.entries.get((key, provider))
        if stored and (not checksum or stored[0] == checksum) and stored[1] >= time.time():
            return stored[2]
        return None

    async def _set(
        self,
        key: str,
        data: Any,
        *,
        provider: str,
        checksum: str | None = None,
        expiration: int = 30 * DAY,
        **_kwargs: Any,
    ) -> None:
        self.entries[(key, provider)] = (checksum, time.time() + expiration, data)
        self.written.append(key)


def _saved_track(item_id: str, added_at: str) -> dict[str, Any]:
    """Return a me/tracks entry accepted by the track parser."""
    return {
        "added_at": added_at,
        "track": {
            "id": item_id,
            "name": item_id,
            "duration_ms": 180000,
            "external_urls": {"spotify": f"https://open.spotify.com/track/{item_id}"},
            "is_local": False,
            "is_playable": True,
            "explicit": False,
        },
    }


class _Library:
    """A Spotify library listing, newest first, that can change between reads."""

    def __init__(
        self,
        count: int,
        endpoint: str = TRACKS,
        entry: Callable[[str, str], dict[str, Any]] = _saved_track,
    ) -> None:
        """Start the listing with items i<count> (newest) to i1 (oldest)."""
        self.endpoint = endpoint
        self.entry = entry
        self.saved_at: dict[str, str] = {}
        self.item_ids: list[str | None] = []
        self.next_number = 1
        self.add(count)
        self.short_page_offsets: set[int] = set()

    def add(self, count: int = 1) -> None:
        """Save new items, which Spotify lists on top."""
        for _ in range(count):
            self.save(f"i{self.next_number}")
            self.next_number += 1

    def save(self, item_id: str, position: int = 0) -> None:
        """Save an item, on top or with an earlier date at the given position."""
        self.saved_at[item_id] = f"2026-01-01T00:00:00.{len(self.saved_at):06d}Z"
        self.item_ids.insert(position, item_id)

    def remove(self, item_id: str) -> None:
        """Remove an item from the library."""
        self.item_ids.remove(item_id)

    async def get_page(
        self, endpoint: str, *, limit: int, offset: int, **_kwargs: Any
    ) -> dict[str, Any]:
        """Return one page of the listing, with an ETag of its content, as Spotify does."""
        assert endpoint == self.endpoint
        page_ids = self.item_ids[offset : offset + limit]
        if limit == PAGE and offset in self.short_page_offsets:
            self.short_page_offsets.remove(offset)
            page_ids = page_ids[:-2]
        return {
            "etag": f"{endpoint}:{limit}:{offset}:{len(self.item_ids)}:{','.join(map(str, page_ids))}",
            "total": len(self.item_ids),
            "items": [
                self.entry(item_id, self.saved_at[item_id]) if item_id else None
                for item_id in page_ids
            ],
        }


def _make_provider(library: _Library) -> tuple[SpotifyProvider, _Cache, AsyncMock]:
    """Return a Spotify provider with an empty cache whose API serves the given library."""
    provider = object.__new__(SpotifyProvider)
    provider.config = MagicMock(instance_id="spotify--test")
    provider.manifest = MagicMock(domain="spotify")
    provider.logger = MagicMock()
    provider._playlist_pagination_states = OrderedDict()
    provider.dev_session_active = True
    cache = _Cache()
    provider.mass = MagicMock()
    provider.mass.cache = cache
    use_real_create_task(provider.mass)
    get_data = AsyncMock(side_effect=library.get_page)
    provider._get_data = get_data  # type: ignore[method-assign]
    return provider, cache, get_data


async def _read(provider: SpotifyProvider, endpoint: str = TRACKS) -> list[dict[str, Any]]:
    """Return the entries of a library listing as the library sync reads them."""
    return [item async for item in provider._get_all_items(endpoint, newest_first=True)]


async def _full_read(library: _Library) -> list[dict[str, Any]]:
    """Return the entries of a library listing as read without anything cached."""
    provider, _cache, _get_data = _make_provider(library)
    return await _read(provider, library.endpoint)


def _full_read_requests(library: _Library) -> int:
    """Return the number of requests of a full read: the change check and every page."""
    # an empty listing still takes a request for its first page
    return 1 + max(1, math.ceil(len(library.item_ids) / PAGE))


async def _pages_read_in_full(library: _Library) -> list[dict[str, Any]]:
    """Return the entries the pages of the listing give now, short pages included."""
    entries: list[dict[str, Any]] = []
    for offset in range(0, len(library.item_ids), PAGE):
        page = await library.get_page(library.endpoint, limit=PAGE, offset=offset)
        entries += [item for item in page["items"] if item is not None]
    return entries


async def _change_check(library: _Library) -> dict[str, Any]:
    """Return what the change check of the listing answers now."""
    page = await library.get_page(library.endpoint, limit=1, offset=0)
    return {"etag": page["etag"], "total": page["total"]}


async def _read_with_a_stale_change_check(
    provider: SpotifyProvider, change_check: dict[str, Any]
) -> list[dict[str, Any]]:
    """Read the listing while the cached change check still serves an earlier answer."""
    provider._get_cached_paginated_meta = AsyncMock(return_value=change_check)  # type: ignore[method-assign]
    try:
        return await _read(provider)
    finally:
        del provider._get_cached_paginated_meta


async def test_unchanged_listing_takes_one_request() -> None:
    """An unchanged listing is served from the page cache after the change check."""
    library = _Library(120)
    provider, cache, get_data = _make_provider(library)
    first = await _read(provider)
    get_data.reset_mock()
    cache.written.clear()

    assert await _read(provider) == first
    assert get_data.await_args_list == [call(TRACKS, limit=1, offset=0)]
    assert cache.page_writes(TRACKS) == []


async def test_new_items_on_top_take_one_page() -> None:
    """Items saved on top cost the change check and the first page; the rest is held."""
    library = _Library(120)
    # an entry Spotify cannot resolve keeps its place in the listing
    library.item_ids[70] = None
    provider, _cache, get_data = _make_provider(library)
    await _read(provider)
    library.add(3)
    get_data.reset_mock()

    tracks = [track.item_id async for track in provider.get_library_tracks()]

    assert get_data.await_args_list == [
        call(TRACKS, limit=1, offset=0),
        call(TRACKS, limit=PAGE, offset=0),
    ]
    assert tracks == [item_id for item_id in library.item_ids if item_id]
    get_data.reset_mock()
    assert await _read(provider) == await _full_read(library)
    assert get_data.await_args_list == [call(TRACKS, limit=1, offset=0)]


async def test_pages_read_while_the_listing_changed_are_not_reused() -> None:
    """Held pages that were read across a change of the listing are requested again."""
    library = _Library(120)
    provider, _cache, get_data = _make_provider(library)

    async def save_during_the_read(endpoint: str, **kwargs: Any) -> dict[str, Any]:
        page = await library.get_page(endpoint, **kwargs)
        if kwargs == {"limit": PAGE, "offset": 0}:
            library.add()
        return page

    get_data.side_effect = save_during_the_read
    await _read(provider)
    get_data.side_effect = library.get_page
    get_data.reset_mock()

    assert await _read(provider) == await _full_read(library)
    assert get_data.await_args_list == [
        call(TRACKS, limit=1, offset=0),
        call(TRACKS, limit=PAGE, offset=0),
        call(TRACKS, limit=PAGE, offset=PAGE),
        call(TRACKS, limit=PAGE, offset=2 * PAGE),
    ]


async def test_first_page_of_a_later_state_than_the_change_check_is_not_reused() -> None:
    """A listing that changes between the change check and its first page is requested again."""
    library = _Library(120)
    provider, _cache, get_data = _make_provider(library)
    await _read(provider)
    library.add()

    async def remove_after_the_check(endpoint: str, **kwargs: Any) -> dict[str, Any]:
        page = await library.get_page(endpoint, **kwargs)
        if kwargs == {"limit": 1, "offset": 0}:
            del library.item_ids[80]
        return page

    get_data.side_effect = remove_after_the_check

    assert await _read(provider) == await _full_read(library)


@pytest.mark.parametrize(
    ("endpoint", "entry"),
    [
        ("me/albums", lambda item_id, added_at: {"added_at": added_at, "album": {"id": item_id}}),
        ("me/shows", lambda item_id, added_at: {"added_at": added_at, "show": {"id": item_id}}),
    ],
)
async def test_new_items_on_top_of_other_listings(
    endpoint: str, entry: Callable[[str, str], dict[str, Any]]
) -> None:
    """The saved albums and shows take new items on top the same way."""
    library = _Library(75, endpoint, entry)
    provider, _cache, get_data = _make_provider(library)
    await _read(provider, endpoint)
    library.add(2)
    get_data.reset_mock()

    assert await _read(provider, endpoint) == await _full_read(library)
    assert get_data.await_args_list == [
        call(endpoint, limit=1, offset=0),
        call(endpoint, limit=PAGE, offset=0),
    ]


async def test_new_items_twice_in_a_row() -> None:
    """A listing that took new items from its held pages takes the next ones the same way."""
    library = _Library(120)
    provider, _cache, get_data = _make_provider(library)
    await _read(provider)
    for count in (3, 30):
        library.add(count)
        get_data.reset_mock()

        assert await _read(provider) == await _full_read(library)
        assert get_data.await_count == 2


async def test_liked_songs_share_pages_taken_over() -> None:
    """The Liked Songs playlist is served the pages the library sync took from its held ones."""
    library = _Library(120)
    provider, _cache, get_data = _make_provider(library)
    await _read(provider)
    library.add(3)
    await _read(provider)
    get_data.reset_mock()

    tracks = await provider.get_playlist_tracks(provider._get_liked_songs_playlist_id(), page=1)

    assert [track.item_id for track in tracks] == library.item_ids[PAGE : 2 * PAGE]
    assert get_data.await_args_list == [call(TRACKS, limit=1, offset=0, use_global_session=False)]


def _remove_deep_item(library: _Library) -> None:
    """Remove an item further down the listing."""
    del library.item_ids[80]


def _replace_first_item(library: _Library) -> None:
    """Remove the newest item and save another on top."""
    del library.item_ids[0]
    library.add()


def _add_and_remove(library: _Library) -> None:
    """Save two items on top and remove one further down, so the total does not add up."""
    library.add(2)
    del library.item_ids[80]


def _add_more_than_a_page(library: _Library) -> None:
    """Save more items than the first page holds."""
    library.add(PAGE + 1)


@pytest.mark.parametrize(
    "change", [_remove_deep_item, _replace_first_item, _add_and_remove, _add_more_than_a_page]
)
async def test_other_changes_read_every_page(change: Callable[[_Library], None]) -> None:
    """A change the first page cannot explain reads the whole listing, at today's cost."""
    library = _Library(120)
    provider, _cache, get_data = _make_provider(library)
    await _read(provider)
    change(library)
    get_data.reset_mock()

    assert await _read(provider) == await _full_read(library)
    assert get_data.await_count == _full_read_requests(library)


async def test_first_read_reads_every_page() -> None:
    """Without a held state, the listing is read whole, even with its pages in the cache."""
    library = _Library(120)
    provider, cache, get_data = _make_provider(library)
    # the pages of an earlier state of the listing, cached without a held state
    for offset in range(0, 120, PAGE):
        page = await library.get_page(TRACKS, limit=PAGE, offset=offset)
        await cache.set(
            f"{TRACKS}.limit{PAGE}.offset{offset}", page, provider="spotify--test", checksum="old"
        )
    library.add(3)

    assert await _read(provider) == await _full_read(library)
    assert get_data.await_count == _full_read_requests(library)


async def test_short_held_page_is_read_again() -> None:
    """A held page that Spotify answered short is requested again, with the pages after it."""
    library = _Library(120)
    library.short_page_offsets.add(PAGE)
    provider, _cache, get_data = _make_provider(library)
    await _read(provider)
    library.add(3)
    get_data.reset_mock()

    assert await _read(provider) == await _full_read(library)
    assert get_data.await_args_list == [
        call(TRACKS, limit=1, offset=0),
        call(TRACKS, limit=PAGE, offset=0),
        call(TRACKS, limit=PAGE, offset=PAGE),
        call(TRACKS, limit=PAGE, offset=2 * PAGE),
    ]


async def test_pages_mixed_by_a_stale_change_check_are_not_reused() -> None:
    """
    Pages of two states held under one checksum are not taken over after the next change.

    A sync while the cached change check still serves the held state stores the first page of
    a later state, read by Liked Songs in between, under the checksum of the held state.
    """
    library = _Library(120)
    provider, _cache, _get_data = _make_provider(library)
    await _read(provider)
    held_check = await _change_check(library)
    library.remove("i1")
    library.add()
    await provider.get_playlist_tracks(provider._get_liked_songs_playlist_id())
    mixed = await _read_with_a_stale_change_check(provider, held_check)
    assert mixed != await _full_read(library)
    library.add()

    assert await _read(provider) == await _full_read(library)


async def test_held_first_page_of_another_count_is_not_reused() -> None:
    """A held first page with another item count than the held state is not taken over."""
    library = _Library(120)
    provider, _cache, _get_data = _make_provider(library)
    await _read(provider)
    held_check = await _change_check(library)
    # the newest item stays, so the held first page keeps the same first entry
    library.remove("i100")
    await provider.get_playlist_tracks(provider._get_liked_songs_playlist_id())
    await _read_with_a_stale_change_check(provider, held_check)
    library.add()
    library.save("d1", position=110)

    assert await _read(provider) == await _full_read(library)


async def test_item_saved_again_is_not_taken_for_the_held_one() -> None:
    """An item removed and saved again is a new entry, even where the held one was."""
    library = _Library(120)
    provider, _cache, _get_data = _make_provider(library)
    await _read(provider)
    library.remove("i120")
    library.remove("i1")
    library.add()
    library.save("i120")
    library.add(PAGE - 1)

    assert await _read(provider) == await _full_read(library)


async def test_week_old_pages_are_read_again(clock: _Clock) -> None:
    """A week after all pages were read, the next change reads all of them again."""
    library = _Library(120)
    provider, _cache, get_data = _make_provider(library)
    await _read(provider)
    clock.now += LIBRARY_FULL_READ_INTERVAL
    library.add(3)
    get_data.reset_mock()

    assert await _read(provider) == await _full_read(library)
    assert get_data.await_count == _full_read_requests(library)

    library.add(2)
    get_data.reset_mock()
    assert await _read(provider) == await _full_read(library)
    assert get_data.await_count == 2


async def test_rebuilt_pages_keep_the_time_of_the_full_read(clock: _Clock) -> None:
    """Pages taken from held ones do not count as read, so a week after the full read all are."""
    library = _Library(120)
    provider, _cache, get_data = _make_provider(library)
    await _read(provider)
    for _ in range(2):
        clock.now += 3 * DAY
        library.add()
        get_data.reset_mock()
        assert await _read(provider) == await _full_read(library)
        assert get_data.await_count == 2
    clock.now += DAY
    library.add()
    get_data.reset_mock()

    assert await _read(provider) == await _full_read(library)
    assert get_data.await_count == _full_read_requests(library)


async def test_audiobooks_with_new_items_are_read_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    """Saved audiobooks carry no save date, so new ones on top read every page."""
    library = _Library(75, "me/audiobooks", lambda item_id, _added_at: {"id": item_id})
    provider, cache, get_data = _make_provider(library)
    provider._audiobooks_supported = True
    provider._add_audiobook_chapters = AsyncMock()  # type: ignore[method-assign]
    monkeypatch.setattr(spotify_provider, "parse_audiobook", lambda item, _provider: item["id"])
    _ = [book async for book in provider.get_library_audiobooks()]
    library.add(2)
    get_data.reset_mock()

    books = [book async for book in provider.get_library_audiobooks()]

    assert books == library.item_ids
    assert get_data.await_count == _full_read_requests(library)
    assert "me/audiobooks.page_state" not in cache.written


async def test_rebuilt_pages_expire_a_week_after_the_full_read(clock: _Clock) -> None:
    """A week after all pages were read, rebuilt pages are requested again, unchanged or not."""
    library = _Library(120)
    provider, _cache, get_data = _make_provider(library)
    await _read(provider)
    clock.now += DAY
    library.add(3)
    await _read(provider)
    clock.now += LIBRARY_FULL_READ_INTERVAL - DAY + 1
    get_data.reset_mock()

    assert await _read(provider) == await _full_read(library)
    assert get_data.await_args_list == [
        call(TRACKS, limit=1, offset=0),
        call(TRACKS, limit=PAGE, offset=PAGE),
        call(TRACKS, limit=PAGE, offset=2 * PAGE),
    ]


async def test_expired_pages_read_again_count_as_a_full_read(clock: _Clock) -> None:
    """After a sync requested the expired rebuilt pages again, a new item takes one page."""
    library = _Library(120)
    provider, _cache, get_data = _make_provider(library)
    await _read(provider)
    clock.now += DAY
    library.add(3)
    await _read(provider)
    clock.now += LIBRARY_FULL_READ_INTERVAL
    await _read(provider)
    clock.now += DAY
    library.add()
    get_data.reset_mock()

    assert await _read(provider) == await _full_read(library)
    assert get_data.await_count == 2


@pytest.mark.parametrize("size", [PAGE, 120], ids=["one-page", "three-pages"])
async def test_unchanged_listing_served_from_held_pages_is_no_full_read(
    clock: _Clock, size: int
) -> None:
    """A sync that requests no page does not postpone the weekly read of all pages."""
    library = _Library(size)
    provider, _cache, get_data = _make_provider(library)
    await _read(provider)
    clock.now += LIBRARY_FULL_READ_INTERVAL - DAY
    await _read(provider)
    clock.now += 2 * DAY
    library.add()
    get_data.reset_mock()

    assert await _read(provider) == await _full_read(library)
    assert get_data.await_count == _full_read_requests(library)


async def test_short_held_first_page_is_not_reused() -> None:
    """A held first page that Spotify answered short is not taken to rebuild the others."""
    library = _Library(120)
    library.short_page_offsets.add(0)
    provider, _cache, _get_data = _make_provider(library)
    await _read(provider)
    library.add(3)

    assert await _read(provider) == await _full_read(library)


async def test_short_first_page_is_not_used_to_rebuild() -> None:
    """A first page that Spotify answers short is not used to rebuild the others."""
    library = _Library(120)
    provider, _cache, _get_data = _make_provider(library)
    await _read(provider)
    library.add(3)
    library.short_page_offsets.add(0)
    entries = await _read(provider)
    library.short_page_offsets.add(0)

    assert [entry for entry in entries if entry] == await _pages_read_in_full(library)
