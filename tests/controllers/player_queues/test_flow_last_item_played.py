"""The last item of a fully streamed flow counts as played when the player runs past its end."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

from music_assistant_models.enums import PlaybackState, PlayerType
from music_assistant_models.media_items import ProviderMapping, Track
from music_assistant_models.player_queue import PlayerQueue, PlayLogEntry
from music_assistant_models.queue_item import QueueItem

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData
from tests.common import bare_queue_controller

QUEUE_ID = "player-1"
FIRST_DURATION = 25
LAST_DURATION = 60


def _item(item_id: str, duration: int) -> QueueItem:
    """Return a queue item for a library track."""
    return QueueItem(
        queue_id=QUEUE_ID,
        queue_item_id=item_id,
        name=item_id,
        duration=duration,
        media_item=Track(
            item_id=item_id,
            provider="test",
            name=item_id,
            duration=duration,
            provider_mappings={
                ProviderMapping(item_id=item_id, provider_domain="test", provider_instance="test")
            },
        ),
    )


def _controller() -> PlayerQueuesController:
    """Return a flow-mode queue of two items whose flow stream was streamed to its end."""
    items = [_item("a", FIRST_DURATION), _item("b", LAST_DURATION)]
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
        items=2,
        flow_mode=True,
        current_index=0,
        current_item=items[0],
    )
    queue_data = PlayerQueueData(queue=queue, items=items)
    queue_data.session_id = queue_data.started_session_id = "session"
    queue_data.flow_buffer_completed = "session"
    queue_data.flow_mode_stream_log = [
        PlayLogEntry("a", seconds_streamed=FIRST_DURATION, seek_position=0),
        PlayLogEntry("b", seconds_streamed=LAST_DURATION, seek_position=0),
    ]
    ctrl._queue_data = {QUEUE_ID: queue_data}
    ctrl.mark_item_served(QUEUE_ID, "a")
    ctrl.mark_item_served(QUEUE_ID, "b")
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
        offline_by_power_control=False,
    )
    ctrl.on_player_update(cast("Any", player), {})


def test_position_past_the_end_of_the_flow_keeps_the_last_item_played() -> None:
    """A playing report past the end of the streamed flow still counts the last item as played."""
    ctrl = _controller()
    flow_end = FIRST_DURATION + LAST_DURATION
    for stream_elapsed in (1, 10, FIRST_DURATION + 1, FIRST_DURATION + 30, flow_end - 1):
        _report(ctrl, PlaybackState.PLAYING, stream_elapsed)
    # the player's extrapolated position runs past the audio it received before it reports idle
    _report(ctrl, PlaybackState.PLAYING, flow_end + 0.5)
    _report(ctrl, PlaybackState.IDLE, 0)

    mark_item_played = cast("MagicMock", ctrl.mass.music.mark_item_played)
    last_call = mark_item_played.call_args_list[-1]
    assert last_call.args[0].item_id == "b"
    assert last_call.kwargs["fully_played"] is True
    assert last_call.kwargs["is_playing"] is False


def test_position_past_the_end_of_the_flow_stays_at_the_end_of_the_last_item() -> None:
    """A playing report past the end of the streamed flow puts the queue at the last item's end."""
    ctrl = _controller()
    queue = ctrl._queue_data[QUEUE_ID].queue
    flow_end = FIRST_DURATION + LAST_DURATION
    for stream_elapsed in (FIRST_DURATION + 30, flow_end - 1, flow_end + 5):
        _report(ctrl, PlaybackState.PLAYING, stream_elapsed)

    assert queue.current_item is not None
    assert queue.current_item.queue_item_id == "b"
    assert queue.elapsed_time == LAST_DURATION
