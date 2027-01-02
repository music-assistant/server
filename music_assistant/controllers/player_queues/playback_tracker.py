"""
Player-state reconciliation for the Player Queues controller.

Translates a player's reported state into the queue's state: tracks the current index/elapsed time,
detects track changes and end-of-queue, drives the playback-progress reports (and the user-initiated
/ album-credit play-counting), and computes the flow-mode stream index. Owns no per-queue state of
its own; it reads and mutates the controller's `PlayerQueueData` records via its owning controller.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any, cast

from music_assistant_models.enums import (
    EventType,
    MediaType,
    PlaybackState,
    ProviderFeature,
    ProviderType,
)
from music_assistant_models.errors import (
    MusicAssistantError,
    ResourceBusyError,
)
from music_assistant_models.media_items import (
    Album,
    Artist,
    Audiobook,
    ItemMapping,
    MediaItemType,
    Podcast,
    PodcastEpisode,
    Radio,
)
from music_assistant_models.playback_progress_report import MediaItemPlaybackProgressReport

from music_assistant.constants import (
    ATTR_ANNOUNCEMENT_IN_PROGRESS,
    DB_TABLE_LISTENING_SESSIONS,
    PLAYBACK_REPORT_INTERVAL_SECONDS,
    VERBOSE_LOG_LEVEL,
    PlaybackMethod,
)
from music_assistant.controllers.music.favorites import without_disliked_tracks
from music_assistant.controllers.player_queues.base import _PlayerQueuesBase
from music_assistant.controllers.player_queues.constants import (
    END_OF_ITEM_MARGIN,
    FLOW_STARTED_OVER_POSITION,
    PLAYED_TO_END_MARGIN,
    REFILL_DELAY,
    TRACK_BY_TRACK_ADVANCE_DELAY,
)
from music_assistant.controllers.player_queues.helpers import (
    CompareState,
    build_queue_item,
    find_dynamic_source,
    get_current_playback_speed,
    get_playback_speed,
    is_running_low,
    origin_for,
    played_as_part_of_album,
    played_from_album,
)
from music_assistant.controllers.player_queues.state import (
    DetachedPosition,
    ListeningSession,
    ReportedPosition,
    RunningPlay,
)
from music_assistant.controllers.streams.inband_titles import apply_heard_inband_title
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    set_current_user,
    set_impersonated_user,
)
from music_assistant.helpers.compare import compare_item_ids
from music_assistant.helpers.datetime import utc
from music_assistant.helpers.json import serialize_to_json
from music_assistant.helpers.player import get_shown_as
from music_assistant.helpers.provider_access import exact_provider
from music_assistant.helpers.util import get_changed_keys, percentage
from music_assistant.models.music_provider import MusicProvider
from music_assistant.models.player import Player
from music_assistant.models.plugin import PluginProvider

if TYPE_CHECKING:
    from music_assistant_models.media_items import PlayableMediaItemType
    from music_assistant_models.player_queue import PlayerQueue, PlayLogEntry
    from music_assistant_models.queue_item import QueueItem
    from music_assistant_models.streamdetails import StreamDetails, StreamMetadata

    from music_assistant.controllers.player_queues.state import PlayerQueueData, SleepTimerTarget


# media types that never put a queue in the ended state: a live source has no natural end,
# so it going idle means the source stopped and not that the queue ran out (marking it
# ended would strand a later resume)
UNENDABLE_MEDIA_TYPES = (MediaType.RADIO, MediaType.AUDIO_SOURCE)
# a longer silence between player updates means the player stopped reporting (e.g. it went
# offline), not that it kept playing; listening time only credits this much of such a gap
MAX_LISTENING_GAP_SECONDS = PLAYBACK_REPORT_INTERVAL_SECONDS + 5

# the last seconds of a play in which its player can go on to the next play of its item: a
# standard crossfade into that play starts up to 15 seconds before the end, and a player reports
# every few seconds
NEXT_PLAY_WINDOW = 20
# how far the time a player reports can move back, or past the end of its item, within one play
ELAPSED_MARGIN = 2
# how close to the position a seek went to the first report of the player from after it is
SEEK_ARRIVAL_MARGIN = 5
# how long after a seek the player can still report from before it; a seek into the last
# seconds of a play can go on into its next play before the player reports
SEEK_ARRIVAL_TIMEOUT = 10


class PlaybackTrackerMixin(_PlayerQueuesBase):
    """Reconcile a queue's state against its player and drive playback-progress reporting."""

    def is_playing_queue(self, queue_id: str, player: Player) -> bool:
        """
        Return whether the player renders the given queue, as far as the server can tell.

        True when the queue has a stream session and the media the player reports names
        it; a player that reports no usable media counts as rendering the queue when the
        queue is playing.

        :param queue_id: The queue to check against.
        :param player: The player whose reported media is checked.
        """
        queue_data = self._queue_data.get(queue_id)
        if queue_data is None or queue_data.session_id is None:
            return False
        if (reported := self._reported_queue_id(player)) is not None:
            # the player's own report is fresher than the queue state, which follows the
            # player with a delay and can still read idle on the first playing update
            return reported == queue_id
        return queue_data.queue.state == PlaybackState.PLAYING

    def current_play_start(self, queue_id: str) -> float:
        """
        Return the position in the queue's current item that the play its player is in started at.

        :param queue_id: The queue.
        """
        queue_data = self._queue_data[queue_id]
        current_item = queue_data.queue.current_item
        if current_item is None or current_item.streamdetails is None:
            return 0
        if (running_play := self._running_play(queue_data)) is not None:
            return running_play.start
        return current_item.streamdetails.seek_position

    def reported_position(self, queue_id: str) -> ReportedPosition | None:
        """
        Return where the player itself says it is in the queue's current item, as of now.

        The position of the queue counts from the moment the player was asked to play, and only
        follows the player once that is more than a second off. This is for what has to match the
        sound. Right after a seek or a skip it can still be from before that.

        :param queue_id: The queue.
        :return: None while the player reports no position of its own in that item.
        """
        queue_data = self._queue_data[queue_id]
        queue = queue_data.queue
        player = self.mass.players.get_player(self.player_id_for(queue_id))
        if (
            player is None
            or queue.state != PlaybackState.PLAYING
            or queue.current_item is None
            # the player still plays what came before the item, or an announcement
            or queue_data.transitioning
            or player.extra_data.get(ATTR_ANNOUNCEMENT_IN_PROGRESS)
        ):
            return None
        protocol = player.resolve_output_protocol()
        # a group renders through the protocol of its leader
        protocol = protocol.resolve_output_protocol() if protocol is not None else None
        if (
            protocol is None
            or protocol.playback_state != PlaybackState.PLAYING
            # zero is what a player is set to when it is asked to play, before it plays
            or not protocol.elapsed_time
            or (stream_time := protocol.corrected_elapsed_time) is None
        ):
            return None
        speed = get_current_playback_speed(queue)
        # a player that counts in whole seconds is somewhere within the one it reports
        margin = 0.5 if float(protocol.elapsed_time).is_integer() else 0.0
        stream_time += margin
        if queue.flow_mode:
            if queue_data.session_id is None:
                return None
            entry, index, position = self._find_in_flow_stream(queue, stream_time)
            if entry is None or index != queue.current_index:
                return None
        else:
            item_id = self._parse_player_current_item_id(queue_id, player)
            if item_id != queue.current_item.queue_item_id:
                return None
            position = stream_time * speed + self.current_play_start(queue_id)
        return ReportedPosition(position, margin * speed)

    def keep_play_start(self, queue_item: QueueItem, next_start: float) -> None:
        """
        Keep where the play of the queue's current item started, before its next play moves it.

        The plays of an item that repeats itself share its stream details: those start the
        next play once it loads, while the play before it runs on.

        :param queue_item: The item whose stream details move to its next play.
        :param next_start: The position the next play starts at, in seconds.
        """
        queue_data = self._queue_data[queue_item.queue_id]
        current_item = queue_data.queue.current_item
        streamdetails = queue_item.streamdetails
        if (
            queue_data.session_id is None
            or current_item is None
            or current_item.queue_item_id != queue_item.queue_item_id
            or streamdetails is None
            or streamdetails.seek_position == next_start
            # kept already, when the next play loaded before
            or self._running_play(queue_data) is not None
        ):
            return
        queue_data.running_play = RunningPlay(
            queue_data.session_id,
            queue_item.queue_item_id,
            streamdetails.seek_position,
            # the play can have got to its last seconds before its next play loaded
            reached=max(0, queue_data.queue.elapsed_time - streamdetails.seek_position),
        )

    def _update_current_index_from_player(self, queue: PlayerQueue, player: Player) -> bool:
        """
        Update the current item/index/elapsed time on the queue from the player state.

        Returns True if the update was successful, False if the caller should return early.
        """
        queue_id = queue.queue_id
        if (
            queue.active
            and queue.state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
            # a player that stopped for its pause reports nothing of the queue anymore
            and not player.fake_paused
        ):
            # NOTE: If the queue is not playing (yet) we will not update the current index
            # to ensure we keep the previously known current index
            if queue.flow_mode:
                # flow mode active, the player is playing one long stream
                # so we need to calculate the current index and elapsed time
                # (already returned in media-time)
                current_index, elapsed_time = self._get_flow_position(queue, player)
            elif item_id := self._parse_player_current_item_id(queue_id, player):
                # normal mode, the player itself will report the current item
                elapsed_time = player.corrected_elapsed_time or 0
                current_index = self.index_by_id(queue_id, item_id)
            else:
                # this may happen if the player is still transitioning between tracks
                # we ignore this for now and keep the current index as is
                return False

            # get current/next item based on current index
            queue.current_index = current_index
            queue.current_item = current_item = self.get_item(queue_id, current_index)
            queue.next_item = (
                self.get_next_item(queue_id, current_index)
                if current_item and current_index is not None
                else None
            )
            self._set_position_from_player(queue, elapsed_time)

        elif not queue.current_item and queue.current_index is not None:
            current_index = queue.current_index
            queue.current_item = current_item = self.get_item(queue_id, current_index)
            queue.next_item = (
                self.get_next_item(queue_id, current_index)
                if current_item and current_index is not None
                else None
            )
        return True

    def _set_position_from_player(self, queue: PlayerQueue, elapsed_time: float) -> None:
        """Set the position in the current item from the player's elapsed time (flow: media-time)."""
        # convert player's stream-time to media-time and add seek offset (non-flow only;
        # flow mode already returns media-time from _get_flow_position)
        speed = get_current_playback_speed(queue)
        if not queue.flow_mode:
            elapsed_time *= speed
            self._follow_running_play(self._queue_data[queue.queue_id], elapsed_time)
            elapsed_time += self.current_play_start(queue.queue_id)
        queue.elapsed_time = elapsed_time
        queue.elapsed_time_last_updated = time.time()
        queue.playback_speed = speed

    def _running_play(self, queue_data: PlayerQueueData) -> RunningPlay | None:
        """
        Return the play that runs on while the next play of its item loaded, if it still plays.

        :param queue_data: The data of the queue.
        """
        running_play = queue_data.running_play
        current_item = queue_data.queue.current_item
        if (
            running_play is None
            or running_play.session_id != queue_data.session_id
            or current_item is None
            or running_play.queue_item_id != current_item.queue_item_id
        ):
            return None
        return running_play

    def _seek_running_play(self, queue_data: PlayerQueueData, position_in_play: float) -> None:
        """
        Let a seek within the play that runs on set how far that play got.

        Until the player reports the position the seek went to, or some seconds passed, its
        reports can be from before the seek: those do not end the play.

        :param queue_data: The data of the queue.
        :param position_in_play: The position the seek goes to, from the start of the play.
        """
        if (running_play := self._running_play(queue_data)) is not None:
            queue_data.running_play = running_play._replace(
                reached=position_in_play,
                seek_target=position_in_play,
                seek_time=time.monotonic(),
            )

    def _follow_running_play(self, queue_data: PlayerQueueData, elapsed_time: float) -> None:
        """
        Follow the play that runs on while the next play of its item loaded, until that one plays.

        The player counts the time of every play from 0: once it counts back from the last
        seconds of the play, it plays the next one.

        :param queue_data: The data of the queue.
        :param elapsed_time: The time the player reports in its current play, in media time.
        """
        if queue_data.running_play is None:
            return
        current_item = queue_data.queue.current_item
        if (running_play := self._running_play(queue_data)) is None or current_item is None:
            queue_data.running_play = None
            return
        duration = current_item.duration or 0
        if running_play.start + elapsed_time > duration + ELAPSED_MARGIN:
            queue_data.running_play = None
            return
        if running_play.seek_target is not None:
            if abs(elapsed_time - running_play.seek_target) <= SEEK_ARRIVAL_MARGIN:
                # the player got to where the seek went; it can land a bit before it
                queue_data.running_play = running_play._replace(
                    reached=min(elapsed_time, running_play.reached), seek_target=None
                )
                return
            if time.monotonic() - running_play.seek_time <= SEEK_ARRIVAL_TIMEOUT:
                # a report from before the seek
                return
            running_play = running_play._replace(seek_target=None)
            queue_data.running_play = running_play
        reached_its_end = running_play.reached >= duration - running_play.start - NEXT_PLAY_WINDOW
        if reached_its_end and elapsed_time < running_play.reached - ELAPSED_MARGIN:
            queue_data.running_play = None
        elif elapsed_time > running_play.reached:
            queue_data.running_play = running_play._replace(reached=elapsed_time)

    def _update_queue_from_player(
        self,
        player: Player,
    ) -> None:
        """Update the Queue when the player state changed."""
        queue_id = self.queue_id_for(player.player_id)
        queue_data = self._queue_data[queue_id]
        queue = queue_data.queue

        # basic properties
        queue.display_name = player.name
        queue.available = player.available
        queue.smart_fades_active = self.mass.streams.is_smart_fades_active(queue)
        queue.smart_shuffle_active = self.is_smart_shuffle_active(queue)
        queue.items = len(self._queue_data[queue_id].items)

        was_paused = queue.state == PlaybackState.PAUSED
        prev_flow_entry = queue_data.flow_log_entry_playing
        queue.state = (
            player.playback_state or PlaybackState.IDLE if queue.active else PlaybackState.IDLE
        )
        if (
            queue.state == PlaybackState.PAUSED
            and not was_paused
            and not queue_data.own_play_action
        ):
            # a paused queue hands its stream slot over instead of keeping one reserved; a play
            # action of the queue still plays its track and keeps it
            self._end_stream_slot_reservations(queue_id)
        # update current item/index from player report
        if not self._update_current_index_from_player(queue, player):
            return

        output_player_ids = self._get_output_player_ids(player)

        # basic throttle: do not send state changed events if queue did not actually change
        prev_state = self._previous_compare_state(queue_id)
        last_playing_elapsed_time = _last_playing_elapsed_time(
            queue, queue_data, prev_state, prev_flow_entry
        )
        new_state = _new_compare_state(
            queue_id, queue, last_playing_elapsed_time, output_player_ids
        )
        changed_keys = get_changed_keys(dict(prev_state), dict(new_state))
        with suppress(KeyError):
            changed_keys.remove("next_item_id")
        with suppress(KeyError):
            changed_keys.remove("last_playing_elapsed_time")

        # store the new state
        if queue.active:
            self._queue_data[queue_id].prev_state = new_state
        else:
            self._queue_data[queue_id].prev_state = None
        if queue.state != PlaybackState.IDLE:
            queue_data.played_session_id = queue_data.started_session_id

        # a player that goes offline changes none of the keys
        self._update_listening_session(queue)

        # a playing stream's metadata is its own clock: it must refresh even on a player whose
        # position stands still, so this runs before the early return below
        self._refresh_stream_metadata(queue)

        # return early if nothing changed
        if len(changed_keys) == 0:
            return

        self._signal_queue_changes(
            queue_id, queue, prev_state, new_state, changed_keys, output_player_ids
        )

        # handle sending a playback progress report
        # we do this every 30 seconds or when the state changes
        if (
            changed_keys.intersection({"state", "current_item_id"})
            or int(queue.elapsed_time) % PLAYBACK_REPORT_INTERVAL_SECONDS == 0
        ):
            self._handle_playback_progress_report(queue, prev_state, new_state)
            if prev_state["current_item_id"] not in (None, new_state["current_item_id"]):
                # the report above was the previous item's, the streaming provider also
                # learns at once that the next one started
                self._handle_playback_progress_report(
                    queue, new_state, new_state, record_play=False
                )

        # stop at the point a sleep timer waits for, before the end of queue check below reads
        # a stopped queue as one that ran out of items
        self._handle_sleep_timer(queue, prev_state, new_state)

        if "state" in changed_keys and queue.state == PlaybackState.PLAYING:
            queue_data.halted_by_command = False
        # check if the player stopped at the end of an item or of the queue
        if "state" in changed_keys and queue.state == PlaybackState.IDLE:
            self._handle_end_of_queue(queue, prev_state, new_state)

        # refill the queue (dynamic mode or autoplay) when running low on tracks, and keep the
        # Smart Fades ordering ahead of playback
        if "current_item_id" in changed_keys:
            self._refill_after_item_change(queue_id, queue)

    def _previous_compare_state(self, queue_id: str) -> CompareState:
        """Return the queue state stored at the previous update, or an idle one."""
        return self._queue_data[queue_id].prev_state or CompareState(
            queue_id=queue_id,
            state=PlaybackState.IDLE,
            current_item_id=None,
            next_item_id=None,
            current_item=None,
            elapsed_time=0,
            last_playing_elapsed_time=0,
            stream_title=None,
            codec_type=None,
            output_player_ids=None,
        )

    def _move_position_in_item(self, queue_data: PlayerQueueData, position: int) -> None:
        """Let a position the current item moved to replace the one it last played at."""
        prev_state = queue_data.prev_state
        current_item = queue_data.queue.current_item
        if (
            prev_state
            and current_item
            and prev_state["current_item_id"] == current_item.queue_item_id
        ):
            prev_state["last_playing_elapsed_time"] = position

    def _signal_queue_changes(
        self,
        queue_id: str,
        queue: PlayerQueue,
        prev_state: CompareState,
        new_state: CompareState,
        changed_keys: set[str],
        output_player_ids: set[str],
    ) -> None:
        """Tell listeners and the audio processing what changed in the queue state."""
        # signal update and store state
        send_update = True
        if changed_keys == {"elapsed_time"}:
            # only elapsed time changed, do not send full queue update
            send_update = False
            prev_time = prev_state.get("elapsed_time") or 0
            cur_time = new_state.get("elapsed_time") or 0
            if abs(cur_time - prev_time) > 2:
                # send dedicated event for time updates when seeking
                self.mass.signal_event(
                    EventType.QUEUE_TIME_UPDATED,
                    object_id=queue_id,
                    data=queue.elapsed_time,
                )
                # also signal update to the player itself so it can update its current_media
                self.mass.players.trigger_player_update(self.player_id_for(queue_id))

        processing_update_sent = False
        if "output_player_ids" in changed_keys:
            processing_update_sent = self.mass.streams.audio_processing.retain_outputs(
                queue_id,
                output_player_ids,
            )
        if send_update and not processing_update_sent:
            self.signal_update(queue_id)

    def _refresh_stream_metadata(self, queue: PlayerQueue) -> None:
        """Apply a heard in-band title and ask the provider for fresh stream metadata when due."""
        if queue.state != PlaybackState.PLAYING:
            return
        current_item = queue.current_item
        if current_item is None or (streamdetails := current_item.streamdetails) is None:
            return
        if streamdetails.stream_metadata_update_callback is None:
            return
        # handle updating stream_metadata if needed
        if apply_heard_inband_title(streamdetails, queue.corrected_elapsed_time):
            # the listener reached a new song, the provider shows it now
            streamdetails.stream_metadata_last_updated = None
        if (
            streamdetails.stream_metadata_last_updated is not None
            and time.time() - streamdetails.stream_metadata_last_updated
            < streamdetails.stream_metadata_update_interval
        ):
            return
        streamdetails.stream_metadata_last_updated = time.time()
        self.mass.create_task(self._ask_stream_provider_for_metadata(queue, streamdetails))

    async def _ask_stream_provider_for_metadata(
        self, queue: PlayerQueue, streamdetails: StreamDetails
    ) -> None:
        """
        Ask the provider of a stream for fresh now-playing info and publish a changed answer.

        :param queue: The queue that plays the stream.
        :param streamdetails: The stream details whose provider answers.
        """
        assert streamdetails.stream_metadata_update_callback is not None  # for type checking
        shown = _shown_stream_metadata(streamdetails.stream_metadata)
        await streamdetails.stream_metadata_update_callback(
            streamdetails, int(queue.corrected_elapsed_time)
        )
        if _shown_stream_metadata(streamdetails.stream_metadata) != shown:
            # clients only learn about the new song through a queue update
            self.signal_update(queue.queue_id)

    def _refill_after_item_change(self, queue_id: str, queue: PlayerQueue) -> None:
        """Release unneeded audio, refill a queue running low, keep its shuffle order ahead."""
        self.release_unneeded_audio(queue_id)
        if queue.is_dynamic and is_running_low(queue):
            # a dynamic queue tops up its bounded managed pool from its (dynamic + finite) sources
            task_id = f"fill_dynamic_tracks_{queue_id}"
            self.mass.call_later(REFILL_DELAY, self._fill_dynamic_tracks, queue_id, task_id=task_id)
        else:
            # autoplay appends whatever continues the queue's last item (more music, the
            # next podcast episode/audiobook, or nothing at all)
            self._schedule_autoplay_fill(queue_id)
        if queue.shuffle_enabled:
            self._smart_shuffle.schedule_next_batch(queue)

    def _get_output_player_ids(self, player: Player) -> set[str]:
        """Return destination player IDs represented in the processing chain."""
        output_player_ids = {player.player_id}
        for member_id in player.group_members:
            member = self.mass.players.get_player_or_protocol_player(member_id)
            output_player_ids.add(member.player_id if member else member_id)
        return output_player_ids

    def _get_flow_queue_stream_index(
        self, queue: PlayerQueue, player: Player
    ) -> tuple[int | None, float]:
        """
        Calculate current queue index and current track elapsed time when flow mode is active.

        The player reports cumulative stream-time (post-atempo). The returned
        track elapsed time is in media-time, scaled by the current item's
        playback_speed when we hit the active entry.
        """
        queue_data = self._queue_data[queue.queue_id]
        elapsed_time_queue_total = _flow_stream_elapsed_time(queue_data, player)
        if queue.current_index is None and not queue_data.flow_mode_stream_log:
            return queue.current_index, queue.elapsed_time
        playing_entry, queue_index, track_time = self._find_in_flow_stream(
            queue, elapsed_time_queue_total
        )
        if not self._position_is_reliable(player):
            # if the player is not playing, we can't be sure that the elapsed time is correct
            # so we just return the queue index and the elapsed time
            return queue.current_index, queue.elapsed_time
        queue_data.flow_log_entry_playing = playing_entry
        return queue_index, track_time

    def _find_in_flow_stream(
        self, queue: PlayerQueue, elapsed_time_queue_total: float
    ) -> tuple[PlayLogEntry | None, int | None, float]:
        """
        Find the item that is heard at a moment of the queue's flow stream.

        :param queue: The queue that plays the stream.
        :param elapsed_time_queue_total: The moment, in seconds of the stream.
        :return: The playlog entry, the index in the queue and the position in the item in
            media-time.
        """
        # For each track that has been streamed/buffered to the player,
        # a playlog entry will be created with the queue item id
        # and the amount of seconds streamed. We traverse the playlog to figure
        # out where we are in the queue, accounting for actual streamed
        # seconds (and not duration) and skipped seconds. If a track has been repeated,
        # it will simply be in the playlog multiple times.
        played_time = 0.0
        queue_index: int | None = queue.current_index or 0
        track_time = 0.0
        playing_entry: PlayLogEntry | None = None
        flow_log = self._queue_data[queue.queue_id].flow_mode_stream_log
        for log_index, play_log_entry in enumerate(flow_log):
            # seconds_streamed is bytes-derived stream-time, so the boundary check
            # doesn't need a speed factor. Normally only the still-streaming tail entry
            # has seconds_streamed=None (we'll break inside it before the sentinel
            # matters); an abandoned probe entry is the exception, handled below.
            if play_log_entry.seconds_streamed is not None:
                # NOTE: 'seconds_streamed' can be 0 if there was a stream error
                entry_stream_duration = play_log_entry.seconds_streamed
            elif log_index < len(flow_log) - 1:
                # Some players open the same flow URL several times while probing the
                # stream. A probe can leave an unfinished entry behind before the
                # connection that actually plays the audio appends the next entry.
                # Recover the completed stream duration from the shared QueueItem;
                # treating this non-tail entry as the active sentinel would pin the
                # queue to the previous track and let elapsed time overflow its duration.
                stale_queue_item = self.get_item(queue.queue_id, play_log_entry.queue_item_id)
                if (
                    stale_queue_item
                    and stale_queue_item.streamdetails
                    and stale_queue_item.streamdetails.seconds_streamed is not None
                ):
                    entry_stream_duration = stale_queue_item.streamdetails.seconds_streamed
                else:
                    entry_stream_duration = 0
            else:
                entry_stream_duration = 3600 * 24 * 7
            # a player can run past the end of a fully streamed flow before it reports idle,
            # that position stays at the end of the last entry
            if elapsed_time_queue_total > (entry_stream_duration + played_time) and log_index < (
                len(flow_log) - 1
            ):
                # total elapsed time is more than (streamed) track duration
                # this track has been fully played, move on.
                played_time += entry_stream_duration
            else:
                # no more seconds left to divide, this is our track
                # account for any seeking by adding the skipped/seeked seconds
                playing_entry = play_log_entry
                queue_index = self.index_by_id(queue.queue_id, play_log_entry.queue_item_id)
                queue_item = self.get_item(queue.queue_id, queue_index)
                if queue_item and queue_item.streamdetails:
                    track_sec_skipped = queue_item.streamdetails.seek_position
                else:
                    track_sec_skipped = 0
                # Each repeat shares a QueueItem, but buffered audio from the previous
                # playback still needs the offset captured before the repeat was loaded.
                if play_log_entry.seek_position is not None:
                    track_sec_skipped = play_log_entry.seek_position
                # stream-time within this entry, scaled to media-time using the
                # speed of the entry we broke on (queue.current_item may still be
                # the previous entry during a transition)
                entry_speed = get_playback_speed(queue_item)
                stream_pos_in_item = min(
                    elapsed_time_queue_total - played_time, entry_stream_duration
                )
                track_time = track_sec_skipped + stream_pos_in_item * entry_speed
                break
        return playing_entry, queue_index, track_time

    def _keep_detached_position(self, queue_data: PlayerQueueData, player: Player) -> None:
        """
        Keep where a player is in the flow stream, to count on from when it reports no position.

        :param queue_data: The data of the queue of the player.
        :param player: The player, on a detach before its state is updated for it.
        """
        session_id = queue_data.session_id
        if session_id is None or not queue_data.queue.flow_mode:
            return
        position = queue_data.detached_position
        if position is not None and position.session_id != session_id:
            position = None
        now = time.time()
        elapsed_time = player.corrected_elapsed_time
        if position is not None and (
            elapsed_time is None or player.playback_state != PlaybackState.PLAYING
        ):
            # what a player that does not play reports can be from long before it paused
            elapsed_time = position.elapsed_time
            if not position.paused:
                elapsed_time += now - position.elapsed_time_last_updated
        if elapsed_time is not None:
            paused = player.playback_state == PlaybackState.PAUSED
            queue_data.detached_position = DetachedPosition(session_id, elapsed_time, now, paused)

    def _get_flow_position(self, queue: PlayerQueue, player: Player) -> tuple[int | None, float]:
        """Return the queue index and elapsed time the player's flow stream position maps to."""
        if self._queue_data[queue.queue_id].session_id is None:
            # without a session the queue has no flow stream a report could be a position in
            return queue.current_index, queue.elapsed_time
        self._keep_detached_position(self._queue_data[queue.queue_id], player)
        current_index, elapsed_time = self._get_flow_queue_stream_index(queue, player)
        if self._flow_started_over(queue, player, current_index):
            return queue.current_index, queue.elapsed_time
        return current_index, elapsed_time

    def _flow_started_over(
        self, queue: PlayerQueue, player: Player, reported_index: int | None
    ) -> bool:
        """Return whether the player plays its fully streamed flow again, sticky per session."""
        queue_data = self._queue_data[queue.queue_id]
        session_id = queue_data.session_id
        if session_id is None or queue_data.flow_buffer_completed != session_id:
            return False
        if queue_data.flow_started_over == session_id:
            return True
        if (
            _flow_stream_elapsed_time(queue_data, player) >= FLOW_STARTED_OVER_POSITION
            or reported_index is None
            or queue.current_index is None
            or reported_index >= queue.current_index
        ):
            return False
        # a player that treats the flow stream as a radio station plays it again from 0 s
        # once it ran out, before its request for more of it fails
        self.logger.debug(
            "%s started the flow stream over after it ended, keeping the queue where it was",
            queue.display_name,
        )
        queue_data.flow_started_over = session_id
        return True

    @staticmethod
    def _position_is_reliable(player: Player) -> bool:
        """Return if the player's elapsed time is its real position."""
        playback_state = player.playback_state
        if playback_state == PlaybackState.PLAYING:
            return True
        if playback_state != PlaybackState.PAUSED:
            return False
        protocol = player.resolve_output_protocol()
        return protocol is not None and protocol.paused_position_reliable

    def _parse_player_current_item_id(self, queue_id: str, player: Player) -> str | None:
        """Parse QueueItem ID from Player's current url."""
        protocol_player = player.resolve_output_protocol()
        if protocol_player is None or not protocol_player.current_media:
            # YES, we use the current_media of the protocol on purpose here because we need
            # the raw metadata
            return None
        # prefer queue_id and queue_item_id within the current media
        if (
            protocol_player.current_media.source_id == queue_id
            and protocol_player.current_media.queue_item_id
        ):
            current_item_id = protocol_player.current_media.queue_item_id
            # After a queue replace, the player may still report the removed item.
            # Ignore it to preserve the new queue position.
            if self.get_item(queue_id, current_item_id):
                return current_item_id
            return None
        # special case for sonos players
        if protocol_player.current_media.uri and protocol_player.current_media.uri.startswith(
            f"mass:{queue_id}"
        ):
            current_item_id = (
                protocol_player.current_media.queue_item_id
                or protocol_player.current_media.uri.split(":")[-1]
            )
            if self.get_item(queue_id, current_item_id):
                return current_item_id
            return None
        # try to extract the item id from a mass stream url
        # URL format: {base_url}/{mode}/{session_id}/{queue_id}/{queue_item_id}/{player_id}.{fmt}
        base_url = self.mass.streams.base_url
        if (
            protocol_player.current_media.uri
            and base_url
            and protocol_player.current_media.uri.startswith(base_url)
        ):
            path_parts = protocol_player.current_media.uri[len(base_url) :].strip("/").split("/")
            # the path holds mode, session_id, queue_id, queue_item_id and player_id.fmt
            # a stream of a superseded session, which a player can still report for a moment
            # after a new load (e.g. after Next), says nothing about the current item
            if len(path_parts) >= 5 and path_parts[1] == self._queue_data[queue_id].session_id:
                current_item_id = path_parts[3]
                if self.get_item(queue_id, current_item_id):
                    return current_item_id

        return None

    def _reported_queue_id(self, player: Player) -> str | None:
        """Return the known queue the player's reported media names, if it names one."""
        protocol_player = player.resolve_output_protocol()
        if protocol_player is None or not (current_media := protocol_player.current_media):
            return None
        candidates: list[str | None] = [current_media.source_id]
        uri = current_media.uri or ""
        if uri.startswith("mass:"):
            # the sonos container id: mass:{queue_id}[:{queue_item_id}]
            candidates.append(uri.split(":")[1])
        base_url = self.mass.streams.base_url
        if base_url and uri.startswith(base_url):
            path_parts = uri[len(base_url) :].strip("/").split("/")
            # the path holds mode, session_id, queue_id, queue_item_id and player_id.fmt
            if len(path_parts) >= 5:
                candidates.append(path_parts[2])
        # only a queue this server has can be evidence; anything else is unknown media
        return next((x for x in candidates if x and x in self._queue_data), None)

    def _handle_end_of_queue(
        self, queue: PlayerQueue, prev_state: CompareState, new_state: CompareState
    ) -> None:
        """Advance or settle a queue whose player went idle at the end of an item."""
        queue_data = self._queue_data[queue.queue_id]
        # check if queue state changed to stopped (from playing/paused to idle)
        if not (
            prev_state["state"] in (PlaybackState.PLAYING, PlaybackState.PAUSED)
            and new_state["state"] == PlaybackState.IDLE
        ):
            return
        sleep_timer_stopped_target = queue_data.sleep_timer_stopped_target
        queue_data.sleep_timer_stopped_target = None
        if queue_data.halted_by_command and sleep_timer_stopped_target is None:
            # a pause or a stop is not the end of the queue; the stop of a sleep timer is handled
            # below, as it ends playback at the point the timer waited for
            return
        if self._handle_idle_with_next_item(queue, prev_state, sleep_timer_stopped_target):
            return
        # check if we had a previous item playing
        if prev_state["current_item_id"] is None:
            return
        if prev_state["current_item_id"] not in queue_data.served_item_ids:
            # the player stopped on an item it never received audio for (one from its own cached
            # copy of the queue that the stream server then refused): it did not reach the end of
            # the queue, so the queue must stay where it is and remain resumable
            return
        if (
            player := self.mass.players.get_player(self.player_id_for(queue.queue_id))
        ) and player.offline_by_power_control:
            # it was switched off, so it did not reach the end of the queue either
            return

        # retrieve prev_item here so it's available to _settle_or_resume_delayed
        # regardless of which code path (flow mode or non-flow mode) creates the task
        prev_item = prev_state["current_item"]

        if prev_item is not None and prev_item.media_type in UNENDABLE_MEDIA_TYPES:
            return

        # the check belongs to the playback that went idle here, which is not the session that
        # started last when a play started before its player was seen idle
        session_id = queue_data.played_session_id

        # all checks passed, we stopped playback at the last (or single) track of the queue
        # now determine if the item was fully played before settling/resuming

        # For flow mode, check if the last track was fully streamed using the stream log
        # This is more reliable than elapsed_time which can be reset/incorrect
        if queue.flow_mode and queue_data.flow_mode_stream_log:
            last_log_entry = queue_data.flow_mode_stream_log[-1]
            if last_log_entry.seconds_streamed is not None:
                # Guard: if a next item (e.g. a radio that caused the flow stream to break
                # out early) is already queued, the queue_buffer_completed path
                # (_resume_on_idle) is responsible for starting it. Creating
                # _settle_or_resume_delayed here would race with that restart and could
                # incorrectly settle the queue or trigger a double play_index call.
                if queue.current_index is not None and self.get_next_item(
                    queue.queue_id, queue.current_index
                ):
                    return
                self.mass.create_task(
                    self._settle_or_resume_delayed(
                        queue, queue_data, prev_item, session_id, sleep_timer_stopped_target
                    ),
                    task_name=f"settle_or_resume_{queue.queue_id}",
                    task_id=f"settle_or_resume_{queue.queue_id}",
                    abort_existing=True,
                )
            return

        # For non-flow mode, use prev_state values since queue state may have been updated/reset
        if prev_item and (streamdetails := prev_item.streamdetails):
            duration = streamdetails.duration or prev_item.duration or 24 * 3600
        elif prev_item:
            duration = prev_item.duration or 24 * 3600
        else:
            # No current item means player has already cleared it, safe to settle the queue
            self.mass.create_task(
                self._settle_or_resume_delayed(
                    queue, queue_data, prev_item, session_id, sleep_timer_stopped_target
                ),
                task_name=f"settle_or_resume_{queue.queue_id}",
                task_id=f"settle_or_resume_{queue.queue_id}",
                abort_existing=True,
            )
            return

        # use last_playing_elapsed_time which preserves the elapsed time from when the player
        # was still playing (before transitioning to idle where elapsed_time may be reset to 0)
        seconds_played = int(prev_state["last_playing_elapsed_time"])
        # debounce this a bit to make sure we're not settling the queue by accident
        # only settle if the last track was played to near completion (within 5 seconds of end)
        if seconds_played >= (duration or 3600) - END_OF_ITEM_MARGIN:
            self.mass.create_task(
                self._settle_or_resume_delayed(
                    queue, queue_data, prev_item, session_id, sleep_timer_stopped_target
                ),
                task_name=f"settle_or_resume_{queue.queue_id}",
                task_id=f"settle_or_resume_{queue.queue_id}",
                abort_existing=True,
            )

    def _handle_idle_with_next_item(
        self,
        queue: PlayerQueue,
        prev_state: CompareState,
        sleep_timer_stopped_target: SleepTimerTarget | None,
    ) -> bool:
        """Handle an idle player whose queue still has a next item; False when it has none."""
        # check if no more items in the queue (next_item should be None at end of queue)
        if queue.next_item is not None:
            if (
                sleep_timer_stopped_target is not None
                and (stopped_item := queue.current_item) is not None
                and stopped_item.queue_item_id == sleep_timer_stopped_target.queue_item_id
                and sleep_timer_stopped_target.stop_position >= (stopped_item.duration or 0)
                and (next_index := self.index_by_id(queue.queue_id, queue.next_item.queue_item_id))
                is not None
            ):
                # the sleep timer stopped at the end of the item: playing on starts the next one
                queue.current_index = next_index
                queue.current_item = queue.next_item
                queue.next_item = self.get_next_item(queue.queue_id, next_index)
                queue.elapsed_time = 0
                queue.elapsed_time_last_updated = time.time()
                queue.resume_pos = 0
            elif sleep_timer_stopped_target is None:
                self._schedule_end_of_item_advance(queue, prev_state)
            return True
        return False

    async def _settle_or_resume_delayed(
        self,
        queue: PlayerQueue,
        queue_data: PlayerQueueData,
        prev_item: QueueItem | None,
        session_id: str | None,
        sleep_timer_stopped_target: SleepTimerTarget | None,
    ) -> None:
        """Play on when items arrived or a dynamic source refills the ended queue, else end it."""
        if sleep_timer_stopped_target is not None:
            # the sleep timer ended playback here: nothing resumes or refills the queue
            self._finish_queue(queue, prev_item)
            return
        for _ in range(5):
            await asyncio.sleep(1)
            if not await self._still_at_its_end(queue, queue_data, session_id):
                return
            if queue.next_item is not None:
                return
            # check the actual queue items list for newly added items
            # queue.next_item may be stale as it's only updated during PLAYING/PAUSED
            if queue.current_index is not None and (
                next_item := self.get_next_item(queue.queue_id, queue.current_index)
            ):
                next_index = self.index_by_id(queue.queue_id, next_item.queue_item_id)
                if next_index is not None:
                    self.logger.info(
                        "Items added to queue while idle, resuming playback for %s",
                        queue.display_name,
                    )
                    with self.mass.players.without_member_power_on():
                        await self.play_index(queue.queue_id, next_index)
                return
        if await self._continue_from_dynamic_source(queue, queue_data, session_id):
            return
        if await self._still_at_its_end(queue, queue_data, session_id):
            self._finish_queue(queue, prev_item)

    async def _continue_from_dynamic_source(
        self, queue: PlayerQueue, queue_data: PlayerQueueData, session_id: str | None
    ) -> bool:
        """Play on from the queue's dynamic source; False when the queue still has to settle."""
        # If the queue was started from a dynamic source, fetch fresh tracks and continue.
        dynamic_source = find_dynamic_source(queue_data)
        if dynamic_source is not None:
            try:
                # Restore the queue owner's user context so provider filters and
                # per-user logic (e.g. smart playlist dedup) are respected during
                # this background refill, mirroring _fill_dynamic_tracks.
                playback_user = (
                    await self.mass.webserver.auth.get_user(queue_data.userid)
                    if queue_data.userid
                    else None
                )
                set_current_user(playback_user)
                # the refill runs as the owner, not as a user the scheduling call impersonated
                set_impersonated_user(None)
                dynamic_tracks = await self._media_resolver.get_dynamic_source_tracks(
                    dynamic_source
                )
                dynamic_tracks = await without_disliked_tracks(
                    self.mass, queue_data.userid, dynamic_tracks
                )
                if not await self._still_at_its_end(queue, queue_data, session_id):
                    return True
                if dynamic_tracks:
                    queue_items = [
                        build_queue_item(
                            queue.queue_id,
                            x,
                            userid=queue_data.userid,
                            origin=origin_for(dynamic_source, x),
                        )
                        for x in dynamic_tracks
                        if x.available
                    ]
                    if queue_items:
                        cur_index = queue.current_index or 0
                        await self.load(
                            queue.queue_id,
                            queue_items,
                            insert_at_index=cur_index + 1,
                            keep_remaining=False,
                            keep_played=True,
                            shuffle=False,
                        )
                        if queue.current_index is not None and (
                            next_item := self.get_next_item(queue.queue_id, queue.current_index)
                        ):
                            next_index = self.index_by_id(queue.queue_id, next_item.queue_item_id)
                            if next_index is not None:
                                with self.mass.players.without_member_power_on():
                                    await self.play_index(queue.queue_id, next_index)
                                return True
            except MusicAssistantError as err:
                self.logger.warning(
                    "Failed to refresh dynamic source %s for queue %s: %s",
                    getattr(dynamic_source, "name", repr(dynamic_source)),
                    queue.display_name,
                    err,
                )
        return False

    async def _still_at_its_end(
        self, queue: PlayerQueue, queue_data: PlayerQueueData, session_id: str | None
    ) -> bool:
        """Return whether the queue still stands idle where the given playback ended."""
        # a command that holds the player (a play action that starts the queue, a stop) is
        # done first; a player that stays busy keeps its queue as it is
        try:
            async with self.mass.players.get_group_and_player_lock(
                self.player_id_for(queue.queue_id)
            ):
                pass
        except ResourceBusyError:
            return False
        if self._queue_data.get(queue.queue_id) is not queue_data:
            # the queue was removed or re-registered
            return False
        if queue.state != PlaybackState.IDLE:
            return False
        if queue_data.started_session_id != session_id:
            # a play started since, which has the queue also while its player does not
            # report that it plays yet, and when a stop ended it before that
            return False
        return not self._switched_off(queue)

    def _switched_off(self, queue: PlayerQueue) -> bool:
        """Return whether the player of the queue was switched off at its power control."""
        # a player switched off meanwhile is not powered on again to continue playback
        player = self.mass.players.get_player(self.player_id_for(queue.queue_id))
        return player is not None and player.offline_by_power_control

    def _finish_queue(self, queue: PlayerQueue, prev_item: QueueItem | None) -> None:
        """
        Settle a queue that has nothing left to play, based on the item it ended on.

        :param queue: The queue that ran out of items.
        :param prev_item: The item the queue was playing when it went idle, if it is still known.
        """
        queue_data = self._queue_data.get(queue.queue_id)
        # prev_item is gone when the player dropped its current item before we got here; the
        # queue's last item is the one that finished, so fall back to that
        ending_item = prev_item or (
            queue_data.items[-1] if queue_data and queue_data.items else None
        )
        if ending_item is not None and ending_item.media_type in UNENDABLE_MEDIA_TYPES:
            # normally caught before the debounce; reachable only when prev_item was lost
            return
        self.logger.info("End of queue reached for %s, marking it as ended", queue.display_name)
        self.mark_ended(queue.queue_id)

    def _update_listening_session(self, queue: PlayerQueue) -> None:
        """Record the wall-clock time an audiobook, podcast or radio plays for the item's user."""
        queue_data = self._queue_data[queue.queue_id]
        now = time.time()
        # an offline player can keep reporting that it plays
        playing_item = (
            queue.current_item if queue.state == PlaybackState.PLAYING and queue.available else None
        )
        # a player can name an item it never received audio for
        if playing_item and playing_item.queue_item_id not in queue_data.served_item_ids:
            playing_item = None
        media_item = playing_item.media_item if playing_item else None
        listened_item: Audiobook | Podcast | Radio | ItemMapping | None = None
        if isinstance(media_item, Audiobook | Radio):
            listened_item = media_item
        elif isinstance(media_item, PodcastEpisode):
            # episodes count for their podcast, so the episodes played in a row form one session
            listened_item = media_item.podcast
        if session := queue_data.listening_session:
            ended = (
                playing_item is None
                or listened_item is None
                or listened_item.uri != session.listened_item.uri
                or playing_item.userid != session.userid
                # a session stays within one hour, so the statistics count it in its own hour
                or now // 3600 != session.started_at // 3600
            )
            # a clock set back takes no time off
            session.seconds += max(0, min(now - session.last_seen_at, MAX_LISTENING_GAP_SECONDS))
            session.last_seen_at = now
            if session.seconds >= 1 and (
                ended or now - session.last_written_at >= PLAYBACK_REPORT_INTERVAL_SECONDS
            ):
                session.last_written_at = now
                credited_item = session.listened_item
                self.mass.create_task(
                    self._store_listening_session(
                        {
                            "item_id": credited_item.item_id,
                            "provider": credited_item.provider,
                            "media_type": credited_item.media_type.value,
                            "userid": session.userid,
                            "queue_id": queue.queue_id,
                            "timestamp": session.started_at,
                            "seconds": int(session.seconds),
                            "name": credited_item.name,
                            "image": serialize_to_json(credited_item.image.to_dict())
                            if credited_item.image
                            else None,
                        },
                    )
                )
            if ended:
                queue_data.listening_session = None
        if (
            queue_data.listening_session is None
            and playing_item
            and listened_item
            and playing_item.userid
        ):
            queue_data.listening_session = ListeningSession(
                listened_item=listened_item,
                userid=playing_item.userid,
                started_at=now,
                last_seen_at=now,
                last_written_at=now,
            )

    async def _store_listening_session(self, session_row: dict[str, Any]) -> None:
        # a queue item outlives the user who added it
        if await self.mass.webserver.auth.get_user(session_row["userid"]):
            await self.mass.music.database.upsert(DB_TABLE_LISTENING_SESSIONS, session_row)

    def _schedule_end_of_item_advance(self, queue: PlayerQueue, prev_state: CompareState) -> None:
        """
        Start the next item after a while when the player stopped at the end of the one it played.

        For a player that plays track by track, and for one that plays from its own queue when
        its protocol asks for it (see `end_of_item_advance_delay`).

        :param queue: The queue whose player went idle while a next item is pending.
        :param prev_state: The state of the queue while its player still played.
        """
        queue_id = queue.queue_id
        queue_data = self._queue_data[queue_id]
        item = prev_state["current_item"]
        # the playback that went idle, which neither a stop nor a play replaced since
        session_id = queue_data.played_session_id
        if (
            prev_state["state"] != PlaybackState.PLAYING
            or item is None
            or item.media_type in UNENDABLE_MEDIA_TYPES
            or session_id is None
            or session_id != queue_data.session_id
            or (delay := self._end_of_item_advance_delay(queue)) is None
            or not self.mass.streams.served_to_end(queue_id, session_id, item.queue_item_id)
        ):
            return
        length = (item.streamdetails.duration if item.streamdetails else None) or item.duration
        if length and prev_state["last_playing_elapsed_time"] < length - END_OF_ITEM_MARGIN:
            # stopped before its end with all of its audio in hand
            return
        self.mass.create_task(
            self._advance_past_ended_item(queue, item.queue_item_id, session_id, delay),
            task_name=f"advance_past_ended_item_{queue_id}",
            task_id=f"advance_past_ended_item_{queue_id}",
            abort_existing=True,
        )

    async def _advance_past_ended_item(
        self, queue: PlayerQueue, item_id: str, session_id: str, delay: float
    ) -> None:
        """
        Play the item after the given one, when the player still stands at its end after a while.

        :param queue: The queue the item belongs to.
        :param item_id: The queue item the player stopped at the end of.
        :param session_id: The playback session the item played in.
        :param delay: Seconds the player gets to play on by itself.
        """
        queue_id = queue.queue_id
        queue_data = self._queue_data[queue_id]
        await asyncio.sleep(delay)
        # a command that holds the player (a play action, a stop) is done first
        try:
            async with self.mass.players.get_group_and_player_lock(self.player_id_for(queue_id)):
                pass
        except ResourceBusyError:
            return
        if (
            self._queue_data.get(queue_id) is not queue_data
            or queue.state != PlaybackState.IDLE
            or queue_data.halted_by_command
            or queue_data.session_id != session_id
            or queue.current_item is None
            or queue.current_item.queue_item_id != item_id
            or self._end_of_item_advance_delay(queue) is None
            or (next_item := self.get_next_item(queue_id, item_id)) is None
            or (next_index := self.index_by_id(queue_id, next_item.queue_item_id)) is None
        ):
            return
        self.logger.info(
            "%s stopped at the end of %s, starting the next item",
            queue.display_name,
            queue.current_item.name,
        )
        with self.mass.players.without_member_power_on():
            await self.play_index(queue_id, next_index)

    def _end_of_item_advance_delay(self, queue: PlayerQueue) -> float | None:
        """
        Return the seconds the player of a queue gets to play on by itself after an item ended.

        None when the queue leaves its player alone: the player moves on without the queue (see
        `end_of_item_advance_delay` and `requests_next_item`), or does not play the queue by
        itself right now.

        :param queue: The queue.
        """
        player = self.mass.players.get_player(self.player_id_for(queue.queue_id))
        if (
            player is None
            or not queue.active
            or queue.flow_mode
            or player.offline_by_power_control
            # a member of a group plays the queue of that group
            or player.synced_to is not None
            or player.active_group is not None
            # a group whose leader plays its stream moves on with the protocol of that leader
            or (protocol := self.get_playback_protocol(queue.queue_id)) is None
            or protocol.requests_next_item
        ):
            return None
        if protocol.playback_method is PlaybackMethod.TRACK_BY_TRACK:
            return TRACK_BY_TRACK_ADVANCE_DELAY
        if protocol.playback_method is PlaybackMethod.PLAYER_QUEUE:
            return protocol.end_of_item_advance_delay
        return None

    def _handle_playback_progress_report(
        self,
        queue: PlayerQueue,
        prev_state: CompareState,
        new_state: CompareState,
        record_play: bool = True,
    ) -> None:
        """
        Handle playback progress report.

        :param queue: The queue whose playback progressed.
        :param prev_state: The queue state before this update.
        :param new_state: The queue state after this update.
        :param record_play: False when the item does not count as played: no play is recorded,
            only the provider that streamed the item and the scrobblers hear about it.
        """
        queue_data = self._queue_data[queue.queue_id]
        # detect change in current index to report that a item has been played
        prev_item_id = prev_state["current_item_id"]
        cur_item_id = new_state["current_item_id"]
        if prev_item_id is None and cur_item_id is None:
            return

        is_current_item, item_to_report, seconds_played = self._pick_item_to_report(
            queue, prev_state, new_state, prev_item_id, cur_item_id
        )

        if not item_to_report:
            return  # guard against invalid items

        if not (media_item := item_to_report.media_item):
            # only report on media items
            return
        assert media_item.uri is not None  # uri is set in __post_init__

        has_stream_error = bool(
            item_to_report.streamdetails and item_to_report.streamdetails.stream_error
        )
        if has_stream_error:
            # an item that had a stream error is not recorded as played, but the provider that
            # streamed it still learns that its playback ended
            record_play = False

        if item_to_report.queue_item_id not in queue_data.served_item_ids:
            # the player named an item it never received audio for (one from its own cached
            # copy of the queue that the stream server then refused): nothing of it has played,
            # whatever position the player reports for it
            return

        duration, record_play, fully_played, percentage_played = self._judge_play(
            queue_data,
            item_to_report,
            is_current_item,
            seconds_played,
            prev_state,
            new_state,
            record_play,
        )

        is_playing = is_current_item and queue.state == PlaybackState.PLAYING
        if is_playing and isinstance(media_item, Audiobook | PodcastEpisode):
            # one rewind per pause: a stream that restarts from here on is not a resume
            media_item.resume_position_timestamp = None

        if record_play and self.logger.isEnabledFor(VERBOSE_LOG_LEVEL):
            self.logger.debug(
                "%s %s '%s' (%s) - Fully played: %s - Progress: %s (%s/%ss)",
                queue.display_name,
                "is playing" if is_playing else "played",
                item_to_report.name,
                item_to_report.uri,
                fully_played,
                f"{percentage_played}%",
                seconds_played,
                duration,
            )
        # add entry to playlog - this also handles resume of podcasts/audiobooks
        if record_play and self._should_mark_played(
            queue.queue_id, item_to_report.queue_item_id, fully_played, is_playing
        ):
            self._record_play(
                queue,
                queue_data,
                item_to_report,
                media_item,
                fully_played,
                seconds_played,
                is_playing,
            )

        album: Album | ItemMapping | None = getattr(media_item, "album", None)
        artists: list[Artist | ItemMapping] = getattr(media_item, "artists", [])
        artists_names = [a.name for a in artists]
        report = MediaItemPlaybackProgressReport(
            uri=media_item.uri,
            media_type=media_item.media_type,
            name=media_item.name,
            version=getattr(media_item, "version", None),
            artist=(
                getattr(media_item, "artist_str", None) or artists_names[0]
                if artists_names
                else None
            ),
            artists=artists_names,
            artist_mbids=[a.mbid for a in artists if a.mbid] if artists else None,
            album=album.name if album else None,
            album_mbid=album.mbid if album else None,
            album_artist=(album.artist_str if isinstance(album, Album) else None),
            album_artist_mbids=(
                [a.mbid for a in album.artists if a.mbid] if isinstance(album, Album) else None
            ),
            image_url=(
                self.mass.metadata.get_image_url(
                    item_to_report.media_item.image, prefer_proxy=False
                )
                if item_to_report.media_item.image
                else None
            ),
            duration=duration,
            mbid=(getattr(media_item, "mbid", None)),
            seconds_played=seconds_played,
            fully_played=fully_played,
            is_playing=is_playing,
            userid=item_to_report.userid,
            player_id=self.player_id_for(queue.queue_id),
        )
        if record_play:
            # signal 'media item played' event for external clients (e.g. Home Assistant)
            self.mass.signal_event(
                EventType.MEDIA_ITEM_PLAYED,
                object_id=media_item.uri,
                data=report,
            )

        stopped_playing = (
            prev_state["state"] == PlaybackState.PLAYING
            and new_state["state"] != PlaybackState.PLAYING
        )
        # A newly active, not-yet-fully-played item also needs an immediate report for
        # now-playing updates, and a transition out of playing needs one so displays can
        # clear it even before 5s elapsed. Keep fully-played reports on the existing
        # record_play path: short tracks can meet the completion threshold at position zero.
        report_is_due = record_play or (
            ((is_playing and not has_stream_error) or stopped_playing) and not fully_played
        )
        # a scrobbler can show what plays, so it only hears of a hidden item once that ended
        is_finished_play = fully_played and not is_playing
        if report_is_due and (is_finished_play or not get_shown_as(item_to_report)):
            self._report_to_scrobblers(report)
        state = (
            queue.state
            if is_current_item and queue.state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
            else PlaybackState.IDLE
        )
        self._report_to_streaming_provider(item_to_report, report, state)

    def _pick_item_to_report(
        self,
        queue: PlayerQueue,
        prev_state: CompareState,
        new_state: CompareState,
        prev_item_id: str | None,
        cur_item_id: str | None,
    ) -> tuple[bool, QueueItem | None, int]:
        """Return whether the report is on the current item, the item and its position."""
        if prev_item_id is not None and prev_item_id != cur_item_id:
            # we have a new item, so we need report the previous one
            is_current_item = False
            item_to_report = prev_state["current_item"]
            seconds_played = int(prev_state["last_playing_elapsed_time"])
        else:
            # report on current item
            is_current_item = True
            item_to_report = self.get_item(queue.queue_id, cur_item_id) or new_state["current_item"]
            if new_state["state"] == PlaybackState.PLAYING:
                seconds_played = int(new_state["elapsed_time"])
            else:
                # a player may reset its position on pause/stop, never report less than it played
                seconds_played = max(
                    int(new_state["elapsed_time"]), int(new_state["last_playing_elapsed_time"])
                )
        return is_current_item, item_to_report, seconds_played

    def _judge_play(
        self,
        queue_data: PlayerQueueData,
        item_to_report: QueueItem,
        is_current_item: bool,
        seconds_played: int,
        prev_state: CompareState,
        new_state: CompareState,
        record_play: bool,
    ) -> tuple[float, bool, bool, int]:
        """Return the length, record play, fully played and percentage played for the item."""
        # a preloaded item is only probed once it actually streams
        self._apply_probed_duration(item_to_report)

        if item_to_report.streamdetails and item_to_report.streamdetails.duration:
            duration = item_to_report.streamdetails.duration
        else:
            duration = item_to_report.duration or 3 * 3600

        # a short item can end before a position past the floor below was ever reported. It played
        # to its end when no load started a session since it was served and the queue moved on itself
        played_to_end = (
            seconds_played >= duration - PLAYED_TO_END_MARGIN
            and queue_data.served_item_ids[item_to_report.queue_item_id]
            == queue_data.started_session_id
            and (
                new_state["state"] == PlaybackState.PLAYING
                if not is_current_item
                else new_state["state"] == PlaybackState.IDLE and not queue_data.halted_by_command
            )
        )
        if seconds_played < 5 and not played_to_end:
            # ignore items that have been played less than 5 seconds
            # this also filters out a bounce effect where the previous item
            # gets reported with 0 elapsed seconds after a new item starts playing
            record_play = False

        if (
            prev_state.get("state") != PlaybackState.PLAYING.value
            and not duration < PLAYBACK_REPORT_INTERVAL_SECONDS
        ):
            # Do not report when resuming from idle or paused.
            # (unless track has less seconds than PLAYBACK_REPORT_INTERVAL_SECONDS).
            # Handles edge case: Queue still holds an audiobook/ podcast, and is paused/ idle.
            # Audiobook is continued outside of MA. Then playback of another media item is
            # started in MA on that queue. This triggers a progress report with the old position
            # overwriting the newest one.
            # We still want to report when transitioning to pause or idle.
            record_play = False

        # determine if item is fully played
        # for podcasts and audiobooks we account for the last 60 seconds
        percentage_played = percentage(seconds_played, duration)
        if played_to_end:
            fully_played = True
        elif not is_current_item and item_to_report.media_type in (
            MediaType.AUDIOBOOK,
            MediaType.PODCAST_EPISODE,
        ):
            fully_played = seconds_played >= duration - 60
        elif not is_current_item:
            # 90% of the track must be played to be considered fully played
            fully_played = percentage_played >= 90
        else:
            fully_played = seconds_played >= duration - 10
        return duration, record_play, fully_played, percentage_played

    def _record_play(
        self,
        queue: PlayerQueue,
        queue_data: PlayerQueueData,
        item_to_report: QueueItem,
        media_item: PlayableMediaItemType,
        fully_played: bool,
        seconds_played: int,
        is_playing: bool,
    ) -> None:
        """Add the play to the playlog, keep a book or episode resume point, credit its album."""
        self.mass.create_task(
            self.mass.music.mark_item_played(
                media_item,
                fully_played=fully_played,
                seconds_played=seconds_played,
                is_playing=is_playing,
                userid=item_to_report.userid,
                queue_id=queue.queue_id,
                user_initiated=self._is_user_initiated_play(queue_data, media_item),
                playback_speed=get_playback_speed(item_to_report)
                if item_to_report.media_type in (MediaType.AUDIOBOOK, MediaType.PODCAST_EPISODE)
                else None,
            )
        )
        if isinstance(media_item, Audiobook | PodcastEpisode) and not is_playing:
            # a later pass over the queue resumes from this, not from the enqueue-time bookmark
            media_item.fully_played = fully_played
            media_item.resume_position_ms = 0 if fully_played else seconds_played * 1000
            media_item.resume_position_timestamp = utc()
            queue_data.items_cache_dirty = True
        if fully_played and not is_playing:
            if credit_album := self._claim_album_credit(queue_data, item_to_report):
                self.mass.create_task(
                    self._mark_album_played(
                        credit_album, media_item, queue_data, item_to_report.userid
                    )
                )

    def _report_to_scrobblers(self, report: MediaItemPlaybackProgressReport) -> None:
        """Hand a playback progress report to every loaded scrobbler plugin."""
        if self.mass.closing:
            return
        for scrobbler in self.mass.get_providers_supporting_feature(
            ProviderFeature.SCROBBLE, priority=(ProviderType.PLUGIN,)
        ):
            if not isinstance(scrobbler, PluginProvider):
                # the lookup returns plugins only; this narrows the type for mypy
                continue
            if scrobbler.unloading:
                # its clients may already be torn down
                continue
            # one task per plugin, so a slow or failing scrobbler never holds up the others
            self.mass.create_task(scrobbler.on_media_item_played(report))

    def _report_to_streaming_provider(
        self, item: QueueItem, report: MediaItemPlaybackProgressReport, state: PlaybackState
    ) -> None:
        """Hand a playback progress report to the music provider that streamed the item."""
        if self.mass.closing or not (streamdetails := item.streamdetails):
            return
        # never another account of the same service, which did not stream the item
        music_prov = exact_provider(self.mass, streamdetails.provider)
        if not isinstance(music_prov, MusicProvider) or music_prov.unloading:
            return
        self.mass.create_task(music_prov.on_playback_progress(report, streamdetails.item_id, state))

    def _claim_album_credit(
        self, queue_data: PlayerQueueData, queue_item: QueueItem
    ) -> Album | ItemMapping | None:
        """
        Claim the album play this track credits, or None when there is nothing to credit.

        Only a track played from an album, or from the album's own folder, is eligible (not one
        a mix picked from it), and only the first of the album's tracks to complete, so an album
        play is credited once however its tracks ended up ordered in the queue. Claiming marks
        the album as credited on this queue, so a second call for it returns None until the
        album is played again.

        :param queue_data: The queue the track played on.
        :param queue_item: The queue item of the track that played to the end.
        """
        album = played_as_part_of_album(queue_item)
        if album is None or album.uri in queue_data.credited_albums:
            return None
        # a credit only matters while tracks of its album are on the queue
        queue_data.credited_albums.intersection_update(
            queued.uri for item in queue_data.items if (queued := played_from_album(item))
        )
        queue_data.credited_albums.add(cast("str", album.uri))
        # credit the library album the track carries when it is this album, so the play lands
        # on the row an explicit library play writes instead of a second provider-scoped one
        track_album = getattr(queue_item.media_item, "album", None)
        if isinstance(track_album, Album) and compare_item_ids(track_album, album):
            return track_album
        return album

    def _is_user_initiated_play(
        self, queue_data: PlayerQueueData, media_item: MediaItemType
    ) -> bool:
        """Return whether a played item was explicitly chosen by the user."""
        # a played item is reported in its library shape while the enqueued item may still be
        # the provider one it was picked from. The media type is compared alongside it because
        # the library numbers each type from one, so ids collide freely across types.
        return any(
            item.media_type == media_item.media_type and compare_item_ids(item, media_item)
            for item in queue_data.enqueued_media_items
        )

    async def _mark_album_played(
        self,
        album: Album | ItemMapping,
        track: MediaItemType,
        queue_data: PlayerQueueData,
        userid: str | None,
    ) -> None:
        """Mark an album played, skipping artists already credited via its track."""
        self.logger.debug(
            "Credited album '%s' as played (triggered by track '%s')", album.name, track.name
        )
        skip = await self.mass.music.resolve_library_artist_ids(getattr(track, "artists", []))
        await self.mass.music.mark_item_played(
            album,
            userid=userid,
            queue_id=queue_data.queue.queue_id,
            user_initiated=True,
            skip_artist_ids=list(skip),
        )

    def _should_mark_played(
        self, queue_id: str, queue_item_id: str, fully_played: bool, is_playing: bool
    ) -> bool:
        """
        Return whether this playback report should be forwarded to ``mark_item_played``.

        :param queue_id: The id of the queue the report belongs to.
        :param queue_item_id: The id of the queue item being reported.
        :param fully_played: Whether the item was played to completion.
        :param is_playing: Whether the item is still playing.
        """
        queue_data = self._queue_data[queue_id]
        if fully_played and not is_playing:
            # the final queue track is reported twice at end-of-queue; skip the duplicate
            # so a completed play is only counted once
            if queue_data.last_counted_play == queue_item_id:
                return False
            queue_data.last_counted_play = queue_item_id
            return True
        # a not-fully-played report for the same item means it restarted (e.g. on repeat),
        # so re-arm the guard to count its next completion
        if not fully_played and queue_data.last_counted_play == queue_item_id:
            queue_data.last_counted_play = None
        return True


