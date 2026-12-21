"""Sticky per-queue AI DJ for AI Radio."""
# mypy: disable-error-code=attr-defined

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

import aiofiles
from music_assistant_models.enums import EventType, PlaybackState
from music_assistant_models.errors import InvalidDataError

from music_assistant.controllers.player_queues.constants import QUEUE_ID_PATTERN
from music_assistant.helpers.json import async_json_loads, json_loads

from .constants import (
    ATTR_AIRED_AT,
    ATTR_GAP_NEXT_ID,
    ATTR_QUEUE_DJ,
    ATTR_SECTION_IDS,
    ATTR_SESSION_ID,
    ATTR_SLOT_WHEN,
    DJ_PLAN_AHEAD_TRACKS,
    EVENT_QUEUE_DJ_UPDATED,
    FALLBACK_TRACK_SECONDS,
    RENDER_COOLDOWN_SECONDS,
    TRANSLATION_OWNER,
)
from .helpers import check_player_access, has_player_access
from .models import DJQueueState, PlannedSection

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant_models.event import MassEvent
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem

    from music_assistant.mass import MusicAssistant

QUEUE_PAGE_SIZE = 500
# how far back the per hour guard of a section looks
GUARD_WINDOW_SECONDS = 3600
# song position of a break that aired outside the queue as it stands, far enough back that
# the songs guard never holds on it
AIRED_ELSEWHERE_SONG = -1_000_000

# result of one splice attempt. only "gap_gone" leaves its gap unserved: a gap that already
# holds a clip is served, and one that slipped behind the player can never be served again
DJSpliceOutcome = Literal["injected", "gap_gone", "too_close", "occupied"]


