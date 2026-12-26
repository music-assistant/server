"""Manage MediaItems of type Track."""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Collection, Iterable
from contextlib import suppress
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import groupby
from typing import TYPE_CHECKING, Any, Final, Never, cast

from aiohttp import ClientError
from music_assistant_models.auth import Scope
from music_assistant_models.enums import (
    ExternalID,
    ListingType,
    MediaType,
    ProviderFeature,
    ProviderType,
    SortDirection,
    SortField,
)
from music_assistant_models.errors import (
    InvalidDataError,
    InvalidProviderID,
    LoginFailed,
    MediaNotFoundError,
    MusicAssistantError,
    ProviderPermissionDenied,
    ProviderUnavailableError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
    UnsupportedFeaturedException,
)
from music_assistant_models.helpers import create_safe_string
from music_assistant_models.media_items import (
    Album,
    Artist,
    ItemMapping,
    ItemMappingSummary,
    ProviderMapping,
    Track,
    TrackSummary,
    UniqueList,
)

from music_assistant.constants import (
    DB_TABLE_ALBUM_TRACKS,
    DB_TABLE_ALBUMS,
    DB_TABLE_TRACK_ARTISTS,
    DB_TABLE_TRACKS,
)
from music_assistant.controllers.metadata.constants import MUSICBRAINZ_LINK_DOMAINS
from music_assistant.controllers.music.constants import MATCH_SEARCH_LIMIT, SIMILAR_ITEMS_LIMIT
from music_assistant.controllers.music.helpers import (
    provider_mappings_for_update,
    search_name_match_clause,
)
from music_assistant.controllers.music.listing import apply_listing, resolve_listing_sort
from music_assistant.controllers.music.listing_cache import Listing, invalidate_listings
from music_assistant.controllers.provider_proxy.aggregate import AggregateEvidence
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.compare import (
    TrackMatchConfidence,
    compare_artists,
    compare_media_item,
    compare_track,
    compare_track_evidence,
    compare_track_title,
    get_keep_remasters_apart,
    loose_compare_strings,
    track_durations_agree,
    track_versions_conflict,
    tracks_share_title_or_artist,
)
from music_assistant.helpers.database import UNSET
from music_assistant.helpers.external_ids import is_valid_isrc, normalize_external_id
from music_assistant.helpers.json import json_loads, serialize_to_json
from music_assistant.helpers.lyrics import extract_lrc_lyrics, normalize_lrc_lyrics
from music_assistant.helpers.provider_access import visible_items
from music_assistant.helpers.throttle_retry import is_rate_limit_error
from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.musicbrainz.provider import recording_matches_track

