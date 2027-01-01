"""Tests for what a forced refresh does with the cached lookups of the Wikipedia provider."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from music_assistant.mass import MusicAssistant
from music_assistant.providers.wikipedia import SUPPORTED_FEATURES, WikipediaMetadataProvider


@pytest.mark.parametrize(
    ("method", "args", "answers", "expected"),
    [
        (
            "_fetch_bio",
            ("en", "Nirvana"),
            [{"query": {"pages": {"1": {"extract": text}}}} for text in ("Old", "New")],
            ("Old", "New"),
        ),
        (
            "_wikidata_sitelinks",
            ("Q1", ("en",)),
            [
                {"entities": {"Q1": {"sitelinks": {"enwiki": {"title": title}}}}}
                for title in ("Old", "New")
            ],
            ({"en": "Old"}, {"en": "New"}),
        ),
    ],
    ids=["biography", "sitelinks"],
)
async def test_forced_refresh_asks_again(
    mass_minimal: MusicAssistant,
    method: str,
    args: tuple[Any, ...],
    answers: list[dict[str, Any]],
    expected: tuple[Any, Any],
) -> None:
    """A forced refresh fetches new data, any other lookup is served from the cache."""
    await mass_minimal.cache._setup_database()
    mass = MagicMock(cache=mass_minimal.cache, create_task=mass_minimal.create_task)
    manifest = MagicMock(domain="wikipedia")
    config = MagicMock(instance_id="wikipedia")
    config.get_value.return_value = "GLOBAL"
    provider = WikipediaMetadataProvider(mass, manifest, config, SUPPORTED_FEATURES)
    get_json = AsyncMock(side_effect=answers)
    provider._get_json = get_json  # type: ignore[method-assign]
    old, new = expected

    async def lookup() -> Any:
        result = await getattr(provider, method)(*args)
        # the result is written to the cache in the background
        await asyncio.gather(*mass_minimal._tracked_tasks.values())
        return result

    assert await lookup() == old
    assert await lookup() == old
    assert get_json.await_count == 1

    async with mass_minimal.cache.handle_refresh(True):
        assert await lookup() == new
    assert await lookup() == new
    assert get_json.await_count == 2
