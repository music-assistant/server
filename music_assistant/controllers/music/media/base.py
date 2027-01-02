"""Base (ABC) MediaType specific controller."""

from __future__ import annotations

import asyncio
import logging
import random
from abc import ABCMeta, abstractmethod
from collections import defaultdict
from collections.abc import Iterable
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal, TypeVar, cast, final, overload

import aiohttp
from music_assistant_models.auth import Scope
from music_assistant_models.enums import (
    ArtistType,
    CollectionType,
    EventType,
    ExternalID,
    ImageType,
    ListingType,
    MediaType,
    ProviderFeature,
    ProviderType,
    SortDirection,
    SortField,
)
from music_assistant_models.errors import (
    InsufficientPermissions,
    InvalidDataError,
    MediaNotFoundError,
    MusicAssistantError,
    ProviderUnavailableError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)
from music_assistant_models.favorite_update import FavoriteUpdate
from music_assistant_models.helpers import create_safe_string, create_uri, get_global_cache_value
from music_assistant_models.media_items import (
    Album,
    Artist,
    Audiobook,
    AudioFormat,
    ItemMapping,
    ItemMappingSummary,
    MediaCollection,
    MediaCollectionMetadata,
    MediaItem,
    MediaItemCollection,
    MediaItemImage,
    MediaItemMetadata,
    MediaItemMetadataSummary,
    MediaItemSummaryType,
    MediaItemType,
    ProviderMapping,
    Track,
    UniqueList,
)

from music_assistant.constants import (
    CONF_PROVIDERS,
    DB_TABLE_ALBUM_ARTISTS,
    DB_TABLE_ALBUM_TRACKS,
    DB_TABLE_AUDIOBOOK_ARTISTS,
    DB_TABLE_EXTERNAL_ID_LOOKUP,
    DB_TABLE_FAVORITES,
    DB_TABLE_GENRE_MEDIA_ITEM_EXCLUSION,
    DB_TABLE_GENRE_MEDIA_ITEM_MAPPING,
    DB_TABLE_LISTENING_SESSIONS,
    DB_TABLE_MEDIA_PROGRESS,
    DB_TABLE_PLAY_HISTORY,
    DB_TABLE_PROVIDER_MAPPINGS,
    DB_TABLE_STATISTICS_HIDDEN_TRACKS,
    DB_TABLE_TRACK_ARTISTS,
    EXTERNAL_ID_PROVIDER,
    MASS_LOGGER_NAME,
)
from music_assistant.controllers.music.constants import (
    BASE_SORT_FIELD_SQL,
    CACHE_CATEGORY_EXTERNAL_IDS,
    CACHE_CATEGORY_LISTED_EXTERNAL_ITEMS,
    CACHE_CATEGORY_SEARCH_RESULTS,
    COLLECTION_COVER_COUNT,
    EXTERNAL_ID_CACHE_EXPIRATION,
    LISTED_EXTERNAL_ITEM_CACHE_EXPIRATION,
    RANDOM_SORT_FIELDS,
    RESUME_POSITION_TOLERANCE_SECONDS,
)
from music_assistant.controllers.music.helpers import (
    MIN_FTS_TERM_LENGTH,
    ResumePoint,
    is_only_source,
    mappings_within_sources,
    preferred_thumb,
    provider_mappings_from_urls,
    search_name_match_clause,
    select_resume_point,
    sibling_instance_mappings,
    usable_thumb,
)
from music_assistant.controllers.music.library_search import (
    FUZZY_ARTIST_ITEM_LIMIT,
    FUZZY_ARTIST_LIMIT,
    FUZZY_CANDIDATE_LIMIT,
    fuzzy_search_terms,
    rank_fuzzy_matches,
    trigram_match_expression,
)
from music_assistant.controllers.music.listing import (
    apply_listing,
    legacy_sort,
    resolve_listing_sort,
)
from music_assistant.controllers.music.listing_cache import (
    Listing,
    cached_listing,
    extend_listing,
)
from music_assistant.controllers.music.sorting import (
    MEDIA_TYPE_SORT_FIELDS,
    SORT_FIELD_DEFINITIONS,
    get_default_direction,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.collections import (
    CollectionPath,
    collections_changed,
    get_collection_item_id,
    get_collection_path_from_item_id,
    merge_collections,
    order_items_below,
    place_subfolders,
)
from music_assistant.helpers.compare import compare_media_item
from music_assistant.helpers.database import UNSET
from music_assistant.helpers.external_ids import (
    external_id_lookup_values,
    external_id_lookup_values_untyped,
    external_id_sort_key,
    external_item_id,
    is_valid_mbid,
    normalize_external_id,
    normalize_external_ids,
    parse_external_item_id,
)
from music_assistant.helpers.images import replace_provider_images
from music_assistant.helpers.json import json_loads, serialize_to_json
from music_assistant.helpers.provider_access import (
    exact_provider,
    has_visible_source,
    hidden_music_sources,
    visible_music_sources,
)
from music_assistant.helpers.util import guard_single_request, parse_optional_bool
from music_assistant.models.media_capabilities import MediaCatalogMixin
from music_assistant.models.music_provider import (
    PROVIDER_FETCH_ERRORS,
    MusicProvider,
    describe_sync_error,
    provider_fetch_log_level,
)
from music_assistant.providers.musicbrainz.provider import relation_urls

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        Awaitable,
        Callable,
        Collection,
        Coroutine,
        Iterator,
        Mapping,
        Sequence,
    )

    from music_assistant import MusicAssistant
    from music_assistant.providers.musicbrainz.models import (
        MusicBrainzArtist,
        MusicBrainzBarcodeRelease,
        MusicBrainzRelation,
        MusicBrainzRelease,
    )
    from music_assistant.providers.musicbrainz.provider import MusicbrainzProvider


ItemCls = TypeVar("ItemCls", bound="MediaItemType")


JSON_KEYS = (
    "artists",
    "track_album",
    "metadata",
    "provider_mappings",
    "external_ids",
    "narrators",
    "authors",
    "genre_aliases",
    "supported_mediatypes",
    "translation_params",
    "audiobook_artists",
    "access",
)

# The columns that make up a relation row, so a merge can copy it onto the target
# without relying on SELECT *: album_tracks carries a surrogate autoincrement id that
# must not be copied along.
RELATION_TABLE_COLUMNS = {
    DB_TABLE_ALBUM_ARTISTS: ("album_id", "artist_id"),
    DB_TABLE_ALBUM_TRACKS: (
        "track_id",
        "album_id",
        "disc_number",
        "track_number",
        "disc_subtitle",
    ),
    DB_TABLE_AUDIOBOOK_ARTISTS: ("audiobook_id", "artist_id"),
    DB_TABLE_TRACK_ARTISTS: ("track_id", "artist_id"),
}

# When set (task-local), per-item MEDIA_ITEM_ADDED/UPDATED events and the on_item_updated
# provider write-back are suppressed, so bulk operations (provider sync, provider cleanup)
# don't flood subscribers with one event per touched item.
SUPPRESS_MEDIA_ITEM_UPDATES: ContextVar[bool] = ContextVar(
    "SUPPRESS_MEDIA_ITEM_UPDATES", default=False
)

PROVIDER_FEATURE_BY_MEDIA_TYPE = {
    MediaType.TRACK: ProviderFeature.TRACK_BY_EXTERNAL_ID,
    MediaType.ALBUM: ProviderFeature.ALBUM_BY_EXTERNAL_ID,
    MediaType.ARTIST: ProviderFeature.ARTIST_BY_EXTERNAL_ID,
}

# external ids tried per provider before cross-provider matching falls back to a text search
MAX_EXTERNAL_ID_MATCH_LOOKUPS = 3
# expected failures of a provider lookup by external id, after which the match falls back
# to a search. On top of the fetch failures: a provider that advertises the lookup feature
# but does not implement it for this kind of id
EXTERNAL_ID_LOOKUP_ERRORS: Final[tuple[type[Exception], ...]] = (
    NotImplementedError,
    *PROVIDER_FETCH_ERRORS,
)
# a provider or MusicBrainz that could not answer a lookup, which says nothing about
# whether it has the item; a lookup reports it as one of these
TEMPORARY_LOOKUP_ERRORS: Final[tuple[type[MusicAssistantError], ...]] = (
    ProviderUnavailableError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)
# a source that timed out, or whose connection or response broke down, could not answer
# either; a lookup reports it as ResourceTemporarilyUnavailable
UNREACHABLE_SOURCE_ERRORS: Final[tuple[type[Exception], ...]] = (
    TimeoutError,
    aiohttp.ContentTypeError,
    aiohttp.ClientConnectionError,
    aiohttp.ClientPayloadError,
)
# expected failures of re-reading a library item from one of its providers. On top of the
# fetch failures: a file that can not be read from a (network) share
REFRESH_FETCH_ERRORS: Final[tuple[type[Exception], ...]] = (OSError, *PROVIDER_FETCH_ERRORS)


@dataclass(slots=True)
class LibraryItemSyncDetails:
    """
    Lightweight snapshot of a library item with just the fields the library sync needs.

    Used by the provider sync loops to detect (un)changed items without hydrating
    full MediaItem objects from the database.
    """

    item_id: int
    date_added: datetime
    provider_mappings: set[ProviderMapping]
    images: list[MediaItemImage]
    rating: float | None


@dataclass(slots=True)
class TrackSyncDetails(LibraryItemSyncDetails):
    """Lightweight sync snapshot of a library track."""

    has_album: bool
    has_artists: bool
    recording_ids: frozenset[str] = frozenset()


@dataclass(slots=True)
class AudiobookSyncDetails(LibraryItemSyncDetails):
    """Lightweight sync snapshot of a library audiobook."""

    # (artist_id, artist_type, provider_instance, provider_item_id) per linked artist mapping
    artist_links: frozenset[tuple[int, str, str, str]]
    # the plain names stored on the audiobook itself
    authors: tuple[str, ...]
    narrators: tuple[str, ...]
    fully_played: bool | None
    resume_position_ms: int | None
    resume_position_timestamp: datetime | None
    # compared without their order, which can differ per request to the provider
    collections: frozenset[MediaItemCollection] = frozenset()
    has_description: bool = False
    has_duration: bool = False

    def collections_changed(self, audiobook: Audiobook) -> bool:
        """
        Return True when an update from the provider would change the stored collections.

        :param audiobook: The audiobook as the provider currently reports it.
        """
        return collections_changed(
            self.collections,
            audiobook,
            replace_series=is_only_source(audiobook.provider, self.provider_mappings),
        )

    def resume_point_changed(self, incoming_audiobook: Audiobook) -> bool:
        """
        Return True when the provider's resume point differs from the stored one and wins.

        :param incoming_audiobook: The audiobook as the provider currently reports it.
        """
        provider_point = ResumePoint.from_item(incoming_audiobook)
        stored_point = ResumePoint.from_item(self)
        if provider_point is None or (
            stored_point is not None
            and provider_point.fully_played == stored_point.fully_played
            and abs(provider_point.position_ms - stored_point.position_ms)
            <= RESUME_POSITION_TOLERANCE_SECONDS * 1000
        ):
            return False
        return select_resume_point(provider_point, stored_point) is provider_point

    def authors_narrators_changed(self, audiobook: Audiobook) -> bool:
        """
        Return True when the provider's authors/narrators differ from the stored ones.

        :param audiobook: The audiobook as the provider currently reports it.
        """
        instance_id = audiobook.provider
        roles = (
            (ArtistType.AUTHOR, self.authors, audiobook.authors),
            (ArtistType.NARRATOR, self.narrators, audiobook.narrators),
        )
        # a provider reporting nobody does not mean the book has nobody
        covered = {artist_type.value for artist_type, _, prov_values in roles if prov_values}
        prov_ids = {
            value.item_id
            for _, _, prov_values in roles
            for value in prov_values
            if isinstance(value, Artist)
        }
        # mirrors the replacement on update: the links this provider reports, in any role,
        # as one artist may serve as author and narrator and have several ids
        reported: dict[int, tuple[str, set[str]]] = {}
        for artist_id, artist_type, inst, item_id in self.artist_links:
            if inst == instance_id:
                reported.setdefault(artist_id, (artist_type, set()))[1].add(item_id)
        if not prov_ids <= {x for _, ids in reported.values() for x in ids}:
            return True
        if any(
            not ids & prov_ids and (len(covered) == 2 or artist_type in covered)
            for artist_type, ids in reported.values()
        ):
            return True
        # plain names are shared by all providers of the book, so only a sole one owns them
        if not is_only_source(instance_id, self.provider_mappings):
            return False
        for _, stored_names, prov_values in roles:
            prov_names = tuple(value for value in prov_values if isinstance(value, str))
            if prov_names and prov_names != stored_names:
                return True
        return False


@dataclass(slots=True)
class PodcastSyncDetails(LibraryItemSyncDetails):
    """Lightweight sync snapshot of a library podcast."""

    genres: set[str]
    total_episodes: int


_RANDOM_ORDER_PRIME: Final[int] = (1 << 31) - 1


