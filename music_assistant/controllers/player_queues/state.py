"""
Server-side per-queue state for the Player Queues controller.

Two distinct types model a queue. `PlayerQueue` (in the models package) is the lightweight *wire
snapshot* shared with API clients — the client-relevant playback state and flags only.
`PlayerQueueData`, defined here, is the *complete server-side record*: it wraps that wire
`PlayerQueue` and adds the state that never leaves the server — the ordered queue items, the full
media items behind the dynamic sources, the enqueued parent items, the owning user, the transient
stream-session fields, and a handful of runtime-only fields. It also owns the (de)serialization of
the parts that must survive a restart; the wire model itself carries no cache logic.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import MISSING, dataclass, field, fields
from enum import Enum, auto
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import (
    Audiobook,
    ItemMapping,
    MediaItemType,
    Podcast,
    Radio,
    media_from_dict,
)
from music_assistant_models.player_queue import PlayerQueue, PlayLogEntry
from music_assistant_models.queue_item import QueueItem

from music_assistant.constants import (
    ATTR_ANNOUNCEMENT_IN_PROGRESS,
    ATTR_PLAY_ACTION_IN_PROGRESS,
    ATTR_SHOWN_AS,
    MASS_LOGGER_NAME,
)
from music_assistant.controllers.player_queues.constants import CACHE_FORMAT_VERSION
from music_assistant.controllers.player_queues.helpers import has_dynamic_source

if TYPE_CHECKING:
    from music_assistant_models.enums import SleepTimerMode

    from music_assistant.controllers.player_queues.helpers import CompareState
    from music_assistant.controllers.streams.audio_buffer import AudioBuffer

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.player_queues")

# playback-progress fields on the queue snapshot that advance constantly while playing; a change in
# only these does not warrant a fresh cache write, so they are ignored when deciding whether the
# persisted state actually changed (see `cache_significant`).
_VOLATILE_CACHE_FIELDS = ("elapsed_time", "elapsed_time_last_updated", "playback_speed")


class SleepTimerTarget(NamedTuple):
    """The point in a queue item at which a sleep timer stops the queue."""

    mode: SleepTimerMode
    queue_item_id: str
    stop_position: float


class RunningPlay(NamedTuple):
    """A play of a queue's current item that runs on while the item's next play is loaded."""

    session_id: str
    queue_item_id: str
    # the position in the item the play started at, and how far it got, in seconds
    start: float
    reached: float = 0
    # the position from the start of the play a seek in it went to, while the player can still
    # report from before it, and the monotonic time of the seek
    seek_target: float | None = None
    seek_time: float = 0


class QueueStep(Enum):
    """Where a step within a queue (next, previous) stands that does not play its item yet."""

    WAITING = auto()  # the queue shows the item, its start on the player is still to come
    STARTING = auto()  # the item starts on the player; a further step takes its place
    DROPPED = auto()  # the step gave way to another command, which ends the transition to the item


class StartDropped(Exception):
    """A start gave way to another command before anything of it went to the player."""


class RequestDropped(StartDropped):
    """A play request gave way before it was known whether it only enqueues its media."""


# compared by identity: two commands for one player are not the same one
@dataclass(slots=True, eq=False)
class PlayAction:
    """A command that can start playback, from its arrival until it is done."""

    # the players it can start playback on
    player_ids: set[str]
    # a later command took the place of what it starts
    gave_way: bool = False
    # it runs on the queue, and no longer waits for other commands on the player
    has_turn: bool = False
    # a play request that only enqueues its media starts nothing and is not dropped. None while
    # the default that decides it is not known
    starts_playback: bool | None = True


@dataclass(slots=True)
class LoadingStart:
    """A start of a queue that still loads what it plays: nothing of it went to the player yet."""

    # the loading runs in this timeout, which expires once a command drops the start
    scope: asyncio.Timeout
    action: PlayAction
    # the index of the item that loads, None while it is looked up what to play
    index: int | None

    def drop_error(self) -> StartDropped:
        """Return the error that ends the loading once it is dropped."""
        return StartDropped() if self.action.starts_playback else RequestDropped()


class DetachedPosition(NamedTuple):
    """Where a player is in a stream session, for when it comes back from a detach without a position."""

    session_id: str
    elapsed_time: float
    elapsed_time_last_updated: float
    # a paused player stays where it is
    paused: bool


class ReportedPosition(NamedTuple):
    """Where a player says it is in the item it plays, in seconds of media time."""

    position: float
    # how far the player can be from it, either way
    margin: float


@dataclass(slots=True)
class ListeningSession:
    """Uninterrupted play of one audiobook, podcast or radio, credited to the user who added it."""

    listened_item: Audiobook | Podcast | Radio | ItemMapping
    userid: str
    started_at: float
    last_seen_at: float
    last_written_at: float
    seconds: float = 0


@dataclass(slots=True)
class PlayerQueueData:
    """The complete server-side record for a queue: the wire `PlayerQueue` plus all server-only state."""

    queue: PlayerQueue
    # the queue's items (the wire `PlayerQueue` only carries a count)
    items: list[QueueItem] = field(default_factory=list)
    # the full media items behind the queue's dynamic `sources`; mutated as finite sources are
    # added and retired, projected onto the lighter `queue.sources` for the wire
    source_items: list[MediaItemType] = field(default_factory=list)
    # the finite sources the managed pool used up, listed behind `source_items` on the wire while
    # the current or an upcoming item still comes from them. Persisted.
    retired_source_items: list[MediaItemType] = field(default_factory=list)
    # the parent media items the user enqueued; the seed for autoplay's "similar" mode.
    # Persisted so autoplay survives a restart.
    enqueued_media_items: list[MediaItemType] = field(default_factory=list)
    # the uris of the albums already credited as played on this queue; an album is credited once
    # per play of it, so playing the album (or its folder) again arms it again.
    # Persisted, so a restart does not re-credit the same album play.
    credited_albums: set[str] = field(default_factory=set)
    # the user this queue plays for (drives per-user recency/filtering). Persisted.
    userid: str | None = None
    # pinned autoplay/crossfade toggle overrides; None = follow the global default. Persisted.
    autoplay_override: bool | None = None
    crossfade_override: bool | None = None
    # queue_item_id of the last upcoming item placed by Smart Fades ordering; playback orders the
    # next batch behind it. Persisted.
    fade_ordered_until: str | None = None
    # queue_item_ids a "play next" placed right behind what the player holds; what an add mixes in,
    # or a dynamic queue rebuilds, goes behind those still upcoming. May name items that went or
    # played. Persisted.
    play_next_item_ids: set[str] = field(default_factory=set)

    # runtime-only fields below; not persisted, reset to these defaults on restart
    prev_state: CompareState | None = None
    # the queue's only source is a dynamic playlist whose batches play in their own order; set
    # by each fill of the managed pool
    keeps_order: bool = False
    listening_session: ListeningSession | None = None
    transitioning: bool = False
    # the queue's own play action runs (a skip, a seek, a resume, a replace, a play now): it
    # goes on to the track that action plays, though its player can still report a pause until
    # that track plays
    own_play_action: bool = False
    # where a step within the queue (next, previous) stands, None once its item plays, and when
    # (monotonic) the last one was asked for
    step: QueueStep | None = None
    last_step_time: float | None = None
    # the start that loads what it plays, until that goes to the player
    loading_start: LoadingStart | None = None
    # when (monotonic) the player was sent the item that starts. Kept when a further step or a
    # stop breaks that start off, as the player can still be about to play the item
    start_sent_at: float | None = None
    # a command (a pause, a stop) halted the playback of the queue's items and it has not played
    # since: the queue keeps its place, and its player going idle is not the end of the queue
    halted_by_command: bool = False
    # the stream session that started last, kept when it ends, and the one the queue was last
    # seen playing or paused
    started_session_id: str | None = None
    played_session_id: str | None = None
    play_action_refcount: int = 0
    # skip seconds awaiting the playback lock and the item they apply to; a burst of presses
    # is merged into one seek
    pending_skip_seconds: int = 0
    pending_skip_item_id: str | None = None
    last_counted_play: str | None = None
    # session_id whose flow stream was fully generated
    flow_buffer_completed: str | None = None
    # session_id whose flow stream ended because the queue ran out of items, as opposed
    # to ending early to restart on a format change or a live item
    flow_queue_exhausted: str | None = None
    # session_id whose fully streamed flow the player started over from 0 s: its position
    # reports no longer move the queue
    flow_started_over: str | None = None
    # session_id whose lost flow stream the queue restarted, and when (monotonic) it restarted
    # lost flow streams, for the rate limit
    flow_restarted_session_id: str | None = None
    flow_restart_times: list[float] = field(default_factory=list)
    # the current stream session id (set when a stream starts, cleared between sessions)
    session_id: str | None = None
    # per-item play log for the active flow-mode stream
    flow_mode_stream_log: list[PlayLogEntry] = field(default_factory=list)
    # the play log entry the player's flow stream position was last found in; each pass of a
    # repeating item has an entry of its own
    flow_log_entry_playing: PlayLogEntry | None = None
    # the position in the flow stream its player had when its protocol detached: a device that
    # plays on meanwhile can come back without one
    detached_position: DetachedPosition | None = None
    # the play of the current item that runs on while the stream details of an item that repeats
    # itself already start its next play
    running_play: RunningPlay | None = None
    # queue_item_id most recently handed to the player as the next item
    next_item_id_enqueued: str | None = None
    # the player can still replace the next item it was handed, until shortly before it plays
    next_item_replaceable: bool = False
    # queue_item_id whose audio was most recently asked to be prepared ahead of its playback
    next_item_id_preparing: str | None = None
    # the audio buffers made for items of this queue: an item that left the queue keeps its
    # buffer here. A buffer that was cleared goes the next time the record is read
    audio_buffers: list[AudioBuffer] = field(default_factory=list)
    # queue_item_id whose audio the player last started fetching. Unlike index_in_buffer,
    # which the crossfade preload raises to a track the player was never given, this only
    # moves when audio actually goes out
    last_served_item_id: str | None = None
    # queue_item_ids whose audio reached the player during the current load, plus the item it
    # was still playing when that load started. The tracker only reports a play for, or ends the
    # queue on, one of these: a player can name an item it never received (one from its own
    # cached copy of the queue that the stream server then refused), and nothing of it has played.
    # Maps each to the stream session that served it
    served_item_ids: dict[str, str | None] = field(default_factory=dict)
    # queue_item_ids whose source failed to deliver audio since audio of an item last reached the
    # player
    failed_source_items: set[str] = field(default_factory=set)
    # the point an END_OF_ITEM/END_OF_CHAPTER sleep timer stops the queue at; while set, the
    # queue does not advance past that item on its own
    sleep_timer_target: SleepTimerTarget | None = None
    # the target a sleep timer stopped the queue at, until the end of queue check reads that
    # stop: the queue then ends without resuming or refilling
    sleep_timer_stopped_target: SleepTimerTarget | None = None
    # set when the queue items changed since the last cache write; the debounced saver writes the
    # (heavier) items payload only when this is set
    items_cache_dirty: bool = False
    # the significant part of the state last written to cache (volatile playback-progress fields
    # stripped); lets the debounced saver skip a redundant write when nothing meaningful changed
    last_saved_state: dict[str, Any] | None = None
    # the position an announcement that stopped the queue holds it at, until the queue plays
    # again or the announcement is over
    announcement_position: float | None = None

    def to_cache(self) -> dict[str, Any]:
        """
        Return the persistable state as a versioned envelope (items are cached separately).

        The wire `PlayerQueue` snapshot is nested under `queue`; the server-only state that must
        survive a restart sits alongside it, so more server state can be persisted later without
        colliding with wire field names.
        """
        queue = self.queue.to_dict()
        # drop the derived/runtime wire fields that must not be restored verbatim
        for key in (
            "flow_mode",
            "current_item",
            "next_item",
            "index_in_buffer",
            "last_locked_index",
            "smart_fades_active",
            "smart_shuffle_active",
            "crossfade_available",
        ):
            queue.pop(key, None)
        # the hold of an announcement ends with the restart, so it is not worth a cache write
        if isinstance(extra_attributes := queue.get("extra_attributes"), dict):
            extra_attributes.pop(ATTR_ANNOUNCEMENT_IN_PROGRESS, None)
        return {
            "cache_format_version": CACHE_FORMAT_VERSION,
            "queue": queue,
            "enqueued_media_items": [item.to_dict() for item in self.enqueued_media_items],
            "credited_albums": sorted(self.credited_albums),
            "source_items": [item.to_dict() for item in self.source_items],
            "retired_source_items": [item.to_dict() for item in self.retired_source_items],
            "userid": self.userid,
            "autoplay_override": self.autoplay_override,
            "crossfade_override": self.crossfade_override,
            "fade_ordered_until": self.fade_ordered_until,
            "play_next_item_ids": sorted(self.play_next_item_ids),
        }

    @staticmethod
    def cache_significant(state: dict[str, Any]) -> dict[str, Any]:
        """
        Return the change-detection view of a `to_cache` dict.

        Strips the volatile playback-progress fields from the queue snapshot so the debounced saver
        only writes when persist-worthy content (settings, items, sources, current index, ...)
        actually changed, not merely because the elapsed time advanced.
        """
        queue = {k: v for k, v in state["queue"].items() if k not in _VOLATILE_CACHE_FIELDS}
        return {**state, "queue": queue}

    def items_to_cache(self) -> list[dict[str, Any]]:
        """Return the cacheable representation of the queue items (only those with a media item)."""
        return [item.to_cache() for item in self.items if item.media_item is not None]

    @classmethod
    def from_cache(
        cls,
        state_data: dict[str, Any],
        items_data: list[dict[str, Any]],
        queue_id: str | None = None,
    ) -> PlayerQueueData:
        """
        Rebuild a `PlayerQueueData` from its cached state and items.

        :param state_data: The cached state dict (as written by `to_cache`).
        :param items_data: The cached queue items (as written by `items_to_cache`).
        :param queue_id: The id the queue and its items get, in place of the one stored with
            them; the stored one when omitted.
        """
        stored_version = state_data.get("cache_format_version")
        if stored_version is not None and stored_version != CACHE_FORMAT_VERSION:
            # a deliberate breaking change to the layout: don't try to read incompatible data
            raise ValueError(
                f"incompatible queue cache format {stored_version} "
                f"(expected {CACHE_FORMAT_VERSION})"
            )
        # the nested layout keeps the wire snapshot under `queue`; a cache in the flat layout holds
        # the wire fields at the top level, so fall back to the whole dict for it
        queue_data = state_data.get("queue", state_data)
        # The scalar settings (shuffle/repeat/crossfade/autoplay/...) live on the wire queue and are
        # the part that must survive a restart; deserialize them first and independently of the
        # media payloads below, which are versioned MediaItem dicts far more likely to fail across a
        # provider/model change. A single unreadable item must not cost the user their settings.
        # `sources` is a typed list[ItemMapping] that mashumaro deserializes all-or-nothing, so a
        # single unreadable mapping would abort the whole restore. Pull it out (and the legacy
        # `radio_source` key for pre-rename caches) before from_dict and rebuild it resiliently,
        # skipping any mapping that no longer deserializes.
        raw_sources = queue_data.get("sources", queue_data.get("radio_source", []))
        wire = {k: v for k, v in queue_data.items() if k not in ("sources", "radio_source")}
        queue = PlayerQueue.from_dict(wire)
        if queue_id is not None:
            queue.queue_id = queue_id
        # reset the play-action-in-progress flag on restore (MA may have been killed mid-action)
        queue.extra_attributes[ATTR_PLAY_ACTION_IN_PROGRESS] = False
        # the hold of an announcement ended with the restart, also in a cache that still has it
        queue.extra_attributes.pop(ATTR_ANNOUNCEMENT_IN_PROGRESS, None)
        queue.sources = [
            item
            for item in cls._deserialize_media(raw_sources, queue.queue_id, "queue source")
            if isinstance(item, ItemMapping)
        ]
        enqueued_media_items = [
            item
            for item in cls._deserialize_media(
                state_data.get("enqueued_media_items"), queue.queue_id, "enqueued item"
            )
            if not isinstance(item, ItemMapping)
        ]
        source_items = cls._source_items_from_cache(state_data, queue, enqueued_media_items)
        retired_source_items = [
            item
            for item in cls._deserialize_media(
                state_data.get("retired_source_items"), queue.queue_id, "retired source item"
            )
            if not isinstance(item, ItemMapping)
        ]
        queue.is_dynamic = has_dynamic_source(source_items)
        items: list[QueueItem] = []
        for item_data in items_data:
            try:
                # items cached before they carried their user played for the queue's owner
                cached_without_user = "userid" not in item_data
                item = QueueItem.from_cache(item_data)
            except Exception as err:  # noqa: BLE001 - one unreadable item must not drop the queue
                LOGGER.warning("Skipping unreadable queue item for %s: %s", queue.queue_id, err)
                continue
            if cached_without_user:
                item.userid = state_data.get("userid")
            if queue_id is not None:
                item.queue_id = queue_id
            # whatever hid the item ended with the restart, so nothing would show it again
            item.extra_attributes.pop(ATTR_SHOWN_AS, None)
            if item.media_type == MediaType.AUDIO_SOURCE:
                # a live source plays when it is selected on a player, never from a queue: one
                # that a stored queue still holds stays in its place as an unavailable item
                item.available = False
            items.append(item)
        # keep the wire-facing count consistent with the items actually restored (some may have been
        # skipped above), so refill / "running low" logic reads the right number
        queue.items = len(items)
        fade_ordered_until = state_data.get("fade_ordered_until")
        return cls(
            queue=queue,
            items=items,
            source_items=source_items,
            retired_source_items=retired_source_items,
            enqueued_media_items=enqueued_media_items,
            credited_albums=set(state_data.get("credited_albums") or []),
            userid=state_data.get("userid"),
            autoplay_override=state_data.get("autoplay_override"),
            crossfade_override=state_data.get("crossfade_override"),
            fade_ordered_until=fade_ordered_until if isinstance(fade_ordered_until, str) else None,
            play_next_item_ids=cls._item_ids_from_cache(state_data.get("play_next_item_ids")),
        )

    @staticmethod
    def _deserialize_media(
        raw: list[Any] | None, queue_id: str, label: str
    ) -> list[MediaItemType | ItemMapping]:
        """Deserialize media dicts, skipping (and logging) any that no longer deserialize."""
        result: list[MediaItemType | ItemMapping] = []
        for x in raw or []:
            if not isinstance(x, dict):
                continue
            try:
                result.append(media_from_dict(x))
            except Exception as err:  # noqa: BLE001 - one unreadable item must not drop the queue
                LOGGER.warning("Skipping unreadable %s for %s: %s", label, queue_id, err)
        return result

    @staticmethod
    def _item_ids_from_cache(raw: Any) -> set[str]:
        """Return the cached queue item ids, or none when the value is not a list of ids."""
        if isinstance(raw, list) and all(isinstance(item_id, str) for item_id in raw):
            return set(raw)
        return set()

    @staticmethod
    def _source_items_from_cache(
        state_data: dict[str, Any], queue: PlayerQueue, enqueued_media_items: list[MediaItemType]
    ) -> list[MediaItemType]:
        """Restore the queue's source items, skipping any that no longer deserialize."""
        raw_sources = state_data.get("source_items")
        if raw_sources is None:
            # legacy cache predating source_items persistence: rebuild the full source items by
            # matching the persisted `sources` ItemMappings against the enqueued media items
            by_uri = {item.uri: item for item in enqueued_media_items}
            return [by_uri[mapping.uri] for mapping in queue.sources if mapping.uri in by_uri]
        return [
            item
            for item in PlayerQueueData._deserialize_media(
                raw_sources, queue.queue_id, "source item"
            )
            if not isinstance(item, ItemMapping)
        ]


