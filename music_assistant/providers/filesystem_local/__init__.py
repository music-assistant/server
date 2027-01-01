"""Filesystem musicprovider support for MusicAssistant."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import os
import os.path
import posixpath
import secrets
import stat
import urllib.parse
from collections import Counter
from collections.abc import AsyncGenerator, AsyncIterator, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, ClassVar, cast

import aiofiles
import shortuuid
from aiofiles.os import wrap
from music_assistant_models.config_entries import ConfigActionResult
from music_assistant_models.enums import (
    ArtistType,
    ContentType,
    EventType,
    ExternalID,
    ImageType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import (
    ActionUnavailable,
    InvalidDataError,
    MediaNotFoundError,
    MusicAssistantError,
    ProviderUnavailableError,
    SetupFailedError,
)
from music_assistant_models.helpers import create_safe_string
from music_assistant_models.media_items import (
    Album,
    Artist,
    Audiobook,
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaItemChapter,
    MediaItemCollection,
    MediaItemImage,
    MediaItemType,
    Playlist,
    Podcast,
    PodcastEpisode,
    ProviderMapping,
    SearchResults,
    SoundEffect,
    Track,
    UniqueList,
    is_track,
)
from music_assistant_models.streamdetails import MultiPartPath, StreamDetails

from music_assistant.constants import (
    CONF_PATH,
    CONF_PROVIDERS,
    DB_TABLE_ALBUM_ARTISTS,
    DB_TABLE_ALBUM_TRACKS,
    DB_TABLE_ALBUMS,
    DB_TABLE_ARTISTS,
    DB_TABLE_AUDIOBOOK_ARTISTS,
    DB_TABLE_PROVIDER_MAPPINGS,
    DB_TABLE_TRACK_ARTISTS,
    DB_TABLE_TRACKS,
    DEFAULT_AUDIOBOOK_PODCAST_GENRE,
    UNKNOWN_ARTIST,
    VARIOUS_ARTISTS_MBID,
    VARIOUS_ARTISTS_NAME,
    VERBOSE_LOG_LEVEL,
)
from music_assistant.controllers.cache import BYPASS_CACHE
from music_assistant.controllers.tasks.context import (
    report_current_task_failure,
    update_current_task_progress_from_index,
    update_current_task_progress_text,
)
from music_assistant.helpers import lyrics
from music_assistant.helpers.compare import compare_strings, compare_track, compare_track_title
from music_assistant.helpers.cue_sheet import CueSheet
from music_assistant.helpers.json import SerializableType, json_loads
from music_assistant.helpers.nfo import parse_artist_nfo, parse_nfo_root
from music_assistant.helpers.playlists import (
    move_playlist_block,
    parse_m3u,
    parse_pls,
    sanitize_m3u_value,
    sanitize_playlist_filename,
)
from music_assistant.helpers.podcast_parsers import get_publisher_number
from music_assistant.helpers.process import open_in_thread
from music_assistant.helpers.security import has_control_chars
from music_assistant.helpers.tags import (
    AudioTags,
    async_parse_tags,
    clean_mbid,
    get_embedded_image,
)
from music_assistant.helpers.uri import create_uri
from music_assistant.helpers.util import (
    TaskManager,
    detect_charset,
    is_disc_dir,
    parse_title_and_version,
    try_parse_int,
)
from music_assistant.models.music_provider import MusicProvider

from .constants import (
    AUDIOBOOK_EXTENSIONS,
    AUTHOR_ID_PREFIX,
    AVAILABILITY_PROBE_INTERVAL,
    CACHE_CATEGORY_ALBUM_INFO,
    CACHE_CATEGORY_ARTIST_INFO,
    CACHE_CATEGORY_AUDIOBOOK_CHAPTERS,
    CACHE_CATEGORY_FILE_DURATIONS,
    CACHE_CATEGORY_FOLDER_IMAGES,
    CACHE_CATEGORY_LOOSE_CHAPTERS,
    CACHE_CATEGORY_LYRICS_FILES,
    CACHE_CATEGORY_METADATA_FILE,
    CACHE_CATEGORY_PODCAST_EPISODES,
    CACHE_CATEGORY_PODCAST_METADATA,
    CACHE_CATEGORY_SOUND_EFFECTS,
    CONF_AUTHOR_NARRATOR_REPARSE_DONE,
    CONF_CHAPTER_FOLDER_REPARSE_DONE,
    CONF_CONTENT_TYPE,
    CONF_ENTRY_CONTENT_TYPE,
    CONF_ENTRY_DISLIKE_UP_TO_RATING,
    CONF_ENTRY_IGNORE_ALBUM_PLAYLISTS,
    CONF_ENTRY_LIBRARY_SYNC_AUDIOBOOKS,
    CONF_ENTRY_LIBRARY_SYNC_PLAYLISTS,
    CONF_ENTRY_LIBRARY_SYNC_PODCASTS,
    CONF_ENTRY_LIBRARY_SYNC_TRACKS,
    CONF_ENTRY_LIKE_FROM_RATING,
    CONF_ENTRY_PROPAGATE_GENRES,
    CONF_ENTRY_RATINGS_AS_LIKES,
    CONF_ENTRY_REREAD_ALL_FILES,
    CONF_FILE_NAME_ORDER_REPARSE_DONE,
    CONF_FILE_NAMES_REREAD_DUE,
    CONF_FOLDER_NAMES_REREAD_DUE,
    CONF_MIXED_AUDIOBOOK_REPARSE_DONE,
    CONF_MULTI_BOOK_FOLDER_REPARSE_DONE,
    CONF_REREAD_ALL_FILES,
    CONF_REREAD_ALL_FILES_DUE,
    CONF_STALE_REFS_PRUNE_DONE,
    CONF_VARIOUS_ARTISTS_REREAD_DUE,
    CUE_EXTENSIONS,
    IMAGE_EXTENSIONS,
    LYRICS_FILE_EXTENSION,
    METADATA_FILE_CACHE_EXPIRATION,
    METADATA_FILE_EXTENSIONS,
    NARRATOR_ID_PREFIX,
    NFO_FILENAMES,
    PARTIAL_LISTING_CACHE_EXPIRATION,
    PLAYLIST_EXTENSIONS,
    PODCAST_EPISODE_EXTENSIONS,
    SOUND_EFFECT_EXTENSIONS,
    TRACK_EXTENSIONS,
    WALK_EXTENSIONS,
    IsChapterFile,
    content_type_config_entry,
)
from .cue import (
    CueSheetHandler,
    cue_metadata_checksum,
    cue_referenced_audio_stem,
    is_multi_file_cue,
    make_cue_track_id,
    parse_cue_track_id,
)
from .file_names import TrackFields, named_by_earlier_rule, numbered_by_earlier_rule
from .helpers import (
    AudiobookFolder,
    FileSystemItem,
    ScanErrors,
    check_real_path,
    get_absolute_path,
    get_album_dir,
    get_artist_dir,
    get_audiobook_folder,
    get_folder_signature,
    get_relative_path,
    get_valid_isrcs,
    is_image_file,
    is_later_chapter_file,
    is_metadata_file,
    natural_sort_key,
    open_real_path,
    recursive_iter,
    sorted_scandir,
)
from .identifications import TrackIdentifications
from .missing_tags import AlbumTracks, TrackSummary, artist_from_folder
from .parsers import nfo_album_artist, parse_album_nfo

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.controllers.music.media.albums import AlbumsController
    from music_assistant.controllers.music.media.artists import ArtistsController
    from music_assistant.helpers.playlists import PlaylistItem
    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType
    from music_assistant.models.audio_analysis import TrackIdentification


isfile = wrap(os.path.isfile)

SUPPORTED_FEATURES = {
    ProviderFeature.BROWSE,
    ProviderFeature.SEARCH,
}

# task-local memo of on-demand folder listings (NFO files only) for one outermost parse, so
# overlapping lookups for the same candidate folder list it only once; unset outside such a
# scope, and unused entirely once the sync's own NFO index is ready
_ONDEMAND_NFO_ITEMS: ContextVar[dict[str, dict[str, FileSystemItem]] | None] = ContextVar(
    "ondemand_nfo_items", default=None
)

# every field parse_album_nfo/parse_artist_nfo reads; each, if present, must be a plain scalar
# (not a repeated/nested XML element) or the NFO is not trusted as folder identity
_ALBUM_NFO_FIELDS = (
    "title",
    "name",
    "sortname",
    "review",
    "year",
    "genre",
    "musicbrainzalbumid",
    "musicbrainzreleasegroupid",
    "musicbrainzalbumartistid",
)
_ARTIST_NFO_FIELDS = (
    "title",
    "name",
    "sortname",
    "biography",
    "genre",
    "style",
    "mood",
    "type",
    "born",
    "formed",
    "died",
    "disbanded",
    "musicbrainzartistid",
)
# fields whose consumer (split_items) explicitly also accepts a list/tuple of scalars, since
# xmltodict yields a list for a repeated element (e.g. multiple <genre> tags)
_LIST_ALLOWED_NFO_FIELDS = ("genre", "style", "mood")
# the MusicBrainz id fields among the above: if present at all, must also be a valid UUID
_ALBUM_MBID_FIELDS = ("musicbrainzalbumid", "musicbrainzreleasegroupid", "musicbrainzalbumartistid")
_ARTIST_MBID_FIELDS = ("musicbrainzartistid",)


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return LocalFileSystemProvider(mass, manifest, config)


class LocalFileSystemProvider(MusicProvider):
    """
    Implementation of a musicprovider for (local) files.

    Reads ID3 tags from file and falls back to parsing filename.
    Optionally reads metadata from nfo files and images in folder structure <artist>/<album>.
    Supports m3u files for playlists.
    """

    # parallel workers per sync; subclasses lower this for slower transports
    _SYNC_CONCURRENCY: ClassVar[int] = 16
    # whether the rating in the tags of a file can be read; ffprobe does not report it, so not
    # for the subclasses that read their files over HTTP
    _READS_RATINGS: ClassVar[bool] = True
    _sync_tracks: bool = True
    _sync_playlists: bool = True
    # set for the single sync that has to reparse an audiobook library that was
    # indexed before authors/narrators became artists
    _force_full_reparse: bool = False
    # set for a sync that reads every file again instead of only the new and changed ones
    _reread_all_files: bool = False
    # files the sync reads again although they did not change
    _reread_paths: frozenset[str] = frozenset()
    # set for the single sync that has to reparse the multi-file audiobooks that were
    # indexed before they stored the signature of their folder
    _reparse_chapter_folders: bool = False
    # set for the single sync that has to remove the extra books an earlier version stored
    # for the files of one multi-file audiobook
    _reparse_multi_book_folders: bool = False
    # set for the single sync that has to reorder the chapters of the books an earlier
    # version ordered by the plain names of their files (Part 10 before Part 2)
    _reparse_file_name_order_folders: bool = False
    # set for the single sync that has to repair the books whose library item is also stored
    # for one of their chapter files
    _reparse_mixed_audiobooks: bool = False

    def __init__(
        self,
        mass: MusicAssistant,
        manifest: ProviderManifest,
        config: ProviderConfig,
        base_path: str | None = None,
    ) -> None:
        """Initialize MusicProvider."""
        super().__init__(mass, manifest, config, SUPPORTED_FEATURES)
        # subclasses (cloud, WebDAV) pass their own base_path; the plain local provider
        # reads its scan directory from the setup data
        self.base_path: str = (
            base_path if base_path is not None else cast("str", self.get_setup_value(CONF_PATH))
        )
        self.write_access: bool = False
        self.sync_running: bool = False
        self.media_content_type = cast(
            "str", self.get_setup_value(CONF_CONTENT_TYPE, CONF_ENTRY_CONTENT_TYPE.default_value)
        )
        self._cue = CueSheetHandler(self)
        # sync-scoped index of this sync's walked album.nfo/artist.nfo, keyed by parent
        # directory; an O(1) lookup for the NFO-resolution fallback instead of a filesystem
        # probe per candidate folder. Ephemeral: built after the walk, cleared in _run_sync.
        self._sync_nfo_by_dir: dict[str, dict[str, FileSystemItem]] = {}
        # True only once _sync_nfo_by_dir reflects a completed walk; `sync_running` alone
        # is not enough, since a concurrent on-demand parse could otherwise start consulting
        # the index for the entire (potentially long) walk before it is actually populated
        self._sync_nfo_index_ready: bool = False
        # the lyrics files found by this sync's walk, by their path without the extension; None
        # outside a complete sync, where a track checks for its own lyrics file
        self._sync_lyrics_files: dict[str, FileSystemItem] | None = None
        # this sync's lyrics file changes, by their path without the extension: the new change
        # token (None once removed), recorded once the track read with it is stored
        self._sync_lyrics_changes: dict[str, str | None] = {}
        # folders already warned about a missing ALBUMARTIST tag, reset at the start of
        # each sync so every sync reports the current state of the library once per album
        self._missing_album_artist_warned: set[str] = set()
        # artist folders whose registered artist.nfo changed, refreshed once a sync's
        # tracks are processed
        self._changed_artist_paths: set[str] = set()
        # albums as parsed from a sync's changed files, written to the library once its
        # tracks are processed
        self._changed_albums: dict[str, Album] = {}

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to configure this provider."""
        # content type and path are collected by the setup flow; surface the (immutable)
        # content type read-only so the sync options' depends_on chains still resolve
        content_type = str(
            self.get_setup_value(CONF_CONTENT_TYPE, CONF_ENTRY_CONTENT_TYPE.default_value)
        )
        return (
            content_type_config_entry(content_type),
            CONF_ENTRY_IGNORE_ALBUM_PLAYLISTS,
            CONF_ENTRY_LIBRARY_SYNC_TRACKS,
            CONF_ENTRY_LIBRARY_SYNC_PLAYLISTS,
            CONF_ENTRY_LIBRARY_SYNC_PODCASTS,
            CONF_ENTRY_LIBRARY_SYNC_AUDIOBOOKS,
            CONF_ENTRY_PROPAGATE_GENRES,
            *(
                (
                    CONF_ENTRY_RATINGS_AS_LIKES,
                    CONF_ENTRY_LIKE_FROM_RATING,
                    CONF_ENTRY_DISLIKE_UP_TO_RATING,
                )
                if self._READS_RATINGS
                else ()
            ),
            CONF_ENTRY_REREAD_ALL_FILES,
        )

    async def loaded_in_mass(self) -> None:
        """Call after the provider has been loaded."""
        # reading all files again (e.g. after the reload for a changed setting) does not wait
        # for the next scheduled sync
        if self.mass.config.get_raw_provider_config_value(
            self.instance_id, CONF_REREAD_ALL_FILES_DUE, False
        ):
            await self.mass.music.start_sync(providers=[self.instance_id])

    async def handle_config_action(
        self, action: str
    ) -> tuple[ConfigEntry, ...] | ConfigActionResult | None:
        """Handle a one-shot action button press and report its outcome."""
        if action == CONF_REREAD_ALL_FILES:
            self._update_config_value(CONF_REREAD_ALL_FILES_DUE, True, immediate=True)
            await self.mass.music.start_sync(providers=[self.instance_id])
            return ConfigActionResult(translation_key=f"{CONF_REREAD_ALL_FILES}.result")
        return await super().handle_config_action(action)

    @property
    def supported_features(self) -> set[ProviderFeature]:
        """Return the features supported by this Provider."""
        base_features = {*SUPPORTED_FEATURES}
        if self.media_content_type == "audiobooks":
            return {
                ProviderFeature.LIBRARY_AUDIOBOOKS,
                ProviderFeature.LIBRARY_ARTISTS,
                *base_features,
            }
        if self.media_content_type == "podcasts":
            return {ProviderFeature.LIBRARY_PODCASTS, *base_features}
        if self.media_content_type == "sound_effects":
            # sound effects are live-fetched content, never synced into the library
            return {ProviderFeature.SOUND_EFFECTS, *base_features}
        music_features = {
            ProviderFeature.LIBRARY_ALBUMS,
            ProviderFeature.LIBRARY_ARTISTS,
            ProviderFeature.LIBRARY_TRACKS,
            ProviderFeature.LIBRARY_PLAYLISTS,
            *base_features,
        }
        if self.write_access:
            music_features.add(ProviderFeature.PLAYLIST_TRACKS_EDIT)
            music_features.add(ProviderFeature.PLAYLIST_TRACKS_MOVE)
            music_features.add(ProviderFeature.PLAYLIST_CREATE)
        return music_features

    @property
    def supported_artist_types(self) -> set[ArtistType]:
        """Supported artist types."""
        if self.media_content_type == "audiobooks":
            return {ArtistType.AUTHOR, ArtistType.NARRATOR}
        return {ArtistType.SINGER}

    @property
    def is_streaming_provider(self) -> bool:
        """Return True if the provider is a streaming provider."""
        return False

    @property
    def allow_file_download(self) -> bool:
        """Return True if the audio of this provider may be copied out of Music Assistant."""
        return True

    @property
    def provides_ratings(self) -> bool:
        """Return True if the items of this provider carry the rating the user gave them."""
        return self._READS_RATINGS

    @property
    def instance_name_postfix(self) -> str | None:
        """Return the end of the folder path that tells this source apart from its siblings."""
        own = Path(self.base_path).parts
        others = [Path(path).parts for path in self._get_sibling_paths()]
        # the shortest tail that no other source of this kind ends with, e.g. "nas/music"
        # next to "usb/music"
        for depth in range(1, len(own) + 1):
            tail = own[-depth:]
            if all(other[-depth:] != tail for other in others):
                return str(Path(*tail))
        return Path(self.base_path).name

    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        if not await self.mass.storage.is_available(self.base_path):
            location = self.mass.storage.get_location_for_path(self.base_path)
            if location is not None and not location.available:
                msg = f"Storage location {location.path} is not available"
                raise SetupFailedError(
                    msg,
                    translation_key="storage_location_unavailable",
                    translation_owner=self.translation_owner,
                    translation_args=[location.path],
                )
            msg = f"Folder {self.base_path} does not exist"
            raise SetupFailedError(
                msg,
                translation_key="music_directory_not_found",
                translation_owner=self.translation_owner,
                translation_args=[self.base_path],
            )
        # reads stay inside the real folder resolved here, so a symlink re-pointed later cannot
        # move the source; it must still lie in the storage location of the configured folder
        real_base_path = await asyncio.to_thread(lambda: self._real_base_path)
        storage = self.mass.storage
        location = storage.get_location_for_path(self.base_path)
        if location is not None and storage.get_location_for_path(real_base_path) != location:
            msg = f"Folder {self.base_path} is not in a storage location this source may use"
            raise SetupFailedError(
                msg,
                translation_key="folder_not_allowed",
                translation_owner=self.translation_owner,
                translation_args=[self.base_path],
            )
        await self.check_write_access()

    async def unload(self, is_removed: bool = False) -> None:
        """Handle unload/close of the provider."""
        self._cancel_availability_probe()
        # a check that already started runs as a task under the same id, and it would
        # otherwise keep talking to storage this unload is in the middle of tearing down
        self.mass.cancel_task(self._availability_probe_id)
        if is_removed:
            await self._identifications.forget_all()

    async def get_diagnostics(self) -> dict[str, SerializableType]:
        """Return diagnostics info for this provider to include in diagnostics reports."""
        return {
            "sync_running": self.sync_running,
            "write_access": self.write_access,
            "content_type": self.media_content_type,
        }

    async def search(
        self,
        search_query: str,
        media_types: list[MediaType] | None,
        limit: int = 5,
    ) -> SearchResults:
        """Perform search on this file based musicprovider."""
        result = SearchResults()
        # searching the filesystem is slow and unreliable,
        # so instead we just query the db...
        if media_types is None or MediaType.TRACK in media_types:
            result.tracks = await self.mass.music.tracks.get_library_items_by_query(
                search=search_query, provider_filter=[self.instance_id], limit=limit
            )

        if media_types is None or MediaType.ALBUM in media_types:
            result.albums = await self.mass.music.albums.get_library_items_by_query(
                search=search_query,
                provider_filter=[self.instance_id],
                limit=limit,
            )

        if media_types is None or MediaType.ARTIST in media_types:
            result.artists = await self.mass.music.artists.get_library_items_by_query(
                search=search_query,
                provider_filter=[self.instance_id],
                limit=limit,
            )
        if media_types is None or MediaType.PLAYLIST in media_types:
            result.playlists = await self.mass.music.playlists.get_library_items_by_query(
                search=search_query,
                provider_filter=[self.instance_id],
                limit=limit,
            )
        if media_types is None or MediaType.AUDIOBOOK in media_types:
            result.audiobooks = await self.mass.music.audiobooks.get_library_items_by_query(
                search=search_query,
                provider_filter=[self.instance_id],
                limit=limit,
            )
        if media_types is None or MediaType.PODCAST in media_types:
            result.podcasts = await self.mass.music.podcasts.get_library_items_by_query(
                search=search_query,
                provider_filter=[self.instance_id],
                limit=limit,
            )
        return result

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Browse this provider's items.

        :param path: The path to browse, (e.g. provid://artists).
        """
        # for audiobooks and podcasts we just return all library items
        if self.media_content_type == "podcasts":
            return await self.mass.music.podcasts.library_items(
                provider=self.instance_id, summary=False
            )
        if self.media_content_type == "audiobooks":
            return await self.mass.music.audiobooks.library_items(
                provider=self.instance_id, summary=False
            )
        items: list[MediaItemType | ItemMapping | BrowseFolder] = []
        item_path = path.split("://", 1)[1]
        if not item_path:
            item_path = ""
        scanned = await self._scandir(item_path)
        # expand CUE sheets into per-track entries and hide the companion audio;
        # synthetic ids match those minted during sync so get_track resolves them
        cue_stems: set[str] = set()
        if self.media_content_type == "music":
            for item in scanned:
                if item.ext not in CUE_EXTENSIONS:
                    continue
                try:
                    cue_sheet = await self._cue.load_cue_sheet(item)
                except InvalidDataError as err:
                    cue_stems.add(item.absolute_path.rsplit(".", 1)[0])
                    self.logger.warning("Unable to parse CUE sheet %s: %s", item.relative_path, err)
                    continue
                if is_multi_file_cue(cue_sheet):
                    continue
                cue_stems.add(item.absolute_path.rsplit(".", 1)[0])
                if await self._cue.find_audio_file(item, cue_sheet) is None:
                    self.logger.debug(
                        "Skipping CUE sheet with missing companion audio file: %s",
                        item.relative_path,
                    )
                    continue
                # also hide the audio file named in the CUE (may differ from its stem)
                if companion_stem := cue_referenced_audio_stem(item, cue_sheet):
                    cue_stems.add(companion_stem)
                for cue_track in cue_sheet.tracks:
                    items.append(
                        ItemMapping(
                            media_type=MediaType.TRACK,
                            item_id=make_cue_track_id(item.relative_path, cue_track.number),
                            provider=self.instance_id,
                            name=cue_track.title or f"Track {cue_track.number}",
                        )
                    )
        for item in scanned:
            if not item.is_dir and ("." not in item.filename or not item.ext):
                # skip system files and files without extension
                continue

            if item.is_dir:
                items.append(
                    BrowseFolder(
                        item_id=item.relative_path,
                        provider=self.instance_id,
                        path=f"{self.instance_id}://{item.relative_path}",
                        name=item.filename,
                        # mark folder as playable, assuming it contains tracks underneath
                        is_playable=True,
                    )
                )
            elif item.ext in TRACK_EXTENSIONS:
                if item.absolute_path.rsplit(".", 1)[0] in cue_stems:
                    continue
                items.append(
                    ItemMapping(
                        media_type=(
                            MediaType.SOUND_EFFECT
                            if self.media_content_type == "sound_effects"
                            else MediaType.TRACK
                        ),
                        item_id=item.relative_path,
                        provider=self.instance_id,
                        name=item.filename,
                    )
                )
            elif item.ext in PLAYLIST_EXTENSIONS and self.media_content_type == "music":
                items.append(
                    ItemMapping(
                        media_type=MediaType.PLAYLIST,
                        item_id=item.relative_path,
                        provider=self.instance_id,
                        name=item.filename,
                    )
                )
        if self.media_content_type == "music":
            track_indexes = [
                index
                for index, item in enumerate(items)
                if isinstance(item, ItemMapping) and item.media_type == MediaType.TRACK
            ]
            library_tracks = await asyncio.gather(
                *(
                    self.mass.music.tracks.get_library_item_by_prov_id(
                        items[index].item_id, self.instance_id
                    )
                    for index in track_indexes
                )
            )
            for index, library_track in zip(track_indexes, library_tracks, strict=True):
                if library_track:
                    items[index] = library_track
        return items

    async def sync_library(self, media_type: MediaType) -> None:  # noqa: C901, PLR0912
        """Run library sync for this provider."""
        if media_type in (MediaType.ARTIST, MediaType.ALBUM):
            # artists and albums are synced as part of track sync
            return
        if self.media_content_type == "sound_effects":
            # sound effects are live-fetched content, never synced into the library
            return
        # check if any sync options are enabled for this content type
        # the filesystem provider processes all file types in one scan,
        # so we can return early if nothing needs syncing
        if self.media_content_type == "music":
            self._sync_tracks = bool(self.config.get_value(CONF_ENTRY_LIBRARY_SYNC_TRACKS.key))
            self._sync_playlists = bool(
                self.config.get_value(CONF_ENTRY_LIBRARY_SYNC_PLAYLISTS.key)
            )
            if not self._sync_tracks and not self._sync_playlists:
                return
        elif self.media_content_type == "audiobooks":
            if not self.config.get_value(CONF_ENTRY_LIBRARY_SYNC_AUDIOBOOKS.key):
                return
            self._force_full_reparse = not self.mass.config.get_raw_provider_config_value(
                self.instance_id, CONF_AUTHOR_NARRATOR_REPARSE_DONE, False
            )
            self._reparse_chapter_folders = not self.mass.config.get_raw_provider_config_value(
                self.instance_id, CONF_CHAPTER_FOLDER_REPARSE_DONE, False
            )
            self._reparse_multi_book_folders = not self.mass.config.get_raw_provider_config_value(
                self.instance_id, CONF_MULTI_BOOK_FOLDER_REPARSE_DONE, False
            )
            self._reparse_file_name_order_folders = (
                not self.mass.config.get_raw_provider_config_value(
                    self.instance_id, CONF_FILE_NAME_ORDER_REPARSE_DONE, False
                )
            )
            self._reparse_mixed_audiobooks = not self.mass.config.get_raw_provider_config_value(
                self.instance_id, CONF_MIXED_AUDIOBOOK_REPARSE_DONE, False
            )

        elif self.media_content_type == "podcasts":
            if not self.config.get_value(CONF_ENTRY_LIBRARY_SYNC_PODCASTS.key):
                return
        assert self.mass.music.database
        if self.sync_running:
            self.logger.warning("Library sync already running for %s", self.name)
            return
        self._reread_all_files = bool(
            self.mass.config.get_raw_provider_config_value(
                self.instance_id, CONF_REREAD_ALL_FILES_DUE, False
            )
        )
        various_artists_reread_due = bool(
            self.mass.config.get_raw_provider_config_value(
                self.instance_id, CONF_VARIOUS_ARTISTS_REREAD_DUE, False
            )
        )
        file_names_reread_due = bool(
            self.mass.config.get_raw_provider_config_value(
                self.instance_id, CONF_FILE_NAMES_REREAD_DUE, False
            )
        )
        folder_names_reread_due = bool(
            self.mass.config.get_raw_provider_config_value(
                self.instance_id, CONF_FOLDER_NAMES_REREAD_DUE, False
            )
        )
        self._reread_paths = frozenset()
        files_to_name = (
            await self._identifications.files_to_read_again()
            if self.media_content_type == "music"
            else frozenset()
        )
        if self.media_content_type == "music" and not self._reread_all_files:
            self._reread_paths |= files_to_name
            if various_artists_reread_due:
                self._reread_paths |= await self._various_artists_album_files()
            if file_names_reread_due:
                self._reread_paths |= await self._files_named_by_earlier_rule()
            if folder_names_reread_due:
                self._reread_paths |= await self._files_without_album_or_artist()
        file_checksums: dict[str, str] = {}
        library_ids: dict[str, int] = {}
        unavailable_mappings: dict[str, Mapping[str, Any]] = {}
        # NOTE: we always run a scan of the entire library, as we need to detect changes
        # we ignore any given mediatype(s) and just scan all supported files
        query = (
            f"SELECT media_type, item_id, provider_item_id, details, available "
            f"FROM {DB_TABLE_PROVIDER_MAPPINGS} "
            f"WHERE provider_instance = '{self.instance_id}' "
            f"AND media_type in ('track', 'playlist', 'audiobook', 'podcast')"
        )
        for db_row in await self.mass.music.database.get_rows_from_query(query, limit=0):
            file_checksums[db_row["provider_item_id"]] = str(db_row["details"])
            if self.media_content_type == "audiobooks":
                library_ids[db_row["provider_item_id"]] = db_row["item_id"]
            if not db_row["available"]:
                unavailable_mappings[db_row["provider_item_id"]] = db_row
        # provider_mappings stores synthetic per-track ids for CUE sheets, not the
        # CUE path, so collect every track checksum per path for the scan classifier
        cue_file_checksums: dict[str, set[str]] = {}
        for prov_item_id, checksum in file_checksums.items():
            parsed = parse_cue_track_id(prov_item_id)
            if parsed is not None:
                cue_file_checksums.setdefault(parsed[0], set()).add(checksum)
        # find all supported files in the base directory and all subfolders
        # we work bottom up, as-in we derive all info from the tracks
        cur_filenames: set[str] = set()
        prev_filenames = set(file_checksums.keys())

        items_to_process: list[tuple[FileSystemItem, str | None]] = []
        unchanged_cue_items: list[FileSystemItem] = []
        # absolute paths of every CUE sheet in this scan with the ".cue" stripped,
        # used for O(1) companion-CUE lookups per audio file
        cue_stems: set[str] = set()
        # local metadata files (NFO/images/lyrics) collected by the walk alongside normal media;
        # never imported themselves, only used to detect a change worth reparsing their
        # registered representative track
        metadata_files: list[FileSystemItem] = []
        # relative_path of every representative queued because of a metadata-file change
        force_refresh_tracks: set[str] = set()
        # the audiobook folders with new or changed files, each processed as a whole
        audiobook_folders: list[AudiobookFolder] = []
        # collects the errors raised while walking the tree; any error means the
        # scan is incomplete, a fatal one means the provider is unreachable
        scan_errors = ScanErrors()

        self.sync_running = True
        self._sync_nfo_by_dir = {}
        self._sync_nfo_index_ready = False
        self._missing_album_artist_warned = set()
        self._changed_artist_paths = set()
        self._changed_albums = {}
        try:
            await self._enumerate_files_for_sync(
                file_checksums=file_checksums,
                cue_file_checksums=cue_file_checksums,
                cur_filenames=cur_filenames,
                items_to_process=items_to_process,
                unchanged_cue_items=unchanged_cue_items,
                cue_stems=cue_stems,
                scan_errors=scan_errors,
                metadata_files=metadata_files,
            )
            if scan_errors.fatal:
                # the storage is gone, so reading the files collected before it went
                # away would only add a timeout each
                self.logger.error("Aborting sync for %s: %s", self.name, scan_errors.fatal)
                report_current_task_failure("Sync aborted: filesystem unavailable during scan")
                self._set_available(False)
                return
            self._sync_nfo_by_dir = self._build_nfo_index(metadata_files)
            # an incomplete scan (some folders/files failed to read) may be missing NFOs
            # that do exist on disk; treating this partial index as authoritative could
            # make a changed track wrongly resolve to a synthetic identity. Leave it
            # unready so lookups fall back to listing each folder directly instead
            self._sync_nfo_index_ready = not scan_errors.incomplete
            if metadata_files:
                await self._queue_changed_metadata_files(
                    metadata_files,
                    file_checksums,
                    cue_file_checksums,
                    items_to_process,
                    force_refresh_tracks,
                )
            if self.media_content_type == "music" and self._sync_tracks:
                await self._queue_changed_lyrics_files(
                    metadata_files,
                    file_checksums,
                    cur_filenames,
                    items_to_process,
                    scan_complete=not scan_errors.incomplete,
                )
            if force_refresh_tracks or self._reread_all_files or self._reread_paths:
                await self._drop_stale_album_artist_caches()
            if self.media_content_type == "music":
                await self._update_cue_stems(
                    [
                        *unchanged_cue_items,
                        *(item for item, _ in items_to_process if item.ext in CUE_EXTENSIONS),
                    ],
                    cue_stems,
                )
                if self._sync_playlists and self.config.get_value(
                    CONF_ENTRY_IGNORE_ALBUM_PLAYLISTS.key
                ):
                    # before the CUE companion filter: a CUE sheet's audio file counts as a track
                    items_to_process = await asyncio.to_thread(
                        self._without_album_folder_playlists, items_to_process, cur_filenames
                    )
            # drop CUE companion audio: absorbed into CUE tracks and not tracked in
            # provider_mappings, so they would otherwise flag as changed every sync
            items_to_process = [
                (item, prev)
                for item, prev in items_to_process
                if not (
                    item.ext in TRACK_EXTENSIONS
                    and item.absolute_path.rsplit(".", 1)[0] in cue_stems
                )
            ]
            if self.media_content_type == "podcasts":
                if self._reread_all_files:
                    # an unchanged folder would otherwise serve its episodes from the cached listing
                    await self.cache.delete(
                        key=None,
                        category=CACHE_CATEGORY_PODCAST_EPISODES,
                        provider=self.instance_id,
                    )
                items_to_process = self._changed_podcast_folders(
                    [item for item, _ in items_to_process],
                    metadata_files,
                    file_checksums,
                    cur_filenames,
                )
            elif self.media_content_type == "audiobooks":
                audiobook_folders = await self._changed_audiobook_folders(
                    [item for item, _ in items_to_process],
                    metadata_files,
                    file_checksums,
                    library_ids,
                    cur_filenames,
                    scan_errors,
                )
                items_to_process = []
            await self._mark_found_mappings_available(unavailable_mappings, cur_filenames)
            # register synthetic track IDs for unchanged CUE files so the
            # deletion pass does not treat them as removed
            for cue_item in unchanged_cue_items:
                try:
                    cue_sheet = await self._cue.load_cue_sheet(cue_item)
                except InvalidDataError as err:
                    self.logger.warning(
                        "Unable to parse CUE sheet %s: %s", cue_item.relative_path, err
                    )
                    continue
                if is_multi_file_cue(cue_sheet):
                    continue
                cue_track_ids = {
                    make_cue_track_id(cue_item.relative_path, cue_track.number)
                    for cue_track in cue_sheet.tracks
                }
                cur_filenames.update(cue_track_ids)
                # a CUE sheet can outlive its audio file, its tracks can't play then
                if not cue_track_ids.isdisjoint(unavailable_mappings) and (
                    await self._cue.find_audio_file(cue_item, cue_sheet)
                ):
                    await self._mark_found_mappings_available(unavailable_mappings, cue_track_ids)
            total_items = len(items_to_process) + sum(len(x.changed) for x in audiobook_folders)
            self.logger.info(
                "Found %d changed/new items to process for %s",
                total_items,
                self.name,
            )

            # _SYNC_CONCURRENCY caps parallelism per provider (NFS/SMB/WebDAV friendly);
            # a podcast folder already parses its episodes in parallel, so those go one by one
            concurrency = 1 if self.media_content_type == "podcasts" else self._SYNC_CONCURRENCY
            processed_count = 0

            async def _process(item: FileSystemItem, prev_checksum: str | None) -> None:
                if await self._process_item_async(
                    item, prev_checksum, cur_filenames, cue_stems, prev_filenames
                ):
                    cur_filenames.add(item.relative_path)
                _add_progress(1)

            async def _process_audiobook_folder(folder: AudiobookFolder) -> None:
                await self._sync_audiobook_folder(folder, cur_filenames)
                _add_progress(len(folder.changed))

            def _add_progress(count: int) -> None:
                nonlocal processed_count
                prev_count = processed_count
                processed_count += count
                if processed_count // 50 > prev_count // 50 or processed_count == total_items:
                    update_current_task_progress_from_index(
                        processed_count,
                        total_items,
                        f"Processed {processed_count}/{total_items} files",
                    )

            if self.media_content_type == "music":
                self._album_tracks.start_sync(
                    {
                        item.relative_path
                        for item, _ in items_to_process
                        if item.ext in TRACK_EXTENSIONS
                    }
                )
            with self._ondemand_listing_scope():
                async with TaskManager(self.mass, concurrency) as tm:
                    for item, prev_checksum in items_to_process:
                        await tm.create_task_with_limit(_process(item, prev_checksum))
                    for folder in audiobook_folders:
                        await tm.create_task_with_limit(_process_audiobook_folder(folder))
                # an album without album artist tags follows the files it has now: its other
                # files are read again as changed (a first sync, and one that read all files,
                # only read again the files of an album whose release changed)
                if self.media_content_type == "music" and (
                    files_to_read_again := await self._album_tracks.files_to_read_again(
                        set() if scan_errors.incomplete else prev_filenames - cur_filenames,
                        releases_only=not prev_filenames or self._reread_all_files,
                    )
                ):
                    await self._drop_stale_album_artist_caches()
                    total_items += len(files_to_read_again)
                    async with TaskManager(self.mass, concurrency) as tm:
                        for item in files_to_read_again:
                            await tm.create_task_with_limit(_process(item, item.checksum))
                if self.media_content_type == "music":
                    await self._album_tracks.store_albums_to_ask()
            await self._refresh_changed_albums()
            await self._refresh_changed_artists()
        finally:
            self._album_tracks.end_sync()
            self.sync_running = False
            self._sync_nfo_by_dir = {}
            self._sync_nfo_index_ready = False
            self._sync_lyrics_files = None
            self._sync_lyrics_changes = {}

        # do not run deletions on a clean but empty scan of a previously non-empty library
        # (wrong share mounted, empty backup mount, ...)
        if prev_filenames and not cur_filenames:
            self.logger.error(
                "Aborting sync for %s: scan found no files but %d were previously indexed",
                self.name,
                len(prev_filenames),
            )
            report_current_task_failure(
                f"Sync aborted: scan found no files but {len(prev_filenames)} "
                "were previously indexed"
            )
            return

        # a scan that skipped folders or files is incomplete: what it missed is still
        # there, so deleting it from the library would throw away valid content
        if scan_errors.incomplete:
            summary = scan_errors.describe()
            self.logger.warning("Skipping deletions for %s: %s", self.name, summary)
            report_current_task_failure(f"Deletions skipped: {summary}")
        else:
            deleted_files = await self._without_unreachable_files(prev_filenames - cur_filenames)
            await self._process_deletions(deleted_files)
            await self._process_orphaned_albums_and_artists()
            if (
                not self.mass.config.get_raw_provider_config_value(
                    self.instance_id, CONF_STALE_REFS_PRUNE_DONE, False
                )
                and await self._prune_all_missing_local_refs()
            ):
                self._update_config_value(CONF_STALE_REFS_PRUNE_DONE, True, immediate=True)

        # disable a full rescan after promoting authors/ narrators to artists once the scan completed without errors
        if self._force_full_reparse and not scan_errors.incomplete:
            self._force_full_reparse = False
            self._update_config_value(CONF_AUTHOR_NARRATOR_REPARSE_DONE, True, immediate=True)
        if self._reparse_chapter_folders and not scan_errors.incomplete:
            self._reparse_chapter_folders = False
            self._update_config_value(CONF_CHAPTER_FOLDER_REPARSE_DONE, True, immediate=True)
        if self._reparse_multi_book_folders and not scan_errors.incomplete:
            self._reparse_multi_book_folders = False
            self._update_config_value(CONF_MULTI_BOOK_FOLDER_REPARSE_DONE, True, immediate=True)
        if self._reparse_file_name_order_folders and not scan_errors.incomplete:
            self._reparse_file_name_order_folders = False
            self._update_config_value(CONF_FILE_NAME_ORDER_REPARSE_DONE, True, immediate=True)
        if self._reparse_mixed_audiobooks and not scan_errors.incomplete:
            self._reparse_mixed_audiobooks = False
            self._update_config_value(CONF_MIXED_AUDIOBOOK_REPARSE_DONE, True, immediate=True)
        # also after an incomplete scan: a folder that can never be read must not make every
        # next sync read all files again
        if self._reread_all_files:
            self._reread_all_files = False
            self._update_config_value(CONF_REREAD_ALL_FILES_DUE, False, immediate=True)
        if (
            various_artists_reread_due
            or file_names_reread_due
            or folder_names_reread_due
            or files_to_name
        ):
            self._reread_paths = frozenset()
        await self._identifications.mark_read(files_to_name)
        if various_artists_reread_due:
            self._update_config_value(CONF_VARIOUS_ARTISTS_REREAD_DUE, False, immediate=True)
        if file_names_reread_due:
            self._update_config_value(CONF_FILE_NAMES_REREAD_DUE, False, immediate=True)
        if folder_names_reread_due:
            self._update_config_value(CONF_FOLDER_NAMES_REREAD_DUE, False, immediate=True)

        # flag provider as available again if an earlier sync had marked it down
        self._set_available(True)

    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Get full artist details by id."""
        if prov_artist_id.startswith(AUTHOR_ID_PREFIX):
            return self._parse_audiobook_artist(
                prov_artist_id.removeprefix(AUTHOR_ID_PREFIX), ArtistType.AUTHOR
            )
        if prov_artist_id.startswith(NARRATOR_ID_PREFIX):
            return self._parse_audiobook_artist(
                prov_artist_id.removeprefix(NARRATOR_ID_PREFIX), ArtistType.NARRATOR
            )
        db_artist = await self.mass.music.artists.get_library_item_by_prov_id(
            prov_artist_id, self.instance_id
        )
        if not db_artist:
            # no db item yet (e.g. browsing, or a manual refresh's second fetch after a
            # normal/NFO match resolved a new path before its mapping was persisted).
            # Recover identity from that path instead of falling back to its basename
            if await self._has_path(prov_artist_id):
                with self._ondemand_listing_scope():
                    name = Path(prov_artist_id).name
                    sort_name: str | None = None
                    mbid: str | None = None
                    if nfo_item := await self._nfo_item_for(prov_artist_id, "artist.nfo"):
                        nfo_root = await self._load_nfo_root(nfo_item, "artist")
                        if nfo_root and (
                            nfo_mbid := clean_mbid(
                                nfo_root.get("musicbrainzartistid"), nfo_item.relative_path
                            )
                        ):
                            mbid = nfo_mbid
                            if library_artist := (
                                await self.mass.music.artists.get_library_item_by_external_id(
                                    mbid, ExternalID.MB_ARTIST
                                )
                            ):
                                name = library_artist.name
                                sort_name = library_artist.sort_name
                    if not mbid and (
                        library_artist := await self._find_artist_by_folder_name(name)
                    ):
                        # no MBID to resolve by (this path was matched via a normal
                        # folder/sort-name-alias match, not an artist.nfo): recover the
                        # one already-known library artist this path belongs to instead
                        # of renaming it to the folder's own basename
                        name = library_artist.name
                        sort_name = library_artist.sort_name
                        mbid = library_artist.mbid
                    return await self._parse_artist(
                        name, sort_name=sort_name, mbid=mbid, artist_path=prov_artist_id
                    )
            return await self._parse_artist(prov_artist_id)

        # prov_artist_id is either an actual (relative) path or a name (as fallback)
        safe_artist_name = create_safe_string(prov_artist_id, lowercase=False, replace_space=False)
        if await self._has_path(prov_artist_id):
            artist_path = prov_artist_id
        elif await self._has_path(safe_artist_name):
            artist_path = safe_artist_name
        else:
            for prov_mapping in db_artist.provider_mappings:
                if prov_mapping.provider_instance != self.instance_id:
                    continue
                if prov_mapping.url:
                    artist_path = prov_mapping.url
                    break
            else:
                # no path of its own: anchor a bounded artist.nfo attempt on one of its own
                # tracks instead of giving up, so adding an artist.nfo and refreshing can
                # still resolve it
                representative_track = await self._resolve_artist_representative_track(db_artist)
                if representative_track:
                    with self._ondemand_listing_scope():
                        return await self._parse_artist(
                            db_artist.name,
                            sort_name=db_artist.sort_name,
                            mbid=db_artist.mbid,
                            album_dir=os.path.dirname(representative_track),
                            representative_track=representative_track,
                        )
                return db_artist
        return await self._parse_artist(
            db_artist.name,
            sort_name=db_artist.sort_name,
            mbid=db_artist.mbid,
            artist_path=artist_path,
            representative_track=await self._resolve_artist_representative_track(db_artist),
        )

    async def get_album(self, prov_album_id: str) -> Album:
        """Get full album details by id."""
        if not await self._album_folder_exists(prov_album_id):
            msg = f"Album folder does not exist: {prov_album_id}"
            raise MediaNotFoundError(msg)
        parsed_cue_paths: set[str] = set()
        missing_file_error: FileNotFoundError | None = None
        # early returns below stop iterating this generator before it's exhausted; without an
        # explicit aclose() that leaves its _ondemand_listing_scope() cleanup (a ContextVar
        # reset) to whenever the event loop's async-generator finalizer happens to run, instead
        # of deterministically, right here
        async with contextlib.aclosing(self._iter_album_tracks(prov_album_id)) as tracks:
            async for track in tracks:
                if isinstance(track.album, Album):
                    # already a fully parsed album: the folder-scan fallback (used when this id
                    # has no library mapping yet) yields these directly, so re-resolving and
                    # re-parsing the same file below would only repeat the same tag/NFO work
                    return track.album
                for prov_mapping in track.provider_mappings:
                    if prov_mapping.provider_instance != self.instance_id:
                        continue
                    if parsed := parse_cue_track_id(prov_mapping.item_id):
                        # every track from the same CUE shares the same album; only parse once
                        if parsed[0] in parsed_cue_paths:
                            continue
                        parsed_cue_paths.add(parsed[0])
                        cue_item = await self.resolve(parsed[0])
                        for cue_track in await self._cue.parse_tracks(cue_item):
                            if isinstance(cue_track.album, Album):
                                return cue_track.album
                        continue
                    try:
                        file_item = await self.resolve(prov_mapping.item_id)
                    except FileNotFoundError as err:
                        # a file moved away that the deletion pass has not unlinked yet
                        missing_file_error = err
                        continue
                    tags = await self._parse_tags(file_item)
                    full_track = await self._parse_track(file_item, tags)
                    # a file whose album tag was removed since the last sync names no album
                    if isinstance(full_track.album, Album):
                        return full_track.album
        if missing_file_error:
            raise missing_file_error
        msg = f"Album not found: {prov_album_id}"
        raise MediaNotFoundError(msg)

    async def get_track(self, prov_track_id: str) -> Track:
        """Get full track details by id."""
        # ruff: noqa: PLR0915
        if parsed := parse_cue_track_id(prov_track_id):
            cue_item = await self.resolve(parsed[0])
            for cue_track in await self._cue.parse_tracks(cue_item):
                if cue_track.item_id == prov_track_id:
                    return cue_track
            msg = f"CUE track not found: {prov_track_id}"
            raise MediaNotFoundError(msg)

        if not await self.exists(prov_track_id):
            msg = f"Track path does not exist: {prov_track_id}"
            raise MediaNotFoundError(msg)

        file_item = await self.resolve(prov_track_id)
        tags = await self._parse_tags(file_item)
        track = await self._parse_track(file_item, tags=tags, full_album_metadata=True)
        await self._leave_new_rating_to_sync(track)
        return track

    async def get_podcast_episode(self, prov_episode_id: str) -> PodcastEpisode:
        """Get (full) podcast episode details by id."""
        if not await self.exists(prov_episode_id):
            msg = f"Episode path does not exist: {prov_episode_id}"
            raise MediaNotFoundError(msg)
        file_item = await self.resolve(prov_episode_id)
        tags = await self._parse_tags(file_item)
        return await self._parse_podcast_episode(file_item, tags=tags)

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Get full playlist details by id."""
        if not await self.exists(prov_playlist_id):
            msg = f"Playlist path does not exist: {prov_playlist_id}"
            raise MediaNotFoundError(msg)
        self._check_playlist_path(prov_playlist_id)

        file_item = await self.resolve(prov_playlist_id)
        playlist = Playlist(
            item_id=file_item.relative_path,
            provider=self.instance_id,
            name=file_item.name,
            provider_mappings={
                ProviderMapping(
                    item_id=file_item.relative_path,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    details=file_item.checksum,
                    in_library=True,
                )
            },
        )
        playlist.is_editable = ProviderFeature.PLAYLIST_TRACKS_EDIT in self.supported_features
        # only playlists in the root are editable - all other are read only
        if "/" in prov_playlist_id or "\\" in prov_playlist_id:
            playlist.is_editable = False
        # we do not (yet) have support to edit/create pls playlists, only m3u files can be edited
        if file_item.ext == "pls":
            playlist.is_editable = False
        playlist.owner = self.name
        # Check for local image with the same basename
        if local_image := await self._get_playlist_local_image(file_item):
            playlist.metadata.images = UniqueList([local_image])
        return playlist

    async def get_audiobook(self, prov_audiobook_id: str) -> Audiobook:
        """Get full audiobook details by id."""
        # ruff: noqa: PLR0915
        if not await self.exists(prov_audiobook_id):
            msg = f"Audiobook path does not exist: {prov_audiobook_id}"
            raise MediaNotFoundError(msg)

        file_item = await self.resolve(prov_audiobook_id)
        tags = await self._parse_tags(file_item)
        try:
            return await self._parse_audiobook(file_item, tags=tags)
        except IsChapterFile as err:
            # not reported as missing: a library item stored for this file still plays, and a
            # refresh of an item its source can not find looks for a substitute elsewhere
            msg = f"{prov_audiobook_id} is a chapter of another audiobook"
            raise InvalidDataError(msg) from err

    async def get_podcast(self, prov_podcast_id: str) -> Podcast:
        """Get full podcast details by id."""
        async for episode in self.get_podcast_episodes(prov_podcast_id):
            assert isinstance(episode.podcast, Podcast)
            return episode.podcast
        msg = f"Podcast not found: {prov_podcast_id}"
        raise MediaNotFoundError(msg)

    async def get_sound_effect(self, prov_sound_effect_id: str) -> SoundEffect:
        """Get full sound effect details by id."""
        if not await self.exists(prov_sound_effect_id):
            msg = f"Sound effect path does not exist: {prov_sound_effect_id}"
            raise MediaNotFoundError(msg)
        file_item = await self.resolve(prov_sound_effect_id)
        return await self._get_or_parse_sound_effect(file_item)

    async def get_sound_effects(self) -> AsyncGenerator[SoundEffect]:
        """Get all sound effect items this provider offers."""

        def _walk() -> list[FileSystemItem]:
            root_fd = self._open_file(self.base_path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                return sorted(
                    recursive_iter(
                        self.base_path,
                        self.base_path,
                        SOUND_EFFECT_EXTENSIONS,
                        self.logger,
                        dir_fd=root_fd,
                    ),
                    key=lambda x: x.relative_path,
                )
            finally:
                os.close(root_fd)

        for file_item in await asyncio.to_thread(_walk):
            yield await self._get_or_parse_sound_effect(file_item)

    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """Get album tracks for given album id."""
        tracks = [track async for track in self._iter_album_tracks(prov_album_id)]
        db_album = await self.mass.music.albums.get_library_item_by_prov_id(
            prov_album_id, self.instance_id
        )
        if db_album is None:
            # mappingless result: folder listing order (WebDAV/cloud listings are not
            # guaranteed ordered) would otherwise be returned to the caller as-is
            tracks.sort(key=lambda track: (track.disc_number, track.track_number))
        return tracks

    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Get playlist tracks."""
        result: list[Track] = []
        if page > 0:
            # paging not (yet) supported
            return result
        if not await self.exists(prov_playlist_id):
            msg = f"Playlist path does not exist: {prov_playlist_id}"
            raise MediaNotFoundError(msg)
        self._check_playlist_path(prov_playlist_id)

        file_item = await self.resolve(prov_playlist_id)
        # We are using the checksum of the playlist file here to invalidate the cache
        # when a change has been made to the playlist file (ie track addition/deletion)
        cache_checksum = file_item.checksum

        cache_key = f"get_playlist_tracks.{prov_playlist_id}"
        cached_data = await self.mass.cache.get(
            cache_key,
            provider=self.instance_id,
            checksum=cache_checksum,
            category=0,
            base_class=Track,
        )
        if cached_data is not None:
            return cached_data  # type: ignore[no-any-return]

        ext = prov_playlist_id.rsplit(".", 1)[1].lower()
        try:
            # get playlist file contents
            playlist_data_raw = await self._read_file(prov_playlist_id)
            encoding = await detect_charset(playlist_data_raw)
            playlist_data = playlist_data_raw.decode(encoding, errors="replace")

            if ext in ("m3u", "m3u8"):
                playlist_lines = parse_m3u(playlist_data)
            else:
                playlist_lines = parse_pls(playlist_data)

            for idx, playlist_line in enumerate(playlist_lines, 1):
                if "#EXT" in playlist_line.path:
                    continue
                if track := await self._parse_playlist_line(
                    playlist_line.path, os.path.dirname(prov_playlist_id)
                ):
                    track.position = idx
                    result.append(track)

        except Exception as err:
            self.logger.warning(
                "Error while parsing playlist %s: %s",
                prov_playlist_id,
                str(err),
                exc_info=err if self.logger.isEnabledFor(10) else None,
            )

        await self.mass.cache.set(
            key=cache_key,
            data=[track.to_dict() for track in result],
            expiration=3600 * 24 * 365,  # File timestamp checksum handles invalidation
            provider=self.instance_id,
            checksum=cache_checksum,
            category=0,
        )

        return result

    async def get_podcast_episodes(self, prov_podcast_id: str) -> AsyncGenerator[PodcastEpisode]:
        """Get podcast episodes for given podcast id."""
        folder_items = [item for item in await self._scandir(prov_podcast_id) if not item.is_dir]
        episode_files = [x for x in folder_items if x.ext in PODCAST_EPISODE_EXTENSIONS]
        # artwork and metadata.json count towards the signature too, because the parse embeds
        # them into every episode. Case-insensitive, matching _get_podcast_metadata's exists()
        signature_files = [
            x
            for x in folder_items
            if x.ext in PODCAST_EPISODE_EXTENSIONS
            or x.ext in IMAGE_EXTENSIONS
            or x.filename.lower() == "metadata.json"
        ]
        # bump the version when parsing adds episode fields, so existing listings are rebuilt
        cache_key = f"podcast_episodes.v2.{prov_podcast_id}"
        cache_checksum = get_folder_signature(signature_files)
        if (
            cached_episodes := await self.mass.cache.get(
                cache_key,
                provider=self.instance_id,
                category=CACHE_CATEGORY_PODCAST_EPISODES,
                checksum=cache_checksum,
                base_class=PodcastEpisode,
            )
        ) is not None:
            for episode in cached_episodes:
                yield episode
            return

        # these caches have no checksum of their own, so drop them before parsing or the new
        # entry gets the values the signature just invalidated. Refill once, or every parse
        # task below misses at the same time and repeats the same scandir and file read
        for stale_category in (CACHE_CATEGORY_FOLDER_IMAGES, CACHE_CATEGORY_PODCAST_METADATA):
            await self.mass.cache.delete(
                prov_podcast_id, category=stale_category, provider=self.instance_id
            )
        await self._get_local_images(prov_podcast_id)
        await self._get_podcast_metadata(prov_podcast_id)

        # collected by index so the listing keeps scandir order, not parse completion order
        parsed: list[PodcastEpisode | None] = [None] * len(episode_files)

        async def _process_podcast_episode(index: int, item: FileSystemItem) -> None:
            try:
                tags = await self._parse_tags(item)
                parsed[index] = await self._parse_podcast_episode(item, tags)
            except MusicAssistantError as err:
                self.logger.warning(
                    "Could not parse uri/file %s to podcast episode: %s",
                    item.relative_path,
                    str(err),
                )

        # reuse the per-sync worker limit: the slowest filesystems to parse are exactly the
        # ones that lower it
        async with TaskManager(self.mass, self._SYNC_CONCURRENCY) as tm:
            for index, item in enumerate(episode_files):
                await tm.create_task_with_limit(_process_podcast_episode(index, item))

        episodes = [episode for episode in parsed if episode is not None]
        # cache an incomplete listing briefly rather than not at all, so one unreadable file
        # cannot make every request re-parse the whole folder
        complete = len(episodes) == len(episode_files)
        await self.mass.cache.set(
            key=cache_key,
            data=[episode.to_dict() for episode in episodes],
            # a complete listing is invalidated by the folder signature instead
            expiration=3600 * 24 * 365 if complete else PARTIAL_LISTING_CACHE_EXPIRATION,
            provider=self.instance_id,
            category=CACHE_CATEGORY_PODCAST_EPISODES,
            checksum=cache_checksum,
        )

        for episode in episodes:
            yield episode

    async def add_playlist_tracks(self, prov_playlist_id: str, prov_track_ids: list[str]) -> None:
        """Add track(s) to playlist."""
        if not await self.exists(prov_playlist_id):
            msg = f"Playlist path does not exist: {prov_playlist_id}"
            raise MediaNotFoundError(msg)
        self._check_playlist_path(prov_playlist_id)
        playlist_filename = self.get_absolute_path(prov_playlist_id)
        async with aiofiles.open(
            playlist_filename, encoding="utf-8", opener=self._open_file
        ) as _file:
            playlist_data = await _file.read()
        for file_path in prov_track_ids:
            track = await self.get_track(file_path)
            title = sanitize_m3u_value(track.name)
            playlist_data += (
                f"\n#EXTINF:{round(track.duration or 0)},{title}\n{sanitize_m3u_value(file_path)}\n"
            )

        # write playlist file (always in utf-8)
        await self._write_playlist_file(prov_playlist_id, playlist_data)

    async def remove_playlist_tracks(
        self, prov_playlist_id: str, positions_to_remove: tuple[int, ...]
    ) -> None:
        """Remove track(s) from playlist."""
        playlist_items = await self._read_playlist_items(prov_playlist_id)
        # remove items by index
        for i in sorted(positions_to_remove, reverse=True):
            # positions start at 1, indexes at 0
            del playlist_items[i - 1]
        await self._write_playlist_items(prov_playlist_id, playlist_items)

    async def move_playlist_track(
        self, prov_playlist_id: str, from_position: int, to_position: int
    ) -> None:
        """
        Move one track of a playlist to another position.

        :param prov_playlist_id: The playlist id on the provider.
        :param from_position: The current position of the track, 1-based.
        :param to_position: The position the track ends up at after the move, 1-based.
        :raises InvalidDataError: A position is outside the playlist, or the playlist is a .pls.
        """
        await self.move_playlist_tracks(prov_playlist_id, [from_position], to_position)

    async def move_playlist_tracks(
        self, prov_playlist_id: str, positions: Sequence[int], to_position: int | None = None
    ) -> None:
        """
        Move tracks of a playlist as one block to another position.

        :param prov_playlist_id: The playlist id on the provider.
        :param positions: The current positions of the tracks, 1-based.
        :param to_position: The position the block's first track ends up at, 1-based. None
            moves the tracks to the end of the playlist.
        :raises InvalidDataError: A position is outside the playlist, the block does not fit,
            or the playlist is a .pls.
        """
        if prov_playlist_id.lower().endswith(".pls"):
            msg = "Reordering .pls playlists is not supported"
            raise InvalidDataError(msg)
        playlist_items = await self._read_playlist_items(prov_playlist_id)
        if to_position is None:
            to_position = len(playlist_items) - len(positions) + 1
        moved_items = move_playlist_block(playlist_items, positions, to_position)
        await self._write_playlist_items(prov_playlist_id, moved_items)

    async def create_playlist(self, name: str, media_types: set[MediaType]) -> Playlist:
        """Create a new playlist on provider with given name."""
        # creating a new playlist on the filesystem is as easy
        # as creating a new (empty) file with the m3u extension...
        base_name = sanitize_playlist_filename(name)
        filename = f"{base_name}.m3u"
        counter = 1
        while True:
            try:
                async with aiofiles.open(
                    self.get_absolute_path(filename), "x", encoding="utf-8"
                ) as _file:
                    await _file.write("#EXTM3U\n")
            except FileExistsError:
                filename = f"{base_name} ({counter}).m3u"
                counter += 1
                continue
            return await self.get_playlist(filename)

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Return the content details for the given track when it will be streamed."""
        try:
            if media_type == MediaType.AUDIOBOOK:
                return await self._get_stream_details_for_audiobook(item_id)
            if media_type == MediaType.PODCAST_EPISODE:
                return await self._get_stream_details_for_podcast_episode(item_id)
            if media_type == MediaType.SOUND_EFFECT:
                return await self._get_stream_details_for_sound_effect(item_id)
            return await self._get_stream_details_for_track(item_id)
        except FileNotFoundError as err:
            # the empty folder of a share or drive that is gone; asking also mounts a share again
            if not await self._storage_reachable():
                msg = f"Storage of {self.base_path} is not available"
                raise ProviderUnavailableError(msg) from err
            self.logger.warning(
                "File not found for media item %s",
                item_id,
            )
            msg = f"Media file not found: {item_id}"
            raise MediaNotFoundError(msg)

    async def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """Return the custom audio stream for the provider item."""
        # only CUE-derived tracks use StreamType.CUSTOM in this provider
        async for chunk in self._cue.get_audio_stream(streamdetails, seek_position):
            yield chunk

    async def open_local_file(self, path: str) -> int | None:
        """
        Open a file of this source for playback, if it lies inside the folder of this source.

        :param path: The absolute path of the file.
        :raises MediaNotFoundError: If the file can not be read or lies outside the folder.
        """
        try:
            return await open_in_thread(self._open_file, path, os.O_RDONLY)
        except OSError as err:
            raise MediaNotFoundError(f"Unable to read media file {path}: {err}") from err

    async def resolve_image(self, path: str) -> str | bytes | None:
        """
        Resolve an image from an image path.

        Returns the raw bytes of an image file or of the image embedded in an audio file,
        or None when the audio file has no embedded image.
        """
        # drop the cache-busting suffix appended by _versioned_image_path
        try:
            file_item = await self.resolve(path.split("?cs=", 1)[0])
            if file_item.is_dir:
                raise MediaNotFoundError(f"Image path is a directory: {path}")
            if file_item.ext in IMAGE_EXTENSIONS:
                return await self._read_file(file_item.relative_path)
            return await get_embedded_image(file_item.absolute_path, opener=self._open_file) or None
        except FileNotFoundError as err:
            # the referenced image file was removed from disk; surface a typed
            # not-found so the image layer treats it as a missing image
            raise MediaNotFoundError(f"Image not found: {path}") from err

    def accepts_stored_image_path(self, path: str) -> bool:
        """
        Return whether path is shaped like a path relative to the folder of this source.

        :param path: The stored image path.
        """
        # only cover files and audio files (for their embedded cover): the sources built on
        # this one fetch any other path as a raw file from their share, and a playlist or
        # cue file handed to ffmpeg could point it at other files
        file_path = path.split("?cs=", 1)[0]
        ext = file_path.rsplit(".", 1)[-1].lower() if "." in file_path else ""
        return ext in (
            IMAGE_EXTENSIONS | TRACK_EXTENSIONS | AUDIOBOOK_EXTENSIONS | PODCAST_EPISODE_EXTENSIONS
        ) and not (
            path.startswith("/")
            or "\\" in path
            or "://" in path
            or ".." in path.split("/")
            or has_control_chars(path)
        )

    async def check_write_access(self) -> None:
        """Perform check if we have write access."""
        # verify write access to determine we have playlist create/edit support
        # overwrite with provider specific implementation if needed
        temp_file_name = self.get_absolute_path(f"{shortuuid.random(8)}.txt")
        try:
            async with aiofiles.open(temp_file_name, "w") as _file:
                await _file.write("test")
            await asyncio.to_thread(os.remove, temp_file_name)
            self.write_access = True
        except OSError as err:
            self.logger.debug("Write access disabled: %s", str(err))

    async def resolve(self, file_path: str) -> FileSystemItem:
        """
        Resolve (absolute or relative) path to FileSystemItem.

        :raises MediaNotFoundError: If the path lies outside the folder of this source.
        """
        absolute_path = self.get_absolute_path(file_path)

        def _create_item() -> FileSystemItem:
            check_real_path(self._real_base_path, absolute_path)
            if Path(absolute_path).is_dir():
                return FileSystemItem(
                    filename=Path(file_path).name,
                    relative_path=get_relative_path(self.base_path, file_path),
                    absolute_path=absolute_path,
                    is_dir=True,
                )
            stat_info = Path(absolute_path).stat(follow_symlinks=False)
            return FileSystemItem(
                filename=Path(file_path).name,
                relative_path=get_relative_path(self.base_path, file_path),
                absolute_path=absolute_path,
                is_dir=False,
                checksum=str(int(stat_info.st_mtime)),
                file_size=stat_info.st_size,
                metadata_token=str(stat_info.st_mtime_ns),
            )

        return await asyncio.to_thread(_create_item)

    async def exists(self, file_path: str) -> bool:
        """
        Return bool is this FileSystem musicprovider has given file/dir.

        :raises MediaNotFoundError: If the path lies outside the folder of this source.
        """
        if not file_path:
            return False
        abs_path = self.get_absolute_path(file_path)

        def _exists() -> bool:
            check_real_path(self._real_base_path, abs_path)
            return Path(abs_path).exists()

        return await asyncio.to_thread(_exists)

    def get_absolute_path(self, file_path: str) -> str:
        """Return absolute path for given file path."""
        return get_absolute_path(self.base_path, file_path)

    async def on_track_identified(
        self, prov_track_id: str, identification: TrackIdentification
    ) -> None:
        """
        Keep the recording a music file was identified as, to fill the gaps of its tags.

        A file whose library track has no artist is read again in the next sync.

        :param prov_track_id: The relative path of the identified file.
        :param identification: The recording the file was identified as.
        """
        # a CUE sheet names its own tracks
        if self.media_content_type != "music" or parse_cue_track_id(prov_track_id) is not None:
            return
        try:
            tags = await self._parse_tags(await self.resolve(prov_track_id))
        except OSError, MusicAssistantError:
            # a file that is gone or unreadable has nothing to name
            return
        library_track = await self.mass.music.tracks.get_library_item_by_prov_id(
            prov_track_id, self.instance_id
        )
        unnamed = library_track is not None and [
            artist.name for artist in library_track.artists
        ] == [UNKNOWN_ARTIST]
        await self._identifications.store(
            prov_track_id, identification, tags.duration or 0, read_again=unnamed
        )

    async def _enumerate_files_for_sync(
        self,
        *,
        file_checksums: dict[str, str],
        cue_file_checksums: dict[str, set[str]],
        cur_filenames: set[str],
        items_to_process: list[tuple[FileSystemItem, str | None]],
        unchanged_cue_items: list[FileSystemItem],
        cue_stems: set[str],
        scan_errors: ScanErrors,
        metadata_files: list[FileSystemItem],
    ) -> None:
        """
        Walk every supported file under the provider root and populate the sync buckets.

        Override in subclasses that cannot use a local ``os.scandir`` walk.
        Implementations must route each discovered file through
        :meth:`_classify_scan_item`, report every unreadable directory to
        ``scan_errors`` and stop the walk once it reports ``aborted``.

        :param file_checksums: Previously stored checksum per provider item id.
        :param cue_file_checksums: Previously stored track checksums keyed by CUE relative_path.
        :param cur_filenames: Receives the ids/paths present in this scan.
        :param items_to_process: Receives changed or new items to process.
        :param unchanged_cue_items: Receives CUE sheets whose checksum matches.
        :param cue_stems: Receives absolute paths (minus extension) of CUE sheets.
        :param scan_errors: Receives the errors raised while walking the tree.
        :param metadata_files: Receives local metadata files (NFO/images/lyrics) found in the walk.
        """
        ignore_album_playlists = self.media_content_type == "music" and bool(
            self.config.get_value(CONF_ENTRY_IGNORE_ALBUM_PLAYLISTS.key)
        )

        def _walk() -> None:
            try:
                root_fd = self._open_file(self.base_path, os.O_RDONLY | os.O_DIRECTORY)
            except (MediaNotFoundError, OSError) as err:
                scan_errors.record_dir_error(err, is_root=True)
                return
            try:
                for scanned, item in enumerate(
                    recursive_iter(
                        self.base_path,
                        self.base_path,
                        WALK_EXTENSIONS,
                        self.logger,
                        scan_errors=scan_errors,
                        dir_fd=root_fd,
                    ),
                    start=1,
                ):
                    if scanned % 500 == 0:
                        update_current_task_progress_text(f"Scanning files: {scanned} found")
                    self._classify_scan_item(
                        item,
                        file_checksums=file_checksums,
                        cue_file_checksums=cue_file_checksums,
                        cur_filenames=cur_filenames,
                        items_to_process=items_to_process,
                        unchanged_cue_items=unchanged_cue_items,
                        cue_stems=cue_stems,
                        ignore_album_playlists=ignore_album_playlists,
                        metadata_files=metadata_files,
                    )
            finally:
                os.close(root_fd)

        await asyncio.to_thread(_walk)

    async def _update_cue_stems(self, cue_items: list[FileSystemItem], cue_stems: set[str]) -> None:
        """
        Add the audio files CUE sheets name to cue_stems and release ignored CUE sheets.

        :param cue_items: Every CUE sheet found in this scan.
        :param cue_stems: Absolute paths (without extension) of the CUE sheets in this scan,
            updated to the audio files that must not be imported as regular tracks.
        """
        kept: set[str] = set()
        ignored: set[str] = set()
        for cue_item in cue_items:
            own_stem = cue_item.absolute_path.rsplit(".", 1)[0]
            try:
                cue_sheet = await self._cue.load_cue_sheet(cue_item)
            except InvalidDataError:
                kept.add(own_stem)
                continue
            if is_multi_file_cue(cue_sheet):
                # ignored, so its same-named audio file is a regular track
                ignored.add(own_stem)
                continue
            kept.add(own_stem)
            # a CUE may name an audio file other than its own; hide that companion too
            if companion_stem := cue_referenced_audio_stem(cue_item, cue_sheet):
                cue_stems.add(companion_stem)
                kept.add(companion_stem)
        # applied after every sheet is read so the result does not depend on their order
        cue_stems.difference_update(ignored - kept)

    def _classify_scan_item(
        self,
        item: FileSystemItem,
        *,
        file_checksums: dict[str, str],
        cue_file_checksums: dict[str, set[str]],
        cur_filenames: set[str],
        items_to_process: list[tuple[FileSystemItem, str | None]],
        unchanged_cue_items: list[FileSystemItem],
        cue_stems: set[str],
        ignore_album_playlists: bool,
        metadata_files: list[FileSystemItem],
    ) -> None:
        """
        Route a single scanned file into the correct sync bucket.

        :param item: The file to classify.
        :param file_checksums: Previously stored checksum per provider item id.
        :param cue_file_checksums: Previously stored track checksums keyed by CUE relative_path.
        :param cur_filenames: Receives the ids/paths present in this scan.
        :param items_to_process: Receives changed or new items to process.
        :param unchanged_cue_items: Receives CUE sheets whose checksum matches.
        :param cue_stems: Receives absolute paths (minus extension) of CUE sheets.
        :param ignore_album_playlists: When True, skip playlists nested inside
            album directories.
        :param metadata_files: Receives local metadata files (NFO/images/lyrics) found in the walk.
        """
        if is_metadata_file(item):
            # a local metadata file is never imported media: it carries no provider mapping
            # and is never deleted, only checked (after the walk) for a change worth
            # reparsing its registered representative track
            metadata_files.append(item)
            return
        if self.media_content_type == "audiobooks" and not item.is_dir and is_image_file(item):
            # an audiobook takes any image of its folder as cover, whatever its name
            metadata_files.append(item)
            return
        if not item.is_dir and item.ext and item.ext.lower() in METADATA_FILE_EXTENSIONS:
            # an nfo/image extension is walked only to catch a recognized metadata file above;
            # an unrecognized one (wrong filename) must stay as invisible to the scan as before
            # this feature widened the walk beyond SUPPORTED_EXTENSIONS, or a stray image/nfo
            # on a wrong/empty mount could satisfy the "not empty" check below and silently
            # bypass the safeguard against deleting an entire library
            return
        # a file this provider never imports gets no mapping, so it would flag as
        # changed on every sync; it is still on disk, so record it as present
        if not self._is_imported_file(item):
            cur_filenames.add(item.relative_path)
            return
        if self.media_content_type in ("podcasts", "audiobooks"):
            # an episode or audiobook chapter is not stored in the library, so files are
            # compared per folder once the walk has found all of them
            items_to_process.append((item, None))
            return
        # skip playlists in album directories if configured
        if (
            item.ext in PLAYLIST_EXTENSIONS
            and ignore_album_playlists
            and len(item.relative_path.split("/")) > 2
        ):
            return
        is_cue = item.ext in CUE_EXTENSIONS and self.media_content_type == "music"
        item_checksum = item.checksum
        if is_cue:
            cue_stems.add(item.absolute_path.rsplit(".", 1)[0])
            item_checksum = cue_metadata_checksum(item.checksum)
            prev_checksums = cue_file_checksums.get(item.relative_path, set())
            prev_checksum = min(prev_checksums, default=None)
            checksum_matches = prev_checksums == {item_checksum}
        else:
            prev_checksum = file_checksums.get(item.relative_path)
            checksum_matches = item_checksum == prev_checksum
        if (
            checksum_matches
            and not self._reread_all_files
            and item.relative_path not in self._reread_paths
        ):
            # unchanged, just record it as still present
            cur_filenames.add(item.relative_path)
            if is_cue:
                unchanged_cue_items.append(item)
        else:
            items_to_process.append((item, prev_checksum))

    def _is_imported_file(self, item: FileSystemItem) -> bool:
        """Return True when this provider imports the given file into the library."""
        if self.media_content_type == "music":
            if item.ext in CUE_EXTENSIONS:
                return True
            if item.ext in TRACK_EXTENSIONS:
                return self._sync_tracks
            if item.ext in PLAYLIST_EXTENSIONS:
                return self._sync_playlists
            return False
        if self.media_content_type == "audiobooks":
            return item.ext in AUDIOBOOK_EXTENSIONS
        if self.media_content_type == "podcasts":
            return item.ext in PODCAST_EPISODE_EXTENSIONS
        return False

    def _changed_podcast_folders(
        self,
        episodes: list[FileSystemItem],
        metadata_files: list[FileSystemItem],
        file_checksums: dict[str, str],
        cur_filenames: set[str],
    ) -> list[tuple[FileSystemItem, str | None]]:
        """
        Return one item per podcast folder whose episodes or artwork changed since the last sync.

        Each returned item is the folder itself, with its new signature as checksum, paired
        with the signature stored by the previous sync (None for a new podcast).

        :param episodes: The episode files found by the scan.
        :param metadata_files: The local metadata files (NFO/images) found by the scan.
        :param file_checksums: Previously stored checksum per provider item id.
        :param cur_filenames: Receives the unchanged podcast folders.
        """
        files_by_folder: dict[str, list[FileSystemItem]] = {}
        for episode in episodes:
            files_by_folder.setdefault(episode.relative_parent_path, []).append(episode)
        # the podcast takes its artwork from the folder, so a cover change is a change too
        for item in metadata_files:
            if is_image_file(item) and item.relative_parent_path in files_by_folder:
                files_by_folder[item.relative_parent_path].append(item)
        changed: list[tuple[FileSystemItem, str | None]] = []
        for folder, folder_files in files_by_folder.items():
            signature = get_folder_signature(folder_files)
            prev_signature = file_checksums.get(folder)
            if signature == prev_signature and not self._reread_all_files:
                cur_filenames.add(folder)
                continue
            folder_item = FileSystemItem(
                filename=Path(folder).name,
                relative_path=folder,
                absolute_path=os.path.dirname(folder_files[0].absolute_path),
                is_dir=True,
                checksum=signature,
            )
            changed.append((folder_item, prev_signature))
        return changed

    async def _changed_audiobook_folders(
        self,
        files: list[FileSystemItem],
        metadata_files: list[FileSystemItem],
        file_checksums: dict[str, str],
        library_ids: dict[str, int],
        cur_filenames: set[str],
        scan_errors: ScanErrors,
    ) -> list[AudiobookFolder]:
        """
        Return the audiobook folders with files that need to be read again.

        A book that takes its chapters from its own file is stored with the checksum of that
        file. Any other book takes them from the audio files in its audiobook folder and its
        disc folders, so it is stored with the signature of those folders, which covers their
        artwork too.

        :param files: The audiobook files found by the scan.
        :param metadata_files: The local metadata files (NFO/images) found by the scan.
        :param file_checksums: Previously stored checksum per provider item id.
        :param library_ids: Library item id per provider item id.
        :param cur_filenames: Receives the unchanged files.
        :param scan_errors: The errors raised by the scan.
        """
        failed_folders = {get_audiobook_folder(path) for path in scan_errors.failed_folders}
        files_by_folder: dict[str, list[FileSystemItem]] = {}
        for item in files:
            book_folder = get_audiobook_folder(item.relative_parent_path)
            files_by_folder.setdefault(book_folder, []).append(item)
        artwork_by_folder: dict[str, list[FileSystemItem]] = {}
        for item in metadata_files:
            book_folder = get_audiobook_folder(item.relative_parent_path)
            if is_image_file(item) and book_folder in files_by_folder:
                artwork_by_folder.setdefault(book_folder, []).append(item)
        missing_by_folder: dict[str, list[str]] = {}
        for path in file_checksums.keys() - {item.relative_path for item in files}:
            book_folder = get_audiobook_folder(os.path.dirname(path))
            missing_by_folder.setdefault(book_folder, []).append(path)
        changed_folders: list[AudiobookFolder] = []
        for folder, folder_files in files_by_folder.items():
            await asyncio.sleep(0)
            signature = get_folder_signature([*folder_files, *artwork_by_folder.get(folder, [])])
            prev_checksums = {
                item.relative_path: file_checksums.get(item.relative_path) for item in folder_files
            }
            stored = {
                path: checksum for path, checksum in prev_checksums.items() if checksum is not None
            }
            # a book stored with this signature saw the folder as it is now, so the files
            # that are no book of their own (its chapters) are unchanged too
            folder_unchanged = signature in prev_checksums.values()
            # chapters without a first part belong to no book that can hold the signature
            loose_chapters: set[str] = set()
            if not folder_unchanged and len(stored) < len(folder_files):
                loose_chapters = await self._get_loose_chapters(folder, signature)
            # a multi-file book stored before folder signatures existed only carries the
            # checksum of its own file, so a folder with chapter files is read once more
            reparse = (
                self._force_full_reparse
                or self._reread_all_files
                or (
                    self._reparse_chapter_folders
                    and not folder_unchanged
                    and None in prev_checksums.values()
                )
                # an earlier version could store a book for several files of one multi-file
                # book, so a folder with more than one stored book is read once more
                or (self._reparse_multi_book_folders and len(stored) > 1)
                # an earlier version ordered the chapter files of a book by their plain names,
                # so a folder of chapter files whose paths sort differently now is read once more
                or (
                    self._reparse_file_name_order_folders
                    and folder_unchanged
                    and self._sort_audiobook_files(folder_files, folder)
                    != sorted(
                        folder_files,
                        key=lambda x: get_relative_path(folder, x.relative_path).lower(),
                    )
                )
            )
            files_per_item = (
                Counter(library_ids[path] for path in stored)
                if self._reparse_mixed_audiobooks
                else Counter()
            )
            changed: dict[str, str | None] = {}
            for item in folder_files:
                path = item.relative_path
                prev_checksum = prev_checksums[path]
                if prev_checksum is None:
                    unchanged = folder_unchanged or path in loose_chapters
                else:
                    unchanged = prev_checksum in (item.checksum, signature)
                # an earlier version could store a multi-file book in the library item of one of
                # its chapter files, with the length and chapters of that file
                mixed = prev_checksum == signature and files_per_item[library_ids[path]] > 1
                if unchanged and not reparse and not mixed:
                    cur_filenames.add(path)
                else:
                    changed[path] = prev_checksum
            if changed:
                changed_folders.append(
                    AudiobookFolder(
                        path=folder,
                        signature=signature,
                        files=folder_files,
                        changed=changed,
                        stored=stored,
                        library_ids={path: library_ids[path] for path in stored},
                        missing=missing_by_folder.get(folder, []),
                        incomplete=folder in failed_folders,
                    )
                )
        return changed_folders

    @staticmethod
    def _without_album_folder_playlists(
        items_to_process: list[tuple[FileSystemItem, str | None]], cur_filenames: set[str]
    ) -> list[tuple[FileSystemItem, str | None]]:
        """
        Return the items to process without the playlists that sit next to tracks in a folder.

        Playlists in the top folder are kept. The dropped playlists are removed from
        cur_filenames too, so the deletion pass removes them from the library.

        :param items_to_process: The sync's changed/new items.
        :param cur_filenames: The ids/paths present in this scan; loses the dropped playlists.
        """
        scanned_paths = cur_filenames.union(item.relative_path for item, _ in items_to_process)
        track_folders = {
            path.rpartition("/")[0]
            for path in scanned_paths
            if path.rpartition(".")[2].lower() in TRACK_EXTENSIONS
        }
        track_folders.discard("")
        album_playlists = {
            path
            for path in scanned_paths
            if path.rpartition(".")[2].lower() in PLAYLIST_EXTENSIONS
            and path.rpartition("/")[0] in track_folders
        }
        cur_filenames.difference_update(album_playlists)
        return [
            (item, prev_checksum)
            for item, prev_checksum in items_to_process
            if item.relative_path not in album_playlists
        ]

    async def _root_artist_path(self, name: str) -> str | None:
        """
        Return a root-level artist folder matching this exact name, if any.

        Tries the plain name and its filesystem-safe variant, so a root-level folder that
        differs only in punctuation (e.g. "AC/DC" stored as "ACDC") still resolves.

        :param name: The artist name (or a sort-name alias) to match against a root folder.
        """
        if await self._has_path(name):
            return name
        safe_name = create_safe_string(name, lowercase=False, replace_space=False)
        if await self._has_path(safe_name):
            return safe_name
        return None

    async def _find_artist_path(
        self, candidate_name: str, album_dir: str | None, *, exact_only: bool = False
    ) -> str | None:
        """
        Return an artist folder for one name candidate: a root, ancestor, or known item's path.

        :param candidate_name: The artist name (or a sort-name alias) to match against a folder.
        :param album_dir: The album directory whose ancestors are searched, if any.
        :param exact_only: Only accept an exact (normalized) match, skipping the relaxed
            (fuzzy) fallback built into the ancestor search.
        """
        if artist_path := await self._root_artist_path(candidate_name):
            return artist_path
        if album_dir and (
            artist_path := get_artist_dir(
                candidate_name, album_dir=album_dir, exact_only=exact_only
            )
        ):
            return artist_path
        # check if we have an existing item to retrieve the artist path
        async for item in self.mass.music.artists.iter_library_items(
            search=candidate_name, provider=self.instance_id
        ):
            if not compare_strings(candidate_name, item.name):
                continue
            for prov_mapping in item.provider_mappings:
                if prov_mapping.provider_instance == self.instance_id and prov_mapping.url:
                    return prov_mapping.url
        return None

    async def _resolve_artist_representative_track(self, artist: Artist) -> str | None:
        """
        Return the path of one available file of this artist, to register its metadata files.

        Prefers a track the artist is credited on, else a track of an album of this provider the
        artist is the album artist of. None when this provider has no such file.

        :param artist: The library artist to find a file for.
        """
        assert self.mass.music.database
        own_tracks = f"SELECT track_id FROM {DB_TABLE_TRACK_ARTISTS} WHERE artist_id = :artist_id"
        own_albums = (
            f"SELECT album_id FROM {DB_TABLE_ALBUM_ARTISTS} WHERE artist_id = :artist_id "
            f"AND album_id IN (SELECT item_id FROM {DB_TABLE_PROVIDER_MAPPINGS} "
            "WHERE media_type = 'album' AND provider_instance = :instance_id AND in_library = 1)"
        )
        album_tracks = (
            f"SELECT track_id FROM {DB_TABLE_ALBUM_TRACKS} WHERE album_id IN ({own_albums})"
        )
        for track_ids in (own_tracks, album_tracks):
            # an unavailable mapping is a stale library row, not a resolvable path: using it
            # could point the caller's next `_scandir`/`exists` at an already removed folder
            query = (
                f"SELECT provider_item_id FROM {DB_TABLE_PROVIDER_MAPPINGS} "
                "WHERE media_type = 'track' AND provider_instance = :instance_id "
                f"AND in_library = 1 AND available = 1 AND item_id IN ({track_ids})"
            )
            rows = await self.mass.music.database.get_rows_from_query(
                query, {"instance_id": self.instance_id, "artist_id": int(artist.item_id)}, limit=1
            )
            if rows:
                # a CUE-derived track's mapping is a synthetic "<cue path>::<track>" id, not
                # itself a resolvable path; its CUE sheet is, and reprocessing that sheet
                # already refreshes every track (and this artist) it describes
                item_id = str(rows[0]["provider_item_id"])
                parsed = parse_cue_track_id(item_id)
                return parsed[0] if parsed else item_id
        return None

    async def _find_artist_by_folder_name(self, folder_name: str) -> Artist | None:
        """
        Return the one library artist (on this provider) whose name or sort-name matches.

        Used to recover a synthetic artist's identity on the second, not-yet-persisted
        fetch of a path a normal folder/sort-name-alias match just resolved onto.

        :param folder_name: The resolved folder's own basename.
        """
        matches = [
            item
            async for item in self.mass.music.artists.iter_library_items(provider=self.instance_id)
            if compare_strings(folder_name, item.name)
            or (item.sort_name and compare_strings(folder_name, item.sort_name))
        ]
        return matches[0] if len(matches) == 1 else None

    async def _drop_stale_album_artist_caches(self) -> None:
        """
        Drop this provider's own short-lived album/artist/folder-image caches.

        Called before a batch of this sync starts processing, when it reads files again that
        did not change or at least one metadata-file change queued a representative for
        reparsing. A reparse must see the files as they are now, not a stale object left by a
        read within the last 120 seconds; without this, a concurrent parse of the same folder
        (whether the queued representative itself or an unrelated sibling track reprocessed for
        another reason in this same batch) could read - or worse, write back to the database -
        the pre-change data, silently undoing the refresh.
        """
        for stale_category in (
            CACHE_CATEGORY_ALBUM_INFO,
            CACHE_CATEGORY_ARTIST_INFO,
            CACHE_CATEGORY_FOLDER_IMAGES,
        ):
            await self.cache.delete(key=None, category=stale_category, provider=self.instance_id)

    async def _queue_changed_metadata_files(
        self,
        metadata_files: list[FileSystemItem],
        file_checksums: dict[str, str],
        cue_file_checksums: dict[str, set[str]],
        items_to_process: list[tuple[FileSystemItem, str | None]],
        force_refresh_tracks: set[str],
    ) -> None:
        """
        Queue the representative track of each changed local metadata file for reparsing.

        A metadata file (NFO or recognized folder image) with no registered cache entry is a
        new or never-parsed file and is ignored here; a full reparse (a manual refresh, or the
        next time its representative track changes for any other reason) registers it. A
        registered file whose token is unchanged is also ignored. Only a registered file whose
        token changed queues its representative track, deduplicated against tracks already
        queued by this sync (whether from another changed metadata file or their own change).
        A changed artist.nfo also marks its artist for a refresh after the tracks.

        This never writes the metadata-file cache itself: only actually reparsing the
        representative track (which re-reads the file) advances its registered token, so a
        failed parse is retried next sync instead of being silently marked as handled. A
        changed recognized image also has its own image cache invalidated unconditionally,
        even when its representative reparse itself is deduplicated away.

        :param metadata_files: Local metadata files collected by this sync's walk.
        :param file_checksums: Previously stored checksum per provider item id.
        :param cue_file_checksums: Previously stored track checksums keyed by CUE relative_path.
        :param items_to_process: The sync's changed/new items; receives queued representatives.
        :param force_refresh_tracks: Receives the relative_path of every representative that
            was actually queued (new or deduplicated against one already queued); a non-empty
            result tells the caller to drop this provider's own short-lived album/artist/
            folder-image caches before processing, so a concurrent parse of the same folder
            cannot hand back or write back the pre-change data. Left empty when nothing was
            actually queued (e.g. every representative failed to resolve).
        """
        # one bulk load instead of one query per metadata file, which otherwise would mean
        # thousands of sequential cache reads on a large library every single sync
        registrations = await self.cache.get_all(
            provider=self.instance_id, category=CACHE_CATEGORY_METADATA_FILE
        )
        queued_tracks = {item.relative_path for item, _ in items_to_process}
        for meta_item in metadata_files:
            cached = registrations.get(meta_item.relative_path)
            if not cached:
                continue
            if cached.get("token") == meta_item.metadata_change_token:
                continue
            track_path = cached.get("track")
            if not track_path:
                continue
            if is_image_file(meta_item):
                # invalidate unconditionally, even when the representative reparse below is
                # deduplicated away (e.g. the track itself also changed, or another metadata
                # file already queued it this sync): the image keeps the same (provider, path)
                # identity, so skipping this here would leave its old bytes cached regardless
                await self.mass.metadata.invalidate_image_cache(
                    self.instance_id, meta_item.relative_path
                )
            if meta_item.filename.lower() == "artist.nfo":
                # reparsing a track only adds an artist's missing ids, so the artist itself
                # is refreshed after the tracks
                self._changed_artist_paths.add(meta_item.relative_parent_path)
            if track_path in queued_tracks:
                # already queued for another reason (its own content changed, or another
                # metadata file got here first): still needs the stale-cache drop below, since
                # that reparse must see this change too
                force_refresh_tracks.add(track_path)
                continue
            try:
                track_item = await self.resolve(track_path)
            except MediaNotFoundError, OSError:
                # the representative no longer resolves: leave the old token in place so a
                # future sync (once a fresh representative registers) or a manual refresh
                # can recover; this change is deferred, not lost - and since nothing is
                # actually queued, the stale-cache drop below is not needed either
                continue
            if track_item.is_dir:
                continue
            queued_tracks.add(track_path)
            force_refresh_tracks.add(track_path)
            if track_item.ext in CUE_EXTENSIONS:
                # a CUE sheet's own checksum is not tracked under its path in file_checksums,
                # only the synthetic per-track ids it expands into are
                prev_checksum = min(cue_file_checksums.get(track_path, set()), default=None)
            else:
                prev_checksum = file_checksums.get(track_path)
            items_to_process.append((track_item, prev_checksum))

    async def _refresh_changed_albums(self) -> None:
        """Overwrite each library album of a changed file with the album as parsed from it."""
        for album_id, album in sorted(self._changed_albums.items()):
            db_album = await self.mass.music.albums.get_library_item_by_prov_id(
                album_id, self.instance_id
            )
            if not db_album:
                continue
            # one library album can be linked to several folders of this source
            # and the overwrite below would drop all but this one
            album.provider_mappings.update(
                mapping
                for mapping in db_album.provider_mappings
                if mapping.provider_instance == self.instance_id
                and mapping not in album.provider_mappings
            )
            try:
                await self.mass.music.albums.update_item_in_library(
                    db_album.item_id, album, overwrite=True
                )
            except Exception as err:
                # one album must not fail the whole sync
                self.logger.error(
                    "Error refreshing album %s - %s",
                    album_id,
                    err,
                    exc_info=err if self.logger.isEnabledFor(logging.DEBUG) else None,
                )

    async def _refresh_changed_artists(self) -> None:
        """Overwrite each library artist whose artist.nfo changed with its reparsed details."""
        for artist_path in sorted(self._changed_artist_paths):
            db_artist = await self.mass.music.artists.get_library_item_by_prov_id(
                artist_path, self.instance_id
            )
            if not db_artist:
                continue
            # the cached artist was parsed from a track's tags, which may spell it differently
            await self.cache.delete(
                key=artist_path, category=CACHE_CATEGORY_ARTIST_INFO, provider=self.instance_id
            )
            try:
                artist = await self.get_artist(artist_path)
                # one library artist can be linked to several folders of this source
                # and the overwrite below would drop all but this one
                artist.provider_mappings.update(
                    mapping
                    for mapping in db_artist.provider_mappings
                    if mapping.provider_instance == self.instance_id
                    and mapping not in artist.provider_mappings
                )
                await self.mass.music.artists.update_item_in_library(
                    db_artist.item_id, artist, overwrite=True
                )
            except Exception as err:
                # one artist must not fail the whole sync
                self.logger.error(
                    "Error refreshing artist %s - %s",
                    artist_path,
                    err,
                    exc_info=err if self.logger.isEnabledFor(logging.DEBUG) else None,
                )

    async def _register_metadata_file(
        self, item: FileSystemItem, representative_track: str | None
    ) -> None:
        """
        Remember a local metadata file's current token and its representative track.

        Called whenever album/artist parsing reads an NFO file or enumerates a recognized
        folder image, so a later sync can detect the file changing on disk and reparse just
        that one representative track. This cache is derivative, not authoritative: it is
        never consulted by parsing itself, only by the sync walk's change detection.

        :param item: The metadata file (NFO or recognized folder image) that was just read.
        :param representative_track: The track whose reparse rebuilds this item; skipped when
            falsy, since there is then nothing useful to reparse later.
        """
        if not representative_track:
            return
        await self.cache.set(
            key=item.relative_path,
            data={"token": item.metadata_change_token, "track": representative_track},
            provider=self.instance_id,
            category=CACHE_CATEGORY_METADATA_FILE,
            expiration=METADATA_FILE_CACHE_EXPIRATION,
            # this is functional registration data the feature depends on, not a disposable
            # cache: keep it out of a generic "clear cache" action
            persistent=True,
        )

    async def _queue_changed_lyrics_files(
        self,
        metadata_files: list[FileSystemItem],
        file_checksums: dict[str, str],
        cur_filenames: set[str],
        items_to_process: list[tuple[FileSystemItem, str | None]],
        scan_complete: bool,
    ) -> None:
        """Collect the added, changed and removed lyrics files and queue their tracks."""
        lyrics_files = await asyncio.to_thread(self._lyrics_files_by_stem, metadata_files)
        # an incomplete walk can miss a lyrics file that is still there
        self._sync_lyrics_files = lyrics_files if scan_complete else None
        lyrics_changes = self._sync_lyrics_changes
        registrations = await self.cache.get_all(
            provider=self.instance_id, category=CACHE_CATEGORY_LYRICS_FILES
        )
        for stem, item in lyrics_files.items():
            # this goes through every lyrics file of the library
            await asyncio.sleep(0)
            if registrations.get(stem) != item.metadata_change_token:
                lyrics_changes[stem] = item.metadata_change_token
        if scan_complete:
            # only a complete walk proves that a lyrics file is gone
            lyrics_changes.update(dict.fromkeys(registrations.keys() - lyrics_files.keys()))
        if not lyrics_changes:
            return
        queued_tracks = {item.relative_path for item, _ in items_to_process}
        trackless = set(lyrics_changes)
        for track_path in cur_filenames | queued_tracks:
            # this goes through every file of the library
            await asyncio.sleep(0)
            stem, _, ext = track_path.rpartition(".")
            if stem not in lyrics_changes or ext.lower() not in TRACK_EXTENSIONS:
                continue
            trackless.discard(stem)
            if track_path in queued_tracks:
                continue
            try:
                track_item = await self.resolve(track_path)
            except Exception as err:  # noqa: BLE001 - a remote source can fail on one file
                # left unrecorded, so the next sync tries this track again
                self.logger.warning(
                    "Failed to read %s for its changed lyrics file: %s", track_path, str(err)
                )
                continue
            items_to_process.append((track_item, file_checksums.get(track_path)))
        # a lyrics file without a track has no reread to wait for, and only a complete walk
        # proves that it has none
        if scan_complete:
            for stem in trackless:
                await self._record_lyrics_file(stem)

    async def _read_lyrics_file(self, file_item: FileSystemItem) -> str | None:
        """Return the content of the lyrics file next to an audio file, if it has one."""
        stem = file_item.relative_path.rpartition(".")[0]
        lyrics_path: str | None = None
        if self._sync_lyrics_files is not None and not BYPASS_CACHE.get():
            if lyrics_item := self._sync_lyrics_files.get(stem):
                lyrics_path = lyrics_item.relative_path
        else:
            for ext in (LYRICS_FILE_EXTENSION, LYRICS_FILE_EXTENSION.upper()):
                if await self._has_path(candidate := f"{stem}.{ext}"):
                    lyrics_path = candidate
                    break
        if lyrics_path is None:
            return None
        try:
            raw = await self._read_file(lyrics_path)
            return raw.decode(await detect_charset(raw), errors="replace")
        except Exception as err:  # noqa: BLE001 - lyrics are optional, sources vary
            self.logger.warning("Failed to read lyrics file %s: %s", lyrics_path, str(err))
            # neither pending nor recorded, so the next sync reads the file again
            self._sync_lyrics_changes.pop(stem, None)
            await self.cache.delete(
                key=stem, category=CACHE_CATEGORY_LYRICS_FILES, provider=self.instance_id
            )
            return None

    async def _record_lyrics_file(self, stem: str) -> None:
        """Record the pending change of a lyrics file, by its path without the extension."""
        if stem not in self._sync_lyrics_changes:
            return
        if (token := self._sync_lyrics_changes.pop(stem)) is None:
            await self.cache.delete(
                key=stem, category=CACHE_CATEGORY_LYRICS_FILES, provider=self.instance_id
            )
            return
        await self.cache.set(
            key=stem,
            data=token,
            provider=self.instance_id,
            category=CACHE_CATEGORY_LYRICS_FILES,
            expiration=METADATA_FILE_CACHE_EXPIRATION,
            persistent=True,
        )

    @staticmethod
    def _lyrics_files_by_stem(items: Iterable[FileSystemItem]) -> dict[str, FileSystemItem]:
        """Return the lyrics files among the given files, by their path without the extension."""
        lyrics_files: dict[str, FileSystemItem] = {}
        for item in items:
            if item.ext != LYRICS_FILE_EXTENSION:
                continue
            stem = item.relative_path.rpartition(".")[0]
            # "Song.lrc" next to "Song.LRC" picks the same one whatever the listing order
            existing = lyrics_files.get(stem)
            if existing is None or item.filename < existing.filename:
                lyrics_files[stem] = item
        return lyrics_files

    @staticmethod
    def _add_nfo_candidate(by_name: dict[str, FileSystemItem], item: FileSystemItem) -> None:
        """
        Add one recognized NFO file to a per-directory candidate map, order-independently.

        Two files differing only in case (e.g. ``album.nfo`` and ``ALBUM.NFO`` in the same
        directory - an unusual layout, but possible on a case-sensitive filesystem) must resolve
        to the same one regardless of directory-listing order, so the sync's walk and an
        on-demand listing never disagree: the lexicographically first literal filename always
        wins, deterministically.
        """
        name = item.filename.lower()
        if name not in NFO_FILENAMES:
            return
        existing = by_name.get(name)
        if existing is None or item.filename < existing.filename:
            by_name[name] = item

    @staticmethod
    def _build_nfo_index(
        metadata_files: list[FileSystemItem],
    ) -> dict[str, dict[str, FileSystemItem]]:
        """Group this sync's walked album.nfo/artist.nfo by parent directory."""
        index: dict[str, dict[str, FileSystemItem]] = {}
        for item in metadata_files:
            # metadata_files also carries folder artwork; skip those before creating a
            # per-directory entry, or every image-bearing folder would get an empty one
            if item.filename.lower() not in NFO_FILENAMES:
                continue
            LocalFileSystemProvider._add_nfo_candidate(
                index.setdefault(item.relative_parent_path, {}), item
            )
        return index

    @contextlib.contextmanager
    def _ondemand_listing_scope(self) -> Iterator[None]:
        """
        Memoize on-demand folder listings for one outermost parse.

        A no-op once the sync's own NFO index is ready (lookups are already O(1) from it) or
        when already inside an outer scope, so nested album/artist resolution within one
        parse shares a single memo and reuses a folder's already-completed listing - though
        two concurrent lookups racing the very first listing of a folder can still both list
        it, bounded by concurrency - including for a track processed while the sync's walk is
        still in progress, or the whole batch of tracks processed while an incomplete scan
        left that index unready. A forced refresh never takes that index shortcut regardless
        (see :meth:`_nfo_item_for`),
        so it still needs - and gets - its own memo here.
        """
        if (self._sync_nfo_index_ready and not BYPASS_CACHE.get()) or (
            _ONDEMAND_NFO_ITEMS.get() is not None
        ):
            yield
            return
        items_token = _ONDEMAND_NFO_ITEMS.set({})
        try:
            yield
        finally:
            _ONDEMAND_NFO_ITEMS.reset(items_token)

    async def _nfo_item_for(self, folder: str, filename: str) -> FileSystemItem | None:
        """
        Return a folder's named NFO file, from the sync index or a listing on demand.

        Listing (not a direct path probe) matches the sync's own case-insensitive NFO
        recognition. A forced refresh (``BYPASS_CACHE``) always lists directly, even during
        a concurrent background sync, since that sync's index is a provider-wide snapshot
        that could otherwise still serve the stale listing the refresh was meant to bypass.
        Outside that index (before it is built, or an incomplete scan left it unready), the
        per-parse on-demand memo below still applies, since `sync_library` wraps its whole
        batch in one shared :meth:`_ondemand_listing_scope`, not a scope per track.

        :param folder: The candidate directory to look in.
        :param filename: ``album.nfo`` or ``artist.nfo``.
        """
        if self._sync_nfo_index_ready and not BYPASS_CACHE.get():
            return self._sync_nfo_by_dir.get(folder, {}).get(filename)
        memo = _ONDEMAND_NFO_ITEMS.get()
        if memo is not None:
            if folder not in memo:
                memo[folder] = await self._list_nfo_candidates(folder)
            candidates = memo[folder]
        else:
            candidates = await self._list_nfo_candidates(folder)
        return candidates.get(filename)

    async def _list_nfo_candidates(self, folder: str) -> dict[str, FileSystemItem]:
        """
        Return a folder's recognized NFO files, keyed by lowercase filename.

        A listing failure is not caught here: every bounded candidate directory is either the
        track's own directory or an ancestor of it, so it necessarily exists; a raised error is
        therefore a genuine transient storage failure and must propagate just like a `_read_file`
        failure, so the caller (and, during a sync, `_process_item_async`) can defer and retry
        instead of silently treating the folder as having no NFO.
        """
        # bypass a cloud-backed provider's own short-lived listing cache during an explicit
        # "Refresh item", so an NFO just added to disk is seen right away instead of only
        # after that cache naturally expires
        items = await self._scandir(folder, use_cache=not BYPASS_CACHE.get())
        by_name: dict[str, FileSystemItem] = {}
        for item in items:
            if not item.is_dir:
                self._add_nfo_candidate(by_name, item)
        return by_name

    async def _load_nfo_root(
        self, nfo_item: FileSystemItem, root_tag: str
    ) -> dict[str, Any] | None:
        """
        Read and parse one NFO file, returning its root element or None when malformed.

        :param nfo_item: The NFO file to read.
        :param root_tag: The expected root element name (``album`` or ``artist``).
        """
        raw = await self._read_file(nfo_item.relative_path)
        return await asyncio.to_thread(parse_nfo_root, raw, root_tag)

    def _nfo_applies_cleanly(self, root: dict[str, Any], kind: str) -> bool:
        """
        Return True when an NFO root's consumed fields are well-shaped and apply without error.

        Used before trusting an NFO as folder identity, so a title/id that happens to match but
        carries an invalid field never resolves a directory that enrichment would then reject
        anyway. Every field ``parse_album_nfo``/``parse_artist_nfo`` reads must be a plain scalar
        (not a repeated/nested XML element reaching a string-only assignment or helper without
        raising), and a present MusicBrainz id must actually be a valid UUID, not merely absent.

        :param root: The parsed NFO root.
        :param kind: ``album`` or ``artist``.
        """
        fields, mbid_fields = (
            (_ALBUM_NFO_FIELDS, _ALBUM_MBID_FIELDS)
            if kind == "album"
            else (_ARTIST_NFO_FIELDS, _ARTIST_MBID_FIELDS)
        )
        for field in fields:
            value = root.get(field)
            if value is None:
                continue
            if field in _LIST_ALLOWED_NFO_FIELDS:
                if not isinstance(value, str) and not (
                    isinstance(value, list | tuple) and all(isinstance(v, str) for v in value)
                ):
                    return False
            elif not isinstance(value, str):
                return False
        for field in mbid_fields:
            raw = root.get(field)
            if isinstance(raw, str) and raw.strip() and clean_mbid(raw) is None:
                return False
        try:
            if kind == "album":
                scratch_album = Album(
                    item_id="", provider=self.instance_id, name="", provider_mappings=set()
                )
                parse_album_nfo(scratch_album, root)
            else:
                scratch_artist = Artist(
                    item_id="", provider=self.instance_id, name="", provider_mappings=set()
                )
                parse_artist_nfo(scratch_artist, root)
        except ValueError, TypeError, AttributeError:
            # AttributeError covers a non-scalar field shape (e.g. a repeated/nested XML
            # element) reaching a string-only helper such as split_items
            return False
        return True

    async def _resolve_album_dir_via_nfo(
        self, track_dir: str, tags: AudioTags, rejected: set[str] | None = None
    ) -> tuple[str, FileSystemItem, dict[str, Any]] | None:
        """
        Return ``(album_dir, nfo_item, root)`` resolved from a validated album.nfo, or None.

        Bounded to ``track_dir`` and its immediate parent: a recognized disc subfolder's own
        album.nfo is never trusted as identity, only its parent's is, and the provider's own
        root is never a candidate either (like the normal, non-NFO folder match, it can never
        identify one specific album out of the many the root may contain). ``track_dir`` itself
        is tried first - it is the nearer, more specific candidate - before falling back to the
        parent, so a same-title album.nfo one level up (e.g. a stray leftover from a prior,
        flatter layout) can never outrank the track's own, definitively correct one. A
        candidate's album.nfo must positively match this track's MusicBrainz album/release-
        group id or its album title, and apply cleanly, before it is trusted; a malformed or
        non-matching NFO leaves the album unresolved (synthetic, tag-only).

        :param track_dir: The directory the track file lives in.
        :param tags: The track's audio tags, matched against a candidate NFO.
        :param rejected: When given, every folder whose own album.nfo exists but fails to
            positively identify this album is added here, so a later relaxed (fuzzy/layout/
            date-prefix) match landing on that same folder knows not to trust that same
            rejected file.
        """
        album_id = clean_mbid(tags.musicbrainz_albumid, tags.filename)
        rg_id = clean_mbid(tags.musicbrainz_releasegroupid, tags.filename)
        album_name, album_version = (
            parse_title_and_version(tags.album) if tags.album else (None, "")
        )
        album_artist_ids = tuple(
            cleaned
            for raw_id in tags.musicbrainz_albumartistids
            if (cleaned := clean_mbid(raw_id, tags.filename))
        )
        candidates: list[str] = []
        if track_dir and not is_disc_dir(Path(track_dir).name):
            candidates.append(track_dir)
        candidates.extend(d for d in (os.path.dirname(track_dir),) if d)
        for folder in candidates:
            nfo_item = await self._nfo_item_for(folder, "album.nfo")
            if nfo_item is None:
                continue
            root = await self._load_nfo_root(nfo_item, "album")
            if (
                root is not None
                and self._album_nfo_matches(
                    root, album_id, rg_id, album_name, album_artist_ids, album_version
                )
                and self._nfo_applies_cleanly(root, "album")
            ):
                return folder, nfo_item, root
            if root is not None and rejected is not None:
                rejected.add(folder)
        return None

    async def _album_nfo_for(
        self,
        folder_path: str,
        validated_item: FileSystemItem | None,
        validated_root: dict[str, Any] | None,
        rejected_folders: set[str],
        loaded: dict[str, tuple[FileSystemItem, dict[str, Any]] | None],
    ) -> tuple[FileSystemItem, dict[str, Any]] | None:
        """
        Return the album.nfo (file and parsed root) that may apply to the given folder, if any.

        :param folder_path: The album or disc folder to look in.
        :param validated_item: The NFO that resolved the album's identity, if any.
        :param validated_root: The parsed root of that validated NFO.
        :param rejected_folders: Folders whose own album.nfo was read and rejected as identity.
        :param loaded: Per-album memo of NFOs already read, so a file is parsed only once.
        """
        if folder_path in loaded:
            return loaded[folder_path]
        result: tuple[FileSystemItem, dict[str, Any]] | None = None
        if validated_item is not None and validated_root is not None:
            # identity came from the validated NFO resolution, so only that winning NFO
            # applies. An album.nfo the other candidate folder happens to hold was never
            # validated against this track and must not overwrite the resolved album.
            if folder_path == validated_item.relative_parent_path:
                result = (validated_item, validated_root)
        elif folder_path not in rejected_folders and (
            nfo_item := await self._nfo_item_for(folder_path, "album.nfo")
        ):
            # a folder whose own album.nfo was read and rejected as identity is skipped, so
            # a relaxed (fuzzy/layout/date-prefix) match landing here never trusts that file
            if root := await self._load_nfo_root(nfo_item, "album"):
                result = (nfo_item, root)
            else:
                self.logger.warning("Failed to parse album NFO file %s", nfo_item.relative_path)
        loaded[folder_path] = result
        return result

    @staticmethod
    def _album_nfo_matches(
        root: dict[str, Any],
        album_id: str | None,
        rg_id: str | None,
        album_name: str | None,
        album_artist_ids: tuple[str, ...] = (),
        album_version: str = "",
    ) -> bool:
        """Return True when an album.nfo positively identifies this track's album."""
        nfo_artist_id = clean_mbid(root.get("musicbrainzalbumartistid"), "musicbrainzalbumartistid")
        if nfo_artist_id and album_artist_ids and nfo_artist_id not in album_artist_ids:
            # the NFO names a different album artist than this track's tags: reject even a
            # matching title or album id, since it may belong to another artist's same-named
            # or same-catalog-numbered album
            return False
        comparisons: list[bool] = []
        for field, tag_id in (
            ("musicbrainzalbumid", album_id),
            ("musicbrainzreleasegroupid", rg_id),
        ):
            if not tag_id:
                continue
            nfo_id = clean_mbid(root.get(field), field)
            if nfo_id:
                comparisons.append(nfo_id == tag_id)
        if comparisons:
            # every comparable id must agree; one mismatch rejects even if another id matched
            return all(comparisons)
        if not album_name:
            return False
        nfo_title = root.get("title") or root.get("name")
        if not nfo_title:
            return False
        # strip the NFO title's own edition/version suffix the same way the track's tag-derived
        # album name already was (matching how parse_album_nfo treats the title once applied),
        # so e.g. "Album (Deluxe Edition)" compares as "Album" on both sides
        nfo_name, nfo_version = parse_title_and_version(str(nfo_title))
        if album_version and nfo_version and not compare_strings(album_version, nfo_version, False):
            # both sides name a specific edition (e.g. "Live" vs "Remix"): never a match on
            # the base title alone, even though it is otherwise identical on both sides
            return False
        # strict comparison: folder identity must not be granted on a fuzzy/near match (e.g.
        # "Album 1" vs "Album 2"), only an (almost) exact one after normalization
        return compare_strings(nfo_name, album_name)

    async def _resolve_artist_dir_via_nfo(
        self, album_dir: str, name: str, mbid: str | None, rejected: set[str] | None = None
    ) -> tuple[str, FileSystemItem, dict[str, Any]] | None:
        """
        Return ``(artist_path, nfo_item, root)`` resolved from a validated artist.nfo, or None.

        Walks the same bounded ancestor levels as the normal folder-name lookup, from the album
        directory's parent upward, but never as far as the provider's own root: like the normal
        folder-name match, an artist.nfo there could not identify one specific artist out of the
        many the root may contain. The first ancestor whose artist.nfo positively matches this
        artist's MusicBrainz id or name - and applies cleanly - is trusted; a mismatching,
        malformed or marker-only (no id or name) NFO is skipped and the walk continues.

        :param album_dir: The album directory whose ancestors are searched.
        :param name: The artist name to match.
        :param mbid: The artist's cleaned MusicBrainz id, if any.
        :param rejected: When given, every folder whose own artist.nfo exists but fails to
            positively identify this artist is added here, so a later relaxed (fuzzy/alias)
            match landing on that same folder knows not to trust that same rejected file.
        """
        parentdir = os.path.dirname(album_dir)
        for _ in range(3):
            if not parentdir:
                break
            nfo_item = await self._nfo_item_for(parentdir, "artist.nfo")
            if nfo_item is not None:
                root = await self._load_nfo_root(nfo_item, "artist")
                if (
                    root is not None
                    and self._artist_nfo_matches(root, name, mbid)
                    and self._nfo_applies_cleanly(root, "artist")
                ):
                    return parentdir, nfo_item, root
                if rejected is not None:
                    rejected.add(parentdir)
            parentdir = os.path.dirname(parentdir)
        return None

    @staticmethod
    def _artist_nfo_matches(root: dict[str, Any], name: str, mbid: str | None) -> bool:
        """Return True when an artist.nfo positively identifies this artist by id or name."""
        if mbid:
            nfo_mbid = clean_mbid(root.get("musicbrainzartistid"), "artist.nfo")
            if nfo_mbid:
                return nfo_mbid == mbid
        nfo_name = root.get("title") or root.get("name")
        # strict comparison: folder identity must not be granted on a fuzzy/near match (e.g.
        # "Artist 1" vs "Artist 2"), only an (almost) exact one after normalization
        return bool(nfo_name) and compare_strings(str(nfo_name), name)

    async def _album_folder_exists(self, prov_album_id: str) -> bool:
        """Return False when a library album's own folder is gone, raise when it can't be told."""
        db_album = await self.mass.music.albums.get_library_item_by_prov_id(
            prov_album_id, self.instance_id
        )
        # an album not in the library is looked up on disk anyway, and one built from tags
        # alone has no folder of its own
        if db_album is None or not any(
            x.provider_instance == self.instance_id and x.item_id == prov_album_id and x.url
            for x in db_album.provider_mappings
        ):
            return True
        if await self.exists(prov_album_id):
            return True
        if not await self._is_reachable():
            msg = f"Storage of {self.base_path} is not available"
            raise ProviderUnavailableError(msg)
        return False

    async def _iter_album_tracks(self, prov_album_id: str) -> AsyncGenerator[Track]:
        """
        Yield an album's tracks, lazily, so a caller needing only the first can stop early.

        Served from the database when this id is already mapped: the library tracks with a
        file in the album's folder, each carrying only those files, so a recording's file in
        another album's folder is left out; under an album id that is no folder, the tracks
        keep all of their files on this provider. Otherwise (the second, id-changed fetch of a
        manual "Refresh item" that has just resolved a previously synthetic album onto its real
        folder, before that mapping is persisted) the folder's own tracks are parsed directly,
        so the refresh still succeeds instead of raising on a mapping that is only about to
        exist.

        :param prov_album_id: This provider's album id (a path, once resolved).
        """
        db_album = await self.mass.music.albums.get_library_item_by_prov_id(
            prov_album_id, self.instance_id
        )
        if db_album is not None:
            album_tracks = await self.mass.music.albums.get_library_album_tracks(db_album.item_id)
            files = {
                id(track): {
                    x for x in track.provider_mappings if x.provider_instance == self.instance_id
                }
                for track in album_tracks
            }
            # the album's files sit in its folder or in a disc folder below it, as
            # _scan_folder_tracks finds them
            in_folder = {
                track_id: {
                    x
                    for x in own
                    if prov_album_id
                    in (os.path.dirname(x.item_id), os.path.dirname(os.path.dirname(x.item_id)))
                }
                for track_id, own in files.items()
            }
            # an album id made up of the artist and album name holds no files
            if any(in_folder.values()):
                files = in_folder
            for track in album_tracks:
                if own := files[id(track)]:
                    yield replace(track, provider_mappings=own)
            return
        if not await self.exists(prov_album_id):
            msg = f"Album not found: {prov_album_id}"
            raise MediaNotFoundError(msg)
        # one shared scope for the whole scan, not one per track: every _parse_track call below
        # would otherwise open and close its own scope, re-listing the same candidate ancestor
        # folders once per track instead of once for the album
        with self._ondemand_listing_scope():
            async for track in self._scan_folder_tracks(prov_album_id):
                yield track

    async def _scan_folder_tracks(self, folder: str) -> AsyncIterator[Track]:
        """
        Yield every parseable track under a folder or one of its immediate child directories.

        The folder itself is scanned first; a child directory is only listed if the caller
        needs more than the folder alone provided, so a single-track lookup (:meth:`get_album`)
        skips subfolder listings entirely on a cloud/WebDAV backend. Every child is tried, not
        only regex-recognized disc folders, since the album may live in an arbitrarily named
        subfolder; the ``track.album.item_id == folder`` filter keeps only tracks belonging to
        this exact folder.

        :param folder: The folder to scan; also every one of its immediate child directories.
        """
        # shared across this folder and every child directory below, so a single CUE sheet
        # naming a child folder's companion audio file (e.g. one CUE covering the whole
        # album, split across "Disc 1"/"Disc 2" subfolders) still excludes that companion
        # once its own subfolder is scanned, instead of parsing it again as a duplicate track
        cue_stems: set[str] = set()
        entries = await self._scandir(folder)
        async for track in self._yield_scanned_tracks(folder, entries, cue_stems):
            yield track
        for entry in entries:
            if entry.is_dir:
                child_entries = await self._scandir(entry.relative_path)
                async for track in self._yield_scanned_tracks(folder, child_entries, cue_stems):
                    yield track

    async def _yield_scanned_tracks(
        self, folder: str, items: list[FileSystemItem], cue_stems: set[str]
    ) -> AsyncIterator[Track]:
        """
        Yield every parseable track among one directory's own (already listed) items.

        A CUE's own file and the companion audio file it names are never yielded separately -
        only the CUE's own segmented tracks represent them, mirroring the sync/browse paths'
        CUE-stem exclusion. A missing companion audio file or unparsable CUE sheet is checked
        explicitly before constructing the CUE's album, and only that is treated as "this file
        is unreadable" and skipped. A failure past that point (constructing the album via this
        same NFO resolution) propagates instead, since a cloud/WebDAV `_read_file` also raises
        `MediaNotFoundError` for a transient read failure, not only a genuinely missing file.
        Used only by :meth:`_scan_folder_tracks`.

        :param folder: The top-level folder this album resolved to, matched against each
            parsed track's own album identity.
        :param items: One directory's own listed entries (never a nested listing).
        :param cue_stems: Companion-audio stems already absorbed by a CUE sheet found in this
            folder or an earlier one in this same scan; grown here with this folder's own
            CUEs and still shared with every directory scanned afterwards.
        """
        cue_sheets: dict[str, CueSheet] = {}
        for item in items:
            if item.is_dir or item.ext not in CUE_EXTENSIONS:
                continue
            try:
                cue_sheet = await self._cue.load_cue_sheet(item)
            except InvalidDataError:
                continue
            if not cue_sheet.tracks:
                # parses cleanly but names no tracks (e.g. truncated/malformed content):
                # excluding its same-named companion here would lose that otherwise
                # playable file entirely, since this CUE itself yields nothing below
                continue
            cue_sheets[item.relative_path] = cue_sheet
            if is_multi_file_cue(cue_sheet):
                continue
            cue_stems.add(item.absolute_path.rsplit(".", 1)[0])
            if companion_stem := cue_referenced_audio_stem(item, cue_sheet):
                cue_stems.add(companion_stem)
        for item in items:
            if item.is_dir:
                continue
            if item.ext in CUE_EXTENSIONS:
                loaded_cue_sheet = cue_sheets.get(item.relative_path)
                if loaded_cue_sheet is None:
                    self.logger.warning("Skipping unreadable CUE sheet %s", item.relative_path)
                    continue
                if is_multi_file_cue(loaded_cue_sheet):
                    continue
                if await self._cue.find_audio_file(item, loaded_cue_sheet) is None:
                    self.logger.warning(
                        "Skipping CUE sheet with missing companion audio file: %s",
                        item.relative_path,
                    )
                    continue
                try:
                    # InvalidDataError here covers the audio file's own unreadable/corrupt
                    # tags (e.g. no determinable duration); a MediaNotFoundError past this
                    # point can only come from constructing this CUE's album (this call's own
                    # NFO resolution reading an NFO file) or a similarly transient storage
                    # failure, and must propagate instead of being mistaken for a bad CUE
                    cue_tracks = await self._cue.parse_tracks(item)
                except InvalidDataError as err:
                    self.logger.warning(
                        "Skipping unreadable CUE sheet %s: %s", item.relative_path, err
                    )
                    continue
                for track in cue_tracks:
                    if isinstance(track.album, Album) and track.album.item_id == folder:
                        yield track
            elif item.ext in TRACK_EXTENSIONS:
                if item.absolute_path.rsplit(".", 1)[0] in cue_stems:
                    continue  # absorbed into its CUE sheet's own segmented tracks
                try:
                    tags = await self._parse_tags(item)
                except InvalidDataError as err:
                    self.logger.warning("Skipping unreadable track %s: %s", item.relative_path, err)
                    continue
                track = await self._parse_track(item, tags)
                if isinstance(track.album, Album) and track.album.item_id == folder:
                    yield track

    def _set_available(self, available: bool) -> None:
        """Update the provider availability and notify listeners on change."""
        if self.available == available:
            return
        self.available = available
        if available:
            self._cancel_availability_probe()
        else:
            self._schedule_availability_probe()
        self.mass.signal_event(EventType.PROVIDERS_UPDATED, data=self.mass.providers)

    async def _is_reachable(self) -> bool:
        """Return whether the storage backing this provider can be read."""
        return await self.mass.storage.is_available(self.base_path)

    async def _storage_reachable(self) -> bool:
        """Return whether the root of this source and every location mounted below it can be read."""
        try:
            return await self._is_reachable() and not await self._unreachable_folders()
        except MusicAssistantError:
            # a cloud drive raises on an outage, and the mount table may be unavailable
            return False

    async def _unreachable_folders(self) -> list[str]:
        """Return the folders below the root, relative to it, whose storage can not be read."""
        locations = await self.mass.storage.get_unavailable_locations(self.base_path)
        return [os.path.relpath(path, self.base_path) for path in locations]

    @property
    def _availability_probe_id(self) -> str:
        """Return the timer id of this provider's reachability checks."""
        return f"filesystem_availability_probe_{self.instance_id}"

    def _schedule_availability_probe(self) -> None:
        """Arm the next reachability check."""
        self.mass.call_later(
            AVAILABILITY_PROBE_INTERVAL,
            self._probe_availability,
            task_id=self._availability_probe_id,
        )

    def _cancel_availability_probe(self) -> None:
        """Stop checking for the storage coming back."""
        self.mass.cancel_timer(self._availability_probe_id)

    async def _probe_availability(self) -> None:
        """Mark the provider available again once its storage can be read."""
        try:
            reachable = await self._is_reachable()
        except MusicAssistantError as err:
            # storage that is simply still gone, which is what this loop waits for
            self.logger.debug("%s is still unreachable: %s", self.name, err)
            reachable = False
        except Exception:
            # an unexpected failure must not end the loop, since it is what brings the
            # provider back, but it is a defect rather than an outage so it is logged loudly
            self.logger.exception("Reachability check for %s failed", self.name)
            reachable = False
        if self.unloading:
            # the provider was torn down while this check was running; re-arming here
            # would leave a timer firing against an instance nothing owns anymore
            return
        if reachable:
            self.logger.info("%s is reachable again", self.name)
            self._set_available(True)
            return
        self._schedule_availability_probe()

    async def _process_item_async(
        self,
        item: FileSystemItem,
        prev_checksum: str | None,
        cur_filenames: set[str] | None = None,
        cue_stems: set[str] | None = None,
        prev_filenames: set[str] | None = None,
    ) -> bool:
        """
        Process a single item asynchronously.

        :param item: The filesystem item to process (the podcast folder for a podcasts source).
        :param prev_checksum: Previous checksum from the database, or None for new items.
        :param cur_filenames: Set of current filenames being tracked (for CUE track IDs).
        :param cue_stems: Absolute paths (without extension) of CUE sheets in this scan,
            used to detect companion-CUE audio files without a filesystem stat.
        :param prev_filenames: The ids/paths the previous scan found, used to keep the
            ids of a CUE sheet that fails to parse.
        """
        try:
            self.logger.log(VERBOSE_LOG_LEVEL, "Processing: %s", item.relative_path)

            if item.is_dir and self.media_content_type == "podcasts":
                podcast = await self.get_podcast(item.relative_path)
                for prov_mapping in podcast.provider_mappings:
                    prov_mapping.details = item.checksum
                # merged, not overwritten: the folder changes with every new episode and an
                # overwrite would drop the mappings matched on other providers
                await self.mass.music.podcasts.add_item_to_library(podcast)
                return True

            await self._drop_stale_artwork(item, prev_checksum)

            if item.ext in CUE_EXTENSIONS and self.media_content_type == "music":
                tracks = await self._cue.parse_tracks(item)
                for track in tracks:
                    await self._add_track_to_library(track, changed=prev_checksum is not None)
                    if cur_filenames is not None:
                        cur_filenames.add(track.item_id)
                return True

            if item.ext in TRACK_EXTENSIONS and self.media_content_type == "music":
                if not self._sync_tracks:
                    return False
                # skip audio files that have a companion CUE sheet
                if cue_stems is not None and item.absolute_path.rsplit(".", 1)[0] in cue_stems:
                    return False
                try:
                    tags = await self._album_tracks.read_tags(item)
                    track = await self._parse_track(item, tags)
                finally:
                    self._album_tracks.processed(item.relative_path)
                await self._add_track_to_library(track, changed=prev_checksum is not None)
                if self._sync_lyrics_changes:
                    await self._record_lyrics_file(item.relative_path.rpartition(".")[0])
                return True

            if item.ext in PLAYLIST_EXTENSIONS and self.media_content_type == "music":
                if not self._sync_playlists:
                    return False
                playlist = await self.get_playlist(item.relative_path)
                await self.mass.music.playlists.add_item_to_library(
                    playlist, overwrite_existing=prev_checksum is not None
                )
                return True

        except Exception as err:  # noqa: BLE001 - reported per file
            # we don't want the whole sync to crash on one file so we catch all exceptions here
            self._report_failed_item(item.relative_path, err)
            # the file is still on the storage, so keep it in the scan result:
            # leaving it out makes the deletion step treat it as removed
            self._keep_failed_item(item, cur_filenames, prev_filenames)
        return False

    async def _drop_stale_artwork(self, item: FileSystemItem, prev_checksum: str | None) -> None:
        """
        Drop the cached artwork of a file that changed on disk.

        :param item: The file.
        :param prev_checksum: Previous checksum from the database, or None for a new file.
        """
        if prev_checksum in (None, item.checksum):
            return
        # everything derived from the file (thumbnails, source bytes, palette), so re-read
        # embedded art is served fresh, for both reference forms of the image path
        await self.mass.metadata.invalidate_image_cache(self.instance_id, item.relative_path)
        await self.mass.metadata.invalidate_image_cache(
            self.instance_id, self._versioned_image_path(item.relative_path, prev_checksum)
        )

    def _report_failed_item(self, path: str, err: Exception) -> None:
        """
        Report a file or folder the sync could not process.

        :param path: Relative path of the file or folder.
        :param err: The error raised while processing it.
        """
        # an unreadable/corrupt file is already fully described by the message itself,
        # so only attach a traceback for errors we did not expect
        unexpected = not isinstance(err, InvalidDataError)
        self.logger.error(
            "Error processing %s - %s",
            path,
            str(err),
            exc_info=err if unexpected and self.logger.isEnabledFor(logging.DEBUG) else None,
        )
        report_current_task_failure(f"Failed to process {path}: {err}")

    async def _sync_audiobook_folder(
        self, folder: AudiobookFolder, cur_filenames: set[str]
    ) -> None:
        """
        Read an audiobook folder and store its books in the library.

        A folder that can not be read completely keeps the books it has in the library and is
        read again in the next sync.

        :param folder: The folder to read.
        :param cur_filenames: Receives the files of the folder to keep in the library. A changed
            file that turns out to be a chapter of a book is left out, which removes a book
            stored for it.
        """
        self.logger.log(VERBOSE_LOG_LEVEL, "Processing: %s", folder.path)
        try:
            if (book_files := await self._store_audiobook_folder(folder)) is not None:
                cur_filenames.update(book_files)
                return
        except Exception as err:  # noqa: BLE001 - reported per folder
            # we don't want the whole sync to crash on one folder so we catch all exceptions here
            self._report_failed_item(folder.path or ".", err)
        cur_filenames.update(folder.changed)
        # a file that is gone may be replaced by a new one of the same name that is not read yet
        new_names = {
            PurePosixPath(x).with_suffix("") for x in folder.changed if x not in folder.stored
        }
        cur_filenames.update(
            x for x in folder.missing if PurePosixPath(x).with_suffix("") in new_names
        )
        for path, checksum in folder.stored.items():
            if checksum == folder.signature:
                await self._set_audiobook_checksum(folder.library_ids[path], path, None)

    async def _store_audiobook_folder(self, folder: AudiobookFolder) -> set[str] | None:
        """
        Store the books of an audiobook folder and return the files that hold one.

        :param folder: The folder to read.
        :return: The files to keep in the library, or None if not all of the folder could be read.
        """
        if folder.incomplete:
            self.logger.warning(
                "Leaving the audiobooks in %s as they are: not all of it could be read",
                folder.path or ".",
            )
            return None
        files = self._sort_audiobook_files(folder.files, folder.path)
        # the changed files first, so a file that is still being copied costs no other reads
        tags: dict[str, AudioTags] = {}
        for to_read in (
            [x for x in files if x.relative_path in folder.changed],
            [x for x in files if x.relative_path not in folder.changed],
        ):
            read_tags = await self._read_audiobook_tags(to_read)
            if len(read_tags) < len(to_read):
                return None
            tags.update(read_tags)
        folder_files = [(item, tags[item.relative_path]) for item in files]

        # find all books before storing one, so a book knows which files are its chapters
        books: list[Audiobook] = []
        multi_file_books: set[str] = set()
        for item, item_tags in folder_files:
            if item.relative_path not in folder.changed:
                continue
            await asyncio.sleep(0)
            with contextlib.suppress(IsChapterFile):
                book = await self._parse_audiobook(item, item_tags, folder_files)
                books.append(book)
                if any(mapping.details is None for mapping in book.provider_mappings):
                    multi_file_books.add(book.item_id)
        book_files = {book.item_id for book in books}
        unchanged_files = folder.stored.keys() - folder.changed.keys()
        if multi_file_books or len(book_files) < len(folder.changed):
            # the changed files are more than books of their own, so an unchanged book can be a
            # chapter now, or have got chapters from them
            for item, item_tags in folder_files:
                path = item.relative_path
                if path not in unchanged_files:
                    continue
                await asyncio.sleep(0)
                with contextlib.suppress(IsChapterFile):
                    *_, embedded_chapters = await self._get_chapters_for_audiobook(
                        item, item_tags, folder_files
                    )
                    if not embedded_chapters:
                        books.append(await self._parse_audiobook(item, item_tags, folder_files))
                        multi_file_books.add(path)
                    book_files.add(path)
        else:
            book_files |= unchanged_files

        for item in files:
            await self._drop_stale_artwork(item, folder.changed.get(item.relative_path))
        chapter_files = {item.relative_path for item in files} - book_files
        library_ids = {
            book.item_id: await self._store_audiobook(book, folder, chapter_files) for book in books
        }
        # the signature marks the whole folder as read, so it comes after everything else
        for path in multi_file_books:
            await self._set_audiobook_checksum(library_ids[path], path, folder.signature)
        if chapter_files and not multi_file_books:
            await self.cache.set(
                key=folder.path or ".",
                data=sorted(chapter_files),
                provider=self.instance_id,
                category=CACHE_CATEGORY_LOOSE_CHAPTERS,
                checksum=folder.signature,
            )
        return book_files

    async def _read_audiobook_tags(self, files: list[FileSystemItem]) -> dict[str, AudioTags]:
        """
        Return the tags of audio files by their path, without the files that can not be read.

        :param files: The files to read.
        """

        async def _read(item: FileSystemItem) -> AudioTags | None:
            async with self._audiobook_read_limit:
                try:
                    return await self._parse_tags(item)
                except Exception as err:  # noqa: BLE001 - reported per file
                    self._report_failed_item(item.relative_path, err)
                    return None

        all_tags = await asyncio.gather(*(_read(item) for item in files))
        return {
            item.relative_path: tags for item, tags in zip(files, all_tags, strict=True) if tags
        }

    async def _store_audiobook(
        self, book: Audiobook, folder: AudiobookFolder, chapter_files: set[str]
    ) -> str:
        """
        Store an audiobook in the library, also when its item is stored for one of its chapters.

        :param book: The audiobook to store.
        :param folder: The audiobook folder of the book.
        :param chapter_files: The files of the folder that hold no book.
        :return: The id of the library item that holds the book.
        """
        audiobooks = self.mass.music.audiobooks
        library_id = folder.library_ids.get(book.item_id)
        mixed = folder.stored.get(book.item_id) == folder.signature and any(
            folder.library_ids.get(path) == library_id for path in chapter_files
        )
        if library_id is not None and not mixed:
            library_item = await audiobooks.add_item_to_library(book, overwrite_existing=True)
            return library_item.item_id
        library_item = await audiobooks.add_item_to_library(book)
        local_files = {
            x.item_id
            for x in library_item.provider_mappings
            if x.provider_instance == self.instance_id
        }
        if local_files.isdisjoint([*chapter_files, *folder.missing]):
            return library_item.item_id
        # the item was stored for a chapter or for the file this one replaces, so its length and
        # chapters are those of that file. Everything else, such as its copies, belongs to the book
        library_item.duration = book.duration
        library_item.metadata.chapters = book.metadata.chapters
        library_item.provider_mappings = {
            x
            for x in library_item.provider_mappings
            if x.provider_instance != self.instance_id or x.item_id not in chapter_files
        }
        # read for one user, while an update sets it for all of them
        library_item.fully_played = library_item.resume_position_ms = None
        await audiobooks.update_item_in_library(library_item.item_id, library_item, overwrite=True)
        return library_item.item_id

    async def _set_audiobook_checksum(
        self, library_id: str | int, path: str, checksum: str | None
    ) -> None:
        """
        Set the stored checksum of the library item of an audiobook file.

        :param library_id: Id of the library item.
        :param path: Relative path of the file.
        :param checksum: The checksum, or None to read the audiobook folder in the next sync.
        """
        # the item may be removed from the library while the sync runs
        with contextlib.suppress(MediaNotFoundError):
            await self.mass.music.update_provider_mapping(
                MediaType.AUDIOBOOK, library_id, self.instance_id, path, details=checksum
            )

    async def _get_loose_chapters(self, folder: str, signature: str) -> set[str]:
        """
        Return the files of an audiobook folder without books that are known as chapters.

        :param folder: Relative path of the folder.
        :param signature: The current signature of the folder.
        """
        chapter_files: list[str] | None = await self.cache.get(
            key=folder or ".",
            provider=self.instance_id,
            category=CACHE_CATEGORY_LOOSE_CHAPTERS,
            checksum=signature,
        )
        return set(chapter_files or ())

    def _keep_failed_item(
        self,
        item: FileSystemItem,
        cur_filenames: set[str] | None,
        prev_filenames: set[str] | None,
    ) -> None:
        """
        Keep an item that could not be processed in the scan result.

        :param item: The item that failed to process.
        :param cur_filenames: Receives the ids/paths present in this scan.
        :param prev_filenames: The ids/paths the previous scan found.
        """
        if cur_filenames is None:
            return
        cur_filenames.add(item.relative_path)
        if (
            item.ext not in CUE_EXTENSIONS
            or self.media_content_type != "music"
            or not prev_filenames
        ):
            return
        # a CUE sheet stands in for one id per track it describes and those cannot be
        # rebuilt without parsing it, so carry over the ids of the previous scan
        cur_filenames.update(
            item_id
            for item_id in prev_filenames
            if (parsed := parse_cue_track_id(item_id)) and parsed[0] == item.relative_path
        )

    async def _add_track_to_library(self, track: Track, changed: bool) -> None:
        """Add a track parsed from a file to the library, replacing it for a changed file."""
        if not changed:
            library_track = await self.mass.music.tracks.add_item_to_library(
                track, overwrite_existing=False
            )
            await self._apply_rating(track, library_track, None)
            return
        if isinstance(track.album, Album) and track.album.provider == self.instance_id:
            self._changed_albums[track.album.item_id] = track.album
        async with self._changed_tracks_lock:
            prior = await self.mass.music.tracks.get_library_item_by_prov_id(
                track.item_id, self.instance_id
            )
            if prior is not None:
                # the overwrite replaces all mappings of this source, so carry along the other
                # files of the track (a copy of its album in another folder) while this file
                # still names that track
                others = {
                    x
                    for x in prior.provider_mappings
                    if x.provider_instance == self.instance_id and x.item_id != track.item_id
                }
                if others and compare_track(replace(prior, provider_mappings=others), track):
                    track.provider_mappings.update(others)
            library_track = await self.mass.music.tracks.add_item_to_library(
                track, overwrite_existing=True
            )
            if prior is not None:
                await self._drop_stale_album_links(track, prior)
            await self._apply_rating(track, library_track, prior)

    async def _apply_rating(self, track: Track, library_track: Track, prior: Track | None) -> None:
        """Like or dislike a library track by the rating in its file, when the settings ask so."""
        rating = track.metadata.rating
        if rating is None or not self.config.get_value(CONF_ENTRY_RATINGS_AS_LIKES.key):
            return
        favorite: bool | None = None
        if rating >= cast("float", self.config.get_value(CONF_ENTRY_LIKE_FROM_RATING.key)):
            favorite = True
        elif rating <= cast("float", self.config.get_value(CONF_ENTRY_DISLIKE_UP_TO_RATING.key)):
            favorite = False
        prior_rating = prior.metadata.rating if prior else None
        # with more than one local file on the library track, also one of another source, or with
        # a media server that rates it too, it can not be told which of those gave the rating it had
        if (
            prior is not None
            and prior_rating not in (None, rating)
            and sum(self._gives_ratings(x) for x in prior.provider_mappings) == 1
        ):
            await self.mass.music.favorites.replace_from_provider(
                self.instance_id, MediaType.TRACK, int(library_track.item_id), favorite
            )
        elif favorite is not None:
            # also for a rating that did not change: it may date from before the settings asked
            # to use it, and a user who has a state keeps it
            await self.mass.music.favorites.record_from_provider(
                self.instance_id, MediaType.TRACK, int(library_track.item_id), favorite
            )

    def _gives_ratings(self, mapping: ProviderMapping) -> bool:
        """Return True if the source of a mapping gives its tracks a rating."""
        provider = self.mass.get_provider(mapping.provider_instance, return_unavailable=True)
        return isinstance(provider, MusicProvider) and provider.provides_ratings

    async def _leave_new_rating_to_sync(self, track: Track) -> None:
        """Keep the stored rating on a track read from one file, when ratings are used as likes."""
        if not (self._READS_RATINGS and self.config.get_value(CONF_ENTRY_RATINGS_AS_LIKES.key)):
            return
        stored = await self.mass.music.tracks.get_library_item_by_prov_id(
            track.item_id, self.instance_id
        )
        if stored is None or stored.metadata.rating == track.metadata.rating:
            return
        synced_checksum = next(
            (
                x.details
                for x in stored.provider_mappings
                if x.provider_instance == self.instance_id and x.item_id == track.item_id
            ),
            None,
        )
        if any(x.details == synced_checksum for x in track.provider_mappings):
            # a sync read the file as it is now, so the stored rating is that of another file
            return
        # a sync tells a changed rating from the one stored on the track, so a refresh that
        # stores this track must not get ahead of it. The stored checksum makes the next sync
        # read the file as changed
        track.metadata.rating = stored.metadata.rating
        for mapping in track.provider_mappings:
            mapping.details = synced_checksum

    async def _drop_stale_album_links(self, track: Track, prior: Track) -> None:
        """
        Drop what a changed file no longer gives from the album links of its library track.

        The track is unlinked from albums of this source the file no longer names, and loses the
        track number on its album when the file gives none. Albums left without tracks are
        removed by the orphan cleanup at the end of the sync.

        :param track: The track as just parsed from the changed file.
        :param prior: The library track as it was before the changed file was written to it.
        """
        # with more than one file of this source on the library track, it can not be told
        # which of those files placed the track on which album, or gave its number
        if sum(x.provider_instance == self.instance_id for x in prior.provider_mappings) > 1:
            return
        keep_album_id: str | None = None
        if track.album and (
            db_album := await self.mass.music.albums.get_library_item_by_prov_id(
                track.album.item_id, self.instance_id
            )
        ):
            keep_album_id = str(db_album.item_id)
        assert self.mass.music.database
        for db_row in await self.mass.music.database.get_rows(
            DB_TABLE_ALBUM_TRACKS, {"track_id": int(prior.item_id)}, limit=0
        ):
            kept = str(db_row["album_id"]) == keep_album_id
            if kept and (track.track_number or not db_row["track_number"]):
                continue
            try:
                linked_album = await self.mass.music.albums.get_library_item(db_row["album_id"])
            except MediaNotFoundError:
                continue
            # an album of another source, or one shared with another source, is left alone:
            # that source may still place the track on it or number it, and the orphan cleanup
            # would otherwise remove the shared album as a whole
            if not linked_album.provider_mappings or any(
                x.provider_instance != self.instance_id for x in linked_album.provider_mappings
            ):
                continue
            if kept:
                # a library track keeps the number it had when an update brings none
                await self.mass.music.tracks.clear_album_track_number(
                    prior.item_id, linked_album.item_id
                )
                continue
            self.logger.debug(
                "%s no longer names album %s, unlinking it", track.item_id, linked_album.name
            )
            await self.mass.music.tracks.remove_album_link(prior.item_id, linked_album.item_id)

    async def _mark_found_mappings_available(
        self, unavailable_mappings: Mapping[str, Mapping[str, Any]], found: set[str]
    ) -> None:
        """
        Mark the unavailable library items whose unchanged file is found available again.

        :param unavailable_mappings: The unavailable provider mappings by provider item id.
        :param found: The ids/paths whose file is found.
        """
        for item_id in unavailable_mappings.keys() & found:
            mapping = unavailable_mappings[item_id]
            # the item may be removed from the library while the sync runs
            with contextlib.suppress(MediaNotFoundError):
                await self.mass.music.update_provider_mapping(
                    MediaType(mapping["media_type"]),
                    mapping["item_id"],
                    self.instance_id,
                    item_id,
                    available=True,
                )

    async def _process_orphaned_albums_and_artists(self) -> None:
        """Process deletion of orphaned albums and artists."""
        assert self.mass.music.database
        # Remove albums without any tracks
        query = (
            f"SELECT item_id FROM {DB_TABLE_ALBUMS} "
            f"WHERE item_id not in ( SELECT album_id from {DB_TABLE_ALBUM_TRACKS}) "
            f"AND item_id in ( SELECT item_id from {DB_TABLE_PROVIDER_MAPPINGS} "
            f"WHERE provider_instance = '{self.instance_id}' and media_type = 'album' )"
        )
        for db_row in await self.mass.music.database.get_rows_from_query(
            query,
            limit=100000,
        ):
            await self.mass.music.albums.remove_item_from_library(db_row["item_id"])

        # Remove artists without any tracks, albums or audiobooks.
        query = (
            f"SELECT item_id FROM {DB_TABLE_ARTISTS} "
            f"WHERE item_id not in "
            f"( select artist_id from {DB_TABLE_TRACK_ARTISTS} "
            f"UNION SELECT artist_id from {DB_TABLE_ALBUM_ARTISTS} "
            f"UNION SELECT artist_id from {DB_TABLE_AUDIOBOOK_ARTISTS} ) "
            f"AND item_id in ( SELECT item_id from {DB_TABLE_PROVIDER_MAPPINGS} "
            f"WHERE provider_instance = '{self.instance_id}' and media_type = 'artist' )"
        )
        for db_row in await self.mass.music.database.get_rows_from_query(
            query,
            limit=100000,
        ):
            await self.mass.music.artists.remove_item_from_library(db_row["item_id"])

    async def _various_artists_album_files(self) -> frozenset[str]:
        """Return the files of this source whose library album has Various Artists as album artist."""
        assert self.mass.music.database
        query = (
            f"SELECT DISTINCT pm.provider_item_id FROM {DB_TABLE_PROVIDER_MAPPINGS} pm "
            f"JOIN {DB_TABLE_ALBUM_TRACKS} album_tracks ON album_tracks.track_id = pm.item_id "
            f"JOIN {DB_TABLE_ALBUM_ARTISTS} album_artists "
            "ON album_artists.album_id = album_tracks.album_id "
            f"JOIN {DB_TABLE_ARTISTS} artists ON artists.item_id = album_artists.artist_id "
            "WHERE pm.media_type = 'track' AND pm.provider_instance = :instance_id "
            "AND artists.name = :various_artists AND album_tracks.album_id IN ("
            f"SELECT item_id FROM {DB_TABLE_PROVIDER_MAPPINGS} "
            "WHERE media_type = 'album' AND provider_instance = :instance_id)"
        )
        paths: set[str] = set()
        for db_row in await self.mass.music.database.get_rows_from_query(
            query,
            {"instance_id": self.instance_id, "various_artists": VARIOUS_ARTISTS_NAME},
            limit=0,
        ):
            await asyncio.sleep(0)
            # a CUE sheet's tracks are read again through the CUE sheet itself
            item_id = db_row["provider_item_id"]
            paths.add(parsed[0] if (parsed := parse_cue_track_id(item_id)) else item_id)
        return frozenset(paths)

    async def _files_named_by_earlier_rule(self) -> frozenset[str]:
        """Return the files of this source an earlier version named or numbered by their name."""
        assert self.mass.music.database
        query = (
            f"SELECT pm.provider_item_id, tracks.name, artists.name AS artist_name, "
            f"album_tracks.track_number FROM {DB_TABLE_PROVIDER_MAPPINGS} pm "
            f"JOIN {DB_TABLE_TRACKS} tracks ON tracks.item_id = pm.item_id "
            f"LEFT JOIN {DB_TABLE_TRACK_ARTISTS} track_artists "
            "ON track_artists.track_id = pm.item_id "
            f"LEFT JOIN {DB_TABLE_ARTISTS} artists ON artists.item_id = track_artists.artist_id "
            f"LEFT JOIN {DB_TABLE_ALBUM_TRACKS} album_tracks ON album_tracks.track_id = pm.item_id "
            "WHERE pm.media_type = 'track' AND pm.provider_instance = :instance_id"
        )
        tracks: dict[str, tuple[str, set[str]]] = {}
        track_numbers: dict[str, set[int]] = {}
        for db_row in await self.mass.music.database.get_rows_from_query(
            query, {"instance_id": self.instance_id}, limit=0
        ):
            await asyncio.sleep(0)
            # the tracks of a CUE sheet are named by the sheet
            if parse_cue_track_id(item_id := db_row["provider_item_id"]):
                continue
            artists = tracks.setdefault(item_id, (db_row["name"], set()))[1]
            if db_row["artist_name"]:
                artists.add(db_row["artist_name"])
            numbers = track_numbers.setdefault(item_id, set())
            if db_row["track_number"]:
                numbers.add(db_row["track_number"])
        paths = await asyncio.to_thread(numbered_by_earlier_rule, track_numbers)
        for path, (name, artists) in tracks.items():
            await asyncio.sleep(0)
            if named_by_earlier_rule(path, name, artists):
                paths.add(path)
        return frozenset(paths)

    async def _files_without_album_or_artist(self) -> frozenset[str]:
        """Return the files of this source without album next to a file with one, or no artist."""
        assert self.mass.music.database
        query = (
            f"SELECT pm.provider_item_id, album_tracks.album_id, artists.name AS artist_name "
            f"FROM {DB_TABLE_PROVIDER_MAPPINGS} pm "
            f"LEFT JOIN {DB_TABLE_ALBUM_TRACKS} album_tracks ON album_tracks.track_id = pm.item_id "
            f"AND EXISTS (SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} album_pm "
            "WHERE album_pm.item_id = album_tracks.album_id "
            "AND album_pm.media_type = 'album' AND album_pm.provider_instance = :instance_id) "
            f"LEFT JOIN {DB_TABLE_TRACK_ARTISTS} track_artists "
            "ON track_artists.track_id = pm.item_id "
            f"LEFT JOIN {DB_TABLE_ARTISTS} artists ON artists.item_id = track_artists.artist_id "
            "WHERE pm.media_type = 'track' AND pm.provider_instance = :instance_id"
        )
        on_album: dict[str, bool] = {}
        artists: dict[str, set[str]] = {}
        for db_row in await self.mass.music.database.get_rows_from_query(
            query, {"instance_id": self.instance_id}, limit=0
        ):
            await asyncio.sleep(0)
            # the album and artists of a CUE sheet's tracks come from the sheet
            if parse_cue_track_id(item_id := db_row["provider_item_id"]):
                continue
            on_album[item_id] = on_album.get(item_id, False) or db_row["album_id"] is not None
            if db_row["artist_name"]:
                artists.setdefault(item_id, set()).add(db_row["artist_name"])
        folders_with_album = {os.path.dirname(path) for path, on in on_album.items() if on}
        paths: set[str] = set()
        for path, on in on_album.items():
            await asyncio.sleep(0)
            if (not on and os.path.dirname(path) in folders_with_album) or artists.get(path) == {
                UNKNOWN_ARTIST
            }:
                paths.add(path)
        return frozenset(paths)

    async def _folders_without_album(self) -> set[str]:
        """Return the folders, other than the root, of this source's library tracks without album."""
        assert self.mass.music.database
        query = (
            f"SELECT pm.provider_item_id FROM {DB_TABLE_PROVIDER_MAPPINGS} pm "
            "WHERE pm.media_type = 'track' AND pm.provider_instance = :instance_id "
            f"AND NOT EXISTS (SELECT 1 FROM {DB_TABLE_ALBUM_TRACKS} album_tracks "
            "WHERE album_tracks.track_id = pm.item_id "
            f"AND EXISTS (SELECT 1 FROM {DB_TABLE_PROVIDER_MAPPINGS} album_pm "
            "WHERE album_pm.item_id = album_tracks.album_id "
            "AND album_pm.media_type = 'album' AND album_pm.provider_instance = :instance_id))"
        )
        folders: set[str] = set()
        for db_row in await self.mass.music.database.get_rows_from_query(
            query, {"instance_id": self.instance_id}, limit=0
        ):
            await asyncio.sleep(0)
            # the album of a CUE sheet's tracks comes from the sheet
            if not parse_cue_track_id(item_id := db_row["provider_item_id"]) and (
                folder := os.path.dirname(item_id)
            ):
                folders.add(folder)
        return folders

    async def _prune_all_missing_local_refs(self) -> bool:
        """Drop the links and images of this source's albums and artists to missing files, once."""
        # run only once per source: every link and image costs a stat on possibly remote storage,
        # and the core drops the links of a renamed folder when its files are removed
        assert self.mass.music.database
        query = (
            f"SELECT DISTINCT item_id FROM {DB_TABLE_PROVIDER_MAPPINGS} "
            f"WHERE provider_instance = '{self.instance_id}' AND media_type = "
        )
        album_ids = [
            db_row["item_id"]
            for db_row in await self.mass.music.database.get_rows_from_query(
                f"{query}'album'", limit=0
            )
        ]
        artist_ids = [
            db_row["item_id"]
            for db_row in await self.mass.music.database.get_rows_from_query(
                f"{query}'artist'", limit=0
            )
        ]
        self.logger.info(
            "Checking %d albums and %d artists of %s for missing files",
            len(album_ids),
            len(artist_ids),
            self.name,
        )
        return await self._prune_missing_local_refs(
            self.mass.music.albums, album_ids
        ) and await self._prune_missing_local_refs(self.mass.music.artists, artist_ids)

    async def _without_unreachable_files(self, deleted_files: set[str]) -> set[str]:
        """
        Return the ids/paths to delete, leaving out those in a folder whose storage is gone.

        Nothing is deleted when it can not be told which folders are gone.

        :param deleted_files: The ids/paths the previous scan found and this one did not.
        """
        if not deleted_files:
            return deleted_files
        try:
            unreachable = await self._unreachable_folders()
        except ActionUnavailable as err:
            self.logger.warning("Skipping deletions for %s: %s", self.name, err)
            report_current_task_failure(f"Deletions skipped: {err}")
            return set()
        if not unreachable:
            return deleted_files
        # a folder whose storage is gone reads as empty, its files are still there
        self.logger.warning(
            "Skipping deletions for %s below unavailable folder(s): %s",
            self.name,
            ", ".join(unreachable),
        )
        # a podcast is tracked by its folder, which can be the unavailable folder itself
        prefixes = tuple(f"{folder}/" for folder in unreachable)
        return {
            path
            for path in deleted_files
            if path not in unreachable and not path.startswith(prefixes)
        }

    async def _process_deletions(self, deleted_files: set[str]) -> None:
        """Process all deletions."""
        # process deleted tracks/playlists
        album_ids = set()
        artist_ids = set()
        for file_path in deleted_files:
            if self.media_content_type == "podcasts":
                # a podcast is tracked by its folder
                controller = self.mass.music.get_controller(MediaType.PODCAST)
            elif parse_cue_track_id(file_path) is not None and self.media_content_type == "music":
                controller = self.mass.music.get_controller(MediaType.TRACK)
            elif not file_path:
                # an empty id matches no single library item
                continue
            elif "." not in file_path:
                # a folder path that an older scan stored as the id of the files below it
                controller = self.mass.music.get_controller(
                    MediaType.AUDIOBOOK
                    if self.media_content_type == "audiobooks"
                    else MediaType.TRACK
                )
            else:
                ext = file_path.rsplit(".", 1)[1].lower()
                if ext in AUDIOBOOK_EXTENSIONS and self.media_content_type == "audiobooks":
                    controller = self.mass.music.get_controller(MediaType.AUDIOBOOK)
                elif ext in PLAYLIST_EXTENSIONS and self.media_content_type == "music":
                    controller = self.mass.music.get_controller(MediaType.PLAYLIST)
                elif ext in TRACK_EXTENSIONS and self.media_content_type == "music":
                    controller = self.mass.music.get_controller(MediaType.TRACK)
                    await self._identifications.forget(file_path)
                else:
                    # unsupported file extension?
                    continue

            if library_item := await controller.get_library_item_by_prov_id(
                file_path, self.instance_id
            ):
                is_last_mapping = all(
                    x.provider_instance == self.instance_id and x.item_id == file_path
                    for x in library_item.provider_mappings
                )
                # a track that is kept via another provider still references its
                # album and artists, so those need no orphan check
                if is_track(library_item) and is_last_mapping:
                    if library_item.album:
                        album_ids.add(library_item.album.item_id)
                        # need to fetch the library album to resolve the itemmapping
                        db_album = await self.mass.music.albums.get_library_item(
                            library_item.album.item_id
                        )
                        for artist in db_album.artists:
                            artist_ids.add(artist.item_id)
                    for artist in library_item.artists:
                        artist_ids.add(artist.item_id)
                # the library item may also be mapped to other providers,
                # so only drop this file's mapping
                await controller.remove_provider_mapping(
                    library_item.item_id, self.instance_id, file_path
                )
        # check if any albums need to be cleaned up
        for album_id in album_ids:
            # the album's live tracks, not its cached listing
            async with self.mass.cache.handle_refresh(True):
                album_tracks = await self.mass.music.albums.tracks(album_id, "library", limit=1)
            if not album_tracks:
                await self.mass.music.albums.remove_item_from_library(album_id)
        # check if any artists need to be cleaned up
        for artist_id in artist_ids:
            artist_albums = await self.mass.music.artists.albums(artist_id, "library", limit=1)
            artist_tracks = await self.mass.music.artists.tracks(artist_id, "library", limit=1)
            if not (artist_albums or artist_tracks):
                await self.mass.music.artists.remove_item_from_library(artist_id)

    async def _prune_missing_local_refs(
        self, controller: AlbumsController | ArtistsController, item_ids: Iterable[str | int]
    ) -> bool:
        """
        Drop the links of library items to folders of this source that no longer exist.

        Also drops the item's images of this source whose files are gone. An item keeps its last
        link. The core rebuilds an item that is left with a single link.

        :param controller: The controller of the items.
        :param item_ids: The library ids of the items to check.
        :return: False when nothing was dropped because the storage can not be read right now.
        """
        refs: tuple[list[tuple[str | int, str]], dict[str | int, set[str]]] | None
        try:
            refs = await self._missing_local_refs(controller, item_ids)
        except ProviderUnavailableError:
            # a remote storage that times out while being probed
            refs = None
        # storage that dropped during the checks reads as missing files, they are still there
        if refs is None or (any(refs) and not await self._storage_reachable()):
            self.logger.warning(
                "Keeping the references of %s to files that can not be read right now", self.name
            )
            return False
        stale_links, stale_images = refs
        for item_id, prov_item_id in stale_links:
            await controller.remove_provider_mapping(item_id, self.instance_id, prov_item_id)
        for item_id, paths in stale_images.items():
            await controller.remove_provider_images(item_id, self.instance_id, paths)
        return True

    async def _missing_local_refs(
        self, controller: AlbumsController | ArtistsController, item_ids: Iterable[str | int]
    ) -> tuple[list[tuple[str | int, str]], dict[str | int, set[str]]]:
        """Return the (item, mapping) pairs to missing folders and per item the missing images."""
        stale: list[tuple[str | int, str]] = []
        stale_images: dict[str | int, set[str]] = {}
        for item_id in item_ids:
            library_item = await controller.get_library_item(item_id)
            missing = [
                mapping.item_id
                for mapping in library_item.provider_mappings
                if mapping.provider_instance == self.instance_id
                and mapping.url
                and not await self._has_path(mapping.url)
            ]
            # the item still has library tracks, so never drop its last link
            stale.extend(
                (item_id, prov_item_id)
                for prov_item_id in missing[: len(library_item.provider_mappings) - 1]
            )
            if missing_images := {
                image.path
                for image in library_item.metadata.images or []
                if image.provider == self.instance_id
                and not await self._has_path(image.path.split("?cs=", 1)[0])
            }:
                stale_images[item_id] = missing_images
        return stale, stale_images

    async def _get_playlist_local_image(self, file_item: FileSystemItem) -> MediaItemImage | None:
        """Return a local image alongside the playlist file (matching basename) if any."""
        cache_key = f"playlist_image.{file_item.relative_path}"
        cached = await self.cache.get(
            key=cache_key,
            provider=self.instance_id,
            category=CACHE_CATEGORY_FOLDER_IMAGES,
            base_class=MediaItemImage,
        )
        if cached is not None:
            return cached[0] if cached else None
        try:
            folder_files = await self._scandir(file_item.relative_parent_path)
        except OSError, MusicAssistantError:
            return None
        target = file_item.name.lower()
        result: MediaItemImage | None = None
        for item in folder_files:
            if item.is_dir or not item.ext:
                continue
            if item.ext.lower() not in IMAGE_EXTENSIONS:
                continue
            if item.name.lower() != target:
                continue
            result = MediaItemImage(
                type=ImageType.THUMB,
                path=item.relative_path,
                provider=self.instance_id,
                remotely_accessible=False,
            )
            break
        await self.cache.set(
            key=cache_key,
            data=[result.to_dict()] if result is not None else [],
            provider=self.instance_id,
            category=CACHE_CATEGORY_FOLDER_IMAGES,
            expiration=120,
        )
        return result

    async def _parse_playlist_line(self, line: str, playlist_path: str) -> Track | None:
        """Try to parse a track from a playlist line."""
        try:
            line = line.replace("file://", "").strip()
            # try to resolve the filename (both normal and url decoded):
            # - relative to the playlist folder (normpath resolves parent .. references)
            # - as-is: an absolute path, or relative to our base path
            # candidates stay relative so subclasses with virtual paths (cloud,
            # webdav) resolve them too, instead of leaking the server CWD
            for _line in (line, urllib.parse.unquote(line)):
                if playlist_path:
                    normalized = posixpath.normpath(f"{playlist_path}/{_line}")
                    with contextlib.suppress(FileNotFoundError, MediaNotFoundError):
                        file_item = await self.resolve(normalized)
                        return await self._get_playlist_line_track(file_item)
                with contextlib.suppress(FileNotFoundError, MediaNotFoundError):
                    file_item = await self.resolve(_line)
                    return await self._get_playlist_line_track(file_item)
            # all attempts failed
            raise MediaNotFoundError("Invalid path/uri")

        except MusicAssistantError as err:
            self.logger.warning("Could not parse %s to track: %s", line, str(err))

        return None

    async def _get_playlist_line_track(self, file_item: FileSystemItem) -> Track:
        """
        Return the track for a resolved playlist entry.

        :param file_item: The resolved file the playlist entry points at.
        """
        # filesystem tracks are synced into the library, so prefer the database over
        # (expensive) tag parsing - this keeps loading large playlists fast
        library_track = await self.mass.music.tracks.get_library_item_by_prov_id(
            file_item.relative_path, self.instance_id
        )
        # only trust the library item if its mapping for this file is available: the file
        # just resolved, so an unavailable mapping is stale (e.g. the file was missing
        # during the last scan) and would wrongly exclude the track from playback
        if library_track is not None and any(
            mapping.provider_instance == self.instance_id
            and mapping.item_id == file_item.relative_path
            and mapping.available
            for mapping in library_track.provider_mappings
        ):
            # callers expect the provider item identity here (not the library one),
            # e.g. for duplicate detection when editing the playlist
            library_track.item_id = file_item.relative_path
            library_track.provider = self.instance_id
            library_track.uri = create_uri(
                MediaType.TRACK, self.instance_id, file_item.relative_path
            )
            return library_track
        # not (yet) in the library: parse the file tags
        tags = await self._parse_tags(file_item)
        return await self._parse_track(file_item, tags)

    @staticmethod
    def _versioned_image_path(relative_path: str, checksum: str | None) -> str:
        """Append the file checksum so the image cache busts when the file is replaced."""
        if checksum:
            return f"{relative_path}?cs={checksum}"
        return relative_path

    @staticmethod
    def _codec_type_from_tags(tags: AudioTags) -> ContentType:
        """Return the audio codec detected by ffprobe, if any."""
        if tags.raw and (streams := tags.raw.get("streams")):
            if codec_name := streams[0].get("codec_name"):
                return ContentType.try_parse(codec_name)
        return ContentType.UNKNOWN

    async def _parse_track(
        self, file_item: FileSystemItem, tags: AudioTags, full_album_metadata: bool = False
    ) -> Track:
        """Parse full track details from file tags."""
        with self._ondemand_listing_scope():
            return await self._parse_track_impl(file_item, tags, full_album_metadata)

    async def _parse_track_impl(
        self, file_item: FileSystemItem, tags: AudioTags, full_album_metadata: bool = False
    ) -> Track:
        """Parse full track details from file tags (implementation, see :meth:`_parse_track`)."""
        # ruff: noqa: PLR0915
        fields = await self._album_tracks.track_fields(file_item, tags)
        identification = await self._identification_of(file_item, tags)
        title_from_name = None if TrackFields.from_tags(tags).title else fields.title or tags.title
        album_file = None if tags.album else await self._album_tracks.album_file(file_item)
        has_album_artist_tag = bool(tags.album_artists)
        # parsed as if the file carried the release of its album in its tags
        tags, fields = await self._album_tracks.fill_from_release(
            file_item, tags, fields, album_file[1].album if album_file else None
        )
        name, version = parse_title_and_version(fields.title or tags.title, tags.version)
        if (
            identification
            and identification.title
            and title_from_name is not None
            and (fields.title or tags.title) == title_from_name
        ):
            # the identified title replaces one taken from the file name, not the version it names
            name, version = parse_title_and_version(identification.title, version or None)
        track = Track(
            item_id=file_item.relative_path,
            provider=self.instance_id,
            name=name,
            sort_name=tags.title_sort,
            version=version,
            provider_mappings={
                ProviderMapping(
                    item_id=file_item.relative_path,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    audio_format=AudioFormat(
                        content_type=ContentType.try_parse(file_item.ext or tags.format),
                        codec_type=self._codec_type_from_tags(tags),
                        sample_rate=tags.sample_rate,
                        bit_depth=tags.bits_per_sample,
                        channels=tags.channels,
                        bit_rate=tags.bit_rate,
                        spatial_format=tags.spatial_format,
                    ),
                    details=file_item.checksum,
                    in_library=True,
                )
            },
            disc_number=fields.disc or 0,
            disc_subtitle=tags.disc_subtitle,
            track_number=fields.track or 0,
            date_added=(
                datetime.fromtimestamp(file_item.created_at, tz=UTC)
                if file_item.created_at
                else None
            ),
        )

        for isrc in get_valid_isrcs(tags.isrc, file_item.relative_path, self.logger):
            track.external_ids.add((ExternalID.ISRC, isrc))

        if acoustid := tags.acoustid:
            track.external_ids.add((ExternalID.ACOUSTID, acoustid))

        # album, of the file itself or else that of another file of its folder
        album: Album | None = None
        if tags.album:
            album = await self._parse_album(
                track_path=file_item.relative_path,
                track_tags=tags,
                track_created_at=file_item.created_at,
                track_fields=fields,
                album_artists_from_release=not has_album_artist_tag,
            )
        elif album_file:
            album = await self._album_from_folder(*album_file)
        track.album = album

        # track artist(s)
        track_artists = fields.artists
        if not track_artists and album and (folder_artist := artist_from_folder(album.artists)):
            track_artists = (folder_artist,)
        if not track_artists and identification and identification.artists:
            artist_mbids = tuple(artist.mbid for artist in identification.artists if artist.mbid)
            resolved_track_artists = await self._resolve_artists_with_mbids(
                tuple(artist.name for artist in identification.artists),
                artist_mbids if len(artist_mbids) == len(identification.artists) else (),
                (),
                log_label="identified artists",
            )
        else:
            resolved_track_artists = await self._resolve_artists_with_mbids(
                track_artists or (UNKNOWN_ARTIST,),
                tags.musicbrainz_artistids,
                tags.artist_sort_names,
                log_label="ARTISTS tag",
            )
        for name, mbid, sort_name in resolved_track_artists:
            # prefer the existing album artist object when it's the same artist
            if album_artist_match := self._match_album_artist(album, name, mbid):
                track.artists.append(album_artist_match)
                continue
            artist = await self._parse_artist(
                name, sort_name=sort_name, mbid=mbid, representative_track=file_item.relative_path
            )
            track.artists.append(artist)

        # handle embedded cover image
        if tags.has_cover_image:
            # we do not actually embed the image in the metadata because that would consume too
            # much space and bandwidth. Instead we set the filename as value so the image can
            # be retrieved later in realtime.
            track.metadata.images = UniqueList(
                [
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=file_item.relative_path,
                        provider=self.instance_id,
                        remotely_accessible=False,
                    )
                ]
            )

        # copy (embedded) album image from track (if the album itself doesn't have an image)
        if album and not album.image and track.image:
            album.metadata.images = UniqueList([track.image])

        # parse other info
        track.duration = tags.duration or 0
        track.metadata.genres = set(tags.genres)
        track.metadata.rating = tags.rating
        track.metadata.copyright = tags.get("copyright")
        track.metadata.release_date = tags.release_date
        track.metadata.lyrics = tags.lyrics
        track.metadata.grouping = tags.get("grouping")
        track.metadata.description = tags.get("comment")
        explicit_tag = tags.get("itunesadvisory")
        if explicit_tag is not None:
            track.metadata.explicit = explicit_tag == "1"
        if recording_mbid := clean_mbid(tags.musicbrainz_recordingid, tags.filename):
            track.mbid = recording_mbid
        if release_track_mbid := clean_mbid(tags.musicbrainz_releasetrackid, tags.filename):
            track.external_ids.add((ExternalID.MB_TRACK, release_track_mbid))
        if identification:
            if not track.mbid:
                track.mbid = identification.mbid
            if identification.acoustid and not track.get_external_id(ExternalID.ACOUSTID):
                track.external_ids.add((ExternalID.ACOUSTID, identification.acoustid))
            # its ISRCs are those of the identified recording, not of another one the tags name
            if track.mbid == identification.mbid:
                for isrc in identification.isrcs:
                    track.external_ids.add((ExternalID.ISRC, isrc))

        # handle (optional) loudness measurement tag(s)
        if tags.track_loudness is not None:
            self.mass.create_task(
                self.mass.streams.audio_analysis.set_track_loudness(
                    track.item_id,
                    self.instance_id,
                    tags.track_loudness,
                    tags.track_album_loudness,
                )
            )

        # possible lrclib metadata
        # synced lyrics are saved as "filename.lrc" by lrcget alongside
        # the actual file location - just change the file extension
        if lrc_lyrics := await self._read_lyrics_file(file_item):
            track.metadata.lrc_lyrics = lrc_lyrics
            if word_lyrics := lyrics.parse_enhanced_lrc(lrc_lyrics):
                track.metadata.word_lyrics = [word_lyrics]
        elif syn_lyrics := tags.synchronized_lyrics:
            track.metadata.lrc_lyrics = lyrics.convert_to_lrc_lyrics(syn_lyrics)

        return track

    async def _identification_of(
        self, file_item: FileSystemItem, tags: AudioTags
    ) -> TrackIdentification | None:
        """
        Return the recording a music file was identified as, None when its title tag says otherwise.

        :param file_item: The audio file.
        :param tags: The tags of the file.
        """
        tagged = TrackFields.from_tags(tags)
        # an identification only fills a title, artists or recording id the tags lack
        if (
            self.media_content_type != "music"
            or (tagged.title and tagged.artists and tags.musicbrainz_recordingid)
            or not (
                identification := await self._identifications.get(
                    file_item.relative_path, tags.duration or 0
                )
            )
        ):
            return None
        if (
            tagged.title
            and identification.title
            and not compare_track_title(tagged.title, identification.title)
        ):
            return None
        return identification

    async def _resolve_artists_with_mbids(
        self,
        parsed_names: tuple[str, ...],
        mbids: tuple[str, ...],
        sort_names: tuple[str, ...],
        log_label: str,
    ) -> list[tuple[str, str | None, str | None]]:
        """
        Return ``(name, mbid, sort_name)`` triples for a track's or album's artists.

        When the parsed name count and the MBID count disagree, canonical names
        are looked up from MusicBrainz; otherwise the tag-parsed names are used.

        :param parsed_names: Tag-parsed artist names.
        :param mbids: MusicBrainz artist IDs from the tag.
        :param sort_names: Sort names from the corresponding *sort tag.
        :param log_label: Tag name used in warning messages (e.g. "ARTISTS tag").
        """

        def _sort_name(index: int) -> str | None:
            return sort_names[index] if index < len(sort_names) else None

        def _from_tags() -> list[tuple[str, str | None, str | None]]:
            return [
                (
                    name,
                    mbids[i] if i < len(mbids) else None,
                    _sort_name(i),
                )
                for i, name in enumerate(parsed_names)
            ]

        if not mbids or len(parsed_names) == len(mbids):
            return _from_tags()

        mb_provider = self.mass.metadata.musicbrainz
        if mb_provider is None:
            self.logger.warning(
                "%s count (%d) doesn't match MBID count (%d) and MusicBrainz "
                "provider is not loaded; using tag-parsed names: %s",
                log_label,
                len(parsed_names),
                len(mbids),
                parsed_names,
            )
            return _from_tags()

        mb_results = await mb_provider.resolve_artists_from_mbids(mbids)
        # counts disagree, so positional fallback to a tag name is unreliable;
        # drop any MBID whose lookup failed (already logged per-MBID)
        resolved: list[tuple[str, str | None, str | None]] = [
            mb_result for mb_result in mb_results if mb_result is not None
        ]
        if not resolved:
            self.logger.warning(
                "%s count (%d) didn't match MBID count (%d) and every MusicBrainz "
                "lookup failed; falling back to tag-parsed names: %s",
                log_label,
                len(parsed_names),
                len(mbids),
                parsed_names,
            )
            return _from_tags()
        self.logger.info(
            "%s count (%d) didn't match MBID count (%d); resolved canonical names "
            "via MusicBrainz: %s",
            log_label,
            len(parsed_names),
            len(mbids),
            [r[0] for r in resolved],
        )
        return resolved

    def _match_album_artist(
        self, album: Album | None, name: str, mbid: str | None
    ) -> Artist | ItemMapping | None:
        """
        Return an existing album artist representing the same artist, if any.

        Matches on MusicBrainz ID when available (names may differ when only one
        side was resolved against MusicBrainz), otherwise on exact name.

        :param album: The track's album, if known.
        :param name: Resolved track-artist name.
        :param mbid: Resolved track-artist MusicBrainz ID, if any.
        """
        if not album:
            return None
        return next(
            (x for x in album.artists if (mbid and x.mbid == mbid) or x.name == name),
            None,
        )

    def _parse_audiobook_artist(self, name: str, artist_type: ArtistType) -> Artist:
        """
        Build the Artist for an audiobook author or narrator.

        :param name: The name as tagged on the audiobook file.
        :param artist_type: Author or narrator.
        """
        prefix = AUTHOR_ID_PREFIX if artist_type == ArtistType.AUTHOR else NARRATOR_ID_PREFIX
        prov_artist_id = f"{prefix}{name}"
        return Artist(
            item_id=prov_artist_id,
            provider=self.instance_id,
            name=name,
            artist_type=artist_type,
            provider_mappings={
                ProviderMapping(
                    item_id=prov_artist_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    in_library=True,
                )
            },
        )

    async def _parse_artist(
        self,
        name: str,
        album_dir: str | None = None,
        sort_name: str | None = None,
        mbid: str | None = None,
        artist_path: str | None = None,
        representative_track: str | None = None,
    ) -> Artist:
        """Parse full (album) Artist."""
        nfo_item: FileSystemItem | None = None
        nfo_root: dict[str, Any] | None = None
        # folders whose own artist.nfo was already read and rejected by the validated NFO
        # tier below; a later relaxed/fuzzy match landing on one of these must not blindly
        # trust that same rejected file during enrichment further down
        rejected_nfo_folders: set[str] = set()
        cleaned_mbid = clean_mbid(mbid, f"tags of artist {name}")
        if not artist_path:
            # exact tier: an already-known mapped identity or an exact (normalized) plain-name
            # match at a root/ancestor folder always wins - a validated artist.nfo (below)
            # still outranks a *relaxed* (fuzzy or sort-name-alias) match, but never this
            artist_path = await self._find_artist_path(name, album_dir, exact_only=True)
            if not artist_path and album_dir:
                # exact matching found nothing at all: fall back to a bounded validated
                # artist.nfo before trying any relaxed heuristic
                for candidate_name in (n for n in (name, sort_name) if n):
                    resolved = await self._resolve_artist_dir_via_nfo(
                        album_dir, candidate_name, cleaned_mbid, rejected_nfo_folders
                    )
                    if resolved:
                        artist_path, nfo_item, nfo_root = resolved
                        break
            if not artist_path:
                # relaxed tier: plain name is tried at every location before the sort-name
                # alias is tried anywhere - a sort-name match must never outrank a (relaxed)
                # plain-name match found elsewhere
                for candidate_name in (n for n in (name, sort_name) if n):
                    artist_path = await self._find_artist_path(candidate_name, album_dir)
                    if artist_path:
                        break

        # prefer (short lived) cache for a bit more speed
        if artist_path and (
            cache := await self.cache.get(
                key=artist_path,
                provider=self.instance_id,
                category=CACHE_CATEGORY_ARTIST_INFO,
                base_class=Artist,
            )
        ):
            return cache  # type: ignore[no-any-return]

        prov_artist_id = artist_path or name
        artist = Artist(
            item_id=prov_artist_id,
            provider=self.instance_id,
            name=name,
            sort_name=sort_name,
            provider_mappings={
                ProviderMapping(
                    item_id=prov_artist_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=artist_path,
                    in_library=True,
                )
            },
        )
        if cleaned_mbid:
            artist.mbid = cleaned_mbid
        if not artist_path or not await self._has_path(artist_path):
            return artist

        # grab additional metadata within the Artist's folder
        if nfo_item is not None and nfo_root is not None:
            # already read and validated while resolving this artist's folder above
            parse_artist_nfo(artist, nfo_root, nfo_item.relative_path)
            await self._register_metadata_file(nfo_item, representative_track)
        elif artist_path not in rejected_nfo_folders and (
            read_nfo_item := await self._nfo_item_for(artist_path, "artist.nfo")
        ):
            # found NFO file with metadata; read and parse it. Skipped when this folder's
            # own artist.nfo was already read and rejected by the validated NFO tier above,
            # so a relaxed (fuzzy/sort-name-alias) match landing here can't silently trust
            # that same rejected file
            if read_root := await self._load_nfo_root(read_nfo_item, "artist"):
                parse_artist_nfo(artist, read_root, read_nfo_item.relative_path)
                # only a successful parse counts as having read this NFO: registering on a
                # malformed file would advance its token and treat the bad edit as handled,
                # permanently masking it (until unrelated changes trigger a full reparse)
                await self._register_metadata_file(read_nfo_item, representative_track)
            else:
                self.logger.warning(
                    "Failed to parse artist NFO file %s", read_nfo_item.relative_path
                )
        # find local images
        if images := await self._get_local_images(
            artist_path, extra_thumb_names=("artist",), representative_track=representative_track
        ):
            artist.metadata.images = UniqueList(images)

        await self.cache.set(
            key=artist_path,
            data=artist.to_dict(),
            provider=self.instance_id,
            category=CACHE_CATEGORY_ARTIST_INFO,
            expiration=120,
        )

        return artist

    async def _parse_audiobook(
        self,
        file_item: FileSystemItem,
        tags: AudioTags,
        folder_files: Sequence[tuple[FileSystemItem, AudioTags]] | None = None,
    ) -> Audiobook:
        """
        Parse Audiobook details from file tags.

        Audiobooks can be single files with embedded chapters or multiple files per folder.
        A folder of chapter files, together with its disc folders (CD1, Disc 2), is one
        audiobook, held by the first file of its chapters.

        :param file_item: The audio file to parse.
        :param tags: The tags of the audio file.
        :param folder_files: All audio files of the file's audiobook folder with their tags,
            ordered by path. Listed and read from the source when not given.
        :raises IsChapterFile: The file is a chapter of a book held by another file.
        """
        # Skip files that aren't the first chapter.
        if is_later_chapter_file(tags):
            raise IsChapterFile
        book_folder = get_audiobook_folder(file_item.relative_parent_path)
        if not tags.chapters and await self._is_chapter_of_earlier_file(
            file_item, tags, folder_files
        ):
            raise IsChapterFile

        # For multi-file audiobooks, album tag is the book name, title is the chapter name
        if tags.album:
            book_name = tags.album
            sort_name = tags.album_sort
        elif (title := tags.tags.get("title")) and tags.track is None:
            book_name = title
            sort_name = tags.title_sort
        else:
            # file(s) without tags, use foldername
            book_name = Path(book_folder).name
            sort_name = None

        # collect all chapters
        total_duration, chapters, embedded_chapters = await self._get_chapters_for_audiobook(
            file_item, tags, folder_files
        )

        audio_book = Audiobook(
            item_id=file_item.relative_path,
            provider=self.instance_id,
            name=book_name,
            sort_name=sort_name,
            version=tags.version,
            duration=total_duration or tags.duration or 0,
            provider_mappings={
                ProviderMapping(
                    item_id=file_item.relative_path,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    audio_format=AudioFormat(
                        content_type=ContentType.try_parse(file_item.ext or tags.format),
                        codec_type=self._codec_type_from_tags(tags),
                        sample_rate=tags.sample_rate,
                        bit_depth=tags.bits_per_sample,
                        channels=tags.channels,
                        bit_rate=tags.bit_rate,
                        spatial_format=tags.spatial_format,
                    ),
                    details=file_item.checksum if embedded_chapters else None,
                    in_library=True,
                )
            },
        )
        audio_book.metadata.chapters = chapters

        # handle embedded cover image
        if tags.has_cover_image:
            # we do not actually embed the image in the metadata because that would consume too
            # much space and bandwidth. Instead we set the filename as value so the image can
            # be retrieved later in realtime.
            audio_book.metadata.add_image(
                MediaItemImage(
                    type=ImageType.THUMB,
                    path=self._versioned_image_path(file_item.relative_path, file_item.checksum),
                    provider=self.instance_id,
                    remotely_accessible=False,
                )
            )

        # parse other info
        author_names = tags.authors
        narrator_names = tags.narrators
        audio_book.authors.set(
            [self._parse_audiobook_artist(name, ArtistType.AUTHOR) for name in author_names]
        )
        audio_book.narrators.set(
            [self._parse_audiobook_artist(name, ArtistType.NARRATOR) for name in narrator_names]
        )
        if series := tags.series:
            audio_book.metadata.collections = UniqueList(
                [MediaItemCollection(title=series, sequence=tags.series_part)]
            )
        else:
            # clean up removed collections
            audio_book.metadata.collections = UniqueList([])

        audio_book.metadata.genres = (
            set(tags.genres) if tags.genres else {DEFAULT_AUDIOBOOK_PODCAST_GENRE}
        )
        audio_book.metadata.copyright = tags.get("copyright")
        audio_book.metadata.lyrics = tags.lyrics
        audio_book.metadata.description = tags.get("comment")
        explicit_tag = tags.get("itunesadvisory")
        if explicit_tag is not None:
            audio_book.metadata.explicit = explicit_tag == "1"
        if recording_mbid := clean_mbid(tags.musicbrainz_recordingid, tags.filename):
            audio_book.mbid = recording_mbid

        # try to fetch additional metadata from the folder, then from the audiobook folder
        for folder in dict.fromkeys((file_item.relative_parent_path, book_folder)):
            if audio_book.image and audio_book.metadata.description:
                break
            # try to get an image by traversing files in this folder
            for _item in await self._scandir(folder):
                if "." not in _item.relative_path or _item.is_dir:
                    continue
                if _item.ext in IMAGE_EXTENSIONS and not audio_book.image:
                    audio_book.metadata.add_image(
                        MediaItemImage(
                            type=ImageType.THUMB,
                            path=self._versioned_image_path(_item.relative_path, _item.checksum),
                            provider=self.instance_id,
                            remotely_accessible=False,
                        )
                    )
                if _item.ext == "txt" and not audio_book.metadata.description:
                    # try to parse a description from a text file
                    try:
                        raw = await self._read_file(_item.relative_path)
                        audio_book.metadata.description = raw.decode("utf-8")
                    except Exception as err:  # noqa: BLE001 - description is optional, sources vary
                        self.logger.warning(
                            "Could not read description from file %s: %s",
                            _item.relative_path,
                            str(err),
                        )

        # handle (optional) loudness measurement tag(s)
        if tags.track_loudness is not None:
            self.mass.create_task(
                self.mass.streams.audio_analysis.set_track_loudness(
                    audio_book.item_id,
                    self.instance_id,
                    tags.track_loudness,
                    tags.track_album_loudness,
                    media_type=MediaType.AUDIOBOOK,
                )
            )
        return audio_book

    async def _parse_podcast_episode(
        self, file_item: FileSystemItem, tags: AudioTags
    ) -> PodcastEpisode:
        """Parse full PodcastEpisode details from file tags."""
        # ruff: noqa: PLR0915
        podcast_name = tags.album or file_item.parent_name
        podcast_path = file_item.relative_parent_path
        episode = PodcastEpisode(
            item_id=file_item.relative_path,
            provider=self.instance_id,
            name=tags.title,
            sort_name=tags.title_sort,
            provider_mappings={
                ProviderMapping(
                    item_id=file_item.relative_path,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    audio_format=AudioFormat(
                        content_type=ContentType.try_parse(file_item.ext or tags.format),
                        codec_type=self._codec_type_from_tags(tags),
                        sample_rate=tags.sample_rate,
                        bit_depth=tags.bits_per_sample,
                        channels=tags.channels,
                        bit_rate=tags.bit_rate,
                        spatial_format=tags.spatial_format,
                    ),
                    details=file_item.checksum,
                    in_library=True,
                )
            },
            position=tags.track or 0,
            # tags.track falls back to a number guessed from the file name, so read the tag itself
            episode_number=get_publisher_number(
                try_parse_int(tags.tags.get("track", "").split("/")[0], None)
            ),
            season=get_publisher_number(tags.disc),
            duration=tags.duration or 0,
            podcast=Podcast(
                item_id=podcast_path,
                provider=self.instance_id,
                name=podcast_name,
                sort_name=tags.album_sort,
                publisher=tags.tags.get("publisher"),
                provider_mappings={
                    ProviderMapping(
                        item_id=podcast_path,
                        provider_domain=self.domain,
                        provider_instance=self.instance_id,
                        in_library=True,
                    )
                },
            ),
        )
        # handle embedded cover image
        if tags.has_cover_image:
            # we do not actually embed the image in the metadata because that would consume too
            # much space and bandwidth. Instead we set the filename as value so the image can
            # be retrieved later in realtime.
            episode.metadata.add_image(
                MediaItemImage(
                    type=ImageType.THUMB,
                    path=file_item.relative_path,
                    provider=self.instance_id,
                    remotely_accessible=False,
                )
            )
        # parse other info
        episode.metadata.genres = (
            set(tags.genres) if tags.genres else {DEFAULT_AUDIOBOOK_PODCAST_GENRE}
        )
        episode.metadata.copyright = tags.get("copyright")
        episode.metadata.release_date = tags.release_date
        episode.metadata.lyrics = tags.lyrics
        episode.metadata.description = tags.get("comment")
        explicit_tag = tags.get("itunesadvisory")
        if explicit_tag is not None:
            episode.metadata.explicit = explicit_tag == "1"

        # handle (optional) chapters
        if tags.chapters:
            episode.metadata.chapters = [
                MediaItemChapter(
                    position=chapter.chapter_id,
                    name=chapter.title or f"Chapter {chapter.chapter_id}",
                    start=chapter.position_start,
                    end=chapter.position_end,
                )
                for chapter in tags.chapters
            ]

        # try to fetch additional Podcast metadata from the folder
        assert isinstance(episode.podcast, Podcast)
        if images := await self._get_local_images(file_item.relative_parent_path):
            episode.podcast.metadata.images = images
        if metadata := await self._get_podcast_metadata(file_item.relative_parent_path):
            if title := metadata.get("title"):
                episode.podcast.name = title
            if sort_name := metadata.get("sorttitle"):
                episode.podcast.sort_name = sort_name
            if description := metadata.get("description"):
                episode.podcast.metadata.description = description
            if genres := metadata.get("genres"):
                episode.podcast.metadata.genres = set(genres)
            if publisher := metadata.get("publisher"):
                episode.podcast.publisher = publisher
            if image := metadata.get("imageURL"):
                episode.podcast.metadata.add_image(
                    MediaItemImage(
                        type=ImageType.THUMB,
                        path=image,
                        provider=self.instance_id,
                        remotely_accessible=True,
                    )
                )
        # copy (embedded) image from episode (or vice versa)
        if not episode.podcast.image and episode.image:
            episode.podcast.metadata.add_image(episode.image)
        elif not episode.image and episode.podcast.image:
            episode.metadata.add_image(episode.podcast.image)
        # ensure podcast has a default genre if none set
        if not episode.podcast.metadata.genres:
            episode.podcast.metadata.genres = {DEFAULT_AUDIOBOOK_PODCAST_GENRE}

        # handle (optional) loudness measurement tag(s)
        if tags.track_loudness is not None:
            self.mass.create_task(
                self.mass.streams.audio_analysis.set_track_loudness(
                    episode.item_id,
                    self.instance_id,
                    tags.track_loudness,
                    tags.track_album_loudness,
                    media_type=MediaType.PODCAST_EPISODE,
                )
            )
        return episode

    async def _parse_sound_effect(self, file_item: FileSystemItem, tags: AudioTags) -> SoundEffect:
        """Parse full sound effect details from file tags."""
        sound_effect = SoundEffect(
            item_id=file_item.relative_path,
            provider=self.instance_id,
            name=tags.title,
            sort_name=tags.title_sort,
            duration=tags.duration or 0,
            provider_mappings={
                ProviderMapping(
                    item_id=file_item.relative_path,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    audio_format=AudioFormat(
                        content_type=ContentType.try_parse(file_item.ext or tags.format),
                        codec_type=self._codec_type_from_tags(tags),
                        sample_rate=tags.sample_rate,
                        bit_depth=tags.bits_per_sample,
                        channels=tags.channels,
                        bit_rate=tags.bit_rate,
                        spatial_format=tags.spatial_format,
                    ),
                    details=file_item.checksum,
                    in_library=True,
                )
            },
        )
        sound_effect.metadata.description = tags.get("comment")
        # handle embedded cover image
        if tags.has_cover_image:
            # we do not actually embed the image in the metadata because that would consume too
            # much space and bandwidth. Instead we set the filename as value so the image can
            # be retrieved later in realtime.
            sound_effect.metadata.add_image(
                MediaItemImage(
                    type=ImageType.THUMB,
                    path=file_item.relative_path,
                    provider=self.instance_id,
                    remotely_accessible=False,
                )
            )
        return sound_effect

    async def _get_or_parse_sound_effect(self, file_item: FileSystemItem) -> SoundEffect:
        """Return the (cached) SoundEffect for the given file, parsing tags when needed."""
        cache_key = f"sound_effect.{file_item.relative_path}"
        cached_data: SoundEffect | None = await self.cache.get(
            cache_key,
            provider=self.instance_id,
            checksum=file_item.checksum,
            category=CACHE_CATEGORY_SOUND_EFFECTS,
            base_class=SoundEffect,
        )
        if cached_data is not None:
            return cached_data
        tags = await self._parse_tags(file_item)
        sound_effect = await self._parse_sound_effect(file_item, tags)
        await self.cache.set(
            cache_key,
            sound_effect.to_dict(),
            expiration=3600 * 24 * 365,  # File timestamp checksum handles invalidation
            provider=self.instance_id,
            checksum=file_item.checksum,
            category=CACHE_CATEGORY_SOUND_EFFECTS,
        )
        return sound_effect

    async def _parse_album(
        self,
        track_path: str,
        track_tags: AudioTags,
        track_created_at: int | None = None,
        representative_track: str | None = None,
        track_fields: TrackFields | None = None,
        album_artists_from_release: bool = False,
    ) -> Album:
        """
        Parse Album metadata from Track tags.

        :param track_path: Path to the track file.
        :param track_tags: Audio tags from the track.
        :param track_created_at: Creation timestamp of the track file (Unix epoch).
        :param representative_track: The path to register for metadata-file change detection,
            when it differs from `track_path` itself (a CUE sheet's tracks are parsed from their
            companion audio file, but that companion is not a synced item on its own, so the CUE
            sheet's own path is the one that must be re-queued when the album/artist folder's
            NFO or images change). Defaults to `track_path`.
        :param track_fields: The title, artists, disc and track of the track, when more than its
            tags hold them.
        :param album_artists_from_release: Whether any album artists of the tags are those of
            the MusicBrainz release of the album, as the file itself has none.
        """
        assert track_tags.album
        representative_track = representative_track or track_path
        track_fields = track_fields or TrackFields.from_tags(track_tags)
        # work out if we have an album and/or disc folder
        # track_dir is the folder level where the tracks are located
        # this may be a separate disc folder (Disc 1, Disc 2 etc) underneath the album folder
        # or this is an album folder with the disc attached
        track_dir = os.path.dirname(track_path)
        # exact tier: an exact (normalized) plain-name folder match always wins, so a
        # validated album.nfo elsewhere never displaces an already-obvious folder
        album_dir = get_album_dir(
            track_dir,
            track_tags.album,
            exact_only=True,
            album_artists=track_tags.album_artists or track_fields.artists,
        )
        nfo_item: FileSystemItem | None = None
        nfo_root: dict[str, Any] | None = None
        # folders whose own album.nfo was already read and rejected by the validated NFO
        # tier below; a later relaxed/fuzzy match landing on one of these must not blindly
        # trust that same rejected file during enrichment further down
        rejected_nfo_folders: set[str] = set()
        # album.nfo files already read, shared by the album artist fallback and the
        # metadata enrichment so no file is parsed twice
        loaded_album_nfos: dict[str, tuple[FileSystemItem, dict[str, Any]] | None] = {}
        if not album_dir:
            # exact matching found nothing: fall back to a bounded validated album.nfo
            # (the immediate parent, and the track directory itself unless it is a disc
            # subfolder, whose own album.nfo is never trusted as identity) before trying
            # any relaxed (fuzzy/layout-variant/date-prefixed/sort-name-alias) heuristic
            resolved = await self._resolve_album_dir_via_nfo(
                track_dir, track_tags, rejected_nfo_folders
            )
            if resolved:
                album_dir, nfo_item, nfo_root = resolved
        if not album_dir:
            album_dir = get_album_dir(track_dir, track_tags.album, track_tags.album_sort)

        if album_dir and (
            cache := await self.cache.get(
                key=album_dir,
                provider=self.instance_id,
                category=CACHE_CATEGORY_ALBUM_INFO,
                base_class=Album,
            )
        ):
            return cache  # type: ignore[no-any-return]

        # album artist(s)
        # anchor the artist lookup on the track's own directory when the album itself never
        # resolved (e.g. no matching album.nfo), so the artist can still be found independently
        artist_lookup_dir = album_dir or track_dir
        album_artists: UniqueList[Artist | ItemMapping] = UniqueList()
        album_nfo: tuple[FileSystemItem, dict[str, Any]] | None = None
        nfo_artist_name: str | None = None
        # what the album.nfo says beats the album artists of a MusicBrainz release
        if album_dir and (album_artists_from_release or not track_tags.album_artists):
            album_nfo = await self._album_nfo_for(
                album_dir, nfo_item, nfo_root, rejected_nfo_folders, loaded_album_nfos
            )
            nfo_artist_name = nfo_album_artist(album_nfo[1]) if album_nfo else None
        if track_tags.album_artists and not nfo_artist_name:
            resolved_album_artists = await self._resolve_artists_with_mbids(
                track_tags.album_artists,
                track_tags.musicbrainz_albumartistids,
                track_tags.album_artist_sort_names,
                log_label="ALBUMARTIST tag",
            )
            for name, mbid, sort_name in resolved_album_artists:
                artist = await self._parse_artist(
                    name,
                    album_dir=artist_lookup_dir,
                    sort_name=sort_name,
                    mbid=mbid,
                    representative_track=representative_track,
                )
                album_artists.append(artist)
        else:
            # the same rule applies to every track of the album, so warn for the first track of
            # a folder only and leave the rest to debug, instead of repeating the same line for
            # every track of an untagged album
            warn_key = album_dir or track_dir
            log_missing_tag = (
                self.logger.debug
                if warn_key in self._missing_album_artist_warned
                else self.logger.warning
            )
            self._missing_album_artist_warned.add(warn_key)
            if album_nfo and nfo_artist_name:
                # a single album artist named in the album folder's own album.nfo beats the
                # tracks of the album, a disc subfolder's album.nfo is never consulted here
                log_missing_tag(
                    "%s is missing ID3 tag [albumartist], using %s from %s as fallback",
                    track_path,
                    nfo_artist_name,
                    album_nfo[0].relative_path,
                )
                album_artists = UniqueList(
                    [
                        await self._parse_artist(
                            name=nfo_artist_name,
                            album_dir=album_dir,
                            representative_track=representative_track,
                        )
                    ]
                )
            else:
                choice = await self._album_tracks.album_artist_for(
                    track_path,
                    TrackSummary.from_tags(track_tags, track_dir, track_fields),
                    artist_lookup_dir,
                    include_subfolders=bool(album_dir),
                )
                log_missing_tag(
                    "%s is missing ID3 tag [albumartist], using %s as fallback: %s",
                    track_path,
                    choice.name,
                    choice.reason,
                )
                album_artists = UniqueList(
                    [
                        await self._parse_artist(
                            name=choice.name,
                            album_dir=None if choice.various_artists else artist_lookup_dir,
                            mbid=VARIOUS_ARTISTS_MBID if choice.various_artists else None,
                            representative_track=representative_track,
                        )
                    ]
                )
                if choice.per_artist:
                    # the folder is not the album of this file alone
                    album_dir = None

        if album_dir:  # noqa: SIM108
            # prefer the path as id
            item_id = album_dir
        else:
            # create fake item_id based on artist + album
            item_id = album_artists[0].name + os.sep + track_tags.album

        name, version = parse_title_and_version(track_tags.album)
        album = Album(
            item_id=item_id,
            provider=self.instance_id,
            name=name,
            version=version,
            sort_name=track_tags.album_sort,
            artists=album_artists,
            provider_mappings={
                ProviderMapping(
                    item_id=item_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    url=album_dir,
                    in_library=True,
                )
            },
            date_added=(
                datetime.fromtimestamp(track_created_at, tz=UTC) if track_created_at else None
            ),
        )
        if track_tags.barcode:
            album.external_ids.add((ExternalID.BARCODE, track_tags.barcode))

        if album_mbid := clean_mbid(track_tags.musicbrainz_albumid, track_tags.filename):
            album.mbid = album_mbid
        if releasegroup_mbid := clean_mbid(
            track_tags.musicbrainz_releasegroupid, track_tags.filename
        ):
            album.add_external_id(ExternalID.MB_RELEASEGROUP, releasegroup_mbid)
        if track_tags.year:
            album.year = track_tags.year
        album.album_type = track_tags.album_type

        # hunt for additional metadata and images in the folder structure
        if not album_dir:
            return album

        for folder_path in dict.fromkeys((track_dir, album_dir)):
            if not folder_path or not await self.exists(folder_path):
                continue
            if album_nfo := await self._album_nfo_for(
                folder_path, nfo_item, nfo_root, rejected_nfo_folders, loaded_album_nfos
            ):
                parse_album_nfo(album, album_nfo[1], album_nfo[0].relative_path)
                # only a successful parse counts as having read this NFO: registering on
                # a malformed file would advance its token and treat the bad edit as
                # handled, permanently masking it (until unrelated changes trigger a full
                # reparse)
                await self._register_metadata_file(album_nfo[0], representative_track)

            # find local images
            if images := await self._get_local_images(
                folder_path, extra_thumb_names=("album",), representative_track=representative_track
            ):
                if album.metadata.images is None:
                    album.metadata.images = UniqueList(images)
                else:
                    album.metadata.images += images

        await self.cache.set(
            key=album_dir,
            data=album.to_dict(),
            provider=self.instance_id,
            category=CACHE_CATEGORY_ALBUM_INFO,
            expiration=120,
        )
        return album

    async def _album_from_folder(self, other_file: FileSystemItem, tags: AudioTags) -> Album | None:
        """
        Return the album a file without an album tag takes from another file of its folder.

        :param other_file: The file of its folder it takes the album from.
        :param tags: The tags of that file.
        """
        # the album as that file itself gives it, so both files land on the very same album
        fields = await self._album_tracks.track_fields(other_file, tags)
        has_album_artist_tag = bool(tags.album_artists)
        tags, fields = await self._album_tracks.fill_from_release(other_file, tags, fields)
        album = await self._parse_album(
            track_path=other_file.relative_path,
            track_tags=tags,
            track_created_at=other_file.created_at,
            track_fields=fields,
            album_artists_from_release=not has_album_artist_tag,
        )
        # the folder is the second witness, so only an album tied to a folder counts
        return album if any(mapping.url for mapping in album.provider_mappings) else None

    async def _get_local_images(
        self,
        folder: str,
        extra_thumb_names: tuple[str, ...] | None = None,
        representative_track: str | None = None,
    ) -> UniqueList[MediaItemImage]:
        """
        Return local images found in a given folderpath.

        :param folder: The folder to look for images in.
        :param extra_thumb_names: Extra image stems (besides folder/cover) treated as a thumbnail.
        :param representative_track: The track whose reparse rebuilds an album/artist that reads
            this folder, so each recognized image found here can register itself for change
            detection. Omit for folders unrelated to that (e.g. podcast folders).
        """
        if (
            cache := await self.cache.get(
                key=folder,
                provider=self.instance_id,
                category=CACHE_CATEGORY_FOLDER_IMAGES,
                base_class=MediaItemImage,
            )
        ) is not None:
            return UniqueList(cache)
        if extra_thumb_names is None:
            extra_thumb_names = ()
        images: UniqueList[MediaItemImage] = UniqueList()
        folder_files = await self._scandir(folder)
        for item in folder_files:
            if "." not in item.relative_path or item.is_dir or not item.ext:
                continue
            if item.ext.lower() not in IMAGE_EXTENSIONS:
                continue
            # try match on filename = one of our imagetypes
            if item.name.lower() in ImageType:
                images.append(
                    MediaItemImage(
                        type=ImageType(item.name),
                        path=item.relative_path,
                        provider=self.instance_id,
                        remotely_accessible=False,
                    )
                )
                await self._register_metadata_file(item, representative_track)

        # try alternative names for thumbs
        extra_thumb_names = ("folder", "cover", *extra_thumb_names)
        for item in folder_files:
            if "." not in item.relative_path or item.is_dir or not item.ext:
                continue
            if item.ext.lower() not in IMAGE_EXTENSIONS:
                continue
            if item.name.lower() not in extra_thumb_names:
                continue
            images.append(
                MediaItemImage(
                    type=ImageType.THUMB,
                    path=item.relative_path,
                    provider=self.instance_id,
                    remotely_accessible=False,
                )
            )
            await self._register_metadata_file(item, representative_track)

        await self.cache.set(
            key=folder,
            data=[img.to_dict() for img in images],
            provider=self.instance_id,
            category=CACHE_CATEGORY_FOLDER_IMAGES,
            expiration=120,
        )
        return images

    async def _get_stream_details_for_track(self, item_id: str) -> StreamDetails:
        """Return the streamdetails for a track/song."""
        if parse_cue_track_id(item_id) is not None:
            return await self._cue.get_stream_details(item_id)

        library_item = await self.mass.music.tracks.get_library_item_by_prov_id(
            item_id, self.instance_id
        )
        if library_item is None:
            # this could be a file that has just been added, try parsing it
            file_item = await self.resolve(item_id)
            tags = await self._parse_tags(file_item)
            if not (library_item := await self._parse_track(file_item, tags)):
                msg = f"Item not found: {item_id}"
                raise MediaNotFoundError(msg)

        prov_mapping = next(x for x in library_item.provider_mappings if x.item_id == item_id)
        file_item = await self.resolve(item_id)
        duration = library_item.duration
        if len(library_item.provider_mappings) > 1:
            # a merged track has the length of one of its sources, which can be another file
            file_duration = await self._get_file_duration(file_item)
            if file_duration is not None:
                duration = file_duration

        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=prov_mapping.audio_format,
            media_type=MediaType.TRACK,
            stream_type=StreamType.LOCAL_FILE,
            duration=duration,
            size=file_item.file_size,
            data=file_item,
            path=file_item.absolute_path,
            can_seek=True,
            allow_seek=True,
        )

    async def _get_file_duration(self, file_item: FileSystemItem) -> float | None:
        """Return the (cached) length of an audio file, or None when it can't be read from it."""
        cached_duration: float | None = await self.cache.get(
            file_item.relative_path,
            provider=self.instance_id,
            checksum=file_item.checksum,
            category=CACHE_CATEGORY_FILE_DURATIONS,
        )
        if cached_duration is not None:
            return cached_duration
        try:
            tags = await self._parse_tags(file_item)
        except InvalidDataError:
            # ffmpeg can still play a file whose tags are refused, such as oversized ones; the
            # error is not logged, as it can hold the credentials of a network share
            self.logger.debug("Could not read the length of %s", file_item.relative_path)
            return None
        if tags.duration is not None:
            await self.cache.set(
                file_item.relative_path,
                tags.duration,
                expiration=3600 * 24 * 365,  # File timestamp checksum handles invalidation
                provider=self.instance_id,
                checksum=file_item.checksum,
                category=CACHE_CATEGORY_FILE_DURATIONS,
            )
        return tags.duration

    async def _get_stream_details_for_podcast_episode(self, item_id: str) -> StreamDetails:
        """Return the streamdetails for a podcast episode."""
        # podcasts episodes are never stored in the library so we need to parse the file
        file_item = await self.resolve(item_id)
        tags = await self._parse_tags(file_item)
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=AudioFormat(
                content_type=ContentType.try_parse(file_item.ext or tags.format),
                codec_type=self._codec_type_from_tags(tags),
                sample_rate=tags.sample_rate,
                bit_depth=tags.bits_per_sample,
                channels=tags.channels,
                bit_rate=tags.bit_rate,
                spatial_format=tags.spatial_format,
            ),
            media_type=MediaType.PODCAST_EPISODE,
            stream_type=StreamType.LOCAL_FILE,
            duration=tags.duration or 0,
            size=file_item.file_size,
            data=file_item,
            path=file_item.absolute_path,
            allow_seek=True,
            can_seek=True,
        )

    async def _get_stream_details_for_sound_effect(self, item_id: str) -> StreamDetails:
        """Return the streamdetails for a sound effect."""
        # sound effects are never stored in the library so we parse the file,
        # served from cache unless the file changed on disk
        file_item = await self.resolve(item_id)
        sound_effect = await self._get_or_parse_sound_effect(file_item)
        prov_mapping = next(x for x in sound_effect.provider_mappings if x.item_id == item_id)
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=prov_mapping.audio_format,
            media_type=MediaType.SOUND_EFFECT,
            stream_type=StreamType.LOCAL_FILE,
            duration=sound_effect.duration,
            size=file_item.file_size,
            data=file_item,
            path=file_item.absolute_path,
            allow_seek=True,
            can_seek=True,
        )

    async def _get_stream_details_for_audiobook(self, item_id: str) -> StreamDetails:
        """Return the streamdetails for an audiobook."""
        library_item = await self.mass.music.audiobooks.get_library_item_by_prov_id(
            item_id, self.instance_id
        )
        if library_item is None:
            # this could be a file that has just been added, try parsing it
            file_item = await self.resolve(item_id)
            tags = await self._parse_tags(file_item)
            try:
                library_item = await self._parse_audiobook(file_item, tags)
            except IsChapterFile as err:
                msg = f"{item_id} is a chapter of another audiobook"
                raise MediaNotFoundError(msg) from err

        prov_mapping = next(x for x in library_item.provider_mappings if x.item_id == item_id)
        file_item = await self.resolve(item_id)
        duration = library_item.duration
        file_based_chapters: list[tuple[str, float]] | None = await self.cache.get(
            key=file_item.relative_path,
            provider=self.instance_id,
            category=CACHE_CATEGORY_AUDIOBOOK_CHAPTERS,
        )
        if file_based_chapters is None:
            # no cache available for this audiobook, we need to parse the chapters
            tags = await self._parse_tags(file_item)
            # a library item stored for a chapter file plays that file on its own
            with contextlib.suppress(IsChapterFile):
                await self._parse_audiobook(file_item, tags)
            file_based_chapters = await self.cache.get(
                key=file_item.relative_path,
                provider=self.instance_id,
                category=CACHE_CATEGORY_AUDIOBOOK_CHAPTERS,
            )

        if file_based_chapters:
            # this is a multi-file audiobook
            return StreamDetails(
                provider=self.instance_id,
                item_id=item_id,
                audio_format=prov_mapping.audio_format,
                media_type=MediaType.AUDIOBOOK,
                stream_type=StreamType.LOCAL_FILE,
                duration=duration,
                path=[
                    MultiPartPath(
                        path=self._get_chapter_path(chapter_path),
                        duration=chapter_duration,
                    )
                    for chapter_path, chapter_duration in file_based_chapters
                ],
                allow_seek=True,
            )

        # regular single-file streaming, simply let ffmpeg deal with the file directly
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=prov_mapping.audio_format,
            media_type=MediaType.AUDIOBOOK,
            stream_type=StreamType.LOCAL_FILE,
            duration=library_item.duration,
            size=file_item.file_size,
            data=file_item,
            path=file_item.absolute_path,
            allow_seek=True,
            can_seek=True,
        )

    def _get_chapter_path(self, relative_path: str) -> str:
        """Return absolute path for a chapter file. Override for network storage."""
        return self.get_absolute_path(relative_path)

    async def _get_chapters_for_audiobook(
        self,
        audiobook_file_item: FileSystemItem,
        tags: AudioTags,
        folder_files: Sequence[tuple[FileSystemItem, AudioTags]] | None = None,
    ) -> tuple[float, list[MediaItemChapter], bool]:
        """
        Return the duration and chapters of an audiobook, and whether its own file holds them.

        Chapter sources in order of preference:
        1. Multiple files with track tags - sorted by disc and track number, or by file path
           when those numbers repeat
        2. Single file with embedded chapters - use embedded chapter markers
        3. Multiple files without track tags - sorted by file path (fallback)

        The files of a book are the audio files in its audiobook folder and in its disc folders.
        Their paths sort with their numbers in numeric order (Part 2 before Part 10, CD2 before
        CD10).

        :raises IsChapterFile: The file is a chapter of a book held by another file.
        """
        chapters: list[MediaItemChapter] = []
        all_chapter_files: list[tuple[str, float]] = []
        total_duration = 0.0

        # Scan folder for chapter files, separating tagged from untagged
        chapter_file_items: list[tuple[FileSystemItem, AudioTags]] = []
        untagged_file_items: list[tuple[FileSystemItem, AudioTags]] = []

        for item, known_tags in folder_files or await self._list_audiobook_files(
            audiobook_file_item, tags
        ):
            item_tags = known_tags or await self._parse_tags(item)
            if not (tags.album == item_tags.album or (item_tags.tags.get("title") is None)):
                continue
            if item_tags.tags.get("track") is None:
                untagged_file_items.append((item, item_tags))
            else:
                chapter_file_items.append((item, item_tags))

        # Determine chapter source
        use_embedded = False
        use_alphabetical = False

        if len(chapter_file_items) > 1:
            disc_track_numbers = {
                (item_tags.disc or 0, item_tags.track or 0) for _, item_tags in chapter_file_items
            }
            # numbers that repeat (e.g. tracks restarting per part without disc tags) cannot
            # order the book, so the files keep their file path order then
            if len(disc_track_numbers) == len(chapter_file_items):
                chapter_file_items.sort(key=lambda x: (x[1].disc or 0, x[1].track or 0))
            # the first file that its own tags do not mark as a later chapter holds the book
            book_file_item = next(
                (
                    item
                    for item, item_tags in chapter_file_items
                    if not is_later_chapter_file(item_tags)
                ),
                None,
            )
            if (
                book_file_item is not None
                and book_file_item.absolute_path != audiobook_file_item.absolute_path
            ):
                raise IsChapterFile
        elif len(chapter_file_items) <= 1 and tags.chapters:
            use_embedded = True
        elif len(untagged_file_items) > 1:
            use_alphabetical = True
            chapter_file_items = untagged_file_items
            self.logger.info(
                "Audiobook files have no track tags, using alphabetical order: %s",
                tags.album,
            )

        if use_embedded:
            chapters = [
                MediaItemChapter(
                    position=chapter.chapter_id,
                    name=chapter.title or f"Chapter {chapter.chapter_id}",
                    start=chapter.position_start,
                    end=chapter.position_end,
                )
                for chapter in tags.chapters
            ]
            total_duration = tags.duration or 0
            self.logger.log(
                VERBOSE_LOG_LEVEL,
                "Audiobook '%s': %d embedded chapters, duration=%d",
                tags.album,
                len(chapters),
                int(total_duration),
            )
        else:
            for position, (chapter_item, chapter_tags) in enumerate(chapter_file_items, start=1):
                if chapter_tags.duration is None:
                    self.logger.warning(
                        "Chapter file has no duration, skipping: %s",
                        chapter_item.relative_path,
                    )
                    continue
                self.logger.debug("Chapter filename: %s", chapter_item.relative_path)
                chapters.append(
                    MediaItemChapter(
                        position=position,
                        name=chapter_tags.title,
                        start=total_duration,
                        end=total_duration + chapter_tags.duration,
                    )
                )
                all_chapter_files.append(
                    (
                        chapter_item.relative_path,
                        chapter_tags.duration,
                    )
                )
                total_duration += chapter_tags.duration
            sort_method = "alphabetical" if use_alphabetical else "track"
            self.logger.log(
                VERBOSE_LOG_LEVEL,
                "Audiobook '%s': %d files (%s order), duration=%d",
                tags.album,
                len(chapters),
                sort_method,
                int(total_duration),
            )
        # Cache chapter files for streaming
        await self.cache.set(
            key=audiobook_file_item.relative_path,
            data=all_chapter_files,
            provider=self.instance_id,
            category=CACHE_CATEGORY_AUDIOBOOK_CHAPTERS,
        )
        return total_duration, chapters, use_embedded

    async def _list_audiobook_files(
        self, file_item: FileSystemItem, tags: AudioTags
    ) -> list[tuple[FileSystemItem, AudioTags | None]]:
        """
        Return the audio files in the audiobook folder of a file, ordered by their path.

        These are the audio files in the folder and in its disc folders (CD1, Disc 2). Only the
        given file comes with its tags.

        :param file_item: An audio file in the folder.
        :param tags: The tags of that file.
        """
        book_folder = get_audiobook_folder(file_item.relative_parent_path)
        items: list[FileSystemItem] = []
        for item in await self._scandir(book_folder):
            items.append(item)
            if item.is_dir and get_audiobook_folder(item.relative_path) == book_folder:
                items.extend(await self._scandir(item.relative_path))
        files = [x for x in items if not x.is_dir and x.ext in AUDIOBOOK_EXTENSIONS]
        return [
            (x, tags if x.absolute_path == file_item.absolute_path else None)
            for x in self._sort_audiobook_files(files, book_folder)
        ]

    @staticmethod
    def _sort_audiobook_files(
        files: list[FileSystemItem], book_folder: str
    ) -> list[FileSystemItem]:
        """Return the audio files of an audiobook folder ordered by their path."""
        # not every source lists its files in this order
        return sorted(
            files,
            key=lambda x: natural_sort_key(get_relative_path(book_folder, x.relative_path)),
        )

    async def _is_chapter_of_earlier_file(
        self,
        file_item: FileSystemItem,
        tags: AudioTags,
        folder_files: Sequence[tuple[FileSystemItem, AudioTags]] | None = None,
    ) -> bool:
        """
        Return whether an earlier file of an audiobook folder holds the book of this file.

        Only the first earlier file of the same book is read; when that does not settle it,
        the chapter order of the whole book decides.
        """
        for item, known_tags in folder_files or await self._list_audiobook_files(file_item, tags):
            if item.absolute_path == file_item.absolute_path:
                return False
            item_tags = known_tags or await self._parse_tags(item)
            # a file of another book in the folder, as the chapters of a book leave it out
            if tags.album != item_tags.album and item_tags.tags.get("title") is not None:
                continue
            if not tags.tags.get("track"):
                # files without track tags are held by the first of them
                return True
            # a file before this one in path order and in disc and track order comes first in
            # either chapter order, so it holds the book when it is no later chapter itself
            return (
                item_tags.tags.get("track") is not None
                and not is_later_chapter_file(item_tags)
                and (item_tags.disc or 0, item_tags.track or 0) <= (tags.disc or 0, tags.track or 0)
            )
        return False

    async def _get_podcast_metadata(self, podcast_folder: str) -> dict[str, Any]:
        """Return metadata for a podcast."""
        if (
            cache := await self.cache.get(
                key=podcast_folder,
                provider=self.instance_id,
                category=CACHE_CATEGORY_PODCAST_METADATA,
            )
        ) is not None:
            return cast("dict[str, Any]", cache)
        data: dict[str, Any] = {}
        metadata_file = os.path.join(podcast_folder, "metadata.json")
        if await self._has_path(metadata_file):
            # found json file with metadata
            raw = await self._read_file(metadata_file)
            data.update(json_loads(raw.decode("utf-8")))
        await self.cache.set(
            key=podcast_folder,
            data=data,
            provider=self.instance_id,
            category=CACHE_CATEGORY_PODCAST_METADATA,
        )
        return data

    async def _scandir(self, path: str, use_cache: bool = True) -> list[FileSystemItem]:
        """
        List directory contents in natural sort order.

        :param use_cache: Unused for local disk (a read is always fresh); accepted so shared,
            cache-sensitive callers (e.g. on-demand NFO/image lookups honoring a manual "Refresh
            item") can request a bypass the same way regardless of which subclass overrides
            this, since a cloud-backed provider serves its own short-lived listing cache here.
        """
        # raw scandir order depends on the underlying filesystem (e.g. hash order
        # on ext4) so sort to make browse and folder playback order deterministic
        abs_path = self.get_absolute_path(path)

        def _list() -> list[FileSystemItem]:
            try:
                dir_fd = self._open_file(abs_path, os.O_RDONLY | os.O_DIRECTORY)
            except OSError as err:
                if err.errno != errno.EINVAL:
                    raise
                self.logger.warning(
                    "Skipping directory '%s' - unsupported characters in path", abs_path
                )
                return []
            try:
                return sorted_scandir(self.base_path, abs_path, sort=True, dir_fd=dir_fd)
            finally:
                os.close(dir_fd)

        return await asyncio.to_thread(_list)

    async def _read_file(self, path: str) -> bytes:
        """Read file contents. Override for network storage."""
        abs_path = self.get_absolute_path(path)

        def _read() -> bytes:
            with open(abs_path, "rb", opener=self._open_file) as file:
                return file.read()

        return await asyncio.to_thread(_read)

    def _open_file(self, path: str, flags: int) -> int:
        """
        Open a file or folder of this source for reading, like os.open. NOT async friendly.

        Usable as the opener of open(). Reading through the returned descriptor reads the file
        that was checked to lie inside the folder of this source, also when its path changes
        afterwards.

        :param path: The absolute path to open.
        :param flags: The flags for os.open.
        :raises MediaNotFoundError: If the path lies outside the folder of this source.
        """
        return open_real_path(self._real_base_path, path, flags)

    async def _parse_tags(self, file_item: FileSystemItem) -> AudioTags:
        """Parse the tags of a file of this source. Override for network storage."""
        return await async_parse_tags(
            file_item.absolute_path, file_item.file_size, opener=self._open_file
        )

    @cached_property
    def _real_base_path(self) -> str:
        """
        Return the folder of this source with its symlinks resolved, as found on first use.

        Not async friendly on first use.
        """
        return os.path.realpath(self.base_path)

    @cached_property
    def _audiobook_read_limit(self) -> asyncio.Semaphore:
        """Return the limit on the files read at the same time for all audiobook folders."""
        return asyncio.Semaphore(self._SYNC_CONCURRENCY)

    @cached_property
    def _changed_tracks_lock(self) -> asyncio.Lock:
        """Return the lock that adds the tracks of changed files to the library one at a time."""
        return asyncio.Lock()

    @cached_property
    def _album_tracks(self) -> AlbumTracks:
        """Return what the audio files of this source say about their albums."""
        return AlbumTracks(self)

    @cached_property
    def _identifications(self) -> TrackIdentifications:
        """Return the recordings the music files of this source were identified as."""
        return TrackIdentifications(self)

    async def _has_path(self, file_path: str) -> bool:
        """
        Return whether an optional file or folder, such as a lyrics file, can be read here.

        :param file_path: The path to look for; one this source refuses to read counts as absent.
        """
        with contextlib.suppress(MediaNotFoundError):
            return await self.exists(file_path)
        return False

    def _get_sibling_paths(self) -> list[str]:
        """Return the folders of the other configured sources of this provider domain."""
        paths: list[str] = []
        for instance_id, conf in self.mass.config.get(CONF_PROVIDERS, {}).items():
            if instance_id == self.instance_id or conf.get("domain") != self.domain:
                continue
            with contextlib.suppress(InvalidDataError):
                path = self.mass.config.get_provider_setup_value(instance_id, CONF_PATH)
                if isinstance(path, str):
                    paths.append(path)
        return paths

    def _check_playlist_path(self, prov_playlist_id: str) -> None:
        """Raise MediaNotFoundError when a path does not name a playlist file."""
        if PurePosixPath(prov_playlist_id).suffix[1:].lower() not in PLAYLIST_EXTENSIONS:
            msg = f"Not a playlist file: {prov_playlist_id}"
            raise MediaNotFoundError(msg)

    async def _read_playlist_items(self, prov_playlist_id: str) -> list[PlaylistItem]:
        """Return the entries of a playlist file, unresolvable ones included."""
        if not await self.exists(prov_playlist_id):
            msg = f"Playlist path does not exist: {prov_playlist_id}"
            raise MediaNotFoundError(msg)
        self._check_playlist_path(prov_playlist_id)
        ext = prov_playlist_id.rsplit(".", 1)[1].lower()
        # same charset detection as get_playlist_tracks, so positions match the listed tracks;
        # decoded strictly since the file gets rewritten
        playlist_data_raw = await self._read_file(prov_playlist_id)
        encoding = await detect_charset(playlist_data_raw)
        try:
            playlist_data = playlist_data_raw.decode(encoding)
        except UnicodeDecodeError as err:
            msg = f"Playlist {prov_playlist_id} can not be read as {encoding}"
            raise InvalidDataError(msg) from err
        if ext in ("m3u", "m3u8"):
            return parse_m3u(playlist_data)
        return parse_pls(playlist_data)

    async def _write_playlist_items(
        self, prov_playlist_id: str, items: Sequence[PlaylistItem]
    ) -> None:
        """Write the entries to a playlist file as extended m3u."""
        new_playlist_data = "#EXTM3U\n"
        for item in items:
            title = sanitize_m3u_value(item.title or "")
            new_playlist_data += (
                f"\n#EXTINF:{item.length or 0},{title}\n{sanitize_m3u_value(item.path)}\n"
            )
        await self._write_playlist_file(prov_playlist_id, new_playlist_data)

    async def _write_playlist_file(self, file_path: str, data: str) -> None:
        """Write playlist data to a regular (non-symlink) playlist file inside the library root."""
        self._check_playlist_path(file_path)
        relative_path = os.path.relpath(self.get_absolute_path(file_path), self.base_path)
        parts = [part for part in Path(relative_path).parts if part != "."]
        msg = f"Playlist is not a regular file inside the library: {file_path}"
        if not parts or ".." in parts:
            raise InvalidDataError(msg)

        def _write() -> None:
            # the root is checked against its resolved location like every read, and every
            # further component is opened relative to the previous directory without following
            # symlinks, so what was checked is what gets written, even if the tree changes
            dir_fd = self._open_file(self.base_path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                for part in parts[:-1]:
                    next_fd = os.open(
                        part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd
                    )
                    os.close(dir_fd)
                    dir_fd = next_fd
                name = parts[-1]
                try:
                    existing = os.lstat(name, dir_fd=dir_fd)
                except FileNotFoundError:
                    existing = None
                old_fd = -1
                try:
                    if existing is not None:
                        if not stat.S_ISREG(existing.st_mode):
                            raise InvalidDataError(msg)
                        # replacing the entry must not get around the file's own write permission
                        probe_flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                        old_fd = os.open(name, probe_flags, dir_fd=dir_fd)
                    # written to a new file and renamed into place, so no existing inode is
                    # opened for writing or truncated, whatever else links to it
                    temp_name = f".playlist-{secrets.token_hex(6)}.tmp"
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                    temp_fd = os.open(temp_name, flags, 0o666, dir_fd=dir_fd)
                    try:
                        with os.fdopen(temp_fd, "w", encoding="utf-8") as _file:
                            if old_fd >= 0:
                                _copy_file_security(old_fd, _file.fileno())
                                # an SMB server refuses to rename over a file that is still open,
                                # and the Linux CIFS client then deletes the old playlist
                                probe_fd, old_fd = old_fd, -1
                                os.close(probe_fd)
                            _file.write(data)
                        os.rename(temp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                    except BaseException:
                        with contextlib.suppress(OSError):
                            os.unlink(temp_name, dir_fd=dir_fd)
                        raise
                finally:
                    if old_fd >= 0:
                        os.close(old_fd)
            except OSError as err:
                raise InvalidDataError(msg) from err
            finally:
                os.close(dir_fd)

        await asyncio.to_thread(_write)


def _copy_file_security(src_fd: int, dst_fd: int) -> None:
    """Give dst the owner, mode and security attributes (ACLs) of src, as far as allowed."""
    src_stat = os.fstat(src_fd)
    # a non-root server cannot change the owner, which is no worse than before
    with contextlib.suppress(PermissionError):
        os.fchown(dst_fd, src_stat.st_uid, src_stat.st_gid)
    os.fchmod(dst_fd, stat.S_IMODE(src_stat.st_mode))
    # POSIX ACLs and other security metadata live in extended attributes on Linux; not
    # every filesystem supports them, which must not stop the write
    if hasattr(os, "listxattr"):
        with contextlib.suppress(OSError):
            for attr in os.listxattr(src_fd):
                with contextlib.suppress(OSError):
                    os.setxattr(dst_fd, attr, os.getxattr(src_fd, attr))
