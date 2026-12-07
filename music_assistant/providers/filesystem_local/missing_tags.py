"""
Work out what the tags of a file leave out, from the other files of its album.

The album (the files in its folder that name the same album) is the unit, not the single file:
what the tags say always wins, a gap is only filled when the album's own files agree on it.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from music_assistant_models.errors import MusicAssistantError
from music_assistant_models.helpers import create_safe_string

from music_assistant.constants import UNKNOWN_ARTIST, VARIOUS_ARTISTS_NAME

from .constants import CACHE_CATEGORY_TRACK_SUMMARIES, TRACK_EXTENSIONS

if TYPE_CHECKING:
    from collections.abc import Iterable

    from music_assistant.helpers.tags import AudioTags

    from . import LocalFileSystemProvider
    from .helpers import FileSystemItem

# a summary only changes with its file, which its checksum covers
TRACK_SUMMARIES_CACHE_EXPIRATION: Final[int] = 86400 * 365
# a sync keeps the tags it read ahead for a file until that file is processed; this caps
# that memory (roughly 5 KB per file) for a folder with thousands of files
MAX_TAGS_READ_AHEAD: Final[int] = 2000
# folders a sync keeps the summaries of in memory, the rest is read back from the cache
MAX_FOLDERS_IN_MEMORY: Final[int] = 64


@dataclass(frozen=True, slots=True)
class TrackSummary:
    """What the tags of one audio file say about its album."""

    album: str | None
    main_artist: str | None
    disc: int | None
    track: int | None
    compilation: bool

    @classmethod
    def from_tags(cls, tags: AudioTags) -> TrackSummary:
        """
        Return the summary of the given tags.

        :param tags: The tags of the file.
        """
        artists = tags.artists
        return cls(
            album=tags.album,
            # the first track artist, as the tags split it from featured artists
            main_artist=artists[0] if artists and artists[0] != UNKNOWN_ARTIST else None,
            disc=tags.disc,
            track=tags.track,
            compilation=tags.is_compilation,
        )

    @property
    def album_key(self) -> str | None:
        """Return the album name as compared between files, or None without an album."""
        return album_key(self.album) if self.album else None


@dataclass(frozen=True, slots=True)
class AlbumArtistChoice:
    """The album artist the tracks of an album agree on, for a file without that tag."""

    name: str
    # why this artist, for the log
    reason: str
    various_artists: bool = False
    # the folder holds an album of this name for each of its artists, so the album of this
    # file is that of its own artist only
    per_artist: bool = False


def album_key(name: str) -> str:
    """
    Return an album name as compared between the files of a folder.

    :param name: The album name from the tags.
    """
    return create_safe_string(name, True, True) or "".join(name.split()).casefold()


def choose_album_artist(
    track: TrackSummary, album_tracks: Iterable[TrackSummary]
) -> AlbumArtistChoice:
    """
    Return the album artist of a file without that tag, from all tracks of its album.

    :param track: The summary of the file.
    :param album_tracks: The summaries of all tracks of the album, the file included.
    """
    album_tracks = list(album_tracks)
    if all(item.compilation for item in album_tracks):
        return _various_artists("the album is flagged as a compilation")
    main_artists = sorted({item.main_artist for item in album_tracks if item.main_artist})
    if not main_artists:
        return _various_artists("its tracks name no artist")
    if common_artist := _common_artist(main_artists):
        return AlbumArtistChoice(
            common_artist, f"the main artist of all {len(album_tracks)} tracks of the album"
        )
    if _artists_share_a_position(album_tracks) and (
        own_artist := _common_artist(
            [name for name in main_artists if _names_artist(track.main_artist, name)]
        )
    ):
        return AlbumArtistChoice(
            own_artist,
            "its folder holds an album of this name for each of their artists",
            per_artist=True,
        )
    return _various_artists("its tracks have different main artists")


class AlbumTracks:
    """
    The summaries of the audio files of a source, read per folder.

    A folder is read in full once; its summaries are kept in the cache with the checksum of
    each file, so later reads only read its new and changed files. During a sync, the tags of
    a file are read once for both its own processing and the summary of its folder.
    """

    def __init__(self, provider: LocalFileSystemProvider) -> None:
        """
        Initialize the summaries of the audio files of a source.

        :param provider: The source the files belong to.
        """
        self._provider = provider
        # a folder is read within the number of files the source reads at once
        self._read_limit = asyncio.Semaphore(provider._SYNC_CONCURRENCY)
        # sync only: the files the sync still processes, the reads shared with their
        # processing and the folders already read
        self._pending: set[str] = set()
        self._reads: dict[str, asyncio.Task[AudioTags]] | None = None
        self._folders: OrderedDict[str, asyncio.Task[_Folder]] = OrderedDict()

    def start_sync(self, pending: set[str]) -> None:
        """
        Share the tag reads of a sync between the files and the summaries of their folders.

        :param pending: The relative paths of the audio files the sync processes.
        """
        self._pending = pending
        self._reads = {}
        self._folders.clear()

    def end_sync(self) -> None:
        """Drop what the sync kept in memory."""
        for task in (*(self._reads or {}).values(), *self._folders.values()):
            task.cancel()
        self._pending = set()
        self._reads = None
        self._folders.clear()

    async def read_tags(self, item: FileSystemItem) -> AudioTags:
        """
        Return the tags of an audio file, read once per sync.

        :param item: The audio file.
        """
        if self._reads is None:
            return await self._provider._parse_tags(item)
        if task := self._reads.get(item.relative_path):
            return await task
        task = asyncio.create_task(self._provider._parse_tags(item))
        if item.relative_path in self._pending and len(self._reads) < MAX_TAGS_READ_AHEAD:
            self._reads[item.relative_path] = task
        return await task

    def processed(self, path: str) -> None:
        """
        Drop the tags a sync kept for a file that is processed.

        :param path: The relative path of the file.
        """
        if self._reads is not None:
            self._reads.pop(path, None)
        self._pending.discard(path)

    async def album_artist_for(
        self, track_path: str, tags: AudioTags, folder: str, include_subfolders: bool
    ) -> AlbumArtistChoice:
        """
        Return the album artist of a file without that tag, from all tracks of its album.

        :param track_path: The relative path of the file.
        :param tags: The tags of the file.
        :param folder: The album folder, or the folder of the file when no album folder is known.
        :param include_subfolders: Count the files in the subfolders (discs) of the folder too.
        """
        track = TrackSummary.from_tags(tags)
        key = track.album_key
        album_tracks = {
            path: summary
            for path, summary in (await self._summaries(folder, include_subfolders)).items()
            if summary.album_key == key
        }
        album_tracks[track_path] = track
        return choose_album_artist(track, album_tracks.values())

    async def _summaries(self, folder: str, include_subfolders: bool) -> dict[str, TrackSummary]:
        """Return the summaries of the audio files of a folder, and of its subfolders if asked."""
        top = await self._folder(folder)
        if not include_subfolders:
            return top.tracks
        summaries = dict(top.tracks)
        for subfolder in top.subfolders:
            summaries.update((await self._folder(subfolder)).tracks)
        return summaries

    async def _folder(self, folder: str) -> _Folder:
        """Return the read folder, shared within a sync."""
        if self._reads is None:
            return await self._read_folder(folder)
        if task := self._folders.get(folder):
            self._folders.move_to_end(folder)
        else:
            task = asyncio.create_task(self._read_folder(folder))
            self._folders[folder] = task
            while len(self._folders) > MAX_FOLDERS_IN_MEMORY:
                self._folders.popitem(last=False)
        return await asyncio.shield(task)

    async def _read_folder(self, folder: str) -> _Folder:
        """Read the summaries of the audio files of a folder, from the cache where it can."""
        provider = self._provider
        # the checksum per file keeps the entry valid, also for a forced refresh
        stored = await provider.cache.get(
            folder,
            provider=provider.instance_id,
            category=CACHE_CATEGORY_TRACK_SUMMARIES,
            allow_bypass=False,
        )
        if not isinstance(stored, dict):
            stored = {}
        result = _Folder()
        to_read: list[FileSystemItem] = []
        for item in await provider._scandir(folder):
            await asyncio.sleep(0)
            if item.is_dir:
                result.subfolders.append(item.relative_path)
                continue
            if item.ext not in TRACK_EXTENSIONS:
                continue
            entry = stored.get(item.filename)
            if (summary := _from_cache(entry, item.checksum)) is not None:
                result.add(item, summary)
            else:
                to_read.append(item)
        if to_read:
            await asyncio.gather(*(self._read_into(item, result) for item in to_read))
        if to_read or len(result.entries) != len(stored):
            await provider.cache.set(
                folder,
                result.entries,
                expiration=TRACK_SUMMARIES_CACHE_EXPIRATION,
                provider=provider.instance_id,
                category=CACHE_CATEGORY_TRACK_SUMMARIES,
            )
        return result

    async def _read_into(self, item: FileSystemItem, result: _Folder) -> None:
        """Read the summary of one audio file into the read folder; skip an unreadable file."""
        async with self._read_limit:
            try:
                tags = await self.read_tags(item)
            except (MusicAssistantError, OSError) as err:
                # left out of the cache entry, so it is read again next time
                self._provider.logger.debug(
                    "Skipping %s for its album: %s", item.relative_path, err
                )
                return
        result.add(item, TrackSummary.from_tags(tags))


@dataclass(slots=True)
class _Folder:
    """The audio files of a folder that were read, and its subfolders."""

    # summary per relative path
    tracks: dict[str, TrackSummary] = field(default_factory=dict)
    # cache entry per filename
    entries: dict[str, list[object]] = field(default_factory=dict)
    subfolders: list[str] = field(default_factory=list)

    def add(self, item: FileSystemItem, summary: TrackSummary) -> None:
        """Add the summary of an audio file of the folder."""
        self.tracks[item.relative_path] = summary
        self.entries[item.filename] = [
            item.checksum,
            summary.album,
            summary.main_artist,
            summary.disc,
            summary.track,
            summary.compilation,
        ]


def _from_cache(entry: object, checksum: str | None) -> TrackSummary | None:
    """Return the summary of a cache entry, or None when it is missing, outdated or unreadable."""
    if not isinstance(entry, list) or len(entry) != 6 or entry[0] != checksum:
        return None
    _, album, main_artist, disc, track, compilation = entry
    return TrackSummary(
        album=album if isinstance(album, str) else None,
        main_artist=main_artist if isinstance(main_artist, str) else None,
        disc=disc if isinstance(disc, int) else None,
        track=track if isinstance(track, int) else None,
        compilation=compilation is True,
    )


def _various_artists(reason: str) -> AlbumArtistChoice:
    """Return Various Artists as the album artist, for the given reason."""
    return AlbumArtistChoice(VARIOUS_ARTISTS_NAME, reason, various_artists=True)


def _artists_share_a_position(album_tracks: list[TrackSummary]) -> bool:
    """Return whether tracks of different artists hold the same disc and track number."""
    artist_at: dict[tuple[int, int], str] = {}
    for item in album_tracks:
        if not item.track or not item.main_artist:
            continue
        other = artist_at.setdefault((item.disc or 1, item.track), item.main_artist)
        # two files of one artist at a position are copies of one track
        if not (_names_artist(item.main_artist, other) or _names_artist(other, item.main_artist)):
            return True
    return False


def _common_artist(names: list[str]) -> str | None:
    """Return the one artist all names start with, or None when they name several."""
    if not names:
        return None
    shortest = min(names, key=lambda name: (len(name), name))
    return shortest if all(_names_artist(name, shortest) for name in names) else None


def _names_artist(name: str | None, artist: str) -> bool:
    """Return whether a name is the artist, or starts with it at a word boundary."""
    if not name:
        return False
    name = name.casefold()
    artist = artist.casefold()
    return name.startswith(artist) and (len(name) == len(artist) or not name[len(artist)].isalnum())
