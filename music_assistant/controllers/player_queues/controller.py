"""
MusicAssistant Player Queues Controller.

The controller class of the player queues package; the package docstring describes how the
queues relate to the players.
"""

from __future__ import annotations

import asyncio
import functools
import itertools
import random
import secrets
import time
from contextlib import (
    AsyncExitStack,
    ExitStack,
    asynccontextmanager,
    contextmanager,
    nullcontext,
    suppress,
)
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final, cast

import shortuuid
from music_assistant_models.auth import Scope
from music_assistant_models.enums import (
    EventType,
    ListingType,
    MediaType,
    PlaybackState,
    PlayerType,
    ProtocolRole,
    QueueOption,
    RepeatMode,
    SortDirection,
    SortField,
)
from music_assistant_models.errors import (
    AudioError,
    InsufficientPermissions,
    InvalidCommand,
    InvalidDataError,
    MediaNotFoundError,
    MusicAssistantError,
    PlayerCommandFailed,
    PlayerUnavailableError,
    QueueEmpty,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)
from music_assistant_models.media_items import (
    Audiobook,
    ItemMapping,
    MediaItemType,
    PlayableMediaItemType,
    Playlist,
    PodcastEpisode,
    SoundEffect,
    Track,
)
from music_assistant_models.player_queue import PlayerQueue

from music_assistant.constants import (
    ATTR_ANNOUNCEMENT_IN_PROGRESS,
    ATTR_DEVICE_PLAYBACK_STATE,
    ATTR_PLAY_ACTION_IN_PROGRESS,
    ATTR_SHOWN_AS,
    CONF_ENTRY_PLAY_MEDIA_OVERRIDES_GROUP,
    CONF_PLAY_MEDIA_OVERRIDES_GROUP,
    CONF_PLAYER_QUEUE_IDS,
    CONF_PLAYER_QUEUES,
    CONF_PLAYERS,
    MASS_LOGO_ONLINE,
    PLAYLIST_MEDIA_TYPES,
)
from music_assistant.controllers.music.listing import legacy_sort, resolve_listing_sort
from music_assistant.controllers.player_queues.autoplay import Autoplay
from music_assistant.controllers.player_queues.config import (
    core_config_entries,
    queue_config_entries,
)
from music_assistant.controllers.player_queues.constants import (
    CACHE_CATEGORY_PLAYER_QUEUE_ITEMS,
    CACHE_CATEGORY_PLAYER_QUEUE_STATE,
    CONF_AUTOPLAY_ENABLED,
    CONF_CROSSFADE_ENABLED,
    CONF_PAUSE_TIMEOUT,
    DEFAULT_AUTOPLAY_ENABLED,
    DEFAULT_CROSSFADE_ENABLED,
    DEFAULT_PAUSE_TIMEOUT,
    ENQUEUE_ONLY_OPTIONS,
    NEXT_ITEM_REPLACE_MARGIN,
    PAUSE_TIMEOUT_RANGE,
    PLAYBACK_START_TIMEOUT,
    PLAYBACK_STOP_TIMEOUT,
    QUEUE_CACHE_EXPIRATION,
    QUEUE_CACHE_SAVE_DELAY,
    QUEUE_ID_PREFIX,
    QUEUE_SHUTDOWN_STOP_TIMEOUT,
    REFILL_DELAY,
    SKIP_END_MARGIN,
    STEP_BURST_WINDOW,
    STEP_DEBOUNCE,
)
from music_assistant.controllers.player_queues.helpers import (
    committed_index,
    first_autoplay_index,
    get_current_playback_speed,
    get_playback_speed,
    handle_play_action,
    is_dynamic_source,
    is_finite_radio,
    is_running_low,
    media_item_with_image,
    play_request_deadline,
)
from music_assistant.controllers.player_queues.managed_pool import ManagedPool
from music_assistant.controllers.player_queues.media_resolver import MediaResolver
from music_assistant.controllers.player_queues.playback_tracker import PlaybackTrackerMixin
from music_assistant.controllers.player_queues.queue_ids import (
    derived_queue_id,
    valid_queue_id_links,
)
from music_assistant.controllers.player_queues.queue_loader import QueueLoaderMixin
from music_assistant.controllers.player_queues.sleep_timer import QueueSleepTimerMixin
from music_assistant.controllers.player_queues.smart_shuffle import SmartShuffle
from music_assistant.controllers.player_queues.state import (
    LoadingStart,
    PlayAction,
    PlayerQueueData,
    QueueSnapshot,
    QueueStep,
    RequestDropped,
    StartDropped,
    exchange_fields_of_the_player,
    reset_fields_of_a_move,
)
from music_assistant.controllers.player_queues.stream_end import StreamEndMixin
from music_assistant.controllers.player_queues.stream_feeder import StreamFeederMixin
from music_assistant.controllers.player_queues.stream_slots import StreamSlotsMixin
from music_assistant.controllers.players.constants import SwitchedOffAction
from music_assistant.controllers.streams.errors import RadioStreamRefusedError
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    has_player_access,
)
from music_assistant.helpers.api import api_command
from music_assistant.helpers.config_entries import PLAYBACK_TARGET_TYPES
from music_assistant.helpers.player import get_shown_as
from music_assistant.helpers.uri import parse_uri
from music_assistant.models.music_provider import ProviderStreamLimitError
from music_assistant.models.player import Player, PlayerMedia

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterator

    from music_assistant_models import BackgroundTask
    from music_assistant_models.config_entries import (
        ConfigEntry,
        ConfigValueOption,
        CoreConfig,
    )
    from music_assistant_models.event import MassEvent
    from music_assistant_models.queue_item import QueueItem

    from music_assistant import MusicAssistant
    from music_assistant.constants import PlaylistPlayableItem
    from music_assistant.controllers.music.recency import RecencyWindows
    from music_assistant.helpers.json import SerializableType
    from music_assistant.models.player import Player
    from music_assistant.models.player_protocol import PlayerProtocol


# the container media types worth surfacing as a queue "source" for clients to display. Individual
# items (single tracks, radio streams, podcast episodes, live audio sources, ...) carry no grouping
# and only clutter the "playing from" representation, so they are omitted from the wire `sources`.
_WIRE_SOURCE_MEDIA_TYPES: Final = frozenset(
    {
        MediaType.ARTIST,
        MediaType.ALBUM,
        MediaType.PLAYLIST,
        MediaType.PODCAST,
        MediaType.AUDIOBOOK,
    }
)

# how many times play_index will try to load an item before giving up
_MAX_LOAD_ATTEMPTS: Final = 5

# how many items after the current one are tried for the next playable item; loading and
# looking up the next item share it, so a lookup always finds the item a load settled on
_NEXT_ITEM_LOOKAHEAD: Final = 10

# the listing whose order an album or playlist plays in
_PLAYBACK_LISTINGS: Final[dict[MediaType, ListingType]] = {
    MediaType.ALBUM: ListingType.ALBUM_TRACKS,
    MediaType.PLAYLIST: ListingType.PLAYLIST_TRACKS,
}

# the media a start position applies to; a podcast starts the episode it resolves to there
_START_POSITION_MEDIA_TYPES: Final[frozenset[MediaType]] = frozenset(
    {MediaType.AUDIOBOOK, MediaType.PODCAST, MediaType.PODCAST_EPISODE}
)


def _can_crossfade(protocol: PlayerProtocol) -> bool:
    """Return whether a protocol plays a queue with crossfade with its playback method."""
    return protocol.mixes_item_boundaries


async def _media_type(item: MediaItemType | ItemMapping | str) -> MediaType:
    """
    Return the media type one entry of a play request names, UNKNOWN for an unparsable uri.

    :param item: One entry of a play request.
    """
    if not isinstance(item, str):
        return item.media_type
    try:
        media_type, _, _ = await parse_uri(item)
    except MusicAssistantError:
        return MediaType.UNKNOWN
    return media_type


async def _resolve_play_sort(
    media: MediaItemType | ItemMapping | str | list[MediaItemType | ItemMapping | str],
    sort_field: SortField | None,
    sort_direction: SortDirection | None,
    sort_by: str | None,
) -> tuple[SortField | None, SortDirection | None]:
    """
    Return the sort a play request plays its albums and playlists in.

    The deprecated sort key only counts when no sort field is given.

    :param media: The media a play request was given.
    :param sort_field: The requested sort field.
    :param sort_direction: The requested sort direction.
    :param sort_by: The deprecated sort key an outdated client sends.
    :return: The sort field and direction, each None for the listing's default.
    :raises InvalidDataError: When the sort key is unknown, or an album or playlist of the
        request does not offer the sort field.
    """
    if sort_field is None and sort_by:
        sort_field, sort_direction = legacy_sort(sort_by)
    if sort_field is not None:
        for item in media if isinstance(media, list) else [media]:
            if (listing := _PLAYBACK_LISTINGS.get(await _media_type(item))) is not None:
                resolve_listing_sort(listing, sort_field, sort_direction)
    return sort_field, sort_direction


async def _resolve_start_position(
    media: MediaItemType | ItemMapping | str | list[MediaItemType | ItemMapping | str],
    start_item: PlayableMediaItemType | str | None,
    start_position: float | None,
    start_from_beginning: bool,
) -> float | None:
    """
    Return the position a play request starts its audiobook, podcast or episode at.

    The deprecated start from beginning only counts when no start position is given.

    :param media: The media a play request was given.
    :param start_item: The item the request starts from, a chapter for an audiobook.
    :param start_position: The requested start position in seconds.
    :param start_from_beginning: The deprecated flag of an outdated client for position 0.
    :return: The start position, None to start at the resume position.
    :raises InvalidDataError: When the position does not fit a single audiobook, podcast or
        episode, or comes with a chapter of an audiobook.
    """
    if start_position is None and start_from_beginning:
        start_position = 0
    if start_position is None:
        return None
    items = media if isinstance(media, list) else [media]
    media_type = await _media_type(items[0]) if len(items) == 1 else None
    if media_type not in _START_POSITION_MEDIA_TYPES:
        raise InvalidDataError("A start position fits a single audiobook, podcast or episode only")
    if media_type == MediaType.AUDIOBOOK and start_item is not None:
        raise InvalidDataError("A start position does not combine with a chapter to start at")
    return start_position


async def _resolve_audio_source_request(
    media: MediaItemType | ItemMapping | str | list[MediaItemType | ItemMapping | str],
    translation_owner: str,
) -> str | None:
    """
    Return the uri of the live audio source a play request names, if it names one.

    A live source is selected on a player rather than queued, so it cannot be lined
    up behind or alongside other media: naming one among others is a caller error
    rather than a request to interpret.

    :param media: The media a play request was given.
    :param translation_owner: The owner of the translated error.
    :raises InvalidCommand: When a live source is named among other media.
    """
    items = media if isinstance(media, list) else [media]
    sources = [item for item in items if await _media_type(item) == MediaType.AUDIO_SOURCE]
    if not sources:
        return None
    if len(items) > 1:
        raise InvalidCommand(
            "A live audio source plays on its own: it can not be combined with other media",
            translation_key="live_input_plays_alone",
            translation_owner=translation_owner,
        )
    item = sources[0]
    return item if isinstance(item, str) else item.uri


