"""Tests for the Spotify podcast episode list kept up to date from its first page."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.errors import MediaNotFoundError, ResourceTemporarilyUnavailable

from music_assistant.helpers.throttle_retry import RequestPriority, request_priority
from music_assistant.providers.spotify.provider import SpotifyProvider

ENDPOINT = "shows/show1/episodes"
HOUR = 3600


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
    """Let time.time follow a clock the test moves, for the provider and its cache."""
    fake_clock = _Clock()
    monkeypatch.setattr(time, "time", fake_clock.time)
    return fake_clock


class _Show:
    """A Spotify show whose episode listing can change between syncs."""

    def __init__(self, count: int) -> None:
        """Start the show with episodes e1 (oldest) to e<count> (newest)."""
        self.episode_ids = [f"e{number}" for number in range(count, 0, -1)]
        self.next_number = count + 1
        self.played: set[str] = set()
        self.unresolved: set[str] = set()

    def publish(self, count: int = 1) -> None:
        """Add new episodes on top of the listing."""
        for _ in range(count):
            self.episode_ids.insert(0, f"e{self.next_number}")
            self.next_number += 1

    async def get_page(self, endpoint: str, limit: int, offset: int) -> dict[str, Any]:
        """Return one page of the listing, as Spotify does."""
        assert endpoint == ENDPOINT
        await asyncio.sleep(0)
        return {
            "total": len(self.episode_ids),
            "items": [
                self._entry(item_id) for item_id in self.episode_ids[offset : offset + limit]
            ],
        }

    def _entry(self, item_id: str) -> dict[str, Any] | None:
        """Return the listing entry of an episode, None when Spotify cannot resolve it."""
        if item_id in self.unresolved:
            return None
        if item_id in self.played:
            return {"id": item_id, "resume_point": {"fully_played": True}}
        return {"id": item_id}


def _make_provider(
    show: _Show, progress_sync: bool = False
) -> tuple[SpotifyProvider, AsyncMock, dict[str, Any], dict[str, bool]]:
    """
    Return a Spotify provider with a working cache whose API serves the given show.

    Also returns the cache store and a switch that turns on a cache refresh.

    :param show: The show the API serves.
    :param progress_sync: Whether podcast progress sync is on.
    """
    provider = object.__new__(SpotifyProvider)
    provider.config = MagicMock(instance_id="spotify--test")
    provider.config.get_value.return_value = progress_sync
    provider.logger = MagicMock()
    provider._episode_list_locks = {}
    provider.mass = MagicMock()
    store: dict[str, Any] = {}
    expires: dict[str, float] = {}
    bypass = {"active": False}

    async def _get(key: str, allow_bypass: bool = False, **_kwargs: Any) -> Any:
        if allow_bypass and bypass["active"]:
            return None
        if key in expires and expires[key] < time.time():
            return None
        return store.get(key)

    async def _set(key: str, data: Any, expiration: int, **_kwargs: Any) -> None:
        store[key] = data
        expires[key] = time.time() + expiration

    provider.mass.cache.get = AsyncMock(side_effect=_get)
    provider.mass.cache.set = AsyncMock(side_effect=_set)
    get_data = AsyncMock(side_effect=show.get_page)
    provider._get_data = get_data  # type: ignore[method-assign]
    return provider, get_data, store, bypass


def _expire_check(store: dict[str, Any]) -> None:
    """Let the recent checks of the list and of its played state run out, as by the next sync."""
    store.pop("podcast_episodes.show1.checked")
    store.pop("podcast_episodes.show1.progress_checked", None)


async def _episode_ids(provider: SpotifyProvider) -> list[str]:
    """Return the ids of the show's episode list, as the provider lists it."""
    return [episode["id"] for episode in await provider._get_podcast_episodes_data("show1")]


def _offsets(get_data: AsyncMock) -> list[int]:
    """Return the offsets of the pages requested from Spotify."""
    return [awaited.kwargs["offset"] for awaited in get_data.await_args_list]


async def test_a_short_show_is_listed_with_one_request() -> None:
    """A show of up to 50 episodes is listed from its first page alone."""
    show = _Show(30)
    provider, get_data, _, _ = _make_provider(show)

    assert await _episode_ids(provider) == show.episode_ids
    assert _offsets(get_data) == [0]


async def test_a_long_show_is_listed_whole_the_first_time() -> None:
    """Without a stored list, a long show is listed in full once."""
    show = _Show(120)
    provider, get_data, _, _ = _make_provider(show)

    assert await _episode_ids(provider) == show.episode_ids
    assert _offsets(get_data) == [0, 50, 100]


async def test_simultaneous_callers_load_a_show_once() -> None:
    """Playing a podcast while it is still loading for browsing does not load it twice."""
    show = _Show(120)
    provider, get_data, _, _ = _make_provider(show)

    browsed, played = await asyncio.gather(_episode_ids(provider), _episode_ids(provider))

    assert browsed == played == show.episode_ids
    assert _offsets(get_data) == [0, 50, 100]


