"""The MusicBrainz release the music files of an album in a folder are, and what it fills in."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from mashumaro import DataClassDictMixin
from mashumaro.exceptions import InvalidFieldValue, MissingField

from music_assistant.helpers.compare import compare_strings

from .file_names import TrackFields

if TYPE_CHECKING:
    from collections.abc import Sequence

    from music_assistant.helpers.tags import AudioTags
    from music_assistant.providers.musicbrainz.models import MusicBrainzArtistCredit
    from music_assistant.providers.musicbrainz.provider import ReleaseMatch, ReleaseTrack


@dataclass(frozen=True)
class ReleaseArtist(DataClassDictMixin):
    """An artist the release is credited to."""

    name: str
    mbid: str
    sort_name: str


@dataclass(frozen=True)
class CreditedArtist(ReleaseArtist):
    """An artist a release track is credited to, with the credit as MusicBrainz writes it."""

    credited_name: str
    join_phrase: str


@dataclass(frozen=True)
class ReleaseFile(DataClassDictMixin):
    """The track of the release a file of the folder is."""

    disc: int
    track: int | None
    recording_id: str | None
    # None in a release stored without the titles and artists of its files
    title: str | None = None
    artists: list[CreditedArtist] = field(default_factory=list)
    # only when no other edition fits the files as well
    release_track_id: str | None = None

    @classmethod
    def from_release_track(cls, release_track: ReleaseTrack, edition_certain: bool) -> ReleaseFile:
        """
        Return what a file takes from the release track MusicBrainz paired it with.

        :param release_track: The release track and the position of its medium.
        :param edition_certain: Whether no other edition of the release fits the files as well.
        """
        track = release_track.track
        recording = track.recording
        return cls(
            disc=release_track.medium_position,
            track=track.position,
            recording_id=recording.id if recording else None,
            title=track.title,
            artists=_credited_artists(
                track.artist_credit or (recording.artist_credit if recording else [])
            ),
            release_track_id=track.id if edition_certain else None,
        )

    def track_artists(
        self, tag_artists: Sequence[str], artist_tag: str | None
    ) -> tuple[str, ...] | None:
        """
        Return the track artists of the file, one for each credited artist, if its tags allow.

        That is the own names of the credited artists for a file without artist tag or with the
        credit written as one text, the names of the tag when it names the credited artists one
        by one, and None for a tag that says something else.

        :param tag_artists: The track artists the tags of the file hold.
        :param artist_tag: The artist tag of the file as one text, if any.
        """
        own_names = tuple(artist.name for artist in self.artists)
        if not tag_artists:
            return own_names
        if len(tag_artists) == len(self.artists) and all(
            compare_strings(name, artist.credited_name) or compare_strings(name, artist.name)
            for name, artist in zip(tag_artists, self.artists, strict=True)
        ):
            return tuple(tag_artists)
        credit = "".join(f"{artist.credited_name}{artist.join_phrase}" for artist in self.artists)
        own_credit = "".join(f"{artist.name}{artist.join_phrase}" for artist in self.artists)
        if artist_tag and (
            compare_strings(artist_tag, credit) or compare_strings(artist_tag, own_credit)
        ):
            return own_names
        return None


@dataclass(frozen=True)
class FolderRelease(DataClassDictMixin):
    """The MusicBrainz release whose whole track list is the files of an album in a folder."""

    album: str
    artists: list[ReleaseArtist]
    release_group_id: str | None
    # the release itself and its date only when no other edition fits the files as well
    release_id: str | None
    release_date: str | None
    first_release_date: str | None
    # the release track of each file, by its path in the album folder (`CD1/01.flac`)
    files: dict[str, ReleaseFile]

    @classmethod
    def from_match(cls, match: ReleaseMatch, filenames: Sequence[str]) -> FolderRelease:
        """
        Return what the files of an album take from the release MusicBrainz matched them to.

        :param match: The release and the release track of each file.
        :param filenames: The paths of the files in their album folder, in the order of the
            tracks of the match.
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
                filename: ReleaseFile.from_release_track(release_track, match.edition_certain)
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

    @property
    def outdated(self) -> bool:
        """Return whether the release is stored without the titles and artists of its files."""
        return any(release_file.title is None for release_file in self.files.values())

    def fill(
        self, filename: str, tags: AudioTags, fields: TrackFields, album_from_folder: bool = False
    ) -> tuple[AudioTags, TrackFields]:
        """
        Return the tags and fields of a file with what they lack taken from the release.

        The album, its year, album artists and MusicBrainz ids, and the title, disc number, track
        number, recording id and release track id of the file, each only where the file has none.
        The track artists of a file without MusicBrainz artist ids become the credited artists
        with their ids, unless its artist tag names other artists than the credit.

        :param filename: The path of the file in its album folder, its name for a file directly
            in it.
        :param tags: The tags of the file.
        :param fields: The title, artists, disc and track of the file, from its tags and name.
        :param album_from_folder: Whether the file takes its album from another file of its
            folder, so the release gives it no album.
        """
        own = self.files.get(filename)
        added: dict[str, Any] = {}
        if not tags.album and not album_from_folder:
            added["album"] = self.album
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
        if own is None:
            return replace(tags, tags={**tags.tags, **added}), fields
        if own.recording_id and not tags.musicbrainz_recordingid:
            added["musicbrainzrecordingid"] = own.recording_id
        if own.release_track_id and not tags.musicbrainz_releasetrackid:
            added["musicbrainzreleasetrackid"] = own.release_track_id
        # anything fields hold beyond the tags themselves came from the file name
        tagged = TrackFields.from_tags(tags)
        artist_tag = tags.tags.get("artist")
        artists = fields.artists
        if (
            own.artists
            and not tags.musicbrainz_artistids
            and (
                credited := own.track_artists(
                    tagged.artists, artist_tag if isinstance(artist_tag, str) else None
                )
            )
        ):
            artists = credited
            added["musicbrainzartistid"] = [artist.mbid for artist in own.artists]
            # sort names of the tags only count when there is one for each artist
            if len(tags.artist_sort_names) != len(own.artists):
                added["artistsort"] = [artist.sort_name for artist in own.artists]
        return replace(tags, tags={**tags.tags, **added}), TrackFields(
            title=fields.title if tagged.title else (own.title or fields.title),
            artists=artists,
            disc=fields.disc if fields.disc is not None else own.disc,
            track=fields.track if fields.track is not None else own.track,
        )


def _credited_artists(artist_credit: Sequence[MusicBrainzArtistCredit]) -> list[CreditedArtist]:
    """Return the artists of a MusicBrainz artist credit, in the order of the credit."""
    return [
        CreditedArtist(
            name=credit.artist.name,
            mbid=credit.artist.id,
            sort_name=credit.artist.sort_name,
            credited_name=credit.name,
            join_phrase=credit.joinphrase,
        )
        for credit in artist_credit
    ]