class MediaControllerBase[ItemCls: "MediaItemType"](metaclass=ABCMeta):
    """Base model for controller managing a MediaType."""

    media_type: MediaType
    item_cls: type[MediaItemType]
    summary_item_cls: type[MediaItemSummaryType]
    db_table: str
    # translation key of the message for an item none of the user's music providers has
    not_available_translation_key: str | None = None
    # the table linking the items to their artists and its column with the item's id, for the
    # types whose library search also matches on the artist
    artist_link: tuple[str, str] | None = None
    # the external id types under which an item found on a music provider is stored, on a
    # database row outside the library; what any other type finds is cached for a while
    stored_external_id_types: frozenset[ExternalID] = frozenset()

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize class."""
        self.mass = mass
        self.logger = logging.getLogger(f"{MASS_LOGGER_NAME}.music.{self.media_type.value}")
        # register (base) api handlers
        self.api_base = api_base = f"{self.media_type}s"
        self.mass.register_api_command(
            f"music/{api_base}/count", self.library_count, required_scope=Scope.LIBRARY_READ
        )
        self.mass.register_api_command(
            f"music/{api_base}/library_items",
            self.library_items,
            required_scope=Scope.LIBRARY_READ,
            allow_impersonation=True,
        )
        self.mass.register_api_command(
            f"music/{api_base}/get",
            self.get,
            required_scope=Scope.LIBRARY_READ,
            allow_impersonation=True,
        )
        self.mass.register_api_command(
            f"music/{api_base}/get_by_external_id",
            self.get_item_by_external_id,
            required_scope=Scope.LIBRARY_READ,
        )
        self.mass.register_api_command(
            f"music/{api_base}/get_collection",
            self.get_collection,
            required_scope=Scope.LIBRARY_READ,
            allow_impersonation=True,
        )
        # Backward compatibility alias - prefer the generic "get" endpoint
        self.mass.register_api_command(
            f"music/{api_base}/get_{self.media_type}",
            self.get,
            required_scope=Scope.LIBRARY_READ,
            allow_impersonation=True,
            alias=True,
        )
        self._register_update_command()
        self._register_remove_command()
        self._db_add_lock = asyncio.Lock()
        # the column list of a collection query, per summary flag; it follows the database
        # schema, so it is kept for the life of the process rather than in the cache
        self._collection_json_objects: dict[bool, str] = {}

    @property
    def translation_owner(self) -> str:
        """Return the "core.music" namespace these media controllers' translation strings live under."""
        return "core.music"

    @property
    def base_query(self) -> tuple[str, dict[str, Any]]:
        """
        Return the base SELECT query for this media type and its bound query params.

        Override in a subclass to customize the query (extra joins/columns) and/or to
        inject dynamic, parameterized filters.
        """
        query = f"""
        SELECT
            {self.db_table}.*,
            {self._external_ids_query()} AS external_ids,
            {self._favorite_query()} AS favorite,
            {self._provider_mappings_query()} AS provider_mappings
            FROM {self.db_table} """
        return query, {}

    @property
    def summary_query(self) -> tuple[str, dict[str, Any]]:
        """
        Return the slim SELECT query used for summary listings and its bound query params.

        Selects only the columns needed to build summary items. Override in a subclass
        to select additional per-type columns.
        """
        query = f"""
        SELECT
            {self._summary_base_columns()},
            {self._provider_mappings_query()} AS provider_mappings
            FROM {self.db_table} """
        return query, {}

    @final
    async def add_item_to_library(
        self,
        item: ItemCls,
        overwrite_existing: bool = False,
    ) -> ItemCls:
        """Add item to library and return the new (or updated) database item."""
        new_item = False
        # batch the many writes of an item add/update into a single commit
        async with self.mass.music.database.deferred_commit():
            # check for existing item first, outside the add lock only by its own mappings:
            # an item another task is still adding could match on other evidence
            if library_id := await self._get_library_item_by_own_mapping(item):
                # update existing item
                await self._update_library_item(library_id, item, overwrite=overwrite_existing)
            else:
                # actually add a new item in the library db
                self.mass.music.match_provider_instances(item)
                async with self._db_add_lock:
                    # Another task may have inserted the same item while this task waited.
                    if library_id := await self._get_library_item_by_match(item):
                        await self._update_library_item(
                            library_id, item, overwrite=overwrite_existing
                        )
                    else:
                        library_id = await self._add_library_item(item)
                        new_item = True
        if new_item and item.favorite is not None and item.provider != "library":
            # the state the item's own source reports, as a sync of that source would record
            # it; some providers stamp the item with their domain, the mapping names the instance
            source = next(
                (
                    mapping.provider_instance
                    for mapping in item.provider_mappings
                    if item.provider in (mapping.provider_instance, mapping.provider_domain)
                ),
                None,
            )
            if source:
                await self.mass.music.favorites.record_from_provider(
                    source, self.media_type, library_id, item.favorite
                )
        # return final library_item
        library_item = await self.get_library_item(library_id)
        if not SUPPRESS_MEDIA_ITEM_UPDATES.get():
            self.mass.signal_event(
                EventType.MEDIA_ITEM_ADDED if new_item else EventType.MEDIA_ITEM_UPDATED,
                library_item.uri,
                library_item,
            )
        return library_item

    @final
    async def update_item_in_library(
        self, item_id: str | int, update: ItemCls, overwrite: bool = False
    ) -> ItemCls:
        """Update existing library record in the library database."""
        self.mass.music.match_provider_instances(update)
        # batch the many writes of an item update into a single commit
        async with self.mass.music.database.deferred_commit():
            await self._update_library_item(item_id, update, overwrite=overwrite)
        # return the updated object
        library_item = await self.get_library_item(item_id)
        if SUPPRESS_MEDIA_ITEM_UPDATES.get():
            # during a sync the update originates from the provider itself,
            # so skip both the event and the write-back to that provider
            return library_item
        # drop cached artwork for the updated item so replaced art is served fresh
        for img in library_item.metadata.images or []:
            await self.mass.metadata.invalidate_image_cache(img.provider, img.path)
        self.mass.signal_event(
            EventType.MEDIA_ITEM_UPDATED,
            library_item.uri,
            library_item,
        )
        # notify music providers of the update so they can sync their own storage
        for prov_mapping in library_item.provider_mappings:
            if provider := self.mass.get_provider(prov_mapping.provider_instance):
                if provider.type != ProviderType.MUSIC:
                    continue
                provider = cast("MusicProvider", provider)
                await provider.on_item_updated(library_item)
        return library_item

    def check_removal_allowed(self, item: ItemCls) -> None:  # noqa: B027
        """
        Raise when the calling user may not remove the given item from the library.

        :param item: The library item about to be removed.
        """

    async def get_sources_of_items_removed_with(self, item: ItemCls) -> list[set[str]]:
        """
        Return which music sources hold the library items that are removed along with an item.

        One set of provider instance ids per removed item, with every provider that has it in
        its library. The given item itself and items in no library at all are left out.

        :param item: The library item that would be removed, together with all that depends on it.
        """
        return []

    @final
    async def remove_library_item(self, item_id: str | int, recursive: bool = True) -> None:
        """
        Remove an item from the library on behalf of the current user.

        :param item_id: The library item id of the item.
        :param recursive: Also remove the items that depend on it, such as the tracks of an album.
        :raises InsufficientPermissions: The item, or an item removed along with it, is only
            in the library of music sources of other users.
        """
        library_item = await self.get_library_item(item_id)
        await self.mass.music.check_library_removal_allowed(library_item, recursive)
        await self.remove_item_from_library(item_id, recursive)

    async def remove_item_from_library(self, item_id: str | int, recursive: bool = True) -> None:
        """Delete library record from the database."""
        db_id = int(item_id)  # ensure integer
        library_item = await self.get_library_item(db_id)
        assert library_item, f"Item does not exist: {db_id}"
        await self._delete_removed_mapping_analysis(db_id, library_item.provider_mappings, set())
        # delete item
        await self.mass.music.database.delete(
            self.db_table,
            {"item_id": db_id},
        )
        # update provider_mappings table
        await self.mass.music.database.delete(
            DB_TABLE_PROVIDER_MAPPINGS,
            {"media_type": self.media_type.value, "item_id": db_id},
        )
        # cleanup external_id_lookup table
        await self.mass.music.database.delete(
            DB_TABLE_EXTERNAL_ID_LOOKUP,
            {"media_type": self.media_type.value, "item_id": db_id},
        )
        # cleanup playlog table
        await self.mass.music.database.delete(
            DB_TABLE_MEDIA_PROGRESS,
            {
                "media_type": self.media_type.value,
                "item_id": db_id,
                "provider": "library",
            },
        )
        # cleanup the per-user favorites
        await self.mass.music.favorites.remove_item(self.media_type, db_id)
        for prov_mapping in library_item.provider_mappings:
            await self.mass.music.database.delete(
                DB_TABLE_MEDIA_PROGRESS,
                {
                    "media_type": self.media_type.value,
                    "item_id": prov_mapping.item_id,
                    "provider": prov_mapping.provider_instance,
                },
            )
            await self.mass.music.bookmarks.remove_copy(
                self.media_type, prov_mapping.provider_instance, prov_mapping.item_id
            )
        # delete genre exclusions for this media item
        await self.mass.music.database.delete(
            DB_TABLE_GENRE_MEDIA_ITEM_EXCLUSION,
            {"media_type": self.media_type.value, "media_id": db_id},
        )
        # NOTE: this does not delete any references to this item in other records,
        # this is handled/overridden in the mediatype specific controllers
        # drop cached artwork for the removed item
        for img in library_item.metadata.images or []:
            await self.mass.metadata.invalidate_image_cache(img.provider, img.path)
        if not SUPPRESS_MEDIA_ITEM_UPDATES.get():
            self.mass.signal_event(EventType.MEDIA_ITEM_DELETED, library_item.uri, library_item)
        self.logger.debug("deleted item with id %s from database", db_id)

    async def library_count(self, favorite_only: bool = False) -> int:
        """
        Return the number of items in the library.

        Restricted to the providers the current user is allowed to see when that user
        has a provider filter set.

        :param favorite_only: Only count the items the current user likes.
        """
        return await self._library_count(favorite_only)

    if TYPE_CHECKING:

        @overload
        async def library_items(
            self,
            favorite: bool | None = None,
            search: str | None = None,
            limit: int = 500,
            offset: int = 0,
            order_by: str | None = None,
            provider: str | list[str] | None = None,
            genre: int | list[int] | None = None,
            played_only: bool = False,
            *,
            sort_field: SortField | None = None,
            sort_direction: SortDirection | None = None,
            summary: bool = True,
            collapse_collections: Literal[False] = False,
            reachable_via: list[str] | None = None,
            random_seed: int | None = None,
            **kwargs: Any,
        ) -> list[ItemCls]: ...

        @overload
        async def library_items(
            self,
            favorite: bool | None = None,
            search: str | None = None,
            limit: int = 500,
            offset: int = 0,
            order_by: str | None = None,
            provider: str | list[str] | None = None,
            genre: int | list[int] | None = None,
            played_only: bool = False,
            *,
            sort_field: SortField | None = None,
            sort_direction: SortDirection | None = None,
            summary: bool = True,
            collapse_collections: Literal[True],
            reachable_via: list[str] | None = None,
            random_seed: int | None = None,
            **kwargs: Any,
        ) -> list[ItemCls] | list[ItemCls | MediaCollection[ItemCls]]: ...

        @overload
        async def library_items(
            self,
            favorite: bool | None = None,
            search: str | None = None,
            limit: int = 500,
            offset: int = 0,
            order_by: str | None = None,
            provider: str | list[str] | None = None,
            genre: int | list[int] | None = None,
            played_only: bool = False,
            *,
            sort_field: SortField | None = None,
            sort_direction: SortDirection | None = None,
            summary: bool = True,
            collapse_collections: bool,
            reachable_via: list[str] | None = None,
            random_seed: int | None = None,
            **kwargs: Any,
        ) -> list[ItemCls] | list[ItemCls | MediaCollection[ItemCls]]: ...

    async def library_items(  # noqa: PLR0913
        self,
        favorite: bool | None = None,
        search: str | None = None,
        limit: int = 500,
        offset: int = 0,
        order_by: str | None = None,
        provider: str | list[str] | None = None,
        genre: int | list[int] | None = None,
        played_only: bool = False,
        *,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        summary: bool = True,
        collapse_collections: bool = False,
        reachable_via: list[str] | None = None,
        random_seed: int | None = None,
        **kwargs: Any,
    ) -> list[ItemCls] | list[ItemCls | MediaCollection[ItemCls]]:
        """
        Get the library items for this mediatype.

        :param favorite: Only include the current user's likes (True) or dislikes (False).
        :param search: Filter by search query.
        :param limit: Maximum number of items to return.
        :param offset: Number of items to skip.
        :param random_seed: Keep random ordering stable across pages with the same seed.
        :param order_by: DEPRECATED - use sort_field and sort_direction instead.
            Legacy string-based sorting (e.g. 'sort_name', 'timestamp_added_desc').
        :param provider: Filter by provider instance ID (single string or list).
        :param genre: Filter by genre id(s).
        :param played_only: Only include items that have been played (last_played > 0).
        :param sort_field: Sort field to use.
        :param sort_direction: Sort direction, the field's default when omitted.
        :param summary: When True (default), return slim summary items containing only the
            fields needed for a list view. Set to False to get fully hydrated items.
        :param collapse_collections: Collapse available collections. Items in a collection won't
            be returned individually.
        :param reachable_via: Restrict results to items with a provider mapping reachable
            through one of these provider instance ids (OR semantics), regardless of
            whether that mapping is itself in that provider's own library. This is
            independent of `provider`, which instead requires the *matched* mapping to
            be in-library. None applies no filter; an explicit empty list, or a list
            with no currently loaded/allowed instance, returns no items.
        """
        field, direction = self.resolve_sort(sort_field, sort_direction, order_by)
        reachable_via = self._resolve_reachable_via(reachable_via)
        if reachable_via is not None and not reachable_via:
            return []
        listing_params: dict[str, Any] = {}
        items = await self.get_library_items_by_query(
            favorite=favorite,
            search=search,
            limit=limit,
            offset=offset,
            sort_field=field,
            sort_direction=direction,
            provider_filter=self._provider_filter_considering_reachability(provider, reachable_via),
            extra_query_parts=self.listing_filter(listing_params) or None,
            extra_query_params=listing_params,
            genre_ids=genre,
            played_only=played_only,
            in_library_only=True,
            summary=summary,
            collapse_collections=collapse_collections,
            reachable_via=reachable_via,
            random_seed=random_seed,
        )
        if (
            kwargs.get("_localized_fallback", True)
            and search
            and not items
            and self.media_type in (MediaType.GENRE, MediaType.PLAYLIST)
        ):
            return await self._localized_search_fallback(
                search,
                limit=limit,
                offset=offset,
                favorite=favorite,
                sort_field=sort_field,
                sort_direction=sort_direction,
                order_by=order_by,
                provider=provider,
                genre=genre,
                summary=summary,
                reachable_via=reachable_via,
                random_seed=random_seed,
            )
        return items

    def listing_filter(self, query_params: dict[str, Any]) -> list[str]:
        """
        Return the SQL conditions that narrow listings of this type for the calling user.

        For callers that build their own listing query with `get_library_items_by_query`.

        :param query_params: Query params dict; the conditions' bound params are added to it.
        """
        clause = self._listing_filter_clause(query_params)
        return [clause] if clause else []

    @final
    def resolve_sort(
        self,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        order_by: str | None = None,
        *,
        default: bool = True,
    ) -> tuple[SortField | None, SortDirection | None]:
        """
        Resolve the sort requested for a listing of this media type into its typed form.

        The deprecated ``order_by`` key only counts when no ``sort_field`` is given. Returns
        the sort field and its direction, None for the field's default direction.

        :param sort_field: The requested sort field.
        :param sort_direction: The requested sort direction.
        :param order_by: The deprecated sort key an outdated client sends.
        :param default: Sort on the listing's default field when none is requested; False
            keeps the database order.
        :raises InvalidDataError: When the field is not offered for this media type or the key
            is unknown.
        """
        if sort_field is None and order_by:
            sort_field, sort_direction = legacy_sort(order_by)
        offered_fields = MEDIA_TYPE_SORT_FIELDS[self.media_type]
        if sort_field is None:
            return (offered_fields[0], sort_direction) if default else (None, None)
        if sort_field not in offered_fields:
            raise InvalidDataError(
                f"Sort field {sort_field.value} is not supported for {self.media_type.value}"
            )
        return sort_field, sort_direction

    async def iter_library_items(
        self,
        favorite: bool | None = None,
        search: str | None = None,
        sort_field: SortField = SortField.SORT_NAME,
        sort_direction: SortDirection | None = None,
        provider: str | list[str] | None = None,
        genre: int | list[int] | None = None,
        library_items_only: bool = True,
    ) -> AsyncGenerator[ItemCls]:
        """Iterate all in-database items."""
        limit: int = 500
        offset: int = 0
        if provider is not None:
            provider_filter = provider if isinstance(provider, list) else [provider]
        else:
            provider_filter = None
        while True:
            next_items = await self.get_library_items_by_query(
                favorite=favorite,
                search=search,
                genre_ids=genre,
                limit=limit,
                offset=offset,
                sort_field=sort_field,
                sort_direction=sort_direction,
                provider_filter=provider_filter,
                in_library_only=library_items_only,
            )
            for item in next_items:
                yield item
            if len(next_items) < limit:
                break
            offset += limit

    async def get(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        allow_update_metadata: bool = True,
    ) -> ItemCls:
        """
        Return (full) details for a single media item.

        Tries to find the item in the library first, falling back to
        fetching directly from the provider if not found.

        :param item_id: The provider item id to fetch.
        :param provider_instance_id_or_domain: The provider instance id or
            domain to fetch the item from.
        :param allow_update_metadata: Schedule a metadata refresh on access.
            Set to False when fetching items in bulk (e.g. provider sync).
        :raises InvalidProviderID: The item id is no valid external item id.
        :raises MediaNotFoundError: The item is not in the library or on a music provider.
        :raises ResourceTemporarilyUnavailable: An external item was not found while a
            music provider or MusicBrainz could not answer.
        :raises RetriesExhausted: As above, after the retries ran out.
        :raises ProviderUnavailableError: As above, for a source that is unavailable.
        """
        if provider_instance_id_or_domain == EXTERNAL_ID_PROVIDER:
            return await self._get_external_item(item_id, allow_update_metadata)
        # always prefer the full library item if we have it (on a source the user may see)
        if library_item := await self.get_visible_library_item_by_prov_id(
            item_id, provider_instance_id_or_domain
        ):
            # schedule a refresh of the metadata on access of the item
            # e.g. the item is being played or opened in the UI
            if allow_update_metadata:
                assert library_item.uri is not None
                self.mass.metadata.schedule_update_metadata(library_item)
            return library_item
        if provider_instance_id_or_domain == "library":
            # a library item is either served above, or on no source the user may see
            raise MediaNotFoundError(f"{self.media_type.value} {item_id} not found in library")
        # grab full details from the provider
        return await self.get_provider_item(
            item_id,
            provider_instance_id_or_domain,
        )

    async def search(
        self,
        search_query: str,
        provider_instance_id_or_domain: str,
        limit: int = 25,
    ) -> list[ItemCls]:
        """Search database or provider with given query."""
        # create safe search string
        search_query = search_query.replace("/", " ").replace("'", "")
        if provider_instance_id_or_domain == "library":
            return await self.library_items(
                search=search_query, limit=limit, summary=False, collapse_collections=False
            )
        if not (prov := self.mass.music.get_visible_provider(provider_instance_id_or_domain)):
            return []
        if prov.type != ProviderType.MUSIC:
            return []
        prov = cast("MusicProvider", prov)
        if ProviderFeature.SEARCH not in prov.supported_features:
            return []
        if self.media_type not in prov.supported_media_types:
            return []
        searchresult = await prov.search(
            search_query,
            [self.media_type],
            limit,
        )
        match self.media_type:
            case MediaType.ARTIST:
                return cast("list[ItemCls]", searchresult.artists)
            case MediaType.ALBUM:
                return cast("list[ItemCls]", searchresult.albums)
            case MediaType.TRACK:
                return cast("list[ItemCls]", searchresult.tracks)
            case MediaType.PLAYLIST:
                return cast("list[ItemCls]", searchresult.playlists)
            case MediaType.AUDIOBOOK:
                return cast("list[ItemCls]", searchresult.audiobooks)
            case MediaType.PODCAST:
                return cast("list[ItemCls]", searchresult.podcasts)
            case MediaType.RADIO:
                return cast("list[ItemCls]", searchresult.radio)
            case _:
                return []

    @final
    async def search_library_tolerant(self, search_query: str, limit: int = 25) -> list[ItemCls]:
        """
        Search the library for items whose name comes close to the search query.

        Meant for a query the literal library search finds nothing for: a name matches with
        a spelling error, and with its numbers in digits or in words.

        :param search_query: The search query, "artist - title" for the types with artists.
        :param limit: Maximum number of items to return.
        """
        item_ids = await self._fuzzy_search_item_ids(search_query, limit)
        if not item_ids:
            return []
        items = await self.get_library_items_by_query(
            limit=len(item_ids),
            extra_query_parts=[f"{self.db_table}.item_id IN :item_ids"],
            extra_query_params={"item_ids": item_ids},
        )
        return sorted(items, key=lambda item: item_ids.index(int(item.item_id)))

    async def get_collection(
        self,
        item_id: str,
        search: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        favorite: bool | None = None,
    ) -> MediaCollection[ItemCls | MediaCollection[ItemCls]]:
        """
        Get a collection and optionally search or page its items.

        A subfolder of a folder is a collection of all items below it. It is placed among the
        folder's own items by the first of its items, or before them if their sequence in the
        folder is unknown.

        :param item_id: The collection ID.
        :param search: Only include items whose name contains this text, also those in a
            subfolder, and subfolders whose own name does.
        :param limit: Maximum number of items to return; omitted or 0 returns them all.
        :param offset: Number of items to skip.
        :param favorite: Only include the items the current user likes (True) or dislikes (False).
        """
        path = get_collection_path_from_item_id(item_id, self.mass.config.get(CONF_PROVIDERS, {}))
        query_params: dict[str, Any] = {}
        query_parts: list[str] = []
        provider_filter = self._ensure_provider_filter(None)
        if provider_filter:
            query_parts.append(
                self._provider_filter_clause(query_params, provider_filter, in_library_only=True)
            )
        query_parts.extend(self.listing_filter(query_params))
        sql_query, base_query_params = self._build_final_query(query_parts, [], summary=False)
        for key, value in base_query_params.items():
            query_params.setdefault(key, value)
        sql_query = await self._adapt_query_for_collections(
            sql_query,
            query_params,
            summary=False,
            collection=path,
            provider_filter=provider_filter,
        )
        db_rows = await self.mass.music.database.get_rows_from_query(
            sql_query, query_params, limit=0
        )
        if not db_rows:
            raise MediaNotFoundError(f"Collection {path.titles[-1]} not found.")

        hidden_sources = self._hidden_sources()
        normalized_search = create_safe_string(search or "", True, True)
        subfolders: list[MediaCollection[ItemCls]] = []
        own_items: list[ItemCls] = []
        metadata = MediaCollectionMetadata()
        collection_type = CollectionType(db_rows[0]["collection_type"])
        for db_row in db_rows:
            if db_row["type"] == "total":
                metadata = self._parse_collection_metadata(db_row, hidden_sources)
                continue
            row_items = self._parse_collection_items(db_row, hidden_sources, summary=False)
            if favorite is not None:
                row_items = UniqueList(x for x in row_items if x.favorite is favorite)
            # a subfolder found by its own name keeps all of its items
            if search and normalized_search not in create_safe_string(
                db_row["name"] or "", True, True
            ):
                row_items = UniqueList(
                    x
                    for x in row_items
                    if normalized_search in create_safe_string(x.name, True, True)
                )
            if db_row["name"] is None:
                own_items.extend(row_items)
            elif row_items:
                row_items = UniqueList(
                    order_items_below(
                        path._replace(titles=(*path.titles, db_row["name"])), row_items
                    )
                )
                subfolders.append(
                    self._parse_collection_row(
                        db_row, row_items, hidden_sources, parents=path.titles
                    )
                )
        items = UniqueList(place_subfolders(path, subfolders, own_items))
        if offset or limit:
            items = UniqueList(items[offset : offset + limit] if limit else items[offset:])
        return MediaCollection[ItemCls | MediaCollection[ItemCls]](
            item_id=item_id,
            name=path.titles[-1],
            provider="library",
            provider_mappings=set(),
            items=items,
            metadata=metadata,
            collection_type=collection_type,
        )

    async def get_library_item(self, item_id: int | str) -> ItemCls:
        """Get single library item by id."""
        db_id = int(item_id)  # ensure integer
        extra_query = f"WHERE {self.db_table}.item_id = :item_id"
        for db_item in await self.get_library_items_by_query(
            extra_query_parts=[extra_query],
            extra_query_params={"item_id": db_id},
            in_library_only=False,
        ):
            return db_item
        msg = f"{self.media_type.value} not found in library: {db_id}"
        raise MediaNotFoundError(msg)

    async def get_library_item_by_prov_id(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
    ) -> ItemCls | None:
        """Get the library item for the given provider item, if present."""
        assert item_id
        assert provider_instance_id_or_domain
        if provider_instance_id_or_domain == "library":
            try:
                return await self.get_library_item(item_id)
            except MediaNotFoundError:
                return None
        for item in await self.get_library_items_by_prov_id(
            provider_instance_id_or_domain=provider_instance_id_or_domain,
            provider_item_id=item_id,
        ):
            return item
        return None

    @final
    async def get_visible_library_item_by_prov_id(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
    ) -> ItemCls | None:
        """
        Return the library item for the provider item, if present on one of the user's sources.

        A streaming provider stamps its domain on the items it serves, so the plain lookup
        also finds a library copy that only another account of the service holds.

        :param item_id: The item id on the provider, or its library id.
        :param provider_instance_id_or_domain: The provider the id belongs to, or "library".
        """
        library_item = await self.get_library_item_by_prov_id(
            item_id, provider_instance_id_or_domain
        )
        if library_item is None or self._has_visible_source(library_item):
            return library_item
        if provider_instance_id_or_domain == "library":
            return None
        # a provider item id is not unique across rows either: the first row is hidden, but
        # another row with the same id may lie on the user's sources
        for candidate in await self.get_library_items_by_prov_id(
            provider_instance_id_or_domain=provider_instance_id_or_domain,
            provider_item_id=item_id,
        ):
            if self._has_visible_source(candidate):
                return candidate
        return None

    @final
    async def get_library_item_by_prov_mappings(
        self,
        provider_mappings: Iterable[ProviderMapping],
    ) -> ItemCls | None:
        """Get the library item for the given provider_instance."""
        # always prefer provider instance first
        for mapping in provider_mappings:
            for item in await self.get_library_items_by_prov_id(
                provider_instance=mapping.provider_instance,
                provider_item_id=mapping.item_id,
            ):
                return item
        # check by domain too, except for mappings that only exist on their own instance
        for mapping in provider_mappings:
            if mapping.is_unique:
                continue
            for item in await self.get_library_items_by_prov_id(
                provider_domain=mapping.provider_domain,
                provider_item_id=mapping.item_id,
            ):
                return item
        return None

    @final
    async def get_library_item_sync_details(
        self,
        provider_mappings: Iterable[ProviderMapping],
    ) -> LibraryItemSyncDetails | None:
        """
        Get a lightweight sync snapshot of the library item for the given provider mappings.

        Returns only the scalar columns and raw provider mapping rows the library sync
        needs for its change detection, without hydrating a full MediaItem object.
        Resolution order matches get_library_item_by_prov_mappings (instance first,
        then domain).
        """
        extra_columns, extra_joins, extra_params = await self._sync_details_query_parts(
            provider_mappings
        )
        base_sql = f"""
            SELECT
                {self.db_table}.item_id,
                {self.db_table}.timestamp_added,
                (SELECT JSON_GROUP_ARRAY(
                    json_object(
                        'item_id', pm.provider_item_id,
                        'provider_domain', pm.provider_domain,
                        'provider_instance', pm.provider_instance,
                        'available', pm.available,
                        'in_library', pm.in_library,
                        'is_unique', pm.is_unique
                    )) FROM provider_mappings pm WHERE pm.item_id = {self.db_table}.item_id
                        AND pm.media_type = '{self.media_type.value}') AS provider_mappings,
                json_extract({self.db_table}.metadata, '$.images') AS images,
                json_extract({self.db_table}.metadata, '$.rating') AS rating
                {extra_columns}
            FROM {self.db_table}
            {extra_joins}
            WHERE {self.db_table}.item_id IN (
                SELECT item_id FROM provider_mappings
                WHERE provider_mappings.media_type = '{self.media_type.value}'
                AND provider_mappings.{{prov_column}} = :prov_id
                AND provider_mappings.provider_item_id = :prov_item_id
            )
        """
        # always prefer provider instance first, then domain
        # (same resolution order as get_library_item_by_prov_mappings)
        for prov_column in ("provider_instance", "provider_domain"):
            for mapping in provider_mappings:
                if prov_column == "provider_domain" and mapping.is_unique:
                    continue
                for db_row in await self.mass.music.database.get_rows_from_query(
                    base_sql.format(prov_column=prov_column),
                    {
                        **extra_params,
                        "prov_id": getattr(mapping, prov_column),
                        "prov_item_id": mapping.item_id,
                    },
                    limit=1,
                ):
                    return self._parse_sync_details_row(db_row)
        return None

    @final
    async def get_library_items_by_external_id(
        self,
        external_id: str,
        external_id_type: ExternalID | None = None,
        *,
        limit: int | None,
    ) -> list[ItemCls]:
        """
        Get library items for the given external identifier.

        :param external_id: External identifier value to look up.
        :param external_id_type: Optional identifier type.
        :param limit: Maximum number of library items to return, or None for all matches.
        """
        if external_id_type:
            lookup_values = external_id_lookup_values(external_id_type, external_id)
        else:
            lookup_values = external_id_lookup_values_untyped(external_id)
        subquery_parts = [
            "media_type = :ext_id_media_type",
            "external_id IN :external_ids",
        ]
        query_params: dict[str, Any] = {
            "ext_id_media_type": self.media_type.value,
            "external_ids": lookup_values,
        }
        if external_id_type:
            subquery_parts.append("external_id_type = :external_id_type")
            query_params["external_id_type"] = str(external_id_type)
        subquery = (
            f"SELECT item_id FROM {DB_TABLE_EXTERNAL_ID_LOOKUP} "
            f"WHERE {' AND '.join(subquery_parts)}"
        )
        query = f"{self.db_table}.item_id IN ({subquery})"
        if limit is not None:
            limited_items = await self.get_library_items_by_query(
                limit=limit,
                extra_query_parts=[query],
                extra_query_params=query_params,
            )
            return sorted(limited_items, key=lambda item: int(item.item_id))

        all_items: list[ItemCls] = []
        offset = 0
        page_size = 500
        while page := await self.get_library_items_by_query(
            limit=page_size,
            offset=offset,
            extra_query_parts=[query],
            extra_query_params=query_params,
        ):
            all_items.extend(page)
            if len(page) < page_size:
                break
            offset += page_size
        return sorted(all_items, key=lambda item: int(item.item_id))

    @final
    async def get_library_item_by_external_id(
        self, external_id: str, external_id_type: ExternalID | None = None
    ) -> ItemCls | None:
        """Get the first library item for the given external id, if present."""
        items = await self.get_library_items_by_external_id(external_id, external_id_type, limit=1)
        return items[0] if items else None

    @final
    async def get_library_items_by_external_ids(
        self, external_ids: set[tuple[ExternalID, str]]
    ) -> list[ItemCls]:
        """Get all library items matching any of the given external identifiers."""
        result: dict[str, ItemCls] = {}
        for external_id_type, external_id in sorted(external_ids, key=external_id_sort_key):
            for item in await self.get_library_items_by_external_id(
                external_id, external_id_type, limit=None
            ):
                result.setdefault(item.item_id, item)
        return list(result.values())

    @final
    async def get_library_items_by_external_id_batch(
        self,
        external_id_type: ExternalID,
        external_ids: Iterable[str],
        in_library_only: bool = False,
        in_library_or_available: bool = False,
    ) -> dict[str, ItemCls]:
        """
        Return the library items on the user's sources that carry one of the external ids.

        All ids are looked up in one query.

        :param external_id_type: The type of the external ids.
        :param external_ids: The external ids to look up.
        :param in_library_only: Only an item with a provider mapping that is in that
            provider's library counts.
        :param in_library_or_available: Only an item in the library, or one with a copy
            available on the user's sources (such as an item stored under one of the
            stored_external_id_types), counts.
        :returns: The items by (canonical) external id; an id that several items carry names
            the first.
        """
        lookup_values = tuple(
            sorted(
                {
                    lookup_value
                    for external_id in external_ids
                    for lookup_value in external_id_lookup_values(external_id_type, external_id)
                }
            )
        )
        if not lookup_values:
            return {}
        items = await self.get_library_items_by_query(
            limit=0,
            extra_query_parts=[
                f"{self.db_table}.item_id IN (SELECT item_id "
                f"FROM {DB_TABLE_EXTERNAL_ID_LOOKUP} WHERE media_type = :ext_id_media_type "
                "AND external_id_type = :external_id_type AND external_id IN :external_ids)"
            ],
            extra_query_params={
                "ext_id_media_type": self.media_type.value,
                "external_id_type": str(external_id_type),
                "external_ids": lookup_values,
            },
            provider_filter=self._ensure_provider_filter(None),
            in_library_only=in_library_only,
        )
        found: dict[str, ItemCls] = {}
        for item in items:
            if in_library_or_available and not self._in_library_or_available(item):
                continue
            for id_type, value in item.external_ids:
                if id_type == external_id_type:
                    found.setdefault(normalize_external_id(id_type, value), item)
        return found

    @final
    async def get_library_item_by_external_ids(
        self, external_ids: set[tuple[ExternalID, str]]
    ) -> ItemCls | None:
        """Get the library item for (one of) the given external ids."""
        items = await self.get_library_items_by_external_ids(external_ids)
        return items[0] if items else None

    @final
    async def get_item_by_external_id(
        self,
        external_id: str,
        external_id_type: ExternalID | None = None,
    ) -> ItemCls | None:
        """
        Get item by external ID, querying library then active providers.

        An item a provider has under one of the stored_external_id_types is stored outside
        the library under that id, and returned as its database row.

        :param external_id: External identifier value to look up.
        :param external_id_type: Type of the identifier; only the library is searched without.
        :raises ResourceTemporarilyUnavailable: The item was not found while a music
            provider or MusicBrainz could not answer.
        :raises RetriesExhausted: As above, after the retries ran out.
        :raises ProviderUnavailableError: As above, for a source that is unavailable.
        """
        # an external id is not unique, so the first library item on the user's sources wins
        for library_item in await self.get_library_items_by_external_id(
            external_id, external_id_type, limit=None
        ):
            if not self._has_visible_source(library_item):
                continue
            # a stored find whose copies are all gone is looked up again below
            if external_id_type in self.stored_external_id_types and (
                not self._in_library_or_available(library_item)
            ):
                continue
            return library_item

        if external_id_type is None:
            return None
        if external_id_type.is_musicbrainz:
            if not is_valid_mbid(external_id):
                return None
            external_id = normalize_external_id(external_id_type, external_id)

        could_not_answer: MusicAssistantError | None = None
        try:
            if remembered := await self._remembered_external_id(external_id, external_id_type):
                return remembered
        except TEMPORARY_LOOKUP_ERRORS as err:
            # another provider may still have the item
            could_not_answer = err
        result = await self._resolve_external_id(external_id, external_id_type)
        if result is None and could_not_answer is not None:
            raise could_not_answer
        if result is not None and external_id_type in self.stored_external_id_types:
            # the stored row is what the library lookup above finds the next time
            return await self._store_external_id_find(external_id, external_id_type, result)
        if result is None or result.provider == "library":
            return result
        await self._remember_external_id(external_id, external_id_type, result)
        library_match = await self.get_visible_library_item_by_prov_id(
            result.item_id, result.provider
        )
        return library_match or result

    @final
    async def store_listed_external_item(self, item: ItemCls) -> None:
        """
        Keep the form in which an item known only by an external id is listed.

        get_listed_external_item() returns it for 30 days, so that an item a client names
        by its uri alone can be shown as it was listed, without looking it up.

        :param item: The item as it is listed, its item id built by external_item_id().
        :raises InvalidProviderID: The item id is no valid external item id.
        """
        await self.mass.cache.set(
            self._listed_external_item_cache_key(item.item_id),
            item.to_dict(),
            expiration=LISTED_EXTERNAL_ITEM_CACHE_EXPIRATION,
            provider=self.mass.music.domain,
            category=CACHE_CATEGORY_LISTED_EXTERNAL_ITEMS,
        )

    @final
    async def get_listed_external_item(self, item_id: str) -> ItemCls | None:
        """
        Return an item known only by an external id in the form it was last listed in.

        Nothing is looked up for it; None is returned for an item no listing was kept of.
        The library items it names (an artist, an album) are left out when the current user
        may not see them.

        :param item_id: Item id as external_item_id() builds it.
        :raises InvalidProviderID: The item id is no valid external item id.
        """
        listed: ItemCls | None = await self.mass.cache.get(
            self._listed_external_item_cache_key(item_id),
            provider=self.mass.music.domain,
            category=CACHE_CATEGORY_LISTED_EXTERNAL_ITEMS,
            # the listing is the only source of this form, so nothing can refresh it
            allow_bypass=False,
            base_class=self.item_cls,
        )
        if listed is None or not self._hidden_sources():
            return listed
        # the form is kept once for everyone, as the user it was listed to could see it
        return await self._without_hidden_library_items(listed)

    @final
    async def get_library_items_by_prov_id(
        self,
        provider_domain: str | None = None,
        provider_instance: str | None = None,
        provider_instance_id_or_domain: str | None = None,
        provider_item_id: str | None = None,
        provider_item_ids: list[str] | None = None,
        limit: int = 500,
        offset: int = 0,
    ) -> list[ItemCls]:
        """
        Fetch all records from library for given provider.

        :param provider_item_ids: When given, batch-match this list of provider
            item ids in a single query (the plural form of provider_item_id);
            takes precedence over provider_item_id when both are passed. An
            empty list matches nothing (distinct from None, which applies no
            item-id filter).
        """
        assert provider_instance_id_or_domain != "library"
        assert provider_domain != "library"
        assert provider_instance != "library"
        if provider_item_ids is not None and not provider_item_ids:
            return []
        subquery_parts: list[str] = []
        query_params: dict[str, Any] = {}
        if provider_instance:
            query_params = {"prov_id": provider_instance}
            subquery_parts.append("provider_mappings.provider_instance = :prov_id")
        elif provider_domain:
            query_params = {"prov_id": provider_domain}
            subquery_parts.append("provider_mappings.provider_domain = :prov_id")
        else:
            query_params = {"prov_id": provider_instance_id_or_domain}
            subquery_parts.append(
                "(provider_mappings.provider_instance = :prov_id "
                "OR provider_mappings.provider_domain = :prov_id)"
            )
        if provider_item_ids:
            placeholders = ", ".join(f":item_id_{i}" for i in range(len(provider_item_ids)))
            subquery_parts.append(f"provider_mappings.provider_item_id IN ({placeholders})")
            for i, item_id in enumerate(provider_item_ids):
                query_params[f"item_id_{i}"] = item_id
        elif provider_item_id:
            subquery_parts.append("provider_mappings.provider_item_id = :item_id")
            query_params["item_id"] = provider_item_id
        # Library item IDs are only unique within each media type.
        subquery_parts.append("provider_mappings.media_type = :media_type")
        query_params["media_type"] = self.media_type.value
        subquery = f"SELECT item_id FROM provider_mappings WHERE {' AND '.join(subquery_parts)}"
        query = f"WHERE {self.db_table}.item_id IN ({subquery})"
        return await self.get_library_items_by_query(
            limit=limit,
            offset=offset,
            extra_query_parts=[query],
            extra_query_params=query_params,
            in_library_only=False,
        )

    @final
    async def iter_library_items_by_prov_id(
        self,
        provider_instance_id_or_domain: str,
        provider_item_id: str | None = None,
    ) -> AsyncGenerator[ItemCls]:
        """Iterate all records from database for given provider."""
        limit: int = 500
        offset: int = 0
        while True:
            next_items = await self.get_library_items_by_prov_id(
                provider_instance_id_or_domain=provider_instance_id_or_domain,
                provider_item_id=provider_item_id,
                limit=limit,
                offset=offset,
            )
            for item in next_items:
                yield item
            if len(next_items) < limit:
                break
            offset += limit

    @final
    async def set_favorite(
        self, item_id: str | int, favorite: bool | None, user_ids: list[str]
    ) -> None:
        """
        Store the like, dislike or unset of the given users on a library item.

        :param item_id: The library (database) id of the item.
        :param favorite: True to like, False to dislike, None to clear the state.
        :param user_ids: The users whose state is stored.
        """
        db_id = int(item_id)  # ensure integer
        library_item = await self.get_library_item(db_id)
        # uri is always populated post-init, so it is never None here
        uri = cast("str", library_item.uri)
        await self.mass.music.favorites.set(self.media_type, db_id, favorite, user_ids)
        # cached search results carry the favorite state of the user that filled them
        await self.mass.cache.delete(
            None, category=CACHE_CATEGORY_SEARCH_RESULTS, provider=self.mass.music.domain
        )
        for user_id in user_ids:
            self.mass.signal_event(
                EventType.FAVORITE_UPDATED,
                uri,
                FavoriteUpdate(
                    uri=uri,
                    media_type=self.media_type,
                    item_id=str(db_id),
                    favorite=favorite,
                    user_id=user_id,
                ),
            )

    @guard_single_request
    @final
    async def get_provider_item(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        force_refresh: bool = False,
        fallback: ItemMapping | ItemCls | None = None,
        allow_fallback: bool = True,
        strict_provider_instance: bool = False,
    ) -> ItemCls:
        """
        Return item details for the given provider item ID.

        :param item_id: Provider item ID.
        :param provider_instance_id_or_domain: Provider instance ID or domain.
        :param force_refresh: Force a fresh provider lookup.
        :param fallback: Details to return if the provider no longer resolves the ID.
        :param allow_fallback: Allow fallback details after a provider miss.
        :param strict_provider_instance: Require this exact provider instance.
        :raises ProviderUnavailableError: No provider the user may see serves items of its own
            under this instance id or domain.
        """
        if provider_instance_id_or_domain == "library":
            return await self.get_library_item(item_id)
        provider = self.mass.music.resolve_visible_provider(
            provider_instance_id_or_domain, strict=strict_provider_instance
        )
        if not isinstance(provider, MediaCatalogMixin):
            # a metadata or player provider has no items of its own to fetch
            raise ProviderUnavailableError(f"{provider_instance_id_or_domain} is not available")
        with suppress(MediaNotFoundError):
            async with self.mass.cache.handle_refresh(force_refresh):
                if self.media_type == MediaType.PLAYLIST:
                    return cast("ItemCls", await provider.get_playlist(item_id))
                if self.media_type == MediaType.RADIO:
                    return cast("ItemCls", await provider.get_radio(item_id))
                music_prov = cast("MusicProvider", provider)
                if self.media_type == MediaType.ARTIST:
                    return cast("ItemCls", await music_prov.get_artist(item_id))
                if self.media_type == MediaType.ALBUM:
                    return cast("ItemCls", await music_prov.get_album(item_id))
                if self.media_type == MediaType.TRACK:
                    return cast("ItemCls", await music_prov.get_track(item_id))
                if self.media_type == MediaType.AUDIOBOOK:
                    return cast("ItemCls", await music_prov.get_audiobook(item_id))
                if self.media_type == MediaType.PODCAST:
                    return cast("ItemCls", await music_prov.get_podcast(item_id))
        # if we reach this point all possibilities failed and the item could not be found.
        if not allow_fallback:
            msg = (
                f"{self.media_type.value}://{item_id} not "
                f"found on provider {provider_instance_id_or_domain}"
            )
            raise MediaNotFoundError(msg)
        # There is a possibility that the (streaming) provider changed the id of the item
        # so we return the previous details (if we have any) marked as unavailable, so
        # at least we have the possibility to sort out the new id through matching logic.
        # a stored item counts only when it lies on a source the user may see
        fallback = fallback or await self.get_visible_library_item_by_prov_id(
            item_id, provider_instance_id_or_domain
        )
        if (
            fallback
            and isinstance(fallback, ItemMapping)
            and (fallback_provider := self.mass.get_provider(fallback.provider))
        ):
            # fallback is a ItemMapping, try to convert to full item
            with suppress(LookupError, TypeError, ValueError):
                return cast(
                    "ItemCls",
                    self.item_cls.from_dict(
                        {
                            **fallback.to_dict(),
                            "provider_mappings": [
                                {
                                    "item_id": fallback.item_id,
                                    "provider_domain": fallback_provider.domain,
                                    "provider_instance": fallback_provider.instance_id,
                                    "available": fallback.available,
                                }
                            ],
                        }
                    ),
                )
        if fallback:
            # simply return the fallback item
            return cast("ItemCls", fallback)
        # all options exhausted, we really can not find this item
        msg = (
            f"{self.media_type.value}://{item_id} not "
            f"found on provider {provider_instance_id_or_domain}"
        )
        raise MediaNotFoundError(msg)

    @final
    async def add_provider_mapping(
        self, item_id: str | int, provider_mapping: ProviderMapping
    ) -> None:
        """Add provider mapping to existing library item."""
        await self.add_provider_mappings(item_id, [provider_mapping])

    @final
    async def merge_library_items(
        self, target_item_id: str | int, source_item_id: str | int
    ) -> ItemCls:
        """
        Merge one library item into another and return the target item.

        The explicit target is the deterministic winner. Its current values stay authoritative
        where the normal non-overwrite model update keeps them; the source is merged as the
        incoming update. All source state is transferred before the source row is deleted.

        :param target_item_id: Library ID of the item that remains after the merge.
        :param source_item_id: Library ID of the duplicate item that is removed after transfer.
        :raises InvalidDataError: When the IDs are identical or do not belong to this media type.
        """
        target_id = int(target_item_id)
        source_id = int(source_item_id)
        if target_id == source_id:
            msg = "Cannot merge a library item into itself"
            raise InvalidDataError(msg)
        async with self._db_add_lock:
            return await self._merge_library_items_batched(target_id, source_id)

    @final
    async def add_provider_mappings(
        self, item_id: str | int, provider_mappings: Iterable[ProviderMapping]
    ) -> None:
        """
        Add provider mappings to existing library item.

        A mapping that belongs to another library item merges that item into this one.
        The copies made for the other instances of a mapping's provider count as well.

        :param item_id: The library item ID to add mappings to.
        :param provider_mappings: The provider mappings to add.
        """
        await self._add_provider_mappings(int(item_id), provider_mappings, merge_conflicts=True)

    @final
    async def add_unclaimed_provider_mappings(
        self, item_id: str | int, provider_mappings: Iterable[ProviderMapping]
    ) -> list[ProviderMapping]:
        """
        Add provider mappings to a library item, leaving out those another library item holds.

        Unlike :meth:`add_provider_mappings`, a mapping that belongs to another library item
        never merges the two items.

        :param item_id: The library item ID to add mappings to.
        :param provider_mappings: The provider mappings to add.
        :return: The mappings that were added, none of which belonged to another library item.
        """
        return await self._add_provider_mappings(
            int(item_id), provider_mappings, merge_conflicts=False
        )

    @final
    async def store_found_copies(
        self, item: ItemCls, copies: Iterable[ProviderMapping]
    ) -> list[ProviderMapping]:
        """
        Store the copies of an item found on other music sources on its database row.

        An item without a row is given one, which stays out of the user's library. A copy
        another library item holds is left out, so the two items are never merged.

        :param item: The item, as its own source lists it or as the library holds it.
        :param copies: The copies found on other music sources.
        :return: The copies the item's row holds.
        """
        copies = list(copies)
        row = item if item.provider == "library" else await self._add_outside_library(item)
        added = await self.add_unclaimed_provider_mappings(row.item_id, copies)
        # the row of an item the library already has may hold a copy already
        return [copy for copy in copies if copy in added or copy in row.provider_mappings]

    @final
    async def link_musicbrainz_mappings(
        self, db_item: ItemCls, urls: Iterable[str]
    ) -> list[ProviderMapping]:
        """
        Link a library item to the music providers MusicBrainz knows it on.

        Only providers the item has no mapping for yet are linked. A linked item that another
        library item already holds is left alone, unless MusicBrainz says that library item is
        the same one, which is then merged into this one.

        :param db_item: The library item to link.
        :param urls: The item's URLs on MusicBrainz (its URL relations).
        :return: The provider mappings that were added.
        """
        mapped_domains = {mapping.provider_domain for mapping in db_item.provider_mappings}
        candidates = await provider_mappings_from_urls(
            self.mass, urls, self.media_type, mapped_domains
        )
        verified = [
            candidate
            for candidate in candidates
            if await self._verify_musicbrainz_mapping(db_item, candidate)
        ]
        merged = [
            candidate
            for candidate in verified
            if await self._merge_musicbrainz_duplicate(db_item, candidate)
        ]
        added = merged + await self.add_unclaimed_provider_mappings(db_item.item_id, verified)
        db_item.provider_mappings.update(added)
        self.logger.debug(
            "Linked %s %s via MusicBrainz to: %s (already mapped: %s, unavailable: %s)",
            self.media_type.value,
            db_item.name,
            ", ".join(mapping.provider_domain for mapping in added) or "nothing",
            ", ".join(sorted(mapped_domains)) or "none",
            ", ".join(
                candidate.provider_domain for candidate in candidates if candidate not in verified
            )
            or "none",
        )
        return added

    @final
    async def update_provider_mapping(
        self,
        item_id: str | int,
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
        db_id = int(item_id)  # ensure integer
        library_item = await self.get_library_item(db_id)

        # find the current mapping (strictly by provider instance + provider item id)
        cur_mapping: ProviderMapping | None = None
        for mapping in library_item.provider_mappings:
            if (
                mapping.provider_instance == provider_instance_id
                and mapping.item_id == provider_item_id
            ):
                cur_mapping = mapping
                break
        if cur_mapping is None:
            msg = (
                f"Provider mapping {provider_instance_id}/{provider_item_id} "
                f"not found for item {db_id}"
            )
            raise MediaNotFoundError(msg)

        # guard against nulls for NOT NULL columns
        if available is None:
            available = UNSET
        if in_library is None:
            in_library = UNSET

        updates: dict[str, Any] = {}
        if available is not UNSET:
            updates["available"] = bool(available)
        if in_library is not UNSET:
            updates["in_library"] = bool(in_library)
        if is_unique is not UNSET:
            updates["is_unique"] = is_unique
        if url is not UNSET:
            updates["url"] = url
        if details is not UNSET:
            updates["details"] = details
        if audio_format is not UNSET:
            updates["audio_format"] = serialize_to_json(audio_format)

        if not updates:
            return

        match = {
            "media_type": self.media_type.value,
            "item_id": db_id,
            "provider_instance": provider_instance_id,
            "provider_item_id": provider_item_id,
        }
        await self.mass.music.database.update(DB_TABLE_PROVIDER_MAPPINGS, match, updates)

        # Re-fetch the updated item so the event payload reflects persisted DB state.
        updated_item = await self.get_library_item(db_id)
        self.mass.signal_event(EventType.MEDIA_ITEM_UPDATED, updated_item.uri, updated_item)

    @final
    async def remove_provider_mapping(
        self,
        item_id: str | int,
        provider_instance_id: str,
        provider_item_id: str,
        remaining_item: ItemCls | None = None,
    ) -> None:
        """
        Remove a provider mapping from a library item, and the item along with its last mapping.

        :param item_id: Library id of the item.
        :param provider_instance_id: The provider instance of the mapping.
        :param provider_item_id: The item id of the mapping on that provider.
        :param remaining_item: A remaining copy of the item, as its provider has it. When given,
            no provider is asked for details of what is left.
        """
        db_id = int(item_id)  # ensure integer
        try:
            library_item = await self.get_library_item(db_id)
        except MediaNotFoundError:
            # edge case: already deleted / race condition
            return

        remaining_mappings = {
            x
            for x in library_item.provider_mappings
            if not (x.provider_instance == provider_instance_id and x.item_id == provider_item_id)
        }
        if not remaining_mappings:
            # this was the last mapping, so remove the entire library item, which also
            # clears its provider mapping rows. Dropping those rows up front would leave
            # the item behind without any mappings if the removal itself fails.
            with suppress(MediaNotFoundError):
                await self.remove_item_from_library(db_id)
            return

        await self._delete_removed_mapping_analysis(
            db_id, library_item.provider_mappings, remaining_mappings
        )
        # update provider_mappings table
        await self.mass.music.database.delete(
            DB_TABLE_PROVIDER_MAPPINGS,
            {
                "media_type": self.media_type.value,
                "item_id": db_id,
                "provider_instance": provider_instance_id,
                "provider_item_id": provider_item_id,
            },
        )
        # cleanup playlog table
        await self.mass.music.database.delete(
            DB_TABLE_MEDIA_PROGRESS,
            {
                "media_type": self.media_type.value,
                "item_id": provider_item_id,
                "provider": provider_instance_id,
            },
        )
        await self.mass.music.bookmarks.remove_copy(
            self.media_type, provider_instance_id, provider_item_id
        )
        library_item.provider_mappings = remaining_mappings
        # if this was the last mapping for the provider instance, strip any artwork
        # that belonged to it (e.g. local file paths that are no longer resolvable)
        images_changed = not any(
            x.provider_instance == provider_instance_id for x in remaining_mappings
        ) and await self._remove_provider_images(db_id, provider_instance_id)
        # data merged in from the removed mapping (e.g. its artists) can only be told apart
        # from the rest when a single source is left, so the item is rebuilt from that one
        refreshed = len(remaining_mappings) == 1 and await self._refresh_from_provider_mapping(
            db_id, next(iter(remaining_mappings)), remaining_item
        )
        if remaining_item is None:
            await self._after_provider_mapping_removed(db_id, provider_instance_id)
        self.logger.debug(
            "removed provider_mapping %s/%s from item id %s",
            provider_instance_id,
            provider_item_id,
            db_id,
        )
        # the removed provider mapping is itself a change to the item, so always notify
        # (unless suppressed during a bulk cleanup); re-fetch first when images were
        # stripped or the item was rebuilt so the event payload stays accurate
        if not SUPPRESS_MEDIA_ITEM_UPDATES.get():
            event_item = (
                await self.get_library_item(db_id) if images_changed or refreshed else library_item
            )
            self.mass.signal_event(EventType.MEDIA_ITEM_UPDATED, event_item.uri, event_item)

    @final
    async def remove_provider_mappings(self, item_id: str | int, provider_instance_id: str) -> None:
        """Remove all provider mappings from an item."""
        db_id = int(item_id)  # ensure integer
        try:
            library_item = await self.get_library_item(db_id)
        except MediaNotFoundError:
            # edge case: already deleted / race condition, just drop any leftover rows
            await self.mass.music.database.delete(
                DB_TABLE_PROVIDER_MAPPINGS,
                {
                    "media_type": self.media_type.value,
                    "item_id": db_id,
                    "provider_instance": provider_instance_id,
                },
            )
            return

        remaining_mappings = {
            x for x in library_item.provider_mappings if x.provider_instance != provider_instance_id
        }
        if not remaining_mappings:
            # these were the last mappings, so remove the entire library item, which also
            # clears its provider mapping rows. Dropping those rows up front would leave
            # the item behind without any mappings if the removal itself fails.
            with suppress(MediaNotFoundError):
                await self.remove_item_from_library(db_id)
            return

        await self._delete_removed_mapping_analysis(
            db_id, library_item.provider_mappings, remaining_mappings
        )
        # update provider_mappings table
        await self.mass.music.database.delete(
            DB_TABLE_PROVIDER_MAPPINGS,
            {
                "media_type": self.media_type.value,
                "item_id": db_id,
                "provider_instance": provider_instance_id,
            },
        )
        for prov_mapping in library_item.provider_mappings - remaining_mappings:
            await self.mass.music.bookmarks.remove_copy(
                self.media_type, provider_instance_id, prov_mapping.item_id
            )
        library_item.provider_mappings = remaining_mappings
        # the item is kept (it still has other providers), but it may carry artwork
        # that belonged to the removed provider (e.g. local file paths that are no
        # longer resolvable), so strip those images from the stored metadata
        images_changed = await self._remove_provider_images(db_id, provider_instance_id)
        self.logger.debug(
            "removed all provider mappings for provider %s from item id %s",
            provider_instance_id,
            db_id,
        )
        # the removed provider mapping(s) are themselves a change to the item, so
        # always notify (unless suppressed during a bulk cleanup); re-fetch first when
        # images were stripped so the event payload stays accurate
        if not SUPPRESS_MEDIA_ITEM_UPDATES.get():
            event_item = await self.get_library_item(db_id) if images_changed else library_item
            self.mass.signal_event(EventType.MEDIA_ITEM_UPDATED, event_item.uri, event_item)

    @final
    async def remove_missing_provider_mappings(
        self, item_id: str | int, provider_instance_id: str
    ) -> None:
        """
        Remove the item's mappings to a provider instance that no longer has them.

        A mapping is only removed when the provider reports it as not found, and never the
        last mapping of the item. A provider that can not be reached leaves the mappings as is.

        :param item_id: The library item id.
        :param provider_instance_id: The provider instance whose mappings are checked.
        """
        db_id = int(item_id)  # ensure integer
        try:
            library_item = await self.get_library_item(db_id)
        except MediaNotFoundError:
            return
        mapping_count = len(library_item.provider_mappings)
        for mapping in library_item.provider_mappings:
            if mapping_count == 1:
                break
            if mapping.provider_instance != provider_instance_id:
                continue
            try:
                await self.get_provider_item(
                    mapping.item_id,
                    provider_instance_id,
                    allow_fallback=False,
                    strict_provider_instance=True,
                )
            except MediaNotFoundError:
                await self.remove_provider_mapping(db_id, provider_instance_id, mapping.item_id)
                mapping_count -= 1
            except REFRESH_FETCH_ERRORS as err:
                self.logger.debug(
                    "Unable to check mapping %s/%s of item id %s: %s",
                    provider_instance_id,
                    mapping.item_id,
                    db_id,
                    err,
                )

    @final
    async def remove_provider_images(
        self, item_id: str | int, provider_instance_id: str, paths: Iterable[str]
    ) -> None:
        """
        Remove the given images of a provider from a library item.

        :param item_id: The library item ID to remove images from.
        :param provider_instance_id: The provider instance the images belong to.
        :param paths: The image paths to remove.
        """
        db_id = int(item_id)  # ensure integer
        if not await self._remove_provider_images(db_id, provider_instance_id, set(paths)):
            return
        if not SUPPRESS_MEDIA_ITEM_UPDATES.get():
            item = await self.get_library_item(db_id)
            self.mass.signal_event(EventType.MEDIA_ITEM_UPDATED, item.uri, item)

    @final
    async def remove_all_provider_images(self, provider_instance_id: str) -> None:
        """
        Remove all images of a provider from the library items of this media type.

        :param provider_instance_id: The provider instance the images belong to.
        """
        query = (
            f"SELECT item_id FROM {self.db_table} WHERE EXISTS ("
            f"SELECT 1 FROM json_each({self.db_table}.metadata, '$.images') "
            "WHERE json_extract(value, '$.provider') = :provider_instance)"
        )
        params = {"provider_instance": provider_instance_id}
        for db_row in await self.mass.music.database.get_rows_from_query(query, params, limit=0):
            db_id = int(db_row["item_id"])
            if (
                await self._remove_provider_images(db_id, provider_instance_id)
                and not SUPPRESS_MEDIA_ITEM_UPDATES.get()
            ):
                item = await self.get_library_item(db_id)
                self.mass.signal_event(EventType.MEDIA_ITEM_UPDATED, item.uri, item)

    @final
    async def replace_metadata(
        self,
        item_id: str | int,
        values: Mapping[str, Any] | None = None,
        provider_images: Mapping[str, Iterable[MediaItemImage]] | None = None,
    ) -> None:
        """
        Overwrite metadata values and provider images stored for a library item.

        A library update only fills in missing values and adds images; this replaces them.

        :param item_id: The library item ID.
        :param values: Metadata field names mapped to the values that replace the stored ones.
        :param provider_images: Provider instance ids mapped to the images that replace
            the images stored for that provider (an empty iterable removes them).
        """
        db_id = int(item_id)  # ensure integer
        metadata = await self._get_stored_metadata(db_id)
        images = list(metadata.images or [])
        for provider_instance_id, given in (provider_images or {}).items():
            new_images = list(given)
            if [img for img in images if img.provider == provider_instance_id] != new_images:
                images = [img for img in images if img.provider != provider_instance_id]
                images.extend(new_images)
        updated = replace(metadata, **(values or {}), images=UniqueList(images) or None)
        if updated == metadata:
            return
        await self.mass.music.database.update(
            self.db_table,
            {"item_id": db_id},
            {"metadata": serialize_to_json(updated)},
        )
        if not SUPPRESS_MEDIA_ITEM_UPDATES.get():
            item = await self.get_library_item(db_id)
            self.mass.signal_event(EventType.MEDIA_ITEM_UPDATED, item.uri, item)

    @final
    async def replace_provider_images(
        self,
        item_id: str | int,
        provider_ids: Collection[str],
        images: Iterable[MediaItemImage],
    ) -> None:
        """
        Swap a provider's images stored for a library item for the ones it supplies now.

        Only the image types in the given images are swapped, in the place of the stored ones,
        so the item keeps showing the provider's image where it did. Images of other
        providers and of other types stay.

        :param item_id: The library item ID.
        :param provider_ids: The ids the provider's images are tagged with.
        :param images: The images the provider supplies now.
        """
        db_id = int(item_id)  # ensure integer
        metadata = await self._get_stored_metadata(db_id)
        new_images = replace_provider_images(metadata.images or [], provider_ids, images)
        if new_images is None:
            return
        metadata.images = new_images or None
        await self.mass.music.database.update(
            self.db_table,
            {"item_id": db_id},
            {"metadata": serialize_to_json(metadata)},
        )
        if not SUPPRESS_MEDIA_ITEM_UPDATES.get():
            item = await self.get_library_item(db_id)
            self.mass.signal_event(EventType.MEDIA_ITEM_UPDATED, item.uri, item)

    @final
    async def set_provider_mappings(
        self,
        item_id: str | int,
        provider_mappings: Iterable[ProviderMapping],
        overwrite: bool = False,
    ) -> None:
        """
        Update the provider_mappings table for the media item.

        An empty set of mappings never clears the stored rows: an item without any
        mapping can not be played or resolved. A mapping another library item holds
        stays with that item: only a library merge moves mappings between items.
        """
        db_id = int(item_id)  # ensure integer
        prov_map_objs: list[dict[str, Any]] = []
        for provider_mapping in provider_mappings:
            prov_map_obj = {
                "media_type": self.media_type.value,
                "item_id": db_id,
                "provider_domain": provider_mapping.provider_domain,
                "provider_instance": provider_mapping.provider_instance,
                "provider_item_id": provider_mapping.item_id,
                "available": provider_mapping.available,
                "audio_format": serialize_to_json(provider_mapping.audio_format),
            }
            for key in ("url", "details", "in_library", "is_unique"):
                if (value := getattr(provider_mapping, key, None)) is not None:
                    prov_map_obj[key] = value
            prov_map_objs.append(prov_map_obj)
        if not prov_map_objs:
            if overwrite:
                # a caller asking to replace all mappings with none is a bug,
                # so keep the stored rows and make the attempt visible
                self.logger.warning(
                    "Ignoring request to clear all provider mappings of %s item id %s",
                    self.media_type.value,
                    db_id,
                )
            return
        if overwrite:
            # on overwrite, clear the provider_mappings table first
            # this is done for filesystem provider changing the path (and thus item_id)
            await self.mass.music.database.delete(
                DB_TABLE_PROVIDER_MAPPINGS,
                {"media_type": self.media_type.value, "item_id": db_id},
            )
        untouched = await self.mass.music.database.upsert_many(
            DB_TABLE_PROVIDER_MAPPINGS, prov_map_objs, immutable=("item_id",)
        )
        if untouched:
            self.logger.debug(
                "Skipped %s provider mapping(s) for %s item id %s: held by another library item",
                untouched,
                self.media_type.value,
                db_id,
            )

    @final
    async def set_external_ids(
        self,
        item_id: str | int,
        external_ids: Iterable[tuple[ExternalID, str]],
    ) -> None:
        """
        Update the external_id_lookup table rows for the media item.

        An empty set never clears the stored rows: identifiers are the strongest
        evidence available when matching an item across providers.
        """
        db_id = int(item_id)  # ensure integer
        if not (external_ids := normalize_external_ids(external_ids)):
            return
        await self.mass.music.database.delete(
            DB_TABLE_EXTERNAL_ID_LOOKUP,
            {"media_type": self.media_type.value, "item_id": db_id},
        )
        await self.mass.music.database.upsert_many(
            DB_TABLE_EXTERNAL_ID_LOOKUP,
            [
                {
                    "media_type": self.media_type.value,
                    "external_id_type": external_id_type,
                    "external_id": external_id,
                    "item_id": db_id,
                }
                for external_id_type, external_id in external_ids
            ],
        )

    @final
    async def remove_external_ids(
        self, item_id: str | int, external_ids: Iterable[tuple[ExternalID, str]]
    ) -> None:
        """
        Remove external ids from a library item, which may leave it without any.

        :param item_id: Library id of the item.
        :param external_ids: The external ids to remove; one the item does not have is ignored.
        """
        async with self.mass.music.database.deferred_commit():
            for external_id_type, external_id in normalize_external_ids(external_ids):
                await self.mass.music.database.delete(
                    DB_TABLE_EXTERNAL_ID_LOOKUP,
                    {
                        "media_type": self.media_type.value,
                        "item_id": int(item_id),
                        "external_id_type": external_id_type.value,
                        "external_id": external_id,
                    },
                )

    @abstractmethod
    async def match_providers(self, db_item: ItemCls) -> None:
        """
        Try to find match on all (streaming) providers for the provided (database) item.

        This is used to link objects of different providers/qualities together.
        """

    if TYPE_CHECKING:

        @overload
        async def get_library_items_by_query(
            self,
            favorite: bool | None = None,
            search: str | None = None,
            limit: int = 500,
            offset: int = 0,
            sort_field: SortField | None = None,
            sort_direction: SortDirection | None = None,
            provider_filter: list[str] | None = None,
            extra_query_parts: list[str] | None = None,
            extra_query_params: dict[str, Any] | None = None,
            extra_join_parts: list[str] | None = None,
            genre_ids: int | list[int] | None = None,
            played_only: bool = False,
            in_library_only: bool = False,
            summary: bool = False,
            *,
            collapse_collections: Literal[True],
            reachable_via: list[str] | None = None,
            random_seed: int | None = None,
        ) -> list[ItemCls | MediaCollection[ItemCls]]: ...

        @overload
        async def get_library_items_by_query(
            self,
            favorite: bool | None = None,
            search: str | None = None,
            limit: int = 500,
            offset: int = 0,
            sort_field: SortField | None = None,
            sort_direction: SortDirection | None = None,
            provider_filter: list[str] | None = None,
            extra_query_parts: list[str] | None = None,
            extra_query_params: dict[str, Any] | None = None,
            extra_join_parts: list[str] | None = None,
            genre_ids: int | list[int] | None = None,
            played_only: bool = False,
            in_library_only: bool = False,
            summary: bool = False,
            *,
            collapse_collections: Literal[False] = False,
            reachable_via: list[str] | None = None,
            random_seed: int | None = None,
        ) -> list[ItemCls]: ...

        @overload
        async def get_library_items_by_query(
            self,
            favorite: bool | None = None,
            search: str | None = None,
            limit: int = 500,
            offset: int = 0,
            sort_field: SortField | None = None,
            sort_direction: SortDirection | None = None,
            provider_filter: list[str] | None = None,
            extra_query_parts: list[str] | None = None,
            extra_query_params: dict[str, Any] | None = None,
            extra_join_parts: list[str] | None = None,
            genre_ids: int | list[int] | None = None,
            played_only: bool = False,
            in_library_only: bool = False,
            summary: bool = False,
            *,
            collapse_collections: bool,
            reachable_via: list[str] | None = None,
            random_seed: int | None = None,
        ) -> list[ItemCls] | list[ItemCls | MediaCollection[ItemCls]]: ...

    @final
    async def get_library_items_by_query(  # noqa: PLR0913
        self,
        favorite: bool | None = None,
        search: str | None = None,
        limit: int = 500,
        offset: int = 0,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        provider_filter: list[str] | None = None,
        extra_query_parts: list[str] | None = None,
        extra_query_params: dict[str, Any] | None = None,
        extra_join_parts: list[str] | None = None,
        genre_ids: int | list[int] | None = None,
        played_only: bool = False,
        in_library_only: bool = False,
        summary: bool = False,
        *,
        collapse_collections: bool = False,
        reachable_via: list[str] | None = None,
        random_seed: int | None = None,
    ) -> list[ItemCls] | list[ItemCls | MediaCollection[ItemCls]]:
        """
        Fetch MediaItem records from database by building the query.

        :param favorite: Only include the calling user's likes (True) or dislikes (False).
        :param search: Filter by search query.
        :param limit: Maximum number of items to return.
        :param offset: Number of items to skip.
        :param random_seed: Keep random ordering stable across pages with the same seed.
        :param sort_field: The sort field; None keeps the database order.
        :param sort_direction: The sort direction, the field's default when None.
        :param provider_filter: Only include items with a provider mapping on one of these
            provider instance ids.
        :param extra_query_parts: Extra WHERE conditions.
        :param extra_query_params: Bound parameters of the extra conditions and joins.
        :param extra_join_parts: Extra JOIN clauses.
        :param genre_ids: Filter by genre id(s).
        :param played_only: Only include items that have been played.
        :param in_library_only: Only include items with a provider mapping that is in that
            provider's library.
        :param summary: Return slim summary items with only the fields of a list view instead
            of fully hydrated items.
        :param collapse_collections: Return the items of a collection as one MediaCollection
            instead of individually.
        :param reachable_via: Restrict results to items with a provider mapping reachable
            through one of these provider instance ids, see ``library_items``.
        """
        query_params = dict(extra_query_params) if extra_query_params else {}
        query_parts: list[str] = list(extra_query_parts) if extra_query_parts else []
        join_parts: list[str] = list(extra_join_parts) if extra_join_parts else []
        search = self._preprocess_search(search)
        genre_ids = self._preprocess_genre_ids(genre_ids)
        # create special performant random query
        if sort_field in RANDOM_SORT_FIELDS and not collapse_collections:
            self._apply_random_subquery(
                query_parts=query_parts,
                query_params=query_params,
                join_parts=join_parts,
                favorite=favorite,
                search=search if not collapse_collections else None,
                genre_ids=genre_ids,
                provider_filter=provider_filter,
                played_only=played_only,
                limit=limit,
                offset=offset,
                in_library_only=in_library_only,
                reachable_via=reachable_via,
                sort_field=sort_field,
                random_seed=random_seed,
            )
        else:
            # apply filters
            self._apply_filters(
                query_parts=query_parts,
                query_params=query_params,
                favorite=favorite,
                search=search if not collapse_collections else None,
                genre_ids=genre_ids,
                provider_filter=provider_filter,
                played_only=played_only,
                in_library_only=in_library_only,
                reachable_via=reachable_via,
            )
        # build and execute final query
        sql_query, base_query_params = self._build_final_query(
            query_parts,
            join_parts,
            sort_field,
            sort_direction,
            summary=summary,
            random_seed=random_seed,
        )
        # base query params act as defaults: callers may override them via extra_query_params
        for key, value in base_query_params.items():
            query_params.setdefault(key, value)

        if collapse_collections:
            if search:
                query_params["search"] = f"%{search}%"
            # the metadata of a collection ignores the filters that only narrow the view
            scope_query = None
            if favorite is not None or played_only or genre_ids:
                scope_parts = list(extra_query_parts) if extra_query_parts else []
                self._apply_filters(
                    query_parts=scope_parts,
                    query_params=query_params,
                    favorite=None,
                    search=None,
                    genre_ids=None,
                    provider_filter=provider_filter,
                    in_library_only=in_library_only,
                    reachable_via=reachable_via,
                )
                scope_query, _ = self._build_final_query(scope_parts, join_parts, summary=summary)
            sql_query = await self._adapt_query_for_collections(
                sql_query,
                query_params,
                summary=summary,
                sort_field=sort_field,
                sort_direction=sort_direction,
                search=search,
                random_seed=random_seed,
                scope_query=scope_query,
                provider_filter=provider_filter,
            )

        db_rows = await self.mass.music.database.get_rows_from_query(
            sql_query, query_params, limit=limit, offset=offset
        )
        hidden_sources = self._hidden_sources()
        if collapse_collections:
            items: list[ItemCls | MediaCollection[ItemCls]] = []
            for db_row in db_rows:
                if db_row["type"] == "single":
                    items.append(
                        self._parse_collapsed_item(db_row["media_data"], hidden_sources, summary)
                    )
                elif db_row["type"] == "collection":
                    row_items = self._parse_collection_items(db_row, hidden_sources, summary)
                    items.append(self._parse_collection_row(db_row, row_items, hidden_sources))
            return items
        if summary:
            return [
                cast("ItemCls", self._parse_summary_row(db_row, hidden_sources))
                for db_row in db_rows
            ]
        return [
            cast("ItemCls", self.item_cls.from_dict(self._parse_db_row(db_row, hidden_sources)))
            for db_row in db_rows
        ]

    async def get_library_items_count_by_query(
        self,
        favorite: bool | None = None,
        search: str | None = None,
        provider_filter: list[str] | None = None,
        extra_query_parts: list[str] | None = None,
        extra_query_params: dict[str, Any] | None = None,
        extra_join_parts: list[str] | None = None,
        genre_ids: int | list[int] | None = None,
        played_only: bool = False,
        in_library_only: bool = False,
        *,
        reachable_via: list[str] | None = None,
    ) -> int:
        """
        Return the number of library items matching the listing filters.

        :param favorite: Only include the calling user's likes or dislikes.
        :param search: Filter by the same normalized listing search.
        :param provider_filter: Restrict to items mapped to these provider instances.
        :param extra_query_parts: Additional listing-specific WHERE conditions.
        :param extra_query_params: Bound values for the additional conditions.
        :param extra_join_parts: Additional joins used by the listing query.
        :param genre_ids: Restrict to items mapped to these genres.
        :param played_only: Restrict to items with a play history.
        :param in_library_only: Require an in-library provider mapping.
        :param reachable_via: Restrict to items playable through these providers.
        """
        query_params = dict(extra_query_params) if extra_query_params else {}
        query_parts = list(extra_query_parts) if extra_query_parts else []
        join_parts = list(extra_join_parts) if extra_join_parts else []
        self._apply_filters(
            query_parts=query_parts,
            query_params=query_params,
            favorite=favorite,
            search=self._preprocess_search(search),
            genre_ids=self._preprocess_genre_ids(genre_ids),
            provider_filter=provider_filter,
            played_only=played_only,
            in_library_only=in_library_only,
            reachable_via=reachable_via,
        )
        sql_query = f"SELECT DISTINCT {self.db_table}.item_id FROM {self.db_table}"
        if join_parts:
            sql_query += f" {' '.join(join_parts)}"
        if query_parts:
            sql_query += f" WHERE {' AND '.join(self._clean_query_parts(query_parts))}"
        return await self.mass.music.database.get_count_from_query(sql_query, query_params)

    def _register_update_command(self) -> None:
        """
        Register the API command that updates a library item.

        Only a library manager may use it; a controller that checks the caller itself may
        override this to register its own handler.
        """
        self.mass.register_api_command(
            f"music/{self.api_base}/update",
            self.update_item_in_library,
            required_scope=Scope.LIBRARY_MANAGE,
        )

    def _register_remove_command(self) -> None:
        """
        Register the API command that removes a library item.

        A controller of items that no music source holds may override this to register its own
        handler.
        """
        self.mass.register_api_command(
            f"music/{self.api_base}/remove",
            self.remove_library_item,
            required_scope=Scope.LIBRARY_MANAGE,
        )

    @final
    async def _get_library_item_by_match(self, item: ItemCls | ItemMapping) -> int | None:
        if (library_id := await self._get_library_item_by_own_mapping(item)) is not None:
            return library_id
        # fetch candidates per external id (best identifier first) and stop at the
        # first verified match; external identifiers may be reused, so verify
        # every candidate before accepting it
        seen_item_ids: set[str] = set()
        for external_id_type, external_id in sorted(item.external_ids, key=external_id_sort_key):
            for cur_item in await self.get_library_items_by_external_id(
                external_id, external_id_type, limit=None
            ):
                if cur_item.item_id in seen_item_ids:
                    continue
                seen_item_ids.add(cur_item.item_id)
                if await self._confirm_library_candidate(cur_item, item):
                    return int(cur_item.item_id)
        # search by normalized exact name match
        query = (
            f"{self.db_table}.search_name IN :search_names "
            f"OR {self.db_table}.search_sort_name = :search_sort_name"
        )
        query_params = {
            "search_names": self._library_match_names(item),
            "search_sort_name": create_safe_string(item.sort_name or "", True, True),
        }
        for db_item in await self.get_library_items_by_query(
            extra_query_parts=[query], extra_query_params=query_params
        ):
            if await self._confirm_library_candidate(db_item, item):
                return int(db_item.item_id)
        return None

    @final
    async def _get_library_item_by_own_mapping(self, item: ItemCls | ItemMapping) -> int | None:
        """Return the library id of the item itself by its id or provider mappings, else None."""
        if item.provider == "library":
            return int(item.item_id)
        # search by provider mappings if item is ItemMapping
        if isinstance(item, ItemMapping):
            if cur_item := await self.get_library_item_by_prov_id(item.item_id, item.provider):
                return int(cur_item.item_id)

        # for all other items that are MediaItemType, check provider_mappings if it exists
        provider_mappings = getattr(item, "provider_mappings", None)
        if provider_mappings:
            if cur_item := await self.get_library_item_by_prov_mappings(provider_mappings):
                return int(cur_item.item_id)
        return None

    def _library_match_names(self, item: ItemCls | ItemMapping) -> list[str]:
        """
        Return the normalized names a library row for this item may be stored under.

        Override in a subclass when a media type's title carries formatting that the
        stored name keeps but its identity comparison ignores.
        """
        return [create_safe_string(item.name, True, True)]

    async def _confirm_library_candidate(
        self, db_item: ItemCls, item: ItemCls | ItemMapping
    ) -> bool:
        """
        Return True if a library candidate is the same item as the one being added.

        Override in a subclass to confirm a candidate that the items' own metadata
        cannot decide on with additional evidence.

        :param db_item: Existing library item that matched on an external id or name.
        :param item: The (provider) item that is being added to the library.
        """
        return bool(compare_media_item(db_item, item, True))

    async def _verify_musicbrainz_mapping(self, db_item: ItemCls, mapping: ProviderMapping) -> bool:
        """
        Return True if a provider mapping MusicBrainz links to may be added to a library item.

        Override in a subclass when a provider's links need checking against the provider
        before they are trusted.

        :param db_item: The library item the mapping would be added to.
        :param mapping: The candidate mapping, built from a MusicBrainz URL relation.
        """
        return True

    def _is_musicbrainz_duplicate(self, db_item: ItemCls, holder: ItemCls) -> bool:
        """
        Return True if another library item holding a linked provider item is the same item.

        Override in a subclass whose MusicBrainz identity tells two library items apart.

        :param db_item: The library item being linked.
        :param holder: The other library item that holds the linked provider item.
        """
        return False

    async def _merge_musicbrainz_duplicate(
        self, db_item: ItemCls, mapping: ProviderMapping
    ) -> bool:
        """Merge the library item holding a linked mapping into the item if it is the same."""
        holder = await self.get_library_item_by_prov_id(mapping.item_id, mapping.provider_instance)
        if (
            holder is None
            or int(holder.item_id) == int(db_item.item_id)
            or not self._is_musicbrainz_duplicate(db_item, holder)
        ):
            return False
        self.logger.debug(
            "Merging %s item id %s into item id %s: MusicBrainz links both to %s/%s",
            self.media_type.value,
            holder.item_id,
            db_item.item_id,
            mapping.provider_domain,
            mapping.item_id,
        )
        merged_item = await self.merge_library_items(db_item.item_id, holder.item_id)
        db_item.provider_mappings.update(merged_item.provider_mappings)
        db_item.date_added = merged_item.date_added
        return True

    def _musicbrainz_link_provider(self) -> MusicbrainzProvider | None:
        """Return the MusicBrainz provider when it is loaded and linking through it is enabled."""
        if not self.mass.metadata.link_providers_via_musicbrainz:
            return None
        return self.mass.metadata.musicbrainz

    @final
    async def _link_musicbrainz_entity(
        self,
        db_item: ItemCls,
        resolve: Callable[
            [],
            Coroutine[
                Any, Any, MusicBrainzArtist | MusicBrainzRelease | MusicBrainzBarcodeRelease | None
            ],
        ],
    ) -> set[str]:
        """
        Link a library item to the providers MusicBrainz knows it on, before any is searched.

        :param db_item: The library item under match.
        :param resolve: Starts the MusicBrainz lookup identifying the item.
        :return: The provider domains linked, for the search to skip.
        """
        try:
            if (entity := await resolve()) is None:
                return set()
            added = await self.link_musicbrainz_mappings(db_item, relation_urls(entity.relations))
        except (MusicAssistantError, aiohttp.ClientError, TimeoutError) as err:
            # the search legs can still find the providers, so MusicBrainz trouble only
            # costs the shortcut
            self.logger.warning(
                "Error linking %s %s through MusicBrainz: %s",
                self.media_type.value,
                db_item.name,
                err,
                exc_info=err if self.logger.isEnabledFor(logging.DEBUG) else None,
            )
            return set()
        return {mapping.provider_domain for mapping in added}

    @final
    async def _get_external_item(self, item_id: str, allow_update_metadata: bool) -> ItemCls:
        """
        Return the item an external item id names, from the library or a music provider.

        :param item_id: Item id as external_item_id() builds it.
        :param allow_update_metadata: Schedule a metadata refresh of a library item.
        :raises InvalidProviderID: The item id is no valid external item id.
        :raises MediaNotFoundError: The item is not in the library or on a music provider.
        :raises MusicAssistantError: One of TEMPORARY_LOOKUP_ERRORS, when the item was not
            found while a music provider or MusicBrainz could not answer.
        """
        external_id_type, external_id = parse_external_item_id(item_id)
        item = await self.get_item_by_external_id(external_id, external_id_type)
        if item is None:
            msg = f"{self.media_type.value} {item_id} is not available on any music provider"
            raise MediaNotFoundError(
                msg,
                translation_key=self.not_available_translation_key,
                translation_owner=self.translation_owner,
            )
        if allow_update_metadata and item.provider == "library":
            self.mass.metadata.schedule_update_metadata(item)
        return item

    async def _resolve_external_id(
        self, external_id: str, external_id_type: ExternalID
    ) -> ItemCls | None:
        """
        Return the item an external id names on one of the user's music providers, if any.

        Override in a subclass to give an id type a route of its own.

        :param external_id: The external identifier.
        :param external_id_type: Type of the identifier.
        :raises MusicAssistantError: One of TEMPORARY_LOOKUP_ERRORS, when the item was not
            found while a music provider or MusicBrainz could not answer.
        """
        return await self._provider_item_by_external_id(external_id, external_id_type)

    @final
    async def _provider_item_by_external_id(
        self,
        external_id: str,
        external_id_type: ExternalID,
        accept: Callable[[ItemCls], bool] | None = None,
        fetch: Callable[[ItemCls], Awaitable[ItemCls | None]] | None = None,
    ) -> ItemCls | None:
        """
        Return the item the first of the user's music providers finds by an external id.

        :param external_id: The external identifier.
        :param external_id_type: Type of the identifier.
        :param accept: Tells whether a provider's answer is the item looked for; every answer
            is when omitted.
        :param fetch: Fetches the item to hand out for an accepted answer; a provider whose
            answer it can not fetch is passed over. The answer itself is handed out when
            omitted.
        :raises MusicAssistantError: One of TEMPORARY_LOOKUP_ERRORS, when no provider has
            the item while one of them could not answer.
        """
        if (feature := PROVIDER_FEATURE_BY_MEDIA_TYPE.get(self.media_type)) is None:
            return None
        could_not_answer: MusicAssistantError | None = None
        # each provider keeps its answer, a "not found" included, so an id no provider has costs
        # no request the next time; a provider that could not answer raises and is asked again
        for prov in self.mass.music.providers:
            if feature not in prov.supported_features:
                continue
            try:
                result: ItemCls | None = None
                match self.media_type:
                    case MediaType.TRACK:
                        result = cast(
                            "ItemCls | None",
                            await prov.get_track_by_external_id(external_id, external_id_type),
                        )
                    case MediaType.ALBUM:
                        result = cast(
                            "ItemCls | None",
                            await prov.get_album_by_external_id(external_id, external_id_type),
                        )
                    case MediaType.ARTIST:
                        result = cast(
                            "ItemCls | None",
                            await prov.get_artist_by_external_id(external_id, external_id_type),
                        )
                if result and accept is not None and not accept(result):
                    result = None
                if result and fetch is not None:
                    result = await fetch(result)
            except EXTERNAL_ID_LOOKUP_ERRORS as err:
                # one provider's trouble must not keep the others from being asked
                self.logger.debug(
                    "External ID lookup on provider %s (%s) failed: %s",
                    prov.instance_id,
                    prov.domain,
                    err,
                )
                if unanswered := self._unanswered_lookup_error(err, prov.name):
                    could_not_answer = unanswered
                continue
            if result:
                return result
        if could_not_answer is not None:
            raise could_not_answer
        return None

    @final
    async def _remembered_external_id(
        self, external_id: str, external_id_type: ExternalID
    ) -> ItemCls | None:
        """
        Return the item an external id was found as before, on a source the user may see.

        :param external_id: The external identifier.
        :param external_id_type: Type of the identifier.
        :raises MusicAssistantError: One of TEMPORARY_LOOKUP_ERRORS, when the provider
            could not hand the item over; what was found before stays kept.
        """
        cache_key = self._external_id_cache_key(external_id, external_id_type)
        found = await self.mass.cache.get(
            cache_key, provider=self.mass.music.domain, category=CACHE_CATEGORY_EXTERNAL_IDS
        )
        if not found:
            return None
        # what is kept names the service, not an account, so it is served through an account
        # of that service the user may see; without one the lookup runs for this user's sources
        provider = self.mass.music.get_visible_provider(found["provider_domain"])
        if provider is None:
            return None
        if library_item := await self.get_visible_library_item_by_prov_id(
            found["item_id"], found["provider_domain"]
        ):
            return library_item
        try:
            return await self.get_provider_item(
                found["item_id"],
                provider.instance_id,
                allow_fallback=False,
                strict_provider_instance=True,
            )
        except MediaNotFoundError:
            # the service no longer has the item, so the id is looked up again
            await self.mass.cache.delete(
                cache_key, category=CACHE_CATEGORY_EXTERNAL_IDS, provider=self.mass.music.domain
            )
        except EXTERNAL_ID_LOOKUP_ERRORS as err:
            self.logger.debug(
                "%s %s could not be fetched from %s: %s",
                self.media_type.value,
                found["item_id"],
                provider.instance_id,
                err,
            )
            if unanswered := self._unanswered_lookup_error(err, provider.name):
                raise unanswered
        return None

    @final
    async def _remember_external_id(
        self, external_id: str, external_id_type: ExternalID, item: ItemCls
    ) -> None:
        """
        Keep which item on a music service an external id was found as.

        :param external_id: The external identifier.
        :param external_id_type: Type of the identifier.
        :param item: The item as the music provider serves it, or its database row.
        """
        hidden = self._hidden_sources()
        # a streaming catalogue id is the same for every account of a service, so the service
        # and the id are kept rather than the account the item was found through; a database
        # row is kept as one of its copies the user may play
        for mapping in item.provider_mappings:
            if item.provider == "library":
                if not mapping.available or mapping.provider_instance in hidden:
                    continue
            elif mapping.item_id != item.item_id:
                continue
            await self.mass.cache.set(
                self._external_id_cache_key(external_id, external_id_type),
                {"provider_domain": mapping.provider_domain, "item_id": mapping.item_id},
                expiration=EXTERNAL_ID_CACHE_EXPIRATION,
                provider=self.mass.music.domain,
                category=CACHE_CATEGORY_EXTERNAL_IDS,
            )
            return

    @final
    async def _store_external_id_find(
        self, external_id: str, external_id_type: ExternalID, item: ItemCls
    ) -> ItemCls:
        """
        Store the item an external id was found as under that id, and return its database row.

        An item without a row is given one, which stays out of the user's library. An item
        that carries another id of this type keeps its own, and what the external id found
        is remembered for a while instead.

        :param external_id: The external identifier.
        :param external_id_type: Type of the identifier.
        :param item: The item as the music provider serves it, or as the library holds it.
        """
        if (own_id := item.get_external_id(external_id_type)) is None:
            item.add_external_id(external_id_type, external_id)
        elif own_id != external_id:
            await self._remember_external_id(external_id, external_id_type, item)
        if item.provider == "library":
            # also keeps the ids the lookup itself gave a library row
            await self.set_external_ids(item.item_id, item.external_ids)
            return item
        return await self._add_outside_library(item)

    @final
    async def _add_outside_library(self, item: ItemCls) -> ItemCls:
        """
        Return the database row of a provider item, created outside the library when it has none.

        :param item: The item as its music provider serves it.
        """
        # the row is no library change the user made, so creating it signals no event
        token = SUPPRESS_MEDIA_ITEM_UPDATES.set(True)
        try:
            return await self.add_item_to_library(item)
        finally:
            SUPPRESS_MEDIA_ITEM_UPDATES.reset(token)

    @final
    def _unanswered_lookup_error(
        self, err: Exception, source: str, named: bool = True
    ) -> MusicAssistantError | None:
        """
        Return the error a lookup reports for a source that failed, if it could not answer.

        A source that could not answer says nothing about whether it has the item.

        :param err: The error the source failed with.
        :param source: The source, for the error a timeout or a broken connection becomes.
        :param named: Whether source is the name the user knows the source by; a source that
            is only described gets the standard text for a temporarily unavailable resource.
        :returns: The source's own error, or ResourceTemporarilyUnavailable for a timeout or a
            broken connection; None when the failure means the source can not supply the item.
        """
        if isinstance(err, TEMPORARY_LOOKUP_ERRORS):
            return err
        if isinstance(err, UNREACHABLE_SOURCE_ERRORS):
            return self._unreachable_source_error(source, err, named)
        return None

    @final
    @contextmanager
    def _musicbrainz_request(self) -> Iterator[None]:
        """
        Run a request of a lookup to MusicBrainz.

        :raises ResourceTemporarilyUnavailable: MusicBrainz timed out, could not be reached or
            answered with a server error.
        """
        try:
            yield
        except UNREACHABLE_SOURCE_ERRORS as err:
            raise self._unreachable_source_error("MusicBrainz", err) from err
        except aiohttp.ClientResponseError as err:
            if err.status < 500:
                raise
            raise self._unreachable_source_error("MusicBrainz", err) from err

    @final
    def _unreachable_source_error(
        self, source: str, err: Exception, named: bool = True
    ) -> ResourceTemporarilyUnavailable:
        """
        Return the error a lookup reports for a source that timed out or could not be reached.

        :param source: The source.
        :param err: The error the source failed with, which becomes the cause.
        :param named: Whether source is the name the user knows the source by, which the
            translated text then shows.
        """
        error = ResourceTemporarilyUnavailable(
            f"Could not reach {source}",
            translation_key="service_could_not_be_reached" if named else None,
            translation_args=[source] if named else None,
            translation_owner=self.translation_owner if named else None,
        )
        error.__cause__ = err
        return error

    @final
    def _external_id_cache_key(self, external_id: str, external_id_type: ExternalID) -> str:
        """Return the cache key of the item an external id was found as."""
        canonical_id = normalize_external_id(external_id_type, external_id)
        return f"{self.media_type.value}.{external_id_type.value}.{canonical_id}"

    @final
    def _listed_external_item_cache_key(self, item_id: str) -> str:
        """Return the cache key of the form an external item was listed in."""
        return f"{self.media_type.value}.{external_item_id(*parse_external_item_id(item_id))}"

    @final
    async def _linked_provider_mappings(
        self, relations: Iterable[MusicBrainzRelation] | None
    ) -> list[ProviderMapping]:
        """
        Return the provider mappings a MusicBrainz entity links to, on the user's music sources.

        :param relations: The URL relations of the entity, a release or a recording.
        """
        # a link names one loaded instance of a service, while the user may only be
        # handed an item from a music source it may see
        return mappings_within_sources(
            await provider_mappings_from_urls(
                self.mass, relation_urls(relations), self.media_type, exclude_domains=set()
            ),
            self.mass.music.providers,
        )

    def _external_ids_query(
        self, media_type: MediaType | None = None, table_alias: str | None = None
    ) -> str:
        """
        Return a subquery that selects the external ids of a media item as a JSON array.

        :param media_type: Media type to select the external ids for, defaults to
            this controller's media type.
        :param table_alias: (Aliased) table name the subquery correlates against,
            defaults to this controller's table.
        """
        media_type = media_type or self.media_type
        table_alias = table_alias or self.db_table
        # without table statistics sqlite picks the unique index, which scans every id of the
        # media type per item, so the index on the item id is forced
        return (
            f"(SELECT JSON_GROUP_ARRAY(json_array("
            f"{DB_TABLE_EXTERNAL_ID_LOOKUP}.external_id_type, "
            f"{DB_TABLE_EXTERNAL_ID_LOOKUP}.external_id)) "
            f"FROM {DB_TABLE_EXTERNAL_ID_LOOKUP} "
            f"INDEXED BY {DB_TABLE_EXTERNAL_ID_LOOKUP}_item_id_idx "
            f"WHERE {DB_TABLE_EXTERNAL_ID_LOOKUP}.media_type = '{media_type.value}' "
            f"AND {DB_TABLE_EXTERNAL_ID_LOOKUP}.item_id = {table_alias}.item_id)"
        )

    @final
    def _favorite_query(self) -> str:
        """Return a subquery that selects the calling user's favorite state of a media item."""
        return (
            f"(SELECT {DB_TABLE_FAVORITES}.favorite FROM {DB_TABLE_FAVORITES} "
            f"WHERE {DB_TABLE_FAVORITES}.user_id = :favorite_user_id "
            f"AND {DB_TABLE_FAVORITES}.media_type = '{self.media_type.value}' "
            f"AND {DB_TABLE_FAVORITES}.item_id = {self.db_table}.item_id)"
        )

    @final
    def _favorite_filter_clause(self, query_params: dict[str, Any], favorite: bool) -> str:
        """
        Return the SQL clause that restricts items to the calling user's likes or dislikes.

        :param query_params: Query params dict; the clause's bound params are added to it.
        :param favorite: True to match the user's likes, False to match their dislikes.
        """
        query_params["favorite_user_id"] = self._favorite_user_id()
        query_params["favorite_media_type"] = self.media_type.value
        query_params["favorite"] = favorite
        # the user's set is small next to the table, so drive the query from it
        return (
            f"{self.db_table}.item_id IN (SELECT item_id FROM {DB_TABLE_FAVORITES} "
            "WHERE user_id = :favorite_user_id AND media_type = :favorite_media_type "
            "AND favorite = :favorite)"
        )

    @final
    def _favorite_sort_sql(self, direction: SortDirection | None) -> str:
        """Return the ORDER BY clause for a sort on the calling user's favorite moment."""
        timestamp = (
            f"(SELECT {DB_TABLE_FAVORITES}.timestamp FROM {DB_TABLE_FAVORITES} "
            f"WHERE {DB_TABLE_FAVORITES}.user_id = :favorite_user_id "
            f"AND {DB_TABLE_FAVORITES}.media_type = '{self.media_type.value}' "
            f"AND {DB_TABLE_FAVORITES}.item_id = {self.db_table}.item_id)"
        )
        direction = direction or get_default_direction(SortField.FAVORITE_TIMESTAMP)
        return f"{timestamp} {direction.value.upper()}"

    @final
    @staticmethod
    def _favorite_user_id() -> str | None:
        """
        Return the user id whose favorite state the current call serves.

        None for a call without a user: no stored row ever matches it, so an internal
        caller sees no favorite state at all.
        """
        user = get_current_user()
        return user.user_id if user else None

    def _provider_mappings_query(self) -> str:
        """Return a subquery that selects the provider mappings of a media item as a JSON array."""
        return f"""(SELECT JSON_GROUP_ARRAY(
            json_object(
                'item_id', pm.provider_item_id,
                'provider_domain', pm.provider_domain,
                'provider_instance', pm.provider_instance,
                'available', pm.available,
                'audio_format', json(pm.audio_format),
                'url', pm.url,
                'details', pm.details,
                'in_library', pm.in_library,
                'is_unique', pm.is_unique
            )) FROM {DB_TABLE_PROVIDER_MAPPINGS} pm
            WHERE pm.item_id = {self.db_table}.item_id
            AND pm.media_type = '{self.media_type.value}')"""

    def _artist_mappings_summary_query(
        self, m2m_table: str, m2m_key: str, include_artist_type: bool = False
    ) -> str:
        """
        Return a subquery selecting the slim artist mappings JSON of a summary row.

        :param m2m_table: The many-to-many table linking artists to this media type.
        :param m2m_key: The column in the m2m table referencing this media type's item id.
        :param include_artist_type: Also select the artist_type of each artist.
        """
        artist_type_part = ",\n                'artist_type', artists.artist_type"
        return f"""(SELECT JSON_GROUP_ARRAY(
            json_object(
                'item_id', artists.item_id,
                'name', artists.name,
                'sort_name', artists.sort_name{artist_type_part if include_artist_type else ""}
            )) FROM artists
            JOIN {m2m_table} ON artists.item_id = {m2m_table}.artist_id
            WHERE {m2m_table}.{m2m_key} = {self.db_table}.item_id)"""

    def _summary_base_columns(self) -> str:
        """Return the SELECT columns shared by every summary query."""
        # the search/sort/statistics columns are selected so ORDER BY (see sort_keys)
        # resolves them from the result set, like the full query's SELECT * does
        return f"""
            {self.db_table}.item_id,
            {self.db_table}.name,
            {self.db_table}.sort_name,
            {self._favorite_query()} AS favorite,
            {self.db_table}.search_name AS search_name,
            {self.db_table}.search_sort_name AS search_sort_name,
            {self.db_table}.play_count AS play_count,
            {self.db_table}.last_played AS last_played,
            {self.db_table}.timestamp_added AS timestamp_added,
            {self.db_table}.timestamp_modified AS timestamp_modified,
            json_extract({self.db_table}.metadata, '$.images') AS images,
            json_extract({self.db_table}.metadata, '$.collections') AS collections"""

    async def _localized_search_fallback(
        self,
        search_query: str,
        limit: int,
        offset: int = 0,
        random_seed: int | None = None,
        **call_kwargs: Any,
    ) -> list[ItemCls]:
        """
        Retry a library search using the canonical names behind a localized query.

        For genre/playlist searches that return nothing literally, reverse-resolve the query to the
        canonical (English) names of matching localized items and search those, so an item is
        findable by the localized name the user sees. The caller's other filters (favorite,
        sort, provider and any controller-specific kwargs) are forwarded unchanged so the retry
        behaves like the literal search; results are merged, de-duplicated and paginated here. See
        ``TranslationController.reverse_lookup_media_names``.
        """
        seen: set[Any] = set()
        merged: list[ItemCls] = []
        # iterate the canonical names in a stable order, and fetch each from the start so the
        # offset/limit window can be applied to the merged, de-duplicated result set
        for name in sorted(await self.mass.translations.reverse_lookup_media_names(search_query)):
            for item in await self.library_items(
                search=name,
                limit=limit + offset,
                offset=0,
                _localized_fallback=False,
                **call_kwargs,
                random_seed=random_seed,
            ):
                if item.item_id not in seen:
                    seen.add(item.item_id)
                    merged.append(item)
        return merged[offset : offset + limit]

    @final
    async def _fuzzy_search_item_ids(self, search_query: str, limit: int) -> list[int]:
        """
        Return the ids of the library items that approximately match a query, best match first.

        :param search_query: The search query, "artist - title" for the types with artists.
        :param limit: Maximum number of ids to return.
        """
        query_params: dict[str, Any] = {}
        conditions = self._searchable_item_conditions(query_params)
        artist_query, separator, title_query = search_query.partition(" - ")
        if not self.artist_link or not separator:
            return await self._fuzzy_match_item_ids(search_query, limit, conditions, query_params)
        # the artists of a library item need not be in the library themselves
        artist_ids = await self.mass.music.artists._fuzzy_match_item_ids(
            artist_query, FUZZY_ARTIST_LIMIT
        )
        # every item of those artists is a candidate: there are few, and a short title
        # is not in the trigram index
        candidates = await self._artist_items(
            artist_ids, FUZZY_ARTIST_ITEM_LIMIT, conditions, query_params
        )
        return (await asyncio.to_thread(rank_fuzzy_matches, title_query, candidates))[:limit]

    @final
    async def _fuzzy_match_item_ids(
        self,
        search_query: str,
        limit: int,
        conditions: Sequence[str] = (),
        query_params: Mapping[str, Any] | None = None,
    ) -> list[int]:
        """
        Return the ids of the items whose name approximately matches a query, best match first.

        :param search_query: The (part of the) search query to match with the names.
        :param limit: Maximum number of ids to return.
        :param conditions: SQL conditions the items must meet.
        :param query_params: Bound parameters of the conditions.
        """
        search_terms = fuzzy_search_terms(search_query)
        if not search_terms:
            return []
        params = dict(query_params or {})
        if len(search_terms[0]) < MIN_FTS_TERM_LENGTH:
            # too short for the trigram index ("U2"): only a name that is the query itself
            params["search_terms"] = search_terms
            candidate_query = (
                f"SELECT item_id AS candidate_id FROM {self.db_table} "
                "WHERE search_name IN :search_terms"
            )
        else:
            fts_table = f"{self.db_table}_fts"
            params["trigrams"] = trigram_match_expression(search_terms)
            candidate_query = (
                f"SELECT rowid AS candidate_id FROM {fts_table} "
                f"WHERE {fts_table} MATCH :trigrams ORDER BY rank LIMIT {FUZZY_CANDIDATE_LIMIT}"
            )
        # the conditions only run on the best candidates, a common trigram is in most names
        rows = await self.mass.music.database.get_rows_from_query(
            f"SELECT {self.db_table}.item_id, {self.db_table}.search_name, {self.db_table}.name "
            f"FROM ({candidate_query}) "
            f"JOIN {self.db_table} ON {self.db_table}.item_id = candidate_id "
            f"{'WHERE ' + ' AND '.join(conditions) if conditions else ''}",
            params,
            limit=0,
        )
        candidates = [(row["item_id"], row["search_name"], row["name"]) for row in rows]
        return (await asyncio.to_thread(rank_fuzzy_matches, search_query, candidates))[:limit]

    @final
    async def _artist_items(
        self,
        artist_ids: Sequence[int],
        limit: int,
        conditions: Sequence[str],
        query_params: Mapping[str, Any],
    ) -> list[tuple[int, str, str]]:
        """
        Return the id, normalized name and name of the items of the given artists.

        The items come in the order of the artists, and by name within an artist.

        :param artist_ids: Library ids of the artists.
        :param limit: Maximum number of items to return.
        :param conditions: SQL conditions the items must meet.
        :param query_params: Bound parameters of the conditions.
        """
        if not artist_ids:
            return []
        assert self.artist_link is not None  # for type checking
        link_table, id_column = self.artist_link
        rows = await self.mass.music.database.get_rows_from_query(
            f"SELECT {self.db_table}.item_id, {self.db_table}.search_name, {self.db_table}.name "
            "FROM json_each(:artist_ids) AS artist "
            f"CROSS JOIN {link_table} ON {link_table}.artist_id = artist.value "
            f"JOIN {self.db_table} ON {self.db_table}.item_id = {link_table}.{id_column} "
            f"WHERE {' AND '.join(conditions)} "
            f"GROUP BY {self.db_table}.item_id "
            f"ORDER BY MIN(artist.key), {self.db_table}.search_sort_name",
            {**query_params, "artist_ids": serialize_to_json(artist_ids)},
            limit=limit,
        )
        return [(row["item_id"], row["search_name"], row["name"]) for row in rows]

    def _searchable_item_conditions(self, query_params: dict[str, Any]) -> list[str]:
        """
        Return the SQL conditions an item must meet to be found by a library search.

        :param query_params: Query params dict; the conditions' bound params are added to it.
        """
        provider_filter = self._ensure_provider_filter(None)
        return [
            *self.listing_filter(query_params),
            self._provider_filter_clause(query_params, provider_filter, in_library_only=True),
        ]

    @abstractmethod
    async def _add_library_item(
        self,
        item: ItemCls,
        overwrite_existing: bool = False,
    ) -> int:
        """Add item to library and return the database id."""

    @abstractmethod
    async def _update_library_item(
        self, item_id: str | int, update: ItemCls, overwrite: bool = False
    ) -> None:
        """Update existing library record in the database."""

    @final
    async def _library_count(
        self,
        favorite_only: bool,
        extra_query_parts: list[str] | None = None,
        extra_query_params: dict[str, Any] | None = None,
    ) -> int:
        """
        Return the number of items the library listing shows the current user.

        :param favorite_only: Only count the items the current user likes.
        :param extra_query_parts: The type-specific listing conditions.
        :param extra_query_params: Bound values of the type-specific listing conditions.
        """
        query_params = dict(extra_query_params) if extra_query_params else {}
        return await self.get_library_items_count_by_query(
            favorite=favorite_only or None,
            provider_filter=self._ensure_provider_filter(None),
            extra_query_parts=[*(extra_query_parts or []), *self.listing_filter(query_params)],
            extra_query_params=query_params,
            in_library_only=True,
        )

    def _listing_filter_clause(self, query_params: dict[str, Any]) -> str | None:
        """
        Return an extra SQL condition that narrows library listings for the calling user.

        Applied to the listings and counts served to a user, not to the lookups the
        library sync and other internal callers rely on.

        :param query_params: Query params dict; the condition's bound params are added to it.
        """
        return None

    def _search_filter_clause(self, search: str, query_params: dict[str, Any]) -> str:
        """Return the SQL WHERE clause fragment used for search filtering."""
        return search_name_match_clause(self.db_table, search, "search", query_params)

    @final
    def _preprocess_search(self, search: str | None) -> str | None:
        """Normalize the search string for use in the search filter clauses."""
        return create_safe_string(search, True, True) if search else search

    @final
    @staticmethod
    def _preprocess_genre_ids(genre_ids: int | list[int] | None) -> list[int] | None:
        if genre_ids is None:
            return None
        if isinstance(genre_ids, list):
            normalized = [int(x) for x in genre_ids]
        else:
            normalized = [int(genre_ids)]
        return normalized or None

    @final
    @staticmethod
    def _clean_query_parts(query_parts: list[str]) -> list[str]:
        """Clean the query parts list by removing duplicate where statements."""
        return [x[5:] if x.lower().startswith("where ") else x for x in query_parts]

    @final
    def _apply_random_subquery(  # noqa: PLR0913
        self,
        query_parts: list[str],
        query_params: dict[str, Any],
        join_parts: list[str],
        favorite: bool | None,
        search: str | None,
        genre_ids: list[int] | None,
        provider_filter: list[str] | None,
        sort_field: SortField,
        played_only: bool = False,
        limit: int = 500,
        offset: int = 0,
        in_library_only: bool = False,
        reachable_via: list[str] | None = None,
        random_seed: int | None = None,
    ) -> None:
        """Build a fast random subquery honoring the random sort field with all filters applied."""
        sub_query_parts = query_parts.copy()
        sub_join_parts = join_parts.copy()

        # Apply all filters to the subquery
        self._apply_filters(
            query_parts=sub_query_parts,
            query_params=query_params,
            favorite=favorite,
            search=search,
            genre_ids=genre_ids,
            provider_filter=provider_filter,
            played_only=played_only,
            in_library_only=in_library_only,
            reachable_via=reachable_via,
        )

        # Build the subquery
        sub_query = f"SELECT DISTINCT {self.db_table}.item_id FROM {self.db_table}"

        if sub_join_parts:
            sub_query += f" {' '.join(sub_join_parts)}"

        if sub_query_parts:
            sub_query += " WHERE " + " AND ".join(self._clean_query_parts(sub_query_parts))

        # Sampling and final ordering must agree, or an offset can skip or repeat candidates.
        sort_sql = (
            self._seeded_random_sort_sql(sort_field, random_seed, query_params)
            if random_seed is not None
            else self._get_sort_sql(sort_field, None)
        )
        sub_query += f" ORDER BY {sort_sql}"
        # Sample limit+offset rows so later pages aren't skipped past an exhausted sample;
        # an unlimited listing (limit 0) shuffles all rows.
        if limit:
            sub_query += f" LIMIT {limit + offset}"

        # The query now only consists of the random subquery, which applies all filters
        # within itself
        query_parts.clear()
        query_parts.append(f"{self.db_table}.item_id in ({sub_query})")
        join_parts.clear()

    @final
    def _apply_filters(
        self,
        query_parts: list[str],
        query_params: dict[str, Any],
        favorite: bool | None,
        search: str | None,
        genre_ids: list[int] | None,
        provider_filter: list[str] | None,
        played_only: bool = False,
        in_library_only: bool = False,
        reachable_via: list[str] | None = None,
    ) -> None:
        """Apply search, favorite, and provider filters."""
        # handle search
        if search:
            query_parts.append(self._search_filter_clause(search, query_params))
        # handle favorite filter
        if favorite is not None:
            query_parts.append(self._favorite_filter_clause(query_params, favorite))
        # handle played_only filter
        if played_only:
            query_parts.append(f"{self.db_table}.last_played > 0")
        # handle genre filter
        if genre_ids:
            query_params["genre_ids"] = genre_ids
            query_params["genre_media_type"] = self.media_type.value
            query_parts.append(
                f"EXISTS("
                f"SELECT 1 FROM {DB_TABLE_GENRE_MEDIA_ITEM_MAPPING} gm "
                f"WHERE gm.media_id = {self.db_table}.item_id "
                "AND gm.media_type = :genre_media_type "
                "AND gm.genre_id IN :genre_ids)"
            )
        # Apply the provider filter
        if provider_filter or in_library_only:
            query_parts.append(
                self._provider_filter_clause(query_params, provider_filter, in_library_only)
            )
        # Apply the reachability filter, independent of the (in-library) provider filter above
        if reachable_via is not None:
            query_parts.append(self._reachability_filter_clause(query_params, reachable_via))

    @final
    def _reachability_filter_clause(
        self, query_params: dict[str, Any], reachable_via: list[str]
    ) -> str:
        """
        Return the SQL clause that restricts items to those reachable via given providers.

        Unlike `_provider_filter_clause`, this only checks that an available mapping to
        one of the given provider instances exists: it does not require that mapping to
        be in that provider's own library. This is used to answer "can this (already
        in-library) item be played through one of these providers", as opposed to
        "is this item favorited on one of these providers".

        :param query_params: Query params dict; the clause's bound params are added to it.
        :param reachable_via: Only match items with an available mapping to one of these
            provider instances.
        """
        query_params["reachable_via_media_type"] = self.media_type.value
        query_params["reachable_via_providers"] = reachable_via
        return (
            f"EXISTS(SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} reachable_mappings "
            f"WHERE reachable_mappings.item_id = {self.db_table}.item_id "
            "AND reachable_mappings.media_type = :reachable_via_media_type "
            "AND reachable_mappings.available = 1 "
            "AND reachable_mappings.provider_instance IN :reachable_via_providers)"
        )

    @final
    def _provider_filter_clause(
        self,
        query_params: dict[str, Any],
        provider_filter: list[str] | None,
        in_library_only: bool = False,
    ) -> str:
        """
        Return the SQL clause that restricts items by their provider mappings.

        At least one of provider_filter/in_library_only must be set, otherwise the
        returned clause only asserts that the item has any mapping at all.

        :param query_params: Query params dict; the clause's bound params are added to it.
        :param provider_filter: Only match items mapped to one of these provider instances.
        :param in_library_only: Only match provider mappings that are in the provider's library.
        """
        # NOTE: provider mapping filters are applied as a correlated EXISTS subquery
        # instead of a JOIN + GROUP BY, so SQLite can stream results straight from the
        # sort index instead of materializing/sorting the whole (deduped) result set.
        query_params["provider_media_type"] = self.media_type.value
        conditions = [
            f"provider_mappings.item_id = {self.db_table}.item_id",
            "provider_mappings.media_type = :provider_media_type",
        ]
        if in_library_only:
            conditions.append("provider_mappings.in_library = 1")
        if provider_filter:
            provider_conditions = []
            for idx, prov in enumerate(provider_filter):
                param_name = f"provider_filter_{idx}"
                provider_conditions.append(f"provider_mappings.provider_instance = :{param_name}")
                query_params[param_name] = prov
            conditions.append(f"({' OR '.join(provider_conditions)})")
        return f"EXISTS(SELECT 1 FROM provider_mappings WHERE {' AND '.join(conditions)})"

    def _get_sort_sql(self, field: SortField, direction: SortDirection | None) -> str:
        """
        Return the ORDER BY clause for a sort field on this controller's table.

        Media controllers override this for the fields that need SQL of their own, such as
        ARTIST_NAME.

        :param field: The sort field.
        :param direction: The sort direction, the field's default when None.
        """
        if field == SortField.FAVORITE_TIMESTAMP:
            return self._favorite_sort_sql(direction)
        if field not in BASE_SORT_FIELD_SQL:
            raise InvalidDataError(
                f"Sort field {field.value} is not supported for {self.media_type.value}"
            )
        return self._render_sort_sql(field, direction, self.db_table)

    @final
    @staticmethod
    def _render_sort_sql(
        field: SortField, direction: SortDirection | None, table: str | None
    ) -> str:
        """Render the ORDER BY clause of a base sort field, its columns qualified with ``table``."""
        sql = BASE_SORT_FIELD_SQL[field].format(prefix=f"{table}." if table else "")
        if SORT_FIELD_DEFINITIONS[field].supports_direction:
            sql += f" {(direction or get_default_direction(field)).value.upper()}"
        return sql

    @final
    def _build_final_query(
        self,
        query_parts: list[str],
        join_parts: list[str],
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        *,
        summary: bool = False,
        random_seed: int | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Build the final SQL query string and its (base) bound query params."""
        sql_query, base_query_params = self.summary_query if summary else self.base_query
        # the favorite state every query selects is the calling user's own
        base_query_params = {**base_query_params, "favorite_user_id": self._favorite_user_id()}

        # Add joins
        if join_parts:
            sql_query += f" {' '.join(join_parts)} "

        # Add where clauses
        if query_parts:
            # prevent duplicate where statement
            sql_query += " WHERE " + " AND ".join(self._clean_query_parts(query_parts))

        # Add grouping (only needed when caller-provided joins can fan out rows)
        # and ordering. Without a GROUP BY, SQLite can stream results directly
        # from the sort index instead of sorting the whole result set.
        if join_parts:
            sql_query += f" GROUP BY {self.db_table}.item_id"

        if sort_field:
            sort_sql = (
                self._seeded_random_sort_sql(sort_field, random_seed, base_query_params)
                if sort_field in RANDOM_SORT_FIELDS and random_seed is not None
                else self._get_sort_sql(sort_field, sort_direction)
            )
            sql_query += f" ORDER BY {sort_sql}"

        return sql_query, base_query_params

    @final
    async def _library_letter_index(
        self,
        query_parts: list[str],
        query_params: dict[str, Any],
        favorite: bool | None,
        search: str | None,
        provider: str | list[str] | None,
        genre: int | list[int] | None,
        played_only: bool,
        sort_field: SortField | None,
        sort_direction: SortDirection | None,
        reachable_via: list[str] | None,
    ) -> list[dict[str, str | int]]:
        """Return the row offset where each starting letter begins in a library listing."""
        field, direction = self.resolve_sort(sort_field, sort_direction)
        if search or field not in (SortField.NAME, SortField.SORT_NAME):
            return []
        reachable_via = self._resolve_reachable_via(reachable_via)
        if reachable_via is not None and not reachable_via:
            return []
        self._apply_filters(
            query_parts=query_parts,
            query_params=query_params,
            favorite=favorite,
            search=None,
            genre_ids=self._preprocess_genre_ids(genre),
            provider_filter=self._provider_filter_considering_reachability(provider, reachable_via),
            played_only=played_only,
            in_library_only=True,
            reachable_via=reachable_via,
        )
        query_parts.extend(self.listing_filter(query_params))
        # the name columns only hold lowercase a-z and 0-9, so every letter is one run of rows
        name_column = BASE_SORT_FIELD_SQL[field].format(prefix=f"{self.db_table}.")
        first_char = f"substr({name_column}, 1, 1)"
        sql_query = (
            "SELECT letter, MIN(row_num) - 1 AS first_row FROM ("
            f"SELECT CASE WHEN {first_char} BETWEEN 'a' AND 'z' "
            f"THEN upper({first_char}) ELSE '#' END AS letter, "
            f"ROW_NUMBER() OVER (ORDER BY {self._get_sort_sql(field, direction)}) AS row_num "
            f"FROM {self.db_table} WHERE {' AND '.join(self._clean_query_parts(query_parts))}) "
            "GROUP BY letter ORDER BY first_row"
        )
        rows = await self.mass.music.database.get_rows_from_query(sql_query, query_params, limit=0)
        return [{"letter": row["letter"], "offset": row["first_row"]} for row in rows]

    def _seeded_random_sort_sql(
        self,
        field: SortField,
        seed: int,
        query_params: dict[str, Any],
        *,
        item_id_sql: str | None = None,
        play_count_sql: str | None = None,
    ) -> str:
        """Return a stable random order shared by the sample and its paged result."""
        generator = random.Random(seed)  # noqa: S311 - reproducible listing order, not security
        query_params["random_order_multiplier"] = generator.randrange(1, _RANDOM_ORDER_PRIME)
        item_id_sql = item_id_sql or f"{self.db_table}.item_id"
        # Reducing both factors to 31 bits keeps multiplication within SQLite's integer range.
        order = (
            f"(({item_id_sql} % {_RANDOM_ORDER_PRIME}) "
            f"* :random_order_multiplier) % {_RANDOM_ORDER_PRIME}, {item_id_sql}"
        )
        if field == SortField.RANDOM_PLAY_COUNT:
            play_count_sql = play_count_sql or f"{self.db_table}.play_count"
            return f"COALESCE({play_count_sql}, 0), {order}"
        return order

    @final
    @staticmethod
    def _parse_db_row(db_row: Mapping[str, Any], hidden_sources: set[str]) -> dict[str, Any]:
        """
        Parse raw db Mapping into a dict.

        :param db_row: The raw db row.
        :param hidden_sources: Music sources hidden from the viewer.
        """
        db_row_dict = dict(db_row)
        db_row_dict["provider"] = "library"
        db_row_dict["favorite"] = parse_optional_bool(db_row_dict["favorite"])
        db_row_dict["item_id"] = str(db_row_dict["item_id"])
        db_row_dict["date_added"] = datetime.fromtimestamp(
            db_row_dict["timestamp_added"], tz=UTC
        ).isoformat()

        for key in JSON_KEYS:
            if key not in db_row_dict:
                continue
            if not (raw_value := db_row_dict[key]):
                continue
            db_row_dict[key] = json_loads(raw_value)

        if hidden_sources and (
            collections := (db_row_dict.get("metadata") or {}).get("collections")
        ):
            db_row_dict["metadata"]["collections"] = [
                x for x in collections if x.get("provider_instance") not in hidden_sources
            ]

        # parse "fully_played" as bool if present in the row
        if "fully_played" in db_row_dict:
            db_row_dict["fully_played"] = parse_optional_bool(db_row_dict["fully_played"])

        # copy track_album --> album
        if track_album := db_row_dict.get("track_album"):
            db_row_dict["album"] = track_album
            db_row_dict["disc_number"] = track_album["disc_number"]
            db_row_dict["disc_subtitle"] = track_album.get("disc_subtitle")
            db_row_dict["track_number"] = track_album["track_number"]
            # Track.image prefers this album thumb; it stays out of the track's own images,
            # which get stored with the track
            if album_thumb := preferred_thumb(track_album.get("images"), hidden_sources):
                # copy album image to itemmapping single image (on the track)
                db_row_dict["image"] = album_thumb
                # also set image on the album dict for ItemMapping compatibility
                track_album["image"] = album_thumb

        if audiobook_artists := db_row_dict.get("audiobook_artists"):
            _narrators = []
            _authors = []
            for artist in audiobook_artists:
                artist_type = artist.get("artist_type")
                if artist_type == "author":
                    _authors.append(artist)
                elif artist_type == "narrator":
                    _narrators.append(artist)
            if _authors:
                # prevent overwriting string values
                db_row_dict["authors"] = _authors
            if _narrators:
                # prevent overwriting string values
                db_row_dict["narrators"] = _narrators

        return db_row_dict

    @final
    def _ensure_provider_filter(
        self,
        provider: str | list[str] | None,
    ) -> list[str] | None:
        """Ensure the provider filter respects the music sources the current user may see."""
        # Apply user provider filter if needed
        user = get_current_user()
        visible_sources = visible_music_sources(self.mass, user) if user else None
        final_provider_filter: list[str] | None = None
        if visible_sources is not None:
            # access control applies to music sources only; non-music providers (metadata,
            # plugin) are household-wide, so they are always kept alongside the user's sources
            non_music_provider_instances = {
                prov.instance_id for prov in self.mass.providers if prov.type != ProviderType.MUSIC
            }
            # User has a provider filter set
            if provider:
                # Explicit provider filter provided - validate against user's allowed providers
                requested_providers = [provider] if isinstance(provider, str) else provider
                # Only restrict access to music providers.
                final_provider_filter = [
                    p
                    for p in requested_providers
                    if p in visible_sources or p in non_music_provider_instances
                ]
                if not final_provider_filter:
                    # No overlap - user requested providers they don't have access to
                    raise InsufficientPermissions(
                        "User does not have permission to access the requested provider(s)."
                    )
            else:
                # No explicit filter - apply user music provider filter but keep non-music providers.
                final_provider_filter = list(
                    dict.fromkeys([*visible_sources, *non_music_provider_instances])
                )
        elif provider is not None:
            # No user filter - use the provided filter as is
            final_provider_filter = [provider] if isinstance(provider, str) else provider
        return final_provider_filter

    @final
    def _resolve_reachable_via(self, reachable_via: list[str] | None) -> list[str] | None:
        """
        Resolve a `reachable_via` filter against currently loaded, user-allowed providers.

        :param reachable_via: Requested provider instance ids, or None for no filter.
        :return: None if no filter should be applied. Otherwise, the subset of
            `reachable_via` that is currently active and allowed for the current user
            (per `MusicController.get_active_provider_instances`). An empty list means
            the filter cannot match anything; callers must then return no items rather
            than issue a query.
        """
        if reachable_via is None:
            return None
        if not reachable_via:
            return []
        allowed_providers = set(self.mass.music.get_active_provider_instances())
        return [p for p in reachable_via if p in allowed_providers]

    @final
    def _provider_filter_considering_reachability(
        self,
        provider: str | list[str] | None,
        resolved_reachable_via: list[str] | None,
    ) -> list[str] | None:
        """
        Resolve the `provider` filter, deferring to an active `reachable_via` filter.

        The current user's provider access is already enforced on `resolved_reachable_via`
        by `_resolve_reachable_via`. So when `reachable_via` is active and no explicit
        `provider` filter was requested, skip `_ensure_provider_filter`'s implicit
        injection of the user's provider filter: that would additionally require the
        item's in-library mapping itself to be on one of those providers, which is
        stricter than (and redundant with) what `reachable_via` already checks.

        :param provider: The explicit provider filter, as passed to `library_items`.
        :param resolved_reachable_via: The already-resolved `reachable_via` filter (the
            return value of `_resolve_reachable_via`), or None if not active.
        """
        if resolved_reachable_via is not None and provider is None:
            return None
        return self._ensure_provider_filter(provider)

    @final
    async def _cached_item_listing[T: MediaItem](
        self,
        listing: ListingType,
        item_id: str,
        provider_instance_id_or_domain: str,
        assemble: Callable[[str], Awaitable[Listing[T] | Sequence[T]]],
        *,
        item_type: Any,
        narrowed_to: Sequence[str] | None = None,
    ) -> list[T]:
        """
        Return a listing of one of this type's items, assembled once and served from the cache.

        The listing is assembled from, and kept under, the visible provider instance the
        selector resolves to.

        :param listing: The listing being served.
        :param item_id: The item id on the provider, or its library id.
        :param provider_instance_id_or_domain: The provider the id belongs to, or "library".
        :param assemble: Assembles the whole listing from the given provider instance (or
            "library"): a Listing, or just its items when the assembly is always complete.
        :param item_type: The type of the items, to rebuild them from the cache.
        :param narrowed_to: The provider instances the assembly is narrowed to; the calling
            user's music sources when omitted.
        :raises InsufficientPermissions: The source is not one of the user's music sources.
        :raises ProviderUnavailableError: No provider the user may see serves it.
        """

        async def _assemble(provider_id: str) -> Listing[T]:
            if provider_id != "library":
                # the pinned account dropping before the fill is raised, not answered for by
                # another account of the service (see `mass.get_provider`)
                self.mass.music.resolve_visible_provider(provider_id, strict=True)
            assembled = await assemble(provider_id)
            return assembled if isinstance(assembled, Listing) else Listing(list(assembled))

        if narrowed_to is None:
            # the assembly follows the calling user's music sources, so the listing is kept
            # per set of them
            narrowed_to = self._ensure_provider_filter(None)
        if provider_instance_id_or_domain == "library":
            instance_id = "library"
        else:
            # resolved once, so the listing is assembled by and kept under one visible account
            instance_id = self.mass.music.resolve_visible_provider(
                provider_instance_id_or_domain
            ).instance_id
        return await cached_listing(
            self.mass,
            listing,
            create_uri(self.media_type, instance_id, item_id),
            lambda: _assemble(instance_id),
            item_type=item_type,
            narrowed_to=narrowed_to,
        )

    @final
    async def _extend_item_listing[T: MediaItem](
        self,
        listing: ListingType,
        item_id: str,
        provider_instance_id_or_domain: str,
        fetch_next: Callable[[str, str], Awaitable[Listing[T]]],
        *,
        item_type: Any,
        loaded: int,
    ) -> list[T] | None:
        """
        Extend a cached provider listing of one of this type's items with the provider's next page.

        :param listing: The listing being served.
        :param item_id: The item id on the provider.
        :param provider_instance_id_or_domain: The provider the id belongs to.
        :param fetch_next: Fetches the next page from the given provider instance, at the
            given page token.
        :param item_type: The type of the items, to rebuild them from the cache.
        :param loaded: The number of items in the caller's copy of the listing.
        :return: The extended listing; None when the provider holds no more.
        """

        async def _fetch_next(instance_id: str, page_token: str) -> Listing[T]:
            # like a fill, never kept from another account of a dropped one
            self.mass.music.resolve_visible_provider(instance_id, strict=True)
            return await fetch_next(instance_id, page_token)

        instance_id = self.mass.music.resolve_visible_provider(
            provider_instance_id_or_domain
        ).instance_id
        return await extend_listing(
            self.mass,
            listing,
            create_uri(self.media_type, instance_id, item_id),
            lambda page_token: _fetch_next(instance_id, page_token),
            item_type=item_type,
            loaded=loaded,
            narrowed_to=self._ensure_provider_filter(None),
        )

    @final
    async def _versions_listing(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        assemble: Callable[[str], Awaitable[Listing[ItemCls] | Sequence[ItemCls]]],
        *,
        search: str | None,
        sort_field: SortField | None,
        sort_direction: SortDirection | None,
        limit: int | None,
        offset: int,
        random_seed: int | None = None,
    ) -> list[ItemCls]:
        """
        Return the versions of one of this type's items, searched, sorted and paged.

        The providers are searched for the versions once, and the result is served from the
        cache for a while.

        :param item_id: The item id on the provider, or its library id.
        :param provider_instance_id_or_domain: The provider the id belongs to, or "library".
        :param assemble: Searches the providers for the versions of the item, looked up on the
            given provider instance (or "library").
        :param search: Only list the versions whose name, album name or artist name contains
            this text.
        :param sort_field: Sort field, the order the providers list them in (ORIGINAL) when
            omitted.
        :param sort_direction: Sort direction, the field's default when omitted.
        :param limit: Maximum number of versions to return; None or 0 returns them all.
        :param offset: Number of versions to skip.
        :param random_seed: Keep random ordering stable across pages with the same seed.
        :raises InvalidDataError: When the sort field is not offered for versions.
        """
        # an unsupported sort is rejected before the providers are searched
        sort_field, sort_direction = resolve_listing_sort(
            ListingType.VERSIONS, sort_field, sort_direction
        )
        versions = await self._cached_item_listing(
            ListingType.VERSIONS,
            item_id,
            provider_instance_id_or_domain,
            assemble,
            item_type=self.item_cls,
        )
        return apply_listing(
            versions,
            ListingType.VERSIONS,
            search=search,
            sort_field=sort_field,
            sort_direction=sort_direction,
            limit=limit,
            offset=offset,
            random_seed=random_seed,
        )

    async def _gather_provider_versions(
        self, find_versions: Callable[[MusicProvider], Awaitable[Iterable[ItemCls]]]
    ) -> Listing[ItemCls]:
        """
        Return the versions of an item that the music providers find, in provider order.

        A provider that fails is left out (and logged), which leaves the listing incomplete.

        :param find_versions: Finds the versions of the item on the given provider.
        """
        providers = [
            provider
            for provider_id in self.mass.music.get_unique_providers()
            if isinstance(
                provider := self.mass.music.get_visible_provider(provider_id), MusicProvider
            )
            and self.media_type in provider.supported_media_types
        ]

        async def _find_versions(provider: MusicProvider) -> Iterable[ItemCls] | None:
            try:
                return await find_versions(provider)
            except Exception as err:
                # provider code can fail in any way (such as on a changed api response),
                # which must not take down the versions of the other providers
                self.logger.log(
                    provider_fetch_log_level(err),
                    "Unable to find %s versions on %s: %s",
                    self.media_type.value,
                    provider.name,
                    describe_sync_error(err),
                    exc_info=err if self.logger.isEnabledFor(logging.DEBUG) else None,
                )
                return None

        per_provider = await asyncio.gather(*(_find_versions(p) for p in providers))
        return Listing(
            UniqueList(
                version for provider_versions in per_provider for version in provider_versions or ()
            ),
            complete=None not in per_provider,
        )

    @final
    def _select_provider_id(self, library_item: ItemCls) -> tuple[str, str]:
        """
        Select the correct provider id to use for fetching the item.

        :raises MediaNotFoundError: The item has no mapping the current user may use.
        """
        if not library_item.provider_mappings:
            msg = (
                f"{self.media_type.value} {library_item.item_id} "
                "is no longer available on any provider"
            )
            raise MediaNotFoundError(msg)
        # provider_mappings is a set with no stable iteration order, so rank the mappings
        # by priority (in_library and non-streaming sources first) and break ties on the
        # instance and item id to pick the same mapping every time
        ordered_mappings = sorted(
            library_item.provider_mappings,
            key=lambda x: (not x.available, -x.priority, x.provider_instance, x.item_id),
        )
        user = get_current_user()
        visible_sources = visible_music_sources(self.mass, user) if user else None
        if visible_sources is None:
            # the first mapping with a loaded instance, so a down account does not block the item
            for mapping in ordered_mappings:
                if exact_provider(self.mass, mapping.provider_instance):
                    return (mapping.provider_instance, mapping.item_id)
            msg = f"{library_item.name} is currently not available on any provider"
            raise MediaNotFoundError(msg)

        # First prefer music provider mappings that are explicitly allowed for this user.
        # Only the exact instance counts: the domain fallback of get_provider must not
        # serve the item through an account this user may not use.
        allowed_mappings = [
            mapping for mapping in ordered_mappings if mapping.provider_instance in visible_sources
        ]
        for mapping in allowed_mappings:
            provider = exact_provider(self.mass, mapping.provider_instance)
            if provider and provider.type == ProviderType.MUSIC:
                return (mapping.provider_instance, mapping.item_id)

        # If no allowed music mapping exists, fall back to plugin mappings.
        for mapping in ordered_mappings:
            provider = exact_provider(self.mass, mapping.provider_instance)
            if provider and provider.type == ProviderType.PLUGIN:
                return (mapping.provider_instance, mapping.item_id)

        if allowed_mappings:
            msg = f"{library_item.name} is currently not available on the user's music sources"
            raise MediaNotFoundError(msg)
        # every mapping is on a music source this user may not use
        msg = f"{library_item.name} is not available on any music source of this user"
        raise MediaNotFoundError(msg, translation_key="media_not_available_for_user")

    @final
    async def _get_sources_by_library_item(
        self, item_ids_queries: dict[MediaType, str], query_params: dict[str, Any]
    ) -> list[set[str]]:
        """
        Return per library item the provider instances that have it in their library.

        :param item_ids_queries: Per media type a query that selects the library ids of the items.
        :param query_params: Bound parameters of those queries.
        """
        query = " UNION ALL ".join(
            f"SELECT media_type, item_id, provider_instance FROM {DB_TABLE_PROVIDER_MAPPINGS} "
            f"WHERE media_type = '{media_type.value}' AND item_id IN ({item_ids_query}) "
            "AND in_library = 1"
            for media_type, item_ids_query in item_ids_queries.items()
        )
        sources: defaultdict[tuple[str, int], set[str]] = defaultdict(set)
        for row in await self.mass.music.database.get_rows_from_query(query, query_params, limit=0):
            await asyncio.sleep(0)  # yield to eventloop
            sources[(row["media_type"], row["item_id"])].add(row["provider_instance"])
        return list(sources.values())

    async def _delete_removed_mapping_analysis(
        self,
        library_item_id: int,
        provider_mappings: set[ProviderMapping],
        remaining_mappings: set[ProviderMapping],
    ) -> None:
        """Delete analysis only for provider item keys no remaining mapping references."""
        previous_keys = {
            (mapping.item_id, key)
            for mapping in provider_mappings
            for key in (mapping.provider_domain, mapping.provider_instance)
        }
        remaining_keys = {
            (mapping.item_id, key)
            for mapping in remaining_mappings
            for key in (mapping.provider_domain, mapping.provider_instance)
        }
        provider_domains = {mapping.provider_domain for mapping in provider_mappings}
        for item_id, provider_key in previous_keys - remaining_keys:
            # Same-item references are covered above; another library item can share
            # the domain key through a different provider instance.
            if (
                provider_key in provider_domains
                and await self.mass.music.database.get_rows_from_query(
                    f"SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} "
                    "WHERE media_type = :media_type AND provider_domain = :provider_domain "
                    "AND provider_item_id = :provider_item_id AND item_id != :library_item_id",
                    {
                        "media_type": self.media_type.value,
                        "provider_domain": provider_key,
                        "provider_item_id": item_id,
                        "library_item_id": library_item_id,
                    },
                    limit=1,
                )
            ):
                continue
            await self.mass.streams.audio_analysis.delete_audio_analysis(
                item_id, provider_key, self.media_type
            )

    @final
    def _hidden_sources(self) -> set[str]:
        """Return the music sources hidden from the current user."""
        user = get_current_user()
        return hidden_music_sources(self.mass, user) if user else set()

    def _has_visible_source(self, item: MediaItemType) -> bool:
        """Return whether the current user may see one of the item's sources."""
        return has_visible_source(self.mass, item.provider_mappings, get_current_user())

    @final
    def _in_library_or_available(self, item: MediaItemType) -> bool:
        """Return whether a copy on the current user's sources is in the library or available."""
        hidden = self._hidden_sources()
        # a copy on a disabled or unloaded provider is not available, as for MediaItem.available
        available_providers: set[str] | None = get_global_cache_value("available_providers")
        return any(
            mapping.in_library
            or (
                mapping.available
                and (not available_providers or mapping.provider_instance in available_providers)
            )
            for mapping in item.provider_mappings
            if mapping.provider_instance not in hidden
        )

    @final
    async def _without_hidden_library_items(self, item: ItemCls) -> ItemCls:
        """Leave the library artists and album the current user may not see out of an item."""

        async def visible(reference: Artist | Album | ItemMapping) -> bool:
            if reference.provider != "library":
                return True
            controller = self.mass.music.get_controller(reference.media_type)
            library_item = await controller.get_visible_library_item_by_prov_id(
                reference.item_id, "library"
            )
            return library_item is not None

        if isinstance(item, (Album, Track)):
            item.artists = UniqueList([artist for artist in item.artists if await visible(artist)])
        if isinstance(item, Track) and item.album and not await visible(item.album):
            item.album = None
        return item

    @final
    async def _get_stored_metadata(self, db_id: int) -> MediaItemMetadata:
        """
        Return the metadata as stored for a library item.

        :param db_id: The library (database) id of the item.
        """
        db_row = await self.mass.music.database.get_row(self.db_table, {"item_id": db_id})
        if not db_row or not (raw_metadata := db_row["metadata"]):
            return MediaItemMetadata()
        return MediaItemMetadata.from_dict(json_loads(raw_metadata))

    async def _metadata_with_merged_collections(
        self,
        db_id: int,
        metadata: MediaItemMetadata,
        update: ItemCls,
        *,
        replace_series: bool = True,
    ) -> MediaItemMetadata:
        """
        Return the metadata to store for a library item with its collections after an update.

        :param db_id: The library (database) id of the item.
        :param metadata: The metadata to store, apart from its collections.
        :param update: The item to update from.
        :param replace_series: Whether the update may replace the series stored for the item.
        """
        # as stored, since the library item leaves out what the current user may not see
        stored = await self._get_stored_metadata(db_id)
        return replace(
            metadata,
            collections=merge_collections(
                stored.collections, update, replace_series=replace_series
            ),
        )

    async def _remove_provider_images(
        self, db_id: int, provider_instance_id: str, paths: set[str] | None = None
    ) -> bool:
        """
        Remove images belonging to a provider from a library item's stored metadata.

        :param db_id: The library (database) id of the item.
        :param provider_instance_id: The provider instance whose images should be removed.
        :param paths: Only remove the provider's images with these paths (all when None).
        :return: True if any images were removed and the db record was updated.
        """
        metadata = await self._get_stored_metadata(db_id)
        if not metadata.images:
            return False
        remaining = UniqueList(
            img
            for img in metadata.images
            if img.provider != provider_instance_id or (paths is not None and img.path not in paths)
        )
        if len(remaining) == len(metadata.images):
            # nothing to remove
            return False
        metadata.images = remaining or None
        await self.mass.music.database.update(
            self.db_table,
            {"item_id": db_id},
            {"metadata": serialize_to_json(metadata)},
        )
        return True

    async def _sync_details_query_parts(
        self, provider_mappings: Iterable[ProviderMapping]
    ) -> tuple[str, str, dict[str, Any]]:
        """
        Return extra (columns, joins, params) for this media type's sync-details query.

        Override in a subclass to select additional lightweight columns needed by the
        library sync change detection for this media type.

        :param provider_mappings: The mappings of the item the provider is syncing.
        """
        return "", "", {}

    def _parse_sync_details_row(self, db_row: Mapping[str, Any]) -> LibraryItemSyncDetails:
        """Parse a raw sync-details db row into a LibraryItemSyncDetails object."""
        return LibraryItemSyncDetails(
            item_id=db_row["item_id"],
            date_added=datetime.fromtimestamp(db_row["timestamp_added"], tz=UTC),
            provider_mappings=self._parse_sync_details_mappings(db_row),
            images=self._parse_sync_details_images(db_row),
            rating=db_row["rating"],
        )

    @final
    def _parse_sync_details_images(self, db_row: Mapping[str, Any]) -> list[MediaItemImage]:
        """Parse the stored images of a sync-details db row."""
        return [MediaItemImage.from_dict(x) for x in json_loads(db_row["images"] or "[]")]

    @final
    def _parse_sync_details_mappings(self, db_row: Mapping[str, Any]) -> set[ProviderMapping]:
        """Parse the aggregated raw provider mapping rows of a sync-details db row."""
        return {
            ProviderMapping(
                item_id=raw_mapping["item_id"],
                provider_domain=raw_mapping["provider_domain"],
                provider_instance=raw_mapping["provider_instance"],
                available=bool(raw_mapping["available"]),
                in_library=parse_optional_bool(raw_mapping["in_library"]),
                is_unique=parse_optional_bool(raw_mapping["is_unique"]),
            )
            for raw_mapping in json_loads(db_row["provider_mappings"])
        }

    def _parse_summary_row(
        self, db_row: Mapping[str, Any], hidden_sources: set[str]
    ) -> MediaItemSummaryType:
        """
        Parse a raw summary db row into a summary item of this controller's media type.

        Override in a subclass to fill additional per-type fields (selected by the
        subclass's summary_query).

        :param db_row: The raw summary db row.
        :param hidden_sources: Music sources hidden from the viewer.
        """
        provider_mappings = self._parse_summary_provider_mappings(db_row)
        return self.summary_item_cls(
            item_id=str(db_row["item_id"]),
            provider="library",
            name=db_row["name"],
            sort_name=db_row["sort_name"],
            favorite=parse_optional_bool(db_row["favorite"]),
            provider_mappings=provider_mappings,
            available=self._summary_available(provider_mappings),
            metadata=self._parse_summary_metadata(db_row, hidden_sources),
        )

    @final
    @staticmethod
    def _parse_summary_provider_mappings(db_row: Mapping[str, Any]) -> set[ProviderMapping]:
        """Hydrate the provider mappings of a summary row into ProviderMapping objects."""
        if not (raw_mappings := db_row["provider_mappings"]):
            return set()
        return {ProviderMapping.from_dict(x) for x in json_loads(raw_mappings)}

    @final
    @staticmethod
    def _summary_available(provider_mappings: set[ProviderMapping]) -> bool:
        """Compute the availability flag from a summary item's provider mappings."""
        # same semantics as the MediaItem.available property
        if not (available_providers := get_global_cache_value("available_providers")):
            return any(x.available for x in provider_mappings)
        if TYPE_CHECKING:
            available_providers = cast("set[str]", available_providers)
        return any(
            x.available and x.provider_instance in available_providers for x in provider_mappings
        )

    @final
    def _parse_summary_metadata(
        self, db_row: Mapping[str, Any], hidden_sources: set[str]
    ) -> MediaItemMetadataSummary:
        """Build the slim metadata of a summary row, carrying only the thumb to show."""
        raw_images = db_row["images"]
        thumb = self._summary_thumb(json_loads(raw_images) if raw_images else None, hidden_sources)
        return MediaItemMetadataSummary(images=UniqueList([thumb]) if thumb else None)

    @final
    @staticmethod
    def _summary_thumb(
        images: list[dict[str, Any]] | None, hidden_sources: set[str]
    ) -> MediaItemImage | None:
        """
        Return the thumb a summary item shows of the given stored (raw) images.

        :param images: The stored (raw) images.
        :param hidden_sources: Music sources hidden from the viewer.
        """
        if not (image := preferred_thumb(images, hidden_sources)):
            return None
        return MediaItemImage(
            type=ImageType.THUMB,
            path=image["path"],
            provider=image["provider"],
            remotely_accessible=image.get("remotely_accessible", False),
        )

    @final
    def _parse_summary_artist_mappings(
        self, db_row: Mapping[str, Any]
    ) -> UniqueList[ItemMappingSummary]:
        """Parse the aggregated slim artist mapping rows of a summary db row."""
        return UniqueList(
            ItemMappingSummary(
                media_type=MediaType.ARTIST,
                item_id=str(raw_mapping["item_id"]),
                provider="library",
                name=raw_mapping["name"],
                sort_name=raw_mapping["sort_name"],
            )
            for raw_mapping in json_loads(db_row["artists"])
        )

    def _parse_collapsed_item(
        self, media_data: str, hidden_sources: set[str], summary: bool
    ) -> ItemCls:
        """Parse the media data of one item in a collapsed listing."""
        item_row = json_loads(media_data)
        if summary:
            return cast("ItemCls", self._parse_summary_row(item_row, hidden_sources))
        return cast(
            "ItemCls", self.item_cls.from_dict(self._parse_db_row(item_row, hidden_sources))
        )

    def _parse_collection_items(
        self, db_row: Mapping[str, Any], hidden_sources: set[str], summary: bool
    ) -> UniqueList[ItemCls]:
        """Parse the items of a collection row."""
        return UniqueList(
            self._parse_collapsed_item(x, hidden_sources, summary)
            for x in json_loads(db_row["media_data"])
        )

    def _parse_collection_row(
        self,
        db_row: Mapping[str, Any],
        items: UniqueList[ItemCls],
        hidden_sources: set[str],
        parents: Sequence[str] = (),
    ) -> MediaCollection[ItemCls]:
        """Return the collection of a collection row, holding the given items."""
        return MediaCollection[ItemCls](
            item_id=get_collection_item_id(
                db_row["name"], self.media_type, db_row["account"], parents
            ),
            name=db_row["name"],
            provider="library",
            provider_mappings=set(),
            items=items,
            metadata=self._parse_collection_metadata(db_row, hidden_sources),
            collection_type=CollectionType(db_row["collection_type"]),
        )

    def _collection_entry_clause(
        self, query_params: dict[str, Any], provider_filter: list[str] | None
    ) -> str:
        """
        Return the SQL clause for a collection entry that counts, in a query over its item.

        A series always does. A folder does while its account is visible and still has the
        item in its library.

        :param query_params: Query params dict; the clause's bound params are added to it.
        :param provider_filter: Only count the folders of these provider instances.
        """
        account = "json_extract(iter_coll.value, '$.provider_instance')"
        accounts = provider_filter or sorted(self._hidden_sources())
        account_filter = ""
        if accounts:
            for idx, provider_instance in enumerate(accounts):
                query_params[f"collection_account_{idx}"] = provider_instance
            params = ", ".join(f":collection_account_{idx}" for idx in range(len(accounts)))
            account_filter = f" AND {account} {'IN' if provider_filter else 'NOT IN'} ({params})"
        # the unary + keeps SQLite from walking all mappings of the account for each item
        return f"""({account} IS NULL OR EXISTS(
            SELECT 1 FROM provider_mappings
            WHERE provider_mappings.item_id = source_items.item_id
                AND provider_mappings.media_type = '{self.media_type.value}'
                AND +provider_mappings.provider_instance = {account}
                AND provider_mappings.in_library = 1{account_filter}))"""

    def _collection_level_clause(
        self, query_params: dict[str, Any], collection: CollectionPath | None
    ) -> str:
        """Return the SQL clause for the entries in the collection or below, all without one."""
        if collection is None:
            return "1"
        query_params["collection_provider"] = collection.provider_instance
        conditions = ["collection_account IS :collection_provider"]
        for idx, title in enumerate(collection.titles):
            query_params[f"collection_title_{idx}"] = title
            conditions.append(
                f"json_extract(collection_path, '$[{idx}]') = :collection_title_{idx}"
            )
        return " AND ".join(conditions)

    def _parse_collection_metadata(
        self, db_row: Mapping[str, Any], hidden_sources: set[str]
    ) -> MediaCollectionMetadata:
        """Return the metadata computed over all items of a collection row."""
        raw_metadata = db_row["collection_metadata"]
        metadata = json_loads(raw_metadata) if raw_metadata else {}
        # the covers of the first books with a thumb, less those the viewer can't be shown
        thumbs = [
            self._summary_thumb([thumb], hidden_sources)
            for images in metadata.get("covers") or []
            if (thumb := usable_thumb(images, hidden_sources))
        ]
        return MediaCollectionMetadata(
            images=UniqueList(thumb for thumb in thumbs if thumb) or None,
            total_items=metadata.get("total_items"),
            duration=metadata.get("duration"),
            fully_played=parse_optional_bool(metadata.get("fully_played")),
            in_progress=parse_optional_bool(metadata.get("in_progress")),
        )

    async def _adapt_query_for_collections(
        self,
        sql_query: str,
        query_params: dict[str, Any],
        summary: bool,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        collection: CollectionPath | None = None,
        search: str | None = None,
        random_seed: int | None = None,
        scope_query: str | None = None,
        provider_filter: list[str] | None = None,
    ) -> str:
        """
        Wrap a listing query so the items of a collection come back as one collection row.

        :param collection: Only return the content of this collection: a row for each of its
            subfolders, one without a name for its own items, and a total over all of them.
        :param scope_query: The query of all items in scope, which the metadata of a
            collection is computed over. None when sql_query applies no view filters
            (favorite, genre, played).
        :param provider_filter: Only return the folders of these provider instances.
        """
        if (json_object := self._collection_json_objects.get(summary)) is None:
            # get column names of base query
            db_rows = await self.mass.music.database.get_rows_from_query(
                sql_query, query_params, limit=1, offset=0
            )
            # create a sql json_object which queries all these columns
            if db_rows:
                json_object = (
                    "json_object(" + ",".join([f"'{x}',{x}" for x in db_rows[0].keys()]) + ")"  # noqa: SIM118
                )
                self._collection_json_objects[summary] = json_object
            else:
                json_object = "json_object()"

        collections_column = "collections" if summary else "json_extract(metadata, '$.collections')"
        images_column = "images" if summary else "json_extract(metadata, '$.images')"
        # all books in scope make a collection's metadata, the ones in view its items
        scope_table = f"scope_table as ({scope_query})," if scope_query else ""
        extract_source = "scope_table" if scope_query else "joined_table"
        in_view = "item_id IN (SELECT item_id FROM joined_table)" if scope_query else "1"

        # the sort fields a collapsed listing offers: those aggregated per collection below
        supported_sort_fields = {
            SortField.NAME,
            SortField.SORT_NAME,
            SortField.TIMESTAMP_ADDED,
            SortField.TIMESTAMP_MODIFIED,
            SortField.LAST_PLAYED,
            SortField.PLAY_COUNT,
            SortField.RANDOM,
            SortField.RANDOM_PLAY_COUNT,
        }

        # additional order options subject to media type
        # single is targeting a single media item, collection the aggregated ones
        single_extra_order_keys = ""
        collection_extra_order_keys = ""
        entry_clause = self._collection_entry_clause(query_params, provider_filter)
        # the titles down to the folder of an item, of which a listing shows one level
        path_column = """CASE WHEN json_extract(iter_coll.value, '$.provider_instance') IS NULL
            THEN json_array(json_extract(iter_coll.value, '$.title'))
            ELSE json_insert(
                COALESCE(json_extract(iter_coll.value, '$.parents'), '[]'),
                '$[#]',
                json_extract(iter_coll.value, '$.title')
            ) END"""
        level = len(collection.titles) if collection else 0
        title_column = (
            f"CASE WHEN NOT is_total THEN json_extract(collection_path, '$[{level}]') END"
        )
        # the order of the items within a collection, which the covers follow as well: by
        # folder, where the subfolders of a folder come before its own items, then by sequence
        # (the separators of the path sort before any character of a title)
        sequence_order = """
                replace(replace(collection_path, '","', char(1)), '"]', char(2)) COLLATE NOCASE,
                -- null case
                CASE WHEN collection_sequence IS NULL THEN 1 ELSE 0 END,
                -- numeric before text
                CASE WHEN collection_sequence_is_numeric THEN 0 ELSE 1 END,
                -- order NUMERIC
                CASE WHEN collection_sequence_is_numeric
                    THEN CAST(collection_sequence AS REAL)
                END,
                -- order TEXT
                CASE WHEN NOT collection_sequence_is_numeric
                    THEN collection_sequence
                END COLLATE NOCASE,
                -- order by media name if no sequence given
                CASE
                    WHEN collection_sequence IS NULL
                    THEN media_name
                END COLLATE NOCASE"""

        # the played state of a collection, from the columns this media type has
        collection_extract_keys = ""
        fully_played_stat = in_progress_stat = duration_stat = "NULL"
        if self.media_type == MediaType.AUDIOBOOK:
            single_extra_order_keys = "duration,"
            collection_extra_order_keys = "SUM(duration) as duration,"
            collection_extract_keys = "fully_played, resume_position_ms,"
            duration_stat = "SUM(duration)"
            fully_played_stat = "MIN(COALESCE(fully_played, 0))"
            # some book started or finished, but not all of them finished
            in_progress_stat = (
                "MAX(COALESCE(fully_played, 0) OR COALESCE(resume_position_ms, 0) > 0)"
                f" AND NOT {fully_played_stat}"
            )
            supported_sort_fields.add(SortField.DURATION)
        elif self.media_type == MediaType.ALBUM:
            single_extra_order_keys = "year,"
            collection_extra_order_keys = "MIN(CASE WHEN in_view THEN year END) as year,"
            supported_sort_fields.add(SortField.YEAR)

        # the items of the listing that are in no collection
        singles = f"""
            UNION ALL

            SELECT 'single', NULL, NULL, item_id as random_item_id, name, search_name, search_sort_name,
                timestamp_added, timestamp_modified, last_played, play_count,
                {single_extra_order_keys}
                NULL as collection_metadata,
                {json_object} FROM joined_table as source_items
                WHERE {collections_column} IS NULL
                    OR {collections_column} = '[]'
                    OR NOT EXISTS(
                        SELECT 1 FROM json_each({collections_column}) as iter_coll
                        WHERE {entry_clause}
                    )"""

        sql_query = f"""
        SELECT * FROM (

            WITH
                joined_table as ({sql_query}),
                {scope_table}
                collection_extract as (
                    SELECT
                        item_id,
                        name as media_name,
                        timestamp_added,
                        timestamp_modified,
                        last_played,
                        play_count,
                        {single_extra_order_keys}
                        {collection_extract_keys}
                        {in_view} as in_view,
                        {images_column} as images,
                        EXISTS(
                            SELECT 1 FROM json_each({images_column}) as iter_img
                            WHERE json_extract(iter_img.value, '$.type') = 'thumb'
                        ) as has_thumb,
                        json_extract(iter_coll.value, '$.provider_instance') as collection_account,
                        -- entries stored before the type existed are all series
                        COALESCE(
                            json_extract(iter_coll.value, '$.collection_type'),
                            '{CollectionType.SERIES.value}'
                        ) as collection_type,
                        {path_column} as collection_path,
                        json_extract(iter_coll.value, '$.sequence') as collection_sequence,
                        json_extract(iter_coll.value, '$.search_title') as collection_search_title,
                        json_extract(iter_coll.value, '$.search_sort_title') as collection_search_sort_title,
                        CASE
                            WHEN json_type(iter_coll.value, '$.sequence') IN ('integer', 'real')
                            THEN 1
                            WHEN json_type(iter_coll.value, '$.sequence') = 'text'
                                AND json_valid(json_extract(iter_coll.value, '$.sequence'))
                            THEN CASE
                                WHEN json_type(json_extract(iter_coll.value, '$.sequence'))
                                    IN ('integer', 'real')
                                THEN 1
                                ELSE 0
                            END
                            ELSE 0
                        END as collection_sequence_is_numeric,
                        -- only the items in view are listed, so only they need their data
                        CASE WHEN {in_view} THEN {json_object} END as media_data
                    FROM (
                        SELECT * FROM {extract_source}
                    ) as source_items, json_each({collections_column}) as iter_coll
                    WHERE {entry_clause}
                ),
                collection_level as (
                    SELECT
                        *,
                        {title_column} as collection_title,
                        -- the search titles are those of the folder an item is in
                        json_array_length(collection_path) = {level + 1} as own_search_title,
                        -- several subfolders of a collection may hold the same item
                        ROW_NUMBER() OVER (
                            PARTITION BY is_total, collection_account, {title_column}, item_id
                            ORDER BY {sequence_order}
                        ) as item_rank
                    FROM collection_extract,
                        (SELECT 0 as is_total {"UNION ALL SELECT 1" if collection else ""})
                    WHERE {self._collection_level_clause(query_params, collection)}
                )
            SELECT
                CASE WHEN is_total THEN 'total' ELSE 'collection' END as type,
                collection_account as account,
                MIN(collection_type) as collection_type,
                MIN(CASE WHEN in_view THEN item_id END) as random_item_id,
                collection_title as name,
                COALESCE(
                    MAX(CASE WHEN own_search_title THEN collection_search_title END),
                    replace(lower(collection_title),' ','')
                ) AS search_name,
                COALESCE(
                    MAX(CASE WHEN own_search_title THEN collection_search_sort_title END),
                    replace(lower(collection_title),' ','')
                ) AS search_sort_name,
                MAX(CASE WHEN in_view THEN timestamp_added END) as timestamp_added,
                MAX(CASE WHEN in_view THEN timestamp_modified END) as timestamp_modified,
                MAX(CASE WHEN in_view THEN last_played END) as last_played,
                SUM(CASE WHEN in_view THEN play_count END) as play_count,
                {collection_extra_order_keys}
                json_object(
                    'total_items', COUNT(*),
                    'duration', {duration_stat},
                    'fully_played', {fully_played_stat},
                    'in_progress', {in_progress_stat},
                    'covers', json_group_array(json(images))
                        FILTER (WHERE has_thumb AND cover_rank <= {COLLECTION_COVER_COUNT})
                ) as collection_metadata,
                json_group_array(media_data) FILTER (WHERE in_view AND NOT is_total) as media_data
            FROM (
                SELECT *,
                    ROW_NUMBER() OVER (
                        PARTITION BY is_total, collection_account, collection_title, has_thumb
                        ORDER BY {sequence_order}
                    ) as cover_rank
                FROM collection_level
                WHERE item_rank = 1
                -- NOTE: The following ORDER_BY to control the aggregation order of json_group_array is undocumented sqlite behavior
                -- Confirmed working with sqlite 3.40.1 & 3.53
                -- Once our image moves to sqlite 3.44 we can and should make use of ORDER_BY in the aggregate itself
                ORDER BY is_total, collection_account, collection_title, {sequence_order}
            )
            GROUP BY is_total, collection_account, collection_title
            HAVING MAX(in_view)
            {"" if collection else singles}
        )
        """

        if collection:
            sql_query += " ORDER BY name IS NULL, name COLLATE NOCASE"
            return sql_query

        if search:
            sql_query += " WHERE search_name LIKE :search"

        if sort_field:
            if sort_field not in supported_sort_fields:
                self.logger.warning(
                    "%s is not supported as sort field for collections", sort_field.value
                )
                sort_field, sort_direction = SortField.NAME, None
            # the derived query has no table to qualify the columns with
            if random_seed is not None and sort_field in RANDOM_SORT_FIELDS:
                # Collapsed rows use their smallest member id; the rest resolves shared-id ties.
                order = self._seeded_random_sort_sql(
                    sort_field,
                    random_seed,
                    query_params,
                    item_id_sql="random_item_id",
                    play_count_sql="play_count",
                )
                sql_query += f" ORDER BY {order}, type, name, account"
            else:
                sql_query += f" ORDER BY {self._render_sort_sql(sort_field, sort_direction, None)}"

        return sql_query

    async def _merge_library_items(self, target_id: int, source_id: int) -> tuple[ItemCls, ItemCls]:
        """Merge the source library item into the target while the controller lock is held."""
        target_item = await self.get_library_item(target_id)
        source_item = await self.get_library_item(source_id)
        await self._validate_library_item_merge(target_item, source_item)
        target_row = await self.mass.music.database.get_row(self.db_table, {"item_id": target_id})
        source_row = await self.mass.music.database.get_row(self.db_table, {"item_id": source_id})
        assert target_row is not None
        assert source_row is not None
        timestamps_added = tuple(
            timestamp
            for timestamp in (
                int(target_row["timestamp_added"] or 0),
                int(source_row["timestamp_added"] or 0),
            )
            if timestamp
        )

        token = SUPPRESS_MEDIA_ITEM_UPDATES.set(True)
        try:
            source_mappings = source_item.provider_mappings
            source_item.provider_mappings = set()
            try:
                await self._update_library_item_for_merge(target_id, source_item)
            finally:
                source_item.provider_mappings = source_mappings

            await self.mass.music.database.execute_write(
                f"""
                UPDATE {self.db_table}
                SET play_count = CASE item_id
                    WHEN :target_id THEN :merged_play_count
                    WHEN :source_id THEN 0
                END
                WHERE item_id IN (:target_id, :source_id)
                """,
                {
                    "target_id": target_id,
                    "source_id": source_id,
                    "merged_play_count": int(target_row["play_count"] or 0)
                    + int(source_row["play_count"] or 0),
                },
            )
            await self.mass.music.database.update(
                self.db_table,
                {"item_id": target_id},
                {
                    "last_played": max(
                        int(target_row["last_played"] or 0), int(source_row["last_played"] or 0)
                    ),
                    "timestamp_added": min(timestamps_added) if timestamps_added else 0,
                },
            )
            await self._merge_genre_mappings(target_id, source_id)
            await self._merge_library_item_references(target_id, source_id)
            await self._merge_library_playlog(target_id, source_id)
            await self.mass.music.favorites.move_item(self.media_type, source_id, target_id)
            # the transfer commits in steps (see `deferred_commit`), so it is ordered to
            # leave the source repairable wherever it is cut short: relations are copied
            # rather than moved, and only dropped once the target holds them and the
            # provider mappings. A source that kept its relations stays a duplicate a
            # later merge can finish; one that lost its mappings is cleaned up.
            await self._copy_library_item_relations(target_id, source_id)
            await self.mass.music.database.execute_write(
                f"UPDATE {DB_TABLE_PROVIDER_MAPPINGS} SET item_id = :target_id "
                "WHERE media_type = :media_type AND item_id = :source_id",
                {
                    "target_id": target_id,
                    "source_id": source_id,
                    "media_type": self.media_type.value,
                },
            )
            await self._drop_library_item_relations(source_id)
            await MediaControllerBase.remove_item_from_library(self, source_id, recursive=False)
            merged_item = await self.get_library_item(target_id)
        finally:
            SUPPRESS_MEDIA_ITEM_UPDATES.reset(token)

        return source_item, merged_item

    async def _add_provider_mappings(
        self, db_id: int, provider_mappings: Iterable[ProviderMapping], merge_conflicts: bool
    ) -> list[ProviderMapping]:
        """
        Add provider mappings to a library item and return the ones that were added.

        An unavailable mapping the item already holds is marked available again when it
        is passed in as available.

        :param db_id: The library item ID to add mappings to.
        :param provider_mappings: The provider mappings to add.
        :param merge_conflicts: Whether a mapping another library item holds merges that
            item into this one; otherwise such a mapping is left out.
        """
        mappings = list(dict.fromkeys(provider_mappings))
        if not mappings:
            return []
        # ownership is checked under the same lock as the write, so a mapping another
        # item claims concurrently cannot slip through
        async with self._db_add_lock:
            library_item = await self.get_library_item(db_id)
            # the copies for sibling provider instances pass the ownership check as well;
            # a copy another item holds merges that item or drops the group, never moves it
            mappings += sibling_instance_mappings(
                self.mass, mappings, library_item.provider_mappings
            )
            for mapping in list(mappings):
                if mapping not in mappings:
                    continue  # dropped along with its group
                existing_item = await self.get_library_item_by_prov_id(
                    mapping.item_id, mapping.provider_instance
                )
                if existing_item is None or int(existing_item.item_id) == db_id:
                    continue
                if merge_conflicts:
                    self.logger.debug(
                        "merging item id %s into item id %s based on provider mapping",
                        existing_item.item_id,
                        library_item.item_id,
                    )
                    library_item = await self._merge_library_items_batched(
                        db_id, int(existing_item.item_id)
                    )
                else:
                    self.logger.debug(
                        "Not linking %s/%s to %s item id %s: it belongs to item id %s",
                        mapping.provider_instance,
                        mapping.item_id,
                        self.media_type.value,
                        db_id,
                        existing_item.item_id,
                    )
                    # the copies for the sibling instances go with it: a later update
                    # would expand a kept copy right back onto the claimed instance
                    claimed = (mapping.provider_domain, mapping.item_id)
                    mappings = [x for x in mappings if (x.provider_domain, x.item_id) != claimed]

            added = [x for x in mappings if x not in library_item.provider_mappings]
            # a mapping found again is available again, e.g. after playback marked it unavailable
            revived = [
                x
                for x in library_item.provider_mappings
                if not x.available and any(m == x and m.available for m in mappings)
            ]
            if not added and not revived:
                return []
            for mapping in revived:
                mapping.available = True
            library_item.provider_mappings.update(added)
            await self.set_provider_mappings(db_id, library_item.provider_mappings)
            self.mass.signal_event(EventType.MEDIA_ITEM_UPDATED, library_item.uri, library_item)
            return added

    async def _merge_library_items_batched(self, target_id: int, source_id: int) -> ItemCls:
        """Merge library items while batching the transfer's database writes."""
        async with self.mass.music.database.deferred_commit():
            source_item, merged_item = await self._merge_library_items(target_id, source_id)
        if not SUPPRESS_MEDIA_ITEM_UPDATES.get():
            self.mass.signal_event(EventType.MEDIA_ITEM_DELETED, source_item.uri, source_item)
            self.mass.signal_event(EventType.MEDIA_ITEM_UPDATED, merged_item.uri, merged_item)
        return merged_item

    async def _validate_library_item_merge(self, target: ItemCls, source: ItemCls) -> None:
        """Validate that the target and source items can be merged."""
        if target.media_type != self.media_type or source.media_type != self.media_type:
            msg = "Library items must have the controller's media type"
            raise InvalidDataError(msg)

    async def _update_library_item_for_merge(self, item_id: int, update: ItemCls) -> None:
        """Merge model state into an existing library item."""
        await self._update_library_item(item_id, update)

    async def _update_library_item_from_provider(self, item_id: int, update: ItemCls) -> None:
        """Replace the library item's data with the given provider item."""
        await self._update_library_item(item_id, update, overwrite=True)

    async def _after_provider_mapping_removed(  # noqa: B027
        self, db_id: int, provider_instance_id: str
    ) -> None:
        """Handle a single provider mapping removed from a library item that is kept."""

    async def _refresh_from_provider_mapping(
        self, db_id: int, mapping: ProviderMapping, provider_item: ItemCls | None = None
    ) -> bool:
        """
        Rebuild a library item from one of its provider mappings, return True on success.

        :param db_id: Library id of the item.
        :param mapping: The mapping to rebuild the item from.
        :param provider_item: The item of that mapping, fetched when not given.
        """
        try:
            update = provider_item or await self.get_provider_item(
                mapping.item_id,
                mapping.provider_instance,
                allow_fallback=False,
                strict_provider_instance=True,
            )
        except REFRESH_FETCH_ERRORS as err:
            self.logger.debug(
                "Unable to refresh item id %s from %s/%s: %s",
                db_id,
                mapping.provider_instance,
                mapping.item_id,
                err,
            )
            return False
        # the overwrite re-inserts the mapping rows, so carry over the stored in_library state
        for prov_mapping in update.provider_mappings:
            if prov_mapping.in_library is None and (
                prov_mapping.provider_instance,
                prov_mapping.item_id,
            ) == (mapping.provider_instance, mapping.item_id):
                prov_mapping.in_library = mapping.in_library
        async with self.mass.music.database.deferred_commit():
            await self._update_library_item_from_provider(db_id, update)
        return True

    async def _set_main_artists(
        self,
        table: str,
        item_column: str,
        db_id: int,
        artists: Iterable[Artist | ItemMapping],
        overwrite: bool = False,
    ) -> None:
        """
        Store the main artists of an album or track.

        An empty set of artists never clears the stored rows.

        :param table: The table holding the main artists of the item's media type.
        :param item_column: The column of that table holding the item's library id.
        :param db_id: Library id of the item.
        :param artists: The main artists.
        :param overwrite: Replace the stored main artists rather than adding to them.
        """
        all_artists = list(artists)
        if not all_artists:
            if overwrite:
                # a caller asking to replace all artists with none is a bug,
                # so keep the stored rows and make the attempt visible
                self.logger.warning(
                    "Ignoring request to clear all artists of %s id %s",
                    self.media_type.value,
                    db_id,
                )
            return
        # look up all artists first so a failing lookup leaves the stored rows untouched
        artist_ids = [
            await self.mass.music.artists.get_or_add_library_artist_id(artist)
            for artist in all_artists
        ]
        if overwrite:
            await self.mass.music.database.delete(table, {item_column: db_id})
        for artist_id in artist_ids:
            await self.mass.music.database.insert_or_replace(
                table, {item_column: db_id, "artist_id": artist_id}
            )

    async def _copy_library_item_relations(self, target_id: int, source_id: int) -> None:
        """Copy the relations that reference the merged media item onto the target."""
        for table, item_column in self._library_item_relations():
            columns = RELATION_TABLE_COLUMNS[table]
            selected = ", ".join(
                ":target_id" if column == item_column else column for column in columns
            )
            await self.mass.music.database.execute_write(
                f"INSERT OR IGNORE INTO {table}({', '.join(columns)}) "
                f"SELECT {selected} FROM {table} WHERE {item_column} = :source_id",
                {"target_id": target_id, "source_id": source_id},
            )

    async def _drop_library_item_relations(self, source_id: int) -> None:
        """Drop the relations of a merged media item once the target holds them."""
        for table, item_column in self._library_item_relations():
            await self.mass.music.database.delete(table, {item_column: source_id})

    def _library_item_relations(self) -> tuple[tuple[str, str], ...]:
        """Return the (table, column) pairs holding relations to this controller's items."""
        if self.media_type == MediaType.ALBUM:
            return (
                (DB_TABLE_ALBUM_ARTISTS, "album_id"),
                (DB_TABLE_ALBUM_TRACKS, "album_id"),
            )
        if self.media_type == MediaType.ARTIST:
            return (
                (DB_TABLE_ALBUM_ARTISTS, "artist_id"),
                (DB_TABLE_AUDIOBOOK_ARTISTS, "artist_id"),
                (DB_TABLE_TRACK_ARTISTS, "artist_id"),
            )
        if self.media_type == MediaType.AUDIOBOOK:
            return ((DB_TABLE_AUDIOBOOK_ARTISTS, "audiobook_id"),)
        if self.media_type == MediaType.TRACK:
            return (
                (DB_TABLE_ALBUM_TRACKS, "track_id"),
                (DB_TABLE_TRACK_ARTISTS, "track_id"),
            )
        return ()

    async def _merge_library_item_references(self, target_id: int, source_id: int) -> None:
        """Transfer references to the source item owned by specialized controllers."""
        return

    async def _merge_genre_mappings(self, target_id: int, source_id: int) -> None:
        """Transfer genre mappings and exclusions to the target item."""
        values = {
            "target_id": target_id,
            "source_id": source_id,
            "media_type": self.media_type.value,
        }
        await self.mass.music.database.execute_write(
            f"""
            INSERT INTO {DB_TABLE_GENRE_MEDIA_ITEM_MAPPING}(
                genre_id, media_id, media_type, alias, is_derived, is_manual
            )
            SELECT genre_id, :target_id, media_type, alias, is_derived, is_manual
            FROM {DB_TABLE_GENRE_MEDIA_ITEM_MAPPING}
            WHERE media_id = :source_id AND media_type = :media_type
            ON CONFLICT(genre_id, media_id, media_type) DO UPDATE SET
                alias = CASE
                    WHEN excluded.is_manual AND NOT is_manual
                    THEN COALESCE(excluded.alias, alias)
                    ELSE COALESCE(alias, excluded.alias)
                END,
                is_derived = is_derived OR excluded.is_derived,
                is_manual = is_manual OR excluded.is_manual
            """,
            values,
        )
        await self.mass.music.database.execute_write(
            f"""
            INSERT OR IGNORE INTO {DB_TABLE_GENRE_MEDIA_ITEM_EXCLUSION}(
                genre_id, media_id, media_type
            )
            SELECT genre_id, :target_id, media_type
            FROM {DB_TABLE_GENRE_MEDIA_ITEM_EXCLUSION}
            WHERE media_id = :source_id AND media_type = :media_type
            """,
            values,
        )
        await self.mass.music.database.delete(
            DB_TABLE_GENRE_MEDIA_ITEM_MAPPING,
            {"media_id": source_id, "media_type": self.media_type.value},
        )
        await self.mass.music.database.delete(
            DB_TABLE_GENRE_MEDIA_ITEM_EXCLUSION,
            {"media_id": source_id, "media_type": self.media_type.value},
        )

    async def _merge_genre_references(self, target_id: int, source_id: int) -> None:
        """Transfer media mappings and exclusions that point to the source genre."""
        values = {"target_id": target_id, "source_id": source_id}
        await self.mass.music.database.execute_write(
            f"""
            INSERT INTO {DB_TABLE_GENRE_MEDIA_ITEM_MAPPING}(
                genre_id, media_id, media_type, alias, is_derived, is_manual
            )
            SELECT :target_id, media_id, media_type, alias, is_derived, is_manual
            FROM {DB_TABLE_GENRE_MEDIA_ITEM_MAPPING}
            WHERE genre_id = :source_id
            ON CONFLICT(genre_id, media_id, media_type) DO UPDATE SET
                alias = CASE
                    WHEN excluded.is_manual AND NOT is_manual
                    THEN COALESCE(excluded.alias, alias)
                    ELSE COALESCE(alias, excluded.alias)
                END,
                is_derived = is_derived OR excluded.is_derived,
                is_manual = is_manual OR excluded.is_manual
            """,
            values,
        )
        await self.mass.music.database.execute_write(
            f"""
            INSERT OR IGNORE INTO {DB_TABLE_GENRE_MEDIA_ITEM_EXCLUSION}(
                genre_id, media_id, media_type
            )
            SELECT :target_id, media_id, media_type
            FROM {DB_TABLE_GENRE_MEDIA_ITEM_EXCLUSION}
            WHERE genre_id = :source_id
            """,
            values,
        )
        await self.mass.music.database.delete(
            DB_TABLE_GENRE_MEDIA_ITEM_MAPPING, {"genre_id": source_id}
        )
        await self.mass.music.database.delete(
            DB_TABLE_GENRE_MEDIA_ITEM_EXCLUSION, {"genre_id": source_id}
        )

    async def _merge_library_playlog(self, target_id: int, source_id: int) -> None:
        """Transfer playback references while preserving individual completed plays."""
        values = {
            "target_id": target_id,
            "source_id": source_id,
            "media_type": self.media_type.value,
        }
        await self.mass.music.database.execute_write(
            f"""
            INSERT INTO {DB_TABLE_MEDIA_PROGRESS}(
                item_id, provider, media_type, name, image, artists, timestamp,
                fully_played, seconds_played, userid, queue_id, user_initiated, playback_speed
            )
            SELECT
                :target_id, provider, media_type, name, image, artists, timestamp,
                fully_played, seconds_played, userid, queue_id, user_initiated, playback_speed
            FROM {DB_TABLE_MEDIA_PROGRESS}
            WHERE item_id = :source_id AND provider = 'library' AND media_type = :media_type
            ON CONFLICT(item_id, provider, media_type, userid) DO UPDATE SET
                name = CASE WHEN excluded.timestamp > timestamp THEN excluded.name ELSE name END,
                image = CASE WHEN excluded.timestamp > timestamp THEN excluded.image ELSE image END,
                artists = CASE WHEN excluded.timestamp > timestamp THEN excluded.artists ELSE artists END,
                timestamp = MAX(timestamp, excluded.timestamp),
                fully_played = CASE
                    WHEN excluded.timestamp > timestamp THEN excluded.fully_played ELSE fully_played
                END,
                seconds_played = CASE
                    WHEN excluded.timestamp > timestamp THEN excluded.seconds_played
                    ELSE seconds_played
                END,
                queue_id = CASE
                    WHEN excluded.timestamp > timestamp THEN excluded.queue_id ELSE queue_id
                END,
                user_initiated = user_initiated OR excluded.user_initiated,
                playback_speed = CASE
                    WHEN excluded.timestamp > timestamp THEN excluded.playback_speed
                    ELSE playback_speed
                END
            """,
            values,
        )
        await self.mass.music.database.delete(
            DB_TABLE_MEDIA_PROGRESS,
            {
                "item_id": source_id,
                "provider": "library",
                "media_type": self.media_type.value,
            },
        )
        for table in (DB_TABLE_PLAY_HISTORY, DB_TABLE_LISTENING_SESSIONS):
            await self.mass.music.database.execute_write(
                f"UPDATE {table} SET item_id = :target_id "
                "WHERE item_id = :source_id AND provider = 'library' AND media_type = :media_type",
                values,
            )
        # OR REPLACE leaves one entry for a user who hid both items
        await self.mass.music.database.execute_write(
            f"UPDATE OR REPLACE {DB_TABLE_STATISTICS_HIDDEN_TRACKS} SET item_id = :target_id "
            "WHERE item_id = :source_id AND provider = 'library' AND media_type = :media_type",
            values,
        )
        if self.media_type != MediaType.ARTIST:
            return

        matching_credit = """
            CASE WHEN credit.type = 'object' THEN
                json_extract(credit.value, '$.provider') = 'library'
                AND CAST(json_extract(credit.value, '$.item_id') AS TEXT) = :source_id
            ELSE 0 END
        """
        # These are playback snapshots, not live artist records: only redirect their
        # identity, keeping the historical names, artwork and separate play events.
        for table in (DB_TABLE_MEDIA_PROGRESS, DB_TABLE_PLAY_HISTORY):
            await self.mass.music.database.execute_write(
                f"""
                UPDATE {table}
                SET artists = (
                    SELECT json_group_array(json(
                        CASE WHEN {matching_credit}
                            THEN json_set(
                                credit.value,
                                '$.item_id', :target_id,
                                '$.uri', :target_uri
                            )
                            ELSE {table}.artists -> credit.key
                        END
                    ))
                    FROM json_each({table}.artists) AS credit
                )
                WHERE CASE WHEN json_valid(artists) THEN json_type(artists) END = 'array'
                    AND EXISTS (
                        SELECT 1
                        FROM json_each(
                            CASE WHEN json_valid(artists) THEN artists ELSE '[]' END
                        ) AS credit
                        WHERE {matching_credit}
                    )
                """,
                {
                    "source_id": str(source_id),
                    "target_id": str(target_id),
                    "target_uri": create_uri(MediaType.ARTIST, "library", str(target_id)),
                },
            )
