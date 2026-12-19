"""MPD Library provider: the music library of an MPD server as a music source."""

from __future__ import annotations

import asyncio
import os
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote

from mpd import CommandError, FailureResponseCode
from music_assistant_models.enums import ContentType, MediaType, ProviderFeature, StreamType
from music_assistant_models.errors import (
    InvalidDataError,
    MediaNotFoundError,
    MusicAssistantError,
)
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaItemType,
    Playlist,
    SearchResults,
    Track,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import CONF_PASSWORD, CONF_PORT, DB_TABLE_PROVIDER_MAPPINGS
from music_assistant.controllers.webserver.helpers.auth_middleware import system_auth_context
from music_assistant.helpers.process import open_in_thread
from music_assistant.helpers.security import open_real_path
from music_assistant.models.music_provider import MusicProvider

from .connection import MPDLibraryConnection
from .constants import (
    ACCESS_LOCAL,
    ALL_SONGS_FILTER,
    CONF_AUDIO_ACCESS,
    CONF_HOST,
    CONF_HTTP_BASE_URL,
    CONF_MUSIC_DIRECTORY,
    DEFAULT_PORT,
    FOLDERS_PATH,
    SYNC_DEBOUNCE,
    SYNC_PAGE_SIZE,
)
from .filters import tag_contains, tag_equals
from .parsers import ALBUM_IMAGE_PREFIX, SongParser, album_id, is_stream_uri, split_album_id

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Sequence

# the features that change stored playlists, offered only when MPD lets this client do that
PLAYLIST_EDIT_FEATURES = frozenset(
    {
        ProviderFeature.PLAYLIST_TRACKS_EDIT,
        ProviderFeature.PLAYLIST_TRACKS_MOVE,
        ProviderFeature.PLAYLIST_CREATE_TRACKS,
    }
)
_LIBRARY_MEDIA_TYPES = (MediaType.ARTIST, MediaType.ALBUM, MediaType.TRACK)