# What a move of the music to another player, which swaps the queues of the two players, does with
# each field of a queue: a field of the wire `PlayerQueue` as `queue.<name>`, one of
# `PlayerQueueData` by its name. Every field is in exactly one of the three groups.
# The content and its play settings go along with the queue to the other player.
FIELDS_THAT_MOVE: Final = frozenset(
    {
        "queue.queue_id",
        "queue.items",
        "queue.current_index",
        "queue.current_item",
        "queue.next_item",
        "queue.sources",
        "queue.is_dynamic",
        "queue.ended",
        "queue.shuffle_enabled",
        "queue.repeat_mode",
        "queue.crossfade_enabled",
        "queue.autoplay_enabled",
        "queue.elapsed_time",
        "queue.elapsed_time_last_updated",
        "queue.resume_pos",
        "queue.playback_speed",
        "queue.extra_attributes",
        "items",
        "source_items",
        "keeps_order",
        "retired_source_items",
        "enqueued_media_items",
        "credited_albums",
        "userid",
        "fade_ordered_until",
        "play_next_item_ids",
        "autoplay_override",
        "crossfade_override",
        "own_play_action",
        "play_action_refcount",
        "running_play",
        "last_counted_play",
        "listening_session",
        "flow_buffer_completed",
        "flow_queue_exhausted",
        "flow_started_over",
        "flow_restarted_session_id",
        "flow_restart_times",
        "next_item_id_enqueued",
        "next_item_replaceable",
        "next_item_id_preparing",
        "failed_source_items",
        "audio_buffers",
        "items_cache_dirty",
        "last_saved_state",
        "announcement_position",
    }
)
# Of what mirrors the player, whether its player plays the queue: a queue that moves while it plays
# keeps these, as the player it moves to plays it on.
PLAY_STATE_OF_THE_PLAYER: Final = frozenset({"queue.active", "queue.state"})
# What mirrors the player (its name, availability, state and the overlay its stream carries)
# stays with the player: the two queues exchange these.
FIELDS_OF_THE_PLAYER: Final = frozenset(
    {
        *PLAY_STATE_OF_THE_PLAYER,
        "queue.display_name",
        "queue.available",
        "queue.overlay_enabled",
        "queue.overlay_source",
        "queue.overlay_volume",
    }
)
# What describes the play on the player a queue leaves goes back to its default on both queues.
FIELDS_RESET_BY_A_MOVE: Final = frozenset(
    {
        "queue.index_in_buffer",
        "queue.flow_mode",
        "queue.smart_fades_active",
        "queue.crossfade_available",
        "queue.smart_shuffle_active",
        "queue.last_locked_index",
        "halted_by_command",
        "prev_state",
        "flow_mode_stream_log",
        "flow_log_entry_playing",
        "detached_position",
        "transitioning",
        "step",
        "last_step_time",
        "loading_start",
        "start_sent_at",
        "session_id",
        "started_session_id",
        "played_session_id",
        "last_served_item_id",
        "served_item_ids",
        "pending_skip_seconds",
        "pending_skip_item_id",
        "sleep_timer_target",
        "sleep_timer_stopped_target",
    }
)


