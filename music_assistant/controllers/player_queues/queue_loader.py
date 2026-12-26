"""
Queue loading for the Player Queues controller.

Applies the enqueue option (play/replace/next/add) to a batch of resolved items, loads a single
media item into the queue, resumes from the play-log when the queue is empty, computes the next
index, and refills the queue (dynamic managed-pool fill and autoplay fill). Owns no per-queue state;
it is mixed into the controller and reads/mutates the controller's `PlayerQueueData` records.
"""

from __future__ import annotations

import asyncio
import random
import time
from contextlib import ExitStack, nullcontext, suppress
from typing import TYPE_CHECKING, cast

from music_assistant_models.enums import (
    ArtistType,
    MediaType,
    PlaybackState,
    ProviderType,
    QueueOption,
    RepeatMode,
    SleepTimerMode,
)
from music_assistant_models.errors import (
    InsufficientPermissions,
    InvalidDataError,
    MediaNotFoundError,
    MusicAssistantError,
    PlayerUnavailableError,
    ProviderUnavailableError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)
from music_assistant_models.media_items import (
    Album,
    Artist,
    Audiobook,
    BrowseFolder,
    ItemMapping,
    MediaItemType,
    PlayableMediaItemType,
    Playlist,
    PodcastEpisode,
    Track,
    media_from_dict,
)

from music_assistant.constants import (
    ATTR_ANNOUNCEMENT_IN_PROGRESS,
    ATTR_MIXED_IN,
    EXTERNAL_ID_PROVIDER,
)
from music_assistant.controllers.music.favorites import without_disliked_tracks
from music_assistant.controllers.music.recency import song_keys
from music_assistant.controllers.player_queues.autoplay import (
    AUTOPLAY_EXCLUDED_MEDIA_TYPES,
    AUTOPLAY_SERIES_MEDIA_TYPES,
    AutoplayMode,
)
from music_assistant.controllers.player_queues.base import _PlayerQueuesBase
from music_assistant.controllers.player_queues.constants import (
    CONF_DEFAULT_ENQUEUE_OPTION_LIVE_SOURCES,
    ENQUEUE_OPTION_AUTO,
    MANAGED_POOL_MAX,
    ORDERED_MEDIA_TYPES,
    PROBED_DURATION_MEDIA_TYPES,
)
from music_assistant.controllers.player_queues.helpers import (
    build_queue_item,
    can_be_enqueued,
    external_track_placeholder,
    first_autoplay_index,
    handle_play_action,
    has_dynamic_source,
    interleave_groups,
    is_dynamic_source,
    is_finite_radio,
    origin_for,
    play_request_deadline,
    played_as_part_of_album,
    played_from_album,
    replace_media_item,
)
from music_assistant.controllers.player_queues.managed_pool import gate_tracks
from music_assistant.controllers.players.constants import SwitchedOffAction
from music_assistant.controllers.streams.stream_sources import listed_as_unplayable
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    set_current_user,
    set_impersonated_user,
    user_auth_context,
)
from music_assistant.helpers.audio import get_probed_duration, store_probed_duration
from music_assistant.helpers.provider_access import (
    playback_sources,
    playback_sources_for,
    playback_user_or_stand_in,
    resolve_playback_user,
    resolve_playback_user_or_stand_in,
)
from music_assistant.helpers.throttle_retry import (
    RequestPriority,
    request_priority,
    set_request_priority,
    with_request_priority,
    without_rate_limit_waits,
)
from music_assistant.helpers.uri import parse_uri
from music_assistant.helpers.util import guard_single_request
from music_assistant.models.music_provider import MusicProvider, ProviderStreamLimitError

if TYPE_CHECKING:
    from music_assistant_models.auth import User
    from music_assistant_models.enums import SortDirection, SortField
    from music_assistant_models.queue_item import QueueItem

    from music_assistant.controllers.player_queues.media_resolver import (
        ArtistTracks,
        ResolvedItem,
    )
    from music_assistant.controllers.player_queues.state import PlayerQueueData
    from music_assistant.models.plugin import PluginProvider
    from music_assistant.providers.radio_playlist import RadioPlaylistProvider


class _MixedDynamicAlbumSources(InvalidDataError):
    """A dynamic album source cannot be mixed with other queue sources."""


