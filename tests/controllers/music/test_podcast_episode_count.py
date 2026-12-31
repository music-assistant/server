"""
Tests for keeping a library podcast's episode count up to date.

The count a music service gives replaces the stored one. A podcast linked to more than one
service keeps the highest count, so the number does not flip between services that count
episodes their own way.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from music_assistant_models.media_items import Podcast, ProviderMapping

from music_assistant.controllers.metadata.enrichment import MetadataEnrichmentMixin
from music_assistant.controllers.music.media.base import PodcastSyncDetails
from music_assistant.controllers.music.media.podcasts import PodcastsController
from music_assistant.models.music_provider import MusicProvider

RSS = "podcastfeed--abc"
SPOTIFY = "spotify--def"
OTHER_SPOTIFY_ACCOUNT = "spotify--ghi"
ADDED = datetime(2026, 1, 1, tzinfo=UTC)


def _mapping(instance: str) -> ProviderMapping:
    """Build the mapping of a podcast on the given provider instance."""
    return ProviderMapping(
        item_id=f"{instance}-podcast",
        provider_domain=instance.split("--", maxsplit=1)[0],
        provider_instance=instance,
    )


def _podcast(total_episodes: int | None, *instances: str, provider: str = "library") -> Podcast:
    """Build a podcast from the library or a provider, linked to the given instances."""
    return Podcast(
        item_id="1" if provider == "library" else f"{provider}-podcast",
        provider=provider,
        name="A Podcast",
        total_episodes=total_episodes,
        date_added=ADDED,
        provider_mappings={_mapping(instance) for instance in instances},
    )


@pytest.mark.parametrize(
    ("stored", "provided", "instances", "expected"),
    [
        (40, 100, (RSS,), 100),
        (100, 90, (RSS,), 90),
        (40, None, (RSS,), 40),
        (40, 0, (RSS,), 40),
        (0, 100, (RSS,), 100),
        (261, 255, (RSS, SPOTIFY), 261),
        (255, 261, (RSS, SPOTIFY), 261),
        (261, None, (RSS, SPOTIFY), 261),
        (100, 90, (SPOTIFY, OTHER_SPOTIFY_ACCOUNT), 90),
    ],
    ids=[
        "new episodes published",
        "episodes removed from the feed",
        "service does not know the count",
        "service sends zero",
        "first count",
        "lower count from a second service",
        "higher count from a second service",
        "second service does not know the count",
        "two accounts on one service",
    ],
)
def test_episode_count_to_store(
    stored: int, provided: int | None, instances: tuple[str, ...], expected: int
) -> None:
    """A service's count replaces the stored one; with two services the highest count wins."""
    mappings = [_mapping(instance) for instance in instances]
    assert PodcastsController.episode_count_to_store(stored, provided, mappings) == expected


def _podcasts_controller(stored: Podcast) -> tuple[PodcastsController, AsyncMock]:
    """Build a podcasts controller whose library holds the given podcast."""
    mass = MagicMock()
    mass.music.database = AsyncMock()
    controller: Any = PodcastsController(mass)
    controller.get_library_item = AsyncMock(return_value=stored)
    controller.set_external_ids = AsyncMock()
    controller.set_provider_mappings = AsyncMock()
    return controller, mass.music.database.update


@pytest.mark.parametrize(
    ("stored", "update", "expected"),
    [
        (_podcast(40, RSS), _podcast(100, RSS, provider=RSS), 100),
        (_podcast(40, RSS), _podcast(None, RSS, provider=RSS), 40),
        (_podcast(261, RSS, SPOTIFY), _podcast(255, RSS, provider=RSS), 261),
        (_podcast(261, RSS), _podcast(255, SPOTIFY, provider=SPOTIFY), 261),
    ],
    ids=["one service", "count unknown", "two services", "second service linked by this save"],
)
async def test_saving_a_podcast_stores_the_count_to_keep(
    stored: Podcast, update: Podcast, expected: int
) -> None:
    """Saving a podcast stores the service's count, or the highest for two services."""
    controller, database_update = _podcasts_controller(stored)

    await controller._update_library_item(1, update)

    assert database_update.await_args is not None
    assert database_update.await_args.args[2]["total_episodes"] == expected


