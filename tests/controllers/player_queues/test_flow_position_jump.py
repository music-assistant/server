"""A flow-mode position jump moves the queue to the track the new position falls in."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import PlaybackState, PlayerType
from music_assistant_models.player_queue import PlayerQueue, PlayLogEntry
from music_assistant_models.queue_item import QueueItem

from music_assistant.constants import ATTR_ANNOUNCEMENT_IN_PROGRESS
from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData
from tests.common import bare_queue_controller

if TYPE_CHECKING:
    from music_assistant.controllers.player_queues.helpers import CompareState

QUEUE_ID = "player-1"
FIRST_TRACK_STREAMED = 200


def _controller() -> PlayerQueuesController:
    """Return a flow-mode queue whose clock estimate has moved on to the second track."""
    items = [
        QueueItem(queue_id=QUEUE_ID, queue_item_id=item_id, name=item_id, duration=240)
        for item_id in ("a", "b", "c")
    ]
    ctrl = bare_queue_controller()
    ctrl.logger = MagicMock()
    ctrl.mass = MagicMock()
    ctrl.mass.streams.is_smart_fades_active.return_value = False
    ctrl.signal_update = MagicMock()  # type: ignore[method-assign]
    ctrl._handle_playback_progress_report = MagicMock()  # type: ignore[method-assign]
    queue = PlayerQueue(
        queue_id=QUEUE_ID,
        active=True,
        display_name="P",
        available=True,
        items=len(items),
        flow_mode=True,
        current_index=1,
        current_item=items[1],
        next_item=items[2],
        elapsed_time=10,
    )
    queue_data = PlayerQueueData(queue=queue, items=items)
    queue_data.flow_mode_stream_log = [
        PlayLogEntry("a", seconds_streamed=FIRST_TRACK_STREAMED),
        PlayLogEntry("b"),
    ]
    queue_data.session_id = "session"
    ctrl._queue_data = {QUEUE_ID: queue_data}
    return ctrl


def _player(
    state: PlaybackState,
    stream_elapsed: float,
    announcing: bool = False,
    reported_pause: bool = False,
    playing_item: str | None = None,
) -> Any:
    return SimpleNamespace(
        player_id=QUEUE_ID,
        type=PlayerType.PLAYER,
        extra_data={ATTR_ANNOUNCEMENT_IN_PROGRESS: True} if announcing else {},
        resolve_output_protocol=lambda: SimpleNamespace(
            paused_position_reliable=reported_pause,
            current_media=(
                SimpleNamespace(source_id=QUEUE_ID, queue_item_id=playing_item, uri=None)
                if playing_item
                else None
            ),
        ),
        name="P",
        available=True,
        playback_state=state,
        fake_paused=False,
        active_source=QUEUE_ID,
        corrected_elapsed_time=stream_elapsed,
        group_members=[],
    )


def test_jump_back_into_the_previous_track_selects_it() -> None:
    """A player found to be still in the first track moves the queue back to that track."""
    ctrl = _controller()
    ctrl.on_player_elapsed_time_corrected(_player(PlaybackState.PLAYING, 150))
    queue = ctrl._queue_data[QUEUE_ID].queue
    assert queue.current_index == 0
    assert queue.current_item is not None
    assert queue.current_item.queue_item_id == "a"
    assert queue.next_item is not None
    assert queue.next_item.queue_item_id == "b"
    assert queue.elapsed_time == pytest.approx(150)


def test_jump_within_the_same_track_keeps_it() -> None:
    """A correction inside the current track only re-bases its elapsed time."""
    ctrl = _controller()
    ctrl.on_player_elapsed_time_corrected(_player(PlaybackState.PLAYING, FIRST_TRACK_STREAMED + 30))
    queue = ctrl._queue_data[QUEUE_ID].queue
    assert queue.current_index == 1
    assert queue.elapsed_time == pytest.approx(30)


def test_jump_into_a_track_takes_its_playback_speed() -> None:
    """A jump into a track played at another speed gives the queue that track's speed."""
    ctrl = _controller()
    ctrl._queue_data[QUEUE_ID].items[0].extra_attributes["playback_speed"] = 1.5
    ctrl.on_player_elapsed_time_corrected(_player(PlaybackState.PLAYING, 150))
    queue = ctrl._queue_data[QUEUE_ID].queue
    assert queue.current_index == 0
    assert queue.playback_speed == 1.5


def test_paused_player_position_does_not_move_the_queue() -> None:
    """A paused player's position stays untrusted: track and elapsed time are kept."""
    ctrl = _controller()
    ctrl.on_player_elapsed_time_corrected(_player(PlaybackState.PAUSED, 150))
    queue = ctrl._queue_data[QUEUE_ID].queue
    assert queue.current_index == 1
    assert queue.elapsed_time == 10


def _played_120_s_into_the_second_track(ctrl: PlayerQueuesController) -> PlayerQueue:
    queue_data = ctrl._queue_data[QUEUE_ID]
    queue_data.prev_state = cast(
        "CompareState", {"current_item_id": "b", "last_playing_elapsed_time": 120}
    )
    queue_data.queue.elapsed_time = 120
    # MA's own pause parks its clock estimate as the resume position.
    queue_data.queue.resume_pos = 120
    return queue_data.queue


