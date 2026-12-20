"""
Tests for the position a queue shows in a track that repeats itself, after a play from a position.

The repeat that follows loads the track again from its start while the play from the position
still runs: both plays share the track's stream details.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from music_assistant_models.enums import MediaType, PlaybackState, RepeatMode
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import PlayerMedia
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.playback_tracker import SEEK_ARRIVAL_TIMEOUT
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.models.player import Player
from tests.common import bare_queue_controller

QUEUE_ID = "q1"
ITEM_ID = "item1"
SESSION_ID = "s1"
BASE_URL = "http://ma.local:8097"
DURATION = 120


def _controller(start: float = 60) -> tuple[PlayerQueuesController, PlayerQueue, QueueItem]:
    """
    Build a bare controller whose queue repeats one track, played from a position.

    :param start: The position the play of the track started at.
    :return: The controller, its queue and the track.
    """
    ctrl = bare_queue_controller()
    ctrl.mass = MagicMock()
    ctrl.logger = MagicMock()
    ctrl.mass.streams.base_url = BASE_URL

    async def _stream_details(
        queue_item: QueueItem, seek_position: int, **_kwargs: Any
    ) -> StreamDetails:
        assert queue_item.streamdetails is not None
        queue_item.streamdetails.seek_position = seek_position
        return queue_item.streamdetails

    ctrl.mass.streams.audio.get_stream_details = AsyncMock(side_effect=_stream_details)
    item = QueueItem(queue_id=QUEUE_ID, queue_item_id=ITEM_ID, name="Track", duration=DURATION)
    item.streamdetails = StreamDetails(
        provider="local--1",
        item_id="track",
        audio_format=AudioFormat(),
        media_type=MediaType.TRACK,
        duration=DURATION,
        seek_position=start,
    )
    queue = PlayerQueue(
        queue_id=QUEUE_ID,
        active=True,
        display_name="Q1",
        available=True,
        items=1,
        state=PlaybackState.PLAYING,
        current_index=0,
        current_item=item,
        repeat_mode=RepeatMode.ONE,
    )
    ctrl._queue_data = {QUEUE_ID: PlayerQueueData(queue=queue, items=[item], session_id=SESSION_ID)}
    return ctrl, queue, item


def _report(ctrl: PlayerQueuesController, queue: PlayerQueue, elapsed: float) -> float:
    """
    Let the player report the time it played the track for, and return the position shown.

    :param ctrl: The controller.
    :param queue: The queue of the player.
    :param elapsed: The time the player reports, counted from the start of its play.
    """
    uri = f"{BASE_URL}/single/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/player1.flac"
    protocol = SimpleNamespace(current_media=PlayerMedia(uri=uri))
    player = SimpleNamespace(
        resolve_output_protocol=lambda: protocol, corrected_elapsed_time=elapsed, fake_paused=False
    )
    assert ctrl._update_current_index_from_player(queue, cast("Player", player))
    return queue.elapsed_time


async def test_a_play_from_a_position_keeps_its_position_when_its_repeat_loads() -> None:
    """The repeat that loads from the start does not move the position of the play that runs."""
    ctrl, queue, item = _controller(start=60)
    assert _report(ctrl, queue, 5) == 65

    await ctrl._load_item(item)

    assert _report(ctrl, queue, 10) == 70
    assert item.streamdetails is not None
    assert item.streamdetails.seek_position == 0


async def test_the_position_follows_the_repeat_once_the_player_starts_it() -> None:
    """The player counts the repeat from 0 again: from then on it shows the repeat's position."""
    ctrl, queue, item = _controller(start=60)
    await ctrl._load_item(item)

    assert _report(ctrl, queue, 58) == 118
    assert _report(ctrl, queue, 1) == 1
    assert _report(ctrl, queue, 5) == 5


async def test_the_repeat_that_loads_after_the_last_report_of_the_play_follows_its_start() -> None:
    """The play got to its last seconds before the repeat loaded: the next report is the repeat."""
    ctrl, queue, item = _controller(start=60)
    assert _report(ctrl, queue, 58) == 118

    await ctrl._load_item(item)

    assert _report(ctrl, queue, 1) == 1


async def test_a_report_from_before_a_seek_back_in_the_play_is_no_start_of_the_repeat() -> None:
    """A report the player sent from its last seconds while the seek back ran counts for nothing."""
    ctrl, queue, item = _controller(start=60)
    ctrl._repin_sleep_timer = Mock()  # type: ignore[method-assign]
    protocol = MagicMock(seek=AsyncMock(side_effect=lambda _position: _report(ctrl, queue, 58)))
    await ctrl._load_item(item)
    assert _report(ctrl, queue, 58) == 118

    await ctrl._seek_in_file(queue, protocol, 70)

    assert _report(ctrl, queue, 10) == 70


