"""Tests for the Storytel request rate limit and cache lifetimes."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientError
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import ProviderUnavailableError
from music_assistant_models.media_items import (
    Audiobook,
    MediaItemChapter,
    Podcast,
    PodcastEpisode,
)

from music_assistant.controllers.cache.constants import BYPASS_CACHE
from music_assistant.models.music_provider import SYNC_RUN_STATE, SyncRunState
from music_assistant.providers.storytel import Storytel
from music_assistant.providers.storytel.constants import (
    CACHE_CATEGORY_AUDIOBOOK,
    CACHE_CATEGORY_PODCAST_EPISODE,
    CACHE_EXPIRATION_PODCAST,
)
from music_assistant.providers.storytel.storytel_helper import StorytelHelper

PROVIDER_ID = "storytel--test"


class _FakeCache:
    """In-memory stand-in for the cache controller, with its checksum and refresh semantics."""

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
        if BYPASS_CACHE.get() or entry is None or (checksum and entry[1] != checksum):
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

    @asynccontextmanager
    async def handle_refresh(self, bypass: bool) -> AsyncGenerator[None]:
        token = BYPASS_CACHE.set(bypass)
        try:
            yield
        finally:
            BYPASS_CACHE.reset(token)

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


def _record_slots(helper: StorytelHelper, events: list[str]) -> None:
    """Let the helper's rate limiter note every slot it hands out, without waiting."""

    @asynccontextmanager
    async def _acquire(*_args: Any, **_kwargs: Any) -> AsyncGenerator[float]:
        events.append("slot")
        yield 0.0

    helper.throttler.acquire = _acquire  # type: ignore[method-assign]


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


async def test_api_request_takes_a_slot_of_the_rate_limit() -> None:
    """Every API request waits for a free slot of the rate limit before it is sent."""
    events: list[str] = []
    response = MagicMock(status=200)
    response.json = AsyncMock(return_value={})

    def _send(*_args: Any, **_kwargs: Any) -> MagicMock:
        events.append("request")
        return _response_cm(response)

    session = MagicMock()
    session.request.side_effect = _send
    helper = _helper(session)
    _record_slots(helper, events)

    await helper.get_consumable_details("book-1")
    await helper.get_consumable_details("book-2")

    assert events == ["slot", "request", "slot", "request"]


async def test_stream_info_request_takes_a_slot_of_the_rate_limit() -> None:
    """The stream info request of a playback start waits for a free slot of the rate limit."""
    events: list[str] = []

    def _send(*_args: Any, **_kwargs: Any) -> MagicMock:
        events.append("request")
        return _response_cm(error=ClientError("down"))

    session = MagicMock()
    session.get.side_effect = _send
    helper = _helper(session)
    _record_slots(helper, events)

    with pytest.raises(Exception, match="Failed to fetch stream details"):
        await helper.get_stream_details("book-1", MediaType.AUDIOBOOK)

    assert events == ["slot", "request"]


async def test_wait_asked_by_storytel_holds_back_the_next_requests() -> None:
    """After an answer that names a time to wait, no request is sent while that time runs."""
    response = MagicMock(status=429, headers={"Retry-After": "120"})
    response.json = AsyncMock(return_value={"message": "slow down"})
    session = MagicMock()
    session.request.side_effect = lambda *_args, **_kwargs: _response_cm(response)
    helper = _helper(session)

    for _ in range(2):
        with pytest.raises(ProviderUnavailableError):
            await helper.get_consumable_details("book-1")

    assert session.request.call_count == 1


@pytest.mark.parametrize(("status", "held_back"), [(429, True), (500, False)])
async def test_only_too_many_requests_without_a_wait_holds_back_the_next_requests(
    status: int, held_back: bool
) -> None:
    """An answer that names no wait holds requests back when it reports too many of them."""
    response = MagicMock(status=status, headers={})
    response.json = AsyncMock(return_value={"message": "failed"})
    session = MagicMock()
    session.request.side_effect = lambda *_args, **_kwargs: _response_cm(response)
    helper = _helper(session)

    with pytest.raises(ProviderUnavailableError):
        await helper.get_consumable_details("book-1")

    assert (helper.throttler.cooldown_remaining > 0) is held_back


def _audiobook_api(chapters: list[MediaItemChapter]) -> MagicMock:
    """Return an API that answers with one audiobook that has the given chapters."""
    audiobook = Audiobook(
        item_id="book-1", provider=PROVIDER_ID, name="Book", provider_mappings=set()
    )
    audiobook.metadata.chapters = chapters
    api = MagicMock()
    api.get_consumable_details = AsyncMock(return_value={"type": "detailedBook"})
    api.parse_media_item = AsyncMock(return_value=audiobook)
    return api


async def test_audiobook_details_outlive_the_library_sync(
    provider: Storytel, cache: _FakeCache, sync_interval: int
) -> None:
    """Cached audiobook details are still valid when the next library sync runs."""
    provider._api = _audiobook_api([MediaItemChapter(position=1, name="One", start=0, end=60)])

    await provider.get_audiobook("book-1")

    assert cache.expiration(CACHE_CATEGORY_AUDIOBOOK, "book-1") > sync_interval


async def test_audiobook_without_chapters_is_read_again_at_the_next_library_sync(
    provider: Storytel, cache: _FakeCache, sync_interval: int
) -> None:
    """An audiobook that came without chapters, as after a failed request, is not kept long."""
    provider._api = _audiobook_api([])

    await provider.get_audiobook("book-1")

    assert cache.expiration(CACHE_CATEGORY_AUDIOBOOK, "book-1") <= sync_interval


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


def _podcast_with_one_episode(provider: Storytel) -> MagicMock:
    """Give the provider an API with one podcast of one episode and return that API."""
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
    api.get_consumable_details = AsyncMock(return_value={"type": "detailedPodcastEpisode"})
    api.parse_media_item = AsyncMock(
        return_value=PodcastEpisode(
            item_id="episode-1",
            provider=PROVIDER_ID,
            name="Episode",
            provider_mappings=set(),
            podcast=podcast,
            position=1,
            duration=60,
        )
    )
    provider._api = api
    provider.get_podcast = AsyncMock(return_value=podcast)  # type: ignore[method-assign]
    return api


async def test_library_sync_refreshes_the_episode_list_but_keeps_the_episode_details(
    provider: Storytel, cache: _FakeCache
) -> None:
    """A library sync that refreshes a podcast reads its episode list again, not each episode."""
    api = _podcast_with_one_episode(provider)
    _ = [x async for x in provider.get_podcast_episodes("podcast-1")]

    token = SYNC_RUN_STATE.set(SyncRunState())
    try:
        async with cache.handle_refresh(True):
            episodes = [x async for x in provider.get_podcast_episodes("podcast-1")]
    finally:
        SYNC_RUN_STATE.reset(token)

    assert [episode.item_id for episode in episodes] == ["episode-1"]
    assert api.get_podcast_episodes.await_count == 2
    assert api.get_consumable_details.await_count == 1


async def test_refresh_by_the_user_reads_the_episode_details_again(
    provider: Storytel, cache: _FakeCache
) -> None:
    """A refresh outside a library sync reads the episode list and each episode again."""
    api = _podcast_with_one_episode(provider)
    _ = [x async for x in provider.get_podcast_episodes("podcast-1")]

    async with cache.handle_refresh(True):
        _ = [x async for x in provider.get_podcast_episodes("podcast-1")]

    assert api.get_podcast_episodes.await_count == 2
    assert api.get_consumable_details.await_count == 2