async def test_a_short_show_takes_two_requests_a_day(clock: _Clock) -> None:
    """A caller every 6 hours costs a show of up to 50 episodes at most 2 requests a day."""
    show = _Show(30)
    provider, get_data, _, _ = _make_provider(show)
    await _episode_ids(provider)
    get_data.reset_mock()

    for _ in range(4):
        # a scheduled task runs a little after its interval
        clock.now += 6 * HOUR + 60
        await _episode_ids(provider)

    assert get_data.await_count <= 2


async def test_a_recently_checked_list_takes_no_request() -> None:
    """A list checked a moment ago is served as stored."""
    show = _Show(120)
    provider, get_data, _, _ = _make_provider(show)
    await _episode_ids(provider)
    get_data.reset_mock()

    assert await _episode_ids(provider) == show.episode_ids
    get_data.assert_not_awaited()


@pytest.mark.parametrize("new_episodes", [0, 2])
async def test_new_episodes_are_added_from_the_first_page(new_episodes: int) -> None:
    """New episodes on top of a long show take one request, not the whole listing."""
    show = _Show(120)
    provider, get_data, store, _ = _make_provider(show)
    await _episode_ids(provider)
    get_data.reset_mock()
    _expire_check(store)

    show.publish(new_episodes)

    assert await _episode_ids(provider) == show.episode_ids
    assert _offsets(get_data) == [0]


async def test_the_first_page_updates_the_played_state_of_held_episodes() -> None:
    """An episode on the first page takes the played state Spotify reports now."""
    show = _Show(120)
    provider, get_data, store, _ = _make_provider(show)
    await _episode_ids(provider)
    _expire_check(store)
    resume_point = {"fully_played": True, "resume_position_ms": 0}

    async def _get_page(endpoint: str, limit: int, offset: int) -> dict[str, Any]:
        page = await show.get_page(endpoint, limit, offset)
        page["items"][0]["resume_point"] = resume_point
        return page

    get_data.side_effect = _get_page

    episodes = await provider._get_podcast_episodes_data("show1")
    assert episodes[0] == {"id": "e120", "resume_point": resume_point}
    assert len(episodes) == 120


async def test_a_refresh_checks_a_recently_checked_list() -> None:
    """A refresh, or a sync that saw the episode count change, checks the list right away."""
    show = _Show(120)
    provider, get_data, _, bypass = _make_provider(show)
    await _episode_ids(provider)
    get_data.reset_mock()
    show.publish()

    bypass["active"] = True

    assert await _episode_ids(provider) == show.episode_ids
    assert _offsets(get_data) == [0]


async def test_a_feed_that_drops_its_oldest_episode_takes_two_requests() -> None:
    """A feed keeping a fixed number of episodes is checked on its first and last page."""
    show = _Show(120)
    provider, get_data, store, _ = _make_provider(show)
    await _episode_ids(provider)
    get_data.reset_mock()
    _expire_check(store)

    show.publish()
    show.episode_ids.pop()

    assert await _episode_ids(provider) == show.episode_ids
    assert _offsets(get_data) == [0, 70]


@pytest.mark.parametrize(
    "change",
    [
        "removed_from_the_middle",
        "replaced_on_the_first_page",
        "unresolved_on_the_first_page",
        "more_than_a_page_of_new_episodes",
    ],
)
async def test_an_unexplained_change_lists_the_show_again(change: str) -> None:
    """A change the first and last page do not explain lists the whole show again."""
    show = _Show(120)
    provider, get_data, store, _ = _make_provider(show)
    await _episode_ids(provider)
    get_data.reset_mock()
    _expire_check(store)

    if change == "removed_from_the_middle":
        show.episode_ids.remove("e60")
    elif change == "replaced_on_the_first_page":
        show.episode_ids[show.episode_ids.index("e100")] = "e100b"
    elif change == "unresolved_on_the_first_page":
        show.unresolved = {"e100"}
    else:
        show.publish(51)

    assert await _episode_ids(provider) == [
        item_id for item_id in show.episode_ids if item_id not in show.unresolved
    ]
    # the first page is already in hand, so the rest of the listing follows it
    rest_of_listing = list(range(50, len(show.episode_ids), 50))
    offsets = _offsets(get_data)
    assert offsets[0] == 0
    assert offsets[-len(rest_of_listing) :] == rest_of_listing


async def test_a_list_loaded_a_week_ago_is_not_loaded_whole_again(clock: _Clock) -> None:
    """An old list is kept up to date from its first page, not loaded whole again."""
    show = _Show(120)
    provider, get_data, _, _ = _make_provider(show)
    await _episode_ids(provider)
    get_data.reset_mock()

    clock.now += 8 * 24 * HOUR
    show.publish()

    assert await _episode_ids(provider) == show.episode_ids
    assert _offsets(get_data) == [0]


async def _load_in_background(provider: SpotifyProvider) -> None:
    """Load the show's episode list as the library sync does."""
    with request_priority(RequestPriority.LOW):
        await _episode_ids(provider)


def _played_ids(episodes: list[dict[str, Any]]) -> set[str]:
    """Return the ids of the episodes marked fully played."""
    return {
        episode["id"]
        for episode in episodes
        if (episode.get("resume_point") or {}).get("fully_played")
    }