def _flow_stream_elapsed_time(queue_data: PlayerQueueData, player: Player) -> float:
    """
    Return how far the player is in the flow stream, in seconds.

    :param queue_data: The data of the queue that plays the stream.
    :param player: The player of that queue.
    """
    if (elapsed_time := player.corrected_elapsed_time) is not None:
        return elapsed_time
    position = queue_data.detached_position
    if position is None or position.session_id != queue_data.session_id:
        return 0
    return position.elapsed_time


def _last_playing_elapsed_time(
    queue: PlayerQueue,
    queue_data: PlayerQueueData,
    prev_state: CompareState,
    prev_flow_entry: PlayLogEntry | None,
) -> int:
    """Return the position in the current item the queue last played at."""
    # update last_playing_elapsed_time only when the player is actively playing
    # use corrected_elapsed_time which accounts for time since last update
    # this preserves the last known elapsed time when transitioning to idle/paused
    prev_playing_elapsed = prev_state["last_playing_elapsed_time"]
    prev_item_id = prev_state["current_item_id"]
    current_item_id = queue.current_item.queue_item_id if queue.current_item else None
    if queue.state == PlaybackState.PLAYING:
        current_elapsed = int(queue.corrected_elapsed_time)
        if current_item_id != prev_item_id or (
            # a repeating item starts its next pass within the same flow stream
            queue.flow_mode and queue_data.flow_log_entry_playing is not prev_flow_entry
        ):
            # new track started, reset the elapsed time tracker
            last_playing_elapsed_time = current_elapsed
        else:
            # same track, use the max of current and previous to handle timing issues
            last_playing_elapsed_time = max(current_elapsed, prev_playing_elapsed)
    elif current_item_id != prev_item_id:
        # the item changed while not playing (e.g. a position correction into another
        # track): the previous item's position is no resume position for this one
        last_playing_elapsed_time = int(queue.elapsed_time)
    else:
        last_playing_elapsed_time = prev_playing_elapsed
    return last_playing_elapsed_time


