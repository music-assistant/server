"""Manage MediaItems of type Playlist."""

from __future__ import annotations

import asyncio
import time
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import AsyncGenerator, AsyncIterable, Sequence
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass, replace
from functools import partial
from itertools import batched
from typing import TYPE_CHECKING, Any, Final, cast

from aiohttp import ClientError
from music_assistant_models.access import PlaylistAccess
from music_assistant_models.auth import Scope, UserRole
from music_assistant_models.enums import (
    EventType,
    ListingType,
    MediaType,
    PlaylistMatchPolicy,
    ProviderFeature,
    ProviderSharing,
    ProviderType,
    SortDirection,
    SortField,
    TaskStatus,
)
from music_assistant_models.errors import (
    InsufficientPermissions,
    InvalidDataError,
    InvalidProviderURI,
    MediaNotFoundError,
    ProviderPermissionDenied,
    ProviderUnavailableError,
    ResourceBusyError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)
from music_assistant_models.helpers import create_safe_string
from music_assistant_models.media_items import (
    Album,
    Playlist,
    PlaylistSummary,
    ProviderMapping,
    Track,
)

from music_assistant.constants import (
    DB_TABLE_PLAYLIST_TRACK_MEMBERSHIP,
    DB_TABLE_PLAYLISTS,
    EXTERNAL_ID_PROVIDER,
    HOMEASSISTANT_SYSTEM_USER,
    PLAYLIST_MEDIA_TYPES,
    PlaylistPlayableItem,
)
from music_assistant.controllers.music.constants import (
    CACHE_CATEGORY_SEARCH_RESULTS,
    LISTING_CACHE_EXPIRATION,
    PLUGIN_PLAYLIST_CACHE_EXPIRATION,
)
from music_assistant.controllers.music.favorites import with_user_favorites
from music_assistant.controllers.music.listing import apply_listing, resolve_listing_sort
from music_assistant.controllers.music.listing_cache import (
    Listing,
    cached_listing,
    invalidate_listings,
    kept_listing,
)
from music_assistant.controllers.streams.stream_sources import (
    StreamSourceMode,
    read_stream_source_policy,
)
from music_assistant.controllers.tasks.context import (
    get_current_task,
    report_current_task_failure,
    set_current_task_report,
    update_current_task_progress,
    update_current_task_progress_text,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    has_scope,
    set_current_user,
)
from music_assistant.helpers.compare import TrackMatchConfidence, match_policy_minimum_confidence
from music_assistant.helpers.database import UNSET
from music_assistant.helpers.json import json_loads, serialize_to_json
from music_assistant.helpers.playlists import (
    PlaylistItem,
    escape_markdown,
    generate_m3u,
    media_item_to_playlist_item,
)
from music_assistant.helpers.provider_access import (
    access_allows,
    may_write_to_source,
    source_owner,
    visible_music_sources,
)
from music_assistant.helpers.throttle_retry import (
    RequestPriority,
    is_rate_limit_error,
    request_priority,
)
from music_assistant.helpers.uri import create_uri, parse_uri
from music_assistant.helpers.util import collect_cooperatively
from music_assistant.models.media_capabilities import MediaCatalogMixin
from music_assistant.models.music_provider import (
    PROVIDER_FETCH_ERRORS,
    MusicProvider,
    provider_fetch_log_level,
)

from .audiobooks import AudiobooksController
from .base import MediaControllerBase
from .radio import RadioController
from .tracks import (
    PROVIDER_MATCH_ERRORS,
    ProviderMatchFailures,
    TrackProviderMatch,
    TracksController,
    rate_limit_issue,
)

_PROVIDER_PLAYLIST_ADD_BATCH_SIZE: Final[int] = 100
# how many playlists one track_playlists lookup may fetch live from a provider that has
# no membership indexed yet; the rest are answered from the index (or not at all) so a
# single lookup can never burn a provider's quota, however large the library is
_TRACK_PLAYLISTS_LIVE_BUDGET: Final[int] = 8
# how long a provider that rate-limited a lookup is left alone by it afterwards
_TRACK_PLAYLISTS_COOLDOWN: Final[int] = 15 * 60
# where an index fill writes its rows in one go
_MEMBERSHIP_INDEX_BATCH_SIZE: Final[int] = 1000
_MIGRATION_REPORT_DETAIL_LIMIT: Final[int] = 200
_MIGRATION_RESOLVE_BATCH_SIZE: Final[int] = 5
_MIGRATION_VERIFY_RETRY_DELAYS: Final[tuple[int, ...]] = (1, 2, 4)
_PLAYLIST_REMOVE_TASK_DOMAIN: Final[str] = "playlist_remove_tracks"
# on top of the fetch failures, a provider may offer no playlist details at all
_PLAYLIST_DETAILS_ERRORS: Final[tuple[type[Exception], ...]] = (
    *PROVIDER_FETCH_ERRORS,
    NotImplementedError,
)
# the items of a playlist that can't be listed for the user are looked up one by one instead;
# a service that is unreachable or asks to wait ends the add, as each lookup would hit it too
_PARENT_LISTING_ERRORS: Final[tuple[type[Exception], ...]] = (
    InsufficientPermissions,
    InvalidDataError,
    MediaNotFoundError,
    NotImplementedError,
    ProviderPermissionDenied,
)
_ALREADY_IN_PLAYLIST: Final[str] = "Already in the playlist"

if TYPE_CHECKING:
    from collections.abc import Mapping

    from music_assistant_models.auth import User
    from music_assistant_models.background_task import BackgroundTask

    from music_assistant import MusicAssistant
    from music_assistant.providers.builtin import BuiltinProvider


def _update_stage_progress(
    current: int,
    total: int,
    start: int,
    end: int,
    text: str,
) -> None:
    """Update progress for a bounded task stage without resetting overall progress."""
    if total <= 0:
        update_current_task_progress_text(text)
        return
    progress = start + int((current * (end - start)) / total)
    update_current_task_progress(min(progress, end), text)


@dataclass(frozen=True, slots=True)
class _PlaylistRemoval:
    """The background task removing items from a playlist, and the items it still has to remove."""

    task: BackgroundTask
    # the position and uri of each item, as listed for whoever asked for the removal
    items: set[tuple[int, str]]


@dataclass(frozen=True, slots=True)
class _PlaylistMigrationTrackResult:
    """Resolved destination details for one source track."""

    track: Track | None = None
    mapping: ProviderMapping | None = None
    confidence: TrackMatchConfidence = TrackMatchConfidence.NO_MATCH
    provider_matches: tuple[TrackProviderMatch, ...] = ()
    ambiguous_providers: tuple[str, ...] = ()
    failed_providers: tuple[str, ...] = ()
    rate_limited_providers: tuple[str, ...] = ()
    used_library_item: bool = False
    ambiguous: bool = False
    error: str | None = None


