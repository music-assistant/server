"""
Audio scope and stream slots for the Player Queues controller.

The audio a queue still holds and the provider stream slots that come with it: the audio buffers a
queue keeps on record and when they leave its scope, releasing a queue's audio, stopping a queue
whose sources keep failing, and the stream slots a queue keeps, refuses to another queue, takes
over or gives up. Owns no per-queue state; it is mixed into the controller and reads/mutates the
controller's `PlayerQueueData` records.
"""

from __future__ import annotations

from contextlib import suppress
from typing import TYPE_CHECKING

from music_assistant_models.enums import PlaybackState

from music_assistant.constants import ATTR_ANNOUNCEMENT_IN_PROGRESS, CONF_TAKE_OVER_PLAYBACK
from music_assistant.controllers.player_queues.base import _PlayerQueuesBase
from music_assistant.controllers.player_queues.constants import SOURCE_FAILURE_LIMIT
from music_assistant.controllers.streams.constants import STREAM_SLOT_WAIT_TIMEOUT
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    has_player_access,
    user_auth_context,
)
from music_assistant.helpers.provider_access import (
    playback_sources,
    playback_sources_for,
    resolve_playback_user,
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
    from music_assistant_models.queue_item import QueueItem

    from music_assistant.controllers.player_queues.state import PlayerQueueData
    from music_assistant.controllers.streams.audio_buffer import AudioBuffer
    from music_assistant.models.provider import Provider


class StreamSlotsMixin(_PlayerQueuesBase):
    """Keep track of the audio a queue holds and the provider stream slots that come with it."""

    def register_audio_buffer(self, queue_item: QueueItem, audio_buffer: AudioBuffer) -> None:
        """
        Record an audio buffer that was made for an item of a queue.

        The buffer gets to know the queue it was made for, and that queue keeps it on record
        for as long as it holds audio.

        :param queue_item: The queue item the buffer was made for.
        :param audio_buffer: The buffer, before its source starts to fill it.
        """
        audio_buffer.queue_id = queue_item.queue_id
        queue_data = self._queue_data[queue_item.queue_id]
        self._audio_buffers(queue_data).append(audio_buffer)

    def wants_audio(self, queue_item: QueueItem) -> bool:
        """
        Return whether its queue wants audio for the given item.

        It does while its playback session plays the item now or next, or a stream of that
        session decided to play it.

        :param queue_item: The queue item to check, on the queue it belongs to.
        """
        return self.plays_now_or_next(queue_item) or self.mass.streams.audio.item_claimed(
            queue_item
        )

    def audio_in_scope(self, queue_item: QueueItem, audio_buffer: AudioBuffer) -> bool:
        """
        Return whether a buffer that nobody reads is within the scope of its item's queue.

        It is while it is the buffer of its item and the queue wants audio for that item, or
        it holds all of the audio of the item before the one the player fetches.

        :param queue_item: The queue item the buffer was made for.
        :param audio_buffer: The buffer.
        """
        streamdetails = queue_item.streamdetails
        if streamdetails is None or streamdetails.buffer is not audio_buffer:
            # another buffer took its place on the item
            return False
        if self.wants_audio(queue_item):
            return True
        return audio_buffer.eof and not audio_buffer.has_error and self._played_before(queue_item)

    def release_unneeded_audio(self, queue_id: str) -> None:
        """
        Release the audio a queue has on record that left its scope and that nobody reads.

        :param queue_id: The queue whose audio to go through.
        """
        if (queue_data := self._queue_data.get(queue_id)) is None:
            return
        for audio_buffer in self._audio_buffers(queue_data):
            audio_buffer.release_if_unneeded()

    def keeps_stream_slot(self, audio_buffer: AudioBuffer, provider_instance: str) -> bool:
        """
        Return whether a stream slot stays reserved for a queue when a buffer gives it back.

        It does when the source of the buffer delivers at playback pace and the playback
        session of its queue goes on with that provider: the track its player fetches or a
        start is loading, the one after it, or one a stream of that session decided to
        play still gets audio from there. A queue that is paused, or was told to pause or
        to stop, keeps nothing, unless its own play action runs: that action plays its track.

        :param audio_buffer: The buffer whose source gives its slot back.
        :param provider_instance: The provider instance the slot is of.
        """
        queue_id = audio_buffer.queue_id
        if not audio_buffer.is_realtime or queue_id is None:
            return False
        return self._goes_on_with_provider(queue_id, provider_instance, audio_buffer)

    async def release_failed_item_source(self, queue_id: str, queue_item_id: str) -> None:
        """
        Cancel the still-filling source of an item the player gave up on.

        A player that gives up on a track moves on to another one by itself, while the
        dropped track's source keeps filling its buffer and holds the provider stream slot
        that other track needs. Safe to call for any item: only a source that still holds
        a capped provider slot is cancelled.

        :param queue_id: The queue the item belongs to.
        :param queue_item_id: The queue item id the player gave up on.
        """
        if (queue_item := self.get_item(queue_id, queue_item_id)) is None:
            return
        await self._abort_source_buffer(queue_item)

    def report_source_failure(self, queue_item: QueueItem, session_id: str | None = None) -> None:
        """
        Record that the source of a queue item failed to deliver its audio.

        The queue stops once SOURCE_FAILURE_LIMIT of its items in a row failed, without audio
        of an item reaching the player in between.

        :param queue_item: The queue item whose source failed.
        :param session_id: The playback session the audio was for, or None for the one that
            plays now. The failure of a session that no longer plays is not counted.
        """
        queue_data = self._queue_data.get(queue_item.queue_id)
        if (
            queue_data is None
            or queue_data.session_id is None
            or session_id not in (None, queue_data.session_id)
        ):
            return
        queue_data.failed_source_items.add(queue_item.queue_item_id)
        if len(queue_data.failed_source_items) < SOURCE_FAILURE_LIMIT:
            return
        self.mass.create_task(
            self._stop_for_failed_sources(queue_item.queue_id, queue_data.session_id),
            task_id=f"stop_for_failed_sources_{queue_item.queue_id}",
        )

    def has_stream_slot_to_take_over(
        self, provider_instance: str, queue_id: str, stop_playback: bool = False
    ) -> bool:
        """
        Return whether another queue holds a slot of a full provider it gives up to the given one.

        That is a paused queue on a player the caller may control, and a queue whose source is
        paced by playback (see AudioBuffer.paced_by_playback) and plays the account for someone
        other than its owner, when the given queue plays for that owner.

        :param provider_instance: The provider instance a slot is needed on.
        :param queue_id: The queue that needs the slot.
        :param stop_playback: Ask instead for a queue whose playback holds the only slot
            (see refuse_held_stream_slot), on a player the caller may control, which the given
            queue's own play action for a user stops when the provider's take-over setting is
            on. Anonymous playback, and playback the server continues by itself, such as to the
            next item of a queue, stop nothing.
        """
        return (
            self._stream_slot_to_take_over(provider_instance, queue_id, stop_playback) is not None
        )

    def refuse_held_stream_slot(self, provider_instance: str, queue_id: str) -> None:
        """
        Raise when another queue's playback holds the only slot of a provider.

        A source paced by playback (see AudioBuffer.paced_by_playback) keeps its slot for about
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
        Raise when playback on other queues holds the slot of every source of an item.

        A source whose take-over setting is on counts as free when the play is for a user and
        that playback is on a player the caller may control: the start stops it.

        :param media_item: The playlist, album or track about to be played.
        :param queue_id: The queue that is about to play it.
        :param user: The user the playback is for.
        :raises ProviderStreamLimitError: When no source the user may play the item from has a
            free slot.
        """
        sources = playback_sources_for(self.mass, user)
        userid = user.user_id if user else None
        refusal: ProviderStreamLimitError | None = None
        for mapping in media_item.provider_mappings:
            if not mapping.available:
                continue
            for provider in self.mass.streams.audio.get_stream_providers(mapping, sources.usable):
                try:
                    # the queue takes on the playback user only once the play is resolved
                    self._refuse_held_stream_slot(
                        provider.instance_id,
                        queue_id,
                        userid,
                        takes_over=self._takes_over_playback(provider, userid),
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

    async def take_over_stream_slot(
        self, provider_instance: str, queue_id: str, stop_playback: bool = False
    ) -> bool:
        """
        Make another queue that holds a slot of a full provider give it up to the given queue.

        A paused queue is stopped, and resumes later from where it was paused, with a new
        source stream. A queue that plays the account for someone other than its owner, while
        the given queue plays for that owner, is stopped as well: once the slot is kept for the
        given queue it goes on from where it was, on another source its own playback user may
        use. When none of those has a free slot it stays stopped, at its position.

        :param provider_instance: The provider instance a slot is needed on.
        :param queue_id: The queue that needs the slot, which is never stopped itself.
        :param stop_playback: Stop instead the queue whose playback holds the only slot, as
            has_stream_slot_to_take_over describes. It stays stopped, at its position. Without
            a current user, such as for a player's own buttons, only a player the user the
            given queue plays for may control is stopped.
        :return: Whether the other queue's session was ended, which frees its slot shortly.
        """
        controller: User | None = None
        if (
            stop_playback
            and get_current_user() is None
            and (controller := await resolve_playback_user(self.mass, queue_id)) is None
        ):
            return False
        if (
            holder_id := self._stream_slot_to_take_over(
                provider_instance, queue_id, stop_playback, controller
            )
        ) is None:
            return False
        async with self.mass.players.get_group_and_player_lock(self.player_id_for(holder_id)):
            moves = (
                not stop_playback
                and not self._is_paused(holder_id)
                and await self._has_free_source_elsewhere(holder_id, provider_instance)
            )
            # while the lock was held elsewhere the queue can have resumed, or its source
            # can have finished and handed the slot to someone else
            if (
                self._stream_slot_to_take_over(
                    provider_instance, queue_id, stop_playback, controller
                )
                != holder_id
            ):
                return False
            holder = self._queue_data[holder_id]
            if stop_playback:
                self.logger.info(
                    "Stopping queue %s, a start on queue %s takes over its %s stream slot",
                    holder.queue.display_name,
                    self._queue_data[queue_id].queue.display_name,
                    provider_instance,
                )
            elif self._is_paused(holder_id):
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

    async def _stop_for_failed_sources(self, queue_id: str, session_id: str) -> None:
        """
        Stop a queue whose items got no audio, unless a command took it over meanwhile.

        :param queue_id: The queue to stop.
        :param session_id: The playback session the items failed in.
        """
        async with self.mass.players.get_group_and_player_lock(self.player_id_for(queue_id)):
            queue_data = self._queue_data.get(queue_id)
            # a command that held or waited for the lock (stop, next, play) went first
            if queue_data is None or queue_data.session_id != session_id:
                return
            self.logger.warning(
                "Stopped %s: %s tracks in a row got no audio from their source",
                queue_data.queue.display_name,
                len(queue_data.failed_source_items),
            )
            await self._handle_stop(queue_id)

    def _release_queue_audio(self, queue_id: str, queue_data: PlayerQueueData) -> None:
        """
        Release the audio buffers that are held for the items of a queue.

        :param queue_id: Id of the queue.
        :param queue_data: The data of that queue.
        """
        self.mass.streams.audio.clear_crossfade_handover(queue_id)
        self.mass.streams.release_queue_streams(queue_id, None)
        for item in queue_data.items:
            if (streamdetails := item.streamdetails) and (buffer := streamdetails.buffer):
                streamdetails.buffer = None
                self.mass.create_task(buffer.clear())

    def _end_stream_slot_reservations(self, queue_id: str, unneeded_only: bool = False) -> None:
        """
        End the reservation of a stream slot the given queue has on any music provider.

        :param queue_id: The queue whose reservations to end.
        :param unneeded_only: Leave the reservation on a provider the queue goes on with.
        """
        for provider in self.mass.providers:
            if (
                not isinstance(provider, MusicProvider)
                or queue_id not in provider.stream_slot_reservations
            ):
                continue
            if unneeded_only and self._goes_on_with_provider(queue_id, provider.instance_id):
                continue
            provider.end_stream_slot_reservation(queue_id)

    def _goes_on_with_provider(
        self, queue_id: str, provider_instance: str, given_up: AudioBuffer | None = None
    ) -> bool:
        """
        Return whether the playback session of a queue goes on with a music provider.

        :param queue_id: The queue to check.
        :param provider_instance: The provider instance to check for.
        :param given_up: A buffer whose source ends, which is no audio to go on with.
        """
        queue_data = self._queue_data.get(queue_id)
        if queue_data is None or queue_data.session_id is None:
            return False
        queue = queue_data.queue
        if not queue_data.own_play_action and (
            queue_data.halted_by_command or queue.state == PlaybackState.PAUSED
        ):
            # a paused queue hands its slot over to a queue that starts, and one that was
            # told to pause does so before its player has reported it. A queue in the middle
            # of its own play action goes on to the track it plays, also when a pause comes in
            return False
        items: list[QueueItem | None] = list(self.mass.streams.audio.claimed_items(queue_id))
        # where the queue goes on, not where its player still is: a start points the
        # buffered position at the track it loads before it stops the source in its way
        position = (
            queue.index_in_buffer if queue.index_in_buffer is not None else queue.current_index
        )
        if position is not None:
            items += [self.get_item(queue_id, position), self.get_next_item(queue_id, position)]
        for item in items:
            if item is None:
                continue
            if (streamdetails := item.streamdetails) is None:
                # its source is not chosen yet: it can turn out to be this provider when the
                # provider can stream one of the item's copies, or when its copies are not known
                media_item = item.media_item
                if media_item is None or any(
                    provider.instance_id == provider_instance
                    for _mapping, provider in self.mass.streams.audio.get_stream_candidates(
                        media_item.provider_mappings, None
                    )
                ):
                    return True
                continue
            if streamdetails.provider != provider_instance:
                continue
            buffer = streamdetails.buffer
            # the track a source was for only counts once its buffer was taken off it
            # (a seek, a restart); another track counts until all of its audio arrived
            if buffer is None or (buffer is not given_up and not buffer.eof):
                return True
        return False

    def _audio_buffers(self, queue_data: PlayerQueueData) -> list[AudioBuffer]:
        """
        Return the buffers on a queue's record that still hold audio.

        Buffers that were cleared are dropped from the record.

        :param queue_data: The data of the queue.
        """
        # a buffer that was cleared stays cancelled, so it is of no use any more
        queue_data.audio_buffers = [
            audio_buffer for audio_buffer in queue_data.audio_buffers if not audio_buffer.cancelled
        ]
        return queue_data.audio_buffers

    def _played_before(self, queue_item: QueueItem) -> bool:
        """
        Return whether the item sits right before the item its queue's player fetches.

        :param queue_item: The queue item to check, on the queue it belongs to.
        """
        queue_data = self._queue_data.get(queue_item.queue_id)
        if queue_data is None or queue_data.session_id is None:
            return False
        queue = queue_data.queue
        position = (
            queue.index_in_buffer if queue.index_in_buffer is not None else queue.current_index
        )
        if position is None or not 0 < position <= len(queue_data.items):
            return False
        return queue_data.items[position - 1].queue_item_id == queue_item.queue_item_id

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
        self.mass.streams.release_queue_streams(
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
        self, provider_instance: str, queue_id: str, userid: str | None, takes_over: bool = False
    ) -> None:
        """
        Raise when another queue's playback holds the only slot of a provider.

        :param provider_instance: The provider instance a slot is needed on.
        :param queue_id: The queue that needs the slot.
        :param userid: The user the playback that needs the slot is for, None for anonymous.
        :param takes_over: Whether the start stops that playback instead, when the caller may
            control its player.
        :raises ProviderStreamHeldError: Naming the holding player, when the caller may
            control it.
        :raises ProviderStreamLimitError: When the holding player is not one the caller may
            control.
        """
        provider = self._full_provider(provider_instance)
        # one realtime holder says nothing about the other slots of a larger budget
        if provider is None or provider.max_concurrent_streams != 1:
            return
        for holder_id in self._playback_holders(provider, queue_id, userid):
            # a player outside the caller's filter stays out of sight: the refusal then
            # reads like any other capacity error
            if not self._may_control(holder_id):
                raise ProviderStreamLimitError(provider, None)
            if not takes_over:
                raise ProviderStreamHeldError(
                    provider, self._queue_data[holder_id].queue, self.player_id_for(holder_id)
                )

    def _stream_slot_to_take_over(
        self,
        provider_instance: str,
        queue_id: str,
        stop_playback: bool = False,
        controller: User | None = None,
    ) -> str | None:
        """
        Return another queue that holds a slot of a full provider and gives it up to the given one.

        :param provider_instance: The provider instance a slot is needed on.
        :param queue_id: The queue that needs the slot.
        :param stop_playback: Return the queue whose playback the given queue's start
            stops instead (see has_stream_slot_to_take_over).
        :param controller: The user who must be able to control the player whose playback is
            stopped, the current user when omitted.
        """
        if (provider := self._full_provider(provider_instance)) is None:
            return None
        userid = self._playback_userid(queue_id)
        if stop_playback:
            queue_data = self._queue_data.get(queue_id)
            # only a start of the queue itself stops another queue, not the stream of an item
            # it plays on to
            if (
                provider.max_concurrent_streams != 1
                or queue_data is None
                or not queue_data.own_play_action
                or not self._takes_over_playback(provider, userid)
            ):
                return None
            return next(
                (
                    holder_id
                    for holder_id in self._playback_holders(provider, queue_id, userid)
                    if self._may_control(holder_id, controller)
                ),
                None,
            )
        for holder_id, holder in self._held_stream_slots(provider, queue_id):
            # owning the account is the right to its slot, whoever controls the other player
            if self._gives_way(holder_id, holder, provider_instance, userid):
                return holder_id
            # the starting user only takes the slot of a player they may control
            if self._is_paused(holder_id) and self._may_control(holder_id):
                return holder_id
        return None

    def _playback_holders(
        self, provider: MusicProvider, queue_id: str, userid: str | None
    ) -> Iterator[str]:
        """
        Yield the other queues whose playback keeps the only slot of a provider.

        A paused queue hands its slot over instead, and so does one that gives way to the
        owner the given playback is for.

        :param provider: The provider instance whose slots are all taken.
        :param queue_id: The queue that needs a slot.
        :param userid: The user the playback that needs the slot is for, None for anonymous.
        """
        for holder_id, holder in self._held_stream_slots(provider, queue_id):
            if (
                holder.paced_by_playback
                and not self._is_paused(holder_id)
                and not self._gives_way(holder_id, holder, provider.instance_id, userid)
            ):
                yield holder_id

    def _takes_over_playback(self, provider: Provider, userid: str | None) -> bool:
        """
        Return whether a start that runs now stops other playback that holds the provider's slot.

        Only a start for a user does: anonymous playback, such as a Music Quiz round, stops
        nobody.

        :param provider: The provider instance whose only slot is held.
        :param userid: The user the start is for, None for anonymous playback.
        """
        # playback the server continues by itself, such as the next item of a queue, stops
        # nothing
        return (
            userid is not None
            and provider.config.get_value(CONF_TAKE_OVER_PLAYBACK) is True
            and not self.mass.players.continues_playback()
        )

    def _may_control(self, queue_id: str, user: User | None = None) -> bool:
        """
        Return whether a user may control the player of the given queue.

        :param queue_id: The queue whose player to check.
        :param user: The user to check, the current user when omitted.
        """
        player_id = self.player_id_for(queue_id)
        return has_player_access(
            user if user is not None else get_current_user(),
            player_id,
            self.mass.players.get_player(player_id),
        )

    def _gives_way(
        self, holder_id: str, holder: AudioBuffer, provider_instance: str, userid: str | None
    ) -> bool:
        """
        Return whether a queue gives its slot of a provider up to playback for the given user.

        It does when the user owns the account, the queue plays for someone else and its
        source is paced by playback, so it would keep the slot for about as long as its item
        plays.

        :param holder_id: The queue that holds the slot.
        :param holder: The buffer whose source holds the slot.
        :param provider_instance: The provider instance the slot is of.
        :param userid: The user the playback that needs the slot is for, None for anonymous.
        """
        return (
            userid is not None
            and holder.paced_by_playback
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
        async with self.mass.players.get_group_and_player_lock(self.player_id_for(queue_id)):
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
        player = self.mass.players.get_player(self.player_id_for(queue_id))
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