def test_backward_correction_moves_the_resume_position_back() -> None:
    """Resuming after a correction to 90 s starts at 90 s, not the estimate of 120 s."""
    ctrl = _controller()
    queue = _played_120_s_into_the_second_track(ctrl)
    ctrl.on_player_elapsed_time_corrected(_player(PlaybackState.PLAYING, FIRST_TRACK_STREAMED + 90))
    assert queue.resume_pos == 90
    queue.resume_pos = 0  # after the parked position is used once
    assert ctrl._last_played_position(queue) == pytest.approx(90)


def test_paused_position_leaves_the_resume_position_alone() -> None:
    """Players that reset their position when paused must not move the resume position."""
    ctrl = _controller()
    queue = _played_120_s_into_the_second_track(ctrl)
    ctrl.on_player_elapsed_time_corrected(_player(PlaybackState.PAUSED, 0))
    assert queue.resume_pos == 120
    prev_state = ctrl._queue_data[QUEUE_ID].prev_state
    assert prev_state is not None
    assert prev_state["last_playing_elapsed_time"] == 120


def test_correction_into_the_previous_track_then_pause_resumes_there() -> None:
    """The paused update after a correction from B at 120 s to A at 90 s keeps A at 90 s."""
    ctrl = _controller()
    queue = ctrl._queue_data[QUEUE_ID].queue
    # Playing, by MA's clock 120 s into the second track.
    ctrl._update_queue_from_player(_player(PlaybackState.PLAYING, FIRST_TRACK_STREAMED + 120))
    # The Echo reports it paused 90 s into the first track: playing at the offset first...
    ctrl.on_player_elapsed_time_corrected(_player(PlaybackState.PLAYING, 90))
    # ...then the paused update the queue runs for it.
    ctrl._update_queue_from_player(_player(PlaybackState.PAUSED, 90))
    assert queue.current_item is not None
    assert queue.current_item.queue_item_id == "a"
    assert ctrl._last_played_position(queue) == pytest.approx(90)
    # The second track's progress is still reported with its own position.
    report = cast("MagicMock", ctrl._handle_playback_progress_report)
    recorded = [call for call in report.call_args_list if call.kwargs.get("record_play", True)]
    prev_state = recorded[-1].args[1]
    assert (prev_state["current_item_id"], prev_state["last_playing_elapsed_time"]) == ("b", 120)


def test_announcement_leaves_the_music_position_alone() -> None:
    """An announcement restarting at 0 s must not move the music's track or resume position."""
    ctrl = _controller()
    queue = _played_120_s_into_the_second_track(ctrl)
    ctrl.on_player_elapsed_time_corrected(_player(PlaybackState.PLAYING, 0, announcing=True))
    assert queue.current_index == 1
    assert queue.elapsed_time == 120
    assert queue.resume_pos == 120
    prev_state = ctrl._queue_data[QUEUE_ID].prev_state
    assert prev_state is not None
    assert prev_state["last_playing_elapsed_time"] == 120


def test_reported_pause_moves_the_queue_and_its_resume_position() -> None:
    """A paused offset the player vouches for counts like a playing one, also across tracks."""
    ctrl = _controller()
    queue = _played_120_s_into_the_second_track(ctrl)
    ctrl.on_player_elapsed_time_corrected(_player(PlaybackState.PAUSED, 90, reported_pause=True))
    ctrl._update_queue_from_player(_player(PlaybackState.PAUSED, 90, reported_pause=True))
    assert queue.current_item is not None
    assert queue.current_item.queue_item_id == "a"
    assert queue.elapsed_time == pytest.approx(90)
    assert queue.resume_pos == 90
    queue.resume_pos = 0
    assert ctrl._last_played_position(queue) == pytest.approx(90)


def _normal_player_queue() -> tuple[PlayerQueuesController, PlayerQueue]:
    """Return a queue that is not in flow mode, 200 s into its second track."""
    ctrl = _controller()
    queue = _played_120_s_into_the_second_track(ctrl)
    queue.flow_mode = False
    queue.elapsed_time = 200
    prev_state = ctrl._queue_data[QUEUE_ID].prev_state
    assert prev_state is not None
    prev_state["last_playing_elapsed_time"] = 200
    return ctrl, queue


def test_next_track_position_keeps_the_outgoing_tracks_progress() -> None:
    """A normal player already at 0 s in the next track must not rewrite this track's progress."""
    ctrl, queue = _normal_player_queue()
    ctrl.on_player_elapsed_time_corrected(_player(PlaybackState.PLAYING, 0, playing_item="c"))
    # this track is still the current one, so it does not show the time of the next one
    assert queue.elapsed_time == 200
    prev_state = ctrl._queue_data[QUEUE_ID].prev_state
    assert prev_state is not None
    assert prev_state["last_playing_elapsed_time"] == 200
    assert queue.resume_pos == 120


def test_seek_back_in_the_current_track_moves_its_resume_position() -> None:
    """A normal player's correction within the queue's current item still counts."""
    ctrl, queue = _normal_player_queue()
    ctrl.on_player_elapsed_time_corrected(_player(PlaybackState.PLAYING, 60, playing_item="b"))
    prev_state = ctrl._queue_data[QUEUE_ID].prev_state
    assert prev_state is not None
    assert prev_state["last_playing_elapsed_time"] == 60
    assert queue.resume_pos == 60
