"""Test the episode ordering of the Podcast RSS Feed provider."""

import asyncio
from typing import Any
from unittest.mock import Mock

from music_assistant.providers.podcastfeed import SUPPORTED_FEATURES, PodcastMusicprovider


def _episode(guid: str, published: int) -> dict[str, Any]:
    """Return a minimal podcastparser episode dict with a valid enclosure."""
    return {
        "guid": guid,
        "title": f"Episode {guid}",
        "published": published,
        "enclosures": [{"url": f"https://example.com/{guid}.mp3"}],
    }


def _provider(episodes: list[dict[str, Any]]) -> PodcastMusicprovider:
    """Return a provider serving the given episodes, bypassing the feed fetch."""
    mass = Mock()
    manifest = Mock(domain="podcastfeed")
    config = Mock(instance_id="podcastfeed--test", enabled=True)
    config.get_value.side_effect = lambda key, default=None: (
        "INFO" if key == "log_level" else default
    )
    provider = PodcastMusicprovider(mass, manifest, config, SUPPORTED_FEATURES)
    provider.feed_url = "https://example.com/feed.xml"
    provider.podcast_id = "testpodcast"
    provider.parsed_podcast = {"title": "My Show", "episodes": episodes}
    return provider


async def test_episodes_are_yielded_newest_first() -> None:
    """The newest episode comes first, so callers after the latest one take the first."""
    provider = _provider([_episode("b", 200), _episode("c", 300), _episode("a", 100)])
    episodes = [ep async for ep in provider.get_podcast_episodes("testpodcast")]
    assert [ep.item_id for ep in episodes] == ["c", "b", "a"]


async def test_episode_positions_run_oldest_to_newest() -> None:
    """The newest episode still carries the highest position."""
    provider = _provider([_episode("b", 200), _episode("c", 300), _episode("a", 100)])
    episodes = [ep async for ep in provider.get_podcast_episodes("testpodcast")]
    assert {ep.item_id: ep.position for ep in episodes} == {"a": 1, "b": 2, "c": 3}


async def test_episode_listing_yields_to_event_loop() -> None:
    """Other tasks run while a caller collects a long episode listing."""
    provider = _provider([_episode(str(i), i) for i in range(1, 11)])
    ticks = 0

    async def tick() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0)

    ticker = asyncio.create_task(tick())
    await asyncio.sleep(0)
    ticks_seen = [ticks async for _ in provider.get_podcast_episodes("testpodcast")]
    ticker.cancel()
    assert ticks_seen[-1] > ticks_seen[0]
