"""Audiobookshelf (abs) provider for Music Assistant."""

from __future__ import annotations

import asyncio
import functools
import itertools
import time
from collections.abc import AsyncGenerator, Callable, Coroutine, Sequence
from contextlib import suppress
from datetime import datetime
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar, cast

import aioaudiobookshelf as aioabs
import socketio.exceptions
from aioaudiobookshelf.client.session_configuration import (
    SessionConfiguration as AbsSessionConfiguration,
)
from aioaudiobookshelf.exceptions import AbsError, RefreshTokenExpiredError
from aioaudiobookshelf.exceptions import (
    LoginError as AbsLoginError,
)
from aioaudiobookshelf.exceptions import (
    NotFoundError as AbsNotFoundError,
)
from aioaudiobookshelf.exceptions import (
    ServiceUnavailableError as AbsServiceUnavailableError,
)
from aioaudiobookshelf.exceptions import SessionNotFoundError as AbsSessionNotFoundError
from aioaudiobookshelf.exceptions import (
    SessionSyncError as AbsSessionSyncError,
)
from aioaudiobookshelf.exceptions import (
    SessionSyncNotFoundError as AbsSessionSyncNotFoundError,
)
from aioaudiobookshelf.exceptions import (
    UnsupportedServerVersionError as AbsUnsupportedServerVersionError,
)
from aioaudiobookshelf.helpers import MIN_ABS_VERSION
from aioaudiobookshelf.schema.author import AuthorExpanded
from aioaudiobookshelf.schema.calls_items import (
    PlaybackSessionParameters as AbsPlaybackSessionParameters,
)
from aioaudiobookshelf.schema.calls_playlists import (
    CreatePlaylistParameters as AbsCreatePlaylistParameters,
)
from aioaudiobookshelf.schema.calls_playlists import (
    UpdatePlaylistParameters as AbsUpdatePlaylistParameters,
)
from aioaudiobookshelf.schema.calls_session import SyncOpenSessionParameters
from aioaudiobookshelf.schema.library import (
    LibraryItemExpanded,
    LibraryItemExpandedBook,
    LibraryItemExpandedPodcast,
    LibraryItemMinifiedPodcast,
)
from aioaudiobookshelf.schema.library import LibraryItemExpandedBook as AbsLibraryItemExpandedBook
from aioaudiobookshelf.schema.library import (
    LibraryItemExpandedPodcast as AbsLibraryItemExpandedPodcast,
)
from aioaudiobookshelf.schema.library import LibraryMediaType as AbsLibraryMediaType
from aioaudiobookshelf.schema.media_progress import (
    MediaProgress,  # noqa: TC002 - used in @use_cache
)
from aioaudiobookshelf.schema.playlist import PlaylistExpanded as AbsPlaylistExpanded
from aioaudiobookshelf.schema.playlist import PlaylistItem as AbsPlaylistItem
from aioaudiobookshelf.schema.playlist import (
    PlaylistItemExpandedBook as AbsPlaylistItemExpandedBook,
)
from aioaudiobookshelf.schema.playlist import (
    PlaylistItemExpandedPodcast as AbsPlaylistItemExpandedPodcast,
)
from aioaudiobookshelf.schema.session import DeviceInfo as AbsDeviceInfo
from aioaudiobookshelf.schema.session import PlaybackSessionExpanded as AbsPlaybackSessionExpanded
from aioaudiobookshelf.schema.shelf import (
    LibraryItemMinifiedPodcast as ShelfLibraryItemMinifiedPodcast,
)
from aioaudiobookshelf.schema.shelf import (
    ShelfAuthors,
    ShelfBook,
    ShelfEpisode,
    ShelfLibraryItemMinified,
    ShelfPodcast,
    ShelfSeries,
)
from aioaudiobookshelf.schema.shelf import ShelfId as AbsShelfId
from aioaudiobookshelf.schema.shelf import ShelfType as AbsShelfType
from aiohttp import ClientError, hdrs, web
from music_assistant_models.config_entries import (
    ConfigEntry,
    ProviderConfig,
)
from music_assistant_models.enums import (
    ArtistType,
    ConfigEntryType,
    ContentType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import (
    InvalidDataError,
    LoginFailed,
    MediaNotFoundError,
    MusicAssistantError,
    ProviderUnavailableError,
    SetupFailedError,
)
from music_assistant_models.media_items import (
    Artist,
    Audiobook,
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaCollection,
    MediaItemBookmark,
    MediaItemType,
    Playlist,
    Podcast,
    PodcastEpisode,
    UniqueList,
)
from music_assistant_models.media_items.media_item import RecommendationFolder
from music_assistant_models.streamdetails import MultiPartPath, StreamDetails

from music_assistant.constants import (
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    PLAYBACK_REPORT_INTERVAL_SECONDS,
    PlaylistPlayableItem,
)
from music_assistant.controllers.cache import forget_cached, use_cache
from music_assistant.helpers.collections import get_collection_item_id
from music_assistant.helpers.datetime import from_utc_timestamp, utc_timestamp
from music_assistant.helpers.playlists import move_playlist_block
from music_assistant.models.music_provider import MusicProvider
from music_assistant.models.recommendation_payload import RecommendationPayloadMixin
from music_assistant.providers.audiobookshelf.parsers import (
    parse_audiobook,
    parse_author,
    parse_narrator,
    parse_playlist,
    parse_podcast,
    parse_podcast_episode,
)

from .constants import (
    ABS_BROWSE_ITEMS_BOOK_TO_PATH,
    ABS_BROWSE_ITEMS_PODCAST_TO_PATH,
    ABS_SHELF_ID_ICONS,
    ABS_SHELF_ID_TRANSLATION_KEY,
    ABS_SHELF_IDS_ENABLED_BY_DEFAULT,
    AIOHTTP_TIMEOUT,
    CACHE_CATEGORY_LIBRARIES,
    CACHE_KEY_LIBRARIES,
    CONF_API_TOKEN,
    CONF_HIDE_EMPTY_PODCASTS,
    CONF_NEST_SERIES,
    CONF_OLD_TOKEN,
    CONF_URL,
    MEDIA_PROGRESS_CACHE_SECONDS,
    PART_STREAM_CHUNK_SIZE,
    PART_STREAM_HEADERS,
    PART_STREAM_TIMEOUT,
    STREAMDETAILS_EXPIRATION_S,
    USER_UPDATED_DEBOUNCE_SECONDS,
    AbsBrowseItemsBookTranslationKey,
    AbsBrowseItemsPodcastTranslationKey,
    AbsBrowsePaths,
)
from .helpers import (
    LibrariesHelper,
    LibraryHelper,
    NarratorHelper,
    ProgressGuard,
    SeriesHelper,
    SessionHelper,
    get_series_ancestors,
)

if TYPE_CHECKING:
    from aioaudiobookshelf.schema.events_socket import AuthorRemoved, LibraryItemRemoved
    from aioaudiobookshelf.schema.series_books import SeriesBooksMinified
    from aioaudiobookshelf.schema.user import User
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

SUPPORTED_FEATURES = {
    ProviderFeature.LIBRARY_PODCASTS,
    ProviderFeature.LIBRARY_AUDIOBOOKS,
    ProviderFeature.LIBRARY_PLAYLISTS,
    ProviderFeature.LIBRARY_ARTISTS,  # authors/ narrators
    ProviderFeature.BROWSE,
    ProviderFeature.RECOMMENDATIONS,
    ProviderFeature.AUDIOBOOK_BOOKMARKS,
    ProviderFeature.AUDIOBOOK_BOOKMARKS_EDIT,
}


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return Audiobookshelf(mass, manifest, config, SUPPORTED_FEATURES)


M = TypeVar("M", bound=MediaItemType)
R = TypeVar("R")
P = ParamSpec("P")


class Audiobookshelf(RecommendationPayloadMixin, MusicProvider):
    """Audiobookshelf MusicProvider."""

    recommendation_payload_version = "3"  # no token in image urls
    _on_unload_callbacks: list[Callable[[], None]]

    def __init__(
        self,
        mass: MusicAssistant,
        manifest: ProviderManifest,
        config: ProviderConfig,
        supported_features: set[ProviderFeature] | None = None,
    ) -> None:
        """Initialize the Audiobookshelf provider."""
        super().__init__(mass, manifest, config, supported_features)
        self.libraries = LibrariesHelper()
        # library_id -> {narrator name: ABS narrator id}, refreshed on each audiobook sync
        self._narrator_ids: dict[str, dict[str, str]] = {}

    @staticmethod
    def handle_refresh_token(
        method: Callable[P, Coroutine[Any, Any, R]],
    ) -> Callable[P, Coroutine[Any, Any, R]]:
        """Decorate a method to relogin on an expired refresh token and raise mass errors."""

        @functools.wraps(method)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            self = cast("Audiobookshelf", args[0])
            try:
                try:
                    return await method(*args, **kwargs)
                except RefreshTokenExpiredError:
                    self.logger.debug("Refresh token expired. Trying to renew.")
                    await self.reauthenticate()
                    return await method(*args, **kwargs)
            # mass only handles its own errors, e.g. to fall back to another provider
            except AbsNotFoundError as err:
                raise MediaNotFoundError("Item not found on Audiobookshelf.") from err
            except AbsServiceUnavailableError as err:
                raise ProviderUnavailableError("Audiobookshelf is unreachable.") from err
            except AbsLoginError as err:
                raise LoginFailed("Login to Audiobookshelf failed.") from err
            except AbsError as err:
                raise MusicAssistantError(f"Audiobookshelf request failed: {err!r}") from err

        return wrapper

    @staticmethod
    def in_library_item_order(
        method: Callable[P, Coroutine[Any, Any, None]],
    ) -> Callable[P, Coroutine[Any, Any, None]]:
        """Decorate a sync or socket handler writing library items to run in arrival order."""

        @functools.wraps(method)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> None:
            # socket events run as concurrent tasks, also alongside a sync
            async with cast("Audiobookshelf", args[0]).library_item_lock:
                await method(*args, **kwargs)

        return wrapper

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to setup this provider."""
        return (
            ConfigEntry(
                key=CONF_HIDE_EMPTY_PODCASTS,
                type=ConfigEntryType.BOOLEAN,
                required=False,
                advanced=True,
                default_value=False,
            ),
            ConfigEntry(
                key=CONF_NEST_SERIES,
                type=ConfigEntryType.BOOLEAN,
                required=False,
                advanced=True,
                default_value=False,
            ),
        )

    async def handle_async_init(self) -> None:
        """Pass config values to client and initialize."""
        self._on_unload_callbacks: list[Callable[[], None]] = []
        self.sessions: dict[str, SessionHelper] = {}  # key is the mass_item_id
        self.create_session_lock = asyncio.Lock()
        base_url = str(self.get_setup_value(CONF_URL))
        username = str(self.get_setup_value(CONF_USERNAME))
        password = str(self.get_setup_value(CONF_PASSWORD))
        token_old = self.get_setup_value(CONF_OLD_TOKEN)
        token_api = self.get_setup_value(CONF_API_TOKEN)
        verify_ssl = bool(self.get_setup_value(CONF_VERIFY_SSL))
        session_config = AbsSessionConfiguration(
            session=self.mass.http_session,
            url=base_url,
            verify_ssl=verify_ssl,
            logger=self.logger,
            pagination_items_per_page=30,  # audible provider goes with 50 for pagination
            timeout=AIOHTTP_TIMEOUT,
        )
        try:
            if token_api is not None or token_old is not None:
                _token = token_api if token_api is not None else token_old
                session_config.token = str(_token)
                (
                    self._client,
                    self._client_socket,
                ) = await aioabs.get_user_and_socket_client_by_token(session_config=session_config)
            else:
                self._client, self._client_socket = await aioabs.get_user_and_socket_client(
                    session_config=session_config, username=username, password=password
                )
            libraries = await self._client.get_all_libraries()
            # cache user
            abs_user = await self._client.get_my_user()
            self.abs_username = abs_user.username
            self.abs_user_id = abs_user.id_
            # connect the socket last: a failed init is never unloaded, so it would leak
            await self._client_socket.init_client()
        except AbsLoginError as exc:
            raise LoginFailed(
                f"Login to abs instance at {base_url} failed.",
                translation_key="login_failed",
                translation_owner=self.translation_owner,
                translation_args=[base_url],
            ) from exc
        except AbsUnsupportedServerVersionError as exc:
            raise SetupFailedError(
                str(exc),
                translation_key="unsupported_server_version",
                translation_owner=self.translation_owner,
                translation_args=[base_url, ".".join(str(part) for part in MIN_ABS_VERSION)],
            ) from exc
        except (AbsServiceUnavailableError, socketio.exceptions.ConnectionError) as exc:
            # lets mass retry the load once the server is reachable again
            raise ProviderUnavailableError(
                f"Audiobookshelf instance at {base_url} is unreachable."
            ) from exc

        if token_old is not None and token_api is None:
            # Log Message that the old token won't work
            _version = self._client.server_settings.version.split(".")
            if len(_version) >= 2:
                try:
                    major, minor = int(_version[0]), int(_version[1])
                except ValueError:
                    major = minor = 0
                if major >= 2 and minor >= 26:
                    self.logger.warning(
                        """

######## Audiobookshelf API key change #############################################################

Audiobookshelf introduced a new API key system in version 2.26 (JWT).
You are still using a token configured with a previous version of Audiobookshelf,
but you are running version %s. This will stop working in a future Audiobookshelf release.
Please create a non-expiring API Key instead, and update your configuration accordingly.
Refer to the documentation of Audiobookshelf, https://www.audiobookshelf.org/guides/api-keys/
and of Music Assistant https://www.music-assistant.io/music-providers/audiobookshelf/
for more details.

""",
                        self._client.server_settings.version,
                    )

        cached_libraries = await self.mass.cache.get(
            key=CACHE_KEY_LIBRARIES,
            provider=self.instance_id,
            category=CACHE_CATEGORY_LIBRARIES,
            default=None,
        )
        if cached_libraries is None:
            self.libraries = LibrariesHelper()
        else:
            self.libraries = LibrariesHelper.from_dict(cached_libraries)

        if libraries:
            self._sync_library_keys(libraries)

        self.library_item_lock = asyncio.Lock()

        # set socket callbacks
        self._client_socket.set_item_callbacks(
            on_item_added=self._socket_abs_item_changed,
            on_item_updated=self._socket_abs_item_changed,
            on_item_removed=self._socket_abs_item_removed,
            on_items_added=self._socket_abs_item_changed,
            on_items_updated=self._socket_abs_item_changed,
        )

        self._client_socket.set_user_callbacks(
            on_user_updated=self._socket_abs_user_updated,
            on_user_item_progress_updated=self._socket_abs_user_item_progress_updated,
        )

        self._client_socket.set_refresh_token_expired_callback(
            on_refresh_token_expired=self._socket_abs_refresh_token_expired
        )

        self._client_socket.set_playlist_callbacks(
            on_playlist_added=self._socket_abs_playlist_changed,
            on_playlist_updated=self._socket_abs_playlist_changed,
            on_playlist_removed=self._socket_abs_playlist_removed,
        )

        # a new author is added by the book update linking it
        self._client_socket.set_author_callbacks(
            on_author_updated=self._socket_abs_author_updated,
            on_author_removed=self._socket_abs_author_removed,
        )

        # progress guard
        self.progress_guard = ProgressGuard()

        # safe guard reauthentication
        self.reauthenticate_lock = asyncio.Lock()
        self.reauthenticate_last = 0.0

        # safe guard playlist updates
        self.playlist_lock = asyncio.Lock()
        self.playlist_last = 0.0

        # safe guard user updates
        self._pending_user_update: User | None = None
        self._pending_user_update_received_at = 0
        self._user_update_task: asyncio.Task[None] | None = None
        # catch up on progresses changed while mass was offline
        await self._socket_abs_user_updated(abs_user)

        # create close sessions task
        self._close_sessions_task = self.mass.create_task(self._cleanup_open_sessions_loop())

        # register dynamic stream route for audiobook parts
        self._on_unload_callbacks.append(
            self.mass.streams.register_dynamic_route(
                f"/{self.instance_id}_part_stream", self._handle_session_part_request
            )
        )

    async def unload(self, is_removed: bool = False) -> None:
        """
        Handle unload/close of the provider.

        Called when provider is deregistered (e.g. MA exiting or config reloading).
        is_removed will be set to True when the provider is removed from the configuration.
        """
        # first, so no socket callback starts new work during the unload, and a failing
        # logout can't leave the socket reconnecting forever
        await self._client_socket.logout()

        # run the unload chain next: RecommendationPayloadMixin cancels and awaits its
        # payload tasks, so no fetch is still running against the client logging out below
        await super().unload(is_removed)

        # cancel a pending user update, it would outlive the clients it syncs against
        if self._user_update_task:
            self._user_update_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._user_update_task

        # cancel close sessions task, and close remaining
        if self._close_sessions_task:
            self._close_sessions_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._close_sessions_task

        # close the tracked sessions concurrently, so an unreachable server can neither
        # stall nor abort the unload below
        await asyncio.gather(
            *(
                self._client.close_open_session(session_id=x.abs_session_id)
                for x in self.sessions.values()
            ),
            return_exceptions=True,
        )
        self.sessions.clear()
        try:
            await self._client.logout()
        except AbsError as err:
            self.logger.debug("Ignoring error during logout: %s", err)
        for callback in self._on_unload_callbacks:
            callback()

    @property
    def is_streaming_provider(self) -> bool:
        """Return True if the provider is a streaming provider."""
        # For streaming providers return True here but for local file based providers return False.
        return False

    @property
    def supported_features(self) -> set[ProviderFeature]:
        """
        Get supported features.

        ABS supports multiple libraries, but they must be of the same media type. If we only
        have a single library of a media type, mapping the playlist creation is unambiguous.
        """
        features = SUPPORTED_FEATURES.copy()
        if len(self.libraries.audiobooks) > 1 or len(self.libraries.podcasts) > 1:
            return features
        features.add(ProviderFeature.PLAYLIST_TRACKS_EDIT)
        features.add(ProviderFeature.PLAYLIST_TRACKS_MOVE)
        features.add(ProviderFeature.LIBRARY_PLAYLISTS_EDIT)
        if len(self.libraries.audiobooks) == 1:
            features.add(ProviderFeature.PLAYLIST_CREATE_AUDIOBOOKS)
        if len(self.libraries.podcasts) == 1:
            features.add(ProviderFeature.PLAYLIST_CREATE_PODCAST_EPISODES)
        return features

    @property
    def supported_artist_types(self) -> set[ArtistType]:
        """Supported artist types."""
        return {ArtistType.AUTHOR, ArtistType.NARRATOR}

    @property
    def unskippable_sync_errors(self) -> tuple[type[Exception], ...]:
        """Return the errors a library sync must not swallow as an item failure."""
        # handle_refresh_token needs to see this to renew the token and retry
        return (RefreshTokenExpiredError,)

    @handle_refresh_token
    @in_library_item_order
    async def sync_library(self, media_type: MediaType) -> None:
        """Obtain audiobook library ids and podcast library ids."""
        libraries = await self._client.get_all_libraries()
        if len(libraries) == 0:
            self._log_no_libraries()
        series_ancestors: dict[str, dict[str, list[SeriesHelper]]] = {}
        if media_type == MediaType.AUDIOBOOK and self.config.get_value(CONF_NEST_SERIES):
            for library in libraries:
                if library.media_type != AbsLibraryMediaType.BOOK:
                    continue
                series: list[SeriesBooksMinified] = []
                async for response in self._client.get_library_series(library_id=library.id_):
                    series.extend(response.results)
                series_ancestors[library.id_] = get_series_ancestors(series)
        previous = LibrariesHelper.from_dict(self.libraries.to_dict())
        if media_type == MediaType.AUDIOBOOK:
            self.libraries.audiobooks.clear()
            self._narrator_ids.clear()
        elif media_type == MediaType.PODCAST:
            self.libraries.podcasts.clear()
        elif media_type == MediaType.PLAYLIST:
            self.libraries.playlists_audiobooks.clear()
            self.libraries.playlists_podcasts.clear()
        elif media_type == MediaType.ARTIST:
            self.libraries.authors.clear()
            self.libraries.narrators.clear()

        for library in libraries:
            if library.media_type == AbsLibraryMediaType.BOOK and media_type == MediaType.AUDIOBOOK:
                self.libraries.audiobooks[library.id_] = LibraryHelper(
                    name=library.name, series_ancestors=series_ancestors.get(library.id_, {})
                )
            elif (
                library.media_type == AbsLibraryMediaType.PODCAST
                and media_type == MediaType.PODCAST
            ):
                self.libraries.podcasts[library.id_] = LibraryHelper(name=library.name)
            elif media_type == MediaType.PLAYLIST:
                if library.media_type == AbsLibraryMediaType.PODCAST:
                    self.libraries.playlists_podcasts[library.id_] = set()
                if library.media_type == AbsLibraryMediaType.BOOK:
                    self.libraries.playlists_audiobooks[library.id_] = set()
            elif library.media_type == AbsLibraryMediaType.BOOK and media_type == MediaType.ARTIST:
                self.libraries.narrators[library.id_] = set()
                self.libraries.authors[library.id_] = set()

        try:
            await super().sync_library(media_type)
        except BaseException:
            # don't leave the library ids half rebuilt, browse relies on them
            self.libraries = previous
            raise
        await self._cache_set_helper_libraries()

        # update playlog
        requested_at = int(utc_timestamp())
        user = await self._client.get_my_user()
        await self._set_playlog_from_user(user, requested_at)

    async def get_library_artists(self) -> AsyncGenerator[Artist]:
        """Get authors and narrators."""
        libraries = await self._client.get_all_libraries()
        library_ids_audiobook: set[str] = set()
        for library in libraries:
            if library.media_type == AbsLibraryMediaType.BOOK:
                library_ids_audiobook.add(library.id_)
        for book_lib_id in library_ids_audiobook:
            for abs_author in await self._client.get_library_authors(library_id=book_lib_id):
                self.libraries.authors[book_lib_id].add(abs_author.id_)
                yield parse_author(
                    abs_author=abs_author,
                    instance_id=self.instance_id,
                    domain=self.domain,
                    base_url=str(self.get_setup_value(CONF_URL)).rstrip("/"),
                )
            for abs_narrator in await self._client.get_library_narrators(library_id=book_lib_id):
                self.libraries.narrators[book_lib_id].add(abs_narrator.id_)
                yield parse_narrator(
                    abs_narrator=abs_narrator, instance_id=self.instance_id, domain=self.domain
                )

    @handle_refresh_token
    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Get an author or narrator."""
        for library_id, narrator_ids in self.libraries.narrators.items():
            if prov_artist_id in narrator_ids:
                for abs_narrator in await self._client.get_library_narrators(library_id=library_id):
                    if abs_narrator.id_ == prov_artist_id:
                        return parse_narrator(
                            abs_narrator=abs_narrator,
                            instance_id=self.instance_id,
                            domain=self.domain,
                        )

        return parse_author(
            abs_author=await self._client.get_author(author_id=prov_artist_id),
            instance_id=self.instance_id,
            domain=self.domain,
            base_url=str(self.get_setup_value(CONF_URL)).rstrip("/"),
        )

    async def get_library_playlists(self) -> AsyncGenerator[Playlist]:
        """Retrieve playlists from abs."""
        for playlist_dict, media_type in zip(
            [
                self.libraries.playlists_audiobooks,
                self.libraries.playlists_podcasts,
            ],
            [MediaType.AUDIOBOOK, MediaType.PODCAST_EPISODE],
            strict=True,
        ):
            for library_id in playlist_dict:
                async for response in self._client.get_library_playlists(library_id=library_id):
                    if not response.results:
                        break
                    for abs_playlist in response.results:
                        playlist_dict[library_id].add(abs_playlist.id_)
                        yield parse_playlist(
                            abs_playlist=abs_playlist,
                            instance_id=self.instance_id,
                            domain=self.domain,
                            owner=self.abs_username,
                            media_type=media_type,
                        )

    @handle_refresh_token
    async def get_playlist_tracks(
        self, prov_playlist_id: str, page: int = 0
    ) -> list[PlaylistPlayableItem]:
        """Get playlist items."""
        if page > 0:
            # no pages in abs' playlist items api
            return []
        playlist_items: list[PlaylistPlayableItem] = []
        try:
            playlist = await self._client.get_playlist(playlist_id=prov_playlist_id)
        except AbsNotFoundError:
            # this is an edge case - abs deletes the playlist automatically, when
            # the last item is removed, but the frontend then still asks for tracks.
            # Due to our guard, we also block playlist removal via a socket update, so we can
            # do that here
            if ma_playlist := await self.mass.music.get_library_item_by_prov_id(
                media_type=MediaType.PLAYLIST,
                item_id=prov_playlist_id,
                provider_instance_id_or_domain=self.instance_id,
            ):
                self.logger.debug(
                    "Removing a playlist with no tracks from MA library, %s", ma_playlist.name
                )
                await self.mass.music.playlists.remove_item_from_library(ma_playlist.item_id)
            return []
        # the user has the progress of all items, one call instead of one per item
        progresses = {(x.library_item_id, x.episode_id): x for x in await self._media_progress()}
        for item in playlist.items:
            if isinstance(item, AbsPlaylistItemExpandedBook):
                progress = progresses.get((item.library_item.id_, None))
                playlist_items.append(
                    parse_audiobook(
                        abs_audiobook=item.library_item,
                        instance_id=self.instance_id,
                        audiobook_narrators=await self._get_audiobook_narrators(item.library_item),
                        series_ancestors=self._get_series_ancestors(item.library_item.library_id),
                        domain=self.domain,
                        media_progress=progress,
                        base_url=str(self.get_setup_value(CONF_URL)).rstrip("/"),
                    )
                )
            elif isinstance(item, AbsPlaylistItemExpandedPodcast):
                progress = progresses.get((item.library_item.id_, item.episode_id))
                playlist_items.append(
                    parse_podcast_episode(
                        episode=item.episode,
                        prov_podcast_id=item.library_item.id_,
                        prov_podcast_name=item.library_item.media.metadata.title,
                        fallback_episode_cnt=None,
                        instance_id=self.instance_id,
                        domain=self.domain,
                        base_url=str(self.get_setup_value(CONF_URL)).rstrip("/"),
                        media_progress=progress,
                        cover_path=item.library_item.media.cover_path,
                        cover_version=item.library_item.updated_at,
                    )
                )
        for position, playlist_item in enumerate(playlist_items, 1):
            playlist_item.position = position

        return playlist_items

    @handle_refresh_token
    async def create_playlist(self, name: str, media_types: set[MediaType]) -> Playlist:
        """
        Create a playlist in ABS.

        This method may only be called, if we have not more than one library per media item in ABS.
        """
        error_msg = (
            "The ABS provider only supports playlists of _either_ audiobooks, or podcast episodes."
        )
        if len(media_types) != 1:
            raise InvalidDataError(error_msg)
        media_type = next(iter(media_types))
        if media_type == MediaType.AUDIOBOOK:
            library_id = next(iter(self.libraries.audiobooks.keys()))
        elif media_type == MediaType.PODCAST_EPISODE:
            library_id = next(iter(self.libraries.podcasts.keys()))
        else:
            raise InvalidDataError(error_msg)
        async with self.playlist_lock:
            self.playlist_last = time.time()
            abs_playlist = await self._client.create_playlist(
                parameters=AbsCreatePlaylistParameters(name=name, library_id=library_id)
            )
            return parse_playlist(
                abs_playlist=abs_playlist,
                instance_id=self.instance_id,
                domain=self.domain,
                owner=self.abs_username,
                media_type=media_type,
            )

    @handle_refresh_token
    async def add_playlist_tracks(self, prov_playlist_id: str, prov_track_ids: list[str]) -> None:
        """Add items to playlist."""

        def get_playlist_item(ma_id: str) -> AbsPlaylistItem:
            item_ids = ma_id.split(" ")
            abs_item_id = item_ids[0]
            episode_id = item_ids[1] if len(item_ids) == 2 else None
            return AbsPlaylistItem(library_item_id=abs_item_id, episode_id=episode_id)

        abs_items = [get_playlist_item(ma_id) for ma_id in prov_track_ids]
        async with self.playlist_lock:
            self.playlist_last = time.time()
            await self._client.add_item_to_playlist_batch(
                playlist_id=prov_playlist_id, items=abs_items
            )

    @handle_refresh_token
    async def remove_playlist_tracks(
        self, prov_playlist_id: str, positions_to_remove: tuple[int, ...]
    ) -> None:
        """Remove items from playlist."""
        try:
            abs_playlist = await self._client.get_playlist(playlist_id=prov_playlist_id)
        except AbsNotFoundError:
            return
        items_to_remove: list[AbsPlaylistItem] = []
        for position, item in enumerate(abs_playlist.items, 1):
            if position in positions_to_remove:
                items_to_remove.append(
                    AbsPlaylistItem(
                        library_item_id=item.library_item_id, episode_id=item.episode_id
                    )
                )
        if items_to_remove:
            async with self.playlist_lock:
                self.playlist_last = time.time()
                await self._client.remove_item_from_playlist_batch(
                    playlist_id=prov_playlist_id, items=items_to_remove
                )

    async def move_playlist_track(
        self, prov_playlist_id: str, from_position: int, to_position: int
    ) -> None:
        """Move one item of the playlist to another position (both 1-based)."""
        await self.move_playlist_tracks(prov_playlist_id, [from_position], to_position)

    @handle_refresh_token
    async def move_playlist_tracks(
        self, prov_playlist_id: str, positions: Sequence[int], to_position: int | None = None
    ) -> None:
        """Move items of the playlist as one block to another position (all 1-based)."""
        abs_playlist = await self._client.get_playlist(playlist_id=prov_playlist_id)
        items = [
            AbsPlaylistItem(library_item_id=item.library_item_id, episode_id=item.episode_id)
            for item in abs_playlist.items
        ]
        if to_position is None:
            to_position = len(items) - len(positions) + 1
        # abs reorders by writing back the full list of items
        items = move_playlist_block(items, positions, to_position)
        async with self.playlist_lock:
            self.playlist_last = time.time()
            await self._client.update_playlist(
                playlist_id=prov_playlist_id,
                parameters=AbsUpdatePlaylistParameters(name=abs_playlist.name, items=items),
            )

    @handle_refresh_token
    async def library_remove(self, prov_item_id: str, media_type: MediaType) -> bool:
        """Remove item from ABS."""
        if media_type != MediaType.PLAYLIST:
            raise InvalidDataError(
                "Library remove is only implemented for playlists in the Audiobookshelf provider."
            )
        async with self.playlist_lock:
            self.playlist_last = time.time()
            with suppress(AbsNotFoundError):
                # suppress due to edge case in add_library_tracks
                await self._client.delete_playlist(playlist_id=prov_item_id)
            return True

    @handle_refresh_token
    async def library_add(self, item: MediaItemType) -> bool:
        """
        Add library item.

        This method is only called, if this item in question is not part of your library
        yet, e.g. a "top 500 mix playlist". This doesn't exist in ABS.
        """
        self.logger.error(
            "The library_add is not implemented on the ABS provider. Please reach out to us, "
            "should you see this message in your log."
        )
        return False

    async def get_library_podcasts(self) -> AsyncGenerator[Podcast]:
        """
        Retrieve library/subscribed podcasts from the provider.

        Minified podcast information is enough.
        """
        for pod_lib_id in self.libraries.podcasts:
            async for response in self._client.get_library_items(library_id=pod_lib_id):
                if not response.results:
                    break
                podcast_ids = [x.id_ for x in response.results]
                # store uuids
                self.libraries.podcasts[pod_lib_id].item_ids.update(podcast_ids)
                for podcast_minified in response.results:
                    assert isinstance(podcast_minified, LibraryItemMinifiedPodcast)
                    mass_podcast = parse_podcast(
                        abs_podcast=podcast_minified,
                        instance_id=self.instance_id,
                        domain=self.domain,
                        base_url=str(self.get_setup_value(CONF_URL)).rstrip("/"),
                    )
                    if (
                        bool(self.config.get_value(CONF_HIDE_EMPTY_PODCASTS))
                        and mass_podcast.total_episodes == 0
                    ):
                        continue
                    yield mass_podcast

    async def get_recommendations(self) -> list[RecommendationFolder]:
        """Get the available recommendation rows, without items."""
        if len(self.libraries.audiobooks) + len(self.libraries.podcasts) == 0:
            self._log_no_libraries()
            return []
        rows = await self._recommendation_rows_from_payload()
        rows.append(self._browse_recommendation_row())
        return rows

    async def get_recommendation_items(
        self, item_id: str
    ) -> UniqueList[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Get the items for a single recommendation row.

        :param item_id: The item_id of the row, as returned by get_recommendations.
        """
        if item_id == "browse":
            return self._browse_recommendation_items()
        return await self._recommendation_items_from_payload(item_id)

    @handle_refresh_token
    async def get_bookmarks(
        self, media_type: MediaType, prov_item_id: str
    ) -> list[MediaItemBookmark]:
        """Get the user's bookmarks of the given audiobook."""
        # the user payload carries the bookmarks of every abs version, /me/bookmarks/:id not
        user = await self._client.get_my_user()
        return [
            MediaItemBookmark(
                name=bookmark.title,
                start=bookmark.time,
                provider_instance=self.instance_id,
                item_id=prov_item_id,
            )
            for bookmark in user.bookmarks
            if bookmark.library_item_id == prov_item_id
        ]

    @handle_refresh_token
    async def set_bookmark(
        self, media_type: MediaType, prov_item_id: str, start: float, name: str
    ) -> None:
        """Add a bookmark to the given audiobook, or rename the one at the same start."""
        await self._client.create_my_bookmark(item_id=prov_item_id, time=start, title=name)

    @handle_refresh_token
    async def remove_bookmark(self, media_type: MediaType, prov_item_id: str, start: float) -> None:
        """Remove the bookmark at the given start of the given audiobook."""
        await self._client.remove_my_bookmark(item_id=prov_item_id, time=start)

    @handle_refresh_token
    async def get_podcast(self, prov_podcast_id: str) -> Podcast:
        """Get single podcast."""
        abs_podcast = await self._get_abs_expanded_podcast(prov_podcast_id=prov_podcast_id)
        return parse_podcast(
            abs_podcast=abs_podcast,
            instance_id=self.instance_id,
            domain=self.domain,
            base_url=str(self.get_setup_value(CONF_URL)).rstrip("/"),
        )

    async def get_podcast_episodes(self, prov_podcast_id: str) -> AsyncGenerator[PodcastEpisode]:
        """
        Get all podcast episodes of podcast.

        Adds progress information.
        """
        abs_podcast = await self._get_abs_expanded_podcast(prov_podcast_id=prov_podcast_id)
        episode_cnt = 1
        # the user has the progress of all media items
        # so we use a single api call here to obtain possibly many
        # progresses for episodes
        abs_progresses = {
            x.episode_id: x
            for x in await self._media_progress()
            if x.episode_id is not None and x.library_item_id == prov_podcast_id
        }
        for abs_episode in abs_podcast.media.episodes:
            progress = abs_progresses.get(abs_episode.id_)
            mass_episode = parse_podcast_episode(
                episode=abs_episode,
                prov_podcast_id=prov_podcast_id,
                prov_podcast_name=abs_podcast.media.metadata.title,
                fallback_episode_cnt=episode_cnt,
                instance_id=self.instance_id,
                domain=self.domain,
                base_url=str(self.get_setup_value(CONF_URL)).rstrip("/"),
                media_progress=progress,
                cover_path=abs_podcast.media.cover_path,
                cover_version=abs_podcast.updated_at,
            )
            yield mass_episode
            episode_cnt += 1

    @handle_refresh_token
    async def get_podcast_episode(
        self, prov_episode_id: str, add_progress: bool = True
    ) -> PodcastEpisode:
        """Get single podcast episode."""
        prov_podcast_id, e_id = prov_episode_id.split(" ")
        abs_podcast = await self._get_abs_expanded_podcast(prov_podcast_id=prov_podcast_id)
        episode_cnt = 1
        for abs_episode in abs_podcast.media.episodes:
            if abs_episode.id_ == e_id:
                progress = None
                if add_progress:
                    progress = await self._client.get_my_media_progress(
                        item_id=prov_podcast_id, episode_id=abs_episode.id_
                    )
                return parse_podcast_episode(
                    episode=abs_episode,
                    prov_podcast_id=prov_podcast_id,
                    prov_podcast_name=abs_podcast.media.metadata.title,
                    fallback_episode_cnt=episode_cnt,
                    instance_id=self.instance_id,
                    domain=self.domain,
                    base_url=str(self.get_setup_value(CONF_URL)).rstrip("/"),
                    media_progress=progress,
                    cover_path=abs_podcast.media.cover_path,
                    cover_version=abs_podcast.updated_at,
                )

            episode_cnt += 1
        raise MediaNotFoundError("Episode not found")

    async def get_library_audiobooks(self) -> AsyncGenerator[Audiobook]:
        """
        Get Audiobook libraries.

        Need expanded version for chapters.
        """
        for book_lib_id in self.libraries.audiobooks:
            async for response in self._client.get_library_items(library_id=book_lib_id):
                if not response.results:
                    break
                book_ids = [x.id_ for x in response.results]
                # store uuids
                self.libraries.audiobooks[book_lib_id].item_ids.update(book_ids)
                # use expanded version for chapters/ caching.
                books_expanded = await self._client.get_library_item_batch_book(item_ids=book_ids)
                for book_expanded in books_expanded:
                    # If the book has no audiofiles, we skip -> ebook only.
                    if len(book_expanded.media.tracks) == 0:
                        continue
                    mass_audiobook = parse_audiobook(
                        abs_audiobook=book_expanded,
                        audiobook_narrators=await self._get_audiobook_narrators(book_expanded),
                        series_ancestors=self._get_series_ancestors(book_lib_id),
                        instance_id=self.instance_id,
                        domain=self.domain,
                        base_url=str(self.get_setup_value(CONF_URL)).rstrip("/"),
                    )
                    yield mass_audiobook

    @handle_refresh_token
    async def get_audiobook(self, prov_audiobook_id: str) -> Audiobook:
        """
        Get a single audiobook.

        Progress is added here.
        """
        progress = await self._client.get_my_media_progress(item_id=prov_audiobook_id)
        abs_audiobook = await self._get_abs_expanded_audiobook(prov_audiobook_id=prov_audiobook_id)
        return parse_audiobook(
            abs_audiobook=abs_audiobook,
            audiobook_narrators=await self._get_audiobook_narrators(abs_audiobook),
            series_ancestors=self._get_series_ancestors(abs_audiobook.library_id),
            instance_id=self.instance_id,
            domain=self.domain,
            base_url=str(self.get_setup_value(CONF_URL)).rstrip("/"),
            media_progress=progress,
        )

    @handle_refresh_token
    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Get stream of item."""
        # We always create a playback session. The default is direct playback.
        # In that case, session.tracks holds the exact same as the audiobook/ podcast.track,
        # so we only use the session to update our progress.
        if media_type in (MediaType.PODCAST_EPISODE, MediaType.AUDIOBOOK):
            session = await self._get_playback_session(mass_item_id=item_id)
            return await self._get_stream_details_session(
                session, item_id=item_id, media_type=media_type
            )
        raise MediaNotFoundError("Stream unknown")

    @handle_refresh_token
    async def get_resume_position(
        self, item_id: str, media_type: MediaType
    ) -> tuple[bool, int, datetime | None]:
        """Return finished:bool, position_ms: int."""
        # do not create a session here, as this method is called outside of stream acquisition
        item_ids = item_id.split(" ")
        abs_item_id = item_ids[0]
        episode_id = item_ids[1] if len(item_ids) == 2 else None
        progress = await self._client.get_my_media_progress(
            item_id=abs_item_id, episode_id=episode_id
        )
        if progress is None:
            # fallback to internal position
            raise NotImplementedError
        # The progress' last_update is in ms epoch
        timestamp = from_utc_timestamp(progress.last_update / 1000) if progress else None
        current_time = progress.current_time if progress.current_time is not None else 0.0
        self.logger.debug(
            "Acquired resume position %s for %s with item_id %s.",
            current_time,
            media_type.value,
            item_id,
        )
        return (
            progress.is_finished,
            int(current_time * 1000),
            timestamp,
        )

    @handle_refresh_token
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
        Update progress in Audiobookshelf.

        In our case media_type may have 3 values:
            - PODCAST
            - PODCAST_EPISODE
            - AUDIOBOOK
        We ignore PODCAST (function is called on adding a podcast with position=None)

        """

        async def _update_by_session(session_helper: SessionHelper, duration: float) -> bool:
            now = time.time()
            time_listened = now - session_helper.last_sync_time
            if time_listened > PLAYBACK_REPORT_INTERVAL_SECONDS * 2 + 10:
                # See player_queues controller, we get an update every 30s, and immediately on pause
                # or play.
                # We reset after two missed updates, as this indicates a trigger after a longer
                # absence and should not count into abs' statistics
                self.logger.debug("Resetting time_listened due to longer absence.")
                time_listened = 0.0
            try:
                await self._client.sync_open_session(
                    session_id=session_helper.abs_session_id,
                    parameters=SyncOpenSessionParameters(
                        current_time=position,
                        time_listened=time_listened,
                        duration=duration,
                    ),
                )
                session_helper.last_sync_time = now
                self.logger.debug("Synced playback session, position %s s.", position)
                return True
            except AbsSessionSyncNotFoundError:
                # only a session gone in abs frees its device, not a replacement opened meanwhile
                if self.sessions.get(prov_item_id) is session_helper:
                    del self.sessions[prov_item_id]
            except AbsSessionSyncError:
                self.logger.debug(
                    "Unable to sync session %s, falling back to non-session approach.",
                    session_helper.abs_session_id,
                )
            return False

        if media_type == MediaType.PODCAST_EPISODE:
            abs_podcast_id, abs_episode_id = prov_item_id.split(" ")

            # guard, see progress guard class docstrings for explanation
            if not self.progress_guard.guard_ok_mass(
                item_id=abs_podcast_id, episode_id=abs_episode_id
            ):
                return
            self.progress_guard.add_progress(item_id=abs_podcast_id, episode_id=abs_episode_id)

            if media_item is None or not isinstance(media_item, PodcastEpisode):
                return

            if fully_played and position < media_item.duration - PLAYBACK_REPORT_INTERVAL_SECONDS:
                # faulty position update
                # occurs sometimes, if a player disconnects unexpectedly, or reports
                # a false position - seen this for MC players, but not for sendspin
                return

            if position == 0 and not fully_played:
                # marked unplayed
                mp = await self._client.get_my_media_progress(
                    item_id=abs_podcast_id, episode_id=abs_episode_id
                )
                if mp is not None:
                    await self._client.remove_my_media_progress(media_progress_id=mp.id_)
                    await forget_cached(self._media_progress)
                    self.logger.debug("Removed media progress of %s.", media_type.value)
                return

            duration = media_item.duration
            updated = False
            if session_helper := self.sessions.get(prov_item_id):
                updated = await _update_by_session(session_helper=session_helper, duration=duration)
            # a session sync can't mark the item finished
            if not updated or fully_played:
                self.logger.debug(
                    "Updating media progress of %s, title %s.", media_type.value, media_item.name
                )
                await self._client.update_my_media_progress(
                    item_id=abs_podcast_id,
                    episode_id=abs_episode_id,
                    duration_seconds=duration,
                    progress_seconds=position,
                    is_finished=fully_played,
                )
            await forget_cached(self._media_progress)

        if media_type == MediaType.AUDIOBOOK:
            # guard, see progress guard class docstrings for explanation
            if not self.progress_guard.guard_ok_mass(item_id=prov_item_id):
                return
            self.progress_guard.add_progress(item_id=prov_item_id)

            if media_item is None or not isinstance(media_item, Audiobook):
                return

            if fully_played and position < media_item.duration - PLAYBACK_REPORT_INTERVAL_SECONDS:
                # faulty position update, see above
                return

            if position == 0 and not fully_played:
                # marked unplayed
                mp = await self._client.get_my_media_progress(item_id=prov_item_id)
                if mp is not None:
                    await self._client.remove_my_media_progress(media_progress_id=mp.id_)
                    await forget_cached(self._media_progress)
                    self.logger.debug("Removed media progress of %s.", media_type.value)
                return

            duration = media_item.duration
            updated = False
            if session_helper := self.sessions.get(prov_item_id):
                updated = await _update_by_session(session_helper=session_helper, duration=duration)
            if not updated or fully_played:
                self.logger.debug(
                    "Updating %s named %s progress", media_type.value, media_item.name
                )
                await self._client.update_my_media_progress(
                    item_id=prov_item_id,
                    duration_seconds=duration,
                    progress_seconds=position,
                    is_finished=fully_played,
                )
            await forget_cached(self._media_progress)

    @handle_refresh_token
    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Browse for audiobookshelf.

        Generates this view:
        Library_Name_A (Audiobooks)
            Audiobooks
                Audiobook_1
                Audiobook_2
            Series
                Series_1 (collection)
                Series_2 (collection)
            Collections
                Collection_1
                    Audiobook_1
                    Audiobook_2
                Collection_2
                    Audiobook_3
                    Audiobook_4
            Authors
                Author_1 (artist)
                Author_2 (artist)
            Narrators
                Narrator_1 (artist)
        Library_Name_B (Podcasts)
            Podcast_1
            Podcast_2
        """
        item_path = path.split("://", 1)[1]
        if not item_path:
            return self._browse_root()
        sub_path = item_path.split("/")
        lib_key, lib_id = sub_path[0].split(" ")
        if len(sub_path) == 1:
            if lib_key == AbsBrowsePaths.LIBRARIES_PODCAST:
                return self._browse_lib_podcasts(current_path=path)
            return self._browse_lib_audiobooks(current_path=path)
        if len(sub_path) == 2:
            item_key = sub_path[1]
            match item_key:
                case AbsBrowsePaths.AUTHORS:
                    authors = await self._client.get_library_authors(library_id=lib_id)
                    return await self._browse_artists([x.id_ for x in authors])
                case AbsBrowsePaths.NARRATORS:
                    narrators = await self._client.get_library_narrators(library_id=lib_id)
                    return await self._browse_artists([x.id_ for x in narrators])
                case AbsBrowsePaths.SERIES:
                    return await self._browse_series(library_id=lib_id)
                case AbsBrowsePaths.COLLECTIONS:
                    return await self._browse_collections(current_path=path, library_id=lib_id)
                case AbsBrowsePaths.AUDIOBOOKS:
                    return await self._browse_books(library_id=lib_id)
                case AbsBrowsePaths.PODCASTS:
                    return await self._browse_podcasts(library_id=lib_id)
                case AbsBrowsePaths.PLAYLISTS:
                    return await self._browse_playlists(library_id=lib_id, browse_path=lib_key)
        elif len(sub_path) == 3 and sub_path[1] == AbsBrowsePaths.COLLECTIONS:
            return await self._browse_collection_books(collection_id=sub_path[2])
        return []

    async def reauthenticate(self) -> None:
        """Reauthorize the abs session config if refresh token expired."""
        # some safe guarding should that function be called simultaneously
        if self.reauthenticate_lock.locked() or time.time() - self.reauthenticate_last < 5:
            while True:
                if not self.reauthenticate_lock.locked():
                    return
                await asyncio.sleep(0.5)
        async with self.reauthenticate_lock:
            await self._client.session_config.authenticate(
                username=str(self.get_setup_value(CONF_USERNAME)),
                password=str(self.get_setup_value(CONF_PASSWORD)),
            )
            self.reauthenticate_last = time.time()

    @handle_refresh_token
    async def _get_abs_expanded_podcast(
        self, prov_podcast_id: str
    ) -> AbsLibraryItemExpandedPodcast:
        abs_podcast = await self._client.get_library_item_podcast(
            podcast_id=prov_podcast_id, expanded=True
        )
        assert isinstance(abs_podcast, AbsLibraryItemExpandedPodcast)

        return abs_podcast

    @handle_refresh_token
    async def _get_abs_expanded_audiobook(
        self, prov_audiobook_id: str
    ) -> AbsLibraryItemExpandedBook:
        abs_audiobook = await self._client.get_library_item_book(
            book_id=prov_audiobook_id, expanded=True
        )
        assert isinstance(abs_audiobook, AbsLibraryItemExpandedBook)

        return abs_audiobook

    async def _get_stream_details_session(
        self,
        abs_session: AbsPlaybackSessionExpanded,
        item_id: str,
        media_type: MediaType,
    ) -> StreamDetails:
        """
        Streamdetails audiobook.

        We always use a custom stream type, also for single file, such
        that we can handle an ffmpeg error and refresh our tokens.
        """
        tracks = abs_session.audio_tracks

        if len(tracks) == 0:
            raise MediaNotFoundError("Session has no tracks.")

        content_type = ContentType.UNKNOWN
        if abs_session.audio_tracks[0].metadata is not None:
            content_type = ContentType.try_parse(abs_session.audio_tracks[0].metadata.ext)

        file_parts: list[MultiPartPath] = []
        for idx, track in enumerate(tracks):
            # each part goes through our proxy, which fetches it with a fresh token,
            # so no token ends up in a url; also used for a single track to allow seeking
            stream_url = (
                f"{self.mass.streams.base_url}/{self.instance_id}_part_stream?"
                f"session_id={abs_session.id_}&part_id={idx}"
            )
            file_parts.append(MultiPartPath(path=stream_url, duration=track.duration))

        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=AudioFormat(content_type=content_type),
            media_type=media_type,
            stream_type=StreamType.HTTP,
            duration=int(abs_session.duration),
            path=file_parts[0].path if len(file_parts) == 1 else file_parts,
            can_seek=True,
            allow_seek=True,
            expiration=STREAMDETAILS_EXPIRATION_S,
        )

    async def _get_playback_session(self, mass_item_id: str) -> AbsPlaybackSessionExpanded:
        """Either creates or returns an open abs session."""
        async with self.create_session_lock:
            # check for an available open session
            if session_helper := self.sessions.get(mass_item_id):
                # reset here, as this is our "time listened".
                session_helper.last_sync_time = time.time()
                with suppress(AbsSessionNotFoundError):
                    return await self._client.get_open_session(
                        session_id=session_helper.abs_session_id
                    )

            item_ids = mass_item_id.split(" ")
            abs_item_id = item_ids[0]
            episode_id = item_ids[1] if len(item_ids) == 2 else None

            # Abs allows a single session per device id, and never deletes a device.
            used_slots = {x.device_slot for key, x in self.sessions.items() if key != mass_item_id}
            device_slot = 0
            while device_slot in used_slots:
                device_slot += 1

            client_name = f"Music Assistant {self.instance_id}"
            device_id = f"{self.instance_id}_{device_slot}"
            device_info = AbsDeviceInfo(
                device_id=device_id,
                client_name=client_name,
                client_version=self.mass.version,
                manufacturer="",
                model=self.mass.server_id,
            )

            session = await self._client.get_playback_session(
                # Direct play gives us the individual files. Transcode give an HLS session.
                # Sessions without HLS proved to be stable. See:
                # https://github.com/music-assistant/support/issues/4754
                # https://github.com/music-assistant/support/issues/4586
                session_parameters=AbsPlaybackSessionParameters(
                    device_info=device_info,
                    force_direct_play=True,
                    force_transcode=False,
                    # mimetypes are only checked for abs' internal "should transcode
                    # see https://github.com/advplyr/audiobookshelf/blob/master/server/managers/PlaybackSessionManager.js
                    supported_mime_types=[],
                    media_player=client_name,
                ),
                item_id=abs_item_id,
                episode_id=episode_id,
            )

            self.sessions[mass_item_id] = SessionHelper(
                abs_session_id=session.id_,
                device_slot=device_slot,
                last_sync_time=time.time(),
            )
            return session

    @handle_refresh_token
    async def _handle_session_part_request(self, request: web.Request) -> web.StreamResponse:
        """
        Handle dynamic audiobook part stream request.

        The part is proxied rather than redirected to, because abs needs the token, which
        must not leave the server. Fetching it per request also keeps the token fresh.
        """
        if not (session_id := request.query.get("session_id")):
            return web.Response(status=400, text="Missing session_id")
        if not (part_id := request.query.get("part_id")):
            return web.Response(status=400, text="Missing part_id")
        self.logger.debug(
            "Handling session part request for session %s and part %s", session_id, part_id
        )
        try:
            abs_session = await self._client.get_open_session(session_id=session_id)
        except AbsSessionNotFoundError as err:
            raise web.HTTPNotFound from err
        except AbsServiceUnavailableError as err:
            raise web.HTTPBadGateway(text="Audiobookshelf unreachable") from err
        try:
            part_track = abs_session.audio_tracks[int(part_id)]
        except IndexError:
            return web.Response(status=404, text="Part not found")

        base_url = str(self.get_setup_value(CONF_URL))
        headers = self._client.session_config.headers
        if range_header := request.headers.get(hdrs.RANGE):
            headers[hdrs.RANGE] = range_header
        try:
            abs_response = await self.mass.http_session.get(
                f"{base_url}{part_track.content_url}",
                headers=headers,
                ssl=self._client.session_config.verify_ssl,
                timeout=PART_STREAM_TIMEOUT,
            )
        except ClientError as err:
            self.logger.warning("Requesting part %s from Audiobookshelf failed: %s", part_id, err)
            raise web.HTTPBadGateway(text="Audiobookshelf unreachable") from err
        async with abs_response:
            response = web.StreamResponse(
                status=abs_response.status,
                headers={
                    name: abs_response.headers[name]
                    for name in PART_STREAM_HEADERS
                    if name in abs_response.headers
                },
            )
            try:
                await response.prepare(request)
                async for chunk in abs_response.content.iter_chunked(PART_STREAM_CHUNK_SIZE):
                    await response.write(chunk)
                await response.write_eof()
            except ConnectionError:
                # ffmpeg hangs up e.g. when it seeks or has probed enough
                self.logger.debug("Client disconnected from part %s", part_id)
            except ClientError as err:
                self.logger.warning("Audiobookshelf interrupted part %s: %s", part_id, err)
        return response

    async def _recommendations_iter_shelves(
        self,
        shelves: list[ShelfBook | ShelfPodcast | ShelfAuthors | ShelfEpisode | ShelfSeries],
        items_by_shelf_id: dict[AbsShelfId, list[list[MediaItemType]]],
        series_collections: dict[str, MediaCollection[Audiobook]],
        series_ancestors: dict[str, list[SeriesHelper]],
    ) -> None:
        # ruff: noqa: PLR0915
        for shelf in shelves:
            media_type: MediaType
            match shelf.type_:
                case AbsShelfType.PODCAST:
                    media_type = MediaType.PODCAST
                case AbsShelfType.EPISODE:
                    media_type = MediaType.PODCAST_EPISODE
                case AbsShelfType.BOOK:
                    media_type = MediaType.AUDIOBOOK
                case AbsShelfType.SERIES:
                    media_type = MediaType.COLLECTION
                case AbsShelfType.AUTHORS:
                    media_type = MediaType.ARTIST

            items: list[MediaItemType] = []
            # Recently added is the _only_ case, where we get a full podcast
            # We have a podcast object with only the episodes matching the
            # shelf.id_ otherwise.
            match shelf.id_:
                case (
                    AbsShelfId.RECENTLY_ADDED
                    | AbsShelfId.LISTEN_AGAIN
                    | AbsShelfId.DISCOVER
                    | AbsShelfId.NEWEST_EPISODES
                    | AbsShelfId.CONTINUE_LISTENING
                ):
                    for entity in shelf.entities:
                        assert isinstance(entity, ShelfLibraryItemMinified)
                        item: MediaItemType | None = None
                        if media_type in [MediaType.PODCAST, MediaType.AUDIOBOOK]:
                            item = await self.mass.music.get_library_item_by_prov_id(
                                media_type=media_type,
                                provider_instance_id_or_domain=self.instance_id,
                                item_id=entity.id_,
                            )
                        elif media_type == MediaType.PODCAST_EPISODE:
                            podcast_id = entity.id_
                            if entity.recent_episode is None:
                                continue
                            _cover_path = None
                            _cover_version = None
                            _podcast_title = None
                            if isinstance(entity, ShelfLibraryItemMinifiedPodcast):
                                _cover_path = entity.media.cover_path
                                _cover_version = entity.updated_at
                                _podcast_title = entity.media.metadata.title
                            # we only have a PodcastEpisode here, with limited information
                            item = parse_podcast_episode(
                                episode=entity.recent_episode,
                                prov_podcast_id=podcast_id,
                                prov_podcast_name=_podcast_title,
                                instance_id=self.instance_id,
                                domain=self.domain,
                                base_url=str(self.get_setup_value(CONF_URL)).rstrip("/"),
                                cover_path=_cover_path,
                                cover_version=_cover_version,
                            )
                        if item is not None:
                            items.append(item)
                case AbsShelfId.RECENT_SERIES | AbsShelfId.CONTINUE_SERIES:
                    if isinstance(shelf, ShelfSeries):
                        for entity in shelf.entities:
                            ancestors = series_ancestors.get(entity.id_)
                            collection_id = self._get_series_item_id(entity.name, ancestors)
                            if collection_id in series_collections:
                                items.append(series_collections[collection_id])
                            elif ancestors:
                                with suppress(MediaNotFoundError):
                                    items.append(
                                        await self.mass.music.audiobooks.get_collection(
                                            collection_id
                                        )
                                    )
                    elif isinstance(shelf, ShelfBook) and media_type == MediaType.AUDIOBOOK:
                        # Single books, must be audiobooks
                        for entity in shelf.entities:
                            item = await self.mass.music.get_library_item_by_prov_id(
                                media_type=media_type,
                                provider_instance_id_or_domain=self.instance_id,
                                item_id=entity.id_,
                            )
                            if item is not None:
                                items.append(item)
                case AbsShelfId.NEWEST_AUTHORS:
                    author_ids = [
                        x.id_
                        for x in shelf.entities
                        if isinstance(x, AuthorExpanded) and x.num_books > 0
                    ]
                    artists = {
                        mapping.item_id: artist
                        for artist in await self.mass.music.artists.get_library_items_by_prov_id(
                            provider_instance=self.instance_id,
                            provider_item_ids=author_ids,
                            limit=0,
                        )
                        for mapping in artist.provider_mappings
                        if mapping.provider_instance == self.instance_id
                    }
                    items.extend(artists[x] for x in author_ids if x in artists)
            if not items:
                continue

            # add collected items
            assert isinstance(shelf.id_, AbsShelfId)
            items_collected = items_by_shelf_id.get(shelf.id_, [])
            items_collected.append(items)
            items_by_shelf_id[shelf.id_] = items_collected

    def _browse_root(self, append_mediatype_suffix: bool = True) -> Sequence[BrowseFolder]:
        items = []

        def _get_folder(
            path: str, lib_id: str, lib_name: str, translation_key: str | None = None
        ) -> BrowseFolder:
            return BrowseFolder(
                item_id=lib_id,
                name=lib_name,
                translation_key=translation_key,
                translation_params=[lib_name],
                provider=self.instance_id,
                path=f"{self.instance_id}://{path}",
            )

        if len(self.libraries.audiobooks) == 0 and len(self.libraries.podcasts) == 0:
            self._log_no_libraries()
            return []

        translation_key: str | None
        for lib_id, lib in self.libraries.audiobooks.items():
            path = f"{AbsBrowsePaths.LIBRARIES_BOOK} {lib_id}"
            translation_key = None
            if append_mediatype_suffix:
                translation_key = AbsBrowseItemsBookTranslationKey.AUDIOBOOKS_LIBRARY
            items.append(
                _get_folder(path, lib_id, lib_name=lib.name, translation_key=translation_key)
            )
        for lib_id, lib in self.libraries.podcasts.items():
            path = f"{AbsBrowsePaths.LIBRARIES_PODCAST} {lib_id}"
            translation_key = None
            if append_mediatype_suffix:
                translation_key = AbsBrowseItemsPodcastTranslationKey.PODCASTS_LIBRARY
            items.append(
                _get_folder(path, lib_id, lib_name=lib.name, translation_key=translation_key)
            )
        return items

    def _browse_lib_podcasts(self, current_path: str) -> Sequence[BrowseFolder]:
        items = []
        for translation_key in AbsBrowseItemsPodcastTranslationKey:
            if "library" in translation_key:
                continue
            path = current_path + "/" + ABS_BROWSE_ITEMS_PODCAST_TO_PATH[translation_key]
            items.append(
                BrowseFolder(
                    item_id=translation_key.lower(),
                    name="",
                    translation_key=translation_key,
                    provider=self.instance_id,
                    path=path,
                )
            )
        return items

    async def _browse_podcasts(self, library_id: str) -> list[MediaItemType]:
        """Browse podcasts."""
        if len(self.libraries.podcasts[library_id].item_ids) == 0:
            self._log_no_helper_item_ids()
        items = []
        for podcast_id in self.libraries.podcasts[library_id].item_ids:
            mass_item = await self.mass.music.get_library_item_by_prov_id(
                media_type=MediaType.PODCAST,
                item_id=podcast_id,
                provider_instance_id_or_domain=self.instance_id,
            )
            if mass_item is not None:
                items.append(mass_item)
        return sorted(items, key=lambda x: x.name)

    def _browse_lib_audiobooks(self, current_path: str) -> Sequence[BrowseFolder]:
        items = []
        for translation_key in AbsBrowseItemsBookTranslationKey:
            if "library" in translation_key:
                continue
            path = current_path + "/" + ABS_BROWSE_ITEMS_BOOK_TO_PATH[translation_key]
            items.append(
                BrowseFolder(
                    item_id=translation_key.lower(),
                    name="",
                    translation_key=translation_key,
                    provider=self.instance_id,
                    path=path,
                )
            )
        return items

    async def _browse_artists(self, prov_artist_ids: list[str]) -> Sequence[Artist]:
        artists = await self.mass.music.artists.get_library_items_by_prov_id(
            provider_instance=self.instance_id, provider_item_ids=prov_artist_ids, limit=0
        )
        return sorted(artists, key=lambda x: x.name)

    async def _browse_series(self, library_id: str) -> Sequence[MediaCollection[Audiobook]]:
        series_ancestors = self._get_series_ancestors(library_id)
        collection_ids: set[str] = set()
        async for response in self._client.get_library_series(library_id=library_id):
            if not response.results:
                break
            collection_ids.update(
                self._get_series_item_id(x.name, series_ancestors.get(x.id_))
                for x in response.results
            )
        # a nested series is found in the one above it
        collections = await self._get_series_collections()
        return sorted(
            (collections[x] for x in collection_ids if x in collections), key=lambda x: x.name
        )

    async def _browse_collections(
        self, current_path: str, library_id: str
    ) -> Sequence[BrowseFolder]:
        items = []
        async for response in self._client.get_library_collections(library_id=library_id):
            if not response.results:
                break
            for abs_collection in response.results:
                path = f"{current_path}/{abs_collection.id_}"
                items.append(
                    BrowseFolder(
                        item_id=abs_collection.id_,
                        name=abs_collection.name,
                        provider=self.instance_id,
                        path=path,
                    )
                )
        return sorted(items, key=lambda x: x.name)

    @handle_refresh_token
    async def _browse_playlists(self, library_id: str, browse_path: str) -> Sequence[MediaItemType]:
        items = []
        if browse_path == AbsBrowsePaths.LIBRARIES_PODCAST:
            playlists = self.libraries.playlists_podcasts
            if len(self.libraries.playlists_podcasts) == 0:
                self._log_no_helper_item_ids()
        elif browse_path == AbsBrowsePaths.LIBRARIES_BOOK:
            playlists = self.libraries.playlists_audiobooks
            if len(self.libraries.playlists_audiobooks) == 0:
                self._log_no_helper_item_ids()
        else:
            raise RuntimeError("Unknown media type in browse playlist.")
        for playlist_id in playlists[library_id]:
            mass_item = await self.mass.music.get_library_item_by_prov_id(
                media_type=MediaType.PLAYLIST,
                item_id=playlist_id,
                provider_instance_id_or_domain=self.instance_id,
            )
            if mass_item is not None:
                items.append(mass_item)
        return sorted(items, key=lambda x: x.name)

    async def _browse_books(self, library_id: str) -> Sequence[MediaItemType]:
        if len(self.libraries.audiobooks[library_id].item_ids) == 0:
            self._log_no_helper_item_ids()
        items = []
        for book_id in self.libraries.audiobooks[library_id].item_ids:
            mass_item = await self.mass.music.get_library_item_by_prov_id(
                media_type=MediaType.AUDIOBOOK,
                item_id=book_id,
                provider_instance_id_or_domain=self.instance_id,
            )
            if mass_item is not None:
                items.append(mass_item)
        return sorted(items, key=lambda x: x.name)

    async def _browse_collection_books(self, collection_id: str) -> Sequence[MediaItemType]:
        items = []
        abs_collection = await self._client.get_collection(collection_id=collection_id)
        for book in abs_collection.books:
            mass_item = await self.mass.music.get_library_item_by_prov_id(
                media_type=MediaType.AUDIOBOOK,
                item_id=book.id_,
                provider_instance_id_or_domain=self.instance_id,
            )
            if mass_item is not None:
                items.append(mass_item)
        return items

    async def _get_series_collections(self) -> dict[str, MediaCollection[Audiobook]]:
        """Get the library collections of this provider's outermost series by item id."""
        return {
            item.item_id: item
            for item in await self.mass.music.audiobooks.library_items(
                provider=self.instance_id, collapse_collections=True, limit=0
            )
            if isinstance(item, MediaCollection)
        }

    @in_library_item_order
    async def _socket_abs_item_changed(
        self, items: LibraryItemExpanded | list[LibraryItemExpanded]
    ) -> None:
        """For added and updated."""
        abs_items = [items] if isinstance(items, LibraryItemExpanded) else items
        for abs_item in abs_items:
            if isinstance(abs_item, LibraryItemExpandedBook):
                # If the book has no audiofiles, we skip -> ebook only.
                if len(abs_item.media.tracks) == 0:
                    continue
                mass_audiobook = parse_audiobook(
                    abs_audiobook=abs_item,
                    audiobook_narrators=await self._get_audiobook_narrators(abs_item),
                    series_ancestors=self._get_series_ancestors(abs_item.library_id),
                    instance_id=self.instance_id,
                    domain=self.domain,
                    base_url=str(self.get_setup_value(CONF_URL)).rstrip("/"),
                )
                mass_audiobook = self._socket_ensure_provider_mapping_in_library(mass_audiobook)
                if (
                    mass_existing_audiobook := await self.mass.music.get_library_item_by_prov_id(
                        media_type=MediaType.AUDIOBOOK,
                        item_id=abs_item.id_,
                        provider_instance_id_or_domain=self.instance_id,
                    )
                ) and isinstance(mass_existing_audiobook, Audiobook):
                    self.logger.debug(
                        'Updated book "%s" via socket.', abs_item.media.metadata.title or ""
                    )
                    await self.mass.music.audiobooks.update_item_in_library(
                        mass_existing_audiobook.item_id, mass_audiobook
                    )
                else:
                    self.logger.debug(
                        'Added book "%s" via socket.', abs_item.media.metadata.title or ""
                    )
                    await self.mass.music.audiobooks.add_item_to_library(mass_audiobook)
                lib = self.libraries.audiobooks.get(abs_item.library_id, None)
                if lib is not None:
                    lib.item_ids.add(abs_item.id_)
            elif isinstance(abs_item, LibraryItemExpandedPodcast):
                mass_podcast = parse_podcast(
                    abs_podcast=abs_item,
                    instance_id=self.instance_id,
                    domain=self.domain,
                    base_url=str(self.get_setup_value(CONF_URL)).rstrip("/"),
                )
                if (
                    bool(self.config.get_value(CONF_HIDE_EMPTY_PODCASTS))
                    and mass_podcast.total_episodes == 0
                ):
                    continue
                mass_podcast = self._socket_ensure_provider_mapping_in_library(mass_podcast)
                if (
                    mass_existing_podcast := await self.mass.music.get_library_item_by_prov_id(
                        media_type=MediaType.PODCAST,
                        item_id=abs_item.id_,
                        provider_instance_id_or_domain=self.instance_id,
                    )
                ) and isinstance(mass_existing_podcast, Podcast):
                    self.logger.debug(
                        'Updated podcast "%s" via socket.', abs_item.media.metadata.title or ""
                    )
                    await self.mass.music.podcasts.update_item_in_library(
                        mass_existing_podcast.item_id, mass_podcast
                    )
                else:
                    self.logger.debug(
                        'Added podcast "%s" via socket.', abs_item.media.metadata.title or ""
                    )
                    await self.mass.music.podcasts.add_item_to_library(mass_podcast)
                lib = self.libraries.podcasts.get(abs_item.library_id, None)
                if lib is not None:
                    lib.item_ids.add(abs_item.id_)
        await self._cache_set_helper_libraries()

    @in_library_item_order
    async def _socket_abs_item_removed(self, item: LibraryItemRemoved) -> None:
        """Item removed."""
        media_type: MediaType | None = None
        for lib in self.libraries.audiobooks.values():
            if item.id_ in lib.item_ids:
                media_type = MediaType.AUDIOBOOK
                lib.item_ids.remove(item.id_)
                break
        for lib in self.libraries.podcasts.values():
            if item.id_ in lib.item_ids:
                media_type = MediaType.PODCAST
                lib.item_ids.remove(item.id_)
                break

        if media_type is not None:
            mass_item = await self.mass.music.get_library_item_by_prov_id(
                media_type=media_type,
                item_id=item.id_,
                provider_instance_id_or_domain=self.instance_id,
            )
            if mass_item is not None:
                await self.mass.music.get_controller(media_type).remove_item_from_library(
                    mass_item.item_id
                )
                self.logger.debug('Removed %s "%s" via socket.', media_type.value, mass_item.name)

        await self._cache_set_helper_libraries()

    async def _socket_abs_user_item_progress_updated(
        self, id_: str, progress: MediaProgress
    ) -> None:
        """
        To update continue listening.

        ABS reports every 15s and immediately on play state change.
        This callback is called per item if a progress is changed:
            - a change in position
            - the item is finished
        But it is _not_called, if a progress is reset/ discarded.
        """
        # guard, see progress guard class docstrings for explanation
        if not self.progress_guard.guard_ok_abs(abs_progress=progress):
            return

        known_ids = self._get_all_known_item_ids()
        if progress.library_item_id not in known_ids:
            return

        self.logger.debug("Updated progress of item %s via socket.", progress.library_item_id)
        await forget_cached(self._media_progress)

        if progress.episode_id is None:
            await self._update_playlog_book(progress)
            return
        await self._update_playlog_episode(progress)

    async def _socket_abs_user_updated(self, user: User) -> None:
        # progress changes by other clients, e.g. the web UI, arrive only here
        # admins also receive updates of other users
        if user.id_ != self.abs_user_id:
            return
        # a full playlog sync per progress patch would be far too much, so coalesce
        self._pending_user_update = user
        self._pending_user_update_received_at = int(utc_timestamp())
        if self._user_update_task is None or self._user_update_task.done():
            self._user_update_task = self.mass.create_task(self._sync_pending_user_update())

    async def _sync_pending_user_update(self) -> None:
        while self._pending_user_update is not None:
            await asyncio.sleep(USER_UPDATED_DEBOUNCE_SECONDS)
            user = self._pending_user_update
            received_at = self._pending_user_update_received_at
            self._pending_user_update = None
            await forget_cached(self._media_progress)
            await self._set_playlog_from_user(user, received_at)

    async def _socket_abs_playlist_changed(self, abs_playlist: AbsPlaylistExpanded) -> None:
        if time.time() - self.playlist_last < 5:
            return
        if abs_playlist.library_id in self.libraries.audiobooks:
            media_type = MediaType.AUDIOBOOK
        elif abs_playlist.library_id in self.libraries.podcasts:
            media_type = MediaType.PODCAST_EPISODE
        else:
            return
        async with self.playlist_lock:
            parsed_playlist = parse_playlist(
                abs_playlist=abs_playlist,
                instance_id=self.instance_id,
                domain=self.domain,
                owner=self.abs_username,
                media_type=media_type,
            )
            parsed_playlist = self._socket_ensure_provider_mapping_in_library(parsed_playlist)
            ma_library_playlist = await self.mass.music.get_library_item_by_prov_id(
                media_type=MediaType.PLAYLIST,
                item_id=abs_playlist.id_,
                provider_instance_id_or_domain=self.instance_id,
            )
            if ma_library_playlist is not None and isinstance(ma_library_playlist, Playlist):
                await self.mass.music.playlists.update_item_in_library(
                    item_id=ma_library_playlist.item_id, update=parsed_playlist
                )
            else:
                await self.mass.music.playlists.add_item_to_library(item=parsed_playlist)
            # the playlist sync may not have seen this library yet
            if media_type == MediaType.AUDIOBOOK:
                playlist_ids = self.libraries.playlists_audiobooks
            else:
                playlist_ids = self.libraries.playlists_podcasts
            playlist_ids.setdefault(abs_playlist.library_id, set()).add(abs_playlist.id_)
        await self._cache_set_helper_libraries()

    async def _socket_abs_playlist_removed(self, abs_playlist: AbsPlaylistExpanded) -> None:
        if time.time() - self.playlist_last < 5:
            return
        if mass_item := await self.mass.music.get_library_item_by_prov_id(
            media_type=MediaType.PLAYLIST,
            item_id=abs_playlist.id_,
            provider_instance_id_or_domain=self.instance_id,
        ):
            async with self.playlist_lock:
                await self.mass.music.playlists.remove_item_from_library(item_id=mass_item.item_id)
                playlist_set = self.libraries.playlists_audiobooks.get(abs_playlist.library_id)
                if playlist_set is None:
                    playlist_set = self.libraries.playlists_podcasts.get(abs_playlist.library_id)
                if playlist_set is not None:
                    with suppress(KeyError):
                        playlist_set.remove(abs_playlist.id_)
        await self._cache_set_helper_libraries()

    @in_library_item_order
    async def _socket_abs_author_updated(self, abs_author: AuthorExpanded) -> None:
        mass_artist = await self.mass.music.get_library_item_by_prov_id(
            media_type=MediaType.ARTIST,
            item_id=abs_author.id_,
            provider_instance_id_or_domain=self.instance_id,
        )
        if mass_artist is None:
            return
        parsed_author = parse_author(
            abs_author=abs_author,
            instance_id=self.instance_id,
            domain=self.domain,
            base_url=str(self.get_setup_value(CONF_URL)).rstrip("/"),
        )
        self.logger.debug('Updated author "%s" via socket.', abs_author.name)
        await self.mass.music.artists.update_item_in_library(
            mass_artist.item_id, self._socket_ensure_provider_mapping_in_library(parsed_author)
        )

    @in_library_item_order
    async def _socket_abs_author_removed(self, abs_author: AuthorRemoved) -> None:
        mass_artist = await self.mass.music.get_library_item_by_prov_id(
            media_type=MediaType.ARTIST,
            item_id=abs_author.id_,
            provider_instance_id_or_domain=self.instance_id,
        )
        if not isinstance(mass_artist, Artist):
            return
        # removing a linked artist also removes its audiobooks, abs doesn't always send
        # the book updates unlinking it, so the next sync handles those
        if await self.mass.music.artists.get_library_author_narrator_audiobooks(
            mass_artist.item_id, mass_artist.artist_type
        ):
            return
        if len(mass_artist.provider_mappings) > 1:
            await self.mass.music.artists.remove_provider_mapping(
                mass_artist.item_id, self.instance_id, abs_author.id_
            )
        else:
            try:
                await self.mass.music.artists.remove_item_from_library(
                    mass_artist.item_id, recursive=False
                )
            except MusicAssistantError:
                # a running sync linked a book in the meantime, the artist stays
                return
        self.logger.debug('Removed author "%s" via socket.', mass_artist.name)

    def _socket_ensure_provider_mapping_in_library(self, updated_item: M) -> M:
        """
        Ensure that in_library is set to True on the updated/ added item during a socket update.

        This guarantees, that the UI doesn't "loose" the item in its view.
        """
        # the updated item only has a single provider mapping given by this provider's parse function
        if len(updated_item.provider_mappings) != 1:
            raise InvalidDataError("Expected exactly one provider mapping.")
        updated_provider_mapping = updated_item.provider_mappings.pop()
        updated_provider_mapping.in_library = True
        updated_item.provider_mappings = {updated_provider_mapping}
        return updated_item

    async def _socket_abs_refresh_token_expired(self) -> None:
        await self.reauthenticate()

    def _get_all_known_item_ids(self) -> set[str]:
        known_ids = set()
        for lib in self.libraries.podcasts.values():
            known_ids.update(lib.item_ids)
        for lib in self.libraries.audiobooks.values():
            known_ids.update(lib.item_ids)

        return known_ids

    async def _set_playlog_from_user(self, user: User, user_timestamp: int) -> None:
        """
        Update on user callback.

        User holds also all media progresses specific to that user.

        The function 'guard_ok_abs' uses the timestamp of the last update in abs, thus after an
        initial progress update, an unchanged update will not trigger a (useless) playlog update.

        We do not sync removed progresses for the sake of simplicity.

        :param user_timestamp: When abs sent the user (epoch seconds).
        """
        await self._set_playlog_from_user_sync(user.media_progress, user_timestamp)

    async def _set_playlog_from_user_sync(
        self, progresses: list[MediaProgress], progresses_timestamp: int
    ) -> None:
        # for debugging
        __updated_items = 0

        known_ids = self._get_all_known_item_ids()
        abs_ids_with_progress = set()

        for progress in progresses:
            # save progress ids for later
            ma_item_id = (
                progress.library_item_id
                if progress.episode_id is None
                else f"{progress.library_item_id} {progress.episode_id}"
            )
            abs_ids_with_progress.add(ma_item_id)

            # Guard. Also makes sure, that we don't write to db again if no state change happened.
            # This is achieved by adding a Helper Progress in the update playlog functions, which
            # then has the most recent timestamp. If a subsequent progress sent by abs has an older
            # timestamp, we do not update again.
            if not self.progress_guard.guard_ok_abs(progress):
                continue
            if progress.current_time is not None:
                if (
                    int(progress.current_time) != 0
                    and not progress.current_time >= PLAYBACK_REPORT_INTERVAL_SECONDS
                ):
                    # same as mass default, only > 30s
                    continue
            if progress.library_item_id not in known_ids:
                continue
            __updated_items += 1
            if progress.episode_id is None:
                await self._update_playlog_book(progress)
            else:
                await self._update_playlog_episode(progress)
        self.logger.debug("Updated %s from full playlog.", __updated_items)

        # Get MA's known progresses of ABS.
        # In ABS the user may discard a progress, which removes the progress completely.
        # There is no socket notification for this event.
        ma_playlog_state = await self.mass.music.get_playlog_provider_item_ids(
            provider_instance_id=self.instance_id
        )
        ma_ids_with_progress = {x for _, x in ma_playlog_state}
        discarded_progress_ids = ma_ids_with_progress.difference(abs_ids_with_progress)
        # an item played after abs sent its progresses is missing in them, but not discarded:
        # the timestamp keeps it
        for discarded_progress_id in discarded_progress_ids:
            if len(discarded_progress_id.split(" ")) == 1:
                if discarded_item := await self.mass.music.get_library_item_by_prov_id(
                    media_type=MediaType.AUDIOBOOK,
                    item_id=discarded_progress_id,
                    provider_instance_id_or_domain=self.instance_id,
                ):
                    self.progress_guard.add_progress(discarded_progress_id)
                    await self.mass.music.mark_item_unplayed(
                        discarded_item,
                        provider_instance_id=self.instance_id,
                        progress_timestamp=progresses_timestamp,
                    )
            else:
                with suppress(MediaNotFoundError):
                    discarded_item = await self._get_playlog_podcast_episode(discarded_progress_id)
                    self.progress_guard.add_progress(*discarded_progress_id.split(" "))
                    await self.mass.music.mark_item_unplayed(
                        discarded_item,
                        provider_instance_id=self.instance_id,
                        progress_timestamp=progresses_timestamp,
                    )
            self.logger.debug("Discarded item %s ", discarded_progress_id)

    async def _update_playlog_book(self, progress: MediaProgress) -> None:
        if progress.library_item_id is None:
            return
        # helper progress also ensures no useless progress updates,
        # see comment above
        self.progress_guard.add_progress(progress.library_item_id)
        if progress.current_time is None:
            return
        mass_audiobook = await self.mass.music.get_library_item_by_prov_id(
            media_type=MediaType.AUDIOBOOK,
            item_id=progress.library_item_id,
            provider_instance_id_or_domain=self.instance_id,
        )
        if mass_audiobook is None:
            return
        if int(progress.current_time) == 0 and not progress.is_finished:
            await self.mass.music.mark_item_unplayed(
                mass_audiobook,
                provider_instance_id=self.instance_id,
                progress_timestamp=progress.last_update // 1000,
            )
        else:
            await self.mass.music.mark_item_played(
                mass_audiobook,
                fully_played=progress.is_finished,
                seconds_played=int(progress.current_time),
                user_initiated=False,
                provider_instance_id=self.instance_id,
                progress_timestamp=progress.last_update // 1000,
            )

    async def _update_playlog_episode(self, progress: MediaProgress) -> None:
        if progress.library_item_id is None:
            return
        # helper progress also ensures no useless progress updates,
        # see comment above
        self.progress_guard.add_progress(progress.library_item_id, progress.episode_id)
        if progress.current_time is None:
            return
        _episode_id = f"{progress.library_item_id} {progress.episode_id}"
        try:
            # need to obtain full podcast, and then search for episode
            mass_episode = await self._get_playlog_podcast_episode(_episode_id)
        except MediaNotFoundError:
            return
        if int(progress.current_time) == 0 and not progress.is_finished:
            await self.mass.music.mark_item_unplayed(
                mass_episode,
                provider_instance_id=self.instance_id,
                progress_timestamp=progress.last_update // 1000,
            )
        else:
            await self.mass.music.mark_item_played(
                mass_episode,
                fully_played=progress.is_finished,
                seconds_played=int(progress.current_time),
                user_initiated=False,
                provider_instance_id=self.instance_id,
                progress_timestamp=progress.last_update // 1000,
            )

    # the user payload also holds the login tokens, so only the progress is kept
    @use_cache(MEDIA_PROGRESS_CACHE_SECONDS)
    async def _media_progress(self) -> list[MediaProgress]:
        """Return the user's progress of every item."""
        return (await self._client.get_my_user()).media_progress

    # other abs clients report the progress of a playing episode every 15s
    @use_cache(300)
    async def _get_playlog_podcast_episode(self, prov_episode_id: str) -> PodcastEpisode:
        return await self.get_podcast_episode(prov_episode_id, add_progress=False)

    async def _get_audiobook_narrators(
        self, book: AbsLibraryItemExpandedBook
    ) -> set[NarratorHelper]:
        """Get narrators of an audiobook from its own metadata."""
        narrator_names = book.media.metadata.narrators
        if not narrator_names:
            return set()
        name_to_id = self._narrator_ids.get(book.library_id)
        # a book carries narrator names only, so take their ABS ids from the library. An
        # unknown name means the library gained a narrator since we last looked, which is
        # what a book reaching us over the socket does.
        if name_to_id is None or not all(name in name_to_id for name in narrator_names):
            narrators = await self._client.get_library_narrators(library_id=book.library_id)
            name_to_id = {x.name: x.id_ for x in narrators}
            self._narrator_ids[book.library_id] = name_to_id
        return {
            NarratorHelper(id_=narrator_id, name=name)
            for name in narrator_names
            if (narrator_id := name_to_id.get(name))
        }

    def _get_series_ancestors(self, library_id: str) -> dict[str, list[SeriesHelper]]:
        """Get the series above each nested series of a library, empty if nesting is off."""
        library = self.libraries.audiobooks.get(library_id)
        return library.series_ancestors if library else {}

    def _get_series_item_id(self, name: str, ancestors: list[SeriesHelper] | None) -> str:
        """Get the item id of a series' collection, given the series above it if it is nested."""
        return get_collection_item_id(
            name,
            MediaType.AUDIOBOOK,
            None if ancestors is None else self.instance_id,
            [x.name for x in ancestors or []],
        )

    async def _cache_set_helper_libraries(self) -> None:
        await self.mass.cache.set(
            key=CACHE_KEY_LIBRARIES,
            provider=self.instance_id,
            category=CACHE_CATEGORY_LIBRARIES,
            data=self.libraries.to_dict(),
        )

    def _sync_library_keys(self, libraries: list[Any]) -> None:
        """Prune deleted and add new library keys, preserving cached item_ids."""
        current_book_ids = {
            lib.id_ for lib in libraries if lib.media_type == AbsLibraryMediaType.BOOK
        }
        current_podcast_ids = {
            lib.id_ for lib in libraries if lib.media_type == AbsLibraryMediaType.PODCAST
        }
        for stale_id in set(self.libraries.audiobooks) - current_book_ids:
            del self.libraries.audiobooks[stale_id]
        for stale_id in set(self.libraries.podcasts) - current_podcast_ids:
            del self.libraries.podcasts[stale_id]
        for library in libraries:
            if library.media_type == AbsLibraryMediaType.BOOK:
                self.libraries.audiobooks.setdefault(library.id_, LibraryHelper(name=library.name))
            elif library.media_type == AbsLibraryMediaType.PODCAST:
                self.libraries.podcasts.setdefault(library.id_, LibraryHelper(name=library.name))

    def _log_no_libraries(self) -> None:
        self.logger.error("There are no libraries visible to the Audiobookshelf provider.")

    def _log_no_helper_item_ids(self) -> None:
        self.logger.warning(
            "Cached item ids are missing. "
            "Please trigger a full resync of the Audiobookshelf provider manually."
        )

    @handle_refresh_token
    async def _fetch_recommendation_payload(self) -> list[RecommendationFolder]:
        """Fetch the personalized views of all libraries and parse them into shelf folders."""
        # We have to avoid "flooding" the home page, which becomes especially troublesome if users
        # have multiple libraries. Instead we collect per ShelfId, and make sure, that we always get
        # roughly the same amount of items per row, no matter the amount of libraries
        # List of list (one list per lib) here, such that we can pick the items per lib later.
        items_by_shelf_id: dict[AbsShelfId, list[list[MediaItemType]]] = {}

        all_libraries = {**self.libraries.audiobooks, **self.libraries.podcasts}
        max_items_per_row = 20
        num_libraries = len(all_libraries)

        if num_libraries == 0:
            self._log_no_libraries()
            return []

        limit_items_per_lib = max_items_per_row // num_libraries
        limit_items_per_lib = 1 if limit_items_per_lib == 0 else limit_items_per_lib

        series_collections = await self._get_series_collections()
        for library_id in all_libraries:
            shelves = await self._client.get_library_personalized_view(
                library_id=library_id, limit=limit_items_per_lib
            )
            await self._recommendations_iter_shelves(
                shelves,
                items_by_shelf_id,
                series_collections,
                self._get_series_ancestors(library_id),
            )

        folders: list[RecommendationFolder] = []
        for shelf_id, item_lists in items_by_shelf_id.items():
            # we have something like [[A, B], [C, D, E], [F]]
            # and want [A, C, F, B, D, E]
            recommendation_items = [
                x
                for x in itertools.chain.from_iterable(itertools.zip_longest(*item_lists))
                if x is not None
            ][:max_items_per_row]

            # shelf ids follow pattern:
            # recently-added
            # newest-episodes
            # etc
            name = f"{shelf_id.capitalize().replace('-', ' ')}"
            folders.append(
                RecommendationFolder(
                    item_id=f"{shelf_id}",
                    name=name,
                    icon=ABS_SHELF_ID_ICONS.get(shelf_id),
                    translation_key=ABS_SHELF_ID_TRANSLATION_KEY.get(shelf_id),
                    items=UniqueList(recommendation_items),
                    provider=self.instance_id,
                    enabled_by_default=shelf_id in ABS_SHELF_IDS_ENABLED_BY_DEFAULT,
                )
            )

        return folders

    def _browse_recommendation_row(self) -> RecommendationFolder:
        """Build the static browse row descriptor, without items."""
        single_library = len(self.libraries.audiobooks) <= 1 and len(self.libraries.podcasts) == 0
        return RecommendationFolder(
            item_id="browse",
            name="Library" if single_library else "Libraries",
            icon="mdi-bookshelf",
            translation_key="library" if single_library else "libraries",
            provider=self.instance_id,
            enabled_by_default=False,
        )

    def _browse_recommendation_items(
        self,
    ) -> UniqueList[MediaItemType | ItemMapping | BrowseFolder]:
        """Build the items of the browse row from the known libraries."""
        # Browse "recommendation" for convenience. If the user has
        # multiple audiobook libraries, we return a listing of them.
        # If there is only a single audiobook library, we add the folders
        # from _browse_lib_audiobooks, i.e. Authors, Narrators etc.
        # Podcast libs do not have filter folders, so always the root folders.
        browse_items: list[MediaItemType | BrowseFolder] = []
        if len(self.libraries.audiobooks) <= 1:
            # audiobooklibs are first, and we have at max 1 audiobook lib
            _browse_root = self._browse_root(append_mediatype_suffix=False)
            if len(self.libraries.audiobooks) == 0:
                browse_items.extend(_browse_root)
            else:
                assert isinstance(_browse_root[0], BrowseFolder)
                _path = _browse_root[0].path
                browse_items.extend(self._browse_lib_audiobooks(current_path=_path))
                # add podcast roots
                browse_items.extend(_browse_root[1:])
        else:
            browse_items = list(self._browse_root())
        return UniqueList(browse_items)

    async def _cleanup_open_sessions_loop(self) -> None:
        """Close unused open sessions."""
        while True:
            await asyncio.sleep(STREAMDETAILS_EXPIRATION_S)
            current_time = time.time()

            async with self.create_session_lock:
                sessions_to_close = [
                    (session_key, session)
                    for session_key, session in self.sessions.items()
                    if current_time - session.last_sync_time > (STREAMDETAILS_EXPIRATION_S * 2)
                ]
                results = await asyncio.gather(
                    *(
                        self._client.close_open_session(session_id=session.abs_session_id)
                        for (_, session) in sessions_to_close
                    ),
                    return_exceptions=True,
                )

                for (session_key, session), result in zip(sessions_to_close, results, strict=True):
                    if isinstance(result, Exception) and not isinstance(
                        result, AbsSessionNotFoundError
                    ):
                        # Keep it to retry, its device must not go to another session while open.
                        self.logger.warning(
                            "Failed to close session %s: %s",
                            session.abs_session_id,
                            result,
                        )
                        continue
                    self.logger.debug(
                        "Closed session %s",
                        session.abs_session_id,
                    )
                    self.sessions.pop(session_key, None)
