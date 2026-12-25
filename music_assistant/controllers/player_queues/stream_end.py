"""
Stream end handling for the Player Queues controller.

The queue's side of what the streams controller reports about a stream that ended or was lost:
resuming a queue that got items added after its flow stream was fully generated, telling a stream
that ended from one its player lost, restarting a queue whose player lost its stream, and moving a
queue past an item that streamed to its end when its player asks for it again. Owns no per-queue
state; it is mixed into the controller and reads/mutates the controller's `PlayerQueueData`
records.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from music_assistant_models.enums import PlaybackState

from music_assistant.constants import ATTR_ANNOUNCEMENT_IN_PROGRESS
from music_assistant.controllers.player_queues.base import _PlayerQueuesBase
from music_assistant.controllers.player_queues.constants import (
    FLOW_PLAYOUT_IDLE_TIMEOUT,
    LOST_FLOW_RESTART_LIMIT,
    LOST_FLOW_RESTART_WINDOW,
    PLAYED_OUT_MARGIN,
)

if TYPE_CHECKING:
    from music_assistant.models.player_protocol import PlayerProtocol


class StreamEndMixin(_PlayerQueuesBase):
    """Handle the end and the loss of a queue's stream, as the streams controller reports them."""

    def queue_buffer_completed(self, queue_id: str, queue_exhausted: bool) -> None:
        """
        Call when the flow stream has finished generating all audio data for a queue.

        At this point all audio data for the queue has been passed to the encoding pipeline.
        The player will go idle once it finishes playing the remaining buffered audio.

        We start a background task that waits for the player to go idle and checks if new
        items have been added to the queue in the meantime, resuming playback if so.

        :param queue_id: The queue ID.
        :param queue_exhausted: Whether the flow ended because the queue ran out of items,
            as opposed to ending early to restart on a format change or a live item.
        """
        queue = self.get(queue_id)
        if not queue:
            return
        self.logger.debug("Queue flow buffer completed for %s", queue.display_name)

        # capture session_id so we can bail out if playback restarts
        queue_data = self._queue_data[queue_id]
        original_session_id = queue_data.session_id
        # record the fully streamed session, so a reopened or lost stream of it is not restarted
        if original_session_id is not None:
            queue_data.flow_buffer_completed = original_session_id
            if queue_exhausted:
                queue_data.flow_queue_exhausted = original_session_id

        async def _resume_on_idle() -> None:
            # wait for the player to finish playing the buffered audio and go idle
            idle_detected = False
            for _ in range(FLOW_PLAYOUT_IDLE_TIMEOUT):
                await asyncio.sleep(1)
                if not queue.active or queue_data.session_id != original_session_id:
                    return
                if queue.state == PlaybackState.IDLE:
                    idle_detected = True
                    break
            if not idle_detected:
                return
            # player went idle, give it a brief moment to settle
            await asyncio.sleep(1)
            if queue.state != PlaybackState.IDLE or queue_data.session_id != original_session_id:
                return
            if (
                player := self.mass.players.get_player(self.player_id_for(queue_id))
            ) and player.offline_by_power_control:
                # it went idle because it was switched off, which is no cue to play on
                return
            # check if new items were added to the queue after the flow stream ended
            if queue.current_index is not None and (
                next_item := self.get_next_item(queue_id, queue.current_index)
            ):
                next_index = self.index_by_id(queue_id, next_item.queue_item_id)
                if next_index is not None:
                    self.logger.info(
                        "Resuming playback after flow stream completed for %s",
                        queue.display_name,
                    )
                    with self.mass.players.without_member_power_on():
                        await self.play_index(queue_id, next_index)

        task_id = f"queue_buffer_completed_{queue_id}"
        self.mass.create_task(_resume_on_idle(), task_id=task_id, task_name=task_id)

    def flow_stream_finished(self, queue_id: str) -> bool:
        """
        Return whether the flow stream for the current playback session is fully generated.

        Lets the streams controller tell a flow stream that ended from one the player lost.

        :param queue_id: The queue ID.
        """
        queue_data = self.queue_data_or_none(queue_id)
        if queue_data is None or queue_data.session_id is None:
            return False
        return queue_data.flow_buffer_completed == queue_data.session_id

    def flow_queue_exhausted(self, queue_id: str, session_id: str) -> bool:
        """
        Return whether the given flow stream session played the queue to its end.

        False while a session is still streaming, and for a flow stream that ended early
        to be restarted (a format change or a live item), where the player is expected to
        pick up the next stream right away.

        :param queue_id: The queue ID.
        :param session_id: The stream session to check.
        """
        queue_data = self.queue_data_or_none(queue_id)
        if queue_data is None or queue_data.session_id != session_id:
            return False
        return queue_data.flow_queue_exhausted == session_id

    def flow_stream_played_out(
        self, queue_id: str, session_id: str, protocol: PlayerProtocol
    ) -> bool:
        """
        Return whether a player is done with the audio of the given flow stream session.

        True once the protocol has played everything the session streamed, and as soon as the
        queue no longer plays that session: a newer session took over, or the queue is no
        longer playing.

        :param queue_id: The queue ID.
        :param session_id: The stream session to check.
        :param protocol: The output protocol the session streams to.
        """
        queue_data = self.queue_data_or_none(queue_id)
        if (
            queue_data is None
            or queue_data.session_id != session_id
            or queue_data.queue.state != PlaybackState.PLAYING
        ):
            return True
        streamed = sum(entry.seconds_streamed or 0 for entry in queue_data.flow_mode_stream_log)
        played = protocol.corrected_elapsed_time or 0
        return played >= streamed - PLAYED_OUT_MARGIN

    def restart_lost_flow_stream(
        self,
        queue_id: str,
        session_id: str,
        only_while_playing: bool = False,
        queue_item_id: str | None = None,
    ) -> bool:
        """
        Restart a queue at the position that plays now, for a stream its player lost.

        The lost stream is a flow stream, or the stream of a radio or live item, which restarts
        live.
        Only the current session restarts, once, and a queue at most LOST_FLOW_RESTART_LIMIT
        times within LOST_FLOW_RESTART_WINDOW seconds. A queue halted by a command, a flow
        stream that was fully generated and a player switched off at its power control do not
        restart.

        :param queue_id: The queue whose stream the player lost.
        :param session_id: The stream session of the lost stream.
        :param only_while_playing: Restart only while the player is available and plays the
            queue, without an announcement: for a stream the player closed without an error.
        :param queue_item_id: Restart only while this item is the current item of the queue:
            for the lost stream of a single item.
        :return: Whether the queue restarts, or already does for this session.
        """
        if not self._lost_flow_stream_restartable(queue_id, session_id, queue_item_id):
            return False
        if only_while_playing and not self._player_plays_queue(queue_id):
            return False
        queue_data = self._queue_data[queue_id]
        if queue_data.flow_restarted_session_id == session_id:
            return True
        now = time.monotonic()
        restart_times = [
            t for t in queue_data.flow_restart_times if now - t < LOST_FLOW_RESTART_WINDOW
        ]
        if len(restart_times) >= LOST_FLOW_RESTART_LIMIT:
            self.logger.warning(
                "Not restarting %s after its player lost the stream: it restarted %s times "
                "in the last %s minutes already",
                queue_data.queue.display_name,
                len(restart_times),
                LOST_FLOW_RESTART_WINDOW // 60,
            )
            return False
        queue_data.flow_restart_times = [*restart_times, now]
        queue_data.flow_restarted_session_id = session_id
        self.logger.info(
            "Restarting %s where it plays now: its player lost the stream",
            queue_data.queue.display_name,
        )
        # a task keeps the context it is created in: the restart is no command that starts a
        # group
        with self.mass.players.without_member_power_on():
            self.mass.create_task(
                self._restart_lost_flow_stream(
                    queue_id,
                    session_id,
                    only_while_playing=only_while_playing,
                    queue_item_id=queue_item_id,
                ),
                task_id=f"restart_lost_flow_stream_{queue_id}_{session_id}",
            )
        return True

    def move_past_ended_item(self, queue_id: str, session_id: str, queue_item_id: str) -> None:
        """
        Play the item after an item that streamed to its end, for a player that asks for it again.

        For a radio item whose source ended: a player that opens its stream again (Sonos does so
        with a stream url) would replay it over and over. Without an item after it, the player
        is stopped and the queue stays on the item. The queue moves on once, and only while
        the session plays the item and no command took the queue over.

        :param queue_id: The queue the item belongs to.
        :param session_id: The playback session the item streamed to its end in.
        :param queue_item_id: The item that streamed to its end.
        """
        # a player asks for the stream again more than once: the requests share one task
        self.mass.create_task(
            self._move_past_ended_item(queue_id, session_id, queue_item_id),
            task_id=f"move_past_ended_item_{queue_id}_{session_id}",
        )

    def _lost_flow_stream_restartable(
        self, queue_id: str, session_id: str, queue_item_id: str | None = None
    ) -> bool:
        """
        Return whether a queue may restart the lost stream of a session.

        :param queue_id: The queue whose stream the player lost.
        :param session_id: The stream session of the lost stream.
        :param queue_item_id: The item of a lost single item stream, which restarts only while
            it is the current item of the queue.
        """
        queue_data = self.queue_data_or_none(queue_id)
        if (
            queue_data is None
            or queue_data.session_id != session_id
            or queue_data.halted_by_command
            or queue_data.flow_buffer_completed == session_id
            # a step (next, previous) or start that did not play yet takes over the queue
            or queue_data.transitioning
        ):
            return False
        if queue_item_id is not None and (
            (current_item := queue_data.queue.current_item) is None
            or current_item.queue_item_id != queue_item_id
        ):
            # the queue moved on from the lost item, for example by a skip at the device
            return False
        if queue_item_id is not None and self.mass.streams.served_to_end(
            queue_id, session_id, queue_item_id
        ):
            # all of its audio went out: its source ended, the stream was not lost
            return False
        player = self.mass.players.get_player(self.player_id_for(queue_id))
        return player is not None and not player.offline_by_power_control

    def _player_plays_queue(self, queue_id: str) -> bool:
        """Return whether the player of a queue is available and plays the queue now."""
        # read from the player: the queue takes over its state with a delay, which misses
        # what a poll of the player just before reported
        player = self.mass.players.get_player(self.player_id_for(queue_id))
        return (
            player is not None
            and player.available
            and player.playback_state == PlaybackState.PLAYING
            # the queue is active until another source takes over the player
            and player.active_source in (queue_id, None)
            and not player.extra_data.get(ATTR_ANNOUNCEMENT_IN_PROGRESS)
        )

    async def _restart_lost_flow_stream(
        self,
        queue_id: str,
        session_id: str,
        only_while_playing: bool = False,
        queue_item_id: str | None = None,
    ) -> None:
        """
        Resume a queue where it plays now, unless a command took it over meanwhile.

        :param queue_id: The queue whose stream the player lost.
        :param session_id: The stream session of the lost stream.
        :param only_while_playing: Resume only while the player still plays the queue.
        :param queue_item_id: Resume only while this item is the current item of the queue.
        """
        async with self.mass.players.get_group_and_player_lock(self.player_id_for(queue_id)):
            # a command that held or waited for the lock (stop, next, play) went first
            if not self._lost_flow_stream_restartable(queue_id, session_id, queue_item_id):
                return
            if only_while_playing and not self._player_plays_queue(queue_id):
                # paused, stopped or taken over at the device while this waited for the lock
                return
            await self.resume(queue_id, fade_in=False)

    async def _move_past_ended_item(
        self, queue_id: str, session_id: str, queue_item_id: str
    ) -> None:
        """
        Play the item after an item that streamed to its end, or stop the player without one.

        :param queue_id: The queue the item belongs to.
        :param session_id: The playback session the item streamed to its end in.
        :param queue_item_id: The item that streamed to its end.
        """
        async with self.mass.players.get_group_and_player_lock(self.player_id_for(queue_id)):
            # a command that held or waited for the lock (stop, next, play) went first, and a
            # move made already started another session
            queue_data = self.queue_data_or_none(queue_id)
            if (
                queue_data is None
                or queue_data.session_id != session_id
                or queue_data.halted_by_command
                # a step (next, previous) or start that did not play yet takes over the queue
                or queue_data.transitioning
                or (item := queue_data.queue.current_item) is None
                or item.queue_item_id != queue_item_id
            ):
                return
            queue = queue_data.queue
            if (next_item := self.get_next_item(queue_id, queue_item_id)) is None or (
                next_index := self.index_by_id(queue_id, next_item.queue_item_id)
            ) is None:
                self.logger.info(
                    "%s played %s to its end, stopping its player", queue.display_name, item.name
                )
                await self._handle_stop(queue_id)
                return
            self.logger.info(
                "%s played %s to its end, starting the next item", queue.display_name, item.name
            )
            with self.mass.players.without_member_power_on():
                await self.play_index(queue_id, next_index)