class QueueLoaderMixin(_PlayerQueuesBase):
    """Load items into a queue: apply the enqueue option, resolve single items, refill the pool."""

    async def look_up_external_track(self, queue_item: QueueItem) -> None:
        """
        Make a queue item play the track its external id names on a music provider.

        The queue item keeps its id and its origin; its name, duration and image follow the
        track that was found. Only the music sources the queue's stream may use are asked,
        and loads of the same item that run at once share one lookup. An item that does
        not, or no longer, hold a track known only by an external id is left as it is.

        :param queue_item: The queue item that is about to be loaded.
        :raises MediaNotFoundError: None of those music sources has the track, or the item
            was marked unavailable before.
        :raises ResourceTemporarilyUnavailable: The track was not found while a music
            provider or MusicBrainz could not answer.
        :raises RetriesExhausted: As above, after the retries ran out.
        """
        if not queue_item.available:
            raise MediaNotFoundError(f"Item {queue_item.uri} is not available")
        queue_id = queue_item.queue_id
        # as for its stream details: whoever has the item loaded is not necessarily the
        # user the item plays for
        user = await resolve_playback_user_or_stand_in(self.mass, queue_item)
        external_track = queue_item.media_item
        if external_track is None or external_track.provider != EXTERNAL_ID_PROVIDER:
            # another load of the item found its track in the meantime
            return
        with user_auth_context(user):
            try:
                track = await self._external_track_on_a_provider(external_track.item_id)
            except ProviderUnavailableError as err:
                # the queue keeps the item and stops for an unavailable source, as it does
                # for one that asks to back off
                raise ResourceTemporarilyUnavailable(str(err)) from err
        if queue_item.media_item is not external_track:
            # the load that shared this lookup already put the track in place
            return
        replace_media_item(queue_item, track)
        # a play counts as picked by the user when it is of an item that was enqueued
        enqueued_items = self._queue_data[queue_id].enqueued_media_items
        for index, enqueued_item in enumerate(enqueued_items):
            if enqueued_item == external_track:
                enqueued_items[index] = track
        self.signal_update(queue_id, items_changed=True)

    async def _enqueue_with_option(  # noqa: PLR0915
        self,
        queue_id: str,
        queue_items: list[QueueItem],
        option: QueueOption | None,
        pin_first: bool = False,
        requested_shuffle: bool | None = None,
        keep_remaining_on_play: bool = True,
    ) -> None:
        """
        Load queue items into the queue according to the given enqueue option.

        :param queue_id: The queue to load the items into.
        :param queue_items: The items to load.
        :param option: The enqueue option to apply.
        :param pin_first: The first item was explicitly picked by the user (a start_item), so it
            must keep its position when the batch is shuffled instead of being moved at random.
        :param requested_shuffle: The shuffle the play command asked for, None if it asked for
            none. A play next batch is only shuffled on request; the other options follow the
            queue's shuffle setting.
        :param keep_remaining_on_play: Keep upcoming items behind a new play batch.
        """
        queue = self._queue_data[queue_id].queue
        # A queue that played to its end is finished, so anything enqueued onto it starts a fresh
        # queue rather than stacking onto the items that already played. Only an explicit ADD keeps
        # them: there the added items continue the queue from where it ended, and the index is moved
        # onto the first of them below so pressing play starts there instead of replaying the last
        # item. ADD never starts playback by itself.
        continues_ended_queue = queue.ended and option == QueueOption.ADD
        if queue.ended and not continues_ended_queue and option != QueueOption.REPLACE:
            # mechanical clear: the shuffle state for this batch was already settled by the caller.
            # Replace is exempt: it swaps the whole queue below without ever emptying it.
            self._clear(queue_id, skip_stop=True)
        player = self.mass.players.get_player(self.player_id_for(queue_id))
        # a player that stopped for its pause holds nothing of the queue anymore: the queue
        # plays on from its current item
        if queue.state in (PlaybackState.PLAYING, PlaybackState.PAUSED) and not (
            player and player.fake_paused
        ):
            boundary_index = self.committed_index(queue_id)
            cur_index = boundary_index if boundary_index is not None else 0
        else:
            cur_index = queue.current_index or 0
        insert_at_index = cur_index + 1
        # the queue's shuffle setting applies to new items, except to a play next batch: that
        # plays as a block in its own order unless the command asked for a shuffle
        shuffle = (
            requested_shuffle is True if option == QueueOption.NEXT else queue.shuffle_enabled
        ) and len(queue_items) > 1
        # a user-picked start item must be the one that actually starts playing, so keep it in
        # front of the shuffled rest instead of letting the shuffle move it to a random slot
        pin_first = pin_first and shuffle

        # handle replace: swap the queue's contents for the new items in one step
        if option == QueueOption.REPLACE:
            # a prewarm still running for the old next track has nothing left to prepare once the
            # swap took that item off the queue
            self.mass.cancel_task(f"prepare_next_audio_buffer_{queue_id}")
            # the replace starts playback: from the release of the outgoing audio until its
            # track plays it is the queue's own play action
            with self._own_play_action(queue_id):
                # Release the audio the outgoing items hold while they are still on the queue:
                # the track being started needs their source slot, and once they are swapped out
                # nothing reaches them any more.
                await self._cleanup_queue_audio_data(queue_id)
                # the player is still on the old index, so drop it: the swap would otherwise hand
                # it a "next" item taken from the new list at that position. play_index sets the
                # real one.
                queue.index_in_buffer = None
                # playback starts over below, and play_index reads this to decide whether to
                # honour a stored resume position
                queue.ended = False
                if pin_first:
                    await self._load_pinned_first(
                        queue_id,
                        queue_items,
                        insert_at_index=0,
                        keep_remaining=False,
                        keep_played=False,
                    )
                else:
                    await self.load(
                        queue_id,
                        queue_items=queue_items,
                        keep_remaining=False,
                        keep_played=False,
                        shuffle=shuffle,
                    )
                await self._start_queue(queue_id, 0)
            return
        # handle next: add item(s) in the index next to the playing/loaded/buffered index
        if option == QueueOption.NEXT:
            # the whole batch goes right after the buffered index so it plays next, with the rest
            # of the queue behind it. insert_at_index is the first un-buffered slot, so the track
            # the player already prepared for crossfade is left untouched.
            if pin_first:
                await self._load_pinned_first(queue_id, queue_items, insert_at_index)
            else:
                await self.load(
                    queue_id,
                    queue_items=queue_items,
                    insert_at_index=insert_at_index,
                    shuffle=shuffle,
                )
            # forget the picks that played or went, so the set does not grow with every play next
            self._play_next_picks(queue_id, insert_at_index)
            self._queue_data[queue_id].play_next_item_ids.update(
                item.queue_item_id for item in queue_items
            )
            self._ensure_current_index(queue_id)
            return
        if option == QueueOption.REPLACE_NEXT:
            if pin_first:
                await self._load_pinned_first(
                    queue_id, queue_items, insert_at_index, keep_remaining=False
                )
            else:
                await self.load(
                    queue_id,
                    queue_items=queue_items,
                    insert_at_index=insert_at_index,
                    keep_remaining=False,
                    shuffle=shuffle,
                )
            self._ensure_current_index(queue_id)
            return
        # handle play: replace current loaded/playing index with new item(s)
        if option == QueueOption.PLAY:
            # an idle/empty queue has no current item to insert after, so insert at and
            # start from the very first index instead of skipping past it
            play_at_index = 0 if queue.current_index is None else insert_at_index
            if not keep_remaining_on_play:
                play_at_index = max(play_at_index, self._first_unheld_index(queue_id))
            queue_data = self._queue_data[queue_id]
            if not keep_remaining_on_play and queue_data.next_item_id_preparing in {
                item.queue_item_id for item in queue_data.items[play_at_index:]
            }:
                self.mass.cancel_task(f"prepare_next_audio_buffer_{queue_id}")
            if pin_first:
                await self._load_pinned_first(
                    queue_id, queue_items, play_at_index, keep_remaining=keep_remaining_on_play
                )
            else:
                await self.load(
                    queue_id,
                    queue_items=queue_items,
                    insert_at_index=play_at_index,
                    keep_remaining=keep_remaining_on_play,
                    shuffle=shuffle,
                )
            next_index = min(play_at_index, len(self._queue_data[queue_id].items) - 1)
            await self._start_queue(queue_id, next_index)
            return
        # handle add: add/append item(s) to the remaining queue items
        if option == QueueOption.ADD:
            # what the user adds plays before what Autoplay picked, so it goes in front of that
            autoplay_index = first_autoplay_index(self._queue_data[queue_id].items, insert_at_index)
            # When shuffling, mix the new items into the not-yet-played tail. While playing,
            # keep the item right after the buffered one in place: it has already been enqueued
            # to the player (and prepared for crossfade), so reshuffling it would swap the
            # upcoming track underneath the player and cause an abrupt, non-crossfaded switch.
            if not queue.shuffle_enabled:
                add_at_index = autoplay_index
            elif queue.state in (PlaybackState.PLAYING, PlaybackState.PAUSED):
                add_at_index = insert_at_index + 1
            else:
                add_at_index = insert_at_index
            if queue.shuffle_enabled and (
                picks := self._play_next_picks(queue_id, insert_at_index)
            ):
                # what was picked to play next keeps playing next, so the mix starts behind it
                last_pick_index = self._queue_data[queue_id].items.index(picks[-1], insert_at_index)
                add_at_index = max(add_at_index, last_pick_index + 1)
            # also in front of an Autoplay item lined up next, as a play next would go
            add_at_index = min(add_at_index, autoplay_index)
            await self.load(
                queue_id=queue_id,
                queue_items=[
                    *queue_items,
                    *self._queue_data[queue_id].items[add_at_index:autoplay_index],
                ],
                insert_at_index=add_at_index,
                shuffle=queue.shuffle_enabled,
            )
            if continues_ended_queue:
                self._continue_ended_queue(queue_id, add_at_index)
                return
            self._ensure_current_index(queue_id)

    async def _load_pinned_first(
        self,
        queue_id: str,
        queue_items: list[QueueItem],
        insert_at_index: int,
        keep_remaining: bool = True,
        keep_played: bool = True,
    ) -> None:
        """
        Insert the first item at the given index and shuffle the rest of the batch behind it.

        :param queue_id: The queue to load the items into.
        :param queue_items: The items to load; the first one keeps the given index.
        :param insert_at_index: The index to place the first item at.
        :param keep_remaining: Keep the queue's existing items from the insert index onwards.
        :param keep_played: Keep the queue's existing items before the insert index.
        """
        # a single load, so the queue is never published holding just the pinned item
        await self.load(
            queue_id,
            queue_items=queue_items,
            insert_at_index=insert_at_index,
            keep_remaining=keep_remaining,
            keep_played=keep_played,
            shuffle=True,
            pin_first=True,
        )

    def _ensure_current_index(self, queue_id: str) -> None:
        """
        Point the current index at the first item when the queue does not have one yet.

        NEXT/ADD/REPLACE_NEXT stage items without starting playback; on an empty queue there is no
        current index, so set it to the first item to give the queue a current item, which plays
        from its start. A queue that already has content keeps its current index untouched (its
        items are inserted after it).

        :param queue_id: The queue to update.
        """
        queue = self._queue_data[queue_id].queue
        if queue.current_index is not None:
            return
        queue.current_index = 0
        queue.current_item = self.get_item(queue_id, 0)
        # a position the queue still holds belongs to an item that is gone
        queue.resume_pos = 0
        queue.elapsed_time = 0
        queue.elapsed_time_last_updated = time.time()
        self.signal_update(queue_id)

    def _continue_ended_queue(self, queue_id: str, first_added_index: int) -> None:
        """
        Point a finished queue at the first item just added to it, without starting playback.

        The items that already played are kept, so the queue is no longer finished but its position
        still sits on its old last item. Moving it onto the added items is what makes a play press
        start there rather than replay the item the queue ended on.

        :param queue_id: The queue that was added to.
        :param first_added_index: Index of the first of the added items.
        """
        queue = self._queue_data[queue_id].queue
        queue.ended = False
        if (current_item := self.get_item(queue_id, first_added_index)) is None:
            return
        queue.current_index = first_added_index
        queue.current_item = current_item
        # ending the queue cleared the next item; refresh it so a batch of added items reports
        # what follows instead of looking like there is nothing after the first one
        queue.next_item = self.get_next_item(queue_id, first_added_index)
        self.signal_update(queue_id)

    # playback has priority over other requests that may be happening in the background
    @with_request_priority(RequestPriority.HIGH)
    async def _load_item(
        self,
        queue_item: QueueItem,
        is_start: bool = False,
        seek_position: int = 0,
        fade_in: bool = False,
    ) -> None:
        """
        Try to load the stream details for the given queue item.

        :param queue_item: The queue item to load.
        :param is_start: Whether this item starts playback, rather than following another item.
        :param seek_position: Position (in seconds) to start playback from.
        :param fade_in: Whether to fade in the audio.
        """
        queue_id = queue_item.queue_id
        queue = self._queue_data[queue_id].queue

        self.logger.debug(
            "(pre)loading (next) item for queue %s...",
            queue.display_name,
        )

        if not queue_item.available:
            raise MediaNotFoundError(f"Item {queue_item.uri} is not available")

        if queue_item.media_item and isinstance(queue_item.media_item, Track):
            looked_up = queue_item.media_item.provider == EXTERNAL_ID_PROVIDER
            if looked_up:
                await self.look_up_external_track(queue_item)
            album = queue_item.media_item.album
            # the track that was just looked up is the library track when there is one, and
            # the full track of its provider otherwise
            if not looked_up:
                # prefer the full library media item so we have all metadata and
                # provider(quality) info
                # always request the full library item as there might be other qualities available
                if library_item := await self.mass.music.get_library_item_by_prov_id(
                    queue_item.media_item.media_type,
                    queue_item.media_item.item_id,
                    queue_item.media_item.provider,
                ):
                    queue_item.media_item = cast("Track", library_item)
                elif (
                    listed_as_unplayable(queue_item.media_item.provider_mappings)
                    and (
                        library_match := await self.mass.music.tracks.get_library_match(
                            queue_item.media_item
                        )
                    )
                    # only a copy the stream selection would play for the playback user
                    and self.mass.streams.audio.get_stream_candidates(
                        library_match.provider_mappings,
                        (await playback_sources(self.mass, queue_item)).usable,
                    )
                ):
                    # a track its own service can not play plays as the library's copy of the
                    # same song, found without asking any music service
                    replace_media_item(queue_item, library_match)
                elif not queue_item.media_item.image or queue_item.media_item.provider.startswith(
                    "ytmusic"
                ):
                    # Youtube Music has poor thumbs by default, so we always fetch the full item
                    # this also catches the case where they have an unavailable item in a listing
                    # like the stream details that follow, the details are fetched for the
                    # item's playback, whoever has the item loaded
                    playback_user = await resolve_playback_user_or_stand_in(self.mass, queue_item)
                    try:
                        with user_auth_context(playback_user):
                            fetched_item = await self.mass.music.get_item_by_uri(queue_item.uri)
                    except (
                        ResourceTemporarilyUnavailable,
                        RetriesExhausted,
                        # whether the queue may play from the item's source is for the
                        # stream details to say
                        InsufficientPermissions,
                    ) as err:
                        self.logger.warning(
                            "Could not fetch full details of %s, playing it as listed: %s",
                            queue_item.uri,
                            err,
                        )
                    else:
                        queue_item.media_item = cast("Track", fetched_item)

            # ensure we got the full (original) album set
            if album and (
                library_album := await self.mass.music.get_library_item_by_prov_id(
                    album.media_type,
                    album.item_id,
                    album.provider,
                )
            ):
                queue_item.media_item.album = cast("Album", library_album)
            elif album:
                # Restore original album if we have no better alternative from the library
                queue_item.media_item.album = album
        if is_start:
            # a track skip should hand its source slot to the item the user is starting
            await self._abort_superseded_source_buffers(
                queue_item, seek_position_ms=int(seek_position * 1000)
            )

        if not is_start:
            # the next play of an item that repeats itself moves the start of the play that runs
            self.keep_play_start(queue_item, seek_position)
        # Fetch streamdetails (reuses existing if buffer is still valid for the seek).
        queue_item.streamdetails = await self.mass.streams.audio.get_stream_details(
            queue_item=queue_item,
            seek_position=seek_position,
            fade_in=fade_in,
            prefer_album_loudness=self._plays_as_album_track(queue_item),
        )
        if (origin := queue_item.origin) is not None:
            self.logger.debug(
                "%s was played from %s (pinned to %s/%s) and streams from %s/%s",
                queue_item.uri,
                origin.container.uri if origin.container else None,
                origin.provider_instance,
                origin.item_id,
                queue_item.streamdetails.provider,
                queue_item.streamdetails.item_id,
            )
        # update queue_item.duration from streamdetails if we got a better value
        self._apply_probed_duration(queue_item)
        if (
            isinstance(queue_item.media_item, PodcastEpisode | Audiobook)
            and queue_item.media_item.metadata.chapters is None
        ):
            # listings skip the chapters, so look the item up once
            self.mass.create_task(
                self._load_chapters(queue_item),
                task_id=f"chapters_{queue_item.queue_item_id}",
            )

        # pre-initialize the AudioBuffer so audio is ready
        # when the player requests it. For the current/first track this ensures
        # immediate playback start. For preloaded next tracks we skip this and
        # initialize the buffer when the stream of the track before it nears its end.
        if is_start:
            await self.mass.streams.audio.get_audio_buffer(
                queue_item,
                seek_position_ms=int(seek_position * 1000),
                reason="prepare",
            )
            # the first chunk is in, so the source has been probed and a duration the
            # provider did not report is known before playback starts
            self._apply_probed_duration(queue_item)

    def _plays_as_album_track(self, queue_item: QueueItem) -> bool:
        """
        Check whether the given item plays as part of an album, rather than on its own.

        :param queue_item: The queue item to decide the loudness reference for.
        """
        queue_data = self._queue_data[queue_item.queue_id]
        # a track repeating on its own is its own playback, whatever seeded the queue around it
        if queue_data.queue.repeat_mode == RepeatMode.ONE:
            return False
        return played_as_part_of_album(queue_item) is not None

    def _reset_enqueued_media_items(self, queue_data: PlayerQueueData) -> None:
        """
        Forget what was enqueued on a queue that is being replaced by a new one.

        :param queue_data: The queue whose enqueued items are no longer what it plays.
        """
        queue_data.enqueued_media_items.clear()

    def _apply_probed_duration(self, queue_item: QueueItem) -> None:
        """
        Apply a duration determined while streaming to the queue item and its media item.

        :param queue_item: The queue item whose streamdetails to take the duration from.
        """
        streamdetails = queue_item.streamdetails
        if streamdetails is None or not streamdetails.duration:
            return
        duration = streamdetails.duration
        if not self._set_missing_duration(queue_item, duration):
            return
        if uri := getattr(queue_item.media_item, "uri", None):
            # store it so listings and later playbacks have it up front
            self.mass.create_task(store_probed_duration(self.mass, uri, duration))

    async def _get_resume_position(self, queue_item: QueueItem) -> int:
        """Return the position (in seconds) to resume an audiobook/episode from, 0 to start over."""
        if getattr(queue_item.media_item, "fully_played", False):
            return 0
        if not (resume_position_ms := getattr(queue_item.media_item, "resume_position_ms", 0)):
            return 0
        # the client may have fetched the item before its duration was known
        await self._restore_probed_duration(queue_item)
        if queue_item.duration or getattr(queue_item.media_item, "duration", 0):
            return max(0, int((resume_position_ms - 500) / 1000))
        # seeking needs a duration, which is determined while streaming
        self.logger.debug(
            "Can not resume %s at %ss: its duration is not known (yet)",
            queue_item.name,
            int(resume_position_ms / 1000),
        )
        return 0

    async def _restore_probed_duration(self, queue_item: QueueItem) -> None:
        """
        Apply the duration determined during an earlier playback to an item that lacks one.

        :param queue_item: The queue item to fill the duration of.
        """
        if queue_item.media_type not in PROBED_DURATION_MEDIA_TYPES:
            return
        if not (uri := getattr(queue_item.media_item, "uri", None)):
            return
        if queue_item.duration and getattr(queue_item.media_item, "duration", None):
            return
        if duration := await get_probed_duration(self.mass, uri):
            self._set_missing_duration(queue_item, duration)

    async def _load_chapters(self, queue_item: QueueItem) -> None:
        """Fill in the chapters of a queued podcast episode or audiobook from its full details."""
        media_item = cast("PodcastEpisode | Audiobook", queue_item.media_item)
        # extra metadata must not compete with the playback requests of the same item
        set_request_priority(RequestPriority.LOW)
        # an empty list marks the item as looked up, so a seek does not repeat it
        media_item.metadata.chapters = []
        details: PodcastEpisode | Audiobook
        try:
            if isinstance(media_item, PodcastEpisode):
                details = await self.mass.music.podcasts.episode(
                    media_item.item_id, media_item.provider
                )
            else:
                # the chapters have to match the copy that streams
                assert queue_item.streamdetails is not None
                details = await self.mass.music.audiobooks.get_provider_item(
                    queue_item.streamdetails.item_id, queue_item.streamdetails.provider
                )
        except MusicAssistantError as err:
            self.logger.debug("Could not look up the chapters of %s: %s", media_item.name, err)
            return
        if details.metadata.chapters:
            media_item.metadata.chapters = details.metadata.chapters
            self.signal_update(queue_item.queue_id, items_changed=True)
            queue_data = self._queue_data.get(queue_item.queue_id)
            target = queue_data.sleep_timer_target if queue_data else None
            current_item = queue_data.queue.current_item if queue_data else None
            if (
                target is not None
                and target.mode == SleepTimerMode.END_OF_CHAPTER
                and target.queue_item_id == queue_item.queue_item_id
                and current_item is not None
                and current_item.queue_item_id == queue_item.queue_item_id
            ):
                # a chapter timer pinned before the chapters were known stops at the item end
                self._repin_sleep_timer(queue_item.queue_id)

    def _set_missing_duration(self, queue_item: QueueItem, duration: float) -> bool:
        """
        Fill in the duration of a queue item and its media item, leaving known ones alone.

        :param queue_item: The queue item to fill the duration of.
        :param duration: The duration in seconds.
        :return: True if the item (or its media item) did not have a duration yet.
        """
        if queue_item.media_type not in PROBED_DURATION_MEDIA_TYPES:
            return False
        media_item = queue_item.media_item
        # an ItemMapping or any other reference without a duration is left untouched
        media_item_duration = getattr(media_item, "duration", None)
        if queue_item.duration and media_item_duration != 0:
            return False
        if not queue_item.duration:
            queue_item.duration = duration
        if media_item_duration == 0:
            media_item.duration = duration  # type: ignore[union-attr]
        self.signal_update(queue_item.queue_id, items_changed=True)
        return True

    def _get_next_index(
        self,
        queue_id: str,
        cur_index: int | None,
        is_skip: bool = False,
        allow_repeat: bool = True,
    ) -> int | None:
        """
        Return the next index for the queue, accounting for repeat settings.

        Will return None if there are no (more) items in the queue.
        """
        queue = self._queue_data[queue_id].queue
        queue_items = self._queue_data[queue_id].items
        if not queue_items or cur_index is None:
            # queue is empty
            return None
        # a sleep timer stops the queue at a point in its target item: nothing follows that
        # item on its own, a skip still moves on
        sleep_timer_target = self._queue_data[queue_id].sleep_timer_target
        if (
            sleep_timer_target is not None
            and not is_skip
            and cur_index < len(queue_items)
            and queue_items[cur_index].queue_item_id == sleep_timer_target.queue_item_id
        ):
            return None
        # handle repeat single track
        if queue.repeat_mode == RepeatMode.ONE and not is_skip:
            return cur_index if allow_repeat else None
        # handle cur_index is last index of the queue
        if cur_index >= (len(queue_items) - 1):
            if allow_repeat and queue.repeat_mode == RepeatMode.ALL:
                # if repeat all is enabled, we simply start again from the beginning
                return 0
            return None
        # all other: just the next index
        return cur_index + 1

    async def _fill_dynamic_tracks(self, queue_id: str) -> None:
        """Fill a Queue with (additional) tracks from its dynamic sources."""
        self.logger.debug(
            "Filling dynamic tracks for queue %s",
            queue_id,
        )
        if (queue_data := self._queue_data.get(queue_id)) is None:
            # the delayed refill timer can fire after the queue was removed
            return
        queue = queue_data.queue
        # restore the queue owner's user context so their music sources are respected during
        # this background refill (dynamic-playlist generation honours the current user)
        playback_user = (
            await self.mass.webserver.auth.get_user(queue_data.userid)
            if queue_data.userid
            else None
        )
        if (
            len(queue_data.source_items) == 1
            and isinstance(source := queue_data.source_items[0], Playlist)
            and source.is_dynamic
        ):
            with user_auth_context(playback_user_or_stand_in(playback_user)):
                album_result = await self._append_dynamic_album(queue_id, source)
            if album_result is not None:
                return
        set_current_user(playback_user)
        # the refill runs as the owner, not as a user the scheduling call impersonated
        set_impersonated_user(None)
        # Top up from the queue's dynamic sources (dynamic playlists and any mixed-in finite items),
        # weighted per source and recency-gated. fill() already sizes the batch to the pool target;
        # the tail cap below is a defensive ceiling so the unplayed tail never grows past
        # MANAGED_POOL_MAX.
        pool_tracks = await self._managed_pool.fill(queue_id, is_initial=False)
        if self._queue_data.get(queue_id) is not queue_data:
            # the queue was removed or re-registered while tracks were fetched
            return
        # keep the unplayed tail within the bounded pool size (no current_index => nothing played yet)
        played = 0 if queue.current_index is None else queue.current_index + 1
        unplayed = max(len(queue_data.items) - played, 0)
        headroom = max(MANAGED_POOL_MAX - unplayed, 0)
        queue_items = _mixed_in_items(queue_id, pool_tracks[:headroom], queue_data.userid)
        if not queue_items:
            return
        await self.load(
            queue_id,
            queue_items,
            insert_at_index=len(queue_data.items) + 1,
        )

    async def _append_dynamic_album(self, queue_id: str, playlist: Playlist) -> bool | None:
        """
        Append one album selected by a queue's sole dynamic playlist.

        Return None for a track-based playlist, False when no album was appended, and
        True when a complete album was appended.

        :param queue_id: The queue to refill.
        :param playlist: The dynamic playlist supplying the album.
        """
        if (queue_data := self._queue_data.get(queue_id)) is None:
            return False
        item_ids = tuple(item.queue_item_id for item in queue_data.items)

        def queue_unchanged() -> bool:
            """Return whether the refill still targets the same queue contents and source."""
            return (
                self._queue_data.get(queue_id) is queue_data
                and len(queue_data.source_items) == 1
                and queue_data.source_items[0] is playlist
                and tuple(item.queue_item_id for item in queue_data.items) == item_ids
            )

        lock = (
            nullcontext()
            if queue_data.album_start_task is not None
            and queue_data.album_start_task is asyncio.current_task()
            else queue_data.album_refill_lock
        )
        async with lock:
            if not queue_unchanged():
                return False
            sources = queue_data.source_items
            items = queue_data.items
            resolved = await self._media_resolver.get_dynamic_album_items(
                playlist, userid=queue_data.userid, queue_id=queue_id
            )
            if (
                not queue_unchanged()
                or queue_data.source_items is not sources
                or queue_data.items is not items
            ):
                return False
            if resolved is None:
                return None
            played = (
                0 if queue_data.queue.current_index is None else queue_data.queue.current_index + 1
            )
            queued_albums = {
                album.uri
                for item in queue_data.items[played:]
                if (album := played_from_album(item))
            }
            if any(
                item.origin and item.origin.container and item.origin.container.uri in queued_albums
                for item in resolved
            ):
                return False
            queue_data.queue.shuffle_enabled = False
            queue_data.queue.smart_shuffle_active = False
            queue_items = [
                build_queue_item(
                    queue_id,
                    cast("PlayableMediaItemType", item.item),
                    userid=queue_data.userid,
                    origin=item.origin,
                )
                for item in resolved
                if item.item.available
            ]
            if not queue_items:
                return False
            queue_data.credited_albums.difference_update(
                album.uri for item in queue_items if (album := played_from_album(item))
            )
            await self.load(queue_id, queue_items, insert_at_index=len(items) + 1, shuffle=False)
            return True

    async def _fill_autoplay_tracks(self, queue_id: str) -> None:
        """
        Append more items to a queue that is running low, based on what is ending.

        Autoplay is a single "keep going" switch; what it appends is decided by the media type
        of the queue's last item, since that is the item the appended items follow.
        """
        queue = self.get(queue_id)
        if queue is None or not queue.autoplay_enabled:
            return
        queue_data = self._queue_data[queue_id]
        if not queue_data.items:
            return
        last_item = queue_data.items[-1]
        if last_item.media_type in AUTOPLAY_EXCLUDED_MEDIA_TYPES:
            return
        # Restore the user context so their music sources, library access and resume positions
        # are respected during this background refill, mirroring _fill_dynamic_tracks. The next
        # episode/book continues for whoever the one it follows plays for, music for the owner.
        refill_userid = (
            last_item.userid
            if last_item.media_type in AUTOPLAY_SERIES_MEDIA_TYPES
            else queue_data.userid
        )
        playback_user = (
            await self.mass.webserver.auth.get_user(refill_userid) if refill_userid else None
        )
        set_current_user(playback_user)
        # the refill runs as that user, not as a user the scheduling call impersonated
        set_impersonated_user(None)
        if self._queue_data.get(queue_id) is not queue_data:
            # the queue was removed or re-registered while the user context was restored
            return
        if not queue_data.queue.autoplay_enabled:
            return
        if last_item.media_type in AUTOPLAY_SERIES_MEDIA_TYPES:
            await self._fill_autoplay_next_in_series(queue_id, last_item)
            return
        await self._fill_autoplay_music_tracks(queue_id)

    async def _fill_autoplay_next_in_series(self, queue_id: str, last_item: QueueItem) -> None:
        """
        Append the episode/book that follows the queue's last item, if there is one.

        Nothing is appended for the last episode of a podcast or a book without a next one in
        its collection, so the queue simply ends there.

        :param queue_id: The queue to append to.
        :param last_item: The queue's last item, an audiobook or podcast episode.
        """
        queue_data = self._queue_data[queue_id]
        media_item = last_item.media_item
        next_item: PodcastEpisode | Audiobook | None
        try:
            if isinstance(media_item, PodcastEpisode):
                next_item = await self._media_resolver.get_next_podcast_episode(
                    media_item, userid=last_item.userid
                )
            elif isinstance(media_item, Audiobook):
                next_item = await self._media_resolver.get_next_audiobook(
                    media_item, userid=last_item.userid
                )
            else:
                return
        except MusicAssistantError as err:
            self.logger.warning(
                "Autoplay failed to fetch the item following %s: %s", last_item.name, err
            )
            return
        if next_item is None or not next_item.available:
            self.logger.debug("Autoplay found nothing to play after %s", last_item.name)
            return
        if any(
            item.media_item and item.media_item.uri == next_item.uri for item in queue_data.items
        ):
            # already queued (e.g. the user added it themselves), so there is nothing to do
            return
        if self._queue_data.get(queue_id) is not queue_data:
            # the queue was removed or re-registered while the successor was fetched
            return
        if not queue_data.queue.autoplay_enabled:
            return
        await self._append_autoplay_items(
            queue_id, [build_queue_item(queue_id, next_item, userid=last_item.userid)]
        )

    async def _fill_autoplay_music_tracks(self, queue_id: str) -> None:
        """Fill a Queue with additional tracks based on the configured Autoplay mode."""
        queue = self.get(queue_id)
        if queue is None:
            return
        queue_data = self._queue_data[queue_id]
        mode = self._autoplay.resolve_mode(queue_id)
        if mode == AutoplayMode.SIMILAR_ARTISTS:
            await self._fill_autoplay_similar_artist(queue_id)
            return
        if not queue_data.enqueued_media_items:
            # the music refill needs what the user enqueued as its seed
            return
        self.logger.debug(
            "Filling autoplay tracks (mode: %s) for queue %s", mode.value, queue.display_name
        )
        existing_tracks = {
            item.media_item
            for item in self._queue_data[queue_id].items
            if isinstance(item.media_item, Track)
        }
        try:
            if mode == AutoplayMode.PLAYLIST:
                tracks = await self._autoplay.get_playlist_tracks(queue, existing_tracks)
            elif mode == AutoplayMode.LIBRARY:
                tracks = await self._autoplay.get_library_tracks(queue, existing_tracks)
            elif mode == AutoplayMode.SIMILAR:
                tracks = await self._get_similar_tracks(
                    queue_id, seed_items=queue_data.enqueued_media_items
                )
            else:
                # AUTO: try similar tracks first, fall back to the library mix. The similar
                # fetch raises when no provider can supply base/similar tracks, so suppress
                # that here to make sure the library fallback still runs.
                tracks = []
                with suppress(MusicAssistantError):
                    tracks = await self._get_similar_tracks(
                        queue_id, seed_items=queue_data.enqueued_media_items
                    )
                if not tracks:
                    tracks = await self._autoplay.get_library_tracks(queue, existing_tracks)
        except MusicAssistantError as err:
            self.logger.warning(
                "Autoplay failed to fetch tracks for queue %s: %s", queue.display_name, err
            )
            return
        # route the autoplay batch through the recency engine so a recently-heard track isn't
        # immediately re-added (ungated fallback keeps autoplay going if everything is recent)
        windows = self._smart_shuffle.windows()
        snapshot = await self.mass.music.recency.snapshot(windows, userid=queue_data.userid)
        tracks = gate_tracks(
            [track for track in tracks if isinstance(track, Track)], snapshot, windows
        )
        tracks = await without_disliked_tracks(self.mass, queue_data.userid, tracks)
        queue_items = [
            build_queue_item(queue_id, x, userid=queue_data.userid) for x in tracks if x.available
        ]
        if not queue_items:
            self.logger.info("Autoplay found no new tracks to add for queue %s", queue.display_name)
            return
        if self._queue_data.get(queue_id) is not queue_data:
            # the queue was removed or re-registered while tracks were fetched
            return
        if not queue.autoplay_enabled:
            return
        await self._append_autoplay_items(queue_id, queue_items)

    async def _fill_autoplay_similar_artist(self, queue_id: str) -> None:
        """Append a similar artist's tracks, picked the same way as playing that artist."""
        queue_data = self._queue_data[queue_id]
        queue = queue_data.queue
        queue_items: list[QueueItem] = []
        try:
            similar_artists = await self._autoplay.get_similar_artists(queue)
        except MusicAssistantError as err:
            self.logger.warning(
                "Autoplay failed to fetch similar artists for queue %s: %s",
                queue.display_name,
                err,
            )
            return
        for artist in similar_artists:
            try:
                tracks = await without_disliked_tracks(
                    self.mass,
                    queue_data.userid,
                    await self._media_resolver.get_artist_tracks(artist),
                )
            except MusicAssistantError as err:
                self.logger.warning(
                    "Autoplay failed to fetch the tracks of %s for queue %s: %s",
                    artist.name,
                    queue.display_name,
                    err,
                )
                continue
            queue_items = [
                build_queue_item(
                    queue_id,
                    track,
                    userid=queue_data.userid,
                    origin=origin_for(artist, track, pin=False),
                )
                for track in tracks
                if can_be_enqueued(track)
            ]
            if queue_items:
                break
        if not queue_items:
            self.logger.info(
                "Autoplay found no similar artist to add for queue %s", queue.display_name
            )
            return
        if self._queue_data.get(queue_id) is not queue_data:
            # the queue was removed or re-registered while the artist was fetched
            return
        if not queue.autoplay_enabled:
            return
        await self._append_autoplay_items(queue_id, queue_items)

    async def _append_autoplay_items(self, queue_id: str, queue_items: list[QueueItem]) -> None:
        """
        Append the items Autoplay picked to the end of the queue, marked as Autoplay's.

        :param queue_id: The queue to append to.
        :param queue_items: The items Autoplay picked.
        """
        for queue_item in queue_items:
            queue_item.added_by_autoplay = True
        await self.load(
            queue_id, queue_items, insert_at_index=len(self._queue_data[queue_id].items)
        )

    @handle_play_action(switched_off=SwitchedOffAction.RUN)
    async def _handle_play_media(  # noqa: C901, PLR0912, PLR0915
        self,
        queue_id: str,
        media: MediaItemType | ItemMapping | str | list[MediaItemType | ItemMapping | str],
        option: QueueOption | None = None,
        radio_mode: bool = False,
        start_item: PlayableMediaItemType | str | None = None,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        shuffle: bool | None = None,
        start_position: float | None = None,
    ) -> None:
        """
        Play media under the player's playback lock, without checking the caller's permissions.

        :param queue_id: queue_id of the queue to play the media on.
        :param media: Media that should be played (MediaItem(s) and/or uri's).
        :param option: Which enqueue mode to use; None takes the default for the media type of
            the first item that resolves.
        :param radio_mode: Deprecated: play each item as a radio playlist seeded with it.
        :param start_item: Optional item to start the playlist or album from.
        :param sort_field: Play an album or playlist in the order of this sort field.
        :param sort_direction: Sort direction of sort_field.
        :param shuffle: Turn the queue's shuffle on or off along with this command; None follows
            the queue's own shuffle setting, as play_media describes.
        :param start_position: Position in seconds to start an audiobook or episode at, instead
            of its resume position.
        """
        # media that is only enqueued starts nothing, so a step (next, previous) that has not
        # played yet still plays its item
        if option not in (QueueOption.ADD, QueueOption.NEXT, QueueOption.REPLACE_NEXT):
            # cancel any pending play_index calls for this queue to prevent conflicts
            self._drop_step(queue_id)
            self._set_transitioning(queue_id, False)
        if not (queue := self.get(queue_id)):
            raise PlayerUnavailableError(f"Queue {self.player_id_for(queue_id)} is not available")
        queue_data = self._queue_data[queue_id]
        # always fetch the underlying player so we can raise early if its not available
        queue_player = self.mass.players.get_player(self.player_id_for(queue_id), True)
        assert queue_player is not None  # for type checking
        if queue_player.extra_data.get(ATTR_ANNOUNCEMENT_IN_PROGRESS):
            self.logger.warning("Ignore queue command: An announcement is in progress")
            return

        # the user requesting the playback; None for anonymous playback
        playback_user = get_current_user()
        playback_userid = playback_user.user_id if playback_user else None
        if playback_user:
            self.logger.info(
                "User %s requested playback.", playback_user.display_name or playback_user.username
            )

        # a single item or list of items may be provided
        media_list = media if isinstance(media, list) else [media]

        if radio_mode:
            # radio_mode is deprecated: a "radio" is now a dynamic radio playlist. Translate each
            # seed into the radio_playlist provider's URI and enqueue those (resolved to dynamic
            # playlists that self-manage their refills).
            self.logger.warning(
                "radio_mode is deprecated; enqueue a radio_playlist:// dynamic playlist instead"
            )
            media_list = [
                seed_uri
                if (seed_uri := item if isinstance(item, str) else str(item.uri)).startswith(
                    "radio_playlist://"
                )
                else f"radio_playlist://playlist/{seed_uri}"
                for item in media_list
            ]
            radio_mode = False

        # An ADD/NEXT onto a queue that is already a managed pool (has a dynamic source): a finite
        # item is kept only as a source (the bounded pool materializes it) instead of being expanded
        # into the queue. Any other enqueue (PLAY/REPLACE, or onto a linear queue) expands finite
        # items normally. Keys off is_dynamic since a finite-only queue records sources too.
        # A play-next of a finite item is exempt from this (see plays_next below).
        already_dynamic = queue.is_dynamic and option in (QueueOption.ADD, QueueOption.NEXT)

        media_items: list[ResolvedItem] = []
        # the subset of media_items the user explicitly picked to play next
        play_next_items: list[ResolvedItem] = []
        source_items: list[MediaItemType] = []
        # the queue's enqueued items and shuffle state are only changed once the items resolved,
        # so a request that runs out of time leaves them as they were
        enqueued_items: list[MediaItemType] = []
        reset_enqueued = False
        batch_shuffle = shuffle
        keep_preceding_items = False
        shuffle_settled = False
        first_item_resolved = False
        existing_album_feed: bool | None = None
        fresh_album_source = False
        # reported to the caller when none of the requested items made it through
        last_item_error: MusicAssistantError | None = None
        # resolve all media items
        async with play_request_deadline(self.translation_owner):
            for item in media_list:
                try:
                    requested = item
                    if isinstance(requested, dict):
                        # TODO: Investigate why the API parser sometimes passes raw dicts instead of
                        # converting them to MediaItem objects. The parse_value function in api.py
                        # should handle dict-to-object conversion, but dicts are slipping through
                        # in some cases. This is defensive handling for that parser bug.
                        requested = media_from_dict(requested)  # type: ignore[unreachable]
                        self.logger.debug("Converted to: %s", type(requested))
                    media_item = await self._resolve_play_media_entry(requested, playback_user)

                    # an audiobook keeps the account it was started from, which the library item
                    # that can take its place no longer names
                    played_copy = (
                        await self._played_copy(requested)
                        if media_item.media_type == MediaType.AUDIOBOOK
                        else None
                    )

                    # handle default enqueue option if needed
                    if option is None:
                        option = self._default_enqueue_option(media_item.media_type, queue_id)
                        # settled from the resolved option for the same reason as the reset below
                        already_dynamic = queue.is_dynamic and option in (
                            QueueOption.ADD,
                            QueueOption.NEXT,
                        )

                    # The user picked this to play next, so it is inserted literally rather
                    # than becoming a source.
                    plays_next = option == QueueOption.NEXT and (
                        media_item.media_type == MediaType.TRACK
                        or (already_dynamic and not is_dynamic_source(media_item))
                    )
                    adding = option in (QueueOption.ADD, QueueOption.NEXT) and not plays_next
                    existing = queue_data.source_items if adding else []
                    new_is_album_feed = (
                        bool(existing or source_items or len(media_list) > 1)
                        and not plays_next
                        and isinstance(media_item, Playlist)
                        and media_item.is_dynamic
                        and await self.mass.music.playlists.has_dynamic_album_feed(media_item)
                    )
                    if (
                        new_is_album_feed
                        and queue.ended
                        and option == QueueOption.NEXT
                        and len(media_list) == 1
                    ):
                        # The finished queue's sources will be replaced, not mixed into this feed.
                        fresh_album_source = True
                        already_dynamic = adding = False
                        existing = []
                    if adding and existing_album_feed is None:
                        if (
                            len(existing) == 1
                            and isinstance(source := existing[0], Playlist)
                            and source.is_dynamic
                        ):
                            owner = (
                                playback_user
                                if queue_data.userid == playback_userid
                                else await resolve_playback_user(self.mass, queue_id)
                            )
                            with user_auth_context(playback_user_or_stand_in(owner)):
                                existing_album_feed = (
                                    await self.mass.music.playlists.has_dynamic_album_feed(source)
                                )
                        else:
                            existing_album_feed = False
                    if (
                        new_is_album_feed and (existing or source_items or len(media_list) > 1)
                    ) or (existing_album_feed and adding):
                        raise _MixedDynamicAlbumSources(  # noqa: TRY301
                            "A dynamic album playlist must be the queue's only source",
                            translation_key="dynamic_album_source_plays_alone",
                            translation_owner=self.translation_owner,
                        )

                    # the pool builds the tracks of a source for the queue's owner, which an add
                    # onto someone else's queue leaves in place
                    if (
                        (is_dynamic_source(media_item) or (already_dynamic and not plays_next))
                        and option in (QueueOption.ADD, QueueOption.NEXT)
                        and not isinstance(media_item, BrowseFolder)
                        and queue_data.userid != playback_userid
                        and not self._starts_afresh(queue_data, option)
                    ):
                        owner = await resolve_playback_user(self.mass, queue_id)
                        self.mass.music.check_item_playable_for_user(media_item, owner)
                        if is_dynamic_source(media_item):
                            # a dynamic source can rest on more than its own provider (a radio
                            # on its seed), so the owner must be able to fetch it as well
                            try:
                                with user_auth_context(playback_user_or_stand_in(owner)):
                                    await self.mass.music.get_item(
                                        media_item.media_type,
                                        media_item.item_id,
                                        media_item.provider,
                                        allow_update_metadata=False,
                                    )
                            except (MediaNotFoundError, ProviderUnavailableError) as err:
                                msg = f"{media_item.uri} is not available for the queue owner"
                                raise MediaNotFoundError(
                                    msg, translation_key="media_not_available_for_user"
                                ) from err

                    # like the shuffle state below, the first item that resolves decides for the batch
                    if not first_item_resolved:
                        first_item_resolved = True
                        # A play that starts now is refused before its tracks are fetched when every
                        # source of it is held by realtime playback on another player. Anything else,
                        # such as a shuffled batch that may start on any of its items, is left to the
                        # check once its first track streams.
                        shuffled_batch = len(media_list) > 1 and (
                            shuffle or (shuffle is None and queue.shuffle_enabled)
                        )
                        if (
                            option in (QueueOption.PLAY, QueueOption.REPLACE)
                            and not shuffled_batch
                            and isinstance(media_item, (Playlist, Album, Track))
                        ):
                            self.mass.player_queues.refuse_held_item(
                                media_item, queue_id, playback_user
                            )
                        # Forget the previous queue's enqueued items when a new queue is requested: it
                        # is the option that says whether this is a new queue or an addition to the
                        # current one.
                        reset_enqueued = (
                            option not in (QueueOption.ADD, QueueOption.NEXT) or fresh_album_source
                        )

                    # Save requested media item to play on the queue so we can use it as a seed
                    # for Autoplay's music refill (the podcast/audiobook continuations resolve
                    # their successor from the queue's last item instead).
                    # Skip ItemMapping and BrowseFolder - only queue full MediaItemType objects
                    if not isinstance(media_item, BrowseFolder) and (
                        is_dynamic_source(media_item)
                        or media_item.media_type
                        in (MediaType.TRACK, MediaType.ALBUM, MediaType.PLAYLIST, MediaType.ARTIST)
                    ):
                        enqueued_items.append(media_item)
                        if is_dynamic_source(media_item):
                            # a dynamic playlist/station is always a self-managing dynamic source
                            source_items.append(media_item)

                    # The shuffle state has to be decided before the items are resolved below: a
                    # shuffled queue keeps the items preceding a start_item (chosen track pinned
                    # first) instead of dropping them. The first item that resolves decides for the
                    # whole batch, because it is the only media type known this early.
                    artist_tracks: ArtistTracks | None = None
                    if not shuffle_settled:
                        # an artist's tracks don't depend on the shuffle state, so the artist is
                        # resolved first: it plays in order when it plays its albums. A lookup that
                        # fails leaves the decision unsettled, like any item that can't be fetched.
                        # An artist added to a dynamic queue is only kept as a source, so it isn't
                        # resolved here.
                        if (
                            shuffle is None
                            and not already_dynamic
                            and isinstance(media_item, Artist)
                            and media_item.artist_type
                            not in (ArtistType.AUTHOR, ArtistType.NARRATOR)
                        ):
                            artist_tracks = await self._media_resolver.resolve_artist_tracks(
                                media_item
                            )
                        plays_in_order = media_item.media_type in ORDERED_MEDIA_TYPES or bool(
                            artist_tracks and artist_tracks.plays_albums
                        )
                        shuffle_settled = True
                        # an explicit request always wins; an unset one defers to the media's
                        # own order when the media is started (play or replace)
                        batch_shuffle = (
                            False
                            if shuffle is None
                            and plays_in_order
                            and option in (QueueOption.PLAY, QueueOption.REPLACE)
                            else shuffle
                        )
                        # a play next batch is only shuffled on request, so only then are the
                        # items before its start item kept
                        keep_preceding_items = (
                            batch_shuffle is True
                            if option == QueueOption.NEXT
                            else self._settled_shuffle(queue_id, option, batch_shuffle)
                        )

                    # collect media_items to play
                    if is_dynamic_source(media_item):
                        # a dynamic playlist/station supplies its own tracks on demand; just mark it
                        # played. The queue goes dynamic below and the bounded pool seeds its batch from
                        # all sources, so there is no need to fetch a batch here.
                        # a play report is background work
                        with request_priority(RequestPriority.LOW):
                            self.mass.create_task(
                                self.mass.music.mark_item_played(
                                    media_item,
                                    userid=playback_userid,
                                    queue_id=queue_id,
                                    user_initiated=True,
                                )
                            )
                    elif already_dynamic and not plays_next:
                        # feed the already-active pool: keep the finite item as a (materialized) source
                        if not isinstance(media_item, BrowseFolder):
                            source_items.append(media_item)
                    else:
                        # a play-next item never becomes a source: the pool would re-dispatch it
                        # later. A finite radio station (a tracklist, not a live stream) resolves
                        # like a playlist below but is still recorded; a dynamic station is
                        # handled by the is_dynamic_source branch above instead.
                        finite_parent: MediaItemType | None = (
                            media_item
                            if not plays_next
                            and not isinstance(media_item, BrowseFolder)
                            and (
                                is_finite_radio(media_item)
                                or media_item.media_type
                                in (
                                    MediaType.TRACK,
                                    MediaType.ALBUM,
                                    MediaType.PLAYLIST,
                                    MediaType.ARTIST,
                                )
                            )
                            else None
                        )
                        # Convert start_item to string URI if needed
                        start_item_uri: str | None = None
                        if isinstance(start_item, str):
                            start_item_uri = start_item
                        elif start_item is not None:
                            start_item_uri = start_item.uri
                        resolved_items = await self._media_resolver._resolve_media_items(
                            media_item,
                            start_item_uri,
                            userid=playback_userid,
                            queue_id=queue_id,
                            sort_field=sort_field,
                            sort_direction=sort_direction,
                            # under shuffle "start here and play forward" has no meaning, so keep the
                            # whole playlist/album (chosen track first) instead of dropping everything
                            # before it - the chosen track is pinned in front of the shuffled rest
                            keep_preceding_items=keep_preceding_items,
                            artist_tracks=artist_tracks.tracks if artist_tracks else None,
                            played_copy=played_copy,
                            start_position=start_position,
                        )
                        media_items += resolved_items
                        if finite_parent is not None and resolved_items:
                            # record the finite parent as a source (kept for a later dynamic
                            # transition and for similar/autoplay seeds); one that yielded nothing
                            # is not a source, or a show's DJ would arm on an empty queue
                            source_items.append(finite_parent)
                        if plays_next:
                            play_next_items += resolved_items

                except ProviderStreamLimitError, _MixedDynamicAlbumSources:
                    # the item is playable, its source is busy: the play is refused as a whole
                    raise
                except MusicAssistantError as err:
                    self.logger.warning("Skipping %s: %s", item, err)
                    last_item_error = err

        if reset_enqueued:
            self._reset_enqueued_media_items(queue_data)
        # Use FIFO list to keep track of the last 10 played items
        queue_data.enqueued_media_items.extend(enqueued_items)
        del queue_data.enqueued_media_items[:-10]
        if option is not None:
            # also when nothing resolved and no media type ever decided: the sources are replaced
            # below all the same, and a dynamic queue's imposed shuffle must not survive that
            await self._apply_shuffle(queue_id, option, batch_shuffle)

        # captured before the reassignment below replaces the local with the stored list
        added_sources = source_items
        # overwrite or append the queue's source items
        replace_sources = option not in (QueueOption.ADD, QueueOption.NEXT) or fresh_album_source
        if replace_sources:
            # the used-up sources go with the sources they were mixed with
            queue_data.retired_source_items = []
            self.store_sources(queue, source_items)
        else:
            # a used-up source that is added again counts as added more than once
            added_uris = {item.uri for item in source_items}
            revived = [item for item in queue_data.retired_source_items if item.uri in added_uris]
            queue_data.retired_source_items = [
                item for item in queue_data.retired_source_items if item not in revived
            ]
            self.store_sources(queue, queue_data.source_items + revived + source_items)
        source_items = self._queue_data[queue_id].source_items
        queue.is_dynamic = has_dynamic_source(source_items)
        # a queue that just gained or lost its dynamic source resolves smart shuffle differently
        queue.smart_shuffle_active = self.is_smart_shuffle_active(queue)

        if last_item_error is not None and not added_sources and not media_items:
            # nothing the caller asked for survived; report why instead of staying silent,
            # but only after the queue's sources and shuffle have been settled above
            raise last_item_error

        # something the caller asked for made it through: replacing what the queue plays (or
        # starting it afresh, as anything but ADD does on an ended queue) makes it theirs,
        # adding to someone else's queue does not
        if replace_sources or self._starts_afresh(queue_data, option):
            queue_data.userid = playback_userid

        if queue.is_dynamic:
            if replace_sources or added_sources:
                # a queue that just became dynamic, or whose sources this enqueue replaced,
                # (re)builds its upcoming tail into a single bounded, recency-orchestrated mix over
                # ALL sources — existing finite content as materialized TRACKS seed(s), dynamic
                # playlists as DYNAMIC seed(s). A queue that already was dynamic keeps its
                # upcoming items and only gets the share of the added sources mixed in. A
                # play-next insert changes no source, so it leaves the tail untouched.
                owner = (
                    playback_user
                    if queue_data.userid == playback_userid
                    else await resolve_playback_user(self.mass, queue_id)
                )
                # the pool is built for the queue's owner, who may not be the one adding
                with user_auth_context(playback_user_or_stand_in(owner)):
                    if already_dynamic:
                        await self._blend_into_tail(queue_id, added_sources)
                    else:
                        await self._enter_dynamic_mode(queue_id, option)
            # only play-next items are inserted literally; the others are in the pool via their
            # source
            media_items = play_next_items
            if not media_items:
                return
            # fall through: play-next item(s) are inserted after the buffered index below

        # only add valid/available items
        queue_items: list[QueueItem] = [
            build_queue_item(
                queue_id,
                cast("PlayableMediaItemType", resolved.item),
                userid=playback_userid,
                origin=resolved.origin,
            )
            for resolved in media_items
            if resolved.look_up_when_played or can_be_enqueued(resolved.item)
        ]

        if not queue_items:
            raise MediaNotFoundError("No playable items found", translation_key="no_playable_items")

        # playing an album again is a new play of it, so it is credited again
        queue_data.credited_albums.difference_update(
            album.uri for item in queue_items if (album := played_from_album(item))
        )
        await self._enqueue_with_option(
            queue_id,
            queue_items,
            option,
            pin_first=start_item is not None,
            requested_shuffle=shuffle,
        )

    async def _resolve_play_media_entry(
        self, entry: MediaItemType | ItemMapping | str, user: User | None
    ) -> MediaItemType | BrowseFolder:
        """
        Return the media item one entry of a play request plays.

        :param entry: One entry of a play request.
        :param user: The user the playback is for; None for anonymous playback.
        :raises MusicAssistantError: When the entry can not be played, the request then skips it.
        """
        # parse provided uri into a MA MediaItem or Basic QueueItem from URL
        media_item = await self._item_by_uri(entry) if isinstance(entry, str) else entry
        if isinstance(media_item, ItemMapping):
            # Resolve any ItemMapping to its full media item, exactly as the str-uri
            # form above already does. The loader needs the real object: the
            # enqueued/source bookkeeping only accepts full items (so a mapping would
            # otherwise never count as a user-initiated play), and the dynamic check
            # needs details such as a playlist's 'is_dynamic'.
            if media_item.uri is None:
                raise InvalidDataError("ItemMapping has no URI")
            media_item = await self._item_by_uri(media_item.uri)
        if isinstance(media_item, Track) and media_item.provider == EXTERNAL_ID_PROVIDER:
            # it is on no music source yet: the queue looks it up when it loads it, on the
            # music sources of the user it then plays for
            return media_item
        # never enqueue what this user has no music source for; failing here keeps
        # the caller from finding out only when the item is about to be streamed
        self.mass.music.check_item_playable_for_user(media_item, user)
        return media_item

    @guard_single_request
    async def _external_track_on_a_provider(self, item_id: str) -> Track:
        """
        Return the track an external item id names, on a music source of the current user.

        :param item_id: Item id as external_item_id() builds it.
        :raises MediaNotFoundError: None of the user's music sources has the track.
        :raises MusicAssistantError: When the track was not found while a music provider
            or MusicBrainz could not answer.
        """
        return await self.mass.music.tracks.get(
            item_id,
            EXTERNAL_ID_PROVIDER,
            allow_update_metadata=False,
            # playing a track takes no details of its album and artists
            recursive=False,
        )

    async def _item_by_uri(self, uri: str) -> MediaItemType | BrowseFolder:
        """
        Return the media item a uri of a play request names.

        A track known only by an external id is returned as it is known without a lookup:
        in the form it was listed in, or named by its id when no listing was kept.

        :param uri: The uri of one entry of a play request.
        :raises MusicAssistantError: When the uri names nothing that can be played.
        """
        if uri.startswith(f"{EXTERNAL_ID_PROVIDER}://"):
            media_type, _, item_id = await parse_uri(uri)
            if media_type == MediaType.TRACK:
                listed = await self.mass.music.tracks.get_listed_external_item(item_id)
                return listed or external_track_placeholder(item_id)
        return await self.mass.music.get_item_by_uri(uri)

    async def _played_copy(
        self, requested: str | MediaItemType | ItemMapping | BrowseFolder
    ) -> tuple[str, str] | None:
        """
        Return the (provider instance, item id) of the copy a play request names.

        A library item names no copy.

        :param requested: The uri or the item the play request named.
        """
        if isinstance(requested, str):
            _, provider, item_id = await parse_uri(requested)
        else:
            provider, item_id = requested.provider, requested.item_id
        if provider == "library":
            return None
        # a uri can name the service rather than one of its accounts
        if (instance := self.mass.get_provider(provider)) is None:
            return None
        return (instance.instance_id, item_id)

    def _default_enqueue_option(self, media_type: MediaType, queue_id: str) -> QueueOption:
        """
        Return the enqueue option a play request of the given media type uses when it names none.

        An automatic default plays the media without replacing the queue while that queue is
        playing or paused, and replaces it otherwise.

        :param media_type: The media type of the (first) requested item.
        :param queue_id: The queue that plays the request.
        """
        # Radio uses the "live_sources" enqueue default — a live infinite
        # stream where REPLACE is almost always the right semantic. Other
        # media types use their per-type config key.
        if media_type == MediaType.RADIO:
            config_key = CONF_DEFAULT_ENQUEUE_OPTION_LIVE_SOURCES
        else:
            config_key = f"default_enqueue_option_{media_type.value}"
        default = self.get_config_value(config_key, return_type=str)
        if default != ENQUEUE_OPTION_AUTO:
            return QueueOption(default)
        queue = self.get(queue_id)
        if queue is not None and queue.state in (PlaybackState.PLAYING, PlaybackState.PAUSED):
            return QueueOption.PLAY
        return QueueOption.REPLACE

    @staticmethod
    def _starts_afresh(queue_data: PlayerQueueData, option: QueueOption | None) -> bool:
        """Return whether an enqueue starts the queue afresh, as anything but ADD does once it ended."""
        return not queue_data.items or (queue_data.queue.ended and option != QueueOption.ADD)

    async def _enter_dynamic_mode(  # noqa: PLR0915
        self, queue_id: str, option: QueueOption | None
    ) -> None:
        """
        (Re)build a queue's upcoming tail into a single bounded managed pool over all its sources.

        Runs when an enqueue makes a queue dynamic, and when one replaces the sources of a queue
        that stays dynamic. Keeps the current + already-buffered track(s), and for an add or play
        next the play-next picks the player has not reached, drops the rest of the upcoming tail,
        and replaces it with a bounded, recency-orchestrated mix of all the queue's sources
        (finite sources materialized as TRACKS seeds, dynamic playlists as DYNAMIC seeds), so the
        queue stays a fixed-size mix instead of growing by each added source's own batch. Shuffle is
        enabled implicitly: a dynamic queue is always a smart mix.

        :param queue_id: The queue to (re)build the dynamic pool for.
        :param option: The enqueue option that triggered the (re)build. PLAY/REPLACE start playback
            on the rebuilt pool; ADD/NEXT/REPLACE_NEXT stage it without starting playback (behind the
            current/buffered track, or from the front of an idle/empty queue).
        """
        queue_data = self._queue_data[queue_id]
        queue = queue_data.queue
        if (
            len(queue_data.source_items) == 1
            and isinstance(source := queue_data.source_items[0], Playlist)
            and source.is_dynamic
        ):
            async with queue_data.album_refill_lock:
                queue_data.album_start_task = asyncio.current_task()
                try:
                    album_items = await self._media_resolver.get_dynamic_album_items(
                        source, userid=queue_data.userid, queue_id=queue_id
                    )
                    if (
                        self._queue_data.get(queue_id) is not queue_data
                        or len(queue_data.source_items) != 1
                        or queue_data.source_items[0] is not source
                    ):
                        return
                    if album_items is not None:
                        queue.shuffle_enabled = False
                        queue.repeat_mode = RepeatMode.OFF
                        queue.smart_shuffle_active = False
                        await self._enter_dynamic_album_mode(queue_id, option, source, album_items)
                        return
                finally:
                    queue_data.album_start_task = None
        # a dynamic queue is an always-on smart mix; reflect that in the (now locked) shuffle
        # and repeat states
        queue.shuffle_enabled = True
        queue.repeat_mode = RepeatMode.OFF
        queue.smart_shuffle_active = self.is_smart_shuffle_active(queue)
        # rebuild from the buffered position so the already-prepared next track is kept (unless the
        # player can still replace it) and the crossfade isn't disturbed; fall back to the current
        # index (or the front when idle/empty)
        base_index = self.committed_index(queue_id)
        insert_at = 0 if base_index is None else base_index + 1
        if option == QueueOption.REPLACE:
            # A replace is a fresh queue, so the pool takes the place of the old items rather than
            # being appended behind the one that is playing (as PLAY, which shares start_playing,
            # deliberately does). Zeroed so the pool is sized against an empty queue and none of
            # the discarded tracks are held back from it.
            insert_at = 0
        # PLAY/REPLACE start playback on the rebuilt pool; ADD/NEXT/REPLACE_NEXT only stage it and
        # never start playback (an idle/empty queue stays idle on an add, just like the linear path)
        start_playing = option in (QueueOption.PLAY, QueueOption.REPLACE)
        # the options that replace the queue's sources drop the play-next picks with the old tail
        keeps_picks = option in (QueueOption.ADD, QueueOption.NEXT)
        picks = self._play_next_picks(queue_id, insert_at) if keeps_picks else []
        # The pool is sized and deduped against the kept head and picks only (the tail we are
        # discarding must not exclude its own tracks from it). The queue keeps its old items until
        # the pool is in: players keep reading it during the fetch, which can take a while. Player
        # reconciliation is held off meanwhile, so a track change does not start a refill of the
        # tail being replaced. A step (next, previous) that has not played yet holds it off
        # already, and keeps doing so until its item plays.
        step_pending = queue_data.transitioning
        self._set_transitioning(queue_id, True)
        play_action = ExitStack()
        try:
            pool_tracks = await self._fill_rebuilt_pool(
                queue_id, queue_data.items[:insert_at] + picks, start_playing
            )
            if option != QueueOption.REPLACE:
                # the player may have moved on into the old tail during the fetch: what it holds,
                # or has asked for and not received audio of yet, stays, so the pool goes in behind
                # it, without the songs it already holds
                fetched_at = insert_at
                insert_at = self._first_unheld_index(queue_id)
                if keeps_picks:
                    picks = self._play_next_picks(queue_id, insert_at)
                held = [item.media_item for item in queue_data.items[fetched_at:insert_at]]
                held_songs = {
                    key for media_item in held if media_item for key in song_keys(media_item)
                }
                pool_tracks = [
                    resolved
                    for resolved in pool_tracks
                    if resolved.item not in held and held_songs.isdisjoint(song_keys(resolved.item))
                ]
            queue_items = _mixed_in_items(queue_id, pool_tracks, queue_data.userid)
            # kept picks that already fill the pool target leave the mix to the next top-up
            if not queue_items and not picks:
                raise MediaNotFoundError(
                    "No playable items found", translation_key="no_playable_items"
                )
            if start_playing:
                # from the release of the audio it drops until its track plays, a rebuild that
                # starts playback is the queue's own play action
                play_action.enter_context(self._own_play_action(queue_id))
            if option == QueueOption.REPLACE:
                # as on the linear path: end the prewarm of the old next track, release the
                # outgoing audio while its items are still on the queue, and drop the stale
                # position
                self.mass.cancel_task(f"prepare_next_audio_buffer_{queue_id}")
                await self._cleanup_queue_audio_data(queue_id)
                queue.index_in_buffer = None
                queue.ended = False
            discarded = (
                []
                if option == QueueOption.REPLACE
                else [item for item in queue_data.items[insert_at:] if item not in picks]
            )
            if queue_data.next_item_id_preparing in {item.queue_item_id for item in discarded}:
                # a prewarm of an item the swap drops would otherwise go on with the item that
                # takes its place
                self.mass.cancel_task(f"prepare_next_audio_buffer_{queue_id}")
            # the managed pool already interleaved the sources in a recency-aware order; load as-is,
            # in one swap of the items so no reader sees the queue without its tail
            await self.load(
                queue_id,
                picks + queue_items,
                insert_at_index=insert_at,
                keep_remaining=False,
                keep_played=option != QueueOption.REPLACE,
            )
            if start_playing:
                await self._start_queue(queue_id, insert_at)
            else:
                # give an idle/empty queue a current item without starting playback
                self._ensure_current_index(queue_id)
        finally:
            play_action.close()
            if not step_pending:
                self._set_transitioning(queue_id, False)
            if queue_data.retired_source_items:
                # the used-up sources wait for the items and the position the queue ended up with
                self.signal_update(queue_id)
        # the rebuild published its items while the queue was still transitioning, so the player
        # was not told about the upcoming track it replaced
        self.update_next_item_on_player(queue_id)

    async def _enter_dynamic_album_mode(
        self,
        queue_id: str,
        option: QueueOption | None,
        playlist: Playlist,
        resolved: list[ResolvedItem],
    ) -> None:
        """Start the first album selected by a dynamic playlist."""
        queue_data = self._queue_data[queue_id]
        if (
            self._queue_data.get(queue_id) is not queue_data
            or len(queue_data.source_items) != 1
            or queue_data.source_items[0] is not playlist
        ):
            return
        if not resolved:
            raise MediaNotFoundError("No playable items found", translation_key="no_playable_items")
        items = [
            build_queue_item(
                queue_id,
                cast("PlayableMediaItemType", item.item),
                userid=queue_data.userid,
                origin=item.origin,
            )
            for item in resolved
            if item.item.available
        ]
        if not items:
            raise MediaNotFoundError("No playable items found", translation_key="no_playable_items")
        queue_data.credited_albums.difference_update(
            album.uri for item in items if (album := played_from_album(item))
        )
        if queue_data.queue.ended and option in (QueueOption.PLAY, QueueOption.REPLACE_NEXT):
            option = QueueOption.REPLACE
        elif queue_data.queue.ended and option == QueueOption.NEXT:
            self._clear(queue_id, skip_stop=True)
            self._reset_enqueued_media_items(queue_data)
            queue_data.enqueued_media_items.append(playlist)
            self.store_sources(queue_data.queue, [playlist])
            queue_data.queue.is_dynamic = True
            queue_data.queue.smart_shuffle_active = False
        await self._enqueue_with_option(
            queue_id, items, option or QueueOption.REPLACE, keep_remaining_on_play=False
        )

    async def _fill_rebuilt_pool(
        self, queue_id: str, preceding_items: list[QueueItem], start_playing: bool
    ) -> list[ResolvedItem]:
        """
        Return the tracks of a queue's rebuilt managed pool, each with the source it came from.

        A batch that playback starts on does not wait out a music service's rate limit, unless
        it would come back empty without it.

        :param queue_id: The queue whose pool is rebuilt.
        :param preceding_items: The queue items the tracks will be placed behind.
        :param start_playing: Whether playback starts on the batch.
        """
        # the listener waits for the start, which a service's rate limit could hold up for
        # minutes: the first batch takes what it gets right away, the refills wait it out
        with without_rate_limit_waits() if start_playing else nullcontext():
            tracks = await self._managed_pool.fill(
                queue_id, is_initial=False, preceding_items=preceding_items
            )
        if tracks or not start_playing:
            return tracks
        # with nothing to start on, the batch waits the rate limit out after all
        return await self._managed_pool.fill(
            queue_id, is_initial=False, preceding_items=preceding_items
        )

    async def _blend_into_tail(self, queue_id: str, sources: list[MediaItemType]) -> None:
        """
        Mix the share of sources just added to a dynamic queue into its upcoming items.

        The upcoming items all stay, in their order. The new tracks keep their own order and go at
        random places behind the play-next picks and everything the player holds or has asked for.

        :param queue_id: The dynamic queue the sources were added to.
        :param sources: The source items just added, already stored as the queue's sources.
        """
        queue_data = self._queue_data[queue_id]
        # player reconciliation is held off during the fetch, so a track change does not start a
        # refill that hands out the same tracks; a step (next, previous) that has not played yet
        # holds it off already, and keeps doing so until its item plays
        step_pending = queue_data.transitioning
        self._set_transitioning(queue_id, True)
        try:
            tracks = await self._managed_pool.blend(queue_id, sources)
            queue_items = _mixed_in_items(queue_id, tracks, queue_data.userid)
            if not queue_items:
                return
            insert_at = self._first_unheld_index(queue_id)
            if picks := self._play_next_picks(queue_id, insert_at):
                insert_at = queue_data.items.index(picks[-1], insert_at) + 1
            await self.load(
                queue_id,
                interleave_groups([queue_data.items[insert_at:], queue_items]),
                insert_at_index=insert_at,
                keep_remaining=False,
            )
        finally:
            if not step_pending:
                self._set_transitioning(queue_id, False)
            if queue_data.retired_source_items:
                # the used-up sources wait for the items and the position the queue ended up with
                self.signal_update(queue_id)
        # the items were published while the queue was still transitioning, so the player was not
        # told about a new upcoming track
        self.update_next_item_on_player(queue_id)

    def _first_unheld_index(self, queue_id: str) -> int:
        """Return the first queue index behind everything the player holds or has asked for."""
        queue_data = self._queue_data[queue_id]
        base_index = self.committed_index(queue_id)
        insert_at = 0 if base_index is None else base_index + 1
        if queue_data.session_id is not None:
            requested = self.mass.streams.requested_item_ids(queue_id, queue_data.session_id)
            for index in range(len(queue_data.items) - 1, insert_at - 1, -1):
                if queue_data.items[index].queue_item_id in requested:
                    return index + 1
        return insert_at

    def _play_next_picks(self, queue_id: str, start: int) -> list[QueueItem]:
        """
        Return the queue's play-next picks from the given index on, in their queue order.

        The queue forgets the picks it no longer holds there.

        :param queue_id: The queue to read.
        :param start: The first index that counts as upcoming.
        """
        queue_data = self._queue_data[queue_id]
        picks = [
            item
            for item in queue_data.items[start:]
            if item.queue_item_id in queue_data.play_next_item_ids
        ]
        queue_data.play_next_item_ids = {item.queue_item_id for item in picks}
        return picks

    async def _get_similar_tracks(
        self,
        queue_id: str,
        is_initial: bool = False,
        seed_items: list[MediaItemType] | None = None,
    ) -> list[Track]:
        """
        Fetch tracks similar to the given seeds (autoplay's similar/continuation mode).

        :param queue_id: The queue to fetch tracks for.
        :param is_initial: True to interleave the base/seed tracks into the result, False to
            return only similar tracks.
        :param seed_items: Explicit seed items to base the tracks on. Defaults to the queue's
            sources; autoplay passes the enqueued media items instead.
        """
        queue_data = self._queue_data[queue_id]
        queue = queue_data.queue
        # a track that is not looked up yet is left out: as a seed it would cost a lookup
        # of its own, for every such track a refill is seeded with
        queue_track_items: list[Track] = [
            q.media_item
            for q in self._queue_data[queue_id].items
            if isinstance(q.media_item, Track) and q.media_item.provider != EXTERNAL_ID_PROVIDER
        ]
        source_items = [
            item
            for item in (
                seed_items if seed_items is not None else self._queue_data[queue_id].source_items
            )
            if item.provider != EXTERNAL_ID_PROVIDER
        ]
        if not source_items:
            # this may happen during race conditions as this method is called delayed
            return []
        self.logger.info(
            "Fetching similar tracks for queue %s based on: %s",
            queue.display_name,
            ", ".join([x.name for x in source_items]),
        )

        # Steer provider selection to the playback user's own music sources
        allowed, preferred, _ = playback_sources_for(
            self.mass, await resolve_playback_user(self.mass, queue_id)
        )

        # Some providers have very deterministic similar-track algorithms for a single track
        # seed. When continuing from a single track on a refill, seed from the play history
        # instead so the result keeps varying.
        if (
            len(source_items) == 1
            and source_items[0].media_type == MediaType.TRACK
            and not is_initial
            and queue_track_items
        ):
            # Helper samples 5 internally; bound the input.
            seeds: list[MediaItemType] = random.sample(
                queue_track_items, min(len(queue_track_items), 10)
            )
        else:
            seeds = list(source_items)

        radio_prov = self.mass.get_provider("radio_playlist")
        if radio_prov is None:
            return []
        dynamic_tracks = await cast("RadioPlaylistProvider", radio_prov).get_dynamic_tracks(
            seeds,
            include_base_tracks=is_initial,
            target_size=25,
            preferred_provider_instances=preferred or allowed,
        )
        # Drop anything already queued/played, also when queued as another provider's copy
        queued_keys = {key for item in queue_track_items for key in _track_keys(item)}
        tracks = [track for track in dynamic_tracks if queued_keys.isdisjoint(_track_keys(track))]
        if allowed is None:
            return tracks
        # steering is only a preference, so drop what the user has no music source for
        user = await resolve_playback_user(self.mass, queue_id)
        return [track for track in tracks if self.mass.music.is_item_playable_for_user(track, user)]

    async def _abort_superseded_source_buffers(
        self, queue_item: QueueItem, seek_position_ms: int = 0
    ) -> None:
        """
        Abort the still-filling source buffers of other items in the same queue.

        :param queue_item: The queue item that is about to start playing.
        :param seek_position_ms: Position in milliseconds the item starts playing from.
        """
        queue_data = self._queue_data.get(queue_item.queue_id)
        items = tuple(queue_data.items) if queue_data else ()
        successor: QueueItem | None = None
        for index, item in enumerate(items):
            if item.queue_item_id == queue_item.queue_item_id and index + 1 < len(items):
                successor = items[index + 1]
                break
        # the started item keeps its own buffer, and its direct successor keeps the prewarm
        # for the upcoming crossfade unless the aborts below leave the provider without a slot
        spared_item_ids = {queue_item.queue_item_id}
        if successor is not None:
            spared_item_ids.add(successor.queue_item_id)
        for item in items:
            if item.queue_item_id in spared_item_ids:
                continue
            await self._abort_source_buffer(item, queue_item)
        if successor is None:
            return
        # an item that resumes from its own buffer (the reuse check of get_buffer) opens no
        # new source, so the prewarm of its successor has no slot to make room for
        own_buffer = queue_item.streamdetails.buffer if queue_item.streamdetails else None
        if (
            own_buffer is not None
            and not own_buffer.has_error
            and own_buffer.is_valid(seek_position_ms)
        ):
            return
        await self._abort_source_buffer(successor, queue_item, only_when_saturated=True)

    async def _abort_source_buffer(
        self,
        item: QueueItem,
        started_item: QueueItem | None = None,
        only_when_saturated: bool = False,
    ) -> None:
        """
        Cancel one item's still-filling source so its provider stream slot is handed over.

        :param item: The queue item whose source buffer should be aborted.
        :param started_item: The queue item that is about to start playing, if known.
        :param only_when_saturated: Only abort while the provider has no free slot left.
        """
        if item.streamdetails is None:
            return
        audio_buffer = item.streamdetails.buffer
        if audio_buffer is None or not audio_buffer.is_buffering:
            return
        provider = self.mass.get_provider(item.streamdetails.provider, return_unavailable=True)
        if not isinstance(provider, MusicProvider) or provider.max_concurrent_streams is None:
            return
        beneficiary = started_item.name if started_item is not None else "the next track"
        if only_when_saturated:
            if provider.has_available_stream_slot:
                # an abort above already freed a slot, so this prewarm can stay
                return
            self.logger.debug(
                "Aborting the prewarm of %s: %s has no free stream slot left for %s",
                item.name,
                provider.name,
                beneficiary,
            )
        else:
            self.logger.debug(
                "Aborting the source of %s to free a %s stream slot for %s",
                item.name,
                provider.name,
                beneficiary,
            )
        # the cancelled buffer stays attached: it marks the source as aborted for
        # the flow stream's accounting and fails is_valid() for any later reuse
        await audio_buffer.clear()

    async def _start_queue(self, queue_id: str, start_index: int) -> None:
        """Let every plugin prepare the newly enqueued media, then start playing it."""
        for plugin in cast("list[PluginProvider]", self.mass.get_providers(ProviderType.PLUGIN)):
            try:
                await plugin.on_queue_start(queue_id, start_index)
            except Exception:
                # plugin code: a failing plugin must never block playback
                self.logger.exception(
                    "Plugin %s failed to prepare the start of queue %s", plugin.name, queue_id
                )
        await self.play_index(queue_id, start_index)


def _mixed_in_items(
    queue_id: str, tracks: list[ResolvedItem], userid: str | None
) -> list[QueueItem]:
    """
    Build the queue items of the tracks the managed pool picked, leaving out unplayable ones.

    Each item comes from the source its track was picked from and is marked as mixed in.

    :param queue_id: The queue the tracks were picked for.
    :param tracks: The picked tracks, each with the source it came from.
    :param userid: The user the queue plays for.
    """
    queue_items: list[QueueItem] = []
    for resolved in tracks:
        if not can_be_enqueued(resolved.item):
            continue
        queue_item = build_queue_item(
            queue_id,
            cast("PlayableMediaItemType", resolved.item),
            userid=userid,
            origin=resolved.origin,
        )
        queue_item.extra_attributes[ATTR_MIXED_IN] = True
        queue_items.append(queue_item)
    return queue_items


def _track_keys(track: Track) -> set[tuple[str, str]]:
    """Return the (provider instance, item_id) pairs identifying a track across its mappings."""
    return {(track.provider, track.item_id)} | {
        (mapping.provider_instance, mapping.item_id) for mapping in track.provider_mappings
    }