def exchange_fields_of_the_player(
    first: PlayerQueueData, second: PlayerQueueData, *, play_state: bool = True
) -> None:
    """
    Exchange the fields of `FIELDS_OF_THE_PLAYER` between two queues whose players swap them.

    :param first: One of the two queues.
    :param second: The other queue.
    :param play_state: Exchange those of `PLAY_STATE_OF_THE_PLAYER` too; each queue keeps its
        own when False.
    """
    for name in FIELDS_OF_THE_PLAYER:
        if not play_state and name in PLAY_STATE_OF_THE_PLAYER:
            continue
        first_owner, attribute = _field_owner(first, name)
        second_owner, _ = _field_owner(second, name)
        first_value = getattr(first_owner, attribute)
        setattr(first_owner, attribute, getattr(second_owner, attribute))
        setattr(second_owner, attribute, first_value)


def reset_fields_of_a_move(queue_data: PlayerQueueData) -> None:
    """
    Put the fields of `FIELDS_RESET_BY_A_MOVE` of a queue that moves back to their defaults.

    :param queue_data: The queue that moves to another player.
    """
    for name in FIELDS_RESET_BY_A_MOVE:
        owner, attribute = _field_owner(queue_data, name)
        owner_field = next(item for item in fields(owner) if item.name == attribute)
        if owner_field.default_factory is not MISSING:
            setattr(owner, attribute, owner_field.default_factory())
        else:
            setattr(owner, attribute, owner_field.default)


def _field_owner(queue_data: PlayerQueueData, name: str) -> tuple[Any, str]:
    """Return the object that holds a field of a swap group, and the field's attribute name."""
    if name.startswith("queue."):
        return queue_data.queue, name.removeprefix("queue.")
    return queue_data, name


@dataclass(frozen=True, slots=True)
class QueueSnapshot:
    """A copy of a queue's content, detached from the live queue, to put back with `restore`."""

    data: PlayerQueueData

    @property
    def queue_id(self) -> str:
        """Return the id of the queue the snapshot was taken from."""
        return self.data.queue.queue_id
