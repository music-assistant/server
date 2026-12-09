"""
MusicAssistant Player Queues Controller.

The controller class of the player queues package; the package docstring describes how the
queues relate to the players.
"""

from __future__ import annotations

import asyncio
import functools
import random
import time
from contextlib import AsyncExitStack, ExitStack, contextmanager, suppress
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
    SleepTimerMode,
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
    CONF_PLAY_MEDIA_OVERRIDES_GROUP,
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
    FLOW_PLAYOUT_IDLE_TIMEOUT,
    LOST_FLOW_RESTART_LIMIT,
    LOST_FLOW_RESTART_WINDOW,
    NEXT_ITEM_REPLACE_MARGIN,
    PAUSE_TIMEOUT_RANGE,
    PLAYBACK_START_TIMEOUT,
    PLAYED_OUT_MARGIN,
    QUEUE_CACHE_EXPIRATION,
    QUEUE_CACHE_SAVE_DELAY,
    QUEUE_SHUTDOWN_STOP_TIMEOUT,
    SKIP_END_MARGIN,
    SOURCE_FAILURE_LIMIT,
)
from music_assistant.controllers.player_queues.helpers import (
    committed_index,
    get_current_playback_speed,
    get_sleep_timer_stop_position,
    handle_play_action,
    is_dynamic_source,
    is_finite_radio,
    play_request_deadline,
)
from music_assistant.controllers.player_queues.managed_pool import ManagedPool
from music_assistant.controllers.player_queues.media_resolver import MediaResolver
from music_assistant.controllers.player_queues.playback_tracker import PlaybackTrackerMixin
from music_assistant.controllers.player_queues.queue_loader import QueueLoaderMixin
from music_assistant.controllers.player_queues.smart_shuffle import SmartShuffle
from music_assistant.controllers.player_queues.state import (
    PlayerQueueData,
    QueueSnapshot,
    SleepTimerTarget,
)
from music_assistant.controllers.player_queues.stream_feeder import StreamFeederMixin
from music_assistant.controllers.players.constants import SwitchedOffAction
from music_assistant.controllers.streams.errors import RadioStreamRefusedError
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    has_player_access,
)
from music_assistant.helpers.api import api_command
from music_assistant.helpers.config_entries import PLAYBACK_TARGET_TYPES
from music_assistant.helpers.uri import parse_uri
from music_assistant.models.music_provider import MusicProvider, ProviderStreamLimitError
from music_assistant.models.player import Player, PlayerMedia

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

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
    from music_assistant.controllers.streams.audio_buffer import AudioBuffer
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