class PlayerQueuesController(
    QueueLoaderMixin,
    PlaybackTrackerMixin,
    StreamFeederMixin,
    StreamEndMixin,
    QueueSleepTimerMixin,
    StreamSlotsMixin,
):
    """
    Controller holding all logic to enqueue music for players.

    It is composed of one mixin per concern, over the shared base in base.py:
    - queue_loader.py: applying play requests to the queue and refilling it
    - playback_tracker.py: following what the player plays, up to the end of the queue
    - stream_feeder.py: handing the next item to the player and preparing its audio
    - stream_end.py: the end or loss of a queue's stream, as the streams controller reports it
    - sleep_timer.py: stopping the queue at the end of the item or chapter a sleep timer waits for
    - stream_slots.py: the audio a queue holds and the provider stream slots that come with it
    The class itself keeps the per-queue records, the stateful helper services, the commands, and
    the callbacks of the streams controller about the items it streams.
    """

    # removes the listener for saved player configs, set while the controller runs
    _unsub_player_config_updated: Callable[[], None] | None = None

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize core controller."""
        super().__init__(mass)
        # server-side per-queue records, keyed by queue_id; each bundles the wire PlayerQueue with
        # its items, dynamic-source items and runtime-only state (see PlayerQueueData)
        self._queue_data: dict[str, PlayerQueueData] = {}
        # the commands that run or wait for their turn and can start playback, by their task, in
        # the order they arrived
        self._play_actions: dict[asyncio.Task[Any] | None, PlayAction] = {}
        # the id of the queue of each player, and the reverse, from its registration or from the
        # stored links (CONF_PLAYER_QUEUE_IDS)
        self._queue_id_by_player: dict[str, str] = {}
        self._player_by_queue_id: dict[str, str] = {}
        # the links dropped while the server runs, so late events and removal steps still find
        # the other id of a queue that went
        self._retired_queue_id_by_player: dict[str, str] = {}
        self._retired_player_by_queue_id: dict[str, str] = {}
        # the new queue ids whose stored link is not on disk yet: nothing is saved under them
        self._unsaved_queue_ids: set[str] = set()
        # one move of a player's stored queue to its queue id at a time, by player id
        self._adoption_locks: dict[str, asyncio.Lock] = {}
        # the queues that follow no report of any player for now (see changing_hands)
        self._queues_changing_hands: set[str] = set()
        # stateful helper services (own per-queue state + lifecycle), constructed with self
        self._autoplay = Autoplay(self)
        self._smart_shuffle = SmartShuffle(self)
        self._managed_pool = ManagedPool(self)
        self._media_resolver = MediaResolver(self)
        self.manifest.name = "Player Queues controller"
        self.manifest.description = (
            "Music Assistant's core controller which manages the queues for all players."
        )
        self.manifest.icon = "playlist-music"

    async def setup(self, config: CoreConfig) -> None:
        """Async initialize of module."""
        await super().setup(config)
        self._load_queue_ids()
        self._unsub_player_config_updated = self.mass.subscribe(
            self._on_player_config_updated, EventType.PLAYER_CONFIG_UPDATED
        )

    async def close(self) -> None:
        """Cleanup on exit."""
        if self._unsub_player_config_updated is not None:
            self._unsub_player_config_updated()
            self._unsub_player_config_updated = None
        # stop all playback we started: a queue without a stream session of ours can read as
        # playing while its player plays what another app or server started
        for queue_data in list(self._queue_data.values()):
            queue = queue_data.queue
            if queue_data.session_id is not None and queue.state in (
                PlaybackState.PLAYING,
                PlaybackState.PAUSED,
            ):
                try:
                    async with asyncio.timeout(QUEUE_SHUTDOWN_STOP_TIMEOUT):
                        await self.stop(queue.queue_id)
                except Exception as err:  # noqa: BLE001 - one queue that fails to stop must not block shutdown
                    self.logger.warning("Failed to stop queue %s - %s", queue.queue_id, err)
        # flush any pending (debounced) state writes so the latest queue survives shutdown/update;
        # a save that already started is cancelled too, so its older state can't land last
        for queue in self.all():
            self.mass.cancel_timer(f"save_queue_cache_{queue.queue_id}")
            self.mass.cancel_task(f"save_queue_cache_{queue.queue_id}")
            await self._save_queue_to_cache(queue.queue_id)

    async def get_diagnostics(self) -> dict[str, SerializableType]:
        """Return diagnostics info for this controller to include in diagnostics reports."""
        queues = [queue_data.queue for queue_data in self._queue_data.values()]
        by_state: dict[str, int] = {}
        for queue in queues:
            by_state[queue.state.value] = by_state.get(queue.state.value, 0) + 1
        return {
            "total": len(queues),
            "active": sum(queue.active for queue in queues),
            "by_state": by_state,
            "flow_mode_active": sum(queue.flow_mode for queue in queues),
            "dynamic_mode_active": sum(queue.is_dynamic for queue in queues),
            "total_items": sum(queue.items for queue in queues),
            "audio_buffers": sum(
                len(self._audio_buffers(queue_data)) for queue_data in self._queue_data.values()
            ),
        }

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the core-module (global) config entries: the queue-controller defaults."""
        # kept cheap (no library lookup): the config controller populates the global autoplay
        # playlist dropdown for the UI, so this stays fast on the config value/parse path
        return core_config_entries(self.mass)

    async def update_config(self, config: CoreConfig, changed_keys: set[str]) -> None:
        """Apply a global queue-settings change: refresh derived per-queue state and notify clients."""
        await super().update_config(config, changed_keys)
        if not any(key.startswith("values/") for key in changed_keys):
            return
        # queues that follow a changed global value may flip their effective toggles or derived
        # indicators, so refresh and signal them (the audible effect lands on the next transition)
        for queue_data in self._queue_data.values():
            queue = queue_data.queue
            self._resolve_default_toggles(queue_data)
            queue.smart_fades_active = self.mass.streams.is_smart_fades_active(queue)
            queue.smart_shuffle_active = self.is_smart_shuffle_active(queue)
            self.signal_update(queue.queue_id)

    @property
    def pause_timeout(self) -> int:
        """Return the seconds a queue may stay paused before it is stopped."""
        pause_timeout = self.mass.config.get_raw_core_config_value(
            self.domain, CONF_PAUSE_TIMEOUT, DEFAULT_PAUSE_TIMEOUT
        )
        # the range is only enforced by the frontend, an API client can store any value
        min_timeout, max_timeout = PAUSE_TIMEOUT_RANGE
        return min(max(int(pause_timeout), min_timeout), max_timeout)

    def get_queue_config_entries(
        self, playlist_options: list[ConfigValueOption] | None = None
    ) -> list[ConfigEntry]:
        """
        Return the per-queue config entries.

        The autoplay_mode select disables the 'similar' option when no provider can supply
        similar tracks.

        :param playlist_options: Library playlists to offer for the 'playlist' autoplay mode.
            Only populated when serving the entries to the UI; the parse path can omit it.
        """
        return queue_config_entries(self.mass, playlist_options)

    def __iter__(self) -> Iterator[PlayerQueue]:
        """Iterate over all registered queues."""
        return iter(queue_data.queue for queue_data in self._queue_data.values())

    @api_command("player_queues/all", required_scope=Scope.QUEUES_READ, allow_impersonation=True)
    def all_queues(self) -> tuple[PlayerQueue, ...]:
        """Return the queues of the players the calling user may use, and the ones they play."""
        playing = self._queues_played_by_users_players()
        return tuple(
            queue
            for queue in self.all()
            if queue.queue_id in playing or self._has_player_permission(queue.queue_id)
        )

    @api_command("player_queues/get", required_scope=Scope.QUEUES_READ, allow_impersonation=True)
    def get_queue(self, queue_id: str) -> PlayerQueue | None:
        """
        Return the queue, if the calling user may use its player or one playing it.

        :param queue_id: queue_id of the queue to return.
        """
        self._check_queue_read_permission(queue_id)
        return self.get(queue_id)

    @api_command("player_queues/items", required_scope=Scope.QUEUES_READ, allow_impersonation=True)
    def get_queue_items(self, queue_id: str, limit: int = 500, offset: int = 0) -> list[QueueItem]:
        """
        Return the items of the queue, if the calling user may use its player or one playing it.

        :param queue_id: queue_id of the queue to return the items of.
        :param limit: The maximum number of items to return.
        :param offset: The index of the first item to return.
        """
        self._check_queue_read_permission(queue_id)
        return self.items(queue_id, limit, offset)

    @api_command(
        "player_queues/get_active_queue",
        required_scope=Scope.QUEUES_READ,
        allow_impersonation=True,
    )
    def get_player_active_queue(self, player_id: str) -> PlayerQueue | None:
        """
        Return the active queue of the player, if the calling user may use it.

        :param player_id: player_id of the player to return the active queue of.
        """
        self._check_player_permission(self.queue_id_for(player_id))
        return self.get_active_queue(player_id)

    def all(self) -> tuple[PlayerQueue, ...]:
        """Return all registered PlayerQueues."""
        return tuple(queue_data.queue for queue_data in self._queue_data.values())

    def queue_id_for(self, player_id: str) -> str:
        """
        Return the id of the queue that belongs to a player.

        A group player has a queue of its own; a sync child or group member gets its own
        queue here, not the queue it hears (use PlayerController.get_active_queue for that).
        An id that is not a player, and the id of a player whose queue has no id yet (it gets
        one when the player registers), are returned as they are. A legacy id of a player is
        not resolved: it is no player.
        The queue of a player that was removed keeps its id until the server stops.

        :param player_id: The exact id of the player.
        """
        if (queue_id := self._queue_id_by_player.get(player_id)) is not None:
            return queue_id
        return self._retired_queue_id_by_player.get(player_id, player_id)

    def player_id_for(self, queue_id: str) -> str:
        """
        Return the id of the player that a queue belongs to.

        An id that is not a queue, such as the player id a live source uses as its source id,
        is returned as it is. The queue of a player that was removed keeps its player until the
        server stops.

        :param queue_id: The id of the queue.
        """
        if (player_id := self._player_by_queue_id.get(queue_id)) is not None:
            return player_id
        return self._retired_player_by_queue_id.get(queue_id, queue_id)

    def ensure_queue_id(self, player_id: str) -> str:
        """
        Return the id of the queue of a player that registers, giving the queue one if needed.

        The players controller calls this before the first state of the player is calculated,
        so the player has its queue id from the start.

        :param player_id: The exact id of the player.
        """
        if (queue_id := self._queue_id_by_player.get(player_id)) is not None:
            return queue_id
        # a player that registers again is done with the queue it had before it was removed
        self._retired_queue_id_by_player.pop(player_id, None)
        queue_id = derived_queue_id(player_id)
        if player_id not in self._stored_player_configs() and self._is_free_queue_id(
            queue_id, player_id
        ):
            # a player without a stored config finds its queue by its player id alone, so
            # nothing is stored for it
            self._retired_player_by_queue_id.pop(queue_id, None)
            self._bind_queue_id(player_id, queue_id)
            return queue_id
        queue_id = self._new_queue_id()
        self._bind_queue_id(player_id, queue_id)
        # the registration saves it, before anything is saved under the queue id
        self._store_queue_id_link(player_id, queue_id)
        self._unsaved_queue_ids.add(queue_id)
        return queue_id

    def store_queue_id_link(self, player_id: str) -> None:
        """
        Store the link of a player to the id of its queue, as the player's config is stored now.

        The queue id of a player without a stored config follows from its player id; once the
        player has a stored config, it finds its queue id through the stored link.

        :param player_id: The exact id of the player.
        """
        if (queue_id := self._queue_id_by_player.get(player_id)) == derived_queue_id(player_id):
            self._store_queue_id_link(player_id, queue_id)

    def drop_stored_queue_id_link(self, player_id: str) -> None:
        """
        Take the link store_queue_id_link stored out again, as the player's config was not stored.

        :param player_id: The exact id of the player.
        """
        if self._queue_id_by_player.get(player_id) == derived_queue_id(player_id):
            self._drop_queue_id_link(player_id)

    def get(self, queue_id: str) -> PlayerQueue | None:
        """
        Return PlayerQueue by queue_id or None if not found.

        :param queue_id: ID of the queue, or a legacy id of its player.
        """
        queue_data = self.queue_data_or_none(queue_id)
        return queue_data.queue if queue_data else None

    def queue_data(self, queue_id: str) -> PlayerQueueData:
        """
        Return the server-side record for a queue (raises if the queue is unknown).

        For server code that needs the items or runtime state of a queue; not part of the API.

        :param queue_id: ID of the queue, or a legacy id of its player.
        """
        if (queue_data := self.queue_data_or_none(queue_id)) is None:
            raise KeyError(queue_id)
        return queue_data

    def queue_data_or_none(self, queue_id: str) -> PlayerQueueData | None:
        """
        Return the server-side record for a queue, or None if it is not registered.

        :param queue_id: ID of the queue, or a legacy id of its player.
        """
        if (queue_data := self._queue_data.get(queue_id)) is not None:
            return queue_data
        return self._queue_data.get(
            self.queue_id_for(self.mass.players.resolve_player_id(queue_id))
        )

    def has_lost_paused_stream(self, queue_id: str) -> bool:
        """
        Return whether the queue's player is paused on a stream the queue has since left.

        The queue ended that stream, or a step (next, previous) that has not played its item
        yet moved the queue on from it. Such a player can only continue with the audio it
        buffered, so playing it has to start the queue again rather than unpause the player.

        :param queue_id: The queue to check, or a legacy id of its player.
        """
        if (queue_data := self.queue_data_or_none(queue_id)) is None:
            return False
        queue_id = queue_data.queue.queue_id
        player = self.mass.players.get_player(self.player_id_for(queue_id))
        # a stop that could not reach the player still ends the queue's session
        return (
            (queue_data.session_id is None or queue_data.transitioning)
            and player is not None
            and player.playback_state == PlaybackState.PAUSED
            and player.active_source == queue_id
        )

    def items(self, queue_id: str, limit: int = 500, offset: int = 0) -> list[QueueItem]:
        """
        Return the QueueItems of the queue, at most limit of them starting at offset.

        :param queue_id: ID of the queue, or a legacy id of its player.
        :param limit: The maximum number of items to return.
        :param offset: The index of the first item to return.
        """
        if (queue_data := self.queue_data_or_none(queue_id)) is None:
            return []
        return queue_data.items[offset : offset + limit]

    def get_active_queue(self, player_id: str) -> PlayerQueue | None:
        """Return the current active/synced queue for a player."""
        if player := self.mass.players.get_player(player_id):
            return self.mass.players.get_active_queue(player)
        return None

    # Queue commands

    @api_command(
        "player_queues/shuffle",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    async def set_shuffle(self, queue_id: str, shuffle_enabled: bool) -> None:
        """
        Configure shuffle setting on the queue.

        A queue in dynamic mode is always shuffled and refuses a change.

        :param queue_id: queue_id of the queue to configure.
        :param shuffle_enabled: Enable or disable shuffle.
        """
        queue_id = self._resolve_queue_id(queue_id)
        self._check_player_permission(queue_id)
        queue = self._queue_data[queue_id].queue
        if queue.shuffle_enabled == shuffle_enabled:
            return  # no change; asking for the state it is already in is never a failure
        if queue.is_dynamic:
            # a dynamic queue is an always-on, recency-orchestrated smart mix; manual shuffle
            # (and plain linear order) have no meaning here so the toggle is locked
            raise InvalidCommand(
                "Cannot change shuffle while the queue is in dynamic mode",
                translation_key="dynamic_queue_order_fixed",
                translation_owner=self.translation_owner,
                translation_args=[queue.display_name],
            )
        await self._apply_local_shuffle(queue_id, shuffle_enabled)

    def is_smart_shuffle_active(self, queue: PlayerQueue) -> bool:
        """
        Return whether smart shuffle is currently in effect for the queue.

        A dynamic queue is an orchestrated smart mix (the managed pool) while its shuffle is on,
        which it is unless it plays a playlist that keeps its own order; otherwise smart shuffle
        is active when shuffle is on and the per-queue smart-shuffle setting is enabled.

        :param queue: The queue to evaluate.
        """
        if queue.is_dynamic:
            return queue.shuffle_enabled
        return queue.shuffle_enabled and self._smart_shuffle.is_enabled(queue.queue_id)

    @api_command(
        "player_queues/autoplay",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    def set_autoplay(self, queue_id: str, autoplay_enabled: bool) -> None:
        """
        Configure Autoplay setting on the queue.

        Autoplay can not be enabled while repeat is on. Disabling it removes the tracks it added
        that are still to play.

        :param queue_id: queue_id of the queue to configure.
        :param autoplay_enabled: Enable or disable autoplay.
        """
        queue_id = self._resolve_queue_id(queue_id)
        self._check_player_permission(queue_id)
        queue_data = self._queue_data[queue_id]
        queue = queue_data.queue
        if autoplay_enabled and queue.repeat_mode in (RepeatMode.ONE, RepeatMode.ALL):
            raise InvalidCommand(
                "Cannot enable autoplay while repeat is on",
                translation_key="autoplay_needs_repeat_off",
                translation_owner=self.translation_owner,
            )
        queue_data.autoplay_override = autoplay_enabled
        self._resolve_default_toggles(queue_data)
        if not autoplay_enabled:
            self._remove_upcoming_autoplay_items(queue_id)
        self._schedule_autoplay_fill(queue_id)
        self.signal_update(queue_id=queue_id)

    @api_command(
        "player_queues/dont_stop_the_music",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
        alias=True,
    )
    def set_dont_stop_the_music(self, queue_id: str, dont_stop_the_music_enabled: bool) -> None:
        """
        Backwards-compatible alias for the autoplay command, used by older clients.

        :param queue_id: queue_id of the queue to configure.
        :param dont_stop_the_music_enabled: Enable or disable autoplay.
        """
        self.set_autoplay(queue_id, dont_stop_the_music_enabled)

    @api_command(
        "player_queues/repeat",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    async def set_repeat(self, queue_id: str, repeat_mode: RepeatMode) -> None:
        """
        Configure repeat setting on the queue.

        A queue in dynamic mode does not repeat and refuses a change.

        :param queue_id: queue_id of the queue to configure.
        :param repeat_mode: Repeat nothing (off), the current item (one) or the whole queue (all).
        """
        queue_id = self._resolve_queue_id(queue_id)
        self._check_player_permission(queue_id)
        queue_data = self._queue_data[queue_id]
        queue = queue_data.queue
        if queue.repeat_mode == repeat_mode:
            return  # no change; asking for the state it is already in is never a failure
        if queue.is_dynamic:
            # a dynamic queue is an always-on flowing mix of its sources; repeat has no meaning here
            raise InvalidCommand(
                "Cannot change repeat while the queue is in dynamic mode",
                translation_key="dynamic_queue_order_fixed",
                translation_owner=self.translation_owner,
                translation_args=[queue.display_name],
            )
        autoplay_was_enabled = queue.autoplay_enabled
        queue.repeat_mode = repeat_mode
        self._resolve_default_toggles(queue_data)
        if not queue.autoplay_enabled:
            self.mass.cancel_timer(f"fill_autoplay_tracks_{queue_id}")
        elif not autoplay_was_enabled:
            self._schedule_autoplay_fill(queue_id)
        if repeat_mode != RepeatMode.OFF:
            # repeat plays what the user picked, so what Autoplay added must not loop along
            self._remove_upcoming_autoplay_items(queue_id)
        self.signal_update(queue_id)
        self.update_next_item_on_player(queue_id)
        self.release_unneeded_audio(queue_id)

    @api_command(
        "player_queues/crossfade",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    def set_crossfade(self, queue_id: str, crossfade_enabled: bool) -> None:
        """
        Enable or disable crossfade on the queue.

        :param queue_id: queue_id of the queue to configure.
        :param crossfade_enabled: Enable or disable crossfade.
        :raises InvalidCommand: When enabling it while the playback method of the queue's player
            can not crossfade.
        """
        queue_id = self._resolve_queue_id(queue_id)
        self._check_player_permission(queue_id)
        queue_data = self._queue_data[queue_id]
        queue = queue_data.queue
        if crossfade_enabled:
            self.check_playback_method(
                queue_id,
                _can_crossfade,
                "crossfade",
                "crossfade_needs_playback_method",
                "crossfade_needs_leader_playback_method",
            )
        effective_before = queue.crossfade_enabled
        # the toggle always pins an explicit override, even when it matches the global default
        queue_data.crossfade_override = crossfade_enabled
        self._resolve_default_toggles(queue_data)
        if queue.crossfade_enabled != effective_before:
            # refresh the derived smart-fades indicator so the update we signal reflects the new state
            queue.smart_fades_active = self.mass.streams.is_smart_fades_active(queue)
            # the upcoming track is unchanged but the way it is streamed is not, so hand it over
            # again
            self.update_next_item_on_player(queue_id, force=True)
        self.signal_update(queue_id)

    @api_command(
        "player_queues/overlay",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    async def set_overlay(
        self,
        queue_id: str,
        enabled: bool | None = None,
        source: str | None = None,
        volume: int | None = None,
    ) -> None:
        """
        Configure the audio overlay for the given queue.

        The audio overlay mixes a sound effect (e.g. rain or white noise)
        into the queue's audio stream. Changes take effect immediately: if the
        queue is playing, playback is restarted from the current position.

        :param queue_id: queue_id of the queue to configure.
        :param enabled: Enable or disable the audio overlay. Omit to leave unchanged.
        :param source: URI of the sound effect item to mix in. Omit to leave unchanged.
        :param volume: Overlay loudness relative to the music in percent
            (0-200, 100 = equally loud). Omit to leave unchanged.
        :raises InvalidCommand: When enabling it while the queue's player does not play a
            continuous stream.
        """
        queue_id = self._resolve_queue_id(queue_id)
        self._check_player_permission(queue_id)
        queue = self._queue_data[queue_id].queue
        if enabled:
            self.check_playback_method(
                queue_id,
                lambda protocol: protocol.flow_mode,
                "the audio overlay",
                "overlay_needs_continuous_stream",
                "overlay_needs_leader_continuous_stream",
            )
        changed = audible_change = False
        if source is not None:
            item = await self.mass.music.get_item_by_uri(source)
            if item.media_type != MediaType.SOUND_EFFECT:
                raise InvalidDataError("Audio overlay source must be a sound effect item")
            mapping = ItemMapping.from_item(cast("SoundEffect", item))
            if queue.overlay_source != mapping:
                queue.overlay_source = mapping
                changed = True
                audible_change = queue.overlay_enabled
        if volume is not None:
            if not (0 <= volume <= 200):
                raise InvalidDataError(f"Overlay volume must be between 0 and 200, got {volume}")
            if queue.overlay_volume != volume:
                queue.overlay_volume = volume
                changed = True
                audible_change |= queue.overlay_enabled
        if enabled is not None and queue.overlay_enabled != enabled:
            if enabled and queue.overlay_source is None:
                raise InvalidCommand("Can not enable audio overlay: no overlay source selected")
            queue.overlay_enabled = enabled
            changed = audible_change = True
        if not changed:
            return
        self.signal_update(queue_id)
        if audible_change and queue.state == PlaybackState.PLAYING:
            # restart playback from the current position so the change is heard
            # immediately instead of after the player's audio buffer drains
            with self.mass.players.without_member_power_on():
                await self.resume(queue_id)

    # Two timebases are used in this controller when variable playback speed is in
    # effect (atempo applied server-side):
    #   "stream-time"  — seconds of audio the player has played (post-atempo).
    #   "media-time"   — seconds of the original content the listener has heard.
    #                    What the user expects to see on the progress bar and what
    #                    we use for resume positions.
    # Conversion: media-time = stream-time x playback_speed.
    @api_command(
        "player_queues/set_playback_speed",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    async def set_playback_speed(
        self, queue_id: str, speed: float, queue_item_id: str | None = None
    ) -> None:
        """
        Set the playback speed for the given queue item.

        Variable playback speed is supported only for audiobooks and podcast episodes.

        If queue_item_id is not provided,
        the speed will be set for the current item in the queue.

        :param queue_id: queue_id of the queue to configure.
        :param speed: playback speed multiplier (0.5 to 3.0). 1.0 = normal speed.
        :param queue_item_id: queue_item_id of the item to set the speed for; the current item
            when omitted.
        """
        queue_id = self._resolve_queue_id(queue_id)
        self._check_player_permission(queue_id)
        if not (0.5 <= speed <= 3.0):
            raise InvalidDataError(f"Playback speed must be between 0.5 and 3.0, got {speed}")
        queue = self._queue_data[queue_id].queue
        if not queue.current_item:
            raise QueueEmpty(
                "Cannot set playback speed: queue is empty",
                translation_key="player_queue_empty",
                translation_owner=self.translation_owner,
                translation_args=[queue.display_name],
            )
        queue_item_id = queue_item_id or queue.current_item.queue_item_id
        queue_item = self.get_item(queue_id, queue_item_id)
        if not queue_item:
            raise InvalidDataError(f"Queue item {queue_item_id} not found in queue")
        if queue_item.media_type not in (MediaType.AUDIOBOOK, MediaType.PODCAST_EPISODE):
            raise InvalidCommand(
                "Variable playback speed is only supported for audiobooks and podcast episodes",
                translation_key="playback_speed_not_supported",
                translation_owner=self.translation_owner,
            )
        if not queue_item.duration:
            raise InvalidCommand(
                "Cannot set playback speed for items with unknown duration",
                translation_key="length_unknown",
                translation_owner=self.translation_owner,
                translation_args=[queue_item.name],
            )
        current_speed = get_playback_speed(queue_item)
        if abs(current_speed - speed) < 0.001:
            return  # no change
        # use extra_attributes of the queue item to store the playback speed
        queue_item.extra_attributes["playback_speed"] = speed
        # mirror onto the queue so corrected_elapsed_time advances in media-time
        # immediately, before the next on_player_elapsed_time_corrected snapshot.
        if queue.current_item and queue.current_item.queue_item_id == queue_item_id:
            # close off the wallclock seconds that already ticked by at the old speed
            # before switching, so corrected_elapsed_time doesn't multiply them by the new speed
            if queue.state == PlaybackState.PLAYING:
                queue.elapsed_time = self._item_position(queue)
                queue.elapsed_time_last_updated = time.time()
            queue.playback_speed = speed
        self.signal_update(queue_id)
        if queue.state == PlaybackState.PLAYING:
            with self.mass.players.without_member_power_on():
                await self.resume(queue_id)

    @api_command(
        "player_queues/play_media", required_scope=Scope.QUEUES_CONTROL, allow_impersonation=True
    )
    async def play_media(  # noqa: PLR0913
        self,
        queue_id: str,
        media: MediaItemType | ItemMapping | str | list[MediaItemType | ItemMapping | str],
        option: QueueOption | None = None,
        radio_mode: bool = False,
        start_item: PlayableMediaItemType | str | None = None,
        sort_by: str | None = None,
        start_from_beginning: bool = False,
        shuffle: bool | None = None,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        start_position: float | None = None,
        pin_source: bool = False,
    ) -> None:
        """
        Play media item(s) on the given queue.

        :param queue_id: The queue_id of the queue to play media on.
        :param media: Media that should be played (MediaItem(s) and/or uri's).
        :param option: Which enqueue mode to use.
        :param radio_mode: Deprecated — translated to a radio_playlist:// dynamic playlist;
            prefer enqueuing that URI directly.
        :param start_item: Optional item to start the playlist or album from.
        :param sort_by: Deprecated, use sort_field and sort_direction: the sort key of an
            outdated client, which only counts when no sort_field is given.
        :param start_from_beginning: Deprecated, use start_position=0: an outdated client's
            flag, which only counts when no start_position is given.
        :param shuffle: Turn the queue's shuffle on or off along with this command, for any
            option; a dynamic source (an always-on smart mix) stays shuffled. Omit to follow the
            queue's own shuffle setting, which playing or replacing media with an order of its
            own (album, podcast, episode, audiobook) switches off; the first item
            of a batch decides for the whole batch. A play next batch keeps its own order unless
            this is True.
        :param sort_field: Play an album or playlist in the order its tracks listing shows for
            this sort field, before applying start_item; the listing's default when omitted.
        :param sort_direction: Sort direction, the field's default when omitted.
        :param start_position: Position in seconds to start an audiobook or episode at, e.g. a
            bookmark, instead of its resume position; for a podcast, the episode it resolves
            to. The stored progress itself is left untouched.
        :param pin_source: Play the copy a track or album uri (or item) of a music provider names,
            instead of the one Music Assistant picks by the source selection settings; another
            copy only plays when that one can not. For an album it holds for every track that
            version of the album has; a library track it does not have plays as without this,
            and a track that only another source of the album lists is left out. A library
            uri names no copy and is played as without this, and so is any playlist, artist,
            genre, podcast or folder. Media added to a dynamic queue is mixed in from the copies
            Music Assistant picks, unless it is added to play next.
        :raises InvalidDataError: When the sort key is unknown, an album or playlist does
            not offer the sort field, or a start position does not fit a single audiobook,
            podcast or episode, or comes with a chapter of an audiobook.
        :raises PlayerCommandFailed: When the player the media would play on plays no audio,
            such as a light or a screen.
        """
        self._check_player_permission(queue_id)
        if not (queue := self.get(queue_id)):
            raise PlayerUnavailableError(f"Queue {self.player_id_for(queue_id)} is not available")
        # the request plays on the queue's player, with the queue that player holds after the
        # waits below
        player_id = self.player_id_for(queue.queue_id)
        # another command that takes the place of the request counts from here
        with (
            suppress(StartDropped),
            self._as_play_action(player_id) as action,
            ExitStack() as making_way,
        ):
            # a request with a sort that is not offered is rejected before anything is played
            sort_field, sort_direction = await _resolve_play_sort(
                media, sort_field, sort_direction, sort_by
            )
            # and so is one with a start position that has nothing to start
            start_position = await _resolve_start_position(
                media, start_item, start_position, start_from_beginning
            )
            # A live source is not queue content: it plays on the player while the queue
            # keeps its own items. Selecting it is the real operation, so a play request
            # naming one is forwarded there rather than enqueued.
            if (
                source_uri := await _resolve_audio_source_request(media, self.translation_owner)
            ) is not None:
                # selecting a source takes the player out of its group, so a player that plays no
                # audio is refused first
                self._check_plays_audio(player_id)
                if not action.gave_way:
                    await self.mass.players.select_source(player_id, source_uri)
                return
            action.starts_playback = await self._starts_playback(
                media, self.queue_id_for(player_id), option, radio_mode
            )
            self._make_way_for_request(making_way, action, player_id)
            # the player whose queue the request goes to: the player itself or the owner of its
            # group
            player_id, option = await self._get_play_media_target(
                player_id, media, option, radio_mode
            )
            action.player_ids.add(player_id)
            # a player that plays no audio is refused before its queue is loaded or it is taken
            # out of its group
            self._check_plays_audio(player_id)
            details = (
                radio_mode,
                start_item,
                sort_field,
                sort_direction,
                shuffle,
                start_position,
                pin_source,
            )
            try:
                async with self._ready_to_play_media(action, player_id, media, option, radio_mode):
                    # Lock is acquired by the @handle_play_action decorator on the internal handler
                    await self._handle_play_media(
                        self.queue_id_for(player_id), media, option, *details
                    )
            except RequestDropped:
                # media that is only enqueued still goes in, behind the command that took its place
                option = await self._get_default_option(player_id, media, radio_mode)
                if option in ENQUEUE_ONLY_OPTIONS:
                    await self._handle_play_media(
                        self.queue_id_for(player_id), media, option, *details
                    )

    @api_command(
        "player_queues/move_item",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    def move_item(self, queue_id: str, queue_item_id: str, pos_shift: int = 1) -> None:
        """
        Move queue item x up/down the queue.

        An item that was already played, is playing or is lined up next can not be moved; a move
        that would land before such an item or past the end of the queue does nothing.

        :param queue_id: queue_id of the queue to process this request.
        :param queue_item_id: queue_item_id of the item to move.
        :param pos_shift: Move the item this many positions down when positive, up when
            negative, or to the front of the upcoming items when 0.
        """
        queue_id = self._resolve_queue_id(queue_id)
        self._check_player_permission(queue_id)
        item_index = self.index_by_id(queue_id, queue_item_id)
        if item_index is None:
            raise InvalidDataError(f"Item {queue_item_id} not found in queue")
        boundary_index = self._locked_index(queue_id)
        if boundary_index is not None and item_index <= boundary_index:
            raise self._locked_item_error(queue_id)

        queue_items = self._queue_data[queue_id].items
        queue_items = queue_items.copy()

        lowest_index = boundary_index + 1 if boundary_index is not None else 0
        new_index = lowest_index if pos_shift == 0 else item_index + pos_shift
        if new_index < lowest_index or new_index > len(queue_items):
            return
        # move the item in the list; the user picked its place, so it is no longer Autoplay's
        moved_item = queue_items.pop(item_index)
        moved_item.added_by_autoplay = False
        queue_items.insert(new_index, moved_item)
        self.update_items(queue_id, queue_items)

    @api_command(
        "player_queues/move_item_end",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    def move_item_end(self, queue_id: str, queue_item_id: str) -> None:
        """
        Move queue item to the end of the queue, in front of the tracks Autoplay added.

        An item that was already played, is playing or is lined up next can not be moved.

        :param queue_id: queue_id of the queue to process this request.
        :param queue_item_id: queue_item_id of the item to move.
        """
        queue_id = self._resolve_queue_id(queue_id)
        self._check_player_permission(queue_id)
        item_index = self.index_by_id(queue_id, queue_item_id)
        if item_index is None:
            raise InvalidDataError(f"Item {queue_item_id} not found in queue")
        boundary_index = self._locked_index(queue_id)
        if boundary_index is not None and item_index <= boundary_index:
            raise self._locked_item_error(queue_id)

        queue_items = self._queue_data[queue_id].items.copy()
        moved_item = queue_items.pop(item_index)
        lowest_index = boundary_index + 1 if boundary_index is not None else 0
        new_index = first_autoplay_index(queue_items, lowest_index)
        if new_index == item_index and not moved_item.added_by_autoplay:
            return
        # move the item in the list; the user picked its place, so it is no longer Autoplay's
        moved_item.added_by_autoplay = False
        queue_items.insert(new_index, moved_item)
        self.update_items(queue_id, queue_items)

    @api_command(
        "player_queues/delete_item",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    def delete_item(self, queue_id: str, item_id_or_index: int | str) -> None:
        """
        Delete item (by id or index) from the queue.

        An item that was already played, is playing or is lined up next can not be deleted.

        :param queue_id: queue_id of the queue to delete the item from.
        :param item_id_or_index: queue_item_id of the item, or its index in the queue.
        """
        queue_id = self._resolve_queue_id(queue_id)
        self._check_player_permission(queue_id)
        if isinstance(item_id_or_index, str):
            item_index = self.index_by_id(queue_id, item_id_or_index)
            if item_index is None:
                raise InvalidDataError(f"Item {item_id_or_index} not found in queue")
        else:
            item_index = item_id_or_index
        boundary_index = self._locked_index(queue_id)
        if boundary_index is not None and item_index <= boundary_index:
            raise self._locked_item_error(queue_id)
        queue_items = self._queue_data[queue_id].items.copy()
        queue_items.pop(item_index)
        self.update_items(queue_id, queue_items)

    @api_command(
        "player_queues/clear",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    def clear(self, queue_id: str, skip_stop: bool = False) -> None:
        """
        Clear all items in the queue, switching shuffle off with them.

        :param queue_id: queue_id of the queue to clear.
        :param skip_stop: Leave the player alone instead of stopping its playback.
        """
        queue_id = self._resolve_queue_id(queue_id)
        self._check_player_permission(queue_id)
        self._clear(queue_id, skip_stop)
        # clearing is an explicit "start over" gesture by the user, so a shuffle that belonged to
        # the discarded content must not carry over into whatever is played next
        self._reset_shuffle(queue_id)

    def mark_ended(self, queue_id: str) -> None:
        """
        Mark a queue as played to its end, keeping its items so it can be replayed.

        The playback position is parked on the last item rather than cleared: a null index is
        indistinguishable from a queue that was loaded but never started, and an index past the
        end is silently misread by everything that does arithmetic on it. `ended` is what tells
        clients the queue finished, and pressing play starts it over from the first item.

        :param queue_id: The queue_id of the queue that reached its end.
        """
        queue_data = self._queue_data[queue_id]
        queue = queue_data.queue
        queue_data.announcement_position = None
        if not queue_data.items:
            # nothing to replay, so there is nothing to advertise as finished either
            self._clear(queue_id)
            return
        self._clear_sleep_timer(queue_id)
        self.mass.streams.audio_processing.clear(queue_id)
        queue_data.halted_by_command = False
        queue.ended = True
        queue.current_index = len(queue_data.items) - 1
        queue.current_item = queue_data.items[-1]
        queue.next_item = None
        queue.elapsed_time = 0
        queue.elapsed_time_last_updated = time.time()
        queue.index_in_buffer = None
        queue.resume_pos = 0
        self.mass.create_task(self._cleanup_queue_audio_data(queue_id))
        self.signal_update(queue_id)

    @api_command(
        "player_queues/add_to_playlist",
        required_scope=Scope.LIBRARY_WRITE,
        allow_impersonation=True,
    )
    async def add_to_playlist(self, queue_id: str, db_playlist_id: str | int) -> BackgroundTask:
        """
        Add the items of a queue to an existing library playlist.

        :param queue_id: The queue_id of the queue to take the items from.
        :param db_playlist_id: Library playlist id to add the items to.
        :return: Managed background task for the playlist update.
        """
        queue_id = self._resolve_queue_id(queue_id)
        items = await self._playlist_items(queue_id)
        return await self.mass.music.playlists.add_playlist_items(db_playlist_id, items)

    @api_command(
        "player_queues/save_as_playlist",
        required_scope=Scope.LIBRARY_WRITE,
        allow_impersonation=True,
    )
    async def save_as_playlist(self, queue_id: str, name: str) -> BackgroundTask:
        """
        Save the current queue items as a new playlist.

        :param queue_id: The queue_id of the queue to save.
        :param name: The name for the new playlist.
        :return: Managed background task that fills the new playlist.
        """
        queue_id = self._resolve_queue_id(queue_id)
        items = await self._playlist_items(queue_id)
        playlist = await self.mass.music.playlists.create_playlist(name)
        return await self.mass.music.playlists.add_playlist_items(playlist.item_id, items)

    @api_command(
        "player_queues/stop",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    async def stop(self, queue_id: str) -> None:
        """
        Handle STOP command for given queue.

        :param queue_id: queue_id of the playerqueue to handle the command.
        """
        queue_id = self._resolve_queue_id(queue_id)
        self._check_player_permission(queue_id)
        # a step (next, previous) that still starts its item, and any start that still loads what
        # it plays, ends here: the stop does not wait for that to play
        with self._in_place_of_step(queue_id, drop_loading=True):
            await self._handle_stop(queue_id)

    @api_command(
        "player_queues/play",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    async def play(self, queue_id: str) -> None:
        """
        Handle PLAY command for given queue.

        :param queue_id: queue_id of the playerqueue to handle the command.
        """
        self._check_player_permission(queue_id)
        if not self.get(queue_id):
            raise PlayerUnavailableError(f"Queue {self.player_id_for(queue_id)} is not available")
        await self._handle_play(queue_id)

    @api_command(
        "player_queues/pause",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    async def pause(self, queue_id: str) -> None:
        """
        Handle PAUSE command for given queue.

        :param queue_id: queue_id of the playerqueue to handle the command.
        """
        queue_id = self._resolve_queue_id(queue_id)
        self._check_player_permission(queue_id)
        if (queue_data := self._queue_data.get(queue_id)) and (
            queue_data.step is not None
            or (queue_data.loading_start is not None and queue_data.loading_start.index is not None)
        ):
            # its player plays the item before it, or nothing: the queue pauses where the item it
            # stepped to, or that it loads, starts
            with self._in_place_of_step(queue_id, drop_loading=True):
                await self._handle_stop(queue_id, pause=True)
            return
        # what still looks up what to play, or waits for its turn, does not play after the pause
        self._drop_waiting_starts(queue_id)
        self._drop_loading(queue_id)
        self._set_transitioning(queue_id, False)
        if not (queue := self.get(queue_id)):
            return
        queue_active = queue.active
        pauses_playback = queue.active and queue.state == PlaybackState.PLAYING
        if pauses_playback:
            queue.resume_pos = int(self._item_position(queue))
            self._queue_data[queue_id].halted_by_command = True
        if (
            player := self.mass.players.get_player(self.player_id_for(queue_id))
        ) is not None and player.offline_by_power_control:
            # a player switched off at its power control has nothing to pause
            self.mass.players._cancel_power_on(player)
            return
        if player is not None:
            # a start of the player that still waits for its switched-off members ends here
            self.mass.players._cancel_member_power_ons(player)
        # Use internal handler to avoid circular redirect
        # (cmd_pause redirects to queue.pause, which calls cmd_pause again)
        try:
            await self.mass.players._handle_cmd_pause(self.player_id_for(queue_id))
        except Exception:
            if pauses_playback and (queue_data := self._queue_data.get(queue_id)):
                # the pause did not go through, so the queue plays on
                queue_data.halted_by_command = False
            raise
        queue_data = self._queue_data.get(queue_id)
        if queue_data is None or not queue_data.own_play_action:
            # a stream slot that is still kept for the queue is free to everyone again; a play
            # action of the queue still plays its track and keeps it
            self._end_stream_slot_reservations(queue_id)

        # we auto stop a player from paused when its paused for the configured pause timeout
        if (
            queue_active
            and (queue_player := self.mass.players.get_player(self.player_id_for(queue_id)))
            and not queue_player.extra_data.get(ATTR_ANNOUNCEMENT_IN_PROGRESS)
        ):
            self._start_pause_watch(queue_id, queue_player)

    @api_command(
        "player_queues/play_pause",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    async def play_pause(self, queue_id: str) -> None:
        """
        Toggle play/pause on given playerqueue.

        :param queue_id: queue_id of the queue to handle the command.
        """
        if (queue := self.get(queue_id)) and queue.state == PlaybackState.PLAYING:
            await self.pause(queue_id)
            return
        await self.play(queue_id)

    @api_command(
        "player_queues/next",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    async def next(self, queue_id: str) -> None:
        """
        Handle NEXT TRACK command for given queue.

        :param queue_id: queue_id of the queue to handle the command.
        """
        await self._step(queue_id, self._index_of_next)

    @api_command(
        "player_queues/previous",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    async def previous(self, queue_id: str) -> None:
        """
        Handle PREVIOUS TRACK command for given queue.

        :param queue_id: queue_id of the queue to handle the command.
        """
        await self._step(queue_id, self._index_of_previous)

    @api_command(
        "player_queues/skip",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    async def skip(self, queue_id: str, seconds: int = 10) -> None:
        """
        Handle SKIP command for given queue.

        Quick repeated presses add up into a single jump.

        :param queue_id: queue_id of the queue to handle the command.
        :param seconds: number of seconds to skip in the current item, negative to skip back.
        """
        queue_id = self._resolve_queue_id(queue_id)
        self._check_player_permission(queue_id)
        queue = self._require_active_queue(queue_id)
        if (current_item := queue.current_item) is None:
            raise InvalidCommand(
                f"Queue {queue.display_name} has no item(s) loaded.",
                translation_key="player_queue_empty",
                translation_owner=self.translation_owner,
                translation_args=[queue.display_name],
            )
        if not current_item.duration:
            raise InvalidCommand(
                "Can not skip in items without duration.",
                translation_key="length_unknown",
                translation_owner=self.translation_owner,
                translation_args=[current_item.name],
            )
        queue_data = self._queue_data[queue_id]
        if queue_data.pending_skip_item_id != current_item.queue_item_id:
            queue_data.pending_skip_seconds = 0
        queue_data.pending_skip_item_id = current_item.queue_item_id
        queue_data.pending_skip_seconds += seconds
        try:
            await self._apply_pending_skip(queue_id)
        except asyncio.CancelledError, PlayerUnavailableError:
            # a press cancelled while waiting takes back its offset, unless it was already
            # applied, and so does one whose wait for the members of a group was called off
            if queue_data.pending_skip_item_id == current_item.queue_item_id:
                queue_data.pending_skip_seconds -= seconds
            raise

    @api_command(
        "player_queues/seek",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    @handle_play_action(starts_unless_playing=True)
    async def seek(self, queue_id: str, position: int = 10) -> None:
        """
        Handle SEEK command for given queue.

        :param queue_id: queue_id of the queue to handle the command.
        :param position: position in seconds to seek to in the current playing item.
        """
        self._check_player_permission(queue_id)
        if not self._start_goes_ahead():
            return
        queue = self._require_active_queue(queue_id)
        queue_player = self.mass.players.get_player(self.player_id_for(queue_id), True)
        if queue_player is None:
            raise PlayerUnavailableError(f"Player {self.player_id_for(queue_id)} is not available")
        if not queue.current_item:
            raise InvalidCommand(
                f"Queue {queue_player.name} has no item(s) loaded.",
                translation_key="player_queue_empty",
                translation_owner=self.translation_owner,
                translation_args=[queue.display_name],
            )
        if not queue.current_item.duration:
            raise InvalidCommand(
                "Can not seek items without duration.",
                translation_key="length_unknown",
                translation_owner=self.translation_owner,
                translation_args=[queue.current_item.name],
            )
        position = max(0, int(position))
        if position > queue.current_item.duration:
            raise InvalidCommand(
                "Can not seek outside of duration range.",
                translation_key="seek_past_end",
                translation_owner=self.translation_owner,
                translation_args=[queue.current_item.name],
            )
        if queue.current_index is None:
            raise InvalidCommand(f"Queue {queue_player.name} has no current index.")
        # Publish the seek target before the player gets there to prevent progress snapback.
        queue.elapsed_time = position
        queue.elapsed_time_last_updated = time.time()
        self.signal_update(queue_id)
        if (protocol := self._get_file_seek_protocol(queue_player, queue, position)) is not None:
            await self._seek_in_file(queue, protocol, position)
            return
        await self._play_index(queue_id, queue.current_index, position, fade_in=False)

    @api_command(
        "player_queues/resume",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    @handle_play_action(switched_off=SwitchedOffAction.POWER_ON)
    async def resume(self, queue_id: str, fade_in: bool | None = None) -> None:
        """
        Handle RESUME command for given queue.

        The current item plays on from where it was left; a queue that played to its end starts
        over from its first item.

        :param queue_id: queue_id of the queue to handle the command.
        :param fade_in: Fade the item in, unless the queue already plays; omit to fade in only
            when the item resumes past its start on a player that has been idle for over a minute.
        """
        self._check_player_permission(queue_id)
        queue = self._queue_data[queue_id].queue
        queue_items = self._queue_data[queue_id].items
        resume_item = queue.current_item
        if resume_item and self.index_by_id(queue_id, resume_item.queue_item_id) is None:
            # the item the queue is parked on is no longer in it: fall back to the current
            # index (or the first item) below instead of failing on the missing item
            resume_item = None
        queue_player = self.mass.players.get_player(self.player_id_for(queue_id))
        # Queue can still look PLAYING during announce.
        # Don't trust the wall clock — use the parked resume_pos instead.
        announcement_in_progress = bool(
            queue_player and queue_player.extra_data.get(ATTR_ANNOUNCEMENT_IN_PROGRESS)
        )
        if queue.state == PlaybackState.PLAYING and not announcement_in_progress:
            # resume requested while already playing,
            # use current position as resume position
            resume_pos = self._item_position(queue)
            fade_in = False
        elif self._queue_data[queue_id].transitioning:
            # a step (next, previous) that has not played yet put the queue on this item,
            # which starts as that step would have started it
            resume_pos = 0
        else:
            resume_pos = queue.resume_pos or self._last_played_position(queue)

        if queue.ended and len(queue_items) > 0:
            # the queue played to its end and is parked on its last item,
            # so pressing play starts it over from the beginning
            resume_item = queue_items[0]
            resume_pos = 0
        elif not resume_item and len(queue_items) > 0:
            # no (valid) current item: start at the current index, or over from the beginning
            # when there is none or it lies beyond the items
            resume_item = self.get_item(queue_id, queue.current_index) or queue_items[0]
            resume_pos = 0

        if resume_item is not None:
            if queue_player is None:
                raise PlayerUnavailableError(
                    f"Player {self.player_id_for(queue_id)} is not available"
                )
            if (
                fade_in is None
                and queue_player.playback_state == PlaybackState.IDLE
                and (time.time() - queue.elapsed_time_last_updated) > 60
            ):
                # enable fade in effect if the player is idle for a while
                fade_in = resume_pos > 0
            if resume_item.media_type in (MediaType.RADIO, MediaType.AUDIO_SOURCE):
                # we're not able to skip in online radio or a live source so this is pointless
                resume_pos = 0
            await self.play_index(
                queue_id, resume_item.queue_item_id, int(resume_pos), fade_in or False
            )
        else:
            msg = f"Resume queue requested but queue {queue.display_name} is empty"
            raise QueueEmpty(
                msg,
                translation_key="player_queue_empty",
                translation_owner=self.translation_owner,
                translation_args=[queue.display_name],
            )

    @api_command(
        "player_queues/play_index",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    async def play_index(
        self,
        queue_id: str,
        index: int | str,
        seek_position: int = 0,
        fade_in: bool = False,
    ) -> None:
        """
        Play item at index (or item_id) X in queue.

        An item that can not be played is skipped for the first playable item after it.

        :param queue_id: queue_id of the queue to play.
        :param index: The index of the item in the queue, or its queue_item_id.
        :param seek_position: The position in seconds to start the item at; 0 starts an
            audiobook or episode at its resume position (unless the queue played to its end)
            and any other item at its start.
        :param fade_in: Fade the item in.
        """
        queue_id = self._resolve_queue_id(queue_id)
        self._check_player_permission(queue_id)
        # what the server plays on by itself waits for a start that still loads what a user picked,
        # and so does a part of another command, such as a resume, that does not take its place
        drop_loading = not (
            self.mass.players.continues_playback() or asyncio.current_task() in self._play_actions
        )
        with self._in_place_of_step(queue_id, drop_loading=drop_loading):
            await self._handle_play_index(queue_id, index, seek_position or None, fade_in)

    @api_command(
        "player_queues/transfer",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    async def transfer_queue(  # noqa: PLR0915
        self,
        source_queue_id: str,
        target_queue_id: str,
        auto_play: bool | None = None,
    ) -> None:
        """
        Move the music of a player to another player, by swapping the queues of the two players.

        Each of the two queues that is not idle is stopped first; a target player that plays
        another source plays on until the moved music starts. The target player then holds the
        source's queue, with its items, position and play settings; the source player holds the
        queue the target had, emptied, with the play settings the source had. Each player keeps
        its own queue settings, name and overlay.

        :param source_queue_id: The queue to move, or the id of its player.
        :param target_queue_id: The queue of the player to move it to, or the id of that player.
        :param auto_play: Start playback on the target; omit to play only when the source
            was playing.
        :raises QueueEmpty: When the source queue has no items.
        """
        source_queue_id = self._resolve_queue_id(source_queue_id)
        target_queue_id = self._resolve_queue_id(target_queue_id)
        self._check_player_permission(source_queue_id)
        self._check_player_permission(target_queue_id)
        # a move of the queue of either player while this one waits gives it another queue, so
        # the move works on the two players and finds their queues once it holds both
        source_player_id = self.player_id_for(source_queue_id)
        target_player_id = self.player_id_for(target_queue_id)
        # a switched-off target the transfer plays on is powered on before the locks are taken,
        # as a play action does: waiting for its device outlasts the wait for a player's lock.
        # The same goes for the switched-off members of a group it plays on
        plays_on_target = auto_play
        if plays_on_target is None:
            source = self.get(source_queue_id)
            plays_on_target = source is not None and source.state == PlaybackState.PLAYING
        target_player = self.mass.players.get_player(target_player_id)
        async with AsyncExitStack() as stack:
            # the target gets the items of the source, which take the place of a step (next,
            # previous) or a start on it that has not played yet
            stack.enter_context(self._in_place_of_step(target_queue_id, drop_loading=True))
            # a target that does not play shows the transfer from the start of the power on
            start_up_indicator = stack.enter_context(ExitStack())
            shows_start_up = False
            if plays_on_target and target_player is not None:
                if target_player.type == PlayerType.GROUP:
                    if self.mass.players._members_to_power_on(target_player):
                        shows_start_up = True
                        start_up_indicator.enter_context(self._show_play_action(target_queue_id))
                    await self.mass.players._power_on_members(target_player)
                elif (
                    target_player.offline_by_power_control
                    and target_player.type in PLAYBACK_TARGET_TYPES
                ):
                    shows_start_up = True
                    start_up_indicator.enter_context(self._show_play_action(target_queue_id))
                    await self.mass.players._power_on_switched_off_player(target_player_id)
            # both queues change here, and a play action on either runs under its player's lock:
            # hold both players until the target plays, so neither runs in the middle of the other
            await stack.enter_async_context(
                self.mass.players.get_playback_locks(source_player_id, target_player_id)
            )
            source_queue_id = self.queue_id_for(source_player_id)
            target_queue_id = self.queue_id_for(target_player_id)
            if not (source_queue := self.get(source_queue_id)):
                raise PlayerUnavailableError(f"Queue {source_player_id} is not available")
            if not self.get(target_queue_id):
                raise PlayerUnavailableError(f"Queue {target_player_id} is not available")
            if not self._queue_data[source_queue_id].items:
                # the target would lose its own items to an empty queue
                raise QueueEmpty(
                    f"Queue {source_queue.display_name} has no items to transfer",
                    translation_key="player_queue_empty",
                    translation_owner=self.translation_owner,
                    translation_args=[source_queue.display_name],
                )
            if auto_play is None:
                auto_play = source_queue.state == PlaybackState.PLAYING

            await self._prepare_transfer_target(target_queue_id, auto_play)

            # capture where the source is before stopping it (a stop resets that)
            current_item = source_queue.current_item
            position = self._position_to_keep(source_queue, source_queue.corrected_elapsed_time)
            # stop the players synchronously, so neither stop races with the target's sync group
            # formation or protocol switching. The target stops too: its stream would play on
            # from the queue that the source holds after the swap
            for queue_id in dict.fromkeys((source_queue_id, target_queue_id)):
                if self._queue_data[queue_id].queue.state != PlaybackState.IDLE:
                    await self.stop(queue_id)
            if source_queue_id != target_queue_id:
                self._swap_queues(source_queue_id, target_queue_id, position)
                if shows_start_up:
                    # the target holds the moved queue now, which shows the start up instead
                    start_up_indicator.close()
                    start_up_indicator.enter_context(self._show_play_action(source_queue_id))
            start: Callable[[], Awaitable[None]] | None = None
            if (
                auto_play
                and not source_queue.ended
                and current_item is not None
                and self.index_by_id(source_queue_id, current_item.queue_item_id) is not None
            ):
                # the target's player can still report the media it played before, which resume()
                # would read as this item's position: start the item where the source was instead
                start_position = 0 if current_item.media_type == MediaType.RADIO else position
                start = functools.partial(
                    self.play_index, source_queue_id, current_item.queue_item_id, start_position
                )
            elif auto_play:
                start = functools.partial(self.resume, source_queue_id)
            if start is not None and self.mass.players.holds_playback_owner_lock(target_player_id):
                await start()
                start = None
        if start is not None:
            # the target got another owner while it was held (it joined a group): its start takes
            # that owner's lock first, so it runs as a play action of its own once both players
            # are let go of
            await start()

    # Interaction with the players controller

    @contextmanager
    def changing_hands(self, *queue_ids: str) -> Iterator[None]:
        """
        Let queues follow no report of any player while their players hand them over.

        Also for a player that plays something else than its queue meanwhile, such as a room
        correction test signal. At the end of the block, or once it starts playback of its own,
        each queue follows the player it belongs to then.

        :param queue_ids: The queues that change players, or whose player plays something else.
        """
        self._queues_changing_hands.update(queue_ids)
        try:
            yield
        finally:
            self._queues_changing_hands.difference_update(queue_ids)
            for queue_id in queue_ids:
                player = self.mass.players.get_player(self.player_id_for(queue_id))
                if player is not None:
                    self.on_player_update(player, {})

    def move_playing_queue(self, source_queue_id: str, target_queue_id: str) -> None:
        """
        Move a playing queue to the player of another queue, which already plays its music.

        For a player that takes the playback session of the source's player over. The target
        player holds the source's queue, which plays on as it played; the source player holds
        the target's queue, emptied and idle. Each player keeps its queue settings, name and
        overlay. A sleep timer that waits for a point in the moved queue is cleared, on the queue
        and on the source player. Checks no permissions. Call it within `changing_hands` of both
        queues, so neither follows a player report until the session plays on the target.

        :param source_queue_id: The queue that plays.
        :param target_queue_id: The queue of the player that plays the music on.
        """
        self._clear_sleep_timer(source_queue_id)
        self._swap_queues(source_queue_id, target_queue_id, None)

    async def on_player_register(self, player: Player) -> None:
        """
        Register PlayerQueue for given player/queue id.

        The player must have its queue id already (see ensure_queue_id).
        """
        queue_id = self.queue_id_for(player.player_id)
        saved_under = await self._adopt_stored_queue(player.player_id, queue_id)
        queue_data: PlayerQueueData | None = None
        # try to restore previous state
        try:
            if prev_state := await self.mass.cache.get(
                key=saved_under,
                provider=self.domain,
                category=CACHE_CATEGORY_PLAYER_QUEUE_STATE,
            ):
                prev_items = await self.mass.cache.get(
                    key=saved_under,
                    provider=self.domain,
                    category=CACHE_CATEGORY_PLAYER_QUEUE_ITEMS,
                    default=[],
                )
                queue_data = PlayerQueueData.from_cache(prev_state, prev_items, queue_id)
        except Exception as err:  # noqa: BLE001 - a broken saved queue must not block the player
            self.logger.warning(
                "Failed to restore the queue(items) for %s - %s",
                player.name,
                str(err),
            )
            # Reset to clean state on failure
            queue_data = None
        restored = queue_data is not None
        if queue_data is None:
            queue_data = PlayerQueueData(
                queue=PlayerQueue(
                    queue_id=queue_id,
                    active=False,
                    display_name=player.name,
                    available=player.available,
                    items=0,
                )
            )
        # new queues and queues restored without a pinned override follow the global defaults
        self._resolve_default_toggles(queue_data)
        if self.mass.players.get_player(self.player_id_for(queue_id)) is not player:
            # the player was removed while its queue was restored
            return
        self._queue_data[queue_id] = queue_data
        if restored:
            # write both rows again so their expiration restarts, also for a queue that never changes
            queue_data.items_cache_dirty = True
            self._schedule_queue_save(queue_id)
        # always call update to calculate state etc
        self.on_player_update(player, {})
        self.mass.signal_event(EventType.QUEUE_ADDED, object_id=queue_id, data=queue_data.queue)

    def on_player_update(
        self,
        player: Player,
        changed_values: dict[str, tuple[Any, Any]],
    ) -> None:
        """
        Update the queue from the current state of its player.

        The players controller calls this shortly after the player's state changed and after
        each poll tick while the player plays; a burst of these runs it once. The queue
        controller calls it directly where it recalculates a queue (registration, the end of an
        announcement or a play action), and so does a provider whose state change the players
        controller does not see.

        :param player: The player whose queue to update.
        :param changed_values: Not used.
        """
        queue_id = self.queue_id_for(player.player_id)
        if queue_id in self._queues_changing_hands:
            return
        if (queue := self.get(queue_id)) is None:
            # race condition
            return
        if player.extra_data.get(ATTR_ANNOUNCEMENT_IN_PROGRESS):
            # do nothing while the announcement is in progress
            return
        self._refresh_crossfade_available(queue_id)
        # determine if this queue is currently active for this player
        queue.active = player.active_source in (queue.queue_id, None)
        if not queue.active and self._queue_data[queue_id].prev_state is None:
            queue.state = PlaybackState.IDLE
            # return early if the queue is not active and we have no previous state
            return
        if self._queue_data[queue_id].transitioning:
            # we're currently transitioning to a new track,
            # ignore updates from the player during this time
            return
        # queue is active and preflight checks passed, update the queue details
        was_playing = queue.state == PlaybackState.PLAYING
        self._update_queue_from_player(player)
        queue_data = self._queue_data[queue_id]
        if (
            was_playing
            and queue.state == PlaybackState.PAUSED
            # paused on the stream of this queue, not on another source of the player
            and player.active_source == queue_id
            and queue_data.session_id is not None
        ):
            if not queue_data.halted_by_command:
                # paused at the device itself: a stop at the pause timeout resumes from here,
                # not from where an earlier pause command left the queue
                queue.resume_pos = int(self._last_played_position(queue))
            self._start_pause_watch(queue_id, player)

    def on_player_unpaused(self, queue_id: str) -> None:
        """
        Call when the paused player of a queue was told to play on.

        :param queue_id: The queue the player plays.
        """
        if (queue_data := self.queue_data_or_none(queue_id)) is not None:
            queue_data.halted_by_command = False

    def hold_for_announcement(self, queue_id: str) -> bool:
        """
        Mark a playing queue as interrupted by an announcement, at its resume position.

        :param queue_id: The queue the announcement stopped.
        :return: Whether the queue is held and has to be released after the announcement.
        """
        if (queue_data := self.queue_data_or_none(queue_id)) is None:
            return False
        queue = queue_data.queue
        if not (queue.active and queue.state == PlaybackState.PLAYING):
            return False
        queue_data.announcement_position = float(queue.resume_pos)
        queue.elapsed_time = queue.resume_pos
        queue.elapsed_time_last_updated = time.time()
        queue.extra_attributes[ATTR_ANNOUNCEMENT_IN_PROGRESS] = True
        self.signal_update(queue_id)
        return True

    def release_after_announcement(self, queue_id: str) -> None:
        """
        Let the queue of a player follow that player again after an announcement played on it.

        :param queue_id: The queue the announcement held.
        """
        if (queue_data := self.queue_data_or_none(queue_id)) is None:
            return
        # a queue that was cleared or ended holds no position either, which the player check covers
        played_again = queue_data.announcement_position is None
        queue_data.announcement_position = None
        held = queue_data.queue.extra_attributes.pop(ATTR_ANNOUNCEMENT_IN_PROGRESS, False)
        # the player's updates were ignored during the clip, also by a queue it did not hold; a
        # queue that plays again follows the next report of its player instead
        player = self.mass.players.get_player(self.player_id_for(queue_id))
        if player is not None and not (
            held and played_again and player.playback_state == PlaybackState.PLAYING
        ):
            self.on_player_update(player, {})
        if held:
            self.signal_update(queue_id)

    def on_player_elapsed_time_corrected(self, player: Player) -> None:
        """Correct the queue's timing base if the player's real elapsed_time diverged."""
        queue_id = self.queue_id_for(player.player_id)
        if queue_id in self._queues_changing_hands:
            return
        if (queue := self.get(queue_id)) is None:
            return
        if player.extra_data.get(ATTR_ANNOUNCEMENT_IN_PROGRESS):
            # an announcement's position is not the music's; keep the music's resume state
            return
        if self._queue_data[queue_id].step is not None:
            # the player can still play the item from before a step (next, previous)
            return
        # queue.active still holds the source from the last update. Requiring it and the
        # live source both skips the position jump of joining or leaving a group.
        if not queue.active or player.active_source not in (queue_id, None):
            return
        # a stopped player's position is unreliable, also while it shows as paused: keep the
        # last played position
        if player.fake_paused or player.playback_state not in (
            PlaybackState.PLAYING,
            PlaybackState.PAUSED,
        ):
            return
        player_elapsed = player.corrected_elapsed_time
        if player_elapsed is None:
            return
        if queue.flow_mode and self._queue_data[queue_id].session_id is None:
            # without a session the queue has no flow stream the position could be in
            return
        # queue.elapsed_time is stored in media-time so it can be displayed and
        # used as a resume position directly. The player reports stream-time
        # (post-atempo), so we scale by the current item's playback_speed.
        if queue.flow_mode:
            # _get_flow_position returns media-time in the current item
            # using each playlog entry's recorded speed.
            current_index, elapsed_time = self._get_flow_position(queue, player)
            if current_index != queue.current_index:
                # the jump crossed a track boundary: the elapsed time is in that track
                queue.current_index = current_index
                queue.current_item = current_item = self.get_item(queue_id, current_index)
                queue.next_item = (
                    self.get_next_item(queue_id, current_index)
                    if current_item and current_index is not None
                    else None
                )
            position_in_current_item = queue.current_item is not None
        else:
            playing_item_id = self._parse_player_current_item_id(queue_id, player)
            position_in_current_item = (
                queue.current_item is not None
                and playing_item_id == queue.current_item.queue_item_id
            )
            if playing_item_id is not None and not position_in_current_item:
                # A normal player can report the next track's position before the queue moved
                # to that track: the queue takes both with the player update that follows.
                return
            elapsed_time = player_elapsed
        self._set_position_from_player(queue, elapsed_time)
        if position_in_current_item and self._position_is_reliable(player):
            # The corrected position is where the item really is, also when it is behind
            # positions saved from the clock estimate; resuming from those would skip
            # unheard audio. An unreliable paused position changes nothing here.
            self._move_position_in_item(self._queue_data[queue_id], int(queue.elapsed_time))
            if queue.resume_pos:
                queue.resume_pos = int(queue.elapsed_time)
        self.mass.signal_event(
            EventType.QUEUE_TIME_UPDATED,
            object_id=queue_id,
            data=queue.elapsed_time,
        )

    def on_player_detached(self, player_id: str, provider_unloading: bool = False) -> None:
        """
        Call when the protocol that rendered the audio of a player is detached from it.

        The queue stays, with its items and the position to resume from: only its audio, the
        processing details of that audio and the work that was pending for it are released.
        The audio and its details are kept while the provider unloads and the device still
        fetches the stream of the queue.

        :param player_id: The player whose playback path is gone.
        :param provider_unloading: The protocol goes because its provider unloads, not because
            the provider lost the device.
        """
        queue_id = self.queue_id_for(player_id)
        queue_data = self._queue_data.get(queue_id)
        # only the control of the device is gone then: without its audio the stream would
        # cut the track off and go on with the next one
        keep_audio = (
            provider_unloading
            and queue_data is not None
            and queue_data.session_id is not None
            and bool(self.mass.streams.requested_item_ids(queue_id, queue_data.session_id))
        )
        if not keep_audio:
            self.mass.streams.audio_processing.clear(queue_id)
        self._cancel_pending_playback(queue_id)
        self._set_transitioning(queue_id, False)
        if queue_data is not None:
            if player := self.mass.players.get_player(player_id):
                self._keep_detached_position(queue_data, player)
            if not keep_audio:
                self._release_queue_audio(queue_id, queue_data)

    def on_player_remove(self, player_id: str, permanent: bool) -> None:
        """
        Call when a player is removed from the registry.

        :param player_id: The player whose queue is removed.
        :param permanent: Also delete the queue's persisted state and items.
        """
        queue_id = self.queue_id_for(player_id)
        self.mass.streams.audio_processing.clear(queue_id)
        self._cancel_pending_playback(queue_id)
        # cancel a pending debounced cache write AND an already-started one, so neither can
        # recreate a deleted entry after the player is gone (the timer becomes a task once it fires)
        self.mass.cancel_timer(f"save_queue_cache_{queue_id}")
        self.mass.cancel_task(f"save_queue_cache_{queue_id}")
        if permanent:
            self.purge_saved_queue_of_player(player_id)
        if (queue_data := self._queue_data.pop(queue_id, None)) is not None:
            # no queue removal event exists, so clients get the gone queue as idle
            queue_data.queue.state = PlaybackState.IDLE
            self.mass.signal_event(
                EventType.QUEUE_UPDATED, object_id=queue_id, data=queue_data.queue
            )
            # released here: _cleanup_queue_audio_data looks the queue up, and it is gone now
            self._release_queue_audio(queue_id, queue_data)
        self._managed_pool.forget(queue_id)

    def purge_saved_queue(self, queue_id: str) -> None:
        """Delete the persisted state and items of the given queue."""
        for category in (CACHE_CATEGORY_PLAYER_QUEUE_STATE, CACHE_CATEGORY_PLAYER_QUEUE_ITEMS):
            # a removal runs both the player teardown and the config cleanup, so keep the
            # delete to one task per category instead of one per caller
            self.mass.create_task(
                self.mass.cache.delete(
                    key=queue_id,
                    provider=self.domain,
                    category=category,
                ),
                task_id=f"purge_saved_queue_{queue_id}_{category}",
            )

    def purge_saved_queue_of_player(self, player_id: str) -> None:
        """
        Delete the saved queue of a player that goes for good, also what is stored under its id.

        A queue without stored settings also loses its link to the player, as nothing of it
        is left to come back to.

        :param player_id: The exact id of the player (not a legacy id).
        """
        queue_id = self.queue_id_for(player_id)
        for key in dict.fromkeys((queue_id, player_id)):
            self.purge_saved_queue(key)
        if self.mass.config.get(f"{CONF_PLAYER_QUEUES}/{queue_id}") is None:
            self._retire_queue_id(player_id)

    def forget_queue_config(self, player_id: str) -> None:
        """
        Delete the stored settings of the queue of a player that goes for good, and its link.

        Its saved queue goes with purge_saved_queue_of_player, which a merge calls only once
        this change of the config is saved.

        :param player_id: The exact id of the player (not a legacy id).
        """
        if isinstance(self.mass.config.get(CONF_PLAYER_QUEUES), dict):
            for key in dict.fromkeys((self.queue_id_for(player_id), player_id)):
                self.mass.config.remove(f"{CONF_PLAYER_QUEUES}/{key}")
        self._retire_queue_id(player_id)

    # Interaction with the streams controller

    async def load_next_queue_item(
        self,
        queue_id: str,
        current_item_id: str,
    ) -> QueueItem:
        """
        Load the item that plays after the given one, skipping items that can not be played.

        :param queue_id: The queue to load the next item of.
        :param current_item_id: queue_item_id of the item the next one follows.
        :raises QueueEmpty: When no playable item follows it.
        """
        queue = self.get(queue_id)
        if not queue:
            msg = f"PlayerQueue {queue_id} is not available"
            raise PlayerUnavailableError(msg)
        cur_index = self.index_by_id(queue_id, current_item_id)
        if cur_index is None:
            # this is just a guard for bad data
            raise QueueEmpty("Invalid item id for queue given.")
        next_item: QueueItem | None = None
        idx = 0
        while True:
            next_index = self._get_next_index(queue_id, cur_index + idx)
            if next_index is None:
                raise QueueEmpty("No more tracks left in the queue.")
            queue_item = self.get_item(queue_id, next_index)
            if queue_item is None:
                raise QueueEmpty("No more tracks left in the queue.")
            if idx >= _NEXT_ITEM_LOOKAHEAD:
                # we only allow so many retries to prevent infinite loops
                raise QueueEmpty("No more (playable) tracks left in the queue.")
            try:
                # a repeat plays the item over from the start, not from where it was left off
                seek_position = (
                    await self._get_resume_position(queue_item) if next_index > cur_index else 0
                )
                await self._load_item(queue_item, seek_position=seek_position)
                if (
                    self.index_by_id(queue_id, queue_item.queue_item_id) is None
                    and (rebuilt_index := self.index_by_id(queue_id, current_item_id)) is not None
                ):
                    # the upcoming items were replaced while this one loaded (a mix that
                    # refilled), so go on with the item that took its place
                    cur_index, idx = rebuilt_index, 0
                    continue
                # we're all set, this is our next item
                next_item = queue_item
                break
            except ProviderStreamLimitError:
                # transient source capacity, do not burn a playable item over it
                raise
            except (MediaNotFoundError, AudioError) as err:
                # No stream details found, skip this QueueItem
                self.logger.warning(
                    "Skipping unplayable item %s (%s): %s", queue_item.name, queue_item.uri, err
                )
                queue_item.available = False
                idx += 1
        if idx != 0:
            # we skipped some items, signal a queue items update
            self.update_items(queue_id, self._queue_data[queue_id].items)
        if next_item is None:
            raise QueueEmpty("No more (playable) tracks left in the queue.")

        if (
            next_item.streamdetails is not None
            and (protocol := self.get_playback_protocol(queue_id)) is not None
            and (start := self.mass.streams.start_after_fade(protocol, next_item)) is not None
        ):
            # a player that fetches ahead has the item already, with a part of it in the end of
            # the item before
            next_item.streamdetails.seek_position = start

        # carry playback_speed forward across consecutive audiobook/podcast items
        current_item = self.get_item(queue_id, current_item_id)
        if (
            current_item
            and current_item.media_type in (MediaType.AUDIOBOOK, MediaType.PODCAST_EPISODE)
            and next_item.media_type in (MediaType.AUDIOBOOK, MediaType.PODCAST_EPISODE)
        ):
            next_item.extra_attributes["playback_speed"] = current_item.extra_attributes.get(
                "playback_speed", 1.0
            )

        return next_item

    def track_loaded_in_buffer(self, queue_id: str, item_id: str, faded_in: bool = False) -> None:
        """
        Call when a player has (started) loading a track in the buffer.

        :param queue_id: The queue the track belongs to.
        :param item_id: The queue item the player loaded.
        :param faded_in: The item before mixed a fade into this item.
        """
        queue = self.get(queue_id)
        if not queue:
            msg = f"PlayerQueue {queue_id} is not available"
            raise PlayerUnavailableError(msg)
        # store the index of the item that is currently (being) loaded in the buffer
        # which helps us a bit to determine how far the player has buffered ahead
        current_index = self.index_by_id(queue_id, item_id)
        queue.index_in_buffer = current_index
        replaceable = (
            not faded_in
            and not queue.flow_mode
            and self.mass.players.replaces_enqueued_media(self.player_id_for(queue_id))
        )
        lock_task_id = f"lock_next_item_{queue_id}"
        self.mass.cancel_timer(lock_task_id)
        if (
            replaceable
            and current_index != queue.current_index
            and (playing := queue.current_item) is not None
            and playing.duration
        ):
            remaining = (playing.duration - queue.corrected_elapsed_time) / queue.playback_speed
            lock_in = remaining - NEXT_ITEM_REPLACE_MARGIN
            replaceable = lock_in > 0
            if replaceable:
                self.mass.call_later(lock_in, self._lock_next_item, queue_id, task_id=lock_task_id)
        self._queue_data[queue_id].next_item_replaceable = replaceable
        self._queue_data[queue_id].last_served_item_id = item_id
        self.mark_item_served(queue_id, item_id)
        self.release_unneeded_audio(queue_id)
        self.logger.debug("PlayerQueue %s loaded item %s in buffer", queue.display_name, item_id)
        self.signal_update(queue_id)
        # preload next streamdetails
        self._preload_next_item(queue_id, item_id)

    def fading_into(self, queue_id: str, item_id: str) -> None:
        """
        Call when the playing item's stream prepares a crossfade into the next item.

        The next item counts as loaded in the buffer from then on, so it stays in place.

        :param queue_id: The queue the items belong to.
        :param item_id: The queue item the fade goes into.
        """
        queue = self._queue_data[queue_id].queue
        queue.index_in_buffer = self.index_by_id(queue_id, item_id)
        self._queue_data[queue_id].next_item_replaceable = False
        # no audio is asked for when the next item's is in hand already, so
        # what left the queue's scope with this move is released here
        self.release_unneeded_audio(queue_id)
        self.signal_update(queue_id)

    def mark_item_served(self, queue_id: str, item_id: str) -> None:
        """
        Record that audio of a queue item reached the player, so it can be reported as played.

        :param queue_id: The queue the item belongs to.
        :param item_id: The queue item whose first chunk of audio went out to the player.
        """
        if (queue_data := self._queue_data.get(queue_id)) is not None:
            queue_data.served_item_ids[item_id] = queue_data.session_id
            # the output of a stream whose source failed can still send out an empty stream,
            # and a player can move past an item it got no stream details for
            queue_item = self.get_item(queue_id, item_id)
            if not (
                queue_item
                and (queue_item.streamdetails is None or queue_item.streamdetails.stream_error)
            ):
                queue_data.failed_source_items.clear()

    # Main queue manipulation methods

    async def load(
        self,
        queue_id: str,
        queue_items: list[QueueItem],
        insert_at_index: int = 0,
        keep_remaining: bool = True,
        keep_played: bool = True,
        shuffle: bool = False,
        pin_first: bool = False,
    ) -> None:
        """
        Load new items into the queue at the given index.

        On a shuffled queue the new items also get their place in the order that switching
        shuffle off restores: in front of the items kept behind them, or behind all items when
        none are kept there.

        :param queue_id: The queue to load the items into.
        :param queue_items: The items to load.
        :param insert_at_index: The index to insert the items at.
        :param keep_remaining: Keep the queue's items from the insert index onwards that are not
            among the given items, in their order, behind the new items.
        :param keep_played: Keep the queue's items before the insert index.
        :param shuffle: Shuffle the new items; the kept items are not reordered.
        :param pin_first: Keep the first new item at the insert index instead of letting the
            shuffle move it; only meaningful together with shuffle.
        """
        prev_items = self._queue_data[queue_id].items[:insert_at_index] if keep_played else []
        loaded_ids = {item.queue_item_id for item in queue_items}
        remaining_items = (
            [
                item
                for item in self._queue_data[queue_id].items[insert_at_index:]
                if item.queue_item_id not in loaded_ids
            ]
            if keep_remaining
            else []
        )

        if self._queue_data[queue_id].queue.shuffle_enabled:
            # sort_index holds the order to un-shuffle to. The items a shuffled queue already has
            # keep their order in it; the ones that come in go where they would be without
            # shuffle: in front of the items kept behind them, else behind all items
            held_ids = {item.queue_item_id for item in self._queue_data[queue_id].items}
            new_items = [item for item in queue_items if item.queue_item_id not in held_ids]
            kept_items = [*prev_items, *remaining_items] + [
                item for item in queue_items if item.queue_item_id in held_ids
            ]
            behind_all = max((item.sort_index for item in kept_items), default=-1) + 1
            first = min((item.sort_index for item in remaining_items), default=behind_all)
            for item in kept_items:
                if item.sort_index >= first:
                    item.sort_index += len(new_items)
            for sort_index, item in enumerate(new_items, start=first):
                item.sort_index = sort_index
        # shuffle the new items if needed: smart shuffle when enabled, else pure random
        if shuffle:
            queue = self._queue_data[queue_id].queue
            # a user-picked item must stay the one that plays, so hold it out of the shuffle
            pinned = queue_items[:1] if pin_first else []
            shuffled = queue_items[1:] if pin_first else queue_items
            # Keep MA's protected part of the queue fixed. Only the future part MA
            # already considers safe to move should be reordered.
            preceding_item = pinned[-1] if pinned else (prev_items[-1] if prev_items else None)
            if self._smart_shuffle.is_enabled(queue_id):
                shuffled = await self._smart_shuffle.arrange(
                    queue, shuffled, preceding_item=preceding_item
                )
            else:
                shuffled = random.sample(shuffled, len(shuffled))
            queue_items = pinned + shuffled
        self.update_items(queue_id, prev_items + queue_items + remaining_items)

    def update_items(self, queue_id: str, queue_items: list[QueueItem]) -> None:
        """Update the existing queue items, mostly caused by reordering."""
        self._queue_data[queue_id].items = queue_items
        queue = self._queue_data[queue_id].queue
        queue.items = len(self._queue_data[queue_id].items)
        current_item = queue.current_item
        if current_item and queue.index_in_buffer is not None:
            current_index = self.index_by_id(queue_id, current_item.queue_item_id)
            if current_index is None:
                # the item the queue is positioned on is no longer in it, so follow the index rather
                # than keep pointing at an item the queue no longer holds. A replace clears the
                # buffered index while it swaps the items and sets the position itself right after.
                self._resync_position(queue_id)
            elif current_index != queue.current_index:
                # the player moved on while these items were prepared, so the index still points
                # into the previous list: follow the item to where it sits now
                queue.current_index = current_index
                queue.next_item = self.get_next_item(queue_id, current_index)
        self.release_unneeded_audio(queue_id)
        self.signal_update(queue_id, True)
        self.update_next_item_on_player(queue_id)

    def snapshot(self, queue_id: str) -> QueueSnapshot:
        """
        Return a copy of the queue's content, detached from the live queue, for `restore`.

        The content is the items, the position (including where the current item was in its
        playback), shuffle, the dynamic sources, the autoplay seeds, the credited albums, the
        play-next picks and the user the queue plays for. The queue's settings are not part of it.

        :param queue_id: The queue to copy.
        """
        queue_data = self._queue_data[queue_id]
        queue = queue_data.queue
        saved = PlayerQueueData.from_cache(queue_data.to_cache(), queue_data.items_to_cache())
        saved.queue.resume_pos = self._position_to_keep(queue, self._item_position(queue))
        return QueueSnapshot(saved)

    async def restore(self, queue_id: str, snapshot: QueueSnapshot) -> None:
        """
        Put the content of a snapshot back on a queue, stopping the queue's playback first.

        Playback is not started again, and the queue keeps its current settings (repeat,
        crossfade, autoplay, ...).

        :param queue_id: The queue to put the content on; a queue that no longer exists is left
            alone.
        :param snapshot: The snapshot to put back, as taken by `snapshot`.
        """
        if (queue_data := self._queue_data.get(queue_id)) is None:
            return
        queue = queue_data.queue
        if queue.state != PlaybackState.IDLE:
            await self._handle_stop(queue_id)
        # work still pending for the replaced content (warming its next item, settling the end it
        # played to, refilling it) must not act on the restored content
        self._cancel_content_work(queue_id)
        self._clear(queue_id, skip_stop=True)
        saved = snapshot.data
        queue_data.retired_source_items = list(saved.retired_source_items)
        self.store_sources(queue, list(saved.source_items))
        self._put_content_state(queue_id, saved, saved.queue.current_index, saved.queue.resume_pos)
        # the tracker's last state and flow stream describe the replaced content: left in place,
        # a late report of the stopped player is read against the restored items
        queue_data.prev_state = None
        queue_data.flow_mode_stream_log = []
        queue.flow_mode = False
        self.update_items(queue_id, [replace(item, queue_id=queue_id) for item in saved.items])
        queue.current_item = self.get_item(queue_id, queue.current_index)
        queue.next_item = (
            self.get_next_item(queue_id, queue.current_index)
            if queue.current_index is not None
            else None
        )
        self.signal_update(queue_id)

    # Lookups and helpers for other controllers and providers

    def get_item(self, queue_id: str, item_id_or_index: int | str | None) -> QueueItem | None:
        """Get queue item by index or item_id."""
        if item_id_or_index is None:
            return None
        if (queue_data := self.queue_data_or_none(queue_id)) is None:
            return None
        queue_items = queue_data.items
        if isinstance(item_id_or_index, int) and len(queue_items) > item_id_or_index:
            return queue_items[item_id_or_index]
        if isinstance(item_id_or_index, str):
            return next((x for x in queue_items if x.queue_item_id == item_id_or_index), None)
        return None

    def signal_update(self, queue_id: str, items_changed: bool = False) -> None:
        """Signal state changed of given queue."""
        if (queue_data := self._queue_data.get(queue_id)) is None:
            return
        queue = queue_data.queue
        # a mirrored shuffle write (streams controller) changes what smart shuffle
        # resolves to, so refresh the derived flag with every signaled update
        queue.smart_shuffle_active = self.is_smart_shuffle_active(queue)
        # clients may only move or remove the items after this index
        queue.last_locked_index = self._locked_index(queue_id)
        # mid-transition the items and the position do not match yet, so the used-up sources
        # are settled by the first update after it
        if queue_data.retired_source_items and not queue_data.transitioning:
            self._drop_used_up_sources(queue_data)
        if items_changed:
            queue_data.items_cache_dirty = True
            self.mass.signal_event(EventType.QUEUE_ITEMS_UPDATED, object_id=queue_id, data=queue)
        self.mass.streams.audio_processing.prune(queue_id)
        # always send the base event
        self.mass.signal_event(EventType.QUEUE_UPDATED, object_id=queue_id, data=queue)
        # also signal update to the player itself so it can update its current_media
        self.mass.players.trigger_player_update(self.player_id_for(queue_id))
        # persist the (settings-bearing) queue state, debounced so a burst of updates or the
        # per-track updates during playback collapse into a single cache write
        self._schedule_queue_save(queue_id)

    def set_shown_as(self, queue_id: str, queue_item_id: str, title: str | None) -> None:
        """
        Hide what a queue item is on every display that shows it, or show it again.

        A hidden item shows the given title and the Music Assistant logo, without an artist or
        album. An item that is not on the queue is ignored.

        :param queue_id: The queue that holds the item.
        :param queue_item_id: The item to hide or show.
        :param title: The title to show instead, None to show the item itself.
        """
        queue_item = self.get_item(queue_id, queue_item_id)
        if queue_item is None or get_shown_as(queue_item) == title:
            return
        if title is None:
            del queue_item.extra_attributes[ATTR_SHOWN_AS]
        else:
            queue_item.extra_attributes[ATTR_SHOWN_AS] = title
        self.signal_update(queue_id, items_changed=True)

    def committed_index(self, queue_id: str) -> int | None:
        """Return the highest queue index the player holds, or None if it holds none."""
        if (queue_data := self.queue_data_or_none(queue_id)) is None:
            return None
        queue = queue_data.queue
        replaceable = (
            queue_data.next_item_replaceable
            and queue.index_in_buffer is not None
            # a player can only replace the buffered item with an item that follows it
            and self.get_next_item(queue_id, queue.index_in_buffer) is not None
        )
        return committed_index(queue, replaceable)

    def index_by_id(self, queue_id: str, queue_item_id: str) -> int | None:
        """Get index by queue_item_id."""
        if (queue_data := self.queue_data_or_none(queue_id)) is None:
            return None
        for index, item in enumerate(queue_data.items):
            if item.queue_item_id == queue_item_id:
                return index
        return None

    async def get_tracks_for_playback(self, media_item: MediaItemType) -> list[Track]:
        """
        Return the playable tracks a media item resolves to, honoring the user's selection prefs.

        :param media_item: The media item to resolve to playable tracks.
        """
        return await self._media_resolver.get_tracks_for_playback(media_item)

    async def get_playlist_tracks(
        self,
        playlist: Playlist,
        start_item: str | None = None,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
    ) -> list[PlaylistPlayableItem]:
        """
        Return the playable tracks for a playlist, honoring the user's selection prefs.

        :param playlist: The playlist to resolve.
        :param start_item: Optional item URI to start the playlist from.
        :param sort_field: Sort field, the playlist order (POSITION) when omitted.
        :param sort_direction: Sort direction, the field's default when omitted.
        :raises InvalidDataError: When the sort field is not offered for playlist tracks.
        """
        return await self._media_resolver.get_playlist_tracks(
            playlist, start_item, sort_field, sort_direction
        )

    async def get_dynamic_source_tracks(self, item: MediaItemType) -> list[Track]:
        """
        Return a fresh batch of tracks for a dynamic source (a dynamic playlist or radio station).

        :param item: The dynamic playlist or radio station to fetch the next batch for.
        """
        return await self._media_resolver.get_dynamic_source_tracks(item)

    def recency_windows(self) -> RecencyWindows:
        """Return the configured recency windows (a global setting; used for recency-aware gating)."""
        return self._smart_shuffle.windows()

    async def player_media_from_queue_item(self, queue_item: QueueItem) -> PlayerMedia:
        """
        Parse PlayerMedia from QueueItem.

        :param queue_item: The queue item to create media from.
        """
        queue_data = self._queue_data[queue_item.queue_id]
        stream_duration: float | None = None
        if queue_item.streamdetails:
            # prefer netto duration
            duration = queue_item.streamdetails.duration or queue_item.duration
            if duration and queue_item.streamdetails.seek_position:
                # the audio handed to the player starts at the seek position, so it is
                # shorter than the media item itself. seeking into the last second (or
                # past the end) leaves no stream to describe, so the full length is kept
                # instead.
                remaining = duration - queue_item.streamdetails.seek_position
                stream_duration = remaining if remaining >= 1 else None
        else:
            duration = queue_item.duration
        if queue_data.session_id is None:
            raise InvalidDataError("Queue session_id is None")
        shown_as = get_shown_as(queue_item)
        media = PlayerMedia(
            uri=queue_item.uri,
            media_type=queue_item.media_type,
            title=shown_as or queue_item.name,
            image_url=MASS_LOGO_ONLINE,
            duration=duration,
            stream_duration=stream_duration,
            source_id=queue_item.queue_id,
            queue_item_id=queue_item.queue_item_id,
            queue_session_id=queue_data.session_id,
            custom_data={
                "original_uri": queue_item.uri,
            },
        )
        if not shown_as and (media_item := queue_item.media_item):
            media.title = (
                f"{media_item.name} ({media_item.version})"
                if media_item.version
                else media_item.name
            )
            # a podcast episode has no artists, the podcast name takes the artist line
            podcast = getattr(media_item, "podcast", None)
            media.artist = getattr(media_item, "artist_str", "") or (
                podcast.name if podcast else ""
            )
            media.album = album.name if (album := getattr(media_item, "album", None)) else ""
            if queue_item.image:
                # the image format needs to be 512x512 jpeg for maximum compatibility with players
                # we prefer the imageproxy on the streamserver here because this request is sent
                # to the player itself which may not be able to reach the regular webserver
                media.image_url = self.mass.metadata.get_image_url(
                    queue_item.image, size=512, image_format="jpeg", prefer_stream_server=True
                )
        return media

    def get_next_item(self, queue_id: str, cur_index: int | str) -> QueueItem | None:
        """Return next QueueItem for given queue."""
        index: int
        if isinstance(cur_index, str):
            resolved_index = self.index_by_id(queue_id, cur_index)
            if resolved_index is None:
                return None  # guard
            index = resolved_index
        else:
            index = cur_index
        # At this point index is guaranteed to be int
        for skip in range(_NEXT_ITEM_LOOKAHEAD):
            if (next_index := self._get_next_index(queue_id, index + skip)) is None:
                break
            next_item = self.get_item(queue_id, next_index)
            if next_item is None:
                continue
            if not next_item.available:
                # ensure that we skip unavailable items (set by load_next track logic)
                continue
            return next_item
        return None

    def plays_now_or_next(self, queue_item: QueueItem) -> bool:
        """
        Return whether its queue is playing the given item, or plays it next.

        That is the item the queue is on, the item its player has started fetching, and
        the item that follows either of them. A queue without a playback session plays
        nothing.

        :param queue_item: The queue item to check, on the queue it belongs to.
        """
        queue_id = queue_item.queue_id
        queue_data = self._queue_data.get(queue_id)
        if queue_data is None or queue_data.session_id is None:
            return False
        if (index := self.index_by_id(queue_id, queue_item.queue_item_id)) is None:
            return False
        queue = queue_data.queue
        for position in (queue.current_index, queue.index_in_buffer):
            if position is None:
                continue
            if index == position:
                return True
            next_item = self.get_next_item(queue_id, position)
            if next_item is not None and next_item.queue_item_id == queue_item.queue_item_id:
                return True
        return False

    def store_sources(self, queue: PlayerQueue, items: list[MediaItemType]) -> None:
        """
        Hold the queue's full dynamic-source items server-side and project them onto `sources`.

        The managed pool's used-up sources are listed behind them while their songs are still to
        play.

        :param queue: The queue whose sources are being set.
        :param items: The full source media items; an empty list clears the queue's sources,
            the used-up ones included.
        """
        queue_data = self._queue_data[queue.queue_id]
        queue_data.source_items = items
        if not items:
            queue_data.retired_source_items = []
        self._project_sources(queue_data)
        # release any materialized finite-source state whose source is no longer present
        self._managed_pool.retain(
            queue.queue_id, {item.uri for item in items if item.uri is not None}
        )

    def get_playback_protocol(self, queue_id: str) -> PlayerProtocol | None:
        """
        Return the protocol that renders the audio of the queue's player, None while it is unknown.

        For a group whose leader plays its stream that is the protocol of the leader. It is
        unknown for a group that has no leader yet, and for a queue without a player.

        :param queue_id: The queue.
        """
        if (player := self.mass.players.get_player(self.player_id_for(queue_id))) is None:
            return None
        if (protocol := self.mass.players.get_playback_protocol(player)) is None:
            return None
        # a group whose leader plays its stream plays with the protocol of that leader
        protocol = protocol.resolve_output_protocol()
        if protocol.role == ProtocolRole.VIRTUAL and not protocol.flow_mode:
            # a group without a leader renders nothing itself: the member that leads it, and
            # the protocol it plays over, are only picked when the group starts
            return None
        return protocol

    def check_playback_method(
        self,
        queue_id: str,
        can_play: Callable[[PlayerProtocol], bool],
        feature: str,
        own_key: str,
        leader_key: str,
        translation_owner: str | None = None,
    ) -> None:
        """
        Refuse what the playback method of the queue's player can not play.

        The error names the player whose playback method has to change: the queue's own player,
        or the member that leads the group the queue belongs to. Nothing is refused while the
        protocol is unknown (see `get_playback_protocol`).

        :param queue_id: The queue the command was given for.
        :param can_play: Whether a protocol plays what was asked for with its playback method.
        :param feature: What was asked for, as named in the untranslated message.
        :param own_key: The translation key of the text for a player that renders its own audio,
            which gets the name of the queue.
        :param leader_key: The translation key of the text for a group whose leader renders it,
            which gets the names of the queue and of the leader.
        :param translation_owner: The owner of both keys, this controller when omitted.
        :raises InvalidCommand: When the playback method can not play it.
        """
        if (queue := self.get(queue_id)) is None or (
            protocol := self._refused_playback_protocol(queue_id, can_play)
        ) is None:
            return
        translation_owner = translation_owner or self.translation_owner
        if (leader := protocol.player) is None or leader.player_id == self.player_id_for(
            queue.queue_id
        ):
            raise InvalidCommand(
                f"{queue.display_name} can not play {feature} with its playback method",
                translation_key=own_key,
                translation_owner=translation_owner,
                translation_args=[queue.display_name],
            )
        raise InvalidCommand(
            f"{queue.display_name} can not play {feature} with the playback method of "
            f"{protocol.display_name}, which leads it",
            translation_key=leader_key,
            translation_owner=translation_owner,
            translation_args=[queue.display_name, protocol.display_name],
        )

    def _schedule_queue_save(self, queue_id: str) -> None:
        """Schedule the debounced write of the queue's state (and changed items) to the cache."""
        self.mass.call_later(
            QUEUE_CACHE_SAVE_DELAY,
            self._save_queue_to_cache,
            queue_id,
            task_id=f"save_queue_cache_{queue_id}",
        )

    async def _save_queue_to_cache(self, queue_id: str) -> None:
        """Persist the queue's state (and its items when changed) to the cache."""
        if (queue_data := self._queue_data.get(queue_id)) is None:
            return
        if queue_id in self._unsaved_queue_ids and not await self._finish_adoption(queue_id):
            # saved once the link to its queue id is on disk
            return
        try:
            # persistent and kept for years, so neither a cache clear/reset nor the cache's clean-up
            # wipes the user's queues. Skip the state write when its persist-worthy content is
            # unchanged (i.e. only playback progress advanced).
            state = queue_data.to_cache()
            significant = queue_data.cache_significant(state)
            if significant != queue_data.last_saved_state:
                await self.mass.cache.set(
                    key=queue_id,
                    data=state,
                    provider=self.domain,
                    category=CACHE_CATEGORY_PLAYER_QUEUE_STATE,
                    expiration=QUEUE_CACHE_EXPIRATION,
                    persistent=True,
                )
                queue_data.last_saved_state = significant
            if queue_data.items_cache_dirty:
                # only cache items with a valid media_item
                await self.mass.cache.set(
                    key=queue_id,
                    data=queue_data.items_to_cache(),
                    provider=self.domain,
                    category=CACHE_CATEGORY_PLAYER_QUEUE_ITEMS,
                    expiration=QUEUE_CACHE_EXPIRATION,
                    persistent=True,
                )
                queue_data.items_cache_dirty = False
        except Exception as err:  # noqa: BLE001 - a failed save must not stop the others on shutdown
            self.logger.warning("Failed to persist the queue for %s - %s", queue_id, err)

    def _has_player_permission(self, queue_id: str) -> bool:
        """Return whether the current user may use the player of this queue."""
        return has_player_access(
            get_current_user(),
            self.player_id_for(queue_id),
            self.mass.players.get_player(self.player_id_for(queue_id)),
        )

    def _queues_played_by_users_players(self) -> set[str]:
        """Return the ids of the queues playing on the players the current user may use."""
        # a synced or grouped player plays its leader's queue, as `get_active_queue` serves it
        user = get_current_user()
        return {
            queue.queue_id
            for player in self.mass.players
            if has_player_access(user, player.player_id, player)
            and (queue := self.mass.players.get_active_queue(player)) is not None
        }

    def _check_player_permission(self, queue_id: str) -> None:
        """
        Check if the current user has permission to control this player/queue.

        :param queue_id: The queue/player ID to check access for.
        :raises InsufficientPermissions: If the user lacks access.
        """
        if (current_user := get_current_user()) and not self._has_player_permission(queue_id):
            msg = (
                f"{current_user.username} does not have access to player "
                f"{self.player_id_for(queue_id)}"
            )
            raise InsufficientPermissions(msg)

    def _check_plays_audio(self, player_id: str) -> None:
        """
        Check that the player can render audio, which a light, screen or controller can not.

        :param player_id: The player to check.
        :raises PlayerCommandFailed: If the player is of a type that plays no audio.
        """
        player = self.mass.players.get_player(player_id)
        if player is None or player.type in PLAYBACK_TARGET_TYPES:
            return
        raise PlayerCommandFailed(
            f"Player {player.name} is not capable of playback",
            translation_key="player_cannot_play_audio",
            translation_owner=self.translation_owner,
            translation_args=[player.name],
        )

    def _check_queue_read_permission(self, queue_id: str) -> None:
        """
        Check if the current user may read this queue: its player, or one playing it, is theirs.

        :param queue_id: The queue ID to check access for.
        :raises InsufficientPermissions: If the user lacks access.
        """
        if (
            (current_user := get_current_user())
            and not self._has_player_permission(queue_id)
            and queue_id not in self._queues_played_by_users_players()
        ):
            msg = (
                f"{current_user.username} does not have access to queue "
                f"{self.player_id_for(queue_id)}"
            )
            raise InsufficientPermissions(msg)

    async def _get_play_media_target(
        self,
        player_id: str,
        media: MediaItemType | ItemMapping | str | list[MediaItemType | ItemMapping | str],
        option: QueueOption | None,
        radio_mode: bool,
    ) -> tuple[str, QueueOption | None]:
        """
        Return the player whose queue handles a play request for the given player, and its option.

        A player that is synced to another player or captured by a group plays the queue of
        that owner. Media added to what it plays goes to that queue, and so does new content,
        unless the player's play_media_overrides_group setting takes it out of the group to
        play the content on its own queue.

        :param player_id: The player the play request is for.
        :param media: The media of the play request.
        :param option: The enqueue option of the play request, None for the default.
        :param radio_mode: The deprecated radio mode of the play request.
        :return: The player id and the enqueue option to load the media with. A request
            without an option that goes to the owner's queue gets the default the media
            implies for that queue, otherwise the option is returned as given.
        :raises InsufficientPermissions: When the request goes to the owner's queue and the
            current user lacks access to the owner.
        """
        if (player := self.mass.players.get_player(player_id)) is None:
            return player_id, option
        owner = self.mass.players.get_playback_owner(player)
        if owner is player or self.get(self.queue_id_for(owner.player_id)) is None:
            return player_id, option
        requested_option = option
        if option is None and radio_mode:
            # the loader plays a radio mode request as a radio playlist
            option = self._default_enqueue_option(
                MediaType.PLAYLIST, self.queue_id_for(owner.player_id)
            )
        if (
            option is None
            and (option := await self._get_default_play_option(media, owner.player_id)) is None
        ):
            return player_id, option
        if option in (QueueOption.PLAY, QueueOption.REPLACE) and self._leaves_group_to_play(player):
            # the loader settles a default against the player's own queue, which plays it
            return player_id, requested_option
        self._check_player_permission(self.queue_id_for(owner.player_id))
        self.logger.info(
            "Player %s is synced or grouped, its play request goes to the queue of %s",
            player.name,
            owner.name,
        )
        return owner.player_id, option

    async def _get_default_play_option(
        self,
        media: MediaItemType | ItemMapping | str | list[MediaItemType | ItemMapping | str],
        player_id: str,
    ) -> QueueOption | None:
        """
        Return the enqueue option a play request that names none loads its media with.

        :param media: The media of the play request.
        :param player_id: The player whose queue plays the request.
        :return: The default option of the first entry the request plays, None when it
            plays none.
        """
        user = get_current_user()
        for entry in media if isinstance(media, list) else [media]:
            # an entry the loader skips does not decide the option
            with suppress(MusicAssistantError):
                media_item = await self._resolve_play_media_entry(entry, user)
                return self._default_enqueue_option(
                    media_item.media_type, self.queue_id_for(player_id)
                )
        return None

    @handle_play_action(switched_off=SwitchedOffAction.RUN)
    async def _handle_stop(
        self, queue_id: str, keep_sleep_timer: bool = False, pause: bool = False
    ) -> None:
        """
        Handle stop without checking the caller's player permissions.

        :param queue_id: queue_id of the playerqueue to stop.
        :param keep_sleep_timer: The queue plays on after the stop, so the sleep timer still
            waits for its target.
        :param pause: The stop stands in for a pause of a player that can not pause: the
            player shows as paused until the pause timeout, and the sleep timer still waits
            for its target once the queue resumes.
        """
        # a stop ends what a sleep timer waited for, except the one of an announcement, which
        # resumes the queue afterwards
        queue_player = self.mass.players.get_player(self.player_id_for(queue_id))
        if not (keep_sleep_timer or pause) and not (
            queue_player and queue_player.extra_data.get(ATTR_ANNOUNCEMENT_IN_PROGRESS)
        ):
            self._clear_sleep_timer(queue_id)
        queue_data = self._queue_data.get(queue_id)
        # a step (next, previous) moved the queue to an item that has not played yet
        is_unplayed_item = queue_data is not None and queue_data.step is not None
        self._cancel_pending_playback(queue_id)
        if queue_data is None:
            raise PlayerUnavailableError(f"Queue {self.player_id_for(queue_id)} is not available")
        # the transition of a step that is dropped here goes on until the player has stopped: the
        # queue would go back to the item the player still plays
        drops_step = queue_data.step == QueueStep.DROPPED
        if not drops_step:
            self._set_transitioning(queue_id, False)
        session_id = queue_data.session_id
        halts_playback = False
        if (queue := self.get(queue_id)) and queue.active:
            if queue.state == PlaybackState.PLAYING and not is_unplayed_item:
                queue.resume_pos = int(self._item_position(queue))
            if (
                queue.state != PlaybackState.IDLE
                and queue_data.items
                and not queue_data.halted_by_command
            ):
                # an idle queue has no playback to halt, and a cleared one no place to keep
                halts_playback = queue_data.halted_by_command = True
        try:
            # a player switched off at its power control has nothing left to stop, while its
            # session below still needs the teardown
            if (
                player := self.mass.players.get_player(self.player_id_for(queue_id))
            ) and player.offline_by_power_control:
                self.mass.players._cancel_power_on(player)
            else:
                if player is not None:
                    # a start of the player that still waits for its switched-off members
                    # ends here
                    self.mass.players._cancel_member_power_ons(player)
                    if drops_step:
                        await self._wait_for_sent_start(queue_data, player)
                if pause:
                    await self.mass.players._handle_fake_pause(self.player_id_for(queue_id))
                else:
                    # Use internal handler to avoid circular redirect:
                    # public cmd_stop redirects to queue.stop when a queue is active,
                    # which would loop back here indefinitely.
                    await self.mass.players._handle_cmd_stop(self.player_id_for(queue_id))
                    if drops_step and player is not None:
                        await self.mass.players._wait_for_playback_state(
                            player, PlaybackState.IDLE, PLAYBACK_STOP_TIMEOUT
                        )
        except Exception:
            if halts_playback:
                # the stop did not go through, so the queue plays on
                queue_data.halted_by_command = False
            raise
        finally:
            if drops_step:
                self._end_dropped_step(queue_id)
            # a device that could not be reached still gets its session torn down: an
            # open session keeps the item buffers producing, which holds a provider's
            # live session open long after the queue was told to stop
            if session_id is not None:
                # only the stopped session's audio is released. A stop that had no session
                # owns none of what is here, and taking it down would hit playback that
                # started while this stop was still waiting on the device
                self._end_session(queue_data, session_id)

    async def _step(self, queue_id: str, find_index: Callable[[PlayerQueue], int | None]) -> None:
        """
        Move a queue to another item, for a step within it (next, previous).

        A step waits for the command that holds the queue's player, except for the step before
        it that still starts its item: it takes the place of that one.

        :param queue_id: The queue to step in, or a legacy id of its player.
        :param find_index: Gives the index a queue steps to, None when it has nowhere to go.
        """
        queue_id = self._resolve_queue_id(queue_id)
        self._check_player_permission(queue_id)
        queue_data = self._queue_data.get(queue_id)
        if queue_data is not None and queue_data.step == QueueStep.STARTING:
            self._handle_step(queue_id, find_index)
            return
        drops_loading = False
        request: PlayAction | None = None
        if (
            queue_data is not None
            and (queue := queue_data.queue).active
            and (start := queue_data.loading_start) is not None
            # a step while media is only enqueued waits for that
            and start.action.starts_playback is not False
        ):
            # any other start that still loads gives way too, and the step moves on from the item it
            # loads. A step that has nowhere to go from there leaves it alone
            origin = queue if start.index is None else replace(queue, current_index=start.index)
            drops_loading = find_index(origin) is not None
            if not drops_loading and start.index is None:
                if start.action.starts_playback:
                    # meant for what played before the request, not for the tracks it brings
                    return
                request = start.action
        with (
            self._in_place_of_step(queue_id, drop_loading=True) if drops_loading else nullcontext()
        ):
            await self._step_in_turn(queue_id, find_index, request)

    @handle_play_action
    async def _step_in_turn(
        self,
        queue_id: str,
        find_index: Callable[[PlayerQueue], int | None],
        request: PlayAction | None,
    ) -> None:
        """
        Handle a step within a queue once no other command holds its player (see _step).

        :param queue_id: The queue to step in.
        :param find_index: Gives the index the queue steps to, None when it has nowhere to go.
        :param request: The play request that was still looked up when the step had nowhere to go,
            None when there was none.
        """
        if not self._start_goes_ahead():
            return
        if request is not None and request.starts_playback:
            # it plays after all, and the step skips none of its tracks
            return
        self._handle_step(queue_id, find_index)

    def _index_of_next(self, queue: PlayerQueue) -> int | None:
        """Return the index a next goes to, None when nothing follows the current item."""
        if queue.current_index is None:
            self.logger.warning("Queue %s has no current index", queue.display_name)
        return self._get_next_index(queue.queue_id, queue.current_index, is_skip=True)

    def _index_of_previous(self, queue: PlayerQueue) -> int | None:
        """Return the index a previous goes to: the item before it, or the current one again."""
        if queue.current_index is None:
            return None
        # restart current track if elapsed > 5s, otherwise go to previous
        if self._item_position(queue) < 5:
            return max(queue.current_index - 1, 0)
        return queue.current_index

    def _handle_step(self, queue_id: str, find_index: Callable[[PlayerQueue], int | None]) -> None:
        """
        Show the item a step goes to as current at once and move there.

        The move follows at once too, or after a debounce when the step is one in a burst. A step
        that has nowhere to go changes nothing.
        """
        queue = self._require_active_queue(queue_id)
        if (index := find_index(queue)) is None:
            return
        starts_player = queue.state != PlaybackState.PLAYING
        queue_data = self._queue_data[queue_id]
        task_id = f"queue_play_index_{queue_id}"
        now = time.monotonic()
        in_burst = (
            queue_data.last_step_time is not None
            and now - queue_data.last_step_time <= STEP_BURST_WINDOW
        )
        queue_data.last_step_time = now
        # a step before it that did not get to play its item gives that up
        self.mass.cancel_task(task_id)
        queue_data.step = QueueStep.WAITING
        queue_data.transitioning = True
        # immediately update current item so UI shows the new track right away
        queue.current_index = index
        queue.current_item = self.get_item(queue_id, index)
        queue.ended = False
        queue.elapsed_time = queue.resume_pos = 0
        queue.elapsed_time_last_updated = time.time()
        self._move_position_in_item(queue_data, 0)
        self.signal_update(queue_id)
        if queue_player := self.mass.players.get_player(self.player_id_for(queue_id), True):
            queue_player.update_state()

        # debounce rapid next/previous button presses using call_later
        self.mass.call_later(
            STEP_DEBOUNCE if in_burst else 0,
            self._move_to_index,
            queue_id,
            index,
            starts_player,
            task_id=task_id,
            # known by its id from its first line on, so its own play action does not drop it
            eager_start=False,
        )

    def _require_active_queue(self, queue_id: str) -> PlayerQueue:
        """Return the queue, raising InvalidCommand when it is not active."""
        if (queue := self.get(queue_id)) is None or not queue.active:
            raise InvalidCommand(
                f"Queue {self.player_id_for(queue_id)} is not active",
                translation_key="queue_not_active",
                translation_owner=self.translation_owner,
                translation_args=[queue.display_name if queue else self.player_id_for(queue_id)],
            )
        return queue

    def _item_position(self, queue: PlayerQueue) -> float:
        """
        Return the position of the item the queue plays.

        While an announcement holds the queue, this is the point the queue resumes from. For the
        item of a step (next, previous) that does not play yet, it is where that item starts.

        :param queue: The queue to read the position of.
        """
        queue_data = self._queue_data.get(queue.queue_id)
        if queue_data is not None and queue_data.step is not None:
            # the clock of a queue that played before the step runs on
            return queue.elapsed_time
        if queue_data is not None and queue_data.announcement_position is not None:
            return queue_data.announcement_position
        return queue.corrected_elapsed_time

    def _locked_index(self, queue_id: str) -> int | None:
        """Return the highest queue index that can no longer be moved or removed, if any."""
        queue_data = self._queue_data[queue_id]
        queue = queue_data.queue
        if queue_data.transitioning:
            # a start already holds the item it loads, before the queue moves onto it or plays
            return self.committed_index(queue_id)
        if queue.ended:
            # a queue that played to its end holds nothing and starts over from its first item
            return None
        player = self.mass.players.get_player(self.player_id_for(queue_id))
        if (player is not None and player.fake_paused) or queue.state not in (
            PlaybackState.PLAYING,
            PlaybackState.PAUSED,
        ):
            # a stopped player (also one that stopped for its pause) holds nothing of the queue
            # anymore: the queue plays on from its current item
            return queue.current_index
        # the player owns everything up to this index and keeps playing it whatever the
        # queue says, so it is out of bounds as both a source and a destination
        return self.committed_index(queue_id)

    def _locked_item_error(self, queue_id: str) -> InvalidCommand:
        """Return the error for a move or a removal of an item that can no longer be edited."""
        display_name = self._queue_data[queue_id].queue.display_name
        return InvalidCommand(
            f"An item that was already played, is playing or is lined up next on {display_name} "
            "can not be moved or removed anymore",
            translation_key="queue_item_not_editable",
            translation_owner=self.translation_owner,
            translation_args=[display_name],
        )

    def _end_session(self, queue_data: PlayerQueueData, session_id: str) -> None:
        """
        Release the audio of a playback session of the queue.

        :param queue_data: The data of the queue the session belongs to.
        :param session_id: The session to release.
        """
        queue_id = queue_data.queue.queue_id
        if queue_data.session_id == session_id:
            queue_data.session_id = None
            # a stream slot that was kept for this playback is free to everyone again
            self._end_stream_slot_reservations(queue_id)
        self.mass.streams.audio_processing.clear(queue_id, session_id)
        self.mass.create_task(self._cleanup_queue_audio_data(queue_id, session_id))
        self.release_unneeded_audio(queue_id)

    async def _end_failed_start(self, queue_data: PlayerQueueData) -> None:
        """
        End a start of the queue that could not load an item.

        Stops the queue's player, unless it plays along with a group or sync leader: then its
        device keeps playing and only the session of this start is ended.

        :param queue_data: The data of the queue whose start failed.
        """
        queue_id = queue_data.queue.queue_id
        player = self.mass.players.get_player(self.player_id_for(queue_id))
        if player is None or self.mass.players.get_playback_owner(player) is player:
            await self.stop(queue_id)
            return
        # the player still plays the stream of its group or sync leader, which a stop
        # would end on the device, so only the session this start opened is let go
        if queue_data.session_id is not None:
            self._end_session(queue_data, queue_data.session_id)

    def _cancel_pending_playback(self, queue_id: str) -> None:
        """Cancel the queue's pending step or start, preload, enqueue-next and prewarm work."""
        self._drop_step(queue_id, drop_loading=True)
        # cancel in-flight preload/enqueue-next so it can't enqueue after stop
        self.mass.cancel_task(f"preload_next_item_{queue_id}")
        self.mass.cancel_timer(f"enqueue_next_item_{queue_id}")
        self.mass.cancel_task(f"enqueue_next_item_{queue_id}")
        # a prewarm still running would attach its buffer after the queue's audio was released,
        # leaving the queue holding a provider's stream (a detached player keeps its session).
        # Cancelled here rather than alongside the teardown, where the task id can already
        # belong to a new session.
        self.mass.cancel_task(f"prepare_next_audio_buffer_{queue_id}")

    def _cancel_content_work(self, queue_id: str) -> None:
        """
        Cancel the work still pending for the content of a queue, as that content is replaced.

        That is the preparation of the audio of its next item, the check of the end it played
        to, and its refills.

        :param queue_id: The queue whose content is replaced.
        """
        for task_id in (
            f"prepare_next_audio_buffer_{queue_id}",
            f"settle_or_resume_{queue_id}",
            f"fill_autoplay_tracks_{queue_id}",
            f"fill_dynamic_tracks_{queue_id}",
        ):
            self.mass.cancel_timer(task_id)
            self.mass.cancel_task(task_id)

    @asynccontextmanager
    async def _loading_start(
        self, queue_id: str, index: int | None, starts_playback: bool | None = True
    ) -> AsyncIterator[LoadingStart]:
        """Let commands drop the start that loads in the block, which then raises StartDropped."""
        queue_data = self._queue_data[queue_id]
        with self._as_play_action(self.player_id_for(queue_id)) as action:
            action.starts_playback = starts_playback
            start = LoadingStart(asyncio.timeout(None), action, index)
            if action.gave_way and starts_playback is not False:
                # a command took its place while it waited for its turn
                raise start.drop_error()
            try:
                async with start.scope:
                    queue_data.loading_start = start
                    try:
                        yield start
                    finally:
                        queue_data.loading_start = None
            except TimeoutError:
                # a timeout of the loading itself is no drop
                if not start.scope.expired():
                    raise
                raise start.drop_error() from None
            if action.gave_way and action.starts_playback:
                # the loading was done just before it got cancelled
                raise start.drop_error()

    def _drop_loading(self, queue_id: str) -> bool:
        """Drop a start that still loads; return whether its transition is left to the caller."""
        queue_data = self._queue_data.get(queue_id)
        if (
            queue_data is None
            or (start := queue_data.loading_start) is None
            # the start itself, such as one that stops the queue as nothing can play
            or start.action is self._play_actions.get(asyncio.current_task())
        ):
            return False
        start.action.gave_way = True
        if start.action.starts_playback is False:
            return False
        queue_data.loading_start = None
        start.scope.reschedule(0)
        if start.index is None:
            return False
        # from here on it is like a step to that item that gave way
        queue_data.step = QueueStep.DROPPED
        return True

    def _drop_waiting_starts(self, queue_id: str) -> None:
        """Drop what the earlier play actions on the queue start that have not had their turn yet."""
        for action in self._earlier_play_actions(queue_id):
            action.gave_way = True

    def _start_goes_ahead(self) -> bool:
        """Return whether no later command took the place of the running one while it waited."""
        action = self._play_actions.get(asyncio.current_task())
        return action is None or not action.gave_way

    def _earlier_play_actions(self, queue_id: str) -> list[PlayAction]:
        """Return the play actions on the player of a queue that came before the running command."""
        player_id = self.player_id_for(queue_id)
        task = asyncio.current_task()
        if task not in self._play_actions and self.mass.players.holds_player_lock(player_id):
            # a command that has its turn already: what waits for the player came after it
            return []
        earlier = itertools.takewhile(lambda item: item[0] is not task, self._play_actions.items())
        return [action for _, action in earlier if player_id in action.player_ids]

    @contextmanager
    def _as_play_action(self, player_id: str | None) -> Iterator[PlayAction]:
        """
        Let later commands drop what the block starts, also before it has its turn.

        :param player_id: The player the block can start playback on, None when it starts nothing.
        """
        task = asyncio.current_task()
        player_ids = set() if player_id is None else {player_id}
        if (action := self._play_actions.get(task)) is not None:
            # a part of the command that runs in this task
            action.player_ids |= player_ids
            yield action
            return
        action = self._play_actions[task] = PlayAction(player_ids)
        try:
            yield action
        finally:
            del self._play_actions[task]

    def _make_way_for_request(
        self, making_way: ExitStack[bool | None], action: PlayAction, player_id: str
    ) -> None:
        """
        Let what came before a play request give way, before any of its media is looked up.

        Nothing gives way as long as it is not known whether the request starts playback.

        :param making_way: The stack that holds the place the request takes, until it is done.
        :param action: The play request.
        :param player_id: The player the play request is for.
        """
        if (player := self.mass.players.get_player(player_id)) is None:
            return
        owner = self.mass.players.get_playback_owner(player)
        if (
            owner is not player
            and self.get(self.queue_id_for(owner.player_id)) is not None
            and not self._leaves_group_to_play(player)
        ):
            player_id = owner.player_id
            # a command on the owner can take the place of the request from here on
            action.player_ids.add(player_id)
        if not action.starts_playback or action.gave_way:
            return
        queue_id = self.queue_id_for(player_id)
        takes_over = bool(self._earlier_play_actions(queue_id))
        making_way.enter_context(self._in_place_of_step(queue_id, drop_loading=True))
        if takes_over:
            making_way.enter_context(self._show_play_action(queue_id))

    @asynccontextmanager
    async def _ready_to_play_media(
        self,
        action: PlayAction,
        player_id: str,
        media: MediaItemType | ItemMapping | str | list[MediaItemType | ItemMapping | str],
        option: QueueOption | None,
        radio_mode: bool,
    ) -> AsyncIterator[None]:
        """Make way on the queue and power its player on, for a play request that starts playback."""
        player = self.mass.players.get_player(player_id)
        if option in ENQUEUE_ONLY_OPTIONS or player is None:
            # media that is only enqueued leaves the player switched off
            yield
            return
        if action.gave_way:
            # a command took its place during the lookups before
            raise StartDropped if action.starts_playback or option is not None else RequestDropped
        queue_id = self.queue_id_for(player_id)
        # powered on before the play action takes its locks, and so are the switched-off members of
        # a group. What did not give way to the request yet does then as well
        prepares = (
            player.offline_by_power_control
            or (player.type == PlayerType.GROUP and self.mass.players._members_to_power_on(player))
            or (action.starts_playback is None and self._earlier_play_actions(queue_id))
        )
        # a queue that does not play shows the play from the start of the power on
        with ExitStack() as showing:
            if prepares and (
                option is not None
                or await self._get_default_option(player_id, media, radio_mode)
                not in ENQUEUE_ONLY_OPTIONS
            ):
                if action.gave_way:
                    raise StartDropped
                queue_id = self.queue_id_for(player_id)
                showing.enter_context(self._in_place_of_step(queue_id, drop_loading=True))
                showing.enter_context(self._show_play_action(queue_id))
                if player.offline_by_power_control:
                    await self.mass.players._power_on_switched_off_player(player_id)
                elif player.type == PlayerType.GROUP:
                    await self.mass.players._power_on_members(player)
            yield

    def _drop_step(self, queue_id: str, drop_loading: bool = False) -> bool:
        """
        Drop a step within a queue (next, previous) that has not played its item yet.

        Its debounce and its move to the item are cancelled, while the queue stays on that item
        and in the transition to it. A wait of that move for the switched-off members of a group
        player goes on.

        :param queue_id: The queue the step was asked for.
        :param drop_loading: Drop any other start that still loads what it plays as well.
        :return: Whether a step or start was dropped, so its transition is left to the caller to end
            (see _end_dropped_step).
        """
        queue_data = self._queue_data.get(queue_id)
        if queue_data is None or queue_data.step not in (QueueStep.WAITING, QueueStep.STARTING):
            return drop_loading and self._drop_loading(queue_id)
        task_id = f"queue_play_index_{queue_id}"
        if (task := self.mass.get_task(task_id)) is not None and task is asyncio.current_task():
            # the move of the step itself, which plays its item through a play action, or stops
            # the queue as that item can not start
            return False
        self.mass.cancel_timer(task_id)
        self.mass.cancel_task(task_id)
        queue_data.step = QueueStep.DROPPED
        return True

    def _end_dropped_step(self, queue_id: str) -> None:
        """
        End the transition of a step that was dropped, unless a start took it over.

        :param queue_id: The queue the step was asked for.
        """
        queue_data = self._queue_data.get(queue_id)
        if queue_data is None or queue_data.step != QueueStep.DROPPED:
            return
        self._set_transitioning(queue_id, False)
        # the queue passed by what its player reported meanwhile
        if (player := self.mass.players.get_player(self.player_id_for(queue_id))) is not None:
            self.on_player_update(player, {})

    async def _wait_for_sent_start(self, queue_data: PlayerQueueData, player: Player) -> None:
        """
        Wait until an idle player plays the item it was sent, no longer than its start would.

        For a stop behind a start that was broken off: a stop skips a player that reports to be
        idle, and a device can pass by one that it gets while it still loads the item.

        :param queue_data: The data of the queue that is about to be stopped.
        :param player: The player of the queue.
        """
        if queue_data.start_sent_at is None or player.playback_state != PlaybackState.IDLE:
            return
        timeout = queue_data.start_sent_at + PLAYBACK_START_TIMEOUT - time.monotonic()
        if timeout > 0:
            await self.mass.players._wait_for_playback_state(player, PlaybackState.PLAYING, timeout)

    @contextmanager
    def _in_place_of_step(self, queue_id: str, drop_loading: bool = False) -> Iterator[None]:
        """
        Take the place of a step within a queue (next, previous) that has not played its item yet.

        For what starts playback on the queue or stops it: the step is dropped, and the queue
        stays on its item for the block to act on. When the block does neither, the queue follows
        its player again after it. A user who may not use the player of the queue drops nothing.

        :param queue_id: The queue the step was asked for.
        :param drop_loading: Also take the place of any other start that still loads what it plays
            or waits for its turn.
        """
        # without the permission, the action that asks for it is refused
        is_refused = get_current_user() and not self._has_player_permission(queue_id)
        if drop_loading and not is_refused:
            self._drop_waiting_starts(queue_id)
        dropped = not is_refused and self._drop_step(queue_id, drop_loading)
        try:
            yield
        finally:
            if dropped:
                self._end_dropped_step(queue_id)

    @handle_play_action(switched_off=SwitchedOffAction.POWER_ON)
    async def _handle_play(self, queue_id: str) -> None:
        """Handle play under the player's playback lock, skipping the caller's permission check."""
        queue_player = self.mass.players.get_player(self.player_id_for(queue_id), True)
        if queue_player is None:
            raise PlayerUnavailableError(f"Player {self.player_id_for(queue_id)} is not available")
        if (
            (queue := self.get(queue_id))
            and queue.active
            and queue.state == PlaybackState.PAUSED
            and not self._queue_data[queue_id].transitioning
            and not self.has_lost_paused_stream(queue_id)
        ):
            # forward the actual play/unpause command to the player,
            # holding the action until the player confirms it resumed playback
            async with self.mass.players.wait_for_player_update(
                self.player_id_for(queue_id),
                attribute_name="playback_state",
                attribute_value=PlaybackState.PLAYING,
                timeout=PLAYBACK_START_TIMEOUT,
            ):
                if (output_protocol := queue_player.resolve_output_protocol()) is None:
                    msg = f"Player {queue_player.name} is not available"
                    raise PlayerUnavailableError(
                        msg,
                        translation_key="player_not_available",
                        translation_owner=self.mass.players.translation_owner,
                        translation_args=[queue_player.name],
                    )
                await output_protocol.play()
            return
        # player is not paused, perform resume instead
        await self.resume(queue_id)

    def _set_transitioning(self, queue_id: str, value: bool) -> None:
        """Mark (or clear) whether a queue is mid-transition (no-op if it is not registered)."""
        if (queue_data := self._queue_data.get(queue_id)) is not None:
            queue_data.transitioning = value
            if not value:
                # the transition of a step (next, previous) ends with the step
                queue_data.step = queue_data.start_sent_at = None

    def _last_played_position(self, queue: PlayerQueue) -> float:
        """Return where the current item last played, kept when the player resets it."""
        prev_state = self._queue_data[queue.queue_id].prev_state
        elapsed_time = queue.elapsed_time or 0
        if (
            prev_state
            and queue.current_item
            and prev_state["current_item_id"] == queue.current_item.queue_item_id
        ):
            return max(elapsed_time, prev_state["last_playing_elapsed_time"])
        return elapsed_time

    def _clamp_skip_target(self, target: float, duration: float) -> float:
        """
        Clamp a relative skip target into the current item's playable range.

        :param target: The requested position in seconds.
        :param duration: Duration of the item being skipped in.
        """
        return max(0.0, min(target, max(0.0, duration - SKIP_END_MARGIN)))

    @handle_play_action(starts_unless_playing=True)
    async def _apply_pending_skip(self, queue_id: str) -> None:
        """
        Seek by the skip seconds collected for the queue's current item, if any.

        :param queue_id: queue_id of the queue to apply the pending skip to.
        """
        if (queue_data := self._queue_data.get(queue_id)) is None:
            return
        # taken before seeking, so a failed seek does not carry its offset into later skips
        item_id, seconds = queue_data.pending_skip_item_id, queue_data.pending_skip_seconds
        queue_data.pending_skip_item_id = None
        queue_data.pending_skip_seconds = 0
        queue = queue_data.queue
        if (
            not seconds
            or item_id is None
            or (item := queue.current_item) is None
            or item.queue_item_id != item_id
            or not item.duration
        ):
            # nothing left to apply, or the item changed while waiting
            return
        target = self._clamp_skip_target(self._item_position(queue) + seconds, item.duration)
        await self.seek(queue_id, int(target))

    def _get_file_seek_protocol(
        self, queue_player: Player, queue: PlayerQueue, position: int
    ) -> PlayerProtocol | None:
        """
        Return the protocol that seeks by itself to a position in the item the queue plays.

        That is the protocol that renders the item, when the item went out to it as a file
        that holds the position, and it plays or holds that item and can seek in it now.
        None when the seek needs a new playback at the position.

        :param queue_player: The player of the queue.
        :param queue: The queue to seek in.
        :param position: The position in the current item to seek to, in seconds.
        """
        queue_id = queue.queue_id
        current_item = queue.current_item
        if (
            current_item is None
            or current_item.streamdetails is None
            # the file of an item starts where its playback started
            or position < int(self.current_play_start(queue_id))
            or self._queue_data[queue_id].transitioning
            or self._parse_player_current_item_id(queue_id, queue_player)
            != current_item.queue_item_id
            or not self.mass.streams.sent_in_parts(queue_id, current_item.queue_item_id)
        ):
            return None
        # a group renders through the protocol of its leader
        protocol = queue_player.resolve_output_protocol()
        protocol = protocol.resolve_output_protocol() if protocol is not None else None
        if (
            protocol is None
            or protocol.playback_state not in (PlaybackState.PLAYING, PlaybackState.PAUSED)
            or not protocol.can_seek_in_file
        ):
            return None
        return protocol

    async def _seek_in_file(
        self, queue: PlayerQueue, protocol: PlayerProtocol, position: int
    ) -> None:
        """
        Let the player seek to a position in the item the queue plays, which it fetches in parts.

        The playback session goes on. Whether a paused player stays paused at the position or
        plays on depends on the device.

        :param queue: The queue to seek in.
        :param protocol: The protocol from `_get_file_seek_protocol`.
        :param position: The position in the current item to seek to, in seconds.
        """
        queue_data = self._queue_data[queue.queue_id]
        play_start = self.current_play_start(queue.queue_id)
        if queue.state == PlaybackState.PAUSED:
            queue.resume_pos = position
        # a seek within the item must not keep its position from before
        self._move_position_in_item(queue_data, position)
        # a seek back in the play is no start of its next play, nor is a report from before it
        self._seek_running_play(queue_data, position - play_start)
        self._repin_sleep_timer(queue.queue_id)
        await protocol.seek(position - int(play_start))

    def _clear(self, queue_id: str, skip_stop: bool = False) -> None:
        """Drop the queue's items and playback position, leaving user settings untouched."""
        queue = self._queue_data[queue_id].queue
        self.mass.streams.audio_processing.clear(queue_id)
        self.store_sources(queue, [])
        if queue.is_dynamic:
            # Dynamic sources impose shuffle, so clearing the source clears that shuffle too.
            queue.shuffle_enabled = False
        queue.is_dynamic = False
        # dropping the dynamic source changes what smart shuffle resolves to, so the derived
        # flag has to follow or clients keep showing a smart mix on a plain queue
        queue.smart_shuffle_active = self.is_smart_shuffle_active(queue)
        queue.ended = False
        self._queue_data[queue_id].announcement_position = None
        self._queue_data[queue_id].play_next_item_ids.clear()
        # an idle queue in transition is about to play an item
        if queue.state != PlaybackState.IDLE or self._queue_data[queue_id].transitioning:
            if not skip_stop:
                self.mass.create_task(self.stop(queue_id))
            else:
                # a player that stopped for its pause has nothing left to play on
                self.mass.players._drop_fake_pause(self.player_id_for(queue_id))
        queue.current_index = None
        queue.current_item = None
        queue.next_item = None
        queue.elapsed_time = 0
        queue.elapsed_time_last_updated = time.time()
        queue.index_in_buffer = None
        queue.resume_pos = 0
        self.mass.create_task(self._cleanup_queue_audio_data(queue_id))
        self.update_items(queue_id, [])
        # last, as the stop above can have halted the playback of the items that just went
        self._queue_data[queue_id].halted_by_command = False

    def _reset_shuffle(self, queue_id: str) -> None:
        """Switch shuffle off."""
        queue = self._queue_data[queue_id].queue
        if not queue.shuffle_enabled:
            return
        queue.shuffle_enabled = False
        queue.smart_shuffle_active = self.is_smart_shuffle_active(queue)
        self.signal_update(queue_id)

    async def _apply_shuffle(
        self, queue_id: str, option: QueueOption, shuffle: bool | None
    ) -> None:
        """
        Settle the queue's shuffle state for a play command.

        :param queue_id: The queue the media is played on.
        :param option: The enqueue option this command resolved to.
        :param shuffle: The state to put the queue's shuffle in; None to leave it as it is.
        """
        queue = self._queue_data[queue_id].queue
        shuffle_enabled = self._settled_shuffle(queue_id, option, shuffle)
        if queue.shuffle_enabled == shuffle_enabled:
            return
        if queue.is_dynamic:
            # Recorded directly because set_shuffle refuses a queue that is still a smart mix. The
            # state is provisional until the sources are known: `_enter_dynamic_mode` forces
            # shuffle back on if the queue stays dynamic.
            queue.shuffle_enabled = shuffle_enabled
            return
        # routed through set_shuffle so switching shuffle off also restores the order of
        # the items that stay in the queue: a play keeps them, and a tail left in shuffled
        # order behind a queue that now reads unshuffled would contradict its own flag
        await self.set_shuffle(queue_id, shuffle_enabled)

    def _settled_shuffle(self, queue_id: str, option: QueueOption, shuffle: bool | None) -> bool:
        """
        Return the shuffle state `_apply_shuffle` puts the queue in for a play command.

        :param queue_id: The queue the media is played on.
        :param option: The enqueue option this command resolved to.
        :param shuffle: The state to put the queue's shuffle in; None to leave it as it is.
        """
        queue = self._queue_data[queue_id].queue
        if queue.is_dynamic:
            if option in (QueueOption.ADD, QueueOption.NEXT):
                # these keep the queue's sources, so the smart mix stays and keeps its shuffle
                return queue.shuffle_enabled
            # The other options replace the queue's sources, so the smart mix may be on its way
            # out - and its shuffle is never the user's own (a dynamic queue's toggle is locked),
            # so it must not outlive the source that imposed it.
            return bool(shuffle)
        if shuffle is None:
            # nothing to settle: the command brings no shuffle state of its own
            return queue.shuffle_enabled
        return shuffle

    async def _apply_local_shuffle(self, queue_id: str, shuffle_enabled: bool) -> None:
        """
        Record the queue's shuffle state and re-order the un-played tail accordingly.

        :param queue_id: The queue to apply the shuffle state to.
        :param shuffle_enabled: The shuffle state to record and apply to the tail.
        """
        queue = self._queue_data[queue_id].queue
        queue.shuffle_enabled = shuffle_enabled
        queue.smart_shuffle_active = self.is_smart_shuffle_active(queue)
        queue_items = self._queue_data[queue_id].items
        cur_index = self.committed_index(queue_id)
        if cur_index is not None:
            next_index = cur_index + 1
            next_items = queue_items[next_index:]
        else:
            next_items = []
            next_index = 0
        if not shuffle_enabled:
            # shuffle disabled, try to restore original sort order of the remaining items
            next_items.sort(key=lambda x: x.sort_index, reverse=False)
        else:
            # the order the queue is in now is the one that switching shuffle off restores
            for index, item in enumerate(queue_items):
                item.sort_index = index
            # the reshuffle scatters what was picked to play next, so it no longer plays next
            self._queue_data[queue_id].play_next_item_ids.clear()
            # only the user's own items are shuffled: Autoplay's stay behind them, in the order
            # Autoplay picked them in
            next_items = [item for item in next_items if not item.added_by_autoplay]
        await self.load(
            queue_id=queue_id,
            queue_items=next_items,
            insert_at_index=next_index,
            keep_remaining=shuffle_enabled,
            shuffle=shuffle_enabled,
        )

    def _schedule_autoplay_fill(self, queue_id: str) -> None:
        """Schedule a near-end autoplay refill when the queue qualifies."""
        queue = self._queue_data[queue_id].queue
        # Dynamic queues manage their own refills, so this only schedules linear autoplay queues.
        if queue.autoplay_enabled and not queue.is_dynamic and is_running_low(queue):
            task_id = f"fill_autoplay_tracks_{queue_id}"
            self.mass.call_later(
                REFILL_DELAY, self._fill_autoplay_tracks, queue_id, task_id=task_id
            )

    def _remove_upcoming_autoplay_items(self, queue_id: str) -> None:
        """Remove the items Autoplay added that are still to play and that a user may delete."""
        queue_data = self._queue_data[queue_id]
        # what the player holds stays, as for a user delete; a queue that played to its end
        # holds nothing, but what it played stays too
        last_kept_index = self._locked_index(queue_id)
        if last_kept_index is None:
            last_kept_index = queue_data.queue.current_index
        first_upcoming = 0 if last_kept_index is None else last_kept_index + 1
        kept_items = [
            item
            for index, item in enumerate(queue_data.items)
            if index < first_upcoming or not item.added_by_autoplay
        ]
        if len(kept_items) != len(queue_data.items):
            self.update_items(queue_id, kept_items)

    def _resolve_default_toggles(self, queue_data: PlayerQueueData) -> None:
        """Set the queue's effective autoplay/crossfade from their override or the global default."""
        queue = queue_data.queue
        resolved_autoplay_enabled = (
            queue_data.autoplay_override
            if queue_data.autoplay_override is not None
            else self.mass.config.get_raw_core_config_value(
                self.domain, CONF_AUTOPLAY_ENABLED, DEFAULT_AUTOPLAY_ENABLED
            )
        )
        # Repeat ONE/ALL only masks the effective toggle; the saved preference stays intact.
        queue.autoplay_enabled = (
            resolved_autoplay_enabled
            if queue.repeat_mode not in (RepeatMode.ONE, RepeatMode.ALL)
            else False
        )
        queue.crossfade_enabled = (
            queue_data.crossfade_override
            if queue_data.crossfade_override is not None
            else self.mass.config.get_raw_core_config_value(
                self.domain, CONF_CROSSFADE_ENABLED, DEFAULT_CROSSFADE_ENABLED
            )
        )

    def _start_pause_watch(self, queue_id: str, player: Player) -> None:
        """
        Stop the queue once its player stays paused for the pause timeout.

        Does nothing while the queue has a watcher already.

        :param queue_id: The queue the player plays.
        :param player: The player that pauses.
        """
        task_id = f"watch_pause_{queue_id}"
        self.mass.create_task(
            self._watch_pause(queue_id, player), task_id=task_id, task_name=task_id
        )

    async def _watch_pause(self, queue_id: str, player: Player) -> None:
        """
        Wait for the player to pause and stop the queue when the pause outlasts the pause timeout.

        Returns once the player plays again or another source takes it over, or after the stop.

        :param queue_id: The queue the player plays.
        :param player: The player that pauses.
        """

        def _is_paused() -> bool:
            if player.active_source not in (queue_id, None):
                # another source took the player over, its pause is not the queue's to end
                return False
            if player.fake_paused:
                # a player that stopped for the pause ends it at the pause timeout by itself
                return False
            # a player that cannot pause stops instead, and its queue stays halted by the pause
            return player.playback_state == PlaybackState.PAUSED or (
                player.playback_state == PlaybackState.IDLE
                and (queue_data := self._queue_data.get(queue_id)) is not None
                and queue_data.halted_by_command
            )

        count = 0
        # wait for pause
        while count < 5 and player.playback_state == PlaybackState.PLAYING:
            count += 1
            await asyncio.sleep(1)
        # wait for unpause
        if not _is_paused():
            return
        count = 0
        pause_timeout = self.pause_timeout
        while _is_paused():
            if self.mass.players._has_waiting_start(player):
                # a start that loads, or waits for players to start up, is about to play:
                # the stop below would call it off, so the timeout counts from its end
                count = 0
            elif count >= pause_timeout:
                break
            else:
                count += 1
            await asyncio.sleep(1)
        if not _is_paused():
            return
        # if player is still paused when the limit is reached, send stop
        if player.playback_state == PlaybackState.PAUSED:
            await self.stop(queue_id)
        else:
            # the queue stopped at the pause already, only its sleep timer is left to end
            self._clear_sleep_timer(queue_id)

    def _resync_position(self, queue_id: str) -> None:
        """
        Move the queue onto the item that now sits at its current index.

        The index is clamped to the items (and dropped when there are none) and the playback
        position is reset, so the item the queue now points at starts from its beginning.

        :param queue_id: The queue whose current item is no longer among its items.
        """
        queue_data = self._queue_data[queue_id]
        queue = queue_data.queue
        if queue.current_index is not None and queue_data.items:
            queue.current_index = min(queue.current_index, len(queue_data.items) - 1)
        else:
            queue.current_index = None
        queue.current_item = self.get_item(queue_id, queue.current_index)
        queue.next_item = (
            self.get_next_item(queue_id, queue.current_index)
            if queue.current_index is not None
            else None
        )
        queue.elapsed_time = 0
        queue.elapsed_time_last_updated = time.time()
        queue.resume_pos = 0

    async def _move_to_index(self, queue_id: str, index: int, starts_player: bool) -> None:
        """
        Play another item of a queue, for a step within it (next, previous).

        A step within a queue that plays is no command that starts the queue's player: the
        members of a group player that are switched off at their power control stay off. A
        step that makes a queue play starts its player, so those members are powered on and
        waited for first.

        :param queue_id: The queue to play the item of.
        :param index: The index of the item to play.
        :param starts_player: Whether the queue did not play when the step was asked for.
        """
        player = self.mass.players.get_player(self.player_id_for(queue_id))
        # the group player itself, or the group that the playback of a member goes to
        target = self.mass.players._resolve_play_media_target(player) if player else None
        if starts_player and target is not None and target.type == PlayerType.GROUP:
            # the wait is a task of its own: a further step cancels this move and its own move
            # joins that wait, so the members are powered on and waited for once
            power_on = self.mass.create_task(
                self.mass.players._power_on_members(target),
                task_id=f"queue_power_on_members_{queue_id}",
                log_exceptions=False,
            )
            try:
                await asyncio.shield(power_on)
            except PlayerUnavailableError as err:
                # called off by a stop, a pause or a power off: the step starts nothing
                self.logger.debug("Not moving queue %s to another item: %s", queue_id, err)
                self._set_transitioning(queue_id, False)
                return
        try:
            with self.mass.players.without_member_power_on():
                await self._play_step(queue_id, index)
        except Exception:
            queue_data = self._queue_data.get(queue_id)
            if queue_data is not None and queue_data.step == QueueStep.WAITING:
                # its start never came, such as on a player that another command kept busy
                queue_data.step = QueueStep.DROPPED
                self._end_dropped_step(queue_id)
            raise

    @handle_play_action(switched_off=SwitchedOffAction.POWER_ON)
    async def _play_step(self, queue_id: str, index: int) -> None:
        """
        Play the item of a step within a queue (next, previous), until a further step replaces it.

        :param queue_id: The queue to play the item of.
        :param index: The index of the item to play.
        """
        self._check_player_permission(queue_id)
        self._queue_data[queue_id].step = QueueStep.STARTING
        await self._play_index(queue_id, index, None, fade_in=False)

    @handle_play_action(switched_off=SwitchedOffAction.POWER_ON)
    async def _handle_play_index(
        self, queue_id: str, index: int | str, seek_position: int | None, fade_in: bool
    ) -> None:
        """Play an item under the player's playback lock, without checking any permissions."""
        await self._play_index(queue_id, index, seek_position, fade_in)

    async def _play_index(  # noqa: PLR0915
        self,
        queue_id: str,
        index: int | str,
        seek_position: int | None,
        fade_in: bool,
    ) -> None:
        """
        Start playback of the queue at an item, or at the first playable item after it.

        :param queue_id: The id of the queue.
        :param index: The index or the queue item id of the item to start at.
        :param seek_position: The position in seconds to start the item at; None starts it at
            its resume point, if it has one.
        :param fade_in: Whether to fade in the item that was asked for.
        """
        # cancel any pending play_index calls for this queue to prevent conflicts
        self._drop_step(queue_id)
        # we set a flag to notify the update logic that we're transitioning to a new track
        self._set_transitioning(queue_id, True)
        queue_data = self._queue_data[queue_id]
        # the start of the step (next, previous) that plays its item here, None for any other start,
        # which takes the place of a step that was dropped
        step = queue_data.step = None if queue_data.step == QueueStep.DROPPED else queue_data.step
        play_action = ExitStack()
        try:
            play_action.enter_context(self._own_play_action(queue_id))
            queue = queue_data.queue
            queue.resume_pos = 0
            # A queue picked up from its end plays its items over from the start, so a resume point
            # left on an audiobook/episode must not pull it back to where it was left off. The flag
            # itself is only cleared once an item actually loaded below, so a start that never got
            # off the ground leaves the queue finished instead of stranding it without a position.
            restarting_ended_queue = queue.ended
            if isinstance(index, str):
                temp_index = self.index_by_id(queue_id, index)
                if temp_index is None:
                    raise InvalidDataError(f"Item {index} not found in queue")
                index = temp_index
            # At this point index is guaranteed to be int
            self._reset_load_state(queue_id, queue_data, index, seek_position)
            target_player = self.mass.players.get_player(self.player_id_for(queue_id))
            if target_player is None:
                raise PlayerUnavailableError(
                    f"Player {self.player_id_for(queue_id)} is not available"
                )
            session_id = self._open_session(queue_id, queue_data)
            # handle resume point of audiobook(chapter) or podcast(episode)
            if seek_position is None:
                seek_position = (
                    await self._get_resume_position(queue_item)
                    if not restarting_ended_queue and (queue_item := self.get_item(queue_id, index))
                    else 0
                )

            # restore the persisted playback speed for a freshly queued audiobook/episode
            # (an in-session item already carries its speed in extra_attributes)
            if (
                (queue_item := self.get_item(queue_id, index))
                and queue_item.media_item is not None
                and queue_item.media_type in (MediaType.AUDIOBOOK, MediaType.PODCAST_EPISODE)
                and "playback_speed" not in queue_item.extra_attributes
            ):
                stored_speed = await self.mass.music.get_playback_speed(
                    cast("Audiobook | PodcastEpisode", queue_item.media_item),
                    userid=queue_item.userid,
                )
                if stored_speed != 1.0:
                    queue_item.extra_attributes["playback_speed"] = stored_speed

            # try to load the item, retry with next item if it fails
            requested_index = index
            try:
                async with self._loading_start(queue_id, index=requested_index):
                    index, queue_item = await self._load_start_item(
                        queue_id, queue_data, requested_index, seek_position, fade_in
                    )
            except StartDropped:
                # the command that took its place acts on the item that was asked for
                if (picked := self.get_item(queue_id, requested_index)) is not None:
                    self._make_start_item_current(
                        queue_id, queue_data, requested_index, picked, seek_position
                    )
                    queue.resume_pos = seek_position
                if queue.state != PlaybackState.PLAYING:
                    # no playback of the queue is left whose end lets go of the audio of this start,
                    # and a player that is paused holds what played before it
                    self._end_session(queue_data, session_id)
                return
            # from its start the item plays anew; a start further in is a seek or a resume of
            # the playback it was in
            if index != requested_index or not seek_position:
                self.mass.streams.audio.mark_new_playback(queue_item)
            # the track that starts has its audio, so a stream slot that is still kept for
            # the queue was for where it came from: free to everyone again
            self._end_stream_slot_reservations(queue_id)

            # Reset flow_mode - the streams controller will set it if flow mode is used.
            queue.flow_mode = False
            player_media = await self.player_media_from_queue_item(queue_item)
            queue_data.start_sent_at = time.monotonic()
            # Hold the play action until the player confirms playback so the UI keeps
            # showing the command as in progress instead of falling back to a play button
            # for the time the player still needs to connect and start. The queue update
            # for the new item goes out first, so the item shows while it is starting.
            # The device's own state counts: an announcement keeps the player published
            # as playing until the music it resumes plays again.
            async with self.mass.players.wait_for_player_update(
                self.player_id_for(queue_id),
                attribute_name=ATTR_DEVICE_PLAYBACK_STATE,
                attribute_value=PlaybackState.PLAYING,
                timeout=PLAYBACK_START_TIMEOUT,
            ):
                try:
                    await self.mass.players.play_media(self.player_id_for(queue_id), player_media)
                except Exception:
                    # a start the player refused plays nothing, so its session ends here and
                    # the audio it prepared lets go of its source. No stop is sent: the player
                    # has nothing of this start to stop
                    self._end_session(queue_data, session_id)
                    raise
                if self.index_by_id(queue_id, queue_item.queue_item_id) is not None:
                    # else the queue was cleared while the player started the item
                    queue.current_index = index
                    queue.current_item = queue_item
                    self.signal_update(queue_id)
        finally:
            if queue_data.step is step:
                # otherwise the transition goes on for what took the place of this step
                self._set_transitioning(queue_id, False)
            play_action.close()

    def _reset_load_state(
        self, queue_id: str, queue_data: PlayerQueueData, index: int, seek_position: int | None
    ) -> None:
        """Reset what the queue tracks of its current load, for a start at the given index."""
        queue = queue_data.queue
        queue.index_in_buffer = index
        # a new load owns nothing yet, so what the old one fetched says nothing about it
        queue_data.last_served_item_id = None
        queue_data.next_item_replaceable = False
        # a player still playing (or paused on) an item will report once more on it, so that
        # one stays served; the rest of the old load is never heard from again, and an idle
        # player has nothing left that could be
        prev_state = queue_data.prev_state
        playing_item_id = (
            prev_state["current_item_id"]
            if prev_state is not None
            and prev_state["state"] in (PlaybackState.PLAYING, PlaybackState.PAUSED)
            else None
        )
        queue_data.served_item_ids = {
            item_id: session_id
            for item_id, session_id in queue_data.served_item_ids.items()
            if item_id == playing_item_id
        }
        loading_item = self.get_item(queue_id, index)
        loading_item_id = loading_item.queue_item_id if loading_item else None
        if not seek_position and queue_data.last_counted_play == loading_item_id:
            # started over, so its next end is another play of it
            queue_data.last_counted_play = None
        queue_data.flow_mode_stream_log = []
        queue_data.flow_buffer_completed = None
        queue_data.flow_queue_exhausted = None
        queue_data.sleep_timer_stopped_target = None
        queue_data.halted_by_command = False

    def _open_session(self, queue_id: str, queue_data: PlayerQueueData) -> str:
        """Start a new playback session of the queue and return its id."""
        queue_data.next_item_id_enqueued = None
        # a boundary the outgoing session mixed ahead of playback leads into an item
        # this start leaves behind
        self.mass.streams.audio.clear_crossfade_handover(queue_id)
        # always update session id when we start a new playback session
        session_id = shortuuid.random(length=8)
        queue_data.session_id = queue_data.started_session_id = session_id
        # what its player plays from here is its own
        self._queues_changing_hands.discard(queue_id)
        self.release_unneeded_audio(queue_id)
        # a stream slot that is kept for the queue on a provider it does not go on with
        # from here, as after a replace, is free to everyone again
        self._end_stream_slot_reservations(queue_id, unneeded_only=True)
        self.mass.streams.audio_processing.start_session(
            queue_id,
            queue_data.session_id,
        )
        return session_id

    async def _load_start_item(
        self,
        queue_id: str,
        queue_data: PlayerQueueData,
        requested_index: int,
        seek_position: int,
        fade_in: bool,
    ) -> tuple[int, QueueItem]:
        """Load the item to start at, or the first playable one after it; return its index and item."""
        queue = queue_data.queue
        index = requested_index
        attempts = 0
        refilled = False
        loaded_item: QueueItem | None = None
        last_err: MediaNotFoundError | AudioError | None = None
        msg = "No playable item found to start playback"
        while attempts < _MAX_LOAD_ATTEMPTS:
            queue_item = self.get_item(queue_id, index)
            if not queue_item:
                break
            err: MediaNotFoundError | AudioError | None = None
            if queue_item.available:
                try:
                    await self._load_item(
                        queue_item,
                        is_start=True,
                        seek_position=seek_position if index == requested_index else 0,
                        fade_in=fade_in if index == requested_index else False,
                    )
                    if self.index_by_id(queue_id, queue_item.queue_item_id) is None:
                        # the queue was cleared while the item loaded
                        break
                    self._make_start_item_current(
                        queue_id,
                        queue_data,
                        index,
                        queue_item,
                        seek_position if index == requested_index else 0,
                    )
                    loaded_item = queue_item
                    break
                except (
                    MediaNotFoundError,
                    AudioError,
                    ResourceTemporarilyUnavailable,
                    RetriesExhausted,
                ) as load_err:
                    if isinstance(
                        load_err,
                        (
                            ProviderStreamLimitError,
                            RadioStreamRefusedError,
                            ResourceTemporarilyUnavailable,
                            RetriesExhausted,
                        ),
                    ):
                        # the requested item is playable, its provider is just at capacity,
                        # asked us to back off or the radio station refused us: report that
                        # instead of silently advancing to another item
                        self.logger.error("%s", load_err)
                        await self._end_failed_start(queue_data)
                        raise
                    err = last_err = load_err
                    attempts += 1
                    # Only MediaNotFoundError (item unreachable) is persistent;
                    # keep AudioError items available so a retry can resurface
                    # the same actionable error.
                    if isinstance(err, MediaNotFoundError):
                        queue_item.available = False
            next_index = self._get_next_index(queue_id, index, allow_repeat=False)
            if next_index is None and queue.is_dynamic and not refilled:
                refilled = True
                await self._fill_dynamic_tracks(queue_id)
                next_index = self._get_next_index(queue_id, index, allow_repeat=False)
                # the refilled items get their own budget
                attempts = 0
            if next_index is None:
                msg = f"Playback failed for {queue_item.name} - no more tracks available"
                self.logger.error("%s", last_err if isinstance(last_err, AudioError) else msg)
                break
            self.logger.warning(
                "Skipping unplayable item %s: %s",
                queue_item.name,
                err or "marked unavailable",
            )
            index = next_index
            # the item being tried is the one the player is about to fetch
            queue.index_in_buffer = index
        if loaded_item is None:
            await self._end_failed_start(queue_data)
            # Surface an AudioError itself, with its own (actionable) message;
            # MediaNotFoundError gets the generic wording.
            if isinstance(last_err, AudioError):
                raise last_err
            raise MediaNotFoundError(msg) from last_err
        return index, loaded_item

    def _make_start_item_current(
        self,
        queue_id: str,
        queue_data: PlayerQueueData,
        index: int,
        queue_item: QueueItem,
        elapsed_time: int,
    ) -> None:
        """Make the loaded start item the current item of the queue, at the given position."""
        queue = queue_data.queue
        queue.current_index = index
        queue.current_item = queue_item
        # playback is under way, so the queue is no longer sitting at its end
        queue.ended = False
        # reset the elapsed clock together with the item switch (like
        # next/previous do), so queue updates signaled before the player
        # reports position don't carry the previous item's elapsed_time
        # or playback speed
        queue.elapsed_time = elapsed_time
        queue.elapsed_time_last_updated = time.time()
        # playing again ends the hold of an announcement
        queue_data.announcement_position = None
        queue.playback_speed = get_current_playback_speed(queue)
        self._repin_sleep_timer(queue_id)
        # a seek within the item must not keep its position from before
        self._move_position_in_item(queue_data, int(queue.elapsed_time))

    async def _get_default_option(
        self,
        player_id: str,
        media: MediaItemType | ItemMapping | str | list[MediaItemType | ItemMapping | str],
        radio_mode: bool,
    ) -> QueueOption | None:
        """
        Return the option of a play request that names none, before it has its turn on the queue.

        :param player_id: The player whose queue plays the request.
        :param media: The media of the play request.
        :param radio_mode: The deprecated radio mode of the play request.
        :return: The option, None when the request plays none of its media.
        :raises PlayerCommandFailed: When looking up the media takes longer than the deadline
            of a play request.
        """
        if radio_mode:
            return self._default_enqueue_option(MediaType.PLAYLIST, self.queue_id_for(player_id))
        async with play_request_deadline(self.translation_owner):
            return await self._get_default_play_option(media, player_id)

    async def _starts_playback(
        self,
        media: MediaItemType | ItemMapping | str | list[MediaItemType | ItemMapping | str],
        queue_id: str,
        option: QueueOption | None,
        radio_mode: bool = False,
    ) -> bool | None:
        """
        Return whether a play request starts playback, as far as it tells without a lookup.

        :param media: The media of the play request.
        :param queue_id: The queue that plays the request.
        :param option: The enqueue option of the play request, None for the default.
        :param radio_mode: The deprecated radio mode of the play request.
        :return: False for a request that only enqueues. None when only a lookup tells: without
            an option, and with media of more than one type or that does not name its type.
        """
        if option is None:
            if radio_mode:
                media_types = {MediaType.PLAYLIST}
            else:
                entries = media if isinstance(media, list) else [media]
                media_types = {await _media_type(entry) for entry in entries}
            if len(media_types) != 1 or MediaType.UNKNOWN in media_types:
                return None
            option = self._default_enqueue_option(media_types.pop(), queue_id)
        return option not in ENQUEUE_ONLY_OPTIONS

    def _leaves_group_to_play(self, player: Player) -> bool:
        """Return whether new content for a player takes it out of its group, to play it there."""
        return bool(
            self.mass.config.get_player_value(
                player.player_id,
                CONF_PLAY_MEDIA_OVERRIDES_GROUP,
                CONF_ENTRY_PLAY_MEDIA_OVERRIDES_GROUP.default_value,
            )
        )

    def _resolve_queue_id(self, queue_id: str) -> str:
        """
        Return the id of the queue an id finds: its own id, also for a legacy id of its player.

        :param queue_id: The id of the queue, or a legacy id of its player.
        """
        if queue_id in self._queue_data:
            return queue_id
        return self.queue_id_for(self.mass.players.resolve_player_id(queue_id))

    async def _playlist_items(self, queue_id: str) -> list[PlaylistPlayableItem]:
        """Return the queue's playlist-compatible items, checking player access."""
        self._check_player_permission(queue_id)
        if not (queue := self.get(queue_id)):
            raise PlayerUnavailableError(f"Queue {self.player_id_for(queue_id)} is not available")
        queue_items = queue_data.items if (queue_data := self._queue_data.get(queue_id)) else []
        if not queue_items:
            raise QueueEmpty(
                "Cannot save an empty queue as a playlist.",
                translation_key="player_queue_empty",
                translation_owner=self.translation_owner,
                translation_args=[queue.display_name],
            )
        items: list[PlaylistPlayableItem] = []
        # the queue can change while the loop is suspended
        for item in list(queue_items):
            await asyncio.sleep(0)  # yield to eventloop
            if item.media_item and item.media_type in PLAYLIST_MEDIA_TYPES:
                items.append(cast("PlaylistPlayableItem", media_item_with_image(item)))
        if not items:
            raise InvalidDataError("No valid items in queue to save as playlist.")
        return items

    @contextmanager
    def _own_play_action(self, queue_id: str) -> Iterator[None]:
        """
        Count what runs in the block as the queue's own play action.

        The queue goes on to the track that action plays, also while its player still reports
        a pause. A block within another one ends nothing; the outermost one ends the action.

        :param queue_id: The id of the queue.
        """
        queue_data = self._queue_data.get(queue_id)
        if queue_data is None or queue_data.own_play_action:
            yield
            return
        queue_data.own_play_action = True
        try:
            yield
        finally:
            queue_data.own_play_action = False

    @contextmanager
    def _show_play_action(self, queue_id: str, *, while_playing: bool = False) -> Iterator[None]:
        """
        Show a play action on a queue (ATTR_PLAY_ACTION_IN_PROGRESS) while the block runs.

        The queue shows it until the last block that shows one on it has ended. A queue that
        plays shows none, so its pause and stop stay usable, unless while_playing is set. An
        unknown queue shows none either.

        :param queue_id: The id of the queue.
        :param while_playing: Show it on a queue that plays as well.
        """
        queue_data = self._queue_data.get(queue_id)
        if queue_data is None or (
            not while_playing and queue_data.queue.state == PlaybackState.PLAYING
        ):
            yield
            return
        queue = queue_data.queue
        prev_in_progress = queue.extra_attributes.get(ATTR_PLAY_ACTION_IN_PROGRESS, False)
        try:
            queue_data.play_action_refcount += 1
            queue.extra_attributes[ATTR_PLAY_ACTION_IN_PROGRESS] = True
            if not prev_in_progress:
                self.signal_update(queue_id)
            yield
        finally:
            queue_data.play_action_refcount -= 1
            if queue_data.play_action_refcount <= 0:
                queue_data.play_action_refcount = 0
                queue.extra_attributes[ATTR_PLAY_ACTION_IN_PROGRESS] = False
                # a record the queue registered anew with meanwhile is no longer published
                if self._queue_data.get(queue_id) is queue_data:
                    # the queue follows the player through a debounced update, which is
                    # also suppressed while an action is transitioning; recalculate it
                    # here so the update that clears the flag already carries the
                    # action's resulting state
                    if (
                        player := self.mass.players.get_player(self.player_id_for(queue_id))
                    ) is not None:
                        self.on_player_update(player, {})
                    self.signal_update(queue_id)

    def _lock_next_item(self, queue_id: str) -> None:
        """Keep the next item of a queue in place, since an edit of it would come too late."""
        if (queue_data := self._queue_data.get(queue_id)) is None:
            return
        if queue_data.next_item_replaceable:
            queue_data.next_item_replaceable = False
            self.signal_update(queue_id)

    def _refused_playback_protocol(
        self, queue_id: str, can_play: Callable[[PlayerProtocol], bool]
    ) -> PlayerProtocol | None:
        """
        Return the protocol of the queue's player when its playback method can not play something.

        None when it can, and while the protocol is unknown (see `get_playback_protocol`).

        :param queue_id: The queue.
        :param can_play: Whether a protocol plays it with its playback method.
        """
        if (protocol := self.get_playback_protocol(queue_id)) is None or can_play(protocol):
            return None
        return protocol

    def _refresh_crossfade_available(self, queue_id: str) -> None:
        """
        Update whether crossfade can be switched on for the queue, and publish a change.

        :param queue_id: The queue.
        """
        if (queue_data := self._queue_data.get(queue_id)) is None:
            return
        available = self._refused_playback_protocol(queue_id, _can_crossfade) is None
        if queue_data.queue.crossfade_available != available:
            queue_data.queue.crossfade_available = available
            self.signal_update(queue_id)

    def _on_player_config_updated(self, _event: MassEvent) -> None:
        """Refresh the queues whose crossfade a saved player config may have changed."""
        # a group queue follows the playback method of the member that leads it
        for queue_id in list(self._queue_data):
            self._refresh_crossfade_available(queue_id)

    def _position_to_keep(self, queue: PlayerQueue, live_position: float) -> int:
        """Return the position a queue's content keeps, taking the live position while it plays."""
        if queue.state == PlaybackState.PLAYING:
            # use the live playback clock while actively playing
            return int(live_position)
        if queue.ended:
            # a queue that played to its end starts over, so it has no position to keep
            return 0
        # when not playing the live clock is stale, so use the stored resume position
        return int(queue.resume_pos or self._last_played_position(queue))

    def _put_content_state(
        self, queue_id: str, content: PlayerQueueData, current_index: int | None, position: int
    ) -> None:
        """Put content state on a queue; the caller puts its items, sources and current item."""
        queue_data = self._queue_data[queue_id]
        queue = queue_data.queue
        queue.shuffle_enabled = content.queue.shuffle_enabled
        # so playback keeps ordering Smart Fades batches behind the same item there
        queue_data.fade_ordered_until = content.fade_ordered_until
        queue.is_dynamic = content.queue.is_dynamic
        queue.smart_shuffle_active = self.is_smart_shuffle_active(queue)
        queue_data.enqueued_media_items = list(content.enqueued_media_items)
        queue_data.credited_albums = set(content.credited_albums)
        queue_data.userid = content.userid
        # the items keep their ids, so the play-next picks stay picks on the queue
        queue_data.play_next_item_ids = set(content.play_next_item_ids)
        queue.resume_pos = position
        queue.elapsed_time = position
        queue.elapsed_time_last_updated = time.time()
        queue.ended = content.queue.ended
        queue.current_index = current_index

    async def _prepare_transfer_target(self, target_queue_id: str, auto_play: bool) -> None:
        """Refuse a target that can not take the transfer, and free it from its group."""
        target_player = self.mass.players.get_player(self.player_id_for(target_queue_id))
        if target_player is None:
            raise PlayerUnavailableError(
                f"Player {self.player_id_for(target_queue_id)} is not available"
            )
        # refuse targets that can never render audio (display/visualizer/lighting clients)
        # before anything is mutated, so a bad target does not destroy the source queue
        if target_player.type not in PLAYBACK_TARGET_TYPES:
            raise PlayerCommandFailed(
                f"Player {target_player.name} is not capable of playback",
                translation_key="player_cannot_play_audio",
                translation_owner=self.translation_owner,
                translation_args=[target_player.name],
            )
        if auto_play and target_player.offline_by_power_control:
            # switched off again, or the source started to play while the locks were awaited
            msg = f"Player {target_player.name} is switched off"
            raise PlayerUnavailableError(
                msg,
                translation_key="player_switched_off",
                translation_owner=self.mass.players.translation_owner,
                translation_args=[target_player.name],
            )
        if target_player.active_group or target_player.synced_to:
            # edge case: the user wants to move playback from the group as a whole, to a
            # single player in the group or it is grouped and the command targeted at the
            # single player. We need to dissolve the group/sync first, and wait for the state
            # to actually propagate before we hand the queue over to the target player.
            group_id = target_player.active_group or target_player.synced_to
            assert group_id is not None  # checked in if condition above
            # For an ad-hoc sync group (target is a sync member of a regular leader),
            # ungroup the target itself so only it is freed - ungrouping the leader would
            # transfer leadership to a remaining member and recurse back into this method.
            # For a virtual group player (active_group), release the group so its static
            # members are handled correctly.
            ungroup_target = (
                self.player_id_for(target_queue_id)
                if target_player.synced_to and not target_player.active_group
                else group_id
            )
            async with self.mass.players.wait_for_player_update(
                self.player_id_for(target_queue_id),
                attribute_name=("active_group" if target_player.active_group else "synced_to"),
                attribute_value=None,
                timeout=5,
            ):
                await self.mass.players.cmd_ungroup(ungroup_target)

    def _swap_queues(
        self, source_queue_id: str, target_queue_id: str, position: int | None
    ) -> None:
        """
        Give the player of the target queue the source queue, and the source's player the target's.

        The source queue keeps its content and play settings; the target queue is emptied and
        gets the play settings of the source queue. Each player keeps its queue settings and
        what mirrors the player (`FIELDS_OF_THE_PLAYER`). With a position, neither queue plays
        (a target player may still play another source) and the source queue is put at that
        position. Without one, the source queue plays on at the target player, which plays its
        music already: it keeps what describes its play and its play state, and the target queue
        goes idle. Clients are signalled only once both queues are complete.

        :param source_queue_id: The queue that holds the music.
        :param target_queue_id: The queue of the player the music moves to.
        :param position: Where the source queue is in its current item, in seconds; None when it
            plays on at the target player.
        """
        moved = self._queue_data[source_queue_id]
        emptied = self._queue_data[target_queue_id]
        source_player_id = self.player_id_for(source_queue_id)
        target_player_id = self.player_id_for(target_queue_id)
        # the play of a queue that plays on goes on at its new player; that of the others ends
        ending_play = (emptied,) if position is None else (moved, emptied)
        # what is still pending for either queue would play it on the other player, and the work
        # for the content the target queue drops would refill it on the source player
        for queue_data in ending_play:
            self._cancel_pending_playback(queue_data.queue.queue_id)
            if queue_data.session_id is not None:
                self._end_session(queue_data, queue_data.session_id)
        self._cancel_content_work(target_queue_id)
        self._bind_queue_id(source_player_id, target_queue_id)
        self._bind_queue_id(target_player_id, source_queue_id)
        # also for a player without a stored config, which would find its old queue by its
        # player id at its next registration
        self._store_queue_id_link(source_player_id, target_queue_id)
        self._store_queue_id_link(target_player_id, source_queue_id)
        self._exchange_queue_settings(source_queue_id, target_queue_id)
        exchange_fields_of_the_player(moved, emptied, play_state=position is not None)
        for queue_data in ending_play:
            reset_fields_of_a_move(queue_data)
        if position is None:
            emptied.queue.state = PlaybackState.IDLE
            source_player = self.mass.players.get_player(source_player_id)
            emptied.queue.active = source_player is not None and source_player.active_source in (
                target_queue_id,
                None,
            )
        else:
            moved.queue.resume_pos = position
            moved.queue.elapsed_time = position
            moved.queue.elapsed_time_last_updated = time.time()
        blank = PlayerQueueData(
            queue=PlayerQueue(
                queue_id=target_queue_id, active=False, display_name="", available=False, items=0
            )
        )
        self._put_content_state(target_queue_id, blank, None, 0)
        # the source player shows the play settings it showed before
        emptied.queue.repeat_mode = moved.queue.repeat_mode
        # the shuffle a dynamic source imposes goes with that source
        emptied.queue.shuffle_enabled = moved.queue.shuffle_enabled and not moved.queue.is_dynamic
        emptied.autoplay_override = moved.autoplay_override
        emptied.crossfade_override = moved.crossfade_override
        self._resolve_default_toggles(emptied)
        for queue_data in (moved, emptied):
            queue = queue_data.queue
            queue.crossfade_available = (
                self._refused_playback_protocol(queue.queue_id, _can_crossfade) is None
            )
            queue.smart_fades_active = self.mass.streams.is_smart_fades_active(queue)
            queue.smart_shuffle_active = self.is_smart_shuffle_active(queue)
            queue.last_locked_index = self._locked_index(queue.queue_id)
        if position is None and (target_player := self.mass.players.get_player(target_player_id)):
            # the target player plays the moved queue now, the way a play sets it
            target_player.set_active_mass_source(source_queue_id)
        # the first signals, now that both queues are complete
        self._clear(target_queue_id, skip_stop=True)
        self.signal_update(source_queue_id, items_changed=True)
        # a player remembers the queue it played for a while, also a former member of a group and
        # a player that plays a live source meanwhile: it forgets the two queues and shows its own
        # queue instead. The two players publish theirs at once
        for player in self.mass.players.iter_players(return_disabled=True):
            if position is None and player.player_id == target_player_id:
                continue
            player.forget_active_mass_source(source_queue_id, target_queue_id)
            if player.player_id in (source_player_id, target_player_id):
                player.update_state()

    def _exchange_queue_settings(self, first_queue_id: str, second_queue_id: str) -> None:
        """
        Exchange the stored settings of two queues whose players swap them.

        :param first_queue_id: One of the two queues.
        :param second_queue_id: The other queue.
        """
        stored = self.mass.config.get(CONF_PLAYER_QUEUES)
        queue_configs = stored if isinstance(stored, dict) else {}
        first, second = queue_configs.get(first_queue_id), queue_configs.get(second_queue_id)
        for queue_id, settings in ((first_queue_id, second), (second_queue_id, first)):
            if settings is None:
                self.mass.config.remove(f"{CONF_PLAYER_QUEUES}/{queue_id}")
            else:
                self.mass.config.set(
                    f"{CONF_PLAYER_QUEUES}/{queue_id}", {**settings, "queue_id": queue_id}
                )

    def _project_sources(self, queue_data: PlayerQueueData) -> None:
        """Project the queue's sources, followed by its used-up ones, onto the wire `sources`."""
        # keep every occurrence server-side (a source added more than once weights it up in the
        # managed pool), but expose only the distinct container sources on the wire for clients to
        # show. Individual items (tracks, live radio streams, podcast episodes, ...) are omitted; see
        # `_WIRE_SOURCE_MEDIA_TYPES`. Autoplay/pool refill reads the full `source_items`, not
        # this projected list, so it is unaffected.
        seen: set[str] = set()
        sources: list[ItemMapping] = []
        for item in queue_data.source_items + queue_data.retired_source_items:
            # a finite radio is a container too, unlike a live stream (dynamic stations
            # pass is_dynamic_source); its uri is also how the AI Radio DJ finds its show
            if (
                item.media_type not in _WIRE_SOURCE_MEDIA_TYPES
                and not is_dynamic_source(item)
                and not is_finite_radio(item)
            ):
                continue
            mapping = ItemMapping.from_item(item)
            if mapping.uri and mapping.uri in seen:
                continue
            if mapping.uri:
                seen.add(mapping.uri)
            sources.append(mapping)
        queue_data.queue.sources = sources

    def _drop_used_up_sources(self, queue_data: PlayerQueueData) -> None:
        """Drop the used-up sources that neither the current nor an upcoming item comes from."""
        queue = queue_data.queue
        # a queue that played to its end stays parked on its last item, but plays none anymore
        upcoming = [] if queue.ended else queue_data.items[queue.current_index or 0 :]
        played_from = {
            item.origin.container.uri for item in upcoming if item.origin and item.origin.container
        }
        retired = [item for item in queue_data.retired_source_items if item.uri in played_from]
        if len(retired) < len(queue_data.retired_source_items):
            queue_data.retired_source_items = retired
            self._project_sources(queue_data)

    def _load_queue_ids(self) -> None:
        """Load the stored links between players and their queues, and settle their settings."""
        stored = self.mass.config.get(CONF_PLAYER_QUEUE_IDS)
        if stored is None:
            # a tree that is null goes; without a tree, nothing is written
            self.mass.config.remove(CONF_PLAYER_QUEUE_IDS)
            return
        links = valid_queue_id_links(stored, self._stored_player_configs())
        if links != stored:
            if not isinstance(stored, dict):
                self.logger.warning("Dropping the stored queue ids, which are no mapping")
            else:
                for player_id, queue_id in stored.items():
                    if links.get(player_id) != queue_id:
                        # the player gets a new queue id at its next registration
                        self.logger.warning(
                            "Dropping the stored queue id %r of %s", queue_id, player_id
                        )
            self.mass.config.set(CONF_PLAYER_QUEUE_IDS, links)
        for player_id, queue_id in links.items():
            self._bind_queue_id(player_id, queue_id)
        for player_id, queue_id in links.items():
            try:
                self._adopt_queue_settings(player_id, queue_id)
            except Exception as err:  # noqa: BLE001 - one broken node must not cost the others
                self.logger.warning("Failed to move the queue settings of %s - %s", player_id, err)

    async def _adopt_stored_queue(self, player_id: str, queue_id: str) -> str:
        """
        Move the queue settings and the saved queue stored under a player's id to its queue's id.

        Only an older version, or a move that was cut off, stores them under the player id, so
        they replace what the queue id holds. Returns the key the saved queue of the player is
        stored under now: the player id while the link to the queue id is not on disk. A
        failure leaves the default settings or an empty queue for this run, never an error.

        :param player_id: The id of the player that registers.
        :param queue_id: The id of its queue, which differs from the player id.
        """
        async with self._adoption_locks.setdefault(player_id, asyncio.Lock()):
            try:
                self._adopt_queue_settings(player_id, queue_id)
            except Exception as err:  # noqa: BLE001 - broken settings must not block the player
                self.logger.warning("Failed to move the queue settings of %s - %s", player_id, err)
            if not await self._save_queue_id_link(queue_id):
                return player_id
            if self._queue_id_by_player.get(player_id) != queue_id:
                # the player was removed or merged away while the link was saved
                return queue_id
            try:
                await self._adopt_saved_queue(player_id, queue_id)
            except Exception as err:  # noqa: BLE001 - a broken saved queue must not block the player
                self.logger.warning("Failed to move the saved queue of %s - %s", player_id, err)
        return queue_id

    async def _finish_adoption(self, queue_id: str) -> bool:
        """
        Save the link to a new queue id and move the saved queue of its player there.

        Returns whether the link is on disk, so the queue can be saved under its id.

        :param queue_id: The id of the queue, whose link was not on disk.
        """
        player_id = self.player_id_for(queue_id)
        async with self._adoption_locks.setdefault(player_id, asyncio.Lock()):
            if not await self._save_queue_id_link(queue_id):
                return False
            try:
                # what the player id holds is in the queue now, which is saved over it next
                await self._adopt_saved_queue(player_id, queue_id)
            except Exception as err:  # noqa: BLE001 - a broken saved queue must not stop the save
                self.logger.warning("Failed to move the saved queue of %s - %s", player_id, err)
        return True

    async def _save_queue_id_link(self, queue_id: str) -> bool:
        """
        Return whether the link to a queue id is on disk, saving the settings when it is not yet.

        :param queue_id: The id of the queue.
        """
        if queue_id not in self._unsaved_queue_ids:
            return True
        try:
            await self.mass.config.async_save()
        except Exception as err:  # noqa: BLE001 - the queue works on in memory and is saved later
            self.logger.warning(
                "Failed to store the queue id of %s, its queue is saved once that works - %s",
                self.player_id_for(queue_id),
                err,
            )
            return False
        self._unsaved_queue_ids.discard(queue_id)
        return True

    def _adopt_queue_settings(self, player_id: str, queue_id: str) -> None:
        """
        Move the queue settings stored under a player's id to its queue's id, in their place.

        Settings that can not be read, under either id, are dropped.

        :param player_id: The id of the player.
        :param queue_id: The id of its queue, which differs from the player id.
        """
        queue_configs = self.mass.config.get(CONF_PLAYER_QUEUES)
        if not isinstance(queue_configs, dict):
            return
        if player_id in queue_configs:
            stored = queue_configs[player_id]
            if _are_queue_settings(stored):
                self.mass.config.set(
                    f"{CONF_PLAYER_QUEUES}/{queue_id}", {**stored, "queue_id": queue_id}
                )
            else:
                self.logger.warning(
                    "Dropping the queue settings of %s, which can not be read", player_id
                )
            self.mass.config.remove(f"{CONF_PLAYER_QUEUES}/{player_id}")
        if queue_id in queue_configs and not _are_queue_settings(queue_configs[queue_id]):
            self.logger.warning(
                "Dropping the queue settings of %s, which can not be read", queue_id
            )
            self.mass.config.remove(f"{CONF_PLAYER_QUEUES}/{queue_id}")

    async def _adopt_saved_queue(self, player_id: str, queue_id: str) -> None:
        """
        Move the saved queue stored under a player's id to its queue's id, in its place.

        Without a state under the player id nothing moves. A saved queue without items does not
        replace one with items under the queue id, and goes: an older version that did not see
        the queue under its id saved it empty. A queue the user cleared on an older version
        comes back that way too.

        :param player_id: The id of the player.
        :param queue_id: The id of its queue, whose link is on disk.
        """
        cache, domain = self.mass.cache, self.domain
        state, items = CACHE_CATEGORY_PLAYER_QUEUE_STATE, CACHE_CATEGORY_PLAYER_QUEUE_ITEMS
        if await cache.get_expiration(key=player_id, provider=domain, category=state) is None:
            return
        if not await cache.has_data(
            key=player_id, provider=domain, category=items
        ) and await cache.has_data(key=queue_id, provider=domain, category=items):
            # the state last: a state left alone is dropped again at the next start
            for category in (items, state):
                await cache.delete(key=player_id, category=category, provider=domain)
            return
        await cache.move_entries(player_id, queue_id, provider=domain, categories=(state, items))

    def _new_queue_id(self) -> str:
        """Return a new queue id, which no stored player and no live or retired link has."""
        taken = (
            self._stored_player_configs(),
            self._queue_id_by_player,
            self._player_by_queue_id,
            self._retired_queue_id_by_player,
            self._retired_player_by_queue_id,
        )
        queue_id = ""
        while not queue_id or any(queue_id in ids for ids in taken):
            queue_id = f"{QUEUE_ID_PREFIX}{secrets.token_hex(8)}"
        return queue_id

    def _is_free_queue_id(self, queue_id: str, player_id: str) -> bool:
        """
        Return whether no other player has, or had, a queue id.

        :param queue_id: The queue id.
        :param player_id: The id of the player that would get it.
        """
        return (
            self._player_by_queue_id.get(queue_id, player_id) == player_id
            and self._retired_player_by_queue_id.get(queue_id, player_id) == player_id
            and queue_id not in self._stored_player_configs()
        )

    def _stored_player_configs(self) -> dict[str, Any]:
        """Return the stored configs of the players, by player id."""
        stored = self.mass.config.get(CONF_PLAYERS)
        return stored if isinstance(stored, dict) else {}

    def _store_queue_id_link(self, player_id: str, queue_id: str) -> None:
        """
        Put the link of a player to the id of its queue in the settings, for their next save.

        :param player_id: The id of the player.
        :param queue_id: The id of its queue.
        """
        links = self.mass.config.get(CONF_PLAYER_QUEUE_IDS)
        # the tree is written whole: a player id is no path in the settings
        self.mass.config.set(
            CONF_PLAYER_QUEUE_IDS,
            {**(links if isinstance(links, dict) else {}), player_id: queue_id},
        )

    def _drop_queue_id_link(self, player_id: str) -> None:
        """
        Take the link of a player to the id of its queue out of the settings, if it is there.

        :param player_id: The id of the player.
        """
        links = self.mass.config.get(CONF_PLAYER_QUEUE_IDS)
        if not isinstance(links, dict) or player_id not in links:
            return
        if remaining := {key: value for key, value in links.items() if key != player_id}:
            self.mass.config.set(CONF_PLAYER_QUEUE_IDS, remaining)
        else:
            self.mass.config.remove(CONF_PLAYER_QUEUE_IDS)

    def _bind_queue_id(self, player_id: str, queue_id: str) -> None:
        """
        Link a player to the id its queue has from now on, in memory.

        :param player_id: The id of the player.
        :param queue_id: The id of its queue.
        """
        self._queue_id_by_player[player_id] = queue_id
        self._player_by_queue_id[queue_id] = player_id

    def _retire_queue_id(self, player_id: str) -> None:
        """
        Drop the stored link of a player to its queue, which stays known until the server stops.

        :param player_id: The id of the player.
        """
        if (queue_id := self._queue_id_by_player.pop(player_id, None)) is None:
            return
        self._player_by_queue_id.pop(queue_id, None)
        self._retired_queue_id_by_player[player_id] = queue_id
        self._retired_player_by_queue_id[queue_id] = player_id
        self._unsaved_queue_ids.discard(queue_id)
        self._drop_queue_id_link(player_id)


def _are_queue_settings(stored: Any) -> bool:
    """
    Return whether stored settings of a queue can be read.

    :param stored: The stored settings of a queue.
    """
    return isinstance(stored, dict) and isinstance(stored.get("values", {}), dict)