class PlaylistController(MediaControllerBase[Playlist]):
    """Controller managing MediaItems of type Playlist."""

    db_table = DB_TABLE_PLAYLISTS
    media_type = MediaType.PLAYLIST
    item_cls = Playlist
    summary_item_cls = PlaylistSummary

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize class."""
        super().__init__(mass)
        # register (extra) api handlers
        api_base = self.api_base
        self.mass.register_api_command(
            f"music/{api_base}/create_playlist",
            self.create_playlist,
            required_scope=Scope.LIBRARY_WRITE,
            allow_impersonation=True,
        )
        self.mass.register_api_command(
            "music/playlists/playlist_tracks",
            self.tracks,
            required_scope=Scope.LIBRARY_READ,
            allow_impersonation=True,
        )
        self.mass.register_api_command(
            "music/playlists/add_playlist_tracks",
            self.add_playlist_tracks,
            required_scope=Scope.LIBRARY_WRITE,
            allow_impersonation=True,
        )
        self.mass.register_api_command(
            "music/playlists/remove_playlist_tracks",
            self.remove_playlist_tracks,
            required_scope=Scope.LIBRARY_WRITE,
            allow_impersonation=True,
        )
        self.mass.register_api_command(
            "music/playlists/move_playlist_track",
            self.move_playlist_track,
            required_scope=Scope.LIBRARY_WRITE,
        )
        self.mass.register_api_command(
            "music/playlists/move_playlist_tracks",
            self.move_playlist_tracks,
            required_scope=Scope.LIBRARY_WRITE,
        )
        self.mass.register_api_command(
            "music/playlists/export_playlist",
            self.export_playlist,
            required_scope=Scope.LIBRARY_READ,
        )
        self.mass.register_api_command(
            "music/playlists/import_playlist",
            self.import_playlist,
            required_scope=Scope.LIBRARY_WRITE,
        )
        self.mass.register_api_command(
            "music/playlists/migrate_playlist",
            self.migrate_playlist,
            required_scope=Scope.LIBRARY_WRITE,
        )
        self.mass.register_api_command(
            "music/playlists/set_access",
            self.set_access,
            required_scope=Scope.LIBRARY_WRITE,
        )
        self.mass.register_api_command(
            "music/playlists/track_playlists",
            self.track_playlists,
            required_scope=Scope.LIBRARY_READ,
            allow_impersonation=True,
        )
        # held per library playlist while its items are being moved or removed
        self._order_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        # providers that rate-limited a track_playlists lookup: instance id -> monotonic
        # moment the cooldown ends; lookups skip their unindexed playlists until then
        self._track_playlists_cooldown: dict[str, float] = {}
        # guards the live-fetch budget of one track_playlists lookup across its walk
        self._track_playlists_budget: dict[str, int] = {}
        # the latest removal of each user, by library playlist id and user id
        self._removals: dict[tuple[str, str | None], _PlaylistRemoval] = {}
        # library ids of the playlists a move is under way for
        self._moving_playlists: set[str] = set()

    @property
    def summary_query(self) -> tuple[str, dict[str, Any]]:
        """Return the slim SELECT query used for playlist summary listings."""
        query = f"""
        SELECT
            {self._summary_base_columns()},
            playlists.owner,
            playlists.is_editable,
            playlists.is_dynamic,
            playlists.supported_mediatypes,
            playlists.translation_key,
            playlists.translation_params,
            playlists.access,
            json_extract(playlists.metadata, '$.description') AS description,
            {self._provider_mappings_query()} AS provider_mappings
            FROM playlists"""
        return query, {}

    async def tracks(  # noqa: PLR0913
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        force_refresh: bool = False,
        allow_dynamic_tracks: bool = False,
        strict_provider_instance: bool = False,
        favorite: bool | None = None,
        search: str | None = None,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        limit: int | None = 500,
        offset: int = 0,
        random_seed: int | None = None,
    ) -> list[PlaylistPlayableItem]:
        """
        Return the items of a playlist, searched, sorted and paged.

        The whole playlist is fetched from its provider once and served from the cache for a
        while, one of a plugin only briefly. A dynamic playlist, and a playlist of the builtin
        provider, is fetched anew on every request.

        :param item_id: The playlist id on the provider, or its library id.
        :param provider_instance_id_or_domain: The provider the id belongs to, or "library".
        :param force_refresh: Fetch the playlist anew instead of serving it from a cache.
        :param allow_dynamic_tracks: Request a fresh sample from a dynamic playlist; any
            playlist is then fetched anew, as with force_refresh.
        :param strict_provider_instance: Do not fall back to another provider instance.
        :param favorite: Only list the liked (True) or disliked (False) items.
        :param search: Only list the items whose name, album name or artist name contains
            this text.
        :param sort_field: Sort field, the playlist order (POSITION) when omitted.
        :param sort_direction: Sort direction, the field's default when omitted.
        :param limit: Maximum number of items to return; 0 returns them all.
        :param offset: Number of items to skip.
        :param random_seed: Keep random ordering stable across pages with the same seed.
        :raises InvalidDataError: When the sort field is not offered for playlist tracks.
        """
        # an unsupported sort is rejected before the playlist is fetched
        sort_field, sort_direction = resolve_listing_sort(
            ListingType.PLAYLIST_TRACKS, sort_field, sort_direction
        )
        # a library playlist is served by the exact account its visible mapping names
        strict_provider_instance |= provider_instance_id_or_domain == "library"
        item_id, provider_instance_id_or_domain, library_item = await self._playlist_source(
            item_id, provider_instance_id_or_domain
        )
        provider = self._playlist_provider(provider_instance_id_or_domain, strict_provider_instance)
        if provider is None:
            return []
        # playback/refill requests for dynamic playlists need a fresh sample
        force_refresh = force_refresh or allow_dynamic_tracks
        # Music Assistant composes the playlists of its builtin provider for the user asking,
        # and a dynamic playlist hands out a fresh sample
        if provider.domain == "builtin" or (library_item is not None and library_item.is_dynamic):
            listing = await self._list_provider_playlist(
                item_id, provider.instance_id, force_refresh, strict_provider_instance
            )
            if library_item is not None and listing.complete and not library_item.is_dynamic:
                # a composed playlist's listing refreshes its membership index as well
                await self._index_playlist_membership(library_item, listing.items)
            items = await with_user_favorites(self.mass, get_current_user(), listing.items)
        else:
            # a refresh assembles the listing anew and replaces the cached one; the fill is
            # pinned to the resolved account, so no other account answers for it dropping
            async with self.mass.cache.handle_refresh(True) if force_refresh else nullcontext():
                items = await cached_listing(
                    self.mass,
                    ListingType.PLAYLIST_TRACKS,
                    create_uri(MediaType.PLAYLIST, provider.instance_id, item_id),
                    partial(
                        self._assemble_playlist,
                        item_id,
                        provider.instance_id,
                        force_refresh,
                        True,
                        library_item,
                    ),
                    item_type=PlaylistPlayableItem,
                    user_id=self._composed_for(provider),
                    expiration=(
                        LISTING_CACHE_EXPIRATION
                        if isinstance(provider, MusicProvider)
                        else PLUGIN_PLAYLIST_CACHE_EXPIRATION
                    ),
                )
        if favorite is not None:
            items = [item for item in items if item.favorite is favorite]
        return apply_listing(
            items,
            ListingType.PLAYLIST_TRACKS,
            search=search,
            sort_field=sort_field,
            sort_direction=sort_direction,
            limit=limit,
            offset=offset,
            random_seed=random_seed,
        )

    async def iter_tracks(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        force_refresh: bool = False,
        allow_dynamic_tracks: bool = False,
        strict_provider_instance: bool = False,
    ) -> AsyncGenerator[PlaylistPlayableItem]:
        """
        Yield all items of a playlist, page by page as its provider lists them.

        :param item_id: The playlist id on the provider, or its library id.
        :param provider_instance_id_or_domain: The provider the id belongs to, or "library".
        :param force_refresh: Bypass cached playlist contents.
        :param allow_dynamic_tracks: Request a fresh sample from dynamic playlists.
        :param strict_provider_instance: Do not fall back to another provider instance.
        """
        strict_provider_instance |= provider_instance_id_or_domain == "library"
        item_id, provider_instance_id_or_domain, _ = await self._playlist_source(
            item_id, provider_instance_id_or_domain
        )
        # Playback/refill requests for dynamic playlists need fresh tracks from the provider;
        # the other walkers may reuse cached tracks.
        async for track in self._iter_provider_playlist(
            item_id,
            provider_instance_id_or_domain,
            force_refresh or allow_dynamic_tracks,
            strict_provider_instance,
        ):
            yield track

    async def track_playlists(self, track_item_id: str | int) -> list[Playlist]:
        """
        Return the visible library playlists that contain the given library track.

        Membership is answered from the membership index (see
        :meth:`_index_playlist_membership`), which every listing of a playlist fills as a
        by-product, so the common case costs no provider calls at all. A playlist whose
        membership was never indexed is fetched live -- but only within a small per-lookup
        budget and never from a provider that recently rate-limited a lookup: one lookup
        must not be able to burn an account's quota the way scanning every provider
        playlist live used to (a single track view once earned a multi-hour Retry-After).
        Playlists the caller may not see are skipped, as are playlists whose items cannot
        be listed (logged, never raised): an answer is always returned. Provider playlists
        that are not in the library are out of scope: their items are fetched on demand
        and never stored, so scanning every provider playlist on every call would be
        unbounded work for an answer that changes only on sync.

        :param track_item_id: Library (database) id of the track.
        :raises MediaNotFoundError: The track is not in the library.
        """
        track = await self.mass.music.tracks.get_library_item(int(track_item_id))
        track_ids = {track.item_id, *(mapping.item_id for mapping in track.provider_mappings)}
        prov_keys = {
            (mapping.provider_instance, mapping.item_id)
            for mapping in track.provider_mappings
            if mapping.item_id
        }
        # step 1: the membership index, a plain library query with no provider calls
        indexed_ids: list[int] = []
        params: dict[str, Any] = {"library_item_id": int(track.item_id)}
        prov_clause = ""
        for index, (instance, prov_item_id) in enumerate(sorted(prov_keys)):
            prov_clause += f" OR (m.provider_instance = :instance{index} AND m.provider_item_id = :item{index})"
            params[f"instance{index}"] = instance
            params[f"item{index}"] = prov_item_id
        rows = await self.mass.music.database.get_rows_from_query(
            f"SELECT DISTINCT m.playlist_id FROM {DB_TABLE_PLAYLIST_TRACK_MEMBERSHIP} AS m "
            f"WHERE m.library_item_id = :library_item_id{prov_clause}",
            params,
            limit=0,
        )
        indexed_ids = [int(row["playlist_id"]) for row in rows]
        # playlists that hold any indexed membership: indexed, so a track missing from
        # the index is a plain no and their contents are never walked live
        indexed_playlists = {
            int(row["playlist_id"])
            for row in await self.mass.music.database.get_rows_from_query(
                f"SELECT DISTINCT playlist_id FROM {DB_TABLE_PLAYLIST_TRACK_MEMBERSHIP}",
                {},
                limit=0,
            )
        }
        # step 2: visible library playlists, to check access against and to fill the gaps
        playlists: list[Playlist] = []
        offset = 0
        while True:
            page = await self.library_items(limit=500, offset=offset, summary=False)
            playlists.extend(page)
            if len(page) < 500:
                break
            offset += len(page)
        visible = {int(pl.item_id): pl for pl in playlists if self.visible_to_caller(pl)}
        found_ids = {pid for pid in indexed_ids if pid in visible}
        # step 3: playlists never indexed get one bounded, throttle-aware live walk each
        token = f"track_playlists:{track.item_id}:{id(self)}"
        self._track_playlists_budget[token] = _TRACK_PLAYLISTS_LIVE_BUDGET
        try:
            for playlist in playlists:
                playlist_id = int(playlist.item_id)
                if playlist_id in found_ids or not self.visible_to_caller(playlist):
                    continue
                if playlist_id in indexed_playlists:
                    continue  # indexed, and the track is not in it: a plain no
                if not await self._track_playlists_may_fetch_live(playlist, token):
                    continue
                if await self._live_playlist_contains(playlist, track_ids):
                    found_ids.add(playlist_id)
        finally:
            self._track_playlists_budget.pop(token, None)
        return [visible[pid] for pid in sorted(found_ids) if pid in visible]

    async def _track_playlists_may_fetch_live(self, playlist: Playlist, token: str) -> bool:
        """
        Return whether a live walk of this playlist is allowed by budget and throttle.

        :param playlist: The library playlist under consideration.
        :param token: Budget key of the running lookup.
        """
        instance = self._playlist_live_instance(playlist)
        if instance is None:
            # Music Assistant composes this playlist itself: no provider quota at stake,
            # so the bounded live budget does not apply to walking it
            return True
        until = self._track_playlists_cooldown.get(instance)
        if until is not None and time.monotonic() < until:
            return False
        budget = self._track_playlists_budget.get(token, 0)
        if budget <= 0:
            return False
        self._track_playlists_budget[token] = budget - 1
        return True

    def _playlist_live_instance(self, playlist: Playlist) -> str | None:
        """
        Return the provider instance a live walk of this playlist would fetch from.

        :param playlist: The library playlist under consideration.
        """
        try:
            provider_id, _ = self._select_provider_id(playlist)
        except MediaNotFoundError:
            # no mapping on a source the caller may use right now (e.g. the provider is
            # rate-limited): not walkable live, and never a reason to fail the lookup
            return None
        provider = self.mass.get_provider(provider_id, return_unavailable=True)
        if provider is None or provider.type == ProviderType.PLUGIN or provider.domain == "builtin":
            return None  # composed locally: always walkable without a provider call
        return provider.instance_id

    async def _live_playlist_contains(self, playlist: Playlist, track_ids: set[str]) -> bool:
        """
        Walk one playlist live, indexing what it holds, and report the match.

        :param playlist: The library playlist to walk.
        :param track_ids: Item ids (library and provider) that count as the track.
        """
        walked: list[PlaylistPlayableItem] = []
        try:
            async for item in self.iter_tracks(
                str(playlist.item_id), "library", allow_dynamic_tracks=False
            ):
                walked.append(item)
                if item.item_id in track_ids or (
                    item.provider_mappings
                    and {m.item_id for m in item.provider_mappings} & track_ids
                ):
                    await self._index_playlist_membership(playlist, walked)
                    return True
        except Exception as err:  # noqa: BLE001 - one bad playlist must not fail the lookup
            instance = self._playlist_live_instance(playlist)
            if instance is not None and is_rate_limit_error(err):
                self._track_playlists_cooldown[instance] = (
                    time.monotonic() + _TRACK_PLAYLISTS_COOLDOWN
                )
            self.logger.warning(
                "Unable to list items of playlist %s while resolving a track: %s",
                playlist.item_id,
                err,
            )
            return False
        await self._index_playlist_membership(playlist, walked)
        return False

    async def _index_playlist_membership(
        self, playlist: Playlist, items: Sequence[PlaylistPlayableItem] | None
    ) -> None:
        """
        Replace a playlist's rows in the membership index with what it currently holds.

        Filling from an already-assembled listing costs no provider calls; filling without
        one (``items`` is None) reuses the listing just kept for this playlist, and keeps
        the previous rows standing when there is none rather than indexing a partial
        playlist or spending a live fetch on bookkeeping.

        :param playlist: The library playlist whose membership to index.
        :param items: Its items as just listed, or None to reuse the kept listing.
        """
        try:
            playlist_id = int(playlist.item_id)
        except TypeError, ValueError:
            return
        if items is None:
            # per-playlist cache only first: never force a refresh for an index fill,
            # and when even the cache has nothing, walking live here would spend the
            # very provider calls the index exists to avoid -- keep the old rows until
            # a real listing of this playlist fills the index
            items = await self._kept_tracks(str(playlist.item_id), "library")
            if items is None:
                return
        rows_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for item in items:
            mappings = list(item.provider_mappings or ())
            if not item.item_id:
                continue
            library_id: int | None = None
            try:
                if item.provider == "library":
                    library_id = int(item.item_id)
            except TypeError, ValueError:
                library_id = None
            if not mappings:
                mappings = [
                    ProviderMapping(
                        item_id=str(item.item_id),
                        provider_domain="library",
                        provider_instance="library",
                    )
                ]
            for mapping in mappings:
                if not mapping.item_id or not mapping.provider_instance:
                    continue
                rows_by_key[(mapping.provider_instance, str(mapping.item_id))] = {
                    "playlist_id": playlist_id,
                    "provider_instance": mapping.provider_instance,
                    "provider_item_id": str(mapping.item_id),
                    "library_item_id": library_id,
                }
        rows = list(rows_by_key.values())
        db = self.mass.music.database
        try:
            await db.execute_write(
                f"DELETE FROM {DB_TABLE_PLAYLIST_TRACK_MEMBERSHIP} WHERE playlist_id = :playlist_id",
                {"playlist_id": playlist_id},
            )
            for batch in batched(rows, _MEMBERSHIP_INDEX_BATCH_SIZE, strict=False):
                await db.upsert_many(DB_TABLE_PLAYLIST_TRACK_MEMBERSHIP, list(batch))
        except Exception as err:  # noqa: BLE001 - an index fill must never fail the caller
            self.logger.warning(
                "Unable to store membership of playlist %s: %s", playlist.item_id, err
            )

    async def get(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        allow_update_metadata: bool = True,
    ) -> Playlist:
        """
        Return (full) details for a single playlist.

        :param item_id: The provider item id to fetch.
        :param provider_instance_id_or_domain: The provider instance id or domain to fetch
            the item from.
        :param allow_update_metadata: Schedule a metadata refresh on access.
        :raises MediaNotFoundError: The playlist does not exist, or the caller may not see it.
        """
        playlist = await super().get(item_id, provider_instance_id_or_domain, allow_update_metadata)
        self._check_visible(playlist)
        return playlist

    async def create_playlist(
        self,
        name: str,
        media_types: list[MediaType] | None = None,
        provider_instance_or_domain: str | None = None,
        strict_provider_instance: bool = False,
    ) -> Playlist:
        """
        Create a playlist on an available provider.

        :param name: Playlist name.
        :param media_types: Media types the playlist must support.
        :param provider_instance_or_domain: Destination provider instance ID or domain. A domain
            stands for an account of that service the caller may write to.
        :param strict_provider_instance: Do not fall back to another provider instance.
        :raises InsufficientPermissions: The destination is not a music source the caller may
            write to.
        """
        # if provider is omitted, just pick builtin provider
        destination = provider_instance_or_domain or "builtin"
        # the lookup by name may end at the account of another user, so try the own ones first
        provider = (
            None if strict_provider_instance else self._select_writable_account(destination)
        ) or self.mass.music.resolve_visible_provider(destination, strict=strict_provider_instance)

        # Default is track for backwards compatibility.
        media_types_set = {MediaType.TRACK} if not media_types else set(media_types)
        if MediaType.ALBUM in media_types_set:
            # an album is unwrapped, so we remove that and use tracks instead
            media_types_set.remove(MediaType.ALBUM)
            media_types_set.add(MediaType.TRACK)
        if not provider_instance_or_domain and not media_types_set:
            # builtin can handle all media_types
            media_types_set.update(
                (MediaType.AUDIOBOOK, MediaType.PODCAST_EPISODE, MediaType.RADIO)
            )

        provider = cast("MusicProvider", provider)

        mix_allowed = ProviderFeature.PLAYLIST_CREATE_MIXED in provider.supported_features
        supported_types: set[MediaType] = set()
        if (
            ProviderFeature.PLAYLIST_CREATE in provider.supported_features
            or ProviderFeature.PLAYLIST_CREATE_TRACKS in provider.supported_features
        ):
            # PLAYLIST_CREATE is deprecated
            supported_types.add(MediaType.TRACK)
        if ProviderFeature.PLAYLIST_CREATE_AUDIOBOOKS in provider.supported_features:
            supported_types.add(MediaType.AUDIOBOOK)
        if ProviderFeature.PLAYLIST_CREATE_PODCAST_EPISODES in provider.supported_features:
            supported_types.add(MediaType.PODCAST_EPISODE)
        if ProviderFeature.PLAYLIST_CREATE_RADIOS in provider.supported_features:
            supported_types.add(MediaType.RADIO)

        if not supported_types:
            msg = f"Provider {provider.name} does not support creating playlists"
            raise InvalidDataError(msg)

        if len(media_types_set.difference(supported_types)) > 0:
            msg = f"Provider {provider.name} only supports {supported_types} in playlists."
            raise InvalidDataError(msg)
        if len(media_types_set) > 1 and not mix_allowed:
            msg = f"Provider {provider.name} does not support mixed media_types in playlists."
            raise InvalidDataError(msg)

        self._check_may_write_to_source(provider.instance_id)

        # create playlist on the provider
        playlist = await provider.create_playlist(name, media_types=media_types_set)
        for prov_mapping in playlist.provider_mappings:
            # when manually creating a playlist, it's always in the library
            prov_mapping.in_library = True
        if provider.domain == "builtin":
            playlist.access = self.new_playlist_access(get_current_user())
        # add the new playlist to the library
        return await self.add_item_to_library(playlist, False)

    async def add_playlist_tracks(
        self, db_playlist_id: str | int, uris: list[str], parent_uri: str | None = None
    ) -> BackgroundTask:
        """
        Queue adding items to a playlist.

        :param db_playlist_id: Library playlist id.
        :param uris: Item URIs to add to the playlist.
        :param parent_uri: URI of the playlist the items were picked from, if any.
            Saves looking up each of them for a playlist of Music Assistant itself.
        :return: Managed background task for the requested playlist update.
        """
        return await self._queue_adding_items(db_playlist_id, uris, parent_uri=parent_uri)

    async def add_playlist_items(
        self, db_playlist_id: str | int, items: Sequence[PlaylistPlayableItem]
    ) -> BackgroundTask:
        """
        Queue adding items to a playlist of which the details are already at hand.

        Saves looking up each of them for a playlist of Music Assistant itself.

        :param db_playlist_id: Library playlist id.
        :param items: The items to add to the playlist.
        :return: Managed background task for the requested playlist update.
        """
        known_items: dict[str, PlaylistPlayableItem] = {}
        uris: list[str] = []
        for item in items:
            await asyncio.sleep(0)  # yield to eventloop
            if item.uri:
                known_items[item.uri] = item
                uris.append(item.uri)
        return await self._queue_adding_items(db_playlist_id, uris, known_items=known_items)

    async def add_playlist_track(self, db_playlist_id: str | int, track_uri: str) -> None:
        """Add (single) track to playlist."""
        user = get_current_user()
        await self._handle_add_playlist_tracks(
            db_playlist_id, [track_uri], user.user_id if user else None
        )

    async def remove_playlist_tracks(
        self,
        db_playlist_id: str | int,
        positions_to_remove: tuple[int, ...],
        uris: list[str] | None = None,
    ) -> BackgroundTask:
        """
        Queue removing items from a playlist.

        Name the items in uris to have the removal wait its turn: it then joins the one the
        user already has under way for the playlist, and removes those items also when their
        positions changed in the meantime.

        :param db_playlist_id: Library playlist id.
        :param positions_to_remove: Provider playlist positions to remove.
        :param uris: The uri of the item the caller sees at each position.
        :return: Managed background task for the requested playlist update.
        :raises ResourceBusyError: Only without uris: a move or removal of the playlist is
            still in progress.
        :raises InvalidDataError: The number of uris does not match the positions, or the
            playlist has no item at one of the positions.
        """
        playlist = await self._get_editable_library_item(db_playlist_id)
        if uris is None:
            # positions alone only hold while nothing else changes the order
            async with self._moving_order(playlist):
                uris = await self._uris_at_positions(playlist, positions_to_remove)
        elif len(uris) != len(positions_to_remove):
            msg = "Pass one uri for each playlist position"
            raise InvalidDataError(msg)
        items = set(zip(positions_to_remove, uris, strict=True))
        user = get_current_user()
        user_id = user.user_id if user else None
        removal = self._removals.get((playlist.item_id, user_id))
        if removal and removal.task.status in (TaskStatus.PENDING, TaskStatus.RUNNING):
            removal.items.update(items)
            return removal.task
        task = self.mass.tasks.run_background_task(
            name=f"Remove items from playlist {playlist.name}",
            handler=lambda: self._handle_remove_playlist_tracks(playlist.item_id, items, user_id),
            translation_key="remove_playlist_tracks",
            translation_owner=self.translation_owner,
            translation_args=[playlist.name],
            user_id=user_id,
            metadata={
                "task_domain": _PLAYLIST_REMOVE_TASK_DOMAIN,
                "playlist_id": playlist.item_id,
                "playlist_name": playlist.name,
            },
            priority=True,
        )
        self._removals[playlist.item_id, user_id] = _PlaylistRemoval(task, items)
        return task

    async def move_playlist_track(
        self,
        db_playlist_id: str | int,
        from_position: int,
        to_position: int,
        uri: str | None = None,
    ) -> None:
        """
        Move one item of a playlist to another position.

        Returns once the provider holds the new order, so the caller can reload the playlist.

        :param db_playlist_id: Library playlist id.
        :param from_position: The current position of the item, 1-based.
        :param to_position: The position the item ends up at after the move, 1-based.
        :param uri: The uri of the item the caller sees at from_position, to refuse the move
            when the playlist changed since it was listed.
        :raises ResourceBusyError: A move or removal of the playlist is still in progress.
        :raises InvalidDataError: The item at from_position is not the one given in uri.
        """
        playlist, provider, playlist_prov_item_id = await self._get_reorderable_playlist(
            db_playlist_id
        )
        if from_position < 1 or to_position < 1:
            msg = "Playlist positions start at 1"
            raise InvalidDataError(msg)
        if from_position == to_position:
            return
        async with self._moving_order(playlist):
            await self._ensure_positions_hold(
                playlist, (from_position,), None if uri is None else [uri]
            )
            await provider.move_playlist_track(playlist_prov_item_id, from_position, to_position)
            await self._after_tracks_change(
                playlist, provider, playlist_prov_item_id, read_back=True
            )

    async def move_playlist_tracks(
        self,
        db_playlist_id: str | int,
        positions: list[int],
        to_position: int | None = None,
        uris: list[str] | None = None,
    ) -> None:
        """
        Move items of a playlist as one block to another position.

        The moved items keep their order. Returns once the provider holds the new order, so
        the caller can reload the playlist. When the move fails part way, the playlist is
        still read back and announced, so a reload shows the order the provider holds.

        :param db_playlist_id: Library playlist id.
        :param positions: The current positions of the items, 1-based.
        :param to_position: The position the block's first item ends up at, 1-based. Omit it
            to move the items to the end of the playlist.
        :param uris: The uri of the item the caller sees at each position, to refuse the move
            when the playlist changed since it was listed.
        :raises ResourceBusyError: A move or removal of the playlist is still in progress.
        :raises InvalidDataError: An item at the positions is not the one given in uris.
        """
        playlist, provider, playlist_prov_item_id = await self._get_reorderable_playlist(
            db_playlist_id
        )
        if not positions:
            msg = "No playlist positions to move"
            raise InvalidDataError(msg)
        if len(set(positions)) != len(positions):
            msg = "Each playlist position can only be moved once"
            raise InvalidDataError(msg)
        if min(positions) < 1 or (to_position is not None and to_position < 1):
            msg = "Playlist positions start at 1"
            raise InvalidDataError(msg)
        selected = sorted(positions)
        if to_position is not None and selected == list(
            range(to_position, to_position + len(selected))
        ):
            return
        async with self._moving_order(playlist):
            await self._ensure_positions_hold(playlist, positions, uris)
            try:
                await provider.move_playlist_tracks(playlist_prov_item_id, selected, to_position)
            finally:
                # a provider that replays the block as single moves can fail part way and
                # leave the playlist partly moved, so read it back and announce it even then
                await self._after_tracks_change(
                    playlist, provider, playlist_prov_item_id, read_back=True
                )

    async def match_providers(self, db_item: Playlist) -> None:
        """
        Try to find match on all (streaming) providers for the provided (database) item.

        This is used to link objects of different providers/qualities together.
        """
        # playlists can only be matched on the same provider (if not unique)
        if self.mass.music.match_provider_instances(db_item):
            await self.add_provider_mappings(db_item.item_id, db_item.provider_mappings)

    async def export_playlist(self, db_playlist_id: str | int) -> str:
        """
        Export a playlist to M3U8 format.

        :param db_playlist_id: The library database ID of the playlist.
        """
        db_id = int(db_playlist_id)
        playlist = await self._get_visible_library_item(db_id)
        items: list[PlaylistItem] = []
        async for track in self.iter_tracks(
            item_id=str(db_id),
            provider_instance_id_or_domain="library",
        ):
            items.append(media_item_to_playlist_item(track))
        playlist_image_url = playlist.image.path if playlist.image else None
        return generate_m3u(playlist.name, items, playlist_image_url)

    async def import_playlist(
        self,
        m3u_data: str,
        library_matching: bool = False,
        match_providers: list[str] | None = None,
        match_policy: PlaylistMatchPolicy | None = None,
    ) -> Playlist:
        """
        Import a playlist from M3U8 format.

        Creates a builtin playlist from the supplied M3U data. When matching is enabled,
        entries confirmed missing are matched in a background task.

        :param m3u_data: The M3U8 playlist data as a string.
        :param library_matching: Deprecated; when True and match_policy is unset, use
            PlaylistMatchPolicy.BEST_EFFORT.
        :param match_providers: Provider instances or domains to search when matching runs.
        :param match_policy: Minimum substitute confidence. Leave unset with
            ``library_matching=False`` to skip matching.
        """
        provider = self.mass.get_provider("builtin")
        if not provider or not isinstance(provider, MusicProvider):
            raise ProviderUnavailableError("Builtin provider is not available")
        builtin_prov = cast("BuiltinProvider", provider)
        playlist, playlist_generation = await builtin_prov.import_playlist(m3u_data)
        for prov_mapping in playlist.provider_mappings:
            prov_mapping.in_library = True
        playlist.access = self.new_playlist_access(get_current_user())
        db_playlist = await self.add_item_to_library(playlist, False)
        effective_match_policy = match_policy or (
            PlaylistMatchPolicy.BEST_EFFORT if library_matching else None
        )
        if effective_match_policy is not None:
            prov_playlist_id = playlist.item_id
            user = get_current_user()
            # Snapshot the user's enabled music providers for the deferred task,
            # including unavailable instances and each instance's domain.
            visible = visible_music_sources(self.mass, user) if user else None
            configured_providers = await self.mass.config.get_provider_configs(
                provider_type=ProviderType.MUSIC
            )
            allowed_provider_instances = {
                conf.instance_id: conf.domain
                for conf in configured_providers
                if conf.enabled and (visible is None or conf.instance_id in visible)
            }
            # Include builtin so bare HTTP/file entries can still be validated.
            allowed_provider_instances[builtin_prov.instance_id] = builtin_prov.domain
            # Only narrow substitute search, not original-source validation.
            # Exclude builtin from search targets.
            searchable_instances = {
                instance_id: domain
                for instance_id, domain in allowed_provider_instances.items()
                if instance_id != builtin_prov.instance_id
            }
            search_provider_instances = set(searchable_instances)
            if match_providers is not None:
                search_provider_instances = {
                    instance_id
                    for instance_id, domain in searchable_instances.items()
                    if instance_id in match_providers or domain in match_providers
                }
            self.mass.tasks.run_background_task(
                name=f"Import playlist {db_playlist.name}",
                handler=lambda: builtin_prov.match_imported_playlist_tracks(
                    prov_playlist_id,
                    playlist_generation,
                    effective_match_policy,
                    tuple(sorted(allowed_provider_instances.items())),
                    tuple(sorted(search_provider_instances)),
                ),
                translation_key="import_playlist_matching",
                translation_owner=self.translation_owner,
                translation_args=[db_playlist.name],
                user_id=user.user_id if user else None,
                metadata={
                    "task_domain": "playlist_import_matching",
                    "playlist_id": str(db_playlist.item_id),
                    "playlist_name": db_playlist.name,
                    "match_policy": effective_match_policy.value,
                },
                allow_retry=True,
                allow_cancel=True,
                priority=True,
            )
        return db_playlist

    async def migrate_playlist(
        self,
        db_playlist_id: str | int,
        destination_provider: str = "builtin",
        name: str | None = None,
        match_policy: PlaylistMatchPolicy = PlaylistMatchPolicy.SAME_RECORDING,
    ) -> BackgroundTask:
        """
        Queue copying a playlist to another provider or Music Assistant.

        :param db_playlist_id: Library database ID of the source playlist.
        :param destination_provider: Destination provider instance ID or domain. A domain stands
            for an account of that service the caller may write to.
        :param name: Optional destination playlist name.
        :param match_policy: Lowest track-match confidence that may be accepted.
        :return: Managed background task performing the migration.
        :raises InsufficientPermissions: The destination is not a music source the caller may
            write to.
        """
        source_playlist = await self._get_visible_library_item(db_playlist_id)
        if source_playlist.is_dynamic:
            raise InvalidDataError("Dynamic playlists can not be migrated")
        # exclude unavailable providers: mass.music.providers only applies user filtering,
        # so an unavailable instance would otherwise be selected and fail once the task runs
        available_providers = [item for item in self.mass.music.providers if item.available]
        provider = (
            next(
                (item for item in available_providers if item.instance_id == destination_provider),
                None,
            )
            or self._select_writable_account(destination_provider)
            or next(
                (item for item in available_providers if item.domain == destination_provider),
                None,
            )
        )
        if provider is None and destination_provider == "builtin":
            provider = self.mass.get_provider(
                "builtin",
                provider_type=MusicProvider,
            )
        if not provider or not isinstance(provider, MusicProvider):
            raise ProviderUnavailableError(f"Provider {destination_provider} is not available")
        if provider.domain != "builtin" and not provider.is_streaming_provider:
            raise InvalidDataError(
                "Playlists can only be migrated to Music Assistant or a streaming provider"
            )
        if not (
            {
                ProviderFeature.PLAYLIST_CREATE,
                ProviderFeature.PLAYLIST_CREATE_TRACKS,
            }
            & provider.supported_features
        ):
            raise InvalidDataError(
                f"Provider {provider.name} does not support creating track playlists"
            )
        if ProviderFeature.PLAYLIST_TRACKS_EDIT not in provider.supported_features:
            raise InvalidDataError(f"Provider {provider.name} does not support editing playlists")
        if MediaType.TRACK not in provider.supported_media_types:
            raise InvalidDataError(f"Provider {provider.name} does not support track playlists")
        self._check_may_write_to_source(provider.instance_id)
        destination_name = name or source_playlist.name

        user = get_current_user()
        source_provider, source_item_id = self._select_listing_source(source_playlist)
        allowed_provider_instances = {item.instance_id for item in available_providers}
        source_provider_obj = self.mass.get_provider(
            source_provider,
            return_unavailable=True,
        )
        if (
            not isinstance(source_provider_obj, MediaCatalogMixin)
            or source_provider_obj.instance_id != source_provider
            or not source_provider_obj.available
        ):
            raise ProviderUnavailableError(f"Provider {source_provider} is not available")
        if isinstance(source_provider_obj, MusicProvider):
            if (
                source_provider not in allowed_provider_instances
                and source_provider_obj.domain != "builtin"
            ):
                raise ProviderUnavailableError(f"Provider {source_provider} is not available")
            allowed_provider_instances.add(source_provider)
        allowed_provider_instances.add(provider.instance_id)
        user_id = user.user_id if user else None
        return self.mass.tasks.run_background_task(
            name=f"Migrate playlist {source_playlist.name}",
            handler=lambda: self._handle_migrate_playlist(
                source_playlist.item_id,
                source_item_id,
                source_provider,
                provider.instance_id,
                destination_name,
                match_policy,
                tuple(sorted(allowed_provider_instances)),
                user_id,
            ),
            user_id=user.user_id if user else None,
            metadata={
                "task_domain": "playlist_migration",
                "source_playlist_id": source_playlist.item_id,
                "source_playlist_name": source_playlist.name,
                "destination_provider": provider.instance_id,
                "destination_provider_name": provider.name,
                "match_policy": match_policy.value,
            },
            allow_cancel=True,
            priority=True,
        )

    async def update_playlist(
        self, item_id: str | int, update: Playlist, overwrite: bool = False
    ) -> Playlist:
        """
        Update a library playlist.

        A caller with the library.manage scope may change any playlist. Any other user may only
        change the name and image of an editable Music Assistant playlist that it owns or that
        has no owner.

        :param item_id: Library id of the playlist.
        :param update: The playlist holding the new details.
        :param overwrite: Replace the stored details with the given ones; otherwise they are
            merged in and the name is kept.
        :raises MediaNotFoundError: The playlist does not exist, or the caller may not see it.
        :raises InsufficientPermissions: The caller may not change this playlist.
        """
        user = get_current_user()
        if user is not None and not has_scope(user, Scope.LIBRARY_MANAGE):
            playlist = await self.get_library_item(item_id)
            self._check_may_manage(playlist)
            if not self._is_music_assistant_playlist(playlist) or not playlist.is_editable:
                raise InsufficientPermissions(
                    f"The {Scope.LIBRARY_MANAGE.value} scope is required to change this playlist"
                )
            # everything but the name and image stays as stored
            playlist.name = update.name
            playlist.sort_name = update.sort_name
            playlist.metadata.images = update.metadata.images
            update = playlist
        return await self.update_item_in_library(item_id, update, overwrite)

    async def set_access(
        self,
        item_id: str | int,
        sharing: ProviderSharing,
        owner: str | None = None,
        shared_users: list[str] | None = None,
        collaborative: bool = False,
    ) -> Playlist:
        """
        Set who owns a Music Assistant playlist, who may see it and who may edit it.

        A caller with the library.manage scope may set this for any playlist; any other
        caller may only change the sharing of a playlist it owns. The owner and the users
        on the share list keep their place while their account is disabled.

        :param item_id: Library id of the playlist.
        :param sharing: Who, besides its owner, may see and play the playlist.
        :param owner: User id of the member owning the playlist, None for a playlist of the whole home.
        :param shared_users: The user ids the playlist is shared with, SELECTED sharing only.
        :param collaborative: Whether everyone the playlist is shared with may also edit it.
        """
        user = get_current_user()
        manages_library = user is None or has_scope(user, Scope.LIBRARY_MANAGE)
        # a library manager may also repair a playlist it can not see itself
        playlist = await self.get_library_item(item_id)
        if not manages_library:
            self._check_visible(playlist)
        if not self._is_music_assistant_playlist(playlist):
            raise InvalidDataError(
                f"{playlist.name} follows the sharing of its music source",
                translation_key="playlist_follows_source",
            )
        current_owner = playlist.access.owner if playlist.access else None
        if user is not None and not manages_library:
            if current_owner != user.user_id:
                raise InsufficientPermissions(
                    "Only the owner of a playlist may share it",
                    translation_key="playlist_not_owned",
                )
            if owner != user.user_id:
                raise InsufficientPermissions(
                    f"The {Scope.LIBRARY_MANAGE.value} scope is required to change "
                    "the owner of a playlist"
                )
        if owner is not None:
            await self._validate_access_user(owner, on_record=owner == current_owner, owner=True)
        shared: list[str] = []
        if sharing == ProviderSharing.SELECTED:
            current_shared = set(playlist.access.shared_users) if playlist.access else set()
            for user_id in dict.fromkeys(shared_users or []):
                if user_id == owner:
                    continue
                await self._validate_access_user(user_id, on_record=user_id in current_shared)
                shared.append(user_id)
        if owner is None and (
            sharing == ProviderSharing.PRIVATE
            or (sharing == ProviderSharing.SELECTED and not shared)
        ):
            raise InvalidDataError("A playlist without an owner must be shared with someone")
        access = PlaylistAccess(
            owner=owner, sharing=sharing, shared_users=shared, collaborative=collaborative
        )
        return await self._store_access(playlist.item_id, access)

    async def release_user_playlists(self, user_id: str) -> None:
        """
        Release the playlists of a user that no longer exists.

        The playlists it owned become playlists of the whole home, and it is dropped from the share
        list of every other playlist.

        :param user_id: Id of the removed user.
        """
        query = (
            f"SELECT item_id, access FROM {self.db_table} WHERE json_valid(access) AND ("
            "json_extract(access, '$.owner') = :user_id OR EXISTS("
            "SELECT 1 FROM json_each(access, '$.shared_users') WHERE value = :user_id))"
        )
        for db_row in await self.mass.music.database.get_rows_from_query(
            query, {"user_id": user_id}, limit=0
        ):
            try:
                access = PlaylistAccess.from_dict(json_loads(db_row["access"]))
            except ValueError, TypeError:
                # a record that can not be read is left for an admin to repair
                self.logger.warning(
                    "Skipping the unreadable access record of playlist %s", db_row["item_id"]
                )
                continue
            if access.owner == user_id:
                await self._store_access(db_row["item_id"], None)
                continue
            access.shared_users = [x for x in access.shared_users if x != user_id]
            if (
                access.owner is None
                and access.sharing == ProviderSharing.SELECTED
                and not access.shared_users
            ):
                # nobody would be left who may see it
                await self._store_access(db_row["item_id"], None)
                continue
            await self._store_access(db_row["item_id"], access)

    def check_removal_allowed(self, item: Playlist) -> None:
        """
        Raise when the calling user may not remove the given playlist from the library.

        :param item: The library playlist about to be removed.
        """
        self._check_may_manage(item)

    def check_edit_allowed(self, item: Playlist) -> None:
        """
        Raise when the calling user may not change the contents of the given playlist.

        :param item: The library playlist about to be changed.
        :raises MediaNotFoundError: The caller may not see the playlist, or it is on none of
            the caller's music sources that are available.
        :raises InsufficientPermissions: The caller may see, but not edit the playlist.
        """
        # a library manager is never masked, anyone else must be able to see it first
        if not self._may_manage(item):
            self._check_visible(item)
        self._check_may_edit_items(item)
        if get_current_user() is not None and not self._is_music_assistant_playlist(item):
            # it has no access record of its own: the source the edit goes to decides
            self._select_edit_target(item)

    def new_playlist_access(self, user: User | None) -> PlaylistAccess | None:
        """
        Return the access record for a Music Assistant playlist the given user creates.

        :param user: The creating user, None for an internal caller.
        :return: A record that makes the user the owner and shares the playlist with all users
            except guests, None for a playlist of the whole home.
        """
        if user is None or user.username == HOMEASSISTANT_SYSTEM_USER:
            return None
        # shared by default, so Home Assistant automations and voice can play it too
        return PlaylistAccess(owner=user.user_id, sharing=ProviderSharing.MEMBERS)

    def visible_to_caller(self, playlist: Playlist) -> bool:
        """
        Return whether the calling user may see the given playlist.

        :param playlist: The library playlist to check.
        """
        # no user context means an internal (server-side) caller, which is trusted
        if playlist.access is None or (user := get_current_user()) is None:
            return True
        return access_allows(playlist.access, user)

    def _register_update_command(self) -> None:
        """Register the API command that updates a library playlist."""
        # update_playlist refuses a caller that may not manage the playlist
        self.mass.register_api_command(
            f"music/{self.api_base}/update",
            self.update_playlist,
            required_scope=Scope.LIBRARY_WRITE,
            allow_impersonation=True,
        )

    async def _handle_migrate_playlist(  # noqa: C901, PLR0912
        self,
        source_playlist_id: str,
        source_playlist_item_id: str,
        source_provider: str,
        destination_provider: str,
        destination_name: str,
        match_policy: PlaylistMatchPolicy,
        allowed_provider_instances: tuple[str, ...],
        user_id: str | None = None,
    ) -> None:
        """Resolve and copy a playlist inside a managed task."""
        # the copy is made as the user that asked for it, which may have lost sight of the
        # source, or its rights, since the task was queued
        user = await self._task_user(user_id)
        set_current_user(user)
        destination_access = self.new_playlist_access(user)
        source_playlist = await self._get_visible_library_item(source_playlist_id)
        if source_playlist.is_dynamic:
            raise InvalidDataError("Dynamic playlists can not be migrated")
        provider = self.mass.get_provider(
            destination_provider,
            return_unavailable=True,
        )
        if (
            not isinstance(provider, MusicProvider)
            or provider.instance_id != destination_provider
            or not provider.available
        ):
            raise ProviderUnavailableError(f"Provider {destination_provider} is not available")
        source_provider_obj = self.mass.get_provider(
            source_provider,
            return_unavailable=True,
        )
        if (
            not isinstance(source_provider_obj, MediaCatalogMixin)
            or source_provider_obj.instance_id != source_provider
            or not source_provider_obj.available
        ):
            raise ProviderUnavailableError(f"Provider {source_provider} is not available")
        trust_source_mappings = (
            isinstance(source_provider_obj, MusicProvider)
            and source_provider_obj.domain != "builtin"
        )
        update_current_task_progress(0, "Loading source playlist")
        source_tracks: list[Track] = []
        unsupported_items: list[tuple[str, str]] = []
        async for item in self.iter_tracks(
            source_playlist_item_id,
            source_provider,
            force_refresh=True,
            strict_provider_instance=True,
        ):
            if isinstance(item, Track):
                source_tracks.append(item)
                continue
            reason = (
                f"{item.media_type.value.replace('_', ' ').capitalize()} entries are not supported"
            )
            report_current_task_failure(f"{item.name}: {reason.lower()}")
            unsupported_items.append((item.name, reason))
        if not source_tracks:
            raise InvalidDataError("The source playlist has no tracks to migrate")

        minimum_confidence = match_policy_minimum_confidence(match_policy)
        unique_tracks = {self._migration_track_key(track): track for track in source_tracks}
        allowed_provider_instance_set = set(allowed_provider_instances)
        provider_failures = ProviderMatchFailures()
        completed = 0

        async def resolve_track(
            key: str, track: Track
        ) -> tuple[str, _PlaylistMigrationTrackResult]:
            nonlocal completed
            result = await self._resolve_migration_track(
                track,
                provider,
                minimum_confidence,
                allowed_provider_instance_set,
                trust_source_mappings,
                provider_failures,
            )
            completed += 1
            _update_stage_progress(
                completed,
                len(unique_tracks),
                5,
                80,
                f"Matching track {completed}/{len(unique_tracks)}",
            )
            return key, result

        resolved_items: list[tuple[str, _PlaylistMigrationTrackResult]] = []
        for track_batch in batched(
            unique_tracks.items(),
            _MIGRATION_RESOLVE_BATCH_SIZE,
            strict=False,
        ):
            resolved_items.extend(
                await asyncio.gather(*(resolve_track(key, track) for key, track in track_batch))
            )
        resolved_tracks = dict(resolved_items)
        target_ids: list[str] = []
        target_results: list[tuple[Track, _PlaylistMigrationTrackResult]] = []
        builtin_entries: list[PlaylistItem] = []
        counts = {
            "total": len(source_tracks) + len(unsupported_items),
            "exact": 0,
            "same_recording": 0,
            "best_effort": 0,
            "skipped": len(unsupported_items),
            "ambiguous": 0,
            "rate_limited": 0,
            "library_matches": 0,
            "provider_matches": 0,
        }
        substitutions_by_track: dict[str, tuple[str, str, str]] = {}
        skipped_items = unsupported_items.copy()
        provider_issues: list[tuple[str, str]] = []
        for key, result in resolved_tracks.items():
            track = unique_tracks[key]
            track_label = self._migration_track_label(track)
            if result.used_library_item:
                counts["library_matches"] += 1
            counts["provider_matches"] += len(result.provider_matches)
            if result.error:
                report_current_task_failure(f"{track_label}: {result.error}")
                if provider.domain == "builtin":
                    provider_issues.append((track_label, result.error))
            for provider_name in result.failed_providers:
                issue = f"Matching failed on {provider_name}"
                report_current_task_failure(f"{track_label}: {issue.lower()}")
                provider_issues.append((track_label, issue))
            for provider_name in result.ambiguous_providers:
                issue = f"Ambiguous match on {provider_name}"
                report_current_task_failure(f"{track_label}: {issue.lower()}")
                provider_issues.append((track_label, issue))
            for provider_name in result.rate_limited_providers:
                issue = rate_limit_issue(provider_name)
                report_current_task_failure(f"{track_label}: {issue.lower()}")
                if provider.domain == "builtin":
                    provider_issues.append((track_label, issue))
            if provider.domain == "builtin" and result.track:
                continue
            if result.mapping:
                if result.track and result.confidence != TrackMatchConfidence.EXACT:
                    substitutions_by_track[key] = (
                        track_label,
                        self._migration_track_label(result.track),
                        "Same recording"
                        if result.confidence == TrackMatchConfidence.LIKELY
                        else "Best effort",
                    )
                continue
            if result.error:
                skipped_items.append((track_label, result.error))
                continue
            if result.rate_limited_providers:
                skipped_items.append(
                    (
                        track_label,
                        "; ".join(map(rate_limit_issue, result.rate_limited_providers)),
                    )
                )
                continue
            reason = (
                "multiple equally likely matches" if result.ambiguous else "no acceptable match"
            )
            report_current_task_failure(f"{track_label}: {reason}")
            skipped_items.append((track_label, reason.capitalize()))

        seen_target_ids: set[str] = set()
        for track in source_tracks:
            result = resolved_tracks[self._migration_track_key(track)]
            if provider.domain == "builtin" and result.track:
                builtin_entries.append(media_item_to_playlist_item(result.track))
                continue
            if not result.mapping:
                counts["skipped"] += 1
                if result.ambiguous:
                    counts["ambiguous"] += 1
                if result.rate_limited_providers:
                    counts["rate_limited"] += 1
                continue
            if (
                not provider.playlist_duplicates_supported
                and result.mapping.item_id in seen_target_ids
            ):
                reason = f"{provider.name} does not support duplicate playlist entries"
                counts["skipped"] += 1
                report_current_task_failure(
                    f"{self._migration_track_label(track)}: {reason.lower()}"
                )
                skipped_items.append((self._migration_track_label(track), reason))
                continue
            seen_target_ids.add(result.mapping.item_id)
            target_ids.append(result.mapping.item_id)
            target_results.append((track, result))
            self._adjust_migration_match_count(
                counts,
                result.confidence,
                1,
            )

        prepared_count = (
            len(builtin_entries) if provider.domain == "builtin" else len(target_results)
        )
        set_current_task_report(
            self._build_migration_report(
                source_playlist.name,
                destination_name,
                provider.name,
                prepared_count,
                counts,
                list(substitutions_by_track.values()),
                skipped_items,
                provider_issues,
                completed=False,
                builtin_destination=provider.domain == "builtin",
            )
        )
        if not prepared_count:
            raise InvalidDataError("No tracks could be migrated")
        update_current_task_progress(85, "Creating destination playlist")
        if provider.domain == "builtin":
            destination_playlist = await self._create_builtin_migration_playlist(
                destination_name,
                builtin_entries,
                source_playlist.image.path if source_playlist.image else None,
                destination_access,
            )
            migrated_count = prepared_count
        else:
            destination_playlist = await self.create_playlist(
                destination_name,
                media_types=[MediaType.TRACK],
                provider_instance_or_domain=provider.instance_id,
                strict_provider_instance=True,
            )
            playlist_provider, playlist_item_id = self._select_edit_target(destination_playlist)
            if playlist_provider != provider.instance_id:
                raise ProviderUnavailableError(
                    f"Created playlist is not available on provider {provider.name}"
                )
            update_current_task_progress(
                90,
                f"Adding {len(target_ids)} tracks to destination playlist",
            )
            await self._add_provider_playlist_tracks(
                provider,
                playlist_item_id,
                target_ids,
            )
            update_current_task_progress(95, "Verifying destination playlist")
            try:
                confirmed_indexes, destination_mismatch = await self._verify_migration_results(
                    playlist_item_id,
                    provider.instance_id,
                    target_results,
                )
            except (
                ResourceTemporarilyUnavailable,
                RetriesExhausted,
                ProviderUnavailableError,
                MediaNotFoundError,
                ClientError,
                OSError,
                TimeoutError,
            ) as err:
                migrated_count = len(target_results)
                issue = (
                    "Could not verify destination playlist: "
                    f"{self._migration_error_message(err, 'Verification failed')}"
                )
                self.logger.warning(
                    "Could not verify migrated playlist %s on provider %s: %s",
                    destination_playlist.name,
                    provider.name,
                    err,
                )
                report_current_task_failure(issue)
                provider_issues.append(("Destination playlist", issue))
            else:
                missing_results = [
                    target_result
                    for index, target_result in enumerate(target_results)
                    if index not in confirmed_indexes
                ]
                migrated_count = len(confirmed_indexes)
                for track, result in missing_results:
                    reason = f"{provider.name} did not add this track in the expected order"
                    counts["skipped"] += 1
                    self._adjust_migration_match_count(
                        counts,
                        result.confidence,
                        -1,
                    )
                    report_current_task_failure(
                        f"{self._migration_track_label(track)}: {reason.lower()}"
                    )
                    skipped_items.append((self._migration_track_label(track), reason))
                if destination_mismatch:
                    issue = "Destination playlist contains unexpected or reordered tracks"
                    report_current_task_failure(issue)
                    provider_issues.append(("Destination playlist", issue))
                confirmed_track_keys = {
                    self._migration_track_key(target_results[index][0])
                    for index in confirmed_indexes
                }
                substitutions_by_track = {
                    key: substitution
                    for key, substitution in substitutions_by_track.items()
                    if key in confirmed_track_keys
                }
            destination_playlist.metadata.last_refresh = None
            await self.update_item_in_library(
                destination_playlist.item_id,
                destination_playlist,
            )
            # a listing read while the tracks were being added holds only part of them
            await invalidate_listings(self.mass, destination_playlist)

        if current_task := get_current_task():
            current_task.metadata.update(
                {
                    "playlist_id": destination_playlist.item_id,
                    "playlist_name": destination_playlist.name,
                    "migrated_count": migrated_count,
                    **counts,
                }
            )
        set_current_task_report(
            self._build_migration_report(
                source_playlist.name,
                destination_playlist.name,
                provider.name,
                migrated_count,
                counts,
                list(substitutions_by_track.values()),
                skipped_items,
                provider_issues,
                completed=True,
                builtin_destination=provider.domain == "builtin",
            )
        )
        if not migrated_count:
            raise InvalidDataError("The destination provider did not add any tracks")
        update_current_task_progress(
            100,
            f"Migrated {migrated_count} of {counts['total']} playlist items",
        )

    async def _resolve_migration_track(
        self,
        track: Track,
        provider: MusicProvider,
        minimum_confidence: TrackMatchConfidence,
        allowed_provider_instances: set[str],
        trust_source_mappings: bool,
        provider_failures: ProviderMatchFailures,
    ) -> _PlaylistMigrationTrackResult:
        """Resolve one source track for a migration destination."""
        if provider.domain != "builtin":
            if provider_failures.blocked(provider.instance_id):
                return _PlaylistMigrationTrackResult(
                    error=f"Matching unavailable on {provider.name} after an earlier failure"
                )
            if provider_failures.rate_limited(provider.instance_id):
                return _PlaylistMigrationTrackResult(rate_limited_providers=(provider.name,))
        try:
            if provider.domain == "builtin":
                enrichment = await self.mass.music.tracks.enrich_provider_mappings(
                    track,
                    minimum_confidence=minimum_confidence,
                    provider_instance_ids=allowed_provider_instances,
                    trust_track_mappings=trust_source_mappings,
                    provider_failures=provider_failures,
                    # the library row of the track may come from another (or a disabled)
                    # local source, so a local copy elsewhere is only found by searching
                    search_non_streaming_without_mapping=True,
                    # a local copy always plays first in this mode, so a streaming copy
                    # is not worth the extra searches
                    skip_streaming_after_local_match=(
                        read_stream_source_policy(self.mass).mode == StreamSourceMode.PREFER_LOCAL
                    ),
                )
                return _PlaylistMigrationTrackResult(
                    track=enrichment.track if enrichment.track.provider_mappings else None,
                    provider_matches=enrichment.matches,
                    ambiguous_providers=enrichment.ambiguous_providers,
                    failed_providers=enrichment.failed_providers,
                    rate_limited_providers=enrichment.rate_limited_providers,
                    used_library_item=enrichment.used_library_item,
                )
            library_track = await self.mass.music.tracks.get_library_match(track)
            result = await self.mass.music.tracks.find_provider_match(
                track,
                provider,
                minimum_confidence=minimum_confidence,
                mapping_source=library_track,
                allowed_provider_instances=allowed_provider_instances,
                trust_base_mapping=trust_source_mappings,
            )
            provider_failures.record_success(provider.instance_id)
            if not result.match:
                return _PlaylistMigrationTrackResult(
                    used_library_item=library_track is not None,
                    ambiguous=result.ambiguous,
                )
            return _PlaylistMigrationTrackResult(
                track=result.match.track,
                mapping=result.match.mapping,
                confidence=result.match.confidence,
                used_library_item=library_track is not None,
            )
        except PROVIDER_MATCH_ERRORS as err:
            if provider.domain != "builtin":
                # the enrichment records the failure of each provider it asked itself, an
                # error escaping it can not be charged to one of them
                provider_failures.record_failure(provider.instance_id, err)
            if is_rate_limit_error(err):
                return _PlaylistMigrationTrackResult(rate_limited_providers=(provider.name,))
            return _PlaylistMigrationTrackResult(
                error=self._migration_error_message(
                    err,
                    f"Matching failed on {provider.name}",
                )
            )
        except (InvalidDataError, MediaNotFoundError) as err:
            return _PlaylistMigrationTrackResult(
                error=self._migration_error_message(
                    err,
                    f"Matching failed on {provider.name}",
                ),
            )

    async def _create_builtin_migration_playlist(
        self,
        name: str,
        entries: list[PlaylistItem],
        image_url: str | None,
        access: PlaylistAccess | None,
    ) -> Playlist:
        """Create a Music Assistant playlist from resolved entries."""
        provider = self.mass.get_provider("builtin")
        if not provider or not isinstance(provider, MusicProvider):
            raise ProviderUnavailableError("Builtin provider is not available")
        builtin_provider = cast("BuiltinProvider", provider)
        # migration writes the playlist directly, with no deferred matching step, so
        # the generation returned alongside it (used to detect a later delete-and-recreate)
        # is not needed here
        playlist, _generation = await builtin_provider.import_playlist(
            generate_m3u(name, entries, image_url)
        )
        for mapping in playlist.provider_mappings:
            mapping.in_library = True
        playlist.access = access
        return await self.add_item_to_library(playlist, False)

    async def _verify_migration_results(
        self,
        playlist_item_id: str,
        provider_instance_id: str,
        target_results: Sequence[tuple[Track, _PlaylistMigrationTrackResult]],
    ) -> tuple[set[int], bool]:
        """Verify which requested tracks appear in the destination playlist."""
        confirmed_indexes: set[int] = set()
        destination_mismatch = False
        for retry_delay in (0, *_MIGRATION_VERIFY_RETRY_DELAYS):
            if retry_delay:
                await asyncio.sleep(retry_delay)
            actual_target_ids = [
                item.item_id
                async for item in self.iter_tracks(
                    playlist_item_id,
                    provider_instance_id,
                    force_refresh=True,
                    strict_provider_instance=True,
                )
            ]
            confirmed_indexes, destination_mismatch = self._reconcile_migration_results(
                actual_target_ids,
                target_results,
            )
            if len(confirmed_indexes) == len(target_results) and not destination_mismatch:
                break
        return confirmed_indexes, destination_mismatch

    @staticmethod
    def _reconcile_migration_results(
        actual_target_ids: list[str],
        target_results: Sequence[tuple[Track, _PlaylistMigrationTrackResult]],
    ) -> tuple[set[int], bool]:
        """Return confirmed result indexes and whether destination content is unexpected."""
        expected_positions: dict[str, list[int]] = {}
        for index, (_track, result) in enumerate(target_results):
            assert result.mapping is not None
            expected_positions.setdefault(result.mapping.item_id, []).append(index)

        confirmed_indexes: set[int] = set()
        last_confirmed_index = -1
        destination_mismatch = False
        for actual_target_id in actual_target_ids:
            positions = expected_positions.get(actual_target_id)
            if not positions:
                destination_mismatch = True
                continue
            position_index = bisect_right(positions, last_confirmed_index)
            if position_index == len(positions):
                destination_mismatch = True
                continue
            last_confirmed_index = positions[position_index]
            confirmed_indexes.add(last_confirmed_index)
        return confirmed_indexes, destination_mismatch

    @staticmethod
    def _adjust_migration_match_count(
        counts: dict[str, int],
        confidence: TrackMatchConfidence,
        amount: int,
    ) -> None:
        """Adjust the aggregate count for a migration match confidence."""
        count_key = {
            TrackMatchConfidence.EXACT: "exact",
            TrackMatchConfidence.LIKELY: "same_recording",
            TrackMatchConfidence.LOOSE: "best_effort",
        }[confidence]
        counts[count_key] += amount

    @staticmethod
    def _migration_track_key(track: Track) -> str:
        """Return a stable key for reusing duplicate track resolutions."""
        return track.uri or f"{track.provider}://track/{track.item_id}"

    @classmethod
    def _build_migration_report(
        cls,
        source_name: str,
        destination_name: str,
        destination_provider: str,
        migrated_count: int,
        counts: Mapping[str, int],
        substitutions: list[tuple[str, str, str]],
        skipped_items: list[tuple[str, str]],
        provider_issues: list[tuple[str, str]],
        *,
        completed: bool,
        builtin_destination: bool,
    ) -> str:
        """Build the human-readable Markdown report for a migration task."""
        source = escape_markdown(source_name)
        destination = escape_markdown(destination_name)
        provider = escape_markdown(destination_provider)
        action = "Migrated" if completed else "Prepared"
        lines = [
            f"## Playlist migration {'complete' if completed else 'analysis'}",
            "",
            f"{action} **{migrated_count}** of **{counts['total']}** playlist items "
            f"from **{source}** for **{destination}** on **{provider}**.",
            "",
            "| Result | Items |",
            "| --- | ---: |",
        ]
        if builtin_destination:
            lines.extend(
                (
                    f"| Included | {migrated_count} |",
                    f"| Existing library matches used | {counts['library_matches']} |",
                    f"| Additional provider mappings found | {counts['provider_matches']} |",
                    f"| Skipped | {counts['skipped']} |",
                    f"| Rate limited | {counts['rate_limited']} |",
                )
            )
        else:
            lines.extend(
                (
                    f"| Exact release | {counts['exact']} |",
                    f"| Same recording | {counts['same_recording']} |",
                    f"| Best effort | {counts['best_effort']} |",
                    f"| Skipped | {counts['skipped']} |",
                    f"| Ambiguous | {counts['ambiguous']} |",
                    f"| Rate limited | {counts['rate_limited']} |",
                )
            )
        cls._add_report_table(
            lines,
            "Substitutions",
            ("Source", "Destination", "Match"),
            substitutions,
        )
        cls._add_report_table(
            lines,
            "Skipped items",
            ("Item", "Reason"),
            skipped_items,
        )
        cls._add_report_table(
            lines,
            "Provider lookup issues",
            ("Track", "Issue"),
            provider_issues,
        )
        return "\n".join(lines)

    @classmethod
    def _add_report_table(
        cls,
        lines: list[str],
        title: str,
        headers: tuple[str, ...],
        rows: Sequence[tuple[str, ...]],
    ) -> None:
        """Append a Markdown report table when it has rows."""
        if not rows:
            return
        visible_rows = rows[:_MIGRATION_REPORT_DETAIL_LIMIT]
        lines.extend(
            (
                "",
                f"### {title}",
                "",
                f"| {' | '.join(headers)} |",
                f"| {' | '.join('---' for _ in headers)} |",
            )
        )
        lines.extend(
            f"| {' | '.join(escape_markdown(value, table=True) for value in row)} |"
            for row in visible_rows
        )
        if omitted_count := len(rows) - len(visible_rows):
            lines.extend(
                (
                    "",
                    f"_{omitted_count} additional rows omitted._",
                )
            )

    @staticmethod
    def _migration_track_label(track: Track) -> str:
        """Return a readable artist and title label."""
        return f"{track.artist_str} - {track.name}" if track.artist_str else track.name

    @staticmethod
    def _migration_error_message(error: BaseException, fallback: str) -> str:
        """Return a non-empty error message for a migration report."""
        return str(error).strip() or f"{fallback} ({type(error).__name__})"

    def _verify_update_allowed(self, current_item: Playlist, update: Playlist) -> None:
        """
        Verify that the update is allowed from a security perspective.

        Prevents updating item_id for non-streaming providers to prevent path traversal attacks.
        """
        # Build lookup dict of current mappings: provider_instance -> item_id
        current_mappings = {
            mapping.provider_instance: mapping.item_id for mapping in current_item.provider_mappings
        }

        # Check if any existing mapping's item_id has been modified for non-streaming providers
        for update_mapping in update.provider_mappings:
            # Only check if this is an existing mapping being modified
            if update_mapping.provider_instance in current_mappings:
                current_item_id = current_mappings[update_mapping.provider_instance]

                # Disallow item_id changes for filesystem-based providers (filesystem, builtin)
                if (
                    current_item_id != update_mapping.item_id
                    and update_mapping.provider_instance.startswith(("filesystem", "builtin"))
                ):
                    msg = (
                        f"Updating item_id is not allowed for filesystem-based providers: "
                        f"attempted to change '{current_item_id}' to '{update_mapping.item_id}'"
                    )
                    raise InvalidDataError(msg)

    async def _add_library_item(self, item: Playlist, overwrite_existing: bool = False) -> int:
        """Add a new record to the database."""
        db_id = await self.mass.music.database.insert(
            self.db_table,
            {
                "name": item.name,
                "sort_name": item.sort_name,
                # persist the localizable name key + its params so the localized name survives
                # the library round-trip (e.g. builtin playlists, Spotify's per-account
                # "Liked Songs {0}"). params are re-stamped from the provider on each sync.
                "translation_key": item.translation_key,
                "translation_params": serialize_to_json(item.translation_params)
                if item.translation_params
                else None,
                "owner": item.owner,
                "is_editable": item.is_editable,
                "metadata": serialize_to_json(item.metadata),
                "search_name": create_safe_string(item.name, True, True),
                "search_sort_name": create_safe_string(item.sort_name or "", True, True),
                "timestamp_added": int(item.date_added.timestamp()) if item.date_added else UNSET,
                "supported_mediatypes": serialize_to_json(item.supported_mediatypes),
                "is_dynamic": item.is_dynamic,
                # only a Music Assistant playlist carries a record of its own; a playlist of a
                # music service follows the access of that service
                "access": serialize_to_json(item.access)
                if item.access and self._is_music_assistant_playlist(item)
                else None,
            },
        )
        # update/set external id lookup table
        await self.set_external_ids(db_id, item.external_ids)
        # update/set provider_mappings table
        await self.set_provider_mappings(db_id, item.provider_mappings)
        self.logger.debug("added %s to database (id: %s)", item.name, db_id)
        return db_id

    async def _update_library_item(
        self, item_id: str | int, update: Playlist, overwrite: bool = False
    ) -> None:
        """Update existing record in the database."""
        db_id = int(item_id)  # ensure integer
        cur_item = await self.get_library_item(db_id)
        if get_current_user() is not None:
            # a library add of a matching provider item lands here too, so a personal
            # playlist is only rewritten by its owner or a library manager
            self._check_may_manage(cur_item)
        self._verify_update_allowed(cur_item, update)
        metadata = update.metadata if overwrite else cur_item.metadata.update(update.metadata)
        cur_item.external_ids.update(update.external_ids)
        name = update.name if overwrite else cur_item.name
        sort_name = update.sort_name if overwrite else cur_item.sort_name or update.sort_name
        # adopt the synced item's translation_key + params (as a unit) when it supplies a key, so
        # the localized name follows the provider, existing rows backfill, and a stale param (e.g.
        # a renamed Spotify account) self-heals; otherwise keep what we have (unless overwriting).
        if overwrite or update.translation_key is not None:
            translation_key = update.translation_key
            translation_params = update.translation_params
        else:
            translation_key = cur_item.translation_key
            translation_params = cur_item.translation_params
        await self.mass.music.database.update(
            self.db_table,
            {"item_id": db_id},
            {
                # always prefer name/owner from updated item here
                "name": name,
                "sort_name": sort_name,
                "translation_key": translation_key,
                "translation_params": serialize_to_json(translation_params)
                if translation_params
                else None,
                "owner": update.owner or cur_item.owner,
                "is_editable": update.is_editable,
                "metadata": serialize_to_json(metadata),
                "search_name": create_safe_string(name, True, True),
                "search_sort_name": create_safe_string(sort_name or "", True, True),
                "supported_mediatypes": serialize_to_json(update.supported_mediatypes),
                "is_dynamic": update.is_dynamic,
                "timestamp_added": int(update.date_added.timestamp())
                if update.date_added
                else UNSET,
            },
        )
        # update/set external id lookup table
        await self.set_external_ids(
            db_id, update.external_ids if overwrite else cur_item.external_ids
        )
        # update/set provider_mappings table
        provider_mappings = (
            update.provider_mappings
            if overwrite
            else {*update.provider_mappings, *cur_item.provider_mappings}
        )
        await self.set_provider_mappings(db_id, provider_mappings, overwrite)
        self.logger.debug("updated %s in database: (id %s)", update.name, db_id)

    async def _playlist_source(
        self, item_id: str, provider_instance_id_or_domain: str
    ) -> tuple[str, str, Playlist | None]:
        """
        Return where the items of a playlist come from, once the calling user may see it.

        :param item_id: The playlist id on the provider, or its library id.
        :param provider_instance_id_or_domain: The provider the id belongs to, or "library".
        :return: The playlist id on its provider, that provider, and the library playlist
            when it was looked up.
        :raises MediaNotFoundError: The caller may not see the playlist, or may use none of
            its providers.
        """
        if provider_instance_id_or_domain == "library":
            library_item = await self._get_visible_library_item(item_id)
            provider_instance_id_or_domain, item_id = self._select_listing_source(library_item)
            return item_id, provider_instance_id_or_domain, library_item
        if self._is_music_assistant_provider(provider_instance_id_or_domain) and (
            composed_item := await self.get_library_item_by_prov_id(
                item_id, provider_instance_id_or_domain
            )
        ):
            # the access record of a Music Assistant playlist lives on its library row
            self._check_visible(composed_item)
            return item_id, provider_instance_id_or_domain, composed_item
        return item_id, provider_instance_id_or_domain, None

    def _playlist_provider(
        self, provider_instance_id_or_domain: str, strict_provider_instance: bool
    ) -> MediaCatalogMixin | None:
        """
        Return the provider that lists a playlist, None when it serves no catalog.

        :param provider_instance_id_or_domain: The provider instance id or domain.
        :param strict_provider_instance: Only accept this exact instance, and only when it is
            available.
        :raises InsufficientPermissions: The source is not one of the user's music sources.
        :raises ProviderUnavailableError: No provider the user may see serves it.
        """
        provider = self.mass.music.resolve_visible_provider(
            provider_instance_id_or_domain, strict=strict_provider_instance
        )
        return provider if isinstance(provider, MediaCatalogMixin) else None

    @staticmethod
    def _composed_for(provider: MediaCatalogMixin) -> str | None:
        """
        Return the id of the calling user when each user has their own listing of a playlist.

        :param provider: The provider that lists the playlist.
        """
        # a plugin (smart playlists) composes its playlists for the user asking
        if isinstance(provider, MusicProvider) or (user := get_current_user()) is None:
            return None
        return user.user_id

    async def _iter_provider_playlist(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        force_refresh: bool,
        strict_provider_instance: bool,
    ) -> AsyncGenerator[PlaylistPlayableItem]:
        """Yield the items of a provider playlist, page by page."""
        # the provider is resolved once, so every page is served by the same account
        provider = self._playlist_provider(provider_instance_id_or_domain, strict_provider_instance)
        if provider is None:
            return
        # playlist tracks are not stored in the db, we always fetch them (cached) from the
        # provider. The provider decides how many tracks to return; for a dynamic playlist it
        # returns a bounded sample/batch and terminates by yielding no further pages.
        page = 0
        while True:
            async with self.mass.cache.handle_refresh(force_refresh):
                tracks = await provider.get_playlist_tracks(item_id, page=page)
            if not tracks:
                break
            await self._add_audio_metadata(tracks)
            for track in tracks:
                yield track
            page += 1

    async def _list_provider_playlist(
        self,
        item_id: str,
        provider_instance_id: str,
        force_refresh: bool,
        strict_provider_instance: bool,
    ) -> Listing[PlaylistPlayableItem]:
        """
        Return the items of a provider playlist, as far as its provider delivers them.

        A page that fails after the first leaves the listing incomplete; a failing first
        page is raised.

        :param item_id: The playlist id on the provider.
        :param provider_instance_id: The provider instance the playlist is on.
        :param force_refresh: Bypass the caches of the provider.
        :param strict_provider_instance: Only accept this exact provider instance.
        """
        items: list[PlaylistPlayableItem] = []
        try:
            async for item in self._iter_provider_playlist(
                item_id, provider_instance_id, force_refresh, strict_provider_instance
            ):
                items.append(item)
        except PROVIDER_FETCH_ERRORS as err:
            if not items:
                raise
            self.logger.log(
                provider_fetch_log_level(err),
                "Unable to fetch all items of playlist %s from provider %s: %s",
                item_id,
                provider_instance_id,
                err,
            )
            return Listing(items, complete=False)
        return Listing(items)

    async def _assemble_playlist(
        self,
        item_id: str,
        provider_instance_id: str,
        force_refresh: bool,
        strict_provider_instance: bool,
        library_item: Playlist | None,
    ) -> Listing[PlaylistPlayableItem]:
        """Return the items of a provider playlist, to be kept unless it is dynamic."""
        listing = await self._list_provider_playlist(
            item_id, provider_instance_id, force_refresh, strict_provider_instance
        )
        if library_item is not None and listing.complete:
            # every listing of a library playlist refreshes its membership index, so a
            # track's playlists are answered from the library, never by fetching live
            await self._index_playlist_membership(library_item, listing.items)
        if library_item is not None or not listing.complete:
            return listing
        # whether a playlist outside the library is dynamic shows in its details only
        try:
            playlist = await self.get(item_id, provider_instance_id, allow_update_metadata=False)
        except _PLAYLIST_DETAILS_ERRORS:
            return Listing(listing.items, complete=False)
        # the fresh sample a dynamic playlist hands out is never kept
        return Listing(listing.items, complete=not playlist.is_dynamic)

    async def _add_audio_metadata(self, items: Sequence[PlaylistPlayableItem]) -> None:
        """
        Fill in bpm, musical key and energy level from stored audio analysis on tracks that lack them.

        :param items: One page of playlist items, updated in place.
        """
        tracks = [item for item in items if isinstance(item, Track) and item.audio_metadata is None]
        if not tracks:
            return
        metadata = await self.mass.streams.audio_analysis.get_tracks_audio_metadata(tracks)
        for track, track_metadata in zip(tracks, metadata, strict=True):
            track.audio_metadata = track_metadata

    async def _queue_adding_items(
        self,
        db_playlist_id: str | int,
        uris: list[str],
        *,
        parent_uri: str | None = None,
        known_items: dict[str, PlaylistPlayableItem] | None = None,
    ) -> BackgroundTask:
        """Queue adding items to a playlist, as the current user."""
        playlist_name = (await self._get_editable_library_item(db_playlist_id)).name
        user = get_current_user()
        user_id = user.user_id if user else None

        async def _add_items() -> None:
            await self._handle_add_playlist_tracks(
                db_playlist_id, uris, user_id, parent_uri, known_items
            )
            if known_items:
                # a finished task stays in the history and only needs its items for a retry
                known_items.clear()

        return self.mass.tasks.run_background_task(
            name=f"Add items to playlist {playlist_name}",
            handler=_add_items,
            translation_key="add_playlist_tracks",
            translation_owner=self.translation_owner,
            translation_args=[playlist_name],
            user_id=user.user_id if user else None,
            metadata={
                "task_domain": "playlist_add_tracks",
                "playlist_id": str(db_playlist_id),
                "playlist_name": playlist_name,
                "item_count": len(uris),
            },
            allow_retry=True,
            priority=True,
        )

    async def _handle_add_playlist_tracks(  # noqa: C901, PLR0912
        self,
        db_playlist_id: str | int,
        uris: list[str],
        user_id: str | None,
        parent_uri: str | None = None,
        known_items: Mapping[str, PlaylistPlayableItem] | None = None,
    ) -> None:
        """Handle adding playlist items inside a managed task."""
        # ruff: noqa: PLR0915
        # the items are resolved as the user that asked for them, so what that user may not
        # see or play is not copied into the playlist through a task
        set_current_user(await self._task_user(user_id))
        total_requested = len(uris)
        update_current_task_progress(0, "Preparing playlist update")
        db_id = int(db_playlist_id)  # ensure integer
        # the task may run well after it was queued, so the right to edit is checked again
        playlist = await self._get_editable_library_item(db_id)
        if not playlist.is_editable:
            msg = f"Playlist {playlist.name} is not editable"
            raise InvalidDataError(msg)
        # Validate uris to prevent code injection
        uris_to_validate = [*uris, parent_uri] if parent_uri else uris
        for index, uri in enumerate(uris_to_validate, start=1):
            await asyncio.sleep(0)  # yield to eventloop
            _update_stage_progress(
                index,
                len(uris_to_validate),
                0,
                10,
                f"Validating request {index}/{len(uris_to_validate)}",
            )
            # Prevent code injection via newlines in URIs
            if "\n" in uri or "\r" in uri:
                msg = "Invalid URI: newlines not allowed"
                raise InvalidProviderURI(msg)
            await parse_uri(uri)
        # grab all existing track ids in the playlist so we can check for duplicates
        # use _select_edit_target to respect user's provider filter
        playlist_prov_instance, playlist_prov_item_id = self._select_edit_target(playlist)
        playlist_prov = cast(
            "MusicProvider",
            self.mass.music.resolve_visible_provider(playlist_prov_instance, strict=True),
        )

        if ProviderFeature.PLAYLIST_TRACKS_EDIT not in playlist_prov.supported_features:
            msg = f"Provider {playlist_prov.name} does not support editing playlists"
            raise InvalidDataError(msg)

        # track the existing items by id and by uri
        cur_playlist_track_ids: set[str] = set()
        cur_playlist_items: dict[str, PlaylistPlayableItem] = {}

        # collect current track IDs and URIs
        update_current_task_progress_text("Loading current playlist items")
        async for item in self.iter_tracks(playlist.item_id, playlist.provider):
            if item.item_id:
                cur_playlist_track_ids.add(item.item_id)
            if item.uri:
                cur_playlist_items[item.uri] = item
            await asyncio.sleep(0)  # yield to eventloop

        # the items as given, or as their playlist lists them, by uri
        listed_items: dict[str, PlaylistPlayableItem] = dict(known_items or {})
        # the items that are not added, each with the reason
        left_out: list[tuple[str, str]] = []

        def leave_out(uri: str, reason: str, item: PlaylistPlayableItem | None = None) -> None:
            """Note an item that is not added, by its name when that is known."""
            item = item or listed_items.get(uri)
            left_out.append((self._playlist_item_label(item) if item else uri, reason))

        # unwrap URIs to individual track URIs
        unwrapped_uris: list[str] = []
        for index, uri in enumerate(uris, start=1):
            await asyncio.sleep(0)  # yield to eventloop
            _update_stage_progress(
                index,
                total_requested,
                10,
                35,
                f"Expanding request {index}/{total_requested}",
            )
            # URI could be a playlist or album uri, unwrap it
            if not ("://" in uri and len(uri.split("/")) >= 4):
                # NOT a music assistant-style uri (provider://media_type/item_id)
                self.logger.warning(
                    "Not adding %s to playlist %s - not a valid uri", uri, playlist.name
                )
                leave_out(uri, "Not a valid uri")
                continue
            # music assistant-style uri
            # provider://media_type/item_id
            provider_instance_id_or_domain, rest = uri.split("://", 1)
            media_type_str, item_id = rest.split("/", 1)
            media_type = MediaType(media_type_str)
            if media_type == MediaType.ALBUM:
                album_tracks = await self.mass.music.albums.tracks(
                    item_id, provider_instance_id_or_domain, limit=None
                )
                for track in album_tracks:
                    if track.uri is not None:
                        unwrapped_uris.append(track.uri)
            elif media_type == MediaType.PLAYLIST:
                async for item in self.iter_tracks(item_id, provider_instance_id_or_domain):
                    if item.uri is not None:
                        unwrapped_uris.append(item.uri)
                        listed_items[item.uri] = item
                    await asyncio.sleep(0)  # yield to eventloop
            elif media_type in PLAYLIST_MEDIA_TYPES:
                unwrapped_uris.append(uri)
            else:
                self.logger.warning(
                    "Not adding %s to playlist %s - media type not supported in playlists",
                    uri,
                    playlist.name,
                )
                leave_out(uri, "Media type not supported in playlists")
                continue

        if parent_uri and len(uris) > 1 and playlist_prov.domain == "builtin":
            listed_items.update(await self._list_parent(parent_uri))

        # work out the track id's that need to be added
        # filter out duplicates and items that not exist on the provider.
        ids_to_add: list[str] = []
        hidden_sources = self._hidden_sources()
        total_candidates = len(unwrapped_uris)
        for index, uri in enumerate(unwrapped_uris, start=1):
            await asyncio.sleep(0)  # yield to eventloop
            _update_stage_progress(
                index,
                total_candidates,
                35,
                85,
                f"Matching item {index}/{total_candidates}",
            )
            # skip if item already in the playlist
            if uri in cur_playlist_items:
                self.logger.info(
                    "Not adding %s to playlist %s - it already exists",
                    uri,
                    playlist.name,
                )
                leave_out(uri, _ALREADY_IN_PLAYLIST, cur_playlist_items[uri])
                continue

            # special: the builtin provider can handle uri's from all providers (with uri as id)
            if playlist_prov.domain == "builtin":
                # it takes the uri as given, so one naming a source the user may not see is
                # left out here (it resolves the items itself, as this user)
                _, provider_instance_id_or_domain, _ = await parse_uri(uri)
                if provider_instance_id_or_domain in hidden_sources:
                    self.logger.warning(
                        "Not adding %s to playlist %s - not a music source of this user",
                        uri,
                        playlist.name,
                    )
                    leave_out(uri, "Not on one of your music sources")
                    continue
                ids_to_add.append(uri)
                continue

            # parse uri for further processing
            media_type, provider_instance_id_or_domain, item_id = await parse_uri(uri)

            if media_type not in playlist.supported_mediatypes:
                self.logger.warning(
                    "Not adding %s to playlist %s, "
                    "the target playlist doesn't support this media type.",
                    uri,
                    playlist.name,
                )
                leave_out(uri, "Media type not supported by this playlist")
                continue

            # skip if item already in the playlist
            if item_id in cur_playlist_track_ids:
                self.logger.warning(
                    "Not adding %s to playlist %s - it already exists",
                    uri,
                    playlist.name,
                )
                leave_out(uri, _ALREADY_IN_PLAYLIST)
                continue

            # if target playlist is an exact provider match, we can add it
            if provider_instance_id_or_domain in (playlist_prov.instance_id, playlist_prov.domain):
                ids_to_add.append(item_id)
                continue

            if media_type == MediaType.PODCAST_EPISODE:
                # in practice we should not be able to reach here but guard just in case
                self.logger.warning(
                    "Not adding %s to playlist %s - "
                    "podcast episodes must be added to a provider-specific playlist",
                    uri,
                    playlist.name,
                )
                leave_out(uri, "Podcast episodes must be added to a provider-specific playlist")
                continue

            # not exact match - try to get a match for the item on the playlist's provider
            full_item: PlaylistPlayableItem
            controller = cast(
                "AudiobooksController | RadioController | TracksController",
                self.mass.music.get_controller(media_type),
            )
            # a track known only by an external id costs its lookup and nothing more
            looked_up: Track | None = None
            if provider_instance_id_or_domain == EXTERNAL_ID_PROVIDER:
                try:
                    looked_up = await self.mass.music.tracks.get(
                        item_id, EXTERNAL_ID_PROVIDER, allow_update_metadata=False, recursive=False
                    )
                except MediaNotFoundError as err:
                    self.logger.warning("Can't add %s to playlist %s - %s", uri, playlist.name, err)
                    report_current_task_failure(f"Can't add {uri} to playlist: {err}")
                    leave_out(uri, str(err))
                    continue
                full_item = looked_up
            elif media_type == MediaType.TRACK:
                assert isinstance(controller, TracksController)  # for type checking
                full_item = await controller.get(
                    item_id,
                    provider_instance_id_or_domain,
                    allow_update_metadata=False,
                    recursive=provider_instance_id_or_domain != "library",
                )
            else:
                full_item = await controller.get(
                    item_id,
                    provider_instance_id_or_domain,
                    allow_update_metadata=False,
                )
            track_prov_domains = {x.provider_domain for x in full_item.provider_mappings}
            if (
                playlist_prov.is_streaming_provider
                and playlist_prov.domain not in track_prov_domains
            ):
                # try to match the track to the playlist's provider
                if looked_up is not None:
                    # the album the lookup found is the reference, so no album search runs
                    album = looked_up.album
                    matches = await self.mass.music.tracks.match_provider(
                        looked_up,
                        playlist_prov,
                        strict=False,
                        ref_albums=[album] if isinstance(album, Album) else [],
                    )
                else:
                    matches = await controller.match_provider(
                        full_item,  # type: ignore[arg-type]
                        playlist_prov,
                        strict=False,
                    )
                full_item.provider_mappings.update(matches)

            # a track can contain multiple versions on the same provider
            # simply sort by quality and just add the first available version
            for item_mapping in sorted(
                full_item.provider_mappings, key=lambda x: x.quality, reverse=True
            ):
                if not item_mapping.available:
                    continue
                if item_mapping.item_id in cur_playlist_track_ids:
                    leave_out(uri, _ALREADY_IN_PLAYLIST, full_item)
                    break  # already existing in the playlist
                item_prov = self.mass.music.get_visible_provider(item_mapping.provider_instance)
                if not item_prov:
                    continue
                track_version_uri = create_uri(
                    media_type,
                    item_prov.instance_id,
                    item_mapping.item_id,
                )
                if track_version_uri in cur_playlist_items:
                    self.logger.warning(
                        "Not adding %s to playlist %s - it already exists",
                        full_item.name,
                        playlist.name,
                    )
                    leave_out(uri, _ALREADY_IN_PLAYLIST, full_item)
                    break  # already existing in the playlist
                # Add item to provider-specific playlist
                if item_prov.instance_id == playlist_prov.instance_id:
                    if item_mapping.item_id in ids_to_add:
                        leave_out(uri, _ALREADY_IN_PLAYLIST, full_item)
                        break
                    ids_to_add.append(item_mapping.item_id)
                    self.logger.info(
                        "Adding %s to playlist %s",
                        full_item.name,
                        playlist.name,
                    )
                    break
            else:
                self.logger.warning(
                    "Can't add %s to playlist %s - it is not available on provider %s",
                    full_item.name,
                    playlist.name,
                    playlist_prov.name,
                )
                leave_out(uri, f"Not available on {playlist_prov.name}", full_item)

        if not ids_to_add:
            self._report_added_items(playlist, 0, left_out)
            return

        # actually add the tracks to the playlist on the provider
        update_current_task_progress(90, f"Adding {len(ids_to_add)} item(s) to playlist")
        task = get_current_task()
        failures_before = task.failure_count if task else 0
        added = len(ids_to_add)
        refused = 0
        try:
            if playlist_prov.domain == "builtin":
                not_added = await cast("BuiltinProvider", playlist_prov).add_playlist_items(
                    playlist_prov_item_id, ids_to_add, listed_items
                )
                for name, reason in not_added:
                    leave_out(name, reason)
                    await asyncio.sleep(0)  # yield to eventloop
                added -= len(not_added)
            else:
                await playlist_prov.add_playlist_tracks(playlist_prov_item_id, ids_to_add)
                # the provider reports each item it could not add as a task failure
                refused = task.failure_count - failures_before if task else 0
                added -= refused
        finally:
            # an add that fails or is cancelled part way can leave some of the items added
            await self._after_tracks_change(playlist, playlist_prov, playlist_prov_item_id)
        self._report_added_items(playlist, added, left_out, refused)

    async def _list_parent(self, parent_uri: str) -> dict[str, PlaylistPlayableItem]:
        """Return the items of a playlist as it lists them, by uri, none when it can't be listed."""
        listed_items: dict[str, PlaylistPlayableItem] = {}
        media_type, provider_instance_id_or_domain, item_id = await parse_uri(parent_uri)
        if media_type != MediaType.PLAYLIST:
            return listed_items
        try:
            # the user picked the items from the listing, so it is usually still there
            items = await self._kept_tracks(item_id, provider_instance_id_or_domain)
            if items is None:
                # tracks() would serve a part of the playlist when one of its pages fails
                items = await collect_cooperatively(
                    self.iter_tracks(item_id, provider_instance_id_or_domain)
                )
        except _PARENT_LISTING_ERRORS as err:
            self.logger.warning("Unable to list %s: %s", parent_uri, err)
            return listed_items
        for item in items:
            if item.uri is not None:
                listed_items[item.uri] = item
            await asyncio.sleep(0)  # yield to eventloop
        return listed_items

    async def _kept_tracks(
        self, item_id: str, provider_instance_id_or_domain: str
    ) -> list[PlaylistPlayableItem] | None:
        """Return the items of a playlist listed a short while ago, None when it was not."""
        strict_provider_instance = provider_instance_id_or_domain == "library"
        item_id, provider_instance_id_or_domain, _ = await self._playlist_source(
            item_id, provider_instance_id_or_domain
        )
        provider = self._playlist_provider(provider_instance_id_or_domain, strict_provider_instance)
        if provider is None:
            return None
        return await kept_listing(
            self.mass,
            ListingType.PLAYLIST_TRACKS,
            create_uri(MediaType.PLAYLIST, provider.instance_id, item_id),
            item_type=PlaylistPlayableItem,
            user_id=self._composed_for(provider),
        )

    @classmethod
    def _report_added_items(
        cls, playlist: Playlist, added: int, left_out: list[tuple[str, str]], refused: int = 0
    ) -> None:
        """Report on the task how many items were added, and which were left out."""
        # refused: items the provider itself reported as failed, it does not say which
        text = f"Added {added} item(s) to playlist" if added else "No new playlist items to add"
        if total_left_out := len(left_out) + refused:
            text += f", {total_left_out} left out"
            lines = [
                f"Added **{added}** item(s) to **{escape_markdown(playlist.name)}**, "
                f"**{total_left_out}** left out."
            ]
            if refused:
                lines.extend(("", f"{refused} item(s) could not be added, see the task log."))
            cls._add_report_table(lines, "Items left out", ("Item", "Reason"), left_out)
            set_current_task_report("\n".join(lines))
        update_current_task_progress(100, text)

    @classmethod
    def _playlist_item_label(cls, item: PlaylistPlayableItem) -> str:
        """Return a readable label for a playlist item."""
        return cls._migration_track_label(item) if isinstance(item, Track) else item.name

    async def _handle_remove_playlist_tracks(
        self, db_playlist_id: str, items: set[tuple[int, str]], user_id: str | None
    ) -> None:
        """
        Handle removing playlist items inside a managed task.

        :param db_playlist_id: Library playlist id.
        :param items: The position and uri of each item to remove, as listed for the user.
            Items added while the task runs are removed too; those handled are taken out.
        :param user_id: Id of the user that asked for the removal, None for an internal caller.
        """
        # the user is waiting for this, unlike for most other work done in a task
        with request_priority(RequestPriority.NORMAL):
            while items:
                async with self._order_locks[db_playlist_id]:
                    # the account may have changed while the removal waited its turn
                    set_current_user(await self._task_user(user_id))
                    await self._remove_listed_items(db_playlist_id, items)

    async def _remove_listed_items(self, db_playlist_id: str, items: set[tuple[int, str]]) -> None:
        """
        Remove the given items from a playlist, and take them out of the set once that is done.

        :param db_playlist_id: Library playlist id.
        :param items: The position and uri of each item to remove, as listed for the user. One
            added while the removal runs stays in the set, at its position after the removal.
        """
        # the task may run well after it was queued, so the right to edit is checked again
        playlist = await self._get_editable_library_item(db_playlist_id)
        if not playlist.is_editable:
            msg = f"Playlist {playlist.name} is not editable"
            raise InvalidDataError(msg)
        # use _select_edit_target to respect user's provider filter
        playlist_prov_instance, playlist_prov_item_id = self._select_edit_target(playlist)
        provider = self.mass.music.resolve_visible_provider(playlist_prov_instance, strict=True)
        if not isinstance(provider, MusicProvider):
            raise ProviderUnavailableError(f"Provider {playlist_prov_instance} is not available")
        if ProviderFeature.PLAYLIST_TRACKS_EDIT not in provider.supported_features:
            msg = f"Provider {provider.name} does not support editing playlists"
            raise InvalidDataError(msg)
        # more items may be added to the set from here on, those are for the next round
        wanted = set(items)
        # a page that can not be read ends the removal here, before an item on it counts as gone
        positions = await self._current_positions(
            self.iter_tracks(playlist.item_id, "library", force_refresh=True), wanted
        )
        if missing := len(wanted) - len(positions):
            report_current_task_failure(
                f"{missing} of the items to remove are no longer in playlist {playlist.name}"
            )
        try:
            if positions:
                await provider.remove_playlist_tracks(playlist_prov_item_id, positions)
        finally:
            # a removal that fails or is cancelled part way can leave some of the items removed
            await self._after_tracks_change(playlist, provider, playlist_prov_item_id)
        # what was added in the meantime was listed with the items that are gone now still in it
        gone = sorted(position for position, _ in wanted)
        added = items - wanted
        items.clear()
        items.update((position - bisect_left(gone, position), uri) for position, uri in added)

    @staticmethod
    async def _current_positions(
        listed: AsyncIterable[PlaylistPlayableItem], wanted: set[tuple[int, str]]
    ) -> tuple[int, ...]:
        """
        Return the positions at which a playlist holds the given items now, lowest first.

        An item that is no longer in the playlist is left out.

        :param listed: All items of the playlist as it is now.
        :param wanted: The position and uri of each item, as listed earlier.
        """
        positions_by_uri: defaultdict[str | None, list[int]] = defaultdict(list)
        async for item in listed:
            if item.position is not None:
                positions_by_uri[item.uri].append(item.position)
            await asyncio.sleep(0)  # yield to eventloop
        current: list[int] = []
        for position, uri in sorted(wanted):
            if not (candidates := positions_by_uri[uri]):
                continue
            # a song can be in the playlist more than once
            _, nearest = min((abs(now - position), now) for now in candidates)
            candidates.remove(nearest)
            current.append(nearest)
        return tuple(sorted(current))

    async def _uris_at_positions(self, playlist: Playlist, positions: Sequence[int]) -> list[str]:
        """
        Return the uri of the item a playlist lists at each of the given positions.

        :param playlist: The library playlist.
        :param positions: The positions to look up, 1-based.
        :raises InvalidDataError: The playlist has no item at one of the positions.
        """
        listed: dict[int | None, str | None] = {}
        for item in await self.tracks(playlist.item_id, "library", limit=0):
            listed[item.position] = item.uri
            await asyncio.sleep(0)  # yield to eventloop
        uris = [uri for position in positions if (uri := listed.get(position))]
        if len(uris) != len(positions):
            msg = f"Playlist {playlist.name} has no item at one of the given positions"
            raise InvalidDataError(msg)
        return uris

    async def _get_reorderable_playlist(
        self, db_playlist_id: str | int
    ) -> tuple[Playlist, MusicProvider, str]:
        """
        Return a library playlist the current user may reorder, its provider and provider id.

        :param db_playlist_id: Library playlist id.
        :raises InvalidDataError: The playlist or its provider cannot be reordered.
        """
        playlist = await self._get_editable_library_item(db_playlist_id)
        if not playlist.is_editable:
            msg = f"Playlist {playlist.name} is not editable"
            raise InvalidDataError(msg)
        # use _select_edit_target to respect user's provider filter
        playlist_prov_instance, playlist_prov_item_id = self._select_edit_target(playlist)
        provider = self.mass.get_provider(playlist_prov_instance)
        if not provider or not isinstance(provider, MusicProvider):
            raise ProviderUnavailableError(f"Provider {playlist_prov_instance} is not available")
        if ProviderFeature.PLAYLIST_TRACKS_MOVE not in provider.supported_features:
            msg = f"Provider {provider.name} does not support reordering playlists"
            raise InvalidDataError(msg)
        return playlist, provider, playlist_prov_item_id

    def _ensure_order_idle(self, playlist: Playlist) -> None:
        """
        Refuse a change of the playlist's order while another one is still in progress.

        :param playlist: Library playlist about to be moved or removed from.
        :raises ResourceBusyError: A move or removal of the playlist is still in progress.
        """
        for task in self.mass.tasks.list_tasks_for_user(None):
            if (
                task.metadata.get("task_domain") == _PLAYLIST_REMOVE_TASK_DOMAIN
                and task.metadata.get("playlist_id") == playlist.item_id
                and task.status in (TaskStatus.PENDING, TaskStatus.RUNNING)
            ):
                msg = (
                    f"Items are still being removed from playlist {playlist.name}, "
                    "try again once it is done"
                )
                raise ResourceBusyError(msg)
        if self._order_locks[playlist.item_id].locked():
            msg = f"Playlist {playlist.name} is still being reordered, try again once it is done"
            raise ResourceBusyError(msg)

    async def _ensure_positions_hold(
        self, playlist: Playlist, positions: Sequence[int], uris: Sequence[str] | None
    ) -> None:
        """
        Refuse an edit by position when the playlist no longer holds the given items there.

        :param playlist: Library playlist about to be edited.
        :param positions: The positions to edit, 1-based.
        :param uris: The uri the caller expects at each position; None skips the check.
        :raises InvalidDataError: The number of uris does not match the positions, or an item
            at the positions is not the one expected.
        """
        if uris is None:
            return
        if len(uris) != len(positions):
            msg = "Pass one uri for each playlist position"
            raise InvalidDataError(msg)
        current = {
            item.position: item.uri
            for item in await self.tracks(playlist.item_id, "library", force_refresh=True, limit=0)
        }
        if any(current.get(pos) != uri for pos, uri in zip(positions, uris, strict=True)):
            # announce the playlist, so a client showing an older listing reads it again
            self.mass.signal_event(EventType.MEDIA_ITEM_UPDATED, playlist.uri, playlist)
            msg = f"Playlist {playlist.name} changed since it was listed"
            raise InvalidDataError(msg, translation_key="playlist_changed")

    @asynccontextmanager
    async def _moving_order(self, playlist: Playlist) -> AsyncGenerator[None]:
        """
        Hold the order of a playlist: until it is let go moves are refused and removals wait.

        :param playlist: Library playlist whose order has to stay as it is.
        :raises ResourceBusyError: A move or removal of the playlist is still in progress.
        """
        self._ensure_order_idle(playlist)
        async with self._order_locks[playlist.item_id]:
            yield

    async def _refresh_provider_playlist_tracks(
        self, prov_playlist_id: str, provider_instance_id: str
    ) -> None:
        """
        Read all pages of a provider playlist past the caches, so the next read gets them fresh.

        :param prov_playlist_id: The playlist id on the provider.
        :param provider_instance_id: The provider instance the playlist is on.
        """
        page = 0
        try:
            provider = self._playlist_provider(provider_instance_id, strict_provider_instance=True)
            while provider is not None:
                async with self.mass.cache.handle_refresh(True):
                    if not await provider.get_playlist_tracks(prov_playlist_id, page=page):
                        break
                page += 1
        except PROVIDER_FETCH_ERRORS as err:
            # the change itself is done, only the cached copy may stay stale until it expires
            self.logger.log(
                provider_fetch_log_level(err),
                "Unable to refresh playlist %s from provider %s: %s",
                prov_playlist_id,
                provider_instance_id,
                err,
            )

    async def _after_tracks_change(
        self,
        playlist: Playlist,
        provider: MusicProvider,
        prov_playlist_id: str,
        read_back: bool = False,
    ) -> None:
        """
        Let the next look at a playlist see its tracks as they are after a change to them.

        :param playlist: The library playlist whose tracks were changed.
        :param provider: The provider the change was made on.
        :param prov_playlist_id: The id of the playlist on that provider.
        :param read_back: Read the tracks from that provider right away, not at the next look.
        """
        copies = [] if read_back else [(provider, prov_playlist_id)]
        # another user can list the playlist through another account of the same media server
        for mapping in playlist.provider_mappings:
            if (mapping.provider_instance, mapping.item_id) == (
                provider.instance_id,
                prov_playlist_id,
            ):
                continue
            # an account that is down right now keeps its copy as well
            account = self.mass.get_provider(mapping.provider_instance, return_unavailable=True)
            if (
                isinstance(account, MusicProvider)
                and account.instance_id == mapping.provider_instance
            ):
                copies.append((account, mapping.item_id))
        try:
            if read_back:
                await self._refresh_provider_playlist_tracks(prov_playlist_id, provider.instance_id)
            for account, item_id in copies:
                await self._forget_playlist_tracks(playlist, account, item_id)
        finally:
            await self._request_metadata_refresh(playlist)

    async def _forget_playlist_tracks(
        self, playlist: Playlist, provider: MusicProvider, prov_playlist_id: str
    ) -> None:
        """Have a provider drop what it keeps of a playlist's tracks, logging when it fails to."""
        try:
            await provider.forget_playlist_tracks(prov_playlist_id)
        except Exception as err:  # noqa: BLE001 - provider code, the change itself already stands
            # the outcome of the change stands, only the kept copy may stay until it expires
            self.logger.warning(
                "Provider %s could not forget the tracks it kept of playlist %s: %s",
                provider.name,
                playlist.name,
                err,
            )

    async def _request_metadata_refresh(self, playlist: Playlist) -> None:
        """Have the next metadata run refresh the playlist, and announce its changed items."""
        # server-side bookkeeping after an item change, so it bypasses the edit rights that
        # a full update of the record needs
        playlist.metadata.last_refresh = None
        # the membership changed (or may have), so the index rows go with the listings
        await self.mass.music.database.delete(
            DB_TABLE_PLAYLIST_TRACK_MEMBERSHIP, {"playlist_id": int(playlist.item_id)}
        )
        await self.mass.music.database.update(
            self.db_table,
            {"item_id": int(playlist.item_id)},
            {"metadata": serialize_to_json(playlist.metadata)},
        )
        await invalidate_listings(self.mass, playlist)
        self.mass.signal_event(EventType.MEDIA_ITEM_UPDATED, playlist.uri, playlist)

    @staticmethod
    async def _add_provider_playlist_tracks(
        provider: MusicProvider,
        playlist_item_id: str,
        track_ids: list[str],
    ) -> None:
        """Add tracks in ordered batches accepted by provider APIs."""
        for track_id_batch in batched(
            track_ids,
            _PROVIDER_PLAYLIST_ADD_BATCH_SIZE,
            strict=False,
        ):
            await provider.add_playlist_tracks(
                playlist_item_id,
                list(track_id_batch),
            )

    def _parse_summary_row(
        self, db_row: Mapping[str, Any], hidden_sources: set[str]
    ) -> PlaylistSummary:
        """Parse a raw summary db row into a PlaylistSummary object."""
        item = cast("PlaylistSummary", super()._parse_summary_row(db_row, hidden_sources))
        item.owner = db_row["owner"]
        item.is_editable = bool(db_row["is_editable"])
        item.is_dynamic = bool(db_row["is_dynamic"])
        item.metadata.description = db_row["description"]
        item.supported_mediatypes = {
            MediaType(x) for x in json_loads(db_row["supported_mediatypes"])
        }
        if translation_key := db_row["translation_key"]:
            item.translation_key = translation_key
        if translation_params := db_row["translation_params"]:
            item.translation_params = json_loads(translation_params)
        if raw_access := db_row["access"]:
            item.access = PlaylistAccess.from_dict(json_loads(raw_access))
        return item

    def _listing_filter_clause(self, query_params: dict[str, Any]) -> str | None:
        """Return the condition that hides the playlists the calling user may not see."""
        if (user := get_current_user()) is None:
            return None
        query_params["access_user_id"] = user.user_id
        access = f"{self.db_table}.access"
        # mirrors access_allows(); a record that can not be read hides its playlist
        visible = [
            f"json_extract({access}, '$.owner') = :access_user_id",
            f"json_extract({access}, '$.sharing') = '{ProviderSharing.EVERYONE.value}'",
            f"(json_extract({access}, '$.sharing') = '{ProviderSharing.SELECTED.value}' AND EXISTS("
            f"SELECT 1 FROM json_each({access}, '$.shared_users') WHERE value = :access_user_id))",
        ]
        if user.role != UserRole.GUEST:
            visible.append(
                f"json_extract({access}, '$.sharing') = '{ProviderSharing.MEMBERS.value}'"
            )
        return f"({access} IS NULL OR (json_valid({access}) AND ({' OR '.join(visible)})))"

    async def _get_visible_library_item(self, item_id: int | str) -> Playlist:
        """Return the library playlist, hidden from the caller when it may not see it."""
        # one on music sources the caller may not see is a plain miss, without its name
        playlist = await self.get_visible_library_item_by_prov_id(str(item_id), "library")
        if playlist is None:
            raise MediaNotFoundError(f"playlist not found in library: {item_id}")
        self._check_visible(playlist)
        return playlist

    async def _get_editable_library_item(self, item_id: int | str) -> Playlist:
        """Return the library playlist, if the caller may change its items."""
        playlist = await self.get_library_item(item_id)
        self.check_edit_allowed(playlist)
        return playlist

    def _check_visible(self, playlist: Playlist) -> None:
        """Raise when the calling user may not see the given playlist."""
        if not self.visible_to_caller(playlist):
            raise MediaNotFoundError(f"playlist not found in library: {playlist.item_id}")

    def _check_may_edit_items(self, playlist: Playlist) -> None:
        """Raise when the calling user may not add or remove items of the given playlist."""
        if self._may_manage(playlist) or (
            playlist.access is not None
            and playlist.access.collaborative
            and access_allows(playlist.access, get_current_user())
        ):
            return
        raise self._not_owned_error(playlist)

    def _select_edit_target(self, playlist: Playlist) -> tuple[str, str]:
        """
        Return the provider instance and playlist id there that a change of the items goes to.

        An account that has the playlist in its library comes before one that does not,
        and the user's own account before one without an owner.

        :param playlist: The library playlist about to be changed.
        :raises MediaNotFoundError: The playlist is on no available music source of the caller.
        :raises InsufficientPermissions: The caller may write to none of its music sources.
        """
        user = get_current_user()
        if user is None or self._is_music_assistant_playlist(playlist):
            return self._select_provider_id(playlist)
        # the other accounts of a streaming service only got a copy of the link
        if held := {x for x in playlist.provider_mappings if x.in_library}:
            playlist = replace(playlist, provider_mappings=held)
        # several accounts of a media server can list the same playlist
        writable = {
            mapping
            for mapping in playlist.provider_mappings
            if may_write_to_source(self.mass, mapping.provider_instance, user)
        }
        own = {
            mapping
            for mapping in writable
            if source_owner(self.mass, mapping.provider_instance) == user.user_id
        }
        if own:
            # an own account that is down leaves the change to one without an owner
            with suppress(MediaNotFoundError):
                return self._select_provider_id(replace(playlist, provider_mappings=own))
        if writable:
            return self._select_provider_id(replace(playlist, provider_mappings=writable))
        target = self._select_provider_id(playlist)
        self._check_may_write_to_source(target[0])
        return target

    def _select_listing_source(self, playlist: Playlist) -> tuple[str, str]:
        """
        Return the provider instance and playlist id there that the items are listed from.

        :param playlist: The library playlist to list.
        :raises MediaNotFoundError: The playlist is on no available music source of the caller.
        """
        # an edit goes by the positions the user sees, so list the copy that it would change
        with suppress(InsufficientPermissions, MediaNotFoundError):
            return self._select_edit_target(playlist)
        return self._select_provider_id(playlist)

    def _select_writable_account(self, domain: str) -> MusicProvider | None:
        """
        Return the account of a music service that the calling user may write to, if any.

        The user's own account comes before one without an owner. An internal caller has no
        account of its own, so it gets None, and so does the name that is an account's exact id.

        :param domain: The provider domain of the music service.
        """
        if (user := get_current_user()) is None:
            return None
        accounts = [x for x in self.mass.music.providers if x.available and x.domain == domain]
        if any(account.instance_id == domain for account in accounts):
            # the id of a single instance is the domain, so that exact account is meant
            return None
        writable = [
            account
            for account in accounts
            if may_write_to_source(self.mass, account.instance_id, user)
        ]
        return min(
            writable,
            key=lambda account: source_owner(self.mass, account.instance_id) != user.user_id,
            default=None,
        )

    def _check_may_write_to_source(self, instance_id: str) -> None:
        """Raise when the calling user may not change the playlists of the given music source."""
        # no user context means an internal (server-side) caller, which is trusted
        if (user := get_current_user()) is None or may_write_to_source(
            self.mass, instance_id, user
        ):
            return
        raise InsufficientPermissions(
            "Only the owner of this music source can change its playlists",
            translation_key="source_playlists_owner_only",
        )

    def _check_may_manage(self, playlist: Playlist) -> None:
        """Raise when the calling user may not manage the given playlist."""
        if self._may_manage(playlist):
            return
        # a playlist the caller may not see is not even confirmed to exist
        self._check_visible(playlist)
        raise self._not_owned_error(playlist)

    def _may_manage(self, playlist: Playlist) -> bool:
        """Return whether the calling user owns the playlist or manages the whole library."""
        # no user context means an internal (server-side) caller, which is trusted
        if (user := get_current_user()) is None or playlist.access is None:
            return True
        return playlist.access.owner == user.user_id or has_scope(user, Scope.LIBRARY_MANAGE)

    @staticmethod
    def _not_owned_error(playlist: Playlist) -> InsufficientPermissions:
        """Return the error for a change only the owner of the playlist may make."""
        return InsufficientPermissions(
            f"Only the owner of {playlist.name} may change it",
            translation_key="playlist_not_owned",
        )

    async def _task_user(self, user_id: str | None) -> User | None:
        """
        Return the user a queued playlist change runs as, None for an internal caller.

        :param user_id: Id of the user that queued the change, None for an internal caller.
        :raises InsufficientPermissions: The account was disabled or removed, or lost the
            right to change the library, while the change was pending.
        """
        if user_id is None:
            return None
        user = await self.mass.webserver.auth.get_user(user_id)
        if user is None or not has_scope(user, Scope.LIBRARY_WRITE):
            raise InsufficientPermissions("The user that queued this change may no longer do so")
        return user

    async def _validate_access_user(
        self, user_id: str, on_record: bool, owner: bool = False
    ) -> None:
        """
        Raise when a playlist may not be shared with, or owned by, the given user.

        :param user_id: The user to look up.
        :param on_record: Whether the user is already on the access record of the playlist; a
            disabled account is then accepted.
        :param owner: Whether the user is to own the playlist.
        """
        user = await self.mass.webserver.auth.get_user(user_id)
        if user is None and not on_record:
            raise InvalidDataError(
                f"Unknown or disabled user: {user_id}",
                translation_key="unknown_or_disabled_user",
                translation_args=[user_id],
            )
        if not owner or user is None:
            return
        if user.role == UserRole.GUEST or user.username == HOMEASSISTANT_SYSTEM_USER:
            raise InvalidDataError(
                "Only a member can own a playlist",
                translation_key="playlist_owner_must_be_member",
            )

    async def _store_access(self, item_id: str | int, access: PlaylistAccess | None) -> Playlist:
        """Store the access record of a library playlist and announce the change."""
        db_id = int(item_id)
        await self.mass.music.database.update(
            self.db_table, {"item_id": db_id}, {"access": serialize_to_json(access)}
        )
        # cached search results hold the playlists a user could see at the time
        await self.mass.cache.delete(
            None, category=CACHE_CATEGORY_SEARCH_RESULTS, provider=self.mass.music.domain
        )
        playlist = await self.get_library_item(db_id)
        self.mass.signal_event(EventType.MEDIA_ITEM_UPDATED, playlist.uri, playlist)
        return playlist

    def _is_music_assistant_provider(self, provider_instance_id_or_domain: str) -> bool:
        """Return whether the given provider is the builtin provider or a plugin provider."""
        if provider_instance_id_or_domain == "builtin":
            return True
        provider = self.mass.get_provider(provider_instance_id_or_domain, return_unavailable=True)
        return provider is not None and (
            provider.domain == "builtin" or provider.type == ProviderType.PLUGIN
        )

    def _is_music_assistant_playlist(self, playlist: Playlist) -> bool:
        """Return whether the playlist is one Music Assistant composes itself."""
        return any(
            x.provider_domain == "builtin" or self._is_music_assistant_provider(x.provider_instance)
            for x in playlist.provider_mappings
        )