def _syncing_provider(
    listed: Podcast, sync_details: PodcastSyncDetails
) -> tuple[MusicProvider, AsyncMock]:
    """Build a provider listing one podcast the library already holds, and its save mock."""
    provider: Any = MusicProvider.__new__(MusicProvider)
    provider.logger = MagicMock()
    mass = MagicMock()
    provider.mass = mass

    async def _list() -> AsyncGenerator[Podcast]:
        yield listed

    no_episodes: list[Any] = []

    async def _no_episodes(*_args: object) -> AsyncGenerator[Any]:
        for episode in no_episodes:
            yield episode

    @asynccontextmanager
    async def _commit() -> AsyncGenerator[None]:
        yield

    provider.get_library_podcasts = _list
    provider._update_sync_task_item_status = Mock()
    provider._note_listed_sync_item = Mock()
    provider._sync_item_genres = AsyncMock()
    provider._handle_sync_item_failure = Mock()
    provider._check_provider_mappings = Mock(return_value=True)
    mass.music.database.deferred_commit = _commit
    mass.cache.delete = AsyncMock()
    podcasts = mass.music.podcasts
    podcasts.get_library_item_sync_details = AsyncMock(return_value=sync_details)
    podcasts.episode_count_to_store = PodcastsController.episode_count_to_store
    podcasts.update_item_in_library = AsyncMock(return_value=MagicMock(item_id="1"))
    podcasts.iter_episodes = _no_episodes
    mass.music.favorites.record_from_provider = AsyncMock()
    return provider, podcasts.update_item_in_library


def _sync_details(total_episodes: int, *instances: str) -> PodcastSyncDetails:
    """Build the library's snapshot of a podcast linked to the given provider instances."""
    return PodcastSyncDetails(
        item_id=1,
        date_added=ADDED,
        images=[],
        rating=None,
        provider_mappings={_mapping(instance) for instance in instances},
        genres=set(),
        total_episodes=total_episodes,
    )


@pytest.mark.parametrize(
    ("stored", "listed", "updated"),
    [
        (_sync_details(40, RSS), _podcast(100, RSS, provider=RSS), True),
        (_sync_details(100, RSS), _podcast(100, RSS, provider=RSS), False),
        (_sync_details(40, RSS), _podcast(None, RSS, provider=RSS), False),
        (_sync_details(261, RSS, SPOTIFY), _podcast(255, RSS, provider=RSS), False),
        (_sync_details(255, RSS, SPOTIFY), _podcast(261, RSS, provider=RSS), True),
        (
            _sync_details(100, SPOTIFY, OTHER_SPOTIFY_ACCOUNT),
            _podcast(90, SPOTIFY, provider=SPOTIFY),
            True,
        ),
    ],
    ids=[
        "new episodes published",
        "count unchanged",
        "count unknown",
        "lower count from a second service",
        "higher count from a second service",
        "episodes removed on one service with two accounts",
    ],
)
async def test_library_sync_saves_a_changed_episode_count(
    stored: PodcastSyncDetails, listed: Podcast, updated: bool
) -> None:
    """The library sync saves a podcast whose episode count changes the stored one."""
    provider, update_item_in_library = _syncing_provider(listed, stored)

    await provider._sync_library_podcasts()

    assert update_item_in_library.await_count == int(updated)


def _refreshing(counts: dict[str, int]) -> tuple[MetadataEnrichmentMixin, AsyncMock]:
    """Build a metadata refresh whose services give the counts by podcast id, and its save mock."""
    enrichment = MetadataEnrichmentMixin()
    enrichment.logger = MagicMock()
    enrichment.mass = MagicMock()
    podcasts = enrichment.mass.music.podcasts
    podcasts.get_provider_item = AsyncMock(
        side_effect=lambda item_id, instance: _podcast(counts[item_id], instance, provider=instance)
    )
    update_item_in_library = AsyncMock()
    podcasts.update_item_in_library = update_item_in_library
    enrichment.mass.get_provider = MagicMock(
        side_effect=lambda instance, **_kwargs: Mock(
            domain=instance.split("--", maxsplit=1)[0],
            instance_id=instance,
            is_streaming_provider=False,
        )
    )
    return enrichment, update_item_in_library


@pytest.mark.parametrize(
    ("stored", "counts", "expected"),
    [
        (_podcast(40, RSS, SPOTIFY), {f"{RSS}-podcast": 255, f"{SPOTIFY}-podcast": 261}, 261),
        (_podcast(300, RSS), {f"{RSS}-podcast": 255}, 300),
    ],
    ids=["highest of the linked services", "lower count from cached details"],
)
async def test_metadata_refresh_raises_the_count_only(
    stored: Podcast, counts: dict[str, int], expected: int
) -> None:
    """A refresh hands the highest count its services give to the save, and never lowers it."""
    enrichment, update_item_in_library = _refreshing(counts)

    await enrichment._update_podcast_metadata(stored, force_refresh=True)

    assert update_item_in_library.await_args is not None
    assert update_item_in_library.await_args.args[1].total_episodes == expected
