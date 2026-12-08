"""
Work out what the tags of a file leave out, from the other files of its album and folder.

The album (the files in its folder that name the same album) is the unit, not the single file:
what the tags say always wins, a gap is only filled when the album's own files agree on it. The
title, artist and track number a file lacks are read from the names of the files of its folder, and
an album it lacks from the other files of its folder.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from collections import OrderedDict
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Final

import aiohttp
from music_assistant_models.errors import MusicAssistantError
from music_assistant_models.helpers import create_safe_string
from music_assistant_models.media_items import Artist

from music_assistant.constants import UNKNOWN_ARTIST, VARIOUS_ARTISTS_MBID, VARIOUS_ARTISTS_NAME
from music_assistant.controllers.metadata.constants import CONF_ENABLE_ONLINE_METADATA
from music_assistant.helpers.json import json_dumps
from music_assistant.helpers.throttle_retry import RequestPriority, request_priority
from music_assistant.helpers.util import has_disc_marker
from music_assistant.providers.musicbrainz.provider import TrackToMatch

from .constants import (
    CACHE_CATEGORY_FOLDER_RELEASES,
    CACHE_CATEGORY_TRACK_SUMMARIES,
    CUE_EXTENSIONS,
    TRACK_EXTENSIONS,
)
from .file_names import NameFields, TrackFields, read_file_names, reads_alone
from .folder_release import FolderRelease
from .helpers import album_from_folder_name, get_album_dir

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from music_assistant_models.media_items import ItemMapping

    from music_assistant.helpers.tags import AudioTags
    from music_assistant.providers.musicbrainz import MusicbrainzProvider

    from . import LocalFileSystemProvider
    from .helpers import FileSystemItem

# a summary only changes with its file, which its checksum covers
TRACK_SUMMARIES_CACHE_EXPIRATION: Final[int] = 86400 * 365
# a sync keeps the tags it read ahead for a file until that file is processed; this caps
# that memory (roughly 5 KB per file) for a folder with thousands of files
MAX_TAGS_READ_AHEAD: Final[int] = 2000
# folders a sync keeps the summaries of in memory, the rest is read back from the cache
MAX_FOLDERS_IN_MEMORY: Final[int] = 64
# an outcome only changes with the question it is stored with
FOLDER_RELEASES_CACHE_EXPIRATION: Final[int] = 86400 * 365 * 10
# the question of a folder that is no candidate for a release
NO_QUESTION: Final[str] = ""
# the ways asking MusicBrainz can fail, as opposed to MusicBrainz having no match
MUSICBRAINZ_ERRORS: Final[tuple[type[Exception], ...]] = (
    MusicAssistantError,
    aiohttp.ClientError,
    TimeoutError,
)


@dataclass(frozen=True, slots=True)
class TrackSummary:
    """What the tags of one audio file say about its album."""

    album: str | None
    main_artist: str | None
    disc: int | None
    track: int | None
    compilation: bool
    has_album_artist: bool
    title: str | None
    # the folder of the file, which tells the discs of an album apart without disc tags
    folder: str
    duration: float | None = None  # in seconds

    @classmethod
    def from_tags(
        cls, tags: AudioTags, folder: str, fields: TrackFields | None = None
    ) -> TrackSummary:
        """
        Return the summary of the given tags.

        :param tags: The tags of the file.
        :param folder: The relative path of the folder of the file.
        :param fields: The title, artists, disc and track of the file, when more than its tags
            hold them.
        """
        fields = fields or TrackFields.from_tags(tags)
        return cls(
            album=tags.album,
            main_artist=_main_artist(fields.artists),
            disc=fields.disc,
            track=fields.track,
            compilation=tags.is_compilation,
            has_album_artist=bool(tags.album_artists),
            title=fields.title,
            folder=folder,
            duration=tags.duration,
        )

    @property
    def album_key(self) -> str | None:
        """Return the album name as compared between files, or None without an album."""
        return album_key(self.album) if self.album else None

    @property
    def has_gaps(self) -> bool:
        """Return whether the title, the artist or the track number is missing."""
        return self.title is None or self.main_artist is None or self.track is None

    def filled_from(self, name: NameFields) -> TrackSummary:
        """
        Return this summary with the missing title, artist, disc and track taken from the file name.

        :param name: What the name of the file says.
        """
        return replace(
            self,
            title=self.title if self.title is not None else name.title,
            main_artist=self.main_artist or _main_artist(name.artists),
            disc=self.disc if self.disc is not None else name.disc,
            track=self.track if self.track is not None else name.track,
        )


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


@dataclass(frozen=True, slots=True)
class ReleaseQuestion:
    """What MusicBrainz is asked to recognise a folder of files without album tags."""

    album: str
    artist: str | None
    # an artist read from a folder name may be no artist of the album at all
    artist_from_folder: bool
    filenames: tuple[str, ...]
    # the track of each file, in the order of the file names
    tracks: tuple[TrackToMatch, ...]

    @property
    def fingerprint(self) -> str:
        """Return a key that changes whenever the question does."""
        question = [
            self.album,
            self.artist,
            self.artist_from_folder,
            [
                [filename, *track]
                for filename, track in zip(self.filenames, self.tracks, strict=True)
            ],
        ]
        return hashlib.sha256(json_dumps(question).encode()).hexdigest()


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


def folder_album_file(tracks: Mapping[str, TrackSummary]) -> str | None:
    """
    Return the file whose album the files of its folder without an album tag take.

    That is a file with an album tag, when all files of the folder with an album tag name the
    same album. Whether a folder is named after that album is up to the caller.

    :param tracks: The summary of each audio file of the folder, by its relative path.
    """
    keys: set[str] = set()
    # a folder can hold thousands of loose files, each of its own album
    for album in {track.album for track in tracks.values() if track.album}:
        keys.add(album_key(album))
        if len(keys) > 1:
            return None
    return min(path for path, track in tracks.items() if track.album) if keys else None


def artist_from_folder(album_artists: Sequence[Artist | ItemMapping]) -> str | None:
    """
    Return the track artist of a file without any artist, from the album artist of its album.

    That is the one album artist of the album, when it is not Various Artists and a folder is
    named after it.

    :param album_artists: The album artists of the album, as its other files give them.
    """
    if len(album_artists) != 1 or not isinstance(artist := album_artists[0], Artist):
        return None
    if artist.name == VARIOUS_ARTISTS_NAME or artist.mbid == VARIOUS_ARTISTS_MBID:
        return None
    # an artist matched to a folder has that folder as the url of its mapping
    return artist.name if any(mapping.url for mapping in artist.provider_mappings) else None


def release_question(folder: str, tracks: Mapping[str, TrackSummary]) -> ReleaseQuestion | None:
    """
    Return what to ask MusicBrainz for a folder, or None when it is no candidate for a release.

    A candidate is a folder other than the root and a disc folder, with at least two audio files
    of which none has an album tag. The album name is read from the folder name. The artist is
    the main artist the files share; when they name none, the artist of an "Artist - Album" folder
    name, else the name of the parent folder.

    :param folder: The relative path of the folder.
    :param tracks: The summary of each audio file of the folder, filled from its name.
    """
    folder_name = Path(folder).name
    if (
        not folder
        or has_disc_marker(folder_name)
        or len(tracks) < 2
        or any(track.album for track in tracks.values())
    ):
        return None
    album, folder_artist = album_from_folder_name(folder_name)
    main_artists = sorted({track.main_artist for track in tracks.values() if track.main_artist})
    artist = _common_artist(main_artists)
    if not main_artists and not folder_artist and (parent := os.path.dirname(folder)):
        folder_artist = Path(parent).name
    paths = sorted(tracks)
    return ReleaseQuestion(
        album=album,
        artist=artist if main_artists else folder_artist,
        artist_from_folder=not main_artists and folder_artist is not None,
        filenames=tuple(Path(path).name for path in paths),
        tracks=tuple(
            TrackToMatch(
                title=tracks[path].title or Path(path).stem,
                duration=tracks[path].duration,
                disc_number=tracks[path].disc,
                track_number=tracks[path].track,
            )
            for path in paths
        ),
    )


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
        # sync only: the files the sync processes and those it still processes, the reads
        # shared with their processing and the folders already read
        self._synced: frozenset[str] = frozenset()
        self._pending: set[str] = set()
        self._reads: dict[str, asyncio.Task[AudioTags]] | None = None
        self._folders: OrderedDict[str, asyncio.Task[_Folder]] = OrderedDict()
        # sync only: the albums the processed files of a folder name now, and the cache entry
        # of a folder as it was before the sync read the folder
        self._albums_now: dict[str, set[str]] = {}
        self._before: dict[str, dict[str, object]] = {}
        # sync only: the MusicBrainz release of each folder asked for, the folders whose
        # release is another one than before, and whether MusicBrainz failed to answer
        self._releases: dict[str, asyncio.Task[FolderRelease | None]] = {}
        self._changed_releases: set[str] = set()
        self._musicbrainz_failed = False

    def start_sync(self, pending: set[str]) -> None:
        """
        Share the tag reads of a sync between the files and the summaries of their folders.

        :param pending: The relative paths of the audio files the sync processes.
        """
        self._synced = frozenset(pending)
        self._pending = pending
        self._reads = {}
        self._folders.clear()

    def end_sync(self) -> None:
        """Drop what the sync kept in memory."""
        for task in (
            *(self._reads or {}).values(),
            *self._folders.values(),
            *self._releases.values(),
        ):
            task.cancel()
        self._synced = frozenset()
        self._pending = set()
        self._reads = None
        self._folders.clear()
        self._albums_now.clear()
        self._before.clear()
        self._releases.clear()
        self._changed_releases.clear()
        self._musicbrainz_failed = False

    async def read_tags(self, item: FileSystemItem) -> AudioTags:
        """
        Return the tags of an audio file, read once per sync.

        :param item: The audio file.
        """
        if self._reads is None:
            return await self._provider._parse_tags(item)
        if not (task := self._reads.get(item.relative_path)):
            task = asyncio.create_task(self._provider._parse_tags(item))
            if item.relative_path in self._pending and len(self._reads) < MAX_TAGS_READ_AHEAD:
                self._reads[item.relative_path] = task
        tags = await task
        if item.relative_path in self._synced:
            albums = self._albums_now.setdefault(item.relative_parent_path, set())
            if tags.album:
                albums.add(tags.album)
        return tags

    def processed(self, path: str) -> None:
        """
        Drop the tags a sync kept for a file that is processed.

        :param path: The relative path of the file.
        """
        if self._reads is not None:
            self._reads.pop(path, None)
        self._pending.discard(path)

    async def track_fields(self, item: FileSystemItem, tags: AudioTags) -> TrackFields:
        """
        Return the title, artists, disc and track of a music file, its gaps filled from its name.

        :param item: The audio file.
        :param tags: The tags of the file.
        """
        fields = TrackFields.from_tags(tags)
        if not fields.has_gaps:
            return fields
        if reads_alone(own_name := _name(item)):
            # no number for the other files of the folder to confirm, so no folder to read
            return fields.filled_from(read_file_names({"": own_name})[""])
        folder = await self._folder(item.relative_parent_path)
        names = folder.names
        if folder.tracks.get(item.relative_path) != TrackSummary.from_tags(
            tags, item.relative_parent_path
        ):
            # the folder was read before this version of the file
            names = await asyncio.to_thread(
                read_file_names,
                {
                    **{path: _name(file) for path, file in folder.files.items() if path in names},
                    item.relative_path: own_name,
                },
            )
        name = names.get(item.relative_path)
        return fields.filled_from(name) if name else fields

    async def album_file(self, item: FileSystemItem) -> tuple[FileSystemItem, AudioTags] | None:
        """
        Return the file a music file without an album tag takes its album from, with its tags.

        That is the file of its folder that `folder_album_file` gives, if any.

        :param item: The audio file.
        """
        if not (folder_path := item.relative_parent_path):
            # the root folder is never an album folder
            return None
        if self._reads is None and not await self._may_give_album(folder_path):
            return None
        folder = await self._folder(folder_path)
        if (path := folder.album_file) is None or path == item.relative_path:
            return None
        if folder.album_tags is None:
            try:
                folder.album_tags = await self.read_tags(folder.files[path])
            except (MusicAssistantError, OSError) as err:
                self._provider.logger.debug(
                    "Skipping %s for the album of its folder: %s", path, err
                )
                return None
        return folder.files[path], folder.album_tags

    async def folder_release(self, folder: str) -> FolderRelease | None:
        """
        Return the MusicBrainz release whose whole track list is the files of a folder, if any.

        Only a folder `release_question` asks about can have one. The outcome is kept while the
        question of the folder stays the same. During a sync, MusicBrainz is asked when there is
        no such outcome and online metadata is enabled; outside a sync, only a kept outcome counts.

        :param folder: The relative path of the folder.
        """
        if not folder:
            return None
        if self._reads is None:
            return await self._kept_release(folder)
        if not (task := self._releases.get(folder)):
            task = asyncio.create_task(self._settle_release(folder))
            self._releases[folder] = task
        return await asyncio.shield(task)

    async def album_artist_for(
        self, track_path: str, track: TrackSummary, folder: str, include_subfolders: bool
    ) -> AlbumArtistChoice:
        """
        Return the album artist of a file without that tag, from all tracks of its album.

        :param track_path: The relative path of the file.
        :param track: The summary of the file, with what its name adds to its tags.
        :param folder: The album folder, or the folder of the file when no album folder is known.
        :param include_subfolders: Count the files in the subfolders (discs) of the folder too.
        """
        key = track.album_key
        album_tracks = {
            path: summary
            for path, summary in (await self._summaries(folder, include_subfolders)).items()
            if summary.album_key == key
        }
        album_tracks[track_path] = track
        return choose_album_artist(track, album_tracks.values())

    async def files_to_read_again(self, removed: set[str]) -> list[FileSystemItem]:
        """
        Return the files whose album artist, album or name fields may change with this sync.

        These are the files without an album artist tag that name the album an added, changed
        or removed file named before or names now, in the folder of that file and in the other
        folders of its album, and the files without an album tag that take that album from their
        folder. In the folder of that file, also the files with gaps in their tags whose names now
        say something else, as the names of a folder are judged together, and the files without
        an album tag whose folder gives another album now. Only a folder read before holds such
        files.

        Also all files of a folder whose MusicBrainz release is another one now (see
        `folder_release`), which this asks for the folders of library tracks without an album
        that have no outcome yet.

        :param removed: The relative paths of the audio files this sync found removed.
        """
        files: dict[str, FileSystemItem] = {}
        folders = self._albums_now.keys() | {os.path.dirname(path) for path in removed}
        for folder in folders:
            await asyncio.sleep(0)
            before = await self._summaries_before(folder)
            albums = self._albums_now.get(folder, set()) | {
                summary.album
                for path, summary in before.items()
                if summary.album and (path in self._synced or path in removed)
            }
            keys = {album_key(album) for album in albums}
            changed = await self._names_changed(folder, before, removed)
            if albums:
                changed |= await self._folder_album_changed(folder, before)
            for album_folder in await self._album_folders(folder, albums):
                summaries = (
                    before if album_folder == folder else await self._summaries_before(album_folder)
                )
                folder_album = (
                    await asyncio.to_thread(_folder_album_key, summaries) if keys else None
                )
                if paths := {
                    path
                    for path, summary in summaries.items()
                    if (
                        (not summary.has_album_artist and summary.album_key in keys)
                        or (summary.album is None and folder_album in keys)
                        or (album_folder == folder and path in changed)
                    )
                    and path not in self._synced
                    and path not in removed
                }:
                    read_folder = await self._folder(album_folder)
                    files.update(
                        (path, read_folder.files[path])
                        for path in paths
                        if path in read_folder.files
                    )
        for folder in await self._folders_to_settle(folders, removed):
            # the folder may be gone with its files
            with suppress(MusicAssistantError, OSError):
                await self.folder_release(folder)
        for folder in sorted(self._changed_releases):
            await asyncio.sleep(0)
            files.update(
                (path, item)
                for path, item in (await self._folder(folder)).files.items()
                if path not in self._synced and path not in removed
            )
        return list(files.values())

    async def _names_changed(
        self, folder: str, before: dict[str, TrackSummary], removed: set[str]
    ) -> set[str]:
        """Return the files of a folder whose names say something else than before this sync."""
        earlier = {path for path, summary in before.items() if summary.has_gaps}
        # the names are judged among the files with gaps: a file with all its tags that came or
        # changed does not count, and one with gaps had its folder read when it was processed
        if not earlier or not (
            folder in self._folders or any(p in self._synced or p in removed for p in earlier)
        ):
            return set()
        names_before = await asyncio.to_thread(
            read_file_names, {path: Path(path).stem for path in earlier}
        )
        names_now = (await self._folder(folder)).names
        return {path for path, name in names_before.items() if names_now.get(path) != name}

    async def _folder_album_changed(self, folder: str, before: dict[str, TrackSummary]) -> set[str]:
        """Return the files of a folder without an album tag, when it gives another album now."""
        if not any(summary.album is None for summary in before.values()):
            return set()
        album_before = await asyncio.to_thread(_folder_album_key, before)
        album_now = await asyncio.to_thread(_folder_album_key, (await self._folder(folder)).tracks)
        if album_before == album_now:
            return set()
        return {path for path, summary in before.items() if summary.album is None}

    async def _may_give_album(self, folder: str) -> bool:
        """Return whether a folder may give an album, as its cache entry tells outside a sync."""
        # a folder of thousands of loose files is only read in full when it may give an album;
        # a folder that gives one since its last read gives it to its files in the next sync
        stored = await self._cached_entry(folder)
        return (
            not stored or await asyncio.to_thread(_album_file_of_entry, folder, stored) is not None
        )

    async def _kept_release(self, folder: str) -> FolderRelease | None:
        """Return the release kept for a folder, when its question is still the same."""
        stored = await self._stored_outcome(folder)
        if stored is None or stored.release is None:
            # a folder without a release is not read, it may hold thousands of loose files
            return None
        question = await self._question(folder)
        return stored.release if question and question.fingerprint == stored.question else None

    async def _settle_release(self, folder: str) -> FolderRelease | None:
        """Return the release of a folder in a sync, asking MusicBrainz for a new question."""
        stored = await self._stored_outcome(folder)
        if (stored is None or stored.question is None) and self._musicbrainz() is None:
            # no answer to keep and nobody to ask, so the folder is not even read
            return None
        question = await self._question(folder)
        fingerprint = question.fingerprint if question else NO_QUESTION
        # reading all files again asks again for a folder MusicBrainz had no release for
        ask_again = self._provider._reread_all_files and question is not None
        if (
            stored is not None
            and stored.question == fingerprint
            and (stored.release is not None or not ask_again)
        ):
            return stored.release
        release: FolderRelease | None = None
        if question:
            if (musicbrainz := self._musicbrainz()) is None:
                await self._unsettle(folder, stored)
                return None
            try:
                release = await self._ask_musicbrainz(musicbrainz, question)
            except MUSICBRAINZ_ERRORS as err:
                if not self._musicbrainz_failed:
                    self._provider.logger.info(
                        "MusicBrainz cannot be asked for albums without album tags "
                        "until the next sync: %s",
                        err,
                    )
                self._musicbrainz_failed = True
                await self._unsettle(folder, stored)
                return None
            if release:
                self._provider.logger.debug(
                    "The files of %s are the MusicBrainz release %s by %s",
                    folder,
                    release.album,
                    ", ".join(artist.name for artist in release.artists),
                )
            else:
                self._provider.logger.debug("The files of %s are no MusicBrainz release", folder)
        before = stored.release if stored else None
        # files read while the folder could not be asked lack the release the others kept
        unsettled = stored is not None and stored.question is None
        if release != before or (unsettled and (release or before)):
            self._changed_releases.add(folder)
        await self._store_outcome(folder, fingerprint, release)
        return release

    async def _question(self, folder: str) -> ReleaseQuestion | None:
        """Return what to ask MusicBrainz for a folder, None when it is no candidate."""
        read = await self._folder(folder)
        # the tracks of a CUE sheet have their album, and an unreadable file may be any track
        if read.has_cue_sheet or read.has_unreadable_files:
            return None
        return await asyncio.to_thread(release_question, folder, read.filled)

    def _musicbrainz(self) -> MusicbrainzProvider | None:
        """Return MusicBrainz, when it may be asked in this sync."""
        metadata = self._provider.mass.metadata
        if self._musicbrainz_failed or not metadata.config.get_value(CONF_ENABLE_ONLINE_METADATA):
            return None
        return metadata.musicbrainz

    async def _ask_musicbrainz(
        self, musicbrainz: MusicbrainzProvider, question: ReleaseQuestion
    ) -> FolderRelease | None:
        """Return the release MusicBrainz has for a question, asking twice at most."""
        # a sync is background work, whoever started it
        with request_priority(RequestPriority.LOW):
            match = await musicbrainz.resolve_release_by_tracks(
                question.album, question.artist, question.tracks
            )
            if match is None and question.artist_from_folder:
                match = await musicbrainz.resolve_release_by_tracks(
                    question.album, None, question.tracks
                )
        return FolderRelease.from_match(match, question.filenames) if match else None

    async def _folders_to_settle(self, folders: set[str], removed: set[str]) -> set[str]:
        """
        Return the folders whose release may have changed with this sync but was not asked for.

        These are the folders with a release a file came to, changed in or went from, the
        folders with any outcome a file went from (the rest may be a release now), and, while
        MusicBrainz may be asked, the folders of library tracks without an album that have no
        current outcome and the folders whose kept release is not answered yet.
        """
        removed_folders = {os.path.dirname(path) for path in removed}
        without_album: set[str] = set()
        unanswered: set[str] = set()
        if self._musicbrainz():
            without_album = await self._provider._folders_without_album()
            unanswered = await self._folders_with_unanswered_release()
        to_settle: set[str] = unanswered - self._releases.keys() - {""}
        for folder in (folders | without_album) - self._releases.keys() - {""}:
            await asyncio.sleep(0)
            stored = await self._stored_outcome(folder)
            if (
                (folder in without_album and (stored is None or stored.question is None))
                or (stored is not None and stored.release is not None and folder in folders)
                or (stored is not None and folder in removed_folders)
            ):
                to_settle.add(folder)
        return to_settle

    async def _folders_with_unanswered_release(self) -> set[str]:
        """Return the folders whose kept release MusicBrainz is still to be asked for again."""
        provider = self._provider
        stored = await provider.cache.get_all(
            provider=provider.instance_id, category=CACHE_CATEGORY_FOLDER_RELEASES
        )
        return await asyncio.to_thread(_folders_with_unanswered_release, stored)

    async def _stored_outcome(self, folder: str) -> _StoredOutcome | None:
        """Return the outcome stored for a folder, None when there is none or it is unreadable."""
        provider = self._provider
        stored = await provider.cache.get(
            folder,
            provider=provider.instance_id,
            category=CACHE_CATEGORY_FOLDER_RELEASES,
            allow_bypass=False,
        )
        return _outcome_from_cache(stored)

    async def _store_outcome(
        self, folder: str, question: str | None, release: FolderRelease | None
    ) -> None:
        """Store the outcome of a folder with the question it answers, None for no question."""
        provider = self._provider
        await provider.cache.set(
            folder,
            {"question": question, "release": release.to_dict() if release else None},
            expiration=FOLDER_RELEASES_CACHE_EXPIRATION,
            provider=provider.instance_id,
            category=CACHE_CATEGORY_FOLDER_RELEASES,
        )

    async def _unsettle(self, folder: str, stored: _StoredOutcome | None) -> None:
        """Mark the stored outcome of a folder whose question changed as not answered yet."""
        # nothing is stored without an answer, but the outcome its files had is kept, so a
        # later answer can tell whether they must be read again
        if stored is not None and stored.question is not None:
            await self._store_outcome(folder, None, stored.release)

    async def _summaries(self, folder: str, include_subfolders: bool) -> dict[str, TrackSummary]:
        """Return the summaries of the audio files of a folder, and of its subfolders if asked."""
        top = await self._folder(folder)
        if not include_subfolders:
            return top.filled
        summaries = dict(top.filled)
        for subfolder in top.subfolders:
            summaries.update((await self._folder(subfolder)).filled)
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
        stored = await self._cached_entry(folder)
        result = _Folder()
        to_read: list[FileSystemItem] = []
        has_unsynced_files = False
        for item in await provider._scandir(folder):
            await asyncio.sleep(0)
            if item.is_dir:
                result.subfolders.append(item.relative_path)
                continue
            if item.ext not in TRACK_EXTENSIONS:
                result.has_cue_sheet = result.has_cue_sheet or item.ext in CUE_EXTENSIONS
                continue
            has_unsynced_files = has_unsynced_files or item.relative_path not in self._synced
            entry = stored.get(item.filename)
            # an entry starts with the checksum of the file it was read from
            if (
                isinstance(entry, list)
                and entry[:1] == [item.checksum]
                and (summary := _from_cache(entry, folder)) is not None
            ):
                result.add(item, summary)
            else:
                to_read.append(item)
        if self._reads is not None:
            # only a folder with files this sync does not process can have files to read again
            self._before.setdefault(folder, stored if has_unsynced_files else {})
        if to_read:
            await asyncio.gather(*(self._read_into(item, result) for item in to_read))
        await result.read_names()
        result.album_file = await asyncio.to_thread(folder_album_file, result.tracks)
        if to_read or len(result.entries) != len(stored):
            await provider.cache.set(
                _cache_key(folder),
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
                result.has_unreadable_files = True
                return
        result.add(item, TrackSummary.from_tags(tags, item.relative_parent_path))

    async def _summaries_before(self, folder: str) -> dict[str, TrackSummary]:
        """Return the summaries of the files of a folder as they were before this sync."""
        stored = self._before.get(folder)
        if stored is None:
            stored = await self._cached_entry(folder)
        return {
            os.path.join(folder, filename): summary
            for filename, entry in stored.items()
            if (summary := _from_cache(entry, folder)) is not None
        }

    async def _album_folders(self, folder: str, albums: set[str]) -> set[str]:
        """Return a folder and the other folders of the albums its files name."""
        folders = {folder}
        for album in albums:
            if (album_folder := get_album_dir(folder, album)) is None:
                continue
            folders.add(album_folder)
            # the album folder may be gone with its files
            with suppress(MusicAssistantError, OSError):
                folders.update(
                    item.relative_path
                    for item in await self._provider._scandir(album_folder)
                    if item.is_dir
                )
        return folders

    async def _cached_entry(self, folder: str) -> dict[str, object]:
        """Return the cache entry of a folder, empty when there is none."""
        provider = self._provider
        # the checksum per file keeps the entry valid, also for a forced refresh
        stored = await provider.cache.get(
            _cache_key(folder),
            provider=provider.instance_id,
            category=CACHE_CATEGORY_TRACK_SUMMARIES,
            allow_bypass=False,
        )
        return stored if isinstance(stored, dict) else {}


@dataclass(slots=True)
class _Folder:
    """The audio files of a folder that were read, and its subfolders."""

    # summary (what the tags say) and file per relative path
    tracks: dict[str, TrackSummary] = field(default_factory=dict)
    files: dict[str, FileSystemItem] = field(default_factory=dict)
    # cache entry per filename
    entries: dict[str, list[object]] = field(default_factory=dict)
    subfolders: list[str] = field(default_factory=list)
    # what the names of the files with gaps in their tags say, and the summaries filled from it
    names: dict[str, NameFields] = field(default_factory=dict)
    filled: dict[str, TrackSummary] = field(default_factory=dict)
    # the file whose album the files without an album tag take, and its tags once read
    album_file: str | None = None
    album_tags: AudioTags | None = None
    has_cue_sheet: bool = False
    has_unreadable_files: bool = False

    def add(self, item: FileSystemItem, summary: TrackSummary) -> None:
        """Add the summary of an audio file of the folder."""
        self.tracks[item.relative_path] = summary
        self.files[item.relative_path] = item
        self.entries[item.filename] = [
            item.checksum,
            summary.album,
            summary.main_artist,
            summary.disc,
            summary.track,
            summary.compilation,
            summary.has_album_artist,
            summary.title,
            summary.duration,
        ]

    async def read_names(self) -> None:
        """Read the names of the files with gaps in their tags, once all files are added."""
        # a folder can hold thousands of loose files
        self.names, self.filled = await asyncio.to_thread(_read_names, self.tracks, self.files)


@dataclass(frozen=True, slots=True)
class _StoredOutcome:
    """The MusicBrainz release stored for a folder, with the question it answers."""

    # None while the folder changed and could not be asked yet
    question: str | None
    release: FolderRelease | None


def _outcome_from_cache(stored: object) -> _StoredOutcome | None:
    """Return the outcome of a folder as stored in the cache, None when it is unreadable."""
    if not isinstance(stored, dict) or not isinstance(
        question := stored.get("question"), str | None
    ):
        return None
    if (release_data := stored.get("release")) is None:
        return _StoredOutcome(question, None)
    if (release := FolderRelease.from_cache(release_data)) is None:
        return None
    # the release is kept until MusicBrainz is asked again for what its files lack
    return _StoredOutcome(None if release.outdated else question, release)


def _folders_with_unanswered_release(outcomes: Mapping[str, object]) -> set[str]:
    """Return the folders of the stored outcomes with a release that is not answered yet."""
    return {
        folder
        for folder, stored in outcomes.items()
        if (outcome := _outcome_from_cache(stored)) is not None
        and outcome.question is None
        and outcome.release is not None
    }


def _from_cache(entry: object, folder: str) -> TrackSummary | None:
    """Return the summary of a cache entry of a file in a folder, or None when unreadable."""
    # an entry of another layout is read again from its file
    if not isinstance(entry, list) or len(entry) != 9:
        return None
    _, album, main_artist, disc, track, compilation, has_album_artist, title, duration = entry
    return TrackSummary(
        album=album if isinstance(album, str) else None,
        main_artist=main_artist if isinstance(main_artist, str) else None,
        disc=disc if isinstance(disc, int) else None,
        track=track if isinstance(track, int) else None,
        compilation=compilation is True,
        has_album_artist=has_album_artist is True,
        title=title if isinstance(title, str) else None,
        folder=folder,
        duration=(
            duration
            if isinstance(duration, int | float) and not isinstance(duration, bool)
            else None
        ),
    )


def _name(item: FileSystemItem) -> str:
    """Return the name of a file without its extension."""
    return Path(item.filename).stem


def _read_names(
    tracks: dict[str, TrackSummary], files: dict[str, FileSystemItem]
) -> tuple[dict[str, NameFields], dict[str, TrackSummary]]:
    """Return what the names of the files with gaps say, and the summaries filled from it."""
    names = read_file_names(
        {path: _name(files[path]) for path, summary in tracks.items() if summary.has_gaps}
    )
    filled = {
        path: summary.filled_from(name) if (name := names.get(path)) else summary
        for path, summary in tracks.items()
    }
    return names, filled


def _album_file_of_entry(folder: str, stored: dict[str, object]) -> str | None:
    """Return the file whose album the files of a folder take, as its cache entry tells."""
    return folder_album_file(
        {
            os.path.join(folder, filename): summary
            for filename, entry in stored.items()
            if (summary := _from_cache(entry, folder)) is not None
        }
    )


def _folder_album_key(tracks: Mapping[str, TrackSummary]) -> str | None:
    """Return the album the files of a folder without an album tag take, as compared."""
    return tracks[path].album_key if (path := folder_album_file(tracks)) else None


def _main_artist(artists: tuple[str, ...]) -> str | None:
    """Return the first artist, as the tags split it from featured artists."""
    return artists[0] if artists and artists[0] != UNKNOWN_ARTIST else None


def _cache_key(folder: str) -> str:
    """Return the cache key of a folder, which for the root folder is not empty."""
    return folder or "."


def _various_artists(reason: str) -> AlbumArtistChoice:
    """Return Various Artists as the album artist, for the given reason."""
    return AlbumArtistChoice(VARIOUS_ARTISTS_NAME, reason, various_artists=True)


def _artists_share_a_position(album_tracks: list[TrackSummary]) -> bool:
    """Return whether tracks of different artists hold the same disc and track number."""
    artist_at: dict[tuple[int | str, int], str] = {}
    for item in album_tracks:
        if not item.track or not item.main_artist:
            continue
        # without a disc tag, a disc is told apart by its own folder
        disc = item.disc if item.disc is not None else item.folder
        other = artist_at.setdefault((disc, item.track), item.main_artist)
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
