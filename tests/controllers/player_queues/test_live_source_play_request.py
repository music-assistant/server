"""
Tests for what a play request naming a live audio source does to the queue.

A live source is not queue content: it plays on the player while the queue keeps
its own items, so selecting it is the real operation and a play request naming one
is forwarded there.
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import PlayerType, QueueOption
from music_assistant_models.errors import InvalidCommand, PlayerCommandFailed
from music_assistant_models.media_items import AudioSource, Track
from music_assistant_models.media_items.provider_mapping import ProviderMapping
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.unique_list import UniqueList

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData

QUEUE_ID = "q1"
SOURCE_URI = "spotify_connect--test://audio_source/main"


def _track() -> Track:
    return Track(
        item_id="t1",
        provider="test",
        name="A track the user queued",
        artists=UniqueList(),
        provider_mappings={
            ProviderMapping(item_id="t1", provider_domain="test", provider_instance="test")
        },
    )


def _audio_source() -> AudioSource:
    return AudioSource(
        item_id="main",
        provider="spotify_connect--test",
        name="Spotify Connect",
        provider_mappings={
            ProviderMapping(
                item_id="main",
                provider_domain="spotify_connect",
                provider_instance="spotify_connect--test",
            )
        },
    )


def _controller(*items: QueueItem) -> Any:
    """Build a bare controller holding a queue with the given items."""
    ctrl = PlayerQueuesController.__new__(PlayerQueuesController)
    ctrl.mass = MagicMock()
    ctrl.mass.players.get_player.return_value.offline_by_power_control = False
    ctrl.mass.players.get_player.return_value.type = PlayerType.PLAYER
    ctrl.logger = MagicMock()
    ctrl.mass.players.select_source = AsyncMock()
    queue = PlayerQueue(
        queue_id=QUEUE_ID,
        active=True,
        display_name="Q1",
        available=True,
        items=len(items),
    )
    ctrl._queue_data = {QUEUE_ID: PlayerQueueData(queue=queue, items=list(items))}
    ctrl._check_player_permission = MagicMock()  # type: ignore[method-assign]
    ctrl.get = MagicMock(return_value=queue)  # type: ignore[method-assign]
    ctrl._handle_play_media = AsyncMock()  # type: ignore[method-assign]
    return ctrl


async def test_a_source_uri_is_selected_and_the_queue_is_left_alone() -> None:
    """
    The source is selected on the player and nothing is enqueued.

    That is the whole point of the source living on the player: the queue keeps the
    items the user had, so they are still there to resume once the source is done.
    """
    existing = QueueItem.from_media_item(QUEUE_ID, _track())
    ctrl = _controller(existing)

    await ctrl.play_media(QUEUE_ID, SOURCE_URI, QueueOption.REPLACE)

    ctrl.mass.players.select_source.assert_awaited_once_with(QUEUE_ID, SOURCE_URI)
    ctrl._handle_play_media.assert_not_awaited()
    assert ctrl._queue_data[QUEUE_ID].items == [existing]


async def test_a_source_media_item_is_selected_too() -> None:
    """A play request carrying the media item rather than its uri behaves the same."""
    ctrl = _controller()

    await ctrl.play_media(QUEUE_ID, _audio_source(), QueueOption.PLAY)

    ctrl.mass.players.select_source.assert_awaited_once_with(QUEUE_ID, SOURCE_URI)
    ctrl._handle_play_media.assert_not_awaited()


async def test_a_source_is_not_selected_on_a_player_that_plays_no_audio() -> None:
    """A light is refused, so selecting the source does not take it out of its group."""
    ctrl = _controller()
    ctrl.mass.players.get_player.return_value.type = PlayerType.LIGHT
    ctrl.mass.players.get_player.return_value.name = "Lamp"

    with pytest.raises(PlayerCommandFailed, match="Player Lamp is not capable of playback"):
        await ctrl.play_media(QUEUE_ID, SOURCE_URI, QueueOption.PLAY)

    ctrl.mass.players.select_source.assert_not_awaited()


async def test_ordinary_media_goes_to_the_queue() -> None:
    """Anything that is not a live source is enqueued."""
    ctrl = _controller()

    await ctrl.play_media(QUEUE_ID, _track(), QueueOption.PLAY)

    ctrl.mass.players.select_source.assert_not_awaited()
    ctrl._handle_play_media.assert_awaited_once()


async def test_a_source_named_among_other_media_is_refused() -> None:
    """
    A live source cannot be combined with other media, so the request is refused.

    It is selected on a player rather than queued, so there is nothing to line it up
    behind or alongside. Letting the batch through would put it back in the queue,
    which is the one thing this whole shape exists to stop.
    """
    ctrl = _controller()

    with pytest.raises(InvalidCommand, match="plays on its own"):
        await ctrl.play_media(QUEUE_ID, [SOURCE_URI, "library://track/1"], QueueOption.PLAY)

    ctrl.mass.players.select_source.assert_not_awaited()
    ctrl._handle_play_media.assert_not_awaited()


async def test_a_source_media_item_among_other_media_is_refused_too() -> None:
    """The same holds when the batch carries the media item rather than its uri."""
    ctrl = _controller()

    with pytest.raises(InvalidCommand, match="plays on its own"):
        await ctrl.play_media(QUEUE_ID, [_audio_source(), _track()], QueueOption.PLAY)

    ctrl._handle_play_media.assert_not_awaited()


async def test_two_sources_at_once_are_refused() -> None:
    """A player plays one source at a time, so two in a request is not a choice to make."""
    ctrl = _controller()

    with pytest.raises(InvalidCommand, match="plays on its own") as error:
        await ctrl.play_media(QUEUE_ID, [_audio_source(), _audio_source()], QueueOption.PLAY)

    assert error.value.translation_key == "live_input_plays_alone"
    assert error.value.translation_owner == "core.player_queues"
    ctrl.mass.players.select_source.assert_not_awaited()