class AIRadioQueueDJMixin:
    """Mixin managing sticky queue DJ state and clip injection."""

    if TYPE_CHECKING:
        mass: MusicAssistant
        logger: logging.Logger
        _hosts: dict[str, dict[str, Any]]
        _stations: dict[str, dict[str, Any]]
        _dj_queues: dict[str, DJQueueState]
        _armed_show_queues: dict[str, str]
        _sections: dict[str, dict[str, Any]]
        _dj_file: Path
        _dj_lock: asyncio.Lock
        _unloading: bool

        def _station_id_from_source_uri(self, uri: str | None) -> str | None: ...

        def _render_ahead(self, queue_id: str) -> None: ...

    async def set_queue_dj(self, queue_id: str, host_id: str | None) -> dict[str, dict[str, str]]:
        """
        Enable, switch or disable the sticky AI DJ on a queue.

        :param queue_id: The queue to change.
        :param host_id: The host to enable, or None to disable.
        :return: The DJ status of every queue after the change, by player.
        :raises InvalidCommand: When enabling a host that talks over the start of the next track
            while the playback method of the queue's player does not mix one track into the next.
        """
        queue_id = str(queue_id).strip()
        if not queue_id:
            raise InvalidDataError("queue_id is required")
        check_player_access(self.mass.player_queues.player_id_for(queue_id))
        if host_id is not None:
            host_id = str(host_id).strip()
            if self._host_posts(host_id):
                self.mass.player_queues.check_playback_method(
                    queue_id,
                    lambda protocol: protocol.mixes_item_boundaries,
                    "the AI DJ talking over the next song",
                    "ai_radio_dj_needs_playback_method",
                    "ai_radio_dj_needs_leader_playback_method",
                    TRANSLATION_OWNER,
                )
        return await self._set_queue_dj(queue_id, host_id)

    async def get_queue_dj_status(self) -> dict[str, dict[str, str]]:
        """Return, by player, the armed host and show station of the queues the user may see."""
        status: dict[str, dict[str, str]] = {}
        for queue_id, state in self._dj_queues.items():
            player_id = self.mass.player_queues.player_id_for(queue_id)
            # a client knows a queue only by its player
            if QUEUE_ID_PATTERN.fullmatch(player_id) or not has_player_access(player_id):
                continue
            status[player_id] = {"host_id": state.host_id, "station_id": state.station_id}
        return status

    async def on_queue_start(self, queue_id: str, start_index: int) -> None:
        """
        Arm a show's host and plan the show's opening before the show starts playing.

        :param queue_id: The queue that is about to start playing.
        :param start_index: The queue index playback starts at.
        """
        if (station_id := self._queue_show_station(queue_id)) is None:
            return
        previous = self._dj_queues.get(queue_id)
        if previous is not None and not previous.station_id:
            # a host picked by hand keeps the queue
            return
        if previous is None and self._armed_show_queues.get(queue_id) == station_id:
            # the DJ of this show was switched off by hand, which a restart of the show keeps
            return
        if previous is not None and previous.station_id == station_id:
            # a host switched to during this show stays with it
            host_id = previous.host_id
        else:
            station = self._stations.get(station_id)
            host_id = str(station["host_id"]) if station is not None else ""
        if host_id not in self._hosts:
            return
        self.mass.streams.set_boundary_mix_required(
            queue_id, self.instance_id, self._host_posts(host_id)
        )
        state = self._arm_dj_state(queue_id, host_id, station_id)
        self._armed_show_queues[queue_id] = station_id
        self.mass.players.keep_player(self.mass.player_queues.player_id_for(queue_id))
        self._remove_dj_clips_from(queue_id, start_index)
        try:
            await self._replan_queue(queue_id, start_index=start_index)
        finally:
            # whatever the opening did, the show goes on with an armed DJ
            state.ready = True
            async with self._dj_lock:
                await self._write_queue_dj()

    async def _set_queue_dj(
        self, queue_id: str, host_id: str | None, station_id: str = ""
    ) -> dict[str, dict[str, str]]:
        """
        Enable, switch or disable the sticky AI DJ on a queue, whatever its player's playback method.

        :param queue_id: The queue to change.
        :param host_id: The host to enable, or None to disable.
        :param station_id: The show an automatic arm binds the DJ to. Such an arm leaves a DJ
            the queue already has alone.
        :return: The DJ status of every queue after the change, by player.
        """
        armed: DJQueueState | None = None
        try:
            async with self._dj_lock:
                if host_id is None:
                    self._dj_queues.pop(queue_id, None)
                    self.mass.streams.set_boundary_mix_required(queue_id, self.instance_id, False)
                else:
                    if host_id not in self._hosts:
                        raise InvalidDataError(f"Unknown host id: {host_id}")  # noqa: TRY301 - re-raised after cleanup
                    previous = self._dj_queues.get(queue_id)
                    if station_id and previous is not None:
                        # appeared while this arm waited for the lock, e.g. a show's opening
                        return await self.get_queue_dj_status()
                    armed = self._arm_dj_state(queue_id, host_id, station_id)
                    if previous is not None:
                        # a mid-show host switch keeps the show binding
                        armed.station_id = previous.station_id
                        armed.show_last_track_id = previous.show_last_track_id
                        if armed.station_id:
                            self.mass.streams.set_boundary_mix_required(
                                queue_id, self.instance_id, self._host_posts(host_id)
                            )
                await self._write_queue_dj()
            # stale clips carry the old host's persona, so they must go before a replan
            # can reuse the gaps they occupy
            self._remove_pending_dj_clips(queue_id)
        except Exception:
            # an armed state that never reached its cleanup stays unready forever, which
            # reads as an armed DJ that never speaks. dropping it lets a retry arm cleanly
            if armed is not None:
                async with self._dj_lock:
                    if self._dj_queues.get(queue_id) is armed:
                        del self._dj_queues[queue_id]
                        self.signal_provider_event({"event": EVENT_QUEUE_DJ_UPDATED})
            raise
        if armed is not None:
            if self._dj_queues.get(queue_id) is armed:
                # only if we're still the live state: a newer switch may have replaced us.
                # flipped after cleanup so a racing pass doesn't mark old clips' gaps served
                armed.ready = True
            # the DJ is set up for its player, which is kept also while a browser or app is away
            self.mass.players.keep_player(self.mass.player_queues.player_id_for(queue_id))
            self._schedule_replan(queue_id)
        return await self.get_queue_dj_status()

    async def _load_queue_dj(self) -> None:
        """Load persisted queue DJ assignments and arm their states."""
        file_exists = await asyncio.to_thread(self._dj_file.exists)
        if not file_exists:
            self._dj_queues = {}
            return
        async with aiofiles.open(self._dj_file) as file_handle:
            content = await file_handle.read()
        try:
            payload = await async_json_loads(content)
        except ValueError as err:
            self.logger.error("Queue DJ file is corrupt, starting without queue DJs: %s", err)
            payload = {}
        queues = payload.get("queues", {}) if isinstance(payload, dict) else {}
        self._dj_queues = {}
        if isinstance(queues, dict):
            for queue_id, entry in queues.items():
                host_id = str(entry.get("host_id", "")).strip() if isinstance(entry, dict) else ""
                if host_id not in self._hosts:
                    self.logger.warning(
                        "Dropping queue DJ for %s: host %s no longer exists", queue_id, host_id
                    )
                    continue
                # no clip cleanup precedes a boot arm, so this state may plan right away
                state = self._arm_dj_state(str(queue_id), host_id)
                state.station_id = str(entry.get("station_id", "")).strip()
                state.show_last_track_id = str(entry.get("show_last_track_id", ""))
                state.ready = True

    async def _write_queue_dj(self) -> None:
        """Persist queue DJ assignments to disk."""
        payload = {
            "version": 1,
            "queues": {
                queue_id: {
                    "host_id": state.host_id,
                    "station_id": state.station_id,
                    "show_last_track_id": state.show_last_track_id,
                }
                for queue_id, state in sorted(self._dj_queues.items())
            },
        }
        await self._write_json_file(self._dj_file, payload)
        self.signal_provider_event({"event": EVENT_QUEUE_DJ_UPDATED})

    async def _move_queue_djs_to_queue_ids(self, keys: tuple[str, ...]) -> None:
        """
        Move the DJ stored under a player's id to the id its queue has of its own, and store that.

        A DJ the queue has under its own id already stays, and the one under the player's id goes.

        :param keys: The keys of the DJs to check, such as the id of a player that registered.
        """
        queue_id_for = self.mass.player_queues.queue_id_for
        if not any(key in self._dj_queues and queue_id_for(key) != key for key in keys):
            return
        async with self._dj_lock:
            moved = False
            for key in keys:
                if key not in self._dj_queues or (queue_id := queue_id_for(key)) == key:
                    continue
                state = self._dj_queues.pop(key)
                moved = True
                if queue_id not in self._dj_queues:
                    state.queue_id = queue_id
                    self._dj_queues[queue_id] = state
            if not moved:
                return
            try:
                await self._write_queue_dj()
            except OSError as err:
                # the move holds in memory and reaches the file with its next write
                self.logger.warning("Failed to store the queue DJs under their queue ids: %s", err)

    def _arm_dj_state(self, queue_id: str, host_id: str, station_id: str = "") -> DJQueueState:
        """Create fresh in-memory DJ state for a queue."""
        # a fresh session id per arm keeps clip ids from colliding with clips
        # persisted in the queue by a previous run of this provider
        state = DJQueueState(
            queue_id=queue_id,
            host_id=host_id,
            dj_session_id=f"dj{uuid4().hex[:12]}",
            player_id=self.mass.player_queues.player_id_for(queue_id),
            station_id=station_id,
        )
        self._dj_queues[queue_id] = state
        return state

    async def _ensure_show_dj(self, queue_id: str) -> None:
        """Arm, once per play, or re-bind after a restart the show's host on a show queue."""
        station_id = self._queue_show_station(queue_id)
        if station_id is None:
            return
        state = self._dj_queues.get(queue_id)
        if state is not None:
            # an empty station_id is a manual pick, which is never bound to the show
            if state.station_id == station_id:
                self._armed_show_queues[queue_id] = station_id
            # a different station means the show was replaced: the stale state detaches on
            # this same event, and the next one arms the new show's host afresh
            return
        if self._armed_show_queues.get(queue_id) == station_id:
            # already armed once for this play (a detach or a manual disable must not be
            # re-armed by a later event)
            return
        queue = self.mass.player_queues.get(queue_id)
        if queue is None or queue.ended:
            # an ended queue keeps its sources; a replay un-ends it and the next event arms
            return
        station = self._stations.get(station_id)
        if station is None:
            return
        host_id = str(station["host_id"])
        if host_id not in self._hosts:
            # _set_queue_dj would raise, and this runs inside the queue event handler
            self.logger.debug(
                "Not arming the DJ for show %s: host %s no longer exists", station_id, host_id
            )
            return
        if self._host_posts(host_id):
            # the show's breaks carry over the next track: the flow stream of the play start
            # this arm precedes blends its items for them, and a player that does not mix one
            # track into the next plays the show without them
            self.mass.streams.set_boundary_mix_required(queue_id, self.instance_id, True)
        try:
            # not refused like an arm by hand: nobody would see the error of a queue event
            await self._set_queue_dj(queue_id, host_id, station_id)
        except Exception:
            self.mass.streams.set_boundary_mix_required(queue_id, self.instance_id, False)
            raise
        if queue_id in self._dj_queues:
            self._armed_show_queues[queue_id] = station_id

    async def _maybe_detach_show_dj(self, queue_id: str) -> None:
        """Detach an auto-armed show DJ once the queue left the show."""
        state = self._dj_queues.get(queue_id)
        if state is None or not state.station_id:
            return
        queue = self.mass.player_queues.get(queue_id)
        if queue is None:
            # a dropped player comes back with its queue, only PLAYER_REMOVED drops the DJ
            return
        if self._queue_show_station(queue_id) == state.station_id and not queue.ended:
            return
        await self.set_queue_dj(queue_id, None)
        self._armed_show_queues.pop(queue_id, None)

    def _forget_armed_show(self, queue_id: str, queue_removed: bool = False) -> None:
        """Drop the queue's arm-once record once it stops sourcing the show it names."""
        armed_station_id = self._armed_show_queues.get(queue_id)
        if armed_station_id is None:
            return
        queue = None if queue_removed else self.mass.player_queues.get(queue_id)
        if not queue_removed and queue is None:
            # a dropped player keeps its record until it is back or removed
            return
        if (
            queue is not None
            and not queue.ended
            and self._queue_show_station(queue_id) == armed_station_id
        ):
            return
        self._armed_show_queues.pop(queue_id, None)

    async def _on_dj_queue_event(self, event: MassEvent) -> None:
        """Handle queue and player events for the queues that run a DJ."""
        queue_id = str(event.object_id or "")
        if event.event == EventType.PLAYER_REMOVED:
            # the event names the player, while the records go by the queue it had
            player_id_for = self.mass.player_queues.player_id_for
            queue_id = next(
                (
                    recorded_queue_id
                    for recorded_queue_id in (*self._dj_queues, *self._armed_show_queues)
                    if player_id_for(recorded_queue_id) == queue_id
                ),
                queue_id,
            )
        else:
            await self._move_queue_djs_to_queue_ids(
                (self.mass.player_queues.player_id_for(queue_id),)
            )
        await self._ensure_show_dj(queue_id)
        if queue_id in self._dj_queues:
            if event.event == EventType.PLAYER_REMOVED:
                async with self._dj_lock:
                    self._dj_queues.pop(queue_id, None)
                    await self._write_queue_dj()
                self.logger.debug("Dropped queue DJ for removed player %s", queue_id)
            else:
                armed = self._dj_queues[queue_id]
                player_id = self.mass.player_queues.player_id_for(queue_id)
                if armed.player_id != player_id:
                    # the queue moved to another player, so the DJ shows on that one now, which
                    # is kept as an arm keeps its player
                    armed.player_id = player_id
                    self.mass.players.keep_player(player_id)
                    self.signal_provider_event({"event": EVENT_QUEUE_DJ_UPDATED})
                self._stamp_airing_dj_clip(queue_id)
                self._schedule_replan(queue_id)
                await self._maybe_detach_show_dj(queue_id)
                # an unready state is still clearing the previous host's clips
                state = self._dj_queues.get(queue_id)
                if state is not None and state.ready and not self._unloading:
                    self._render_ahead(queue_id)
        # an arm-once record can outlive its DJ state (manual disable, deleted host, a failed
        # arm), so it is reconciled against the queue's current sources independently here
        self._forget_armed_show(queue_id, queue_removed=event.event == EventType.PLAYER_REMOVED)

    def _schedule_replan(self, queue_id: str) -> None:
        """Request a replan pass for the given queue."""
        if self._unloading:
            return
        state = self._dj_queues.get(queue_id)
        if state is None or state.replan_pending:
            return
        state.replan_pending = True
        state.task = self.mass.create_task(
            self._drain_replans(queue_id), task_id=f"ai_radio_dj_replan_{queue_id}"
        )

    async def _drain_replans(self, queue_id: str) -> None:
        """Run replan passes until no further request landed during the last one."""
        # the inserts of a pass re-fire QUEUE_ITEMS_UPDATED while this task still holds the
        # replan task id, so its follow-up request is served here instead of by a new task
        while (state := self._dj_queues.get(queue_id)) is not None and state.replan_pending:
            if self._unloading:
                return
            try:
                await self._replan_queue(queue_id)
            except Exception:
                # cleared (not left pending) so a later event can retry without hot-looping
                # here; re-fetched since a re-arm mid-pass may have swapped in a new state
                self.logger.exception("Queue DJ replan failed for %s", queue_id)
                if (live_state := self._dj_queues.get(queue_id)) is not None:
                    live_state.replan_pending = False
                return

    async def _replan_queue(self, queue_id: str, start_index: int | None = None) -> None:
        """Run one planning, injection and repair pass over a queue, or plan its opening."""
        state = self._dj_queues.get(queue_id)
        if state is None:
            return
        async with state.lock:
            # cleared up front so an event landing mid-pass requests a fresh pass
            state.replan_pending = False
            if not state.ready and start_index is None:
                # a switch armed this state but hasn't finished clearing the old clips yet;
                # planning now would mark their gaps served. the switch replans once ready
                self.logger.debug("Queue %s is waiting for its DJ switch cleanup", queue_id)
                return
            if state.render_health.cooling_down(asyncio.get_running_loop().time()):
                # the engines keep failing, so no break is planned until the cool-down ends;
                # _pause_queue_dj booked the pass that runs then
                self.logger.debug(
                    "Queue %s DJ is paused after repeated render failures, skipping replan",
                    queue_id,
                )
                return
            queue = self.mass.player_queues.get(queue_id)
            if queue is None:
                # usually the queue just hasn't registered yet (players appear seconds after
                # load); state is kept, QUEUE_ADDED resumes it, PLAYER_REMOVED is what drops it
                self.logger.debug("Queue %s is not registered (yet), skipping replan", queue_id)
                return
            host = self._hosts.get(state.host_id)
            if host is None:
                self.logger.warning(
                    "Disabling queue DJ on %s: host %s no longer exists", queue_id, state.host_id
                )
                async with self._dj_lock:
                    self._dj_queues.pop(queue_id, None)
                    await self._write_queue_dj()
                return
            program = self._build_program({"id": "", "name": f"AI DJ {host['name']}"}, host)
            runtime_tokens = await self._prepare_runtime_tokens(program)
            if self._dj_queues.get(queue_id) is not state or state.render_health.cooling_down(
                asyncio.get_running_loop().time()
            ):
                # a switch or disable replaced this queue's state while the fetch above
                # was in flight, so the session this pass planned for is gone; or the
                # engines failed once too often meanwhile and _pause_queue_dj took the
                # pending clips out, so this pass must not put new ones in
                return
            # from here on the pass is await-free, so it reads, plans and writes one snapshot
            self._plan_queue_snapshot(queue_id, queue, state, program, runtime_tokens, start_index)

    def _plan_queue_snapshot(  # noqa: PLR0915
        self,
        queue_id: str,
        queue: PlayerQueue,
        state: DJQueueState,
        program: dict[str, Any],
        runtime_tokens: dict[str, str],
        start_index: int | None,
    ) -> None:
        """Plan every gap of the queue and bring its pending clips in line with that plan."""
        now = time.time()
        # the opening runs before playback starts, so nothing from start_index on is handed
        # to the player yet
        guard_index = self._dj_guard_index(queue) if start_index is None else start_index - 1
        items = self._dj_queue_items(queue_id)
        if items and not state.history_restored:
            self._restore_dj_history(state, items, now)
        # After a rewind the next clip can be a replay. Include its preceding song to
        # re-evaluate that gap, but never touch a clip the player already owns.
        if start_index is None and self._dj_replay_next(items, guard_index):
            guard_index -= 1
        if self._repair_dj_clips(queue_id, items, guard_index):
            items = self._dj_queue_items(queue_id)
        window = self._dj_window(items, guard_index)[:DJ_PLAN_AHEAD_TRACKS]
        if (
            state.station_id
            and window
            and any(rule.get("when") == "end_of_playlist" for rule in program["section_order"])
        ):
            window = self._show_window(state, items, window)
        # a between-songs gap needs two window tracks, but a show's outro is still due
        # once only its last song is left in the window
        if not window or (len(window) < 2 and not state.station_id):
            self.logger.debug(
                "Queue %s has no plannable gap ahead of the player, skipping replan", queue_id
            )
            return
        window_start = next(
            index for index in range(guard_index + 1, len(items)) if items[index] is window[0]
        )
        # nothing plays yet before the opening, so its breaks are timed from now
        play_head = queue.current_index if start_index is None else start_index
        timing_head = queue.current_index if start_index is None else None
        elapsed = queue.corrected_elapsed_time
        seed, songs_before_window = self._dj_guard_seed(
            items, window_start, play_head, timing_head, elapsed, now, state.aired_sections
        )
        window_seconds = self._dj_seconds_until(items, window_start, timing_head, elapsed)
        window_tracks = [
            self._queue_item_to_track(index, item) for index, item in enumerate(window)
        ]
        if window_start == timing_head:
            window_seconds -= min(elapsed, window[0].duration or FALLBACK_TRACK_SECONDS)
        allowed_slot_when = ["between_songs"]
        if start_index is not None:
            allowed_slot_when.append("start_of_playlist")
        if state.station_id and window[-1].queue_item_id == state.show_last_track_id:
            allowed_slot_when.append("end_of_playlist")
        planned, _history = self._plan_sections(
            session_id=state.dj_session_id,
            tracks=window_tracks,
            program=program,
            track_index_offset=songs_before_window,
            minute_offset=(now + window_seconds) / 60.0,
            history_state=seed,
            allowed_slot_when=allowed_slot_when,
            runtime_tokens=runtime_tokens,
        )
        # the first planned between-songs section of a gap is the clip it wants
        wanted: dict[str, PlannedSection] = {}
        to_insert: list[PlannedSection] = []
        for section in planned:
            if section.when != "between_songs":
                to_insert.append(section)
                continue
            wanted.setdefault(str(window_tracks[section.insert_at_index]["item_id"]), section)
        wanted_count = len(wanted) + len(to_insert)
        # the opening lifts the one slot margin, so its intro can go in at start_index itself
        splice_guard_index = guard_index if start_index is None else start_index - 2
        replannable_gap_ids = {item.queue_item_id for item in window[1:]}
        # spliced into a working copy and applied as one update; a call per clip would
        # flood every client with queue events
        working: list[QueueItem] = []
        served_gap_ids: set[str] = set()
        removed = 0
        for index, item in enumerate(items):
            attributes = item.extra_attributes
            gap_id = attributes.get(ATTR_GAP_NEXT_ID)
            if (
                attributes.get(ATTR_QUEUE_DJ)
                # a clip without a slot kind was planned by an older version and is replaced
                and attributes.get(ATTR_SLOT_WHEN, "between_songs") == "between_songs"
                and index > splice_guard_index + 1
                and gap_id in replannable_gap_ids
            ):
                section_ids = set(self._dj_section_ids(item))
                if (wanted_section := wanted.get(gap_id)) is None or section_ids != set(
                    wanted_section.section_ids
                ):
                    removed += 1
                    continue
                served_gap_ids.add(gap_id)
            working.append(item)
        to_insert.extend(
            section for gap_id, section in wanted.items() if gap_id not in served_gap_ids
        )
        # insert order is not load bearing: every clip resolves its own target position
        # in the working copy. descending walks back from the queue tail
        injected = 0
        skipped: dict[str, int] = {}
        for section in sorted(to_insert, key=lambda item: item.insert_at_index, reverse=True):
            # an end_of_playlist section targets a slot past the last window track;
            # _plan_sections numbers it len(window_tracks), one past the last valid index
            after_target = section.insert_at_index == len(window_tracks)
            target = window_tracks[-1] if after_target else window_tracks[section.insert_at_index]
            outcome = self._splice_dj_clip(
                queue_id=queue_id,
                items=working,
                guard_index=splice_guard_index,
                state=state,
                program=program,
                target=target,
                section=section,
                after_target=after_target,
            )
            if outcome == "injected":
                injected += 1
            else:
                skipped[outcome] = skipped.get(outcome, 0) + 1
        if injected or removed:
            self.mass.player_queues.update_items(queue_id, working)
        self.logger.debug(
            "Replanned queue %s: window %s tracks, wanted %s, kept %s, injected %s, "
            "removed %s, skipped %s",
            queue_id,
            len(window_tracks),
            wanted_count,
            len(served_gap_ids),
            injected,
            removed,
            skipped,
        )

    def _splice_dj_clip(
        self,
        queue_id: str,
        items: list[QueueItem],
        guard_index: int,
        state: DJQueueState,
        program: dict[str, Any],
        target: dict[str, Any],
        section: PlannedSection,
        after_target: bool = False,
    ) -> DJSpliceOutcome:
        """Insert one planned clip in front of (or, for an outro, after) its target track."""
        target_index = next(
            (index for index, item in enumerate(items) if item.queue_item_id == target["item_id"]),
            None,
        )
        if target_index is None:
            return "gap_gone"
        # the insertion point shifts one slot past the target for an after-target splice, so
        # its guard check is the before-target one shifted by that same one slot
        insert_index = target_index + 1 if after_target else target_index
        # the target keeps one full slot of margin from the guard, since the slot right after
        # the guard may still be handed to the player at any moment
        if insert_index <= guard_index + 1:
            return "too_close"
        # occupied checks the slot on the insertion side of the target: behind it (the item
        # that would follow the new clip) for an after-target splice, ahead of it otherwise.
        # an outro behind the queue tail and an intro at the queue head have no such slot
        occupant_index = insert_index if after_target else insert_index - 1
        if 0 <= occupant_index < len(items) and items[occupant_index].extra_attributes.get(
            ATTR_QUEUE_DJ
        ):
            return "occupied"
        # the planner numbers its clips from zero every pass, so the id comes from the
        # state counter instead to stay unique for the lifetime of the session
        section.clip_id = f"{state.dj_session_id}_{state.clip_counter:03d}"
        state.clip_counter += 1
        clip = self._section_to_clip_item(queue_id, state.dj_session_id, program, section)
        clip.extra_attributes[ATTR_QUEUE_DJ] = True
        if not after_target:
            clip.extra_attributes[ATTR_GAP_NEXT_ID] = target["item_id"]
        # else: an outro announces no successor track, so it carries no gap-next id;
        # _repair_dj_clips exempts clips without one from its stale-successor check
        # sharing the neighbouring item's sort index keeps the clip next to the track it
        # announces when the queue is un-shuffled, without renumbering everything behind it
        clip.sort_index = items[target_index].sort_index
        items.insert(insert_index, clip)
        return "injected"

    def _remove_dj_clips_from(self, queue_id: str, start_index: int) -> None:
        """Remove the DJ clips from the given queue index on."""
        # an earlier DJ may have planned into newly loaded items already, on the event of their load
        items = self._dj_queue_items(queue_id)
        kept = [
            item
            for index, item in enumerate(items)
            if index < start_index or not item.extra_attributes.get(ATTR_QUEUE_DJ)
        ]
        if len(kept) != len(items):
            self.mass.player_queues.update_items(queue_id, kept)

    def _remove_pending_dj_clips(self, queue_id: str) -> None:
        """Remove not-yet-played DJ clips from the queue, except the armed session's own."""
        # await-free on purpose: nothing can mutate the queue between the snapshot below and
        # the update that applies the filtered list
        queue = self.mass.player_queues.get(queue_id)
        if queue is None:
            return
        # only the live session's clips survive, so a re-enable racing this cleanup keeps
        # its own; clips from a session nothing remembers (ids re-roll each load) are cleared
        live_state = self._dj_queues.get(queue_id)
        keep_session_id = live_state.dj_session_id if live_state is not None else None
        guard_index = self._dj_guard_index(queue)
        items = self._dj_queue_items(queue_id)
        # one update for the whole cleanup: a delete per clip floods every connected client
        # with queue events. items up to the guard are what the player already owns
        kept = [
            item
            for index, item in enumerate(items)
            if index <= guard_index
            or not item.extra_attributes.get(ATTR_QUEUE_DJ)
            or (
                keep_session_id is not None
                and item.extra_attributes.get(ATTR_SESSION_ID) == keep_session_id
            )
        ]
        if (removed := len(items) - len(kept)) == 0:
            return
        self.mass.player_queues.update_items(queue_id, kept)
        self.logger.debug("Removed %s pending DJ clip(s) from queue %s", removed, queue_id)

    def _pause_queue_dj(self, queue_id: str, failed_item_id: str) -> None:
        """
        Take the queue's pending DJ clips out and plan again once the render cool-down ends.

        :param queue_id: The queue whose DJ pauses.
        :param failed_item_id: The queue item id of the clip whose render failed last.
        """
        if queue_id not in self._dj_queues:
            return
        if (queue := self.mass.player_queues.get(queue_id)) is not None:
            guard_index = self._dj_guard_index(queue)
            items = self._dj_queue_items(queue_id)
            # the failed clip may be the one the queue is loading while this runs, and the slot
            # right after the guard may be handed to the player at any moment: both stay (the
            # clip marked unplayable), since taking either out would shift the indexes the
            # queue's load walks. everything beyond them goes
            failed_index = next(
                (index for index, item in enumerate(items) if item.queue_item_id == failed_item_id),
                guard_index + 1,
            )
            removed = [
                item
                for item in items[max(guard_index + 1, failed_index) + 1 :]
                if item.extra_attributes.get(ATTR_QUEUE_DJ)
            ]
            removed_ids = {item.queue_item_id for item in removed}
            kept = [item for item in items if item.queue_item_id not in removed_ids]
            if removed:
                self.mass.player_queues.update_items(queue_id, kept)
                self.logger.debug(
                    "Removed %s pending DJ clip(s) from paused queue %s", len(removed), queue_id
                )
        # a queue that only plays music raises no items event, so the end of the cool-down has
        # to request the replan itself
        self.mass.call_later(
            RENDER_COOLDOWN_SECONDS,
            self._schedule_replan,
            queue_id,
            task_id=f"ai_radio_dj_cooldown_{queue_id}",
        )

    def _dj_guard_index(self, queue: PlayerQueue) -> int:
        """Return the highest queue index the player already owns."""
        # the player owns the current and the already buffered item (unless it can still
        # replace that one), and the slot right after the buffered one may be handed to the
        # player at any moment
        boundary_index = self.mass.player_queues.committed_index(queue.queue_id)
        return boundary_index if boundary_index is not None else -1

    def _repair_dj_clips(self, queue_id: str, items: list[QueueItem], guard_index: int) -> bool:
        """Delete DJ clips that no longer sit in front of the track they announce."""
        stale_ids: set[str] = set()
        for index in range(guard_index + 2, len(items)):
            item = items[index]
            if not item.extra_attributes.get(ATTR_QUEUE_DJ):
                continue
            gap_next_id = item.extra_attributes.get(ATTR_GAP_NEXT_ID)
            if gap_next_id is None:
                # an outro announces no successor track, so there is nothing to repair against
                continue
            successor = items[index + 1] if index + 1 < len(items) else None
            if successor is not None and successor.queue_item_id == gap_next_id:
                continue
            stale_ids.add(item.queue_item_id)
        if not stale_ids:
            return False
        # one update for all of them, so the clients see a single queue change
        self.mass.player_queues.update_items(
            queue_id, [item for item in items if item.queue_item_id not in stale_ids]
        )
        self.logger.debug(
            "Repaired queue %s: deleted %s stale DJ clip(s)", queue_id, len(stale_ids)
        )
        return True

    def _dj_replay_next(self, items: list[QueueItem], guard_index: int) -> bool:
        """Return whether the first uncommitted item is a previously aired transition."""
        if not 0 <= guard_index < len(items) - 1:
            return False
        attributes = items[guard_index + 1].extra_attributes
        return (
            not items[guard_index].extra_attributes.get(ATTR_QUEUE_DJ)
            and attributes.get(ATTR_AIRED_AT) is not None
            and attributes.get(ATTR_SLOT_WHEN) == "between_songs"
        )

    def _show_window(
        self, state: DJQueueState, items: list[QueueItem], window: list[QueueItem]
    ) -> list[QueueItem]:
        """End the outro's planning window at the show's original final song."""
        if any(
            item.extra_attributes.get(ATTR_QUEUE_DJ)
            and not item.extra_attributes.get(ATTR_GAP_NEXT_ID)
            for item in items
        ):
            state.show_last_track_id = ""
            return window
        if not state.show_last_track_id or not any(
            item.queue_item_id == state.show_last_track_id for item in items
        ):
            state.show_last_track_id = next(
                item.queue_item_id
                for item in reversed(items)
                if not item.extra_attributes.get(ATTR_QUEUE_DJ)
            )
        for index, item in enumerate(window):
            if item.queue_item_id == state.show_last_track_id:
                return window[: index + 1]
        return window

    def _dj_section_ids(self, item: QueueItem) -> list[str]:
        """Read the section IDs of a clip, including earlier comma-separated values."""
        value = str(item.extra_attributes.get(ATTR_SECTION_IDS) or "")
        if value.startswith("["):
            try:
                return list(json_loads(value))
            except ValueError:
                # An older plain section ID can itself start with a bracket.
                pass
        return value.split(",") if value else []

    def _restore_dj_history(self, state: DJQueueState, items: list[QueueItem], now: float) -> None:
        """Remember recent airings even if a restored clip later leaves the queue."""
        latest_older: dict[str, float] = {}
        for item in items:
            stamp = item.extra_attributes.get(ATTR_AIRED_AT)
            if stamp is None:
                continue
            for section_id in self._dj_section_ids(item):
                if now - float(stamp) >= GUARD_WINDOW_SECONDS:
                    latest_older[section_id] = max(
                        float(stamp), latest_older.get(section_id, float(stamp))
                    )
                    continue
                times = state.aired_sections.setdefault(section_id, [])
                if stamp not in times:
                    times.append(float(stamp))
        # the minutes guard can span more than the window, so a section keeps its latest airing
        for section_id, stamp in latest_older.items():
            times = state.aired_sections.setdefault(section_id, [])
            if not times:
                times.append(stamp)
        state.history_restored = True

    def _dj_window(self, items: list[QueueItem], guard_index: int) -> list[QueueItem]:
        """Return the upcoming music items that this pass may plan against."""
        # every upcoming track: the planner counts songs and minutes over a contiguous run
        return [
            item
            for item in items[guard_index + 1 :]
            if not item.extra_attributes.get(ATTR_QUEUE_DJ)
        ]

    def _dj_guard_seed(
        self,
        items: list[QueueItem],
        window_start: int,
        play_head: int | None,
        timing_head: int | None,
        elapsed: float,
        now: float,
        aired_sections: dict[str, list[float]],
    ) -> tuple[dict[str, list[tuple[int, float]]], int]:
        """Return the guard history of the breaks before the window and its song count."""
        history: dict[str, list[tuple[int, float]]] = {}
        aired_in_queue: set[float] = set()
        songs = 0
        for index, item in enumerate(items[:window_start]):
            attributes = item.extra_attributes
            if not attributes.get(ATTR_QUEUE_DJ):
                songs += 1
                continue
            if not (section_ids := self._dj_section_ids(item)):
                continue
            aired_at = attributes.get(ATTR_AIRED_AT)
            if play_head is not None and index <= play_head and aired_at is not None:
                minute = float(aired_at) / 60.0
                aired_in_queue.add(float(aired_at))
            elif play_head is not None and index < play_head:
                # behind the play head without a stamp, so it never aired
                continue
            else:
                # the player holds it or may be handed it next, so it counts from when it airs;
                # a stamp it carries there is from an earlier play
                seconds = self._dj_seconds_until(items, index, timing_head, elapsed)
                minute = (now + seconds) / 60.0
            for section_id in section_ids:
                history.setdefault(section_id, []).append((songs, minute))
        # a break whose clip left the queue, or plays again, still aired: it counts for the
        # time based guards and goes in front, so the songs guard keeps reading the queue's own
        for section_id, aired_times in aired_sections.items():
            earlier = [
                (AIRED_ELSEWHERE_SONG, aired_at / 60.0)
                for aired_at in aired_times
                if aired_at not in aired_in_queue
            ]
            if earlier:
                history[section_id] = earlier + history.get(section_id, [])
        return history, songs

    def _dj_seconds_until(
        self, items: list[QueueItem], index: int, play_head: int | None, elapsed: float
    ) -> float:
        """Return the seconds until the queue item at the given index starts playing."""
        if play_head is None or index <= play_head:
            return 0.0
        seconds = max((items[play_head].duration or 0) - elapsed, 0.0)
        for item in items[play_head + 1 : index]:
            if item.extra_attributes.get(ATTR_QUEUE_DJ):
                seconds += item.duration or 0
            else:
                seconds += item.duration or FALLBACK_TRACK_SECONDS
        return seconds

    def _stamp_airing_dj_clip(self, queue_id: str) -> None:
        """Stamp the DJ clip the queue is playing with the moment it started airing."""
        state = self._dj_queues[queue_id]
        queue = self.mass.player_queues.get(queue_id)
        playing = queue is not None and queue.state == PlaybackState.PLAYING
        current = queue.current_item if queue is not None and playing else None
        if current is None or not current.extra_attributes.get(ATTR_QUEUE_DJ):
            state.airing_clip_id = ""
            return
        # the signal below fires the events this runs on, and a clip that plays again (a step
        # back, a repeated queue, a resume) airs anew, so the stamp is set once per play
        if state.airing_clip_id == current.queue_item_id:
            return
        state.airing_clip_id = current.queue_item_id
        aired_at = time.time()
        if not state.history_restored:
            self._restore_dj_history(state, self._dj_queue_items(queue_id), aired_at)
        current.extra_attributes[ATTR_AIRED_AT] = aired_at
        for section_id in self._dj_section_ids(current):
            last_hour = [
                earlier
                for earlier in state.aired_sections.get(section_id, [])
                if aired_at - earlier < GUARD_WINDOW_SECONDS
            ]
            state.aired_sections[section_id] = [*last_hour, aired_at]
        # the signal is what marks the items cache dirty and schedules the persist
        self.mass.player_queues.signal_update(queue_id, items_changed=True)

    def _dj_queue_items(self, queue_id: str) -> list[QueueItem]:
        """Return all items of a queue."""
        items: list[QueueItem] = []
        offset = 0
        while True:
            page = self.mass.player_queues.items(queue_id, limit=QUEUE_PAGE_SIZE, offset=offset)
            items.extend(page)
            if len(page) < QUEUE_PAGE_SIZE:
                return items
            offset += QUEUE_PAGE_SIZE

    def _queue_item_to_track(self, index: int, item: QueueItem) -> dict[str, Any]:
        """Convert a music queue item into the track dict the planner consumes."""
        name = ""
        artist = ""
        if (media_item := item.media_item) is not None:
            name = str(media_item.name or "")
            artists = getattr(media_item, "artists", None)
            if artists:
                artist = str(artists[0].name)
        if not name:
            raw_name = str(item.name or "")
            artist, separator, name = raw_name.partition(" - ")
            if not separator:
                artist, name = "", raw_name
        return {
            "index": index,
            "item_id": item.queue_item_id,
            "name": name,
            "artist": artist,
            "songinfo": f"{artist} - {name}".strip(" -"),
            "duration": item.duration,
            "media_item": None,
        }

    def _host_posts(self, host_id: str) -> bool:
        """Return whether any section of the host lets its break carry over the next track."""
        host = self._hosts.get(host_id) or {}
        return any(
            bool(self._sections.get(str(section_id), {}).get("allow_post", False))
            for section_id in host.get("section_ids", [])
        )

    def _queue_show_station(self, queue_id: str) -> str | None:
        """Return the station id of the show in the queue's sources, if any."""
        queue = self.mass.player_queues.get(queue_id)
        if queue is None:
            return None
        for source in queue.sources:
            if (station_id := self._station_id_from_source_uri(source.uri)) is not None:
                return station_id
        return None
