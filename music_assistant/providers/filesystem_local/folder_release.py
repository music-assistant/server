"""The MusicBrainz release a folder of music files without album tags is, and what it fills in."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from mashumaro import DataClassDictMixin
from mashumaro.exceptions import InvalidFieldValue, MissingField

from .file_names import TrackFields

if TYPE_CHECKING:
    from collections.abc import Sequence

    from music_assistant.helpers.tags import AudioTags
    from music_assistant.providers.musicbrainz.provider import ReleaseMatch


@dataclass(frozen=True)
class ReleaseArtist(DataClassDictMixin):
    """An artist the release is credited to."""

    name: str
    mbid: str
    sort_name: str


@dataclass(frozen=True)
class ReleaseFile(DataClassDictMixin):
    """The track of the release a file of the folder is."""

    disc: int
    track: int | None
    recording_id: str | None


@dataclass(frozen=True)
class FolderRelease(DataClassDictMixin):
    """The MusicBrainz release whose whole track list is the files of a folder."""

    album: str
    artists: list[ReleaseArtist]
    release_group_id: str | None
    # the release itself and its date only when no other edition fits the files as well
    release_id: str | None
    release_date: str | None
    first_release_date: str | None
    # the release track of each file, by file name
    files: dict[str, ReleaseFile]

    @classmethod
    def from_match(cls, match: ReleaseMatch, filenames: Sequence[str]) -> FolderRelease:
        """
        Return what the files of a folder take from the release MusicBrainz matched them to.

        :param match: The release and the release track of each file.
        :param filenames: The names of the files, in the order of the tracks of the match.
        """
        release = match.release
        group = release.release_group
        return cls(
            album=release.title,
            artists=[
                ReleaseArtist(credit.artist.name, credit.artist.id, credit.artist.sort_name)
                for credit in release.artist_credit
            ],
            release_group_id=group.id if group else None,
            release_id=release.id if match.edition_certain else None,
            release_date=release.date if match.edition_certain else None,
            first_release_date=group.first_release_date if group else None,
            files={
                filename: ReleaseFile(
                    disc=release_track.medium_position,
                    track=release_track.track.position,
                    recording_id=(
                        release_track.track.recording.id if release_track.track.recording else None
                    ),
                )
                for filename, release_track in zip(filenames, match.tracks, strict=True)
            },
        )

    @classmethod
    def from_cache(cls, data: object) -> FolderRelease | None:
        """
        Return the release as stored in the cache, or None when the data cannot be read.

        :param data: The stored form of the release.
        """
        if not isinstance(data, dict):
            return None
        try:
            return cls.from_dict(data)
        except MissingField, InvalidFieldValue, TypeError, ValueError:
            return None

    def fill(
        self, filename: str, tags: AudioTags, fields: TrackFields
    ) -> tuple[AudioTags, TrackFields]:
        """
        Return the tags and fields of a file with what they lack taken from the release.

        The album, its year, album artists and MusicBrainz ids, and the disc number, track
        number and recording id of the file, each only where the file has none.

        :param filename: The name of the file.
        :param tags: The tags of the file.
        :param fields: The title, artists, disc and track of the file, from its tags and name.
        """
        own = self.files.get(filename)
        added: dict[str, Any] = {"album": self.album}
        if self.artists and not tags.album_artists:
            names = [artist.name for artist in self.artists]
            added["albumartists" if len(names) > 1 else "albumartist"] = (
                names if len(names) > 1 else names[0]
            )
            if not tags.musicbrainz_albumartistids:
                added["musicbrainzalbumartistid"] = [artist.mbid for artist in self.artists]
            if not tags.album_artist_sort_names:
                added["albumartistsort"] = [artist.sort_name for artist in self.artists]
        if self.release_group_id and not tags.musicbrainz_releasegroupid:
            added["musicbrainzreleasegroupid"] = self.release_group_id
        if self.release_id and not tags.musicbrainz_albumid:
            added["musicbrainzreleaseid"] = self.release_id
        if tags.year is None:
            # the album year is the date of the release, else the first release of the album
            if self.release_date:
                added["date"] = self.release_date
            if self.first_release_date:
                added["originaldate"] = self.first_release_date
        if own and own.recording_id and not tags.musicbrainz_recordingid:
            added["musicbrainzrecordingid"] = own.recording_id
        filled_tags = replace(tags, tags={**tags.tags, **added})
        if own is None:
            return filled_tags, fields
        return filled_tags, TrackFields(
            title=fields.title,
            artists=fields.artists,
            disc=fields.disc if fields.disc is not None else own.disc,
            track=fields.track if fields.track is not None else own.track,
        )
