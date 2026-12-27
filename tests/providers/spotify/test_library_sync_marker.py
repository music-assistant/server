"""Tests for the library sync marker of the Spotify provider."""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import AsyncGenerator, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import ResourceTemporarilyUnavailable

from music_assistant.providers.spotify import provider as spotify_provider
from music_assistant.providers.spotify.provider import SpotifyProvider
from tests.common import use_real_create_task

# the endpoint of each saved items listing that has a marker
LISTINGS = {
    MediaType.TRACK: "me/tracks",
    MediaType.ALBUM: "me/albums",
    MediaType.AUDIOBOOK: "me/audiobooks",
}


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


@pytest.fixture(autouse=True)
def _plain_parsers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the listings yield the Spotify ID of each item."""
    for name in ("parse_album", "parse_track", "parse_audiobook"):
        monkeypatch.setattr(spotify_provider, name, lambda item, _provider: item["id"])


class _Cache:
    """Stand-in for the cache controller, serving an entry for its checksum until it expires."""

    def __init__(self) -> None:
        """Initialize an empty cache."""
        self.entries: dict[tuple[str, str], tuple[str | None, float, Any]] = {}
        self.get = AsyncMock(side_effect=self._get)
        self.set = AsyncMock(side_effect=self._set)
        self.get_with_freshness = AsyncMock(side_effect=self._get_with_freshness)

    async def _get(
        self, key: str, *, provider: str, checksum: str | None = None, **_kwargs: Any
    ) -> Any:
        stored = self.entries.get((key, provider))
        if stored and (not checksum or stored[0] == checksum) and stored[1] >= time.time():
            return stored[2]
        return None

    async def _get_with_freshness(
        self, key: str, *, provider: str, **_kwargs: Any
    ) -> tuple[Any, bool, bool]:
        stored = self.entries.get((key, provider))
        if stored and stored[1] >= time.time():
            return stored[2], True, True
        return None, False, False

    async def _set(
        self,
        key: str,
        data: Any,
        *,
        provider: str,
        checksum: str | None = None,
        expiration: int = 30 * 24 * 3600,
        **_kwargs: Any,
    ) -> None:
        self.entries[(key, provider)] = (checksum, time.time() + expiration, data)


class _Account:
    """The saved tracks, albums and audiobooks of a Spotify account, listed newest first."""

    def __init__(self, count: int) -> None:
        """Start every listing with the given number of items."""
        self.saved: dict[str, list[str]] = {endpoint: [] for endpoint in LISTINGS.values()}
        self.saved_at: dict[str, str] = {}
        self.with_etag = True
        self.next_number = 1
        for _ in range(count):
            for media_type in LISTINGS:
                self.add(media_type)

    def add(self, media_type: MediaType) -> None:
        """Save a new item, which Spotify lists on top."""
        item_id = f"{media_type.value}{self.next_number:04d}"
        self.next_number += 1
        self.saved_at[item_id] = f"2026-01-01T00:00:00.{len(self.saved_at):06d}Z"
        self.saved[LISTINGS[media_type]].insert(0, item_id)

    def remove(self, media_type: MediaType, position: int) -> None:
        """Remove the item at the given position of a listing."""
        del self.saved[LISTINGS[media_type]][position]

    def items(self, media_type: MediaType) -> list[str]:
        """Return the IDs of a listing, in the order Spotify lists them."""
        return self.saved[LISTINGS[media_type]]

    async def get(
        self, endpoint: str, *, limit: int, offset: int, **_kwargs: Any
    ) -> dict[str, Any]:
        """Answer a GET request for a page of a listing, as the Web API does."""
        item_ids = self.saved[endpoint]
        page_ids = item_ids[offset : offset + limit]
        items: list[dict[str, Any]]
        if endpoint == "me/audiobooks":
            items = [{"id": item_id} for item_id in page_ids]
        else:
            key = "track" if endpoint == "me/tracks" else "album"
            items = [
                {"added_at": self.saved_at[item_id], key: {"id": item_id}} for item_id in page_ids
            ]
        page: dict[str, Any] = {"total": len(item_ids), "items": items}
        if self.with_etag:
            # the ETag stands for the content of the answer
            page["etag"] = f"{endpoint}:{limit}:{offset}:{page}"
        return page


def _make_provider(account: _Account) -> tuple[SpotifyProvider, AsyncMock]:
    """Return a Spotify provider with an empty cache, plus the mock that sends its requests."""
    provider = object.__new__(SpotifyProvider)
    provider.config = MagicMock(instance_id="spotify--test")
    provider.manifest = MagicMock(domain="spotify")
    provider.logger = MagicMock()
    provider._playlist_pagination_states = OrderedDict()
    provider._audiobooks_supported = True
    provider.dev_session_active = True
    provider.mass = MagicMock()
    provider.mass.cache = _Cache()
    use_real_create_task(provider.mass)
    provider._add_audiobook_chapters = AsyncMock()  # type: ignore[method-assign]
    get_data = AsyncMock(side_effect=account.get)
    provider._get_data = get_data  # type: ignore[method-assign]
    return provider, get_data


def _listing(provider: SpotifyProvider, media_type: MediaType) -> AsyncGenerator[Any]:
    """Return the listing the library sync of the given media type reads."""
    listings: dict[MediaType, Callable[[], AsyncGenerator[Any]]] = {
        MediaType.ALBUM: provider.get_library_albums,
        MediaType.TRACK: provider.get_library_tracks,
        MediaType.AUDIOBOOK: provider.get_library_audiobooks,
    }
    return listings[media_type]()


async def _sync(provider: SpotifyProvider, media_type: MediaType) -> list[Any]:
    """Return the items of a listing as the library sync reads them."""
    return [item async for item in _listing(provider, media_type)]


async def _scheduled_marker(
    provider: SpotifyProvider, media_type: MediaType, clock: _Clock
) -> str | None:
    """Return the marker as a scheduled sync gets it, a day after the previous one."""
    clock.now += 24 * 3600
    return await provider.get_library_sync_marker(media_type)


@pytest.mark.parametrize("media_type", list(LISTINGS))
async def test_marker_follows_the_listing(media_type: MediaType, clock: _Clock) -> None:
    """The marker of an unchanged listing stays the same; an added or removed item changes it."""
    account = _Account(40)
    provider, _get_data = _make_provider(account)

    def add() -> None:
        account.add(media_type)

    def remove() -> None:
        account.remove(media_type, 20)

    def swap() -> None:
        # one removed and another added: the count stays the same
        account.remove(media_type, 10)
        account.add(media_type)

    previous = await _scheduled_marker(provider, media_type, clock)
    assert previous is not None
    assert await _scheduled_marker(provider, media_type, clock) == previous
    for change in (add, remove, swap):
        change()
        marker = await _scheduled_marker(provider, media_type, clock)
        assert marker not in (None, previous)
        previous = marker


async def test_marker_changes_with_the_total(clock: _Clock) -> None:
    """Two answers with the same ETag and another count give different markers."""
    provider, get_data = _make_provider(_Account(0))
    get_data.side_effect = None
    markers = []
    for total in (10, 11):
        get_data.return_value = {"etag": "same", "total": total, "items": []}
        markers.append(await _scheduled_marker(provider, MediaType.TRACK, clock))

    assert None not in markers
    assert markers[0] != markers[1]


@pytest.mark.parametrize("media_type", list(LISTINGS))
async def test_listing_without_etag_has_no_marker(media_type: MediaType, clock: _Clock) -> None:
    """A listing answered without an ETag gives no marker, which makes it a full sync."""
    account = _Account(40)
    account.with_etag = False
    provider, _get_data = _make_provider(account)

    assert await _scheduled_marker(provider, media_type, clock) is None


@pytest.mark.parametrize("media_type", list(LISTINGS))
async def test_empty_listing_has_no_marker(media_type: MediaType, clock: _Clock) -> None:
    """An empty listing, which a missing count reads as, gives no marker."""
    provider, _get_data = _make_provider(_Account(0))

    assert await _scheduled_marker(provider, media_type, clock) is None


@pytest.mark.parametrize(
    "media_type",
    [MediaType.ARTIST, MediaType.PODCAST, MediaType.PLAYLIST, MediaType.RADIO, MediaType.AUDIOBOOK],
)
async def test_media_types_without_marker(media_type: MediaType, clock: _Clock) -> None:
    """Artists, podcasts, playlists and audiobooks where Spotify has none give no marker."""
    provider, get_data = _make_provider(_Account(0))
    get_data.side_effect = None
    get_data.return_value = {"etag": "abc", "total": 40, "items": []}
    if media_type == MediaType.AUDIOBOOK:
        provider._audiobooks_supported = False

    assert await _scheduled_marker(provider, media_type, clock) is None
    get_data.assert_not_awaited()


@pytest.mark.parametrize("media_type", list(LISTINGS))
async def test_marker_and_sync_cost_no_more_than_the_sync(
    media_type: MediaType, clock: _Clock
) -> None:
    """A changed listing costs as many requests with the marker before its sync as without."""
    costs = []
    for with_marker in (False, True):
        account = _Account(120)
        provider, get_data = _make_provider(account)
        await _sync(provider, media_type)
        account.add(media_type)
        clock.now += 24 * 3600
        get_data.reset_mock()
        if with_marker:
            assert await provider.get_library_sync_marker(media_type)
        assert await _sync(provider, media_type) == account.items(media_type)
        costs.append(get_data.await_count)

    assert costs[1] == costs[0]


@pytest.mark.parametrize("media_type", list(LISTINGS))
async def test_marker_of_an_unchanged_listing_takes_one_request(
    media_type: MediaType, clock: _Clock
) -> None:
    """The marker costs one request, which is all a skipped sync costs."""
    provider, get_data = _make_provider(_Account(120))
    await _sync(provider, media_type)
    get_data.reset_mock()

    assert await _scheduled_marker(provider, media_type, clock)
    assert get_data.await_count == 1


@pytest.mark.parametrize("media_type", list(LISTINGS))
async def test_marker_request_error_is_raised(media_type: MediaType, clock: _Clock) -> None:
    """A failed marker request raises, which the library sync turns into a full sync."""
    provider, get_data = _make_provider(_Account(40))
    get_data.side_effect = ResourceTemporarilyUnavailable("rate limited")

    with pytest.raises(ResourceTemporarilyUnavailable):
        await _scheduled_marker(provider, media_type, clock)
