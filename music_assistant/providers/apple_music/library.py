"""Library management for Apple Music."""

from __future__ import annotations

from contextlib import suppress
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from aiohttp import ClientError
from music_assistant_models.enums import CollectionType, MediaType
from music_assistant_models.errors import MediaNotFoundError, MusicAssistantError
from music_assistant_models.media_items import MediaItemCollection, Track, UniqueList

from music_assistant.controllers.cache import use_cache

from .constants import CACHE_CATEGORY_PURCHASE_ON_SALE, PURCHASE_ON_SALE_CACHE_EXPIRATION
from .helpers.browse import ROOT_PLAYLIST_FOLDER_ID
from .helpers.utils import is_catalog_id, is_library_id, translate_media_type_to_apple_type
from .parsers import parse_album, parse_artist, parse_playlist, parse_track

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterable

    from music_assistant_models.media_items import Album, Artist, MediaItemType, Playlist

    from .provider import AppleMusicProvider

# 100 is the maximum Apple accepts; the heavy includes only cost ~20% latency per page.
_TRACK_PAGE_SIZE = 100

# Detail lookups for weak-mapped library tracks go out in batches of this many ids.
_DETAIL_BATCH_SIZE = 100

# Ratings batch and yield window of the track sync, so a ~100k library is never held at once.
_TRACK_SYNC_WINDOW = 150

# Limit search fallback attempts per window to avoid rate limits/latency when many IDs are deprecated.
_MAX_SEARCH_FALLBACK_PER_WINDOW = 10


