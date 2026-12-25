"""Zvuk Music provider implementation."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import aiohttp
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import (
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
    ProviderUnavailableError,
    ResourceTemporarilyUnavailable,
)
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaItemMetadata,
    MediaItemType,
    Playlist,
    RecommendationFolder,
    SearchResults,
    Track,
    UniqueList,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import CONF_ENTRY_UNOFFICIAL_PROVIDER
from music_assistant.controllers.cache import use_cache
from music_assistant.helpers.playlists import move_playlist_block
from music_assistant.models.music_provider import MusicProvider

from .api_client import ZvukMusicClient
from .constants import (
    CONF_QUALITY,
    CONF_TOKEN,
    DEFAULT_LIMIT,
    PLAYLIST_TRACKS_PAGE_SIZE,
    QUALITY_HIGH,
    QUALITY_LOSSLESS,
    SYNTHESIS_PLAYLIST_IDS,
)
from .parsers import parse_album, parse_artist, parse_playlist, parse_track

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Sequence


class ZvukMusicProvider(MusicProvider):
    """Implementation of a Zvuk Music MusicProvider."""

    _client: ZvukMusicClient | None = None

    @property
    def client(self) -> ZvukMusicClient:
        """Return the Zvuk Music client."""
        if self._client is None:
            raise ProviderUnavailableError("Provider not initialized")
        return self._client

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to configure this provider."""
        return (
            CONF_ENTRY_UNOFFICIAL_PROVIDER,
            ConfigEntry(
                key=CONF_QUALITY,
                type=ConfigEntryType.STRING,
                options=[
                    ConfigValueOption(QUALITY_HIGH),
                    ConfigValueOption(QUALITY_LOSSLESS),
                ],
                default_value=QUALITY_HIGH,
            ),
        )

    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        token = self.get_setup_value(CONF_TOKEN)
        if not token:
            raise LoginFailed("No Zvuk Music token provided")

        self.logger.debug("Initializing Zvuk Music provider client")
        self._client = ZvukMusicClient(str(token), logger=self.logger.getChild("api"))
        await self._client.connect()
        self.logger.info("Successfully connected to Zvuk Music")

    async def unload(self, is_removed: bool = False) -> None:
        """
        Handle unload/close of the provider.

        :param is_removed: Whether the provider is being removed.
        """
        if self._client:
            await self._client.disconnect()
        self._client = None
        await super().unload(is_removed)

    def get_item_mapping(self, media_type: MediaType | str, key: str, name: str) -> ItemMapping:
        """
        Create a generic item mapping.

        :param media_type: The media type.
        :param key: The item ID.
        :param name: The item name.
        :return: An ItemMapping instance.
        """
        if isinstance(media_type, str):
            media_type = MediaType(media_type)
        return ItemMapping(
            media_type=media_type,
            item_id=key,
            provider=self.instance_id,
            name=name,
        )

    # Search

    @use_cache(3600 * 24 * 14)
    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 5
    ) -> SearchResults:
        """
        Perform search on Zvuk Music.

        :param search_query: The search query.
        :param media_types: List of media types to search for.
        :param limit: Maximum number of results per type.
        :return: SearchResults with found items.
        """
        self.logger.debug(
            "Zvuk search: query=%r media_types=%s limit=%s",
            search_query,
            [media_type.value for media_type in media_types],
            limit,
        )
        result = SearchResults()

        search_result = await self.client.search(
            search_query,
            limit=limit,
            search_tracks=MediaType.TRACK in media_types,
            search_artists=MediaType.ARTIST in media_types,
            search_releases=MediaType.ALBUM in media_types,
            search_playlists=MediaType.PLAYLIST in media_types,
        )
        if not search_result:
            self.logger.debug("Zvuk search returned no results for %r", search_query)
            return result

        # Parse tracks
        if MediaType.TRACK in media_types and search_result.tracks:
            for track in search_result.tracks.items[:limit]:
                try:
                    result.tracks = [*result.tracks, parse_track(self, track)]
                except InvalidDataError as err:
                    self.logger.debug("Error parsing track: %s", err)

        # Parse albums (Zvuk releases)
        if MediaType.ALBUM in media_types and search_result.releases:
            for release in search_result.releases.items[:limit]:
                try:
                    result.albums = [*result.albums, parse_album(self, release)]
                except InvalidDataError as err:
                    self.logger.debug("Error parsing album: %s", err)

        # Parse artists
        if MediaType.ARTIST in media_types and search_result.artists:
            for artist in search_result.artists.items[:limit]:
                try:
                    result.artists = [*result.artists, parse_artist(self, artist)]
                except InvalidDataError as err:
                    self.logger.debug("Error parsing artist: %s", err)

        # Parse playlists
        if MediaType.PLAYLIST in media_types and search_result.playlists:
            for playlist in search_result.playlists.items[:limit]:
                try:
                    result.playlists = [*result.playlists, parse_playlist(self, playlist)]
                except InvalidDataError as err:
                    self.logger.debug("Error parsing playlist: %s", err)

        self.logger.debug(
            "Zvuk search results for %r: tracks=%d albums=%d artists=%d playlists=%d",
            search_query,
            len(result.tracks),
            len(result.albums),
            len(result.artists),
            len(result.playlists),
        )
        return result

    # Get single items

    @use_cache(3600 * 24 * 30)
    async def get_artist(self, prov_artist_id: str) -> Artist:
        """
        Get artist details by ID.

        :param prov_artist_id: The provider artist ID.
        :return: Artist object.
        :raises MediaNotFoundError: If artist not found.
        """
        artist = await self.client.get_artist(prov_artist_id)
        if not artist:
            raise MediaNotFoundError(f"Artist {prov_artist_id} not found")
        return parse_artist(self, artist)

    @use_cache(3600 * 24 * 30)
    async def get_album(self, prov_album_id: str) -> Album:
        """
        Get album details by ID.

        :param prov_album_id: The provider album ID.
        :return: Album object.
        :raises MediaNotFoundError: If album not found.
        """
        release = await self.client.get_release(prov_album_id)
        if not release:
            raise MediaNotFoundError(f"Album {prov_album_id} not found")
        return parse_album(self, release)

    @use_cache(3600 * 24 * 30)
    async def get_track(self, prov_track_id: str) -> Track:
        """
        Get track details by ID.

        :param prov_track_id: The provider track ID.
        :return: Track object.
        :raises MediaNotFoundError: If track not found.
        """
        track = await self.client.get_track(prov_track_id)
        if not track:
            raise MediaNotFoundError(f"Track {prov_track_id} not found")
        return parse_track(self, track)

    @use_cache(3600 * 24 * 30)
    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """
        Get playlist details by ID.

        :param prov_playlist_id: The provider playlist ID.
        :return: Playlist object.
        :raises MediaNotFoundError: If playlist not found.
        """
        playlist = await self.client.get_playlist(prov_playlist_id)
        if not playlist:
            raise MediaNotFoundError(f"Playlist {prov_playlist_id} not found")
        return parse_playlist(self, playlist)

    # Get related items

    @use_cache(3600 * 24 * 30, allow_expired_cache=True)
    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """
        Get album tracks.

        :param prov_album_id: The provider album ID.
        :return: List of Track objects.
        """
        release = await self.client.get_release(prov_album_id)
        if not release or not release.tracks:
            return []

        tracks = []
        for index, track in enumerate(release.tracks):
            try:
                parsed_track = parse_track(self, track)
                parsed_track.disc_number = 1
                parsed_track.track_number = index + 1
                tracks.append(parsed_track)
            except InvalidDataError as err:
                self.logger.debug("Error parsing album track: %s", err)
        self.logger.debug(
            "Album %s: parsed %d/%d track(s)",
            prov_album_id,
            len(tracks),
            len(release.tracks),
        )
        return tracks

    @use_cache(3600 * 3, allow_expired_cache=True)
    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """
        Get playlist tracks.

        :param prov_playlist_id: The provider playlist ID.
        :param page: Page number; the whole playlist is returned on page 0.
        :return: List of Track objects with 1-based playlist positions.
        """
        # The whole playlist is returned on page 0 so its track order is read once
        # per listing; the API's own limit/offset windows return fewer items than
        # requested, which would shift positions.
        if page > 0:
            return []
        all_ids = await self._get_playlist_track_ids(prov_playlist_id)
        tracks = []
        for offset in range(0, len(all_ids), PLAYLIST_TRACKS_PAGE_SIZE):
            batch_ids = all_ids[offset : offset + PLAYLIST_TRACKS_PAGE_SIZE]
            full_tracks = {str(t.id): t for t in await self.client.get_tracks(batch_ids) if t.id}
            for index, track_id in enumerate(batch_ids, start=offset + 1):
                if (full_track := full_tracks.get(track_id)) is None:
                    continue
                try:
                    track = parse_track(self, full_track)
                except InvalidDataError as err:
                    self.logger.debug("Error parsing playlist track: %s", err)
                    continue
                track.position = index
                tracks.append(track)
        self.logger.debug(
            "Playlist %s: parsed %d/%d track(s)",
            prov_playlist_id,
            len(tracks),
            len(all_ids),
        )
        return tracks

    @use_cache(3600 * 24 * 7, allow_expired_cache=True)
    async def get_artist_albums(self, prov_artist_id: str) -> list[Album]:
        """
        Get artist's albums.

        :param prov_artist_id: The provider artist ID.
        :return: List of Album objects.
        """
        artists = await self.client.get_artist_releases(prov_artist_id, limit=DEFAULT_LIMIT)
        if not artists:
            return []

        result = []
        for artist in artists:
            for release in artist.releases:
                try:
                    result.append(parse_album(self, release))
                except InvalidDataError as err:
                    self.logger.debug("Error parsing artist album: %s", err)
        self.logger.debug("Artist %s: %d album(s) returned", prov_artist_id, len(result))
        return result

    @use_cache(3600 * 24 * 7, allow_expired_cache=True)
    async def get_artist_toptracks(self, prov_artist_id: str) -> list[Track]:
        """
        Get artist's top tracks.

        :param prov_artist_id: The provider artist ID.
        :return: List of Track objects.
        """
        artists = await self.client.get_artist_top_tracks(prov_artist_id, limit=DEFAULT_LIMIT)
        if not artists:
            return []

        result = []
        for artist in artists:
            for track in artist.popular_tracks:
                try:
                    result.append(parse_track(self, track))
                except InvalidDataError as err:
                    self.logger.debug("Error parsing artist track: %s", err)
        self.logger.debug("Artist %s: %d top track(s) returned", prov_artist_id, len(result))
        return result

    @use_cache(3600 * 24 * 7, allow_expired_cache=True)
    async def get_similar_tracks(self, prov_track_id: str, limit: int = 25) -> list[Track]:
        """
        Get similar tracks based on related releases of the track's album.

        Uses the Zvuk ``release.related`` field to find similar releases and samples tracks from
        them. Only called if provider supports ProviderFeature.SIMILAR_TRACKS.

        :param prov_track_id: The provider track ID.
        :param limit: Maximum number of similar tracks to return.
        :return: List of Track objects.
        """
        track = await self.client.get_track(prov_track_id)
        if not track or not track.release:
            return []

        release = await self.client.get_release(str(track.release.id))
        if not release or not getattr(release, "related", None):
            return []

        result: list[Track] = []
        for related_release in release.related:
            if len(result) >= limit:
                break
            if not getattr(related_release, "id", None):
                continue
            related_full = await self.client.get_release(str(related_release.id))
            if not related_full or not related_full.tracks:
                continue
            for t in related_full.tracks[:2]:
                try:
                    result.append(parse_track(self, t))
                except InvalidDataError as err:
                    self.logger.debug("Error parsing similar track: %s", err)
                if len(result) >= limit:
                    break

        self.logger.debug("Similar tracks for %s: %d track(s) returned", prov_track_id, len(result))
        return result[:limit]

    # Library methods

    async def get_library_artists(self) -> AsyncGenerator[Artist]:
        """Retrieve library artists from Zvuk Music."""
        collection = await self.client.get_collection()
        if not collection or not collection.artists:
            self.logger.debug("Zvuk library: no artists to sync")
            return
        ids = [str(item.id) for item in collection.artists if item.id]
        self.logger.debug("Zvuk library: syncing %d artist(s)", len(ids))
        async for artist in self._iter_batched(
            ids, self.client.get_artists, parse_artist, MediaType.ARTIST
        ):
            yield artist

    async def get_library_albums(self) -> AsyncGenerator[Album]:
        """Retrieve library albums from Zvuk Music."""
        collection = await self.client.get_collection()
        if not collection or not collection.releases:
            self.logger.debug("Zvuk library: no albums to sync")
            return
        ids = [str(item.id) for item in collection.releases if item.id]
        self.logger.debug("Zvuk library: syncing %d album(s)", len(ids))
        async for album in self._iter_batched(
            ids, self.client.get_releases, parse_album, MediaType.ALBUM
        ):
            yield album

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Retrieve library tracks from Zvuk Music."""
        collection = await self.client.get_collection()
        if not collection or not collection.tracks:
            self.logger.debug("Zvuk library: no tracks to sync")
            return
        ids = [str(item.id) for item in collection.tracks if item.id]
        self.logger.debug("Zvuk library: syncing %d track(s)", len(ids))
        async for track in self._iter_batched(
            ids, self.client.get_tracks, parse_track, MediaType.TRACK
        ):
            yield track

    async def get_library_playlists(self) -> AsyncGenerator[Playlist]:
        """
        Retrieve library playlists from Zvuk Music.

        Yields user's own playlists followed by Zvuk's personalized synthesis
        playlists («Плейлисты для вас»: IDs 3, 4, 6, 11, 12, 13, 14, 15).
        """
        collection_items = await self.client.get_user_playlists()
        if collection_items:
            ids = [str(item.id) for item in collection_items if item.id]
            self.logger.debug("Zvuk library: syncing %d user playlist(s)", len(ids))
            async for playlist in self._iter_batched(
                ids, self.client.get_playlists, parse_playlist, MediaType.PLAYLIST
            ):
                yield playlist
        else:
            self.logger.debug("Zvuk library: no user playlists to sync")

        # Synthesis playlists — personalized AI playlists («Плейлисты для вас»)
        synthesis_playlists = await self.client.get_short_playlists(SYNTHESIS_PLAYLIST_IDS)
        self.logger.debug(
            "Zvuk library: %d synthesis playlist(s) available", len(synthesis_playlists)
        )
        for simple_pl in synthesis_playlists:
            try:
                yield parse_playlist(self, simple_pl)
            except InvalidDataError as err:
                self.report_skipped_sync_item(MediaType.PLAYLIST, str(simple_pl.id), err)

    async def get_recommendations(self) -> list[RecommendationFolder]:
        """
        Return the available recommendation rows, without items.

        Two rows:
        - "for_you" ("Made for you"): Zvuk's AI-generated personalized playlists.
        - "editorial" ("Collections"): Editorial genre-themed curated playlists.
        """
        return [
            RecommendationFolder(
                item_id="for_you",
                provider=self.instance_id,
                name="Made for you",
                translation_key="made_for_you",
                icon="mdi-playlist-music",
                enabled_by_default=True,
            ),
            RecommendationFolder(
                item_id="editorial",
                provider=self.instance_id,
                name="Collections",
                subtitle="Editorial playlists from Zvuk by genre",
                translation_key="editorial",
                icon="mdi-music-box-multiple",
                enabled_by_default=False,
            ),
        ]

    async def get_recommendation_items(
        self, item_id: str
    ) -> UniqueList[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Return the items for a single recommendation row.

        :param item_id: The item_id of the row, as returned by get_recommendations.
        """
        if item_id == "for_you":
            items = await self._get_for_you_playlists()
            self.logger.debug("Recommendation row %s: %d item(s)", item_id, len(items))
            return UniqueList(items)
        if item_id == "editorial":
            items = await self._get_editorial_playlists()
            self.logger.debug("Recommendation row %s: %d item(s)", item_id, len(items))
            return UniqueList(items)
        self.logger.debug("Unknown recommendation row requested: %r", item_id)
        return UniqueList()

    async def browse(self, path: str) -> list[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Browse provider content as a hierarchical folder tree.

        Root level exposes two folders:
        - "Made for you": Zvuk AI-generated personalized playlists.
        - "Collections": Editorial genre-themed curated playlists.

        :param path: Browse path (e.g. ``provider_id://`` or ``provider_id://for_you``).
        :return: List of playlists or BrowseFolders.
        """
        if ProviderFeature.BROWSE not in self.supported_features:
            raise NotImplementedError

        subpath: str | None = None
        if "://" in path:
            after_scheme = path.split("://", 1)[1].strip("/")
            if after_scheme:
                subpath = after_scheme.split("/", 1)[0]

        self.logger.debug("Zvuk browse: path=%r subpath=%r", path, subpath)
        if subpath == "for_you":
            for_you_items: list[MediaItemType | ItemMapping | BrowseFolder] = []
            for_you_items.extend(await self._get_for_you_playlists())
            self.logger.debug("Zvuk browse %r: %d playlist(s)", path, len(for_you_items))
            return for_you_items

        if subpath == "editorial":
            editorial_items: list[MediaItemType | ItemMapping | BrowseFolder] = []
            editorial_items.extend(await self._get_editorial_playlists())
            self.logger.debug("Zvuk browse %r: %d playlist(s)", path, len(editorial_items))
            return editorial_items

        if subpath is not None:
            raise KeyError(f"Unsupported browse path: {path}")

        # Root level — return top-level folders
        base = f"{self.instance_id}://"
        return [
            BrowseFolder(
                item_id="for_you",
                provider=self.instance_id,
                path=f"{base}for_you",
                name="Made for you",
                translation_key="made_for_you",
            ),
            BrowseFolder(
                item_id="editorial",
                provider=self.instance_id,
                path=f"{base}editorial",
                name="Collections",
                translation_key="editorial",
            ),
        ]

    async def get_track_metadata(self, track: Track) -> MediaItemMetadata | None:
        """
        Fetch lyrics for a track from Zvuk's lyrics API.

        Called by MA when ``ProviderFeature.TRACK_METADATA`` is declared.
        Returns LRC-synced lyrics (``lrc_lyrics``) when the API returns type
        ``'subtitle'``, otherwise plain text (``lyrics``). Returns ``None`` if
        the track has no lyrics. Any API errors are caught and return ``None``
        so that optional metadata enrichment never fails the broader media load.

        :param track: The MA Track object. ``item_id`` is used to call the API.
        :return: MediaItemMetadata with lyrics, or None.
        """
        track_id = track.item_id
        try:
            result = await self.client.get_lyrics(track_id)
        except (ResourceTemporarilyUnavailable, ProviderUnavailableError, LoginFailed) as err:
            self.logger.debug("Failed to fetch lyrics for track %s: %s", track_id, err)
            return None
        except Exception as err:  # noqa: BLE001 - lyrics are optional, service errors vary
            self.logger.debug(
                "Unexpected error while fetching lyrics for track %s: %s", track_id, err
            )
            return None
        if not result or not result.lyrics:
            self.logger.debug("Zvuk lyrics: no lyrics returned for track %s", track_id)
            return None

        metadata = MediaItemMetadata()
        if result.is_synced:
            metadata.lrc_lyrics = result.lyrics
        else:
            metadata.lyrics = result.lyrics
        self.logger.debug(
            "Zvuk lyrics: loaded %s lyrics for track %s",
            "synced" if result.is_synced else "plain",
            track_id,
        )
        return metadata

    async def resolve_image(self, path: str) -> str | bytes:
        """
        Fetch a Zvuk image with optional authentication.

        Called by MA when a ``MediaItemImage`` has ``remotely_accessible=False``.
        Static playlist avatar images (``/static/avatar/playlist/...``) require
        Zvuk auth cookies and cannot be fetched anonymously.

        Auth token is only sent to trusted Zvuk domains (``zvuk.com``,
        ``cdn.zvuk.com``, ``cdn-image.zvuk.com``) to prevent token leakage.
        Images from Sbercloud CDN (``*.sbercloud.ru``) are fetched without auth
        as they are publicly accessible.

        :param path: Full image URL.
        :return: Raw image bytes on success, original URL string as fallback.
        """
        _zvuk_auth_hosts = frozenset({"zvuk.com", "cdn.zvuk.com", "cdn-image.zvuk.com"})
        parsed = urlparse(path)
        hostname = parsed.hostname or ""
        is_zvuk = hostname in _zvuk_auth_hosts
        is_sbercloud = hostname.endswith(".sbercloud.ru")
        if not is_zvuk and not is_sbercloud:
            self.logger.warning("Refusing to fetch image from untrusted host: %s", hostname)
            return str(path)
        headers: dict[str, str] = {
            # mimics a browser on the Zvuk website, which serves these images (#3242)
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        }
        if is_zvuk:
            token = self.get_setup_value(CONF_TOKEN)
            if not token:
                self.logger.debug("Image request for %s skipped: no token configured", hostname)
                return str(path)
            headers["X-Auth-Token"] = str(token)
            headers["Referer"] = "https://zvuk.com/"
            headers["Origin"] = "https://zvuk.com"
        try:
            async with self.mass.http_session.get(path, headers=headers) as resp:
                if resp.status == 200:
                    data = bytes(await resp.read())
                    self.logger.debug(
                        "Resolved image from %s%s (%d bytes)",
                        hostname,
                        parsed.path,
                        len(data),
                    )
                    return data
                self.logger.debug(
                    "Image request to %s%s returned HTTP %s",
                    hostname,
                    parsed.path,
                    resp.status,
                )
        except (aiohttp.ClientError, TimeoutError) as err:
            self.logger.debug(
                "Failed to resolve image from %s%s: %s",
                hostname,
                parsed.path,
                err,
            )
        return str(path)

    # Library edit methods

    async def library_add(self, item: MediaItemType) -> bool:
        """
        Add item to library.

        :param item: The media item to add.
        :return: True if successful.
        """
        prov_item_id = self._get_provider_item_id(item)
        if not prov_item_id:
            self.logger.debug(
                "Library add skipped: no Zvuk id for %s %s",
                item.media_type,
                item.item_id,
            )
            return False

        self.logger.debug(
            "Library add: %s %s (Zvuk id=%s)",
            item.media_type,
            item.item_id,
            prov_item_id,
        )
        if item.media_type == MediaType.TRACK:
            return await self.client.like_track(prov_item_id)
        if item.media_type == MediaType.ALBUM:
            return await self.client.like_release(prov_item_id)
        if item.media_type == MediaType.ARTIST:
            return await self.client.like_artist(prov_item_id)
        if item.media_type == MediaType.PLAYLIST:
            return await self.client.like_playlist(prov_item_id)
        self.logger.debug("Library add unsupported for media type %s", item.media_type)
        return False

    async def library_remove(self, prov_item_id: str, media_type: MediaType) -> bool:
        """
        Remove item from library.

        :param prov_item_id: The provider item ID.
        :param media_type: The media type.
        :return: True if successful.
        """
        if media_type == MediaType.TRACK:
            return await self.client.unlike_track(prov_item_id)
        if media_type == MediaType.ALBUM:
            return await self.client.unlike_release(prov_item_id)
        if media_type == MediaType.ARTIST:
            return await self.client.unlike_artist(prov_item_id)
        if media_type == MediaType.PLAYLIST:
            return await self.client.unlike_playlist(prov_item_id)
        self.logger.debug("Library remove unsupported for media type %s", media_type)
        return False

    # Playlist management

    async def create_playlist(self, name: str, media_types: set[MediaType]) -> Playlist:
        """
        Create a new playlist.

        :param name: Playlist name.
        :param media_types: Ignored — Zvuk playlists are always track-based.
        :return: The created Playlist object.
        """
        self.logger.debug("Creating Zvuk playlist %r", name)
        playlist_id = await self.client.create_playlist(name)
        self.logger.debug("Created Zvuk playlist id=%s", playlist_id)
        playlist = await self.client.get_playlist(playlist_id)
        if not playlist:
            raise MediaNotFoundError(f"Created playlist {playlist_id} not found")
        return parse_playlist(self, playlist)

    async def add_playlist_tracks(self, prov_playlist_id: str, prov_track_ids: list[str]) -> None:
        """
        Add tracks to a playlist.

        :param prov_playlist_id: The provider playlist ID.
        :param prov_track_ids: List of track IDs to add.
        """
        self.logger.debug(
            "Adding %d track(s) to Zvuk playlist %s",
            len(prov_track_ids),
            prov_playlist_id,
        )
        await self.client.add_tracks_to_playlist(prov_playlist_id, prov_track_ids)

    async def remove_playlist_tracks(
        self, prov_playlist_id: str, positions_to_remove: tuple[int, ...]
    ) -> None:
        """
        Remove tracks from a playlist by position.

        :param prov_playlist_id: The provider playlist ID.
        :param positions_to_remove: Tuple of 1-based track positions to remove.
        """
        self.logger.debug(
            "Removing %d track(s) from Zvuk playlist %s at positions %s",
            len(positions_to_remove),
            prov_playlist_id,
            positions_to_remove,
        )
        all_ids = await self._get_playlist_track_ids(prov_playlist_id)
        remove_positions = set(positions_to_remove)
        remaining_ids = [
            track_id
            for position, track_id in enumerate(all_ids, start=1)
            if position not in remove_positions
        ]
        self.logger.debug(
            "Zvuk playlist %s: %d -> %d track(s) after removal",
            prov_playlist_id,
            len(all_ids),
            len(remaining_ids),
        )
        await self.client.update_playlist(prov_playlist_id, remaining_ids)

    async def move_playlist_track(
        self, prov_playlist_id: str, from_position: int, to_position: int
    ) -> None:
        """
        Move one track of a playlist to another position.

        :param prov_playlist_id: The provider playlist ID.
        :param from_position: The current 1-based position of the track.
        :param to_position: The target 1-based position of the track.
        :raises InvalidDataError: If either position is outside the playlist.
        """
        all_ids = await self._get_playlist_track_ids(prov_playlist_id)
        self.logger.debug(
            "Moving Zvuk playlist %s track from %s to %s (%d track(s) total)",
            prov_playlist_id,
            from_position,
            to_position,
            len(all_ids),
        )
        if not (1 <= from_position <= len(all_ids) and 1 <= to_position <= len(all_ids)):
            raise InvalidDataError(
                f"Position out of range for a playlist of {len(all_ids)} track(s)"
            )
        if from_position == to_position:
            self.logger.debug("Zvuk playlist %s move is a no-op", prov_playlist_id)
            return
        reordered = list(all_ids)
        reordered.insert(to_position - 1, reordered.pop(from_position - 1))
        await self.client.update_playlist(prov_playlist_id, reordered)

    async def move_playlist_tracks(
        self, prov_playlist_id: str, positions: Sequence[int], to_position: int | None = None
    ) -> None:
        """
        Move tracks of a playlist as one block to another position.

        :param prov_playlist_id: The provider playlist ID.
        :param positions: The current 1-based positions of the tracks to move.
        :param to_position: The 1-based position the block starts at, or None for the end.
        :raises InvalidDataError: If a position is outside the playlist or the block does not fit.
        """
        all_ids = await self._get_playlist_track_ids(prov_playlist_id)
        target = len(all_ids) - len(positions) + 1 if to_position is None else to_position
        self.logger.debug(
            "Moving Zvuk playlist %s block positions=%s target=%s (%d track(s) total)",
            prov_playlist_id,
            positions,
            target,
            len(all_ids),
        )
        reordered = move_playlist_block(all_ids, positions, target)
        if reordered == all_ids:
            self.logger.debug("Zvuk playlist %s block move is a no-op", prov_playlist_id)
            return
        await self.client.update_playlist(prov_playlist_id, reordered)

    # Streaming

    async def get_stream_details(
        self, item_id: str, media_type: MediaType = MediaType.TRACK
    ) -> StreamDetails:
        """
        Get stream details for a track.

        Prefers FLAC when lossless quality is selected and the track offers it,
        otherwise MP3 320, then MP3 128.

        :param item_id: The track ID.
        :param media_type: The media type (should be TRACK).
        :return: StreamDetails for the track.
        :raises MediaNotFoundError: If stream URL cannot be obtained.
        """
        quality_pref = self.config.get_value(CONF_QUALITY)
        quality_str = str(quality_pref) if quality_pref is not None else QUALITY_LOSSLESS

        track = await self.client.get_track(item_id)
        duration: int | None = None
        if track is not None and getattr(track, "duration", None) is not None:
            duration = int(track.duration)

        # One GraphQL request returns every available quality. FLAC is a
        # progressive FLAC-in-MP4 file without DRM.
        streams = await self.client.get_stream_urls(item_id)
        self.logger.debug(
            "Stream lookup for track %s: quality_pref=%s options=%d",
            item_id,
            quality_str,
            len(streams),
        )
        stream = streams[0] if streams else None
        candidates: list[tuple[str | None, AudioFormat]] = []
        if quality_str == QUALITY_LOSSLESS:
            candidates.append(
                (
                    getattr(stream, "flac", None),
                    AudioFormat(content_type=ContentType.MP4, codec_type=ContentType.FLAC),
                )
            )
        candidates += [
            (
                getattr(stream, "high", None),
                AudioFormat(content_type=ContentType.MP3, bit_rate=320),
            ),
            (
                getattr(stream, "mid", None),
                AudioFormat(content_type=ContentType.MP3, bit_rate=128),
            ),
        ]
        url, audio_format = next(
            ((c_url, c_format) for c_url, c_format in candidates if c_url),
            (None, AudioFormat()),
        )
        if not url:
            self.logger.debug(
                "No playable stream URL for track %s (quality_pref=%s)",
                item_id,
                quality_str,
            )
            raise MediaNotFoundError(f"No stream URL available for track {item_id}")
        self.logger.debug(
            "Stream for track %s (quality_pref=%s): %s/%s bit_rate=%s",
            item_id,
            quality_str,
            audio_format.content_type,
            audio_format.codec_type,
            audio_format.bit_rate,
        )

        return StreamDetails(
            item_id=item_id,
            provider=self.instance_id,
            audio_format=audio_format,
            stream_type=StreamType.HTTP,
            path=url,
            duration=duration,
            allow_seek=True,
            can_seek=True,
        )

    async def _iter_batched(
        self,
        ids: list[str],
        fetcher: Any,
        parser: Any,
        media_type: MediaType,
    ) -> AsyncGenerator[Any]:
        """
        Yield parsed items by fetching ``ids`` in batches of DEFAULT_LIMIT.

        :param ids: List of item IDs to fetch.
        :param fetcher: Async callable that accepts a list of IDs and returns a list of raw items.
        :param parser: Callable(provider, raw_item) → MA media item.
        :param media_type: Media type of the items, for skip reporting.
        """
        if not ids:
            return
        total_batches = (len(ids) + DEFAULT_LIMIT - 1) // DEFAULT_LIMIT
        self.logger.debug(
            "Fetching %d %s item(s) from Zvuk in %d batch(es)",
            len(ids),
            media_type.value,
            total_batches,
        )
        for batch_index, i in enumerate(range(0, len(ids), DEFAULT_LIMIT), start=1):
            batch = ids[i : i + DEFAULT_LIMIT]
            items = await fetcher(batch)
            fetched_ids: set[str] = set()
            for item in items:
                fetched_ids.add(str(item.id))
                try:
                    yield parser(self, item)
                except InvalidDataError as err:
                    self.report_skipped_sync_item(media_type, str(item.id), err)
            # the id's come from the user's own collection, so anything the fetch left out
            # (a whole batch is dropped when it raises NotFound) is still in the library
            missing_ids = [missing_id for missing_id in batch if missing_id not in fetched_ids]
            for missing_id in missing_ids:
                self.report_skipped_sync_item(
                    media_type,
                    missing_id,
                    MediaNotFoundError(f"Zvuk did not return {media_type.value} {missing_id}"),
                )
            self.logger.debug(
                "%s batch %d/%d: requested=%d returned=%d missing=%d",
                media_type.value,
                batch_index,
                total_batches,
                len(batch),
                len(items),
                len(missing_ids),
            )

    async def _get_for_you_playlists(self) -> list[Playlist]:
        """Fetch and parse Zvuk's personalized synthesis playlists («Плейлисты для вас»)."""
        synthesis_playlists = await self.client.get_short_playlists(SYNTHESIS_PLAYLIST_IDS)
        result: list[Playlist] = []
        for simple_pl in synthesis_playlists:
            try:
                result.append(parse_playlist(self, simple_pl))
            except InvalidDataError as err:
                self.logger.debug("Error parsing synthesis playlist: %s", err)
        self.logger.debug(
            "For-you recommendations: parsed %d/%d playlist(s)",
            len(result),
            len(synthesis_playlists),
        )
        return result

    async def _get_editorial_playlists(self) -> list[Playlist]:
        """Fetch and parse Zvuk's editorial curated playlists («Подборки»)."""
        try:
            editorial_ids = await self.client.get_editorial_playlist_ids()
        except ProviderUnavailableError as err:
            self.logger.debug("Editorial playlists unavailable: %s", err)
            return []
        if not editorial_ids:
            self.logger.debug("Editorial playlist grid returned no playlist ids")
            return []
        full_playlists = await self.client.get_playlists(editorial_ids[:DEFAULT_LIMIT])
        result: list[Playlist] = []
        for full_pl in full_playlists:
            try:
                result.append(parse_playlist(self, full_pl))
            except InvalidDataError as err:
                self.logger.debug("Error parsing editorial playlist: %s", err)
        self.logger.debug(
            "Editorial recommendations: parsed %d/%d playlist(s) from %d id(s)",
            len(result),
            len(full_playlists),
            len(editorial_ids),
        )
        return result

    async def _get_playlist_track_ids(self, prov_playlist_id: str) -> list[str]:
        """Return the playlist's track IDs in playlist order."""
        playlist = await self.client.get_playlist(prov_playlist_id)
        if playlist is None:
            self.logger.debug("Zvuk playlist %s not found", prov_playlist_id)
            return []
        ids = [str(t.id) for t in playlist.tracks or [] if t.id]
        self.logger.debug("Zvuk playlist %s: %d track id(s)", prov_playlist_id, len(ids))
        return ids

    def _get_provider_item_id(self, item: MediaItemType) -> str | None:
        """Get provider item ID from media item."""
        for mapping in item.provider_mappings:
            if mapping.provider_instance == self.instance_id:
                return mapping.item_id
        return item.item_id if item.provider == self.instance_id else None
