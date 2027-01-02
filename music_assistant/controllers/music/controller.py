"""MusicController: Orchestrates all data from music providers and sync to internal database."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import (
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import aclosing, suppress
from copy import deepcopy
from dataclasses import replace
from itertools import zip_longest
from typing import TYPE_CHECKING, Any, Final, NamedTuple, cast

from music_assistant_models.auth import Scope
from music_assistant_models.background_task import BackgroundTask, TaskMetadata, TaskSchedule
from music_assistant_models.config_entries import (
    ConfigActionResult,
    ConfigEntry,
    ConfigValueType,
)
from music_assistant_models.enums import (
    ConfigEntryType,
    EventType,
    ListingType,
    MediaType,
    ProviderFeature,
    ProviderType,
    SortDirection,
    SortField,
    TaskScheduleType,
    TaskStatus,
)
from music_assistant_models.errors import (
    InsufficientPermissions,
    InvalidDataError,
    InvalidProviderID,
    InvalidProviderURI,
    LoginFailed,
    MediaNotFoundError,
    MusicAssistantError,
    ProviderUnavailableError,
    RateLimited,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
    UnsupportedFeaturedException,
)
from music_assistant_models.helpers import get_global_cache_value
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    BrowseFolder,
    Genre,
    ItemMapping,
    MediaItemImage,
    MediaItemType,
    Playlist,
    Podcast,
    PodcastEpisode,
    ProviderMapping,
    Radio,
    RecommendationFolder,
    SearchResults,
    SoundEffect,
    Track,
    media_from_dict,
)
from music_assistant_models.media_items.media_item import MediaCollection
from music_assistant_models.player import PlayerSource
from music_assistant_models.playlog_update import PlaylogUpdate

from music_assistant.constants import (
    CONF_CORE,
    CONF_ENTRY_LIBRARY_SYNC_BACK,
    CONF_LIBRARY_SYNC_SCHEDULE_PENDING,
    CONF_PROVIDERS,
    DB_TABLE_ALBUM_TRACKS,
    DB_TABLE_ALBUMS,
    DB_TABLE_MEDIA_PROGRESS,
    DB_TABLE_PLAY_HISTORY,
    DB_TABLE_PROVIDER_MAPPINGS,
    DB_TABLE_TRACK_ARTISTS,
    DB_TABLE_TRACKS,
    PROVIDERS_WITH_SHAREABLE_URLS,
)
from music_assistant.controllers.music.bookmarks import BookmarksController
from music_assistant.controllers.music.constants import (
    BROWSE_CACHE_EXPIRATION,
    CACHE_CATEGORY_SEARCH_RESULTS,
    CONF_BOUND_ACCOUNT_ID,
    CONF_DELETED_PROVIDERS,
    CONF_GENRE_REBUILD_DUE,
    CONF_KEEP_REMASTERS_APART,
    CONF_RESET_DB,
    CONF_TRACK_RECONCILIATION_CURSOR,
    CONF_TRACK_RECONCILIATION_RESCAN_DUE,
    CONF_USE_GENRE_TAGS_AS_IS,
    DATABASE_CLEANUP_TASK_ID,
    DB_SCHEMA_VERSION,
    INITIAL_SYNC_DELAY,
    LIVE_SOURCES_BROWSE_SCHEME,
    MUSIC_SYNC_COMPLETION_CHECK_TASK_ID,
    NON_LIBRARY_MEDIA_TYPES,
    PROVIDER_GROUP_BROWSE_PREFIX,
    PROVIDER_MAPPING_CORRECTION_TASK_ID,
    RECOMMENDATIONS_BROWSE_SCHEME,
    SEARCH_CACHE_EXPIRATION_COMBINED,
    SEARCH_CACHE_EXPIRATION_LOCAL_PROVIDER,
    SEARCH_CACHE_EXPIRATION_STREAMING_PROVIDER,
    SEARCH_PROVIDER_HARD_TIMEOUT,
    SEARCH_PROVIDER_SOFT_TIMEOUT,
    TRACK_RECONCILIATION_BATCH_SIZE,
    TRACK_RECONCILIATION_MAX_DURATION_DELTA,
    TRACK_RECONCILIATION_MAX_TITLE_ROWS,
    TRACK_RECONCILIATION_TASK_ID,
    UNAVAILABLE_MAPPING_CHECK_TASK_ID,
)
from music_assistant.controllers.music.database import (
    PLAYLOG_CONFLICT_KEYS,
    MusicDatabaseSetupMixin,
)
from music_assistant.controllers.music.favorites import FavoritesStore
from music_assistant.controllers.music.helpers import (
    ResumePoint,
    filter_search_results,
    provider_mappings_for_update,
    select_resume_point,
    sibling_instance_mappings,
)
from music_assistant.controllers.music.library_search import (
    is_near_exact_match,
    sort_search_result,
)
from music_assistant.controllers.music.listing import apply_listing, resolve_listing_sort
from music_assistant.controllers.music.listing_cache import (
    Listing,
    cached_listing,
    invalidate_listings,
)
from music_assistant.controllers.music.media.albums import AlbumsController
from music_assistant.controllers.music.media.artists import ArtistsController
from music_assistant.controllers.music.media.audiobooks import AudiobooksController
from music_assistant.controllers.music.media.base import (
    REFRESH_FETCH_ERRORS,
    SUPPRESS_MEDIA_ITEM_UPDATES,
)
from music_assistant.controllers.music.media.genres import GenreController
from music_assistant.controllers.music.media.playlists import PlaylistController
from music_assistant.controllers.music.media.podcasts import PodcastsController
from music_assistant.controllers.music.media.radio import RadioController
from music_assistant.controllers.music.media.tracks import TracksController
from music_assistant.controllers.music.recency import RecencyEngine
from music_assistant.controllers.music.recommendations.controller import (
    RecommendationsController,
)
from music_assistant.controllers.music.sorting import LISTING_SORT_OPTIONS
from music_assistant.controllers.tasks.constants import TASK_STATE_CONFIG_KEY
from music_assistant.controllers.tasks.context import (
    report_current_task_failure,
    update_current_task_progress,
    update_current_task_progress_from_index,
    update_current_task_progress_text,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    has_player_access,
)
from music_assistant.helpers.api import api_command
from music_assistant.helpers.collections import get_collection_item_media_type_from_item_id
from music_assistant.helpers.compare import (
    ALBUM_RETAIL_SUFFIX_KEYS,
    album_retail_suffix_sql_match,
    compare_album_name,
    compare_artist_credit,
    compare_strings,
    compare_track,
    compare_version,
    set_keep_remasters_apart,
)
from music_assistant.helpers.database import UNSET, DatabaseConnection
from music_assistant.helpers.datetime import (
    local_clock_time_to_utc,
    utc_timestamp,
)
from music_assistant.helpers.json import json_loads, serialize_to_json
from music_assistant.helpers.provider_access import (
    access_allows,
    exact_provider,
    hidden_music_sources,
    may_write_to_source,
    music_sources_access,
    playback_instance_for,
    source_owner,
    visible_items,
    visible_music_sources,
    visible_playback_sources,
    visible_provider,
)
from music_assistant.helpers.tags import split_artists
from music_assistant.helpers.throttle_retry import (
    RequestPriority,
    is_rate_limit_error,
    request_priority,
)
from music_assistant.helpers.uri import parse_uri
from music_assistant.helpers.util import parse_title_and_version
from music_assistant.models.core_controller import CoreController
from music_assistant.models.media_capabilities import AudioSourceMixin, MediaCatalogMixin
from music_assistant.models.music_provider import (
    LIBRARY_FEATURE_BY_MEDIA_TYPE,
    MusicProvider,
    NothingToSync,
    PlayReport,
    describe_sync_error,
    provider_fetch_log_level,
)

if TYPE_CHECKING:
    from music_assistant_models.api import SortOptionInfo
    from music_assistant_models.auth import User
    from music_assistant_models.config_entries import CoreConfig
    from music_assistant_models.media_items import Audiobook, AudioSource

    from music_assistant import MusicAssistant
    from music_assistant.controllers.music.media.base import MediaControllerBase
    from music_assistant.helpers.json import SerializableType
    from music_assistant.models import ProviderInstanceType
    from music_assistant.models.provider import Provider
    from music_assistant.providers.builtin import BuiltinProvider


class RecentPlayedTrack(NamedTuple):
    """A recently played track from the playlog, with the artists recorded at play time."""

    track: ItemMapping
    artists: list[ItemMapping]


def _album_title_match(base: str, other: str) -> str:
    """
    Return a query part relating two album rows that may name the same album.

    :param base: Alias of the album row the match is expressed against.
    :param other: Alias of the album row related to it.
    """
    # a provider that spells out the retail suffix stores the album under the plain name
    # plus that suffix, so the pair is related from either side. The raw title decides which
    # side spelled it out, so an ordinary title that merely ends in those letters ("Step") is
    # left alone. This relates more titles than the album comparison accepts, which is what
    # confirms the pair afterwards.
    matches = [f"{other}.search_name = {base}.search_name"]
    for suffix in ALBUM_RETAIL_SUFFIX_KEYS:
        matches.append(
            f"({album_retail_suffix_sql_match(f'{other}.name', suffix)} "
            f"AND {other}.search_name = {base}.search_name || '{suffix}')"
        )
        matches.append(
            f"({album_retail_suffix_sql_match(f'{base}.name', suffix)} "
            f"AND {other}.search_name = "
            f"substr({base}.search_name, 1, length({base}.search_name) - {len(suffix)}))"
        )
    return " OR ".join(matches)


# the library folders the default MusicProvider.browse lists, by their path
_LIBRARY_FOLDERS: Final[dict[str, MediaType]] = {
    "artists": MediaType.ARTIST,
    "albums": MediaType.ALBUM,
    "tracks": MediaType.TRACK,
    "radios": MediaType.RADIO,
    "playlists": MediaType.PLAYLIST,
    "audiobooks": MediaType.AUDIOBOOK,
    "podcasts": MediaType.PODCAST,
}
# the folders the default MusicProvider.browse lists at the root, by the feature behind each
_ROOT_FOLDERS: Final[dict[ProviderFeature, str]] = {
    ProviderFeature.LIBRARY_ARTISTS: "artists",
    ProviderFeature.LIBRARY_ALBUMS: "albums",
    ProviderFeature.LIBRARY_TRACKS: "tracks",
    ProviderFeature.LIBRARY_PLAYLISTS: "playlists",
    ProviderFeature.LIBRARY_RADIOS: "radios",
    ProviderFeature.LIBRARY_AUDIOBOOKS: "audiobooks",
    ProviderFeature.LIBRARY_PODCASTS: "podcasts",
    ProviderFeature.SOUND_EFFECTS: "sound_effects",
    ProviderFeature.RECOMMENDATIONS: "recommendations",
}


# the field of the search results for each media type the library is searched for
_LIBRARY_SEARCH_FIELDS: Final[dict[MediaType, str]] = {
    MediaType.ARTIST: "artists",
    MediaType.ALBUM: "albums",
    MediaType.GENRE: "genres",
    MediaType.TRACK: "tracks",
    MediaType.PLAYLIST: "playlists",
    MediaType.RADIO: "radio",
    MediaType.AUDIOBOOK: "audiobooks",
    MediaType.PODCAST: "podcasts",
}


def _library_folder(provider: MusicProvider, sub_path: str) -> MediaType | None:
    """
    Return the media type of the standard library folder a path of the provider lists, if any.

    A root that holds a single folder lists the items of that folder, as the default browse does.
    """
    if not sub_path:
        folders = [
            folder
            for feature, folder in _ROOT_FOLDERS.items()
            if feature in provider.supported_features
        ]
        sub_path = folders[0] if len(folders) == 1 else ""
    return _LIBRARY_FOLDERS.get(sub_path)


async def _browse_folder(provider: MusicProvider, path: str) -> Listing[Any]:
    """
    Return a provider's folder as the provider lists it.

    A folder of library items, such as a service's own library folders, is not kept.

    :param provider: The provider the folder belongs to.
    :param path: The path of the folder.
    """
    # typed loosely: a folder holds browse folders and item mappings next to its media items
    items = list(await provider.browse(path=path))
    # library items come from the database, which a later page reads just as cheaply
    return Listing(items, complete=not any(item.provider == "library" for item in items))


class _BrowseItem:
    """The items of a cached browse listing, rebuilt as the kind each was stored as."""

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> MediaItemType | ItemMapping | BrowseFolder:
        """
        Return the browse item a stored dict holds.

        :param raw: The item as the cache stored it.
        """
        if raw.get("media_type") == MediaType.FOLDER:
            # only a recommendation folder carries the items of its row
            folder_cls = RecommendationFolder if "items" in raw else BrowseFolder
            return folder_cls.from_dict(raw)
        return media_from_dict(raw)


# a play is logged under the id it was started from, so a playlog row (alias p) is resolved to the
# library item its provider id maps to; one item can otherwise show up twice
_PLAYLOG_ENTRY_COLUMNS = (
    "COALESCE(CAST(l.item_id AS TEXT), p.item_id) AS entry_item_id, "
    "CASE WHEN l.item_id IS NULL THEN p.provider ELSE 'library' END AS entry_provider"
)
_PLAYLOG_ENTRY_JOIN = (
    f"LEFT JOIN {DB_TABLE_PROVIDER_MAPPINGS} l ON p.provider != 'library' "
    "AND l.media_type = p.media_type AND l.provider_instance = p.provider "
    "AND l.provider_item_id = p.item_id"
)


# Selects pairs of library track rows that are likely the same recording held twice,
# once per music provider. Both rows must carry the same normalized title, share a track
# artist and sit within a few seconds of each other. The album term is the decisive one:
# both rows must appear at the same position on an album with the same title, so the merge
# always rests on two providers agreeing on where the track belongs rather than on title and
# duration alone. Titles are related loosely enough to see past a spelled-out retail suffix,
# leaving the identity for the album comparison the pair is then held to. Titles that
# normalize to nothing (symbol-only album names) are excluded there, as they would match
# every other such album. Rows that already share a provider are skipped, as a provider
# listing the same recording twice is a separate (and far riskier) case.
# Pairing the rows of a title is quadratic in their count, and the query runs on the single
# library connection, where anything slow holds up every other library query. The self-join
# is therefore confined to titles held by more than one provider, shared by a bounded number
# of rows, excluding titles whose normalized value is empty.
_DUPLICATE_TRACK_CANDIDATES_QUERY = f"""
WITH candidate_titles AS (
    SELECT t.search_name
    FROM {DB_TABLE_TRACKS} t
    LEFT JOIN {DB_TABLE_PROVIDER_MAPPINGS} pm
      ON pm.media_type = 'track' AND pm.item_id = t.item_id
    WHERE t.search_name != ''
    GROUP BY t.search_name
    HAVING count(DISTINCT pm.provider_domain) > 1
       AND count(DISTINCT t.item_id) <= :max_title_rows
)
SELECT t1.item_id AS item_id_1, t2.item_id AS item_id_2
FROM {DB_TABLE_TRACKS} t1
JOIN {DB_TABLE_TRACKS} t2
  ON t2.search_name = t1.search_name
 AND t2.item_id > t1.item_id
 AND abs(t2.duration - t1.duration) <= :max_duration_delta
WHERE t1.search_name IN (SELECT search_name FROM candidate_titles)
  AND (t1.item_id > :cursor_item_id_1
       OR (t1.item_id = :cursor_item_id_1 AND t2.item_id > :cursor_item_id_2))
  AND EXISTS (
    SELECT 1 FROM {DB_TABLE_TRACK_ARTISTS} ta1
    JOIN {DB_TABLE_TRACK_ARTISTS} ta2
      ON ta2.artist_id = ta1.artist_id AND ta2.track_id = t2.item_id
    WHERE ta1.track_id = t1.item_id)
  AND EXISTS (
    SELECT 1 FROM {DB_TABLE_ALBUM_TRACKS} at1
    JOIN {DB_TABLE_ALBUMS} al1 ON al1.item_id = at1.album_id
    JOIN {DB_TABLE_ALBUM_TRACKS} at2 ON at2.track_id = t2.item_id
    JOIN {DB_TABLE_ALBUMS} al2
      ON al2.item_id = at2.album_id AND ({_album_title_match("al1", "al2")})
    WHERE at1.track_id = t1.item_id
      -- a title that is nothing but the suffix strips to nothing, which would relate it to
      -- every symbol-only album, so neither side may normalize away
      AND al1.search_name != ''
      AND al2.search_name != ''
      -- an unreported position is stored as 0, so two of those agree on nothing;
      -- a missing disc number does read as disc 1, the way compare_track takes it
      -- for local files that carry no disc tag
      AND at1.track_number > 0
      AND coalesce(nullif(at1.disc_number, 0), 1) = coalesce(nullif(at2.disc_number, 0), 1)
      AND at1.track_number = at2.track_number)
  AND NOT EXISTS (
    SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} pm1
    JOIN {DB_TABLE_PROVIDER_MAPPINGS} pm2
      ON pm2.provider_domain = pm1.provider_domain
     AND pm2.media_type = 'track' AND pm2.item_id = t2.item_id
    WHERE pm1.media_type = 'track' AND pm1.item_id = t1.item_id)
ORDER BY t1.item_id, t2.item_id
"""

# Returns the title and edition of every album appearance that made the two tracks a
# candidate, so the pair can be held to agreeing on both. The album terms mirror the candidate
# query exactly: an appearance the pair does not share a position on says nothing about the
# album of the one it does.
_SHARED_ALBUM_EDITIONS_QUERY = f"""
SELECT al1.name AS name_1, al2.name AS name_2,
       al1.version AS version_1, al2.version AS version_2
FROM {DB_TABLE_ALBUM_TRACKS} at1
JOIN {DB_TABLE_ALBUMS} al1 ON al1.item_id = at1.album_id
JOIN {DB_TABLE_ALBUM_TRACKS} at2 ON at2.track_id = :item_id_2
JOIN {DB_TABLE_ALBUMS} al2
  ON al2.item_id = at2.album_id AND ({_album_title_match("al1", "al2")})
WHERE at1.track_id = :item_id_1
  AND al1.search_name != ''
  AND al2.search_name != ''
  AND at1.track_number > 0
  AND coalesce(nullif(at1.disc_number, 0), 1) = coalesce(nullif(at2.disc_number, 0), 1)
  AND at1.track_number = at2.track_number
