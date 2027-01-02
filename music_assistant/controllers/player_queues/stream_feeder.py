"""
Stream feeding for the Player Queues controller.

Handles handing the next queue item to the player and preparing its audio: enqueuing the upcoming
item on the player, preloading its stream details and warming the next track's AudioBuffer ahead
of playback. Owns no per-queue state; it is mixed into the controller and reads/mutates the
controller's `PlayerQueueData` records.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from music_assistant_models.enums import (
    MediaType,
    PlaybackState,
)
from music_assistant_models.errors import (
    AudioError,
    MediaNotFoundError,
    QueueEmpty,
    ResourceBusyError,
)

from music_assistant.constants import PlaybackMethod
from music_assistant.controllers.player_queues.base import _PlayerQueuesBase
from music_assistant.controllers.players.constants import PlayerLockPurpose
from music_assistant.controllers.streams.constants import STREAM_SLOT_WAIT_TIMEOUT

if TYPE_CHECKING:
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem


class StreamFeederMixin(_PlayerQueuesBase):
    """Feed the player's stream: enqueue the next item, preload/prepare its audio."""

    def prepare_next_audio_buffer(
        self,
        queue_id: str,
        queue_item_id: str,
        capacity_wait_timeout: float = STREAM_SLOT_WAIT_TIMEOUT,
    ) -> asyncio.Task[None] | None:
        """
        Prepare the AudioBuffer of the item that follows the given item in the queue.

        Call when the stream of the given item nears its end, or when its audio has fully
        arrived, so the next item's audio is ready by the time it is streamed.

        :param queue_id: The queue the item belongs to.
        :param queue_item_id: The item whose audio is being streamed or has fully arrived.
        :param capacity_wait_timeout: Seconds the preparation may wait for a free source
            stream slot before it gives up.
        :return: The preparation of the next item's audio, or None when nothing needs preparing.
        """
        next_item = self.get_next_item(queue_id, queue_item_id)
        if next_item is None or next_item.queue_item_id == queue_item_id:
            return None
        queue_data = self._queue_data[queue_id]
        # check if buffer already exists and is valid
        if (
            next_item.streamdetails
            and next_item.streamdetails.buffer
            and next_item.streamdetails.buffer.is_valid()
        ):
            # reusing audio an earlier session left behind claims it for this one, so its
            # stop releases it and the earlier session's stop no longer can
            next_item.streamdetails.queue_session_id = queue_data.session_id
            return None

        async def _do_prepare() -> None:
            try:
                try:
                    prepared_item = await self.load_next_queue_item(queue_id, queue_item_id)
                except QueueEmpty:
                    return
                # unplayable items are skipped, so the prepared item can be a later one
                queue_data.next_item_id_preparing = prepared_item.queue_item_id
                # the queue can be replaced while the details are fetched: an item that left
                # it no longer plays next, so it is not prepared
                if self.get_item(queue_id, prepared_item.queue_item_id) is None:
                    return
                # nor is anything prepared for a queue whose playback ended meanwhile
                if queue_data.session_id is None:
                    return
                if (streamed_item := self.get_item(queue_id, queue_item_id)) and (
                    holder := self._single_source_slot_holder(streamed_item, prepared_item)
                ):
                    # the streamed item frees that slot only when its source is done, and that
                    # schedules this preparation again, so waiting for it here is pointless
                    self.logger.debug(
                        "Not preparing %s yet: the streamed item holds the only %s source slot",
                        prepared_item.name,
                        holder.name,
                    )
                    return
                self.logger.debug(
                    "Preparing audio buffer for next track %s on queue %s",
                    prepared_item.name,
                    queue_data.queue.display_name,
                )
                await self.mass.streams.audio.get_audio_buffer(
                    prepared_item,
                    reason="prepare_next",
                    capacity_wait_timeout=capacity_wait_timeout,
                    # speculative preparation gives up softly, so it must stay cheap and
                    # harmless: leave the cross-provider search around a stream limit and
                    # taking another queue's slot over to the actual playback start
                    allow_provider_match=False,
                    take_over_slots=False,
                )
            except (AudioError, MediaNotFoundError) as err:
                self.logger.debug("Failed to prepare next audio buffer: %s", err)

        # a call for the same item joins the preparation that is already running,
        # one for another item replaces it
        target_changed = queue_data.next_item_id_preparing != next_item.queue_item_id
        queue_data.next_item_id_preparing = next_item.queue_item_id
        task_id = f"prepare_next_audio_buffer_{queue_id}"
        return self.mass.create_task(
            _do_prepare(),
            task_id=task_id,
            task_name=task_id,
            abort_existing=target_changed,
        )

    def track_fully_buffered(self, queue_id: str, item_id: str) -> None:
        """
        Call when the source of a queue item has delivered all of its audio.

        :param queue_id: The queue the item belongs to.
        :param item_id: The queue item whose audio has fully arrived.
        """
        queue_data = self._queue_data.get(queue_id)
        item = self.get_item(queue_id, item_id)
        if queue_data is None or item is None or (streamdetails := item.streamdetails) is None:
            return
        # a source that fills ahead of playback is done long before its item ends; its
        # successor is prepared when the stream of the item nears its end
        if not streamdetails.is_realtime or streamdetails.media_type != MediaType.TRACK:
            return
        # only the item the player is fetching may chain into preparing its successor,
        # so the fills cannot run ahead of the player on their own
        if queue_data.last_served_item_id != item_id:
            return
        self.prepare_next_audio_buffer(queue_id, item_id)

    def update_next_item_on_player(self, queue_id: str, force: bool = False) -> None:
        """
        Hand the player the track that now follows the one it is playing.

        Does nothing when the player already holds that track, so a queue change that leaves the
        upcoming track alone costs nothing.

        :param queue_id: The queue whose player should be updated.
        :param force: Hand it over even when the player already holds it, for a change that
            alters how the same track is streamed rather than which track it is.
        """
        queue_data = self._queue_data[queue_id]
        queue = queue_data.queue
        if queue.state != PlaybackState.PLAYING or queue.current_index is None:
            return
        if queue.index_in_buffer is None or queue_data.transitioning:
            # no settled position to follow: a replace clears the buffered index while it swaps
            # the items, and a starting track moves the two indexes one after the other
            return
        next_item = self.get_next_item(queue_id, queue.current_index)
        if next_item is None:
            return
        if not force and next_item.queue_item_id == queue_data.next_item_id_enqueued:
            return
        self._enqueue_next_item(queue_id, next_item)

    def _enqueue_next_item(self, queue_id: str, next_item: QueueItem | None) -> None:
        """Enqueue the next item on the player."""
        if not next_item:
            # no next item, nothing to do...
            return

        queue_data = self._queue_data[queue_id]
        queue = queue_data.queue
        session_id = queue_data.session_id
        if not self._hands_over_next_item(queue):
            return

        async def _hand_over_to_player(next_item: QueueItem) -> None:
            player = self.mass.players.get_player(self.player_id_for(queue_id))
            hands_over = self._hands_over_next_item(queue)
            if (
                player is None
                or player.playback_state != PlaybackState.PLAYING
                or player.active_source not in (queue.queue_id, None)
                or queue_data.session_id != session_id
                or not hands_over
            ):
                # nothing re-attempts this handover, so a skip here means the player runs out
                # of audio when the current track ends - leave a trace of why it was skipped
                self.logger.debug(
                    "Not enqueuing next track %s on queue %s "
                    "(state: %s, source: %s, same session: %s, takes a next track: %s)",
                    next_item.name,
                    queue.display_name,
                    player.playback_state if player else "player unavailable",
                    player.active_source if player else None,
                    queue_data.session_id == session_id,
                    hands_over,
                )
                return

            current_item = queue.current_item
            if current_item is None:
                return
            current_next = self.get_next_item(queue_id, current_item.queue_item_id)
            if current_next is None:
                self.logger.debug(
                    "Not enqueuing next track %s on queue %s: no playable track follows %s",
                    next_item.name,
                    queue.display_name,
                    current_item.name,
                )
                return
            if current_next.queue_item_id != next_item.queue_item_id:
                # this handover can have replaced the scheduled one of the item that follows now
                self.update_next_item_on_player(queue_id)
                return
            if (
                next_item.queue_item_id == current_item.queue_item_id
                and next_item.streamdetails is not None
                and next_item.streamdetails.seek_position
            ):
                # a repeat plays the item over from the start, not from where this pass started
                await self._load_item(next_item)

            await self.mass.players.enqueue_next_media(
                player_id=self.player_id_for(queue_id),
                media=await self.player_media_from_queue_item(next_item),
            )
            if queue_data.next_item_id_enqueued != next_item.queue_item_id:
                queue_data.next_item_id_enqueued = next_item.queue_item_id
                self.logger.debug(
                    "Enqueued next track %s on queue %s",
                    next_item.name,
                    queue.display_name,
                )
            # a queue edit made during the call compared the queue against the track the player
            # held before this one, so it can have left this track in place of the real next one
            self.update_next_item_on_player(queue_id)

        async def _enqueue_next_item_on_player(next_item: QueueItem) -> None:
            # Player state updates can lag behind queue loading, so wait before validating.
            async with self.mass.players.wait_for_player_update(
                self.player_id_for(queue_id),
                attribute_name="playback_state",
                attribute_value=PlaybackState.PLAYING,
            ):
                pass

            # the checks must see the queue as a play action that holds the lock leaves it,
            # so they only run once this holds the lock too. A handover that cannot get it
            # in time is dropped: a changed queue schedules a fresh one, replacing this one.
            try:
                async with self.mass.players.get_player_lock(
                    self.player_id_for(queue_id), PlayerLockPurpose.PLAYBACK
                ):
                    await _hand_over_to_player(next_item)
            except ResourceBusyError:
                self.logger.debug(
                    "Not enqueuing next track %s on queue %s: the player is still busy",
                    next_item.name,
                    queue.display_name,
                )

        task_id = f"enqueue_next_item_{queue_id}"
        self.mass.call_later(1, _enqueue_next_item_on_player, next_item, task_id=task_id)

    def _preload_next_item(self, queue_id: str, item_id_in_buffer: str) -> None:
        """
        Preload the streamdetails for the next item in the queue/buffer.

        This basically ensures the item is playable and fetches the stream details.
        If an error occurs, the item will be skipped and the next item will be loaded.
        """
        queue = self._queue_data[queue_id].queue

        async def _preload_streamdetails(item_id_in_buffer: str) -> None:
            try:
                # wait for the item that was loaded in the buffer is the actually playing item
                # this prevents a race condition when we preload the next item too soon
                # while the player is actually preloading the previously enqueued item.
                current_item = queue.current_item
                if current_item is None:
                    return  # guard
                retries = max(120, int(current_item.duration or 0) + 10)
                for _ in range(retries):
                    # the queue can drain to empty while we sleep (e.g. all remaining
                    # items skipped as unplayable); stop waiting once it has no current item
                    current_item = queue.current_item
                    if current_item is None:
                        return
                    if current_item.queue_item_id == item_id_in_buffer:
                        break
                    await asyncio.sleep(1)
                if next_item := await self.load_next_queue_item(queue_id, item_id_in_buffer):
                    self.logger.debug(
                        "Preloaded next item %s for queue %s",
                        next_item.name,
                        queue.display_name,
                    )
                    # enqueue the next item on the player
                    self._enqueue_next_item(queue_id, next_item)

            except QueueEmpty:
                return

        if not (current_item := self.get_item(queue_id, item_id_in_buffer)):
            # this should not happen, but guard anyways
            return
        if current_item.media_type == MediaType.RADIO or not current_item.duration:
            # radio items or no duration, nothing to do
            return

        task_id = f"preload_next_item_{queue_id}"
        self.mass.create_task(
            _preload_streamdetails(item_id_in_buffer),
            task_id=task_id,
            task_name=task_id,
            abort_existing=True,
        )

    def _hands_over_next_item(self, queue: PlayerQueue) -> bool:
        """
        Return whether the queue hands its next item to its player ahead of time.

        A flow stream has none to hand over, and a player that plays track by track gets its
        next item from the queue once the current one ended.

        :param queue: The queue.
        """
        if queue.flow_mode:
            return False
        protocol = self.get_playback_protocol(queue.queue_id)
        return protocol is None or protocol.playback_method is not PlaybackMethod.TRACK_BY_TRACK
