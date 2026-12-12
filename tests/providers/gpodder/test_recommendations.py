"""Tests for the gPodder newest episodes recommendation row."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

from music_assistant_models.errors import ProviderUnavailableError

from music_assistant.providers.gpodder import RECOMMENDATION_ROW_NEWEST_EPISODES, GPodder

from .conftest import episode

FEED_A = "https://example.com/a.xml"
FEED_B = "https://example.com/b.xml"
FEED_DOWN = "https://example.com/down.xml"

FEEDS: dict[str, dict[str, Any]] = {
    FEED_A: {"title": "A", "episodes": [episode(1), episode(4), episode(6)]},
    FEED_B: {"title": "B", "episodes": [episode(2), episode(5), episode(3, published=0)]},
}


async def _cached(feed_url: str) -> dict[str, Any]:
    if feed_url not in FEEDS:
        raise ProviderUnavailableError
    return FEEDS[feed_url]


async def test_row_is_offered(provider: GPodder) -> None:
    """The provider offers a single newest episodes row."""
    rows = await provider.get_recommendations()
    assert [x.item_id for x in rows] == [RECOMMENDATION_ROW_NEWEST_EPISODES]


async def test_newest_first_across_feeds(provider: GPodder) -> None:
    """Episodes of all feeds are merged newest first; undated and unreachable ones are left out."""
    provider.feeds = {FEED_A, FEED_B, FEED_DOWN}
    with (
        patch.object(provider, "_cache_get_podcast", side_effect=_cached),
        patch.object(provider, "_get_unsynced_actions", AsyncMock(return_value={})),
    ):
        items = await provider.get_recommendation_items(RECOMMENDATION_ROW_NEWEST_EPISODES)
    assert [x.name for x in items] == [
        "Episode 6",
        "Episode 5",
        "Episode 4",
        "Episode 2",
        "Episode 1",
    ]


async def test_limit(provider: GPodder) -> None:
    """The row holds at most NEWEST_EPISODES_LIMIT episodes."""
    provider.feeds = {FEED_A}
    many = {"title": "A", "episodes": [episode(n) for n in range(1, 40)]}
    with (
        patch.object(provider, "_cache_get_podcast", AsyncMock(return_value=many)),
        patch.object(provider, "_get_unsynced_actions", AsyncMock(return_value={})),
        patch("music_assistant.providers.gpodder.NEWEST_EPISODES_LIMIT", 5),
    ):
        items = await provider.get_recommendation_items(RECOMMENDATION_ROW_NEWEST_EPISODES)
    assert [x.name for x in items] == [f"Episode {n}" for n in range(39, 34, -1)]


async def test_unknown_row(provider: GPodder) -> None:
    """An unknown row id gives an empty row."""
    assert len(await provider.get_recommendation_items("nope")) == 0
