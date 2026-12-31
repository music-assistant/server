"""Media retrieval operations for Tidal."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from aiohttp.client_exceptions import ClientError
from music_assistant_models.enums import ExternalID, MediaType
from music_assistant_models.errors import (
    MediaNotFoundError,
)
from music_assistant_models.media_items import SearchResults

from music_assistant.helpers.external_ids import (
    barcode_to_upc,
    is_valid_barcode,
    is_valid_isrc,
    normalize_external_id,
)
from music_assistant.models.music_provider import ARTIST_ALBUMS_LIMIT, ARTIST_TRACKS_LIMIT

from .constants import FAVORITE_TRACKS_PLAYLIST_ID, PAGES_MIX, PLAYLISTS, SKIPPABLE_ITEM_ERRORS
from .parsers import (
    parse_favorite_tracks_playlist,
    parse_playlist,
    parse_track,
)
from .parsers_v2 import (
    _parse_items,
    _parse_or_skip,
)
from .parsers_v2 import (
    parse_album as parse_album_v2,
)
from .parsers_v2 import (
    parse_artist as parse_artist_v2,
)
from .parsers_v2 import (
    parse_playlist as parse_playlist_v2,
)
from .parsers_v2 import (
    parse_track as parse_track_v2,
)
from .quality_variants import (
    Variant,
    album_variant_key,
    group_quality_variants,
    split_atmos_edition,
    track_variant_key,
)

if TYPE_CHECKING:
    from music_assistant_models.media_items import Album, Artist, Playlist, Track

    from .jsonapi import JsonApiDocument
    from .provider import TidalProvider


SEARCH_MEDIA_TYPES = frozenset(
    {MediaType.TRACK, MediaType.ALBUM, MediaType.ARTIST, MediaType.PLAYLIST}
)


class TidalMediaManager:
    """Handles retrieval of media items from Tidal."""

    def __init__(self, provider: TidalProvider):
        """Initialize media retriever."""
        self.provider = provider
        self.api = provider.api
        self.logger = provider.logger

    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 5
    ) -> SearchResults:
        """Perform search on Tidal."""
        results = SearchResults()
        wanted = set(media_types)

        # Build the includes for the requested types only, keeping under the
        # official API's include cap. Track album covers are included so track
        # results carry artwork; album artist names and playlist owners only fit
        # when not every type is requested.
        enrich = not wanted >= SEARCH_MEDIA_TYPES
        includes: list[str] = []
        if MediaType.TRACK in wanted:
            includes += ["tracks.artists", "tracks.albums.coverArt"]
        if MediaType.ALBUM in wanted:
            includes.append("albums.coverArt")
            if enrich:
                includes.append("albums.artists")
        if MediaType.ARTIST in wanted:
            includes.append("artists.profileArt")
        if MediaType.PLAYLIST in wanted:
            includes.append("playlists.coverArt")
            if enrich:
                includes.append("playlists.owners")
        if not includes:
            return results

        # Since spec 1.10.101 search is a collection endpoint taking the query as
        # a filter and returning exactly one searchResults resource (with an
        # opaque id); the old /searchResults/{query} path 400s.
        doc = await self.api.get_jsonapi(
            "searchResults", params={"filter[query]": search_query}, include=includes
        )
        if not doc.data_list:
            return results
        data = doc.data_list[0]

        # Slice the resources before parsing so we only parse up to `limit` items.
        if MediaType.TRACK in wanted:
            results.tracks = [
                track
                for res in doc.related(data, "tracks")[:limit]
                if (track := _parse_or_skip(parse_track_v2, self.provider, doc, res)) is not None
            ]
        if MediaType.ALBUM in wanted:
            results.albums = [
                album
                for res in doc.related(data, "albums")[:limit]
                if (album := _parse_or_skip(parse_album_v2, self.provider, doc, res)) is not None
            ]
        if MediaType.ARTIST in wanted:
            results.artists = [
                artist
                for res in doc.related(data, "artists")[:limit]
                if (artist := _parse_or_skip(parse_artist_v2, self.provider, doc, res)) is not None
            ]
        if MediaType.PLAYLIST in wanted:
            results.playlists = [
                playlist
                for res in doc.related(data, "playlists")[:limit]
                if (playlist := _parse_or_skip(parse_playlist_v2, self.provider, doc, res))
                is not None
            ]
        return results

    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Get artist details."""
        try:
            doc = await self.api.get_jsonapi(
                f"artists/{prov_artist_id}", include=["profileArt", "biography"]
            )
            return parse_artist_v2(self.provider, doc, doc.data)
        except (ClientError, KeyError, ValueError) as err:
            raise MediaNotFoundError(f"Artist {prov_artist_id} not found") from err

    async def get_album(self, prov_album_id: str) -> Album:
        """Get album details."""
        try:
            doc = await self.api.get_jsonapi(
                f"albums/{prov_album_id}", include=["artists", "coverArt", "genres"]
            )
            return parse_album_v2(self.provider, doc, doc.data)
        except (ClientError, KeyError, ValueError) as err:
            raise MediaNotFoundError(f"Album {prov_album_id} not found") from err

    async def get_track_id_by_isrc(self, isrc: str) -> str | None:
        """Return the id of the preferred Tidal track carrying the given (canonical) ISRC."""
        # The filter endpoint returns a page of matches with no page-size control,
        # so only the id of the first (preferred) match is taken here.
        doc = await self.api.get_jsonapi("tracks", params={"filter[isrc]": isrc})
        return str(doc.data_list[0]["id"]) if doc.data_list else None

    async def get_track_by_external_id(
        self, external_id: str, external_id_type: ExternalID
    ) -> Track | None:
        """Retrieve a track by ISRC."""
        if external_id_type != ExternalID.ISRC or not is_valid_isrc(external_id):
            return None
        isrc = normalize_external_id(ExternalID.ISRC, external_id)
        track_id = await self.get_track_id_by_isrc(isrc)
        return await self.provider.get_track(track_id) if track_id else None

    async def get_album_by_external_id(
        self, external_id: str, external_id_type: ExternalID
    ) -> Album | None:
        """Retrieve an album by barcode (UPC/EAN)."""
        if external_id_type != ExternalID.BARCODE or not is_valid_barcode(external_id):
            return None
        doc = await self.api.get_jsonapi(
            "albums", params={"filter[barcodeId]": barcode_to_upc(external_id)}
        )
        if not doc.data_list:
            return None
        return await self.provider.get_album(str(doc.data_list[0]["id"]))

    async def get_track(self, prov_track_id: str) -> Track:
        """Get track details."""
        try:
            # The album cover is resolved via the albums.coverArt include so the
            # track carries an image, matching the unofficial API's behaviour.
            doc = await self.api.get_jsonapi(
                f"tracks/{prov_track_id}",
                include=["artists", "albums", "albums.coverArt", "genres", "credits", "lyrics"],
            )
            track = parse_track_v2(self.provider, doc, doc.data)
        except (ClientError, KeyError, ValueError) as err:
            raise MediaNotFoundError(f"Track {prov_track_id} not found") from err

        # Lyrics arrive via the "lyrics" include, so no extra API call is needed.
        # The resource can carry plain text ("text"), time-synced LRC ("lrcText"),
        # or both. It may also be absent if the track has no lyrics.
        if lyrics := doc.related_one(doc.data, "lyrics"):
            attributes = lyrics.get("attributes") or {}
            if attributes.get("technicalStatus") in (None, "OK"):
                if plain := attributes.get("text"):
                    track.metadata.lyrics = plain
                if synced := attributes.get("lrcText"):
                    track.metadata.lrc_lyrics = synced

        return track

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Get playlist details."""
        if prov_playlist_id == FAVORITE_TRACKS_PLAYLIST_ID:
            return parse_favorite_tracks_playlist(self.provider)

        if prov_playlist_id.startswith("mix_"):
            return await self._get_mix_details(prov_playlist_id[4:])

        try:
            data = await self.api.get(f"{PLAYLISTS}/{prov_playlist_id}")
            return parse_playlist(self.provider, data)
        except MediaNotFoundError:
            return await self._get_mix_details(prov_playlist_id)
        except (ClientError, KeyError, ValueError) as err:
            raise MediaNotFoundError(f"Playlist {prov_playlist_id} not found") from err

    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """Get album tracks."""
        tracks: list[Track] = []
        # Tidal numbers album items across the whole album rather than per
        # volume, so each volume is offset by the last number before it.
        # A volume that already restarts its numbering is kept as is.
        volume_number: int | None = None
        last_number = volume_offset = 0
        async for doc in self.api.paginate_jsonapi(
            f"albums/{prov_album_id}/relationships/items",
            include=["items.artists", "items.albums.coverArt"],
            replace_media="items",
        ):
            for item in doc.data_list:
                item_meta = item.get("meta") or {}
                item_number = item_meta.get("trackNumber", 0) or 0
                # an item without a number keeps 0 and leaves the volume's numbering alone
                if item_number:
                    if item_meta.get("volumeNumber") != volume_number:
                        volume_number = item_meta.get("volumeNumber")
                        volume_offset = last_number if item_number > last_number else 0
                    last_number = item_number
                # The items relationship is mixed-type: an album's music
                # videos appear here too, and parsing one as a track would
                # yield an id that 404s on playback and shift trackNumber.
                if item.get("type") != "tracks":
                    continue
                if not (resource := doc.resolve(item)):
                    continue
                if (track := _parse_or_skip(parse_track_v2, self.provider, doc, resource)) is None:
                    continue
                track.track_number = item_number - volume_offset if item_number else 0
                track.disc_number = item_meta.get("volumeNumber", 0) or 0
                tracks.append(track)
        return tracks

    async def get_artist_albums(self, prov_artist_id: str) -> list[Album]:
        """Get artist albums."""
        # Tidal lists an album once per quality tier; keep one per album.
        pages: list[JsonApiDocument] = []
        groups: list[list[Variant]] = []
        async for doc in self.api.paginate_jsonapi(
            f"artists/{prov_artist_id}/relationships/albums",
            include=["albums.artists", "albums.coverArt"],
            replace_media="albums",
        ):
            pages.append(doc)
            groups = group_quality_variants(pages, album_variant_key)
            if len(groups) >= ARTIST_ALBUMS_LIMIT:
                break
        return await _parse_groups(parse_album_v2, self.provider, groups[:ARTIST_ALBUMS_LIMIT])

    async def get_artist_tracks(self, prov_artist_id: str) -> list[Track]:
        """Get artist tracks."""
        pages: list[JsonApiDocument] = []
        groups: list[list[Variant]] = []
        async for doc in self.api.paginate_jsonapi(
            f"artists/{prov_artist_id}/relationships/tracks",
            params={"collapseBy": "FINGERPRINT"},
            include=["tracks.artists", "tracks.albums.coverArt"],
            replace_media="tracks",
        ):
            pages.append(doc)
            groups = group_quality_variants(pages, track_variant_key)
            if len(groups) >= ARTIST_TRACKS_LIMIT:
                break
        return await _parse_groups(parse_track_v2, self.provider, groups[:ARTIST_TRACKS_LIMIT])

    async def get_artist_toptracks(self, prov_artist_id: str) -> list[Track]:
        """Get artist top tracks."""
        # Top tracks are a bounded, ranked list: the first page is enough.
        doc = await self.api.get_jsonapi(
            f"artists/{prov_artist_id}/relationships/tracks",
            params={"collapseBy": "FINGERPRINT"},
            include=["tracks.artists", "tracks.albums.coverArt"],
            replace_media="tracks",
        )
        groups = group_quality_variants([doc], track_variant_key)
        return await _parse_groups(parse_track_v2, self.provider, groups)

    async def get_similar_tracks(self, prov_track_id: str, limit: int = 25) -> list[Track]:
        """Get similar tracks."""
        # Similar tracks are a bounded, ranked list: the first page is enough.
        doc = await self.api.get_jsonapi(
            f"tracks/{prov_track_id}/relationships/similarTracks",
            include=["similarTracks.artists", "similarTracks.albums.coverArt"],
            replace_media="similarTracks",
        )
        return _parse_items(parse_track_v2, self.provider, doc)[:limit]

    async def get_similar_artists(self, prov_artist_id: str, limit: int = 25) -> list[Artist]:
        """Get similar artists."""
        # Similar artists are a bounded, ranked list: the first page is enough.
        doc = await self.api.get_jsonapi(
            f"artists/{prov_artist_id}/relationships/similarArtists",
            include=["similarArtists.profileArt"],
        )
        return _parse_items(parse_artist_v2, self.provider, doc)[:limit]

    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Get playlist tracks."""
        page_size = 200
        offset = page * page_size

        if prov_playlist_id == FAVORITE_TRACKS_PLAYLIST_ID:
            return await self._get_favorite_tracks(offset)

        if prov_playlist_id.startswith("mix_"):
            return await self._get_mix_tracks(prov_playlist_id[4:], page_size, offset)

        try:
            data = await self.api.get(
                f"{PLAYLISTS}/{prov_playlist_id}/tracks",
                params={"limit": page_size, "offset": offset},
            )
            return self._process_tracks(data.get("items", []), offset)
        except MediaNotFoundError:
            return await self._get_mix_tracks(prov_playlist_id, page_size, offset)

    async def _get_mix_details(self, prov_mix_id: str) -> Playlist:
        """Get details for a Tidal Mix."""
        try:
            tidal_mix = await self._fetch_mix_page(prov_mix_id)
            mix_obj = {
                "id": prov_mix_id,
                "title": tidal_mix.get("title", "Unknown Mix"),
                "updated": tidal_mix.get("lastUpdated", ""),
                "subTitle": tidal_mix.get("subTitle", ""),
                "images": {},
            }
            if module := self._find_mix_module(tidal_mix.get("rows", []), "mix"):
                mix_obj["images"] = (module.get("mix") or {}).get("images", {})
            return parse_playlist(self.provider, mix_obj, is_mix=True)
        except (ClientError, KeyError, ValueError) as err:
            raise MediaNotFoundError(f"Mix {prov_mix_id} not found") from err

    async def _get_favorite_tracks(self, offset: int) -> list[Track]:
        """Get the user's favorite tracks from the official user collection (newest first)."""
        # The official collection is cursor-paginated, which does not map to MA's
        # page-based interface. Walk the whole collection on the first page (cached
        # by get_playlist_tracks) and return nothing for later pages.
        if offset > 0:
            return []
        tracks: list[Track] = []
        async for doc in self.api.paginate_jsonapi(
            "userCollectionTracks/me/relationships/items",
            include=["items.artists", "items.albums.coverArt"],
            # Request the newest-first order explicitly rather than relying on the
            # server default, since the positions below encode it.
            params={"sort": "-addedAt"},
            replace_media="items",
        ):
            for item in doc.data_list:
                if not (resource := doc.resolve(item)):
                    continue
                if (track := _parse_or_skip(parse_track_v2, self.provider, doc, resource)) is None:
                    continue
                track.position = len(tracks) + 1
                tracks.append(track)
                # Feed the stale->live pairs Tidal computed for this read into
                # the churn cache, as the library walk already does.
                self.provider.note_replaced_track(item)
        return tracks

    async def _get_mix_tracks(self, mix_id: str, limit: int, offset: int) -> list[Track]:
        """Get tracks from a mix."""
        try:
            data = await self._fetch_mix_page(mix_id)
            module = self._find_mix_module(data.get("rows", []), "pagedList")
            if not module:
                raise MediaNotFoundError(f"Mix {mix_id} has no tracks")
            all_items = module["pagedList"].get("items", [])
            # The mix feed is not itself paginated, so slice MA's page window in memory.
            paged_items = all_items[offset : offset + limit]
            return self._process_tracks(paged_items, offset)
        except (KeyError, ValueError) as err:
            raise MediaNotFoundError(f"Mix {mix_id} not found") from err

    def _process_tracks(self, items: list[dict[str, Any]], offset: int) -> list[Track]:
        result = []
        for idx, item in enumerate(items, 1):
            try:
                track = parse_track(self.provider, item)
                track.position = offset + idx
                result.append(track)
            except SKIPPABLE_ITEM_ERRORS as err:
                track_data = item.get("item", item) if isinstance(item, dict) else item
                self.logger.warning(
                    "Skipping Tidal track %s: %s",
                    track_data.get("id", "[no id]") if isinstance(track_data, dict) else "[no id]",
                    err,
                    exc_info=err if self.logger.isEnabledFor(logging.DEBUG) else None,
                )
                continue
        return result

    async def _fetch_mix_page(self, mix_id: str) -> dict[str, Any]:
        """
        Fetch the raw pages/mix feed for a mix, cached and shared.

        The single feed carries both the mix header and its track list, so caching it
        here lets get_playlist (details) and get_playlist_tracks share one upstream
        request per mix instead of fetching the same feed twice.
        """
        cache = self.provider.mass.cache
        cache_key = f"mix_page.{mix_id}"
        if (cached := await cache.get(cache_key, provider=self.provider.instance_id)) is not None:
            return cast("dict[str, Any]", cached)
        data = await self.api.get(PAGES_MIX, params={"mixId": mix_id, "deviceType": "BROWSER"})
        # Await the store: details and tracks are read back-to-back on a mix open,
        # and a background write could lose that race and refetch the feed.
        await cache.set(cache_key, data, expiration=3600 * 3, provider=self.provider.instance_id)
        return data

    @staticmethod
    def _find_mix_module(rows: list[dict[str, Any]], key: str) -> dict[str, Any] | None:
        """
        Return the first pages/mix module carrying the given key.

        The mix header (``mix``) and track list (``pagedList``) live in separate rows
        whose order Tidal does not guarantee, so locate them by content rather than by a
        fixed row/module index.
        """
        for row in rows:
            for module in row.get("modules") or []:
                if key in module:
                    return cast("dict[str, Any]", module)
        return None


async def _parse_groups[ItemT](
    parser: Callable[[TidalProvider, JsonApiDocument, dict[str, Any]], ItemT],
    provider: TidalProvider,
    groups: list[list[Variant]],
) -> list[ItemT]:
    """Return the item of each variant group, with Dolby Atmos on followed by its Atmos edition."""
    items: list[ItemT] = []
    for group in groups:
        editions = split_atmos_edition(group) if provider.dolby_atmos_enabled else [group]
        for edition in editions:
            if (item := _parse_first_variant(parser, provider, edition)) is not None:
                items.append(item)
        await asyncio.sleep(0)  # yield to eventloop
    return items


def _parse_first_variant[ItemT](
    parser: Callable[[TidalProvider, JsonApiDocument, dict[str, Any]], ItemT],
    provider: TidalProvider,
    group: list[Variant],
) -> ItemT | None:
    """Return the first candidate of a variant group that parses, or None."""
    for doc, resource in group:
        if (item := _parse_or_skip(parser, provider, doc, resource)) is not None:
            return item
    return None
