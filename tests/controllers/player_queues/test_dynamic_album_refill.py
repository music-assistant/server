"""Tests for appending the albums selected by a dynamic source."""

from __future__ import annotations

import asyncio
from typing import cast
from unittest.mock import AsyncMock, MagicMock

from music_assistant_models.media_items import Album, ItemMapping, Playlist, ProviderMapping, Track
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem, QueueItemOrigin

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.media_resolver import ResolvedItem
from music_assistant.controllers.player_queues.state import PlayerQueueData


def _setup() -> tuple[PlayerQueuesController, Playlist, Album]:
    controller = PlayerQueuesController.__new__(PlayerQueuesController)
    controller.mass = MagicMock()
    controller.logger = MagicMock()
    controller._managed_pool = MagicMock()
    controller._managed_pool.fill = AsyncMock(return_value=[])
    controller._media_resolver = MagicMock()
    controller.mass.music.playlists.has_dynamic_album_feed = AsyncMock(return_value=True)
    playlist = Playlist(
        item_id="p",
        provider="test",
        name="Playlist",
        provider_mappings={
            ProviderMapping(item_id="p", provider_domain="test", provider_instance="test")
        },
        is_dynamic=True,
    )
    album = Album(
        item_id="a",
        provider="test",
        name="Album",
        provider_mappings={
            ProviderMapping(item_id="a", provider_domain="test", provider_instance="test")
        },
    )
    queue = PlayerQueue(queue_id="q", display_name="Queue", available=True, active=True, items=0)
    controller._queue_data = {"q": PlayerQueueData(queue=queue, source_items=[playlist])}

    async def load(queue_id: str, items: list[QueueItem], **_kwargs: object) -> None:
        controller._queue_data[queue_id].items.extend(items)

    controller.load = AsyncMock(side_effect=load)  # type: ignore[method-assign]
    return controller, playlist, album


def _tracks(album: Album, count: int) -> list[ResolvedItem]:
    origin = QueueItemOrigin(container=ItemMapping.from_item(album))
    return [
        ResolvedItem(
            Track(
                item_id=str(index),
                provider="test",
                name=f"Track {index}",
                provider_mappings={
                    ProviderMapping(
                        item_id=str(index), provider_domain="test", provider_instance="test"
                    )
                },
            ),
            origin,
        )
        for index in range(count)
    ]


async def test_append_long_album_keeps_order_and_origin() -> None:
    """A long album is appended as a whole, with its original album origin."""
    controller, playlist, album = _setup()
    controller._media_resolver.get_dynamic_album_items = AsyncMock(return_value=_tracks(album, 60))  # type: ignore[method-assign]

    assert await controller._append_dynamic_album("q", playlist) is True

    items = controller._queue_data["q"].items
    assert [item.media_item.item_id for item in items if item.media_item] == [
        str(index) for index in range(60)
    ]
    assert all(
        item.origin and item.origin.container == ItemMapping.from_item(album) for item in items
    )


async def test_dynamic_queue_refill_appends_the_selected_album() -> None:
    """The normal refill path adds the next album without passing it through the track pool."""
    controller, _playlist, album = _setup()
    controller._media_resolver.get_dynamic_album_items = AsyncMock(return_value=_tracks(album, 3))  # type: ignore[method-assign]

    await controller._fill_dynamic_tracks("q")

    assert len(controller._queue_data["q"].items) == 3
    cast("AsyncMock", controller._managed_pool.fill).assert_not_awaited()


async def test_concurrent_refills_append_only_once() -> None:
    """Concurrent refill attempts do not append multiple selected albums."""
    controller, playlist, album = _setup()
    started, release = asyncio.Event(), asyncio.Event()

    async def select(*_args: object, **_kwargs: object) -> list[ResolvedItem]:
        started.set()
        await release.wait()
        return _tracks(album, 2)

    controller._media_resolver.get_dynamic_album_items = AsyncMock(side_effect=select)  # type: ignore[method-assign]
    first = asyncio.create_task(controller._append_dynamic_album("q", playlist))
    await started.wait()
    second = asyncio.create_task(controller._append_dynamic_album("q", playlist))
    await asyncio.sleep(0)
    release.set()

    results = await asyncio.gather(first, second)
    assert results[0] is True
    assert results[1] is False
    assert len(controller._queue_data["q"].items) == 2


async def test_source_change_during_refill_discards_selected_album() -> None:
    """A refill waiting on the provider cannot append to a replaced queue."""
    controller, playlist, album = _setup()
    started, release = asyncio.Event(), asyncio.Event()

    async def select(*_args: object, **_kwargs: object) -> list[ResolvedItem]:
        started.set()
        await release.wait()
        return _tracks(album, 2)

    controller._media_resolver.get_dynamic_album_items = AsyncMock(side_effect=select)  # type: ignore[method-assign]
    refill = asyncio.create_task(controller._append_dynamic_album("q", playlist))
    await started.wait()
    controller._queue_data["q"].source_items = []
    release.set()

    assert await refill is False
    assert controller._queue_data["q"].items == []


async def test_queue_change_during_refill_discards_selected_album() -> None:
    """A late result cannot append to a queue whose contents were replaced."""
    controller, playlist, album = _setup()
    started, release = asyncio.Event(), asyncio.Event()

    async def select(*_args: object, **_kwargs: object) -> list[ResolvedItem]:
        started.set()
        await release.wait()
        return _tracks(album, 2)

    controller._media_resolver.get_dynamic_album_items = AsyncMock(side_effect=select)  # type: ignore[method-assign]
    refill = asyncio.create_task(controller._append_dynamic_album("q", playlist))
    await started.wait()
    controller._queue_data["q"].items.append(
        QueueItem(queue_id="q", queue_item_id="other", name="Other", duration=60)
    )
    release.set()

    assert await refill is False
    assert [item.name for item in controller._queue_data["q"].items] == ["Other"]