async def test_a_background_request_asks_no_progress_page() -> None:
    """The library sync and scheduled tasks only check the first page."""
    show = _Show(120)
    provider, get_data, store, _ = _make_provider(show, progress_sync=True)
    await _load_in_background(provider)
    assert _offsets(get_data) == [0, 50, 100]
    get_data.reset_mock()
    _expire_check(store)

    await _load_in_background(provider)
    assert _offsets(get_data) == [0]


async def test_a_persons_request_reads_the_page_of_the_oldest_unplayed_episode() -> None:
    """The page ending with the oldest unplayed episode brings its played state up to date."""
    show = _Show(120)
    provider, get_data, store, _ = _make_provider(show, progress_sync=True)
    await _load_in_background(provider)
    get_data.reset_mock()
    _expire_check(store)
    # finished in the Spotify app; the held list still has e1 (the oldest) as unplayed
    show.played = {f"e{number}" for number in range(1, 31)}

    episodes = await provider._get_podcast_episodes_data("show1")

    assert _offsets(get_data) == [0, 70]
    assert _played_ids(episodes) == show.played
    assert [episode["id"] for episode in episodes] == show.episode_ids


async def test_a_whole_load_asks_no_progress_page() -> None:
    """A list read whole carries the played state of every episode, also on a refresh."""
    show = _Show(120)
    provider, get_data, store, bypass = _make_provider(show, progress_sync=True)
    bypass["active"] = True
    await _episode_ids(provider)
    assert _offsets(get_data) == [0, 50, 100]

    get_data.reset_mock()
    bypass["active"] = False
    store.pop("podcast_episodes.show1.checked")
    await _episode_ids(provider)
    assert _offsets(get_data) == [0]


async def test_the_progress_page_allows_for_entries_spotify_cannot_resolve() -> None:
    """An entry the list leaves out still counts in the listing, so the page starts lower."""
    show = _Show(120)
    show.unresolved = {"e60"}
    provider, get_data, store, _ = _make_provider(show, progress_sync=True)
    await _load_in_background(provider)
    get_data.reset_mock()
    _expire_check(store)
    show.played = {f"e{number}" for number in range(1, 31)}

    episodes = await provider._get_podcast_episodes_data("show1")

    assert _offsets(get_data) == [0, 70]
    assert _played_ids(episodes) == show.played


async def test_no_progress_page_with_progress_sync_off() -> None:
    """Without podcast progress sync the played state is not read."""
    show = _Show(120)
    provider, get_data, store, _ = _make_provider(show, progress_sync=False)
    await _episode_ids(provider)
    assert _offsets(get_data) == [0, 50, 100]
    get_data.reset_mock()
    _expire_check(store)

    await _episode_ids(provider)
    assert _offsets(get_data) == [0]


async def test_no_progress_page_when_the_oldest_unplayed_episode_is_on_the_first_page() -> None:
    """The first page already carries the played state of its episodes."""
    show = _Show(120)
    show.played = {f"e{number}" for number in range(1, 101)}
    provider, get_data, store, _ = _make_provider(show, progress_sync=True)
    await _load_in_background(provider)
    get_data.reset_mock()
    _expire_check(store)

    await _episode_ids(provider)
    assert _offsets(get_data) == [0]


async def test_the_progress_page_is_read_at_most_once_an_hour(clock: _Clock) -> None:
    """Within the hour the held played state is used; a refresh reads the page again."""
    show = _Show(120)
    provider, get_data, store, bypass = _make_provider(show, progress_sync=True)
    await _load_in_background(provider)
    _expire_check(store)
    show.played = {f"e{number}" for number in range(1, 31)}
    await _episode_ids(provider)
    get_data.reset_mock()

    await _episode_ids(provider)
    get_data.assert_not_awaited()

    clock.now += HOUR + 1
    await _episode_ids(provider)
    # e31, the oldest unplayed episode now, is at index 89
    assert _offsets(get_data) == [40]

    get_data.reset_mock()
    bypass["active"] = True
    await _episode_ids(provider)
    assert _offsets(get_data) == [0, 40]


async def test_a_failing_progress_page_still_lists_the_episodes() -> None:
    """The episode list is served as held when the progress page cannot be read."""
    show = _Show(120)
    provider, get_data, store, _ = _make_provider(show, progress_sync=True)
    await _load_in_background(provider)
    _expire_check(store)

    async def _get_page(endpoint: str, limit: int, offset: int) -> dict[str, Any]:
        if offset:
            raise ResourceTemporarilyUnavailable("Spotify is busy")
        return await show.get_page(endpoint, limit, offset)

    get_data.side_effect = _get_page
    get_data.reset_mock()

    assert await _episode_ids(provider) == show.episode_ids
    assert _offsets(get_data) == [0, 70]


async def test_a_show_spotify_no_longer_has_lists_no_episodes() -> None:
    """A show Spotify no longer has lists no episodes and stores nothing."""
    provider, get_data, store, _ = _make_provider(_Show(120))
    get_data.side_effect = MediaNotFoundError("Show not found")

    assert await _episode_ids(provider) == []
    assert store == {}