class MPDLibraryProvider(MusicProvider):
    """
    The music library of an MPD server.

    What is in the library and the stored playlists come from MPD; the audio is read from
    MPD's music directory, as a local folder or through an HTTP server that serves it.
    """

    _connection: MPDLibraryConnection
    _parser: SongParser
    _music_directory: str | None
    _real_music_directory: str | None
    _http_base_url: str | None
    _can_read_pictures: bool
    _watch_task: asyncio.Task[None] | None
    _pending_sync_types: set[MediaType]
    _synced_db_update: str | None
    # the Last-Modified of each song as the library stores it, while a track sync runs
    _stored_song_versions: dict[str, str | None] | None

    @property
    def is_streaming_provider(self) -> bool:
        """Return False: the catalogue of the server is its library."""
        return False

    async def handle_async_init(self) -> None:
        """Connect to MPD and start following the changes of its library."""
        self._parser = SongParser(self.instance_id, self.domain)
        self._watch_task = None
        self._pending_sync_types = set()
        self._synced_db_update = None
        self._stored_song_versions = None
        self._music_directory = None
        self._real_music_directory = None
        self._http_base_url = None
        if self.get_setup_value(CONF_AUDIO_ACCESS) == ACCESS_LOCAL:
            self._music_directory = str(self.get_setup_value(CONF_MUSIC_DIRECTORY))
            self._real_music_directory = await asyncio.to_thread(
                os.path.realpath, self._music_directory
            )
        else:
            self._http_base_url = str(self.get_setup_value(CONF_HTTP_BASE_URL)).rstrip("/")
        password = self.get_setup_value(CONF_PASSWORD)
        self._connection = MPDLibraryConnection(
            host=str(self.get_setup_value(CONF_HOST)),
            port=int(cast("int", self.get_setup_value(CONF_PORT) or DEFAULT_PORT)),
            password=str(password) if password else None,
            logger=self.logger,
        )
        await self._connection.connect()
        commands = set(await self._connection.command("commands"))
        self._can_read_pictures = "readpicture" in commands
        if "playlistadd" not in commands:
            self._supported_features -= PLAYLIST_EDIT_FEATURES
        # what MPD reports is handled as the server, not as the user whose setup loaded this
        with system_auth_context():
            self._watch_task = self.mass.create_task(
                self._connection.watch(("database", "stored_playlist"), self._on_mpd_change)
            )

    async def unload(self, is_removed: bool = False) -> None:
        """
        Stop following MPD and close the connection.

        :param is_removed: Whether the provider is removed rather than only unloaded.
        """
        self.mass.cancel_timer(self._sync_timer_id)
        if self._watch_task is not None:
            self._watch_task.cancel()
            self._watch_task = None
        self._connection.close()
        await super().unload(is_removed)

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Return all songs of the MPD database."""
        async for song in self._walk_songs(MediaType.TRACK):
            try:
                track = self._parser.track(song)
            except (MusicAssistantError, ValueError, KeyError) as err:
                self.report_skipped_sync_item(MediaType.TRACK, song.get("file"), err)
                continue
            if self._stored_song_versions is not None:
                await self._refresh_changed_track(track)
            yield track

    async def get_library_albums(self) -> AsyncGenerator[Album]:
        """Return all albums of the MPD database."""
        seen: set[str] = set()
        async for song in self._walk_songs(MediaType.ALBUM):
            prov_album_id = album_id(song)
            if prov_album_id is None or prov_album_id in seen:
                continue
            seen.add(prov_album_id)
            try:
                if album := self._parser.album(song):
                    yield album
            except (MusicAssistantError, ValueError, KeyError) as err:
                self.report_skipped_sync_item(MediaType.ALBUM, prov_album_id, err)

    async def get_library_artists(self) -> AsyncGenerator[Artist]:
        """Return all artists of the MPD database, of songs and of albums."""
        seen: set[str] = set()
        async for song in self._walk_songs(MediaType.ARTIST):
            try:
                track = self._parser.track(song)
            except (MusicAssistantError, ValueError, KeyError) as err:
                self.report_skipped_sync_item(MediaType.ARTIST, None, err)
                continue
            album_artists = track.album.artists if isinstance(track.album, Album) else []
            for artist in (*track.artists, *album_artists):
                if isinstance(artist, Artist) and artist.item_id not in seen:
                    seen.add(artist.item_id)
                    yield artist

    async def get_library_playlists(self) -> AsyncGenerator[Playlist]:
        """Return the stored playlists of MPD."""
        for name in await self._playlist_names():
            yield self._parser.playlist(name, self._can_edit_playlists)

    async def get_track(self, prov_track_id: str) -> Track:
        """
        Return a track by its id.

        :param prov_track_id: The uri of the song, or a stream URL of a stored playlist.
        """
        if is_stream_uri(prov_track_id):
            return self._parser.stream_track({"file": prov_track_id})
        return self._parser.track(await self._get_song(prov_track_id))

    async def get_album(self, prov_album_id: str) -> Album:
        """
        Return an album by its id.

        :param prov_album_id: The provider id of the album.
        """
        songs = await self._album_songs(prov_album_id)
        if not songs or (album := self._parser.album(songs[0])) is None:
            raise MediaNotFoundError(f"Album not found: {prov_album_id}")
        return album

    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """
        Return the tracks of an album, in album order.

        :param prov_album_id: The provider id of the album.
        """
        tracks: list[Track] = []
        for song in await self._album_songs(prov_album_id):
            await asyncio.sleep(0)
            tracks.append(self._parser.track(song))
        return sorted(tracks, key=lambda track: (track.disc_number, track.track_number, track.name))

    async def get_artist(self, prov_artist_id: str) -> Artist:
        """
        Return an artist by its id.

        :param prov_artist_id: The name of the artist.
        """
        if not await self._artist_songs(prov_artist_id, limit=1):
            raise MediaNotFoundError(f"Artist not found: {prov_artist_id}")
        return self._parser.artist(prov_artist_id)

    async def get_artist_albums(self, prov_artist_id: str) -> list[Album]:
        """
        Return the albums an artist made or plays on.

        :param prov_artist_id: The name of the artist.
        """
        albums: dict[str, Album] = {}
        for song in await self._artist_songs(prov_artist_id):
            await asyncio.sleep(0)
            prov_album_id = album_id(song)
            if prov_album_id is None or prov_album_id in albums:
                continue
            if album := self._parser.album(song):
                albums[prov_album_id] = album
        return list(albums.values())

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """
        Return a stored playlist by its name.

        :param prov_playlist_id: The name of the stored playlist.
        """
        if prov_playlist_id not in await self._playlist_names():
            raise MediaNotFoundError(f"Playlist not found: {prov_playlist_id}")
        return self._parser.playlist(prov_playlist_id, self._can_edit_playlists)

    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """
        Return the tracks of a stored playlist, all on the first page.

        :param prov_playlist_id: The name of the stored playlist.
        :param page: The page; MPD returns a playlist whole, so every later page is empty.
        """
        if page > 0:
            return []
        try:
            entries = await self._connection.command("listplaylistinfo", prov_playlist_id)
        except CommandError as err:
            if err.errno == FailureResponseCode.NO_EXIST:
                raise MediaNotFoundError(f"Playlist not found: {prov_playlist_id}") from err
            raise
        tracks: list[Track] = []
        for position, entry in enumerate(entries, 1):
            await asyncio.sleep(0)
            uri = str(entry.get("file", ""))
            if "://" in uri and not is_stream_uri(uri):
                # e.g. a file:// URL, which could name a file outside the music directory
                self.logger.debug("Skipping %s of playlist %s", uri, prov_playlist_id)
                continue
            try:
                track = self._parser.track(entry)
            except (MusicAssistantError, ValueError, KeyError) as err:
                self.logger.warning(
                    "Skipping entry %s of playlist %s: %s", position, prov_playlist_id, err
                )
                continue
            track.position = position
            tracks.append(track)
        return tracks

    async def add_playlist_tracks(self, prov_playlist_id: str, prov_track_ids: list[str]) -> None:
        """
        Add tracks to the end of a stored playlist.

        :param prov_playlist_id: The name of the stored playlist.
        :param prov_track_ids: The uris of the songs to add.
        """
        for uri in prov_track_ids:
            await self._connection.command("playlistadd", prov_playlist_id, uri)

    async def remove_playlist_tracks(
        self, prov_playlist_id: str, positions_to_remove: tuple[int, ...]
    ) -> None:
        """
        Remove tracks from a stored playlist.

        :param prov_playlist_id: The name of the stored playlist.
        :param positions_to_remove: The positions of the tracks, 1-based.
        """
        # from the end, so the positions still to remove stay where they are
        for position in sorted(set(positions_to_remove), reverse=True):
            await self._connection.command("playlistdelete", prov_playlist_id, position - 1)

    async def move_playlist_track(
        self, prov_playlist_id: str, from_position: int, to_position: int
    ) -> None:
        """
        Move one track of a stored playlist to another position.

        :param prov_playlist_id: The name of the stored playlist.
        :param from_position: The current position of the track, 1-based.
        :param to_position: The position the track ends up at, 1-based.
        """
        try:
            await self._connection.command(
                "playlistmove", prov_playlist_id, from_position - 1, to_position - 1
            )
        except CommandError as err:
            if err.errno == FailureResponseCode.ARG:
                raise InvalidDataError(f"Position outside playlist {prov_playlist_id}") from err
            raise

    async def create_playlist(self, name: str, media_types: set[MediaType]) -> Playlist:
        """
        Create an empty stored playlist.

        :param name: The name of the new playlist.
        :param media_types: The media types the playlist holds; MPD playlists hold tracks.
        """
        if name in await self._playlist_names():
            raise InvalidDataError(f"A playlist named {name} exists already")
        # MPD has no command that creates an empty playlist: add a song and remove it again
        songs = await self._connection.command("find", ALL_SONGS_FILTER, "window", "0:1")
        if not songs:
            raise InvalidDataError("Unable to create a playlist in an empty MPD database")
        await self._connection.command("playlistadd", name, songs[0]["file"])
        await self._connection.command("playlistdelete", name, 0)
        return self._parser.playlist(name, is_editable=True)

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """
        Return how to stream a song or a stream URL of a stored playlist.

        :param item_id: The uri of the song, or the stream URL.
        :param media_type: The media type of the item.
        """
        if is_stream_uri(item_id):
            return StreamDetails(
                provider=self.instance_id,
                item_id=item_id,
                audio_format=AudioFormat(content_type=ContentType.UNKNOWN),
                media_type=media_type,
                stream_type=StreamType.HTTP,
                path=item_id,
                allow_seek=False,
                can_seek=False,
            )
        track = self._parser.track(await self._get_song(item_id))
        mapping = next(iter(track.provider_mappings))
        if self._music_directory is not None:
            stream_type = StreamType.LOCAL_FILE
            path = os.path.join(self._music_directory, *PurePosixPath(item_id).parts)
        else:
            stream_type = StreamType.HTTP
            path = f"{self._http_base_url}/{quote(item_id)}"
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=mapping.audio_format,
            media_type=media_type,
            stream_type=stream_type,
            path=path,
            duration=track.duration or None,
            allow_seek=True,
            can_seek=True,
        )

    async def open_local_file(self, path: str) -> int | None:
        """
        Open a file of the music directory for playback.

        :param path: The absolute path of the file.
        :raises MediaNotFoundError: If the file can not be read or lies outside the directory.
        """
        try:
            return await open_in_thread(self._open_file, path, os.O_RDONLY)
        except OSError as err:
            raise MediaNotFoundError(
                f"Unable to read {path}: {err}. Check that the music directory of MPD "
                f"({self._music_directory}) is reachable from Music Assistant."
            ) from err

    async def resolve_image(self, path: str) -> str | bytes | None:
        """
        Return the picture of a song or an album, None if MPD has none.

        :param path: A song uri, or an album id behind the album image prefix.
        """
        if path.startswith(ALBUM_IMAGE_PREFIX):
            songs = await self._album_songs(path.removeprefix(ALBUM_IMAGE_PREFIX))
            if not songs:
                return None
            uri = str(songs[0]["file"])
            # an album is best shown by the cover file of its folder
            commands = ["albumart", "readpicture"]
        else:
            uri = path
            commands = ["readpicture", "albumart"]
        for command in commands:
            if command == "readpicture" and not self._can_read_pictures:
                continue
            try:
                result = await self._connection.command(command, uri)
            except CommandError as err:
                if err.errno != FailureResponseCode.NO_EXIST:
                    self.logger.debug("%s of %s failed: %s", command, uri, err)
                continue
            if picture := result.get("binary"):
                return bytes(picture)
        return None

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Browse the library, also by the folders of the music directory.

        :param path: The path to browse, e.g. <instance_id>://folders/Artist/Album.
        """
        base, _, subpath = path.partition("://")
        if subpath == FOLDERS_PATH or subpath.startswith(f"{FOLDERS_PATH}/"):
            directory = subpath.removeprefix(FOLDERS_PATH).removeprefix("/")
            return await self._browse_folder(f"{base}://", directory)
        items = await super().browse(path)
        if subpath:
            return items
        folders = BrowseFolder(
            item_id=FOLDERS_PATH,
            provider=self.instance_id,
            path=f"{base}://{FOLDERS_PATH}",
            name="Folders",
            translation_key="mpd_library_folders",
        )
        return [folders, *items]

    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 5
    ) -> SearchResults:
        """
        Search the MPD database and the stored playlists.

        :param search_query: The text to look for.
        :param media_types: The media types to return.
        :param limit: The most items to return per media type.
        """
        result = SearchResults()
        query = search_query.strip()
        if not query:
            return result
        if MediaType.TRACK in media_types:
            songs = await self._search(tag_contains("any", query), limit)
            result.tracks = [self._parser.track(song) for song in songs]
        if MediaType.ALBUM in media_types:
            albums: dict[str, Album] = {}
            for song in await self._search(tag_contains("album", query), limit * 20):
                await asyncio.sleep(0)
                prov_album_id = album_id(song)
                if prov_album_id and prov_album_id not in albums and len(albums) < limit:
                    if album := self._parser.album(song):
                        albums[prov_album_id] = album
            result.albums = list(albums.values())
        if MediaType.ARTIST in media_types:
            result.artists = await self._search_artists(query, limit)
        if MediaType.PLAYLIST in media_types:
            folded = query.casefold()
            result.playlists = [
                self._parser.playlist(name, self._can_edit_playlists)
                for name in await self._playlist_names()
                if folded in name.casefold()
            ][:limit]
        return result

    @property
    def _can_edit_playlists(self) -> bool:
        """Return whether MPD lets the provider change stored playlists."""
        return ProviderFeature.PLAYLIST_TRACKS_EDIT in self.supported_features

    @property
    def _sync_timer_id(self) -> str:
        """Return the id of the timer that starts a sync after MPD reported a change."""
        return f"mpd_library_sync_{self.instance_id}"

    def _open_file(self, path: str, flags: int) -> int:
        """
        Open a file of the music directory, like os.open. NOT async friendly.

        :param path: The absolute path to open.
        :param flags: The flags for os.open.
        :raises MediaNotFoundError: If the path lies outside the music directory.
        """
        if self._real_music_directory is None:
            raise MediaNotFoundError(f"{path} is not a local file of this source")
        return open_real_path(self._real_music_directory, path, flags)

    async def _sync_library_tracks(self) -> set[int]:
        """Sync the songs of MPD to the library, with the new tags of songs that changed."""
        rows = await self.mass.music.database.get_rows_from_query(
            f"SELECT provider_item_id, details FROM {DB_TABLE_PROVIDER_MAPPINGS} "
            "WHERE provider_instance = :instance AND media_type = :media_type",
            {"instance": self.instance_id, "media_type": MediaType.TRACK.value},
            limit=0,
        )
        self._stored_song_versions = {row["provider_item_id"]: row["details"] for row in rows}
        try:
            return await super()._sync_library_tracks()
        finally:
            self._stored_song_versions = None

    async def _refresh_changed_track(self, track: Track) -> None:
        """
        Write a library track again, from scratch, when its song changed since the last sync.

        The library sync only adds new tracks and merges into stored ones, which keeps their
        old name, version and artists: a song MPD reports changed replaces them instead.

        :param track: The track, as MPD reports it now.
        """
        assert self._stored_song_versions is not None
        mapping = next(iter(track.provider_mappings))
        if track.item_id not in self._stored_song_versions or (
            self._stored_song_versions[track.item_id] == mapping.details
        ):
            return
        for prov_map in track.provider_mappings:
            prov_map.in_library = True  # an overwrite stores the mappings again
        try:
            await self.mass.music.tracks.add_item_to_library(track, overwrite_existing=True)
        except MusicAssistantError as err:
            # the sync goes on with this track as it is, and tries again next time
            self.logger.warning("Updating the changed song %s failed: %s", track.item_id, err)
        else:
            self._stored_song_versions[track.item_id] = mapping.details

    async def _walk_songs(self, media_type: MediaType) -> AsyncGenerator[dict[str, Any]]:
        """
        Return every song of the MPD database, a page at a time.

        When the database changes during the walk, the songs may not be complete: the
        sync of the media type then keeps what it did not see, and a new sync is planned.

        :param media_type: The media type the walk is for.
        """
        db_update_before = (await self._connection.command("stats")).get("db_update")
        async for song in self._paged_songs("find", ALL_SONGS_FILTER):
            yield song
        db_update_after = (await self._connection.command("stats")).get("db_update")
        if db_update_after != db_update_before:
            self.report_skipped_sync_item(
                media_type, None, InvalidDataError("The MPD database changed during the sync")
            )
            self._schedule_sync([media_type])
        else:
            self._synced_db_update = db_update_after

    async def _paged_songs(self, command: str, expression: str) -> AsyncGenerator[dict[str, Any]]:
        """
        Return the songs a find or search matches, fetching them a page at a time.

        :param command: "find" (exact, case matters) or "search" (case ignored).
        :param expression: The filter expression.
        """
        offset = 0
        while True:
            window = f"{offset}:{offset + SYNC_PAGE_SIZE}"
            page = await self._connection.command(command, expression, "window", window)
            for song in page:
                # a caller may skip most songs: let other tasks run for each one
                await asyncio.sleep(0)
                if "file" in song:
                    yield song
            if len(page) < SYNC_PAGE_SIZE:
                return
            offset += SYNC_PAGE_SIZE

    async def _get_song(self, uri: str) -> dict[str, Any]:
        """
        Return a song of the MPD database by its uri.

        :param uri: The uri of the song.
        """
        songs = await self._connection.command("find", tag_equals("file", uri))
        if not songs:
            raise MediaNotFoundError(f"Track not found: {uri}")
        return cast("dict[str, Any]", songs[0])

    async def _album_songs(self, prov_album_id: str) -> list[dict[str, Any]]:
        """
        Return the songs of an album.

        :param prov_album_id: The provider id of the album.
        """
        _artist, album_name = split_album_id(prov_album_id)
        songs: list[dict[str, Any]] = []
        # a common album name ("Greatest Hits") matches many albums
        async for song in self._paged_songs("find", tag_equals("album", album_name)):
            if album_id(song) == prov_album_id:
                songs.append(song)
        return songs

    async def _artist_songs(self, name: str, limit: int | None = None) -> list[dict[str, Any]]:
        """
        Return songs of an artist: songs it is the album artist or one of the artists of.

        :param name: The name of the artist.
        :param limit: The most songs to return, None for all.
        """
        songs: dict[str, dict[str, Any]] = {}
        # an artist may be one of several named in one tag ("A feat. B", "A; B"), which
        # only a search finds; the parsed artists tell whether the song really is theirs
        for expression in (tag_contains("albumartist", name), tag_contains("artist", name)):
            # a short name ("Air") is part of many others ("Air Supply"): page through all
            # matches until the artist is found, not only the first few
            async for song in self._paged_songs("search", expression):
                if song["file"] in songs:
                    continue
                track = self._parser.track(song)
                album_artists = track.album.artists if isinstance(track.album, Album) else []
                if any(artist.name == name for artist in (*track.artists, *album_artists)):
                    songs[song["file"]] = song
                    if limit is not None and len(songs) >= limit:
                        return list(songs.values())
        return list(songs.values())

    async def _search(self, expression: str, limit: int) -> list[dict[str, Any]]:
        """
        Return the songs a search finds, ignoring case.

        :param expression: The filter expression.
        :param limit: The most songs to return.
        """
        songs = await self._connection.command("search", expression, "window", f"0:{limit}")
        return [song for song in songs if "file" in song]

    async def _search_artists(self, query: str, limit: int) -> list[Artist]:
        """
        Return the artists whose name contains a text, ignoring case.

        :param query: The text to look for.
        :param limit: The most artists to return.
        """
        folded = query.casefold()
        artists: dict[str, Artist] = {}
        for tag in ("albumartist", "artist"):
            for song in await self._search(tag_contains(tag, query), limit * 20):
                await asyncio.sleep(0)
                track = self._parser.track(song)
                album_artists = track.album.artists if isinstance(track.album, Album) else []
                for artist in (*album_artists, *track.artists):
                    if (
                        isinstance(artist, Artist)
                        and folded in artist.name.casefold()
                        and artist.item_id not in artists
                        and len(artists) < limit
                    ):
                        artists[artist.item_id] = artist
        return list(artists.values())

    async def _playlist_names(self) -> list[str]:
        """Return the names of the stored playlists."""
        playlists = await self._connection.command("listplaylists")
        return [str(playlist["playlist"]) for playlist in playlists if "playlist" in playlist]

    async def _browse_folder(
        self, base_path: str, directory: str
    ) -> list[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Return the subfolders and songs of a folder of the music directory.

        :param base_path: The browse path of the provider, e.g. <instance_id>://.
        :param directory: The folder, relative to the music directory; empty for its root.
        """
        try:
            entries = await self._connection.command("lsinfo", directory)
        except CommandError as err:
            if err.errno == FailureResponseCode.NO_EXIST:
                raise MediaNotFoundError(f"Folder not found: {directory}") from err
            raise
        items: list[MediaItemType | ItemMapping | BrowseFolder] = []
        for entry in entries:
            await asyncio.sleep(0)
            if "directory" in entry:
                folder = str(entry["directory"])
                items.append(
                    BrowseFolder(
                        item_id=folder,
                        provider=self.instance_id,
                        path=f"{base_path}{FOLDERS_PATH}/{folder}",
                        name=PurePosixPath(folder).name,
                    )
                )
            elif "file" in entry:
                items.append(self._parser.track(entry))
        return items

    async def _on_mpd_change(self, changed: list[str]) -> None:
        """
        Plan a sync of what MPD reports changed.

        :param changed: The MPD subsystems that changed; empty when changes may have been
            missed while the connection was lost.
        """
        if "database" in changed:
            self._schedule_sync(_LIBRARY_MEDIA_TYPES)
        if "stored_playlist" in changed:
            self._schedule_sync([MediaType.PLAYLIST])
        if not changed:
            stats = await self._connection.command("stats")
            if self._synced_db_update is not None and stats.get("db_update") != (
                self._synced_db_update
            ):
                self._schedule_sync(_LIBRARY_MEDIA_TYPES)
            self._schedule_sync([MediaType.PLAYLIST])

    def _schedule_sync(self, media_types: Sequence[MediaType]) -> None:
        """
        Sync the given media types soon; changes reported meanwhile join the same sync.

        :param media_types: The media types to sync.
        """
        self._pending_sync_types.update(media_types)
        self.mass.call_later(SYNC_DEBOUNCE, self._start_sync, task_id=self._sync_timer_id)

    async def _start_sync(self) -> None:
        """Start the sync of the media types planned so far."""
        media_types = list(self._pending_sync_types)
        self._pending_sync_types.clear()
        with system_auth_context():
            await self.mass.music.start_sync(media_types=media_types, providers=[self.instance_id])
