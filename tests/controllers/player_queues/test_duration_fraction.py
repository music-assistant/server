"""Tests that a duration keeps its fraction of a second on its way through the queue."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock, Mock

import pytest
from music_assistant_models.enums import EventType, MediaType, PlaybackState
from music_assistant_models.media_items import AudioFormat, ProviderMapping, Track
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData
from tests.common import bare_queue_controller

if TYPE_CHECKING:
    from music_assistant_models.playback_progress_report import MediaItemPlaybackProgressReport

QUEUE_ID = "q1"
PROVIDER = "test--1"


def _queue_item(duration: float, seek_position: int = 0) -> QueueItem:
    """Return a queue item made from a track of the given duration, with its stream resolved."""
    queue_item = QueueItem.from_media_item(
        QUEUE_ID,
        Track(
            item_id="track",
            provider=PROVIDER,
            name="Track",
            duration=duration,
            provider_mappings={
                ProviderMapping(item_id="track", provider_domain="test", provider_instance=PROVIDER)
            },
        ),
    )
    queue_item.streamdetails = StreamDetails(
        provider=PROVIDER,
        item_id="track",
        audio_format=AudioFormat(),
        media_type=MediaType.TRACK,
        duration=queue_item.duration,
        seek_position=seek_position,
    )
    return queue_item


def _controller(queue_item: QueueItem) -> PlayerQueuesController:
    """Build a bare controller that holds the queue item, with all beyond the queue stubbed."""
    ctrl = bare_queue_controller()
    ctrl.logger = MagicMock()
    queue = PlayerQueue(
        queue_id=QUEUE_ID, active=True, display_name="Player", available=True, items=1
    )
    ctrl._queue_data = {
        QUEUE_ID: PlayerQueueData(
            queue=queue, items=[queue_item], session_id="s0", started_session_id="s0"
        )
    }
    ctrl.signal_update = Mock()  # type: ignore[method-assign]
    ctrl._preload_next_item = Mock()  # type: ignore[method-assign]
    ctrl.mark_ended = Mock()  # type: ignore[method-assign]
    ctrl.mass = MagicMock()
    ctrl.mass.players.get_player.return_value.extra_data = {}
    # the tasks the tracker starts (end of queue settling, cleanups) are not run
    ctrl.mass.create_task.side_effect = lambda target, *_args, **_kwargs: (
        target.close() if hasattr(target, "close") else None
    )
    return ctrl


def _player_reports(
    ctrl: PlayerQueuesController, state: PlaybackState, item_id: str, elapsed: float
) -> None:
    """Feed a player update naming the item it plays and its position in it."""
    player = SimpleNamespace(
        player_id=QUEUE_ID,
        resolve_output_protocol=lambda: SimpleNamespace(
            current_media=SimpleNamespace(source_id=QUEUE_ID, queue_item_id=item_id, uri=None)
        ),
        name="Player",
        available=True,
        playback_state=state,
        fake_paused=False,
        corrected_elapsed_time=elapsed,
        group_members=[],
    )
    ctrl._update_queue_from_player(player)  # type: ignore[arg-type]


@pytest.mark.parametrize("duration", [275.243, 275])
async def test_duration_of_a_track_reaches_the_player_as_it_is(duration: float) -> None:
    """The player media holds the duration of the track, with its fraction and its type."""
    queue_item = _queue_item(duration)

    media = await _controller(queue_item).player_media_from_queue_item(queue_item)

    assert queue_item.duration == duration
    assert media.duration == duration
    assert type(media.duration) is type(duration)
    assert media.stream_duration is None


@pytest.mark.parametrize(("duration", "remaining"), [(275.243, 155.243), (275, 155)])
async def test_seeked_stream_keeps_the_fraction(duration: float, remaining: float) -> None:
    """After a seek the stream is as long as what is left of the track, fraction included."""
    queue_item = _queue_item(duration, seek_position=120)

    media = await _controller(queue_item).player_media_from_queue_item(queue_item)

    assert media.duration == duration
    assert media.stream_duration == pytest.approx(remaining)
    assert type(media.stream_duration) is type(remaining)


async def test_seek_into_the_last_second_leaves_no_stream_duration() -> None:
    """Less than a second of audio is no stream to describe, as with a duration cut to 275."""
    queue_item = _queue_item(275.243, seek_position=275)

    media = await _controller(queue_item).player_media_from_queue_item(queue_item)

    assert media.duration == 275.243
    assert media.stream_duration is None


@pytest.mark.parametrize("duration", [275.243, 275])
def test_progress_report_holds_the_duration_as_it_is(duration: float) -> None:
    """The report of a played track holds its duration with the fraction and the type."""
    queue_item = _queue_item(duration)
    ctrl = _controller(queue_item)

    ctrl.track_loaded_in_buffer(QUEUE_ID, queue_item.queue_item_id)
    for position in (0, 274):
        _player_reports(ctrl, PlaybackState.PLAYING, queue_item.queue_item_id, position)
    _player_reports(ctrl, PlaybackState.IDLE, queue_item.queue_item_id, 274)

    reports: list[MediaItemPlaybackProgressReport] = [
        call.kwargs["data"]
        for call in cast("Mock", ctrl.mass.signal_event).call_args_list
        if call.args[0] == EventType.MEDIA_ITEM_PLAYED
    ]
    assert reports
    assert reports[-1].fully_played
    assert reports[-1].duration == duration
    assert type(reports[-1].duration) is type(duration)
