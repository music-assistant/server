"""Test the refresh of a podcast of the Podcast RSS Feed provider."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from music_assistant.controllers.cache import BYPASS_CACHE
from music_assistant.helpers.util import collect_cooperatively
from music_assistant.providers.podcastfeed import SUPPORTED_FEATURES, PodcastMusicprovider


def _feed(*guids: str) -> dict[str, Any]:
    """Return a minimal podcastparser feed dict holding the given episodes."""
    return {
        "title": "My Show",
        "episodes": [
            {
                "guid": guid,
                "title": f"Episode {guid}",
                "published": index,
                "enclosures": [{"url": f"https://example.com/{guid}.mp3"}],
            }
            for index, guid in enumerate(guids, start=1)
        ],
    }


def _provider(parsed_podcast: dict[str, Any]) -> PodcastMusicprovider:
    """Return a provider holding the given feed, with a cache that has no entries."""
    mass = Mock()
    mass.cache.get_with_freshness = AsyncMock(return_value=(None, False, False))
    mass.cache.set = AsyncMock()
    mass.create_task.side_effect = lambda coro, **_: asyncio.create_task(coro)
    manifest = Mock(domain="podcastfeed")
    config = Mock(instance_id="podcastfeed--test", enabled=True)
    config.get_value.side_effect = lambda key, default=None: (
        "INFO" if key == "log_level" else default
    )
    provider = PodcastMusicprovider(mass, manifest, config, SUPPORTED_FEATURES)
    provider.feed_url = "https://example.com/feed.xml"
    provider.podcast_id = "testpodcast"
    provider.parsed_podcast = parsed_podcast
    return provider


async def test_refresh_lists_the_new_episode_of_the_feed() -> None:
    """A refresh of the podcast retrieves the feed again."""
    provider = _provider(_feed("a", "b"))
    token = BYPASS_CACHE.set(True)
    try:
        with patch(
            "music_assistant.providers.podcastfeed.refresh_cached_podcast",
            AsyncMock(return_value=_feed("a", "b", "c")),
        ):
            podcast = await provider.get_podcast("testpodcast")
    finally:
        BYPASS_CACHE.reset(token)
    assert podcast.total_episodes == 3
    episodes = await collect_cooperatively(provider.get_podcast_episodes("testpodcast"))
    assert [episode.item_id for episode in episodes] == ["c", "b", "a"]


async def test_lookup_without_refresh_does_not_retrieve_the_feed() -> None:
    """A lookup that is not a refresh serves the feed of the last sync."""
    provider = _provider(_feed("a", "b"))
    with patch(
        "music_assistant.providers.podcastfeed.refresh_cached_podcast", AsyncMock()
    ) as refresh:
        podcast = await provider.get_podcast("testpodcast")
    refresh.assert_not_called()
    assert podcast.total_episodes == 2


async def test_only_a_refresh_of_the_episodes_retrieves_the_feed() -> None:
    """A refresh of the episodes retrieves the feed again, a plain listing does not."""
    provider = _provider(_feed("a", "b"))
    with patch(
        "music_assistant.providers.podcastfeed.refresh_cached_podcast",
        AsyncMock(return_value=_feed("a", "b", "c")),
    ) as refresh:
        listed = await collect_cooperatively(provider.get_podcast_episodes("testpodcast"))
        refresh.assert_not_called()
        token = BYPASS_CACHE.set(True)
        try:
            refreshed = await collect_cooperatively(provider.get_podcast_episodes("testpodcast"))
        finally:
            BYPASS_CACHE.reset(token)
    assert [episode.item_id for episode in listed] == ["b", "a"]
    assert [episode.item_id for episode in refreshed] == ["c", "b", "a"]


async def test_refresh_of_a_feed_behind_a_login_sends_the_login() -> None:
    """A refresh of a podcast whose feed needs a login retrieves the feed with that login."""
    provider = _provider(_feed("a"))
    provider.feed_authorization = "Basic dXNlcjpwYXNz"
    token = BYPASS_CACHE.set(True)
    try:
        with patch(
            "music_assistant.providers.podcastfeed.refresh_cached_podcast",
            AsyncMock(return_value=_feed("a", "b")),
        ) as refresh:
            await provider.get_podcast("testpodcast")
    finally:
        BYPASS_CACHE.reset(token)
    assert refresh.call_args.kwargs["authorization"] == "Basic dXNlcjpwYXNz"