"""


class MusicController(MusicDatabaseSetupMixin, CoreController):
    """Several helpers around the musicproviders."""

    domain: str = "music"
    config: CoreConfig
    # where the duplicate track walk stands; restored from config on startup
    _track_reconciliation_cursor: tuple[int, int] | None = (0, 0)
    _track_reconciliation_rescan_due: bool = False
    # genre tags become genres as tagged, without the alias catalog
    use_genre_tags_as_is: bool = False

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize class."""
        super().__init__(mass)
        self.cache = self.mass.cache
        self.artists = ArtistsController(self.mass)
        self.albums = AlbumsController(self.mass)
        self.tracks = TracksController(self.mass)
        self.radio = RadioController(self.mass)
        self.playlists = PlaylistController(self.mass)
        self.audiobooks = AudiobooksController(self.mass)
        self.podcasts = PodcastsController(self.mass)
        self.genres = GenreController(self.mass)
        self.recommendations = RecommendationsController(self.mass)
        self.recency = RecencyEngine(self.mass)
        self.favorites = FavoritesStore(self.mass)
        self.bookmarks = BookmarksController(self.mass)
        self._database: DatabaseConnection | None = None
        self._sync_lock = asyncio.Lock()
        # the like and unlike writes to one service run in the order they were made
        self._library_like_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        # the same for the played and unplayed reports of marked items
        self._marked_items_report_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        # a sync ran that MUSIC_SYNC_COMPLETED has not announced yet
        self._sync_completion_pending = False
        self.manifest.name = "Music controller"
        self.manifest.description = (
            "Music Assistant's core controller which manages all music from all providers."
        )
        self.manifest.icon = "archive-music"

    @property
    def database(self) -> DatabaseConnection:
        """Return the database connection."""
        if self._database is None:
            raise RuntimeError("Database not initialized")
        return self._database

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return all Config Entries for this core module (if any)."""
        return (
            ConfigEntry(
                key=CONF_KEEP_REMASTERS_APART,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
                advanced=True,
                immediate_apply=True,
            ),
            ConfigEntry(
                key=CONF_USE_GENRE_TAGS_AS_IS,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
                category="generic",
                advanced=True,
            ),
            ConfigEntry(
                key=CONF_RESET_DB,
                type=ConfigEntryType.ACTION,
                category="generic",
                advanced=True,
                destructive=True,
            ),
            # the four entries below hold state kept across restarts; they are declared so a
            # config save carries them over
            ConfigEntry(
                key=CONF_GENRE_REBUILD_DUE,
                type=ConfigEntryType.BOOLEAN,
                required=False,
                default_value=False,
                hidden=True,
            ),
            ConfigEntry(
                key=CONF_DELETED_PROVIDERS,
                type=ConfigEntryType.STRING,
                required=False,
                multi_value=True,
                default_value=[],
                hidden=True,
            ),
            ConfigEntry(
                key=CONF_TRACK_RECONCILIATION_CURSOR,
                type=ConfigEntryType.INTEGER,
                required=False,
                multi_value=True,
                default_value=[0, 0],
                hidden=True,
            ),
            ConfigEntry(
                key=CONF_TRACK_RECONCILIATION_RESCAN_DUE,
                type=ConfigEntryType.BOOLEAN,
                required=False,
                default_value=False,
                hidden=True,
            ),
        )

    async def handle_config_action(
        self, action: str
    ) -> tuple[ConfigEntry, ...] | ConfigActionResult | None:
        """Handle a one-shot action button press and report its outcome."""
        if action == CONF_RESET_DB:
            await self._reset_database()
            await self.mass.cache.clear()
            await self.start_sync()
            return ConfigActionResult(translation_key=f"{CONF_RESET_DB}.result")
        return await super().handle_config_action(action)

    async def setup(self, config: CoreConfig) -> None:
        """Async initialize of module."""
        self.config = config
        set_keep_remasters_apart(bool(config.get_value(CONF_KEEP_REMASTERS_APART)))
        self.use_genre_tags_as_is = bool(config.get_value(CONF_USE_GENRE_TAGS_AS_IS))
        # setup library database
        await self._setup_database()

    async def post_setup(self) -> None:
        """Handle logic after all core controllers have been set up."""
        # make sure to finish any removal jobs
        for removed_provider in cast(
            "list[str]",
            self.mass.config.get_raw_core_config_value(self.domain, CONF_DELETED_PROVIDERS, []),
        ):
            await self.cleanup_provider(removed_provider)
        self._register_database_cleanup_task()
        self._register_provider_mapping_correction_task()
        self._restore_track_reconciliation_state()
        self._register_track_reconciliation_task()
        self._register_unavailable_mapping_check_task()
        self.genres.register_scheduled_scan_task()
        self.genres.resume_pending_rebuild()

    async def close(self) -> None:
        """Cleanup on exit."""
        if self._database:
            await self._database.close()

    async def update_config(self, config: CoreConfig, changed_keys: set[str]) -> None:
        """Handle logic when the config is updated."""
        await super().update_config(config, changed_keys)
        set_keep_remasters_apart(bool(config.get_value(CONF_KEEP_REMASTERS_APART)))
        self.use_genre_tags_as_is = bool(config.get_value(CONF_USE_GENRE_TAGS_AS_IS))
        if f"values/{CONF_USE_GENRE_TAGS_AS_IS}" in changed_keys:
            await self.genres.rebuild_genre_library()

    async def get_diagnostics(self) -> dict[str, SerializableType]:
        """Return diagnostics info for this controller to include in diagnostics reports."""
        return {
            "db_schema_version": DB_SCHEMA_VERSION,
            "sync_tasks_active": len(self.active_sync_tasks),
        }

    async def on_provider_loaded(self, provider: MusicProvider) -> None:
        """Handle logic when a provider is loaded."""
        await self.schedule_provider_sync(provider.instance_id)

    async def on_provider_unload(self, provider: MusicProvider) -> None:
        """
        Handle logic when a provider is (about to get) unloaded.

        Sync tasks are unscheduled by MusicAssistant.unload_provider itself, which also
        decides whether their persisted state is kept (reload) or cleared (removal).
        """

    async def check_provider_account(self, provider: MusicProvider) -> None:
        """
        Refuse a provider instance that signed in to another account than it is bound to.

        Called while the instance loads, before it goes live. The first load binds the
        instance to the account it reports. Nothing is checked when the provider does not
        report an account.

        :param provider: The provider instance that was just initialized.
        :raises LoginFailed: When the instance signed in to another account.
        """
        if (account_id := provider.account_id) is None:
            return
        instance_id = provider.instance_id
        bound = self.mass.config.get_provider_setup_value(instance_id, CONF_BOUND_ACCOUNT_ID)
        if bound is None:
            provider._update_setup_data(CONF_BOUND_ACCOUNT_ID, account_id)
        elif bound != account_id:
            msg = (
                "This is a different account than the one this provider was set up with. "
                "To use another account, remove this provider and add it again."
            )
            raise LoginFailed(msg, translation_key="provider_account_changed")

    @property
    def providers(self) -> list[MusicProvider]:
        """
        Return all loaded/running MusicProviders (instances).

        Note that this only returns the music sources the current user may see.
        """
        return cast(
            "list[MusicProvider]",
            [
                x
                for x in self._apply_user_provider_filter(self.mass.providers)
                if x.type == ProviderType.MUSIC
            ],
        )

    def get_visible_provider(
        self, instance_id_or_domain: str, strict: bool = False
    ) -> ProviderInstanceType | None:
        """
        Return the provider serving this instance id or domain, if the current user may see it.

        :param instance_id_or_domain: The provider instance id or domain to look up.
        :param strict: Serve exactly this instance, never another account of the service.
        """
        return visible_provider(self.mass, instance_id_or_domain, get_current_user(), strict)

    def resolve_visible_provider(
        self, instance_id_or_domain: str, strict: bool = False
    ) -> ProviderInstanceType:
        """
        Return the provider serving this instance id or domain, which the current user may see.

        :param instance_id_or_domain: The provider instance id or domain to look up.
        :param strict: Serve exactly this instance, never another account of the service.
        :raises InsufficientPermissions: The source is not one of the user's music sources.
        :raises ProviderUnavailableError: No provider the user may see serves it.
        """
        user = get_current_user()
        if provider := visible_provider(self.mass, instance_id_or_domain, user, strict):
            return provider
        if user and instance_id_or_domain in hidden_music_sources(self.mass, user):
            raise InsufficientPermissions(
                f"{instance_id_or_domain} is not a music source of this user"
            )
        raise ProviderUnavailableError(f"{instance_id_or_domain} is not available")

    @api_command("music/sync", required_scope=Scope.LIBRARY_MANAGE)
    async def start_sync(
        self,
        media_types: list[MediaType] | None = None,
        providers: list[str] | None = None,
    ) -> list[BackgroundTask]:
        """
        Start running the sync of (all or selected) musicproviders.

        media_types: only sync these media types. None for all.
        providers: only sync these provider instances. None for all.
        """
        tasks: list[BackgroundTask] = []
        if media_types is None:
            media_types = MediaType.ALL
        visible = self.providers
        # an admin manages every music source, also one that is not shared with them
        syncable = [
            provider
            for provider in self.mass.providers
            if isinstance(provider, MusicProvider)
            and (provider in visible or self.mass.config.can_manage_provider(provider.instance_id))
        ]
        if providers is None:
            providers = [x.instance_id for x in syncable]

        for media_type in media_types:
            for provider in syncable:
                if provider.instance_id not in providers:
                    continue
                if not self.library_supported(provider, media_type):
                    continue
                # handle mediatype specific sync config
                conf_key = f"library_sync_{media_type}s"
                sync_conf: ConfigValueType = await self.mass.config.get_provider_config_value(
                    provider.instance_id, conf_key
                )
                if not sync_conf:
                    continue
                await self._schedule_provider_mediatype_sync(provider, media_type, True)
                task_id = self._get_sync_task_id(provider, media_type)
                try:
                    tasks.append(self.mass.tasks.run_task(task_id))
                except InvalidDataError:
                    tasks.append(
                        self.mass.tasks.run_background_task(
                            task_id=task_id,
                            name=self._get_sync_task_name(provider, media_type),
                            handler=self._create_provider_sync_handler(provider, media_type),
                            translation_key=self._get_sync_task_translation_key(media_type),
                            translation_args=[provider.name],
                            translation_owner=self.translation_owner,
                            user_id=(user.user_id if (user := get_current_user()) else None),
                            metadata=self._get_sync_task_metadata(provider, media_type),
                            allow_retry=True,
                            priority=True,
                        )
                    )
        return tasks

    @property
    def active_sync_tasks(self) -> list[BackgroundTask]:
        """Return provider sync tasks that are currently pending or running."""
        return [
            task
            for task in self.mass.tasks.get_tasks_by_metadata(task_domain="music_sync")
            if task.status in (TaskStatus.PENDING, TaskStatus.RUNNING)
        ]

    @api_command("music/search", required_scope=Scope.LIBRARY_READ, allow_impersonation=True)
    async def search(
        self,
        search_query: str,
        media_types: list[MediaType] = MediaType.ALL,
        limit: int = 25,
        library_only: bool = False,
        providers: list[str] | None = None,
        tolerant: bool = True,
    ) -> SearchResults:
        """
        Perform global search for media items on all providers.

        :param search_query: Search query.
        :param media_types: A list of media_types to include.
        :param limit: number of items to return in the search (per type).
        :param library_only: Deprecated - use providers=["library"] instead.
        :param providers: Optionally restrict the search to the given providers
            (by instance id or domain), where the special value "library" selects
            the library. Omit to search the library and all available providers.
            Provider items that are in the library are only left out of the results
            when the library is included.
        :param tolerant: Return the library items whose name only comes close to the query
            (a spelling error, a number written differently) when the library has no
            literal match for it in any of the media types.
        """
        if not search_query.strip():
            # several providers reject an empty query with a hard error
            return SearchResults()
        if not media_types:
            media_types = MediaType.ALL
        if library_only and providers is None:
            # handle deprecated library_only flag
            providers = ["library"]
        # resolve the search targets: all (unique) music providers plus plugin
        # providers with search support, optionally filtered by the providers argument
        plugin_search_providers = [
            p.instance_id
            for p in self.mass.get_providers_supporting_feature(
                ProviderFeature.SEARCH,
                priority=(ProviderType.PLUGIN,),
            )
        ]
        all_search_providers = sorted(self.get_unique_providers() + plugin_search_providers)
        if providers is None:
            include_library = True
            search_providers = all_search_providers
        else:
            include_library = "library" in providers
            requested_providers = set(providers)
            # an account requested by its instance id is searched as is, also when
            # another account represents its streaming service
            requested_instances = requested_providers.intersection(
                self.get_active_provider_instances()
            )
            search_providers = sorted(
                requested_instances.union(
                    instance_id
                    for instance_id in all_search_providers
                    if (prov := self.get_visible_provider(instance_id))
                    and (
                        prov.instance_id in requested_providers
                        or prov.domain in requested_providers
                    )
                )
            )
        # use cache to avoid repeated searches; the library results are narrowed to what
        # the calling user may see, so the entry is kept per user (and role)
        user = get_current_user()
        cache_key = (
            f"{search_query}-{'-'.join(sorted([mt.value for mt in media_types]))}-{limit}-"
            f"{int(include_library)}-{int(tolerant)}-{','.join(search_providers)}-"
            f"{f'{user.user_id}:{user.role}' if user else ''}"
        )
        if cache := await self.mass.cache.get(
            key=cache_key,
            provider=self.domain,
            category=CACHE_CATEGORY_SEARCH_RESULTS,
            base_class=SearchResults,
        ):
            return cast("SearchResults", cache)
        # Check if the search query is a streaming provider public shareable URL
        if (
            url_result := await self._search_shareable_url(
                search_query, media_types, None if providers is None else search_providers
            )
        ) is not None:
            return url_result
        # handle normal global search by querying the library and all providers
        # the library (if included) is searched first: it is fast and its results are
        # used to deduplicate provider results and to skip provider searches for media
        # types that already have a (near) exact match in the library
        library_results = SearchResults()
        covered_media_types: set[tuple[MediaType, str]] = set()
        results_per_provider: list[SearchResults] = []
        if include_library:
            library_results = await self.search_library(search_query, media_types, limit=limit)
            if providers is None:
                # only apply the exact match shortcut on a regular global search;
                # an explicit providers selection must always search those providers
                covered_media_types = self._get_covered_media_types(library_results, search_query)
            if tolerant and not any(
                getattr(library_results, field) for field in _LIBRARY_SEARCH_FIELDS.values()
            ):
                # names that come close to the query only count when no media type holds
                # it, and after the shortcut is decided: a guess never goes before a
                # literal match and never stands in for a provider
                library_results = await self.search_library(
                    search_query, media_types, limit=limit, tolerant=True
                )
            results_per_provider.append(library_results)
        all_results_complete = True
        if search_providers:
            # create a set of all provider item ids already in library
            # this way we can avoid returning duplicates in the search results
            all_prov_item_ids = {
                (item.media_type, prov_mapping.provider_domain, prov_mapping.item_id)
                for items in (
                    library_results.artists,
                    library_results.albums,
                    library_results.tracks,
                    library_results.playlists,
                    library_results.radio,
                    library_results.audiobooks,
                    library_results.podcasts,
                )
                for item in items
                for prov_mapping in cast("MediaItemType", item).provider_mappings
            }
            provider_searches: list[Coroutine[Any, Any, SearchResults | None]] = []
            for provider_instance in search_providers:
                if not (prov := self.get_visible_provider(provider_instance)):
                    continue
                # skip media types for which the library already holds a (near)
                # exact match that is mapped to this provider: searching the
                # provider again for that media type will not add anything new
                prov_media_types = [
                    mt
                    for mt in media_types
                    if (mt, prov.domain) not in covered_media_types
                    and (mt, prov.instance_id) not in covered_media_types
                ]
                if not prov_media_types:
                    continue
                provider_searches.append(
                    self._search_provider(
                        search_query,
                        provider_instance,
                        prov_media_types,
                        limit=limit,
                        skip_item_ids=all_prov_item_ids,
                        soft_timeout=SEARCH_PROVIDER_SOFT_TIMEOUT,
                    )
                )
            # include results from all (unique) music providers
            # one failing provider must not break the entire search,
            # so exceptions are logged and excluded from the results
            gather_results = await asyncio.gather(*provider_searches, return_exceptions=True)
            for res in gather_results:
                if isinstance(res, SearchResults):
                    results_per_provider.append(res)
                    continue
                # a provider that failed or timed out contributes no results
                all_results_complete = False
                if isinstance(res, BaseException):
                    self.logger.error("Search on provider failed", exc_info=res)
        result = self._combine_search_results(results_per_provider, search_query, limit)
        # only cache the combined result if all providers contributed,
        # so a failed or timed out provider is retried on a next search
        if all_results_complete:
            await self._cache_search_results(
                cache_key, result, SEARCH_CACHE_EXPIRATION_COMBINED, self.domain
            )
        return result

    async def search_provider(
        self,
        search_query: str,
        provider_instance_id_or_domain: str,
        media_types: list[MediaType],
        limit: int = 10,
        allowed_provider_instances: set[str] | None = None,
    ) -> SearchResults:
        """
        Search one provider within the allowed scope.

        :param search_query: Search query.
        :param provider_instance_id_or_domain: Provider instance ID or domain.
        :param media_types: Media types to include.
        :param limit: Maximum results per media type.
        :param allowed_provider_instances: Provider instances allowed for this search.
        """
        domain_in_scope = False
        if allowed_provider_instances is not None:
            allowed_providers = [
                provider
                for provider_instance_id in sorted(allowed_provider_instances)
                if isinstance(
                    provider := self.mass.get_provider(
                        provider_instance_id,
                        return_unavailable=True,
                    ),
                    MusicProvider,
                )
                and provider.instance_id == provider_instance_id
            ]
            # Treat any allowed sibling of this domain as in scope, even if all are down.
            domain_in_scope = any(
                provider.domain == provider_instance_id_or_domain for provider in allowed_providers
            )
            available_providers = [provider for provider in allowed_providers if provider.available]
        else:
            available_providers = self.providers
        provider = next(
            (
                item
                for item in available_providers
                if item.instance_id == provider_instance_id_or_domain
            ),
            None,
        ) or next(
            (
                item
                for item in available_providers
                if item.domain == provider_instance_id_or_domain and item.available
            ),
            None,
        )
        if provider is None:
            if allowed_provider_instances is not None and (
                provider_instance_id_or_domain in allowed_provider_instances or domain_in_scope
            ):
                raise ResourceTemporarilyUnavailable(
                    f"Provider {provider_instance_id_or_domain} is unavailable"
                )
            return SearchResults()
        result = await self._search_provider(
            search_query,
            provider.instance_id,
            media_types,
            limit=limit,
            strict_provider_instance=True,
            # the caller resolves one item against many providers and pauses a rate
            # limited one, so a rate limit must not arrive as a plain failure
            raise_rate_limited=True,
        )
        if result is None:
            raise ResourceTemporarilyUnavailable(
                f"Search on provider {provider.name} failed or timed out"
            )
        return result

    async def search_library(
        self,
        search_query: str,
        media_types: list[MediaType],
        limit: int = 10,
        tolerant: bool = False,
    ) -> SearchResults:
        """
        Perform search on the library.

        :param search_query: Search query
        :param media_types: A list of media_types to include.
        :param limit: number of items to return in the search (per type).
        :param tolerant: Return the items whose name comes close to the query (a spelling
            error, a number written differently) instead of the ones that hold it literally.
        """
        result = SearchResults()
        # search all media types in parallel, each is an independent db query
        searchable_media_types = [x for x in media_types if x in _LIBRARY_SEARCH_FIELDS]
        search_results = await asyncio.gather(
            *[
                controller.search_library_tolerant(search_query, limit)
                if tolerant
                else controller.search(search_query, "library", limit=limit)
                for controller in map(self.get_controller, searchable_media_types)
            ]
        )
        for media_type, items in zip(searchable_media_types, search_results, strict=True):
            if items:
                setattr(result, _LIBRARY_SEARCH_FIELDS[media_type], items)
        return result

    @api_command("music/browse", required_scope=Scope.LIBRARY_READ, allow_impersonation=True)
    async def browse(
        self,
        path: str | None = None,
        *,
        player_id: str | None = None,
        search: str | None = None,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        limit: int | None = 500,
        offset: int = 0,
        random_seed: int | None = None,
    ) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Browse Music providers, searched, sorted and paged.

        A provider's standard library folders are read a page at a time from the library, and
        a streaming provider's other folders are browsed once and served from the cache for a
        while. The entry that leads back up a level always comes first.

        :param path: The path to browse; None or "root" for the root level.
        :param player_id: Scope audio-source listings to the sources bound to this
            player (sources of player-unbound plugins are always included).
        :param search: Only list the items whose name, album name or artist name contains
            this text.
        :param sort_field: Sort field, the order of the folder (ORIGINAL) when omitted; sorted
            by name, the folders come before the other items.
        :param sort_direction: Sort direction, the field's default when omitted.
        :param limit: Maximum number of items to return; 0 returns them all.
        :param offset: Number of items to skip.
        :param random_seed: Keep random ordering stable across pages with the same seed.
        :raises InvalidDataError: When the sort field is not offered for browsing.
        """
        sort_field, sort_direction = resolve_listing_sort(
            ListingType.BROWSE, sort_field, sort_direction
        )

        def _listed(
            back_items: Sequence[BrowseFolder],
            items: Sequence[MediaItemType | ItemMapping | BrowseFolder],
        ) -> list[MediaItemType | ItemMapping | BrowseFolder]:
            listed = apply_listing(
                items,
                ListingType.BROWSE,
                search=search,
                sort_field=sort_field,
                sort_direction=sort_direction,
                random_seed=random_seed,
            )
            if sort_field == SortField.NAME and back_items:
                # the folders come before the other items, as in a file browser
                listed.sort(key=lambda item: not isinstance(item, BrowseFolder))
            listing = [*back_items, *listed]
            return listing[offset : offset + limit] if limit else listing[offset:]

        if not path or path == "root":
            root_items = self._browse_provider_roots()
            if await self._get_live_audio_sources(player_id):
                root_items.append(
                    BrowseFolder(
                        item_id="root",
                        provider=LIVE_SOURCES_BROWSE_SCHEME,
                        path=f"{LIVE_SOURCES_BROWSE_SCHEME}://",
                        uri=f"{LIVE_SOURCES_BROWSE_SCHEME}://",
                        name="Live sources",
                        translation_key="live_sources",
                    )
                )
            return _listed([], root_items)

        # provider level
        prepend_items: list[BrowseFolder] = []
        provider_instance, sub_path = path.split("://", 1)
        browse_prov = self.mass.get_provider(provider_instance)
        if browse_prov and not self._apply_user_provider_filter([browse_prov]):
            raise InsufficientPermissions(f"{browse_prov.name} is not a music source of this user")
        is_recommendations = provider_instance == RECOMMENDATIONS_BROWSE_SCHEME
        is_live_sources = provider_instance == LIVE_SOURCES_BROWSE_SCHEME
        is_provider_group = not sub_path and provider_instance.startswith(
            PROVIDER_GROUP_BROWSE_PREFIX
        )
        # handle regular provider listing, always add back folder first
        has_listing = (
            browse_prov is not None or is_recommendations or is_live_sources or is_provider_group
        )
        if not has_listing or not sub_path:
            back_path = "root"
            if browse_prov and browse_prov.browse_group_translation_key is not None:
                back_path = f"{PROVIDER_GROUP_BROWSE_PREFIX}{browse_prov.domain}://"
            prepend_items.append(
                BrowseFolder(item_id="root", provider="library", path=back_path, name="..")
            )
            if not has_listing:
                return _listed(prepend_items, [])
        else:
            if is_recommendations:
                # a row id may carry slashes of its own, so only the provider ends a level
                provider_level, _, row_id = sub_path.partition("/")
                back_path = (
                    f"{provider_instance}://{provider_level}"
                    if row_id
                    else f"{provider_instance}://"
                )
            else:
                back_path = f"{provider_instance}://" + "/".join(sub_path.split("/")[:-1])
            prepend_items.append(
                BrowseFolder(
                    item_id="back",
                    provider=provider_instance,
                    path=back_path,
                    name="..",
                )
            )
        if is_provider_group:
            instances = self.mass.get_provider_instances(
                provider_instance.removeprefix(PROVIDER_GROUP_BROWSE_PREFIX)
            )
            return _listed(
                prepend_items,
                [
                    prov.get_browse_root_item()
                    for prov in self._apply_user_provider_filter(instances)
                    if prov.browse_group_translation_key is not None
                    and ProviderFeature.BROWSE in prov.supported_features
                ],
            )
        if is_recommendations:
            return _listed(
                prepend_items,
                await self.recommendations.browse(sub_path, random_seed=random_seed),
            )
        if is_live_sources:
            return _listed(
                prepend_items,
                [
                    self._client_audio_source(source)
                    for source in await self._get_live_audio_sources(player_id)
                ],
            )
        # AudioSource providers don't implement browse(); list their initiable sources directly
        if (
            isinstance(browse_prov, AudioSourceMixin)
            and ProviderFeature.AUDIO_SOURCE in browse_prov.supported_features
        ):
            initiable_items: list[MediaItemType | BrowseFolder] = [
                self._client_audio_source(source)
                for source in await self._get_provider_audio_sources(browse_prov, player_id)
                if source.can_initiate
            ]
            return _listed(prepend_items, initiable_items)
        if (
            isinstance(browse_prov, MusicProvider)
            and ProviderFeature.BROWSE in browse_prov.supported_features
            and (media_type := _library_folder(browse_prov, sub_path)) is not None
            # a provider's own browse may list these folders its own way
            and type(browse_prov).browse is MusicProvider.browse
            and (
                page := await self._library_folder_page(
                    browse_prov,
                    media_type,
                    prepend_items,
                    search=search,
                    sort_field=sort_field,
                    sort_direction=sort_direction,
                    limit=limit or 0,
                    offset=offset,
                    random_seed=random_seed,
                )
            )
            is not None
        ):
            return page
        if (
            isinstance(browse_prov, MusicProvider)
            and browse_prov.is_streaming_provider
            # not when another account of the service answers for an unavailable one
            and browse_prov.instance_id == provider_instance
        ):
            # a streaming service is browsed once for the pages, sorts and searches of a
            # folder; a local or own-server source is read anew, so a change shows right away
            prov_items: Sequence[MediaItemType | ItemMapping | BrowseFolder] = await cached_listing(
                self.mass,
                ListingType.BROWSE,
                path,
                lambda: _browse_folder(browse_prov, path),
                item_type=_BrowseItem,
                expiration=BROWSE_CACHE_EXPIRATION,
            )
        else:
            prov_items = await cast("MediaCatalogMixin", browse_prov).browse(path=path)
        return _listed(prepend_items, prov_items)

    @api_command("music/sort_options", required_scope=Scope.LIBRARY_READ)
    def sort_options(self, listing: ListingType) -> list[SortOptionInfo]:
        """
        Return the sort options a listing offers, the listing's default first.

        :param listing: The listing to get the sort options of.
        :raises InvalidDataError: When this server does not serve the listing.
        """
        if (options := LISTING_SORT_OPTIONS.get(listing)) is None:
            raise InvalidDataError(f"Listing {listing.value} is not supported")
        return list(options)

    @api_command("music/recently_played_items", required_scope=Scope.LIBRARY_READ)
    async def recently_played(
        self,
        limit: int = 10,
        media_types: list[MediaType] | None = None,
        userid: str | None = None,
        queue_id: str | None = None,
        fully_played_only: bool = True,
        user_initiated_only: bool = False,
        played_after_timestamp: int | None = None,
        providers: list[str] | None = None,
        *,
        always_include_media_types: list[MediaType] | None = None,
    ) -> list[ItemMapping]:
        """
        Return a list of the last played items.

        :param limit: Maximum number of items to return.
        :param media_types: Filter by media types.
        :param userid: Filter by specific user ID.
        :param queue_id: Filter by specific queue ID.
        :param fully_played_only: If True, only return fully played items.
        :param user_initiated_only: If True, only return items initiated by the user.
        :param played_after_timestamp: If set, only return items played at or after this
            epoch-seconds timestamp.
        :param providers: Restrict results to items reachable through one of these provider
            instance ids (OR semantics). None applies no filter; an explicit empty list
            returns no items.
        :param always_include_media_types: Media types to include regardless of
            user_initiated_only (e.g. podcasts/audiobooks, which have no user-initiated
            container).
        """
        if providers is not None and not providers:
            return []
        if media_types is None:
            media_types = MediaType.ALL
        media_types_str = "(" + ",".join(f'"{x}"' for x in media_types) + ")"
        available_providers = ("library", *self.get_active_provider_instances())
        available_providers_str = "(" + ",".join(f'"{x}"' for x in available_providers) + ")"
        # user_initiated_only constrains only `media_types`; always_include_media_types are
        # included regardless (e.g. podcasts/audiobooks have no user-initiated container row).
        media_type_clause = f"p.media_type in {media_types_str}"
        if user_initiated_only:
            media_type_clause += " AND p.user_initiated = 1"
        media_type_clause = f"({media_type_clause})"
        if always_include_media_types:
            always_str = "(" + ",".join(f'"{x}"' for x in always_include_media_types) + ")"
            media_type_clause = f"({media_type_clause} OR p.media_type in {always_str})"

        params: dict[str, Any] = {}
        user = get_current_user()
        # a library row only needs resolving through its provider mappings when a filter
        # (explicit or user-scoped) is actually active; otherwise every library row is
        # kept, matching this method's unfiltered behavior.
        if providers is not None or (user and visible_music_sources(self.mass, user) is not None):
            requested_clause = ""
            direct_requested_clause = ""
            if providers is not None:
                params["requested_providers"] = providers
                requested_clause = " AND m.provider_instance IN :requested_providers"
                direct_requested_clause = " AND p.provider IN :requested_providers"
            provider_clause = (
                "(CASE WHEN p.provider = 'library' THEN "
                f"EXISTS (SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} m "
                "WHERE m.item_id = p.item_id AND m.media_type = p.media_type "
                f"AND m.available = 1 "
                f"AND m.provider_instance IN {available_providers_str}{requested_clause}) "
                f"ELSE (p.provider IN {available_providers_str}{direct_requested_clause}) END)"
            )
        else:
            provider_clause = f"p.provider IN {available_providers_str}"
        query = (
            f"SELECT p.*, {_PLAYLOG_ENTRY_COLUMNS} "
            f"FROM {DB_TABLE_MEDIA_PROGRESS} p {_PLAYLOG_ENTRY_JOIN} "
            f"WHERE {media_type_clause} AND {provider_clause} "
        )
        if fully_played_only:
            query += "AND p.fully_played = 1 "
        if userid:
            query += "AND p.userid = :userid "
            params["userid"] = userid
        elif user:
            query += "AND p.userid = :userid "
            params["userid"] = user.user_id
        if queue_id:
            # the playlog names the player a queue belongs to
            query += "AND p.queue_id = :queue_id "
            params["queue_id"] = self.mass.player_queues.player_id_for(queue_id)
        if played_after_timestamp is not None:
            query += "AND p.timestamp >= :played_after_timestamp "
            params["played_after_timestamp"] = played_after_timestamp
        query += "ORDER BY p.timestamp DESC, p.rowid DESC"
        result: list[ItemMapping] = []
        available_providers = ("library", *get_global_cache_value("available_providers", []))
        # an entry keeps the id its newest play was logged under, so it matches a playlog row
        db_rows = await self._get_newest_playlog_entries(query, params, limit)
        images = await self._get_current_playlog_images(db_rows)
        for db_row, image in zip(db_rows, images, strict=True):
            provider = db_row["provider"]
            result.append(
                ItemMapping.from_dict(
                    {
                        "item_id": db_row["item_id"],
                        "provider": provider,
                        "media_type": db_row["media_type"],
                        "name": db_row["name"],
                        "image": image,
                        "available": provider in available_providers,
                    }
                )
            )
        return result

    async def recently_played_tracks(
        self,
        limit: int,
        played_after_timestamp: int,
        userid: str | None = None,
    ) -> list[RecentPlayedTrack]:
        """
        Return recently played, fully played tracks with their recorded artists, newest first.

        :param limit: Maximum number of plays to return.
        :param played_after_timestamp: Only include plays at or after this epoch-seconds timestamp.
        :param userid: Restrict to this user (defaults to the current session user, else all users).
        """
        query = (
            f"SELECT p.item_id, p.provider, p.name, p.image, p.artists, p.media_type, "
            f"{_PLAYLOG_ENTRY_COLUMNS} FROM {DB_TABLE_MEDIA_PROGRESS} p {_PLAYLOG_ENTRY_JOIN} "
            "WHERE p.media_type = 'track' AND p.fully_played = 1 "
            "AND p.timestamp >= :played_after_timestamp "
        )
        params: dict[str, Any] = {"played_after_timestamp": played_after_timestamp}
        if userid:
            query += "AND p.userid = :userid "
            params["userid"] = userid
        elif user := get_current_user():
            query += "AND p.userid = :userid "
            params["userid"] = user.user_id
        query += "ORDER BY p.timestamp DESC"
        db_rows = await self.mass.music.database.get_rows_from_query(
            query, params=params, limit=limit
        )
        images = await self._get_current_playlog_images(db_rows)
        available_providers = ("library", *get_global_cache_value("available_providers", []))
        return [
            RecentPlayedTrack(
                track=ItemMapping.from_dict(
                    {
                        "item_id": db_row["item_id"],
                        "provider": db_row["provider"],
                        "media_type": "track",
                        "name": db_row["name"],
                        "image": image,
                        "available": db_row["provider"] in available_providers,
                    }
                ),
                artists=[ItemMapping.from_dict(artist) for artist in json_loads(db_row["artists"])]
                if db_row["artists"]
                else [],
            )
            for db_row, image in zip(db_rows, images, strict=True)
        ]

    @api_command("music/recently_added_tracks", required_scope=Scope.LIBRARY_READ)
    async def recently_added_tracks(self, limit: int = 10) -> list[Track]:
        """Return a list of the last added tracks."""
        return await self.tracks.library_items(
            limit=limit,
            sort_field=SortField.TIMESTAMP_ADDED,
            sort_direction=SortDirection.DESC,
            summary=False,
        )

    @api_command("music/in_progress_items", required_scope=Scope.LIBRARY_READ)
    async def in_progress_items(
        self, limit: int = 10, all_users: bool = False, providers: list[str] | None = None
    ) -> list[ItemMapping]:
        """
        Return a list of the Audiobooks and PodcastEpisodes that are in progress.

        :param limit: Maximum number of items to return.
        :param all_users: If True, include in-progress items across all users, not just
            the current session's user.
        :param providers: Restrict results to items reachable through one of these provider
            instance ids (OR semantics). None applies no filter; an explicit empty list
            returns no items.
        """
        if providers is not None and not providers:
            return []
        available_providers = ("library", *self.get_active_provider_instances())
        available_providers_str = "(" + ",".join(f'"{x}"' for x in available_providers) + ")"
        params: dict[str, Any] = {}
        requested_clause = ""
        direct_requested_clause = ""
        if providers is not None:
            params["requested_providers"] = providers
            requested_clause = " AND m.provider_instance IN :requested_providers"
            direct_requested_clause = " AND p.provider IN :requested_providers"

        # An audiobook can be part of the library, in contrast to podcast episodes.
        # We then need to check the provider mappings table.
        one_week_ago = int(utc_timestamp()) - (7 * 86400)
        query = (
            "SELECT p.item_id, p.media_type, p.name, p.image, p.provider, "
            f"{_PLAYLOG_ENTRY_COLUMNS} "
            f"FROM {DB_TABLE_MEDIA_PROGRESS} p {_PLAYLOG_ENTRY_JOIN} "
            "WHERE p.media_type IN ('audiobook', 'podcast_episode') "
            "AND p.fully_played = 0 "
            "AND p.seconds_played > 0 "
            # an episode shows for a week, or as long as its podcast is in the library
            f"AND (p.media_type != 'podcast_episode' OR p.timestamp >= {one_week_ago} "
            f"OR EXISTS (SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} pm "
            "WHERE pm.media_type = 'podcast' AND pm.provider_instance = p.provider "
            "AND pm.provider_item_id = p.podcast_item_id AND pm.in_library = 1)) "
        )
        query += (
            "AND ( "
            "CASE WHEN p.provider = 'library' THEN "
            f"EXISTS (SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} m "
            "WHERE m.item_id = p.item_id AND m.media_type = p.media_type "
            # a library row that only holds a dislike is not in the library
            "AND m.available = 1 AND m.in_library = 1 "
        )
        if not all_users and (user := get_current_user()):
            filter_for_str = available_providers_str
            if (visible := visible_music_sources(self.mass, user)) is not None:
                filter_for_str = "(" + ",".join(f'"{x}"' for x in visible) + ")"
            query += (
                f"AND m.provider_instance IN {filter_for_str} "
                f"AND m.provider_instance IN {available_providers_str}"
                f"{requested_clause} "
                ") "
                f"ELSE (p.provider IN {filter_for_str} AND p.provider IN {available_providers_str}"
                f"{direct_requested_clause})"
                "END "
                ") "
                f"AND p.userid = '{user.user_id}' "
            )
        else:
            # for a library item, we still have to verify via the provider mapping table
            # that the provider is available
            query += (
                f"AND m.provider_instance IN {available_providers_str}"
                f"{requested_clause} "
                ") "
                f"ELSE p.provider IN {available_providers_str}"
                f"{direct_requested_clause} "
                "END "
                ") "
            )
        query += "ORDER BY timestamp DESC"

        db_rows = await self.mass.music.database.get_rows_from_query(
            query, params=params or None, limit=limit
        )
        result: list[ItemMapping] = []
        images = await self._get_current_playlog_images(db_rows)
        for db_row, image in zip(db_rows, images, strict=True):
            provider = db_row["provider"]
            result.append(
                ItemMapping.from_dict(
                    {
                        "item_id": db_row["item_id"],
                        "provider": provider,
                        "media_type": db_row["media_type"],
                        "name": db_row["name"],
                        "image": image,
                        "available": provider in available_providers,
                    }
                )
            )
        return result

    async def get_playlog_provider_item_ids(
        self, provider_instance_id: str, limit: int = 0, userid: str | None = None
    ) -> list[tuple[MediaType, str]]:
        """Return a list of MediaType and provider_item_id of items in playlog of provider."""
        # check if there is a provider user
        # this method is not available in the frontend, so no need to check for session users.
        user: User | None = None
        if userid:
            # userid overridden by parameter
            user = await self.mass.webserver.auth.get_user(userid)
        elif provider_user := await self._get_user_for_provider(provider_instance_id):
            # based on configured provider filter we can try to find a user
            user = provider_user

        query = (
            f"SELECT * FROM {DB_TABLE_MEDIA_PROGRESS} "
            "WHERE media_type in ('audiobook', 'podcast_episode') "
            "AND provider in ('library', :provider_instance_id)"
        )
        params: dict[str, Any] = {"provider_instance_id": provider_instance_id}
        if user:
            # NOTE: if no user was found, we will return playlog items for all users
            query += " AND userid = :userid"
            params["userid"] = user.user_id
        db_rows = await self.mass.music.database.get_rows_from_query(query, params, limit=limit)

        result: list[tuple[MediaType, str]] = []
        for db_row in db_rows:
            if db_row["provider"] == "library":
                # If the provider is library, we need to make sure that the item
                # is part of the passed provider_instance_id.
                # A podcast_episode cannot be in the provider_mappings
                # so these entries must be audiobooks.
                subquery = (
                    f"SELECT * FROM {DB_TABLE_PROVIDER_MAPPINGS} "
                    "WHERE media_type = 'audiobook' AND item_id = :item_id "
                    "AND provider_instance = :provider_instance_id"
                )
                subrow = await self.mass.music.database.get_rows_from_query(
                    subquery,
                    {
                        "item_id": db_row["item_id"],
                        "provider_instance_id": provider_instance_id,
                    },
                )
                if len(subrow) != 1:
                    continue
                result.append((MediaType.AUDIOBOOK, subrow[0]["provider_item_id"]))
                continue
            # non library - item id is provider_item_id
            result.append((MediaType(db_row["media_type"]), db_row["item_id"]))

        return result

    async def get_playlog_name_and_image(
        self, item_id: str, provider_instance_id: str, media_type: MediaType
    ) -> tuple[str, MediaItemImage | None] | None:
        """
        Return the name and image a played item had when it was played, None if never played.

        :param item_id: The provider's id of the item.
        :param provider_instance_id: The provider instance the item was played from.
        :param media_type: The media type of the item.
        """
        db_row = await self.database.get_row(
            DB_TABLE_MEDIA_PROGRESS,
            {
                "item_id": item_id,
                "provider": provider_instance_id,
                "media_type": media_type.value,
            },
        )
        if db_row is None:
            return None
        image = MediaItemImage.from_dict(json_loads(db_row["image"])) if db_row["image"] else None
        return db_row["name"], image

    @api_command("music/item_by_uri", required_scope=Scope.LIBRARY_READ, allow_impersonation=True)
    async def get_item_by_uri(
        self, uri: str, allow_update_metadata: bool = False
    ) -> MediaItemType | BrowseFolder:
        """Fetch MediaItem by uri."""
        media_type, provider_instance_id_or_domain, item_id = await parse_uri(uri)
        return await self.get_item(
            media_type=media_type,
            item_id=item_id,
            provider_instance_id_or_domain=provider_instance_id_or_domain,
            allow_update_metadata=allow_update_metadata,
        )

    @api_command("music/sound_effects", required_scope=Scope.LIBRARY_READ)
    async def sound_effects(self) -> list[SoundEffect]:
        """Return all sound effect items from providers supporting them."""
        providers = self._apply_user_provider_filter(
            self.mass.get_providers_supporting_feature(ProviderFeature.SOUND_EFFECTS)
        )
        results_per_provider: list[list[SoundEffect]] = await asyncio.gather(
            *[
                self._get_provider_sound_effects(cast("MusicProvider", provider))
                for provider in providers
            ]
        )
        return [item for sublist in results_per_provider for item in sublist]

    @api_command("music/live_sources", required_scope=Scope.LIBRARY_READ)
    async def live_sources(self, player_id: str | None = None) -> list[PlayerSource]:
        """
        Return the live sources the calling user can start, and the inputs a player can switch to.

        Each entry carries its own name and the player it belongs to, None for a source that
        belongs to no player. A live source is listed by its uri, which plays it on any player;
        an input by its id in the source list of the player.

        :param player_id: The player to start them on: only its own sources of a provider that
            binds them to players are listed, and the inputs it can switch to come along. None
            for the live sources of all players.
        """
        entries = [
            self._live_source_entry(source, uri)
            for source in await self._get_live_audio_sources(player_id)
            if (uri := source.uri)
        ]
        if (
            player_id is None
            or (player := self.mass.players.get_player(player_id)) is None
            or not has_player_access(get_current_user(), player.player_id, player)
            # a player synced to another plays what that player plays
            or player.synced_to
        ):
            return entries
        listed = {entry.id for entry in entries}
        inputs = [
            entry
            for entry in player.source_list
            if entry.is_input and not entry.passive and entry.id not in listed
        ]
        entries += [
            replace(entry, owner_player_id=entry.owner_player_id or player.player_id)
            for entry in self._without_inaccessible_audio_sources(inputs)
        ]
        return entries

    @api_command("music/item", required_scope=Scope.LIBRARY_READ, allow_impersonation=True)
    async def get_item(
        self,
        media_type: MediaType,
        item_id: str,
        provider_instance_id_or_domain: str,
        allow_update_metadata: bool = True,
    ) -> MediaItemType | BrowseFolder:
        """Get single music item by id and media type."""
        provider = self.mass.get_provider(provider_instance_id_or_domain)
        if media_type in (
            MediaType.TRACK,
            MediaType.RADIO,
            MediaType.SOUND_EFFECT,
            MediaType.UNKNOWN,  # e.g. plain (HA) URLs, see helpers/uri.py
        ) and (
            provider_instance_id_or_domain == "builtin"
            or (provider and provider.domain == "builtin")
        ):
            # handle special case of 'builtin' MusicProvider which allows us to play regular url's
            builtin_prov = cast("BuiltinProvider", provider or self.mass.get_provider("builtin"))
            if media_type == MediaType.RADIO:
                # a radio station must stay a radio station, also when the stream
                # reports a duration or carries no ICY name
                return await builtin_prov.get_radio(item_id)
            if media_type == MediaType.TRACK:
                # and a track must stay a track, also when the stream carries an
                # ICY name or reports no duration
                return await builtin_prov.get_track(item_id)
            return await builtin_prov.parse_item(item_id, requested_media_type=media_type)
        if media_type == MediaType.PODCAST_EPISODE:
            # special case for podcast episodes
            return await self.podcasts.episode(item_id, provider_instance_id_or_domain)
        if media_type == MediaType.FOLDER:
            # special case for folders
            return BrowseFolder(
                item_id=item_id,
                provider=provider_instance_id_or_domain,
                name=item_id,
            )
        if media_type == MediaType.AUDIO_SOURCE:
            return self._client_audio_source(
                await self.get_audio_source(item_id, provider_instance_id_or_domain)
            )
        if media_type == MediaType.SOUND_EFFECT:
            # Sound effects are not library-backed; resolve them live from the
            # owning music provider. Returning the live MediaItem lets play_media
            # create a queue item the standard way.
            prov = self.get_visible_provider(provider_instance_id_or_domain)
            if isinstance(prov, MusicProvider) and (
                ProviderFeature.SOUND_EFFECTS in prov.supported_features
            ):
                return await prov.get_sound_effect(item_id)
            raise MediaNotFoundError(
                f"SoundEffect {provider_instance_id_or_domain}/{item_id} not found"
            )
        if media_type == MediaType.COLLECTION:
            ctrl = self.get_controller_for_collection(item_id)
            return await ctrl.get_collection(item_id)
        ctrl = self.get_controller(media_type)
        return await ctrl.get(
            item_id=item_id,
            provider_instance_id_or_domain=provider_instance_id_or_domain,
            allow_update_metadata=allow_update_metadata,
        )

    async def get_audio_source(
        self, item_id: str, provider_instance_id_or_domain: str
    ) -> AudioSource:
        """
        Return a live audio source as its provider delivers it, with its plain name.

        Only a source the calling user may use is returned: not one that belongs to a player
        the user has no access to. A client gets the source from the item commands instead,
        named for outside any player.

        :param item_id: Id of the source at its provider.
        :param provider_instance_id_or_domain: The provider that delivers it.
        :raises MediaNotFoundError: When the provider delivers no such source, or none the
            calling user may use.
        """
        # AudioSources are not library-backed; resolve them through the sources
        # the owning provider lists for the calling user
        prov = self.mass.get_provider(provider_instance_id_or_domain)
        if isinstance(prov, AudioSourceMixin):
            for source in await self._get_provider_audio_sources(prov, None):
                if source.item_id == item_id:
                    return source
        raise MediaNotFoundError(
            f"AudioSource {provider_instance_id_or_domain}/{item_id} not found"
        )

    @api_command(
        "music/get_library_item", required_scope=Scope.LIBRARY_READ, allow_impersonation=True
    )
    async def get_library_item_by_prov_id(
        self,
        media_type: MediaType,
        item_id: str,
        provider_instance_id_or_domain: str,
    ) -> MediaItemType | None:
        """Get the library item for the given provider item, if present on the user's sources."""
        ctrl = self.get_controller(media_type)
        item = await ctrl.get_visible_library_item_by_prov_id(
            item_id=item_id,
            provider_instance_id_or_domain=provider_instance_id_or_domain,
        )
        if item is None:
            return None
        if isinstance(item, Playlist) and not self.playlists.visible_to_caller(item):
            return None
        return item

    @api_command(
        "music/favorites/set_item", required_scope=Scope.LIBRARY_WRITE, allow_impersonation=True
    )
    async def set_item_favorite(
        self,
        item: str | MediaItemType | ItemMapping,
        favorite: bool | None,
    ) -> None:
        """
        Set the calling user's like, dislike or unset on a media item.

        :param item: The item (uri or media item) to set the state on.
        :param favorite: True to like, False to dislike, None to clear the state.
        """
        if isinstance(item, str):
            # Inspect the URI's media_type first so a stale audio-source URI
            # whose plugin is unloaded gives the honest rejection error
            # instead of bubbling MediaNotFoundError from get_item_by_uri.
            try:
                uri_media_type, _, _ = await parse_uri(item)
            except InvalidProviderURI, InvalidProviderID:
                uri_media_type = None
            if uri_media_type in NON_LIBRARY_MEDIA_TYPES:
                raise UnsupportedFeaturedException(
                    f"{uri_media_type.value} items can not be favorites",
                    translation_key="item_type_not_favorite",
                    translation_owner=self.translation_owner,
                )
            # a favorite URI always resolves to a media item, never a BrowseFolder
            item = cast("MediaItemType", await self.get_item_by_uri(item))
        if item.media_type in NON_LIBRARY_MEDIA_TYPES:
            # AudioSources and SoundEffects are live provider content (existence
            # depends on a loaded provider) and have no stable library identity, and
            # a podcast episode is not stored either, so none can be persisted as favorites.
            raise UnsupportedFeaturedException(
                f"{item.media_type.value} items can not be favorites",
                translation_key="item_type_not_favorite",
                translation_owner=self.translation_owner,
            )
        # make sure we have a full library item
        # a favorite must always be in the library
        full_item = cast(
            "MediaItemType",
            await self.get_item(
                item.media_type, item.item_id, item.provider, allow_update_metadata=False
            ),
        )
        ctrl = self.get_controller(item.media_type)
        if full_item.provider != "library" and (
            library_item := await ctrl.get_visible_library_item_by_prov_id(
                full_item.item_id, full_item.provider
            )
        ):
            # get_item serves a builtin track or radio as is, also when the library holds it
            full_item = library_item
        if full_item.provider != "library":
            if favorite is None:
                # nothing to clear on an item that is not in the library
                return
            if favorite:
                full_item = await self.add_item_to_library(full_item)
            else:
                # a dislike needs a library row to hang on, but the item is not in the
                # user's library on any source: no library write to a provider, and the
                # row stays out of the library listings
                full_item = await cast(
                    "MediaControllerBase[MediaItemType]", ctrl
                ).add_item_to_library(full_item)
                await self._link_genres_if_unmapped(full_item)
        elif (
            favorite
            and (own_mappings := self._write_target_mappings(full_item.provider_mappings))
            and not any(mapping.in_library for mapping in own_mappings)
        ):
            # a row that only ever held a dislike, or that another member holds in their
            # library, joins the user's own library for real on a like
            full_item = await self.add_item_to_library(full_item)
        # set favorite in library db
        await ctrl.set_favorite(full_item.item_id, favorite, await self.acting_user_ids())
        # forward to the music sources this user may write to, never to somebody else's
        for prov_mapping in self._write_target_mappings(full_item.provider_mappings):
            provider = exact_provider(self.mass, prov_mapping.provider_instance)
            if not isinstance(provider, MusicProvider):
                continue
            if (
                full_item.media_type == MediaType.TRACK
                and await provider.library_tracks_are_user_likes()
            ):
                self._write_library_like(provider, prov_mapping, full_item, favorite)
                continue
            if not self.library_favorites_edit_supported(provider, full_item.media_type):
                continue
            if favorite:
                await provider.set_favorite(prov_mapping.item_id, full_item.media_type, favorite)
            else:
                # clearing a favorite (or disliking) never blocks the caller
                self.mass.create_task(
                    provider.set_favorite(prov_mapping.item_id, full_item.media_type, favorite)
                )

    @api_command(
        "music/favorites/add_item", required_scope=Scope.LIBRARY_WRITE, allow_impersonation=True
    )
    async def add_item_to_favorites(
        self,
        item: str | MediaItemType | ItemMapping,
    ) -> None:
        """Add an item to the favorites."""
        await self.set_item_favorite(item, True)

    @api_command(
        "music/favorites/remove_item", required_scope=Scope.LIBRARY_WRITE, allow_impersonation=True
    )
    async def remove_item_from_favorites(
        self,
        media_type: MediaType,
        library_item_id: str | int,
    ) -> None:
        """Remove (library) item from the favorites."""
        ctrl = self.get_controller(media_type)
        if media_type == MediaType.PLAYLIST:
            # a personal playlist is only touched by someone who may see it
            await self.playlists.get(str(library_item_id), "library", allow_update_metadata=False)
        await self.set_item_favorite(await ctrl.get_library_item(library_item_id), None)

    async def acting_user_ids(self) -> list[str]:
        """
        Return the users a library action counts for.

        The session user when there is one, otherwise every user: an action Music Assistant
        can not attribute belongs to the whole home, the rule the play log follows too.
        """
        if session_user := get_current_user():
            return [session_user.user_id]
        return [user.user_id for user in await self.mass.webserver.auth.list_users()]

    @api_command("music/library/remove_item", required_scope=Scope.LIBRARY_WRITE)
    async def remove_item_from_library(
        self, media_type: MediaType, library_item_id: str | int, recursive: bool = True
    ) -> None:
        """
        Remove item from the library.

        Destructive! Will remove the item and all dependants.

        :param media_type: The media type of the item.
        :param library_item_id: Library id of the item.
        :param recursive: Also remove the items that depend on it, such as the tracks of an album.
        :raises InsufficientPermissions: The item, or an item removed along with it, is only
            in the library of music sources of other users, or it is a playlist the caller may
            not manage.
        """
        ctrl = self.get_controller(media_type)
        full_item = await ctrl.get_library_item(library_item_id)
        await self.check_library_removal_allowed(full_item, recursive)
        # remove from the music sources this user may write to, never from somebody else's
        for prov_mapping in self._write_target_mappings(full_item.provider_mappings):
            if not prov_mapping.in_library:
                continue
            provider = exact_provider(self.mass, prov_mapping.provider_instance)
            if not isinstance(provider, MusicProvider) or not self.library_edit_supported(
                provider, full_item.media_type
            ):
                continue
            if not self.library_sync_back_enabled(provider, full_item.media_type):
                continue
            prov_mapping.in_library = False
            self.mass.create_task(provider.library_remove(prov_mapping.item_id, media_type))
        # remove from library
        await ctrl.remove_item_from_library(library_item_id, recursive)

    async def check_library_removal_allowed(self, item: MediaItemType, recursive: bool) -> None:
        """
        Raise when the current user may not remove an item from the library.

        A caller that acts for the server itself, without a current user, may remove everything.

        :param item: The library item to remove.
        :param recursive: Whether the items that depend on it are removed as well.
        :raises InsufficientPermissions: Every music source that has the item, or an item removed
            along with it, in its library is one the user may not write to, or the item is a
            playlist the user may not manage.
        """
        # the controller is chosen by the media type of the item, so it takes this item
        ctrl = cast("MediaControllerBase[MediaItemType]", self.get_controller(item.media_type))
        ctrl.check_removal_allowed(item)
        if (user := get_current_user()) is None:
            return
        # a mapping on a plugin or on a source that no longer exists has nobody to ask
        music_sources = set(music_sources_access(self.mass))
        writable = {x for x in music_sources if may_write_to_source(self.mass, x, user)}

        def _only_others_hold(sources: set[str]) -> bool:
            holding = sources & music_sources
            return bool(holding) and not holding & writable

        if _only_others_hold({x.provider_instance for x in item.provider_mappings if x.in_library}):
            raise InsufficientPermissions(
                "This item is in the library of another user's music source",
                translation_key="library_item_of_other_user",
            )
        if not recursive:
            return
        for sources in await ctrl.get_sources_of_items_removed_with(item):
            await asyncio.sleep(0)  # yield to eventloop
            if _only_others_hold(sources):
                raise InsufficientPermissions(
                    "Removing this item would remove items in the library of another user's "
                    "music source",
                    translation_key="library_removal_affects_other_user",
                )

    @api_command("music/library/add_item", required_scope=Scope.LIBRARY_WRITE)
    async def add_item_to_library(
        self, item: str | MediaItemType | ItemMapping, overwrite_existing: bool = False
    ) -> MediaItemType:
        """Add item (uri or mediaitem) to the library."""
        if isinstance(item, ItemMapping):
            # handle browse results that are returned as ItemMappings
            # uri is always populated post-init, so it is never None here
            item = cast("str", item.uri)
        # ensure we have a full item
        if isinstance(item, str):
            # Inspect the URI's media_type first so a stale audio-source URI
            # whose plugin is unloaded gives the honest rejection error
            # instead of bubbling MediaNotFoundError from get_item_by_uri.
            # Mirrors the same guard in add_item_to_favorites.
            try:
                uri_media_type, _, _ = await parse_uri(item)
            except InvalidProviderURI, InvalidProviderID:
                uri_media_type = None
            if uri_media_type in NON_LIBRARY_MEDIA_TYPES:
                raise UnsupportedFeaturedException(
                    f"{uri_media_type.value} items can not be library items",
                    translation_key="item_type_not_library_item",
                    translation_owner=self.translation_owner,
                )
            full_item = await self.get_item_by_uri(item)
        elif item.media_type in NON_LIBRARY_MEDIA_TYPES:
            # refused below, so there is no need to ask its provider for it
            full_item = item
        # A manual URL track or radio of the builtin provider is used as provided,
        # to preserve custom modifications (name, images, etc.) that are not stored yet.
        # Anything else is fetched fresh to ensure data validity
        elif item.provider == "builtin" and item.media_type in (MediaType.TRACK, MediaType.RADIO):
            full_item = item
        else:
            full_item = await self.get_item(
                item.media_type,
                item.item_id,
                item.provider,
            )
        full_item = cast("MediaItemType", full_item)
        if isinstance(full_item, Playlist):
            # who a Music Assistant playlist serves is only set through its own commands
            full_item.access = None
        if full_item.media_type in NON_LIBRARY_MEDIA_TYPES:
            # AudioSources and SoundEffects are live provider content (existence
            # depends on a loaded provider) and have no stable library identity, and
            # a podcast episode is not stored either, so none can be persisted as library items.
            raise UnsupportedFeaturedException(
                f"{full_item.media_type.value} items can not be library items",
                translation_key="item_type_not_library_item",
                translation_owner=self.translation_owner,
            )
        # add to provider(s) library first
        write_targets = {
            mapping.provider_instance
            for mapping in self._write_target_mappings(full_item.provider_mappings)
        }
        for prov_mapping in full_item.provider_mappings:
            if prov_mapping.provider_instance not in write_targets:
                # somebody else's account: the mapping stays for matching and playback, but
                # the item is not in that account's library and nothing is written there
                continue
            # we optimistically set in library to True to prevent items
            # from disappearing when the provider doesn't support library edit
            # or 2-way sync is disabled.
            prov_mapping.in_library = True
            provider = exact_provider(self.mass, prov_mapping.provider_instance)
            if not isinstance(provider, MusicProvider) or not self.library_edit_supported(
                provider, full_item.media_type
            ):
                continue
            if not self.library_sync_back_enabled(provider, full_item.media_type):
                continue
            prov_item = deepcopy(full_item) if full_item.provider == "library" else full_item
            prov_item.provider = prov_mapping.provider_instance
            prov_item.item_id = prov_mapping.item_id
            self.mass.create_task(provider.library_add(prov_item))
        # add (or overwrite) to library
        ctrl = self.get_controller(full_item.media_type)
        # ctrl is chosen by media_type, so it matches full_item's runtime type
        library_item = await cast("MediaControllerBase[MediaItemType]", ctrl).add_item_to_library(
            full_item, overwrite_existing
        )
        # optionally import all album tracks into the library, mirroring the behavior
        # of the library sync (which only triggers on a (scheduled) full sync run)
        if full_item.media_type == MediaType.ALBUM:
            await self._import_album_tracks_if_enabled(cast("Album", library_item))
        # perform full metadata scan
        await self.mass.metadata.update_metadata(library_item, overwrite_existing)
        if isinstance(library_item, Artist):
            library_item = await self.artists.get_merged_library_item(library_item)
        await self._link_genres_if_unmapped(library_item)
        return library_item

    @api_command("music/refresh_item", required_scope=Scope.LIBRARY_WRITE, allow_impersonation=True)
    async def refresh_item(  # noqa: C901, PLR0912, PLR0915
        self,
        media_item: str | MediaItemType,
    ) -> MediaItemType | None:
        """Try to refresh a mediaitem by requesting it's full object or search for substitutes."""
        if isinstance(media_item, str):
            # media item uri given
            # a refresh URI always resolves to a media item, never a BrowseFolder
            media_item = cast("MediaItemType", await self.get_item_by_uri(media_item))

        media_type = media_item.media_type
        ctrl = self.get_controller(media_type)

        # genres are library-only items with no provider mappings, nothing to refresh
        if media_type == MediaType.GENRE:
            return media_item

        library_id = media_item.item_id if media_item.provider == "library" else None

        if media_type == MediaType.TRACK:
            # a wrong measured volume is not kept, the track is measured again
            await self.mass.streams.audio_analysis.delete_measured_loudness(
                media_item.provider_mappings
            )

        if isinstance(media_item, Artist) and library_id is not None:
            # done before a page is picked below, as a page of the wrong artist would bring
            # its name, images and biography back
            media_item = await self.mass.metadata.follow_musicbrainz_relink(media_item)
            library_id = media_item.item_id
        elif isinstance(media_item, Album) and library_id is not None:
            # done before a copy is picked below, as the clean copy may be the preferred one
            media_item = await self.mass.metadata.unlink_clean_edition(media_item)

        # cache in_library state before the provider fetch overwrites media_item
        in_library_cache: dict[tuple[str, str], bool] = {}
        for m in media_item.provider_mappings:
            if m.in_library is not None:
                in_library_cache[(m.provider_instance, m.item_id)] = m.in_library

        available_providers = get_global_cache_value("available_providers")
        if TYPE_CHECKING:
            available_providers = cast("set[str]", available_providers)

        # fetch the first (available) provider item
        for prov_mapping in sorted(
            media_item.provider_mappings, key=lambda x: x.priority, reverse=True
        ):
            if not (source := self._visible_provider_for(prov_mapping)):
                # unavailable, or not one of the caller's music sources
                continue
            with suppress(MediaNotFoundError):
                media_item = await ctrl.get_provider_item(
                    prov_mapping.item_id,
                    source.instance_id,
                    force_refresh=True,
                )
                break
        else:
            # try to find a substitute using search
            searchresult = await self.search(media_item.name, [media_item.media_type], 20)
            result: Sequence[MediaItemType | ItemMapping]
            if media_item.media_type == MediaType.ARTIST:
                result = searchresult.artists
            elif media_item.media_type == MediaType.ALBUM:
                result = searchresult.albums
            elif media_item.media_type == MediaType.TRACK:
                result = searchresult.tracks
            elif media_item.media_type == MediaType.PLAYLIST:
                result = searchresult.playlists
            elif media_item.media_type == MediaType.AUDIOBOOK:
                result = searchresult.audiobooks
            elif media_item.media_type == MediaType.PODCAST:
                result = searchresult.podcasts
            else:
                result = searchresult.radio
            for item in result:
                if item == media_item or item.provider == "library":
                    continue
                if item.available:
                    provider = item.provider
                    item_id = item.item_id
                    break
            else:
                # raise if we didn't find a substitute
                raise MediaNotFoundError(f"Could not find a substitute for {media_item.name}")
            # fetch full (provider) item
            media_item = await ctrl.get_provider_item(item_id, provider, force_refresh=True)
        # update library item if needed (including refresh of the metadata etc.)
        if library_id is None:
            # the item's listings (album tracks, ...) are assembled anew from here on
            await invalidate_listings(self.mass, media_item)
            if isinstance(media_item, Podcast):
                await self._refresh_podcast_episodes(media_item)
            return media_item
        # restore in_library state from before the refresh
        for prov_mapping in media_item.provider_mappings:
            key = (prov_mapping.provider_instance, prov_mapping.item_id)
            if prov_mapping.in_library is None and key in in_library_cache:
                prov_mapping.in_library = in_library_cache[key]
        if media_item.media_type in (MediaType.AUDIOBOOK, MediaType.PODCAST):
            # one source does not speak for the others, so the item stays linked to them
            stored = await ctrl.get_library_item(library_id)
            media_item = replace(
                media_item,
                provider_mappings=provider_mappings_for_update(
                    stored.provider_mappings, media_item.provider_mappings, overwrite=True
                ),
            )
            if media_item.media_type == MediaType.AUDIOBOOK:
                # the metadata refresh below asks all sources which series the book is in
                series = stored.metadata.collections or media_item.metadata.collections
                media_item.metadata = replace(media_item.metadata, collections=series)
        # ctrl is chosen by media_type, so it matches media_item's runtime type
        library_item = await cast(
            "MediaControllerBase[MediaItemType]", ctrl
        ).update_item_in_library(library_id, media_item, overwrite=True)
        if library_item.media_type == MediaType.ALBUM:
            # update (local) album tracks
            for album_track in await self.albums.tracks(
                library_item.item_id, library_item.provider, True, limit=None
            ):
                for prov_mapping in album_track.provider_mappings:
                    if not (prov := self._visible_provider_for(prov_mapping)):
                        continue
                    if not isinstance(prov, MusicProvider):
                        continue
                    if prov.is_streaming_provider:
                        continue
                    with suppress(MediaNotFoundError):
                        prov_track = await prov.get_track(prov_mapping.item_id)
                        await self.mass.music.tracks.update_item_in_library(
                            album_track.item_id, prov_track
                        )
        await cast("MediaControllerBase[MediaItemType]", ctrl).match_providers(library_item)
        await self.mass.metadata.update_metadata(library_item, force_refresh=True)
        if isinstance(library_item, Artist):
            library_item = await self.artists.get_merged_library_item(library_item)
        # the item's listings (album tracks, ...) are assembled anew from here on, after
        # every change the refresh made
        await invalidate_listings(self.mass, library_item)
        if isinstance(library_item, Podcast):
            await self._refresh_podcast_episodes(library_item)
        return library_item

    @api_command("music/mark_played", required_scope=Scope.LIBRARY_WRITE)
    async def mark_item_played(  # noqa: PLR0913
        self,
        media_item: MediaItemType | ItemMapping,
        fully_played: bool = True,
        seconds_played: int | None = None,
        is_playing: bool = False,
        userid: str | None = None,
        queue_id: str | None = None,
        user_initiated: bool = True,
        skip_artist_ids: list[str] | None = None,
        playback_speed: float | None = None,
        provider_instance_id: str | None = None,
        progress_timestamp: int | None = None,
    ) -> None:
        """
        Mark item as played in playlog.

        :param media_item: The media item to mark as played.
        :param fully_played: If True, mark the item as fully played.
        :param seconds_played: The number of seconds played.
        :param is_playing: If True, the item is currently playing.
        :param userid: The user ID to mark the item as played for (instead of the current user).
        :param queue_id: The queue ID where the item was played.
        :param user_initiated: If True, the playback was initiated by the user (e.g. enqueued).
            Sticky once set: a later report can promote a playlog row to user-initiated but
            never demote it, so a writer reporting playback it did not itself initiate
            (e.g. a provider sync) must pass False.
        :param skip_artist_ids: Library artist ids to skip when crediting an album's artists.
        :param playback_speed: The current playback speed to persist (audiobooks/podcasts).
            If None, any previously stored speed for the item is preserved.
        :param provider_instance_id: The provider instance reporting the play, whose user it is.
            A report equal to the stored progress keeps its timestamp.
        :param progress_timestamp: When the progress was made (epoch seconds), as the reporting
            provider recorded it. Defaults to now; a time in the future counts as now. A report
            older than the stored progress of a user leaves that user's progress alone.
        """
        timestamp = min(progress_timestamp or float("inf"), utc_timestamp())
        if self._is_one_off_item(media_item):
            return
        # the playlog is keyed by the identity the caller referenced, not the resolved one
        reference = media_item
        media_item = await self._resolve_playlog_item(media_item)
        # the playlog and the play history name the player a queue belongs to
        if queue_id is not None:
            queue_id = self.mass.player_queues.player_id_for(queue_id)

        params = self._progress_entry(
            reference,
            media_item,
            fully_played=fully_played,
            seconds_played=seconds_played,
            timestamp=timestamp,
            queue_id=queue_id,
            user_initiated=user_initiated,
        )
        # try to figure out the user that triggered the action
        user: User | None = None
        if userid:
            # userid overridden by parameter
            user = await self.mass.webserver.auth.get_user(userid)
        elif provider_instance_id:
            # an item merged from several accounts must not be guessed from its first mapping
            user = await self._get_user_for_provider(provider_instance_id)
        elif session_user := get_current_user():
            # this is the active session user that triggered the action
            user = session_user
        elif provider_user := await self._get_user_for_provider(media_item.provider_mappings):
            # based on configured provider filter we can try to find a user
            user = provider_user

        play_history_written = False
        user_ids = await self._get_playlog_user_ids(user) if not is_playing else []
        # update generic playlog table (when not playing)
        if not is_playing:
            # Leaving the speed out keeps whatever is already stored for this item/user
            # (a provider sync reporting progress has no speed to offer), and falls back to
            # the column default of 1.0 for a brand new row.
            if playback_speed is not None:
                params["playback_speed"] = playback_speed
            play_history_written = await self._store_progress(
                reference,
                params,
                user_ids,
                user,
                duration=getattr(media_item, "duration", None) or None,
                provider_report=bool(provider_instance_id),
                timestamp_reported=progress_timestamp is not None,
            )

        # Set seconds_played in accordance with fully_played, if the media_item has
        # a duration, before it is forwarded to music_providers
        if seconds_played is None:
            seconds_played = self._end_position(media_item) if fully_played else 0

        # forward to provider(s) to sync resume state (e.g. for audiobooks)
        await self._forward_play_report(
            media_item,
            user,
            fully_played=fully_played,
            position=seconds_played,
            is_playing=is_playing,
            provider_instance_id=provider_instance_id,
        )

        # also update playcount in library table (if fully played)
        if not fully_played or is_playing or not play_history_written:
            return
        try:
            ctrl = self.get_controller(media_item.media_type)
        except NotImplementedError:
            # skip non-library media types (e.g. AudioSource plugin sources)
            return
        db_item = await ctrl.get_library_item_by_prov_id(media_item.item_id, media_item.provider)
        if db_item:
            await self.database.execute(
                f"UPDATE {ctrl.db_table} SET play_count = play_count + 1, "
                f"last_played = {timestamp} WHERE item_id = {db_item.item_id}"
            )
            if isinstance(media_item, Track):
                self.logger.debug("Credited play for track '%s'", media_item.name)
        if isinstance(media_item, Track | Album):
            await self._credit_artist_plays(
                media_item.artists,
                timestamp=timestamp,
                user_ids=user_ids,
                queue_id=queue_id,
                skip_ids=set(skip_artist_ids or ()),
            )
        if isinstance(media_item, PodcastEpisode) and media_item.podcast:
            await self._credit_podcast_play(
                media_item.podcast,
                timestamp=timestamp,
                user_ids=user_ids,
                queue_id=queue_id,
            )
        await self.database.commit()

    @api_command(
        "music/mark_items_played", required_scope=Scope.LIBRARY_WRITE, allow_impersonation=True
    )
    async def mark_items_played(self, media_items: list[MediaItemType | ItemMapping]) -> None:
        """
        Mark several items as played to the end, without counting them as plays.

        :param media_items: The media items to mark as played.
        """
        await self._mark_items(media_items, fully_played=True)

    @api_command(
        "music/mark_items_unplayed", required_scope=Scope.LIBRARY_WRITE, allow_impersonation=True
    )
    async def mark_items_unplayed(self, media_items: list[MediaItemType | ItemMapping]) -> None:
        """
        Mark several items as unplayed, which also drops their progress.

        :param media_items: The media items to mark as unplayed.
        :raises InvalidDataError: When a music source does not take that many at once.
        """
        await self._mark_items(media_items, fully_played=False)

    async def resolve_library_artist_ids(self, artists: Iterable[Artist | ItemMapping]) -> set[str]:
        """Resolve the given artist references to their library item ids (when present)."""
        ids: set[str] = set()
        for artist in artists:
            db_artist = await self.artists.get_library_item_by_prov_id(
                artist.item_id, artist.provider
            )
            if db_artist is not None:
                ids.add(db_artist.item_id)
        return ids

    @api_command("music/mark_unplayed", required_scope=Scope.LIBRARY_WRITE)
    async def mark_item_unplayed(
        self,
        media_item: MediaItemType | ItemMapping,
        userid: str | None = None,
        provider_instance_id: str | None = None,
        progress_timestamp: int | None = None,
    ) -> None:
        """
        Mark item as unplayed in playlog.

        :param media_item: The media item to mark as unplayed.
        :param all_users: If True, mark the item as unplayed for all users.
        :param userid: The user ID to mark the item as unplayed for (instead of the current user).
        :param provider_instance_id: The provider instance reporting the change, whose user it is.
        :param progress_timestamp: When the progress was reset (epoch seconds), as the reporting
            provider recorded it. A user's progress stored after it is kept.
        """
        # the playlog is keyed by the identity the caller referenced, not the resolved one
        reference = media_item
        media_item = await self._resolve_playlog_item(media_item)
        params = {
            "item_id": reference.item_id,
            "provider": reference.provider,
            "media_type": media_item.media_type.value,
        }
        # try to figure out the user that triggered the action
        user: User | None = None
        if userid:
            # userid overridden by parameter
            user = await self.mass.webserver.auth.get_user(userid)
        elif provider_instance_id:
            # an item merged from several accounts must not be guessed from its first mapping
            user = await self._get_user_for_provider(provider_instance_id)
        elif session_user := get_current_user():
            # this is the active session user that triggered the action
            user = session_user
        elif provider_user := await self._get_user_for_provider(media_item.provider_mappings):
            # based on configured provider filter we can try to find a user
            user = provider_user

        if user:
            user_ids = [user.user_id]
        else:
            # NOTE: if no user was found, we will alter the playlog for all users
            user_ids = [user.user_id for user in await self.mass.webserver.auth.list_users()]
        reset_timestamp = min(progress_timestamp or float("inf"), utc_timestamp())
        playlog_reset = False
        for user_id in user_ids:
            params["userid"] = user_id
            if (
                await self._timestamp_to_store(
                    params,
                    reset_timestamp,
                    provider_report=False,
                    timestamp_reported=progress_timestamp is not None,
                )
                is None
            ):
                continue
            await self.database.delete(DB_TABLE_MEDIA_PROGRESS, params)
            playlog_reset = True
        if playlog_reset:
            self._signal_playlog_updated(
                reference,
                fully_played=False,
                seconds_played=0,
                userid=user.user_id if user else None,
            )

        # forward to provider(s) to sync resume state (e.g. for audiobooks), after a running
        # report of marked items, which could mark this one as played again
        await self._forward_play_report(
            media_item,
            user,
            fully_played=False,
            position=0,
            provider_instance_id=provider_instance_id,
            after_marked_items=True,
        )

    @api_command("music/track_by_name", required_scope=Scope.LIBRARY_READ)
    async def get_track_by_name(
        self,
        track_name: str,
        artist_name: str | None = None,
        album_name: str | None = None,
        track_version: str | None = None,
        library_only: bool = False,
    ) -> Track | None:
        """
        Get a track by its name, optionally with artist and album.

        :param track_name: The name of the track.
        :param artist_name: The name of (one of) the track's artists.
        :param album_name: The name of the track's album.
        :param track_version: The version of the track, taken from its name when omitted.
        :param library_only: Look in the library only, without asking any music provider.
        """
        if track_version is None:
            track_name, version = parse_title_and_version(track_name)
        else:
            version = track_version
        search_query = f"{artist_name} - {track_name}" if artist_name else track_name
        search_result = await self.mass.music.search(
            search_query=search_query,
            media_types=[MediaType.TRACK],
            providers=["library"] if library_only else None,
            # a track by an artist with a name that only comes close is another track
            tolerant=False,
        )
        for allow_item_mapping in (False, True):
            for search_track in search_result.tracks:
                if not allow_item_mapping and not isinstance(search_track, Track):
                    continue
                if not compare_strings(track_name, search_track.name):
                    continue
                if not compare_version(version, search_track.version):
                    continue
                # check optional artist(s)
                if (
                    artist_name
                    and isinstance(search_track, Track)
                    and not (
                        any(
                            compare_strings(artist_name, artist.name, False)
                            for artist in search_track.artists
                        )
                        # a station credits several artists as one name
                        or compare_artist_credit(artist_name, search_track.artists)
                    )
                ):
                    # no artist match found: abort
                    continue
                # check optional album
                if album_name and isinstance(search_track, Track):
                    track_album = search_track.album
                    # a track without album info can never match a requested album
                    if track_album is None or not compare_strings(
                        album_name, track_album.name, False
                    ):
                        # no album match found: abort
                        continue
                # if we reach this, we found a match
                if not isinstance(search_track, Track):
                    # ensure we return an actual Track object
                    return await self.mass.music.tracks.get(
                        item_id=search_track.item_id,
                        provider_instance_id_or_domain=search_track.provider,
                    )
                return search_track

        # try to handle case where something is appended to the title
        for splitter in ("•", "-", "|", "(", "["):
            if splitter in track_name:
                return await self.get_track_by_name(
                    track_name=track_name.split(splitter)[0].strip(),
                    artist_name=artist_name,
                    album_name=None,
                    track_version=track_version,
                    library_only=library_only,
                )
        # try to handle case where multiple artists are given as single string
        if artist_name and (artists := split_artists(artist_name, True)) and len(artists) > 1:
            for single_artist in artists:
                return await self.get_track_by_name(
                    track_name=track_name,
                    artist_name=single_artist.split(splitter)[0].strip(),
                    album_name=None,
                    track_version=track_version,
                    library_only=library_only,
                )
        # allow non-exact album match as fallback
        if album_name:
            return await self.get_track_by_name(
                track_name=track_name,
                artist_name=artist_name,
                album_name=None,
                track_version=track_version,
                library_only=library_only,
            )
        # no match found
        return None

    async def get_resume_position(
        self,
        media_item: Audiobook | PodcastEpisode,
        userid: str | None = None,
        pinned: tuple[str, str] | None = None,
    ) -> tuple[bool, int]:
        """
        Get progress (resume point) details for the given audiobook or episode.

        This is a separate call to ensure the resume position is always up-to-date
        and because many providers have this info present on a dedicated endpoint.

        Will be called right before playback starts to ensure the resume position is correct.

        Returns a boolean with the fully_played status
        and an integer with the resume position in ms.

        :param media_item: The audiobook or episode to get the resume point of.
        :param userid: The user to get the resume point for, by default the session user.
        :param pinned: The (provider instance, item id) of the copy the item plays from, whose
            resume point is asked for first.
        """
        user: User | None = None
        if userid:
            # userid overridden by parameter
            user = await self.mass.webserver.auth.get_user(userid)
        elif session_user := get_current_user():
            # this is the active session user that triggered the action
            user = session_user
        elif provider_user := await self._get_user_for_provider(media_item.provider_mappings):
            # based on configured provider filter we can try to find a user
            user = provider_user

        provider_instances = {x.provider_instance for x in media_item.provider_mappings}
        allowed = visible_music_sources(self.mass, user) if user else None
        if allowed is not None:
            # only if the user is restricted to a subset of the music sources,
            # otherwise we allow all providers
            preferred_provider_instances = provider_instances.intersection(allowed)
        else:
            preferred_provider_instances = provider_instances

        library_copies = {
            (x.provider_domain, x.item_id)
            for x in media_item.provider_mappings
            if media_item.media_type == MediaType.AUDIOBOOK
            and x.provider_instance in preferred_provider_instances
            and x.in_library
            and x.available
            and exact_provider(self.mass, x.provider_instance) is not None
        }
        preferred_providers = sorted(
            (
                x
                for x in media_item.provider_mappings
                if x.provider_instance in preferred_provider_instances
            ),
            # Keep the pinned source first. Prefer a library account over a discovered
            # copy of the same edition, without changing the order of unrelated editions.
            key=lambda x: (
                (x.provider_instance, x.item_id) != pinned,
                not (x.in_library and x.available)
                and (x.provider_domain, x.item_id) in library_copies,
                x.provider_instance,
                x.item_id,
            ),
        )

        # Try to get position from providers
        provider_point: ResumePoint | None = None
        for prov_mapping in preferred_providers:
            provider = exact_provider(self.mass, prov_mapping.provider_instance)
            if not isinstance(provider, MusicProvider):
                continue
            with suppress(NotImplementedError):
                provider_point = ResumePoint(
                    *await provider.get_resume_position(prov_mapping.item_id, media_item.media_type)
                )
                break  # Use first provider that returns data

        # Get MA's internal position from playlog
        params = {
            "media_type": media_item.media_type.value,
            "item_id": media_item.item_id,
            "provider": media_item.provider,
        }
        if userid:
            params["userid"] = userid
        elif user:
            params["userid"] = user.user_id
        db_entry = await self.database.get_row(DB_TABLE_MEDIA_PROGRESS, params)
        playlog_point = ResumePoint.from_playlog_row(db_entry) if db_entry else None

        if point := select_resume_point(provider_point, playlog_point):
            return point.fully_played, point.position_ms
        return False, 0

    async def get_playback_speed(
        self, media_item: Audiobook | PodcastEpisode, userid: str | None = None
    ) -> float:
        """
        Get the stored playback speed for the given audiobook or podcast episode.

        Returns 1.0 (normal speed) when no custom speed was stored for the item,
        or when no user can be determined to scope the lookup.

        :param media_item: The audiobook or podcast episode to look up.
        :param userid: The user ID to look up the speed for (instead of the current user).
        """
        if not userid:
            if session_user := get_current_user():
                userid = session_user.user_id
            elif provider_user := await self._get_user_for_provider(media_item.provider_mappings):
                userid = provider_user.user_id
            else:
                # the speed is stored per user; without one we can't scope the lookup
                return 1.0
        db_entry = await self.database.get_row(
            DB_TABLE_MEDIA_PROGRESS,
            {
                "item_id": media_item.item_id,
                "provider": media_item.provider,
                "media_type": media_item.media_type.value,
                "userid": userid,
            },
        )
        if db_entry and (stored_speed := db_entry["playback_speed"]) is not None:
            return float(stored_speed)
        return 1.0

    def get_controller(
        self, media_type: MediaType
    ) -> (
        ArtistsController
        | AlbumsController
        | TracksController
        | RadioController
        | PlaylistController
        | AudiobooksController
        | PodcastsController
        | GenreController
    ):
        """Return controller for MediaType."""
        if media_type == MediaType.ARTIST:
            return self.artists
        if media_type == MediaType.ALBUM:
            return self.albums
        if media_type == MediaType.TRACK:
            return self.tracks
        if media_type == MediaType.RADIO:
            return self.radio
        if media_type == MediaType.PLAYLIST:
            return self.playlists
        if media_type == MediaType.AUDIOBOOK:
            return self.audiobooks
        if media_type == MediaType.PODCAST:
            return self.podcasts
        if media_type == MediaType.PODCAST_EPISODE:
            return self.podcasts
        if media_type == MediaType.GENRE:
            return self.genres
        raise NotImplementedError(
            f"No media controller available for media type: {media_type.value}"
        )

    def get_controller_for_collection(
        self, item_id: str
    ) -> (
        ArtistsController
        | AlbumsController
        | TracksController
        | RadioController
        | PlaylistController
        | AudiobooksController
        | PodcastsController
        | GenreController
    ):
        """Return controller for MediaType."""
        media_type = get_collection_item_media_type_from_item_id(item_id)
        controller = self.get_controller(media_type)
        if not isinstance(controller, AudiobooksController):
            # currently only supported for audiobooks
            raise NotImplementedError(
                f"No media controller available for media type: {media_type.value}"
            )
        return controller

    def get_provider_instances(
        self, domain: str, return_unavailable: bool = False
    ) -> list[MusicProvider]:
        """
        Return all provider instances for a given domain.

        Note that this skips user filters so may only be called from internal code.
        """
        return cast(
            "list[MusicProvider]",
            self.mass.get_provider_instances(domain, return_unavailable, ProviderType.MUSIC),
        )

    def get_unique_providers(self) -> list[str]:
        """
        Return all unique MusicProvider (instance or domain) ids.

        This will return a set of provider instance ids but will only return
        a single instance_id per streaming provider domain.

        Only includes the music sources the current user may see.
        """
        processed_domains: set[str] = set()
        result: list[str] = []
        for provider in self.providers:
            if provider.is_streaming_provider and provider.domain in processed_domains:
                continue
            result.append(provider.instance_id)
            processed_domains.add(provider.domain)
        return result

    def get_active_provider_instances(self) -> list[str]:
        """
        Return the instance ids of all currently loaded, available MusicProviders.

        Unlike `get_unique_providers`, this keeps every instance of a streaming
        provider's domain instead of collapsing to one per domain, so a caller
        validating a specific requested provider instance id isn't shadowed by
        another instance of the same domain. Only includes the music sources the
        current user may see (via the `providers` property) and excludes providers
        that are loaded but not currently available.
        """
        return [provider.instance_id for provider in self.providers if provider.available]

    async def cleanup_provider(self, provider_instance: str) -> None:
        """Cleanup provider records from the database."""
        deleted_providers = self.mass.config.get_raw_core_config_value(
            self.domain, CONF_DELETED_PROVIDERS, []
        )
        # we add the provider to this hidden config setting just to make sure that
        # we can survive this over a restart to make sure that entries are cleaned up
        if provider_instance not in deleted_providers:
            deleted_providers.append(provider_instance)
            self.mass.config.set_raw_core_config_value(
                self.domain, CONF_DELETED_PROVIDERS, deleted_providers
            )
            self.mass.config.save(True)

        if not self.mass.streams.audio_analysis.database_ready:
            self.logger.warning(
                "Deferring removal of provider %s until the audio analysis database is ready; "
                "cleanup will retry on restart",
                provider_instance,
            )
            return

        # always clear cache when a provider is removed
        await self.mass.cache.clear()

        # cleanup media items from db matched to deleted provider
        self.logger.info(
            "Removing provider %s from library, this can take a a while...",
            provider_instance,
        )
        errors = 0
        # suppress the per-item MEDIA_ITEM_UPDATED events during this bulk removal so we
        # don't flood subscribers; they refresh once via the PROVIDERS_UPDATED event
        token = SUPPRESS_MEDIA_ITEM_UPDATES.set(True)
        try:
            for ctrl in (
                # order is important here to recursively cleanup bottom up
                self.mass.music.radio,
                self.mass.music.playlists,
                self.mass.music.tracks,
                self.mass.music.albums,
                self.mass.music.artists,
                self.mass.music.podcasts,
                self.mass.music.audiobooks,
                # run main controllers twice to rule out relations
                self.mass.music.tracks,
                self.mass.music.albums,
                self.mass.music.artists,
            ):
                query = (
                    f"SELECT item_id FROM {DB_TABLE_PROVIDER_MAPPINGS} "
                    "WHERE media_type = :media_type "
                    "AND provider_instance = :provider_instance"
                )
                params = {
                    "media_type": ctrl.media_type.value,
                    "provider_instance": provider_instance,
                }
                for db_row in await self.database.get_rows_from_query(query, params, limit=100000):
                    try:
                        await ctrl.remove_provider_mappings(db_row["item_id"], provider_instance)
                    except Exception as err:
                        # we dont want the whole removal process to stall on one item
                        # so in case of an unexpected error, we log and move on.
                        self.logger.warning(
                            "Error while removing %s: %s",
                            db_row["item_id"],
                            str(err),
                            exc_info=err if self.logger.isEnabledFor(logging.DEBUG) else None,
                        )
                        errors += 1
        finally:
            SUPPRESS_MEDIA_ITEM_UPDATES.reset(token)

        # remove all orphaned items (not in provider mappings table anymore)
        query = (
            f"SELECT item_id FROM {DB_TABLE_PROVIDER_MAPPINGS} "
            f"WHERE provider_instance = '{provider_instance}'"
        )
        if remaining_items_count := await self.database.get_count_from_query(query):
            errors += remaining_items_count

        # cleanup playlog table
        await self.mass.music.database.delete(
            DB_TABLE_MEDIA_PROGRESS,
            {
                "provider": provider_instance,
            },
        )

        if errors == 0:
            # cleanup successful, remove from the deleted_providers setting
            self.logger.info("Provider %s removed from library", provider_instance)
            deleted_providers.remove(provider_instance)
            self.mass.config.set_raw_core_config_value(
                self.domain, CONF_DELETED_PROVIDERS, deleted_providers
            )
        else:
            self.logger.warning(
                "Provider %s was not not fully removed from library", provider_instance
            )

    async def cleanup_provider_images(self, provider_instance: str) -> None:
        """
        Remove the images of a removed metadata provider from all library items.

        :param provider_instance: The instance ID of the removed provider.
        """
        # no per-item MEDIA_ITEM_UPDATED events for this bulk removal, to not flood subscribers
        token = SUPPRESS_MEDIA_ITEM_UPDATES.set(True)
        try:
            for ctrl in (
                self.artists,
                self.albums,
                self.tracks,
                self.playlists,
                self.radio,
                self.audiobooks,
                self.podcasts,
                self.genres,
            ):
                await ctrl.remove_all_provider_images(provider_instance)
        finally:
            SUPPRESS_MEDIA_ITEM_UPDATES.reset(token)

    async def cleanup_provider_shortcuts(self, provider_instance: str) -> None:
        """
        Clean up sidebar shortcuts after a music provider is removed.

        :param provider_instance: The instance ID of the removed provider.
        """

        async def _rewrite(uri: str) -> str | None:
            try:
                media_type, provider, item_id = await parse_uri(uri)
            except InvalidProviderURI, InvalidProviderID, KeyError, ValueError:
                return uri
            if provider != provider_instance:
                return uri
            return await self._shortcut_library_uri(media_type, item_id, provider)

        await self.mass.webserver.auth.cleanup_user_shortcuts(_rewrite)

    async def cleanup_stale_provider_shortcuts(self) -> None:
        """Repair sidebar shortcuts left pointing at a provider instance that no longer exists."""
        provider_configs: dict[str, Any] = self.mass.config.get(CONF_PROVIDERS, {})
        # an empty config section means nothing is configured yet, which must not be
        # mistaken for every provider having been removed
        if not provider_configs:
            return
        # a shortcut URI names either the instance id or the bare domain, and a single-instance
        # provider is keyed on its domain, so both forms have to count as known
        known_providers = set(provider_configs)
        known_providers.update(
            domain
            for config in provider_configs.values()
            if isinstance(config, dict) and (domain := config.get("domain"))
        )

        async def _rewrite(uri: str) -> str | None:
            try:
                media_type, provider, item_id = await parse_uri(uri)
            except InvalidProviderURI, InvalidProviderID, KeyError, ValueError:
                return uri
            if provider == "library" or provider in known_providers:
                return uri
            return await self._shortcut_library_uri(media_type, item_id, provider)

        try:
            await self.mass.webserver.auth.cleanup_user_shortcuts(_rewrite)
        except Exception as err:
            # broad on purpose: this runs on the boot path, and nothing validates what is
            # stored in a user's shortcuts, so an escape here would keep the server from
            # starting at all. A skipped repair only costs the popup it was fixing.
            self.logger.warning(
                "Unable to repair sidebar shortcuts - %s: %s", type(err).__name__, err, exc_info=err
            )

    async def cleanup_library_shortcuts(self) -> None:
        """Remove sidebar shortcuts whose library item no longer exists."""

        async def _rewrite(uri: str) -> str | None:
            try:
                media_type, provider, item_id = await parse_uri(uri)
            except InvalidProviderURI, InvalidProviderID, KeyError, ValueError:
                return uri
            if provider != "library":
                return uri
            try:
                ctrl = self.get_controller(media_type)
            except NotImplementedError:
                return uri
            try:
                await ctrl.get_library_item(item_id)
            except MediaNotFoundError, ValueError:
                return None
            return uri

        await self.mass.webserver.auth.cleanup_user_shortcuts(_rewrite)

    async def schedule_provider_sync(self, provider_instance_id: str) -> None:
        """Schedule Library sync for given provider."""
        if not (
            provider := self.mass.get_provider(provider_instance_id, provider_type=MusicProvider)
        ):
            return
        await self.unschedule_provider_sync(provider.instance_id, clear_persisted_state=False)
        # TODO: remove after 2.13 release
        self._migrate_library_sync_schedule(provider)
        for media_type in MediaType:
            if not self.library_supported(provider, media_type):
                continue
            await self._schedule_provider_mediatype_sync(provider, media_type, True)

    async def unschedule_provider_sync(
        self, provider_instance_id: str, clear_persisted_state: bool = True
    ) -> None:
        """
        Unschedule Library sync for given provider and wait for a running sync to stop.

        Callers tear down provider state right after this (unloading the provider, or
        rescheduling its syncs), so all media types are cancelled first and then awaited
        together, keeping the bounded wait to one timeout instead of one per media type.

        :param provider_instance_id: The provider instance id to unschedule.
        :param clear_persisted_state: Whether to remove persisted schedule state from config.
        """
        await asyncio.gather(
            *(
                self.mass.tasks.unregister_scheduled_task_and_wait(
                    self._get_sync_task_id(provider_instance_id, media_type),
                    clear_persisted_state=clear_persisted_state,
                )
                for media_type in MediaType
            )
        )

    def get_provider_sync_schedule(
        self, provider_instance_id: str, media_type: MediaType
    ) -> TaskSchedule | None:
        """Return the effective schedule for a provider sync task, if any."""
        task_id = self._get_sync_task_id(provider_instance_id, media_type)
        with suppress(InvalidDataError):
            task = self.mass.tasks.get_task(task_id)
            return task.schedule
        if not (
            provider := self.mass.get_provider(provider_instance_id, provider_type=MusicProvider)
        ):
            return None
        if not self.library_supported(provider, media_type):
            return None
        return provider.get_default_library_sync_schedule(media_type)

    def match_provider_instances(
        self,
        item: MediaItemType,
    ) -> bool:
        """Match all provider instances for the given item."""
        # only mappings of loaded music providers are copied
        sources = [
            mapping
            for mapping in item.provider_mappings
            if isinstance(self.mass.get_provider(mapping.provider_instance), MusicProvider)
        ]
        copies = sibling_instance_mappings(self.mass, sources, item.provider_mappings)
        item.provider_mappings.update(copies)
        return bool(copies)

    @api_command("music/add_provider_mapping", required_scope=Scope.LIBRARY_MANAGE)
    async def add_provider_mapping(
        self, media_type: MediaType, db_id: str, mapping: ProviderMapping
    ) -> None:
        """Add provider mapping to the given library item."""
        ctrl = self.get_controller(media_type)
        # only a mapping the provider itself returns as this media type is accepted
        await ctrl.get_provider_item(
            mapping.item_id,
            mapping.provider_instance,
            allow_fallback=False,
            strict_provider_instance=True,
        )
        provider = self.mass.get_provider(mapping.provider_instance)
        if provider is None or provider.domain != mapping.provider_domain:
            msg = f"Provider domain {mapping.provider_domain} does not match {mapping.provider_instance}"
            raise InvalidDataError(msg)
        await ctrl.add_provider_mappings(db_id, [mapping])

    @api_command("music/remove_provider_mapping", required_scope=Scope.LIBRARY_MANAGE)
    async def remove_provider_mapping(
        self, media_type: MediaType, db_id: str, mapping: ProviderMapping
    ) -> None:
        """
        Remove a provider mapping from a library item, and the item along with its last mapping.

        :param media_type: The media type of the item.
        :param db_id: Library id of the item.
        :param mapping: The provider mapping to remove.
        :raises InsufficientPermissions: It is the last mapping, and the caller may not remove
            the item from the library.
        """
        ctrl = self.get_controller(media_type)
        try:
            library_item = await ctrl.get_library_item(db_id)
        except MediaNotFoundError:
            return  # already removed
        if all(
            x.provider_instance == mapping.provider_instance and x.item_id == mapping.item_id
            for x in library_item.provider_mappings
        ):
            await self.check_library_removal_allowed(library_item, recursive=True)
        await ctrl.remove_provider_mapping(db_id, mapping.provider_instance, mapping.item_id)

    @api_command("music/match_providers", required_scope=Scope.LIBRARY_MANAGE)
    async def match_providers(self, media_type: MediaType, db_id: str) -> None:
        """Search for mappings on all providers for the given library item."""
        ctrl = self.get_controller(media_type)
        db_item = await ctrl.get_library_item(db_id)
        # ctrl is chosen by media_type, so it matches db_item's runtime type
        await cast("MediaControllerBase[MediaItemType]", ctrl).match_providers(db_item)

    async def update_provider_mapping(
        self,
        media_type: MediaType,
        db_id: str | int,
        provider_instance_id: str,
        provider_item_id: str,
        *,
        available: bool | Any = UNSET,
        in_library: bool | Any = UNSET,
        is_unique: bool | Any | None = UNSET,
        url: str | Any | None = UNSET,
        details: str | Any | None = UNSET,
        audio_format: AudioFormat | Any = UNSET,
    ) -> None:
        """Update an existing provider mapping for a library item."""
        ctrl = self.get_controller(media_type)
        await ctrl.update_provider_mapping(
            item_id=db_id,
            provider_instance_id=provider_instance_id,
            provider_item_id=provider_item_id,
            available=available,
            in_library=in_library,
            is_unique=is_unique,
            url=url,
            details=details,
            audio_format=audio_format,
        )

    async def mark_provider_mapping_unavailable(
        self, media_item: MediaItemType, mapping: ProviderMapping
    ) -> None:
        """
        Mark a library item's provider mapping unavailable after its provider did not find it.

        It is marked available again once the provider lists the item or the mapping is found again.
        Items that are not library items are left untouched.

        :param media_item: The library item that holds the mapping.
        :param mapping: The provider mapping whose item the provider did not find.
        """
        await self._set_provider_mapping_available(media_item, mapping, False)

    async def mark_provider_mapping_available(
        self, media_item: MediaItemType, mapping: ProviderMapping
    ) -> None:
        """
        Mark a library item's provider mapping available again after its provider found it.

        Items that are not library items are left untouched.

        :param media_item: The library item that holds the mapping.
        :param mapping: The provider mapping whose item the provider found again.
        """
        await self._set_provider_mapping_available(media_item, mapping, True)

    def queue_provider_mapping_correction_task(self) -> BackgroundTask:
        """Queue the provider mapping correction as a managed background task."""
        self._register_provider_mapping_correction_task()
        return self.mass.tasks.run_task(PROVIDER_MAPPING_CORRECTION_TASK_ID)

    async def correct_multi_instance_provider_mappings(self) -> None:
        """Correct provider mappings for multi-instance providers."""
        self.logger.debug("Correcting provider mappings for multi-instance providers...")
        multi_instance_providers: set[str] = set()
        for provider in self.providers:
            if len(self.get_provider_instances(provider.domain)) > 1:
                multi_instance_providers.add(provider.instance_id)
        if not multi_instance_providers:
            return  # no multi-instance providers found, nothing to do

        for ctrl in (
            self.albums,
            self.artists,
            self.tracks,
            self.playlists,
            self.radio,
            self.audiobooks,
            self.podcasts,
        ):
            async for db_item in ctrl.iter_library_items(
                provider=list(multi_instance_providers), library_items_only=False
            ):
                if self.match_provider_instances(db_item):
                    # ctrl is the per-type controller, so it matches db_item's runtime type
                    await cast("MediaControllerBase[MediaItemType]", ctrl).update_item_in_library(
                        db_item.item_id, db_item
                    )
                # prevent overwhelming the event loop
                await asyncio.sleep(0.2)
        self.logger.debug("Provider mappings correction done")

    def library_supported(self, provider: Provider, media_type: MediaType) -> bool:
        """Return whether the provider declares LIBRARY support for the given media type."""
        if provider.type != ProviderType.MUSIC:
            return False
        if (feature := LIBRARY_FEATURE_BY_MEDIA_TYPE.get(media_type)) is None:
            return False
        return provider.supports_feature(feature)

    def library_edit_supported(self, provider: Provider, media_type: MediaType) -> bool:
        """Return whether the provider supports library add/remove for the given media type."""
        if provider.type != ProviderType.MUSIC:
            return False
        if media_type == MediaType.ARTIST:
            return provider.supports_feature(ProviderFeature.LIBRARY_ARTISTS_EDIT)
        if media_type == MediaType.ALBUM:
            return provider.supports_feature(ProviderFeature.LIBRARY_ALBUMS_EDIT)
        if media_type == MediaType.TRACK:
            return provider.supports_feature(ProviderFeature.LIBRARY_TRACKS_EDIT)
        if media_type == MediaType.PLAYLIST:
            return provider.supports_feature(ProviderFeature.LIBRARY_PLAYLISTS_EDIT)
        if media_type == MediaType.RADIO:
            return provider.supports_feature(ProviderFeature.LIBRARY_RADIOS_EDIT)
        if media_type == MediaType.AUDIOBOOK:
            return provider.supports_feature(ProviderFeature.LIBRARY_AUDIOBOOKS_EDIT)
        if media_type == MediaType.PODCAST:
            return provider.supports_feature(ProviderFeature.LIBRARY_PODCASTS_EDIT)
        return False

    def library_favorites_edit_supported(self, provider: Provider, media_type: MediaType) -> bool:
        """Return whether the provider supports favorites add/remove for the given media type."""
        if provider.type != ProviderType.MUSIC:
            return False
        if media_type == MediaType.ARTIST:
            return provider.supports_feature(ProviderFeature.FAVORITE_ARTISTS_EDIT)
        if media_type == MediaType.ALBUM:
            return provider.supports_feature(ProviderFeature.FAVORITE_ALBUMS_EDIT)
        if media_type == MediaType.TRACK:
            return provider.supports_feature(ProviderFeature.FAVORITE_TRACKS_EDIT)
        if media_type == MediaType.PLAYLIST:
            return provider.supports_feature(ProviderFeature.FAVORITE_PLAYLISTS_EDIT)
        if media_type == MediaType.RADIO:
            return provider.supports_feature(ProviderFeature.FAVORITE_RADIOS_EDIT)
        if media_type == MediaType.AUDIOBOOK:
            return provider.supports_feature(ProviderFeature.FAVORITE_AUDIOBOOKS_EDIT)
        if media_type == MediaType.PODCAST:
            return provider.supports_feature(ProviderFeature.FAVORITE_PODCASTS_EDIT)
        return False

    def library_sync_back_enabled(self, provider: Provider, media_type: MediaType) -> bool:
        """Return whether library sync back is enabled for the provider+media_type."""
        conf_value = provider.config.get_value(
            CONF_ENTRY_LIBRARY_SYNC_BACK.key, CONF_ENTRY_LIBRARY_SYNC_BACK.default_value
        )
        return bool(conf_value)

    @api_command("music/item_by_name", required_scope=Scope.LIBRARY_READ, allow_impersonation=True)
    async def get_item_by_name(
        self,
        name: str,
        artist: str | None = None,
        album: str | None = None,
        media_type: MediaType | None = None,
    ) -> MediaItemType | ItemMapping | None:
        """Try to find a media item (such as a playlist) by name."""
        return await self._get_item_by_name(name, artist, album, media_type)

    @api_command(
        "music/verify_item_uri", required_scope=Scope.LIBRARY_READ, allow_impersonation=True
    )
    async def verify_item_uri(self, uri: str) -> bool:
        """
        Verify whether a uri points to a valid, accessible item.

        :param uri: The uri to verify.
        """
        return await self._handle_verify_item_uri(uri)

    def is_item_playable_for_user(
        self, item: MediaItemType | BrowseFolder, user: User | None
    ) -> bool:
        """
        Return whether the item is reachable through a music source this user may use.

        :param item: The already-resolved item to check.
        :param user: The user the playback is for; None for anonymous playback.
        """
        if isinstance(item, Playlist) and item.access and not access_allows(item.access, user):
            return False
        return self._item_reachable_via(
            item,
            visible_playback_sources(self.mass, user),
            visible_music_sources(self.mass, user),
        )

    def check_item_playable_for_user(
        self, item: MediaItemType | BrowseFolder, user: User | None
    ) -> None:
        """
        Raise when the item is not reachable through any music source this user may use.

        :param item: The already-resolved item about to be enqueued.
        :param user: The user the playback is for; None for anonymous playback.
        :raises MediaNotFoundError: The item has no mapping on a source this user may use.
        """
        if self.is_item_playable_for_user(item, user):
            return
        msg = f"{item.name} is not available on any music source of this user"
        raise MediaNotFoundError(msg, translation_key="media_not_available_for_user")

    async def _library_folder_page(
        self,
        provider: MusicProvider,
        media_type: MediaType,
        back_items: list[BrowseFolder],
        *,
        search: str | None,
        sort_field: SortField,
        sort_direction: SortDirection | None,
        limit: int,
        offset: int,
        random_seed: int | None = None,
    ) -> list[MediaItemType | BrowseFolder] | None:
        """
        Return a page of one of a provider's standard library folders, read from the library.

        :param provider: The provider the folder belongs to.
        :param media_type: The media type the folder lists.
        :param back_items: The entries leading back up a level, which come first.
        :param search: Only list the items whose name contains this text.
        :param sort_field: Sort field; the folder's own order (ORIGINAL) is the library's.
        :param sort_direction: Sort direction.
        :param limit: Maximum number of entries to return; 0 returns them all.
        :param offset: Number of entries to skip.
        :param random_seed: Keep random ordering stable across pages with the same seed.
        :returns: None while the library holds none of the provider's items of this type,
            so the provider lists the folder itself.
        """
        controller = self.get_controller(media_type)
        # the entries back up a level count as the first ones of the listing
        page: list[MediaItemType | BrowseFolder] = list(back_items[offset:])
        if limit and len(page) >= limit:
            return page[:limit]
        typed_sort = sort_field != SortField.ORIGINAL
        items = await controller.library_items(
            search=search,
            limit=limit - len(page) if limit else 0,
            offset=max(offset - len(back_items), 0),
            provider=provider.instance_id,
            sort_field=sort_field if typed_sort else None,
            sort_direction=sort_direction if typed_sort else None,
            summary=False,
            random_seed=random_seed,
        )
        if not items and not await controller.library_items(
            provider=provider.instance_id, limit=1, random_seed=random_seed
        ):
            return None
        page.extend(items)
        return page

    def _browse_provider_roots(self) -> list[MediaItemType | BrowseFolder]:
        """List visible provider entries and one folder per opted-in domain."""
        providers = self.mass.get_providers_supporting_feature(ProviderFeature.BROWSE)
        items: list[MediaItemType | BrowseFolder] = []
        grouped_domains: set[str] = set()
        for prov in self._apply_user_provider_filter(providers):
            if (translation_key := prov.browse_group_translation_key) is None:
                items.append(prov.get_browse_root_item())
            elif prov.domain not in grouped_domains:
                grouped_domains.add(prov.domain)
                group_path = f"{PROVIDER_GROUP_BROWSE_PREFIX}{prov.domain}://"
                name = self.mass.translations.get_translation(
                    f"media.folder.{translation_key}.name", owner=prov.domain
                )
                items.append(
                    BrowseFolder(
                        item_id="root",
                        provider=prov.domain,
                        path=group_path,
                        uri=group_path,
                        name=name or prov.manifest.name,
                        translation_key=translation_key,
                    )
                )
        return items

    async def _get_live_audio_sources(self, player_id: str | None) -> list[AudioSource]:
        """
        Return the live sources the calling user can start, scoped to a player when given.

        :param player_id: The player to start them on, None for all players.
        """
        sources: list[AudioSource] = []
        for provider in self.mass.players.get_audio_source_providers():
            sources += [
                source
                for source in await self._get_provider_audio_sources(provider, player_id)
                if source.can_initiate
            ]
        return sources

    async def _get_provider_audio_sources(
        self, provider: AudioSourceMixin, player_id: str | None
    ) -> list[AudioSource]:
        """
        Return a provider's AudioSources the calling user may use, scoped to a player when given.

        Player-bound providers yield only the sources bound to the given player, or all
        of them without a player scope. Player-unbound providers yield all sources.
        """
        # probing with the (possibly empty) scope tells bound and unbound apart:
        # a player-bound provider returns a list for any player id, unbound returns None
        sources = provider.get_player_audio_sources(player_id or "")
        if sources is None or player_id is None:
            sources = await provider.get_audio_sources()
        return self._without_inaccessible_audio_sources(sources)

    def _without_inaccessible_audio_sources[T: (AudioSource, PlayerSource)](
        self, sources: list[T]
    ) -> list[T]:
        """
        Return the sources without those of a player the calling user may not use.

        :param sources: Live audio sources, or inputs a player offers from other players.
        """
        return [
            source
            for source in sources
            if source.owner_player_id is None or self.mass.players.may_use_audio_source(source)
        ]

    def _client_audio_source(self, source: AudioSource) -> AudioSource:
        """
        Return a live audio source as a client gets it.

        It carries its own name, and names the player it belongs to by its player id.

        :param source: The source as its provider delivers it.
        """
        if source.owner_player_id is None:
            return source
        owner = self.mass.players.get_audio_source_owner(source)
        return replace(source, owner_player_id=owner.player_id if owner else None)

    def _live_source_entry(self, source: AudioSource, uri: str) -> PlayerSource:
        """
        Return the entry of a live source in the list of live sources.

        :param source: The source as its provider delivers it.
        :param uri: The uri of the source.
        """
        owner = self.mass.players.get_audio_source_owner(source)
        return PlayerSource(
            id=uri,
            name=source.name,
            # the source list of its player knows whether it is an input of that device
            is_input=owner is not None
            and any(entry.id == uri and entry.is_input for entry in owner.source_list),
            owner_player_id=owner.player_id if owner else None,
            can_play_pause=source.can_play_pause,
            can_seek=source.can_seek,
            can_next_previous=source.can_next_previous,
            can_shuffle=source.can_shuffle,
            can_repeat=source.can_repeat,
        )

    async def _link_genres_if_unmapped(self, item: MediaItemType) -> None:
        """Link a library item to the genres it carries, if it has no genre links yet."""
        if item.metadata.genres and not await self.genres.has_genre_mappings(
            item.media_type, item.item_id
        ):
            await self.genres.sync_media_item_genres(
                item.media_type, item.item_id, set(item.metadata.genres)
            )

    def _write_library_like(
        self,
        provider: MusicProvider,
        mapping: ProviderMapping,
        track: MediaItemType,
        favorite: bool | None,
    ) -> None:
        """
        Add a liked track to the library of a service whose library tracks are its likes.

        A track that is no longer liked, or disliked, is removed from that library instead. The
        writes to one service run in the order they were made; nothing is written with sync
        back off.

        :param provider: The music source to write to.
        :param mapping: The track's provider mapping on that source.
        :param track: The library track.
        :param favorite: The user's new state on the track.
        """
        if not (
            self.library_edit_supported(provider, MediaType.TRACK)
            and self.library_sync_back_enabled(provider, MediaType.TRACK)
        ):
            return
        library_track_id = int(track.item_id)
        if not favorite:
            self.mass.create_task(self._remove_library_like(provider, mapping, library_track_id))
            return
        prov_item = deepcopy(track)
        prov_item.provider = mapping.provider_instance
        prov_item.item_id = mapping.item_id
        self.mass.create_task(
            self._add_library_like(provider, mapping, library_track_id, prov_item)
        )

    async def _add_library_like(
        self,
        provider: MusicProvider,
        mapping: ProviderMapping,
        library_track_id: int,
        prov_item: MediaItemType,
    ) -> None:
        """
        Add a track to the library of a service whose library tracks are its likes.

        :param provider: The music source to write to.
        :param mapping: The track's provider mapping on that source.
        :param library_track_id: Library (database) id of the track.
        :param prov_item: The track to add, as an item of that source.
        """
        async with self._library_like_locks[provider.instance_id]:
            if await provider.library_add(prov_item):
                await provider.list_library_track(library_track_id, mapping.item_id)

    async def _remove_library_like(
        self, provider: MusicProvider, mapping: ProviderMapping, library_track_id: int
    ) -> None:
        """Remove a track from the library of a service whose library tracks are its likes."""
        async with self._library_like_locks[provider.instance_id]:
            if await provider.library_remove(mapping.item_id, MediaType.TRACK):
                await provider.unlist_library_track(library_track_id)

    def _write_target_mappings(
        self,
        provider_mappings: Iterable[ProviderMapping],
    ) -> list[ProviderMapping]:
        """
        Return the provider mappings a user-initiated write may reach.

        A library item can map to several accounts of the same music service, one per
        person in the house. Writing a favorite (or a library add or remove) to every
        mapping then writes one person's choice into everybody else's account.

        Ownership decides, not visibility: a source the acting user owns is written to, a
        source of the whole home is written to when the user may see it, and a source owned
        by somebody else never is, whatever it is shared as. Seeing another person's account
        is what sharing is for; writing to it is not.

        No current user means an internal caller (library sync, a plugin, a script), which
        keeps writing everywhere exactly as before.
        """
        user = get_current_user()
        if user is None:
            return list(provider_mappings)
        return [
            mapping
            for mapping in provider_mappings
            if may_write_to_source(self.mass, mapping.provider_instance, user)
        ]

    def _apply_user_provider_filter(
        self,
        providers: Iterable[ProviderInstanceType],
    ) -> list[ProviderInstanceType]:
        """Filter providers down to the music sources the current user may see."""
        user = get_current_user()
        if user is None or (allowed := visible_music_sources(self.mass, user)) is None:
            return list(providers)
        return [p for p in providers if p.type != ProviderType.MUSIC or p.instance_id in allowed]

    def _visible_provider_for(self, mapping: ProviderMapping) -> ProviderInstanceType | None:
        """
        Return the loaded provider that serves the mapping, if the current user may see it.

        :param mapping: The provider mapping to resolve.
        """
        return self.get_visible_provider(mapping.provider_instance)

    def _visible_search_results(self, results: SearchResults) -> SearchResults:
        """Return the search results with only the items the current user may see."""
        if (user := get_current_user()) is None:
            return results
        return SearchResults(
            artists=visible_items(self.mass, results.artists, user),
            albums=visible_items(self.mass, results.albums, user),
            genres=visible_items(self.mass, results.genres, user),
            tracks=visible_items(self.mass, results.tracks, user),
            playlists=visible_items(self.mass, results.playlists, user),
            radio=visible_items(self.mass, results.radio, user),
            audiobooks=visible_items(self.mass, results.audiobooks, user),
            podcasts=visible_items(self.mass, results.podcasts, user),
            sound_effects=visible_items(self.mass, results.sound_effects, user),
        )

    async def _get_newest_playlog_entries(
        self, query: str, params: dict[str, Any], limit: int
    ) -> list[Mapping[str, Any]]:
        """Return the newest playlog row of each entry, up to limit entries (0 for all)."""
        # the limit counts entries rather than rows, so it can't go into the query
        entries: list[Mapping[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        db_rows = self.mass.music.database.iter_rows_from_query(query, params or None)
        async with aclosing(db_rows):
            async for db_row in db_rows:
                entry = (db_row["media_type"], db_row["entry_provider"], db_row["entry_item_id"])
                if entry in seen:
                    continue
                seen.add(entry)
                entries.append(db_row)
                if len(entries) == limit:
                    break
        return entries

    async def _get_current_playlog_images(
        self, db_rows: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any] | None]:
        """
        Return the image each playlog row should show, in row order.

        A playlog row keeps the image its item had when it was played, which goes stale when
        a provider later changes the artwork. A row that resolves to a library item (see
        _PLAYLOG_ENTRY_COLUMNS) shows that item's current image; the stored image is the
        fallback, and the image of every other row.

        :param db_rows: Playlog rows that also select _PLAYLOG_ENTRY_COLUMNS.
        """
        library_ids: dict[str, set[str]] = {}
        for db_row in db_rows:
            # a podcast episode is no library item: the podcasts controller holds podcasts only
            if db_row["entry_provider"] == "library" and db_row["media_type"] != "podcast_episode":
                library_ids.setdefault(db_row["media_type"], set()).add(db_row["entry_item_id"])
        current: dict[tuple[str, str], dict[str, Any]] = {}
        for media_type, item_ids in library_ids.items():
            controller = self.get_controller(MediaType(media_type))
            for item in await controller.get_library_items_by_query(
                extra_query_parts=[f"{controller.db_table}.item_id IN :playlog_item_ids"],
                extra_query_params={"playlog_item_ids": list(item_ids)},
                limit=len(item_ids),
                summary=True,
            ):
                if item.image:
                    current[(media_type, item.item_id)] = item.image.to_dict()
        return [
            current.get((db_row["media_type"], db_row["entry_item_id"]))
            or (json_loads(db_row["image"]) if db_row["image"] else None)
            for db_row in db_rows
        ]

    async def _search_shareable_url(
        self,
        search_query: str,
        media_types: list[MediaType] = MediaType.ALL,
        search_providers: list[str] | None = None,
    ) -> SearchResults | None:
        """
        Handle a search query that is a streaming provider public shareable URL.

        Returns None if the query is not such a URL and a regular search must be done.

        :param search_query: The search query that may hold a shareable URL.
        :param media_types: Only return the item when it is one of these media types.
        :param search_providers: The provider instances a scoped search targets;
            the URL is only resolved when one of them serves it. None for an unscoped search.
        """
        try:
            media_type, provider_instance_id_or_domain, item_id = await parse_uri(
                search_query, validate_id=True
            )
        except InvalidProviderURI:
            return None
        except InvalidProviderID as err:
            self.logger.warning("%s", str(err))
            return SearchResults()
        if provider_instance_id_or_domain not in PROVIDERS_WITH_SHAREABLE_URLS:
            return None
        if media_type not in media_types:
            return SearchResults()
        if search_providers is not None:
            # a scoped search only resolves the URL on the call that targets its service
            matching = next(
                (
                    instance_id
                    for instance_id in search_providers
                    if (prov := self.mass.get_provider(instance_id))
                    and prov.domain == provider_instance_id_or_domain
                ),
                None,
            )
            if matching is None:
                return SearchResults()
            provider_instance_id_or_domain = matching
        try:
            item = await self.get_item(
                media_type=media_type,
                item_id=item_id,
                provider_instance_id_or_domain=provider_instance_id_or_domain,
            )
        except MusicAssistantError as err:
            self.logger.warning("%s", str(err))
            return SearchResults()
        if media_type == MediaType.ARTIST:
            return SearchResults(artists=[cast("Artist", item)])
        if media_type == MediaType.ALBUM:
            return SearchResults(albums=[cast("Album", item)])
        if media_type == MediaType.TRACK:
            return SearchResults(tracks=[cast("Track", item)])
        if media_type == MediaType.PLAYLIST:
            return SearchResults(playlists=[cast("Playlist", item)])
        if media_type == MediaType.AUDIOBOOK:
            return SearchResults(audiobooks=[cast("Audiobook", item)])
        if media_type == MediaType.PODCAST:
            return SearchResults(podcasts=[cast("Podcast", item)])
        if media_type == MediaType.RADIO:
            return SearchResults(radio=[cast("Radio", item)])
        return SearchResults()

    async def _search_provider(
        self,
        search_query: str,
        provider_instance_id_or_domain: str,
        media_types: list[MediaType],
        limit: int = 10,
        skip_item_ids: set[tuple[MediaType, str, str]] | None = None,
        strict_provider_instance: bool = False,
        soft_timeout: float | None = None,
        raise_rate_limited: bool = False,
    ) -> SearchResults | None:
        """
        Perform search on given provider, returns None if the search failed or timed out.

        :param search_query: Search query
        :param provider_instance_id_or_domain: instance_id or domain of the provider
                                               to perform the search on.
        :param media_types: A list of media_types to include.
        :param limit: number of items to return in the search (per type).
        :param skip_item_ids: Optional set of (media_type, provider_domain, item_id)
                              tuples to filter out of the results.
        :param strict_provider_instance: Do not fall back to another provider instance.
        :param soft_timeout: Seconds to wait before returning None while the search
                             continues in the background; None waits for it to finish.
        :param raise_rate_limited: Raise the rate limit error instead of returning None
                                   when the provider asked us to wait. For a caller that
                                   searches provider after provider and pauses a rate
                                   limited one.
        """
        prov = visible_provider(
            self.mass, provider_instance_id_or_domain, get_current_user(), strict_provider_instance
        )
        if not isinstance(prov, MediaCatalogMixin):
            return None if strict_provider_instance else SearchResults()
        if ProviderFeature.SEARCH not in prov.supported_features:
            return SearchResults()

        # create safe search string, the same for every casing and spacing of a term,
        # so these share one cache entry (here and on the provider proxy)
        search_query = " ".join(search_query.replace("/", " ").replace("'", "").split())
        if not search_query:
            return SearchResults()
        # a term with the Turkish capital I with a dot keeps its case: str.lower() turns
        # that letter into an i with a combining dot, which a provider searches differently
        if "\u0130" not in search_query:
            search_query = search_query.lower()
        # use the per-provider cache so repeated and overlapping searches
        # do not hit the provider again
        cache_key = f"{search_query}-{'-'.join(sorted([mt.value for mt in media_types]))}-{limit}"
        if (
            cache := await self.mass.cache.get(
                key=cache_key,
                provider=prov.instance_id,
                category=CACHE_CATEGORY_SEARCH_RESULTS,
                base_class=SearchResults,
            )
        ) is not None:
            # the cache is shared by all users, so the results are narrowed on every read
            return self._visible_search_results(
                filter_search_results(cast("SearchResults", cache), prov.domain, skip_item_ids)
            )
        # run the provider search as a separate task (deduplicated by task_id so
        # identical concurrent searches share a single provider call); with a soft
        # timeout a slow provider contributes no results now, while its search
        # continues in the background so the result is cached for a next search
        task = self.mass.create_task(
            self._execute_provider_search(prov, search_query, media_types, limit, cache_key),
            task_id=f"provider_search_{prov.instance_id}_{cache_key}",
            log_exceptions=False,
        )
        try:
            async with asyncio.timeout(soft_timeout):
                prov_search_results = await asyncio.shield(task)
        except TimeoutError:
            self.logger.warning(
                "Search on provider %s did not return in time, "
                "the search continues in the background",
                prov.name,
            )
            return None
        except RateLimited, RetriesExhausted:
            # the search task raises nothing but a rate limit. For a plain search a
            # limited provider simply contributes nothing
            if not raise_rate_limited:
                return None
            raise
        if prov_search_results is None:
            return None
        return self._visible_search_results(
            filter_search_results(prov_search_results, prov.domain, skip_item_ids)
        )

    async def _execute_provider_search(
        self,
        prov: MediaCatalogMixin,
        search_query: str,
        media_types: list[MediaType],
        limit: int,
        cache_key: str,
    ) -> SearchResults | None:
        """
        Execute the actual search on a provider and cache the result.

        Returns None if the provider search failed or timed out. Errors are handled
        here (and not raised) as this coroutine runs as a background task that may
        outlive the request that started it; a rate limit error is raised instead, so a
        caller that searches provider after provider can pause the limited one.
        """
        try:
            async with asyncio.timeout(SEARCH_PROVIDER_HARD_TIMEOUT):
                result = await prov.search(search_query, media_types, limit)
        except TimeoutError:
            self.logger.warning("Search on provider %s timed out", prov.name)
            return None
        except MusicAssistantError as err:
            if is_rate_limit_error(err):
                self.logger.info("Search on provider %s is rate limited: %s", prov.name, str(err))
                raise
            self.logger.warning("Search on provider %s failed: %s", prov.name, str(err))
            return None
        except Exception as err:
            self.logger.error("Search on provider %s failed: %s", prov.name, str(err), exc_info=err)
            return None
        # only successful results are cached, so failed or timed out
        # provider searches are simply retried on a next search
        await self._cache_search_results(
            cache_key,
            result,
            # plugin providers do not declare is_streaming_provider,
            # treat them as local so their results only get the short expiration
            SEARCH_CACHE_EXPIRATION_STREAMING_PROVIDER
            if getattr(prov, "is_streaming_provider", False)
            else SEARCH_CACHE_EXPIRATION_LOCAL_PROVIDER,
            prov.instance_id,
        )
        return result

    async def _cache_search_results(
        self, cache_key: str, result: SearchResults, expiration: int, provider: str
    ) -> None:
        """Store search results in the cache, logging (instead of raising) any cache errors."""
        try:
            await self.mass.cache.set(
                key=cache_key,
                data=result.to_dict(),
                expiration=expiration,
                provider=provider,
                category=CACHE_CATEGORY_SEARCH_RESULTS,
            )
        except Exception as err:  # noqa: BLE001 - a failed cache write must not break the search
            self.logger.warning("Failed to cache search results for %s: %s", provider, str(err))

    def _get_covered_media_types(
        self, library_results: SearchResults, search_query: str
    ) -> set[tuple[MediaType, str]]:
        """
        Return the (media_type, provider domain/instance) pairs covered by the library.

        A pair is considered covered when the library holds a (near) exact name match
        for the search query that is mapped to that provider.
        """
        covered: set[tuple[MediaType, str]] = set()
        items: Sequence[MediaItemType | ItemMapping]
        for items in (
            library_results.artists,
            library_results.albums,
            library_results.tracks,
            library_results.playlists,
            library_results.radio,
            library_results.audiobooks,
            library_results.podcasts,
        ):
            for item in items:
                if not is_near_exact_match(item, search_query):
                    continue
                for prov_mapping in cast("MediaItemType", item).provider_mappings:
                    if not prov_mapping.available:
                        continue
                    covered.add((item.media_type, prov_mapping.provider_domain))
                    covered.add((item.media_type, prov_mapping.provider_instance))
        return covered

    def _combine_search_results(
        self,
        results_per_provider: list[SearchResults],
        search_query: str,
        limit: int,
    ) -> SearchResults:
        """
        Combine the search results of the library and the providers into one result.

        :param results_per_provider: The results of each source, those of the library first.
        :param search_query: Search query.
        :param limit: Number of items to return (per type).
        """
        result = SearchResults()
        for field in (
            "artists",
            "albums",
            "genres",
            "tracks",
            "playlists",
            "radio",
            "audiobooks",
            "podcasts",
            "sound_effects",
        ):
            # return result from all providers while keeping index
            # so the result is sorted as each provider delivered
            items = [
                item
                for sublist in zip_longest(
                    *(getattr(results, field) for results in results_per_provider)
                )
                for item in sublist
                if item is not None
            ]
            # the search results should already be sorted by relevance
            # but we apply one extra round of sorting and that is to put the (near) exact
            # name matches first; the limit comes after it, so that such a match is never
            # cut off in favour of the first item of another source
            setattr(result, field, sort_search_result(search_query, items)[:limit])
        return result

    async def _import_album_tracks_if_enabled(self, album: Album) -> None:
        """Import all album tracks for providers that have this enabled and wait until done."""
        tasks: list[asyncio.Task[None]] = []
        for prov_mapping in album.provider_mappings:
            # only consider mappings the album was actually added on; additional
            # mappings auto-created for other instances of the same provider
            # (via match_provider_instances) carry in_library=None and must be skipped
            if not prov_mapping.in_library:
                continue
            provider = self.mass.get_provider(prov_mapping.provider_instance)
            if not isinstance(provider, MusicProvider):
                continue
            if not provider.library_sync_album_tracks_enabled():
                continue
            tasks.append(
                self.mass.create_task(provider.import_album_tracks(prov_mapping.item_id, album))
            )
        if tasks:
            await asyncio.wait(tasks)

    async def _refresh_podcast_episodes(self, podcast: Podcast) -> None:
        """Fetch the episodes of a podcast anew from its provider, past every cache."""
        try:
            await self.podcasts.episodes(
                podcast.item_id, podcast.provider, limit=0, force_refresh=True
            )
        except REFRESH_FETCH_ERRORS as err:
            self.logger.log(
                provider_fetch_log_level(err),
                "Unable to refresh the episodes of podcast %s: %s",
                podcast.name,
                err,
            )

    async def _shortcut_library_uri(
        self, media_type: MediaType, item_id: str, provider_instance: str
    ) -> str | None:
        """
        Return the library URI a provider shortcut should follow, or None to drop it.

        :param media_type: Media type of the shortcut's item.
        :param item_id: Provider item ID the shortcut points at.
        :param provider_instance: Provider instance the shortcut points at.
        """
        # nothing validates a stored shortcut, and a URI such as "prov--x://track/" parses to an
        # empty item id, which the library lookup asserts on
        if not item_id:
            return None
        try:
            ctrl = self.get_controller(media_type)
        except NotImplementedError:
            return None
        if library_item := await ctrl.get_library_item_by_prov_id(item_id, provider_instance):
            return f"library://{media_type.value}/{library_item.item_id}"
        return None

    async def _get_provider_sound_effects(self, provider: MusicProvider) -> list[SoundEffect]:
        """Return all sound effect items from a single provider."""
        try:
            return [item async for item in provider.get_sound_effects()]
        except Exception as err:
            self.logger.warning(
                "Error while fetching sound effects from %s: %s",
                provider.name,
                str(err),
                exc_info=err if self.logger.isEnabledFor(logging.DEBUG) else None,
            )
            return []

    def _create_provider_sync_handler(
        self, provider: MusicProvider, media_type: MediaType
    ) -> Callable[[], Awaitable[None]]:
        """Create the coroutine used for a managed provider sync task."""

        async def run_sync() -> None:
            skipped = False
            try:
                async with self._sync_lock:
                    # suppress per-item events during sync; a large library would otherwise
                    # emit one (serialized per client) for every item. Subscribers refresh
                    # on MUSIC_SYNC_COMPLETED and track progress via TASKS_UPDATED instead.
                    token = SUPPRESS_MEDIA_ITEM_UPDATES.set(True)
                    try:
                        await provider.sync_library(media_type)
                    except NothingToSync:
                        skipped = True
                        self.logger.info(
                            "%s %ss unchanged, sync skipped", provider.name, media_type.value
                        )
                        update_current_task_progress_text("Library unchanged, sync skipped")
                    finally:
                        SUPPRESS_MEDIA_ITEM_UPDATES.reset(token)
            finally:
                if not skipped:
                    self._sync_completion_pending = True
                # a skipped sync only announces completion when a real one is still unannounced
                if self._sync_completion_pending:
                    self.mass.call_later(
                        0,
                        self._handle_sync_completion_check,
                        task_id=MUSIC_SYNC_COMPLETION_CHECK_TASK_ID,
                    )

        return run_sync

    def _get_sync_task_id(self, provider: MusicProvider | str, media_type: MediaType) -> str:
        """Return deterministic task id for a provider sync."""
        provider_instance = (
            provider.instance_id if isinstance(provider, MusicProvider) else provider
        )
        return f"music_sync_{provider_instance}_{media_type.value}"

    def _get_sync_task_name(self, provider: MusicProvider, media_type: MediaType) -> str:
        """Return display name for a provider sync task."""
        return f"Sync {provider.name} {media_type.value}s"

    def _get_sync_task_translation_key(self, media_type: MediaType) -> str:
        """Return translation key for a provider sync task."""
        if media_type == MediaType.ARTIST:
            return "sync_provider_artists"
        if media_type == MediaType.ALBUM:
            return "sync_provider_albums"
        if media_type == MediaType.TRACK:
            return "sync_provider_tracks"
        if media_type == MediaType.PLAYLIST:
            return "sync_provider_playlists"
        if media_type == MediaType.RADIO:
            return "sync_provider_radios"
        if media_type == MediaType.AUDIOBOOK:
            return "sync_provider_audiobooks"
        if media_type == MediaType.PODCAST:
            return "sync_provider_podcasts"
        return "settings.sync"

    def _get_sync_task_metadata(
        self, provider: MusicProvider, media_type: MediaType
    ) -> TaskMetadata:
        """Return metadata for a provider sync task."""
        return {
            "task_domain": "music_sync",
            "provider_domain": provider.domain,
            "provider_instance": provider.instance_id,
            "provider_name": provider.name,
            "media_type": media_type.value,
        }

    def _handle_sync_completion_check(self) -> None:
        """Run follow-up maintenance when no provider sync tasks remain active."""
        if self.active_sync_tasks:
            return
        self._sync_completion_pending = False
        self.mass.signal_event(EventType.MUSIC_SYNC_COMPLETED)
        # cached search results carry the favorite state of the moment they were filled
        self.mass.create_task(
            self.mass.cache.delete(
                None, category=CACHE_CATEGORY_SEARCH_RESULTS, provider=self.domain
            )
        )
        # freshly synced content is the only source of new duplicates, so the reconciliation
        # pass owes the library another walk; it starts once the current one reaches the end,
        # since rewinding right now would keep re-examining the same prefix forever
        self._set_track_reconciliation_state(self._track_reconciliation_cursor, True)
        self._queue_database_cleanup_task()
        # prune sidebar shortcuts for library items that no longer exist
        self.mass.create_task(self.cleanup_library_shortcuts())

    def _register_database_cleanup_task(self) -> BackgroundTask:
        """Register the recurring database cleanup background task."""
        utc_hour, utc_minute = local_clock_time_to_utc(5, 0)
        desired_schedule = TaskSchedule.daily(hour=utc_hour, minute=utc_minute)
        return self.mass.tasks.register_scheduled_task(
            task_id=DATABASE_CLEANUP_TASK_ID,
            name="Database cleanup",
            handler=self._cleanup_database,
            schedule=desired_schedule,
            translation_key="database_cleanup",
            translation_owner=self.translation_owner,
            metadata={
                "task_domain": "music_database_cleanup",
            },
            allow_retry=True,
        )

    def _register_provider_mapping_correction_task(self) -> BackgroundTask:
        """Register the recurring provider mapping correction background task."""
        utc_hour, utc_minute = local_clock_time_to_utc(4, 0)
        desired_schedule = TaskSchedule.daily(every=30, hour=utc_hour, minute=utc_minute)
        return self.mass.tasks.register_scheduled_task(
            task_id=PROVIDER_MAPPING_CORRECTION_TASK_ID,
            name="Correct provider mappings",
            handler=self.correct_multi_instance_provider_mappings,
            schedule=desired_schedule,
            translation_key="correct_provider_mappings",
            translation_owner=self.translation_owner,
            metadata={
                "task_domain": "music_provider_mapping_correction",
            },
            allow_retry=True,
        )

    def _register_track_reconciliation_task(self) -> BackgroundTask:
        """Register the recurring duplicate track reconciliation background task."""
        # runs every hour rather than spread across the day: it is bounded to a small
        # batch of candidates per run and never leaves the local database
        return self.mass.tasks.register_scheduled_task(
            task_id=TRACK_RECONCILIATION_TASK_ID,
            name="Reconcile duplicate tracks",
            handler=self._reconcile_duplicate_tracks,
            schedule=TaskSchedule.hourly(),
            translation_key="reconcile_duplicate_tracks",
            translation_owner=self.translation_owner,
            metadata={
                "task_domain": "music_track_reconciliation",
            },
            allow_retry=True,
        )

    def _register_unavailable_mapping_check_task(self) -> BackgroundTask:
        """Register the recurring check of unavailable podcast and radio mappings."""
        utc_hour, utc_minute = local_clock_time_to_utc(3, 0)
        return self.mass.tasks.register_scheduled_task(
            task_id=UNAVAILABLE_MAPPING_CHECK_TASK_ID,
            name="Check unavailable podcasts and radio stations",
            handler=self._check_unavailable_mappings,
            schedule=TaskSchedule.daily(hour=utc_hour, minute=utc_minute),
            translation_key="check_unavailable_mappings",
            translation_owner=self.translation_owner,
            metadata={
                "task_domain": "music_unavailable_mapping_check",
            },
            allow_retry=True,
        )

    async def _check_unavailable_mappings(self) -> None:
        """Mark unavailable podcast and radio mappings available again when found again."""
        # podcasts and radio stations often come from providers without a library sync,
        # which would otherwise be the only way back for such a mapping
        for ctrl in (self.podcasts, self.radio):
            rows = [
                row
                async for row in self.database.iter_items(
                    DB_TABLE_PROVIDER_MAPPINGS,
                    {"media_type": ctrl.media_type.value, "available": 0},
                )
            ]
            for row in rows:
                if exact_provider(self.mass, row["provider_instance"]) is None:
                    continue
                try:
                    library_item = await ctrl.get_library_item(row["item_id"])
                except MediaNotFoundError:
                    continue  # removed in the meantime
                for mapping in library_item.provider_mappings:
                    if (mapping.provider_instance, mapping.item_id) == (
                        row["provider_instance"],
                        row["provider_item_id"],
                    ) and await self._found_on_provider(ctrl, mapping):
                        await self.mark_provider_mapping_available(library_item, mapping)

    async def _found_on_provider(
        self, ctrl: MediaControllerBase[Any], mapping: ProviderMapping
    ) -> bool:
        """Return whether the mapping's own provider finds its item and reports it available."""
        try:
            # a cached answer may predate the not found that marked the mapping
            with request_priority(RequestPriority.LOW):
                provider_item: MediaItemType = await ctrl.get_provider_item(
                    mapping.item_id,
                    mapping.provider_instance,
                    force_refresh=True,
                    allow_fallback=False,
                    strict_provider_instance=True,
                )
        except NotImplementedError:
            # some providers list radio stations they cannot look up one by one
            return False
        except REFRESH_FETCH_ERRORS as err:
            self.logger.debug(
                "%s/%s is still unavailable: %s", mapping.provider_instance, mapping.item_id, err
            )
            return False
        return provider_item.available

    async def _set_provider_mapping_available(
        self, media_item: MediaItemType, mapping: ProviderMapping, available: bool
    ) -> None:
        """Store whether a library item's provider mapping is available."""
        if media_item.provider != "library" or mapping.available is available:
            return
        self.logger.debug(
            "Marking %s/%s of %s %s",
            mapping.provider_instance,
            mapping.item_id,
            media_item.uri,
            "available: found on the provider again"
            if available
            else "unavailable: not found on the provider",
        )
        mapping.available = available
        # the item or its mapping may be gone by now, e.g. removed while it was being played
        with suppress(MediaNotFoundError):
            await self.update_provider_mapping(
                media_item.media_type,
                media_item.item_id,
                mapping.provider_instance,
                mapping.item_id,
                available=available,
            )

    async def _reconcile_duplicate_tracks(self) -> None:
        """Merge a small batch of library tracks that are held twice across providers."""
        if self.active_sync_tasks:
            # a sync is still filling in albums and mappings, so hold off rather than
            # judge duplicates against a half-populated library
            update_current_task_progress_text("Waiting for music sync completion")
            return
        self._start_next_pass_if_due()
        if (cursor := self._track_reconciliation_cursor) is None:
            # the library has been walked end to end and nothing has been synced since,
            # so there is nothing to look for: skip the query rather than scan for a miss
            update_current_task_progress_text("No duplicate tracks found")
            return
        update_current_task_progress_text("Searching for duplicate tracks")
        rows = await self.database.get_rows_from_query(
            _DUPLICATE_TRACK_CANDIDATES_QUERY,
            {
                "max_duration_delta": TRACK_RECONCILIATION_MAX_DURATION_DELTA,
                "max_title_rows": TRACK_RECONCILIATION_MAX_TITLE_ROWS,
                "cursor_item_id_1": cursor[0],
                "cursor_item_id_2": cursor[1],
            },
            limit=TRACK_RECONCILIATION_BATCH_SIZE,
        )
        if not rows:
            self._set_track_reconciliation_state(None, self._track_reconciliation_rescan_due)
            update_current_task_progress_text("No duplicate tracks found")
            return
        merged = 0
        retry_due = False
        examined = cursor
        try:
            for index, row in enumerate(rows, 1):
                update_current_task_progress_from_index(
                    index, len(rows), f"Checking duplicate track {index}/{len(rows)}"
                )
                try:
                    if await self._merge_duplicate_track_pair(
                        int(row["item_id_1"]), int(row["item_id_2"])
                    ):
                        merged += 1
                except MediaNotFoundError:
                    # an earlier merge in this batch already absorbed one of the two rows
                    pass
                except MusicAssistantError as err:
                    # a pair that failed on something transient deserves another look
                    retry_due = True
                    report_current_task_failure(str(err))
                    self.logger.warning(
                        "Error while reconciling duplicate tracks %s and %s: %s",
                        row["item_id_1"],
                        row["item_id_2"],
                        str(err),
                        exc_info=err if self.logger.isEnabledFor(logging.DEBUG) else None,
                    )
                examined = (int(row["item_id_1"]), int(row["item_id_2"]))
        finally:
            # resume after the pair examined last, so candidates this run refused can never
            # starve the ones behind them, not even a further pair of the same track that the
            # batch boundary cut off. Recording it even when the run is cut short keeps the
            # pairs it did not reach for the next run rather than skipping past them.
            walked_to_end = len(rows) < TRACK_RECONCILIATION_BATCH_SIZE and examined == (
                int(rows[-1]["item_id_1"]),
                int(rows[-1]["item_id_2"]),
            )
            # a merge moves album and artist relations onto the surviving row, which can make
            # it a duplicate of a row this walk has already passed, so ask for another pass
            self._set_track_reconciliation_state(
                None if walked_to_end else examined,
                self._track_reconciliation_rescan_due or merged > 0 or retry_due,
            )
        update_current_task_progress(100, f"Merged {merged} duplicate track(s)")

    def _restore_track_reconciliation_state(self) -> None:
        """Pick the duplicate track walk back up where the previous run left it."""
        cursor = self.mass.config.get_raw_core_config_value(
            self.domain, CONF_TRACK_RECONCILIATION_CURSOR, [0, 0]
        )
        self._track_reconciliation_cursor = (
            (int(cursor[0]), int(cursor[1])) if len(cursor) == 2 else None
        )
        self._track_reconciliation_rescan_due = bool(
            self.mass.config.get_raw_core_config_value(
                self.domain, CONF_TRACK_RECONCILIATION_RESCAN_DUE, False
            )
        )

    def _set_track_reconciliation_state(
        self, cursor: tuple[int, int] | None, rescan_due: bool
    ) -> None:
        """
        Record how far the duplicate track walk has come, surviving a restart.

        :param cursor: The pair examined last, or None once the walk reached the end.
        :param rescan_due: Whether a completed sync still owes the library another pass.
        """
        self._track_reconciliation_cursor = cursor
        self._track_reconciliation_rescan_due = rescan_due
        self.mass.config.set_raw_core_config_value(
            self.domain, CONF_TRACK_RECONCILIATION_CURSOR, list(cursor) if cursor else []
        )
        self.mass.config.set_raw_core_config_value(
            self.domain, CONF_TRACK_RECONCILIATION_RESCAN_DUE, rescan_due
        )

    def _start_next_pass_if_due(self) -> None:
        """Rewind the duplicate track walk if a sync has added content and the walk is done."""
        # rewinding a walk still in progress would keep re-examining the same first
        # candidates, so a pending rescan waits for the current one to reach the end
        if not self._track_reconciliation_rescan_due:
            return
        if self._track_reconciliation_cursor is not None:
            return
        self._set_track_reconciliation_state((0, 0), False)

    async def _albums_agree_on_edition(self, item_id_1: int, item_id_2: int) -> bool:
        """
        Check that two tracks share an album whose edition matches as well as its title.

        :param item_id_1: Library ID of the first track.
        :param item_id_2: Library ID of the second track.
        """
        # the query relates titles loosely so a spelled-out retail suffix cannot hide a
        # shared album, which leaves the identity for the album comparison to confirm. An
        # edition is held apart from the title: without that an original and its remaster or
        # deluxe edition look like the same album whenever neither track carries a version
        rows = await self.database.get_rows_from_query(
            _SHARED_ALBUM_EDITIONS_QUERY,
            {"item_id_1": item_id_1, "item_id_2": item_id_2},
        )
        return any(
            compare_album_name(row["name_1"], row["name_2"])
            and compare_version(row["version_1"], row["version_2"])
            for row in rows
        )

    async def _merge_duplicate_track_pair(self, item_id_1: int, item_id_2: int) -> bool:
        """
        Merge two candidate rows if they are confirmed to be the same track.

        :param item_id_1: Library ID of the lower-numbered candidate row.
        :param item_id_2: Library ID of the higher-numbered candidate row.
        :return: True when the rows were merged, False when they were left alone.
        """
        track_1 = await self.tracks.get_library_item(item_id_1)
        track_2 = await self.tracks.get_library_item(item_id_2)
        # the checks below establish that both rows sit at the same position on an equally
        # titled album, which is the album agreement strict mode looks for, so the remaining
        # check is run in non-strict mode. Its version check is reinstated here
        # explicitly: without it a remaster, remix or radio edit of equal length would be
        # accepted as the original.
        if not compare_version(track_1.version, track_2.version):
            return False
        if not await self._albums_agree_on_edition(item_id_1, item_id_2):
            return False
        if not compare_track(track_1, track_2, strict=False):
            return False
        # keep the row that carries the most provider mappings so the fewest mappings and
        # relations have to move; equal counts keep the oldest row, which the query orders first
        target, source = (
            (track_1, track_2)
            if len(track_1.provider_mappings) >= len(track_2.provider_mappings)
            else (track_2, track_1)
        )
        self.logger.debug(
            "Merging duplicate track %s (id %s) into id %s",
            target.name,
            source.item_id,
            target.item_id,
        )
        await self.tracks.merge_library_items(target.item_id, source.item_id)
        return True

    def _queue_database_cleanup_task(self) -> BackgroundTask:
        """Queue the post-sync database cleanup as a managed background task."""
        self._register_database_cleanup_task()
        return self.mass.tasks.run_task(DATABASE_CLEANUP_TASK_ID)

    async def _schedule_provider_mediatype_sync(
        self, provider: MusicProvider, media_type: MediaType, is_initial: bool = False
    ) -> None:
        """Schedule Library sync for given provider and media type."""
        # handle mediatype specific sync config
        conf_key = f"library_sync_{media_type}s"
        sync_conf: ConfigValueType = await self.mass.config.get_provider_config_value(
            provider.instance_id, conf_key
        )
        if not sync_conf:
            self.mass.tasks.unregister_scheduled_task(self._get_sync_task_id(provider, media_type))
            return
        self.mass.tasks.register_scheduled_task(
            task_id=self._get_sync_task_id(provider, media_type),
            name=self._get_sync_task_name(provider, media_type),
            handler=self._create_provider_sync_handler(provider, media_type),
            schedule=provider.get_default_library_sync_schedule(media_type),
            initial_delay=INITIAL_SYNC_DELAY if is_initial else None,
            translation_key=self._get_sync_task_translation_key(media_type),
            translation_args=[provider.name],
            translation_owner=self.translation_owner,
            metadata=self._get_sync_task_metadata(provider, media_type),
            allow_retry=True,
        )

    def _migrate_library_sync_schedule(self, provider: MusicProvider) -> None:
        """
        Move the stored sync schedules of a marked streaming provider from 12 hours to 24.

        Acts once on the marker the config migration set on existing provider instances, so a
        12 hour schedule the user picks afterwards is kept. Call it before the provider's sync
        tasks are registered, so they start from the moved schedule.

        :param provider: The loaded music provider whose sync tasks are about to be scheduled.
        """
        pending_key = (
            f"{CONF_PROVIDERS}/{provider.instance_id}/values/{CONF_LIBRARY_SYNC_SCHEDULE_PENDING}"
        )
        if not self.mass.config.get(pending_key):
            return
        tasks_domain = self.mass.tasks.domain
        states_key = f"{CONF_CORE}/{tasks_domain}/{TASK_STATE_CONFIG_KEY}"
        task_states = deepcopy(self.mass.config.get(states_key))
        if provider.is_streaming_provider and isinstance(task_states, dict):
            moved = 0
            # stored states cover every media type, also one whose sync is switched off
            for media_type in MediaType:
                state = task_states.get(self._get_sync_task_id(provider, media_type))
                schedule = state.get("schedule") if isinstance(state, dict) else None
                if (
                    isinstance(schedule, dict)
                    and schedule.get("type") == TaskScheduleType.HOURLY.value
                    and schedule.get("every") == 12
                ):
                    schedule["every"] = 24
                    moved += 1
            if moved:
                self.mass.config.ensure_core_config_base(tasks_domain)
                self.mass.config.set(states_key, task_states)
        self.mass.config.remove(pending_key)

    async def _get_user_for_provider(
        self, provider_mappings_or_instance_id: Iterable[ProviderMapping] | str
    ) -> User | None:
        """Try to get the MA User that owns one of the given music sources."""
        if isinstance(provider_mappings_or_instance_id, str):
            instance_ids = [provider_mappings_or_instance_id]
        else:
            instance_ids = [x.provider_instance for x in provider_mappings_or_instance_id]
        for instance_id in instance_ids:
            if (owner_id := source_owner(self.mass, instance_id)) and (
                owner := await self.mass.webserver.auth.get_user(owner_id)
            ):
                return owner
        return None

    async def _resolve_playlog_item(self, media_item: MediaItemType | ItemMapping) -> MediaItemType:
        """
        Return the full media item for a (possibly minimized) media item reference.

        :param media_item: The media item to resolve, either full or an ItemMapping.
        """
        if not isinstance(media_item, ItemMapping):
            return media_item
        resolved = await self.get_item(
            media_item.media_type,
            media_item.item_id,
            media_item.provider,
            allow_update_metadata=False,
        )
        if isinstance(resolved, BrowseFolder):
            msg = f"{media_item.uri} does not resolve to a media item"
            raise MediaNotFoundError(msg)
        return resolved

    @staticmethod
    def _is_one_off_item(media_item: MediaItemType | ItemMapping) -> bool:
        """Return whether the item is a one-off, which leaves no progress."""
        # sound effects and live inputs whoever owns them, and everything the builtin
        # provider plays (except playlists) is a one-off url
        return media_item.media_type in (MediaType.SOUND_EFFECT, MediaType.AUDIO_SOURCE) or (
            media_item.provider.startswith("builtin")
            and media_item.media_type != MediaType.PLAYLIST
        )

    @staticmethod
    def _end_position(media_item: MediaItemType) -> int:
        """Return the position in seconds at the end of the item, 0 if it has none."""
        if isinstance(media_item, Album | Artist | Genre | Playlist | Podcast | MediaCollection):
            return 0
        # for Radio duration can be None
        return int(media_item.duration or 0)

    @staticmethod
    def _progress_entry(
        reference: MediaItemType | ItemMapping,
        media_item: MediaItemType,
        *,
        fully_played: bool,
        seconds_played: int | None,
        timestamp: float,
        queue_id: str | None = None,
        user_initiated: bool = True,
    ) -> dict[str, Any]:
        """Return the playlog row of an item's progress, still without its user."""
        return {
            "item_id": reference.item_id,
            "provider": reference.provider,
            "media_type": media_item.media_type.value,
            "name": media_item.name,
            "image": serialize_to_json(media_item.image.to_dict()) if media_item.image else None,
            # store lightweight artist mappings so playlog rows can later be matched or
            # resolved by artist without an extra provider lookup
            "artists": serialize_to_json(
                [ItemMapping.from_item(artist).to_dict() for artist in artists]
            )
            if (artists := getattr(media_item, "artists", None))
            else None,
            "fully_played": fully_played,
            "seconds_played": seconds_played,
            "timestamp": timestamp,
            "queue_id": queue_id,
            "user_initiated": user_initiated,
            # the podcast's id on the episode's provider, never a library id: episodes always
            # come from their provider; the cleanup matches it against the provider mappings
            "podcast_item_id": media_item.podcast.item_id
            if isinstance(media_item, PodcastEpisode)
            else None,
        }

    async def _mark_items(
        self,
        media_items: list[MediaItemType | ItemMapping],
        *,
        fully_played: bool,
        report_in_background: bool = False,
    ) -> None:
        """
        Store the items as played to the end or as unplayed, and tell their music sources.

        :param media_items: The media items to mark.
        :param fully_played: Whether they are marked as played or as unplayed.
        :param report_in_background: Tell the music sources in a background task. Not for
            unplayed items, which show the state their music sources list.
        """
        user = get_current_user()
        user_ids = await self._get_playlog_user_ids(user)
        timestamp = utc_timestamp()
        # resolve them all first, so an unknown item fails the call before anything is stored
        resolved = [
            (reference, await self._resolve_playlog_item(reference))
            for reference in media_items
            if not self._is_one_off_item(reference)
        ]
        if not fully_played:
            await self._check_play_report_limits([media_item for _, media_item in resolved], user)
        async with self.database.deferred_commit():
            for reference, media_item in resolved:
                entry = self._progress_entry(
                    reference,
                    media_item,
                    fully_played=fully_played,
                    seconds_played=None,
                    timestamp=timestamp,
                )
                for user_id in user_ids:
                    entry["userid"] = user_id
                    if fully_played:
                        await self._upsert_playlog(entry)
                    else:
                        await self.database.delete(
                            DB_TABLE_MEDIA_PROGRESS,
                            {key: entry[key] for key in PLAYLOG_CONFLICT_KEYS},
                        )
                self._signal_playlog_updated(
                    reference,
                    fully_played=fully_played,
                    seconds_played=0,
                    userid=user.user_id if user else None,
                )
        await self._forward_marked_items(
            [media_item for _, media_item in resolved],
            user,
            fully_played=fully_played,
            marked_at=timestamp,
            in_background=report_in_background,
        )

    async def _check_play_report_limits(
        self, media_items: list[MediaItemType], user: User | None
    ) -> None:
        """
        Refuse more unplayed items than one of their music sources can be told about.

        The ones left out would show up as played again, as their music source lists them so.
        """
        allowed = visible_playback_sources(self.mass, user) if user else None
        counts: defaultdict[MusicProvider, int] = defaultdict(int)
        for media_item in media_items:
            await asyncio.sleep(0)
            for music_prov, _ in self._play_report_targets(media_item, allowed):
                counts[music_prov] += 1
        for music_prov, count in counts.items():
            limit = music_prov.play_report_limit
            if (
                limit is None
                or count <= limit
                or type(music_prov).on_played is MusicProvider.on_played
            ):
                continue
            raise InvalidDataError(
                f"{music_prov.name} takes up to {limit} unplayed items at once",
                translation_key="too_many_unplayed_items",
                translation_owner=self.translation_owner,
                translation_args=[music_prov.name, limit],
            )

    async def _forward_marked_items(
        self,
        media_items: list[MediaItemType],
        user: User | None,
        *,
        fully_played: bool,
        marked_at: float,
        in_background: bool,
    ) -> None:
        """Report the marked items to their music sources, in one call per account."""
        allowed = visible_playback_sources(self.mass, user) if user else None
        reports: dict[MusicProvider, list[PlayReport]] = {}
        podcasts: dict[str | None, Podcast | ItemMapping] = {}
        for media_item in media_items:
            await asyncio.sleep(0)
            for music_prov, prov_item_id in self._play_report_targets(media_item, allowed):
                reports.setdefault(music_prov, []).append(
                    PlayReport(
                        media_item=media_item,
                        prov_item_id=prov_item_id,
                        fully_played=fully_played,
                        position=self._end_position(media_item) if fully_played else 0,
                    )
                )
            if isinstance(media_item, PodcastEpisode):
                podcasts[media_item.podcast.uri] = media_item.podcast
        if not reports:
            return

        async def _without_outdated(batch: list[PlayReport]) -> list[PlayReport]:
            # the user can change an item again before the task gets to run
            match: dict[str, Any] = {"timestamp": marked_at, "fully_played": True}
            if user:
                match["userid"] = user.user_id
            rows = await self.database.get_rows(DB_TABLE_MEDIA_PROGRESS, match, limit=0)
            unchanged = {(row["provider"], row["item_id"]) for row in rows}
            return [
                report
                for report in batch
                if (report.media_item.provider, report.media_item.item_id) in unchanged
            ]

        async def _report_to(music_prov: MusicProvider, batch: list[PlayReport]) -> None:
            # in order, so undoing a long report is not overtaken by the rest of it
            async with self._marked_items_report_locks[music_prov.instance_id]:
                if in_background:
                    batch = await _without_outdated(batch)
                if batch:
                    await music_prov.on_played_batch(batch)

        async def _report() -> None:
            with request_priority(RequestPriority.LOW):
                results = await asyncio.gather(
                    *(_report_to(music_prov, batch) for music_prov, batch in reports.items()),
                    return_exceptions=True,
                )
            for music_prov, result in zip(reports, results, strict=True):
                if isinstance(result, Exception):
                    message = (
                        f"Unable to report plays to {music_prov.name}: "
                        f"{describe_sync_error(result)}"
                    )
                    self.logger.warning(message)
                    report_current_task_failure(message)
            # the cached episodes hold the played state their music sources reported before
            for podcast in podcasts.values():
                await invalidate_listings(self.mass, podcast)

        if not in_background:
            await _report()
            return
        self.mass.tasks.run_background_task(
            name=f"Report {len(media_items)} played items",
            handler=_report,
            translation_key="report_played_items",
            translation_owner=self.translation_owner,
            translation_args=[len(media_items)],
            user_id=user.user_id if user else None,
            metadata={"task_domain": "report_played_items", "item_count": len(media_items)},
            priority=True,
        )

    def _play_report_targets(
        self, media_item: MediaItemType, allowed: list[str] | None
    ) -> Iterator[tuple[MusicProvider, str]]:
        """Yield the allowed music sources that hold the item, with its id on each."""
        reported_to: set[str] = set()
        for prov_mapping in media_item.provider_mappings:
            # a mapping on another account of a service the user has their own of is
            # reported on that own account, which is where the stream came from too
            target = playback_instance_for(self.mass, prov_mapping.provider_instance, allowed)
            if target is None or target in reported_to:
                continue
            if music_prov := exact_provider(self.mass, target):
                if music_prov.type != ProviderType.MUSIC:
                    continue
                reported_to.add(target)
                yield cast("MusicProvider", music_prov), prov_mapping.item_id

    async def _forward_play_report(
        self,
        media_item: MediaItemType,
        user: User | None,
        *,
        fully_played: bool,
        position: int,
        is_playing: bool = False,
        provider_instance_id: str | None = None,
        after_marked_items: bool = False,
    ) -> None:
        """
        Report the play to the music sources that may serve this user, once per account.

        A pause, stop or end of a podcast episode, or marking one (un)played, returns once the
        music sources took the report in; any other report is made in the background.

        :param media_item: The played item, whose mappings name the accounts to report to.
        :param user: The user the playback is for; None for anonymous playback.
        :param fully_played: Whether the item was played to the end.
        :param position: The last known position of the item in seconds.
        :param is_playing: Whether the item is still playing.
        :param provider_instance_id: The provider instance reporting the play of its own
            account, which then is not reported to any music source.
        :param after_marked_items: Wait per account until a running report of marked items
            is done.
        """

        async def _after_marked_items(
            music_prov: MusicProvider, report: Coroutine[Any, Any, None]
        ) -> None:
            async with self._marked_items_report_locks[music_prov.instance_id]:
                await report

        # the cached episode listing of a podcast holds the played state its music sources
        # report, so it is assembled anew from what they took in
        podcast = (
            media_item.podcast
            if not is_playing and isinstance(media_item, PodcastEpisode)
            else None
        )
        reports: list[Coroutine[Any, Any, None]] = []
        # a report of a provider's own account must not reach any other account
        targets: Iterable[tuple[MusicProvider, str]] = ()
        if not provider_instance_id:
            allowed = visible_playback_sources(self.mass, user) if user else None
            targets = self._play_report_targets(media_item, allowed)
        for music_prov, prov_item_id in targets:
            report = music_prov.on_played(
                media_type=media_item.media_type,
                prov_item_id=prov_item_id,
                fully_played=fully_played,
                position=position,
                media_item=media_item,
                is_playing=is_playing,
            )
            if after_marked_items:
                report = _after_marked_items(music_prov, report)
            if podcast:
                reports.append(report)
                continue
            # a play report is background work
            with request_priority(RequestPriority.LOW):
                self.mass.create_task(report)
        if not podcast:
            return
        with request_priority(RequestPriority.LOW):
            results = await asyncio.gather(*reports, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                self.logger.warning("Unable to report the play of %s: %s", media_item.name, result)
        await invalidate_listings(self.mass, podcast)

    async def _upsert_playlog(self, entry: dict[str, Any]) -> None:
        """
        Write a playlog row, updating the existing row for the item/user if there is one.

        Columns left out of the entry keep whatever the existing row holds, and
        `user_initiated` is sticky: once a play was explicitly user-initiated it stays that
        way for the lifetime of the row, so a later side-effect credit (an autoplay replay,
        or a track crediting its album/artist) can never demote it and drop the item out of
        the "recently played" recommendations.

        The generic `database.upsert()` cannot express either half of that: the sticky OR is
        playlog-specific, and it needs an explicit conflict target because the playlog carries
        more than one unique constraint.

        :param entry: The playlog column values to write, including all of
            `PLAYLOG_CONFLICT_KEYS`.
        """
        columns = list(entry)
        updates = [
            f"user_initiated = {DB_TABLE_MEDIA_PROGRESS}.user_initiated OR excluded.user_initiated"
            if column == "user_initiated"
            else f"{column} = excluded.{column}"
            for column in columns
            if column not in PLAYLOG_CONFLICT_KEYS
        ]
        await self.database.execute(
            f"INSERT INTO {DB_TABLE_MEDIA_PROGRESS} ({', '.join(columns)}) "
            f"VALUES ({', '.join(f':{column}' for column in columns)}) "
            f"ON CONFLICT({', '.join(PLAYLOG_CONFLICT_KEYS)}) DO UPDATE SET {', '.join(updates)}",
            entry,
        )

    async def _store_progress(
        self,
        reference: MediaItemType | ItemMapping,
        entry: dict[str, Any],
        user_ids: list[str],
        user: User | None,
        *,
        duration: int | None,
        provider_report: bool,
        timestamp_reported: bool,
    ) -> bool:
        """Store a reported progress for each user; return whether a completed play was recorded."""
        timestamp = entry["timestamp"]
        play_history_written = False
        playlog_written = False
        for user_id in user_ids:
            entry["userid"] = user_id
            stored_timestamp = await self._timestamp_to_store(
                entry,
                timestamp,
                provider_report=provider_report,
                timestamp_reported=timestamp_reported,
            )
            if stored_timestamp is None:
                continue
            entry["timestamp"] = stored_timestamp
            recorded_play = await self._record_completed_play(
                entry, duration, user_is_resolved=user is not None
            )
            await self._upsert_playlog(entry)
            play_history_written = recorded_play or play_history_written
            playlog_written = True
        await self.database.commit()
        if playlog_written:
            self._signal_playlog_updated(
                reference,
                fully_played=entry["fully_played"],
                seconds_played=entry["seconds_played"] or 0,
                userid=user.user_id if user else None,
            )
        return play_history_written

    async def _timestamp_to_store(
        self,
        entry: dict[str, Any],
        timestamp: float,
        *,
        provider_report: bool,
        timestamp_reported: bool,
    ) -> float | None:
        """Return the timestamp to store a reported progress with, None if the stored is newer."""
        if not (provider_report or timestamp_reported) or not (
            row := await self.database.get_row(
                DB_TABLE_MEDIA_PROGRESS, {key: entry[key] for key in PLAYLOG_CONFLICT_KEYS}
            )
        ):
            return timestamp
        if (
            provider_report
            and bool(row["fully_played"]) == entry["fully_played"]
            and row["seconds_played"] == entry["seconds_played"]
        ):
            # provider syncs repeat unchanged progress, which must not stamp it as just
            # played: the timestamp orders the in progress items
            return cast("float", row["timestamp"])
        if timestamp_reported and row["timestamp"] > timestamp:
            # the stored progress is newer than the one reported
            return None
        return timestamp

    async def _record_completed_play(
        self, progress: dict[str, Any], duration: int | None, *, user_is_resolved: bool
    ) -> bool:
        """Append a completed queue play or a provider's transition to completed."""
        if not user_is_resolved or not progress["fully_played"]:
            return False

        if progress["queue_id"] is None:
            if progress["user_initiated"]:
                return False
            conflict_params = {key: progress[key] for key in PLAYLOG_CONFLICT_KEYS}
            conflict_clause = " AND ".join(f"{key} = :{key}" for key in PLAYLOG_CONFLICT_KEYS)
            cursor = await self.database.execute(
                f"UPDATE {DB_TABLE_MEDIA_PROGRESS} SET fully_played = 1 "
                f"WHERE {conflict_clause} AND COALESCE(fully_played, 0) = 0",
                conflict_params,
            )
            try:
                transitioned = cursor.rowcount > 0
            finally:
                await cursor.close()
            if not transitioned:
                return False

        await self.database.execute(
            f"INSERT INTO {DB_TABLE_PLAY_HISTORY} "
            "(item_id, provider, media_type, userid, queue_id, timestamp, "
            "user_initiated, name, image, artists, duration) "
            "VALUES (:item_id, :provider, :media_type, :userid, :queue_id, :timestamp, "
            ":user_initiated, :name, :image, :artists, :duration)",
            {**progress, "duration": duration},
        )
        return True

    async def _get_playlog_user_ids(self, user: User | None) -> list[str]:
        """Return users whose playlog rows are updated by this report."""
        if user:
            return [user.user_id]
        return [user.user_id for user in await self.mass.webserver.auth.list_users()]

    def _signal_playlog_updated(
        self,
        item: MediaItemType | ItemMapping,
        *,
        fully_played: bool,
        seconds_played: int,
        userid: str | None,
    ) -> None:
        """
        Signal that the playlog entry of the given item changed.

        :param item: The item as it is keyed in the playlog.
        :param fully_played: The new fully played state of the item.
        :param seconds_played: The new resume position of the item.
        :param userid: The user the change applies to, or None for all users.
        """
        assert item.uri is not None
        self.mass.signal_event(
            EventType.PLAYLOG_UPDATED,
            object_id=item.uri,
            data=PlaylogUpdate(
                uri=item.uri,
                media_type=item.media_type,
                fully_played=fully_played,
                seconds_played=seconds_played,
                userid=userid,
            ),
        )

    async def _credit_artist_plays(
        self,
        artists: Iterable[Artist | ItemMapping],
        *,
        timestamp: float,
        user_ids: list[str],
        queue_id: str | None,
        skip_ids: set[str],
    ) -> None:
        """Credit each (library-resolvable) artist with a play, skipping skip_ids."""
        for artist in artists:
            db_artist = await self.artists.get_library_item_by_prov_id(
                artist.item_id, artist.provider
            )
            if db_artist is None:
                continue
            if db_artist.item_id in skip_ids:
                self.logger.debug("Skipping already-credited artist '%s'", db_artist.name)
                continue
            await self.database.execute(
                f"UPDATE {self.artists.db_table} SET play_count = play_count + 1, "
                f"last_played = {timestamp} WHERE item_id = {db_artist.item_id}"
            )
            self.logger.debug("Credited play for artist '%s'", db_artist.name)
            playlog_entry: dict[str, Any] = {
                "item_id": db_artist.item_id,
                "provider": "library",
                "media_type": MediaType.ARTIST.value,
                "name": db_artist.name,
                "image": serialize_to_json(db_artist.image.to_dict()) if db_artist.image else None,
                "fully_played": True,
                "seconds_played": None,
                "timestamp": timestamp,
                "queue_id": queue_id,
                "user_initiated": False,
            }
            for user_id in user_ids:
                playlog_entry["userid"] = user_id
                await self._upsert_playlog(playlog_entry)
            self._signal_playlog_updated(
                db_artist,
                fully_played=True,
                seconds_played=0,
                userid=user_ids[0] if len(user_ids) == 1 else None,
            )

    async def _credit_podcast_play(
        self,
        podcast: Podcast | ItemMapping,
        *,
        timestamp: float,
        user_ids: list[str],
        queue_id: str | None,
    ) -> None:
        """Credit the parent podcast with a play so the show surfaces in recently played."""
        # Resolve to the library item first, like _credit_artist_plays does, so an episode's
        # parent-podcast credit lands on the same library-scoped row as an explicit play of the
        # library show, instead of creating a separate provider-scoped duplicate.
        db_podcast = await self.podcasts.get_library_item_by_prov_id(
            podcast.item_id, podcast.provider
        )
        credited_podcast: Podcast | ItemMapping = db_podcast if db_podcast else podcast
        playlog_entry: dict[str, Any] = {
            "item_id": credited_podcast.item_id,
            "provider": "library" if db_podcast else podcast.provider,
            "media_type": MediaType.PODCAST.value,
            "name": credited_podcast.name,
            "image": serialize_to_json(credited_podcast.image.to_dict())
            if credited_podcast.image
            else None,
            "fully_played": True,
            "seconds_played": None,
            "timestamp": timestamp,
            "queue_id": queue_id,
            "user_initiated": False,
        }
        for user_id in user_ids:
            playlog_entry["userid"] = user_id
            await self._upsert_playlog(playlog_entry)
        self._signal_playlog_updated(
            credited_podcast,
            fully_played=True,
            seconds_played=0,
            userid=user_ids[0] if len(user_ids) == 1 else None,
        )

    async def _get_item_by_name(
        self,
        name: str,
        artist: str | None = None,
        album: str | None = None,
        media_type: MediaType | None = None,
    ) -> MediaItemType | ItemMapping | None:
        """Try to find a media item (such as a playlist) by name."""
        # Future todo: enhance this method with AI capabilities to allow typos and
        # natural language.
        searchname = name.lower()
        allowed_media_types = [
            MediaType.PLAYLIST,
            MediaType.RADIO,
            MediaType.TRACK,
            MediaType.ALBUM,
            MediaType.ARTIST,
            MediaType.AUDIOBOOK,
            MediaType.PODCAST,
        ]
        if media_type in (None, MediaType.UNKNOWN):
            media_types = allowed_media_types
        elif media_type not in allowed_media_types:
            raise InvalidDataError(
                f"{media_type} is not a supported media_type. "
                f"Supported media_types are {allowed_media_types}"
            )
        else:
            media_types = [media_type]
        library_functions = [
            self.get_controller(media_type).library_items for media_type in media_types
        ]
        # prefer (exact) lookup in the library by name
        for func in library_functions:
            result = await func(search=searchname)
            for item in result:
                # handle optional artist filter
                if (
                    artist
                    and (artists := getattr(item, "artists", None))
                    and not any(x for x in artists if x.name.lower() == artist.lower())
                ):
                    continue
                # handle optional album filter
                if (
                    album
                    and (item_album := getattr(item, "album", None))
                    and item_album.name.lower() != album.lower()
                ):
                    continue
                if searchname == item.name.lower():
                    return item
        # nothing found in the library, fallback to global search
        search_name = name
        if album and artist:
            search_name = f"{artist} - {album} - {name}"
        elif album:
            search_name = f"{album} - {name}"
        elif artist:
            search_name = f"{artist} - {name}"
        search_results = await self.search(
            search_query=search_name,
            media_types=[media_type]
            if media_type and media_type != MediaType.UNKNOWN
            else MediaType.ALL,
            limit=8,
        )
        for results in (
            search_results.tracks,
            search_results.albums,
            search_results.playlists,
            search_results.artists,
            search_results.radio,
            search_results.audiobooks,
            search_results.podcasts,
        ):
            for _item in results:
                # simply return the first item because search is already sorted by best match
                return _item
        return None

    async def _handle_verify_item_uri(self, uri: str) -> bool:
        user = get_current_user()
        allowed = visible_music_sources(self.mass, user) if user else None

        try:
            media_type, provider_instance_id_or_domain, item_id = await parse_uri(uri)
        except InvalidProviderURI, InvalidProviderID:
            return False

        # fast return for a provider uri on a music source this user may not use
        # MediaType.UNKNOWN is a plain url or local file resolved by the builtin provider,
        # not catalog content of a music service, so it must bypass the filter entirely
        # only music sources carry an access record, so the items of any other provider (the
        # live sources of a plugin or player provider) bypass it as well
        if (
            provider_instance_id_or_domain != "library"
            and media_type != MediaType.UNKNOWN
            and allowed is not None
            and not self._is_non_music_provider(provider_instance_id_or_domain)
        ):
            allowed_instance = self._resolve_allowed_provider_instance(
                provider_instance_id_or_domain, allowed
            )
            if allowed_instance is None:
                return False
            # bind the lookup to the allowed instance, so a same-domain instance outside
            # the allowed set never serves the verification
            provider_instance_id_or_domain = allowed_instance

        # verify that item itself exists
        try:
            item = await self.get_item(
                media_type=media_type,
                item_id=item_id,
                provider_instance_id_or_domain=provider_instance_id_or_domain,
                allow_update_metadata=False,  # no need trigger more methods
            )
        except MediaNotFoundError, NotImplementedError:
            # NotImplementedError: the uri has a valid format, but specifies an unknown media type
            return False

        # non library item handling, or no restriction on the music sources at all
        if provider_instance_id_or_domain != "library" or allowed is None:
            return True

        return self._item_reachable_via(item, allowed, allowed)

    def _resolve_allowed_provider_instance(
        self, provider_instance_id_or_domain: str, allowed: list[str]
    ) -> str | None:
        """Resolve a uri's provider instance id or domain against the allowed music sources."""
        if provider_instance_id_or_domain in allowed:
            return provider_instance_id_or_domain
        allowed_instances = [
            prov
            for prov in self.mass.providers
            if prov.domain == provider_instance_id_or_domain and prov.instance_id in allowed
        ]
        for prov in allowed_instances:
            if prov.available:
                return prov.instance_id
        return allowed_instances[0].instance_id if allowed_instances else None

    def _is_non_music_provider(self, provider_instance_id_or_domain: str) -> bool:
        """Return whether the instance id or domain names a provider that is no music source."""
        return any(
            prov.type != ProviderType.MUSIC
            and provider_instance_id_or_domain in (prov.instance_id, prov.domain)
            for prov in self.mass.providers
        )

    def _item_reachable_via(
        self,
        item: MediaItemType | BrowseFolder,
        allowed: list[str] | None,
        visible: list[str] | None,
    ) -> bool:
        """
        Return whether the item can be reached through one of the allowed music sources.

        :param item: The item to check.
        :param allowed: The music source instance ids that may serve playback, or None for
            no restriction.
        :param visible: The music source instance ids the user may browse, or None for no
            restriction.
        """
        if allowed is None or isinstance(item, BrowseFolder):
            return True
        if item.media_type == MediaType.UNKNOWN:
            # a plain url or local file resolved by the builtin provider, not catalog
            # content of a music service, so it bypasses the music source restriction
            return True
        if item.provider == "library" and not item.provider_mappings:
            # a genre has no source of its own: it expands to source-filtered tracks
            return True
        # only music sources carry an access record: items of any other provider (a plugin
        # such as smart_playlist, the audio sources of a player provider) stay reachable
        non_music_instances = {
            prov.instance_id for prov in self.mass.providers if prov.type != ProviderType.MUSIC
        }
        if item.provider != "library":
            if item.provider in non_music_instances:
                return True
            # the builtin provider addresses its items by domain, its mapping holds the instance
            source = next(
                (
                    mapping.provider_instance
                    for mapping in item.provider_mappings
                    if mapping.provider_domain == item.provider
                ),
                item.provider,
            )
            if visible is not None and source not in visible:
                # an item addressed on another member's private account is out of reach,
                # even when the user has an account of that same service
                return False
            return playback_instance_for(self.mass, source, allowed) is not None
        return any(
            mapping.provider_instance in non_music_instances
            or playback_instance_for(self.mass, mapping.provider_instance, allowed) is not None
            for mapping in item.provider_mappings
        )