class AppleMusicLibraryManager:
    """Manages Apple Music library operations."""

    def __init__(self, provider: AppleMusicProvider) -> None:
        """Initialize library manager."""
        self.provider = provider
        self.mass = provider.mass
        self.domain = provider.domain
        self.instance_id = provider.instance_id
        self.api = provider.api_client
        self.logger = provider.logger

    async def get_library_artists(self) -> AsyncGenerator[Artist]:
        """Retrieve library artists from the provider."""
        endpoint = "me/library/artists"
        for item in await self.api.get_all_items(
            endpoint, include="catalog", extend="editorialNotes,dateAdded"
        ):
            if item and item["id"]:
                artist = cast("Artist", parse_artist(self.provider, item))
                _set_date_added(artist, item)
                yield artist

    async def get_library_albums(self) -> AsyncGenerator[Album]:
        """Retrieve library albums from the provider."""
        endpoint = "me/library/albums"
        album_items = await self.api.get_all_items(
            endpoint,
            media_type=MediaType.ALBUM,
            include="catalog,artists",
            extend="editorialNotes,dateAdded",
        )
        album_catalog_item_ids = [
            item["id"]
            for item in album_items
            if item and item["id"] and not is_library_id(item["id"])
        ]
        album_library_item_ids = [
            item["id"] for item in album_items if item and item["id"] and is_library_id(item["id"])
        ]
        rating_catalog_response = await self.api.get_ratings(
            album_catalog_item_ids, MediaType.ALBUM
        )
        rating_library_response = await self.api.get_ratings(
            album_library_item_ids, MediaType.ALBUM
        )
        for listing_item in album_items:
            if listing_item and listing_item["id"]:
                if (item := await self._with_song_catalog_album(listing_item)) is None:
                    continue
                is_favourite = (
                    rating_catalog_response.get(item["id"])
                    if not is_library_id(item["id"])
                    else rating_library_response.get(item["id"])
                )
                if parsed_album := parse_album(self.provider, item, is_favourite):
                    album = cast("Album", parsed_album)
                    _set_date_added(album, item)
                    yield album

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Retrieve library tracks from the provider."""
        # Enrich and yield in bounded windows so the full library is never held in memory at once.
        catalog_items: dict[str, dict[str, Any]] = {}
        library_only_items: list[dict[str, Any]] = []
        # include[songs] nests each catalog song's artists and albums under its catalog relationship
        params: dict[str, Any] = {
            "include": "catalog,albums,artists",
            "include[songs]": "artists,albums",
            "extend": "dateAdded",
        }
        async for item in self.api.iter_all_items(
            "me/library/songs", page_size=_TRACK_PAGE_SIZE, media_type=MediaType.TRACK, **params
        ):
            catalog_id = item.get("attributes", {}).get("playParams", {}).get("catalogId")
            if not catalog_id:
                library_only_items.append(item)
            else:
                catalog_items[catalog_id] = item
            if len(catalog_items) >= _TRACK_SYNC_WINDOW:
                async for track in self._flush_catalog_tracks(catalog_items):
                    yield track
                catalog_items = {}
            if len(library_only_items) >= _TRACK_SYNC_WINDOW:
                async for track in self._flush_library_only_tracks(library_only_items):
                    yield track
                library_only_items = []
        async for track in self._flush_catalog_tracks(catalog_items):
            yield track
        async for track in self._flush_library_only_tracks(library_only_items):
            yield track

    async def get_library_playlists(self) -> AsyncGenerator[Playlist]:
        """Retrieve playlists from the provider."""
        folders = await self._get_playlist_folders()
        endpoint = "me/library/playlists"
        playlist_items = await self.api.get_all_items(endpoint, extend="dateAdded")
        playlist_library_item_ids = [
            item["id"]
            for item in playlist_items
            if item and item["id"] and is_library_id(item["id"])
        ]
        rating_library_response = await self.api.get_ratings(
            playlist_library_item_ids, MediaType.PLAYLIST
        )
        for item in playlist_items:
            is_favourite = rating_library_response.get(item["id"])
            # Fetch catalog metadata, but keep library ID for write operations.
            if item["attributes"]["hasCatalog"]:
                playlist = await self.provider.media_manager.get_playlist(
                    item["attributes"]["playParams"]["globalId"],
                    is_favourite,
                    can_edit_hint=item["attributes"].get("canEdit"),
                    library_id_override=item["id"] if is_library_id(item["id"]) else None,
                )
                # The catalog resource has no dateAdded, so carry it over from the listing row.
                _set_date_added(playlist, item)
                playlist.metadata.collections = folders.get(item["id"])
                yield playlist
            elif item and item["id"]:
                playlist = parse_playlist(self.provider, item, is_favourite)
                _set_date_added(playlist, item)
                playlist.metadata.collections = folders.get(item["id"])
                yield playlist

    async def get_sync_marker(self, media_type: MediaType) -> str:
        """
        Return a marker that changes when the library artists, albums or tracks change.

        :param media_type: The media type to get the marker for.
        """
        if media_type == MediaType.TRACK:
            response = await self.api.get_data("me/library/songs", limit=1, sort="-dateAdded")
            first = (response.get("data") or [{}])[0]
            return f"{response['meta']['total']}|{first.get('id', '')}"
        if media_type not in (MediaType.ARTIST, MediaType.ALBUM):
            raise NotImplementedError(f"No sync marker for {media_type.value}")
        response = await self.api.get_data(f"me/library/{media_type.value}s", limit=1)
        marker = str(response["meta"]["total"])
        if media_type == MediaType.ARTIST:
            return marker
        return f"{marker}|{await self._get_recently_added_marker()}"

    async def get_favourites_marker(self) -> str:
        """Return a marker that changes when a song is rated in any Apple Music app."""
        playlists = await self.api.get_all_items("me/library/playlists")
        # the favourites playlist has a localised name and no fixed id, so take every playlist
        # like it; the purchased music playlist also matches but rarely moves
        return ",".join(
            sorted(
                f"{item['id']}={item['attributes'].get('lastModifiedDate', '')}"
                for item in playlists
                if not item["attributes"].get("canEdit")
                and not item["attributes"].get("hasCatalog")
            )
        )

    async def refresh_favourites(self, media_type: MediaType) -> None:
        """
        Record the current Apple Music ratings of the library tracks or albums of this provider.

        :param media_type: MediaType.TRACK or MediaType.ALBUM.
        """
        controller = (
            self.mass.music.tracks if media_type == MediaType.TRACK else self.mass.music.albums
        )
        db_ids: dict[str, int] = {}
        async for item in controller.iter_library_items_by_prov_id(self.instance_id):
            for mapping in item.provider_mappings:
                if mapping.provider_instance == self.instance_id and mapping.in_library:
                    db_ids[mapping.item_id] = int(item.item_id)
        library_ids = [item_id for item_id in db_ids if is_library_id(item_id)]
        catalog_ids = [item_id for item_id in db_ids if not is_library_id(item_id)]
        ratings = await self.api.get_ratings(catalog_ids, media_type)
        ratings.update(await self.api.get_ratings(library_ids, media_type))
        for prov_item_id, favorite in ratings.items():
            await self.mass.music.favorites.record_from_provider(
                self.instance_id, media_type, db_ids[prov_item_id], favorite
            )

    async def library_add(self, item: MediaItemType) -> None:
        """Add item to library."""
        if item.media_type == MediaType.ARTIST:
            # The POST /v1/me/library endpoint does not support ids[artists];
            # artists appear in the library implicitly via their albums/songs.
            self.logger.debug(
                "Skipping library_add for artist %s: Apple Music does not support "
                "adding artists directly via the API.",
                item.name,
            )
            return
        item_type = translate_media_type_to_apple_type(item.media_type)
        kwargs = {f"ids[{item_type}]": item.item_id}
        await self.api.post_data("me/library", **kwargs)

    async def library_remove(self, prov_item_id: str, media_type: MediaType) -> None:
        """Remove item from library."""
        self.logger.debug(
            "Deleting items from your library is not yet supported by the Apple Music API. "
            "Skipping deletion of %s - %s.",
            media_type,
            prov_item_id,
        )

    async def add_playlist_tracks(self, prov_playlist_id: str, prov_track_ids: list[str]) -> None:
        """Add track(s) to playlist."""
        endpoint = f"me/library/playlists/{prov_playlist_id}/tracks"
        data = {
            "data": [
                {
                    "id": track_id,
                    "type": "library-songs" if is_library_id(track_id) else "songs",
                }
                for track_id in prov_track_ids
            ]
        }
        await self.api.post_data(endpoint, data=data)

    async def remove_playlist_tracks(
        self, prov_playlist_id: str, positions_to_remove: tuple[int, ...]
    ) -> None:
        """Remove track(s) from playlist."""
        message = (
            "Removing tracks from playlists is not supported by the Apple Music "
            "API. Make sure to delete them using the Apple Music app."
        )
        raise MusicAssistantError(message)

    async def set_favorite(
        self, prov_item_id: str, media_type: MediaType, favorite: bool | None
    ) -> None:
        """
        Set the favorite status of an item.

        :param prov_item_id: The Apple Music item id to rate.
        :param media_type: Media type of the item.
        :param favorite: True to rate it up, False to rate it down, None to drop the rating.
        """
        item_type = translate_media_type_to_apple_type(media_type)
        if is_catalog_id(prov_item_id):
            endpoint = f"me/ratings/{item_type}/{prov_item_id}"
        else:
            endpoint = f"me/ratings/library-{item_type}/{prov_item_id}"
        if favorite is None:
            # an item that was never rated has no rating to delete
            with suppress(MediaNotFoundError):
                await self.api.delete_data(endpoint)
            return
        data = {
            "type": "ratings",
            "attributes": {"value": 1 if favorite else -1},
        }
        await self.api.put_data(endpoint, data=data)

    async def mark_purchases_on_sale(self, tracks: Iterable[tuple[dict[str, Any], Track]]) -> None:
        """
        Mark the purchases among the given tracks available when Apple still sells them.

        A purchase parses as unavailable, as its metadata cannot tell whether Apple still
        sells it. Purchases whose lookup fails stay unavailable for now.

        :param tracks: Library-song items as Apple lists them, each with its parsed track.
        """
        purchases = [
            (purchased_id, track) for item, track in tracks if (purchased_id := _purchased_id(item))
        ]
        if not purchases:
            return
        on_sale = await self._get_purchases_on_sale({purchased_id for purchased_id, _ in purchases})
        for purchased_id, track in purchases:
            if purchased_id not in on_sale:
                continue
            for mapping in track.provider_mappings:
                if mapping.provider_instance == self.instance_id:
                    mapping.available = True

    async def _get_playlist_folders(self) -> dict[str, UniqueList[MediaItemCollection]]:
        """
        Return the folder of each library playlist by its id, empty for one at the top level.

        A playlist that was not found is left out, so its stored folder is kept.
        """
        result: dict[str, UniqueList[MediaItemCollection]] = {}
        # a playlist does not name its folder, so list each folder, by its id and titles
        pending: dict[str, list[str]] = {ROOT_PLAYLIST_FOLDER_ID: []}
        try:
            while pending:
                folder_id, titles = pending.popitem()
                children = await self.api.get_all_items(
                    f"me/library/playlist-folders/{folder_id}/children"
                )
                for sequence, child in enumerate(children, start=1):
                    if child.get("type") == "library-playlist-folders":
                        name = (child.get("attributes") or {}).get("name") or "Folder"
                        pending[child["id"]] = [*titles, name]
                        continue
                    collections = result.setdefault(child["id"], UniqueList())
                    if titles:
                        *parents, title = titles
                        collections.append(
                            MediaItemCollection(
                                title=title,
                                collection_type=CollectionType.FOLDER,
                                parents=parents,
                                provider_instance=self.instance_id,
                                sequence=sequence,
                            )
                        )
        except (MusicAssistantError, ClientError) as err:
            self.logger.warning("Could not read all playlist folders: %s", err)
        return result

    async def _flush_catalog_tracks(
        self, library_items_by_catalog_id: dict[str, dict[str, Any]]
    ) -> AsyncGenerator[Track]:
        """Parse one window of catalog-backed library tracks from their catalog song and yield them."""
        if not library_items_by_catalog_id:
            return
        catalog_ids = list(library_items_by_catalog_id)
        rating_response = await self.api.get_ratings(catalog_ids, MediaType.TRACK)
        returned_catalog_ids: set[str] = set()
        for catalog_id, listing_item in library_items_by_catalog_id.items():
            catalog_songs = listing_item.get("relationships", {}).get("catalog", {}).get("data")
            if not catalog_songs:
                # Apple leaves the catalog relationship empty for a withdrawn catalog id
                continue
            returned_catalog_ids.add(catalog_id)
            is_favourite = rating_response.get(catalog_id)
            parsed_track = parse_track(self.provider, catalog_songs[0], is_favourite)
            # the catalog resource has no dateAdded, so carry it over from the library row
            _set_date_added(parsed_track, listing_item)
            if self._track_has_weak_album_mapping(parsed_track):
                parsed_library_track = parse_track(self.provider, listing_item, is_favourite)
                if parsed_library_track.album and not self._track_has_weak_album_mapping(
                    parsed_library_track
                ):
                    parsed_track.album = parsed_library_track.album
            yield parsed_track
        # Handle deprecated catalog IDs: search replacement with per-window limit
        search_attempts = 0
        for missing_catalog_id in (cid for cid in catalog_ids if cid not in returned_catalog_ids):
            if library_item := library_items_by_catalog_id.get(missing_catalog_id):
                library_item_id = library_item.get("id")
                is_favourite = rating_response.get(missing_catalog_id)

                # Limit search attempts per window to avoid API rate limits
                if search_attempts >= _MAX_SEARCH_FALLBACK_PER_WINDOW:
                    # Mark remaining as unavailable without attempting search
                    parsed_track = parse_track(self.provider, library_item, is_favourite)
                    for mapping in parsed_track.provider_mappings:
                        if mapping.provider_instance == self.provider.instance_id:
                            mapping.available = False
                    self.logger.debug(
                        "Skipping search fallback for %s (reached window limit of %d searches)",
                        library_item_id,
                        _MAX_SEARCH_FALLBACK_PER_WINDOW,
                    )
                    yield parsed_track
                    continue

                search_attempts += 1

                # Try to find current catalog version via search
                replacement_track = await self._try_search_replacement_for_deprecated_track(
                    library_item, is_favourite
                )

                if replacement_track:
                    # the search result is a fresh catalog track with no dateAdded of its own
                    _set_date_added(replacement_track, library_item)
                    yield replacement_track
                else:
                    # No replacement found - yield library-only track but mark unavailable
                    # (these often have corrupt streams from Apple's deprecated catalog versions)
                    parsed_track = parse_track(self.provider, library_item, is_favourite)
                    for mapping in parsed_track.provider_mappings:
                        if mapping.provider_instance == self.provider.instance_id:
                            mapping.available = False
                    self.logger.debug(
                        "Library track %s references deprecated catalog ID %s - marked unavailable",
                        library_item_id,
                        missing_catalog_id,
                    )
                    yield parsed_track

    async def _try_search_replacement_for_deprecated_track(
        self, library_item: dict[str, Any], is_favourite: bool | None
    ) -> Track | None:
        """
        Try to find a current catalog version for a deprecated library track via search.

        Returns the replacement track if found, None otherwise.
        """
        attributes = library_item.get("attributes", {})
        track_name = attributes.get("name")
        artist_name = attributes.get("artistName")
        album_name = attributes.get("albumName")

        if not track_name or not artist_name:
            return None

        # Search for track: "Artist Track"
        search_query = f"{artist_name} {track_name}"
        try:
            search_results = await self.provider.media_manager.search(
                search_query, [MediaType.TRACK], limit=10
            )

            if not search_results.tracks:
                return None

            # Try to find exact match (case-insensitive)
            track_name_lower = track_name.lower()
            artist_name_lower = artist_name.lower()
            album_name_lower = album_name.lower() if album_name else None

            for track in search_results.tracks:
                # Skip ItemMapping entries (only interested in full Track objects)
                if not isinstance(track, Track):
                    continue

                # Check track name match
                if track.name.lower() != track_name_lower:
                    continue

                # Check artist match
                if not any(a.name.lower() == artist_name_lower for a in track.artists):
                    continue

                # If we have album info, require album match
                if album_name_lower:
                    if not track.album or track.album.name.lower() != album_name_lower:
                        # Album mismatch or missing - might be a different version/remaster
                        continue

                # Found a match! Update favorite status and return
                track.favorite = is_favourite
                self.logger.debug(
                    "Found replacement catalog track %s for deprecated library track %s",
                    track.item_id,
                    library_item.get("id"),
                )
                return track

            return None

        except Exception as err:
            self.logger.debug(
                "Search fallback failed for track '%s' by '%s': %s",
                track_name,
                artist_name,
                err,
                exc_info=True,
            )
            return None

    async def _flush_library_only_tracks(
        self, library_only_items: list[dict[str, Any]]
    ) -> AsyncGenerator[Track]:
        """Enrich one window of library-only tracks (no catalog id) and yield them."""
        if not library_only_items:
            return
        library_ids = [item["id"] for item in library_only_items if item and item["id"]]
        rating_response = await self.api.get_ratings(library_ids, MediaType.TRACK)
        parsed_tracks = [
            (item, parse_track(self.provider, item, rating_response.get(item["id"])))
            for item in library_only_items
        ]
        details = await self._fetch_library_song_details(
            [
                item["id"]
                for item, track in parsed_tracks
                if self._track_has_weak_album_mapping(track)
            ]
        )
        tracks: list[tuple[dict[str, Any], Track]] = []
        for item, parsed_track in parsed_tracks:
            if (detail := details.get(item["id"])) is None:
                tracks.append((item, parsed_track))
                continue
            track = self._apply_album_detail(
                item, parsed_track, detail, rating_response.get(item["id"])
            )
            # the detail fetch replaces the track wholesale, so re-apply dateAdded from the
            # listing row, which is the object that actually owns it
            _set_date_added(track, item)
            tracks.append((item, track))
        await self.mark_purchases_on_sale(tracks)
        for _, track in tracks:
            yield track

    async def _get_purchases_on_sale(self, purchased_ids: set[str]) -> set[str]:
        """Return the purchase adam ids among purchased_ids that Apple still sells."""
        on_sale: set[str] = set()
        unknown: list[str] = []
        for purchased_id in sorted(purchased_ids):
            cached = await self.mass.cache.get(
                purchased_id, provider=self.instance_id, category=CACHE_CATEGORY_PURCHASE_ON_SALE
            )
            if cached is None:
                unknown.append(purchased_id)
            elif cached:
                on_sale.add(purchased_id)
        endpoint = f"catalog/{self.provider.storefront}/songs"
        for offset in range(0, len(unknown), _DETAIL_BATCH_SIZE):
            batch = unknown[offset : offset + _DETAIL_BATCH_SIZE]
            try:
                response = await self.api.get_data(endpoint, ids=",".join(batch))
            except MediaNotFoundError:
                # Apple answers 404 when it sells none of them
                found: set[str] = set()
            except MusicAssistantError as err:
                # not cached, so the next listing asks again
                self.logger.debug("Unable to look up %s purchases: %s", len(batch), err)
                continue
            else:
                found = {item["id"] for item in response.get("data", [])}
            on_sale |= found
            for purchased_id in batch:
                await self.mass.cache.set(
                    purchased_id,
                    purchased_id in found,
                    expiration=PURCHASE_ON_SALE_CACHE_EXPIRATION,
                    provider=self.instance_id,
                    category=CACHE_CATEGORY_PURCHASE_ON_SALE,
                )
        return on_sale

    async def _fetch_library_song_details(
        self, library_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        """Return the detailed library-song items for the given ids, keyed by id."""
        details: dict[str, dict[str, Any]] = {}
        for offset in range(0, len(library_ids), _DETAIL_BATCH_SIZE):
            batch = library_ids[offset : offset + _DETAIL_BATCH_SIZE]
            try:
                response = await self.api.get_data(
                    "me/library/songs", ids=",".join(batch), include="catalog,albums,artists"
                )
            except MusicAssistantError as err:
                # the listing parse stays usable, so a failed batch only costs album detail
                self.logger.warning(
                    "Unable to fetch library song details for %s tracks: %s", len(batch), err
                )
                continue
            details.update(
                {item["id"]: item for item in response.get("data", []) if item.get("id")}
            )
        return details

    async def _with_song_catalog_album(self, item: dict[str, Any]) -> dict[str, Any] | None:
        """Return the album linked to its songs' catalog album, or None when nothing is playable."""
        album_catalog = item.get("relationships", {}).get("catalog", {}).get("data")
        if item.get("type") != "library-albums" or album_catalog:
            return item
        try:
            catalog_albums = await self._get_song_catalog_albums(item["id"])
        except MusicAssistantError as err:
            self.logger.debug("Unable to check the songs of library album %s: %s", item["id"], err)
            return item
        if catalog_albums is None:
            # Apple keeps listing these, but there is nothing left on them to play
            self.logger.debug(
                "Skipping library album %s: all its songs point at withdrawn catalog ids",
                item["id"],
            )
            return None
        if not catalog_albums:
            return item
        # without it the bare listing row duplicates the catalog album the songs sync onto
        catalog = {"data": catalog_albums}
        return {**item, "relationships": {**item.get("relationships", {}), "catalog": catalog}}

    @use_cache(3600 * 24 * 7)
    async def _get_song_catalog_albums(self, album_id: str) -> list[dict[str, Any]] | None:
        """Return the catalog album its songs share, [] to keep the listing row, None to skip it."""
        has_songs = False
        catalog_albums: dict[str, dict[str, Any]] = {}
        # include[songs] nests each catalog song's album under its catalog relationship
        params: dict[str, Any] = {"include": "catalog", "include[songs]": "albums"}
        async for song in self.api.iter_all_items(f"me/library/albums/{album_id}/tracks", **params):
            has_songs = True
            # uploads never had a catalog version, so only a catalog id that no longer
            # resolves marks a song as withdrawn
            if not song.get("attributes", {}).get("playParams", {}).get("catalogId"):
                return []
            song_catalog = song.get("relationships", {}).get("catalog", {}).get("data")
            if not song_catalog:
                continue
            song_albums = song_catalog[0].get("relationships", {}).get("albums", {}).get("data")
            if not song_albums:
                return []
            catalog_albums[song_albums[0]["id"]] = song_albums[0]
        if has_songs and not catalog_albums:
            return None
        return list(catalog_albums.values()) if len(catalog_albums) == 1 else []

    async def _get_recently_added_marker(self) -> str:
        """Return the id and date added of the most recently added library album or playlist."""
        response = await self.api.get_data("me/library/recently-added", limit=1)
        first = (response.get("data") or [{}])[0]
        return f"{first.get('id', '')}|{first.get('attributes', {}).get('dateAdded', '')}"

    def _track_has_weak_album_mapping(self, track: Track) -> bool:
        """Return True for missing or name-only album mapping."""
        if not track.album:
            return True
        album_item_id = track.album.item_id
        return (
            album_item_id == track.album.name
            and not is_library_id(album_item_id)
            and not is_catalog_id(album_item_id)
        )

    def _apply_album_detail(
        self,
        item: dict[str, Any],
        parsed_track: Track,
        detail: dict[str, Any],
        is_favourite: bool | None,
    ) -> Track:
        """Return the detail-based track when it resolves the album the listing lacked."""
        detailed_track = parse_track(self.provider, detail, is_favourite)
        if self._track_has_weak_album_mapping(detailed_track):
            # Keep detail album fallback if list had no album.
            if not parsed_track.album and detailed_track.album:
                return detailed_track
            self.logger.debug(
                "Library song %s still has no resolvable album mapping after detail fetch",
                item["id"],
            )
            return parsed_track
        return detailed_track


def _set_date_added(media_item: MediaItemType, item: dict[str, Any]) -> None:
    """Set date_added from a library listing row's dateAdded attribute, if Apple included it."""
    with suppress(AttributeError, TypeError, ValueError):
        if added := (item.get("attributes") or {}).get("dateAdded"):
            # the DB only persists whole-second precision, so truncate here to avoid
            # every sync seeing a (sub-second) mismatch and flagging the item as changed
            media_item.date_added = datetime.fromisoformat(added).replace(microsecond=0)


def _purchased_id(item: dict[str, Any]) -> str | None:
    """Return the purchase adam id of a library-song item, or None if it is not a purchase."""
    play_params = (item.get("attributes") or {}).get("playParams") or {}
    if play_params.get("catalogId"):
        return None
    return cast("str | None", play_params.get("purchasedId"))
