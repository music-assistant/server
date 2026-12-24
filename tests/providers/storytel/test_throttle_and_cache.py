"""Tests for the Storytel request rate limit and cache lifetimes."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientError
from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import Audiobook, Podcast, PodcastEpisode

from music_assistant.providers.storytel import Storytel
from music_assistant.providers.storytel.constants import (
    API_RATE_LIMIT,
    CACHE_CATEGORY_AUDIOBOOK,
    CACHE_CATEGORY_PODCAST_EPISODE,
    CACHE_EXPIRATION_PODCAST,
)
from music_assistant.providers.storytel.storytel_helper import StorytelHelper

PROVIDER_ID = "storytel--test"


class _FakeCache:
    """In-memory stand-in for the cache controller, with its checksum semantics."""

    def __init__(self) -> None:
        self.entries: dict[tuple[str, int, str], tuple[Any, str | None, int]] = {}

    async def get(
        self,
        key: str,
        provider: str = "default",
        category: int = 0,
        checksum: str | None = None,
        default: Any = None,
        **_kwargs: Any,
    ) -> Any:
        entry = self.entries.get((provider, category, key))
        if entry is None or (checksum and entry[1] != checksum):
            return default
        return entry[0]

    async def set(
        self,
        key: str,
        data: Any,
        expiration: int = 0,
        provider: str = "default",
        category: int = 0,
        checksum: str | None = None,
        **_kwargs: Any,
    ) -> None:
        self.entries[(provider, category, key)] = (data, checksum, expiration)

    def expiration(self, category: int, key: str) -> int:
        return self.entries[(PROVIDER_ID, category, key)][2]


def _response_cm(response: Any = None, error: Exception | None = None) -> MagicMock:
    """Return an async context manager mock that yields the response or raises the error."""
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=response, side_effect=error)
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


def _helper(session: MagicMock) -> StorytelHelper:
    return StorytelHelper(
        session=session,
        provider_instance=MagicMock(),
        provider_id=PROVIDER_ID,
        provider_domain="storytel",
    )


async def _requests_sent_in_a_burst(
    call: Callable[[], Coroutine[Any, Any, Any]], sent: Callable[[], int], burst: int
) -> int:
    """Start a burst of concurrent calls and return how many requests went out right away."""
    tasks = [asyncio.create_task(call()) for _ in range(burst)]
    try:
        await asyncio.sleep(0.1)
        return sent()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture
def cache(provider: Storytel) -> _FakeCache:
    """Give the provider an in-memory cache and return it."""
    fake_cache = _FakeCache()
    provider.mass.cache = fake_cache  # type: ignore[assignment]
    return fake_cache


@pytest.fixture
def sync_interval(provider: Storytel) -> int:
    """Return the default library sync interval of the provider, in seconds."""
    schedule = provider.get_default_library_sync_schedule(MediaType.AUDIOBOOK)
    assert schedule.every is not None
    return schedule.every * 3600


async def test_api_requests_queue_within_the_rate_limit() -> None:
    """A burst of API calls sends no more requests than the rate limit allows at once."""
    response = MagicMock(status=200)
    response.json = AsyncMock(return_value={})
    session = MagicMock()
    session.request.side_effect = lambda *_args, **_kwargs: _response_cm(response)
    helper = _helper(session)

    sent = await _requests_sent_in_a_burst(
        lambda: helper.get_consumable_details("book-1"),
        lambda: session.request.call_count,
        burst=4 * API_RATE_LIMIT,
    )

    assert sent == API_RATE_LIMIT


async def test_stream_info_requests_queue_within_the_rate_limit() -> None:
    """A burst of stream lookups sends no more stream info requests than the rate limit allows."""
    session = MagicMock()
    session.get.side_effect = lambda *_args, **_kwargs: _response_cm(error=ClientError("down"))
    helper = _helper(session)

    async def resolve_stream() -> None:
        with pytest.raises(Exception, match="Failed to fetch stream details"):
            await helper.get_stream_details("book-1", MediaType.AUDIOBOOK)

    sent = await _requests_sent_in_a_burst(
        resolve_stream, lambda: session.get.call_count, burst=4 * API_RATE_LIMIT
    )

    assert sent == API_RATE_LIMIT


async def test_audiobook_details_outlive_the_library_sync(
    provider: Storytel, cache: _FakeCache, sync_interval: int
) -> None:
    """Cached audiobook details are still valid when the next library sync runs."""
    api = MagicMock()
    api.get_consumable_details = AsyncMock(return_value={"type": "detailedBook"})
    api.parse_media_item = AsyncMock(
        return_value=Audiobook(
            item_id="book-1", provider=PROVIDER_ID, name="Book", provider_mappings=set()
        )
    )
    provider._api = api

    await provider.get_audiobook("book-1")

    assert cache.expiration(CACHE_CATEGORY_AUDIOBOOK, "book-1") > sync_interval


async def test_podcast_episode_details_outlive_the_library_sync(
    provider: Storytel, cache: _FakeCache, sync_interval: int
) -> None:
    """Cached podcast episode details are still valid when the next library sync runs."""
    api = MagicMock()
    api.get_consumable_details = AsyncMock(return_value={"type": "detailedPodcastEpisode"})
    api.parse_media_item = AsyncMock(
        return_value=PodcastEpisode(
            item_id="episode-1",
            provider=PROVIDER_ID,
            name="Episode",
            provider_mappings=set(),
            podcast=Podcast(
                item_id="podcast-1", provider=PROVIDER_ID, name="Podcast", provider_mappings=set()
            ),
            position=1,
            duration=60,
        )
    )
    provider._api = api

    await provider.get_podcast_episode("episode-1")

    assert cache.expiration(CACHE_CATEGORY_PODCAST_EPISODE, "episode-1") > sync_interval


def test_podcast_episode_count_is_fresh_at_every_library_sync(sync_interval: int) -> None:
    """The cached podcast, whose episode count tells the sync about new episodes, expires first."""
    assert sync_interval > CACHE_EXPIRATION_PODCAST


@pytest.mark.usefixtures("cache")
async def test_cached_episode_list_is_reused_until_the_episode_count_changes(
    provider: Storytel,
) -> None:
    """The episode list comes from cache while the count holds, and is fetched again once it changes."""
    podcast = Podcast(
        item_id="podcast-1",
        provider=PROVIDER_ID,
        name="Podcast",
        provider_mappings=set(),
        total_episodes=1,
    )
    api = MagicMock()
    api.languages_query = "en"
    api.get_podcast_episodes = AsyncMock(return_value=[{"id": "episode-1"}])
    provider._api = api
    provider.get_podcast = AsyncMock(return_value=podcast)  # type: ignore[method-assign]
    provider.get_podcast_episode = AsyncMock(return_value=MagicMock())  # type: ignore[method-assign]

    async def list_episodes() -> None:
        assert len([x async for x in provider.get_podcast_episodes("podcast-1")]) == 1

    await list_episodes()
    await list_episodes()
    assert api.get_podcast_episodes.await_count == 1

    podcast.total_episodes = 2
    await list_episodes()
    assert api.get_podcast_episodes.await_count == 2
