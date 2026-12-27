"""
The open requests for the streams of a queue, and what they leave behind.

Which responses of a queue are open, so a newer playback session can abort the stale ones, what
the requests for single items ended or served to their end, how much of its flow stream each
player got, the watch over a stream that a player closed, and the hold on a stream that went out
in full until the player played it out.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from functools import partial
from typing import TYPE_CHECKING

from music_assistant_models.enums import PlaybackState
from music_assistant_models.errors import PlayerUnavailableError

from music_assistant.controllers.player_queues.constants import PLAYED_OUT_MARGIN
from music_assistant.controllers.streams.constants import (
    LOST_STREAM_GRACE,
    LOST_STREAM_POLL_SETTLE,
    STREAM_MAX_LEAD_OUT_SECONDS,
)
from music_assistant.controllers.streams.hls_stream import PLAYLIST_NAME

if TYPE_CHECKING:
    from collections.abc import Callable

    from aiohttp import web
    from music_assistant_models.queue_item import QueueItem

    from music_assistant.controllers.player_queues.state import PlayerQueueData
    from music_assistant.controllers.streams.controller import StreamsController
    from music_assistant.models.player_protocol import PlayerProtocol


# request-scoped key under which a per-item stream request records the queue item it resolved to
REQUEST_QUEUE_ITEM_ID = "queue_item_id"


class QueueStreamRequests:
    """The open requests for the streams of a queue, and the records of what they served."""

    def __init__(self, streams: StreamsController) -> None:
        """
        Initialize the queue stream requests.

        :param streams: The streams controller that serves the queue streams.
        """
        self.streams = streams
        self.mass = streams.mass
        # Per queue, the open responses of its streams, single items and flow streams alike,
        # so a session rotation can abort the stale ones: some players (Sonos) sit out their
        # old stream before they load the new session, and a response blocked in a write
        # never notices on its own that its session is gone
        self._open_streams: dict[str, list[tuple[str, web.Request]]] = {}
        # Per queue, the session and the items whose GET requests ended in it since the
        # player last asked for another item, which that next request checks
        self._ended_item_streams: dict[str, tuple[str, set[str]]] = {}
        # Per queue, the session and the items whose audio went out to a player in full in it
        self._items_served_to_end: dict[str, tuple[str, set[str]]] = {}
        # Per player, the path of the flow or radio stream it got last and the bytes sent of it,
        # which a player that lost the connection asks to continue after
        self._stream_bytes_sent: dict[str, tuple[str, int]] = {}

    def register_open_stream(self, queue_id: str, stream_entry: tuple[str, web.Request]) -> None:
        """
        Add a request to the open stream requests of its queue.

        :param queue_id: The queue the request streams.
        :param stream_entry: The playback session the request belongs to, and the request.
        """
        self._open_streams.setdefault(queue_id, []).append(stream_entry)

    def unregister_open_stream(self, queue_id: str, stream_entry: tuple[str, web.Request]) -> None:
        """
        Take an ended request out of the open stream requests of its queue.

        :param queue_id: The queue the request streams.
        :param stream_entry: The registration of the request among the open ones.
        """
        if entries := self._open_streams.get(queue_id):
            with suppress(ValueError):
                entries.remove(stream_entry)
            if not entries:
                del self._open_streams[queue_id]

    def close_superseded_streams(self, queue_id: str, current_session_id: str | None) -> None:
        """
        Abort the open responses of the streams of a queue in sessions it has moved past.

        :param queue_id: The queue whose open responses to check.
        :param current_session_id: The session that owns playback now; every open
            response of another session is aborted.
        """
        for session_id, request in list(self._open_streams.get(queue_id) or []):
            if session_id == current_session_id:
                continue
            # aborted rather than closed: a graceful close waits for the very send
            # buffer the player stopped reading, which is what kept this alive
            if (transport := request.transport) is not None:
                transport.abort()

    def requested_item_ids(self, queue_id: str, session_id: str) -> set[str]:
        """
        Return the ids of the queue items that players have an open GET request for.

        A requested item can still be waiting for its first audio.

        :param queue_id: The queue whose stream requests to look at.
        :param session_id: The playback session the requests must belong to.
        """
        return self._requested_item_ids(queue_id, session_id)

    def end_item_request(
        self,
        request: web.Request,
        queue_data: PlayerQueueData,
        queue_item_id: str,
        stream_entry: tuple[str, web.Request],
        end_item_claim: Callable[[], None] | None,
    ) -> None:
        """
        Let go of what an ended request for a queue item held, and record that it ended.

        :param request: The request of the player.
        :param queue_data: The record of the queue, which tells whether its session still plays.
        :param queue_item_id: The queue item the request asked for.
        :param stream_entry: The registration of the request among the open ones.
        :param end_item_claim: Ends the claim of the request on the item, if it holds one.
        """
        queue_id = request.match_info["queue_id"]
        session_id = request.match_info["session_id"]
        if end_item_claim is not None:
            end_item_claim()
        # read while this request is still registered: only what the player asked for
        # after it tells whether the player moved on from this track
        newer_item_ids = self._requested_item_ids(queue_id, session_id, after=stream_entry)
        self.unregister_open_stream(queue_id, stream_entry)
        if request.method == "GET" and queue_data.session_id == session_id:
            # a request for another track that only comes in later is not open yet to
            # count as newer here, so it finds this one in the record instead
            self._ended_item_ids(queue_id, session_id).add(queue_item_id)
            if queue_item_id not in self._requested_item_ids(queue_id, session_id) and any(
                _opens_new_source(self.mass.player_queues.get_item(queue_id, item_id))
                for item_id in newer_item_ids
            ):
                # the player asked after this one for another track that needs a new source,
                # and nothing streams this one any more: if its source still fills, the
                # player gave up on it and the newer request may wait for its stream slot.
                # Released in the background, so a failing release cannot skip the source
                # teardown after it
                self.mass.create_task(
                    self.mass.player_queues.release_failed_item_source(queue_id, queue_item_id),
                    task_name=f"release_dropped_item_source_{queue_id}",
                )

    async def release_abandoned_item_sources(
        self, queue_id: str, session_id: str, queue_data: PlayerQueueData, queue_item: QueueItem
    ) -> None:
        """
        Release the sources of the tracks a player moved away from to ask for another one.

        These are the track it fetched last, the tracks whose requests ended since it last
        asked for another one and the tracks it hung up on, unless an open request still
        streams them. Nothing is released when the requested track plays from audio it
        already holds, as it then needs no stream slot.

        :param queue_id: The queue the player streams.
        :param session_id: The playback session the player streams in.
        :param queue_data: The queue's server-side record.
        :param queue_item: The queue item the player asks for.
        """
        candidate_ids = set(self._ended_item_ids(queue_id, session_id))
        if queue_data.last_served_item_id is not None:
            candidate_ids.add(queue_data.last_served_item_id)
        # a player that hung up before its first audio left a request that has not ended
        # yet, while its source may already hold the slot
        candidate_ids.update(
            _request_queue_item_id(request)
            for entry_session_id, request in self._open_streams.get(queue_id) or []
            if entry_session_id == session_id
            and request.method == "GET"
            and request.transport is None
        )
        # a request for another track need not mean the player moved past them: a new group
        # leader asks again for the track that plays now, after the old leader fetched the next
        needs_slot = _opens_new_source(queue_item)
        for item_id in candidate_ids:
            # checked anew for every track, as each release suspends while the source stops
            if queue_data.session_id != session_id:
                return
            if item_id in self._requested_item_ids(queue_id, session_id):
                # still, or again, streamed: it keeps its source and stays recorded
                continue
            if not needs_slot and _still_fills(self.mass.player_queues.get_item(queue_id, item_id)):
                # stays recorded, so a later request that needs a slot still finds it
                self._ended_item_ids(queue_id, session_id).add(item_id)
                continue
            self._ended_item_ids(queue_id, session_id).discard(item_id)
            if needs_slot:
                await self.mass.player_queues.release_failed_item_source(queue_id, item_id)

    def mark_served_to_end(self, queue_id: str, session_id: str, queue_item_id: str) -> None:
        """
        Record that all of the audio of a queue item went out to a player.

        :param queue_id: The queue the item belongs to.
        :param session_id: The playback session the item was streamed in; what an earlier
            session recorded is dropped.
        :param queue_item_id: The queue item.
        """
        record = self._items_served_to_end.get(queue_id)
        if record is None or record[0] != session_id:
            record = self._items_served_to_end[queue_id] = (session_id, set())
        record[1].add(queue_item_id)

    def served_to_end(self, queue_id: str, session_id: str, queue_item_id: str) -> bool:
        """
        Return whether all of the audio of a queue item went out to a player in a playback session.

        :param queue_id: The queue the item belongs to.
        :param session_id: The playback session the item was streamed in.
        :param queue_item_id: The queue item.
        """
        record = self._items_served_to_end.get(queue_id)
        return record is not None and record[0] == session_id and queue_item_id in record[1]

    def watch_lost_stream(
        self,
        request: web.Request,
        queue_data: PlayerQueueData,
        session_id: str,
        protocol: PlayerProtocol,
        queue_item_id: str | None = None,
    ) -> None:
        """
        Restart the queue of a stream its player closed, unless the player asks for it again.

        For a stream that does not end by itself. The queue restarts where it plays now when
        the player has no stream of the session open again after LOST_STREAM_GRACE seconds.
        A player that is still connected or was stopped, or a session the queue moved past,
        restarts nothing.

        :param request: The stream request whose response ended.
        :param queue_data: The server-side record of the queue the stream belongs to.
        :param session_id: Stream session the response was opened for.
        :param protocol: The output protocol that requested the stream.
        :param queue_item_id: The item of a single item stream, which only restarts while it
            is still the current item of the queue; None for a flow stream.
        """
        if (
            request.transport is not None
            or queue_data.session_id != session_id
            or (protocol.player and protocol.player.stop_called)
        ):
            return
        queue = queue_data.queue
        player_id = request.match_info["player_id"]
        self.streams.logger.debug(
            "Player %s closed its stream of %s: restarting playback unless it asks for the "
            "stream again within %s seconds",
            protocol.display_name,
            queue.display_name,
            LOST_STREAM_GRACE,
        )
        self.mass.call_later(
            LOST_STREAM_GRACE,
            self._restart_lost_stream_unless_reopened,
            queue.queue_id,
            session_id,
            player_id,
            queue_item_id,
            task_id=f"lost_stream_{queue.queue_id}_{player_id}",
        )

    def restart_lost_stream(self, stream_url: str) -> bool:
        """
        Restart the queue of a stream a player gave up on, at the position that plays now.

        For a player that reports a playback error on a stream it was playing. Only the flow
        stream of the queue's current session restarts, within the queue's restart limit.

        :param stream_url: The URL of the stream the player gave up on.
        :return: Whether the queue restarts.
        """
        flow_url_prefix = f"{self.streams.base_url}/flow/"
        if not stream_url.startswith(flow_url_prefix):
            return False
        # <session_id>/<queue_id>/<queue_item_id>/<player_id>.<fmt>, with the playlist of an
        # HLS stream under it
        url_parts = (
            stream_url.removeprefix(flow_url_prefix).removesuffix(f"/{PLAYLIST_NAME}").split("/")
        )
        if len(url_parts) != 4:
            return False
        session_id, queue_id = url_parts[:2]
        return self.mass.player_queues.restart_lost_flow_stream(queue_id, session_id)

    def stream_bytes_sent(self, player_id: str) -> tuple[str, int] | None:
        """
        Return the path of the flow or radio stream a player got last and the bytes sent of it.

        :param player_id: The id the player requested the stream under.
        """
        return self._stream_bytes_sent.get(player_id)

    def record_stream_bytes_sent(self, player_id: str, path: str, bytes_sent: int) -> None:
        """
        Record how many bytes of a flow or radio stream went out to a player so far.

        :param player_id: The id the player requested the stream under.
        :param path: The path of the stream.
        :param bytes_sent: The bytes sent of it so far.
        """
        self._stream_bytes_sent[player_id] = (path, bytes_sent)

    async def finish_flow_stream(
        self,
        request: web.Request,
        resp: web.StreamResponse,
        queue_id: str,
        session_id: str,
        protocol: PlayerProtocol,
    ) -> None:
        """
        Close a fully served flow stream, giving the player time to drain when it ends the queue.

        :param request: The flow stream request.
        :param resp: The flow stream response, already fully written.
        :param queue_id: Id of the queue the flow stream belongs to.
        :param session_id: Stream session this response was opened for.
        :param protocol: The output protocol that requested the flow stream.
        """
        if self.mass.player_queues.flow_queue_exhausted(queue_id, session_id):
            # the player is still holding audio it has not rendered yet and drops that as
            # soon as the stream ends, so let it play out first.
            # a flow that ends to be restarted right away gets no such grace: there the
            # player should go idle as soon as possible so the next stream can start.
            self.streams.logger.debug(
                "Flow stream for queue %s reached the end of the queue - holding the "
                "connection open (at most %ss) until the player played out its buffer",
                queue_id,
                STREAM_MAX_LEAD_OUT_SECONDS,
            )
            await self._hold_until_played_out(
                request,
                partial(
                    self.mass.player_queues.flow_stream_played_out, queue_id, session_id, protocol
                ),
            )
        # aiohttp derives keep-alive from the request, so the 'Connection: close' we
        # advertise is relayed to the player but never applied to the response itself.
        # Without this the player is left waiting on a stream that already ended.
        resp.force_close()

    async def finish_item_stream(
        self,
        request: web.Request,
        resp: web.StreamResponse,
        queue_data: PlayerQueueData,
        queue_item: QueueItem,
        session_id: str,
        protocol: PlayerProtocol,
    ) -> None:
        """
        Close a fully served single item stream once the player played its audio out.

        :param request: The request of the player.
        :param resp: The response, already fully written.
        :param queue_data: The data of the queue the item belongs to.
        :param queue_item: The queue item the stream carried.
        :param session_id: Stream session this response was opened for.
        :param protocol: The output protocol that requested the stream.
        """
        await self._hold_until_played_out(
            request, partial(self._item_played_out, queue_data, queue_item, session_id, protocol)
        )
        resp.force_close()

    async def _hold_until_played_out(
        self, request: web.Request, played_out: Callable[[], bool]
    ) -> None:
        """
        Wait until the player played out the audio of a fully written stream, or hung up.

        Gives up after `STREAM_MAX_LEAD_OUT_SECONDS`.

        :param request: The request of the player.
        :param played_out: Returns whether the player is done with the audio of the stream.
        """
        for _ in range(STREAM_MAX_LEAD_OUT_SECONDS):
            if request.transport is None or played_out():
                break
            await asyncio.sleep(1)

    def _item_played_out(
        self,
        queue_data: PlayerQueueData,
        queue_item: QueueItem,
        session_id: str,
        protocol: PlayerProtocol,
    ) -> bool:
        """
        Return whether a player is done with the audio of the single item stream of a queue item.

        True once the protocol has played everything the stream sent, and as soon as the queue
        moved on: to another item, a newer session, a pause or a stop.

        :param queue_data: The data of the queue the item belongs to.
        :param queue_item: The queue item the stream carried.
        :param session_id: Stream session the stream was opened for.
        :param protocol: The output protocol that requested the stream.
        """
        queue = queue_data.queue
        if (
            queue_data.session_id != session_id
            or queue.state != PlaybackState.PLAYING
            or queue.current_item is None
            or queue.current_item.queue_item_id != queue_item.queue_item_id
        ):
            return True
        streamed = queue_item.streamdetails.seconds_streamed if queue_item.streamdetails else None
        # both are in the time of the stream (after any speed change), which starts at a seek
        # position
        played = protocol.corrected_elapsed_time or 0
        return played >= (streamed or 0) - PLAYED_OUT_MARGIN

    async def _restart_lost_stream_unless_reopened(
        self, queue_id: str, session_id: str, player_id: str, queue_item_id: str | None = None
    ) -> None:
        """
        Restart a queue whose player lost its stream, unless the player has one open again.

        :param queue_id: The queue the lost stream belongs to.
        :param session_id: Stream session of the lost stream.
        :param player_id: The id the player requested the lost stream under.
        :param queue_item_id: The item of a lost single item stream; None for a flow stream.
        """
        if self._stream_reopened(queue_id, session_id, player_id):
            return
        protocol = self.mass.players.get_output_protocol(player_id)
        if protocol is not None:
            try:
                if protocol.needs_poll:
                    # A player without state events may have been stopped since its last poll.
                    await protocol.poll()
                    await asyncio.sleep(LOST_STREAM_POLL_SETTLE)
                    if self._stream_reopened(queue_id, session_id, player_id):
                        return
                if not await protocol.can_restart_lost_stream():
                    return
            except PlayerUnavailableError:
                self.streams.logger.debug(
                    "Not restarting the lost stream of %s: it is unavailable",
                    protocol.display_name,
                )
                return
            except Exception as err:
                self.streams.logger.warning(
                    "Not restarting the lost stream of %s: checking playback failed: %s",
                    protocol.display_name,
                    err,
                    exc_info=err if self.streams.logger.isEnabledFor(10) else None,
                )
                return
            if self._stream_reopened(queue_id, session_id, player_id):
                return
        self.mass.player_queues.restart_lost_flow_stream(
            queue_id, session_id, only_while_playing=True, queue_item_id=queue_item_id
        )

    def _stream_reopened(self, queue_id: str, session_id: str, player_id: str) -> bool:
        """
        Return whether a player has a stream of a session open again.

        :param queue_id: The queue the stream belongs to.
        :param session_id: Stream session of the stream.
        :param player_id: The id the player requested the stream under.
        """
        return any(
            entry_session_id == session_id
            and request.method == "GET"
            and request.match_info.get("player_id") == player_id
            and request.transport is not None
            for entry_session_id, request in self._open_streams.get(queue_id) or []
        )

    def _requested_item_ids(
        self,
        queue_id: str,
        session_id: str,
        after: tuple[str, web.Request] | None = None,
    ) -> set[str]:
        """
        Return the ids of the queue items that players still have an open GET request for.

        :param queue_id: The queue whose stream requests to look at.
        :param session_id: The playback session the requests must belong to.
        :param after: Only count the requests that came in after this registered one.
        """
        entries = self._open_streams.get(queue_id) or []
        if after is not None:
            entries = entries[entries.index(after) + 1 :] if after in entries else []
        # a request whose player closed the connection no longer counts, even while its
        # handler has yet to notice that on its next write
        return {
            _request_queue_item_id(request)
            for entry_session_id, request in entries
            if entry_session_id == session_id
            and request.method == "GET"
            and request.transport is not None
        }

    def _ended_item_ids(self, queue_id: str, session_id: str) -> set[str]:
        """
        Return the items whose GET requests ended since the player last asked for another one.

        :param queue_id: The queue the requests belong to.
        :param session_id: The playback session the requests belong to; what an earlier
            session recorded is dropped.
        """
        record = self._ended_item_streams.get(queue_id)
        if record is None or record[0] != session_id:
            record = self._ended_item_streams[queue_id] = (session_id, set())
        return record[1]


def _opens_new_source(queue_item: QueueItem | None) -> bool:
    """Return whether playing a queue item needs a new source, and with it a stream slot."""
    streamdetails = queue_item.streamdetails if queue_item is not None else None
    if streamdetails is None or (own_buffer := streamdetails.buffer) is None:
        return True
    # the position a request reads from is not known yet: only a buffer that still holds the
    # item from where its stream starts serves any position the request may ask for
    stream_start_ms = int(streamdetails.seek_position) * 1000
    return not own_buffer.is_playable or not own_buffer.is_valid(stream_start_ms)


def _still_fills(queue_item: QueueItem | None) -> bool:
    """Return whether the source of a queue item still fills its buffer."""
    streamdetails = queue_item.streamdetails if queue_item is not None else None
    own_buffer = streamdetails.buffer if streamdetails is not None else None
    return own_buffer is not None and own_buffer.is_buffering


def _request_queue_item_id(request: web.Request) -> str:
    """Return the queue item a registered stream request plays, however its URL named it."""
    # a request addressed by queue position resolved its item on the way in; the id and
    # flow routes name it in the URL
    return request.get(REQUEST_QUEUE_ITEM_ID) or request.match_info["queue_item_id"]
