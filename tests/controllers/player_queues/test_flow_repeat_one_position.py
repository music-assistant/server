"""A flow stream that repeats one track tracks the position of each pass on its own."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import PlaybackState, PlayerType, RepeatMode
from music_assistant_models.media_items import ProviderMapping, Track
from music_assistant_models.player_queue import PlayerQueue, PlayLogEntry
from music_assistant_models.queue_item import QueueItem

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData
from tests.common import bare_queue_controller

QUEUE_ID = "player-1"
DURATION = 240


def _controller() -> PlayerQueuesController:
    """Return a flow-mode queue repeating its only track, with the second pass streamed."""
    item = QueueItem(
        queue_id=QUEUE_ID,
        queue_item_id="a",
        name="a",
        duration=DURATION,
        media_item=Track(
            item_id="a",
            provider="test",
            name="a",
            duration=DURATION,
            provider_mappings={
                ProviderMapping(item_id="a", provider_domain="test", provider_instance="test")
            },
        ),
    )
    ctrl = bare_queue_controller()
    ctrl.logger = MagicMock()
    ctrl.mass = MagicMock()
    ctrl.mass.streams.is_smart_fades_active.return_value = False
    ctrl.signal_update = MagicMock()  # type: ignore[method-assign]
    ctrl._refresh_crossfade_available = MagicMock()  # type: ignore[method-assign]
    ctrl._start_pause_watch = MagicMock()  # type: ignore[method-assign]
    queue = PlayerQueue(
        queue_id=QUEUE_ID,
        active=True,
        display_name="P",
        available=True,
        items=1,
        flow_mode=True,
        repeat_mode=RepeatMode.ONE,
        current_index=0,
        current_item=item,
    )
    queue_data = PlayerQueueData(queue=queue, items=[item])
    queue_data.session_id = queue_data.started_session_id = "session"
    queue_data.flow_mode_stream_log = [
        PlayLogEntry("a", seconds_streamed=DURATION, seek_position=0),
        PlayLogEntry("a", seek_position=0),
    ]
    ctrl._queue_data = {QUEUE_ID: queue_data}
    ctrl.mark_item_served(QUEUE_ID, "a")
    return ctrl


def _report(ctrl: PlayerQueuesController, state: PlaybackState, stream_elapsed: float) -> None:
    """Feed a player update with its position in the flow stream."""
    player = SimpleNamespace(
        player_id=QUEUE_ID,
        type=PlayerType.PLAYER,
        extra_data={},
        resolve_output_protocol=lambda: SimpleNamespace(paused_position_reliable=False),
        name="P",
        available=True,
        playback_state=state,
        fake_paused=False,
        active_source=QUEUE_ID,
        corrected_elapsed_time=stream_elapsed,
        group_members=[],
    )
    ctrl.on_player_update(cast("Any", player), {})


def _played_reports(ctrl: PlayerQueuesController) -> list[tuple[int, bool]]:
    mark_item_played = cast("MagicMock", ctrl.mass.music.mark_item_played)
    return [
        (call.kwargs["seconds_played"], call.kwargs["fully_played"])
        for call in mark_item_played.call_args_list
    ]


def test_device_pause_in_the_second_pass_keeps_its_own_position() -> None:
    """A pause 30 s into the second pass reports and resumes at 30 s, not the first pass's end."""
    ctrl = _controller()
    queue = ctrl._queue_data[QUEUE_ID].queue
    for stream_elapsed in (200, 238):
        _report(ctrl, PlaybackState.PLAYING, stream_elapsed)
    for stream_elapsed in (DURATION + 10, DURATION + 30):
        _report(ctrl, PlaybackState.PLAYING, stream_elapsed)
    assert queue.elapsed_time == pytest.approx(30)

    # paused on the device itself, which reports the start of the stream afterwards
    _report(ctrl, PlaybackState.PAUSED, 0)

    assert _played_reports(ctrl)[-1] == (30, False)
    assert queue.resume_pos == 30
    assert ctrl._last_played_position(queue) == pytest.approx(30)


def test_timing_wobble_within_a_pass_keeps_the_highest_position() -> None:
    """A report slightly behind the last one within the same pass keeps the highest position."""
    ctrl = _controller()
    for stream_elapsed in (DURATION + 10, DURATION + 30, DURATION + 29):
        _report(ctrl, PlaybackState.PLAYING, stream_elapsed)
    prev_state = ctrl._queue_data[QUEUE_ID].prev_state
    assert prev_state is not None
    assert prev_state["last_playing_elapsed_time"] == 30
