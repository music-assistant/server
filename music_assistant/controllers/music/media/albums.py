"""Manage MediaItems of type Album."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterable
from dataclasses import dataclass, replace
from functools import partial
from itertools import groupby
from time import time
from typing import TYPE_CHECKING, Any, Final, cast
from urllib.parse import urlencode

import aiohttp
from music_assistant_models.auth import Scope
from music_assistant_models.enums import (
    AlbumType,
    ExternalID,
    ListingType,
    MediaType,
    ProviderFeature,
    SortDirection,
    SortField,
)
from music_assistant_models.errors import (
    InvalidDataError,
    InvalidProviderID,
    InvalidProviderURI,
    MediaNotFoundError,
    MusicAssistantError,
    ProviderUnavailableError,
)
from music_assistant_models.helpers import create_safe_string, create_uri
from music_assistant_models.media_items import (
    Album,
    AlbumSummary,
    Artist,
    ItemMapping,
    ProviderMapping,
    Track,
    UniqueList,
)

from music_assistant.constants import DB_TABLE_ALBUM_ARTISTS, DB_TABLE_ALBUM_TRACKS, DB_TABLE_ALBUMS
from music_assistant.controllers.music.constants import (
    CACHE_CATEGORY_MISSING_ALBUM_COPIES,
    MATCH_SEARCH_LIMIT,
    MISSING_ALBUM_COPY_CACHE_EXPIRATION,
)
from music_assistant.controllers.music.helpers import (
    copy_search_providers,
    fill_track_from_recording,
    mappings_within_sources,
    metadata_for_update,
    provider_mappings_for_update,
    provider_mappings_from_urls,
    search_name_match_clause,
)
from music_assistant.controllers.music.listing import apply_listing, resolve_listing_sort
from music_assistant.controllers.music.listing_cache import Listing, cached_listing
from music_assistant.controllers.provider_proxy.aggregate import AggregateEvidence
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.compare import (
    ALBUM_RETAIL_SUFFIX_KEYS,
    AlbumMatchEvidence,
    album_tracks_have_positions,
    compare_album_evidence,
    compare_artists,
    compare_strings,
    is_explicit_album,
    loose_compare_strings,
    strip_album_retail_suffix,
)
from music_assistant.helpers.database import UNSET
from music_assistant.helpers.external_ids import (
    barcode_to_upc,
    is_valid_barcode,
    is_valid_isrc,
    normalize_external_id,
)
from music_assistant.helpers.json import serialize_to_json
from music_assistant.helpers.logging import log_once
from music_assistant.helpers.provider_access import visible_playback_sources
from music_assistant.helpers.uri import parse_uri, share_url_provider
from music_assistant.models.music_provider import (
    PROVIDER_FETCH_ERRORS,
    MusicProvider,
    provider_fetch_log_level,
)
from music_assistant.providers.musicbrainz.constants import MAGICISRC_URL
from music_assistant.providers.musicbrainz.provider import (
    relation_urls,
    release_links,
    release_matches_album,
)

from .album_tracks import AlbumListing, album_listing, album_track_backfills, mapped_album_listing
from .base import (
    EXTERNAL_ID_LOOKUP_ERRORS,
    MAX_EXTERNAL_ID_MATCH_LOOKUPS,
    TEMPORARY_LOOKUP_ERRORS,
    MediaControllerBase,
)

if TYPE_CHECKING:
    from collections.abc import Hashable, Iterable, Mapping, Sequence

    from music_assistant import MusicAssistant
    from music_assistant.providers.musicbrainz import MusicbrainzProvider
    from music_assistant.providers.musicbrainz.models import (
        MusicBrainzBarcodeRelease,
        MusicBrainzRecording,
        MusicBrainzRelease,
        MusicBrainzReleaseLinks,
        MusicBrainzTrack,
    )


# on top of the fetch failures, a MusicBrainz lookup tolerates an HTTP status error: unlike
# a music provider, MusicBrainz has no account whose failure must surface, and the evidence
# it supplies is optional
_MUSICBRAINZ_LOOKUP_ERRORS: Final[tuple[type[Exception], ...]] = (
    *PROVIDER_FETCH_ERRORS,
    aiohttp.ClientResponseError,
)

# how many seconds the duration of one and the same track may differ between sources
_TRACK_DURATION_TOLERANCE = 8

# how many of a release group's official editions are looked up on the music providers,
# likeliest first: each one costs a MusicBrainz release lookup and a barcode fan-out
_MAX_EDITION_LOOKUPS = 3


@dataclass
class _BaseTracksMemo:
    """Single-slot memo holding the tracklist of one base album, resolved on first use."""

    resolved: bool = False
    tracks: list[Track] | None = None


class AlbumsController(MediaControllerBase[Album]):
    """Controller managing MediaItems of type Album."""

    db_table = DB_TABLE_ALBUMS
    media_type = MediaType.ALBUM
    item_cls = Album
    summary_item_cls = AlbumSummary
    not_available_translation_key = "album_not_available_on_music_services"
    artist_link = (DB_TABLE_ALBUM_ARTISTS, "album_id")
    # an album found by a MusicBrainz id is kept under it, for later lookups and discographies
    stored_external_id_types = frozenset({ExternalID.MB_RELEASEGROUP, ExternalID.MB_ALBUM})

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize class."""
        super().__init__(mass)
        # the hints already logged, so each is logged once
        self._logged_hints: set[Hashable] = set()
        # register (extra) api handlers
        api_base = self.api_base
        self.mass.register_api_command(
            f"music/{api_base}/letter_index",
            self.letter_index,
            required_scope=Scope.LIBRARY_READ,
            allow_impersonation=True,
        )
        self.mass.register_api_command(
            f"music/{api_base}/album_tracks",
            self.tracks,
            required_scope=Scope.LIBRARY_READ,
            allow_impersonation=True,
        )
        self.mass.register_api_command(
            f"music/{api_base}/album_versions", self.versions, required_scope=Scope.LIBRARY_READ
        )

    @property
    def base_query(self) -> tuple[str, dict[str, Any]]:
        """Return the base SELECT query for albums and its bound query params."""
        query = f"""
        SELECT
            albums.*,
            {self._external_ids_query()} AS external_ids,
            {self._favorite_query()} AS favorite,
            {self._provider_mappings_query()} AS provider_mappings,
            (SELECT JSON_GROUP_ARRAY(
                json_object(
                'item_id', artists.item_id,
                'provider', 'library',
                    'name', artists.name,
                    'sort_name', artists.sort_name,
                    'media_type', 'artist'
                )) FROM artists JOIN album_artists on album_artists.album_id = albums.item_id  WHERE artists.item_id = album_artists.artist_id) AS artists
            FROM albums"""
        return query, {}

    @property
    def summary_query(self) -> tuple[str, dict[str, Any]]:
        """Return the slim SELECT query used for album summary listings."""
        artists_query = self._artist_mappings_summary_query(DB_TABLE_ALBUM_ARTISTS, "album_id")
        query = f"""
        SELECT
            {self._summary_base_columns()},
            albums.version,
            albums.year,
            albums.album_type,
            {self._provider_mappings_query()} AS provider_mappings,
            {artists_query} AS artists
            FROM albums"""
        return query, {}

    async def get(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        allow_update_metadata: bool = True,
        recursive: bool = True,
    ) -> Album:
        """Return (full) details for a single media item."""
        album = await super().get(
            item_id,
            provider_instance_id_or_domain,
            allow_update_metadata=allow_update_metadata,
        )
        if album.provider == "library" and (
            selected := self._selected_copy(album, item_id, provider_instance_id_or_domain)
        ):
            album = self._copy_album(album, selected)
        if not recursive:
            return album

        # append artist details to full album item (resolve ItemMappings)
        album_artists: UniqueList[Artist | ItemMapping] = UniqueList()
        for artist in album.artists:
            if not isinstance(artist, ItemMapping):
                album_artists.append(artist)
                continue
            with contextlib.suppress(MediaNotFoundError):
                album_artists.append(
                    await self.mass.music.artists.get(
                        artist.item_id, artist.provider, allow_update_metadata=False
                    )
                )
        album.artists = album_artists
        return album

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
        album_types: list[AlbumType] | None = None,
        *,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        summary: bool = True,
        reachable_via: list[str] | None = None,
        random_seed: int | None = None,
        **kwargs: Any,
    ) -> list[Album]:
        """
        Get in-database albums.

        :param favorite: Only include the current user's likes (True) or dislikes (False).
        :param search: Filter by search query.
        :param limit: Maximum number of items to return.
        :param offset: Number of items to skip.
        :param random_seed: Keep random ordering stable across pages with the same seed.
        :param order_by: DEPRECATED - use sort_field and sort_direction instead.
        :param provider: Filter by provider instance ID (single string or list).
        :param genre: Filter by genre id(s).
        :param played_only: Filter to only played albums.
        :param album_types: Filter by album types.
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
        extra_query_parts = self._library_filter_parts(extra_query_params, album_types)
        extra_join_parts: list[str] = []
        artist_table_joined = False
        if field == SortField.ARTIST_NAME:
            extra_join_parts.append(
                "JOIN album_artists ON album_artists.album_id = albums.item_id "
                "JOIN artists ON artists.item_id = album_artists.artist_id"
            )
            artist_table_joined = True
        if search and " - " in search:
            # handle combined artist + title search
            artist_str, title_str = search.split(" - ", 1)
            search = None
            title_str = create_safe_string(title_str, True, True)
            artist_str = create_safe_string(artist_str, True, True)
            extra_query_parts.append(
                search_name_match_clause("albums", title_str, "search_title", extra_query_params)
            )
            if not artist_table_joined:
                extra_join_parts.append(
                    "JOIN album_artists ON album_artists.album_id = albums.item_id "
                    "JOIN artists ON artists.item_id = album_artists.artist_id "
                    "AND "
                    + search_name_match_clause(
                        "artists", artist_str, "search_artist", extra_query_params
                    )
                )
                artist_table_joined = True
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

        # Calculate how many more items we need to reach the original limit
        remaining_limit = limit - len(result)

        if search and len(result) < 25 and not offset and remaining_limit > 0:
            # append artist items to result
            search = create_safe_string(search, True, True)
            if not artist_table_joined:
                extra_join_parts.append(
                    "JOIN album_artists ON album_artists.album_id = albums.item_id "
                    "JOIN artists ON artists.item_id = album_artists.artist_id "
                    "AND "
                    + search_name_match_clause(
                        "artists", search, "search_artist", extra_query_params
                    )
                )
            else:
                extra_query_parts.append(
                    search_name_match_clause("artists", search, "search_artist", extra_query_params)
                )
            existing_uris = {item.uri for item in result}

            for album in await self.get_library_items_by_query(
                favorite=favorite,
                search=None,
                limit=remaining_limit,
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
                if album.uri not in existing_uris:
                    result.append(album)
                    # Stop if we've reached the original limit
                    if len(result) >= limit:
                        break
        return result

    async def letter_index(
        self,
        favorite: bool | None = None,
        search: str | None = None,
        provider: str | list[str] | None = None,
        genre: int | list[int] | None = None,
        played_only: bool = False,
        album_types: list[AlbumType] | None = None,
        *,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        reachable_via: list[str] | None = None,
    ) -> list[dict[str, str | int]]:
        """
        Return where each starting letter begins in the in-database albums listing.

        Each entry holds a letter ("A" to "Z", or "#" for anything else) and the offset of
        its first album in ``library_items`` for the same arguments, in listing order.
        Empty when sorted on anything but name or sort name, or when searching.

        :param favorite: Only include the current user's likes (True) or dislikes (False).
        :param search: Filter by search query.
        :param provider: Filter by provider instance ID (single string or list).
        :param genre: Filter by genre id(s).
        :param played_only: Filter to only played albums.
        :param album_types: Filter by album types.
        :param sort_field: Sort field to use.
        :param sort_direction: Sort direction, the field's default when omitted.
        :param reachable_via: Restrict results to items with a provider mapping reachable
            through one of these provider instance ids, see `library_items`.
        """
        query_params: dict[str, Any] = {}
        return await self._library_letter_index(
            self._library_filter_parts(query_params, album_types),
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

    async def library_count(
        self, favorite_only: bool = False, album_types: list[AlbumType] | None = None
    ) -> int:
        """
        Return the number of albums in the library.

        Restricted to the providers the current user is allowed to see when that user
        has a provider filter set.

        :param favorite_only: Only count the albums the current user likes.
        :param album_types: Only count albums of these types.
        """
        query_params: dict[str, Any] = {}
        query_parts = self._library_filter_parts(query_params, album_types)
        return await self._library_count(favorite_only, query_parts, query_params)

    async def remove_item_from_library(self, item_id: str | int, recursive: bool = True) -> None:
        """Delete item from the library(database)."""
        db_id = int(item_id)  # ensure integer
        # recursively also remove album tracks
        for db_track in await self.get_library_album_tracks(db_id):
            if not recursive:
                raise MusicAssistantError("Album still has tracks linked")
            with contextlib.suppress(MediaNotFoundError):
                await self.mass.music.tracks.remove_item_from_library(db_track.item_id)
        # remove the item before its relations so failed analysis cleanup leaves it intact
        await super().remove_item_from_library(item_id)
        # delete entry(s) from albumtracks table
        await self.mass.music.database.delete(DB_TABLE_ALBUM_TRACKS, {"album_id": db_id})
        # delete entry(s) from album artists table
        await self.mass.music.database.delete(DB_TABLE_ALBUM_ARTISTS, {"album_id": db_id})

    async def set_release_group(
        self,
        album_item_id: int,
        release_group_mbid: str,
    ) -> None:
        """
        Persist a MusicBrainz release-group ID on a library album, idempotently.

        :param album_item_id: Library album item_id (database id).
        :param release_group_mbid: MusicBrainz release-group UUID to set.
        """
        if not release_group_mbid:
            return
        try:
            album = await self.get_library_item(album_item_id)
        except MusicAssistantError as err:
            self.logger.debug("set_release_group: cannot load album %s: %s", album_item_id, err)
            return
        # Refuse to overwrite — keeps tag-sourced or already-enriched IDs authoritative.
        if album.get_external_id(ExternalID.MB_RELEASEGROUP):
            self.logger.debug(
                "set_release_group: album %s already has MB_RELEASEGROUP — keeping",
                album_item_id,
            )
            return
        album.add_external_id(ExternalID.MB_RELEASEGROUP, release_group_mbid)
        await self.update_item_in_library(album_item_id, album)
        self.logger.debug(
            "set_release_group: wrote %s onto album %s", release_group_mbid, album_item_id
        )

    async def tracks(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        in_library_only: bool = False,
        search: str | None = None,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
        limit: int | None = 500,
        offset: int = 0,
        favorite: bool | None = None,
        random_seed: int | None = None,
    ) -> list[Track]:
        """
        Return the tracks of an album, searched, sorted and paged.

        The whole album is assembled from the library and the providers once and served
        from the cache for a while; a refresh of the album assembles it anew.

        :param item_id: The album id on the provider, or its library id.
        :param provider_instance_id_or_domain: The provider the id belongs to, or "library".
        :param in_library_only: Only list the tracks that are in the library.
        :param search: Only list the tracks whose name, album name or artist name contains
            this text.
        :param sort_field: Sort field, the disc and track order (TRACK_NUMBER) when omitted.
        :param sort_direction: Sort direction, the field's default when omitted.
        :param limit: Maximum number of tracks to return; 0 returns them all.
        :param offset: Number of tracks to skip.
        :param random_seed: Keep random ordering stable across pages with the same seed.
        :param favorite: Only list the tracks the current user likes (True) or dislikes (False).
        :raises InvalidDataError: When the sort field is not offered for album tracks.
        """
        # an unsupported sort is rejected before the album is assembled
        sort_field, sort_direction = resolve_listing_sort(
            ListingType.ALBUM_TRACKS, sort_field, sort_direction
        )
        # always check if we have a library item for this album (on the user's sources)
        library_album = await self.get_visible_library_item_by_prov_id(
            item_id, provider_instance_id_or_domain
        )
        if not library_album:
            if provider_instance_id_or_domain == "library":
                raise MediaNotFoundError(f"Album {item_id} not found in library")
            tracks = await self._cached_provider_album(item_id, provider_instance_id_or_domain)
        elif selected := self._selected_copy(
            library_album, item_id, provider_instance_id_or_domain
        ):
            tracks = await self._copy_tracks(library_album, selected, in_library_only, favorite)
        else:
            # respect the current user's provider filter (if any) for both the
            # in-library tracks and the live provider fetches
            allowed_providers = self._ensure_provider_filter(None)
            if in_library_only:
                tracks = await self.get_library_album_tracks(
                    library_album.item_id, provider_filter=allowed_providers
                )
            else:
                tracks = await cached_listing(
                    self.mass,
                    ListingType.ALBUM_TRACKS,
                    cast("str", library_album.uri),
                    lambda: self._assemble_album_tracks(library_album, allowed_providers),
                    item_type=Track,
                    narrowed_to=allowed_providers,
                )
        if favorite is not None:
            tracks = [track for track in tracks if track.favorite is favorite]
        return apply_listing(
            tracks,
            ListingType.ALBUM_TRACKS,
            search=search,
            sort_field=sort_field,
            sort_direction=sort_direction,
            limit=limit,
            offset=offset,
            random_seed=random_seed,
        )

    async def playback_listing(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        in_library_only: bool = False,
        sort_field: SortField | None = None,
        sort_direction: SortDirection | None = None,
    ) -> AlbumListing:
        """
        Return the tracks to play for an album, and the entry each of its sources lists for them.

        The tracks are those of the album's tracks listing, in its order. A library album is
        assembled anew from its sources' listings; without listings (an album outside the
        library, or only its library tracks) each track is listed under its own copies.

        :param item_id: The album id on the provider, or its library id.
        :param provider_instance_id_or_domain: The provider the id belongs to, or "library".
        :param in_library_only: Only list the tracks that are in the library.
        :param sort_field: Sort field, the disc and track order (TRACK_NUMBER) when omitted.
        :param sort_direction: Sort direction, the field's default when omitted.
        :raises InvalidDataError: When the sort field is not offered for album tracks.
        """
        # an unsupported sort is rejected before the album is assembled
        sort_field, sort_direction = resolve_listing_sort(
            ListingType.ALBUM_TRACKS, sort_field, sort_direction
        )
        library_album = await self.get_visible_library_item_by_prov_id(
            item_id, provider_instance_id_or_domain
        )
        if library_album and (
            selected := self._selected_copy(library_album, item_id, provider_instance_id_or_domain)
        ):
            tracks = await self._copy_tracks(library_album, selected, in_library_only)
            return AlbumListing(
                tracks=apply_listing(
                    tracks,
                    ListingType.ALBUM_TRACKS,
                    sort_field=sort_field,
                    sort_direction=sort_direction,
                ),
                listed_ids={
                    selected.provider_instance: {
                        cast("str", track.uri): track.item_id for track in tracks
                    }
                },
                selected_instance=selected.provider_instance,
            )
        if library_album and not in_library_only:
            assembled, _ = await self._assemble(library_album, self._ensure_provider_filter(None))
            return replace(
                assembled,
                tracks=apply_listing(
                    assembled.tracks,
                    ListingType.ALBUM_TRACKS,
                    sort_field=sort_field,
                    sort_direction=sort_direction,
                ),
            )
        return mapped_album_listing(
            await self.tracks(
                item_id,
                provider_instance_id_or_domain,
                in_library_only,
                sort_field=sort_field,
                sort_direction=sort_direction,
                limit=None,
            )
        )

    async def provider_album_tracks(self, album: Album) -> list[Track]:
        """
        Return all tracks of an album a provider lists, as the album's tracks listing does.

        The album goes on the tracks its provider lists without one, so it is not looked up
        again.

        :param album: The album, as its provider lists it.
        """
        if await self.get_visible_library_item_by_prov_id(album.item_id, album.provider):
            return await self.tracks(album.item_id, album.provider, limit=None)
        return apply_listing(
            await self._cached_provider_album(album.item_id, album.provider, album),
            ListingType.ALBUM_TRACKS,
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
    ) -> list[Album]:
        """
        Return the versions of an album on all providers, searched, sorted and paged.

        :param item_id: The album id on the provider, or its library id.
        :param provider_instance_id_or_domain: The provider the id belongs to, or "library".
        :param search: Only list the versions whose name or artist name contains this text.
        :param sort_field: Sort field, the order the providers list them in (ORIGINAL) when
            omitted.
        :param sort_direction: Sort direction, the field's default when omitted.
        :param limit: Maximum number of versions to return; 0 returns them all.
        :param offset: Number of versions to skip.
        :param random_seed: Keep random ordering stable across pages with the same seed.
        :raises InvalidDataError: When the sort field is not offered for versions.
        """
        library_album = await self.get_visible_library_item_by_prov_id(
            item_id, provider_instance_id_or_domain
        )

        async def _assemble(provider_id: str) -> Listing[Album]:
            if provider_id == "library" and library_album is not None:
                return await self._assemble_versions(item_id, provider_id, library_album)
            return await self._assemble_versions(item_id, provider_id)

        return await self._versions_listing(
            item_id,
            provider_instance_id_or_domain,
            _assemble,
            merge=lambda versions: self._merge_linked_copies(
                versions, library_album, item_id, provider_instance_id_or_domain
            ),
            search=search,
            sort_field=sort_field,
            sort_direction=sort_direction,
            limit=limit,
            offset=offset,
            random_seed=random_seed,
        )

    async def resolve_musicbrainz_release_group(
        self, release_group_id: str, allow_update_metadata: bool = True
    ) -> Album:
        """
        Return the album a MusicBrainz release group is, on one of the user's music providers.

        The group's likeliest official editions are tried in turn, and the album is the first
        one a music provider has, found through the links MusicBrainz keeps or, failing
        those, by the edition's barcode. An album already in the library is returned as the
        library album.

        :param release_group_id: MusicBrainz release group id.
        :param allow_update_metadata: Whether the album's metadata may be refreshed on the way.
        :raises ProviderUnavailableError: The MusicBrainz provider is not loaded, or the
            album was not found while a music provider was unavailable.
        :raises MediaNotFoundError: None of the user's music providers has the album.
        :raises ResourceTemporarilyUnavailable: The album was not found while a music
            provider or MusicBrainz could not answer.
        :raises RetriesExhausted: As above, after the retries ran out.
        """
        musicbrainz = self.mass.metadata.musicbrainz
        if musicbrainz is None:
            raise ProviderUnavailableError("MusicBrainz is not available")
        # a heavily reissued album has more editions than one page holds, of which the
        # likeliest few are wanted rather than the whole set
        with self._musicbrainz_request():
            editions = [
                release
                for release in await musicbrainz.browse_releases_by_release_group(
                    release_group_id, complete=False
                )
                if release.status == "Official"
            ]
        # the digital editions of one group carry different ids on the providers, so each
        # edition's own links and barcode are tried, never those of the whole group; the
        # editions linked to the user's own services go first, as only those resolve by link
        services = {source.domain for source in self.mass.music.providers if source.available}
        barcode_lookup = any(
            provider.supports_feature(ProviderFeature.ALBUM_BY_EXTERNAL_ID)
            for provider in self.mass.music.providers
        )
        # an edition none of the user's services can be asked for would spend a turn on a
        # MusicBrainz lookup alone, so only the findable ones are tried
        ranked = sorted(
            (
                edition
                for edition in editions
                if _is_findable_edition(edition, services, barcode_lookup)
            ),
            key=lambda edition: _streaming_edition_rank(release_links(edition), services),
        )
        could_not_answer: MusicAssistantError | None = None
        for edition in ranked[:_MAX_EDITION_LOOKUPS]:
            try:
                with self._musicbrainz_request():
                    release = await musicbrainz.get_release_details(edition.id)
            except InvalidDataError as err:
                # a stale edition costs nothing but its turn
                self.logger.debug("Release %s could not be looked up: %s", edition.id, err)
                continue
            try:
                if album := await self._album_of_release(release, allow_update_metadata):
                    return album
            except TEMPORARY_LOOKUP_ERRORS as err:
                # another edition may still be found
                could_not_answer = err
        if could_not_answer is not None:
            raise could_not_answer
        msg = f"Release group {release_group_id} is not available on any music provider"
        raise MediaNotFoundError(
            msg,
            translation_key=self.not_available_translation_key,
            translation_owner=self.translation_owner,
        )

    async def release_group_copies(
        self,
        editions: Sequence[MusicBrainzReleaseLinks],
        sources: Sequence[MusicProvider],
    ) -> set[ProviderMapping]:
        """
        Return the copies of a release group on the given music sources, as MusicBrainz links them.

        One copy per music service; the services themselves are not asked.

        :param editions: The release group's official editions, with their links.
        :param sources: The music sources a copy may be on.
        """
        services = {source.domain for source in sources}
        linked: list[ProviderMapping] = []
        # the editions of one group carry different ids on a service, so each service's copy
        # comes from the likeliest edition that links to it
        for edition in sorted(
            editions, key=lambda edition: _streaming_edition_rank(edition, services)
        ):
            linked += await provider_mappings_from_urls(
                self.mass,
                edition.urls,
                MediaType.ALBUM,
                exclude_domains={mapping.provider_domain for mapping in linked},
            )
        return set(mappings_within_sources(linked, sources))

    async def get_library_album_tracks(
        self,
        item_id: str | int,
        provider_filter: list[str] | None = None,
    ) -> list[Track]:
        """
        Return in-database album tracks for the given database album.

        :param item_id: The library item ID of the album.
        :param provider_filter: Optional provider instance ID(s) to limit the result to.
        """
        db_id = int(item_id)  # ensure integer
        # pass the album id as preferred album so the track_album subquery in the
        # base query returns this album's disc/track numbers for tracks that
        # appear on multiple albums
        return await self.mass.music.tracks.get_library_items_by_query(
            limit=0,
            provider_filter=provider_filter,
            extra_query_parts=[
                f"tracks.item_id IN (SELECT track_id FROM {DB_TABLE_ALBUM_TRACKS} "
                "WHERE album_id = :album_id)"
            ],
            extra_query_params={"album_id": db_id, "preferred_album_id": db_id},
        )

    async def link_album_tracks(
        self,
        album: Album,
        db_tracks: Sequence[Track],
        release: MusicBrainzRelease | None,
        *,
        link_providers: bool = True,
    ) -> None:
        """
        Carry an album's MusicBrainz identity and provider links over to its library tracks.

        The library tracks at a matching position on the release get its recording id and
        ISRCs. A streaming service's tracks take the release's recordings in order across
        discs, whatever their titles, when the library holds as many of its tracks as the
        release has, numbered from 1 on each disc, and the release links the service's album
        or every length is known and agrees. For each provider the album is mapped to but
        one or more of its library tracks are not, the provider's tracklist is matched to the
        library tracks by ISRC or position and the matching provider tracks are linked.

        :param album: The library album.
        :param db_tracks: The album's library tracks.
        :param release: The album's MusicBrainz release, if it was identified.
        :param link_providers: Whether to link the tracks to the album's providers too.
        """
        if not db_tracks:
            return
        # one tracklist per streaming service, its first mapping standing for it; a local
        # server pushes its own track mappings when it syncs, so its tracklist is left alone
        album_mappings: dict[str, ProviderMapping] = {}
        for mapping in sorted(
            album.provider_mappings,
            key=lambda x: (x.provider_domain, x.provider_instance, x.item_id),
        ):
            provider = self.mass.get_provider(
                mapping.provider_instance, provider_type=MusicProvider
            )
            if provider is None or not provider.is_streaming_provider:
                continue
            album_mappings.setdefault(mapping.provider_domain, mapping)
        track_domains = [
            {x.provider_domain for x in track.provider_mappings} for track in db_tracks
        ]
        async with self.mass.music.database.deferred_commit():
            if release is not None:
                merged = await self._link_tracks_to_release(album, db_tracks, release)
                db_tracks = [x for x in db_tracks if x.item_id not in merged]
            if not link_providers:
                return
            for domain, mapping in album_mappings.items():
                if all(domain in domains for domains in track_domains):
                    continue
                await self._link_tracks_to_provider_album(db_tracks, mapping)

    async def add_item_mapping_as_album_to_library(self, item: ItemMapping) -> Album:
        """
        Add an ItemMapping as an Album to the library.

        This is only used in special occasions as is basically adds an album
        to the db without a lot of mandatory data, such as artists.
        """
        album = self.album_from_item_mapping(item)
        return await self.add_item_to_library(album)

    async def match_provider(
        self, db_album: Album, provider: MusicProvider, strict: bool = True
    ) -> list[ProviderMapping]:
        """
        Try to find a match on the given (streaming) provider for a (database) album.

        Links albums of different providers/qualities together. A provider that supports
        barcode lookups is asked for the album by barcode before it is searched. Sparse
        provider search results only rule out a confident non-match; a candidate that
        still looks ambiguous is confirmed against the full provider album, its tracklist
        and, as a last resort, MusicBrainz before its provider mapping is accepted.
        """
        return await self._match_provider(db_album, provider, strict, _BaseTracksMemo())

    async def match_providers(self, db_album: Album) -> None:
        """
        Try to find match on all (streaming) providers for the provided (database) album.

        This is used to link objects of different providers/qualities together.
        """
        if db_album.provider != "library":
            return  # Matching only supported for database items
        if not db_album.artists:
            return  # guard

        # resolve the base tracklist at most once for the whole match operation
        base_tracks_memo = _BaseTracksMemo()
        # try to find match on all providers
        cur_provider_domains = {
            x.provider_domain for x in db_album.provider_mappings if x.available
        }
        # the links MusicBrainz keeps name the album on the other providers outright, so
        # those providers are linked first and only the remaining ones are searched
        if musicbrainz := self._musicbrainz_link_provider():
            cur_provider_domains |= await self._link_musicbrainz_release(db_album, musicbrainz)
        for provider in self.mass.music.providers:
            if provider.domain in cur_provider_domains:
                continue
            if ProviderFeature.SEARCH not in provider.supported_features:
                continue
            if MediaType.ALBUM not in provider.supported_media_types:
                continue
            if not provider.is_streaming_provider:
                # matching on unique providers is pointless as they push (all) their content to MA
                continue
            if match := await self._match_provider(db_album, provider, True, base_tracks_memo):
                # 100% match, we update the db with the additional provider mapping(s)
                await self.add_provider_mappings(db_album.item_id, match)
                cur_provider_domains.add(provider.domain)

    async def link_playable_copy(
        self, album: Album, allowed: Sequence[str] | None, preferred: Sequence[str]
    ) -> bool:
        """
        Link an album its own sources can not play to the same album on another streaming service.

        The other streaming services the playback may use are searched for the album as strictly
        as the library links albums, the playback user's own services first, until one has it.
        Its copy is added to the album's database row, which is created outside the library for
        an album that has none. A service found not to have the album is not searched for it
        again for a week.

        :param album: The album, as its own service lists it or as the library holds it.
        :param allowed: The provider instances that may serve the playback, None for all.
        :param preferred: The provider instances the playback user owns.
        :return: Whether a playable copy was linked.
        """
        if not album.artists:
            return False
        providers = copy_search_providers(
            self.mass.music.providers, MediaType.ALBUM, album.provider_mappings, allowed, preferred
        )
        if await self._link_musicbrainz_copy(album, providers):
            return True
        # resolve the album's tracklist at most once for all the services searched
        base_tracks_memo = _BaseTracksMemo()
        for provider in providers:
            cache_key = f"{album.uri}.{provider.instance_id}"
            if await self.mass.cache.get(
                cache_key,
                provider=self.mass.music.domain,
                category=CACHE_CATEGORY_MISSING_ALBUM_COPIES,
            ):
                continue
            try:
                matches = await self._match_provider(album, provider, True, base_tracks_memo)
            except PROVIDER_FETCH_ERRORS as err:
                # a failed search says nothing about the album, so it is not remembered
                self.logger.log(
                    provider_fetch_log_level(err),
                    "Could not search %s for album %s: %s",
                    provider.name,
                    album.name,
                    err,
                )
                continue
            if any(mapping.available for mapping in matches):
                stored = await self.store_found_copies(album, matches)
                if any(mapping.available for mapping in stored):
                    self.logger.debug("Linked album %s to %s", album.name, provider.name)
                    return True
            await self.mass.cache.set(
                cache_key,
                True,
                expiration=MISSING_ALBUM_COPY_CACHE_EXPIRATION,
                provider=self.mass.music.domain,
                category=CACHE_CATEGORY_MISSING_ALBUM_COPIES,
            )
        return False

    def album_from_item_mapping(self, item: ItemMapping) -> Album:
        """Create an Album object from an ItemMapping object."""
        # a library item mapping references an item already in the library, which has no
        # mapping to itself, so only a resolvable provider yields a real provider mapping
        provider_mappings: list[dict[str, Any]] = []
        if prov := self.mass.get_provider(item.provider):
            provider_mappings.append(
                {
                    "item_id": item.item_id,
                    "provider_domain": prov.domain,
                    "provider_instance": prov.instance_id,
                    "available": item.available,
                }
            )
        return Album.from_dict({**item.to_dict(), "provider_mappings": provider_mappings})

    async def _add_library_item(self, item: Album, overwrite_existing: bool = False) -> int:
        """Add a new record to the database."""
        if not isinstance(item, Album):  # TODO: Remove this once the codebase is fully typed
            msg = "Not a valid Album object (ItemMapping can not be added to db)"  # type: ignore[unreachable]
            raise InvalidDataError(msg)
        db_id = await self.mass.music.database.insert(
            self.db_table,
            {
                "name": item.name,
                "sort_name": item.sort_name,
                "version": item.version,
                "album_type": item.album_type,
                "year": item.year,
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
        await self._set_album_artists(db_id, item.artists)
        self.logger.debug("added %s to database (id: %s)", item.name, db_id)
        return db_id

    async def _update_library_item(
        self, item_id: str | int, update: Album, overwrite: bool = False
    ) -> None:
        """Update existing record in the database."""
        db_id = int(item_id)  # ensure integer
        cur_item = await self.get_library_item(db_id)
        metadata = metadata_for_update(
            cur_item.metadata,
            update.metadata,
            overwrite,
            cur_item.provider_mappings,
            update.provider_mappings,
        )
        if getattr(update, "album_type", AlbumType.UNKNOWN) != AlbumType.UNKNOWN:
            album_type = update.album_type
        else:
            album_type = cur_item.album_type
        cur_item.external_ids.update(update.external_ids)
        name = update.name if overwrite else cur_item.name
        sort_name = update.sort_name if overwrite else cur_item.sort_name or update.sort_name
        await self.mass.music.database.update(
            self.db_table,
            {"item_id": db_id},
            {
                "name": name,
                "sort_name": sort_name,
                "version": (update.version or cur_item.version)
                if overwrite
                else (cur_item.version or update.version),
                "year": (update.year or cur_item.year)
                if overwrite
                else (cur_item.year or update.year),
                "album_type": album_type.value,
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
        # set album artist(s)
        artists = update.artists if overwrite else cur_item.artists + update.artists
        await self._set_album_artists(db_id, artists, overwrite=overwrite)
        self.logger.debug("updated %s in database: (id %s)", update.name, db_id)

    async def _get_provider_album_tracks(
        self, item_id: str, provider_instance_id_or_domain: str
    ) -> list[Track]:
        """Return album tracks for the given provider album id."""
        if prov := self.mass.music.get_visible_provider(provider_instance_id_or_domain):
            prov = cast("MusicProvider", prov)
            return await prov.get_album_tracks(item_id)
        return []

    async def _cached_provider_album(
        self,
        item_id: str,
        provider_instance_id_or_domain: str,
        album: Album | None = None,
        *,
        strict: bool = False,
    ) -> list[Track]:
        """
        Return the tracks of a provider album, served from the cache.

        :param item_id: The album id on the provider.
        :param provider_instance_id_or_domain: The provider the id belongs to.
        :param album: The album, when the caller holds it already.
        :param strict: Only accept the specified account.
        """
        # resolved once and then pinned, so the tracks and the album they are backfilled
        # from come from the same (visible) account even if it drops mid-request
        provider = self.mass.music.resolve_visible_provider(provider_instance_id_or_domain, strict)
        return await cached_listing(
            self.mass,
            ListingType.ALBUM_TRACKS,
            create_uri(MediaType.ALBUM, provider.instance_id, item_id),
            lambda: self._list_provider_album(item_id, provider.instance_id, album),
            item_type=Track,
        )

    async def _list_provider_album(
        self, item_id: str, provider_instance_id: str, album: Album | None = None
    ) -> Listing[Track]:
        """
        Return the tracks of an album that is not in the library, as the provider lists them.

        :param item_id: The album id on the provider.
        :param provider_instance_id: The provider instance to list the album from.
        :param album: The album, when the caller holds it already.
        """
        # the pinned account dropping before the fill is raised, not kept as an empty listing
        prov = cast(
            "MusicProvider", self.mass.music.resolve_visible_provider(provider_instance_id, True)
        )
        album_tracks = await prov.get_album_tracks(item_id)
        await self._backfill_album_on_tracks(album_tracks, item_id, provider_instance_id, album)
        return Listing(album_tracks)

    async def _assemble_album_tracks(
        self, library_album: Album, allowed_providers: list[str] | None
    ) -> Listing[Track]:
        """
        Return the tracks of a library album: its library tracks plus what its providers add.

        :param library_album: The library album.
        :param allowed_providers: The provider instances the listing is limited to, if any.
        """
        assembled, complete = await self._assemble(library_album, allowed_providers)
        return Listing(assembled.tracks, complete=complete)

    async def _assemble(
        self, library_album: Album, allowed_providers: list[str] | None
    ) -> tuple[AlbumListing, bool]:
        """
        Assemble a library album from its library tracks and its providers' listings.

        A failing provider lookup leaves the listing incomplete, and is only raised when it
        leaves nothing to play; a source that is not loaded leaves it incomplete as well.
        A library track without a copy on a streaming service yet is linked to the matching
        track in that service's listing.

        :param library_album: The library album.
        :param allowed_providers: The provider instances the listing is limited to, if any.
        :return: The tracks with the entry each source lists for them, and whether every
            source answered.
        """
        db_items = await self.get_library_album_tracks(
            library_album.item_id, provider_filter=allowed_providers
        )
        # return all (unique) items from all providers
        # because we are returning the items from all providers combined,
        # we need to make sure that we don't return duplicates
        listings: list[tuple[str, list[Track]]] = []
        lookup_error: Exception | None = None
        unanswered = False
        fetched: set[tuple[str, str]] = set()
        for provider_mapping in library_album.provider_mappings:
            if not provider_mapping.available or (
                allowed_providers is not None
                and provider_mapping.provider_instance not in allowed_providers
            ):
                continue
            # an unavailable mapped instance hands the lookup to another (visible) account
            # of the service, which would list the album a second time over
            own_instance = self.mass.music.get_visible_provider(provider_mapping.provider_instance)
            # a source that is not loaded (yet) answers nothing, so the listing is not kept
            unanswered = unanswered or own_instance is None
            own_lookup = (
                own_instance is not None
                and own_instance.instance_id == provider_mapping.provider_instance
            )
            served_by = (
                own_instance.instance_id if own_instance else provider_mapping.provider_instance
            )
            listing = (served_by, provider_mapping.item_id)
            if listing in fetched:
                continue
            fetched.add(listing)
            try:
                provider_tracks = await self._get_provider_album_tracks(
                    provider_mapping.item_id, provider_mapping.provider_instance
                )
            except PROVIDER_FETCH_ERRORS as err:
                # one failing provider must not take the whole album down: the tracks
                # from the library and the other providers are still playable
                lookup_error = err
                if own_lookup and isinstance(err, MediaNotFoundError):
                    await self.mass.music.mark_provider_mapping_unavailable(
                        library_album, provider_mapping
                    )
                self.logger.log(
                    provider_fetch_log_level(err),
                    "Unable to fetch tracks for album %s from provider %s: %s",
                    library_album.name,
                    provider_mapping.provider_instance,
                    err,
                )
                continue
            listings.append((served_by, provider_tracks))
        for db_track, source in album_track_backfills(
            db_items, [provider_tracks for _, provider_tracks in listings]
        ):
            await self._set_album_track(
                db_id=int(library_album.item_id),
                db_track_id=int(db_track.item_id),
                track=source,
            )
            db_track.disc_number = source.disc_number
            db_track.disc_subtitle = source.disc_subtitle
            db_track.track_number = source.track_number
        # a local server pushes its own track mappings when it syncs, so only a streaming
        # service's listing links the library tracks to its copies
        for served_by, provider_tracks in listings:
            provider = self.mass.get_provider(served_by, provider_type=MusicProvider)
            if provider is not None and provider.is_streaming_provider:
                await self._link_provider_tracks(db_items, provider.domain, provider_tracks)
        assembled = album_listing(db_items, listings)
        # a reference to the album, which carries no user's favorite state
        album_mapping = ItemMapping.from_item(library_album)
        for track in assembled.tracks:
            if track.provider != "library":
                track.album = album_mapping
        # a source's own entry of a track plays in its place when that source plays the album
        for own_entries in assembled.own_entries.values():
            for entry in own_entries.values():
                entry.album = album_mapping
        if lookup_error is not None and not any(track.available for track in assembled.tracks):
            # nothing could be played at all, so surface the reason instead of an empty list
            raise lookup_error
        return assembled, lookup_error is None and not unanswered

    @staticmethod
    def _has_linked_copies(album: Album) -> bool:
        """Offer copy selection for saved albums, leaving automatic matches alone."""
        return len(album.provider_mappings) > 1 and (
            album.favorite is True or any(m.in_library for m in album.provider_mappings)
        )

    def _selected_copy(self, album: Album, item_id: str, provider: str) -> ProviderMapping | None:
        """Recognize an exact account link to a library album with multiple copies."""
        if provider == "library" or not self._has_linked_copies(album):
            return None
        for mapping in album.provider_mappings:
            if mapping.provider_instance == provider and mapping.item_id == item_id:
                self.mass.music.resolve_visible_provider(provider, strict=True)
                if not mapping.available:
                    raise MediaNotFoundError(f"Album {item_id} is unavailable on {provider}")
                return mapping
        return None

    @staticmethod
    def _copy_album(album: Album, mapping: ProviderMapping) -> Album:
        """Give a linked album its provider identity without changing the library item."""
        return replace(
            album,
            provider=mapping.provider_instance,
            item_id=mapping.item_id,
            uri=None,
            provider_mappings={mapping},
        )

    def _merge_linked_copies(
        self, versions: list[Album], album: Album | None, item_id: str, provider: str
    ) -> list[Album]:
        """Include each visible linked copy once, except the one already open."""
        if album is None or not self._has_linked_copies(album):
            return versions
        allowed = visible_playback_sources(self.mass, get_current_user())
        copies = {
            (mapping.provider_instance, mapping.item_id): mapping
            for mapping in album.provider_mappings
            if mapping.available
            and (allowed is None or mapping.provider_instance in allowed)
            and self.mass.music.get_visible_provider(mapping.provider_instance, strict=True)
        }
        linked = [
            self._copy_album(album, copies[key])
            for key in sorted(copies)
            if len(copies) > 1 and key != (provider, item_id)
        ]
        return linked + [
            version
            for version in versions
            if (version.provider, version.item_id) not in copies
            and not album.provider_mappings.intersection(version.provider_mappings)
        ]

    async def _copy_tracks(
        self,
        album: Album,
        mapping: ProviderMapping,
        in_library_only: bool,
        favorite: bool | None = None,
    ) -> list[Track]:
        """List a linked copy in its own order, applying library filters by exact track id."""
        instance = mapping.provider_instance
        tracks = await self._cached_provider_album(mapping.item_id, instance, strict=True)
        if not in_library_only and favorite is None:
            return tracks
        rows = await self.get_library_album_tracks(album.item_id, provider_filter=[instance])
        favorites = {
            copy.item_id: row.favorite
            for row in rows
            for copy in row.provider_mappings
            if copy.provider_instance == instance
        }
        return [
            replace(track, favorite=favorites.get(track.item_id))
            for track in tracks
            if not in_library_only or track.item_id in favorites
        ]

    async def _assemble_versions(
        self, item_id: str, provider_instance_id_or_domain: str, album: Album | None = None
    ) -> Listing[Album]:
        """Return all versions of an album we can find on all providers."""
        album = album or await self.get_provider_item(item_id, provider_instance_id_or_domain)
        streaming_search_query = (
            f"{album.artists[0].name} - {album.name}" if album.artists else album.name
        )

        async def _find_versions(provider: MusicProvider) -> list[Album]:
            # TODO: filter by artists in db for non-streaming providers
            search_query = streaming_search_query if provider.is_streaming_provider else album.name
            versions = [
                prov_item
                for prov_item in await self.search(search_query, provider.instance_id)
                if loose_compare_strings(album.name, prov_item.name)
                and compare_artists(prov_item.artists, album.artists, any_match=True)
                # make sure that the 'base' version is NOT included
                and not album.provider_mappings.intersection(prov_item.provider_mappings)
            ]
            if ProviderFeature.ALBUM_VERSIONS in provider.supported_features:
                # Call the specialized function in addition to searching to
                # handle cases where the provider hasn't merged the album
                # variants
                if mapped_id := next(
                    (
                        p.item_id
                        for p in album.provider_mappings
                        if p.provider_instance == provider.instance_id
                    ),
                    None,
                ):
                    versions.extend(await provider.get_album_versions(mapped_id))
            return versions

        return await self._gather_provider_versions(_find_versions)

    async def _backfill_album_on_tracks(
        self,
        album_tracks: list[Track],
        item_id: str,
        provider_instance: str,
        album: Album | None = None,
    ) -> None:
        """
        Fill in the parent album and its image on provider album tracks that omit them.

        :param album_tracks: The album tracks as listed by the provider.
        :param item_id: The provider album id.
        :param provider_instance: The exact provider instance the album tracks come from.
        :param album: The provider album, when the caller holds it already.
        """
        # some album-track listings omit the parent album and its image; backfill both
        # from the provider album so the queue shows the album name and artwork.
        if not album_tracks or (album_tracks[0].album and album_tracks[0].image):
            return
        prov_album = album
        if prov_album is None or not (prov_album.image or album_tracks[0].image):
            # a held album without the image the tracks lack is looked up after all
            prov_album = await self.get_provider_item(
                item_id, provider_instance, strict_provider_instance=True
            )
        album_mapping = ItemMapping.from_item(prov_album)
        for track in album_tracks:
            if prov_album.image and not track.image:
                track.metadata.add_image(prov_album.image)
            if track.album is None:
                track.album = album_mapping

    async def _verify_musicbrainz_mapping(self, db_item: Album, mapping: ProviderMapping) -> bool:
        """Return True if a linked album exists on the provider, checked for Apple Music only."""
        # MusicBrainz links Apple Music albums per storefront, so a linked album may not
        # exist in the user's storefront; the other providers' catalogs are worldwide
        if mapping.provider_domain != "apple_music":
            return True
        try:
            await self.get_provider_item(
                mapping.item_id, mapping.provider_instance, allow_fallback=False
            )
        except MusicAssistantError, aiohttp.ClientError, TimeoutError:
            return False
        return True

    def _is_musicbrainz_duplicate(self, db_item: Album, holder: Album) -> bool:
        """Return True if the album holding a linked album is not identified as another release."""
        # an identified album is the release whose links are being added
        return bool(db_item.mbid) and holder.mbid in (None, db_item.mbid)

    async def _link_tracks_to_release(
        self, album: Album, db_tracks: Sequence[Track], release: MusicBrainzRelease
    ) -> set[str]:
        """
        Fill the recording ids and ISRCs of a release in on the library tracks at its positions.

        The ISRCs the tracks have that their recordings lack are logged once per release.

        :return: The ids of the library tracks merged away into another one.
        """
        by_position = {
            (medium.position, track.position): track
            for medium in release.media
            for track in medium.tracks
            if track.position and track.recording
        }
        # MagicISRC numbers the tracks of a release across its mediums
        track_numbers = {
            track.id: number for number, track in enumerate(_release_tracks(release), 1)
        }
        in_order = await self._release_tracks_in_order(album, db_tracks, release)
        missing_isrcs: dict[int, str] = {}
        merged: set[str] = set()
        for db_track in db_tracks:
            if db_track.item_id in merged:
                continue
            if (release_track := in_order.get(db_track.item_id)) is None:
                # a digital release stores its single disc as disc 0 or 1
                release_track = by_position.get((db_track.disc_number or 1, db_track.track_number))
                if release_track is None or not _recording_matches_track(release_track, db_track):
                    continue
            if (recording := release_track.recording) is None:
                continue
            if db_track.mbid in (None, recording.id) and (
                missing := sorted(_isrcs(db_track) - _recording_isrcs(recording))
            ):
                # MagicISRC accepts one ISRC per track position
                missing_isrcs[track_numbers[release_track.id]] = missing[0]
            changed = fill_track_from_recording(db_track, recording)
            if not changed and db_track.metadata.last_musicbrainz_lookup is not None:
                continue
            db_track.metadata.last_musicbrainz_lookup = int(time())
            merged |= await self.mass.music.tracks.merge_recording_duplicates(db_track)
            await self.mass.music.tracks.update_item_in_library(db_track.item_id, db_track)
        if missing_isrcs:
            log_once(
                self.logger,
                self._logged_hints,
                ("release_isrcs", release.id),
                logging.DEBUG,
                'Album "%s" has ISRCs MusicBrainz lacks, add them all at once with MagicISRC: %s?%s',
                release.title,
                MAGICISRC_URL,
                urlencode(
                    {
                        "mbid": release.id,
                        **{f"isrc{number}": isrc for number, isrc in sorted(missing_isrcs.items())},
                    }
                ),
            )
        return merged

    async def _release_tracks_in_order(
        self, album: Album, db_tracks: Sequence[Track], release: MusicBrainzRelease
    ) -> dict[str, MusicBrainzTrack]:
        """Return the release track per library track of a service lining up with the release."""
        release_tracks = _release_tracks(release)
        streaming = {
            x.provider_instance
            for track in db_tracks
            for x in track.provider_mappings
            if (
                provider := self.mass.get_provider(
                    x.provider_instance, return_unavailable=True, provider_type=MusicProvider
                )
            )
            and provider.is_streaming_provider
        }
        # a local file carries its own recording id and is numbered as the user tagged it, so
        # a track that is also a local file is left to the title check
        streaming_tracks = [
            track
            for track in db_tracks
            if all(x.provider_instance in streaming for x in track.provider_mappings)
        ]
        domains = {x.provider_domain for track in streaming_tracks for x in track.provider_mappings}
        linked_albums = await _linked_albums(release)
        in_order: dict[str, MusicBrainzTrack] = {}
        for domain in sorted(domains):
            service_tracks = sorted(
                (
                    track
                    for track in streaming_tracks
                    if any(x.provider_domain == domain for x in track.provider_mappings)
                ),
                key=lambda track: (track.disc_number or 1, track.track_number or 0),
            )
            # a service lines up when it has every track of the release, numbered from 1 on each
            # disc, and the release links its album or every length is known and agrees, so
            # their titles need not match
            if len(service_tracks) != len(release_tracks) or not _numbered_from_one(service_tracks):
                continue
            pairs = list(zip(service_tracks, release_tracks, strict=True))
            linked = any(
                (x.provider_domain, x.item_id) in linked_albums
                for x in album.provider_mappings
                if x.provider_domain == domain
            )
            agreeing = [_lengths_agree(release_track, track) for track, release_track in pairs]
            if differing := [
                number for number, agrees in enumerate(agreeing, 1) if agrees is False
            ]:
                log_once(
                    self.logger,
                    self._logged_hints,
                    ("release_lengths", release.id, domain),
                    logging.DEBUG,
                    (
                        'MusicBrainz links album "%s" on %s to release '
                        "https://musicbrainz.org/release/%s, but the lengths of tracks %s (counted "
                        "across discs) differ; if %s plays another version, remove the link from "
                        "the release"
                    )
                    if linked
                    else (
                        'Album "%s" on %s has the track count of MusicBrainz release '
                        "https://musicbrainz.org/release/%s, but the lengths of tracks %s (counted "
                        "across discs) differ; it may be another edition on %s or a wrong length "
                        "on MusicBrainz, compare with another service"
                    ),
                    album.name,
                    domain,
                    release.id,
                    ", ".join(map(str, differing)),
                    domain,
                )
            if not linked and not all(agreeing):
                continue
            for track, release_track in pairs:
                recording = release_track.recording
                # the order alone does not outweigh another recording id the track holds
                if recording and track.mbid in (None, recording.id):
                    in_order.setdefault(track.item_id, release_track)
        return in_order

    async def _link_musicbrainz_release(
        self, db_album: Album, musicbrainz: MusicbrainzProvider
    ) -> set[str]:
        """
        Link a library album to the providers MusicBrainz knows its release on.

        The release group's single official digital edition with the album's track count is
        the same album, so its links are added after the release's own.

        :param db_album: The library album under match.
        :param musicbrainz: The MusicBrainz provider.
        :return: The provider domains linked, for the search to skip.
        """
        resolved: list[MusicBrainzRelease] = []
        db_tracks = await self.get_library_album_tracks(db_album.item_id)
        explicit = is_explicit_album(db_album, db_tracks)

        async def resolve_release() -> MusicBrainzRelease | None:
            if release := await musicbrainz.resolve_release(db_album, explicit=explicit):
                resolved.append(release)
            return release

        async with musicbrainz.aggregate_answer(
            MediaType.ALBUM, musicbrainz.aggregate_evidence(db_album)
        ):
            linked = await self._link_musicbrainz_entity(db_album, resolve_release)
            if resolved and self.mass.provider_proxy.active and db_tracks:
                linked |= await self._link_musicbrainz_entity(
                    db_album,
                    partial(
                        musicbrainz.digital_edition,
                        resolved[0],
                        len(db_tracks),
                        explicit=explicit,
                    ),
                )
        return linked

    async def _link_musicbrainz_copy(
        self, album: Album, providers: Sequence[MusicProvider]
    ) -> bool:
        """
        Link an album to a playable copy on one of the given services, as MusicBrainz links it.

        Only the provider proxy's aggregate and MA's own cache are read, so this adds no
        MusicBrainz request to the wait for the playback.

        :param album: The album, as its own service lists it or as the library holds it.
        :param providers: The streaming services to link a copy on, in the order to try them.
        :return: Whether a playable copy was linked.
        """
        if (
            not providers
            or not self.mass.provider_proxy.active
            or not (musicbrainz := self._musicbrainz_link_provider())
        ):
            return False
        try:
            linked = mappings_within_sources(
                await self._musicbrainz_linked_albums(album, musicbrainz), providers
            )
        except (MusicAssistantError, aiohttp.ClientError, TimeoutError) as err:
            self.logger.debug("Album %s not linked through MusicBrainz: %s", album.name, err)
            return False
        linked_by_instance = {mapping.provider_instance: mapping for mapping in linked}
        for provider in providers:
            if not (mapping := linked_by_instance.get(provider.instance_id)):
                continue
            try:
                prov_album = await self.get_provider_item(
                    mapping.item_id,
                    mapping.provider_instance,
                    allow_fallback=False,
                    strict_provider_instance=True,
                )
            except PROVIDER_FETCH_ERRORS as err:
                self.logger.log(
                    provider_fetch_log_level(err),
                    "Could not fetch album %s from %s: %s",
                    album.name,
                    provider.name,
                    err,
                )
                continue
            if any(copy.available for copy in prov_album.provider_mappings):
                stored = await self.store_found_copies(album, prov_album.provider_mappings)
                if any(copy.available for copy in stored):
                    self.logger.debug(
                        "Linked album %s to %s through MusicBrainz", album.name, provider.name
                    )
                    return True
        return False

    async def _musicbrainz_linked_albums(
        self, album: Album, musicbrainz: MusicbrainzProvider
    ) -> list[ProviderMapping]:
        """
        Return the albums MusicBrainz links an album's release to, from the aggregate only.

        For a library album, the release group's single official digital edition with its
        track count adds the services the release does not link.

        :param album: The album, as its own service lists it or as the library holds it.
        :param musicbrainz: The MusicBrainz provider.
        """
        edition: MusicBrainzBarcodeRelease | None = None
        db_tracks: Sequence[Track] = ()
        if album.provider == "library":
            db_tracks = await self.get_library_album_tracks(album.item_id)
        explicit = is_explicit_album(album, db_tracks)
        async with musicbrainz.aggregate_answer(
            MediaType.ALBUM, musicbrainz.aggregate_evidence(album), aggregate_only=True
        ):
            release = await musicbrainz.resolve_release(
                album, explicit=explicit, aggregate_only=True
            )
            if release is None:
                return []
            if db_tracks:
                edition = await musicbrainz.digital_edition(
                    release, len(db_tracks), explicit=explicit
                )
        linked = await provider_mappings_from_urls(
            self.mass, relation_urls(release.relations), MediaType.ALBUM, exclude_domains=set()
        )
        if edition is not None:
            linked += await provider_mappings_from_urls(
                self.mass,
                relation_urls(edition.relations),
                MediaType.ALBUM,
                exclude_domains={mapping.provider_domain for mapping in linked},
            )
        return linked

    async def _link_tracks_to_provider_album(
        self, db_tracks: Sequence[Track], mapping: ProviderMapping
    ) -> None:
        """Link the tracks of a provider album to the library tracks they are."""
        try:
            provider_tracks = await self._get_provider_album_tracks(
                mapping.item_id, mapping.provider_instance
            )
        except PROVIDER_FETCH_ERRORS as err:
            self.logger.debug(
                "Album tracks unavailable for %s on %s: %s",
                mapping.item_id,
                mapping.provider_instance,
                err,
            )
            return
        await self._link_provider_tracks(db_tracks, mapping.provider_domain, provider_tracks)

    async def _link_provider_tracks(
        self, db_tracks: Sequence[Track], provider_domain: str, provider_tracks: Sequence[Track]
    ) -> None:
        """
        Link each library track without a copy on a provider to the provider's track it is.

        The links are stored and put on the given library tracks as well.

        :param db_tracks: The album's library tracks.
        :param provider_domain: The domain of the provider that lists the provider tracks.
        :param provider_tracks: The provider's tracklist of the album.
        """
        links = [
            (db_track, provider_track)
            for db_track in db_tracks
            if not any(x.provider_domain == provider_domain for x in db_track.provider_mappings)
            and (provider_track := _matching_provider_track(db_track, provider_tracks)) is not None
        ]
        if not links:
            return
        async with self.mass.music.database.deferred_commit():
            for db_track, provider_track in links:
                db_track.provider_mappings.update(
                    await self.mass.music.tracks.add_unclaimed_provider_mappings(
                        db_track.item_id, provider_track.provider_mappings
                    )
                )

    def _library_match_names(self, item: Album | ItemMapping) -> list[str]:
        """Return the normalized album names, with and without a spelled-out retail suffix."""
        base_name = create_safe_string(strip_album_retail_suffix(item.name), True, True)
        return [base_name, *(f"{base_name}{suffix}" for suffix in ALBUM_RETAIL_SUFFIX_KEYS)]

    async def _confirm_library_candidate(self, db_item: Album, item: Album | ItemMapping) -> bool:
        """
        Return True if a library album is the same album as the one being added.

        An edition that cannot be decided on the albums' own metadata is escalated to
        tracklists and MusicBrainz, so an ambiguous album is linked to the album it
        belongs to instead of becoming a second library entry.
        """
        if not isinstance(item, Album):
            return await super()._confirm_library_candidate(db_item, item)
        evidence = compare_album_evidence(db_item, item, strict=True)
        if evidence != AlbumMatchEvidence.INSUFFICIENT:
            return evidence == AlbumMatchEvidence.MATCH
        provider = self.mass.get_provider(item.provider, provider_type=MusicProvider)
        if provider is None or provider.instance_id != item.provider:
            # only the exact provider instance the album came from may be fingerprinted,
            # never a same-domain fallback pointing at a different account/server
            return False
        evidence = await self._resolve_album_evidence(
            db_item, item, provider, True, _BaseTracksMemo()
        )
        return evidence == AlbumMatchEvidence.MATCH

    async def _match_provider(
        self,
        db_album: Album,
        provider: MusicProvider,
        strict: bool,
        base_tracks_memo: _BaseTracksMemo,
    ) -> list[ProviderMapping]:
        """Match one provider by barcode, then by search, and return the confirmed mappings."""
        self.logger.debug("Trying to match album %s on provider %s", db_album.name, provider.name)
        matches: list[ProviderMapping] = []
        if ProviderFeature.ALBUM_BY_EXTERNAL_ID in provider.supported_features:
            matches = await self._match_provider_by_barcode(
                db_album, provider, strict, base_tracks_memo
            )
        # a barcode hit makes the search unnecessary
        search_results: list[Album] = []
        if not matches:
            search_str = (
                f"{db_album.artists[0].name} - {db_album.name}"
                if db_album.artists
                else db_album.name
            )
            search_results = await self.search(
                search_str, provider.instance_id, limit=MATCH_SEARCH_LIMIT
            )
        for search_result_item in search_results:
            if not search_result_item.available:
                continue
            # a sparse search result only rules out a confident non-match; a MATCH or an
            # ambiguous (INSUFFICIENT) candidate is confirmed against the full album below
            if (
                compare_album_evidence(db_album, search_result_item, strict=strict)
                == AlbumMatchEvidence.NO_MATCH
            ):
                continue
            # search results can be simplified objects, so fetch the full provider album
            prov_album = await self.get_provider_item(
                search_result_item.item_id,
                search_result_item.provider,
                fallback=search_result_item,
            )
            evidence = await self._resolve_album_evidence(
                db_album, prov_album, provider, strict, base_tracks_memo
            )
            if evidence == AlbumMatchEvidence.MATCH:
                matches.extend(prov_album.provider_mappings)
        if not matches:
            self.logger.debug(
                "Could not find match for Album %s on provider %s",
                db_album.name,
                provider.name,
            )
        return matches

    async def _match_provider_by_barcode(
        self,
        db_album: Album,
        provider: MusicProvider,
        strict: bool,
        base_tracks_memo: _BaseTracksMemo,
    ) -> list[ProviderMapping]:
        """Return the mappings of the provider album one of the base album's barcodes resolves to."""
        # the order only makes the choice of looked-up barcodes deterministic
        for barcode in sorted(_canonical_album_barcodes(db_album))[:MAX_EXTERNAL_ID_MATCH_LOOKUPS]:
            try:
                prov_album = await provider.get_album_by_external_id(barcode, ExternalID.BARCODE)
                if prov_album is None:
                    continue
                # a lookup result can be a simplified object, so fetch the full provider album
                prov_album = await self.get_provider_item(
                    prov_album.item_id, prov_album.provider, fallback=prov_album
                )
            except EXTERNAL_ID_LOOKUP_ERRORS as err:
                self.logger.debug(
                    "Barcode %s lookup on provider %s failed: %s", barcode, provider.name, err
                )
                continue
            if not prov_album.available:
                continue
            # the queried barcode is the query, not evidence: it is left out of the scored
            # copy so name, artist, year and the tracklist decide, while a second,
            # independently agreeing barcode still counts
            candidate = replace(
                prov_album,
                external_ids={
                    (kind, value)
                    for kind, value in prov_album.external_ids
                    if not (kind == ExternalID.BARCODE and barcode_to_upc(value) == barcode)
                },
            )
            evidence = await self._resolve_album_evidence(
                db_album, candidate, provider, strict, base_tracks_memo
            )
            if evidence == AlbumMatchEvidence.MATCH:
                return list(prov_album.provider_mappings)
        return []

    async def _resolve_external_id(
        self, external_id: str, external_id_type: ExternalID
    ) -> Album | None:
        """
        Return the album an external id names on one of the user's music providers, if any.

        :param external_id: The external identifier.
        :param external_id_type: Type of the identifier.
        :raises ProviderUnavailableError: A MusicBrainz id is asked for while the MusicBrainz
            provider is not loaded.
        :raises MusicAssistantError: One of TEMPORARY_LOOKUP_ERRORS, when the album was not
            found while a music provider or MusicBrainz could not answer.
        """
        if external_id_type == ExternalID.MB_RELEASEGROUP:
            with contextlib.suppress(MediaNotFoundError):
                return await self.resolve_musicbrainz_release_group(
                    external_id, allow_update_metadata=False
                )
            return None
        if external_id_type == ExternalID.MB_ALBUM:
            return await self._album_by_release_id(external_id)
        return await super()._resolve_external_id(external_id, external_id_type)

    async def _album_by_release_id(self, release_id: str) -> Album | None:
        """
        Return the album a MusicBrainz release is on one of the user's music providers, if any.

        The album carries the release's group id, unless it has one of its own.

        :param release_id: MusicBrainz release id.
        :raises ProviderUnavailableError: The MusicBrainz provider is not loaded.
        :raises MusicAssistantError: One of TEMPORARY_LOOKUP_ERRORS, when the album was not
            found while a music provider or MusicBrainz could not answer.
        """
        musicbrainz = self.mass.metadata.musicbrainz
        if musicbrainz is None:
            raise ProviderUnavailableError("MusicBrainz is not available")
        try:
            with self._musicbrainz_request():
                async with musicbrainz.aggregate_answer(
                    MediaType.ALBUM, AggregateEvidence(mbid=release_id), group_listing=False
                ):
                    release = await musicbrainz.get_release_details(release_id)
        except InvalidDataError as err:
            self.logger.debug("Release %s could not be looked up: %s", release_id, err)
            return None
        album = await self._album_of_release(release, allow_update_metadata=False)
        if (
            album
            and release.release_group
            and not album.get_external_id(ExternalID.MB_RELEASEGROUP)
        ):
            # the artist discography finds a stored album by its release group
            album.add_external_id(ExternalID.MB_RELEASEGROUP, release.release_group.id)
        return album

    async def _album_of_release(
        self, release: MusicBrainzRelease, allow_update_metadata: bool
    ) -> Album | None:
        """
        Return the album a MusicBrainz release is on one of the user's music providers, if any.

        The album is found through the links MusicBrainz keeps or, failing those, by the
        release's barcode. An album already in the library is returned as the library album.

        :param release: The MusicBrainz release, with its links, barcode and artist credits.
        :param allow_update_metadata: Whether the album's metadata may be refreshed on the way.
        :raises MusicAssistantError: One of TEMPORARY_LOOKUP_ERRORS, when the album was not
            found while a music provider could not answer.
        """
        could_not_answer: MusicAssistantError | None = None
        linked = await self._linked_provider_mappings(release.relations)
        try:
            if album := await self._first_available_album(
                linked, release.id, allow_update_metadata
            ):
                return album
        except TEMPORARY_LOOKUP_ERRORS as err:
            # a linked provider in trouble is still asked by barcode, as are the others
            could_not_answer = err
        # a barcode lookup asks the providers in turn, so it is spent only when none of the
        # links resolves; a linked provider is asked too, as its link may be stale
        album = await self._album_by_release_barcode(release, allow_update_metadata)
        if album is None and could_not_answer is not None:
            raise could_not_answer
        return album

    async def _album_by_release_barcode(
        self, release: MusicBrainzRelease, allow_update_metadata: bool
    ) -> Album | None:
        """
        Return the album the first music provider has under a release's barcode, if any.

        Only an album that is the release, by title and primary artist, and that its
        provider still serves, counts.

        :param release: The MusicBrainz release, with its barcode and artist credits.
        :param allow_update_metadata: Whether the album's metadata may be refreshed on the way.
        :raises MusicAssistantError: One of TEMPORARY_LOOKUP_ERRORS, when the album was not
            found while a music provider could not answer.
        """
        if not release.barcode or not is_valid_barcode(release.barcode):
            return None
        # a barcode gets reused, and a provider answers with the first album carrying it
        return await self._provider_item_by_external_id(
            barcode_to_upc(release.barcode),
            ExternalID.BARCODE,
            accept=lambda album: release_matches_album(release, album),
            fetch=lambda album: self._first_available_album(
                list(album.provider_mappings), release.id, allow_update_metadata
            ),
        )

    async def _first_available_album(
        self,
        candidates: Sequence[ProviderMapping],
        release_id: str,
        allow_update_metadata: bool,
    ) -> Album | None:
        """
        Return the first candidate its provider still serves as an album, if any.

        :param candidates: The albums on the user's music sources, in the order to try them.
        :param release_id: MusicBrainz id of the release the candidates are, for the log.
        :param allow_update_metadata: Whether the album's metadata may be refreshed on the way.
        :raises MusicAssistantError: One of TEMPORARY_LOOKUP_ERRORS, when no candidate is
            served while a music provider could not answer.
        """
        could_not_answer: MusicAssistantError | None = None
        for candidate in candidates:
            try:
                library_album = await self.get_library_item_by_prov_id(
                    candidate.item_id, candidate.provider_instance
                )
                # a copy its provider no longer had is asked for again
                if library_album and _copy_available(library_album, candidate):
                    return await self.get(
                        library_album.item_id,
                        "library",
                        allow_update_metadata=allow_update_metadata,
                    )
                # the candidate names one of the user's own sources, so an unavailable one
                # must not fall back to another account of the same service
                return await self.get_provider_item(
                    candidate.item_id,
                    candidate.provider_instance,
                    allow_fallback=False,
                    strict_provider_instance=True,
                )
            except EXTERNAL_ID_LOOKUP_ERRORS as err:
                self.logger.debug(
                    "Release %s is not available as album %s on %s: %s",
                    release_id,
                    candidate.item_id,
                    candidate.provider_instance,
                    err,
                )
                provider = self.mass.get_provider(
                    candidate.provider_instance, return_unavailable=True
                )
                source = provider.name if provider else candidate.provider_instance
                if unanswered := self._unanswered_lookup_error(err, source):
                    could_not_answer = unanswered
        if could_not_answer is not None:
            raise could_not_answer
        return None

    async def _resolve_album_evidence(
        self,
        db_album: Album,
        prov_album: Album,
        provider: MusicProvider,
        strict: bool,
        base_tracks_memo: _BaseTracksMemo,
    ) -> AlbumMatchEvidence:
        """
        Return the match evidence for a fully-fetched provider album.

        An ambiguous album is escalated to ordered track fingerprints and, only if those
        stay inconclusive, to MusicBrainz; a mapping is accepted only on a MATCH.

        :param provider: The exact provider instance the candidate album was matched on;
            its tracklist is fetched directly so a same-domain fallback can never
            fingerprint the candidate against a different account/server.
        """
        evidence = compare_album_evidence(db_album, prov_album, strict=strict)
        if evidence != AlbumMatchEvidence.INSUFFICIENT:
            return evidence
        # ambiguous metadata: resolve conservatively with ordered track fingerprints
        base_tracks = await self._resolve_base_album_tracks(db_album, base_tracks_memo)
        try:
            compare_tracks = await provider.get_album_tracks(prov_album.item_id)
        except PROVIDER_FETCH_ERRORS as err:
            # the candidate tracklist is unavailable: treat it as absent and let MusicBrainz decide
            self.logger.debug(
                "Album tracks unavailable for %s on %s: %s",
                prov_album.item_id,
                provider.instance_id,
                err,
            )
            compare_tracks = []
        evidence = compare_album_evidence(
            db_album,
            prov_album,
            strict=strict,
            base_tracks=base_tracks,
            compare_tracks=compare_tracks,
        )
        if evidence != AlbumMatchEvidence.INSUFFICIENT:
            return evidence
        # tracklists could not resolve it either: consult MusicBrainz as a last resort
        return await self._musicbrainz_album_evidence(db_album, prov_album)

    async def _resolve_base_album_tracks(
        self, db_album: Album, base_tracks_memo: _BaseTracksMemo
    ) -> list[Track] | None:
        """Return the memoized base tracklist, resolving it once on first use."""
        if not base_tracks_memo.resolved:
            base_tracks_memo.tracks = await self._load_base_album_tracks(db_album)
            base_tracks_memo.resolved = True
        return base_tracks_memo.tracks

    async def _load_base_album_tracks(self, db_album: Album) -> list[Track] | None:
        """
        Return a complete, ordered base tracklist to fingerprint against.

        Iterates the album's existing provider mappings in a deterministic order and
        returns the first loaded provider's full tracklist whose disc/track positions can
        be trusted. A provider-sourced tracklist is used rather than the stored library
        tracks because those can be an incomplete subset (individually added tracks), and
        an incomplete base would make a track-count difference look like a real conflict.
        """
        for mapping in sorted(
            db_album.provider_mappings,
            key=lambda mapping: (
                mapping.provider_domain,
                mapping.provider_instance,
                mapping.item_id,
            ),
        ):
            if not mapping.available:
                continue
            provider = self.mass.get_provider(mapping.provider_instance, return_unavailable=True)
            if (
                provider is None
                or provider.instance_id != mapping.provider_instance
                or not provider.available
            ):
                # only trust the exact, currently-available provider instance and never a
                # same-domain fallback pointing at a different account/server
                continue
            try:
                provider_tracks = await self._get_provider_album_tracks(
                    mapping.item_id, mapping.provider_instance
                )
            except PROVIDER_FETCH_ERRORS as err:
                # this mapping's tracklist is unavailable: try the next existing mapping
                self.logger.debug(
                    "Base album tracks unavailable for %s on %s: %s",
                    mapping.item_id,
                    mapping.provider_instance,
                    err,
                )
                continue
            if album_tracks_have_positions(provider_tracks):
                return provider_tracks
        return None

    async def _musicbrainz_album_evidence(
        self, base_album: Album, compare_album: Album
    ) -> AlbumMatchEvidence:
        """
        Return album match evidence from MusicBrainz release identity, or abstain.

        A barcode that resolves unambiguously to a single specific MusicBrainz release on
        both albums is strong positive evidence; barcodes belonging to entirely different
        release groups are negative. A barcode resolving to several releases, a shared
        release group alone, an unresolved barcode or a lookup failure abstains
        (INSUFFICIENT) rather than guessing.
        """
        base_barcodes = _canonical_album_barcodes(base_album)
        compare_barcodes = _canonical_album_barcodes(compare_album)
        if not base_barcodes or not compare_barcodes:
            return AlbumMatchEvidence.INSUFFICIENT
        musicbrainz = self.mass.metadata.musicbrainz
        if musicbrainz is None:
            return AlbumMatchEvidence.INSUFFICIENT
        releases_by_barcode: dict[str, list[MusicBrainzBarcodeRelease]] = {}
        try:
            for barcode in sorted(base_barcodes | compare_barcodes):
                releases_by_barcode[barcode] = await musicbrainz.get_releases_by_barcode(barcode)
        except _MUSICBRAINZ_LOOKUP_ERRORS as err:
            self.logger.debug(
                "MusicBrainz barcode lookup failed while matching album %s: %s",
                base_album.name,
                err,
            )
            return AlbumMatchEvidence.INSUFFICIENT
        base_release_ids = _unambiguous_release_ids(base_barcodes, releases_by_barcode)
        compare_release_ids = _unambiguous_release_ids(compare_barcodes, releases_by_barcode)
        if base_release_ids & compare_release_ids:
            # both albums carry a barcode that names the same single specific release
            return AlbumMatchEvidence.MATCH
        if not all(releases_by_barcode[barcode] for barcode in base_barcodes | compare_barcodes):
            # an unresolved barcode leaves the release-group sets incomplete, so a disjoint
            # comparison could wrongly reject regional equivalents: abstain instead
            return AlbumMatchEvidence.INSUFFICIENT
        base_group_ids = _release_group_ids(base_barcodes, releases_by_barcode)
        compare_group_ids = _release_group_ids(compare_barcodes, releases_by_barcode)
        if base_group_ids.isdisjoint(compare_group_ids):
            # the barcodes belong to entirely different release groups: different albums
            return AlbumMatchEvidence.NO_MATCH
        # a shared release group alone (or an ambiguous barcode) never identifies an edition
        return AlbumMatchEvidence.INSUFFICIENT

    async def _set_album_artists(
        self,
        db_id: int,
        artists: Iterable[Artist | ItemMapping],
        overwrite: bool = False,
    ) -> None:
        """
        Store Album Artists.

        An empty set of artists never clears the stored rows: an album that lost its
        artists disappears from their discography and is skipped by provider matching.
        """
        await self._set_main_artists(DB_TABLE_ALBUM_ARTISTS, "album_id", db_id, artists, overwrite)

    async def _set_album_track(self, db_id: int, db_track_id: int, track: Track) -> None:
        """Store Album Track info."""
        # write (or update) record in album_tracks table
        await self.mass.music.database.insert_or_replace(
            DB_TABLE_ALBUM_TRACKS,
            {
                "album_id": db_id,
                "track_id": db_track_id,
                "track_number": track.track_number,
                "disc_number": track.disc_number,
                "disc_subtitle": track.disc_subtitle,
            },
        )

    @staticmethod
    def _library_filter_parts(
        query_params: dict[str, Any], album_types: list[AlbumType] | None
    ) -> list[str]:
        """Return the WHERE conditions of the album-specific library listing filters."""
        if not album_types:
            return []
        query_params["album_types"] = [x.value for x in album_types]
        return ["albums.album_type IN :album_types"]

    def _get_sort_sql(self, field: SortField, direction: SortDirection | None) -> str:
        """Return the ORDER BY clause for a sort field, ARTIST_NAME through the artists join."""
        if field == SortField.ARTIST_NAME:
            if direction == SortDirection.DESC:
                return "artists.search_name DESC, year DESC"
            return "artists.search_name ASC, year DESC"
        return super()._get_sort_sql(field, direction)

    def _parse_summary_row(
        self, db_row: Mapping[str, Any], hidden_sources: set[str]
    ) -> AlbumSummary:
        """Parse a raw summary db row into an AlbumSummary object."""
        item = cast("AlbumSummary", super()._parse_summary_row(db_row, hidden_sources))
        item.version = db_row["version"] or ""
        item.year = db_row["year"]
        item.album_type = AlbumType(db_row["album_type"])
        item.artists = self._parse_summary_artist_mappings(db_row)
        return item


