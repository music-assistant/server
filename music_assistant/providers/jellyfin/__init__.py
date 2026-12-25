"""Jellyfin support for MusicAssistant."""

from __future__ import annotations

import asyncio
import hashlib
import re
import socket
from asyncio import TaskGroup
from collections import Counter
from collections.abc import AsyncGenerator, Sequence
from itertools import batched
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientResponseError
from aiojellyfin import DEFAULT_FIELDS, Connection, ItemType, NotFound, authenticate_by_name
from aiojellyfin import MediaLibrary as JellyMediaLibrary
from aiojellyfin import Playlist as JellyPlaylist
from aiojellyfin import Track as JellyTrack
from aiojellyfin.session import NotFound as SessionNotFound
from aiojellyfin.session import SessionConfiguration
from music_assistant_models.enums import MediaType, ProviderFeature, StreamType
from music_assistant_models.errors import (
    InvalidDataError,
    LoginFailed,
    MediaNotFoundError,
    ProviderUnavailableError,
)
from music_assistant_models.media_items import (
    Album,
    Artist,
    Playlist,
    ProviderMapping,
    SearchResults,
    Track,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import (
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    UNKNOWN_ARTIST,
    UNKNOWN_ARTIST_ID_MBID,
)
from music_assistant.controllers.cache import use_cache
from music_assistant.helpers.playlists import playlist_block_move_steps
from music_assistant.mass import MusicAssistant
from music_assistant.models import ProviderInstanceType
from music_assistant.models.music_provider import SYNC_RUN_STATE, MusicProvider
from music_assistant.providers.jellyfin.parsers import (
    audio_format,
    parse_album,
    parse_artist,
    parse_loudness,
    parse_lyrics,
    parse_playlist,
    parse_track,
    set_api_key,
)

from .const import (
    ALBUM_FIELDS,
    ARTIST_FIELDS,
    ARTWORK_PATH_PATTERN,
    COLLECTION_TYPE_MUSIC,
    COLLECTION_TYPE_PLAYLISTS,
    ITEM_KEY_COLLECTION_TYPE,
    ITEM_KEY_ID,
    ITEM_KEY_MEDIA_STREAMS,
    ITEM_KEY_MEDIA_TYPE,
    ITEM_KEY_NAME,
    ITEM_KEY_RUNTIME_TICKS,
    ITEM_KEY_TYPE,
    MEDIA_TYPE_AUDIO,
    TRACK_FIELDS,
    USER_APP_NAME,
)

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
    from music_assistant_models.provider import ProviderManifest

CONF_URL = "url"
CONF_ACCESS_TOKEN = "access_token"  # noqa: S105 - config key
CONF_USER_ID = "user_id"
CONF_DEVICE_ID = "device_id"
AUTH_METHOD_PASSWORD = "password"  # noqa: S105 - config key
AUTH_METHOD_QUICK_CONNECT = "quick_connect"
SUPPORTED_FEATURES = {
    ProviderFeature.FAVORITE_TRACKS_EDIT,
    ProviderFeature.LIBRARY_ARTISTS,
    ProviderFeature.LIBRARY_ALBUMS,
    ProviderFeature.LIBRARY_TRACKS,
    ProviderFeature.LIBRARY_PLAYLISTS,
    ProviderFeature.PLAYLIST_TRACKS_EDIT,
    ProviderFeature.BROWSE,
    ProviderFeature.SEARCH,
    ProviderFeature.ARTIST_ALBUMS,
    ProviderFeature.SIMILAR_TRACKS,
    ProviderFeature.LYRICS,
}


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return JellyfinProvider(mass, manifest, config, SUPPORTED_FEATURES)


async def initiate_quick_connect(session_config: SessionConfiguration) -> tuple[str, str]:
    """Start a Jellyfin Quick Connect request and return its secret and approval code."""
    base_url = session_config.url.rstrip("/")
    async with session_config.session.post(
        f"{base_url}/QuickConnect/Initiate",
        headers={
            "User-Agent": session_config.user_agent,
            "Authorization": session_config.authentication_header(),
        },
        raise_for_status=True,
    ) as response:
        result = await response.json()
    return result["Secret"], result["Code"]


async def authenticate_with_quick_connect(
    session_config: SessionConfiguration, secret: str
) -> Connection:
    """Wait for Quick Connect approval and return the authenticated Jellyfin connection."""
    base_url = session_config.url.rstrip("/")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": session_config.user_agent,
        "Authorization": session_config.authentication_header(),
    }
    while True:
        async with session_config.session.get(
            f"{base_url}/QuickConnect/Connect",
            params={"secret": secret},
            headers=headers,
            raise_for_status=True,
        ) as response:
            result = await response.json()
        if result["Authenticated"]:
            break
        await asyncio.sleep(1)

    async with session_config.session.post(
        f"{base_url}/Users/AuthenticateWithQuickConnect",
        json={"Secret": secret},
        headers=headers,
        raise_for_status=True,
    ) as response:
        result = await response.json()
    return Connection(session_config, result["User"]["Id"], result["AccessToken"])


