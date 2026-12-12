"""
Tests that a play of a dynamic source starts without waiting out a music service's rate limit.

An Endless Mix of a track looks up tracks similar to its seed. When the service rate limits that
lookup, the first batch of a play or replace gives up on it at once and playback starts with the
seed alone, while the refill after it, and the batch of an add, wait the rate limit out as usual.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

import pytest
from music_assistant_models.enums import PlaybackState, QueueOption
from music_assistant_models.errors import MediaNotFoundError, MusicAssistantError, RateLimited
from music_assistant_models.player_queue import PlayerQueue

from music_assistant.controllers.music.recency import RecencySnapshot
from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.helpers.throttle_retry import ThrottlerManager, throttle_with_retries

from .test_play_next_on_dynamic_queue import NOW, _controller, _radio, _track

if TYPE_CHECKING:
    from music_assistant_models.media_items import Radio, Track

pytestmark = pytest.mark.usefixtures("virtual_clock")

RETRY_AFTER = 30
SEED = _track("seed", artist="Seed")
SIMILAR = [_track(f"similar{i}", artist=f"Artist{i}") for i in range(10)]


class _MusicService:
    """A music service that rate limits its first similar tracks lookup."""

    def __init__(self) -> None:
        """Initialize."""
        self.throttler = ThrottlerManager(rate_limit=100, period=1, initial_backoff=5)
        self.logger = logging.getLogger("test.music_service")
        self.lookups = 0

    @throttle_with_retries
    async def similar_tracks(self) -> list[Track]:
        """Return the tracks similar to the seed, rate limited on the first lookup."""
        self.lookups += 1
        if self.lookups == 1:
            raise RateLimited("rate limited", backoff_time=RETRY_AFTER)
        return SIMILAR


def _idle_queue(ctrl: PlayerQueuesController) -> PlayerQueue:
    """Set up an idle, empty queue."""
    queue = PlayerQueue(
        queue_id="q1",
        active=True,
        display_name="Q1",
        available=True,
        items=0,
        state=PlaybackState.IDLE,
    )
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue)}
    ctrl.get = Mock(return_value=queue)  # type: ignore[method-assign]
    return queue


def _endless_mix_controller(
    *, seed_needs_lookup: bool = False
) -> tuple[PlayerQueuesController, _MusicService]:
    """
    Build a controller on an idle queue whose dynamic source is an Endless Mix of a track.

    :param seed_needs_lookup: The mix gets nothing at all when the lookup fails, as when the seed
        itself has to be looked up, instead of the seed alone.
    """
    ctrl = _controller(RecencySnapshot(now=NOW))
    ctrl._cleanup_queue_audio_data = AsyncMock()  # type: ignore[method-assign]
    _idle_queue(ctrl)
    service = _MusicService()

    async def _endless_mix(_item: Radio) -> list[Track]:
        # the similar tracks walk stops at a failed lookup and keeps the seed
        try:
            return [SEED, *await service.similar_tracks()]
        except MusicAssistantError:
            if seed_needs_lookup:
                raise
            return [SEED]

    ctrl.get_dynamic_source_tracks = AsyncMock(side_effect=_endless_mix)  # type: ignore[method-assign]
    return ctrl, service


def _ids(ctrl: PlayerQueuesController) -> list[str]:
    """Return the item ids of the tracks in the queue, in play order."""
    return [item.media_item.item_id for item in ctrl._queue_data["q1"].items if item.media_item]


@pytest.mark.parametrize("option", [QueueOption.PLAY, QueueOption.REPLACE])
async def test_a_play_starts_with_the_seed_while_the_similar_tracks_are_rate_limited(
    option: QueueOption,
) -> None:
    """The first batch gives up on the rate limited lookup and playback starts right away."""
    ctrl, service = _endless_mix_controller()
    loop = asyncio.get_running_loop()
    started_at = loop.time()

    await ctrl._handle_play_media("q1", _radio("mix"), option)

    assert loop.time() == started_at
    assert service.lookups == 1
    assert _ids(ctrl) == ["seed"]
    ctrl.play_index.assert_awaited_once_with("q1", 0)  # type: ignore[attr-defined]
    # the other callers stay held back for as long as the service asked
    assert service.throttler.cooldown_remaining == pytest.approx(RETRY_AFTER, abs=1)


async def test_the_refill_after_it_waits_out_the_rate_limit() -> None:
    """The refill that follows the start waits the rate limit out and gets the similar tracks."""
    ctrl, service = _endless_mix_controller()
    await ctrl._handle_play_media("q1", _radio("mix"), QueueOption.PLAY)
    loop = asyncio.get_running_loop()
    refill_at = loop.time()

    await ctrl._fill_dynamic_tracks("q1")

    assert loop.time() - refill_at == pytest.approx(RETRY_AFTER, abs=1)
    assert service.lookups == 2
    ids = _ids(ctrl)
    assert ids[0] == "seed"
    assert set(ids[1:]) <= {track.item_id for track in SIMILAR}
    assert len(ids) > 1


async def test_an_add_waits_out_the_rate_limit() -> None:
    """An add starts no playback, so its batch waits the rate limit out."""
    ctrl, service = _endless_mix_controller()
    loop = asyncio.get_running_loop()
    started_at = loop.time()

    await ctrl._handle_play_media("q1", _radio("mix"), QueueOption.ADD)

    assert loop.time() - started_at >= RETRY_AFTER
    assert service.lookups == 2
    assert len(_ids(ctrl)) > 1
    ctrl.play_index.assert_not_awaited()  # type: ignore[attr-defined]


async def test_a_play_whose_batch_is_rate_limited_away_fails_at_once() -> None:
    """A first batch that the rate limit leaves empty fails the play without waiting."""
    ctrl, service = _endless_mix_controller(seed_needs_lookup=True)
    loop = asyncio.get_running_loop()
    started_at = loop.time()

    with pytest.raises(MediaNotFoundError):
        await ctrl._handle_play_media("q1", _radio("mix"), QueueOption.PLAY)

    assert loop.time() == started_at
    assert service.lookups == 1
    ctrl.play_index.assert_not_awaited()  # type: ignore[attr-defined]
