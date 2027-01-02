"""Model/base for a Music Provider implementation."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Sequence
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, cast

import aiohttp
from music_assistant_models.background_task import TaskSchedule
from music_assistant_models.enums import ArtistType, ExternalID, MediaType, ProviderFeature
from music_assistant_models.errors import (
    AudioError,
    InvalidDataError,
    LoginFailed,
    MediaNotFoundError,
    MusicAssistantError,
    ProviderPermissionDenied,
    ProviderUnavailableError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
    UnsupportedFeaturedException,
)
from music_assistant_models.errors import (
    ProviderStreamHeldError as ProviderStreamHeldErrorBase,
)
from music_assistant_models.media_items import (
    Album,
    Artist,
    Audiobook,
    BrowseFolder,
    ItemMapping,
    MediaItem,
    MediaItemBookmark,
    MediaItemImage,
    MediaItemTranscriptCue,
    MediaItemType,
    Playlist,
    Podcast,
    PodcastEpisode,
    Radio,
    SoundEffect,
    Track,
    UniqueList,
)

from music_assistant.constants import (
    CONF_ENTRY_LIBRARY_SYNC_ALBUM_TRACKS,
    CONF_ENTRY_LIBRARY_SYNC_DELETIONS,
    CONF_ENTRY_LIBRARY_SYNC_PLAYLIST_TRACKS,
    DB_TABLE_PROVIDER_MAPPINGS,
    PlaylistPlayableItem,
)
from music_assistant.controllers.cache.helpers import forget_cached
from music_assistant.controllers.tasks.context import (
    get_current_task,
    report_current_task_failure,
    update_current_task_progress_text,
)
from music_assistant.helpers.images import replace_provider_images
from music_assistant.helpers.playlists import playlist_block_move_steps
from music_assistant.helpers.provider_access import source_owner
from music_assistant.helpers.util import collect_cooperatively

from .media_capabilities import AudioStreamMixin, MediaCatalogMixin, RecommendationsMixin
from .provider import Provider

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable

    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.enums import PlaybackState
    from music_assistant_models.playback_progress_report import MediaItemPlaybackProgressReport
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.provider import ProviderManifest
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.controllers.music.media.base import (
        AudiobookSyncDetails,
        LibraryItemSyncDetails,
        MediaControllerBase,
        PodcastSyncDetails,
        TrackSyncDetails,
    )
    from music_assistant.controllers.streams.audio_buffer import AudioBuffer
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.audio_analysis import TrackIdentification

CACHE_CATEGORY_PREV_LIBRARY_IDS: Final[int] = 1
# a library sync with an unchanged sync marker still runs in full this often, to catch the
# changes a marker cannot see
LIBRARY_FULL_SYNC_INTERVAL: Final[int] = 7 * 24 * 3600
DEFAULT_MAX_CONCURRENT_STREAMS: Final[int] = 5
# seconds a source-stream slot stays reserved for the queue whose source gave it back,
# so the next source of that queue finds it: longer than a queue takes to ask for its
# next track, shorter than another queue's playback start waits for a slot
STREAM_SLOT_RESERVATION: Final[float] = 5.0
# a music service stops paging through an artist's discography at this many releases, so
# one user action never costs a number of requests that grows with the catalogue (usage policy);
# someone scrolling on through the releases gets the next ones this many at a time
ARTIST_ALBUMS_LIMIT: Final[int] = 100
# a music service stops paging through an artist's tracks at this many, for the same reason
ARTIST_TRACKS_LIMIT: Final[int] = 100
# a provider-wide payload change fails every single item, so only the first failures
# of a sync run are logged in full to keep the (rotating) log file usable
MAX_LOGGED_SYNC_FAILURES: Final[int] = 25
MAX_SYNC_ERROR_DETAIL: Final[int] = 200
# skipped id's are resolved back to library id's in batches of this size
SKIPPED_ITEM_QUERY_LIMIT: Final[int] = 500
# the expected ways one provider's fetch of an item can fail: the item is gone or not
# usable there, the provider is (temporarily) unreachable, or the transport broke down.
# A multi-provider caller skips that provider rather than abort on its behalf, and a
# best-effort matcher treats the item as absent. Deliberately not the whole
# aiohttp.ClientError family: an HTTP status error the provider did not translate (an
# expired token, a permanently failing request) must surface rather than be skipped
PROVIDER_FETCH_ERRORS: Final[tuple[type[Exception], ...]] = (
    InvalidDataError,
    MediaNotFoundError,
    ProviderPermissionDenied,
    ProviderUnavailableError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
    TimeoutError,
    # an HTML error page where JSON was expected
    aiohttp.ContentTypeError,
    aiohttp.ClientConnectionError,
    aiohttp.ClientPayloadError,
)

LIBRARY_FEATURE_BY_MEDIA_TYPE: Final[dict[MediaType, ProviderFeature]] = {
    MediaType.ARTIST: ProviderFeature.LIBRARY_ARTISTS,
    MediaType.ALBUM: ProviderFeature.LIBRARY_ALBUMS,
    MediaType.TRACK: ProviderFeature.LIBRARY_TRACKS,
    MediaType.PLAYLIST: ProviderFeature.LIBRARY_PLAYLISTS,
    MediaType.RADIO: ProviderFeature.LIBRARY_RADIOS,
    MediaType.AUDIOBOOK: ProviderFeature.LIBRARY_AUDIOBOOKS,
    MediaType.PODCAST: ProviderFeature.LIBRARY_PODCASTS,
}


class NothingToSync(Exception):
    """Raised from sync_library when the provider found nothing changed since its last sync."""


@dataclass
class SyncRunState:
    """
    State of one library sync run.

    :param incomplete_media_types: Media types the run failed to collect an item for, which
        makes their result set an unsafe basis for deleting anything from the library.
    :param failures: Number of item failures reported by the run so far.
    :param failed_items: References of the items that failed in the run, None for an item
        reported without one.
    :param skipped_item_ids: Provider item id's the provider dropped while listing its
        library, per media type.
    :param listed_item_ids: Provider item id's the provider listed in its library, per
        media type.
    """

    incomplete_media_types: set[MediaType] = field(default_factory=set)
    failures: int = 0
    failed_items: set[str | None] = field(default_factory=set)
    skipped_item_ids: dict[MediaType, set[str]] = field(default_factory=dict)
    listed_item_ids: dict[MediaType, set[str]] = field(default_factory=dict)


# scoped per run rather than per provider: a standalone import_album_tracks() is
# launched as its own task, so it must not consume or inflate a running sync's state
SYNC_RUN_STATE: Final[ContextVar[SyncRunState | None]] = ContextVar(
    "music_provider_sync_run", default=None
)


def sync_run_state() -> SyncRunState:
    """Return the state of the sync run in progress, starting one if there is none."""
    if (state := SYNC_RUN_STATE.get()) is None:
        state = SyncRunState()
        SYNC_RUN_STATE.set(state)
    return state


@dataclass(frozen=True, kw_only=True)
class PlayReport:
    """The new played state of a media item, as reported to a music provider that holds it."""

    media_item: MediaItemType
    prov_item_id: str
    fully_played: bool
    # in seconds; 0 when not fully played means the user marked the item as unplayed
    position: int


class ProviderStreamLimitError(AudioError):
    """Raised when a music provider has no source-stream slot available."""

    translation_key = "provider_stream_limit"

    def __init__(self, provider: MusicProvider, wait_timeout: float | None) -> None:
        """
        Initialize the provider stream limit error.

        :param provider: Provider instance whose source-stream limit was reached.
        :param wait_timeout: Seconds spent waiting for a slot, or None for an unbounded wait.
        """
        limit = provider.max_concurrent_streams
        assert limit is not None
        wait_text = f" after waiting {wait_timeout:g} seconds" if wait_timeout is not None else ""
        super().__init__(
            f"{provider.name} has reached its limit of {limit} "
            f"concurrent source streams{wait_text}.",
            translation_args=[provider.name, limit],
        )
        self.provider_instance = provider.instance_id
        self.limit = limit


class ProviderStreamHeldError(ProviderStreamLimitError, ProviderStreamHeldErrorBase):
    """
    Raised when another player's playback holds the last source-stream slot of a provider.

    A source paced by playback keeps its slot until its item ends, so waiting for one is
    pointless: the request is refused right away, naming the player to stop. Callers handle it
    like any ProviderStreamLimitError; API clients get its own error code and ``data`` naming
    the holding player.
    """

    translation_key = "provider_stream_held"

    def __init__(self, provider: MusicProvider, holder: PlayerQueue, holder_player_id: str) -> None:
        """
        Initialize the error.

        :param provider: Provider instance whose source-stream slots are all held.
        :param holder: The queue whose playback holds the slot.
        :param holder_player_id: The id of the player of that queue, which API clients know the
            queue by.
        """
        limit = provider.max_concurrent_streams
        assert limit is not None
        # skips ProviderStreamLimitError.__init__, which phrases the message in terms
        # of the budget and the time spent waiting for it
        MusicAssistantError.__init__(
            self,
            f"{provider.name} is already playing on {holder.display_name}",
            translation_args=[provider.name, holder.display_name],
            data={
                "queue_id": holder_player_id,
                "player_name": holder.display_name,
                "provider_instance": provider.instance_id,
            },
        )
        self.provider_instance = provider.instance_id
        self.limit = limit


class ProviderPlayingElsewhereError(ProviderStreamLimitError):
    """
    Raised when the account of a provider plays on a device outside Music Assistant.

    The provider asked not to take the account from that device (see
    ``MusicProvider.playing_elsewhere``). Callers handle it like any ProviderStreamLimitError.
    """

    translation_key = "provider_stream_held"

    def __init__(self, provider: MusicProvider, device_name: str) -> None:
        """
        Initialize the error.

        :param provider: Provider instance whose account plays elsewhere.
        :param device_name: Name of the device the account plays on.
        """
        limit = provider.max_concurrent_streams
        assert limit is not None
        # skips ProviderStreamLimitError.__init__, which phrases the message in terms
        # of the budget and the time spent waiting for it
        MusicAssistantError.__init__(
            self,
            f"{provider.name} is already playing on {device_name}",
            translation_args=[provider.name, device_name],
        )
        self.provider_instance = provider.instance_id
        self.limit = limit


def provider_fetch_log_level(err: Exception) -> int:
    """Return the log level for a provider fetch failure the caller skips over."""
    # an item a provider no longer lists is expected to stay that way, so it must not
    # warn on every play; the other failures are worth a look
    return logging.DEBUG if isinstance(err, MediaNotFoundError) else logging.WARNING


def describe_sync_error(err: BaseException) -> str:
    """Return a short description of a sync failure, safe to log and to report to clients."""
    if isinstance(err, MusicAssistantError):
        return str(err)
    # an unexpected error can carry an entire api response as its message, which would end
    # up in the log and - through the task failure list - in every connected client. report
    # it by type with a clipped detail and leave the full payload to the debug traceback
    detail = str(err)
    if not detail:
        return type(err).__name__
    if len(detail) > MAX_SYNC_ERROR_DETAIL:
        detail = f"{detail[:MAX_SYNC_ERROR_DETAIL]}..."
    return f"{type(err).__name__}: {detail}"


class _StreamSlots:
    """
    The source-stream slots of one music provider.

    Hands out a fixed number of slots, in the order they are asked for. A slot that is given
    back can stay reserved for a queue for a moment: to that queue it is free, to every
    other taker it is taken.
    """

    def __init__(self, limit: int) -> None:
        """
        Initialize the slots.

        :param limit: The number of slots.
        """
        self._limit = limit
        self._taken = 0
        # who waits for a slot, in the order they asked, each with the queue it asks for
        self._waiters: deque[tuple[asyncio.Future[None], str | None]] = deque()
        # the queues a slot is reserved for, each with the timer that ends its reservation
        self._reservations: dict[str, asyncio.TimerHandle] = {}

    @property
    def has_free(self) -> bool:
        """Return whether fewer slots are taken than there are."""
        return self._taken < self._limit

    @property
    def reserved_for(self) -> tuple[str, ...]:
        """Return the queues a slot is reserved for."""
        return tuple(self._reservations)

    async def take(self, queue_id: str | None) -> None:
        """
        Take a slot, waiting until one is free for the given queue.

        :param queue_id: The queue the slot is taken for, if any. Taking a slot ends the
            reservation of that queue.
        """
        if self._is_free_for(queue_id):
            self._grant(queue_id)
            return
        granted: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        waiter = (granted, queue_id)
        self._waiters.append(waiter)
        try:
            await granted
        except asyncio.CancelledError:
            if granted.cancelled():
                self._waiters.remove(waiter)
            else:
                # the slot was granted in the moment the wait was given up: pass it on
                self.give_back()
            raise

    def give_back(
        self, queue_id: str | None = None, reserve: Callable[[], bool] | None = None
    ) -> None:
        """
        Give a slot back.

        :param queue_id: The queue the slot was taken for, if any.
        :param reserve: Tells whether the slot stays reserved for that queue.
        """
        self._taken -= 1
        if queue_id is not None and reserve is not None and reserve():
            if (timer := self._reservations.get(queue_id)) is not None:
                timer.cancel()
            self._reservations[queue_id] = asyncio.get_running_loop().call_later(
                STREAM_SLOT_RESERVATION, self.end_reservation, queue_id
            )
        self._serve_waiters()

    def end_reservation(self, queue_id: str) -> None:
        """
        End the reservation of the given queue, if it has one.

        :param queue_id: The queue whose reservation to end.
        """
        if (timer := self._reservations.pop(queue_id, None)) is None:
            return
        timer.cancel()
        self._serve_waiters()

    def _is_free_for(self, queue_id: str | None) -> bool:
        """
        Return whether a slot is free for the given queue.

        :param queue_id: The queue that asks, if any.
        """
        reserved_for_others = len(self._reservations) - (queue_id in self._reservations)
        return self._taken + reserved_for_others < self._limit

    def _grant(self, queue_id: str | None) -> None:
        """
        Count a slot as taken, which ends the reservation of the queue that takes it.

        :param queue_id: The queue the slot is taken for, if any.
        """
        self._taken += 1
        if queue_id is not None and (timer := self._reservations.pop(queue_id, None)):
            timer.cancel()

    def _serve_waiters(self) -> None:
        """Grant a slot to every waiter one is free for, the longest wait first."""
        for waiter in tuple(self._waiters):
            granted, queue_id = waiter
            # a wait that was given up takes itself out of the line
            if granted.cancelled() or not self._is_free_for(queue_id):
                continue
            self._waiters.remove(waiter)
            self._grant(queue_id)
            granted.set_result(None)


class MusicProvider(MediaCatalogMixin, RecommendationsMixin, AudioStreamMixin, Provider):
    """
    Base representation of a Music Provider (controller).

    Music Provider implementations should inherit from this base model.
    """

    # whether a playlist on this provider accepts the same track more than once;
    # providers that dedupe entries server-side must override this to False
    playlist_duplicates_supported = True
    # how many items marked at once are reported one by one, so one user action never costs a
    # number of requests that grows with the podcast (usage policy); None for no limit
    play_report_limit: int | None = 50

    def __init__(
        self,
        mass: MusicAssistant,
        manifest: ProviderManifest,
        config: ProviderConfig,
        supported_features: set[ProviderFeature] | None = None,
    ) -> None:
        """Initialize MusicProvider."""
        super().__init__(mass, manifest, config, supported_features)
        max_concurrent_streams = self.max_concurrent_streams
        if max_concurrent_streams is not None and max_concurrent_streams < 1:
            raise ValueError("max_concurrent_streams must be at least 1 or None")
        self._stream_slots = (
            _StreamSlots(max_concurrent_streams) if max_concurrent_streams is not None else None
        )
        self._stream_slot_holders: set[AudioBuffer] = set()
        # the waits in line, each woken once a source takes a slot and is listed as its holder
        self._stream_slot_watches: set[asyncio.Future[None]] = set()

    def delivers_normalized_audio(self, streamdetails: StreamDetails) -> bool:
        """
        Return whether this provider hands over audio it has already normalized.

        True means the source applies a loudness target of its own, so Music
        Assistant leaves the level alone instead of measuring and correcting it
        a second time. Only say so when the audio really is normalized on the
        way out: nothing downstream double-checks it.

        :param streamdetails: Stream details of the item being asked about. A
            provider that normalizes per playback session answers for the queue
            these details belong to, not for whatever it happens to serve
            elsewhere.
        """
        return False

    @property
    def account_id(self) -> str | None:
        """
        Return a stable id of the account this instance is signed in to, if known.

        Read once the instance has initialized. An instance stays bound to the account it
        reported first: a load that reports another account is refused. Only return
        something the provider already knows without an extra call to the service.
        """
        return None

    @property
    def max_concurrent_streams(self) -> int | None:
        """
        Return the number of source streams Music Assistant may run against this provider.

        None means no limit is imposed, which is the correct answer for local and
        self-hosted sources. Streaming providers get a conservative default of five;
        override with a lower, evidence-backed value where the service enforces one.
        Plugin providers (exclusive audio sources) manage their own session exclusivity
        and are not covered by this limit.
        """
        return DEFAULT_MAX_CONCURRENT_STREAMS if self.is_streaming_provider else None

    @property
    def has_available_stream_slot(self) -> bool:
        """
        Return whether fewer source streams are open than this provider allows.

        A slot that is reserved for a queue counts as free here, though only that queue
        gets it without waiting.
        """
        return self._stream_slots is None or self._stream_slots.has_free

    @property
    def stream_slot_holders(self) -> tuple[AudioBuffer, ...]:
        """Return the audio buffers whose sources hold a source-stream slot right now."""
        return tuple(self._stream_slot_holders)

    @property
    def stream_slot_reservations(self) -> tuple[str, ...]:
        """Return the queues a source-stream slot is reserved for right now."""
        return tuple(self._stream_slots.reserved_for) if self._stream_slots is not None else ()

    @asynccontextmanager
    async def acquire_stream_slot(
        self,
        wait_timeout: float | None,
        holder: AudioBuffer | None = None,
        queue_id: str | None = None,
        reserve: Callable[[], bool] | None = None,
    ) -> AsyncGenerator[None]:
        """
        Acquire one source-stream slot for the duration of the context.

        :param wait_timeout: Maximum seconds to wait, or None to wait without a timeout.
        :param holder: The audio buffer the slot is for, listed in ``stream_slot_holders``
            for as long as it holds the slot.
        :param queue_id: The queue the slot is taken for, if any. A slot that is reserved
            for this queue is free to it, and taking a slot ends that reservation.
        :param reserve: Asked when the slot is given back: whether it stays reserved for the
            queue. A reserved slot is taken to every other taker for
            ``STREAM_SLOT_RESERVATION`` seconds, or until ``end_stream_slot_reservation``.
        :raises ProviderStreamLimitError: If no slot becomes available before the timeout.
        """
        slots = self._stream_slots
        if slots is None:
            yield
            return
        try:
            if wait_timeout is None:
                await slots.take(queue_id)
            else:
                async with asyncio.timeout(wait_timeout):
                    await slots.take(queue_id)
        except TimeoutError as err:
            raise ProviderStreamLimitError(self, wait_timeout) from err
        if holder is not None:
            self._stream_slot_holders.add(holder)
            for watch in self._stream_slot_watches:
                if not watch.done():
                    watch.set_result(None)
        try:
            yield
        finally:
            if holder is not None:
                self._stream_slot_holders.discard(holder)
            slots.give_back(queue_id, reserve)

    async def wait_for_stream_slot(
        self,
        wait_timeout: float,
        queue_id: str,
        gives_up: Callable[[], bool],
        wanted: Callable[[], bool],
    ) -> None:
        """
        Wait in line for a source-stream slot, and keep the slot for the given queue.

        The slot stays reserved for the queue, as one that a source of it gave back, so the
        next source of the queue takes it.

        :param wait_timeout: Maximum seconds to wait.
        :param queue_id: The queue the slot is for.
        :param gives_up: Asked whenever a source takes a slot, or a holder of one gets its
            first audio or fills its buffer up, during the wait: True ends the wait without a
            slot, and it may raise to refuse the wait.
        :param wanted: Asked when a slot comes free for the wait: False passes it on at once
            instead of keeping it for the queue.
        :raises ProviderStreamLimitError: If no slot comes free within the timeout.
        """
        slots = self._stream_slots
        if slots is None:
            return
        taking = asyncio.ensure_future(slots.take(queue_id))
        granted = False
        try:
            async with asyncio.timeout(wait_timeout):
                while not taking.done():
                    await self._stream_slot_change(taking)
                    if not taking.done() and gives_up():
                        break
                granted = taking.done()
        except TimeoutError as err:
            raise ProviderStreamLimitError(self, wait_timeout) from err
        finally:
            # a wait that ends without the slot leaves the line, and gives back a slot that
            # was granted in that moment
            if not taking.cancel():
                slots.give_back(queue_id, lambda: granted and wanted())

    def end_stream_slot_reservation(self, queue_id: str) -> None:
        """
        End the reservation of a source-stream slot for the given queue, if it has one.

        :param queue_id: The queue whose reservation to end.
        """
        if self._stream_slots is not None:
            self._stream_slots.end_reservation(queue_id)

    async def playing_elsewhere(self, alternative_available: bool) -> str | None:
        """
        Return a device outside Music Assistant that a new stream must not take this account from.

        Asked right before a stream opens a new source on this provider. A device name makes
        the stream play the item from another source, or fail naming that device when no
        other source can play it. None lets the stream start, and is also the answer when it
        is not known where the account plays.

        :param alternative_available: Whether another source can still play the item.
        """
        return None

    @property
    def is_streaming_provider(self) -> bool:
        """
        Return True if the provider is a streaming provider.

        This literally means that the catalog is not the same as the library contents.
        For local based providers (files, plex), the catalog is the same as the library content.
        It also means that data is if this provider is NOT a streaming provider,
        data cross instances is unique, the catalog and library differs per instance.

        Setting this to True will only query one instance of the provider for search and lookups.
        Setting this to False will query all instances of this provider for search and lookups.
        """
        return True

    @property
    def provides_ratings(self) -> bool:
        """Return True if the items of this provider carry the rating the user gave them."""
        return False

    @property
    def library_tracks_are_likes(self) -> bool:
        """
        Return True when a like on this service is the track being in the account's library.

        Such as Spotify's Liked Songs. On an account of one person, the library sync then reports
        every library track as that person's like; with sync back on, a like in Music Assistant
        adds the track to that library and a removed like or a dislike removes it.
        """
        return False

    @property
    def stream_format_supersedes_catalog(self) -> bool:
        """
        Return whether the format a stream declares replaces the one stored on a library mapping.

        By default a mapping keeps the format the catalog gave it and only a mapping without
        a format takes the one its stream declares. Return True when the catalog does not
        carry the full format, such as a hi-res flag without the sample rate, so mappings
        take the real format the first time they play.
        """
        return False

    @property
    def supported_media_types(self) -> set[MediaType]:
        """
        Return the media types this provider can serve.

        Defaults to the media types the provider declares library support for.
        Override for providers that can serve (search/stream) media types they
        cannot list as library items, so they are eligible for search-based
        lookups such as cross-provider matching and versions.
        """
        return {
            media_type
            for media_type, feature in LIBRARY_FEATURE_BY_MEDIA_TYPE.items()
            if feature in self.supported_features
        }

    @property
    def unskippable_sync_errors(self) -> tuple[type[Exception], ...]:
        """
        Return the errors a library sync must never treat as a skippable item failure.

        Declare the errors this provider raises to signal something a wrapper around its
        own methods has to act on, such as an expired token that triggers a reauthenticate
        and a retry. Anything listed here is re-raised instead of skipping the item.
        """
        return ()

    @property
    def supported_artist_types(self) -> set[ArtistType]:
        """
        Return all supported artist types by this provider.

        Sent to clients with the provider; with ArtistType.AUTHOR or ArtistType.NARRATOR the
        provider's audiobooks must list those as Artist objects instead of strings.
        """
        return {ArtistType.SINGER}

    async def loaded_in_mass(self) -> None:
        """Call after the provider has been loaded."""

    async def get_library_artists(self) -> AsyncGenerator[Artist]:
        """Retrieve library artists from the provider."""
        yield  # type: ignore[misc]
        raise NotImplementedError

    async def get_library_albums(self) -> AsyncGenerator[Album]:
        """Retrieve library albums from the provider."""
        yield  # type: ignore[misc]
        raise NotImplementedError

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Retrieve library tracks from the provider."""
        yield  # type: ignore[misc]
        raise NotImplementedError

    async def get_library_playlists(self) -> AsyncGenerator[Playlist]:
        """Retrieve library/subscribed playlists from the provider."""
        yield  # type: ignore[misc]
        raise NotImplementedError

    async def get_library_radios(self) -> AsyncGenerator[Radio]:
        """Retrieve library/subscribed radio stations from the provider."""
        yield  # type: ignore[misc]
        raise NotImplementedError

    async def get_library_audiobooks(self) -> AsyncGenerator[Audiobook]:
        """Retrieve library/subscribed audiobooks from the provider."""
        yield  # type: ignore[misc]
        raise NotImplementedError

    async def get_library_podcasts(self) -> AsyncGenerator[Podcast]:
        """Retrieve library/subscribed podcasts from the provider."""
        yield  # type: ignore[misc]
        raise NotImplementedError

    async def get_library_genres(self) -> AsyncGenerator[str]:
        """Retrieve library genres from the provider."""
        yield  # type: ignore[misc]
        raise NotImplementedError

    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Get full artist details by id."""
        raise NotImplementedError

    async def get_artist_playlists(self, prov_artist_id: str) -> list[Playlist]:
        """
        Return the playlists the provider lists for the given artist, capped at 100 items.

        These are playlists made by the artist or playlists that feature the artist, whichever
        the music service offers.
        Only called if the provider supports ProviderFeature.ARTIST_PLAYLISTS.
        """
        raise NotImplementedError

    async def get_artist_albums(self, prov_artist_id: str) -> list[Album]:
        """
        Get a list of albums for the given artist.

        A music service stops paging through the discography at ARTIST_ALBUMS_LIMIT releases.
        Only called if provider supports ProviderFeature.ARTIST_ALBUMS.
        """
        raise NotImplementedError

    async def get_artist_albums_page(
        self, prov_artist_id: str, page_token: str | None
    ) -> tuple[list[Album], str | None]:
        """
        Get one page of the albums of the given artist.

        A music service overrides this to reach the releases beyond ARTIST_ALBUMS_LIMIT: pages
        of about ARTIST_ALBUMS_LIMIT releases, newest first, the first page being what
        get_artist_albums returns. The default returns get_artist_albums as the only page.
        Only called if provider supports ProviderFeature.ARTIST_ALBUMS.

        :param prov_artist_id: The artist's id on the provider.
        :param page_token: Where to continue, as returned with the previous page; None for
            the first page.
        :return: The albums of the page and the token of the next page, None on the last page.
        """
        return await self.get_artist_albums(prov_artist_id), None

    async def get_artist_tracks(self, prov_artist_id: str) -> list[Track]:
        """
        Get a list of tracks for the given artist.

        A music service stops paging through the tracks at ARTIST_TRACKS_LIMIT tracks.
        Only called if provider supports ProviderFeature.ARTIST_TRACKS.
        """
        raise NotImplementedError

    async def get_artist_toptracks(self, prov_artist_id: str) -> list[Track]:
        """
        Get a list of most popular tracks for the given artist.

        Only called if provider supports ProviderFeature.ARTIST_TOPTRACKS.
        """
        raise NotImplementedError

    async def get_artist_topalbums(self, prov_artist_id: str) -> list[Album]:
        """
        Get a list of most popular albums for the given artist.

        Only called if provider supports ProviderFeature.ARTIST_TOPALBUMS.
        """
        raise NotImplementedError

    async def get_album(self, prov_album_id: str) -> Album:
        """Get full album details by id."""
        raise NotImplementedError

    async def get_track(self, prov_track_id: str) -> Track:
        """Get full track details by id."""
        raise NotImplementedError

    async def get_audiobook(self, prov_audiobook_id: str) -> Audiobook:
        """Get full audiobook details by id."""
        raise NotImplementedError

    async def get_author_audiobooks(self, prov_artist_id: str) -> list[Audiobook]:
        """
        Get a list of all audiobooks for the given author.

        Only called if provider supports ProviderFeature.AUTHOR_AUDIOBOOKS.
        """
        raise NotImplementedError

    async def get_narrator_audiobooks(self, prov_artist_id: str) -> list[Audiobook]:
        """
        Get a list of all audiobooks for the given narrator.

        Only called if provider supports ProviderFeature.NARRATOR_AUDIOBOOKS.
        """
        raise NotImplementedError

    async def get_podcast(self, prov_podcast_id: str) -> Podcast:
        """Get full podcast details by id."""
        raise NotImplementedError

    async def get_podcast_episode(self, prov_episode_id: str) -> PodcastEpisode:
        """Get (full) podcast episode details by id."""
        raise NotImplementedError

    async def get_podcast_episode_transcript(
        self, prov_episode_id: str
    ) -> tuple[str | None, list[MediaItemTranscriptCue] | None]:
        """
        Get a podcast episode's transcript as (readable text, timed cues).

        Returns (None, None) when the provider has no transcript for the episode.
        """
        return None, None

    async def get_sound_effect(self, prov_sound_effect_id: str) -> SoundEffect:
        """Get full sound effect details by id."""
        raise NotImplementedError

    async def get_sound_effects(self) -> AsyncGenerator[SoundEffect]:
        """
        Get all sound effect items this provider offers.

        Sound effects are not library-backed; they are fetched live from the provider.
        Only called if provider supports ProviderFeature.SOUND_EFFECTS.
        """
        yield  # type: ignore[misc]
        raise NotImplementedError

    async def get_item_genre_names(self, media_type: MediaType, item_id: str) -> set[str]:
        """Return genre names for a single item."""
        raise NotImplementedError

    async def get_album_tracks(
        self,
        prov_album_id: str,
    ) -> list[Track]:
        """Get album tracks for given album id."""
        raise NotImplementedError

    async def get_podcast_episodes(
        self,
        prov_podcast_id: str,
    ) -> AsyncGenerator[PodcastEpisode]:
        """Get all PodcastEpisodes for given podcast id."""
        yield  # type: ignore[misc]
        raise NotImplementedError

    async def library_add(self, item: MediaItemType) -> bool:
        """Add item to provider's library. Return true on success."""
        if (
            item.media_type == MediaType.ARTIST
            and ProviderFeature.LIBRARY_ARTISTS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        if (
            item.media_type == MediaType.ALBUM
            and ProviderFeature.LIBRARY_ALBUMS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        if (
            item.media_type == MediaType.TRACK
            and ProviderFeature.LIBRARY_TRACKS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        if (
            item.media_type == MediaType.PLAYLIST
            and ProviderFeature.LIBRARY_PLAYLISTS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        if (
            item.media_type == MediaType.RADIO
            and ProviderFeature.LIBRARY_RADIOS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        if (
            item.media_type == MediaType.AUDIOBOOK
            and ProviderFeature.LIBRARY_AUDIOBOOKS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        if (
            item.media_type == MediaType.PODCAST
            and ProviderFeature.LIBRARY_PODCASTS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        self.logger.info(
            "Provider %s does not support library edit, "
            "the action will only be performed in the local database.",
            self.name,
        )
        return True

    async def library_remove(self, prov_item_id: str, media_type: MediaType) -> bool:
        """Remove item from provider's library. Return true on success."""
        if (
            media_type == MediaType.ARTIST
            and ProviderFeature.LIBRARY_ARTISTS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        if (
            media_type == MediaType.ALBUM
            and ProviderFeature.LIBRARY_ALBUMS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        if (
            media_type == MediaType.TRACK
            and ProviderFeature.LIBRARY_TRACKS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        if (
            media_type == MediaType.PLAYLIST
            and ProviderFeature.LIBRARY_PLAYLISTS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        if (
            media_type == MediaType.RADIO
            and ProviderFeature.LIBRARY_RADIOS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        if (
            media_type == MediaType.AUDIOBOOK
            and ProviderFeature.LIBRARY_AUDIOBOOKS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        if (
            media_type == MediaType.PODCAST
            and ProviderFeature.LIBRARY_PODCASTS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        self.logger.info(
            "Provider %s does not support library edit, "
            "the action will only be performed in the local database.",
            self.name,
        )
        return True

    async def set_favorite(
        self, prov_item_id: str, media_type: MediaType, favorite: bool | None
    ) -> None:
        """
        Set favorite status for item in provider's library.

        Only called if provider supports ProviderFeature.FAVORITE_*_EDIT.

        Note that this should only be implemented by a provider implementation if
        the provider differentiates between 'in library' and 'favorited' items.

        :param prov_item_id: The provider item id to set the status on.
        :param media_type: Media type of the item.
        :param favorite: True to like, False to dislike, None to clear the status.
        """
        if (
            media_type == MediaType.ARTIST
            and ProviderFeature.FAVORITE_ARTISTS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        if (
            media_type == MediaType.ALBUM
            and ProviderFeature.FAVORITE_ALBUMS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        if (
            media_type == MediaType.TRACK
            and ProviderFeature.FAVORITE_TRACKS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        if (
            media_type == MediaType.PLAYLIST
            and ProviderFeature.FAVORITE_PLAYLISTS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        if (
            media_type == MediaType.RADIO
            and ProviderFeature.FAVORITE_RADIOS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        if (
            media_type == MediaType.AUDIOBOOK
            and ProviderFeature.FAVORITE_AUDIOBOOKS_EDIT in self.supported_features
        ):
            raise NotImplementedError
        if (
            media_type == MediaType.PODCAST
            and ProviderFeature.FAVORITE_PODCASTS_EDIT in self.supported_features
        ):
            raise NotImplementedError

    async def add_playlist_tracks(self, prov_playlist_id: str, prov_track_ids: list[str]) -> None:
        """
        Add track(s) to playlist.

        Only called if provider supports ProviderFeature.PLAYLIST_TRACKS_EDIT.
        """
        raise NotImplementedError

    async def remove_playlist_tracks(
        self, prov_playlist_id: str, positions_to_remove: tuple[int, ...]
    ) -> None:
        """
        Remove track(s) from playlist.

        Only called if provider supports ProviderFeature.PLAYLIST_TRACKS_EDIT.
        """
        raise NotImplementedError

    async def forget_playlist_tracks(self, prov_playlist_id: str) -> None:
        """
        Drop what the provider keeps of a playlist's tracks, so the next read fetches them anew.

        Called once Music Assistant changed the playlist. The default drops what use_cache
        keeps of get_playlist_tracks; override it when the provider keeps them another way.

        :param prov_playlist_id: The playlist id on the provider.
        """
        await forget_cached(self.get_playlist_tracks, prov_playlist_id)

    async def move_playlist_track(
        self, prov_playlist_id: str, from_position: int, to_position: int
    ) -> None:
        """
        Move one track of a playlist to another position.

        Only called if provider supports ProviderFeature.PLAYLIST_TRACKS_MOVE.

        :param prov_playlist_id: The playlist id on the provider.
        :param from_position: The current position of the track, 1-based.
        :param to_position: The position the track ends up at after the move, 1-based.
        :raises InvalidDataError: A position is outside the playlist.
        """
        raise NotImplementedError

    async def move_playlist_tracks(
        self, prov_playlist_id: str, positions: Sequence[int], to_position: int | None = None
    ) -> None:
        """
        Move tracks of a playlist as one block to another position.

        Only called if provider supports ProviderFeature.PLAYLIST_TRACKS_MOVE. The moved tracks
        keep their order. Override it when the provider can move several tracks in one call.

        :param prov_playlist_id: The playlist id on the provider.
        :param positions: The current positions of the tracks, 1-based.
        :param to_position: The position the block's first track ends up at, 1-based. None
            moves the tracks to the end of the playlist.
        :raises InvalidDataError: A position is outside the playlist, or the block does not fit.
        """
        # replay the block as single moves, which every provider with the feature implements.
        # The listing can leave out entries it cannot resolve while keeping the positions of
        # the others, so the highest listed position bounds the playlist too. Entries left out
        # after the last listed track stay unknown, and "the end" is then after that track.
        length = 0
        page = 0
        while page_items := await self.get_playlist_tracks(prov_playlist_id, page=page):
            length = max(length + len(page_items), *(item.position or 0 for item in page_items))
            page += 1
        if to_position is None:
            to_position = length - len(positions) + 1
        for from_position, step_to_position in playlist_block_move_steps(
            length, positions, to_position
        ):
            await self.move_playlist_track(prov_playlist_id, from_position, step_to_position)

    async def create_playlist(self, name: str, media_types: set[MediaType]) -> Playlist:
        """
        Create a new playlist on provider with given name and targeting media_types.

        Only called if provider supports ProviderFeature.PLAYLIST_CREATE.
        """
        raise NotImplementedError

    async def get_similar_tracks(self, prov_track_id: str, limit: int = 25) -> list[Track]:
        """
        Retrieve a dynamic list of similar tracks based on the provided track.

        Only called if provider supports ProviderFeature.SIMILAR_TRACKS.
        """
        raise NotImplementedError

    async def get_similar_artists(self, prov_artist_id: str, limit: int = 25) -> list[Artist]:
        """
        Retrieve a dynamic list of similar artists based on the provided artist.

        Only called if provider supports ProviderFeature.SIMILAR_ARTISTS.
        """
        raise NotImplementedError

    async def get_track_by_external_id(
        self, external_id: str, external_id_type: ExternalID
    ) -> Track | None:
        """
        Retrieve a track by an external ID (ISRC, MusicBrainz, etc.).

        Return None when the service does not have the track, and raise when it could not
        answer (rate limit, timeout, outage) so it is asked again. Keep the answer, None
        included, for a week with use_cache: an ID the service does not have then costs no
        request the next time.

        :param external_id: The external ID to look up.
        :param external_id_type: The type of the external ID.
        """
        raise NotImplementedError

    async def get_album_by_external_id(
        self, external_id: str, external_id_type: ExternalID
    ) -> Album | None:
        """
        Retrieve an album by an external ID (barcode/UPC, etc.).

        Return None when the service does not have the album, and raise when it could not
        answer (rate limit, timeout, outage) so it is asked again. Keep the answer, None
        included, for a week with use_cache: an ID the service does not have then costs no
        request the next time.

        :param external_id: The external ID to look up.
        :param external_id_type: The type of the external ID.
        """
        raise NotImplementedError

    async def get_artist_by_external_id(
        self, external_id: str, external_id_type: ExternalID
    ) -> Artist | None:
        """
        Retrieve an artist by an external ID (MusicBrainz, etc.).

        Return None when the service does not have the artist, and raise when it could not
        answer (rate limit, timeout, outage) so it is asked again. Keep the answer, None
        included, for a week with use_cache: an ID the service does not have then costs no
        request the next time.

        :param external_id: The external ID to look up.
        :param external_id_type: The type of the external ID.
        """
        raise NotImplementedError

    async def get_resume_position(
        self, item_id: str, media_type: MediaType
    ) -> tuple[bool, int, datetime | None]:
        """
        Get progress (resume point) details for the given Audiobook or Podcast episode.

        This is a separate call from the regular get_item call to ensure the resume position
        is always up-to-date and because a lot providers have this info present on a dedicated
        endpoint.

        Will be called right before playback starts to ensure the resume position is correct.

        Returns a boolean with the fully_played status
        an integer with the resume position in ms,
        and an optional timestamp as datetime giving when this resume position was set
        """
        raise NotImplementedError

    async def get_bookmarks(
        self, media_type: MediaType, prov_item_id: str
    ) -> list[MediaItemBookmark]:
        """
        Get the user's bookmarks of the given audiobook or podcast episode.

        Will only be called if the provider supports ProviderFeature.AUDIOBOOK_BOOKMARKS
        or ProviderFeature.PODCAST_EPISODE_BOOKMARKS for the media type.

        :param media_type: MediaType.AUDIOBOOK or MediaType.PODCAST_EPISODE.
        :param prov_item_id: The id of the item on the provider.
        """
        raise NotImplementedError

    async def set_bookmark(
        self, media_type: MediaType, prov_item_id: str, start: float, name: str
    ) -> None:
        """
        Add a bookmark to the given item, or rename the one at the same start.

        Will only be called if the provider supports ProviderFeature.AUDIOBOOK_BOOKMARKS_EDIT
        or ProviderFeature.PODCAST_EPISODE_BOOKMARKS_EDIT for the media type.

        :param media_type: MediaType.AUDIOBOOK or MediaType.PODCAST_EPISODE.
        :param prov_item_id: The id of the item on the provider.
        :param start: Position of the bookmark in seconds.
        :param name: Name of the bookmark.
        """
        raise NotImplementedError

    async def remove_bookmark(self, media_type: MediaType, prov_item_id: str, start: float) -> None:
        """
        Remove the bookmark at the given start of the given item.

        Will only be called if the provider supports ProviderFeature.AUDIOBOOK_BOOKMARKS_EDIT
        or ProviderFeature.PODCAST_EPISODE_BOOKMARKS_EDIT for the media type.

        :param media_type: MediaType.AUDIOBOOK or MediaType.PODCAST_EPISODE.
        :param prov_item_id: The id of the item on the provider.
        :param start: Position of the bookmark in seconds.
        """
        raise NotImplementedError

    async def on_stream_started(
        self,
        streamdetails: StreamDetails,
    ) -> None:
        """
        Handle callback when the first audio of given streamdetails reaches a player.

        Called once per playback, so unlike get_stream_details never for a preload.
        A playback that triggers this callback is followed by at least one on_streamed.
        """

    async def on_streamed(
        self,
        streamdetails: StreamDetails,
    ) -> None:
        """
        Handle callback when given streamdetails completed streaming.

        To get the number of seconds streamed, see streamdetails.seconds_streamed.
        To get the number of seconds seeked/skipped, see streamdetails.seek_position.
        Note that seconds_streamed is the total streamed seconds, so without seeked time.

        NOTE: Due to internal and player buffering,
        this may be called in advance of the actual completion.
        """

    async def on_played(
        self,
        media_type: MediaType,
        prov_item_id: str,
        fully_played: bool,
        position: int,
        media_item: MediaItemType,
        is_playing: bool = False,
    ) -> None:
        """
        Handle callback when a (playable) media item has been played.

        This is called by the Queue controller when;
            - a track has been fully played
            - a track has been stopped (or skipped) after being played
            - every 30s when a track is playing

        Fully played is True when the track has been played to the end.

        Position is the last known position of the track in seconds, to sync resume state.
        When fully_played is set to false and position is 0,
        the user marked the item as unplayed in the UI.

        media_item is the full media item details of the played/playing track.

        is_playing is True when the track is currently playing.
        """

    async def on_played_batch(self, reports: list[PlayReport]) -> None:
        """
        Handle callback when a user marked several items as played or unplayed at once.

        Override it if the service takes several items in one request. By default each item
        is handed to `on_played`, up to `play_report_limit` of them.

        :param reports: The marked items, the ones to report first at the start.
        """
        if type(self).on_played is MusicProvider.on_played:
            return
        for report in reports[: self.play_report_limit]:
            await asyncio.sleep(0)
            try:
                await self.on_played(
                    media_type=report.media_item.media_type,
                    prov_item_id=report.prov_item_id,
                    fully_played=report.fully_played,
                    position=report.position,
                    media_item=report.media_item,
                )
            except (
                LoginFailed,
                ProviderUnavailableError,
                ResourceTemporarilyUnavailable,
                RetriesExhausted,
                TimeoutError,
                aiohttp.ClientConnectionError,
            ):
                # the other items would fail for the same reason
                raise
            except Exception as err:  # noqa: BLE001
                message = (
                    f"Unable to report the play of {report.media_item.name}: "
                    f"{describe_sync_error(err)}"
                )
                self.logger.warning(message)
                report_current_task_failure(message)
        if self.play_report_limit and len(reports) > self.play_report_limit:
            message = (
                f"Only the first {self.play_report_limit} of {len(reports)} items were "
                f"reported to {self.name}"
            )
            self.logger.warning(message)
            report_current_task_failure(message)

    async def on_playback_progress(
        self,
        report: MediaItemPlaybackProgressReport,
        prov_item_id: str,
        state: PlaybackState,
    ) -> None:
        """
        Handle callback when the playback of an item this provider streamed progresses.

        Meant for reporting playback back to the provider's own service, such as the device
        and position a service shows as playing now. Called only on the provider instance
        that streamed the item, and only once a player received audio of it: when it starts,
        pauses, resumes or stops, when the next item starts and every 30s while it plays.

        :param report: The playback progress report; ``player_id`` names the playing player.
        :param prov_item_id: The provider-specific id of the streamed item.
        :param state: PLAYING or PAUSED while the item is current, IDLE once it stopped,
            ended or was skipped.
        """

    async def on_item_updated(self, item: MediaItemType) -> None:
        """
        Handle callback when a library item's metadata has been updated.

        Providers can implement this to sync changes to their own storage
        (e.g. config entries, file tags).

        :param item: The updated library item.
        """

    async def on_track_identified(
        self, prov_track_id: str, identification: TrackIdentification
    ) -> None:
        """
        Handle callback when one of this provider's tracks was identified by its sound.

        Called after an Audio Analysis provider (such as AcoustID) matched the audio of the track
        to a MusicBrainz recording, and after its ids were written to the library track. The
        title and artists of the recording are not applied to the library: a provider that
        trusts them more than what it has itself can use them the next time it reads the track.

        :param prov_track_id: The provider-specific id of the identified track.
        :param identification: The recording the track was identified as.
        """

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:  # noqa: C901, PLR0911, PLR0912
        """
        Browse this provider's items.

        :param path: The path to browse, (e.g. provider_id://artists).
        """
        if ProviderFeature.BROWSE not in self.supported_features:
            # we may NOT use the default implementation if the provider does not support browse
            raise NotImplementedError

        path_parts = path.split("://")[1].split("/")
        subpath = path_parts[0] if len(path_parts) > 0 else None
        sub_subpath = path_parts[1] if len(path_parts) > 1 else None
        # this reference implementation can be overridden with a provider specific approach
        if subpath == "artists":
            if artists := await self.mass.music.artists.library_items(
                provider=self.instance_id,
                summary=False,
            ):
                return artists
            # library items not (yet) synced, fallback to direct retrieval
            return await collect_cooperatively(self.get_library_artists())
        if subpath == "albums":
            if albums := await self.mass.music.albums.library_items(
                provider=self.instance_id,
                summary=False,
            ):
                return albums
            # library items not (yet) synced, fallback to direct retrieval
            return await collect_cooperatively(self.get_library_albums())
        if subpath == "tracks":
            if tracks := await self.mass.music.tracks.library_items(
                provider=self.instance_id,
                summary=False,
            ):
                return tracks
            # library items not (yet) synced, fallback to direct retrieval
            return await collect_cooperatively(self.get_library_tracks())
        if subpath == "radios":
            if radios := await self.mass.music.radio.library_items(
                provider=self.instance_id,
                summary=False,
            ):
                return radios
            # library items not (yet) synced, fallback to direct retrieval
            return await collect_cooperatively(self.get_library_radios())
        if subpath == "playlists":
            if playlists := await self.mass.music.playlists.library_items(
                provider=self.instance_id,
                summary=False,
            ):
                return playlists
            # library items not (yet) synced, fallback to direct retrieval
            return await collect_cooperatively(self.get_library_playlists())
        if subpath == "audiobooks":
            if audiobooks := await self.mass.music.audiobooks.library_items(
                provider=self.instance_id,
                summary=False,
            ):
                return audiobooks
            # library items not (yet) synced, fallback to direct retrieval
            return await collect_cooperatively(self.get_library_audiobooks())
        if subpath == "podcasts":
            if podcasts := await self.mass.music.podcasts.library_items(
                provider=self.instance_id,
                summary=False,
            ):
                return podcasts
            # library items not (yet) synced, fallback to direct retrieval
            return await collect_cooperatively(self.get_library_podcasts())
        if subpath == "sound_effects":
            # sound effects are not library-backed, always retrieve them live
            return await collect_cooperatively(self.get_sound_effects())
        if subpath == "recommendations" and sub_subpath:
            # recommendations contents listing
            return await self.get_recommendation_items(sub_subpath)
        if subpath == "recommendations":
            # Main recommendations listing
            result: list[BrowseFolder] = []
            recommendations = await self.get_recommendations()
            for rec in recommendations:
                result.append(
                    BrowseFolder(
                        item_id=rec.item_id,
                        provider=self.instance_id,
                        name=rec.name,
                        is_playable=rec.is_playable,
                        image=rec.image,
                        path=f"{path}/{rec.item_id}",
                    )
                )
            return result

        if subpath:
            # unknown path
            msg = "Invalid subpath"
            raise KeyError(msg)

        # no subpath: return main listing
        # artists, albums and playlists folders are not playable: playing one would fetch
        # the tracks of every item in the library, one request each
        folders: list[BrowseFolder] = []
        if ProviderFeature.LIBRARY_ARTISTS in self.supported_features:
            folders.append(
                BrowseFolder(
                    item_id="artists",
                    provider=self.instance_id,
                    path=path + "artists",
                    name="",
                    translation_key="artists",
                )
            )
        if ProviderFeature.LIBRARY_ALBUMS in self.supported_features:
            folders.append(
                BrowseFolder(
                    item_id="albums",
                    provider=self.instance_id,
                    path=path + "albums",
                    name="",
                    translation_key="albums",
                )
            )
        if ProviderFeature.LIBRARY_TRACKS in self.supported_features:
            folders.append(
                BrowseFolder(
                    item_id="tracks",
                    provider=self.domain,
                    path=path + "tracks",
                    name="",
                    translation_key="tracks",
                    is_playable=True,
                )
            )
        if ProviderFeature.LIBRARY_PLAYLISTS in self.supported_features:
            folders.append(
                BrowseFolder(
                    item_id="playlists",
                    provider=self.instance_id,
                    path=path + "playlists",
                    name="",
                    translation_key="playlists",
                )
            )
        if ProviderFeature.LIBRARY_RADIOS in self.supported_features:
            folders.append(
                BrowseFolder(
                    item_id="radios",
                    provider=self.instance_id,
                    path=path + "radios",
                    name="",
                    translation_key="radios",
                )
            )
        if ProviderFeature.LIBRARY_AUDIOBOOKS in self.supported_features:
            folders.append(
                BrowseFolder(
                    item_id="audiobooks",
                    provider=self.instance_id,
                    path=path + "audiobooks",
                    name="",
                    translation_key="audiobooks",
                )
            )
        if ProviderFeature.LIBRARY_PODCASTS in self.supported_features:
            folders.append(
                BrowseFolder(
                    item_id="podcasts",
                    provider=self.instance_id,
                    path=path + "podcasts",
                    name="",
                    translation_key="podcasts",
                )
            )
        if ProviderFeature.SOUND_EFFECTS in self.supported_features:
            folders.append(
                BrowseFolder(
                    item_id="sound_effects",
                    provider=self.instance_id,
                    path=path + "sound_effects",
                    name="",
                    translation_key="sound_effects",
                )
            )
        if ProviderFeature.RECOMMENDATIONS in self.supported_features:
            folders.append(
                BrowseFolder(
                    item_id="recommendations",
                    provider=self.instance_id,
                    path=path + "recommendations",
                    name="",
                    translation_key="recommendations",
                )
            )
        if len(folders) == 1:
            # only one level, return the items directly
            return await self.browse(folders[0].path)
        return folders

    async def get_album_versions(self, prov_album_id: str) -> list[Album]:
        """
        Get other versions of the provided album.

        This should only be implemented if search alone is insufficient to get
        all variants of an album.

        Will only be called if ProviderFeature.ALBUM_VERSIONS is declared.
        """
        if ProviderFeature.ALBUM_VERSIONS in self.supported_features:
            raise NotImplementedError
        return []

    async def get_library_sync_marker(self, media_type: MediaType) -> str | None:
        """
        Return a marker of the library listing of the given media type.

        Implement this to let a scheduled library sync skip a media type whose listing did not
        change since its last complete sync. The marker must be cheap to get (a request or two)
        and change whenever the listing changes, for example its total combined with the id of
        the newest item. A full sync still runs at least once a week, for changes a marker
        cannot see.
        Give no marker for a media type whose items change while the listing stays the same,
        such as the tracks of a playlist or the episode count of a podcast, unless the marker
        covers those changes.

        :param media_type: The media type of the library listing.
        :return: The marker, or None when the provider cannot tell a change cheaply, which makes
            every run a full sync.
        """
        return None

    async def sync_library(self, media_type: MediaType) -> None:
        """
        Run library sync for this provider.

        :param media_type: The media type to sync.
        :raises NothingToSync: When a scheduled run finds the library sync marker unchanged
            since the last complete sync.
        """
        marker = await self._fetch_library_sync_marker(media_type)
        state_key = f"library_sync_state.{media_type.value}"
        task = get_current_task()
        started_by_user = task is not None and task.last_run_user_id is not None
        state = (
            await self.mass.cache.get(state_key, provider=self.instance_id)
            if marker is not None
            else None
        )
        if (
            state
            and not started_by_user
            and state["marker"] == marker
            and time.time() - state["full_sync_at"] < LIBRARY_FULL_SYNC_INTERVAL
        ):
            raise NothingToSync
        # the stored marker stands for the last complete run, which this run replaces
        await self.mass.cache.delete(state_key, provider=self.instance_id)
        sync_state = SyncRunState()
        token = SYNC_RUN_STATE.set(sync_state)
        try:
            await self._run_library_sync(media_type)
        finally:
            SYNC_RUN_STATE.reset(token)
        failed_items = sync_state.failed_items
        # an unidentified failure cannot be compared with the next run's, and this many
        # failures mean the run broke down rather than a few bad items
        if marker is None or None in failed_items or len(failed_items) > MAX_LOGGED_SYNC_FAILURES:
            return
        failed_item_refs = sorted(filter(None, failed_items))
        # a failure seen once may heal by itself (a service that rate limits), so its run
        # stores no marker and the next run tries the item again; a failure that repeats is
        # a bad item, which does not stop the following runs from skipping
        store_marker = not failed_item_refs or (
            state is not None and state.get("failed_items") == failed_item_refs
        )
        await self.mass.cache.set(
            key=state_key,
            data={
                "marker": marker if store_marker else None,
                "full_sync_at": time.time(),
                "failed_items": failed_item_refs,
            },
            # kept past the weekly full sync, which compares its failed items with these
            expiration=2 * LIBRARY_FULL_SYNC_INTERVAL,
            provider=self.instance_id,
        )

    def report_skipped_sync_item(
        self, media_type: MediaType, item_id: str | None, err: Exception
    ) -> None:
        """
        Report a library item that was dropped while listing this provider's library.

        Call this from a get_library_*() generator whenever it swallows an error instead of
        yielding the item, so the failure is reported on the sync task rather than the item
        looking like it was removed at the provider.

        :param media_type: Media type of the skipped item.
        :param item_id: The provider item id of the skipped item, which keeps that single item
            out of this sync's deletion pass. Pass None if the item cannot be identified, which
            holds back the deletion pass for the entire run instead.
        :param err: The error that made the item unusable.
        :raises Exception: If this provider declared the error unskippable, so that its own
            error handling can act on it instead of the item being skipped.
        """
        self._handle_sync_item_failure(media_type, item_id, err)
        state = sync_run_state()
        if item_id:
            state.skipped_item_ids.setdefault(media_type, set()).add(item_id)
        else:
            state.incomplete_media_types.add(media_type)

    def library_sync_album_tracks_enabled(self) -> bool:
        """Return whether all tracks of an album should be imported into the library."""
        return bool(
            self.config.get_value(
                CONF_ENTRY_LIBRARY_SYNC_ALBUM_TRACKS.key,
                CONF_ENTRY_LIBRARY_SYNC_ALBUM_TRACKS.default_value,
            )
        )

    async def import_album_tracks(self, prov_album_id: str, album: Album | None = None) -> None:
        """
        Import all tracks of the given (provider) album into the Music Assistant library.

        :param prov_album_id: The provider item id of the album.
        :param album: The album the tracks belong to.
            Fetched from the provider when not given.
        """
        self.logger.debug(
            "Importing Album Tracks into the Music Assistant library for album %s.",
            album.name if album else prov_album_id,
        )
        prov_tracks = await self.get_album_tracks(prov_album_id)
        # some providers leave the (redundant) album off the tracks in an album listing.
        # without it the track is stored unfiled, so resolve it once for the whole import.
        if album is None and any(prov_track.album is None for prov_track in prov_tracks):
            with suppress(MusicAssistantError, NotImplementedError):
                album = await self.get_album(prov_album_id)
        album_mapping = ItemMapping.from_item(album) if album else None
        for item_count, prov_track in enumerate(prov_tracks, start=1):
            self._update_sync_task_item_status(MediaType.TRACK, item_count, prov_track.name)
            try:
                if prov_track.album is None and album_mapping is not None:
                    prov_track.album = album_mapping
                sync_details = cast(
                    "TrackSyncDetails | None",
                    await self.mass.music.tracks.get_library_item_sync_details(
                        prov_track.provider_mappings,
                    ),
                )
                # batch all writes for this item into a single commit
                async with self.mass.music.database.deferred_commit():
                    if not sync_details:
                        # add item to the library
                        for prov_map in prov_track.provider_mappings:
                            prov_map.in_library = True
                        library_track = await self.mass.music.tracks.add_item_to_library(prov_track)
                        db_id = int(library_track.item_id)
                    elif (
                        not self._check_provider_mappings(sync_details, prov_track, True)
                        # existing library track but provider mapping doesn't match
                        # or backfill a missing album(_tracks) link for existing tracks
                        or (prov_track.album and not sync_details.has_album)
                    ):
                        library_track = await self.mass.music.tracks.update_item_in_library(
                            sync_details.item_id, prov_track
                        )
                        db_id = int(library_track.item_id)
                    else:
                        db_id = sync_details.item_id
                    fallback_genres = (
                        set(prov_track.metadata.genres)
                        if prov_track.metadata and prov_track.metadata.genres
                        else None
                    )
                    await self._sync_item_genres(
                        MediaType.TRACK,
                        prov_track.item_id,
                        db_id,
                        fallback_genres,
                    )
                await asyncio.sleep(0)  # yield to eventloop
            except Exception as err:  # noqa: BLE001 - one bad item must not stop the sync
                self._handle_sync_item_failure(MediaType.TRACK, prov_track.uri, err)

    # DO NOT OVERRIDE BELOW

    def get_default_library_sync_schedule(self, media_type: MediaType) -> TaskSchedule:
        """Return the default recurring schedule for library sync tasks of this provider."""
        if not self.mass.music.library_supported(self, media_type):
            raise UnsupportedFeaturedException(
                f"Library sync is not supported for {media_type} on {self.instance_id}"
            )
        # a streaming service is asked daily to keep its requests down
        return TaskSchedule.hourly(every=24 if self.is_streaming_provider else 12)

    def library_sync_deletions_enabled(self) -> bool:
        """Return if Library sync deletions is enabled for this provider."""
        conf_value = self.config.get_value(
            CONF_ENTRY_LIBRARY_SYNC_DELETIONS.key, CONF_ENTRY_LIBRARY_SYNC_DELETIONS.default_value
        )
        return bool(conf_value)

    async def library_tracks_are_user_likes(self) -> bool:
        """
        Return True when the library tracks of this source are the likes of the one person it has.

        That is a service whose library tracks are its likes, on an account with an owner or
        on the account of a home where it serves a single person; service users such as the
        Home Assistant system user do not count. An account several people share holds the
        likes of none of them.
        """
        if not self.library_tracks_are_likes:
            return False
        people = await self.mass.music.favorites.user_ids_of_source(
            self.instance_id, people_only=True
        )
        return len(people) == 1

    async def list_library_track(self, library_track_id: int, prov_track_id: str) -> None:
        """
        Handle a track that was just added to this source's library, as the next sync would.

        The track joins the last library listing and its mapping on this source is in the
        library, so a removal before the next sync is handled as that of any listed track.
        Before the first listing there is no listing to join.

        :param library_track_id: Library (database) id of the track.
        :param prov_track_id: The track's item id on this source.
        """
        prev_listing = await self.mass.cache.get(
            key=MediaType.TRACK.value,
            provider=self.instance_id,
            category=CACHE_CATEGORY_PREV_LIBRARY_IDS,
        )
        if prev_listing is not None and library_track_id not in prev_listing:
            await self.mass.cache.set(
                key=MediaType.TRACK.value,
                data=[*prev_listing, library_track_id],
                provider=self.instance_id,
                category=CACHE_CATEGORY_PREV_LIBRARY_IDS,
            )
        library_track = await self.mass.music.tracks.get_library_item(library_track_id)
        mapping = next(
            (
                mapping
                for mapping in library_track.provider_mappings
                if mapping.provider_instance == self.instance_id
                and mapping.item_id == prov_track_id
            ),
            None,
        )
        if mapping and not mapping.in_library:
            mapping.in_library = True
            await self.mass.music.tracks.set_provider_mappings(
                library_track_id, library_track.provider_mappings
            )

    async def unlist_library_track(self, library_track_id: int) -> None:
        """
        Handle a track that was just removed from this source's library, as the next sync would.

        A track of the last library listing leaves that listing, so the next sync sees it as new
        when the service lists it again. With library sync deletions on, it also leaves the
        Music Assistant library for this source. A track that was not listed is left alone.

        :param library_track_id: Library (database) id of the track.
        """
        prev_listing = await self.mass.cache.get(
            key=MediaType.TRACK.value,
            provider=self.instance_id,
            category=CACHE_CATEGORY_PREV_LIBRARY_IDS,
        )
        if not prev_listing or library_track_id not in prev_listing:
            return
        await self.mass.cache.set(
            key=MediaType.TRACK.value,
            data=[db_id for db_id in prev_listing if db_id != library_track_id],
            provider=self.instance_id,
            category=CACHE_CATEGORY_PREV_LIBRARY_IDS,
        )
        if not self.library_sync_deletions_enabled():
            return
        library_track = await self.mass.music.tracks.get_library_item(library_track_id)
        for mapping in library_track.provider_mappings:
            if mapping.provider_instance == self.instance_id:
                mapping.in_library = False
        await self.mass.music.tracks.set_provider_mappings(
            library_track_id, library_track.provider_mappings
        )

    async def iter_playlist_tracks(
        self,
        prov_playlist_id: str,
    ) -> AsyncGenerator[PlaylistPlayableItem]:
        """Iterate playlist tracks for the given provider playlist id."""
        page = 0
        while True:
            tracks = await self.get_playlist_tracks(
                prov_playlist_id,
                page=page,
            )
            if not tracks:
                break
            for track in tracks:
                yield track
            page += 1

    async def _stream_slot_change(self, taking: asyncio.Future[None]) -> None:
        """
        Wait until a slot is granted, a source takes one, or a holder gets audio or fills up.

        :param taking: The wait in line for a slot.
        """
        # registered before anything else runs, so a source that takes a slot in this same
        # loop turn wakes the wait too
        held: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._stream_slot_watches.add(held)
        holder_watches: list[asyncio.Future[Any]] = [
            asyncio.ensure_future(event.wait())
            for holder in self._stream_slot_holders
            for event in (holder.ready, holder.filled_up)
            if not event.is_set()
        ]
        try:
            await asyncio.wait([taking, held, *holder_watches], return_when=asyncio.FIRST_COMPLETED)
        finally:
            self._stream_slot_watches.discard(held)
            held.cancel()
            for watch in holder_watches:
                watch.cancel()

    async def _fetch_library_sync_marker(self, media_type: MediaType) -> str | None:
        """Return the library sync marker of the given media type, None if it is unknown."""
        try:
            marker = await self.get_library_sync_marker(media_type)
        except Exception as err:  # noqa: BLE001 - a failed check must never become a skip
            self.logger.warning(
                "Could not check %s library for changes, running a full sync: %s",
                media_type.value,
                err,
            )
            return None
        if marker is not None and media_type == MediaType.ALBUM:
            # the album tracks setting changes what an album sync imports
            marker = f"{marker}|{self.library_sync_album_tracks_enabled()}"
        elif marker is not None and media_type == MediaType.TRACK and self.library_tracks_are_likes:
            # the likes a track sync records, and who gets them, are part of what it imports
            marker = f"{marker}|likes:{source_owner(self.mass, self.instance_id) or ''}"
        return marker

    async def _run_library_sync(self, media_type: MediaType) -> None:  # noqa: PLR0915
        """Sync the given media type into the library and process its deletions."""
        # this reference implementation may be overridden
        # with a provider specific approach if needed

        if not self.mass.music.library_supported(self, media_type):
            raise UnsupportedFeaturedException("Library sync not supported for this media type")

        sync_state = sync_run_state()
        if media_type == MediaType.ARTIST:
            cur_db_ids = await self._sync_library_artists()
        elif media_type == MediaType.ALBUM:
            cur_db_ids = await self._sync_library_albums()
        elif media_type == MediaType.TRACK:
            cur_db_ids = await self._sync_library_tracks()
        elif media_type == MediaType.PLAYLIST:
            cur_db_ids = await self._sync_library_playlists()
        elif media_type == MediaType.PODCAST:
            cur_db_ids = await self._sync_library_podcasts()
        elif media_type == MediaType.RADIO:
            cur_db_ids = await self._sync_library_radios()
        elif media_type == MediaType.AUDIOBOOK:
            cur_db_ids = await self._sync_library_audiobooks()
        else:
            # this should not happen but catch it anyways
            raise UnsupportedFeaturedException(f"Unexpected media type to sync: {media_type}")

        # process deletions (= no longer in library)
        update_current_task_progress_text("Checking library deletions")
        controller = self.mass.music.get_controller(media_type)
        await self._keep_skipped_items(media_type, cur_db_ids)
        prev_library_items: list[int] | None
        if media_type in sync_state.incomplete_media_types:
            # a skipped item is missing from cur_db_ids just like a deleted one, but it is
            # still in the provider's library, so deleting it would throw away valid content
            if self.library_sync_deletions_enabled():
                summary = f"{sync_state.failures} item(s) could not be synced"
                self.logger.warning("Skipping deletions for %s: %s", self.name, summary)
                report_current_task_failure(f"Deletions skipped: {summary}")
            # merge this run's id's into the stored ones instead of replacing them: that
            # keeps both the deletions this run could not tell apart from its own failures
            # and the items it saw for the first time, so a later complete run finds either
            if prev_library_items := await self.mass.cache.get(
                key=media_type.value,
                provider=self.instance_id,
                category=CACHE_CATEGORY_PREV_LIBRARY_IDS,
            ):
                cur_db_ids.update(prev_library_items)
        elif self.library_sync_deletions_enabled():
            if prev_library_items := await self.mass.cache.get(
                key=media_type.value,
                provider=self.instance_id,
                category=CACHE_CATEGORY_PREV_LIBRARY_IDS,
            ):
                for db_id in prev_library_items:
                    if db_id not in cur_db_ids:
                        try:
                            library_item = await controller.get_library_item(db_id)
                        except MediaNotFoundError:
                            # edge case: the item is (already) removed from MA library as well
                            continue
                        # check if we have other provider-mappings (marked as in-library)
                        remaining_providers_in_library = {
                            x.provider_instance
                            for x in library_item.provider_mappings
                            if x.provider_instance != self.instance_id and x.in_library
                        }
                        if not remaining_providers_in_library and not self.is_streaming_provider:
                            # for non-streaming providers (local files, library-middlemen
                            # like subsonic/jellyfin/plex) an item removed from the provider
                            # is actually gone; fully remove it to avoid dangling records
                            # that stay visible in artist/album views where in_library is
                            # not filtered on
                            await controller.remove_item_from_library(db_id)
                        else:
                            if not remaining_providers_in_library:
                                # the likes came from the sources that no longer hold the
                                # item; a dislike is the user's own and survives
                                await self.mass.music.favorites.clear_likes(media_type, db_id)
                            # unmark this provider mapping as in_library = False
                            # we keep it in the library database so we can keep the metadata
                            for prov_map in library_item.provider_mappings:
                                if prov_map.provider_instance == self.instance_id:
                                    prov_map.in_library = False
                            await controller.set_provider_mappings(
                                db_id, library_item.provider_mappings
                            )
                        await asyncio.sleep(0)  # yield to eventloop
            await self._remove_stale_provider_mappings(media_type, cur_db_ids)
        # store current list of id's in cache so we can track changes
        await self.mass.cache.set(
            key=media_type.value,
            data=list(cur_db_ids),
            provider=self.instance_id,
            category=CACHE_CATEGORY_PREV_LIBRARY_IDS,
        )
        update_current_task_progress_text("Finalizing library sync")

    def _update_sync_task_item_status(
        self, media_type: MediaType, processed_items: int, item_name: str | None = None
    ) -> None:
        """Update task text for the item currently being synced."""
        message = f"Processed {processed_items} {media_type.value}s"
        if item_name:
            message = f"{message}: {item_name}"
        update_current_task_progress_text(message)

    def _handle_sync_item_failure(
        self, media_type: MediaType, item_ref: str | None, err: Exception
    ) -> None:
        """
        Log a non-fatal sync failure and record it on the active background task.

        :raises Exception: If the provider declared this error unskippable, so that its own
            error handling can act on it instead of the item being skipped.
        """
        if isinstance(err, self.unskippable_sync_errors):
            raise err
        state = sync_run_state()
        state.failures += 1
        state.failed_items.add(item_ref or None)
        error_detail = describe_sync_error(err)
        if state.failures <= MAX_LOGGED_SYNC_FAILURES:
            if isinstance(err, MusicAssistantError):
                self.logger.warning(
                    "Skipping sync of %s %s - error details: %s",
                    media_type.value,
                    item_ref,
                    error_detail,
                )
            else:
                # not one of our own errors: usually a provider choking on its own api
                # payload, but the per-item library writes raise the same way, so log the
                # traceback (on debug) to make the actual origin traceable
                self.logger.error(
                    "Skipping sync of %s %s - unexpected error: %s",
                    media_type.value,
                    item_ref,
                    error_detail,
                    exc_info=err if self.logger.isEnabledFor(logging.DEBUG) else None,
                )
        report_current_task_failure(
            f"Failed to sync {media_type.value} {item_ref or '<unknown>'}: {error_detail}"
        )

    async def _keep_skipped_items(self, media_type: MediaType, cur_db_ids: set[int]) -> None:
        """
        Add the library id's of the items the provider skipped to this run's result set.

        A skipped item is still in the provider's library, so leaving it out would let the
        deletion pass read it as removed.
        """
        if not (skipped_item_ids := sorted(sync_run_state().skipped_item_ids.get(media_type, ()))):
            return
        controller = self.mass.music.get_controller(media_type)
        for index in range(0, len(skipped_item_ids), SKIPPED_ITEM_QUERY_LIMIT):
            for library_item in await controller.get_library_items_by_prov_id(
                provider_instance=self.instance_id,
                provider_item_ids=skipped_item_ids[index : index + SKIPPED_ITEM_QUERY_LIMIT],
                limit=SKIPPED_ITEM_QUERY_LIMIT,
            ):
                cur_db_ids.add(int(library_item.item_id))

    def _protect_failed_sync_item(
        self,
        media_type: MediaType,
        provider_item_id: str | None,
        library_item_id: int | None,
        cur_db_ids: set[int],
    ) -> None:
        """Keep a failed item out of this run's deletion pass."""
        if library_item_id is not None:
            cur_db_ids.add(library_item_id)
        elif provider_item_id:
            sync_run_state().skipped_item_ids.setdefault(media_type, set()).add(provider_item_id)
        else:
            sync_run_state().incomplete_media_types.add(media_type)

    def _note_listed_sync_item(self, media_type: MediaType, provider_item_id: str) -> None:
        """Record that the provider listed the given item in its library during this sync."""
        sync_run_state().listed_item_ids.setdefault(media_type, set()).add(provider_item_id)

    async def _remove_stale_provider_mappings(
        self, media_type: MediaType, cur_db_ids: set[int]
    ) -> None:
        """
        Remove this provider's mappings to items it no longer lists in its library.

        :param media_type: Media type that was just synced.
        :param cur_db_ids: Library id's of the items this sync run found on the provider.
        """
        if self.is_streaming_provider:
            # the catalog is larger than the library, so an unlisted item may still exist
            return
        sync_state = sync_run_state()
        listed_item_ids = sync_state.listed_item_ids.get(media_type, set())
        skipped_item_ids = sync_state.skipped_item_ids.get(media_type, set())
        # the library stores provider item id's as text, while a provider may list them as
        # numbers, which would make every one of its mappings look stale
        seen_item_ids = {str(item_id) for item_id in listed_item_ids | skipped_item_ids}
        # replacing a file makes providers like plex hand out a new id, and the library item
        # then keeps the mapping to the deleted item next to the new one, still marked
        # available, so playback fails whenever that one is picked
        stale_mappings: list[tuple[int, str]] = []
        kept_db_ids: set[int] = set()
        async for row in self.mass.music.database.iter_items(
            DB_TABLE_PROVIDER_MAPPINGS,
            {"media_type": media_type.value, "provider_instance": self.instance_id},
        ):
            if row["item_id"] not in cur_db_ids:
                continue
            if row["provider_item_id"] in seen_item_ids:
                kept_db_ids.add(row["item_id"])
            else:
                stale_mappings.append((row["item_id"], row["provider_item_id"]))
        if orphaned_db_ids := {db_id for db_id, _ in stale_mappings} - kept_db_ids:
            # this sync just matched each of these items to an item the provider listed, so
            # losing every mapping means the id's do not compare, not that the items are gone
            self.logger.warning(
                "Not removing stale %s mappings: %s library items would lose every mapping to "
                "this provider, so its item id's do not match the ones in the library",
                media_type.value,
                len(orphaned_db_ids),
            )
            return
        controller = self.mass.music.get_controller(media_type)
        for db_id, provider_item_id in stale_mappings:
            self.logger.debug(
                "Removing mapping %s from %s %s, no longer on the provider",
                provider_item_id,
                media_type.value,
                db_id,
            )
            await controller.remove_provider_mapping(db_id, self.instance_id, provider_item_id)

    async def _sync_item_genres(
        self,
        media_type: MediaType,
        provider_item_id: str,
        library_item_id: int,
        fallback_genres: set[str] | None = None,
    ) -> None:
        try:
            genre_names = await self.get_item_genre_names(media_type, provider_item_id)
        except NotImplementedError:
            if fallback_genres is None:
                return
            genre_names = fallback_genres

        if not await self.mass.music.genres.sync_media_item_genres(
            media_type, library_item_id, set(genre_names)
        ):
            return
        # the genre scan keeps only links whose name is stored on the item, and an item with
        # stored genres no longer inherits genres from its tracks, so store every name
        controller = self.mass.music.get_controller(media_type)
        library_item = await controller.get_library_item(library_item_id)
        stored = set(library_item.metadata.genres or set())
        # the genre scan compares names case-insensitively, so skip names stored in another case
        stored_keys = {name.strip().lower() for name in stored}
        stored |= {
            name.strip()
            for name in genre_names
            if name.strip() and name.strip().lower() not in stored_keys
        }
        await controller.replace_metadata(library_item_id, {"genres": stored})

    async def _sync_library_artists(self) -> set[int]:
        """Sync Library Artists to Music Assistant library."""
        self.logger.debug("Start sync of Artists to Music Assistant library.")
        cur_db_ids: set[int] = set()
        item_count = 0
        async for prov_item in self.get_library_artists():
            item_count += 1
            self._update_sync_task_item_status(MediaType.ARTIST, item_count, prov_item.name)
            self._note_listed_sync_item(MediaType.ARTIST, prov_item.item_id)
            db_id: int | None = None
            try:
                sync_details = await self.mass.music.artists.get_library_item_sync_details(
                    prov_item.provider_mappings,
                )
                db_id = sync_details.item_id if sync_details else None
                # batch all writes for this item into a single commit
                async with self.mass.music.database.deferred_commit():
                    if not sync_details:
                        # add item to the library
                        for prov_map in prov_item.provider_mappings:
                            prov_map.in_library = True
                        library_item = await self.mass.music.artists.add_item_to_library(prov_item)
                        db_id = int(library_item.item_id)
                    elif self._library_item_needs_update(sync_details, prov_item):
                        library_item = await self.mass.music.artists.update_item_in_library(
                            sync_details.item_id, prov_item
                        )
                        db_id = int(library_item.item_id)
                    else:
                        db_id = sync_details.item_id
                    cur_db_ids.add(db_id)
                    if prov_item.favorite is not None:
                        await self.mass.music.favorites.record_from_provider(
                            self.instance_id, MediaType.ARTIST, db_id, prov_item.favorite
                        )
                    fallback_genres = (
                        set(prov_item.metadata.genres)
                        if prov_item.metadata and prov_item.metadata.genres
                        else None
                    )
                    await self._sync_item_genres(
                        MediaType.ARTIST,
                        prov_item.item_id,
                        db_id,
                        fallback_genres,
                    )
                await asyncio.sleep(0)  # yield to eventloop
            except Exception as err:  # noqa: BLE001 - one bad item must not stop the sync
                self._handle_sync_item_failure(MediaType.ARTIST, prov_item.uri, err)
                self._protect_failed_sync_item(
                    MediaType.ARTIST, prov_item.item_id, db_id, cur_db_ids
                )
        return cur_db_ids

    async def _sync_library_albums(self) -> set[int]:
        """Sync Library Albums to Music Assistant library."""
        self.logger.debug("Start sync of Albums to Music Assistant library.")
        cur_db_ids: set[int] = set()
        sync_album_tracks = self.library_sync_album_tracks_enabled()
        item_count = 0
        async for prov_item in self.get_library_albums():
            item_count += 1
            self._update_sync_task_item_status(MediaType.ALBUM, item_count, prov_item.name)
            self._note_listed_sync_item(MediaType.ALBUM, prov_item.item_id)
            db_id: int | None = None
            try:
                sync_details = await self.mass.music.albums.get_library_item_sync_details(
                    prov_item.provider_mappings,
                )
                db_id = sync_details.item_id if sync_details else None
                stored_images: Iterable[MediaItemImage] | None = (
                    sync_details.images if sync_details else None
                )
                # batch all writes for this item into a single commit
                async with self.mass.music.database.deferred_commit():
                    if not sync_details:
                        # add item to the library
                        for prov_map in prov_item.provider_mappings:
                            prov_map.in_library = True
                        library_item = await self.mass.music.albums.add_item_to_library(prov_item)
                        db_id = int(library_item.item_id)
                        stored_images = library_item.metadata.images
                    elif self._library_item_needs_update(sync_details, prov_item):
                        library_item = await self.mass.music.albums.update_item_in_library(
                            sync_details.item_id, prov_item
                        )
                        db_id = int(library_item.item_id)
                    else:
                        db_id = sync_details.item_id
                    cur_db_ids.add(db_id)
                    await self._sync_provider_images(
                        self.mass.music.albums, db_id, stored_images, prov_item
                    )
                    if prov_item.favorite is not None:
                        await self.mass.music.favorites.record_from_provider(
                            self.instance_id, MediaType.ALBUM, db_id, prov_item.favorite
                        )
                    fallback_genres = (
                        set(prov_item.metadata.genres)
                        if prov_item.metadata and prov_item.metadata.genres
                        else None
                    )
                    await self._sync_item_genres(
                        MediaType.ALBUM,
                        prov_item.item_id,
                        db_id,
                        fallback_genres,
                    )
                await asyncio.sleep(0)  # yield to eventloop
            except Exception as err:  # noqa: BLE001 - one bad item must not stop the sync
                self._handle_sync_item_failure(MediaType.ALBUM, prov_item.uri, err)
                self._protect_failed_sync_item(
                    MediaType.ALBUM, prov_item.item_id, db_id, cur_db_ids
                )
                continue
            # optionally add album tracks to library. the album is already collected here,
            # so failing to import its tracks does not make the album result set incomplete
            if sync_album_tracks:
                try:
                    await self.import_album_tracks(prov_item.item_id, prov_item)
                except Exception as err:  # noqa: BLE001 - one bad item must not stop the sync
                    self._handle_sync_item_failure(MediaType.ALBUM, prov_item.uri, err)
        return cur_db_ids

    def _validate_audiobook_author_narrator_types(self, prov_item: Audiobook) -> None:
        """
        Validate of correct artist and artist types.

        If a provider supports artists of type Author or Narrator, they have to be part of an audiobook instance.
        Otherwise only strings are allowed.
        """
        if ArtistType.AUTHOR in self.supported_artist_types and not all(
            (isinstance(author, Artist) and author.artist_type == ArtistType.AUTHOR)
            for author in prov_item.authors
        ):
            raise InvalidDataError(
                f"Provider {self.name} supports ArtistType.AUTHOR, but"
                f" item {prov_item.name} does not exclusively provide Artist instances "
                "with ArtistType.AUTHOR set."
            )
        if ArtistType.NARRATOR in self.supported_artist_types and not all(
            (isinstance(narrator, Artist) and narrator.artist_type == ArtistType.NARRATOR)
            for narrator in prov_item.narrators
        ):
            raise InvalidDataError(
                f"Provider {self.name} supports ArtistType.NARRATOR, but"
                f" item {prov_item.name} does not exclusively provide Artist instances "
                "with ArtistType.NARRATOR set."
            )
        if ArtistType.AUTHOR not in self.supported_artist_types and not all(
            isinstance(author, str) for author in prov_item.authors
        ):
            raise InvalidDataError(
                f"Provider {self.name} does not support artists of type author, but"
                f" item {prov_item.name} does not exclusively provide strings."
            )
        if ArtistType.NARRATOR not in self.supported_artist_types and not all(
            isinstance(narrator, str) for narrator in prov_item.narrators
        ):
            raise InvalidDataError(
                f"Provider {self.name} does not support artists of type narrator, but"
                f" item {prov_item.name} does not exclusively provide strings."
            )

    async def _sync_library_audiobooks(self) -> set[int]:
        """Sync Library Audiobooks to Music Assistant library."""
        self.logger.debug("Start sync of Audiobooks to Music Assistant library.")
        cur_db_ids: set[int] = set()
        item_count = 0
        async for prov_item in self.get_library_audiobooks():
            item_count += 1
            self._update_sync_task_item_status(MediaType.AUDIOBOOK, item_count, prov_item.name)
            self._note_listed_sync_item(MediaType.AUDIOBOOK, prov_item.item_id)
            db_id: int | None = None
            try:
                sync_details = cast(
                    "AudiobookSyncDetails | None",
                    await self.mass.music.audiobooks.get_library_item_sync_details(
                        prov_item.provider_mappings,
                    ),
                )
                db_id = sync_details.item_id if sync_details else None
                self._validate_audiobook_author_narrator_types(prov_item)
                # batch all writes for this item into a single commit
                async with self.mass.music.database.deferred_commit():
                    if not sync_details:
                        # add item to the library
                        for prov_map in prov_item.provider_mappings:
                            prov_map.in_library = True
                        library_item = await self.mass.music.audiobooks.add_item_to_library(
                            prov_item
                        )
                        db_id = int(library_item.item_id)
                    elif (
                        self._library_item_needs_update(sync_details, prov_item)
                        or sync_details.authors_narrators_changed(prov_item)
                        or sync_details.collections_changed(prov_item)
                        or sync_details.resume_point_changed(prov_item)
                    ):
                        library_item = await self.mass.music.audiobooks.update_item_in_library(
                            sync_details.item_id, prov_item
                        )
                        db_id = int(library_item.item_id)
                    else:
                        db_id = sync_details.item_id

                    cur_db_ids.add(db_id)
                    if prov_item.favorite is not None:
                        await self.mass.music.favorites.record_from_provider(
                            self.instance_id, MediaType.AUDIOBOOK, db_id, prov_item.favorite
                        )

                    fallback_genres = (
                        set(prov_item.metadata.genres)
                        if prov_item.metadata and prov_item.metadata.genres
                        else None
                    )
                    await self._sync_item_genres(
                        MediaType.AUDIOBOOK,
                        prov_item.item_id,
                        db_id,
                        fallback_genres,
                    )

                await asyncio.sleep(0)  # yield to eventloop
            except Exception as err:  # noqa: BLE001 - one bad item must not stop the sync
                self._handle_sync_item_failure(MediaType.AUDIOBOOK, prov_item.uri, err)
                self._protect_failed_sync_item(
                    MediaType.AUDIOBOOK, prov_item.item_id, db_id, cur_db_ids
                )
        return cur_db_ids

    async def _sync_library_playlists(self) -> set[int]:
        """Sync Library Playlists to Music Assistant library."""
        self.logger.debug("Start sync of Playlists to Music Assistant library.")
        conf_sync_playlist_tracks = self.config.get_value(
            CONF_ENTRY_LIBRARY_SYNC_PLAYLIST_TRACKS.key,
            CONF_ENTRY_LIBRARY_SYNC_PLAYLIST_TRACKS.default_value,
        )
        conf_sync_playlist_tracks = cast("list[str]", conf_sync_playlist_tracks)
        cur_db_ids: set[int] = set()
        item_count = 0
        async for prov_item in self.get_library_playlists():
            item_count += 1
            self._update_sync_task_item_status(MediaType.PLAYLIST, item_count, prov_item.name)
            self._note_listed_sync_item(MediaType.PLAYLIST, prov_item.item_id)
            db_id: int | None = None
            try:
                library_item = await self.mass.music.playlists.get_library_item_by_prov_mappings(
                    prov_item.provider_mappings,
                )
                db_id = int(library_item.item_id) if library_item else None
                # batch all writes for this item into a single commit
                async with self.mass.music.database.deferred_commit():
                    if not library_item:
                        # add item to the library
                        for prov_map in prov_item.provider_mappings:
                            prov_map.in_library = True
                        library_item = await self.mass.music.playlists.add_item_to_library(
                            prov_item
                        )
                    else:
                        if (
                            self._library_item_needs_update(library_item, prov_item)
                            # or the supported mediatypes changed
                            or prov_item.supported_mediatypes != library_item.supported_mediatypes
                        ):
                            library_item = await self.mass.music.playlists.update_item_in_library(
                                library_item.item_id, prov_item
                            )
                        # the provider owns the playlist's name and its own images; the library
                        # item is written back (not the provider item) so locally added data,
                        # such as generated collages and genres, is kept
                        if update := self._playlist_with_provider_details(library_item, prov_item):
                            library_item = await self.mass.music.playlists.update_item_in_library(
                                library_item.item_id, update, overwrite=True
                            )
                    db_id = int(library_item.item_id)
                    cur_db_ids.add(db_id)
                    if prov_item.favorite is not None:
                        await self.mass.music.favorites.record_from_provider(
                            self.instance_id, MediaType.PLAYLIST, db_id, prov_item.favorite
                        )
                await asyncio.sleep(0)  # yield to eventloop
            except Exception as err:  # noqa: BLE001 - one bad item must not stop the sync
                self._handle_sync_item_failure(MediaType.PLAYLIST, prov_item.uri, err)
                self._protect_failed_sync_item(
                    MediaType.PLAYLIST, prov_item.item_id, db_id, cur_db_ids
                )
                continue
            # optionally sync playlist tracks. the playlist is already collected here, so
            # failing on its tracks does not make the playlist result set incomplete
            if (
                prov_item.name in conf_sync_playlist_tracks
                or prov_item.uri in conf_sync_playlist_tracks
            ):
                try:
                    await self._sync_playlist_tracks(prov_item)
                except Exception as err:  # noqa: BLE001 - one bad item must not stop the sync
                    self._handle_sync_item_failure(MediaType.PLAYLIST, prov_item.uri, err)
        return cur_db_ids

    async def _sync_playlist_tracks(self, provider_playlist: Playlist) -> None:
        """Sync Playlist Tracks to Music Assistant library."""
        self.logger.debug(
            "Start sync of Playlist Tracks to Music Assistant library for playlist %s.",
            provider_playlist.name,
        )
        item_count = 0
        async for _prov_track in self.iter_playlist_tracks(provider_playlist.item_id):
            prov_track: PlaylistPlayableItem | Podcast = _prov_track
            item_count += 1
            try:
                if isinstance(_prov_track, PodcastEpisode):
                    # In MA, only full podcasts can be synced to the library
                    prov_track = await self.get_podcast(_prov_track.podcast.item_id)
                self._update_sync_task_item_status(MediaType.TRACK, item_count, prov_track.name)
                controller = self.mass.music.get_controller(prov_track.media_type)
                sync_details = await controller.get_library_item_sync_details(
                    prov_track.provider_mappings,
                )
                # batch all writes for this item into a single commit
                async with self.mass.music.database.deferred_commit():
                    if not sync_details:
                        # add item to the library
                        for prov_map in prov_track.provider_mappings:
                            prov_map.in_library = True
                        library_track = await controller.add_item_to_library(prov_track)  # type: ignore[arg-type]
                        db_id = int(library_track.item_id)
                    elif not self._check_provider_mappings(sync_details, prov_track, True):
                        # existing library track but provider mapping doesn't match
                        library_track = await controller.update_item_in_library(
                            sync_details.item_id,
                            prov_track,  # type: ignore[arg-type]
                        )
                        db_id = int(library_track.item_id)
                    else:
                        db_id = sync_details.item_id
                    fallback_genres = (
                        set(prov_track.metadata.genres)
                        if prov_track.metadata and prov_track.metadata.genres
                        else None
                    )
                    await self._sync_item_genres(
                        prov_track.media_type,
                        prov_track.item_id,
                        db_id,
                        fallback_genres,
                    )
                await asyncio.sleep(0)  # yield to eventloop
            except Exception as err:  # noqa: BLE001 - one bad item must not stop the sync
                self._handle_sync_item_failure(MediaType.TRACK, prov_track.uri, err)

    async def _sync_library_tracks(self) -> set[int]:
        """Sync Library Tracks to Music Assistant library."""
        self.logger.debug("Start sync of Tracks to Music Assistant library.")
        cur_db_ids: set[int] = set()
        item_count = 0
        tracks_are_user_likes = await self.library_tracks_are_user_likes()
        # the tracks of the previous listing of a source whose library tracks are its user's
        # likes; None before its first listing, so a first import never overrides a choice
        prev_listed_ids: set[int] | None = None
        if tracks_are_user_likes:
            prev_listing = await self.mass.cache.get(
                key=MediaType.TRACK.value,
                provider=self.instance_id,
                category=CACHE_CATEGORY_PREV_LIBRARY_IDS,
            )
            prev_listed_ids = set(prev_listing) if prev_listing is not None else None
        async for prov_item in self.get_library_tracks():
            item_count += 1
            self._update_sync_task_item_status(MediaType.TRACK, item_count, prov_item.name)
            self._note_listed_sync_item(MediaType.TRACK, prov_item.item_id)
            db_id: int | None = None
            try:
                sync_details = cast(
                    "TrackSyncDetails | None",
                    await self.mass.music.tracks.get_library_item_sync_details(
                        prov_item.provider_mappings,
                    ),
                )
                db_id = sync_details.item_id if sync_details else None
                stored_images: Iterable[MediaItemImage] | None = (
                    sync_details.images if sync_details else None
                )
                if not sync_details and not prov_item.available:
                    # skip unavailable tracks
                    # TODO: do we want to search for substitutes at this point ?
                    self.logger.debug(
                        "Skipping sync of track %s because it is unavailable",
                        prov_item.uri,
                    )
                    continue
                # batch all writes for this item into a single commit
                async with self.mass.music.database.deferred_commit():
                    if sync_details and await self.mass.music.tracks.detach_retagged_file(
                        sync_details, prov_item
                    ):
                        sync_details = None
                    if not sync_details:
                        # add item to the library
                        for prov_map in prov_item.provider_mappings:
                            prov_map.in_library = True
                        library_item = await self.mass.music.tracks.add_item_to_library(prov_item)
                        db_id = int(library_item.item_id)
                        stored_images = library_item.metadata.images
                    elif (
                        self._library_item_needs_update(sync_details, prov_item)
                        # or backfill a missing album(_tracks) link for existing tracks
                        or (prov_item.album and not sync_details.has_album)
                        # or backfill missing track_artists link(s) for existing tracks
                        or (prov_item.artists and not sync_details.has_artists)
                    ):
                        library_item = await self.mass.music.tracks.update_item_in_library(
                            sync_details.item_id, prov_item
                        )
                        db_id = int(library_item.item_id)
                    else:
                        db_id = sync_details.item_id
                    cur_db_ids.add(db_id)
                    await self._sync_provider_images(
                        self.mass.music.tracks, db_id, stored_images, prov_item
                    )
                    favorite = True if tracks_are_user_likes else prov_item.favorite
                    if favorite and prev_listed_ids is not None and db_id not in prev_listed_ids:
                        # a track new in the listing was liked at the source since the last
                        # sync, which replaces a like the user removed or a dislike
                        await self.mass.music.favorites.replace_from_provider(
                            self.instance_id, MediaType.TRACK, db_id, favorite
                        )
                    elif favorite is not None:
                        await self.mass.music.favorites.record_from_provider(
                            self.instance_id, MediaType.TRACK, db_id, favorite
                        )
                    fallback_genres = (
                        set(prov_item.metadata.genres)
                        if prov_item.metadata and prov_item.metadata.genres
                        else None
                    )
                    await self._sync_item_genres(
                        MediaType.TRACK,
                        prov_item.item_id,
                        db_id,
                        fallback_genres,
                    )
                await asyncio.sleep(0)  # yield to eventloop
            except Exception as err:  # noqa: BLE001 - one bad item must not stop the sync
                self._handle_sync_item_failure(MediaType.TRACK, prov_item.uri, err)
                self._protect_failed_sync_item(
                    MediaType.TRACK, prov_item.item_id, db_id, cur_db_ids
                )
        return cur_db_ids

    async def _sync_library_podcasts(self) -> set[int]:
        """Sync Library Podcasts to Music Assistant library."""
        # imported here: the music controller package imports this module
        from music_assistant.controllers.music.listing_cache import (  # noqa: PLC0415
            invalidate_listings,
        )

        self.logger.debug("Start sync of Podcasts to Music Assistant library.")
        cur_db_ids: set[int] = set()
        item_count = 0
        async for prov_item in self.get_library_podcasts():
            item_count += 1
            self._update_sync_task_item_status(MediaType.PODCAST, item_count, prov_item.name)
            self._note_listed_sync_item(MediaType.PODCAST, prov_item.item_id)
            db_id: int | None = None
            try:
                sync_details = cast(
                    "PodcastSyncDetails | None",
                    await self.mass.music.podcasts.get_library_item_sync_details(
                        prov_item.provider_mappings,
                    ),
                )
                db_id = sync_details.item_id if sync_details else None
                # the service's episode count changed
                episode_count_changed = (
                    sync_details is not None
                    and self.mass.music.podcasts.episode_count_to_store(
                        sync_details.total_episodes,
                        prov_item.total_episodes,
                        sync_details.provider_mappings,
                    )
                    != sync_details.total_episodes
                )
                # batch all writes for this item into a single commit
                async with self.mass.music.database.deferred_commit():
                    if not sync_details:
                        # add item to the library
                        for prov_map in prov_item.provider_mappings:
                            prov_map.in_library = True
                        library_item = await self.mass.music.podcasts.add_item_to_library(prov_item)
                        db_id = int(library_item.item_id)
                    elif (
                        self._library_item_needs_update(sync_details, prov_item)
                        # the genre scan drops any genre link missing from the saved
                        # genres, so new provider genres must be saved to keep their links
                        or not set(prov_item.metadata.genres or ()) <= sync_details.genres
                        or episode_count_changed
                    ):
                        library_item = await self.mass.music.podcasts.update_item_in_library(
                            sync_details.item_id, prov_item
                        )
                        db_id = int(library_item.item_id)
                    else:
                        db_id = sync_details.item_id
                    cur_db_ids.add(db_id)
                    if prov_item.favorite is not None:
                        await self.mass.music.favorites.record_from_provider(
                            self.instance_id, MediaType.PODCAST, db_id, prov_item.favorite
                        )
                    fallback_genres = (
                        set(prov_item.metadata.genres)
                        if prov_item.metadata and prov_item.metadata.genres
                        else None
                    )
                    await self._sync_item_genres(
                        MediaType.PODCAST,
                        prov_item.item_id,
                        db_id,
                        fallback_genres,
                    )
                # the episode listing is assembled anew, also when the episode count is
                # unchanged: a feed can add an episode and drop another
                await invalidate_listings(self.mass, prov_item)
                await asyncio.sleep(0)  # yield to eventloop
            except Exception as err:  # noqa: BLE001 - one bad item must not stop the sync
                self._handle_sync_item_failure(MediaType.PODCAST, prov_item.uri, err)
                self._protect_failed_sync_item(
                    MediaType.PODCAST, prov_item.item_id, db_id, cur_db_ids
                )
                continue
            # the podcast is already collected here, so a feed that fails to deliver its
            # episodes does not make the podcast result set incomplete
            try:
                # precache podcast episodes; a changed episode count means the provider's
                # own cache of them is outdated
                async with self.mass.cache.handle_refresh(episode_count_changed):
                    async for _ in self.mass.music.podcasts.iter_episodes(str(db_id), "library"):
                        await asyncio.sleep(0)  # yield to eventloop
            except Exception as err:  # noqa: BLE001 - one bad item must not stop the sync
                self._handle_sync_item_failure(MediaType.PODCAST, prov_item.uri, err)
        return cur_db_ids

    async def _sync_library_radios(self) -> set[int]:
        """Sync Library Radios to Music Assistant library."""
        self.logger.debug("Start sync of Radios to Music Assistant library.")
        cur_db_ids: set[int] = set()
        item_count = 0
        async for prov_item in self.get_library_radios():
            item_count += 1
            self._update_sync_task_item_status(MediaType.RADIO, item_count, prov_item.name)
            self._note_listed_sync_item(MediaType.RADIO, prov_item.item_id)
            db_id: int | None = None
            try:
                library_item = await self.mass.music.radio.get_library_item_by_prov_mappings(
                    prov_item.provider_mappings,
                )
                db_id = int(library_item.item_id) if library_item else None
                # batch all writes for this item into a single commit
                async with self.mass.music.database.deferred_commit():
                    if not library_item:
                        # add item to the library
                        for prov_map in prov_item.provider_mappings:
                            prov_map.in_library = True
                        library_item = await self.mass.music.radio.add_item_to_library(prov_item)
                    elif (prov_item.is_dynamic or not prov_item.is_endless) and (
                        prov_item.is_dynamic != library_item.is_dynamic
                        or prov_item.is_endless != library_item.is_endless
                        or prov_item.name != library_item.name
                        or prov_item.metadata.images != library_item.metadata.images
                    ):
                        # a tracklisted station is provider-owned, so it must overwrite:
                        # merging keeps mappings that serve the wrong tracks
                        for prov_map in prov_item.provider_mappings:
                            prov_map.in_library = True  # overwrite re-inserts the rows
                        library_item = await self.mass.music.radio.update_item_in_library(
                            library_item.item_id, prov_item, overwrite=True
                        )
                    elif self._library_item_needs_update(library_item, prov_item) or (
                        (not prov_item.is_dynamic and prov_item.is_endless)
                        and (library_item.is_dynamic or not library_item.is_endless)
                    ):
                        # a station that became a plain stream again is no longer
                        # provider-owned, so merge
                        library_item = await self.mass.music.radio.update_item_in_library(
                            library_item.item_id, prov_item
                        )
                    db_id = int(library_item.item_id)
                    cur_db_ids.add(db_id)
                    if prov_item.favorite is not None:
                        await self.mass.music.favorites.record_from_provider(
                            self.instance_id, MediaType.RADIO, db_id, prov_item.favorite
                        )
                await asyncio.sleep(0)  # yield to eventloop

            except Exception as err:  # noqa: BLE001 - one bad item must not stop the sync
                self._handle_sync_item_failure(MediaType.RADIO, prov_item.uri, err)
                self._protect_failed_sync_item(
                    MediaType.RADIO, prov_item.item_id, db_id, cur_db_ids
                )
        return cur_db_ids

    def _library_item_needs_update(
        self, library_item: MediaItemType | LibraryItemSyncDetails, prov_item: MediaItemType
    ) -> bool:
        """Return True if the library item needs an update from the given provider item."""
        if not self._check_provider_mappings(library_item, prov_item, True):
            # provider mapping doesn't match the library item
            return True
        # the item's date_added changed on the provider
        if prov_item.date_added and library_item.date_added != prov_item.date_added:
            return True
        # the item's rating changed on the provider. An item the provider holds no rating for
        # keeps the stored one, which may be that of another provider
        stored_rating = (
            library_item.metadata.rating
            if isinstance(library_item, MediaItem)
            else library_item.rating
        )
        return prov_item.metadata.rating not in (None, stored_rating)

    async def _sync_provider_images(
        self,
        controller: MediaControllerBase[Any],
        db_id: int,
        stored_images: Iterable[MediaItemImage] | None,
        prov_item: MediaItemType,
    ) -> None:
        """Swap this provider's images stored for a library item for the ones it lists now."""
        # rows stored before the lookup-key phase-out tag images with the domain
        own_providers = (self.instance_id, self.domain)
        prov_images: list[MediaItemImage] = prov_item.metadata.images or []
        if replace_provider_images(stored_images or [], own_providers, prov_images) is not None:
            await controller.replace_provider_images(db_id, own_providers, prov_images)

    def _playlist_with_provider_details(
        self, library_item: Playlist, prov_item: Playlist
    ) -> Playlist | None:
        """
        Return the library playlist updated with the provider's name and images.

        Returns None when there is nothing to update.

        :param library_item: The library playlist, which is updated in place.
        :param prov_item: The same playlist as listed by this provider.
        """
        # rows stored before the lookup-key phase-out tag images with the domain, which for
        # a single-instance provider is its instance id as well
        own_providers = (self.instance_id, self.domain)
        library_images: list[MediaItemImage] = library_item.metadata.images or []
        prov_images: list[MediaItemImage] = prov_item.metadata.images or []
        prov_types = {img.type for img in prov_images}
        # an image type the provider does not supply is kept, so an empty image list from
        # the provider is not taken as a removed cover
        own_images = [
            img
            for img in library_images
            if img.provider in own_providers and img.type in prov_types
        ]
        images_changed = own_images != prov_images
        # an empty list of name params is stored as None
        naming_changed = (
            prov_item.name,
            prov_item.sort_name,
            prov_item.translation_key,
            prov_item.translation_params or None,
        ) != (
            library_item.name,
            library_item.sort_name,
            library_item.translation_key,
            library_item.translation_params or None,
        )
        if not naming_changed and not images_changed:
            return None
        library_item.name = prov_item.name
        library_item.sort_name = prov_item.sort_name
        library_item.translation_key = prov_item.translation_key
        library_item.translation_params = prov_item.translation_params
        if images_changed:
            # the provider's images go first so its cover is the one shown
            library_item.metadata.images = UniqueList(
                [*prov_images, *(img for img in library_images if img not in own_images)]
            )
        return library_item

    def _check_provider_mappings(
        self,
        library_item: MediaItemType | LibraryItemSyncDetails,
        provider_item: MediaItemType,
        in_library: bool,
    ) -> bool:
        """Check if provider mapping(s) are consistent between library and provider items."""
        for provider_mapping in provider_item.provider_mappings:
            if provider_mapping.item_id != provider_item.item_id:
                # this should never happen, but guard against it
                raise MusicAssistantError("Inconsistent provider mapping item_id found")
            if provider_mapping.provider_instance != self.instance_id:
                # this should never happen, but guard against it
                raise MusicAssistantError("Inconsistent provider mapping instance_id found")
            # check if the provider mapping matches the library item
            provider_mapping.in_library = in_library
            library_mapping = next(
                (
                    x
                    for x in library_item.provider_mappings
                    if x.provider_instance == provider_mapping.provider_instance
                    and x.item_id == provider_mapping.item_id
                ),
                None,
            )
            if not library_mapping:
                return False
            if provider_mapping.in_library != library_mapping.in_library:
                # in-library status doesn't match
                return False
            if provider_mapping.is_unique != library_mapping.is_unique:
                # unique status doesn't match
                return False
            # check if the library item has all provider instances mappings
            is_unique = provider_mapping.is_unique or (not self.is_streaming_provider)
            if not is_unique:
                # for streaming providers we need to make sure all provider instances
                # for this domain are represented in the provider mappings
                prov_instances = self.mass.music.get_provider_instances(
                    domain=provider_mapping.provider_domain,
                    return_unavailable=True,
                )
                if len(prov_instances) > 1:
                    # multiple provider instances for this domain exist
                    # make sure the library item has all provider mappings
                    for prov_instance in prov_instances:
                        if not any(
                            x.provider_instance == prov_instance.instance_id
                            and x.item_id == provider_mapping.item_id
                            for x in library_item.provider_mappings
                        ):
                            # missing provider mapping for another instance
                            # the rest of the core logic will take care of adding it
                            # just return False here to trigger that logic
                            return False

            # final check: availability
            return provider_mapping.available == library_mapping.available
        return False
