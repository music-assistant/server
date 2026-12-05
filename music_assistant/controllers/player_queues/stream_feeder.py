"""
Stream feeding for the Player Queues controller.

Handles handing the next queue item to the player and preparing its audio: enqueuing the upcoming
item on the player, preloading its stream details, warming the next track's AudioBuffer ahead of
playback, hinting it to a realtime source that can play it on, and releasing the audio of a queue
that stops or is cleared. Owns no per-queue state; it is mixed into the controller and
reads/mutates the controller's `PlayerQueueData` records.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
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

from music_assistant.constants import ATTR_ANNOUNCEMENT_IN_PROGRESS, PlaybackMethod
from music_assistant.controllers.player_queues.base import _PlayerQueuesBase
from music_assistant.controllers.players.constants import PlayerLockPurpose
from music_assistant.controllers.streams.constants import STREAM_SLOT_WAIT_TIMEOUT
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    has_player_access,
    user_auth_context,
)
from music_assistant.helpers.provider_access import (
    playback_sources,
    playback_sources_for,
    source_owner,
)
from music_assistant.models.music_provider import (
    MusicProvider,
    ProviderStreamHeldError,
    ProviderStreamLimitError,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from music_assistant_models.auth import User
    from music_assistant_models.media_items import Album, Playlist, Track
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem

    from music_assistant.controllers.streams.audio_buffer import AudioBuffer


class StreamFeederMixin(_PlayerQueuesBase):
    """Feed the player's stream: enqueue the next item, preload/prepare its audio, clean up."""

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
        # AudioSource items are realtime/live and bypass the AudioBuffer
        if next_item.media_type == MediaType.AUDIO_SOURCE:
            return None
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
                # it no longer plays next, so it is neither prepared nor hinted to the source
                # of the streamed item below
                if self.get_item(queue_id, prepared_item.queue_item_id) is None:
                    return
                # nor is anything prepared or hinted for a queue whose playback ended meanwhile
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
                    if streamed_item.streamdetails and prepared_item.streamdetails:
                        # the source may line the item up itself instead
                        await holder.hint_next_item(
                            streamed_item.streamdetails, prepared_item.streamdetails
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

    def hint_next_item(self, queue_id: str, queue_item_id: str) -> asyncio.Task[None] | None:
        """
        Let the source of a streamed item line up the item that follows it, without preparing it.

        Call when the source of the given item nears its end, and again when another item comes
        to follow it. Only a realtime source that holds the only stream slot of its provider
        takes the hint, so it can play the next item on without a gap.

        :param queue_id: The queue the item belongs to.
        :param queue_item_id: The item whose source nears its end.
        :return: The handover of the hint, or None when no item follows the given one.
        """
        next_item = self.get_next_item(queue_id, queue_item_id)
        if next_item is None or next_item.queue_item_id == queue_item_id:
            return None
        queue_data = self._queue_data[queue_id]

        async def _do_hint() -> None:
            try:
                upcoming_item = await self.load_next_queue_item(queue_id, queue_item_id)
            except QueueEmpty:
                return
            except (AudioError, MediaNotFoundError) as err:
                self.logger.debug("Failed to load the next item to hint: %s", err)
                return
            # the queue can be replaced, or its playback end, while the details are fetched
            if (
                self.get_item(queue_id, upcoming_item.queue_item_id) is None
                or queue_data.session_id is None
            ):
                return
            if (
                (streamed_item := self.get_item(queue_id, queue_item_id))
                and (holder := self._single_source_slot_holder(streamed_item, upcoming_item))
                and streamed_item.streamdetails
                and upcoming_item.streamdetails
            ):
                await holder.hint_next_item(
                    streamed_item.streamdetails, upcoming_item.streamdetails
                )

        task_id = f"hint_next_item_{queue_id}"
        return self.mass.create_task(
            _do_hint(), task_id=task_id, task_name=task_id, abort_existing=True
        )

    def has_stream_slot_to_take_over(self, provider_instance: str, queue_id: str) -> bool:
        """
        Return whether another queue holds a slot of a full provider it gives up to the given one.

        That is a paused queue on a player the caller may control, and a queue whose realtime
        source plays the account for someone other than its owner, when the given queue plays
        for that owner.

        :param provider_instance: The provider instance a slot is needed on.
        :param queue_id: The queue that needs the slot.
        """
        return self._stream_slot_to_take_over(provider_instance, queue_id) is not None

    def refuse_held_stream_slot(self, provider_instance: str, queue_id: str) -> None:
        """
        Raise when another queue's realtime playback holds the only slot of a provider.

        A realtime source hands its audio over at playback pace, so its slot stays taken for
        as long as its item plays: a queue starting on that provider has nothing to wait
        for. A paused holder is left alone, as it hands its slot over instead, and so is one
        that plays the account for someone other than the owner the given queue plays for.

        :param provider_instance: The provider instance a slot is needed on.
        :param queue_id: The queue that needs the slot.
        :raises ProviderStreamHeldError: Naming the holding player, when the caller may
            control it.
        :raises ProviderStreamLimitError: When the holding player is not one the caller may
            control.
        """
        self._refuse_held_stream_slot(provider_instance, queue_id, self._playback_userid(queue_id))

    def refuse_held_item(
        self, media_item: Playlist | Album | Track, queue_id: str, user: User | None
    ) -> None:
        """
        Raise when realtime playback on other queues holds the slot of every source of an item.

        :param media_item: The playlist, album or track about to be played.
        :param queue_id: The queue that is about to play it.
        :param user: The user the playback is for.
        :raises ProviderStreamLimitError: When no source the user may play the item from has a
            free slot.
        """
        sources = playback_sources_for(self.mass, user)
        refusal: ProviderStreamLimitError | None = None
        for mapping in media_item.provider_mappings:
            if not mapping.available:
                continue
            for provider in self.mass.streams.audio.get_stream_providers(mapping, sources.usable):
                try:
                    # the queue takes on the playback user only once the play is resolved
                    self._refuse_held_stream_slot(
                        provider.instance_id, queue_id, user.user_id if user else None
                    )
                except ProviderStreamLimitError as err:
                    refusal = refusal or err
                else:
                    return
        # the stream itself may still find the item on a streaming provider it has no mapping on
        if refusal is not None and not self.mass.streams.audio.has_alternative_match_providers(
            media_item, sources.allowed
        ):
            raise refusal

    async def take_over_stream_slot(self, provider_instance: str, queue_id: str) -> bool:
        """
        Make another queue that holds a slot of a full provider give it up to the given queue.

        A paused queue is stopped, and resumes later from where it was paused, with a new
        source stream. A queue that plays the account for someone other than its owner, while
        the given queue plays for that owner, is stopped as well: once the slot is kept for the
        given queue it goes on from where it was, on another source its own playback user may
        use. When none of those has a free slot it stays stopped, at its position.

        :param provider_instance: The provider instance a slot is needed on.
        :param queue_id: The queue that needs the slot, which is never stopped itself.
        :return: Whether the other queue's session was ended, which frees its slot shortly.
        """
        if (holder_id := self._stream_slot_to_take_over(provider_instance, queue_id)) is None:
            return False
        async with self.mass.players.get_group_and_player_lock(holder_id):
            moves = not self._is_paused(holder_id) and await self._has_free_source_elsewhere(
                holder_id, provider_instance
            )
            # while the lock was held elsewhere the queue can have resumed, or its source
            # can have finished and handed the slot to someone else
            if self._stream_slot_to_take_over(provider_instance, queue_id) != holder_id:
                return False
            holder = self._queue_data[holder_id]
            if self._is_paused(holder_id):
                self.logger.info(
                    "Stopping paused queue %s, another queue needs its %s stream slot",
                    holder.queue.display_name,
                    provider_instance,
                )
            else:
                self.logger.info(
                    "Queue %s gives way to the owner of %s, who plays it on queue %s: %s",
                    holder.queue.display_name,
                    provider_instance,
                    self._queue_data[queue_id].queue.display_name,
                    "it goes on from another source"
                    if moves
                    else "it stops, as no other source has a free slot",
                )
            try:
                await self._handle_stop(holder_id, keep_sleep_timer=moves)
            except Exception as err:  # noqa: BLE001 - see the comment below
                # deliberately broad: the device stop is a raw provider call that can surface
                # anything its client library raises, on a player the requesting playback has
                # nothing to do with. CancelledError is a BaseException and still propagates.
                self.logger.warning("Stopping queue %s failed: %s", holder.queue.display_name, err)
            # a failed device stop still ends the session, and ending it is what frees the slot
            if holder.session_id is not None:
                return False
            if moves:
                try:
                    # the slot is kept for the given queue before the stopped one goes on, so
                    # that one can not take it back first
                    await self._keep_stream_slot(provider_instance, queue_id)
                finally:
                    # the queue goes on for its own playback user, as playback the server
                    # continues by itself
                    with user_auth_context(None), self.mass.players.without_member_power_on():
                        self.mass.create_task(
                            self._resume_elsewhere(holder_id),
                            task_id=f"resume_elsewhere_{holder_id}",
                        )
            return True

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
            player = self.mass.players.get_player(queue_id)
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
            if current_next is None or current_next.queue_item_id != next_item.queue_item_id:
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
                player_id=queue_id,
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
                queue_id,
                attribute_name="playback_state",
                attribute_value=PlaybackState.PLAYING,
            ):
                pass

            # the checks must see the queue as a play action that holds the lock leaves it,
            # so they only run once this holds the lock too. A handover that cannot get it
            # in time is dropped: a changed queue schedules a fresh one, replacing this one.
            try:
                async with self.mass.players.get_player_lock(queue_id, PlayerLockPurpose.PLAYBACK):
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

    async def _cleanup_queue_audio_data(self, queue_id: str, session_id: str | None = None) -> None:
        """
        Clean up all audio-related data for a queue when it is stopped or cleared.

        This clears:
        - All audio buffers attached to queue item streamdetails
        - Any pending crossfade data for the queue
        - The files players fetched its tracks as

        :param queue_id: The queue ID to clean up.
        :param session_id: The playback session being stopped. Audio the queue's currently
            playing session claimed is left alone; everything else is released, including
            what sessions that ended earlier left behind. None clears every buffer.
        """
        self.mass.streams.audio.clear_crossfade_handover(queue_id)

        queue_data = self._queue_data.get(queue_id)
        self.mass.streams.release_file_streams(
            queue_id, queue_data.session_id if queue_data else None
        )
        queue_items = queue_data.items if queue_data else []
        buffers_cleared = 0

        for item in queue_items:
            if not (streamdetails := item.streamdetails) or not (buffer := streamdetails.buffer):
                continue
            # read the playing session per item rather than once: releasing a buffer suspends,
            # and a session that starts during one of those waits owns what it attaches after.
            # A session id only protects audio while that session is the one playing - sessions
            # rotate without a stop, so a claim that is no longer current marks audio nobody
            # will come back for.
            playing_session = queue_data.session_id if queue_data else None
            if (
                session_id is not None
                and playing_session not in (None, session_id)
                and streamdetails.queue_session_id == playing_session
            ):
                # playback restarted here while this stop was still running; killing its
                # producer would strand the session that is playing now
                continue
            # detach before releasing: clearing suspends on the producer's cancellation, and a
            # session starting in that window attaches its own buffer here
            streamdetails.buffer = None
            await buffer.clear()
            buffers_cleared += 1

        if buffers_cleared > 0:
            self.logger.debug(
                "Cleared %d audio buffer(s) for stopped/cleared queue %s",
                buffers_cleared,
                queue_id,
            )

    def _single_source_slot_holder(
        self, streamed_item: QueueItem, next_item: QueueItem
    ) -> MusicProvider | None:
        """
        Return the next item's source if the streamed realtime item holds its only slot.

        :param streamed_item: The item whose audio is being streamed ahead of the next item.
        :param next_item: The item that is about to be prepared.
        """
        playing = streamed_item.streamdetails
        upcoming = next_item.streamdetails
        if playing is None or upcoming is None or playing.provider != upcoming.provider:
            return None
        # the end of a realtime fill schedules this preload again; for any other source
        # nothing does, so that one keeps waiting for the slot
        if not playing.is_realtime or (buffer := playing.buffer) is None or buffer.eof:
            return None
        # the exact instance: a lookup by domain may land on a sibling instance's budget
        provider = self.mass.get_provider(playing.provider, return_unavailable=True)
        if (
            isinstance(provider, MusicProvider)
            and provider.max_concurrent_streams == 1
            and not provider.has_available_stream_slot
        ):
            return provider
        return None

    def _refuse_held_stream_slot(
        self, provider_instance: str, queue_id: str, userid: str | None
    ) -> None:
        """
        Raise when another queue's realtime playback holds the only slot of a provider.

        :param provider_instance: The provider instance a slot is needed on.
        :param queue_id: The queue that needs the slot.
        :param userid: The user the playback that needs the slot is for, None for anonymous.
        :raises ProviderStreamHeldError: Naming the holding player, when the caller may
            control it.
        :raises ProviderStreamLimitError: When the holding player is not one the caller may
            control.
        """
        provider = self._full_provider(provider_instance)
        # one realtime holder says nothing about the other slots of a larger budget
        if provider is None or provider.max_concurrent_streams != 1:
            return
        for holder_id, holder in self._held_stream_slots(provider, queue_id):
            if (
                not holder.is_realtime
                or self._is_paused(holder_id)
                or self._gives_way(holder_id, holder, provider_instance, userid)
            ):
                continue
            # a player outside the caller's filter stays out of sight: the refusal then
            # reads like any other capacity error
            user = get_current_user()
            if has_player_access(user, holder_id, self.mass.players.get_player(holder_id)):
                raise ProviderStreamHeldError(provider, self._queue_data[holder_id].queue)
            raise ProviderStreamLimitError(provider, None)

    def _stream_slot_to_take_over(self, provider_instance: str, queue_id: str) -> str | None:
        """
        Return another queue that holds a slot of a full provider and gives it up to the given one.

        :param provider_instance: The provider instance a slot is needed on.
        :param queue_id: The queue that needs the slot.
        """
        if (provider := self._full_provider(provider_instance)) is None:
            return None
        user = get_current_user()
        userid = self._playback_userid(queue_id)
        for holder_id, holder in self._held_stream_slots(provider, queue_id):
            # owning the account is the right to its slot, whoever controls the other player
            if self._gives_way(holder_id, holder, provider_instance, userid):
                return holder_id
            if not self._is_paused(holder_id):
                continue
            # the starting user only takes the slot of a player they may control
            if has_player_access(user, holder_id, self.mass.players.get_player(holder_id)):
                return holder_id
        return None

    def _gives_way(
        self, holder_id: str, holder: AudioBuffer, provider_instance: str, userid: str | None
    ) -> bool:
        """
        Return whether a queue gives its slot of a provider up to playback for the given user.

        It does when the user owns the account, the queue plays for someone else and its
        source delivers at playback pace, so it would keep the slot for as long as its item
        plays.

        :param holder_id: The queue that holds the slot.
        :param holder: The buffer whose source holds the slot.
        :param provider_instance: The provider instance the slot is of.
        :param userid: The user the playback that needs the slot is for, None for anonymous.
        """
        return (
            userid is not None
            and holder.is_realtime
            and self._queue_data[holder_id].userid != userid
            and source_owner(self.mass, provider_instance) == userid
        )

    def _playback_userid(self, queue_id: str) -> str | None:
        """Return the id of the user a queue plays for, None for anonymous playback."""
        queue_data = self._queue_data.get(queue_id)
        return queue_data.userid if queue_data is not None else None

    async def _has_free_source_elsewhere(self, queue_id: str, provider_instance: str) -> bool:
        """
        Return whether the current item of a queue can stream from another source right away.

        Only the sources the user of that item may use count.

        :param queue_id: The queue whose current item to check.
        :param provider_instance: The provider instance to leave out.
        """
        queue_item = self._queue_data[queue_id].queue.current_item
        if queue_item is None or queue_item.media_item is None:
            return False
        sources = await playback_sources(self.mass, queue_item)
        return any(
            not isinstance(provider, MusicProvider) or provider.has_available_stream_slot
            for _mapping, provider in self.mass.streams.audio.get_stream_candidates(
                queue_item.media_item.provider_mappings, sources.usable, {provider_instance}
            )
        )

    async def _keep_stream_slot(self, provider_instance: str, queue_id: str) -> None:
        """
        Wait in line for a slot of a provider, and keep it for the given queue once it is free.

        :param provider_instance: The provider instance the slot is of.
        :param queue_id: The queue to keep the slot for.
        """
        provider = self.mass.get_provider(provider_instance, return_unavailable=True)
        if not isinstance(provider, MusicProvider):
            return
        # when this wait runs out, the queue still waits for the slot itself within its budget
        with suppress(ProviderStreamLimitError):
            await provider.wait_for_stream_slot(
                STREAM_SLOT_WAIT_TIMEOUT, queue_id, gives_up=lambda: False, wanted=lambda: True
            )

    async def _resume_elsewhere(self, queue_id: str) -> None:
        """
        Resume a queue that gave its stream slot up, unless a command took it over meanwhile.

        :param queue_id: The queue to resume.
        """
        async with self.mass.players.get_group_and_player_lock(queue_id):
            queue_data = self._queue_data.get(queue_id)
            # a command that held or waited for the lock (play, clear) went first
            if queue_data is None or queue_data.session_id is not None or not queue_data.items:
                return
            await self.resume(queue_id, fade_in=False)

    def _full_provider(self, provider_instance: str) -> MusicProvider | None:
        """
        Return the music provider instance, if it is one and has no free source-stream slot.

        :param provider_instance: The provider instance a slot is needed on.
        """
        provider = self.mass.get_provider(provider_instance, return_unavailable=True)
        if not isinstance(provider, MusicProvider) or provider.has_available_stream_slot:
            return None
        return provider

    def _held_stream_slots(
        self, provider: MusicProvider, queue_id: str
    ) -> Iterator[tuple[str, AudioBuffer]]:
        """
        Yield the queues other than the given one that hold a slot of the given provider.

        :param provider: The provider instance whose slots are all taken.
        :param queue_id: The queue that needs a slot.
        :return: Pairs of the holding queue and the buffer whose source holds the slot.
        """
        for holder in provider.stream_slot_holders:
            holder_id = holder.queue_id
            # a source that has its slot and no audio yet can still fail and give it back,
            # and one that is being given up only holds it until it has stopped
            if (
                holder_id is None
                or holder_id == queue_id
                or not holder.ready.is_set()
                or holder.cancelled
            ):
                continue
            # a stop only releases the audio of a session, so a queue without one has
            # nothing to hand over
            queue_data = self._queue_data.get(holder_id)
            if queue_data is not None and queue_data.session_id is not None:
                yield holder_id, holder

    def _is_paused(self, queue_id: str) -> bool:
        """Return whether the queue is paused and its player confirms it is paused on it."""
        queue_data = self._queue_data.get(queue_id)
        player = self.mass.players.get_player(queue_id)
        return (
            queue_data is not None
            and queue_data.queue.state == PlaybackState.PAUSED
            # a queue in the middle of its own play action does not count as paused: its
            # player reports the pause until the new track plays
            and not queue_data.own_play_action
            and player is not None
            and player.playback_state == PlaybackState.PAUSED
            and player.active_source == queue_id
            and not player.extra_data.get(ATTR_ANNOUNCEMENT_IN_PROGRESS)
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
