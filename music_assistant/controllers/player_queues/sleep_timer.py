"""
Sleep timer handling for the Player Queues controller.

The queue's side of a sleep timer that stops at the end of an item or chapter: setting and dropping
its target, moving the target along with what plays, showing it on the player and stopping the
queue once playback reaches it. Owns no per-queue state; it is mixed into the controller and
reads/mutates the controller's `PlayerQueueData` records.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from music_assistant_models.enums import PlaybackState, RepeatMode, SleepTimerMode
from music_assistant_models.errors import InvalidDataError

from music_assistant.controllers.player_queues.base import _PlayerQueuesBase
from music_assistant.controllers.player_queues.constants import (
    SLEEP_TIMER_NATURAL_END_MARGIN,
    SLEEP_TIMER_STOP_LEAD,
)
from music_assistant.controllers.player_queues.helpers import get_sleep_timer_stop_position
from music_assistant.controllers.player_queues.state import SleepTimerTarget

if TYPE_CHECKING:
    from music_assistant_models.player_queue import PlayerQueue

    from music_assistant.controllers.player_queues.helpers import CompareState


class QueueSleepTimerMixin(_PlayerQueuesBase):
    """Stop a queue at the end of the item or chapter its sleep timer waits for."""

    def set_sleep_timer_target(self, queue_id: str, mode: SleepTimerMode) -> float | None:
        """
        Stop the queue at the end of the item or chapter it plays now.

        Returns the estimated unix (utc) timestamp of the stop, None while paused.

        :param queue_id: The queue to stop.
        :param mode: END_OF_ITEM or END_OF_CHAPTER.
        """
        queue = self.get(queue_id)
        if (
            queue is None
            or not queue.active
            or queue.ended
            or queue.current_item is None
            or queue.state not in (PlaybackState.PLAYING, PlaybackState.PAUSED)
        ):
            msg = f"Sleep timer mode {mode} needs an item playing from the player's queue"
            raise InvalidDataError(msg)
        stop_position = get_sleep_timer_stop_position(
            mode, queue.current_item, self._item_position(queue)
        )
        if stop_position is None:
            msg = f"Sleep timer mode {mode} needs an item with a known duration"
            raise InvalidDataError(msg)
        self._queue_data[queue_id].sleep_timer_target = SleepTimerTarget(
            mode, queue.current_item.queue_item_id, stop_position
        )
        self.release_unneeded_audio(queue_id)
        return self._update_player_sleep_timer(queue)

    def drop_sleep_timer_target(self, queue_id: str) -> None:
        """
        Forget the point a sleep timer stops the queue at, so it advances on its own again.

        :param queue_id: The queue whose sleep timer target to drop.
        """
        if self._forget_sleep_timer_target(queue_id):
            self.update_next_item_on_player(queue_id)

    def _handle_sleep_timer(
        self, queue: PlayerQueue, prev_state: CompareState, new_state: CompareState
    ) -> None:
        """Stop the queue once it reaches the point its sleep timer waits for."""
        queue_id = queue.queue_id
        queue_data = self._queue_data[queue_id]
        if (
            new_state["state"] == PlaybackState.PLAYING
            and prev_state["state"] != PlaybackState.PLAYING
        ):
            # playing again: a stop a sleep timer made before no longer ends the queue
            queue_data.sleep_timer_stopped_target = None
        target = queue_data.sleep_timer_target
        if target is None:
            return
        if not queue.active:
            # another source took the player, there is nothing left to stop
            self._clear_sleep_timer(queue_id)
            return
        if new_state["state"] == PlaybackState.IDLE:
            if prev_state["state"] != PlaybackState.PLAYING or queue_data.halted_by_command:
                # an idle paused player (a pause timeout), or a pause made with a stop on a
                # player that cannot pause, still stops at the target once resumed
                self._update_player_sleep_timer(queue)
                return
            if _reached_sleep_timer_target(prev_state, target) or (
                # audio that ends before its stated duration runs the flow stream out early
                queue.flow_mode
                and queue_data.session_id is not None
                and queue_data.flow_queue_exhausted == queue_data.session_id
            ):
                # the player ran out of audio at the target: the queue feeds nothing past it
                self._stop_for_sleep_timer(queue_id)
            else:
                # the player stopped on its own before the target: a plain stop keeps its place
                self._clear_sleep_timer(queue_id)
            return
        current_item_id = new_state["current_item_id"]
        if current_item_id is None or (
            current_item_id != target.queue_item_id
            and current_item_id == prev_state["current_item_id"]
        ):
            # between items, or a report that lags behind a switch: the next one names the item
            return
        # a player that holds its next item, or the target as its own repeat, moves on from the
        # end of the target on its own
        left_target = prev_state["current_item_id"] == target.queue_item_id
        left_target_end = _reached_sleep_timer_target(prev_state, target)
        if current_item_id != target.queue_item_id:
            # the item handed to the player ahead of time follows the target's real end, which
            # can come well before its stated duration
            if left_target_end or (
                left_target and current_item_id == queue_data.next_item_id_enqueued
            ):
                self._stop_for_sleep_timer(queue_id)
            else:
                # a skip on the device: stop at the end of what plays now
                self._repin_sleep_timer(queue_id)
            return
        # the position jumped back to the start: the player started the target over. A short
        # target also passes the end margin during ordinary playback, which only moves forward
        started_over = (
            left_target_end
            and queue.corrected_elapsed_time < SLEEP_TIMER_NATURAL_END_MARGIN
            and queue.corrected_elapsed_time < prev_state["last_playing_elapsed_time"] - 1
        )
        if new_state["state"] == PlaybackState.PLAYING and (
            queue.corrected_elapsed_time >= target.stop_position or started_over
        ):
            self._stop_for_sleep_timer(queue_id)
            return
        self._update_player_sleep_timer(queue)

    def _sleep_timer_expires_at(self, queue: PlayerQueue) -> float | None:
        """Estimate when the sleep timer stops the queue, None while it does not play."""
        target = self._queue_data[queue.queue_id].sleep_timer_target
        if (
            target is None
            or queue.state != PlaybackState.PLAYING
            or queue.current_item is None
            or queue.current_item.queue_item_id != target.queue_item_id
        ):
            return None
        remaining = (target.stop_position - self._item_position(queue)) / queue.playback_speed
        return time.time() + max(0.0, remaining)

    def _repin_sleep_timer(self, queue_id: str) -> None:
        """Move the point a sleep timer stops at to the end of the item or chapter now playing."""
        queue_data = self._queue_data[queue_id]
        queue = queue_data.queue
        target = queue_data.sleep_timer_target
        if target is None:
            return
        if (
            queue.current_item is None
            or (
                stop_position := get_sleep_timer_stop_position(
                    target.mode, queue.current_item, queue.corrected_elapsed_time
                )
            )
            is None
        ):
            # what plays now has no end to stop at
            self._clear_sleep_timer(queue_id)
            return
        queue_data.sleep_timer_target = SleepTimerTarget(
            target.mode, queue.current_item.queue_item_id, stop_position
        )
        self.release_unneeded_audio(queue_id)
        self._update_player_sleep_timer(queue)

    def _update_player_sleep_timer(self, queue: PlayerQueue) -> float | None:
        """
        Show the queue's sleep timer target on its player and time its stop.

        Returns the estimated unix (utc) timestamp of the stop, None while the target does not play.
        """
        target = self._queue_data[queue.queue_id].sleep_timer_target
        if target is None:
            return None
        mode = target.mode
        item = self.get_item(queue.queue_id, target.queue_item_id)
        if mode == SleepTimerMode.END_OF_CHAPTER and not (
            item and item.media_item and item.media_item.metadata.chapters
        ):
            # an item without chapters stops at its end; the target keeps the chapter mode for
            # the next item it moves to
            mode = SleepTimerMode.END_OF_ITEM
        expires_at = self._sleep_timer_expires_at(queue)
        self.mass.players.update_sleep_timer(queue.queue_id, mode, expires_at)
        data = self._queue_data[queue.queue_id]
        timer = f"sleep_before_advance_{queue.queue_id}"
        self.mass.cancel_timer(timer)
        if (
            expires_at is not None
            and mode == SleepTimerMode.END_OF_ITEM
            and data.next_item_id_enqueued not in (None, target.queue_item_id)
            and self._hands_over_next_item(queue)
        ):
            def stop_if_current() -> None:
                if (
                    self._queue_data.get(queue.queue_id) is data
                    and data.sleep_timer_target is target
                    and data.announcement_position is None
                    and self._sleep_timer_expires_at(queue) is not None
                ):
                    self._stop_for_sleep_timer(queue.queue_id)

            delay = max(0.0, expires_at - time.time() - 0.5)
            self.mass.call_later(delay, stop_if_current, task_id=timer)
        self._schedule_stop_before_next_item(queue, expires_at)
        return expires_at

    def _schedule_stop_before_next_item(self, queue: PlayerQueue, expires_at: float | None) -> None:
        """
        Time a stop just before the sleep timer target ends, on a player that holds its next item.

        :param queue: The queue whose sleep timer target to time.
        :param expires_at: The estimated stop, None while the queue does not play the target.
        """
        queue_data = self._queue_data[queue.queue_id]
        target = queue_data.sleep_timer_target
        task_id = f"sleep_timer_stop_{queue.queue_id}"
        if (
            expires_at is None
            or target is None
            or (item := queue.current_item) is None
            or target.stop_position < (item.duration or 0)
            or queue_data.next_item_id_enqueued is None
            # the player already moved on to the item it was handed, so it holds nothing after
            # it, unless that item repeats itself
            or (
                queue_data.next_item_id_enqueued == item.queue_item_id
                and queue.repeat_mode != RepeatMode.ONE
            )
            or not self._hands_over_next_item(queue)
        ):
            self.mass.cancel_timer(task_id)
            return
        delay = max(0.0, expires_at - time.time() - SLEEP_TIMER_STOP_LEAD)
        self.mass.call_later(delay, self._stop_before_next_item, queue.queue_id, task_id=task_id)

    def _stop_before_next_item(self, queue_id: str) -> None:
        """Stop the queue for its sleep timer if it still plays the target."""
        queue_data = self._queue_data.get(queue_id)
        if (
            queue_data is not None
            # an announcement holds the queue: its first report after the clip times the stop again
            and queue_data.announcement_position is None
            and self._sleep_timer_expires_at(queue_data.queue) is not None
        ):
            self._stop_for_sleep_timer(queue_id)

    def _forget_sleep_timer_target(self, queue_id: str) -> bool:
        """Drop the sleep timer target and give the queue its next item back, False if none."""
        queue_data = self._queue_data.get(queue_id)
        if queue_data is None or queue_data.sleep_timer_target is None:
            return False
        queue_data.sleep_timer_target = None
        self.mass.cancel_timer(f"sleep_timer_stop_{queue_id}")
        queue = queue_data.queue
        if queue.current_index is not None:
            queue.next_item = self.get_next_item(queue_id, queue.current_index)
        return True

    def _clear_sleep_timer(self, queue_id: str) -> None:
        """Clear a sleep timer that stops at a point in the queue, on the queue and its player."""
        if not self._forget_sleep_timer_target(queue_id):
            return
        # the player itself, not its sync leader: the queue's player is the one with the timer
        if (player := self.mass.players.get_player(queue_id)) is not None:
            self.mass.players.reset_sleep_timer(player)

    def _stop_for_sleep_timer(self, queue_id: str) -> None:
        """Stop the queue at the point its sleep timer waited for."""
        # cleared first: with its next item back, the stop reads as a stop and not as the end
        # of the queue, which would settle or resume it
        target = self._queue_data[queue_id].sleep_timer_target
        self._clear_sleep_timer(queue_id)
        # on the last item there is no next item to give back, so the end of queue check
        # must know this stop ends playback
        self._queue_data[queue_id].sleep_timer_stopped_target = target
        # with its next item back, a flow stream that ran out must not resume the queue
        self.mass.cancel_task(f"queue_buffer_completed_{queue_id}")
        self.mass.create_task(self._handle_stop(queue_id))


def _reached_sleep_timer_target(prev_state: CompareState, target: SleepTimerTarget) -> bool:
    """Return whether the queue last played the target's item up to where the timer stops."""
    return (
        prev_state["current_item_id"] == target.queue_item_id
        and prev_state["last_playing_elapsed_time"]
        >= target.stop_position - SLEEP_TIMER_NATURAL_END_MARGIN
    )