def _copy_available(album: Album, copy: ProviderMapping) -> bool:
    """Return whether a library album's copy on a provider is not marked unavailable."""
    return any(
        mapping.available
        for mapping in album.provider_mappings
        if (mapping.provider_instance, mapping.item_id) == (copy.provider_instance, copy.item_id)
    )


def _canonical_album_barcodes(album: Album) -> set[str]:
    """Return an album's valid barcodes in canonical UPC form."""
    return {
        barcode_to_upc(value)
        for external_id_type, value in album.external_ids
        if external_id_type == ExternalID.BARCODE and is_valid_barcode(value)
    }


def _is_findable_edition(
    release: MusicBrainzBarcodeRelease, services: set[str], barcode_lookup: bool
) -> bool:
    """
    Return whether the user's music services can be asked for an edition, by link or by barcode.

    :param release: The edition as the release group browse lists it.
    :param services: The domains of the music services the user may see.
    :param barcode_lookup: Whether any of the user's music services looks albums up by barcode.
    """
    if _linked_services(relation_urls(release.relations)) & services:
        return True
    return barcode_lookup and release.barcode is not None and is_valid_barcode(release.barcode)


def _linked_services(urls: Iterable[str]) -> set[str]:
    """Return the domains of the music services the links of a release point to as an album."""
    return {service for url in urls if (service := share_url_provider(url, MediaType.ALBUM))}