class JellyfinProvider(MusicProvider):
    """Provider for a jellyfin music library."""

    _verify_ssl: bool = True
    _supports_move: bool = False
    _playlist_permission_semaphore: asyncio.Semaphore

    async def set_favorite(
        self, prov_item_id: str, media_type: MediaType, favorite: bool | None
    ) -> None:
        """Write track Favorite status to the connected Jellyfin account."""
        if media_type != MediaType.TRACK:
            return
        # aiojellyfin has no Favorite writer; reuse its authenticated session settings.
        config = self._client._session_config
        url = f"{self._client.base_url}/Users/{self._client._user_id}/FavoriteItems/{prov_item_id}"
        async with config.session.request(
            "POST" if favorite else "DELETE",
            url,
            headers={
                "Authorization": config.authentication_header(self._client._access_token),
                "User-Agent": config.user_agent,
            },
            ssl=config.verify_ssl,
            raise_for_status=True,
        ) as response:
            await response.read()
        # Cached track, album and playlist reads include Jellyfin's per-user Favorite flag.
        await self.mass.cache.delete(None, category=0, provider=self.instance_id)

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to setup this provider."""
        return ()

    async def handle_async_init(self) -> None:
        """Initialize provider(instance) with given configuration."""
        self._playlist_permission_semaphore = asyncio.Semaphore(5)
        username = str(self.get_setup_value(CONF_USERNAME) or "")

        # Device ID should be stable between reboots
        # Otherwise every time the provider starts we "leak" a new device
        # entry in the Jellyfin backend, which creates devices and entities
        # in HA if they also use the Jellyfin integration there.

        # We follow a suggestion a Jellyfin dev gave to HA and use an ID
        # that is stable even if provider is removed and re-added.
        # They said mix in username in case the same device/app has 2
        # connections to the same servers

        # Neither of these are secrets (username is handed over to mint a
        # token and server_id is used in zeroconf) but hash them anyway as its meant
        # to be an opaque identifier

        device_id = str(
            self.get_setup_value(CONF_DEVICE_ID)
            or hashlib.sha256(f"{self.mass.server_id}+{username}".encode()).hexdigest()
        )
        self._verify_ssl = bool(self.get_setup_value(CONF_VERIFY_SSL))
        http_session = self.mass.http_session if self._verify_ssl else self.mass.http_session_no_ssl

        session_config = SessionConfiguration(
            session=http_session,
            url=str(self.get_setup_value(CONF_URL)),
            verify_ssl=self._verify_ssl,
            app_name=USER_APP_NAME,
            app_version=self.mass.version,
            device_name=socket.gethostname(),
            device_id=device_id,
        )

        if access_token := self.get_setup_value(CONF_ACCESS_TOKEN):
            self._client = Connection(
                session_config, str(self.get_setup_value(CONF_USER_ID)), str(access_token)
            )
            try:
                # a saved token can have been revoked on the server since it was issued
                await self._client.get_media_folders()
            except (ClientError, TimeoutError) as err:
                if isinstance(err, ClientResponseError) and err.status in (401, 403):
                    raise LoginFailed(f"Authentication failed: {err}") from err
                raise ProviderUnavailableError(f"Jellyfin server is unreachable: {err}") from err
        else:
            try:
                self._client = await authenticate_by_name(
                    session_config,
                    username,
                    str(self.get_setup_value(CONF_PASSWORD) or ""),
                )
            except (ClientError, TimeoutError) as err:
                if isinstance(err, ClientResponseError) and err.status in (401, 403):
                    raise LoginFailed(f"Authentication failed: {err}") from err
                raise ProviderUnavailableError(f"Jellyfin server is unreachable: {err}") from err
        info = await self._client._session.get_json("/System/Info/Public", params={})
        version = tuple(int(part) for part in re.findall(r"\d+", info.get("Version", ""))[:2])
        # Jellyfin before 10.11 places a track moved down one position too far
        self._supports_move = version >= (10, 11)

    @property
    def supported_features(self) -> set[ProviderFeature]:
        """Return the features supported by this provider and its Jellyfin server."""
        if self._supports_move:
            return {*self._supported_features, ProviderFeature.PLAYLIST_TRACKS_MOVE}
        return self._supported_features

    @property
    def is_streaming_provider(self) -> bool:
        """Return True if the provider is a streaming provider."""
        return False

    async def resolve_image(self, path: str) -> str | bytes | None:
        """
        Return an accessible Jellyfin artwork URL, or None for a server path that is no artwork.

        :param path: Artwork URL or provider path to resolve.
        """
        if not path.startswith(f"{self._client.base_url}/"):
            # never hand the token to a host other than the configured Jellyfin server
            return set_api_key(path, None)
        server_path = urlsplit(path[len(self._client.base_url) :]).path
        if not ARTWORK_PATH_PATTERN.fullmatch(server_path):
            return None
        # aiojellyfin has no public accessor for the access token
        return set_api_key(path, self._client._access_token)

    @use_cache(60 * 15)  # Cache for 15 minutes
    async def search(
        self,
        search_query: str,
        media_types: list[MediaType],
        limit: int = 20,
    ) -> SearchResults:
        """
        Perform search on the Jellyfin library.

        :param search_query: Search query.
        :param media_types: A list of media_types to include. All types if None.
        :param limit: Number of items to return in the search (per type).
        """
        artists = None
        albums = None
        tracks = None
        playlists = None

        async with TaskGroup() as tg:
            if MediaType.ARTIST in media_types:
                artists = tg.create_task(self._search_artist(search_query, limit))
            if MediaType.ALBUM in media_types:
                albums = tg.create_task(self._search_album(search_query, limit))
            if MediaType.TRACK in media_types:
                tracks = tg.create_task(self._search_track(search_query, limit))
            if MediaType.PLAYLIST in media_types:
                playlists = tg.create_task(self._search_playlist(search_query, limit))

        search_results = SearchResults()

        if artists:
            search_results.artists = artists.result()
        if albums:
            search_results.albums = albums.result()
        if tracks:
            search_results.tracks = tracks.result()
        if playlists:
            search_results.playlists = playlists.result()

        return search_results

    async def get_library_artists(self) -> AsyncGenerator[Artist]:
        """Retrieve all library artists from Jellyfin Music."""
        jellyfin_libraries = await self._get_music_libraries()
        for jellyfin_library in jellyfin_libraries:
            stream = (
                self._client.artists.parent(jellyfin_library[ITEM_KEY_ID])
                .enable_userdata()
                .fields(*ARTIST_FIELDS)
                .stream(100)
            )
            async for artist in stream:
                yield parse_artist(self.logger, self.instance_id, self._client, artist)

    async def get_library_albums(self) -> AsyncGenerator[Album]:
        """Retrieve all library albums from Jellyfin Music."""
        jellyfin_libraries = await self._get_music_libraries()
        for jellyfin_library in jellyfin_libraries:
            stream = (
                self._client.albums.parent(jellyfin_library[ITEM_KEY_ID])
                .enable_userdata()
                .fields(*ALBUM_FIELDS)
                .stream(100)
            )
            async for album in stream:
                yield parse_album(self.logger, self.instance_id, self._client, album)

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Retrieve library tracks from Jellyfin Music."""
        # browsing lists the library as well, but only a sync writes to it
        syncing = SYNC_RUN_STATE.get() is not None
        jellyfin_libraries = await self._get_music_libraries()
        for jellyfin_library in jellyfin_libraries:
            stream = (
                self._client.tracks.parent(jellyfin_library[ITEM_KEY_ID])
                .enable_userdata()
                .fields(*TRACK_FIELDS)
                .stream(100)
            )
            synced_tracks: list[Track] = []
            async for track in stream:
                await asyncio.sleep(0)  # yield to eventloop
                if not len(track.get(ITEM_KEY_MEDIA_STREAMS, [])):
                    self.logger.warning(
                        "Invalid track %s: Does not have any media streams", track[ITEM_KEY_NAME]
                    )
                    continue
                parsed = parse_track(self.logger, self.instance_id, self._client, track)
                yield parsed
                if syncing:
                    synced_tracks.append(parsed)
                if len(synced_tracks) == 100:
                    await self.mass.music.tracks.correct_recording_ids(synced_tracks)
                    synced_tracks = []
            if synced_tracks:
                await self.mass.music.tracks.correct_recording_ids(synced_tracks)

    async def get_library_playlists(self) -> AsyncGenerator[Playlist]:
        """Retrieve all library playlists from the provider."""
        playlist_libraries = await self._get_playlists()
        for playlist_library in playlist_libraries:
            stream = (
                self._client.playlists.parent(playlist_library[ITEM_KEY_ID])
                .enable_userdata()
                .stream(100)
            )
            batch: list[JellyPlaylist] = []
            async for playlist in stream:
                if (
                    ITEM_KEY_MEDIA_TYPE in playlist
                    and playlist[ITEM_KEY_MEDIA_TYPE] != MEDIA_TYPE_AUDIO
                ):
                    continue
                batch.append(playlist)
                if len(batch) == 100:
                    for item in await self._enrich_playlists(batch):
                        yield item
                    batch = []
            if batch:
                for item in await self._enrich_playlists(batch):
                    yield item

    async def get_album(self, prov_album_id: str) -> Album:
        """Get full album details by id."""
        try:
            album = await self._client.get_album(prov_album_id)
        except NotFound:
            raise MediaNotFoundError(f"Item {prov_album_id} not found")
        return parse_album(self.logger, self.instance_id, self._client, album)

    @use_cache(3600)  # Cache for 1 hour
    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """Get album tracks for given album id."""
        jellyfin_album_tracks = (
            await self._client.tracks.parent(prov_album_id)
            .enable_userdata()
            .fields(*TRACK_FIELDS)
            .request()
        )
        return [
            parse_track(self.logger, self.instance_id, self._client, jellyfin_album_track)
            for jellyfin_album_track in jellyfin_album_tracks["Items"]
        ]

    @use_cache(60 * 15)  # Cache for 15 minutes
    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Get full artist details by id."""
        if prov_artist_id == UNKNOWN_ARTIST:
            artist = Artist(
                item_id=UNKNOWN_ARTIST,
                name=UNKNOWN_ARTIST,
                provider=self.instance_id,
                provider_mappings={
                    ProviderMapping(
                        item_id=UNKNOWN_ARTIST,
                        provider_domain=self.domain,
                        provider_instance=self.instance_id,
                    )
                },
            )
            artist.mbid = UNKNOWN_ARTIST_ID_MBID
            return artist

        try:
            jellyfin_artist = await self._client.get_artist(prov_artist_id)
        except NotFound:
            raise MediaNotFoundError(f"Item {prov_artist_id} not found")
        return parse_artist(self.logger, self.instance_id, self._client, jellyfin_artist)

    @use_cache(60 * 15)  # Cache for 15 minutes
    async def get_track(self, prov_track_id: str) -> Track:
        """Get full track details by id."""
        try:
            jellyfin_track = await self._client.get_track(prov_track_id)
        except NotFound:
            raise MediaNotFoundError(f"Item {prov_track_id} not found")
        track = parse_track(self.logger, self.instance_id, self._client, jellyfin_track)
        try:
            raw = await self._client._session.get_json(f"/Audio/{prov_track_id}/Lyrics", params={})
        except SessionNotFound:
            return track
        except ClientError as err:
            self.logger.debug("Could not fetch lyrics for %s: %s", prov_track_id, err)
            return track
        track.metadata.lyrics, track.metadata.lrc_lyrics = parse_lyrics(raw)
        return track

    @use_cache(60 * 15)  # Cache for 15 minutes
    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Get full playlist details by id."""
        try:
            playlist = await self._client.get_playlist(prov_playlist_id)
        except NotFound:
            raise MediaNotFoundError(f"Item {prov_playlist_id} not found")
        result = parse_playlist(self.instance_id, self._client, playlist)
        result.is_editable = await self._can_edit_playlist(prov_playlist_id)
        return result

    async def add_playlist_tracks(self, prov_playlist_id: str, prov_track_ids: list[str]) -> None:
        """Append tracks to a playlist using the connected Jellyfin account."""
        if not prov_track_ids:
            return
        await self._edit_playlist_items(
            prov_playlist_id,
            "POST",
            {"ids": ",".join(prov_track_ids), "userId": self._client._user_id},
        )

    async def remove_playlist_tracks(
        self, prov_playlist_id: str, positions_to_remove: tuple[int, ...]
    ) -> None:
        """Remove the selected one-based playlist positions."""
        if not positions_to_remove:
            return
        if any(position < 1 for position in positions_to_remove):
            raise InvalidDataError("Playlist positions must be positive")
        entry_ids = await self._get_playlist_entry_ids(prov_playlist_id)
        removed = [
            _entry_id_at(entry_ids, position) for position in sorted(set(positions_to_remove))
        ]
        # Jellyfin removes every entry that shares the given entry id
        entry_counts = Counter(entry_ids)
        if any(entry_counts[entry_id] != count for entry_id, count in Counter(removed).items()):
            raise InvalidDataError(
                "Jellyfin can only remove all copies of a track that is in the playlist "
                "more than once"
            )
        await self._edit_playlist_items(
            prov_playlist_id, "DELETE", {"entryIds": ",".join(dict.fromkeys(removed))}
        )

    async def move_playlist_track(
        self, prov_playlist_id: str, from_position: int, to_position: int
    ) -> None:
        """Move one track of a playlist to another position (both 1-based)."""
        await self.move_playlist_tracks(prov_playlist_id, [from_position], to_position)

    async def move_playlist_tracks(
        self, prov_playlist_id: str, positions: Sequence[int], to_position: int | None = None
    ) -> None:
        """Move tracks of a playlist as one block to another position (all 1-based)."""
        entry_ids = await self._get_playlist_entry_ids(prov_playlist_id)
        if to_position is None:
            to_position = len(entry_ids) - len(positions) + 1
        steps = playlist_block_move_steps(len(entry_ids), positions, to_position)
        moves = _plan_jellyfin_moves(entry_ids, steps)
        try:
            for entry_id, new_index in moves:
                await self._send_request(
                    "POST", f"/Playlists/{prov_playlist_id}/Items/{entry_id}/Move/{new_index}"
                )
        finally:
            await self.forget_playlist_tracks(prov_playlist_id)

    @use_cache(3600)  # Cache for 1 hour
    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Get playlist tracks."""
        result: list[Track] = []
        playlist_items = (
            await self._client.tracks.in_playlist(prov_playlist_id)
            .enable_userdata()
            .fields(*TRACK_FIELDS)
            .limit(100)
            .start_index(page * 100)
            .request()
        )
        for index, jellyfin_track in enumerate(playlist_items["Items"], 1):
            pos = (page * 100) + index
            try:
                if track := parse_track(
                    self.logger, self.instance_id, self._client, jellyfin_track
                ):
                    track.position = pos
                    result.append(track)
            except (KeyError, ValueError) as err:
                self.logger.error(
                    "Skipping track %s: %s", jellyfin_track.get(ITEM_KEY_NAME, index), str(err)
                )
        return result

    @use_cache(3600)  # Cache for 1 hour
    async def get_artist_albums(self, prov_artist_id: str) -> list[Album]:
        """Get a list of albums for the given artist."""
        albums = (
            await self._client.albums.parent(prov_artist_id)
            .fields(*ALBUM_FIELDS)
            .enable_userdata()
            .request()
        )
        return [
            parse_album(self.logger, self.instance_id, self._client, album)
            for album in albums["Items"]
        ]

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Return the content details for the given track when it will be streamed."""
        try:
            jellyfin_track = await self._get_raw_track(item_id)
        except NotFound:
            raise MediaNotFoundError(f"Item {item_id} not found")
        # a static stream is always the original file, which Jellyfin never transcodes
        url = set_api_key(
            f"{self._client.base_url}/Audio/{jellyfin_track[ITEM_KEY_ID]}/stream?static=true",
            self._client._access_token,
        )
        runtime_ticks = jellyfin_track.get(ITEM_KEY_RUNTIME_TICKS)
        stream_details = StreamDetails(
            item_id=jellyfin_track[ITEM_KEY_ID],
            provider=self.instance_id,
            audio_format=audio_format(jellyfin_track),
            stream_type=StreamType.HTTP,
            duration=(
                int(runtime_ticks / 10000000)  # 10000000 ticks per second
                if runtime_ticks is not None
                else None
            ),
            path=url,
            can_seek=True,
            allow_seek=True,
            verify_ssl=self._verify_ssl,
        )
        if loudness := parse_loudness(jellyfin_track):
            stream_details.loudness, stream_details.loudness_album = loudness
            self.mass.create_task(
                self.mass.streams.audio_analysis.set_track_loudness(
                    item_id=stream_details.item_id,
                    provider_instance_id_or_domain=self.instance_id,
                    loudness=stream_details.loudness,
                    loudness_album=stream_details.loudness_album,
                )
            )
        return stream_details

    @use_cache(3600)  # Cache for 1 hour
    async def get_similar_tracks(self, prov_track_id: str, limit: int = 25) -> list[Track]:
        """Retrieve a dynamic list of tracks based on the provided item."""
        resp = await self._client.get_similar_tracks(
            prov_track_id, limit=limit, fields=TRACK_FIELDS
        )
        return [
            parse_track(self.logger, self.instance_id, self._client, track)
            for track in resp["Items"]
        ]

    async def _search_track(self, search_query: str, limit: int) -> list[Track]:
        resultset = (
            await self._client.tracks.search_term(search_query)
            .limit(limit)
            .enable_userdata()
            .fields(*TRACK_FIELDS)
            .request()
        )
        tracks = []
        for item in resultset["Items"]:
            tracks.append(parse_track(self.logger, self.instance_id, self._client, item))
        return tracks

    async def _search_album(self, search_query: str, limit: int) -> list[Album]:
        # an "Artist - Album" style query: search on the album part only
        albumname = search_query.split(" - ", 1)[1] if " - " in search_query else search_query
        resultset = (
            await self._client.albums.search_term(albumname)
            .limit(limit)
            .enable_userdata()
            .fields(*ALBUM_FIELDS)
            .request()
        )
        albums = []
        for item in resultset["Items"]:
            albums.append(parse_album(self.logger, self.instance_id, self._client, item))
        return albums

    async def _search_artist(self, search_query: str, limit: int) -> list[Artist]:
        resultset = (
            await self._client.artists.search_term(search_query)
            .limit(limit)
            .enable_userdata()
            .fields(*ARTIST_FIELDS)
            .request()
        )
        artists = []
        for item in resultset["Items"]:
            artists.append(parse_artist(self.logger, self.instance_id, self._client, item))
        return artists

    async def _search_playlist(self, search_query: str, limit: int) -> list[Playlist]:
        resultset = (
            await self._client.playlists.search_term(search_query)
            .limit(limit)
            .enable_userdata()
            .request()
        )
        return await self._enrich_playlists(resultset["Items"])

    async def _get_music_libraries(self) -> list[JellyMediaLibrary]:
        """Return all supported libraries a user has access to."""
        response = await self._client.get_media_folders()
        libraries = response["Items"]
        result = []
        for library in libraries:
            if library.get(ITEM_KEY_COLLECTION_TYPE) == COLLECTION_TYPE_MUSIC:
                result.append(library)
        return result

    async def _get_playlists(self) -> list[JellyMediaLibrary]:
        """Return all supported libraries a user has access to."""
        response = await self._client.get_media_folders()
        libraries = response["Items"]
        result = []
        for library in libraries:
            if library.get(ITEM_KEY_COLLECTION_TYPE) == COLLECTION_TYPE_PLAYLISTS:
                result.append(library)
        return result

    async def _get_raw_track(self, item_id: str) -> JellyTrack:
        """Fetch a track item as raw JSON, keeping the fields aiojellyfin's decoder loses."""
        client = self._client
        # aiojellyfin's (unmaintained) TypedDict decoder truncates NormalizationGain to int
        # and drops AlbumNormalizationGain, so fetch the raw JSON through its session instead
        raw = await client._session.get_json(
            f"/Users/{client._user_id}/Items/{item_id}", params={"Fields": DEFAULT_FIELDS}
        )
        if raw.get(ITEM_KEY_TYPE) != ItemType.Audio:
            raise NotFound(item_id)
        return cast("JellyTrack", raw)

    async def _enrich_playlists(self, items: list[JellyPlaylist]) -> list[Playlist]:
        """Add cached edit permissions to a playlist listing, preserving its order."""
        playlists = [parse_playlist(self.instance_id, self._client, item) for item in items]
        async with TaskGroup() as group:
            permissions = [
                group.create_task(self._can_edit_playlist(item.item_id)) for item in playlists
            ]
        for playlist, permission in zip(playlists, permissions, strict=True):
            playlist.is_editable = permission.result()
        return playlists

    @use_cache(60 * 5)
    async def _can_edit_playlist(self, playlist_id: str) -> bool:
        """Return the connected user's edit permission, cached for five minutes."""
        async with self._playlist_permission_semaphore:
            try:
                permission = await self._client._session.get_json(
                    f"/Playlists/{playlist_id}/Users/{self._client._user_id}", params={}
                )
            except SessionNotFound:
                return False
            except (ClientError, TimeoutError) as err:
                if isinstance(err, ClientResponseError) and err.status == 401:
                    raise
                if not isinstance(err, ClientResponseError) or err.status != 403:
                    self.logger.warning(
                        "Unable to check edit permission for Jellyfin playlist %s (%s); "
                        "keeping it read-only",
                        playlist_id,
                        type(err).__name__,
                    )
                return False
        return permission.get("CanEdit") is True

    async def _edit_playlist_items(
        self, playlist_id: str, method: str, params: dict[str, str]
    ) -> None:
        """Edit playlist entries using the connection's authenticated session."""
        key = "ids" if method == "POST" else "entryIds"
        try:
            # 100 Jellyfin IDs leave ample room below Kestrel's 8 KiB request-line limit.
            for batch in batched(params[key].split(","), 100, strict=False):
                await self._send_request(
                    method,
                    f"/Playlists/{playlist_id}/Items",
                    {**params, key: ",".join(batch)},
                )
        finally:
            await self.forget_playlist_tracks(playlist_id)

    async def _get_playlist_entry_ids(self, playlist_id: str) -> list[str | None]:
        """Return the entry id of every playlist position, in playlist order."""
        entry_ids: list[str | None] = []
        while True:
            result = await self._client._session.get_json(
                f"/Playlists/{playlist_id}/Items",
                params={
                    "userId": self._client._user_id,
                    "startIndex": str(len(entry_ids)),
                    "limit": "100",
                },
            )
            entry_ids.extend(item.get("PlaylistItemId") for item in result["Items"])
            if not result["Items"] or len(entry_ids) >= result["TotalRecordCount"]:
                return entry_ids

    async def _send_request(
        self, method: str, path: str, params: dict[str, str] | None = None
    ) -> None:
        """Send a write request using the connection's authenticated session."""
        # aiojellyfin has no playlist writers; reuse its authenticated session settings.
        config = self._client._session_config
        async with config.session.request(
            method,
            f"{self._client.base_url}{path}",
            params=params,
            headers={
                "Authorization": config.authentication_header(self._client._access_token),
                "User-Agent": config.user_agent,
            },
            ssl=config.verify_ssl,
            raise_for_status=True,
        ) as response:
            await response.read()


def _entry_id_at(entry_ids: list[str | None], position: int) -> str:
    """Return the entry id at a one-based playlist position."""
    if not 1 <= position <= len(entry_ids) or not (entry_id := entry_ids[position - 1]):
        raise InvalidDataError("Playlist position is unavailable or has no entry ID")
    return entry_id


def _plan_jellyfin_moves(
    entry_ids: list[str | None], steps: list[tuple[int, int]]
) -> list[tuple[str, int]]:
    """Return the (entry id, zero-based index) Move calls for the single-track steps."""
    current = list(entry_ids)
    moves: list[tuple[str, int]] = []
    for from_position, to_position in steps:
        entry_id = _entry_id_at(current, from_position)
        # Jellyfin looks up the moved entry, and the entry it lands after, by entry id and
        # takes the first match, so both must be the first copy of their track
        anchor = to_position - 1 if 1 < to_position < len(current) else from_position
        if any(current.index(current[pos - 1]) != pos - 1 for pos in (from_position, anchor)):
            raise InvalidDataError(
                "Jellyfin cannot move a repeated copy of a track, or place a track right after one"
            )
        current.insert(to_position - 1, current.pop(from_position - 1))
        moves.append((entry_id, to_position - 1))
    return moves
