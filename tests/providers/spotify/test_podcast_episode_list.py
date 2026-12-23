"""Tests for the Spotify podcast episode list kept up to date from its first page."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.errors import MediaNotFoundError

from music_assistant.providers.spotify.constants import EPISODE_LIST_RELOAD_INTERVAL
from music_assistant.providers.spotify.provider import SpotifyProvider

ENDPOINT = "shows/show1/episodes"


class _Show:
    """A Spotify show whose episode listing can change between syncs."""

    def __init__(self, count: int) -> None:
        """Start the show with episodes e1 (oldest) to e<count> (newest)."""
        self.episode_ids = [f"e{number}" for number in range(count, 0, -1)]
        self.next_number = count + 1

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
            "items": [{"id": item_id} for item_id in self.episode_ids[offset : offset + limit]],
        }


def _make_provider(
    show: _Show,
) -> tuple[SpotifyProvider, AsyncMock, dict[str, Any], dict[str, bool]]:
    """
    Return a Spotify provider with a working cache whose API serves the given show.

    Also returns the cache store and a switch that turns on a cache refresh.
    """
    provider = object.__new__(SpotifyProvider)
    provider.config = MagicMock(instance_id="spotify--test")
    provider.logger = MagicMock()
    provider._episode_list_locks = {}
    provider.mass = MagicMock()
    store: dict[str, Any] = {}
    bypass = {"active": False}

    async def _get(key: str, allow_bypass: bool = False, **_kwargs: Any) -> Any:
        if allow_bypass and bypass["active"]:
            return None
        return store.get(key)

    async def _set(key: str, data: Any, **_kwargs: Any) -> None:
        store[key] = data

    provider.mass.cache.get = AsyncMock(side_effect=_get)
    provider.mass.cache.set = AsyncMock(side_effect=_set)
    get_data = AsyncMock(side_effect=show.get_page)
    provider._get_data = get_data  # type: ignore[method-assign]
    return provider, get_data, store, bypass


def _expire_check(store: dict[str, Any]) -> None:
    """Let the recent check run out, as it has by the next sync."""
    store.pop("podcast_episodes.show1.checked")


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
    ["removed_from_the_middle", "more_than_a_page_of_new_episodes"],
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
    else:
        show.publish(51)

    assert await _episode_ids(provider) == show.episode_ids
    # the first page is already in hand, so the rest of the listing follows it
    rest_of_listing = list(range(50, len(show.episode_ids), 50))
    offsets = _offsets(get_data)
    assert offsets[0] == 0
    assert offsets[-len(rest_of_listing) :] == rest_of_listing


async def test_a_list_loaded_a_week_ago_is_loaded_whole_again() -> None:
    """A weekly full load picks up what changed past the first page of a growing show."""
    show = _Show(120)
    provider, get_data, store, _ = _make_provider(show)
    await _episode_ids(provider)
    show.publish()
    _expire_check(store)
    await _episode_ids(provider)
    get_data.reset_mock()
    _expire_check(store)
    # an update from the first page does not count as a full load
    store["podcast_episodes.show1"]["loaded_at"] -= EPISODE_LIST_RELOAD_INTERVAL
    # the count stays the same, so the first page alone does not show this change
    show.episode_ids.remove("e60")
    show.episode_ids.append("e0")

    assert await _episode_ids(provider) == show.episode_ids
    assert _offsets(get_data) == [0, 50, 100]

    get_data.reset_mock()
    _expire_check(store)
    await _episode_ids(provider)
    assert _offsets(get_data) == [0]


async def test_a_show_spotify_no_longer_has_lists_no_episodes() -> None:
    """A show Spotify no longer has lists no episodes and stores nothing."""
    provider, get_data, store, _ = _make_provider(_Show(120))
    get_data.side_effect = MediaNotFoundError("Show not found")

    assert await _episode_ids(provider) == []
    assert store == {}