async def test_a_seek_back_in_the_play_is_no_start_of_the_repeat() -> None:
    """A seek within the file of the play from 60 s keeps its start, also from its last seconds."""
    ctrl, queue, item = _controller(start=60)
    ctrl._repin_sleep_timer = Mock()  # type: ignore[method-assign]
    protocol = MagicMock(seek=AsyncMock())
    await ctrl._load_item(item)
    assert _report(ctrl, queue, 58) == 118

    await ctrl._seek_in_file(queue, protocol, 70)

    protocol.seek.assert_awaited_once_with(10)
    assert _report(ctrl, queue, 10) == 70


async def test_a_report_from_before_a_seek_to_the_last_seconds_is_no_start_of_the_repeat() -> None:
    """The player reports 10 s in while it seeks to 55 s: the play from 60 s runs on."""
    ctrl, queue, item = _controller(start=60)
    ctrl._repin_sleep_timer = Mock()  # type: ignore[method-assign]
    shown_while_seeking: list[float] = []
    protocol = MagicMock(
        seek=AsyncMock(side_effect=lambda _p: shown_while_seeking.append(_report(ctrl, queue, 10)))
    )
    await ctrl._load_item(item)
    assert _report(ctrl, queue, 10) == 70

    await ctrl._seek_in_file(queue, protocol, 115)

    protocol.seek.assert_awaited_once_with(55)
    assert shown_while_seeking == [70]
    assert _report(ctrl, queue, 55) == 115
    assert _report(ctrl, queue, 57) == 117


async def test_a_report_from_before_a_seek_back_that_follows_it_is_no_start_of_the_repeat() -> None:
    """The last report from the end of the play comes in once the seek back to 70 s returned."""
    ctrl, queue, item = _controller(start=60)
    ctrl._repin_sleep_timer = Mock()  # type: ignore[method-assign]
    protocol = MagicMock(seek=AsyncMock())
    await ctrl._load_item(item)
    assert _report(ctrl, queue, 50) == 110

    await ctrl._seek_in_file(queue, protocol, 70)

    assert _report(ctrl, queue, 58) == 118
    assert _report(ctrl, queue, 10) == 70
    assert _report(ctrl, queue, 12) == 72


async def test_a_seek_into_the_last_seconds_of_the_play_still_sees_its_repeat_start() -> None:
    """The player never reports the position it went to: it plays on into the repeat."""
    ctrl, queue, item = _controller(start=60)
    ctrl._repin_sleep_timer = Mock()  # type: ignore[method-assign]
    protocol = MagicMock(seek=AsyncMock())
    await ctrl._load_item(item)
    assert _report(ctrl, queue, 50) == 110

    await ctrl._seek_in_file(queue, protocol, 119)

    with patch.object(time, "monotonic", return_value=time.monotonic() + SEEK_ARRIVAL_TIMEOUT + 1):
        assert _report(ctrl, queue, 1) == 1
    assert _report(ctrl, queue, 3) == 3


async def test_a_play_reported_past_the_end_of_the_track_shows_the_repeat() -> None:
    """A play from a position can not run past the end of the track: the repeat plays."""
    ctrl, queue, item = _controller(start=60)
    await ctrl._load_item(item)
    assert _report(ctrl, queue, 10) == 70

    assert _report(ctrl, queue, 65) == 65


async def test_a_new_playback_lets_go_of_the_start_of_the_play_before() -> None:
    """A seek or resume starts another session, from the position it loads."""
    ctrl, _queue, item = _controller(start=60)
    await ctrl._load_item(item)
    assert item.streamdetails is not None

    ctrl._queue_data[QUEUE_ID].session_id = "s2"
    item.streamdetails.seek_position = 20

    assert ctrl.current_play_start(QUEUE_ID) == 20


async def test_a_fade_into_the_repeat_keeps_the_start_of_the_play_that_runs() -> None:
    """A fade moves the start to the next play before its repeat loads: the play from 0 runs on."""
    ctrl, queue, item = _controller(start=0)
    assert item.streamdetails is not None
    # the stream of the next play starts with the fade, and is reported from its end on
    ctrl.keep_play_start(item, 8)
    item.streamdetails.seek_position = 8

    await ctrl._load_item(item)

    assert _report(ctrl, queue, 50) == 50
