"""
Work out the title, artist and track number of music files from their names, where tags are missing.

The files of a folder are each other's witness: a track number is only read from the names when
the names of all files of the folder with gaps in their tags carry one in the same position.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Final

from music_assistant.constants import UNKNOWN_ARTIST
from music_assistant.helpers.tags import split_artists, track_from_file_name
from music_assistant.helpers.util import parse_title_and_version

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from music_assistant.helpers.tags import AudioTags

# a number that could as well start a name ("50 Cent - …", "311 - …") may lie this far above the
# number of files of the folder to pass for a track number
MAX_TRACK_ABOVE_FILE_COUNT: Final[int] = 10

# the separator after a leading number; a plain space only counts after a number of two digits
_SEPARATOR: Final[str] = r"(?P<separator>\s*-\s*|\.\s*|_|\s+)"
_DISC_AND_TRACK_AT_START: Final = re.compile(
    rf"^(?P<disc>\d{{1,2}})-(?P<track>\d{{2,3}}){_SEPARATOR}(?P<rest>\S.*)$"
)
_TRACK_AT_START: Final = re.compile(rf"^(?P<track>\d{{1,3}}){_SEPARATOR}(?P<rest>\S.*)$")
_TRACK_AT_END: Final = re.compile(r"^(?P<rest>.*\S)(?P<separator>\s+)(?P<track>\d{1,3})$")
_ARTIST_SEPARATOR: Final[str] = " - "


@dataclass(frozen=True, slots=True)
class NameFields:
    """What the name of a music file says about its track."""

    title: str
    artist: str | None = None
    disc: int | None = None
    track: int | None = None

    @property
    def artists(self) -> tuple[str, ...]:
        """Return the artists the name holds, split from featured artists."""
        return split_artists(self.artist) if self.artist else ()


@dataclass(frozen=True, slots=True)
class TrackFields:
    """The title, artists, disc and track number of a music file."""

    title: str | None
    artists: tuple[str, ...]
    disc: int | None
    track: int | None

    @classmethod
    def from_tags(cls, tags: AudioTags) -> TrackFields:
        """
        Return what the tags of a file hold, without what the tag reader takes from its name.

        :param tags: The tags of the file.
        """
        present = tags.tags
        return cls(
            # without the tag itself, these properties fall back to the name of the file
            title=tags.title if present.get("title") else None,
            artists=tags.artists if present.get("artists") or present.get("artist") else (),
            disc=tags.disc,
            track=tags.track if present.get("track") else None,
        )

    @property
    def has_gaps(self) -> bool:
        """Return whether the title, the artist or the track number is missing."""
        return self.title is None or not self.artists or self.track is None

    def filled_from(self, name: NameFields) -> TrackFields:
        """
        Return these fields with the missing ones taken from the name of the file.

        :param name: What the name of the file says.
        """
        return TrackFields(
            title=self.title if self.title is not None else name.title,
            artists=self.artists or name.artists,
            disc=self.disc if self.disc is not None else name.disc,
            track=self.track if self.track is not None else name.track,
        )


def read_file_names(names: Mapping[str, str]) -> dict[str, NameFields]:
    """
    Return what the names of the files of one folder say, judged together.

    A number at the start of the names (or else at their end) is a track number when all names
    carry one there and no number occurs twice on a disc. A number of three digits or with only
    a space behind it must also fit the number of files. After a leading track number,
    "Artist - Title" is only split when several names hold the separator and their titles
    differ. Without one, each "Artist - Title" name is split on its own.

    :param names: The name of each file with gaps in its tags, without its extension, by its path.
    """
    readable = {path: _readable(name) for path, name in names.items()}
    for pattern in (_DISC_AND_TRACK_AT_START, _TRACK_AT_START):
        if numbered := _track_numbers(readable, pattern):
            fields = _artists_and_titles({path: match["rest"] for path, match in numbered.items()})
            return {
                path: replace(
                    fields[path],
                    disc=int(disc) if (disc := match.groupdict().get("disc")) else None,
                    track=int(match["track"]),
                )
                for path, match in numbered.items()
            }
    # a number at the end, such as in "Track 01", stays part of the title
    numbered = _track_numbers(readable, _TRACK_AT_END)
    return {
        path: replace(
            _artist_and_title(name), track=int(numbered[path]["track"]) if numbered else None
        )
        for path, name in readable.items()
    }


def reads_alone(name: str) -> bool:
    """
    Return whether a name says the same whatever the other files of its folder are named.

    :param name: The name of a file, without its extension.
    """
    name = _readable(name)
    return not (_TRACK_AT_START.match(name) or _TRACK_AT_END.match(name))


def named_by_earlier_rule(path: str, name: str, artists: Collection[str]) -> bool:
    """
    Return whether an earlier version named a library track from its file name alone.

    That version read the name only up to its first dot and took the part before the first
    " - " as the artist. A track it named that way may get another title, artist or track
    number when its file is read again.

    :param path: The relative path of the file of the track.
    :param name: The name of the track in the library.
    :param artists: The names of the artists of the track in the library.
    """
    file_name = Path(path).name
    name_now = Path(file_name).stem
    earlier_name = file_name.split(".")[0]
    earlier_artist, separator, rest = earlier_name.partition(_ARTIST_SEPARATOR)
    earlier_artist = earlier_artist.strip()
    if UNKNOWN_ARTIST in artists or (
        separator and earlier_artist.isdigit() and earlier_artist in artists
    ):
        return True
    earlier_title = rest.split(_ARTIST_SEPARATOR)[0].strip() if separator else earlier_name
    return name == parse_title_and_version(earlier_title)[0] and (
        # cut at a dot or at a second separator, or a track number kept in the title
        earlier_name != name_now
        or name_now.count(_ARTIST_SEPARATOR) > 1
        or (not separator and name_now[:1].isdigit())
    )


def numbered_by_earlier_rule(track_numbers: Mapping[str, Collection[int]]) -> set[str]:
    """
    Return the files whose track number an earlier version took from their name alone.

    That version took a number a name starts or ends with for the track number, whatever the
    other files of the folder were named. A file is returned when the library holds such a
    number for it that the names of its folder do not give now.

    :param track_numbers: The track numbers of each library track of a source, by its path.
    """
    folders: dict[str, dict[str, str]] = {}
    for path in track_numbers:
        folders.setdefault(os.path.dirname(path), {})[path] = Path(path).stem
    files: set[str] = set()
    for names in folders.values():
        names_now = read_file_names(names)
        for path in names:
            earlier_number = track_from_file_name(Path(path).name.split(".")[0])
            if earlier_number in track_numbers[path] and names_now[path].track != earlier_number:
                files.add(path)
    return files


def _readable(name: str) -> str:
    """Return a file name with its underscores as spaces, when it holds no space at all."""
    return name if " " in name else name.replace("_", " ")


def _track_numbers(names: Mapping[str, str], pattern: re.Pattern[str]) -> dict[str, re.Match[str]]:
    """Return the match of each name, or nothing when the names do not carry track numbers."""
    if not names:
        return {}
    matches: dict[str, re.Match[str]] = {}
    for path, name in names.items():
        match = pattern.match(name)
        # a number and a plain space are often an artist ("3 Doors Down") or a title
        if match is None or (not match["separator"].strip() and len(match["track"]) < 2):
            return {}
        matches[path] = match
    positions = {(match.groupdict().get("disc"), int(match["track"])) for match in matches.values()}
    if len(positions) < len(matches):
        return {}
    # three digits, or two with only a space behind them, could as well start a name
    could_start_a_name = any(
        len(match["track"]) > 2 or not match["separator"].strip() for match in matches.values()
    )
    highest = max(track for _, track in positions)
    if could_start_a_name and highest > len(matches) + MAX_TRACK_ABOVE_FILE_COUNT:
        return {}
    return matches


def _artists_and_titles(names: Mapping[str, str]) -> dict[str, NameFields]:
    """Return the artist and title of names that follow a track number, judged together."""
    titles = [name.partition(_ARTIST_SEPARATOR)[2].strip().casefold() for name in names.values()]
    # a part all names end with, such as "Live", is part of each title and no title of its own,
    # and one name alone has no other name that confirms it holds an artist
    if all(titles) and len(set(titles)) > 1:
        return {path: _artist_and_title(name) for path, name in names.items()}
    return {path: NameFields(title=name.strip()) for path, name in names.items()}


def _artist_and_title(name: str) -> NameFields:
    """Return the artist and title of one "Artist - Title" name, or the name as title."""
    artist, separator, title = name.partition(_ARTIST_SEPARATOR)
    artist, title = artist.strip(), title.strip()
    if separator and artist and title and not artist.isdigit():
        return NameFields(title=title, artist=artist)
    return NameFields(title=name.strip())