def _streaming_edition_rank(
    edition: MusicBrainzReleaseLinks, services: set[str]
) -> tuple[bool, bool, bool, bool, str]:
    """
    Return the sort key ranking a group's official editions, the one the user's services carry first.

    :param edition: The edition with its links.
    :param services: The domains of the music services the user may see.
    """
    linked = _linked_services(edition.urls)
    return (
        not linked & services,
        not edition.digital,
        not linked,
        edition.country not in ("XW", "XE"),
        edition.date or "9999",
    )


def _unambiguous_release_ids(
    barcodes: set[str], releases_by_barcode: dict[str, list[MusicBrainzBarcodeRelease]]
) -> set[str]:
    """Return release ids that at least one of the barcodes resolves to unambiguously."""
    release_ids: set[str] = set()
    for barcode in barcodes:
        resolved = {release.id for release in releases_by_barcode.get(barcode, [])}
        # only a barcode that maps to exactly one specific release is trustworthy evidence
        if len(resolved) == 1:
            release_ids |= resolved
    return release_ids


def _release_group_ids(
    barcodes: set[str], releases_by_barcode: dict[str, list[MusicBrainzBarcodeRelease]]
) -> set[str]:
    """Return every release-group id the barcodes resolve to."""
    return {
        release.release_group.id
        for barcode in barcodes
        for release in releases_by_barcode.get(barcode, [])
    }