def _shown_stream_metadata(metadata: StreamMetadata | None) -> tuple[Any, ...] | None:
    """Return the values of a stream's metadata that clients show, for change detection."""
    # the elapsed fields shift on every refresh and are no new song
    if metadata is None:
        return None
    return (
        metadata.title,
        metadata.artist,
        metadata.album,
        metadata.image_url,
        metadata.duration,
        metadata.description,
        metadata.uri,
    )


def _new_compare_state(
    queue_id: str,
    queue: PlayerQueue,
    last_playing_elapsed_time: int,
    output_player_ids: set[str],
) -> CompareState:
    """Return the state of the queue to compare the next update against."""
    return CompareState(
        queue_id=queue_id,
        state=queue.state,
        current_item_id=queue.current_item.queue_item_id if queue.current_item else None,
        next_item_id=queue.next_item.queue_item_id if queue.next_item else None,
        current_item=queue.current_item,
        elapsed_time=int(queue.elapsed_time),
        last_playing_elapsed_time=last_playing_elapsed_time,
        stream_title=(
            queue.current_item.streamdetails.stream_title
            if queue.current_item and queue.current_item.streamdetails
            else None
        ),
        codec_type=(
            queue.current_item.streamdetails.audio_format.codec_type
            if queue.current_item and queue.current_item.streamdetails
            else None
        ),
        output_player_ids=sorted(output_player_ids),
    )