from .base import (
    EXTERNAL_ID_LOOKUP_ERRORS,
    MAX_EXTERNAL_ID_MATCH_LOOKUPS,
    REFRESH_FETCH_ERRORS,
    MediaControllerBase,
    TrackSyncDetails,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from music_assistant import MusicAssistant
    from music_assistant.models.media_capabilities import MusicDiscoveryMixin
    from music_assistant.providers.musicbrainz.models import MusicBrainzRecording


# a provider that fails this many items in a row is dropped from the rest of a matching
# run, so the remaining items do not each pay the same timeout or retry cycle
MAX_CONSECUTIVE_PROVIDER_FAILURES: Final[int] = 3
# how long a rate limited provider is left alone when it named no Retry-After
DEFAULT_RATE_LIMIT_PAUSE: Final[int] = 60
# the failures that say the provider itself can serve no item at all: it is unreachable
# or it does not accept our credentials. A caller that walks many items stops asking it
# instead of paying the same failure once per remaining item
PROVIDER_UNUSABLE_ERRORS: Final[tuple[type[Exception], ...]] = (
    LoginFailed,
    ProviderUnavailableError,
)
# the ways a match attempt on one provider is expected to fail
PROVIDER_MATCH_ERRORS: Final[tuple[type[Exception], ...]] = (
    *PROVIDER_UNUSABLE_ERRORS,
    ClientError,
    OSError,
    ProviderPermissionDenied,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
    TimeoutError,
)
# the recording a found track is being stored as; no row of another song may take it in
_RECORDING_BEING_STORED: ContextVar[MusicBrainzRecording | None] = ContextVar(
    "_RECORDING_BEING_STORED", default=None
)


@dataclass(frozen=True, slots=True)
class TrackProviderMatch:
    """Matched provider track with its confidence and target mapping."""

    track: Track
    mapping: ProviderMapping
    confidence: TrackMatchConfidence
    # Hydrated album evidence, if album-level comparison was needed.
    album: Album | ItemMapping | None = None


@dataclass(frozen=True, slots=True)
class TrackProviderMatchResult:
    """Result of resolving a track on one provider."""

    match: TrackProviderMatch | None = None
    ambiguous: bool = False
    # Highest confidence tier this provider could not disambiguate.
    ambiguous_confidence: TrackMatchConfidence | None = None


@dataclass
class ProviderMatchFailures:
    """
    Per-provider failure state shared by every item of one matching run.

    A failed attempt marks the item it happened on, while a provider that can serve no
    item at all is dropped for the rest of the run.
    """

    unusable: set[str] = field(default_factory=set)
    consecutive_failures: Counter[str] = field(default_factory=Counter)
    # monotonic deadline until which a rate limited provider is not asked again
    rate_limited_until: dict[str, float] = field(default_factory=dict)

    def blocked(self, provider_instance_id: str) -> bool:
        """
        Return whether a provider may no longer be asked for a match.

        :param provider_instance_id: Provider instance to check.
        """
        return provider_instance_id in self.unusable

    def mark_unusable(self, provider_instance_id: str) -> None:
        """
        Drop a provider from the remainder of this matching run.

        :param provider_instance_id: Provider instance that can serve no further item.
        """
        self.unusable.add(provider_instance_id)

    def rate_limited(self, provider_instance_id: str) -> bool:
        """
        Return whether a provider is still held back by a rate limit.

        :param provider_instance_id: Provider instance to check.
        """
        deadline = self.rate_limited_until.get(provider_instance_id)
        if deadline is None:
            return False
        if deadline <= time.monotonic():
            # the wait is over, the provider takes part in the run again
            del self.rate_limited_until[provider_instance_id]
            return False
        return True

    def record_success(self, provider_instance_id: str) -> None:
        """
        Clear the failure streak of a provider that answered.

        :param provider_instance_id: Provider instance that answered an attempt.
        """
        self.consecutive_failures.pop(provider_instance_id, None)

    def record_failure(self, provider_instance_id: str, error: BaseException) -> None:
        """
        Record one failed attempt.

        :param provider_instance_id: Provider instance the attempt was made on.
        :param error: Error the attempt failed with.
        """
        if is_rate_limit_error(error):
            # a rate limit lifts by itself, so the provider is held back for the wait it
            # asked for rather than dropped. Not every provider paces itself behind a
            # cooldown of its own, so the remaining items must not keep asking it
            pause = getattr(error, "backoff_time", 0) or DEFAULT_RATE_LIMIT_PAUSE
            self.rate_limited_until[provider_instance_id] = max(
                self.rate_limited_until.get(provider_instance_id, 0.0),
                time.monotonic() + pause,
            )
            return
        if isinstance(error, PROVIDER_UNUSABLE_ERRORS):
            self.mark_unusable(provider_instance_id)
            return
        self.consecutive_failures[provider_instance_id] += 1
        if self.consecutive_failures[provider_instance_id] >= MAX_CONSECUTIVE_PROVIDER_FAILURES:
            self.mark_unusable(provider_instance_id)


def rate_limit_issue(provider_name: str) -> str:
    """
    Return the report text for an item a rate limited provider was not asked about.

    :param provider_name: Display name of the rate limited provider.
    """
    return f"Rate limited on {provider_name}"


@dataclass(frozen=True, slots=True)
class TrackProviderEnrichment:
    """Track enriched with provider matches without changing the library."""

    track: Track
    matches: tuple[TrackProviderMatch, ...]
    ambiguous_providers: tuple[str, ...]
    failed_providers: tuple[str, ...]
    used_library_item: bool
    rate_limited_providers: tuple[str, ...] = ()


class TracksController(MediaControllerBase[Track]):
    """Controller managing MediaItems of type Track."""

    db_table = DB_TABLE_TRACKS
    media_type = MediaType.TRACK
    item_cls = Track
    summary_item_cls = TrackSummary
    not_available_translation_key = "track_not_available_on_music_services"
    # a track found by its recording id is kept under it, for later lookups and top tracks
    stored_external_id_types = frozenset({ExternalID.MB_RECORDING})

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize class."""
        super().__init__(mass)
        # register (extra) api handlers
        api_base = self.api_base
        self.mass.register_api_command(
            f"music/{api_base}/letter_index",
            self.letter_index,
            required_scope=Scope.LIBRARY_READ,
            allow_impersonation=True,
        )
        self.mass.register_api_command(
            f"music/{api_base}/track_versions", self.versions, required_scope=Scope.LIBRARY_READ
        )
        self.mass.register_api_command(
            f"music/{api_base}/track_albums", self.albums, required_scope=Scope.LIBRARY_READ
        )
        self.mass.register_api_command(
            f"music/{api_base}/preview", self.get_preview_url, required_scope=Scope.LIBRARY_READ
        )
        self.mass.register_api_command(
            f"music/{api_base}/similar_tracks",
            self.similar_tracks,
            required_scope=Scope.LIBRARY_READ,
        )

    @property
    def base_query(self) -> tuple[str, dict[str, Any]]:
        """Return the base SELECT query for tracks and its bound query params."""
        # NOTE: the track_album subquery is fully self-contained (correlated) so the
        # outer query needs no join with album_tracks (which would fan out rows for
        # tracks that appear on multiple albums and force a GROUP BY). For tracks on
        # multiple albums it prefers :preferred_album_id (used for album track
        # listings) and otherwise deterministically picks the lowest album id.
        query = f"""
        SELECT
            tracks.*,
            {self._external_ids_query()} AS external_ids,
            {self._favorite_query()} AS favorite,
            {self._provider_mappings_query()} AS provider_mappings,

            (SELECT JSON_GROUP_ARRAY(
                json_object(
                'item_id', artists.item_id,
                'provider', 'library',
                    'name', artists.name,
                    'sort_name', artists.sort_name,
                    'media_type', 'artist',
                    'external_ids', json({self._external_ids_query(MediaType.ARTIST, "artists")})
                )) FROM artists JOIN track_artists on track_artists.track_id = tracks.item_id  WHERE artists.item_id = track_artists.artist_id) AS artists,
            (SELECT
                json_object(
                'item_id', albums.item_id,
                'provider', 'library',
                    'name', albums.name,
                    'version', COALESCE(albums.version, ''),
                    'sort_name', albums.sort_name,
                    'media_type', 'album',
                    'year', albums.year,
                    'disc_number', album_tracks.disc_number,
                    'disc_subtitle', album_tracks.disc_subtitle,
                    'track_number', album_tracks.track_number,
                    'images', json_extract(albums.metadata, '$.images')
                ) FROM album_tracks
                JOIN albums ON albums.item_id = album_tracks.album_id
                WHERE album_tracks.track_id = tracks.item_id
                ORDER BY (album_tracks.album_id IS :preferred_album_id) DESC, album_tracks.album_id
                LIMIT 1) AS track_album
            FROM tracks
            """
        return query, {"preferred_album_id": None}

    @property
    def summary_query(self) -> tuple[str, dict[str, Any]]:
        """Return the slim SELECT query used for track summary listings."""
        # the track_album subquery follows the same correlated pattern as in base_query
        # (see the NOTE there), just with the few fields a list row needs
        query = f"""
        SELECT
            {self._summary_base_columns()},
            tracks.version,
            tracks.duration,
            json_extract(tracks.metadata, '$.explicit') AS explicit,
            json_extract(tracks.metadata, '$.release_date') AS release_date,
            {self._provider_mappings_query()} AS provider_mappings,
            {self._artist_mappings_summary_query(DB_TABLE_TRACK_ARTISTS, "track_id")} AS artists,
            (SELECT
                json_object(
                'item_id', albums.item_id,
                    'name', albums.name,
                    'sort_name', albums.sort_name,
                    'year', albums.year,
                    'disc_number', album_tracks.disc_number,
                    'disc_subtitle', album_tracks.disc_subtitle,
                    'track_number', album_tracks.track_number,
                    'images', json_extract(albums.metadata, '$.images')
                ) FROM album_tracks
                JOIN albums ON albums.item_id = album_tracks.album_id
                WHERE album_tracks.track_id = tracks.item_id
                ORDER BY (album_tracks.album_id IS :preferred_album_id) DESC, album_tracks.album_id
                LIMIT 1) AS track_album
            FROM tracks
            """
        return query, {"preferred_album_id": None}

    async def get(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        allow_update_metadata: bool = True,
        recursive: bool = True,
        album_uri: str | None = None,
    ) -> Track:
        """Return (full) details for a single media item."""
        track = await super().get(
            item_id,
            provider_instance_id_or_domain,
            allow_update_metadata=allow_update_metadata,
        )
        track.audio_metadata = await self.mass.streams.audio_analysis.get_track_audio_metadata(
            track
        )
        if not recursive and album_uri is None:
            # return early if we do not want recursive full details and no album uri is provided
            return track

        # append full album details to full track item (resolve ItemMappings)
        try:
            if album_uri:
                item = await self.mass.music.get_item_by_uri(album_uri, allow_update_metadata=False)
                if isinstance(item, Album):
                    track.album = item
            elif track.provider == "library":
                # grab the first album this track is attached to, on the user's sources; the
                # row's album mapping is dropped when none is
                track.album = None
                for album_track_row in await self.mass.music.database.get_rows(
                    DB_TABLE_ALBUM_TRACKS, {"track_id": int(track.item_id)}
                ):
                    if album := await self.mass.music.albums.get_visible_library_item_by_prov_id(
                        str(album_track_row["album_id"]), "library"
                    ):
                        track.album = album
                        break
            elif isinstance(track.album, ItemMapping) or (track.album and not track.album.image):
                track.album = await self.mass.music.albums.get(
                    track.album.item_id,
                    track.album.provider,
                    allow_update_metadata=False,
                    recursive=False,
                )
        except MusicAssistantError as err:
            # edge case where playlist track has invalid albumdetails
            self.logger.warning("Unable to fetch album details for %s - %s", track.uri, str(err))

        if not recursive:
            return track

        # append artist details to full track item (resolve ItemMappings)
        track_artists = []
        for artist in track.artists:
            if not isinstance(artist, ItemMapping):
                track_artists.append(artist)
                continue
            try:
                track_artists.append(
                    await self.mass.music.artists.get(
                        artist.item_id,
                        artist.provider,
                        allow_update_metadata=False,
                    )
                )
            except MusicAssistantError as err:
                # edge case where playlist track has invalid artistdetails
                self.logger.warning("Unable to fetch artist details %s - %s", artist.uri, str(err))
        track.artists = UniqueList(track_artists)
        return track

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
        explicit: bool | None = None,
        *,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        summary: bool = True,
        reachable_via: list[str] | None = None,
        random_seed: int | None = None,
        **kwargs: Any,
    ) -> list[Track]:
        """
        Get in-database tracks.

        :param favorite: Only include the current user's likes (True) or dislikes (False).
        :param search: Filter by search query.
        :param limit: Maximum number of items to return.
        :param offset: Number of items to skip.
        :param random_seed: Keep random ordering stable across pages with the same seed.
        :param order_by: DEPRECATED - use sort_field and sort_direction instead.
        :param provider: Filter by provider instance ID (single string or list).
        :param genre: Filter by genre id(s).
        :param played_only: Filter to only played tracks.
        :param explicit: Filter by explicit content (True=only explicit, False=no explicit, None=all).
        :param sort_field: Sort field to use.
        :param sort_direction: Sort direction, the field's default when omitted.
        :param summary: When True (default), return slim summary items containing only the
            fields needed for a list view. Set to False to get fully hydrated items.
        :param reachable_via: Restrict results to items with a provider mapping reachable
            through one of these provider instance ids (OR semantics). See
            `MediaControllerBase.library_items` for the full semantics.
        """
        field, direction = self.resolve_sort(sort_field, sort_direction, order_by)
        reachable_via = self._resolve_reachable_via(reachable_via)
        if reachable_via is not None and not reachable_via:
            return []
        extra_query_params: dict[str, Any] = {}
        # Apply explicit content filter
        extra_query_parts = self._library_filter_parts(explicit)
        extra_join_parts: list[str] = []

        artist_join_added = False
        if field == SortField.ARTIST_NAME:
            extra_join_parts.append(
                "JOIN track_artists ON track_artists.track_id = tracks.item_id "
                "JOIN artists ON artists.item_id = track_artists.artist_id"
            )
            artist_join_added = True

        if search and " - " in search:
            artist_str, title_str = search.split(" - ", 1)
            search = None
            title_str = create_safe_string(title_str, True, True)
            artist_str = create_safe_string(artist_str, True, True)
            extra_query_parts.append(
                search_name_match_clause("tracks", title_str, "search_title", extra_query_params)
            )
            if not artist_join_added:
                extra_join_parts.append(
                    "JOIN track_artists ON track_artists.track_id = tracks.item_id "
                    "JOIN artists ON artists.item_id = track_artists.artist_id "
                    "AND "
                    + search_name_match_clause(
                        "artists", artist_str, "search_artist", extra_query_params
                    )
                )
                artist_join_added = True
            else:
                extra_query_parts.append(
                    search_name_match_clause(
                        "artists", artist_str, "search_artist", extra_query_params
                    )
                )
        result = await self.get_library_items_by_query(
            favorite=favorite,
            search=search,
            genre_ids=genre,
            limit=limit,
            offset=offset,
            sort_field=field,
            sort_direction=direction,
            provider_filter=self._provider_filter_considering_reachability(provider, reachable_via),
            extra_query_parts=extra_query_parts,
            extra_query_params=extra_query_params,
            extra_join_parts=extra_join_parts,
            played_only=played_only,
            in_library_only=True,
            summary=summary,
            reachable_via=reachable_via,
            random_seed=random_seed,
        )
        if search and len(result) < 25 and not offset:
            # append artist items to result
            artist_search_str = create_safe_string(search, True, True)
            if artist_join_added:
                # JOIN already exists for sorting, only add WHERE clause
                extra_query_parts.append(
                    search_name_match_clause(
                        "artists", artist_search_str, "search_artist", extra_query_params
                    )
                )
            else:
                # JOIN not yet added, add it with the search condition
                extra_join_parts.append(
                    "JOIN track_artists ON track_artists.track_id = tracks.item_id "
                    "JOIN artists ON artists.item_id = track_artists.artist_id "
                    "AND "
                    + search_name_match_clause(
                        "artists", artist_search_str, "search_artist", extra_query_params
                    )
                )
            existing_uris = {item.uri for item in result}
            for _track in await self.get_library_items_by_query(
                favorite=favorite,
                search=None,
                genre_ids=genre,
                limit=limit,
                sort_field=field,
                sort_direction=direction,
                provider_filter=self._provider_filter_considering_reachability(
                    provider, reachable_via
                ),
                extra_query_parts=extra_query_parts,
                extra_query_params=extra_query_params,
                extra_join_parts=extra_join_parts,
                in_library_only=True,
                summary=summary,
                reachable_via=reachable_via,
                random_seed=random_seed,
            ):
                # prevent duplicates (when artist is also in the title)
                if _track.uri not in existing_uris:
                    result.append(_track)
        return result

    async def letter_index(
        self,
        favorite: bool | None = None,
        search: str | None = None,
        provider: str | list[str] | None = None,
        genre: int | list[int] | None = None,
        played_only: bool = False,
        explicit: bool | None = None,
        *,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        reachable_via: list[str] | None = None,
    ) -> list[dict[str, str | int]]:
        """
        Return where each starting letter begins in the in-database tracks listing.

        Each entry holds a letter ("A" to "Z", or "#" for anything else) and the offset of
        its first track in ``library_items`` for the same arguments, in listing order.
        Empty when sorted on anything but name or sort name, or when searching.

        :param favorite: Only include the current user's likes (True) or dislikes (False).
        :param search: Filter by search query.
        :param provider: Filter by provider instance ID (single string or list).
        :param genre: Filter by genre id(s).
        :param played_only: Filter to only played tracks.
        :param explicit: Filter by explicit content (True=only explicit, False=no explicit, None=all).
        :param sort_field: Sort field to use.
        :param sort_direction: Sort direction, the field's default when omitted.
        :param reachable_via: Restrict results to items with a provider mapping reachable
            through one of these provider instance ids, see `library_items`.
        """
        query_params: dict[str, Any] = {}
        return await self._library_letter_index(
            self._library_filter_parts(explicit),
            query_params,
            favorite=favorite,
            search=search,
            provider=provider,
            genre=genre,
            played_only=played_only,
            sort_field=sort_field,
            sort_direction=sort_direction,
            reachable_via=reachable_via,
        )

    async def versions(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        search: str | None = None,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        limit: int | None = 500,
        offset: int = 0,
        random_seed: int | None = None,
    ) -> list[Track]:
        """
        Return the versions of a track on all providers, searched, sorted and paged.

        :param item_id: The track id on the provider, or its library id.
        :param provider_instance_id_or_domain: The provider the id belongs to, or "library".
        :param search: Only list the versions whose name, album name or artist name contains
            this text.
        :param sort_field: Sort field, the order the providers list them in (ORIGINAL) when
            omitted.
        :param sort_direction: Sort direction, the field's default when omitted.
        :param limit: Maximum number of versions to return; 0 returns them all.
        :param offset: Number of versions to skip.
        :param random_seed: Keep random ordering stable across pages with the same seed.
        :raises InvalidDataError: When the sort field is not offered for versions.
        """
        return await self._versions_listing(
            item_id,
            provider_instance_id_or_domain,
            lambda provider_id: self._assemble_versions(item_id, provider_id),
            search=search,
            sort_field=sort_field,
            sort_direction=sort_direction,
            limit=limit,
            offset=offset,
            random_seed=random_seed,
        )

    async def albums(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        in_library_only: bool = False,
        search: str | None = None,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        limit: int | None = 500,
        offset: int = 0,
        random_seed: int | None = None,
    ) -> list[Album]:
        """
        Return the albums a track appears on, searched, sorted and paged.

        The albums are found through a search on the library and all providers, whose
        results the search keeps for a while.

        :param item_id: The track id on the provider, or its library id.
        :param provider_instance_id_or_domain: The provider the id belongs to, or "library".
        :param in_library_only: Only list the albums that are in the library.
        :param search: Only list the albums whose name or artist name contains this text.
        :param sort_field: Sort field, the order the search finds them in (ORIGINAL) when
            omitted.
        :param sort_direction: Sort direction, the field's default when omitted.
        :param limit: Maximum number of albums to return; 0 returns them all.
        :param offset: Number of albums to skip.
        :param random_seed: Keep random ordering stable across pages with the same seed.
        :raises InvalidDataError: When the sort field is not offered for track albums.
        """
        sort_field, sort_direction = resolve_listing_sort(
            ListingType.TRACK_ALBUMS, sort_field, sort_direction
        )
        full_track = await self.get(item_id, provider_instance_id_or_domain)
        db_items = (
            await self.get_library_track_albums(full_track.item_id)
            if full_track.provider == "library"
            else []
        )
        # return all (unique) items from all providers
        result: UniqueList[Album] = UniqueList(db_items)
        # use search to get all items on the provider
        search_query = f"{full_track.artist_str} - {full_track.name}"
        # TODO: we could use musicbrainz info here to get a list of all releases known
        unique_ids: set[str] = set()
        # explicitly search all providers as we want all album versions
        # of this track, including those already mapped in the library
        search_providers = ["library", *self.mass.music.get_unique_providers()]
        search_results = await self.mass.music.search(
            search_query, [MediaType.TRACK], providers=search_providers
        )
        for prov_item in search_results.tracks:
            if not isinstance(prov_item, Track):  # for type checking
                continue
            if not loose_compare_strings(full_track.name, prov_item.name):
                continue
            if not prov_item.album:
                continue
            if not compare_artists(full_track.artists, prov_item.artists, any_match=True):
                continue
            unique_id = f"{prov_item.album.name}.{prov_item.album.version}"
            if unique_id in unique_ids:
                continue
            unique_ids.add(unique_id)
            # prefer db item
            if db_item := await self.mass.music.albums.get_visible_library_item_by_prov_id(
                prov_item.album.item_id, prov_item.album.provider
            ):
                result.append(db_item)
            elif not in_library_only and isinstance(prov_item.album, Album):
                result.append(prov_item.album)
        return apply_listing(
            result,
            ListingType.TRACK_ALBUMS,
            search=search,
            sort_field=sort_field,
            sort_direction=sort_direction,
            limit=limit,
            offset=offset,
            random_seed=random_seed,
        )

    async def similar_tracks(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        limit: int | None = 500,
        allow_lookup: bool = False,
        preferred_provider_instances: list[str] | None = None,
        search: str | None = None,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        offset: int = 0,
        random_seed: int | None = None,
    ) -> list[Track]:
        """
        Return the tracks similar to a track, searched, sorted and paged.

        The listing holds at most SIMILAR_ITEMS_LIMIT tracks, from the first provider to answer.
        Asked without a lookup or preferred providers, it is assembled once and served from
        the cache for a while.

        :param item_id: The item ID of the track.
        :param provider_instance_id_or_domain: The provider instance ID or domain.
        :param limit: Maximum number of similar tracks to return; 0 returns them all.
        :param allow_lookup: Allow lookup on other providers if not found.
        :param preferred_provider_instances: List of preferred provider instance IDs to use.
            When provided, these are tried first among the track's own music providers.
        :param search: Only list the tracks whose name, album name or artist name contains
            this text.
        :param sort_field: Sort field, the provider's ranking (ORIGINAL) when omitted.
        :param sort_direction: Sort direction, the field's default when omitted.
        :param offset: Number of similar tracks to skip.
        :param random_seed: Keep random ordering stable across pages with the same seed.
        :raises MusicAssistantError: When no provider can complete the request.
        :raises InvalidDataError: When the sort field is not offered for similar tracks.
        """
        sort_field, sort_direction = resolve_listing_sort(
            ListingType.SIMILAR_TRACKS, sort_field, sort_direction
        )
        if allow_lookup or preferred_provider_instances:
            # a lookup or a preference changes what is assembled, so that listing is not kept
            assembled = await self._assemble_similar_tracks(
                item_id,
                provider_instance_id_or_domain,
                allow_lookup=allow_lookup,
                preferred_provider_instances=preferred_provider_instances,
            )
            tracks = assembled.items
        else:
            tracks = await self._cached_item_listing(
                ListingType.SIMILAR_TRACKS,
                item_id,
                provider_instance_id_or_domain,
                lambda instance_id: self._assemble_similar_tracks(item_id, instance_id),
                item_type=Track,
            )
        # the cached listing is shared by all users, so it is narrowed on every read
        return apply_listing(
            visible_items(self.mass, tracks, get_current_user()),
            ListingType.SIMILAR_TRACKS,
            search=search,
            sort_field=sort_field,
            sort_direction=sort_direction,
            limit=limit,
            offset=offset,
            random_seed=random_seed,
        )

    def can_look_up_recordings(self) -> bool:
        """Return whether a track can be looked up by its recording id for the current user."""
        # the music sources the lookup asks: the ones MusicBrainz links a recording to, and
        # the ones that find a track by the ISRC of the recording
        return any(
            provider.domain in MUSICBRAINZ_LINK_DOMAINS
            or ProviderFeature.TRACK_BY_EXTERNAL_ID in provider.supported_features
            for provider in self.mass.music.providers
        )

    async def resolve_musicbrainz_recording(
        self,
        recording: MusicBrainzRecording,
        accept: Callable[[Track], bool] | None = None,
    ) -> Track | None:
        """
        Return the track MusicBrainz links a recording to on one of the user's music providers.

        Only the first provider the recording is linked to is asked.

        :param recording: The MusicBrainz recording, with its links and artist credits.
        :param accept: Tells whether the linked track is the one looked for; one that is the
            recording by title and credited artist is when omitted.
        :raises MusicAssistantError: The linked provider could not hand the track over, which
            says nothing about whether it has it.
        """
        linked = await self._linked_provider_mappings(recording.relations)
        if not linked:
            return None
        mapping = linked[0]
        try:
            track = await self.get_provider_item(
                mapping.item_id,
                mapping.provider_instance,
                allow_fallback=False,
                strict_provider_instance=True,
            )
        except MediaNotFoundError:
            self.logger.debug(
                "%s no longer has the track MusicBrainz links recording %s to",
                mapping.provider_instance,
                recording.id,
            )
            return None
        if not (accept(track) if accept else recording_matches_track(recording, track)):
            self.logger.debug(
                "Track %s on %s is not what recording %s was looked up for",
                track.name,
                mapping.provider_instance,
                recording.id,
            )
            return None
        return track

    async def remove_item_from_library(self, item_id: str | int, recursive: bool = True) -> None:
        """Delete record from the database."""
        db_id = int(item_id)  # ensure integer
        # remove the item before its relations so failed analysis cleanup leaves it intact
        await super().remove_item_from_library(db_id)
        # delete entry(s) from albumtracks table
        await self.mass.music.database.delete(DB_TABLE_ALBUM_TRACKS, {"track_id": db_id})
        # delete entry(s) from trackartists table
        await self.mass.music.database.delete(DB_TABLE_TRACK_ARTISTS, {"track_id": db_id})

    async def remove_album_link(self, item_id: str | int, album_id: str | int) -> None:
        """
        Remove a library track from a library album, keeping both items.

        :param item_id: The library item id of the track.
        :param album_id: The library item id of the album.
        """
        db_id = int(item_id)  # ensure integer
        db_album_id = int(album_id)  # ensure integer
        await self.mass.music.database.delete(
            DB_TABLE_ALBUM_TRACKS, {"track_id": db_id, "album_id": db_album_id}
        )
        with suppress(MediaNotFoundError):
            await invalidate_listings(
                self.mass, await self.mass.music.albums.get_library_item(db_album_id)
            )
        with suppress(MediaNotFoundError):
            await invalidate_listings(self.mass, await self.get_library_item(db_id))

    async def clear_album_track_number(self, item_id: str | int, album_id: str | int) -> None:
        """
        Clear the track number of a library track on a library album.

        :param item_id: The library item id of the track.
        :param album_id: The library item id of the album.
        """
        db_id = int(item_id)  # ensure integer
        db_album_id = int(album_id)  # ensure integer
        await self.mass.music.database.update(
            DB_TABLE_ALBUM_TRACKS, {"track_id": db_id, "album_id": db_album_id}, {"track_number": 0}
        )
        with suppress(MediaNotFoundError):
            await invalidate_listings(
                self.mass, await self.mass.music.albums.get_library_item(db_album_id)
            )
        with suppress(MediaNotFoundError):
            await invalidate_listings(self.mass, await self.get_library_item(db_id))

    async def set_identifiers(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        mbid: str | None = None,
        acoustid: str | None = None,
        isrcs: list[str] | None = None,
    ) -> None:
        """
        Persist MBID / AcoustID / ISRCs onto the library track row.

        :param item_id: Provider-native track ID.
        :param provider_instance_id_or_domain: Music provider instance ID or domain.
        :param mbid: MusicBrainz recording ID.
        :param acoustid: AcoustID UUID.
        :param isrcs: ISRC codes.
        """
        # MBID is filled only when empty; AcoustID/ISRCs are appended via
        # external_ids without clobbering tag-sourced values.
        if not mbid and not acoustid and not isrcs:
            return
        try:
            track = await self.get_library_item_by_prov_id(item_id, provider_instance_id_or_domain)
        except MusicAssistantError as err:
            self.logger.debug(
                "set_identifiers: failed to load library track %s/%s: %s",
                provider_instance_id_or_domain,
                item_id,
                err,
            )
            return
        if track is None:
            return

        changed = False
        if mbid and not track.mbid:
            track.mbid = mbid
            changed = True
        if acoustid and not any(
            ext_id[0] == ExternalID.ACOUSTID and ext_id[1] == acoustid
            for ext_id in track.external_ids
        ):
            track.add_external_id(ExternalID.ACOUSTID, acoustid)
            changed = True
        for isrc in isrcs or ():
            if isrc:
                track.add_external_id(ExternalID.ISRC, isrc)
                changed = True
        if not changed:
            return

        await self.merge_recording_duplicates(track)
        await self.update_item_in_library(int(track.item_id), track)

    async def merge_recording_duplicates(self, track: Track) -> set[str]:
        """
        Merge other library tracks of the same MusicBrainz recording into this track.

        :param track: The library track whose recording id to look for.
        :return: The library ids of the tracks that were merged into it.
        """
        recording_ids = self._recording_ids(track)
        if len(recording_ids) != 1:
            return set()
        merged: set[str] = set()
        for other in await self.get_library_items_by_external_id(
            recording_ids.pop(), ExternalID.MB_RECORDING, limit=None
        ):
            if (
                int(other.item_id) == int(track.item_id)
                or len(self._recording_ids(other)) != 1
                or not track_durations_agree(other, track)
                or track_versions_conflict(other, track)
                or not await self._confirm_library_candidate(other, track)
            ):
                continue
            self.logger.debug(
                "Merging track item id %s into item id %s: both are recording %s",
                other.item_id,
                track.item_id,
                track.mbid,
            )
            merged_item = await self.merge_library_items(track.item_id, other.item_id)
            track.provider_mappings.update(merged_item.provider_mappings)
            if merged_item.duration > 0:
                track.duration = merged_item.duration
            track.date_added = merged_item.date_added
            merged.add(other.item_id)
        return merged

    async def detach_retagged_file(self, sync_details: TrackSyncDetails, prov_track: Track) -> bool:
        """
        Detach a file of the user's own from the library track it shares with other files.

        A file is only detached when its recording id no longer matches the one of its library
        track and that of another file still does, so that the library sync adds it again as a
        track of its own. When no file has the recording id of the track anymore, the file joins
        the track that already has its new one, or else the track takes on that id.

        :param sync_details: The sync snapshot of the library track the file is mapped to.
        :param prov_track: The track as the provider now reports the file.
        :return: True if the file is not on the given track anymore, so the sync must add it.
        """
        # accounts on the same server see the same file, so the instance does not tell files apart
        own_files = {(x.provider_domain, x.item_id) for x in prov_track.provider_mappings}
        shared_mappings = [
            x for x in sync_details.provider_mappings if (x.provider_domain, x.item_id) in own_files
        ]
        # sorted, so that the same file is picked every time when more than one can be used
        kept_mappings = sorted(
            (x for x in sync_details.provider_mappings if x not in shared_mappings),
            key=lambda x: (x.provider_instance, x.item_id),
        )
        # a streaming match is no file of its own: a lone file stays with it
        kept_files = [x for x in kept_mappings if self._serves_own_files(x.provider_instance)]
        prov_recordings = self._recording_ids(prov_track)
        if (
            not shared_mappings
            or not prov_recordings
            or not sync_details.recording_ids
            or prov_recordings & sync_details.recording_ids
        ):
            return False
        if not all(
            self._serves_own_files(x.provider_instance) for x in shared_mappings
        ) or await self._has_file_with_same_item_id(sync_details, prov_track, shared_mappings):
            return False
        # read what is kept before anything is removed: if a file can not be read, this one stays
        # on its track and the next sync tries again
        files = await self._read_sources(kept_files)
        kept_tracks = [x for x in files.values() if x]
        matching_track = next(
            (x for x in kept_tracks if self._recording_ids(x) & sync_details.recording_ids), None
        )
        holder_id: int | None = None
        if matching_track is None:
            # no other file has the track's recording id anymore
            db_id = int(sync_details.item_id)
            holder_id = await self._get_recording_holder(db_id, prov_track)
            if holder_id is None:
                # the track takes on the id of this file, so that copies with the same new id
                # stay together and others are split off
                await self._replace_recording_ids(db_id, prov_track.external_ids)
                return False
        # only now, as a track that just takes on the new id does not need its streaming matches
        sources = files | await self._read_sources(
            x
            for x in kept_mappings
            if x not in kept_files and (x.provider_domain, x.item_id) not in files
        )
        # the files that also have the new recording id
        copies = {
            source: x
            for source, x in files.items()
            if x and self._recording_ids(x) & prov_recordings
        }
        # the sources that are in the library of an account, and still exist
        saved_sources = {
            (x.provider_domain, x.item_id) for x in kept_mappings if x.in_library
        } & sources.keys()
        if holder_id is not None and saved_sources <= copies.keys():
            await self._join_recording_holder(
                int(sync_details.item_id),
                holder_id,
                files=[prov_track, *copies.values()],
                left_behind=[
                    x for x in kept_mappings if (x.provider_domain, x.item_id) not in copies
                ],
            )
            return True
        for mapping in shared_mappings:
            self.logger.debug(
                "Detaching %s/%s from track %s: its recording id changed",
                mapping.provider_instance,
                mapping.item_id,
                sync_details.item_id,
            )
            await self.remove_provider_mapping(
                sync_details.item_id, mapping.provider_instance, mapping.item_id
            )
        # what the detached file added can not be told apart from the rest, so rebuild the track
        # from a source that still has its recording, with all the sources it has left
        await self._rebuild_track(
            int(sync_details.item_id),
            matching_track
            or min(
                (x for source, x in sources.items() if x and source not in copies),
                key=lambda x: bool(self._recording_ids(x) - sync_details.recording_ids),
                default=None,
            ),
            kept_tracks,
            kept_albums={
                (domain, x.album.item_id) for (domain, _), x in sources.items() if x and x.album
            },
            unread_domains={domain for (domain, _), x in sources.items() if x is None},
        )
        if matching_track is None:
            # a file that is left was retagged too, so keep the old id until that file is synced
            await self._replace_recording_ids(
                int(sync_details.item_id),
                {(ExternalID.MB_RECORDING, x) for x in sync_details.recording_ids},
            )
        return True

    async def correct_recording_ids(self, prov_tracks: Iterable[Track]) -> None:
        """
        Correct library tracks that hold their release track id as recording id.

        The external ids of the provider track are stored in its place. Any other external id
        of the library track is kept.

        :param prov_tracks: Tracks as a provider lists them. One without a MusicBrainz release
            track id, or not in the library, is ignored.
        """
        # the sync leaves an unchanged track alone and an update only adds external ids,
        # so neither takes a wrong recording id away
        release_tracks = [
            (prov_track, release_track_id)
            for prov_track in prov_tracks
            if (release_track_id := prov_track.get_external_id(ExternalID.MB_TRACK))
        ]
        stored = await self.get_library_items_by_external_id_batch(
            ExternalID.MB_RECORDING, (release_track_id for _, release_track_id in release_tracks)
        )
        for prov_track, release_track_id in release_tracks:
            if (library_track := stored.get(release_track_id)) is None or not any(
                mapping.provider_instance == prov_track.provider
                and mapping.item_id == prov_track.item_id
                for mapping in library_track.provider_mappings
            ):
                continue
            try:
                # read again, to keep any id added since the lookup
                library_track = await self.get_library_item(library_track.item_id)
            except MediaNotFoundError:
                continue  # removed in the meantime
            await self.set_external_ids(
                library_track.item_id,
                (library_track.external_ids - {(ExternalID.MB_RECORDING, release_track_id)})
                | prov_track.external_ids,
            )

    async def get_preview_url(self, provider_instance_id_or_domain: str, item_id: str) -> str:
        """Return url to short preview sample."""
        track = await self.get_provider_item(item_id, provider_instance_id_or_domain)
        # prefer provider-provided preview
        if preview := track.metadata.preview:
            return preview
        # fallback to a preview/sample hosted by our own webserver
        return self.mass.webserver.create_preview_url(provider_instance_id_or_domain, item_id)

    async def get_library_track_albums(
        self,
        item_id: str | int,
        *,
        in_library_only: bool = True,
    ) -> list[Album]:
        """
        Return all library albums for a track.

        :param item_id: Library id of the track.
        :param in_library_only: Only return albums that are in the library, not every album
            the track is stored on.
        """
        db_id = int(item_id)  # ensure integer
        subquery = (
            f"SELECT album_id FROM {DB_TABLE_ALBUM_TRACKS} "
            f"WHERE {DB_TABLE_ALBUM_TRACKS}.track_id = :track_id"
        )
        query = f"{DB_TABLE_ALBUMS}.item_id in ({subquery})"
        return await self.mass.music.albums.get_library_items_by_query(
            limit=0,
            extra_query_parts=[query],
            extra_query_params={"track_id": db_id},
            provider_filter=self._ensure_provider_filter(None),
            in_library_only=in_library_only,
        )

    async def get_library_match(self, item: Track) -> Track | None:
        """
        Return an existing library track matching the provider track.

        :param item: Provider track to resolve.
        """
        if library_item_id := await self._get_library_item_by_match(item):
            return await self.get_library_item(library_item_id)
        return None

    async def find_provider_match(
        self,
        base_track: Track,
        provider: MusicProvider,
        minimum_confidence: TrackMatchConfidence = TrackMatchConfidence.LIKELY,
        base_album: Album | ItemMapping | None = None,
        mapping_source: Track | None = None,
        allowed_provider_instances: set[str] | None = None,
        trust_base_mapping: bool = True,
        known_dead_mappings: frozenset[tuple[str, str]] | None = None,
    ) -> TrackProviderMatchResult:
        """
        Find the best track match on a music provider.

        :param base_track: Reference track to match.
        :param provider: Target provider.
        :param minimum_confidence: Lowest confidence that may be returned.
        :param base_album: Optional full reference album for release evidence.
        :param mapping_source: Optional track whose mappings may be reused as candidates.
        :param allowed_provider_instances: Provider instances allowed for album evidence.
        :param trust_base_mapping: Treat a direct base-track mapping as exact identity.
        :param known_dead_mappings: Exact ``(instance_id, item_id)`` pairs already
            confirmed unresolvable.
        """
        resolved_base_album = base_album
        mapped_match: TrackProviderMatch | None = None
        mapping_source = mapping_source or base_track
        if mapping := self._get_provider_mapping(mapping_source, provider):
            if mapping_source is base_track and trust_base_mapping:
                return TrackProviderMatchResult(
                    match=TrackProviderMatch(
                        track=base_track,
                        mapping=mapping,
                        confidence=TrackMatchConfidence.EXACT,
                    )
                )
            if known_dead_mappings and (provider.instance_id, mapping.item_id) in (
                known_dead_mappings
            ):
                # Skip a candidate the caller already proved dead.
                mapped_candidate = None
            else:
                try:
                    mapped_candidate = await self.get_provider_item(
                        mapping.item_id,
                        provider.instance_id,
                        # Revalidate untrusted mappings against the provider, not cache.
                        force_refresh=not trust_base_mapping,
                        allow_fallback=False,
                        strict_provider_instance=True,
                    )
                except MediaNotFoundError, InvalidDataError, InvalidProviderID:
                    # Ignore stale mappings and fall back to search.
                    mapped_candidate = None
            if mapped_candidate:
                confidence, resolved_base_album, candidate_album = await self._get_match_confidence(
                    base_track,
                    mapped_candidate,
                    resolved_base_album,
                    allow_item_id_match=trust_base_mapping,
                    allowed_provider_instances=allowed_provider_instances,
                )
                if confidence >= minimum_confidence and (
                    candidate_mapping := self._get_provider_mapping(
                        mapped_candidate,
                        provider,
                    )
                ):
                    mapped_match = TrackProviderMatch(
                        track=mapped_candidate,
                        mapping=candidate_mapping,
                        confidence=confidence,
                        album=candidate_album,
                    )
        if ProviderFeature.SEARCH not in provider.supported_features:
            return TrackProviderMatchResult(match=mapped_match)
        if MediaType.TRACK not in provider.supported_media_types:
            return TrackProviderMatchResult(match=mapped_match)
        if not base_track.artists:
            return TrackProviderMatchResult(match=mapped_match)

        candidates = await self._search_provider_track_matches(
            base_track,
            provider,
            minimum_confidence,
            resolved_base_album,
            allowed_provider_instances,
            trust_base_mapping,
            mapped_match,
            known_dead_mappings,
        )

        if not candidates:
            return TrackProviderMatchResult()
        best_confidence = max(match.confidence for _, match in candidates)
        best_matches = [
            (rank, match) for rank, match in candidates if match.confidence == best_confidence
        ]
        if not self._matches_are_compatible([match for _, match in best_matches], best_confidence):
            # Treat tied top-tier candidates as ambiguous, not arbitrary.
            return TrackProviderMatchResult(ambiguous=True, ambiguous_confidence=best_confidence)
        _, best_match = max(
            best_matches,
            key=lambda ranked_match: (
                ranked_match[1].mapping.quality,
                -ranked_match[0],
            ),
        )
        return TrackProviderMatchResult(match=best_match)

    async def enrich_provider_mappings(
        self,
        track: Track,
        minimum_confidence: TrackMatchConfidence = TrackMatchConfidence.LIKELY,
        provider_instance_ids: set[str] | None = None,
        trust_track_mappings: bool = True,
        provider_failures: ProviderMatchFailures | None = None,
        evidence_provider_instances: set[str] | None = None,
        known_dead_mappings: frozenset[tuple[str, str]] | None = None,
        search_non_streaming_without_mapping: bool = False,
        skip_streaming_after_local_match: bool = False,
    ) -> TrackProviderEnrichment:
        """
        Resolve missing provider mappings without updating the library.

        :param track: Provider track to enrich.
        :param minimum_confidence: Lowest confidence that may be accepted.
        :param provider_instance_ids: Provider instances to search for a match.
        :param trust_track_mappings: Treat mappings attached to the source track as exact.
        :param provider_failures: Per-provider failure state shared with the other items
            of this matching run.
        :param evidence_provider_instances: Provider instances allowed for album-evidence
            hydration. Defaults to ``provider_instance_ids``.
        :param known_dead_mappings: Exact ``(instance_id, item_id)`` pairs already
            confirmed unresolvable.
        :param search_non_streaming_without_mapping: Search non-streaming targets even
            without an existing mapping. Only use with an explicit target set.
        :param skip_streaming_after_local_match: Leave streaming providers out when the
            track already has, or gets, a match on a non-streaming provider.
        """
        library_track = await self.get_library_match(track)
        enriched_track = deepcopy(track)
        if provider_instance_ids is not None:
            enriched_track.provider_mappings = {
                mapping
                for mapping in enriched_track.provider_mappings
                if mapping.provider_instance in provider_instance_ids and mapping.available
            }
        existing_domains = (
            {
                mapping.provider_domain
                for mapping in enriched_track.provider_mappings
                if mapping.available
            }
            if trust_track_mappings
            else set()
        )
        if evidence_provider_instances is None:
            evidence_provider_instances = provider_instance_ids
        matches: list[TrackProviderMatch] = []
        failures = provider_failures if provider_failures is not None else ProviderMatchFailures()
        providers, failed_providers = self._resolve_allowed_providers(
            provider_instance_ids, failures
        )
        (
            provider_matches,
            ambiguous_providers,
            ambiguous_confidence,
            rate_limited_providers,
        ) = await self._query_provider_matches(
            track,
            providers,
            minimum_confidence=minimum_confidence,
            mapping_source=library_track or track,
            evidence_provider_instances=evidence_provider_instances,
            trust_track_mappings=trust_track_mappings,
            existing_domains=existing_domains,
            provider_failures=failures,
            failed_providers=failed_providers,
            known_dead_mappings=known_dead_mappings,
            search_non_streaming_without_mapping=search_non_streaming_without_mapping,
            skip_streaming_after_local_match=skip_streaming_after_local_match,
        )
        (
            provider_matches,
            domain_ambiguous_providers,
            domain_ambiguous_confidence,
        ) = self._select_best_match_per_domain(provider_matches)
        ambiguous_providers.extend(domain_ambiguous_providers)
        if domain_ambiguous_confidence is not None and (
            ambiguous_confidence is None or domain_ambiguous_confidence > ambiguous_confidence
        ):
            # A same-domain tie blocks weaker matches from other providers too.
            ambiguous_confidence = domain_ambiguous_confidence
        accepted, tier_ambiguous_providers = self._resolve_confident_matches(
            provider_matches, unresolved_confidence=ambiguous_confidence
        )
        ambiguous_providers.extend(tier_ambiguous_providers)
        for provider, match in accepted:
            enriched_track.provider_mappings = {
                mapping
                for mapping in enriched_track.provider_mappings
                if mapping.provider_domain != provider.domain
                or (trust_track_mappings and mapping.available)
            }
            enriched_track.provider_mappings.add(match.mapping)
            matches.append(match)
        return TrackProviderEnrichment(
            track=enriched_track,
            matches=tuple(matches),
            ambiguous_providers=tuple(ambiguous_providers),
            failed_providers=tuple(failed_providers),
            used_library_item=library_track is not None,
            rate_limited_providers=tuple(rate_limited_providers),
        )

    async def match_provider(
        self,
        base_track: Track,
        provider: MusicProvider,
        strict: bool = True,
        ref_albums: list[Album] | None = None,
        *,
        match_remasters: bool = False,
        first_match_only: bool = False,
    ) -> list[ProviderMapping]:
        """
        Try to find match on (streaming) provider for the provided track.

        This is used to link objects of different providers/qualities together. A provider
        that supports ISRC lookups is asked for the track by ISRC before it is searched.

        :param match_remasters: Ignore the option that keeps remastered versions apart. Do not
            link such a match to the track.
        :param first_match_only: Stop at the first playable match instead of collecting every copy.
        """
        if ref_albums is None:
            ref_albums = await self.albums(base_track.item_id, base_track.provider, limit=None)
        self.logger.debug("Trying to match track %s on provider %s", base_track.name, provider.name)
        matches: list[ProviderMapping] = []
        if ProviderFeature.TRACK_BY_EXTERNAL_ID in provider.supported_features:
            matches = await self._match_provider_by_isrc(
                base_track, provider, strict, ref_albums, match_remasters
            )
        search_strings = [f"{artist.name} - {base_track.name}" for artist in base_track.artists]
        if base_track.version and base_track.artists:
            # a release named after its version can be missing from a search without it
            search_strings.append(
                f"{base_track.artists[0].name} - {base_track.name} {base_track.version}"
            )
        for search_str in search_strings:
            if matches:
                break
            search_result = await self.search(search_str, provider.domain, limit=MATCH_SEARCH_LIMIT)
            for search_result_item in search_result:
                if not search_result_item.available:
                    continue
                # do a basic compare first
                if not compare_media_item(base_track, search_result_item, strict=False):
                    continue
                prov_track = search_result_item
                # a search result that holds all the compare needs saves a provider request
                if not self._search_result_is_complete(base_track, search_result_item):
                    # we must fetch the full version, search results can be simplified objects
                    prov_track = await self.get_provider_item(
                        search_result_item.item_id,
                        search_result_item.provider,
                        fallback=search_result_item,
                    )
                if compare_track(
                    base_track,
                    prov_track,
                    strict=strict,
                    track_albums=ref_albums,
                    match_remasters=match_remasters,
                ):
                    matches.extend(prov_track.provider_mappings)
                    # a fetched copy can turn out unplayable: only a playable one ends the search
                    if first_match_only and prov_track.available:
                        break

        if not matches:
            self.logger.debug(
                "Could not find match for Track %s on provider %s",
                base_track.name,
                provider.name,
            )
        return matches

    async def match_providers(self, db_track: Track) -> None:
        """
        Try to find matching track on all providers for the provided (database) track_id.

        This is used to link objects of different providers/qualities together.
        """
        if db_track.provider != "library":
            return  # Matching only supported for database items

        track_albums = await self.albums(db_track.item_id, db_track.provider, limit=None)
        # try to find match on all providers
        cur_provider_domains = {
            x.provider_domain for x in db_track.provider_mappings if x.available
        }
        for provider in self.mass.music.providers:
            if provider.domain in cur_provider_domains:
                continue
            if ProviderFeature.SEARCH not in provider.supported_features:
                continue
            if MediaType.TRACK not in provider.supported_media_types:
                continue
            if not provider.is_streaming_provider:
                # matching on unique providers is pointless as they push (all) their content to MA
                continue
            if match := await self.match_provider(
                db_track, provider, strict=True, ref_albums=track_albums
            ):
                # 100% match, we update the db with the additional provider mapping(s)
                await self.add_provider_mappings(db_track.item_id, match)
                cur_provider_domains.add(provider.domain)

    async def _match_provider_by_isrc(
        self,
        base_track: Track,
        provider: MusicProvider,
        strict: bool,
        ref_albums: list[Album],
        match_remasters: bool,
    ) -> list[ProviderMapping]:
        """Return the mappings of the provider track one of the base track's ISRCs resolves to."""
        # the order only makes the choice of looked-up ISRCs deterministic
        isrcs = sorted(
            {
                normalize_external_id(ExternalID.ISRC, value)
                for external_id_type, value in base_track.external_ids
                if external_id_type == ExternalID.ISRC and is_valid_isrc(value)
            }
        )
        for isrc in isrcs[:MAX_EXTERNAL_ID_MATCH_LOOKUPS]:
            try:
                prov_track = await provider.get_track_by_external_id(isrc, ExternalID.ISRC)
            except EXTERNAL_ID_LOOKUP_ERRORS as err:
                self.logger.debug(
                    "ISRC %s lookup on provider %s failed: %s", isrc, provider.name, err
                )
                continue
            if prov_track is None or not prov_track.available:
                continue
            # the hit carries the queried ISRC by construction, which the track comparison
            # accepts on its own, so the basic comparison a search result gets is made
            # without it: a wrongly tagged ISRC must not map an unrelated song
            candidate = replace(
                prov_track,
                external_ids={
                    (kind, value)
                    for kind, value in prov_track.external_ids
                    if not (
                        kind == ExternalID.ISRC
                        and normalize_external_id(ExternalID.ISRC, value) == isrc
                    )
                },
            )
            if not compare_media_item(base_track, candidate, strict=False):
                continue
            if compare_track(
                base_track,
                prov_track,
                strict=strict,
                track_albums=ref_albums,
                match_remasters=match_remasters,
            ):
                return list(prov_track.provider_mappings)
        return []

    @staticmethod
    def _search_result_is_complete(base_track: Track, search_result: Track) -> bool:
        """Return whether a search result holds what the strict track compare decides on."""
        if any(kind == ExternalID.ISRC for kind, _ in base_track.external_ids) and not any(
            kind == ExternalID.ISRC for kind, _ in search_result.external_ids
        ):
            return False
        # an album known only by name is compared less thoroughly than a full one
        return bool(
            isinstance(search_result.album, Album)
            and search_result.duration
            and search_result.track_number
            and search_result.metadata.explicit is not None
        )

    async def _search_provider_track_matches(
        self,
        base_track: Track,
        provider: MusicProvider,
        minimum_confidence: TrackMatchConfidence,
        base_album: Album | ItemMapping | None,
        allowed_provider_instances: set[str] | None,
        allow_item_id_match: bool,
        mapped_match: TrackProviderMatch | None,
        known_dead_mappings: frozenset[tuple[str, str]] | None = None,
    ) -> list[tuple[int, TrackProviderMatch]]:
        """
        Return ranked provider candidates from the track's search queries.

        :param known_dead_mappings: Exact ``(instance_id, item_id)`` pairs already
            confirmed unresolvable.
        """
        search_queries = list(
            dict.fromkeys(f"{artist.name} - {base_track.name}" for artist in base_track.artists)
        )
        version_query = None
        if base_track.version and base_track.artists:
            # a release named after its version can be missing from a search without it
            version_query = f"{base_track.artists[0].name} - {base_track.name} {base_track.version}"
            search_queries.append(version_query)
        candidates: list[tuple[int, TrackProviderMatch]] = (
            [(0, mapped_match)] if mapped_match else []
        )
        seen_candidates: set[tuple[str, str]] = set()
        for search_query in search_queries:
            if search_query == version_query and candidates:
                break
            try:
                search_results = await self.mass.music.search_provider(
                    search_query,
                    provider.instance_id,
                    [MediaType.TRACK],
                    limit=5,
                    allowed_provider_instances=allowed_provider_instances,
                )
            except ResourceTemporarilyUnavailable as err:
                # a rate limit is raised even with a candidate in hand, so the caller
                # pauses the provider instead of asking it again for the next item
                if candidates and not is_rate_limit_error(err):
                    break
                raise
            for search_result in search_results.tracks:
                if not isinstance(search_result, Track):
                    continue
                candidate_key = (search_result.provider, search_result.item_id)
                if candidate_key in seen_candidates or not search_result.available:
                    continue
                seen_candidates.add(candidate_key)
                if known_dead_mappings and candidate_key in known_dead_mappings:
                    # Ignore stale cached hits the caller already proved dead.
                    continue
                if not compare_track_title(base_track.name, search_result.name):
                    continue
                try:
                    candidate = await self.get_provider_item(
                        search_result.item_id,
                        provider.instance_id,
                        allow_fallback=False,
                        strict_provider_instance=True,
                    )
                except MediaNotFoundError, InvalidDataError, InvalidProviderID:
                    # Skip unusable results but keep the rest of this search.
                    continue
                except (
                    ResourceTemporarilyUnavailable,
                    ProviderUnavailableError,
                    ClientError,
                    OSError,
                    TimeoutError,
                ):
                    # Propagate mid-loop hydration failures so the provider is reported
                    # as incomplete rather than silently accepted.
                    raise
                confidence, base_album, candidate_album = await self._get_match_confidence(
                    base_track,
                    candidate,
                    base_album,
                    allow_item_id_match=allow_item_id_match,
                    allowed_provider_instances=allowed_provider_instances,
                )
                if confidence < minimum_confidence:
                    continue
                if not (mapping := self._get_provider_mapping(candidate, provider)):
                    continue
                candidate_match = TrackProviderMatch(
                    track=candidate,
                    mapping=mapping,
                    confidence=confidence,
                    album=candidate_album,
                )
                candidates.append((len(candidates), candidate_match))
        return candidates

    async def _get_match_confidence(
        self,
        base_track: Track,
        candidate: Track,
        base_album: Album | ItemMapping | None,
        *,
        allow_item_id_match: bool = True,
        allowed_provider_instances: set[str] | None = None,
    ) -> tuple[TrackMatchConfidence, Album | ItemMapping | None, Album | ItemMapping | None]:
        """Return confidence and any hydrated album evidence used to score it."""
        confidence = compare_track_evidence(
            base_track,
            candidate,
            base_album=base_album,
            allow_item_id_match=allow_item_id_match,
        )
        if confidence == TrackMatchConfidence.EXACT:
            return confidence, base_album, None
        if base_album is None:
            base_album = await self._get_full_track_album(
                base_track, allowed_provider_instances=allowed_provider_instances
            )
        candidate_album = await self._get_full_track_album(
            candidate, allowed_provider_instances=allowed_provider_instances
        )
        return (
            compare_track_evidence(
                base_track,
                candidate,
                base_album=base_album,
                compare_album_item=candidate_album,
                allow_item_id_match=allow_item_id_match,
            ),
            base_album,
            candidate_album,
        )

    @staticmethod
    def _get_provider_mapping(track: Track, provider: MusicProvider) -> ProviderMapping | None:
        """Return an available mapping suitable for the provider instance."""
        domain_mapping: ProviderMapping | None = None
        # Sort deterministically before picking the best mapping.
        sorted_mappings = sorted(
            track.provider_mappings,
            key=lambda item: (
                -item.quality,
                item.provider_domain,
                item.provider_instance,
                item.item_id,
            ),
        )
        for mapping in sorted_mappings:
            if not mapping.available:
                continue
            if mapping.provider_instance == provider.instance_id:
                return mapping
            # Treat unset uniqueness like the provider default.
            effective_is_unique = mapping.is_unique or not provider.is_streaming_provider
            if (
                mapping.provider_domain == provider.domain
                and not effective_is_unique
                and domain_mapping is None
            ):
                domain_mapping = mapping
        if domain_mapping is None:
            return None
        return replace(domain_mapping, provider_instance=provider.instance_id)

    def _domain_is_streaming(self, domain: str, allowed_provider_instances: set[str]) -> bool:
        """
        Return whether a domain's item ids are portable across its instances.

        :param domain: The provider domain to check.
        :param allowed_provider_instances: Instance ids to search for a representative.
        """
        for allowed_id in allowed_provider_instances:
            if (
                allowed_provider := self.mass.get_provider(
                    allowed_id, return_unavailable=True, provider_type=MusicProvider
                )
            ) and allowed_provider.domain == domain:
                return allowed_provider.is_streaming_provider
        return False

    async def _get_full_track_album(
        self, track: Track, allowed_provider_instances: set[str] | None = None
    ) -> Album | ItemMapping | None:
        """
        Return full album details when they are available.

        :param track: Track whose album should be hydrated.
        :param allowed_provider_instances: Provider instances allowed for album
            hydration. Out-of-scope albums stay as mappings.
        """
        if not track.album or isinstance(track.album, Album):
            return track.album
        provider_instance_id_or_domain = track.album.provider
        candidate_instances = [provider_instance_id_or_domain]
        if allowed_provider_instances is not None and provider_instance_id_or_domain != "library":
            provider = self.mass.get_provider(
                provider_instance_id_or_domain, return_unavailable=True
            )
            if (
                provider is not None
                and provider.instance_id == provider_instance_id_or_domain
                and provider.instance_id in allowed_provider_instances
            ):
                candidate_instances = [provider.instance_id]
            else:
                # For a domain-only or foreign instance, try allowed siblings only on
                # portable domains.
                domain = provider.domain if provider is not None else provider_instance_id_or_domain
                candidate_instances = (
                    [
                        allowed_provider.instance_id
                        for allowed_id in sorted(allowed_provider_instances)
                        if (
                            allowed_provider := self.mass.get_provider(
                                allowed_id, return_unavailable=True
                            )
                        )
                        and allowed_provider.domain == domain
                    ]
                    if self._domain_is_streaming(domain, allowed_provider_instances)
                    else []
                )
                if not candidate_instances:
                    # No allowed instance can verify this album.
                    return track.album
        for candidate_instance in candidate_instances:
            try:
                if library_item := await self.mass.music.albums.get_library_item_by_prov_id(
                    track.album.item_id, candidate_instance
                ):
                    # Prefer the library copy over a fresh provider fetch.
                    return library_item
                return await self.mass.music.albums.get_provider_item(
                    track.album.item_id,
                    candidate_instance,
                    allow_fallback=False,
                    strict_provider_instance=True,
                )
            except (
                InvalidDataError,
                InvalidProviderID,
                MediaNotFoundError,
                ProviderUnavailableError,
                ResourceTemporarilyUnavailable,
                # a rate limit the retry helper gave up on, album evidence is optional
                RetriesExhausted,
                ClientError,
                OSError,
                TimeoutError,
            ) as err:
                # Keep trying sibling instances of the same domain for album evidence.
                self.logger.debug(
                    "Could not load album details for track %s on %s: %s",
                    track.name,
                    candidate_instance,
                    err,
                )
        return track.album

    @staticmethod
    def _matches_are_compatible(
        matches: list[TrackProviderMatch], tier: TrackMatchConfidence
    ) -> bool:
        """
        Return whether tied matches can coexist at this confidence tier.

        EXACT requires exact release agreement; lower tiers require LIKELY
        compatibility. Reuses any hydrated album evidence stored on the matches.
        """
        required = (
            TrackMatchConfidence.EXACT
            if tier is TrackMatchConfidence.EXACT
            else TrackMatchConfidence.LIKELY
        )
        return all(
            compare_track_evidence(
                base_match.track,
                compare_match.track,
                base_album=base_match.album,
                compare_album_item=compare_match.album,
            )
            >= required
            for index, base_match in enumerate(matches)
            for compare_match in matches[index + 1 :]
        )

    def _select_best_match_per_domain(
        self, provider_matches: list[tuple[MusicProvider, TrackProviderMatch]]
    ) -> tuple[
        list[tuple[MusicProvider, TrackProviderMatch]], list[str], TrackMatchConfidence | None
    ]:
        """
        Reduce matches from multiple instances of the same provider domain to one.

        Compatible top-tier ties are resolved by mapping quality; incompatible ones are
        reported as ambiguous instead of picked arbitrarily.
        """
        best: list[tuple[MusicProvider, TrackProviderMatch]] = []
        ambiguous_providers: list[str] = []
        ambiguous_confidence: TrackMatchConfidence | None = None
        for _, domain_iter in groupby(
            sorted(provider_matches, key=lambda pm: pm[0].domain), key=lambda pm: pm[0].domain
        ):
            domain_matches = list(domain_iter)
            best_confidence = max(match.confidence for _, match in domain_matches)
            top_tier = [pm for pm in domain_matches if pm[1].confidence == best_confidence]
            if len(top_tier) > 1 and not self._matches_are_compatible(
                [match for _, match in top_tier], best_confidence
            ):
                ambiguous_providers.extend(provider.name for provider, _ in top_tier)
                if ambiguous_confidence is None or best_confidence > ambiguous_confidence:
                    ambiguous_confidence = best_confidence
                continue
            best.append(max(top_tier, key=lambda pm: pm[1].mapping.quality))
        return best, ambiguous_providers, ambiguous_confidence

    def _resolve_confident_matches(
        self,
        provider_matches: list[tuple[MusicProvider, TrackProviderMatch]],
        unresolved_confidence: TrackMatchConfidence | None = None,
    ) -> tuple[list[tuple[MusicProvider, TrackProviderMatch]], list[str]]:
        """
        Accept provider matches confidence tier by confidence tier.

        Stop at the first ambiguous tier or tier blocked by unresolved stronger
        evidence.

        :param unresolved_confidence: Highest tier already left unresolved elsewhere.
        """
        accepted: list[tuple[MusicProvider, TrackProviderMatch]] = []
        ambiguous_providers: list[str] = []
        for tier_confidence, tier_iter in groupby(
            sorted(provider_matches, key=lambda pm: pm[1].confidence, reverse=True),
            key=lambda pm: pm[1].confidence,
        ):
            tier = list(tier_iter)
            tier_matches = [match for _, match in tier]
            if (
                (unresolved_confidence is not None and tier_confidence <= unresolved_confidence)
                or not self._matches_are_compatible(tier_matches, tier_confidence)
                or (
                    accepted
                    and not self._matches_are_compatible(
                        [*(match for _, match in accepted), *tier_matches], tier_confidence
                    )
                )
            ):
                ambiguous_providers.extend(provider.name for provider, _ in tier)
                break
            accepted.extend(tier)
        return accepted, ambiguous_providers

    async def _query_provider_matches(  # noqa: PLR0913
        self,
        track: Track,
        providers: list[MusicProvider],
        minimum_confidence: TrackMatchConfidence,
        mapping_source: Track,
        evidence_provider_instances: set[str] | None,
        trust_track_mappings: bool,
        existing_domains: set[str],
        provider_failures: ProviderMatchFailures,
        failed_providers: list[str],
        known_dead_mappings: frozenset[tuple[str, str]] | None = None,
        search_non_streaming_without_mapping: bool = False,
        skip_streaming_after_local_match: bool = False,
    ) -> tuple[
        list[tuple[MusicProvider, TrackProviderMatch]],
        list[str],
        TrackMatchConfidence | None,
        list[str],
    ]:
        """
        Query every allowed provider for a match, deferring accept/reject decisions.

        Returns matches plus ambiguous providers, the highest ambiguous tier and the
        providers that are rate limiting us.
        """
        base_album: Album | ItemMapping | None = None
        base_album_loaded = False
        provider_matches: list[tuple[MusicProvider, TrackProviderMatch]] = []
        ambiguous_providers: list[str] = []
        ambiguous_confidence: TrackMatchConfidence | None = None
        rate_limited_providers: list[str] = []
        has_local_copy = False
        if skip_streaming_after_local_match:
            # non-streaming providers first, so their matches are known before streaming ones
            providers = sorted(providers, key=lambda provider: provider.is_streaming_provider)
            has_local_copy = any(
                not provider.is_streaming_provider and provider.domain in existing_domains
                for provider in providers
            )
        for provider in providers:
            if provider_failures.blocked(provider.instance_id):
                continue
            if provider.domain in existing_domains:
                continue
            if (
                skip_streaming_after_local_match
                and provider.is_streaming_provider
                and (
                    has_local_copy
                    or any(not prov.is_streaming_provider for prov, _ in provider_matches)
                )
            ):
                break
            if (
                not provider.is_streaming_provider
                and not search_non_streaming_without_mapping
                and not self._get_provider_mapping(mapping_source, provider)
            ):
                continue
            if provider_failures.rate_limited(provider.instance_id):
                # the provider asked to be left alone, so this item is reported as
                # skipped instead of costing a request the provider would refuse
                rate_limited_providers.append(provider.name)
                continue
            if not base_album_loaded:
                base_album = await self._get_full_track_album(
                    track, allowed_provider_instances=evidence_provider_instances
                )
                base_album_loaded = True
            try:
                result = await self.find_provider_match(
                    track,
                    provider,
                    minimum_confidence=minimum_confidence,
                    base_album=base_album,
                    mapping_source=mapping_source,
                    allowed_provider_instances=evidence_provider_instances,
                    trust_base_mapping=trust_track_mappings,
                    known_dead_mappings=known_dead_mappings,
                )
            except PROVIDER_MATCH_ERRORS as err:
                provider_failures.record_failure(provider.instance_id, err)
                if is_rate_limit_error(err):
                    self.logger.info(
                        "Rate limited matching %s on provider %s: %s",
                        track.name,
                        provider.name,
                        err,
                    )
                    rate_limited_providers.append(provider.name)
                    continue
                self.logger.warning(
                    "Failed to match %s on provider %s: %s",
                    track.name,
                    provider.name,
                    err,
                )
                failed_providers.append(provider.name)
                continue
            except (InvalidDataError, MediaNotFoundError) as err:
                self.logger.warning(
                    "Failed to match %s on provider %s: %s",
                    track.name,
                    provider.name,
                    err,
                )
                failed_providers.append(provider.name)
                continue
            provider_failures.record_success(provider.instance_id)
            if result.match:
                provider_matches.append((provider, result.match))
            elif result.ambiguous:
                ambiguous_providers.append(provider.name)
                if result.ambiguous_confidence is not None and (
                    ambiguous_confidence is None
                    or result.ambiguous_confidence > ambiguous_confidence
                ):
                    ambiguous_confidence = result.ambiguous_confidence
        return provider_matches, ambiguous_providers, ambiguous_confidence, rate_limited_providers

    def _resolve_allowed_providers(
        self,
        provider_instance_ids: set[str] | None,
        provider_failures: ProviderMatchFailures,
    ) -> tuple[list[MusicProvider], list[str]]:
        """
        Return the providers to query and any allowed instance that cannot be queried.

        :param provider_instance_ids: Allowed provider instances, or ``None`` for all.
        :param provider_failures: Failure state of this matching run, updated in place
            with any new failure found here.
        """
        if provider_instance_ids is None:
            return list(self.mass.music.providers), []
        providers: list[MusicProvider] = []
        failed_providers: list[str] = []
        for provider_instance_id in sorted(provider_instance_ids):
            candidate = self.mass.get_provider(provider_instance_id, return_unavailable=True)
            if provider_failures.blocked(provider_instance_id):
                # Keep reporting a known-failed instance for each skipped entry.
                failed_providers.append(
                    candidate.name if candidate is not None else provider_instance_id
                )
                continue
            if not (
                isinstance(candidate, MusicProvider)
                and candidate.instance_id == provider_instance_id
            ):
                # Treat fully missing instances as failed instead of silently dropping them.
                provider_failures.mark_unusable(provider_instance_id)
                failed_providers.append(provider_instance_id)
                continue
            if not candidate.available:
                # Report unavailable instances so callers can retry them.
                provider_failures.mark_unusable(candidate.instance_id)
                failed_providers.append(candidate.name)
                continue
            providers.append(candidate)
        return providers, failed_providers

    async def _add_library_item(self, item: Track, overwrite_existing: bool = False) -> int:
        """Add a new item record to the database."""
        if not isinstance(item, Track):  # TODO: Remove this once the codebase is fully typed
            msg = "Not a valid Track object (ItemMapping can not be added to db)"  # type: ignore[unreachable]
            raise InvalidDataError(msg)
        if not item.artists:
            msg = "Track is missing artist(s)"
            raise InvalidDataError(msg)
        # normalize synced lyrics so clients only need a minimal single-timestamp LRC parser
        # promoting LRC formatted text stored in the plain lyrics tag
        item.metadata.lrc_lyrics = normalize_lrc_lyrics(
            item.metadata.lrc_lyrics or extract_lrc_lyrics(item.metadata.lyrics)
        )
        db_id = await self.mass.music.database.insert(
            self.db_table,
            {
                "name": item.name,
                "sort_name": item.sort_name,
                "version": item.version,
                "duration": item.duration,
                "metadata": serialize_to_json(item.metadata),
                "search_name": create_safe_string(item.name, True, True),
                "search_sort_name": create_safe_string(item.sort_name or "", True, True),
                "timestamp_added": int(item.date_added.timestamp()) if item.date_added else UNSET,
            },
        )
        # update/set external id lookup table
        await self.set_external_ids(db_id, item.external_ids)
        # update/set provider_mappings table
        await self.set_provider_mappings(db_id, item.provider_mappings)
        # set track artist(s)
        await self._set_track_artists(db_id, item.artists)
        # handle track album
        if item.album:
            await self._set_track_album(
                db_id=db_id,
                album=item.album,
                disc_number=getattr(item, "disc_number", 0),
                disc_subtitle=item.disc_subtitle,
                track_number=getattr(item, "track_number", 0),
            )
        self.logger.debug("added %s to database (id: %s)", item.name, db_id)
        return db_id

    async def _update_library_item(
        self,
        item_id: str | int,
        update: Track,
        overwrite: bool = False,
        *,
        set_album: bool = True,
    ) -> None:
        """Update Track record in the database, merging data."""
        db_id = int(item_id)  # ensure integer
        cur_item = await self.get_library_item(db_id)
        metadata = update.metadata if overwrite else cur_item.metadata.update(update.metadata)
        metadata.lrc_lyrics = normalize_lrc_lyrics(
            metadata.lrc_lyrics or extract_lrc_lyrics(metadata.lyrics)
        )
        cur_item.external_ids.update(update.external_ids)
        name = update.name if overwrite else cur_item.name
        sort_name = update.sort_name if overwrite else cur_item.sort_name or update.sort_name
        await self.mass.music.database.update(
            self.db_table,
            {"item_id": db_id},
            {
                "name": name,
                "sort_name": sort_name,
                "version": update.version if overwrite else cur_item.version or update.version,
                "duration": update.duration if overwrite else cur_item.duration or update.duration,
                "metadata": serialize_to_json(metadata),
                "search_name": create_safe_string(name, True, True),
                "search_sort_name": create_safe_string(sort_name or "", True, True),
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
        provider_mappings = provider_mappings_for_update(
            cur_item.provider_mappings, update.provider_mappings, overwrite
        )
        await self.set_provider_mappings(db_id, provider_mappings, overwrite)
        # set track artist(s)
        artists = update.artists if overwrite else cur_item.artists + update.artists
        await self._set_track_artists(db_id, artists, overwrite=overwrite)
        # update/set track album
        if update.album and set_album:
            await self._set_track_album(
                db_id=db_id,
                album=update.album,
                disc_number=update.disc_number or cur_item.disc_number,
                disc_subtitle=update.disc_subtitle,
                track_number=update.track_number or cur_item.track_number,
                overwrite=overwrite,
            )
        self.logger.debug("updated %s in database: (id %s)", update.name, db_id)

    async def _update_library_item_for_merge(self, item_id: int, update: Track) -> None:
        """Merge track model state without replacing existing album relations."""
        await self._update_library_item(item_id, update, set_album=False)

    async def _update_library_item_from_provider(self, item_id: int, update: Track) -> None:
        """Replace the track's data with the given provider track, keeping its album relations."""
        await self._update_library_item(item_id, update, overwrite=True, set_album=False)

    async def _after_provider_mapping_removed(self, db_id: int, provider_instance_id: str) -> None:
        """Drop album mappings to the same provider that went away along with the track's."""
        album_rows = await self.mass.music.database.get_rows_from_query(
            f"SELECT album_id FROM {DB_TABLE_ALBUM_TRACKS} WHERE track_id = :track_id",
            {"track_id": db_id},
            limit=0,
        )
        for row in album_rows:
            await self.mass.music.albums.remove_missing_provider_mappings(
                row["album_id"], provider_instance_id
            )

    async def _resolve_external_id(
        self, external_id: str, external_id_type: ExternalID
    ) -> Track | None:
        """
        Return the track an external id names, if the library or a music provider has it.

        :param external_id: The external identifier.
        :param external_id_type: Type of the identifier.
        :raises ProviderUnavailableError: A MusicBrainz id is asked for while the MusicBrainz
            provider is not loaded.
        :raises MusicAssistantError: One of TEMPORARY_LOOKUP_ERRORS, when the track was not
            found while a music provider or MusicBrainz could not answer.
        """
        if external_id_type == ExternalID.MB_RECORDING:
            return await self._track_by_recording_id(external_id)
        return await super()._resolve_external_id(external_id, external_id_type)

    async def _track_by_recording_id(self, recording_id: str) -> Track | None:
        """
        Return the track a MusicBrainz recording is, if the library or a music provider has it.

        A track a music provider has is stored under the recording, and returned as its row.

        :param recording_id: MusicBrainz recording id.
        :raises ProviderUnavailableError: The MusicBrainz provider is not loaded.
        :raises MusicAssistantError: One of TEMPORARY_LOOKUP_ERRORS, when the track was not
            found while a music provider or MusicBrainz could not answer.
        """
        musicbrainz = self.mass.metadata.musicbrainz
        if musicbrainz is None:
            raise ProviderUnavailableError("MusicBrainz is not available")
        try:
            with self._musicbrainz_request():
                async with musicbrainz.aggregate_answer(
                    MediaType.TRACK, AggregateEvidence(mbid=recording_id)
                ):
                    recording = await musicbrainz.get_recording_details(recording_id)
        except InvalidDataError as err:
            self.logger.debug("Recording %s could not be looked up: %s", recording_id, err)
            return None
        isrcs = sorted(
            {
                normalize_external_id(ExternalID.ISRC, isrc)
                for isrc in recording.isrcs or ()
                if is_valid_isrc(isrc)
            }
        )
        # an ISRC is occasionally reused, so whatever carries one only counts when it is
        # the recording, in the library as much as on a provider; a row outside the library
        # whose copies are all gone is looked up anew, as a stored find is
        for isrc in isrcs:
            for library_track in await self.get_library_items_by_external_id(
                isrc, ExternalID.ISRC, limit=None
            ):
                if (
                    self._has_visible_source(library_track)
                    and self._in_library_or_available(library_track)
                    and recording_matches_track(recording, library_track)
                ):
                    return library_track
        could_not_answer: MusicAssistantError | None = None
        track: Track | None = None
        try:
            track = await self.resolve_musicbrainz_recording(recording)
        except EXTERNAL_ID_LOOKUP_ERRORS as err:
            # a linked provider in trouble is still asked by ISRC, as are the others
            self.logger.debug("Linked track of recording %s not fetched: %s", recording_id, err)
            # which linked provider failed is not known here
            could_not_answer = self._unanswered_lookup_error(
                err, "the linked music provider", named=False
            )
        if track is None and isrcs:
            # one ISRC keeps this to a single request per provider
            track = await self._provider_item_by_external_id(
                isrcs[0],
                ExternalID.ISRC,
                accept=lambda track: recording_matches_track(recording, track),
            )
        if track is None and could_not_answer is not None:
            raise could_not_answer
        if track is None or track.provider == "library":
            return track
        return await self._store_recording_find(recording_id, recording, track)

    async def _store_recording_find(
        self, recording_id: str, recording: MusicBrainzRecording, track: Track
    ) -> Track:
        """
        Store a track a music provider has as a recording under its id, and return its row.

        :param recording_id: MusicBrainz recording id, as it is stored.
        :param recording: The recording, with its title and artist credits.
        :param track: The track as its music provider serves it.
        """
        token = _RECORDING_BEING_STORED.set(recording)
        try:
            return await self._store_external_id_find(recording_id, ExternalID.MB_RECORDING, track)
        finally:
            _RECORDING_BEING_STORED.reset(token)

    async def _confirm_library_candidate(self, db_item: Track, item: Track | ItemMapping) -> bool:
        """Return True if a library track is the same track as the given one."""
        if not await super()._confirm_library_candidate(db_item, item):
            return False
        if not isinstance(item, Track):
            return True
        recording = _RECORDING_BEING_STORED.get()
        if recording is not None and not recording_matches_track(recording, db_item):
            # an ISRC is occasionally reused, so the same ISRC and about the same length can
            # still be another song, whose row a found recording does not join
            return False
        # an id in the tags of a user's own file may be wrong or reused, so a match that
        # involves such a file also needs the title or an artist to agree
        instances = {
            mapping.provider_instance
            for mapping in (*db_item.provider_mappings, *item.provider_mappings)
        }
        if not any(self._serves_own_files(instance) for instance in instances):
            return True
        return tracks_share_title_or_artist(db_item, item)

    async def _has_file_with_same_item_id(
        self,
        sync_details: TrackSyncDetails,
        prov_track: Track,
        mappings: Iterable[ProviderMapping],
    ) -> bool:
        """
        Return whether another server has a different file under the item id of a retagged one.

        :param sync_details: The sync snapshot of the library track the file is mapped to.
        :param prov_track: The track as the provider now reports the file.
        :param mappings: The mappings of the library track with the item id of the file.
        """
        for mapping in mappings:
            if mapping.provider_instance == prov_track.provider:
                continue
            with suppress(MediaNotFoundError):
                # another account on the same server would report the new recording id
                if self._recording_ids(await self._read_file(mapping)) & sync_details.recording_ids:
                    return True
        return False

    async def _get_recording_holder(self, db_id: int, prov_track: Track) -> int | None:
        """
        Return the id of another library track that has the recording id of a file, if any.

        A track whose own files were all retagged since it was stored does not have it anymore.

        :param db_id: The library item id of the track the file is on.
        :param prov_track: The track as the provider now reports the file.
        """
        recordings = {x for x in prov_track.external_ids if x[0] == ExternalID.MB_RECORDING}
        for candidate in await self.get_library_items_by_external_ids(recordings):
            if int(candidate.item_id) == db_id or not await self._confirm_library_candidate(
                candidate, prov_track
            ):
                continue
            current_ids: list[set[str]] = []
            for mapping in candidate.provider_mappings:
                if self._serves_own_files(mapping.provider_instance):
                    with suppress(MediaNotFoundError):
                        current_ids.append(self._recording_ids(await self._read_file(mapping)))
            # a file without a recording id can be on a track that was identified by AcoustID
            if not current_ids or any(
                not x or x & self._recording_ids(prov_track) for x in current_ids
            ):
                return int(candidate.item_id)
        return None

    async def _read_sources(
        self, mappings: Iterable[ProviderMapping]
    ) -> dict[tuple[str, str], Track | None]:
        """
        Return the sources of a library track that still exist, by provider domain and item id.

        A streaming match that can not be read is None, a file that can not be read raises.

        :param mappings: The mappings of the sources to read.
        """
        sources: dict[tuple[str, str], Track | None] = {}
        for source, mapping in {(x.provider_domain, x.item_id): x for x in mappings}.items():
            is_file = self._serves_own_files(mapping.provider_instance)
            try:
                sources[source] = await self.get_provider_item(
                    mapping.item_id,
                    mapping.provider_instance,
                    force_refresh=is_file,
                    allow_fallback=False,
                    strict_provider_instance=True,
                )
            except MediaNotFoundError:
                continue
            except REFRESH_FETCH_ERRORS:
                if is_file:
                    raise
                sources[source] = None
        return sources

    async def _read_file(self, mapping: ProviderMapping) -> Track:
        """Return a file as its provider has it now, not as it was cached."""
        return await self.get_provider_item(
            mapping.item_id,
            mapping.provider_instance,
            force_refresh=True,
            allow_fallback=False,
            strict_provider_instance=True,
        )

    async def _replace_recording_ids(
        self, db_id: int, external_ids: set[tuple[ExternalID, str]]
    ) -> None:
        """Add external ids to a library track, in place of the recording ids it has."""
        library_track = await self.get_library_item(db_id)
        await self.set_external_ids(
            db_id,
            {x for x in library_track.external_ids if x[0] != ExternalID.MB_RECORDING}
            | external_ids,
        )

    async def _join_recording_holder(
        self, db_id: int, holder_id: int, files: list[Track], left_behind: list[ProviderMapping]
    ) -> None:
        """
        Merge a track whose files were all retagged into the track that has their new recording id.

        :param db_id: The library item id of the track the files are on.
        :param holder_id: The library item id of the track that has the recording id.
        :param files: The files as their providers now report them.
        :param left_behind: Mappings of the track that do not belong to the new recording.
        """
        for mapping in left_behind:
            await self.remove_provider_mapping(
                db_id, mapping.provider_instance, mapping.item_id, remaining_item=files[0]
            )
        # a merge keeps play counts, favorites and playlists, but would also pass on the artists
        # and albums of the old recording, so replace those first
        await self._rebuild_track(db_id, files[0], files)
        await self.merge_library_items(holder_id, db_id)

    async def _rebuild_track(
        self,
        db_id: int,
        source: Track | None,
        files: Iterable[Track],
        kept_albums: Collection[tuple[str, str]] = (),
        unread_domains: Collection[str] = (),
    ) -> None:
        """
        Replace the details and albums of a library track by those of the sources it has left.

        :param db_id: The library item id of the track.
        :param source: The source to take the details from, or None to keep the stored ones.
        :param files: The files whose album, and position on it, is stored for the track.
        :param kept_albums: Provider domain and item id of the albums the track stays on.
        :param unread_domains: Provider domains of which the track stays on every album.
        """
        if source is not None:
            library_track = await self.get_library_item(db_id)
            await self._update_library_item_from_provider(
                db_id, replace(source, provider_mappings=library_track.provider_mappings)
            )
        for album in await self.get_library_track_albums(db_id, in_library_only=False):
            if not any(
                (x.provider_domain, x.item_id) in kept_albums or x.provider_domain in unread_domains
                for x in album.provider_mappings
            ):
                await self.remove_album_link(db_id, album.item_id)
        for file in files:
            if file.album:
                await self._set_track_album(
                    db_id=db_id,
                    album=file.album,
                    disc_number=file.disc_number,
                    track_number=file.track_number,
                    disc_subtitle=file.disc_subtitle,
                    overwrite=True,
                )

    def _serves_own_files(self, provider_instance: str) -> bool:
        """Return True if a provider instance serves the user's own files."""
        provider = self.mass.get_provider(
            provider_instance, return_unavailable=True, provider_type=MusicProvider
        )
        return provider is not None and not provider.is_streaming_provider

    async def _verify_musicbrainz_mapping(self, db_item: Track, mapping: ProviderMapping) -> bool:
        """Return True if a linked track may be added, checked while remasters are kept apart."""
        if not get_keep_remasters_apart():
            return True
        # a MusicBrainz recording also covers its remasters, so its link names no version
        try:
            prov_track = await self.get_provider_item(
                mapping.item_id, mapping.provider_instance, allow_fallback=False
            )
        except MusicAssistantError, ClientError, TimeoutError:
            return False
        return compare_track(db_item, prov_track, strict=True)

    async def _set_track_album(
        self,
        db_id: int,
        album: Album | ItemMapping,
        disc_number: int,
        track_number: int,
        overwrite: bool = False,
        disc_subtitle: str | None = None,
    ) -> None:
        """
        Store Track Album info.

        A track can exist on multiple albums so we have a mapping table between
        albums and tracks which stores the relation between the two and it also
        stores the track and disc number of the track within an album.
        For digital releases, the discnumber will be just 0 or 1.
        Track number should start counting at 1.
        """
        db_album: Album | ItemMapping | None = None
        if album.provider == "library":
            db_album = album
        elif existing := await self.mass.music.albums.get_library_item_by_prov_id(
            album.item_id, album.provider
        ):
            db_album = existing

        # an album is shared by all its tracks, so a track update links to it or adds it,
        # but never writes over an album already in the library
        if not db_album:
            # ensure we have an actual album object
            if isinstance(album, ItemMapping):
                db_album = await self.mass.music.albums.add_item_mapping_as_album_to_library(album)
            else:
                db_album = await self.mass.music.albums.add_item_to_library(album)
        if not overwrite and not disc_subtitle:
            if existing_relation := await self.mass.music.database.get_row(
                DB_TABLE_ALBUM_TRACKS, {"track_id": db_id, "album_id": int(db_album.item_id)}
            ):
                disc_subtitle = existing_relation["disc_subtitle"]
        # write (or update) record in album_tracks table
        await self.mass.music.database.insert_or_replace(
            DB_TABLE_ALBUM_TRACKS,
            {
                "track_id": db_id,
                "album_id": int(db_album.item_id),
                "disc_number": disc_number,
                "disc_subtitle": disc_subtitle,
                "track_number": track_number,
            },
        )

    async def _set_track_artists(
        self,
        db_id: int,
        artists: Iterable[Artist | ItemMapping],
        overwrite: bool = False,
    ) -> None:
        """
        Store Track Artists.

        An empty set of artists never clears the stored rows: a track without any
        artist can not be played or resolved.
        """
        await self._set_main_artists(DB_TABLE_TRACK_ARTISTS, "track_id", db_id, artists, overwrite)

    @staticmethod
    def _library_filter_parts(explicit: bool | None) -> list[str]:
        """Return the WHERE conditions of the track-specific library listing filters."""
        if explicit is None:
            return []
        if explicit:
            return ["json_extract(tracks.metadata, '$.explicit') = 1"]
        return [
            "(json_extract(tracks.metadata, '$.explicit') IS NULL "
            "OR json_extract(tracks.metadata, '$.explicit') = 0)"
        ]

    @staticmethod
    def _recording_ids(track: Track) -> set[str]:
        """Return the distinct MusicBrainz recording ids of a track."""
        return {
            normalize_external_id(ExternalID.MB_RECORDING, value)
            for id_type, value in track.external_ids
            if id_type == ExternalID.MB_RECORDING
        }

    def _get_sort_sql(self, field: SortField, direction: SortDirection | None) -> str:
        """Return the ORDER BY clause for a sort field, ARTIST_NAME through the artists join."""
        if field == SortField.ARTIST_NAME:
            if direction == SortDirection.DESC:
                return "artists.search_name DESC, tracks.search_name ASC"
            return "artists.search_name ASC, tracks.search_name ASC"
        return super()._get_sort_sql(field, direction)

    async def _sync_details_query_parts(
        self, provider_mappings: Iterable[ProviderMapping]
    ) -> tuple[str, str, dict[str, Any]]:
        """Return extra (columns, joins, params) for the tracks sync-details query."""
        # the sync loop needs to know if the track has (valid) album and artist links
        # to be able to backfill missing ones on existing library tracks
        extra_columns = """
            , EXISTS (
                SELECT 1 FROM album_tracks
                JOIN albums ON albums.item_id = album_tracks.album_id
                WHERE album_tracks.track_id = tracks.item_id
            ) AS has_album
            , EXISTS (
                SELECT 1 FROM track_artists
                JOIN artists ON artists.item_id = track_artists.artist_id
                WHERE track_artists.track_id = tracks.item_id
            ) AS has_artists
            , (
                SELECT JSON_GROUP_ARRAY(external_id_lookup.external_id)
                FROM external_id_lookup INDEXED BY external_id_lookup_item_id_idx
                WHERE external_id_lookup.media_type = 'track'
                AND external_id_lookup.item_id = tracks.item_id
                AND external_id_lookup.external_id_type = :recording_id_type
            ) AS recording_ids
        """
        return extra_columns, "", {"recording_id_type": ExternalID.MB_RECORDING.value}

    def _parse_sync_details_row(self, db_row: Mapping[str, Any]) -> TrackSyncDetails:
        """Parse a raw sync-details db row into a TrackSyncDetails object."""
        return TrackSyncDetails(
            item_id=db_row["item_id"],
            date_added=datetime.fromtimestamp(db_row["timestamp_added"], tz=UTC),
            provider_mappings=self._parse_sync_details_mappings(db_row),
            images=self._parse_sync_details_images(db_row),
            has_album=bool(db_row["has_album"]),
            has_artists=bool(db_row["has_artists"]),
            # an older library can hold ids that are not normalized
            recording_ids=frozenset(
                normalize_external_id(ExternalID.MB_RECORDING, x)
                for x in json_loads(db_row["recording_ids"])
            ),
        )

    def _parse_summary_row(
        self, db_row: Mapping[str, Any], hidden_sources: set[str]
    ) -> TrackSummary:
        """Parse a raw summary db row into a TrackSummary object."""
        item = cast("TrackSummary", super()._parse_summary_row(db_row, hidden_sources))
        item.version = db_row["version"] or ""
        item.duration = db_row["duration"] or 0
        item.metadata.explicit = None if db_row["explicit"] is None else bool(db_row["explicit"])
        if raw_release_date := db_row["release_date"]:
            item.metadata.release_date = datetime.fromisoformat(raw_release_date)
        item.artists = self._parse_summary_artist_mappings(db_row)
        if raw_album := db_row["track_album"]:
            album: dict[str, Any] = json_loads(raw_album)
            album_thumb = self._summary_thumb(album.get("images"), hidden_sources)
            item.album = ItemMappingSummary(
                media_type=MediaType.ALBUM,
                item_id=str(album["item_id"]),
                provider="library",
                name=album["name"],
                sort_name=album["sort_name"],
                year=album["year"],
                image=album_thumb,
            )
            item.disc_number = album["disc_number"] or 0
            item.disc_subtitle = album.get("disc_subtitle")
            item.track_number = album["track_number"] or 0
        return item

    async def _assemble_versions(
        self, item_id: str, provider_instance_id_or_domain: str
    ) -> Listing[Track]:
        """Return all versions of a track we can find on all providers."""
        track = await self.get(item_id, provider_instance_id_or_domain)
        search_query = f"{track.artist_str} - {track.name}"

        async def _find_versions(provider: MusicProvider) -> list[Track]:
            return [
                prov_item
                for prov_item in await self.search(search_query, provider.instance_id)
                if loose_compare_strings(track.name, prov_item.name)
                and compare_artists(prov_item.artists, track.artists, any_match=True)
                # make sure that the 'base' version is NOT included
                and not track.provider_mappings.intersection(prov_item.provider_mappings)
            ]

        return await self._gather_provider_versions(_find_versions)

    async def _assemble_similar_tracks(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        *,
        allow_lookup: bool = False,
        preferred_provider_instances: list[str] | None = None,
    ) -> Listing[Track]:
        """
        Return the similar tracks of the first provider that has any for the given track.

        Plugin providers are asked first, then the track's own music providers, then metadata
        providers and, when allowed, a lookup match on another music provider. A similarity
        plugin is installed to improve on what the streaming service returns, while metadata
        providers stay a fallback.

        A provider that failed before the answer, or a mapped source that is not loaded,
        might have answered first, which leaves the listing incomplete.

        :param item_id: The item ID of the track.
        :param provider_instance_id_or_domain: The provider instance ID or domain.
        :param allow_lookup: Allow lookup on other providers if not found.
        :param preferred_provider_instances: List of preferred provider instance IDs to use.
            When provided, these are tried first among the track's own music providers.
        :raises MusicAssistantError: When no provider can complete the request.
        """
        ref_item = await self.get(item_id, provider_instance_id_or_domain)

        # Sort provider mappings to prefer user's provider instances
        def sort_key(mapping: ProviderMapping) -> tuple[int, int]:
            # Primary sort: preferred providers first (0), then others (1)
            preferred = (
                0
                if preferred_provider_instances
                and mapping.provider_instance in preferred_provider_instances
                else 1
            )
            # Secondary sort: by quality (higher is better, so negate)
            quality = -(mapping.quality or 0)
            return (preferred, quality)

        sorted_mappings = sorted(ref_item.provider_mappings, key=sort_key)
        last_provider_error: MusicAssistantError | ClientError | OSError | TimeoutError | None = (
            None
        )
        provider_responded = False
        unanswered = False
        hidden_sources = self._hidden_sources()

        def cross_type_candidates(
            prov_type: ProviderType,
        ) -> list[tuple[MusicProvider | MusicDiscoveryMixin | None, str | None]]:
            return [
                (cast("MusicDiscoveryMixin", prov), None)
                for prov in self.mass.get_providers_supporting_feature(
                    ProviderFeature.SIMILAR_TRACKS, priority=(prov_type,)
                )
            ]

        candidates = cross_type_candidates(ProviderType.PLUGIN)
        for prov_mapping in sorted_mappings:
            prov = self.mass.music.get_visible_provider(prov_mapping.provider_instance)
            if prov is None and prov_mapping.provider_instance in hidden_sources:
                # a source the user may not use is no gap in their listing
                continue
            # an unloaded source keeps its place, as it leaves any later answer incomplete
            if prov is None or (
                isinstance(prov, MusicProvider)
                and ProviderFeature.SIMILAR_TRACKS in prov.supported_features
            ):
                candidates.append((prov, prov_mapping.item_id))
        candidates += cross_type_candidates(ProviderType.METADATA)

        for candidate, provider_track_id in candidates:
            if candidate is None:
                unanswered = True
                continue
            result, error = await self._get_similar_tracks_from_provider(
                candidate, ref_item, SIMILAR_ITEMS_LIMIT, provider_track_id=provider_track_id
            )
            if error is not None:
                last_provider_error = error
                continue
            if result is None:
                continue
            provider_responded = True
            if result:
                return Listing(result, complete=last_provider_error is None and not unanswered)

        if not allow_lookup:
            if not provider_responded and last_provider_error is not None:
                self._raise_similar_tracks_provider_error(ref_item, last_provider_error)
            return Listing([], complete=last_provider_error is None and not unanswered)

        try:
            result, error = await self._lookup_similar_tracks_provider(
                ref_item, SIMILAR_ITEMS_LIMIT
            )
        except UnsupportedFeaturedException:
            if provider_responded:
                return Listing([], complete=last_provider_error is None and not unanswered)
            if last_provider_error is not None:
                self._raise_similar_tracks_provider_error(ref_item, last_provider_error)
            raise
        if error is not None:
            last_provider_error = error
        if result is not None:
            provider_responded = True
            if result:
                return Listing(result, complete=last_provider_error is None and not unanswered)

        if not provider_responded and last_provider_error is not None:
            self._raise_similar_tracks_provider_error(ref_item, last_provider_error)
        return Listing([], complete=last_provider_error is None and not unanswered)

    async def _get_similar_tracks_from_provider(
        self,
        provider: MusicProvider | MusicDiscoveryMixin,
        ref_item: Track,
        limit: int,
        provider_track_id: str | None = None,
    ) -> tuple[
        list[Track] | None,
        MusicAssistantError | ClientError | OSError | TimeoutError | None,
    ]:
        """
        Request similar tracks from a provider.

        :param provider: Provider to request similar tracks from.
        :param ref_item: Full track supplied to metadata and plugin providers.
        :param limit: Maximum number of tracks to return.
        :param provider_track_id: Provider track ID supplied to music providers.
        """
        if isinstance(provider, MusicProvider):
            if provider_track_id is None:
                raise InvalidDataError("Music provider track ID is required")
            request = provider.get_similar_tracks(provider_track_id, limit=limit)
        else:
            request = provider.get_similar_tracks(ref_item, limit=limit)
        try:
            result = await request
        except NotImplementedError:
            return None, None
        except (MusicAssistantError, ClientError, OSError, TimeoutError) as err:
            self.logger.warning(
                "Failed to fetch similar tracks for %s from provider %s: %s",
                ref_item.name,
                provider.name,
                err,
            )
            return None, err
        return result, None

    async def _match_similar_tracks_provider(
        self, ref_item: Track, provider: MusicProvider, *, match_remasters: bool = False
    ) -> tuple[
        list[ProviderMapping] | None,
        MusicAssistantError | ClientError | OSError | TimeoutError | None,
    ]:
        """
        Find a matching track on a provider for a similar-tracks lookup.

        :param ref_item: Track to match.
        :param provider: Provider to search for a matching track.
        :param match_remasters: Ignore the option that keeps remastered versions apart.
        """
        try:
            return await self.match_provider(
                ref_item, provider, match_remasters=match_remasters
            ), None
        except (MusicAssistantError, ClientError, OSError, TimeoutError) as err:
            self.logger.warning(
                "Failed to match %s on provider %s for similar tracks: %s",
                ref_item.name,
                provider.name,
                err,
            )
            return None, err

    async def _lookup_similar_tracks_provider(
        self, ref_item: Track, limit: int
    ) -> tuple[
        list[Track] | None,
        MusicAssistantError | ClientError | OSError | TimeoutError | None,
    ]:
        """
        Find a provider match and request similar tracks from it.

        :param ref_item: Track to match.
        :param limit: Maximum number of tracks to return.
        :raises UnsupportedFeaturedException: When no music provider supports similar tracks.
        """
        supported_providers = [
            prov
            for prov in self.mass.music.providers
            if ProviderFeature.SIMILAR_TRACKS in prov.supported_features
        ]
        if not supported_providers:
            msg = "No Music Provider found that supports requesting similar tracks."
            raise UnsupportedFeaturedException(msg)
        mapped_instances = {mapping.provider_instance for mapping in ref_item.provider_mappings}
        providers = [
            prov for prov in supported_providers if prov.instance_id not in mapped_instances
        ]

        last_error: MusicAssistantError | ClientError | OSError | TimeoutError | None = None
        provider_responded = False
        for provider in providers:
            mappings, error = await self._match_similar_tracks_provider(ref_item, provider)
            if mappings:
                if ref_item.provider == "library":
                    await self.add_provider_mappings(ref_item.item_id, mappings)
                ref_item.provider_mappings.update(mappings)
            elif error is None and get_keep_remasters_apart():
                # a remaster kept apart from the track is not linked to it, but may still seed
                # its similar tracks
                mappings, error = await self._match_similar_tracks_provider(
                    ref_item, provider, match_remasters=True
                )
            if error is not None:
                last_error = error
                continue
            if not mappings:
                continue
            result, error = await self._get_similar_tracks_from_provider(
                provider, ref_item, limit, provider_track_id=mappings[0].item_id
            )
            if error is not None:
                last_error = error
                continue
            if result is None:
                continue
            provider_responded = True
            if result:
                return result, None
        return ([] if provider_responded else None), last_error

    @staticmethod
    def _raise_similar_tracks_provider_error(
        ref_item: Track,
        err: MusicAssistantError | ClientError | OSError | TimeoutError,
    ) -> Never:
        """
        Raise a provider error from a similar-tracks lookup using MA's typed error hierarchy.

        :param ref_item: The track whose similar tracks were requested.
        :param err: The provider error to raise or normalize.
        """
        if isinstance(err, MusicAssistantError):
            raise err
        raise ProviderUnavailableError(
            f"Failed to fetch similar tracks for {ref_item.name}"
        ) from err