def _release_tracks(release: MusicBrainzRelease) -> list[MusicBrainzTrack]:
    """Return the tracks of a release across its mediums, in order."""
    return [
        track
        for medium in sorted(release.media, key=lambda medium: medium.position)
        for track in medium.tracks
    ]


def _recording_isrcs(recording: MusicBrainzRecording) -> set[str]:
    """Return a MusicBrainz recording's valid ISRCs in canonical form."""
    return {
        normalize_external_id(ExternalID.ISRC, x) for x in recording.isrcs or [] if is_valid_isrc(x)
    }


def _recording_matches_track(release_track: MusicBrainzTrack, track: Track) -> bool:
    """Return whether a release track's recording is the given library track, by title or ISRC."""
    recording = release_track.recording
    if recording is None or _lengths_agree(release_track, track) is False:
        return False
    # a streaming title may name only the movement ("I. Allegro con brio") where MusicBrainz
    # names the work as well, so a shared ISRC identifies the recording too
    return compare_strings(recording.title, track.name, strict=False) or bool(
        _recording_isrcs(recording) & _isrcs(track)
    )


async def _linked_albums(release: MusicBrainzRelease) -> set[tuple[str, str]]:
    """Return the (provider domain, album id) pairs of the streaming albums a release links to."""
    linked: set[tuple[str, str]] = set()
    for url in relation_urls(release.relations):
        if not url.startswith(("http://", "https://")):
            continue
        with contextlib.suppress(InvalidProviderURI, InvalidProviderID):
            media_type, domain, item_id = await parse_uri(url, validate_id=True)
            if media_type == MediaType.ALBUM:
                linked.add((domain, item_id))
    return linked