class PlayerQueuesController(QueueLoaderMixin, PlaybackTrackerMixin, StreamFeederMixin):
    """
    Controller holding all logic to enqueue music for players.

    It is composed of one mixin per concern, over the shared base in base.py:
    - queue_loader.py: applying play requests to the queue and refilling it
    - playback_tracker.py: following what the player plays, up to the end of the queue
    - stream_feeder.py: handing the next item to the player and preparing its audio
    The class itself keeps the per-queue records, the stateful helper services, the commands, and
    the callbacks of the streams controller (a queue's audio and stream slots, the end or loss of
    its stream).
    """

    # removes the listener for saved player configs, set while the controller runs
    _unsub_player_config_updated: Callable[[], None] | None = None

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize core controller."""
        super().__init__(mass)
        # server-side per-queue records, keyed by queue_id; each bundles the wire PlayerQueue with
        # its items, dynamic-source items and runtime-only state (see PlayerQueueData)
        self._queue_data: dict[str, PlayerQueueData] = {}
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
        similar tracks. The crossfade_mode select's options and default depend on whether smart
        fades are available: the smart option is disabled (shown but not selectable) and the
        default falls back to standard crossfade when smart fades can't be used on this server.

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
        self._check_player_permission(player_id)
        return self.get_active_queue(player_id)

    def all(self) -> tuple[PlayerQueue, ...]:
        """Return all registered PlayerQueues."""
        return tuple(queue_data.queue for queue_data in self._queue_data.values())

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
        return self._queue_data.get(self.mass.players.resolve_player_id(queue_id))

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
        player = self.mass.players.get_player(queue_id)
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

        A dynamic queue is always an orchestrated smart mix (the managed pool), so it always counts
        as active; otherwise smart shuffle is active when shuffle is on and the per-queue
        smart-shuffle setting is enabled.

        :param queue: The queue to evaluate.
        """
        if queue.is_dynamic:
            return True
        return queue.shuffle_enabled and self._smart_shuffle.is_enabled(queue.queue_id)

    @api_command(
        "player_queues/autoplay",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    def set_autoplay(self, queue_id: str, autoplay_enabled: bool) -> None:
        """
        Configure Autoplay setting on the queue.

        Autoplay can not be enabled while repeat is on.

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

        The audio overlay mixes a looping sound effect (e.g. rain or white noise)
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

    def set_sleep_timer_target(self, queue_id: str, mode: SleepTimerMode) -> float | None:
        """
        Stop the queue at the end of the item or chapter it plays now.

        Returns the estimated unix (utc) timestamp of the stop, None while paused.

        :param queue_id: The queue to stop.
        :param mode: END_OF_ITEM or END_OF_CHAPTER.
        """
        queue = self.get(queue_id)
        if (
            queue is None
            or not queue.active
            or queue.ended
            or queue.current_item is None
            or queue.state not in (PlaybackState.PLAYING, PlaybackState.PAUSED)
        ):
            msg = f"Sleep timer mode {mode} needs an item playing from the player's queue"
            raise InvalidDataError(msg)
        stop_position = get_sleep_timer_stop_position(
            mode, queue.current_item, self._item_position(queue)
        )
        if stop_position is None:
            msg = f"Sleep timer mode {mode} needs an item with a known duration"
            raise InvalidDataError(msg)
        self._queue_data[queue_id].sleep_timer_target = SleepTimerTarget(
            mode, queue.current_item.queue_item_id, stop_position
        )
        self.release_unneeded_audio(queue_id)
        return self._update_player_sleep_timer(queue)

    def drop_sleep_timer_target(self, queue_id: str) -> None:
        """
        Forget the point a sleep timer stops the queue at, so it advances on its own again.

        :param queue_id: The queue whose sleep timer target to drop.
        """
        if self._forget_sleep_timer_target(queue_id):
            self.update_next_item_on_player(queue_id)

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
        current_speed = float(queue_item.extra_attributes.get("playback_speed") or 1.0)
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
        :raises InvalidDataError: When the sort key is unknown, an album or playlist does
            not offer the sort field, or a start position does not fit a single audiobook,
            podcast or episode, or comes with a chapter of an audiobook.
        """
        self._check_player_permission(queue_id)
        if not self.get(queue_id):
            raise PlayerUnavailableError(f"Queue {queue_id} is not available")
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
            await self.mass.players.select_source(queue_id, source_uri)
            return
        queue_id, option = await self._get_play_media_target(queue_id, media, option, radio_mode)
        # a queue that does not play shows the play from the start of the power on
        with ExitStack() as showing:
            if (
                option not in (QueueOption.ADD, QueueOption.NEXT, QueueOption.REPLACE_NEXT)
                and (player := self.mass.players.get_player(queue_id)) is not None
            ):
                # media that starts to play takes the place of a step (next, previous) that has
                # not played yet
                self._drop_pending_step(queue_id)
                # powered on before the play action takes its locks, and so are the switched-off
                # members of a group; media that is only enqueued leaves the player switched off
                if (
                    player.offline_by_power_control
                    or (
                        player.type == PlayerType.GROUP
                        and self.mass.players._members_to_power_on(player)
                    )
                ) and not await self._only_enqueues_by_default(media, option, radio_mode):
                    showing.enter_context(self._show_play_action(queue_id))
                    if player.offline_by_power_control:
                        await self.mass.players._power_on_switched_off_player(queue_id)
                    else:
                        await self.mass.players._power_on_members(player)
            # Lock is acquired by the @handle_play_action decorator on the internal handler
            await self._handle_play_media(
                queue_id,
                media,
                option,
                radio_mode,
                start_item,
                sort_field,
                sort_direction,
                shuffle,
                start_position,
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
        # move the item in the list
        queue_items.insert(new_index, queue_items.pop(item_index))
        self.update_items(queue_id, queue_items)

    @api_command(
        "player_queues/move_item_end",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    def move_item_end(self, queue_id: str, queue_item_id: str) -> None:
        """
        Move queue item to the end of the queue.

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

        queue_items = self._queue_data[queue_id].items
        if item_index == (len(queue_items) - 1):
            return
        queue_items = queue_items.copy()

        new_index = len(self._queue_data[queue_id].items) - 1

        # move the item in the list
        queue_items.insert(new_index, queue_items.pop(item_index))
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
        uris = self._playlist_uris(queue_id)
        return await self.mass.music.playlists.add_playlist_tracks(db_playlist_id, uris)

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
        uris = self._playlist_uris(queue_id)
        playlist = await self.mass.music.playlists.create_playlist(name)
        return await self.mass.music.playlists.add_playlist_tracks(playlist.item_id, uris)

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
        self._check_player_permission(queue_id)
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
            raise PlayerUnavailableError(f"Queue {queue_id} is not available")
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
        # cancel any pending play_index calls for this queue to prevent conflicts
        self.mass.cancel_timer(f"queue_play_index_{queue_id}")
        self._set_transitioning(queue_id, False)
        if not (queue := self.get(queue_id)):
            return
        queue_active = queue.active
        pauses_playback = queue.active and queue.state == PlaybackState.PLAYING
        if pauses_playback:
            queue.resume_pos = int(self._item_position(queue))
            self._queue_data[queue_id].halted_by_command = True
        if (
            player := self.mass.players.get_player(queue_id)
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
            await self.mass.players._handle_cmd_pause(queue_id)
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
            and (queue_player := self.mass.players.get_player(queue_id))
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
    @handle_play_action
    async def next(self, queue_id: str) -> None:
        """
        Handle NEXT TRACK command for given queue.

        :param queue_id: queue_id of the queue to handle the command.
        """
        self._check_player_permission(queue_id)
        if (queue := self.get(queue_id)) is None or not queue.active:
            raise InvalidCommand(
                f"Queue {queue_id} is not active",
                translation_key="queue_not_active",
                translation_owner=self.translation_owner,
                translation_args=[queue.display_name if queue else queue_id],
            )
        starts_player = queue.state != PlaybackState.PLAYING
        self._set_transitioning(queue_id, True)
        idx = self._queue_data[queue_id].queue.current_index
        if idx is None:
            self.logger.warning("Queue %s has no current index", queue.display_name)
            self._set_transitioning(queue_id, False)
            return
        next_index = self._get_next_index(queue_id, idx, True)
        if next_index is None:
            self._set_transitioning(queue_id, False)
            return

        # immediately update current item so UI shows the new track right away
        queue.current_index = next_index
        queue.current_item = self.get_item(queue_id, next_index)
        queue.elapsed_time = 0
        queue.elapsed_time_last_updated = time.time()
        self.signal_update(queue_id)
        if queue_player := self.mass.players.get_player(queue_id, True):
            queue_player.update_state()

        # debounce rapid next button presses using call_later
        self.mass.call_later(
            1,
            self._move_to_index,
            queue_id,
            next_index,
            starts_player,
            task_id=f"queue_play_index_{queue_id}",
        )

    @api_command(
        "player_queues/previous",
        required_scope=Scope.QUEUES_CONTROL,
        allow_impersonation=True,
    )
    @handle_play_action
    async def previous(self, queue_id: str) -> None:
        """
        Handle PREVIOUS TRACK command for given queue.

        :param queue_id: queue_id of the queue to handle the command.
        """
        self._check_player_permission(queue_id)
        if (queue := self.get(queue_id)) is None or not queue.active:
            raise InvalidCommand(
                f"Queue {queue_id} is not active",
                translation_key="queue_not_active",
                translation_owner=self.translation_owner,
                translation_args=[queue.display_name if queue else queue_id],
            )
        starts_player = queue.state != PlaybackState.PLAYING
        self._set_transitioning(queue_id, True)
        current_index = self._queue_data[queue_id].queue.current_index
        if current_index is None:
            self._set_transitioning(queue_id, False)
            return
        prev_index = int(current_index)
        # restart current track if elapsed > 5s, otherwise go to previous
        if queue.corrected_elapsed_time < 5:
            prev_index = max(current_index - 1, 0)

        # immediately update current item so UI shows the new track right away
        queue.current_index = prev_index
        queue.current_item = self.get_item(queue_id, prev_index)
        queue.elapsed_time = 0
        queue.elapsed_time_last_updated = time.time()
        self.signal_update(queue_id)
        if queue_player := self.mass.players.get_player(queue_id, True):
            queue_player.update_state()

        # debounce rapid previous button presses using call_later
        self.mass.call_later(
            1,
            self._move_to_index,
            queue_id,
            prev_index,
            starts_player,
            task_id=f"queue_play_index_{queue_id}",
        )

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
        if (queue := self.get(queue_id)) is None or not queue.active:
            raise InvalidCommand(
                f"Queue {queue_id} is not active",
                translation_key="queue_not_active",
                translation_owner=self.translation_owner,
                translation_args=[queue.display_name if queue else queue_id],
            )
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
        if (queue := self.get(queue_id)) is None or not queue.active:
            raise InvalidCommand(
                f"Queue {queue_id} is not active",
                translation_key="queue_not_active",
                translation_owner=self.translation_owner,
                translation_args=[queue.display_name if queue else queue_id],
            )
        queue_player = self.mass.players.get_player(queue_id, True)
        if queue_player is None:
            raise PlayerUnavailableError(f"Player {queue_id} is not available")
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
        queue_player = self.mass.players.get_player(queue_id)
        # Queue can still look PLAYING during announce.
        # Don't trust the wall clock — use the parked resume_pos instead.
        announcement_in_progress = bool(
            queue_player and queue_player.extra_data.get(ATTR_ANNOUNCEMENT_IN_PROGRESS)
        )
        if queue.state == PlaybackState.PLAYING and not announcement_in_progress:
            # resume requested while already playing,
            # use current position as resume position
            resume_pos = queue.corrected_elapsed_time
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
                raise PlayerUnavailableError(f"Player {queue_id} is not available")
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
    @handle_play_action(switched_off=SwitchedOffAction.POWER_ON)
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
        self._check_player_permission(queue_id)
        await self._play_index(queue_id, index, seek_position or None, fade_in)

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
        Transfer queue to another queue.

        The target takes over the items, position and play settings of the source, which is
        stopped and cleared.

        :param source_queue_id: queue_id of the queue to take the items from.
        :param target_queue_id: queue_id of the queue to move them to.
        :param auto_play: Start playback on the target; omit to play only when the source
            was playing.
        """
        source_queue_id = self._resolve_queue_id(source_queue_id)
        target_queue_id = self._resolve_queue_id(target_queue_id)
        self._check_player_permission(source_queue_id)
        self._check_player_permission(target_queue_id)
        # a switched-off target the transfer plays on is powered on before the locks are taken,
        # as a play action does: waiting for its device outlasts the wait for a player's lock.
        # The same goes for the switched-off members of a group it plays on
        plays_on_target = auto_play
        if plays_on_target is None:
            source = self.get(source_queue_id)
            plays_on_target = source is not None and source.state == PlaybackState.PLAYING
        # the target gets the items of the source, which take the place of a step (next,
        # previous) on it that has not played yet
        self._drop_pending_step(target_queue_id)
        target_player = self.mass.players.get_player(target_queue_id)
        # a target that does not play shows the transfer from the start of the power on
        async with AsyncExitStack() as stack:
            if plays_on_target and target_player is not None:
                if target_player.type == PlayerType.GROUP:
                    if self.mass.players._members_to_power_on(target_player):
                        stack.enter_context(self._show_play_action(target_queue_id))
                    await self.mass.players._power_on_members(target_player)
                elif (
                    target_player.offline_by_power_control
                    and target_player.type in PLAYBACK_TARGET_TYPES
                ):
                    stack.enter_context(self._show_play_action(target_queue_id))
                    await self.mass.players._power_on_switched_off_player(target_queue_id)
            # both queues change here, and a play action on either runs under its player's lock:
            # hold both players until the target plays, so neither runs in the middle of the other
            await stack.enter_async_context(
                self.mass.players.get_playback_locks(source_queue_id, target_queue_id)
            )
            if not (source_queue := self.get(source_queue_id)):
                raise PlayerUnavailableError(f"Queue {source_queue_id} is not available")
            if not (target_queue := self.get(target_queue_id)):
                raise PlayerUnavailableError(f"Queue {target_queue_id} is not available")
            if auto_play is None:
                auto_play = source_queue.state == PlaybackState.PLAYING

            target_player = self.mass.players.get_player(target_queue_id)
            if target_player is None:
                raise PlayerUnavailableError(f"Player {target_queue_id} is not available")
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
                    target_queue_id
                    if target_player.synced_to and not target_player.active_group
                    else group_id
                )
                async with self.mass.players.wait_for_player_update(
                    target_queue_id,
                    attribute_name=("active_group" if target_player.active_group else "synced_to"),
                    attribute_value=None,
                    timeout=5,
                ):
                    await self.mass.players.cmd_ungroup(ungroup_target)

            # capture source state before stopping (stop resets these)
            source_items = self._queue_data[source_queue_id].items
            if source_queue.state == PlaybackState.PLAYING:
                # use the live playback clock while actively playing
                source_resume_pos = int(source_queue.corrected_elapsed_time)
            elif source_queue.ended:
                # a queue that played to its end starts over, so it has no position to carry
                source_resume_pos = 0
            else:
                # when not playing the live clock is stale, so use the stored resume position
                source_resume_pos = int(
                    source_queue.resume_pos or self._last_played_position(source_queue)
                )
            source_current_index = source_queue.current_index
            source_current_item = source_queue.current_item

            # stop the source player synchronously to prevent the async stop from
            # clear() racing with the target's sync group formation/protocol switching
            if source_queue.state != PlaybackState.IDLE:
                await self.stop(source_queue_id)

            target_queue.repeat_mode = source_queue.repeat_mode
            target_queue.shuffle_enabled = source_queue.shuffle_enabled
            # so playback keeps ordering Smart Fades batches behind the same item there
            self._queue_data[target_queue_id].fade_ordered_until = self._queue_data[
                source_queue_id
            ].fade_ordered_until
            # carry over the pinned overrides (or follow-global state) and re-resolve the target
            self._queue_data[target_queue_id].crossfade_override = self._queue_data[
                source_queue_id
            ].crossfade_override
            self._queue_data[target_queue_id].autoplay_override = self._queue_data[
                source_queue_id
            ].autoplay_override
            self._resolve_default_toggles(self._queue_data[target_queue_id])
            # refresh the derived smart-fades indicator for the target's own config/availability
            target_queue.smart_fades_active = self.mass.streams.is_smart_fades_active(target_queue)
            self._queue_data[target_queue_id].source_items = list(
                self._queue_data[source_queue_id].source_items
            )
            target_queue.sources = list(source_queue.sources)
            target_queue.is_dynamic = source_queue.is_dynamic
            target_queue.smart_shuffle_active = self.is_smart_shuffle_active(target_queue)
            self._queue_data[target_queue_id].enqueued_media_items = list(
                self._queue_data[source_queue_id].enqueued_media_items
            )
            self._queue_data[target_queue_id].credited_albums = set(
                self._queue_data[source_queue_id].credited_albums
            )
            self._queue_data[target_queue_id].userid = self._queue_data[source_queue_id].userid
            # the items move with their ids, so the play-next picks stay picks on the target
            self._queue_data[target_queue_id].play_next_item_ids = set(
                self._queue_data[source_queue_id].play_next_item_ids
            )
            target_queue.resume_pos = source_resume_pos
            target_queue.elapsed_time = source_resume_pos
            target_queue.elapsed_time_last_updated = time.time()
            target_queue.ended = source_queue.ended
            target_queue.current_index = source_current_index
            if source_current_item:
                target_queue.current_item = source_current_item
                target_queue.current_item.queue_id = target_queue_id
            self._clear(source_queue_id, skip_stop=True)

            for item in source_items:
                item.queue_id = target_queue_id
            self.update_items(target_queue_id, source_items)
            start: Callable[[], Awaitable[None]] | None = None
            if (
                auto_play
                and not target_queue.ended
                and (current_item := source_current_item)
                and self.index_by_id(target_queue_id, current_item.queue_item_id) is not None
            ):
                # the target's player can still report the media it played before, which resume()
                # would read as this item's position: start the item where the source was instead
                position = 0 if current_item.media_type == MediaType.RADIO else source_resume_pos
                start = functools.partial(
                    self.play_index, target_queue_id, current_item.queue_item_id, position
                )
            elif auto_play:
                start = functools.partial(self.resume, target_queue_id)
            if start is not None and self.mass.players.holds_playback_owner_lock(target_queue_id):
                await start()
                start = None
        if start is not None:
            # the target got another owner while it was held (it joined a group): its start takes
            # that owner's lock first, so it runs as a play action of its own once both players
            # are let go of
            await start()

    # Interaction with the players controller

    async def on_player_register(self, player: Player) -> None:
        """Register PlayerQueue for given player/queue id."""
        queue_id = player.player_id
        queue_data: PlayerQueueData | None = None
        # try to restore previous state
        try:
            if prev_state := await self.mass.cache.get(
                key=queue_id,
                provider=self.domain,
                category=CACHE_CATEGORY_PLAYER_QUEUE_STATE,
            ):
                prev_items = await self.mass.cache.get(
                    key=queue_id,
                    provider=self.domain,
                    category=CACHE_CATEGORY_PLAYER_QUEUE_ITEMS,
                    default=[],
                )
                queue_data = PlayerQueueData.from_cache(prev_state, prev_items)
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
        if self.mass.players.get_player(queue_id) is not player:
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
        queue_id = player.player_id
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
        player = self.mass.players.get_player(queue_id)
        if player is not None and not (
            held and played_again and player.playback_state == PlaybackState.PLAYING
        ):
            self.on_player_update(player, {})
        if held:
            self.signal_update(queue_id)

    def on_player_elapsed_time_corrected(self, player: Player) -> None:
        """Correct the queue's timing base if the player's real elapsed_time diverged."""
        queue_id = player.player_id
        if (queue := self.get(queue_id)) is None:
            return
        if player.extra_data.get(ATTR_ANNOUNCEMENT_IN_PROGRESS):
            # an announcement's position is not the music's; keep the music's resume state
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
        now = time.time()
        # queue.elapsed_time is stored in media-time so it can be displayed and
        # used as a resume position directly. The player reports stream-time
        # (post-atempo), so we scale by the current item's playback_speed.
        speed = get_current_playback_speed(queue)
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
                speed = get_current_playback_speed(queue)
        else:
            elapsed_time = player_elapsed * speed
            if queue.current_item and queue.current_item.streamdetails:
                if seek_pos := queue.current_item.streamdetails.seek_position:
                    elapsed_time += seek_pos
        queue.elapsed_time = elapsed_time
        queue.elapsed_time_last_updated = now
        queue.playback_speed = speed
        # In flow mode the position was mapped to its item above; a normal player can
        # report the next track's position before the queue moved to that track.
        position_in_current_item = queue.current_item is not None and (
            queue.flow_mode
            or self._parse_player_current_item_id(queue_id, player)
            == queue.current_item.queue_item_id
        )
        if position_in_current_item and self._position_is_reliable(player):
            # The corrected position is where the item really is, also when it is behind
            # positions saved from the clock estimate; resuming from those would skip
            # unheard audio. An unreliable paused position changes nothing here.
            prev_state = self._queue_data[queue_id].prev_state
            if (
                prev_state
                and queue.current_item
                and prev_state["current_item_id"] == queue.current_item.queue_item_id
            ):
                prev_state["last_playing_elapsed_time"] = int(elapsed_time)
            if queue.resume_pos:
                queue.resume_pos = int(elapsed_time)
        self.mass.signal_event(
            EventType.QUEUE_TIME_UPDATED,
            object_id=queue_id,
            data=queue.elapsed_time,
        )

    def on_player_detached(self, player_id: str) -> None:
        """
        Call when the protocol that rendered the audio of a player is detached from it.

        The queue stays, with its items and the position to resume from: only its audio
        and the work that was pending for it are released.

        :param player_id: The player whose playback path is gone.
        """
        self.mass.streams.audio_processing.clear(player_id)
        self._cancel_pending_playback(player_id)
        if (queue_data := self._queue_data.get(player_id)) is not None:
            self._release_queue_audio(player_id, queue_data)

    def on_player_remove(self, player_id: str, permanent: bool) -> None:
        """
        Call when a player is removed from the registry.

        :param player_id: The player whose queue is removed.
        :param permanent: Also delete the queue's persisted state and items.
        """
        self.mass.streams.audio_processing.clear(player_id)
        self._cancel_pending_playback(player_id)
        # cancel a pending debounced cache write AND an already-started one, so neither can
        # recreate a deleted entry after the player is gone (the timer becomes a task once it fires)
        self.mass.cancel_timer(f"save_queue_cache_{player_id}")
        self.mass.cancel_task(f"save_queue_cache_{player_id}")
        if permanent:
            self.purge_saved_queue(player_id)
        if (queue_data := self._queue_data.pop(player_id, None)) is not None:
            # no queue removal event exists, so clients get the gone queue as idle
            queue_data.queue.state = PlaybackState.IDLE
            self.mass.signal_event(
                EventType.QUEUE_UPDATED, object_id=player_id, data=queue_data.queue
            )
            # released here: _cleanup_queue_audio_data looks the queue up, and it is gone now
            self._release_queue_audio(player_id, queue_data)
        self._managed_pool.forget(player_id)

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
            if idx >= 10:
                # we only allow 10 retries to prevent infinite loops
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
            and self.mass.players.replaces_enqueued_media(queue_id)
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
                player := self.mass.players.get_player(queue_id)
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
        :param keep_remaining: Keep the queue's items from the insert index onwards, in their
            order, behind the new items.
        :param keep_played: Keep the queue's items before the insert index.
        :param shuffle: Shuffle the new items; the kept items are not reordered.
        :param pin_first: Keep the first new item at the insert index instead of letting the
            shuffle move it; only meaningful together with shuffle.
        """
        prev_items = self._queue_data[queue_id].items[:insert_at_index] if keep_played else []
        remaining_items = (
            self._queue_data[queue_id].items[insert_at_index:] if keep_remaining else []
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
        playback), shuffle, the dynamic sources, the autoplay seeds, the credited albums and the
        user the queue plays for. The queue's settings are not part of it.

        :param queue_id: The queue to copy.
        """
        queue_data = self._queue_data[queue_id]
        queue = queue_data.queue
        saved = PlayerQueueData.from_cache(queue_data.to_cache(), queue_data.items_to_cache())
        if queue.state == PlaybackState.PLAYING:
            # use the live playback clock while actively playing
            saved.queue.resume_pos = int(self._item_position(queue))
        elif queue.ended:
            # a queue that played to its end starts over, so it has no position to keep
            saved.queue.resume_pos = 0
        else:
            # when not playing the live clock is stale, so use the stored resume position
            saved.queue.resume_pos = int(queue.resume_pos or self._last_played_position(queue))
        saved.fade_ordered_until = queue_data.fade_ordered_until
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
        for task_id in (
            f"prepare_next_audio_buffer_{queue_id}",
            f"settle_or_resume_{queue_id}",
            f"fill_autoplay_tracks_{queue_id}",
            f"fill_dynamic_tracks_{queue_id}",
        ):
            self.mass.cancel_timer(task_id)
            self.mass.cancel_task(task_id)
        self._clear(queue_id, skip_stop=True)
        saved = snapshot.data
        queue.shuffle_enabled = saved.queue.shuffle_enabled
        self.store_sources(queue, list(saved.source_items))
        queue.is_dynamic = saved.queue.is_dynamic
        queue_data.enqueued_media_items = list(saved.enqueued_media_items)
        queue_data.credited_albums = set(saved.credited_albums)
        queue_data.userid = saved.userid
        queue_data.fade_ordered_until = saved.fade_ordered_until
        # the tracker's last state and flow stream describe the replaced content: left in place,
        # a late report of the stopped player is read against the restored items
        queue_data.prev_state = None
        queue_data.flow_mode_stream_log = []
        queue.flow_mode = False
        queue.ended = saved.queue.ended
        queue.current_index = saved.queue.current_index
        queue.resume_pos = saved.queue.resume_pos
        queue.elapsed_time = saved.queue.resume_pos
        queue.elapsed_time_last_updated = time.time()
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
        if items_changed:
            queue_data.items_cache_dirty = True
            self.mass.signal_event(EventType.QUEUE_ITEMS_UPDATED, object_id=queue_id, data=queue)
        self.mass.streams.audio_processing.prune(queue_id)
        # always send the base event
        self.mass.signal_event(EventType.QUEUE_UPDATED, object_id=queue_id, data=queue)
        # also signal update to the player itself so it can update its current_media
        self.mass.players.trigger_player_update(queue_id)
        # persist the (settings-bearing) queue state, debounced so a burst of updates or the
        # per-track updates during playback collapse into a single cache write
        self._schedule_queue_save(queue_id)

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
        media = PlayerMedia(
            uri=queue_item.uri,
            media_type=queue_item.media_type,
            title=queue_item.name,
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
        if media_item := queue_item.media_item:
            media.title = media_item.name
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
        for skip in range(5):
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

        :param queue: The queue whose sources are being set.
        :param items: The full source media items; an empty list clears the queue's sources.
        """
        self._queue_data[queue.queue_id].source_items = items
        # keep every occurrence server-side (a source added more than once weights it up in the
        # managed pool), but expose only the distinct container sources on the wire for clients to
        # show. Individual items (tracks, live radio streams, podcast episodes, ...) are omitted; see
        # `_WIRE_SOURCE_MEDIA_TYPES`. Autoplay/pool refill reads the full `source_items` above, not
        # this projected list, so it is unaffected.
        seen: set[str] = set()
        sources: list[ItemMapping] = []
        for item in items:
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
        queue.sources = sources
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
        if (player := self.mass.players.get_player(queue_id)) is None:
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
        if (leader := protocol.player) is None or leader.player_id == queue.queue_id:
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
            get_current_user(), queue_id, self.mass.players.get_player(queue_id)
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
            msg = f"{current_user.username} does not have access to player {queue_id}"
            raise InsufficientPermissions(msg)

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
            msg = f"{current_user.username} does not have access to queue {queue_id}"
            raise InsufficientPermissions(msg)

    async def _get_play_media_target(
        self,
        queue_id: str,
        media: MediaItemType | ItemMapping | str | list[MediaItemType | ItemMapping | str],
        option: QueueOption | None,
        radio_mode: bool,
    ) -> tuple[str, QueueOption | None]:
        """
        Return the queue a play request naming the given queue is handled on, and its option.

        A player that is synced to another player or captured by a group plays the queue of
        that owner. Media added to what it plays goes to that queue, and so does new content,
        unless the player's play_media_overrides_group setting takes it out of the group to
        play the content on its own queue.

        :param queue_id: The queue the play request names.
        :param media: The media of the play request.
        :param option: The enqueue option of the play request, None for the default.
        :param radio_mode: The deprecated radio mode of the play request.
        :return: The queue id and the enqueue option to load the media with. A request
            without an option for a captured player gets the default the media implies,
            otherwise the option is returned as given.
        :raises InsufficientPermissions: When the request goes to the owner's queue and the
            current user lacks access to the owner.
        """
        if (player := self.mass.players.get_player(queue_id)) is None:
            return queue_id, option
        owner = self.mass.players.get_playback_owner(player)
        if owner is player or self.get(owner.player_id) is None:
            return queue_id, option
        if option is None and radio_mode:
            # the loader plays a radio mode request as a radio playlist
            option = self._default_enqueue_option(MediaType.PLAYLIST)
        if option is None and (option := await self._get_default_play_option(media)) is None:
            return queue_id, option
        if option in (QueueOption.PLAY, QueueOption.REPLACE) and bool(
            self.mass.config.get_player_value(
                player.player_id, CONF_PLAY_MEDIA_OVERRIDES_GROUP, True
            )
        ):
            return queue_id, option
        self._check_player_permission(owner.player_id)
        self.logger.info(
            "Player %s is synced or grouped, its play request goes to the queue of %s",
            player.name,
            owner.name,
        )
        return owner.player_id, option

    async def _get_default_play_option(
        self,
        media: MediaItemType | ItemMapping | str | list[MediaItemType | ItemMapping | str],
    ) -> QueueOption | None:
        """
        Return the enqueue option a play request that names none loads its media with.

        :param media: The media of the play request.
        :return: The default option of the first entry the request plays, None when it
            plays none.
        """
        user = get_current_user()
        for entry in media if isinstance(media, list) else [media]:
            # an entry the loader skips does not decide the option
            with suppress(MusicAssistantError):
                media_item = await self._resolve_play_media_entry(entry, user)
                return self._default_enqueue_option(media_item.media_type)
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
        queue_player = self.mass.players.get_player(queue_id)
        if not (keep_sleep_timer or pause) and not (
            queue_player and queue_player.extra_data.get(ATTR_ANNOUNCEMENT_IN_PROGRESS)
        ):
            self._clear_sleep_timer(queue_id)
        self._cancel_pending_playback(queue_id)
        if not (queue_data := self._queue_data.get(queue_id)):
            raise PlayerUnavailableError(f"Queue {queue_id} is not available")
        session_id = queue_data.session_id
        halts_playback = False
        if (queue := self.get(queue_id)) and queue.active:
            if queue.state == PlaybackState.PLAYING:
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
                player := self.mass.players.get_player(queue_id)
            ) and player.offline_by_power_control:
                self.mass.players._cancel_power_on(player)
            else:
                if player is not None:
                    # a start of the player that still waits for its switched-off members
                    # ends here
                    self.mass.players._cancel_member_power_ons(player)
                if pause:
                    await self.mass.players._handle_fake_pause(queue_id)
                else:
                    # Use internal handler to avoid circular redirect:
                    # public cmd_stop redirects to queue.stop when a queue is active,
                    # which would loop back here indefinitely.
                    await self.mass.players._handle_cmd_stop(queue_id)
        except Exception:
            if halts_playback:
                # the stop did not go through, so the queue plays on
                queue_data.halted_by_command = False
            raise
        finally:
            # a device that could not be reached still gets its session torn down: an
            # open session keeps the item buffers producing, which holds a provider's
            # live session open long after the queue was told to stop
            if session_id is not None:
                # only the stopped session's audio is released. A stop that had no session
                # owns none of what is here, and taking it down would hit playback that
                # started while this stop was still waiting on the device
                self._end_session(queue_data, session_id)

    def _item_position(self, queue: PlayerQueue) -> float:
        """
        Return the position of the item the queue plays.

        While an announcement holds the queue, this is the point the queue resumes from.

        :param queue: The queue to read the position of.
        """
        queue_data = self._queue_data.get(queue.queue_id)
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
        player = self.mass.players.get_player(queue_id)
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
        player = self.mass.players.get_player(queue_id)
        if player is None or self.mass.players.get_playback_owner(player) is player:
            await self.stop(queue_id)
            return
        # the player still plays the stream of its group or sync leader, which a stop
        # would end on the device, so only the session this start opened is let go
        if queue_data.session_id is not None:
            self._end_session(queue_data, queue_data.session_id)

    async def _stop_for_failed_sources(self, queue_id: str, session_id: str) -> None:
        """
        Stop a queue whose items got no audio, unless a command took it over meanwhile.

        :param queue_id: The queue to stop.
        :param session_id: The playback session the items failed in.
        """
        async with self.mass.players.get_group_and_player_lock(queue_id):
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

    def _cancel_pending_playback(self, queue_id: str) -> None:
        """Cancel the queue's pending play_index, preload, enqueue-next and prewarm work."""
        # cancel any pending play_index calls for this queue to prevent conflicts
        self.mass.cancel_timer(f"queue_play_index_{queue_id}")
        # cancel in-flight preload/enqueue-next so it can't enqueue after stop
        self.mass.cancel_task(f"preload_next_item_{queue_id}")
        self.mass.cancel_timer(f"enqueue_next_item_{queue_id}")
        self.mass.cancel_task(f"enqueue_next_item_{queue_id}")
        # a prewarm still running would attach its buffer after the queue's audio was released,
        # leaving the queue holding a provider's stream (a detached player keeps its session).
        # Cancelled here rather than alongside the teardown, where the task id can already
        # belong to a new session.
        self.mass.cancel_task(f"prepare_next_audio_buffer_{queue_id}")
        self._set_transitioning(queue_id, False)

    def _drop_pending_step(self, queue_id: str) -> None:
        """
        Drop a step within a queue (next, previous) that has not played its item yet.

        What starts playback on the queue takes the place of such a step: its debounce and
        its move to the item are cancelled. A wait of that move for the switched-off members
        of a group player goes on. A user who may not use the player of the queue drops
        nothing.

        :param queue_id: The queue the step was asked for.
        """
        task_id = f"queue_play_index_{queue_id}"
        if (task := self.mass.get_task(task_id)) is not None and task is asyncio.current_task():
            # the move of the step itself, which plays its item through a play action
            return
        if get_current_user() and not self._has_player_permission(queue_id):
            # the action that asks for it is refused
            return
        self.mass.cancel_timer(task_id)
        self.mass.cancel_task(task_id)

    @handle_play_action(switched_off=SwitchedOffAction.POWER_ON)
    async def _handle_play(self, queue_id: str) -> None:
        """Handle play under the player's playback lock, skipping the caller's permission check."""
        queue_player = self.mass.players.get_player(queue_id, True)
        if queue_player is None:
            raise PlayerUnavailableError(f"Player {queue_id} is not available")
        if (
            (queue := self.get(queue_id))
            and queue.active
            and queue.state == PlaybackState.PAUSED
            and not self.has_lost_paused_stream(queue_id)
        ):
            # forward the actual play/unpause command to the player,
            # holding the action until the player confirms it resumed playback
            async with self.mass.players.wait_for_player_update(
                queue_id,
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
            or position < int(current_item.streamdetails.seek_position)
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
        current_item = queue.current_item
        assert current_item is not None
        assert current_item.streamdetails is not None
        if queue.state == PlaybackState.PAUSED:
            queue.resume_pos = position
        prev_state = self._queue_data[queue.queue_id].prev_state
        if prev_state is not None and prev_state["current_item_id"] == current_item.queue_item_id:
            # a seek within the item must not keep its position from before
            prev_state["last_playing_elapsed_time"] = position
        self._repin_sleep_timer(queue.queue_id)
        await protocol.seek(position - int(current_item.streamdetails.seek_position))

    def _sleep_timer_expires_at(self, queue: PlayerQueue) -> float | None:
        """Estimate when the sleep timer stops the queue, None while it does not play."""
        target = self._queue_data[queue.queue_id].sleep_timer_target
        if (
            target is None
            or queue.state != PlaybackState.PLAYING
            or queue.current_item is None
            or queue.current_item.queue_item_id != target.queue_item_id
        ):
            return None
        remaining = (target.stop_position - self._item_position(queue)) / queue.playback_speed
        return time.time() + max(0.0, remaining)

    def _repin_sleep_timer(self, queue_id: str) -> None:
        """Move the point a sleep timer stops at to the end of the item or chapter now playing."""
        queue_data = self._queue_data[queue_id]
        queue = queue_data.queue
        target = queue_data.sleep_timer_target
        if target is None:
            return
        if (
            queue.current_item is None
            or (
                stop_position := get_sleep_timer_stop_position(
                    target.mode, queue.current_item, queue.corrected_elapsed_time
                )
            )
            is None
        ):
            # what plays now has no end to stop at
            self._clear_sleep_timer(queue_id)
            return
        queue_data.sleep_timer_target = SleepTimerTarget(
            target.mode, queue.current_item.queue_item_id, stop_position
        )
        self.release_unneeded_audio(queue_id)
        self._update_player_sleep_timer(queue)

    def _update_player_sleep_timer(self, queue: PlayerQueue) -> float | None:
        """Show the queue's sleep timer target on its player, returns the estimated stop."""
        target = self._queue_data[queue.queue_id].sleep_timer_target
        if target is None:
            return None
        mode = target.mode
        item = self.get_item(queue.queue_id, target.queue_item_id)
        if mode == SleepTimerMode.END_OF_CHAPTER and not (
            item and item.media_item and item.media_item.metadata.chapters
        ):
            # an item without chapters stops at its end; the target keeps the chapter mode for
            # the next item it moves to
            mode = SleepTimerMode.END_OF_ITEM
        expires_at = self._sleep_timer_expires_at(queue)
        self.mass.players.update_sleep_timer(queue.queue_id, mode, expires_at)
        return expires_at

    def _forget_sleep_timer_target(self, queue_id: str) -> bool:
        """Drop the sleep timer target and give the queue its next item back, False if none."""
        queue_data = self._queue_data.get(queue_id)
        if queue_data is None or queue_data.sleep_timer_target is None:
            return False
        queue_data.sleep_timer_target = None
        queue = queue_data.queue
        if queue.current_index is not None:
            queue.next_item = self.get_next_item(queue_id, queue.current_index)
        return True

    def _clear_sleep_timer(self, queue_id: str) -> None:
        """Clear a sleep timer that stops at a point in the queue, on the queue and its player."""
        if not self._forget_sleep_timer_target(queue_id):
            return
        # the player itself, not its sync leader: the queue's player is the one with the timer
        if (player := self.mass.players.get_player(queue_id)) is not None:
            self.mass.players.reset_sleep_timer(player)

    def _stop_for_sleep_timer(self, queue_id: str) -> None:
        """Stop the queue at the point its sleep timer waited for."""
        # cleared first: with its next item back, the stop reads as a stop and not as the end
        # of the queue, which would settle or resume it
        target = self._queue_data[queue_id].sleep_timer_target
        self._clear_sleep_timer(queue_id)
        # on the last item there is no next item to give back, so the end of queue check
        # must know this stop ends playback
        self._queue_data[queue_id].sleep_timer_stopped_target = target
        # with its next item back, a flow stream that ran out must not resume the queue
        self.mass.cancel_task(f"queue_buffer_completed_{queue_id}")
        self.mass.create_task(self._handle_stop(queue_id))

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
        if queue.state != PlaybackState.IDLE:
            if not skip_stop:
                self.mass.create_task(self.stop(queue_id))
            else:
                # a player that stopped for its pause has nothing left to play on
                self.mass.players._drop_fake_pause(queue_id)
        queue.current_index = None
        queue.current_item = None
        queue.next_item = None
        queue.elapsed_time = 0
        queue.elapsed_time_last_updated = time.time()
        queue.index_in_buffer = None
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
        await self.load(
            queue_id=queue_id,
            queue_items=next_items,
            insert_at_index=next_index,
            keep_remaining=False,
            shuffle=shuffle_enabled,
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
        player = self.mass.players.get_player(queue_id)
        return player is not None and not player.offline_by_power_control

    def _player_plays_queue(self, queue_id: str) -> bool:
        """Return whether the player of a queue is available and plays the queue now."""
        # read from the player: the queue takes over its state with a delay, which misses
        # what a poll of the player just before reported
        player = self.mass.players.get_player(queue_id)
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
        async with self.mass.players.get_group_and_player_lock(queue_id):
            # a command that held or waited for the lock (stop, next, play) went first
            if not self._lost_flow_stream_restartable(queue_id, session_id, queue_item_id):
                return
            if only_while_playing and not self._player_plays_queue(queue_id):
                # paused, stopped or taken over at the device while this waited for the lock
                return
            await self.resume(queue_id, fade_in=False)

    def _schedule_autoplay_fill(self, queue_id: str) -> None:
        """Schedule a near-end autoplay refill when the queue qualifies."""
        queue = self._queue_data[queue_id].queue
        # Dynamic queues manage their own refills, so this only schedules linear autoplay queues.
        if (
            queue.autoplay_enabled
            and not queue.is_dynamic
            and queue.current_index is not None
            and (queue.items - queue.current_index) < 5
        ):
            task_id = f"fill_autoplay_tracks_{queue_id}"
            self.mass.call_later(5, self._fill_autoplay_tracks, queue_id, task_id=task_id)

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
                # a start that waits for players to start up is about to play: the
                # stop below would call it off, so the timeout counts from its end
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
        player = self.mass.players.get_player(queue_id)
        # the group player itself, or the group that the playback of a member goes to
        target = self.mass.players._resolve_play_media_target(player) if player else None
        if starts_player and target is not None and target.type == PlayerType.GROUP:
            # the wait is a task of its own: the move of a further step replaces this move
            # and joins that wait, so the members are powered on and waited for once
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
            if (queue := self.get(queue_id)) is not None and queue.current_index != index:
                # a further step moved the queue on in the last moment of the wait: its own
                # move plays its item
                return
        with self.mass.players.without_member_power_on():
            await self.play_index(queue_id, index)

    async def _play_index(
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
        self._drop_pending_step(queue_id)
        # we set a flag to notify the update logic that we're transitioning to a new track
        self._set_transitioning(queue_id, True)
        play_action = ExitStack()
        try:
            play_action.enter_context(self._own_play_action(queue_id))
            queue_data = self._queue_data[queue_id]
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
            target_player = self.mass.players.get_player(queue_id)
            if target_player is None:
                raise PlayerUnavailableError(f"Player {queue_id} is not available")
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
            index, queue_item = await self._load_start_item(
                queue_id, queue_data, requested_index, seek_position, fade_in
            )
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
            # Hold the play action until the player confirms playback so the UI keeps
            # showing the command as in progress instead of falling back to a play button
            # for the time the player still needs to connect and start. The queue update
            # for the new item goes out first, so the item shows while it is starting.
            # The device's own state counts: an announcement keeps the player published
            # as playing until the music it resumes plays again.
            async with self.mass.players.wait_for_player_update(
                queue_id,
                attribute_name=ATTR_DEVICE_PLAYBACK_STATE,
                attribute_value=PlaybackState.PLAYING,
                timeout=PLAYBACK_START_TIMEOUT,
            ):
                try:
                    await self.mass.players.play_media(queue_id, player_media)
                except Exception:
                    # a start the player refused plays nothing, so its session ends here and
                    # the audio it prepared lets go of its source. No stop is sent: the player
                    # has nothing of this start to stop
                    self._end_session(queue_data, session_id)
                    raise
                queue.current_index = index
                queue.current_item = queue_item
                self.signal_update(queue_id)
        finally:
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
                    err = load_err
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
                # Surface an AudioError's own (actionable) message;
                # MediaNotFoundError gets the generic wording.
                if isinstance(err, AudioError) and str(err):
                    msg = str(err)
                else:
                    msg = f"Playback failed for {queue_item.name} - no more tracks available"
                self.logger.error(msg)
                await self._end_failed_start(queue_data)
                raise MediaNotFoundError(msg) from err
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
            raise MediaNotFoundError("No playable item found to start playback")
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
        if (prev_state := queue_data.prev_state) and prev_state[
            "current_item_id"
        ] == queue_item.queue_item_id:
            # a seek within the item must not keep its position from before
            prev_state["last_playing_elapsed_time"] = int(queue.elapsed_time)

    async def _only_enqueues_by_default(
        self,
        media: MediaItemType | ItemMapping | str | list[MediaItemType | ItemMapping | str],
        option: QueueOption | None,
        radio_mode: bool,
    ) -> bool:
        """
        Return whether a request without an option only adds its media, as the user's default says.

        :param media: The media of the play request.
        :param option: The enqueue option of the play request.
        :param radio_mode: The deprecated radio mode of the play request.
        :raises PlayerCommandFailed: When looking up the media takes longer than the deadline
            of a play request.
        """
        if option is not None:
            return False
        default: QueueOption | None
        if radio_mode:
            default = self._default_enqueue_option(MediaType.PLAYLIST)
        else:
            async with play_request_deadline(self.translation_owner):
                default = await self._get_default_play_option(media)
        return default in (QueueOption.ADD, QueueOption.NEXT, QueueOption.REPLACE_NEXT)

    def _resolve_queue_id(self, queue_id: str) -> str:
        """
        Return the id of the queue an id finds: its own id, also for a legacy id of its player.

        :param queue_id: The id of the queue, or a legacy id of its player.
        """
        if queue_id in self._queue_data:
            return queue_id
        return self.mass.players.resolve_player_id(queue_id)

    def _playlist_uris(self, queue_id: str) -> list[str]:
        """Return the URIs of the queue's playlist-compatible items, checking player access."""
        self._check_player_permission(queue_id)
        if not (queue := self.get(queue_id)):
            raise PlayerUnavailableError(f"Queue {queue_id} is not available")
        queue_items = queue_data.items if (queue_data := self._queue_data.get(queue_id)) else []
        if not queue_items:
            raise QueueEmpty(
                "Cannot save an empty queue as a playlist.",
                translation_key="player_queue_empty",
                translation_owner=self.translation_owner,
                translation_args=[queue.display_name],
            )
        uris = [
            item.uri for item in queue_items if item.uri and item.media_type in PLAYLIST_MEDIA_TYPES
        ]
        if not uris:
            raise InvalidDataError("No valid items in queue to save as playlist.")
        return uris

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
                    if (player := self.mass.players.get_player(queue_id)) is not None:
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