def _lengths_agree(release_track: MusicBrainzTrack, track: Track) -> bool | None:
    """Return whether a release track's length is a library track's, None when one is unknown."""
    # the length on the release can differ from the recording's, as on a remaster
    length = release_track.length or (release_track.recording and release_track.recording.length)
    if not length or not track.duration:
        return None
    return abs(length / 1000 - track.duration) <= _TRACK_DURATION_TOLERANCE


def _numbered_from_one(tracks: Sequence[Track]) -> bool:
    """Return whether tracks sorted by disc and number are numbered 1 to n on each disc."""
    for _, disc_tracks in groupby(tracks, key=lambda x: x.disc_number or 1):
        numbers = [x.track_number for x in disc_tracks]
        if numbers != list(range(1, len(numbers) + 1)):
            return False
    return True


def _matching_provider_track(db_track: Track, provider_tracks: Sequence[Track]) -> Track | None:
    """Return the provider track that is the given library track: by ISRC, else by position."""
    isrcs = _isrcs(db_track)
    if isrcs:
        # an ISRC is occasionally reused, so the durations must agree as well
        for provider_track in provider_tracks:
            if isrcs & _isrcs(provider_track) and _durations_agree(db_track, provider_track):
                return provider_track
    if not db_track.track_number:
        return None
    # a digital release stores its single disc as disc 0 or 1
    position = (db_track.disc_number or 1, db_track.track_number)
    for provider_track in provider_tracks:
        if db_track.metadata.explicit and provider_track.metadata.explicit is False:
            # the same song on the clean edition; the other way around the services
            # disagree too often on what is explicit to tell the editions apart
            continue
        if (
            (provider_track.disc_number or 1, provider_track.track_number) == position
            and compare_strings(provider_track.name, db_track.name, strict=False)
            and _durations_agree(db_track, provider_track)
        ):
            return provider_track
    return None


def _durations_agree(track: Track, other: Track) -> bool:
    """Return whether two tracks' durations are within tolerance, an unknown duration passing."""
    if not track.duration or not other.duration:
        return True
    return abs(track.duration - other.duration) <= _TRACK_DURATION_TOLERANCE


def _isrcs(track: Track) -> set[str]:
    """Return a track's valid ISRCs in canonical form."""
    return {
        normalize_external_id(ExternalID.ISRC, value)
        for id_type, value in track.external_ids
        if id_type == ExternalID.ISRC and is_valid_isrc(value)
    }
