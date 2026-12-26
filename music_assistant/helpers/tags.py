"""Helpers/utilities to parse tags from audio files with ffmpeg and mutagen."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from json import JSONDecodeError
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse
from uuid import UUID

from music_assistant_models.enums import AlbumType, SpatialFormat
from music_assistant_models.errors import InvalidDataError

# mutagen is only needed when actually reading/writing tags of local files, so it is
# imported inside the functions below to keep it off the server startup path
if TYPE_CHECKING:
    from mutagen._vorbis import VCommentDict
    from mutagen.apev2 import APEv2
    from mutagen.asf import ASFTags
    from mutagen.id3 import ID3Tags
    from mutagen.mp4 import MP4Tags

from music_assistant.constants import MASS_LOGGER_NAME, UNKNOWN_ARTIST
from music_assistant.helpers.ffmpeg import (
    spatial_format_from_profile,
    tls_verify_args,
    user_agent_args,
)
from music_assistant.helpers.json import json_loads
from music_assistant.helpers.process import (
    AsyncProcess,
    descriptor_path,
    open_in_thread,
)
from music_assistant.helpers.rating import (
    stars_from_fraction,
    stars_from_number,
    stars_from_popm,
    stars_from_wma,
)
from music_assistant.helpers.security import has_control_chars
from music_assistant.helpers.util import infer_album_type, try_parse_int

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.tags")

# An unresponsive or malformed (live) stream can keep ffprobe/ffmpeg busy indefinitely,
# so a probe gets killed once it runs past these limits.
FFPROBE_TIMEOUT = 60
FFMPEG_DURATION_TIMEOUT = 600
NETWORK_READ_TIMEOUT = 10
MAX_ID3_TAG_SIZE = 32 * 1024 * 1024


# the only multi-item splitter we accept is the semicolon,
# which is also the default in Musicbrainz Picard.
# the slash is also a common splitter but causes collisions with
# artists actually containing a slash in the name, such as AC/DC
TAG_SPLITTER = ";"

# Date tags in preference order, original before the reissue and full dates before bare years.
# ffmpeg maps the common date fields onto "date" for us, but has no mapping for the two ID3 frames
# holding the original release, so TDOR (ID3v2.4) and TORY (ID3v2.3) arrive under their raw names.
_RELEASE_DATE_TAGS = ("originaldate", "tdor", "originalyear", "tory", "date")

# The album carries the date of the release itself, so the reissue date comes first here and the
# original release is only a fallback. This is the reverse of the track order above.
_ALBUM_DATE_TAGS = ("date", "originaldate", "tdor", "originalyear", "tory")

# Audiobook tag names in preference order, normalized so any casing/separator matches.
# ffprobe surfaces these but keeps only the first value, so we read them with mutagen instead.
_NARRATOR_TAGS = ("narrator", "narratedby")
_WRITER_TAGS = ("writers", "writer")

# ASF attributes ffprobe leaves under their raw name or cuts down to their first value:
# (attribute, result key)
_ASF_SINGLE_ATTRIBUTES = (
    ("WM/Year", "date"),
    ("WM/OriginalReleaseTime", "originaldate"),
    ("WM/OriginalReleaseYear", "originalyear"),
    ("WM/Lyrics", "lyrics"),
    ("WM/TitleSortOrder", "titlesort"),
    ("WM/AlbumSortOrder", "albumsort"),
    ("WM/SetSubTitle", "discsubtitle"),
)
_ASF_LIST_ATTRIBUTES = (
    ("WM/ARTISTS", "artists"),
    ("WM/ALBUMARTISTS", "albumartists"),
    ("WM/Genre", "genre"),
    ("MusicBrainz/Artist Id", "musicbrainzartistid"),
    ("MusicBrainz/Album Artist Id", "musicbrainzalbumartistid"),
    ("WM/Barcode", "barcode"),
    ("WM/ISRC", "isrc"),
    ("WM/ArtistSortOrder", "artistsort"),
    ("WM/AlbumArtistSortOrder", "albumartistsort"),
)

# MP4 atoms copied straight into the result: (atom, result key)
_MP4_SINGLE_ATOMS = (
    ("©nam", "title"),
    ("©ART", "artist"),
    ("aART", "albumartist"),
    ("©alb", "album"),
    ("sonm", "titlesort"),
    ("soal", "albumsort"),
    ("©day", "date"),
    ("©lyr", "lyrics"),
    ("©wrk", "work"),
)
# multi-value to match ID3 behavior
_MP4_LIST_ATOMS = (
    ("©gen", "genre"),
    ("soar", "artistsort"),
    ("soaa", "albumartistsort"),
)
# iTunes freeform tags, named without the _MP4_FREEFORM_PREFIX: (name, result key)
_MP4_FREEFORM_PREFIX = "----:com.apple.iTunes:"
_MP4_FREEFORM_SINGLE_TAGS = (
    ("DISCSUBTITLE", "discsubtitle"),
    ("MusicBrainz Album Id", "musicbrainzalbumid"),
    ("MusicBrainz Release Group Id", "musicbrainzreleasegroupid"),
    ("MusicBrainz Track Id", "musicbrainztrackid"),
    ("MusicBrainz Recording Id", "musicbrainzrecordingid"),
    ("MusicBrainz Release Track Id", "musicbrainzreleasetrackid"),
    ("Acoustid Id", "acoustidid"),
    ("REPLAYGAIN_TRACK_GAIN", "replaygaintrackgain"),
    ("REPLAYGAIN_ALBUM_GAIN", "replaygainalbumgain"),
)
# multi-value to match ID3 behavior
_MP4_FREEFORM_LIST_TAGS = (
    ("MusicBrainz Artist Id", "musicbrainzartistid"),
    ("MusicBrainz Album Artist Id", "musicbrainzalbumartistid"),
    ("ARTISTS", "artists"),
    ("ALBUMARTISTS", "albumartists"),
    ("BARCODE", "barcode"),
    ("ISRC", "tsrc"),
)
# _parse_mp4_tags reports cover art under this key, which _parse_tags_output takes out again
_MP4_COVER_KEY = "covr"
# the rating in stars. The underscore keeps it apart from the tags ffprobe reports, whose names
# are normalized: those hold a "rating" that is the explicit flag (rtng) of an MP4 file
_RATING_KEY = "rating_stars"


def clean_tuple(values: Iterable[str]) -> tuple[str, ...]:
    """Return a tuple with all empty values removed."""
    return tuple(x.strip() for x in values if x not in (None, "", " "))


def clean_mbid(
    value: str | None, source: str | None = None, logger: logging.Logger | None = None
) -> str | None:
    """
    Return a MusicBrainz identifier in canonical (lowercase UUID) form, or None if invalid.

    :param value: The raw MusicBrainz identifier value, from file tags or a provider payload.
    :param source: Origin of the value (e.g. file path or provider item), logged when invalid.
    :param logger: Logger to emit the warning to, defaults to the tags logger.
    """
    if not value:
        return None
    # taggers may write NUL-terminated or padded values (e.g. in a UFID frame)
    try:
        return str(UUID(value.strip("\x00 \t\r\n")))
    except ValueError, TypeError, AttributeError:
        if source:
            (logger or LOGGER).warning(
                "Ignoring invalid MusicBrainz identifier %r in %s", value, source
            )
        else:
            (logger or LOGGER).warning("Ignoring invalid MusicBrainz identifier %r", value)
        return None


def split_items(
    org_str: str | list[str] | tuple[str, ...] | None, allow_unsafe_splitters: bool = False
) -> tuple[str, ...]:
    """
    Split a tag string into multiple values.

    Splits on semicolon (;) first as the standard multi-value delimiter.

    :param org_str: The string or list of strings to split.
    :param allow_unsafe_splitters: Also split on "/" and ", " (use for genres, not artists).
    """
    if org_str is None:
        return ()
    if isinstance(org_str, tuple | list):
        final_items: list[str] = []
        for item in org_str:
            final_items.extend(split_items(item, allow_unsafe_splitters))
        return tuple(final_items)
    org_str = org_str.strip()
    if "\x00" in org_str:
        # NUL is the ID3v2.4 multi-value separator, some taggers also write it into other formats
        return split_items(org_str.split("\x00"), allow_unsafe_splitters)
    if TAG_SPLITTER in org_str:
        return clean_tuple(org_str.split(TAG_SPLITTER))
    if allow_unsafe_splitters and "/" in org_str:
        return clean_tuple(org_str.split("/"))
    if allow_unsafe_splitters and ", " in org_str:
        return clean_tuple(org_str.split(", "))
    return clean_tuple((org_str,))


# Artist splitting logic:
# When not using the multi-artist tag (ARTISTS), the artist string may contain
# multiple artists in freeform. Featuring artists may also be included in this
# string. We parse and separate them based on common splitter patterns.
#
# We use the MusicBrainz Artist ID count as a guide for how many artists to extract:
# - 0 IDs: only split on "featuring" splitters (to capture feat. artists in DB)
# - 1 ID: don't split at all (single artist confirmed)
# - 2+ IDs: split on featuring first, then extra splitters until we reach the target count
#
# TODO: If a MusicBrainz mirror/local database was available, artist names could be
# looked up directly using the MB Artist IDs from the tags, eliminating the need for
# ARTISTS tag parsing or ARTIST tag splitting entirely.
#
# Featuring splitters - always split on these to capture featuring artists in the database
# Featuring splitters - case-insensitive patterns (searched with lower())
# These always split to capture featuring artists in the database
FEATURING_SPLITTERS = [
    " featuring ",
    " feat. ",
    " feat ",
    " duet with ",
    " presents ",
    " ft. ",
    " vs. ",
    " vs ",
    " (feat. ",
    " (ft. ",
    "(feat. ",
    "(ft. ",
]

# Extra splitters - only use these when we have MB ID evidence of multiple artists
EXTRA_SPLITTERS = [" & ", ", ", " + ", " with "]


def _split_on_featuring(item: str) -> list[str]:
    """Split a string on featuring splitters, returns list of parts."""
    item_lower = item.lower()
    for splitter in FEATURING_SPLITTERS:
        if splitter in item_lower:
            # Find the position in original string (case-insensitive)
            pos = item_lower.find(splitter)
            parts = []
            before = item[:pos].strip()
            after = item[pos + len(splitter) :].strip()
            if before:
                parts.extend(_split_on_featuring(before))
            if after:
                parts.extend(_split_on_featuring(after))
            return parts
    return [item]


def _split_to_target_count(
    artists: list[str],
    expected_count: int,
    org_artists: str | tuple[str, ...],
) -> list[str]:
    """
    Split artists on extra splitters to reach expected count.

    :param artists: List of artists after featuring splits.
    :param expected_count: Target number of artists.
    :param org_artists: Original input for logging.
    """
    current_artists = list(artists)
    stopped_early = False

    # Keep iterating until we reach the target or can't split anymore
    while len(current_artists) < expected_count:
        made_progress = False

        for i, item in enumerate(current_artists):
            if len(current_artists) >= expected_count:
                break

            for splitter in EXTRA_SPLITTERS:
                if splitter not in item:
                    continue

                parts = [p.strip() for p in item.split(splitter) if p.strip()]
                if len(parts) <= 1:
                    continue

                potential_count = len(current_artists) - 1 + len(parts)

                if potential_count <= expected_count:
                    # Safe to split fully - replace item with its parts
                    current_artists = current_artists[:i] + parts + current_artists[i + 1 :]
                    made_progress = True
                else:
                    # Splitting would exceed target - do partial split
                    needed = expected_count - len(current_artists) + 1
                    if needed >= 2:
                        new_parts = [*parts[: needed - 1], splitter.join(parts[needed - 1 :])]
                        current_artists = current_artists[:i] + new_parts + current_artists[i + 1 :]
                        made_progress = True
                        stopped_early = True
                break  # Only use first matching splitter for this item

            if made_progress:
                break  # Restart the outer loop with updated list

        if not made_progress:
            break  # No more splitting possible

    # Remove duplicates while preserving order
    seen: set[str] = set()
    final_artists = []
    for artist in current_artists:
        if artist and artist not in seen:
            seen.add(artist)
            final_artists.append(artist)

    if stopped_early:
        LOGGER.warning(
            "Artist splitting stopped early to match expected count %d: '%s'",
            expected_count,
            org_artists,
        )
    elif len(final_artists) < expected_count:
        LOGGER.warning(
            "Could not split artist string to match expected count %d (got %d): '%s'",
            expected_count,
            len(final_artists),
            org_artists,
        )

    return final_artists


def split_artists(
    org_artists: str | tuple[str, ...],
    expected_count: int | None = None,
) -> tuple[str, ...]:
    """
    Parse artists from a string, guided by expected artist count.

    :param org_artists: The artist string or tuple of strings to parse.
    :param expected_count: Expected number of artists (typically from MB artist IDs).
        If None or 0: only split on "featuring" splitters, no extra splitting.
        If 1: return as-is without any splitting.
        If > 1: split on featuring splitters first, then extra splitters to reach target.
    """
    artists = split_items(org_artists, allow_unsafe_splitters=False)

    # If expected_count is 1, return as-is without any splitting
    if expected_count == 1:
        return artists

    # Step 1: Always split on featuring splitters
    final_artists: list[str] = []
    for item in artists:
        for part in _split_on_featuring(item):
            if part and part not in final_artists:
                final_artists.append(part)

    # Step 2: If no expected_count or already at/above target, we're done
    if not expected_count or expected_count <= 1 or len(final_artists) >= expected_count:
        return tuple(final_artists) if final_artists else artists

    # Step 3: Need more artists - split on extra splitters to reach expected_count
    final_artists = _split_to_target_count(final_artists, expected_count, org_artists)

    return tuple(final_artists) if final_artists else artists


def track_from_file_name(name: str) -> int | None:
    """
    Return the track number a file name starts or ends with, if any.

    :param name: The name of the file, without its extension.
    """
    # this can be in the form of 01 - title.mp3
    # or 01-title.mp3
    # or 01.title.mp3
    # or 01 title.mp3
    # or 1. title.mp3
    for splitpos in (4, 3, 2, 1):
        firstpart = name[:splitpos].strip()
        if firstpart.isnumeric():
            return try_parse_int(firstpart, None)
    # fallback to parsing from last part of filename (if present)
    # this can be in the form of title 01.mp3
    lastpart = name.rsplit(" ", maxsplit=1)[-1]
    if lastpart.isnumeric():
        return try_parse_int(lastpart, None)
    return None


@dataclass
class AudioTagsChapter:
    """Chapter data from an audio file."""

    chapter_id: int
    position_start: float
    position_end: float
    title: str | None


@dataclass
class AudioTags:
    """Audio metadata parsed from an audio file."""

    raw: dict[str, Any]
    sample_rate: int
    channels: int
    bits_per_sample: int
    format: str
    bit_rate: int | None
    duration: float | None
    tags: dict[str, Any]
    has_cover_image: bool
    filename: str
    # the spatial audio of the audio stream, None for plain channels
    spatial_format: SpatialFormat | None = None

    @property
    def title(self) -> str:
        """Return title tag (as-is)."""
        if tag := self.tags.get("title"):
            return str(tag)
        # fallback to parsing from filename
        title = self._filename_stem
        if " - " in title:
            title_parts = title.split(" - ")
            if len(title_parts) >= 2:
                return title_parts[1].strip()
        return title

    @property
    def rating(self) -> float | None:
        """Return the rating in stars (0.5-5.0 in half-star steps), or None when not rated."""
        return self.tags.get(_RATING_KEY)

    @property
    def version(self) -> str:
        """Return version tag (as-is)."""
        if tag := self.tags.get("version"):
            return str(tag)
        album_type_tag = (
            self.tags.get("musicbrainzalbumtype")
            or self.tags.get("albumtype")
            or self.tags.get("releasetype")
        )
        if album_type_tag and "live" in album_type_tag.lower():
            # yes, this can happen
            return "Live"
        return ""

    @property
    def album(self) -> str | None:
        """Return album tag (as-is) if present."""
        return self.tags.get("album")

    @property
    def artists(self) -> tuple[str, ...]:
        """Return track artists."""
        # Preferred path when unambiguously separated artist names are
        # available. While all formats support multi-value fields, we also
        # handle textual fields split with semicolons.
        if tag := self.tags.get("artists"):
            mb_id_count = len(self.musicbrainz_artistids)
            # Runtime check: mutagen returns list[str] for multi-field
            if isinstance(tag, list) and len(tag) > 1:
                # Already separated, no splitting needed
                artists = clean_tuple(tag)
            elif mb_id_count == 1:
                # Single MB ID confirms single artist - don't split
                return (tag if isinstance(tag, str) else tag[0],)
            else:
                # Split on semicolons
                artists = split_items(tag)
            return artists
        # Fallback to single artist string, splitting if necessary
        if tag := self.tags.get("artist"):
            mb_id_count = len(self.musicbrainz_artistids)
            if mb_id_count == 1:
                return (tag,)
            if TAG_SPLITTER in tag:
                return split_items(tag)
            return split_artists(tag, expected_count=mb_id_count or None)
        # fallback to parsing from filename
        title = self._filename_stem
        if " - " in title:
            title_parts = title.split(" - ")
            if len(title_parts) >= 2:
                # No MB IDs from filename, only split on featuring splitters
                return split_artists(title_parts[0], expected_count=None)
        return (UNKNOWN_ARTIST,)

    @property
    def writers(self) -> tuple[str, ...]:
        """Return writer(s)."""
        # prefer multi-item tag
        if tag := self.tags.get("writers"):
            return split_items(tag)
        # fallback to regular writer string
        if tag := self.tags.get("writer"):
            if TAG_SPLITTER in tag:
                return split_items(tag)
            # No MB IDs for writers, only split on featuring splitters
            return split_artists(tag, expected_count=None)
        return ()

    @property
    def composers(self) -> tuple[str, ...]:
        """Return composer(s) credited on the file, for music tracks and audiobooks alike."""
        if tag := self.tags.get("composer"):
            return split_items(tag)
        if tag := self.tags.get("composers"):
            return split_items(tag)
        return ()

    @property
    def authors(self) -> tuple[str, ...]:
        """Return author(s) of an audiobook."""
        if names := self.writers or self.album_artists:
            return names
        # the artists fallback invents a name from the filename, which is no author
        if self.tags.get("artists") or self.tags.get("artist"):
            return self.artists
        return ()

    @property
    def narrators(self) -> tuple[str, ...]:
        """Return narrator(s) of an audiobook."""
        for key in ("narrators", "narrator", "narratedby", "composer"):
            if tag := self.tags.get(key):
                return split_items(tag)
        return ()

    @property
    def series(self) -> str | None:
        """Return the series an audiobook belongs to."""
        return self.tags.get("series")

    @property
    def series_part(self) -> float | str | None:
        """Return the audiobook's position within its series."""
        if not (tag := self.tags.get("seriespart")):
            return None
        with suppress(ValueError):
            return float(tag)
        return str(tag)

    @property
    def album_artists(self) -> tuple[str, ...]:
        """Return (all) album artists (if any)."""
        # Preferred path when unambiguously separated album artist names are
        # available. While all formats support multi-value fields, we also
        # handle textual fields split with semicolons.
        if tag := self.tags.get("albumartists"):
            mb_id_count = len(self.musicbrainz_albumartistids)
            # Runtime check: mutagen returns list[str] for multi-field
            if isinstance(tag, list) and len(tag) > 1:
                # Already separated, no splitting needed
                artists = clean_tuple(tag)
            elif mb_id_count == 1:
                # Single MB ID confirms single artist - don't split
                return (tag if isinstance(tag, str) else tag[0],)
            else:
                # Split on semicolons
                artists = split_items(tag)
            return artists
        # Fallback to single album artist string, splitting if necessary
        if tag := self.tags.get("albumartist"):
            mb_id_count = len(self.musicbrainz_albumartistids)
            if mb_id_count == 1:
                return (tag,)
            if TAG_SPLITTER in tag:
                return split_items(tag)
            return split_artists(tag, expected_count=mb_id_count or None)
        return ()

    @property
    def genres(self) -> tuple[str, ...]:
        """Return (all) genres, if any."""
        return split_items(self.tags.get("genre"), allow_unsafe_splitters=True)

    @property
    def disc(self) -> int | None:
        """Return disc tag if present."""
        if tag := self.tags.get("disc"):
            return try_parse_int(tag.split("/")[0], None)
        return None

    @property
    def disc_subtitle(self) -> str | None:
        """Return the disc subtitle (ID3v2.4 TSST or DISCSUBTITLE), if present."""
        for key in ("discsubtitle", "tsst"):
            value = self.tags.get(key)
            if isinstance(value, list | tuple):
                value = next((x for x in value if isinstance(x, str) and x.strip()), None)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    @property
    def track(self) -> int | None:
        """Return track tag if present."""
        if tag := self.tags.get("track"):
            return try_parse_int(tag.split("/")[0], None)
        return track_from_file_name(self._filename_stem)

    @property
    def year(self) -> int | None:
        """Return the year the album was released, if present."""
        for tag_name in _ALBUM_DATE_TAGS:
            if (tag := self.tags.get(tag_name)) and (parsed := _parse_release_date(tag)):
                return parsed.year
        return None

    @property
    def release_date(self) -> datetime | None:
        """Return the date the track was originally released, if present."""
        for tag_name in _RELEASE_DATE_TAGS:
            if (tag := self.tags.get(tag_name)) and (parsed := _parse_release_date(tag)):
                return parsed
        return None

    @property
    def musicbrainz_artistids(self) -> tuple[str, ...]:
        """Return musicbrainz_artistid tag(s) if present."""
        return split_items(self.tags.get("musicbrainzartistid"), True)

    @property
    def musicbrainz_albumartistids(self) -> tuple[str, ...]:
        """Return musicbrainz_albumartistid tag if present."""
        if tag := self.tags.get("musicbrainzalbumartistid"):
            return split_items(tag, True)
        return split_items(self.tags.get("musicbrainzreleaseartistid"), True)

    @property
    def musicbrainz_releasegroupid(self) -> str | None:
        """Return musicbrainz_releasegroupid tag if present."""
        return self.tags.get("musicbrainzreleasegroupid")

    @property
    def musicbrainz_albumid(self) -> str | None:
        """Return musicbrainz_albumid tag if present."""
        return self.tags.get("musicbrainzreleaseid", self.tags.get("musicbrainzalbumid"))

    @property
    def musicbrainz_recordingid(self) -> str | None:
        """Return musicbrainz_recordingid tag if present."""
        if tag := self.tags.get("musicbrainzrecordingid"):
            return str(tag)
        if tag := self.tags.get("musicbrainztrackid"):
            return str(tag)
        return None

    @property
    def musicbrainz_releasetrackid(self) -> str | None:
        """Return musicbrainz_releasetrackid tag if present."""
        return self.tags.get("musicbrainzreleasetrackid")

    @property
    def title_sort(self) -> str | None:
        """Return sort title tag (if exists)."""
        if tag := self.tags.get("titlesort"):
            return str(tag)
        return None

    @property
    def album_sort(self) -> str | None:
        """Return album sort title tag (if exists)."""
        if tag := self.tags.get("albumsort"):
            return str(tag)
        return None

    @property
    def work(self) -> str | None:
        """Return the work (movement) title tag (if exists), stripped; blank reads as unset."""
        tag = self.tags.get("work")
        if isinstance(tag, list | tuple):
            tag = next((x for x in tag if isinstance(x, str) and x.strip()), None)
        if isinstance(tag, str) and tag.strip():
            return tag.strip()
        return None

    @property
    def bpm(self) -> float | None:
        """Return the tempo tag in beats per minute, or None when absent or not a positive number."""
        tag = self.tags.get("bpm")
        if isinstance(tag, list | tuple):
            tag = next((x for x in tag if x not in (None, "")), None)
        try:
            value = float(str(tag).strip()) if tag is not None else 0.0
        except TypeError, ValueError:
            return None
        return value if value > 0 else None

    @property
    def artist_sort_names(self) -> tuple[str, ...]:
        """Return artist sort name tag(s) if present."""
        return split_items(self.tags.get("artistsort"), False)

    @property
    def album_artist_sort_names(self) -> tuple[str, ...]:
        """Return artist sort name tag(s) if present."""
        return split_items(self.tags.get("albumartistsort"), False)

    @property
    def is_compilation(self) -> bool:
        """Return whether the file is flagged as part of a compilation."""
        return bool(self.tags.get("compilation", "") == "1")

    @property
    def album_type(self) -> AlbumType:
        """Return albumtype tag if present."""
        if self.is_compilation:
            return AlbumType.COMPILATION

        tag = (
            self.tags.get("musicbrainzalbumtype")
            or self.tags.get("albumtype")
            or self.tags.get("releasetype")
        )

        if tag is not None:
            # try to parse one in order of preference
            for album_type in (
                AlbumType.LIVE,
                AlbumType.SOUNDTRACK,
                AlbumType.COMPILATION,
                AlbumType.EP,
                AlbumType.SINGLE,
                AlbumType.ALBUM,
            ):
                if album_type.value in tag.lower():
                    return album_type

        # No valid tag found, try inference from album title
        album_title = self.tags.get("album", "")
        return infer_album_type(album_title, "")

    @property
    def isrc(self) -> tuple[str, ...]:
        """Return isrc tag(s)."""
        for tag_name in ("isrc", "tsrc"):
            if tag := self.tags.get(tag_name):
                # sometimes the field contains multiple values
                return split_items(tag, True)
        return ()

    @property
    def acoustid(self) -> str | None:
        """Return the AcoustID tag if present (never the AcoustID fingerprint)."""
        return self.tags.get("acoustidid")

    @property
    def barcode(self) -> str | None:
        """Return barcode (upc/ean) tag(s)."""
        for tag_name in ("barcode", "upc", "ean"):
            if tag := self.tags.get(tag_name):
                # sometimes the field contains multiple values
                # we only need one
                for item in split_items(tag, True):
                    if len(item) == 12:
                        # convert UPC barcode to EAN-13
                        return f"0{item}"
                    return item
        return None

    @property
    def chapters(self) -> list[AudioTagsChapter]:
        """Return chapters in MediaItem (if any)."""
        chapters: list[AudioTagsChapter] = []
        if raw_chapters := self.raw.get("chapters"):
            for chapter_data in raw_chapters:
                chapters.append(
                    AudioTagsChapter(
                        chapter_id=chapter_data["id"],
                        position_start=float(chapter_data["start_time"]),
                        position_end=float(chapter_data["end_time"]),
                        title=chapter_data.get("tags", {}).get("title"),
                    )
                )
        return chapters

    @property
    def lyrics(self) -> str | None:
        """Return lyrics tag (if exists)."""
        for key, value in self.tags.items():
            if key.startswith("lyrics"):
                return str(value)
        return None

    @property
    def synchronized_lyrics(self) -> list[tuple[str, int]] | None:
        """
        Return synchronized lyrics tag (if exists).

        The tag consists of (text, timestamp in ms) pairs.
        """
        return self.tags.get("synchronizedlyrics")

    @property
    def track_loudness(self) -> float | None:
        """Try to read/calculate the integrated loudness from the tags (track level)."""
        if tag := self.tags.get("r128trackgain"):
            try:
                gain_adjustment = int(tag.split(" ")[0]) / 256
                return -23 - gain_adjustment
            except (ValueError, IndexError) as e:
                LOGGER.warning("Invalid r128trackgain tag value: %r — %s", tag, e)

        if tag := self.tags.get("replaygaintrackgain"):
            try:
                gain_adjustment = _parse_replaygain_gain(tag)
                return -18 - gain_adjustment
            except (ValueError, IndexError) as e:
                LOGGER.warning("Invalid replaygaintrackgain tag value: %r — %s", tag, e)

        return None

    @property
    def track_album_loudness(self) -> float | None:
        """Try to read/calculate the integrated loudness from the tags (album level)."""
        if tag := self.tags.get("r128albumgain"):
            try:
                gain_adjustment = int(tag.split(" ")[0]) / 256
                return -23 - gain_adjustment
            except (ValueError, IndexError) as e:
                LOGGER.warning("Invalid r128albumgain tag value: %r — %s", tag, e)

        if tag := self.tags.get("replaygainalbumgain"):
            try:
                gain_adjustment = _parse_replaygain_gain(tag)
                return -18 - gain_adjustment
            except (ValueError, IndexError) as e:
                LOGGER.warning("Invalid replaygainalbumgain tag value: %r — %s", tag, e)

        return None

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> AudioTags:
        """Parse instance from raw ffmpeg info output."""
        filename = raw["format"]["filename"]
        try:
            filename.encode("utf-8")
        except UnicodeEncodeError:
            raise InvalidDataError(
                f"File skipped, filename contains non-UTF-8 characters: {filename!r}"
            )
        audio_stream = next((x for x in raw["streams"] if x["codec_type"] == "audio"), None)
        if audio_stream is None:
            msg = "No audio stream found"
            raise InvalidDataError(msg)
        if not audio_stream.get("channels"):
            # ffprobe reports zero channels when it cannot decode the file
            msg = "No audio channels found, file is probably corrupt"
            raise InvalidDataError(msg)
        has_cover_image = any(
            x for x in raw["streams"] if x.get("codec_name", "") in ("mjpeg", "png")
        )
        # convert all tag-keys (gathered from all streams) to lowercase without spaces
        # prefer format as that contains the actual ID3 tags
        # append any tags found in streams (but don't overwrite format tags)
        tags = {}
        for stream in [raw["format"]] + raw["streams"]:
            if stream.get("codec_type") == "video":
                continue
            for key, value in stream.get("tags", {}).items():
                alt_key = _normalize_tag_key(key)
                if alt_key in tags:
                    continue
                tags[alt_key] = value
        return AudioTags(
            raw=raw,
            sample_rate=int(audio_stream.get("sample_rate", 44100)),
            channels=int(audio_stream["channels"]),
            bits_per_sample=int(
                audio_stream.get("bits_per_raw_sample", audio_stream.get("bits_per_sample")) or 16
            ),
            format=raw["format"]["format_name"],
            bit_rate=int(raw["format"].get("bit_rate", 0)) or None,
            duration=float(raw["format"].get("duration", 0)) or None,
            tags=tags,
            has_cover_image=has_cover_image,
            filename=filename,
            spatial_format=spatial_format_from_profile(audio_stream.get("profile")),
        )

    def get(self, key: str, default: Any | None = None) -> Any:
        """Get tag by key."""
        return self.tags.get(key, default)

    @property
    def _filename_stem(self) -> str:
        """Return the name of the file without its extension, the fallback for missing tags."""
        name = self.filename
        if "://" in name:
            # a stream: the last part of its path, without the query that may hold dots
            name = urlparse(name).path.rstrip("/").rsplit("/", 1)[-1]
        return Path(name).stem


async def async_parse_tags(
    input_file: str,
    file_size: int | None = None,
    require_duration: bool = False,
    opener: Callable[[str, int], int] | None = None,
    verify_ssl: bool = True,
) -> AudioTags:
    """
    Parse tags from a media file (or URL). Async friendly.

    :param input_file: A (local) filename or URL accessible by ffmpeg.
    :param file_size: Size of the file, to estimate a missing duration from its bitrate.
    :param require_duration: Decode the whole file when its duration is not in its header.
    :param opener: Opens input_file like the opener of open(), with the os.open flags, and
        returns its descriptor; the file is then only read through that descriptor.
    :param verify_ssl: Whether the certificate of an https source must be verified.
    """
    try:
        fd = await open_in_thread(opener, input_file, os.O_RDONLY) if opener else None
    except OSError as err:
        raise InvalidDataError(f"Unable to retrieve info for {input_file}: {err}") from err
    source = input_file if fd is None else descriptor_path(fd)
    pass_fds = () if fd is None else (fd,)
    args = [
        "ffprobe",
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "0",
        "-show_error",
        "-show_format",
        "-show_streams",
        "-show_chapters",
        "-print_format",
        "json",
        *tls_verify_args(source, verify_ssl),
        *user_agent_args(source),
        *(
            ["-rw_timeout", str(NETWORK_READ_TIMEOUT * 1_000_000)]
            if source.startswith("http")
            else []
        ),
        "-i",
        source,
    ]
    try:
        try:
            await asyncio.to_thread(_validate_id3_tag_size, source, fd)
        except (OSError, InvalidDataError) as err:
            raise InvalidDataError(f"Unable to retrieve info for {input_file}: {err}") from err
        async with AsyncProcess(
            args, stdin=False, stdout=True, stderr=True, pass_fds=pass_fds
        ) as probe:
            res, stderr = await probe.communicate(timeout=FFPROBE_TIMEOUT)
            if probe.returncode:
                error = subprocess.CalledProcessError(
                    probe.returncode, args, output=res, stderr=stderr
                )
                raise InvalidDataError(
                    f"Unable to retrieve info for {input_file} ({_get_ffprobe_error(error)})"
                )
        parse_task = asyncio.create_task(
            asyncio.to_thread(_parse_tags_output, res, input_file, source, file_size, fd)
        )
        try:
            tags = await asyncio.shield(parse_task)
        except asyncio.CancelledError:
            # Mutagen must release the descriptor before the caller closes it.
            await parse_task
            raise
        del res
        if not tags.duration and require_duration:
            duration_args = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "info",
                *tls_verify_args(source, verify_ssl),
                *user_agent_args(source),
                *(
                    ["-rw_timeout", str(NETWORK_READ_TIMEOUT * 1_000_000)]
                    if source.startswith("http")
                    else []
                ),
                "-i",
                source,
                "-f",
                "null",
                "-",
            ]
            try:
                async with AsyncProcess(
                    duration_args,
                    stdin=False,
                    stdout=True,
                    stderr=subprocess.STDOUT,
                    pass_fds=pass_fds,
                ) as decoder:
                    output, _ = await decoder.communicate(timeout=FFMPEG_DURATION_TIMEOUT)
                    if decoder.returncode:
                        raise InvalidDataError(f"Unable to retrieve duration for {input_file}")
                # extract duration from ffmpeg output
                duration_str = output.decode().split("time=")[-1].split(" ")[0].strip()
                duration = 0.0
                for part in duration_str.split(":"):
                    duration = duration * 60 + float(part)
                tags.duration = duration
            except (TimeoutError, OSError, ValueError, IndexError) as err:
                raise InvalidDataError(f"Unable to retrieve duration for {input_file}") from err
        return tags
    except TimeoutError as err:
        raise InvalidDataError(
            f"Unable to retrieve info for {input_file} (no result within {FFPROBE_TIMEOUT} seconds)"
        ) from err
    finally:
        if fd is not None:
            os.close(fd)


def _parse_tags_output(
    res: bytes, input_file: str, source: str, file_size: int | None, fd: int | None
) -> AudioTags:
    """Return tags from ffprobe output and any additional local metadata."""
    try:
        data = json.loads(res)
        if error := data.get("error"):
            raise InvalidDataError(error["string"])  # noqa: TRY301 - message rebuilt below
        if not data.get("streams"):
            msg = "Not an audio file"
            raise InvalidDataError(msg)  # noqa: TRY301 - message rebuilt below
        if fd is not None:
            # ffprobe names the descriptor path, which the tags fall back to for a title
            data["format"]["filename"] = input_file
        tags = AudioTags.parse(data)
        if not tags.duration and file_size and tags.bit_rate:
            # estimate duration from filesize/bitrate
            tags.duration = int((file_size * 8) / tags.bit_rate)
        if not tags.duration and tags.raw.get("format", {}).get("duration"):
            tags.duration = float(tags.raw["format"]["duration"])

        # we parse all (basic) tags for all file formats using ffmpeg
        # but we also try to extract some extra tags for local files using mutagen
        if not input_file.startswith("http") and Path(source).is_file():
            extra_tags = parse_tags_mutagen(input_file, fd)
            # FFmpeg skips MP4 cover art that has no image type, as Chapter and Verse writes it
            if extra_tags.pop(_MP4_COVER_KEY, False):
                tags.has_cover_image = True
            if extra_tags:
                tags.tags.update(extra_tags)
            # APEv2 cover art is not exposed as video streams by FFmpeg
            # For APEv2-only formats (wv, ape, mpc, tak, ofr), assume they might have cover art
            # We avoid calling mutagen here to prevent double file reads (blocking I/O)
            # The actual extraction happens later in get_apev2_image() if needed
            if not tags.has_cover_image and _format_uses_apev2(tags.format):
                tags.has_cover_image = True
        return tags
    except (KeyError, ValueError, JSONDecodeError, InvalidDataError) as err:
        try:
            msg = f"Unable to retrieve info for {input_file}: {err!s}"
            msg.encode("utf-8")
        except UnicodeEncodeError:
            msg = f"Unable to retrieve info for a file with a non-UTF-8 filename: {input_file!r}"
        raise InvalidDataError(msg) from err


def _validate_id3_tag_size(source: str, fd: int | None) -> None:
    """Reject oversized ID3 tags before FFprobe or Mutagen reads their payload."""
    if fd is not None:
        header = os.pread(fd, 10, 0)
    elif not source.startswith("http") and Path(source).is_file():
        with open(source, "rb") as file:
            header = file.read(10)
    else:
        return
    if len(header) != 10 or header[:3] != b"ID3":
        return
    if any(value & 0x80 for value in header[6:10]):
        msg = "Invalid ID3 tag size"
        raise InvalidDataError(msg)
    tag_size = 0
    for value in header[6:10]:
        tag_size = (tag_size << 7) | value
    if tag_size > MAX_ID3_TAG_SIZE:
        msg = (
            f"ID3 metadata is too large to inspect safely ({tag_size} bytes; "
            f"limit {MAX_ID3_TAG_SIZE} bytes)"
        )
        raise InvalidDataError(msg)


def _get_ffprobe_error(err: subprocess.CalledProcessError) -> str:
    """
    Return an actionable message for a failed FFprobe command.

    :param err: The FFprobe process error.
    """
    unknown_error = "Unknown error occurred"
    error_detail = "Invalid or unsupported media file"
    if err.stdout:
        with suppress(JSONDecodeError):
            result = json_loads(err.stdout)
            if (
                isinstance(result, dict)
                and isinstance(ffprobe_error := result.get("error"), dict)
                and isinstance(message := ffprobe_error.get("string"), str)
                and message != unknown_error
            ):
                error_detail = message

    stderr = (
        err.stderr.decode("utf-8", errors="replace")
        if isinstance(err.stderr, bytes)
        else err.stderr or ""
    )
    for line in stderr.splitlines():
        stripped_line = line.strip()
        if not stripped_line.startswith("["):
            continue
        _, separator, message = stripped_line.partition("] ")
        if separator and message and unknown_error not in message:
            return message
    return error_detail


def _decode_mp4_freeform_single(values: list[Any]) -> str:
    """
    Decode a single-value MP4 freeform tag (bytes to string).

    :param values: List of MP4FreeForm values (typically contains one item).
    """
    if not values:
        return ""
    val = values[0]
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return str(val)


def _decode_mp4_freeform_list(values: list[Any]) -> list[str]:
    """
    Decode a multi-value MP4 freeform tag (bytes to strings).

    :param values: List of MP4FreeForm values.
    """
    result = []
    for val in values:
        if isinstance(val, bytes):
            result.append(val.decode("utf-8", errors="replace"))
        else:
            result.append(str(val))
    return result


def _normalize_tag_key(key: str) -> str:
    """
    Return a tag name in the lowercase, separator-free form used throughout the tags dict.

    :param key: The raw tag name as written by the tagger.
    """
    key = key.lower()
    for char in (" ", "_", "-", "/"):
        key = key.replace(char, "")
    return key


def _store_audiobook_tags(
    result: dict[str, Any],
    narrators: list[str] | None,
    writers: list[str] | None,
    composers: list[str] | None,
) -> None:
    """
    Store the audiobook author/narrator tags, using the plural key for multiple names.

    :param result: Dictionary to store parsed tags.
    :param narrators: Values of the narrator tag.
    :param writers: Values of the writer tag.
    :param composers: Values of the composer tag.
    """
    if narrators:
        result["narrators" if len(narrators) > 1 else "narrator"] = (
            narrators if len(narrators) > 1 else narrators[0]
        )
    if writers:
        result["writers" if len(writers) > 1 else "writer"] = (
            writers if len(writers) > 1 else writers[0]
        )
    if composers:
        # the narrator property splits this itself, so a list is fine here
        result["composer"] = composers if len(composers) > 1 else composers[0]


def _normalized_tag_values(
    keys: Iterable[str], get_values: Callable[[str], list[str] | None]
) -> dict[str, list[str]]:
    """
    Return the values of the given tags, keyed by their normalized tag name.

    :param keys: The raw tag names present in the file.
    :param get_values: Lookup returning all values of a tag name.
    """
    return {_normalize_tag_key(key): values for key in keys if (values := get_values(key))}


def _store_series_tags(result: dict[str, Any], values_by_key: dict[str, list[str]]) -> None:
    """
    Store the series an audiobook belongs to and its position within it.

    :param result: Dictionary to store parsed tags.
    :param values_by_key: Tag values keyed by normalized tag name.
    """
    for key in ("series", "seriespart"):
        if values := values_by_key.get(key):
            result[key] = values[0]


def _store_rating(result: dict[str, Any], *ratings: float | None) -> None:
    """Store the first rating that is set, of those the tags of a file give."""
    # callers put FMPS_RATING first: its scale is defined, while the others hold what the
    # program that wrote them made of it
    if rating := next((x for x in ratings if x is not None), None):
        result[_RATING_KEY] = rating


def _first_value(values: list[str] | None) -> str | None:
    """Return the first value of a tag, None when it has none."""
    return values[0] if values else None


def _first_present(
    get_values: Callable[[str], list[str] | None], keys: Iterable[str]
) -> list[str] | None:
    """
    Return the values of the first of the given tag names that is present.

    :param get_values: Lookup returning all values of a tag name.
    :param keys: Tag names to look for, in order of preference.
    """
    for key in keys:
        if values := get_values(key):
            return values
    return None


def _parse_mp4_tags(tags: MP4Tags) -> dict[str, Any]:
    """
    Parse MP4/M4A/AAC tags from mutagen MP4Tags object.

    See: https://mutagen.readthedocs.io/en/latest/api/mp4.html

    :param tags: The MP4Tags object from mutagen.
    """
    result: dict[str, Any] = {}

    for atom, key in _MP4_SINGLE_ATOMS:
        if atom in tags:
            result[key] = tags[atom][0]
    for atom, key in _MP4_LIST_ATOMS:
        if atom in tags:
            result[key] = list(tags[atom])
    for name, key in _MP4_FREEFORM_SINGLE_TAGS:
        if (atom := _MP4_FREEFORM_PREFIX + name) in tags:
            result[key] = _decode_mp4_freeform_single(tags[atom])
    for name, key in _MP4_FREEFORM_LIST_TAGS:
        if (atom := _MP4_FREEFORM_PREFIX + name) in tags:
            result[key] = _decode_mp4_freeform_list(tags[atom])

    if "tmpo" in tags:
        result["bpm"] = tags["tmpo"][0]

    _parse_mp4_number_pair(tags, "trkn", "track", "tracktotal", result)
    _parse_mp4_number_pair(tags, "disk", "disc", "disctotal", result)

    # Compilation flag
    if tags.get("cpil"):  # type: ignore[no-untyped-call]
        result["compilation"] = "1" if tags["cpil"] else "0"

    # album type may be multi-value; join them
    if (atom := _MP4_FREEFORM_PREFIX + "MusicBrainz Album Type") in tags:
        albumtypes = _decode_mp4_freeform_list(tags[atom])
        if albumtypes:
            result["musicbrainzalbumtype"] = ";".join(albumtypes)

    # the original release date and the audiobook credits have no atom of their own, so taggers
    # store them as freeform tags in whatever casing they favour, and ffprobe keeps only the
    # first value of a freeform tag
    freeform: dict[str, list[str]] = {}
    for atom, values in tags.items():  # type: ignore[no-untyped-call]
        if not atom.startswith(_MP4_FREEFORM_PREFIX):
            continue
        name = _normalize_tag_key(atom.removeprefix(_MP4_FREEFORM_PREFIX))
        freeform[name] = _decode_mp4_freeform_list(values)
    for name in ("originaldate", "originalyear"):
        if values := freeform.get(name):
            result[name] = values[0]

    # audiobooks name the narrator in the composer atom when they carry no narrator tag
    _store_audiobook_tags(
        result,
        _first_present(freeform.get, _NARRATOR_TAGS),
        _first_present(freeform.get, _WRITER_TAGS),
        list(tags["©wrt"]) if "©wrt" in tags else None,
    )
    _store_series_tags(result, freeform)
    _store_rating(
        result,
        stars_from_fraction(_first_value(freeform.get("fmpsrating"))),
        stars_from_number(_first_value(freeform.get("rating"))),
        stars_from_number(_first_value(tags.get("rate"))),  # type: ignore[no-untyped-call]
    )

    if tags.get("covr"):  # type: ignore[no-untyped-call]
        result[_MP4_COVER_KEY] = True

    return result


def _parse_mp4_number_pair(
    tags: MP4Tags, atom: str, number_key: str, total_key: str, result: dict[str, Any]
) -> None:
    """
    Parse an MP4 track or disc number atom into result dict.

    :param tags: The MP4Tags object from mutagen.
    :param atom: The atom holding the number, "trkn" or "disk".
    :param number_key: Result key for the number.
    :param total_key: Result key for the total.
    :param result: Dictionary to store parsed tags.
    """
    # MP4 stores these as tuple: [(number, total)]
    # NOTE: type ignore needed because MP4Tags from mutagen uses an untyped get() internally
    if not tags.get(atom):  # type: ignore[no-untyped-call]
        return
    info = tags[atom][0]
    if info[0]:
        result[number_key] = str(info[0])
    if len(info) > 1 and info[1]:
        result[total_key] = str(info[1])


def _id3_get_tag_text(tags: ID3Tags, key: str) -> Any | None:
    """
    Get text from ID3 tag (if exists).

    :param tags: ID3Tags from mutagen.
    :param key: Tag name.
    """
    if value := tags.get(key):  # type: ignore[no-untyped-call]
        return value.text

    return None


def _parse_id3_artist_tags(tags: ID3Tags, result: dict[str, Any]) -> None:
    """
    Parse artist-related tags from ID3 frames into result dict.

    Handles ID3v2.4 null-separated multi-value TPE1/TPE2 frames, as well as the
    explicit TXXX:ARTISTS and TXXX:ALBUMARTISTS frames which take precedence.

    :param tags: The ID3Tags object from mutagen.
    :param result: Dictionary to store parsed tags.
    """
    # Artist tags - support ID3v2.4 null-separated multi-value
    if artist_values := _id3_get_tag_text(tags, "TPE1"):
        if len(artist_values) > 1:
            result["artists"] = list(artist_values)
        else:
            result["artist"] = artist_values[0]
    if albumartist_values := _id3_get_tag_text(tags, "TPE2"):
        if len(albumartist_values) > 1:
            result["albumartists"] = list(albumartist_values)
        else:
            result["albumartist"] = albumartist_values[0]

    # Explicit multi-value artist tags (take precedence)
    if artists := _id3_get_tag_text(tags, "TXXX:ARTISTS"):
        result["artists"] = artists
    # Picard 3.0+ writes TXXX:ALBUMARTISTS and renames an existing TXXX:Album Artists to it
    # on save. TXXX descriptions are case-sensitive, so accept the older spelling as well.
    if albumartists := _id3_get_tag_text(tags, "TXXX:ALBUMARTISTS") or _id3_get_tag_text(
        tags, "TXXX:Album Artists"
    ):
        result["albumartists"] = albumartists


def _parse_id3_tags(tags: ID3Tags) -> dict[str, Any]:  # noqa: PLR0915
    """
    Parse ID3 tags (MP3 files) from mutagen ID3Tags object.

    See: https://mutagen-specs.readthedocs.io/en/latest/id3/id3v2.4.0-frames.html
    See: https://picard-docs.musicbrainz.org/en/appendices/tag_mapping.html

    :param tags: The ID3Tags object from mutagen.
    """
    result: dict[str, Any] = {}

    # Basic tags (single value)
    if title := _id3_get_tag_text(tags, "TIT2"):
        result["title"] = title[0]
    if album := _id3_get_tag_text(tags, "TALB"):
        result["album"] = album[0]
    if disc_subtitle := _id3_get_tag_text(tags, "TSST"):
        result["discsubtitle"] = disc_subtitle[0]

    # Artist tags (handles ID3v2.4 multi-value TPE1/TPE2 and the explicit ARTISTS tags)
    _parse_id3_artist_tags(tags, result)

    # Genre, can hold multiple values
    if genre := _id3_get_tag_text(tags, "TCON"):
        result["genre"] = genre

    # MusicBrainz tags (single value)
    if albumid := _id3_get_tag_text(tags, "TXXX:MusicBrainz Album Id"):
        result["musicbrainzalbumid"] = albumid[0]
    if releasegroupid := _id3_get_tag_text(tags, "TXXX:MusicBrainz Release Group Id"):
        result["musicbrainzreleasegroupid"] = releasegroupid[0]
    if frame := tags.get("UFID:http://musicbrainz.org"):  # type: ignore[no-untyped-call]
        # Strip NULs and whitespace from MusicBrainz UFID data (support #5906).
        # UFID data is binary per the ID3 spec; a decode error here would discard all mutagen tags.
        result["musicbrainzrecordingid"] = (
            frame.data.decode("utf-8", errors="replace").replace("\x00", "").strip()
        )
    if trackid := _id3_get_tag_text(tags, "TXXX:MusicBrainz Track Id"):
        result["musicbrainztrackid"] = trackid[0]
    if releasetrackid := _id3_get_tag_text(tags, "TXXX:MusicBrainz Release Track Id"):
        result["musicbrainzreleasetrackid"] = releasetrackid[0]

    # MusicBrainz tags (multi-value)
    if albumartistid := _id3_get_tag_text(tags, "TXXX:MusicBrainz Album Artist Id"):
        result["musicbrainzalbumartistid"] = albumartistid
    if artistid := _id3_get_tag_text(tags, "TXXX:MusicBrainz Artist Id"):
        result["musicbrainzartistid"] = artistid
    # album type may be multi-value; join them
    if album_type := _id3_get_tag_text(tags, "TXXX:MusicBrainz Album Type"):
        result["musicbrainzalbumtype"] = ";".join(album_type)

    # Additional tags
    if barcode := _id3_get_tag_text(tags, "TXXX:BARCODE"):
        result["barcode"] = barcode
    if tsrc := _id3_get_tag_text(tags, "TSRC"):
        result["tsrc"] = tsrc

    # Sort tags (multi-value to support multiple artists)
    if artistsort := _id3_get_tag_text(tags, "TSOP"):
        result["artistsort"] = artistsort
    if albumartistsort := _id3_get_tag_text(tags, "TSO2"):
        result["albumartistsort"] = albumartistsort

    # Sort tags (single value)
    if titlesort := _id3_get_tag_text(tags, "TSOT"):
        result["titlesort"] = titlesort[0]
    if albumsort := _id3_get_tag_text(tags, "TSOA"):
        result["albumsort"] = albumsort[0]
    if work := _id3_get_tag_text(tags, "TIT1"):
        result["work"] = work[0]
    if bpm := _id3_get_tag_text(tags, "TBPM"):
        result["bpm"] = bpm[0]

    # Synchronized lyrics
    for frame in tags.getall("SYLT"):  # type: ignore[no-untyped-call]
        # Only consider lyrics type and millisecond timestamp format
        if frame.type == 1 and frame.format == 2 and frame.text:
            result["synchronizedlyrics"] = frame.text
            break

    # audiobook credits live in user defined frames in whatever casing the tagger favours,
    # and ffprobe keeps only the first value of these and of the composer frame
    user_frames: dict[str, list[str]] = {
        _normalize_tag_key(frame.desc): list(frame.text)
        for frame in tags.getall("TXXX")  # type: ignore[no-untyped-call]
        if frame.text
    }
    _store_audiobook_tags(
        result,
        _first_present(user_frames.get, _NARRATOR_TAGS),
        _first_present(user_frames.get, _WRITER_TAGS),
        list(composer) if (composer := _id3_get_tag_text(tags, "TCOM")) else None,
    )
    _store_series_tags(result, user_frames)

    # a file can carry one POPM frame per rater, so take the highest
    if popm_ratings := [frame.rating for frame in tags.getall("POPM")]:  # type: ignore[no-untyped-call]
        _store_rating(result, stars_from_popm(max(popm_ratings)))

    return result


def _vorbis_get_single(tags: VCommentDict, key: str) -> str | None:
    """
    Get single value from Vorbis comments (first item if multiple exist).

    :param tags: VCommentDict from mutagen.
    :param key: Tag name (case insensitive).
    """
    values = tags.get(key)  # type: ignore[no-untyped-call]
    return values[0] if values else None


def _vorbis_get_multi(tags: VCommentDict, key: str) -> list[str] | None:
    """
    Get all values from Vorbis comments as a list.

    :param tags: VCommentDict from mutagen.
    :param key: Tag name (case insensitive).
    """
    values = tags.get(key)  # type: ignore[no-untyped-call]
    return list(values) if values else None


def _parse_vorbis_artist_tags(tags: VCommentDict, result: dict[str, Any]) -> None:
    """
    Parse artist-related tags from Vorbis comments into result dict.

    Handles multiple ARTIST/ALBUMARTIST fields per Vorbis spec, as well as
    explicit ARTISTS tag which take precedence.

    :param tags: VCommentDict from mutagen.
    :param result: Dictionary to store parsed tags.
    """
    # Artist tags - check for multiple values (per Vorbis spec recommendation)
    # Multiple ARTIST fields are treated the same as an ARTISTS tag
    artist_values = _vorbis_get_multi(tags, "ARTIST")
    if artist_values:
        if len(artist_values) > 1:
            # Multiple ARTIST fields - treat as authoritative list (like ARTISTS tag)
            result["artists"] = artist_values
        else:
            # Single ARTIST field - use normal parsing logic
            result["artist"] = artist_values[0]

    # Album artist tags - same logic for multiple values
    albumartist_values = _vorbis_get_multi(tags, "ALBUMARTIST")
    if albumartist_values:
        if len(albumartist_values) > 1:
            # Multiple ALBUMARTIST fields - treat as authoritative list
            result["albumartists"] = albumartist_values
        else:
            result["albumartist"] = albumartist_values[0]

    # ARTISTS (plural) is non-standard in Vorbis - it's a MusicBrainz/Picard ID3 convention.
    # Vorbis spec recommends multiple ARTIST (singular) fields instead.
    # We can however accept it. See: https://xiph.org/vorbis/doc/v-comment.html
    if artists := _vorbis_get_multi(tags, "ARTISTS"):
        result["artists"] = artists

    if albumartists := _vorbis_get_multi(tags, "ALBUMARTISTS"):
        result["albumartists"] = albumartists


def _parse_vorbis_tags(tags: VCommentDict) -> dict[str, Any]:  # noqa: PLR0915
    """
    Parse Vorbis comment tags (FLAC, OGG Vorbis, OGG Opus, etc.).

    Vorbis comments support multiple values for the same field name per the spec.
    For example, multiple ARTIST fields can be used instead of a single ARTISTS field.
    See: https://xiph.org/vorbis/doc/v-comment.html

    :param tags: VCommentDict from mutagen (FLAC, OGG, etc.).
    """
    result: dict[str, Any] = {}

    # Basic tags
    if title := _vorbis_get_single(tags, "TITLE"):
        result["title"] = title
    if album := _vorbis_get_single(tags, "ALBUM"):
        result["album"] = album
    if disc_subtitle := _vorbis_get_single(tags, "DISCSUBTITLE"):
        result["discsubtitle"] = disc_subtitle

    # Artist tags (handles multiple ARTIST/ALBUMARTIST fields per Vorbis spec)
    _parse_vorbis_artist_tags(tags, result)

    # Genre, can hold multiple values
    if genre := _vorbis_get_multi(tags, "GENRE"):
        result["genre"] = genre

    # MusicBrainz tags (single value)
    if mb_album := _vorbis_get_single(tags, "MUSICBRAINZ_ALBUMID"):
        result["musicbrainzalbumid"] = mb_album
    if mb_rg := _vorbis_get_single(tags, "MUSICBRAINZ_RELEASEGROUPID"):
        result["musicbrainzreleasegroupid"] = mb_rg
    if mb_track := _vorbis_get_single(tags, "MUSICBRAINZ_TRACKID"):
        result["musicbrainzrecordingid"] = mb_track
    if mb_reltrack := _vorbis_get_single(tags, "MUSICBRAINZ_RELEASETRACKID"):
        result["musicbrainzreleasetrackid"] = mb_reltrack

    # MusicBrainz tags (multi-value)
    if mb_aa_ids := _vorbis_get_multi(tags, "MUSICBRAINZ_ALBUMARTISTID"):
        result["musicbrainzalbumartistid"] = mb_aa_ids
    if mb_a_ids := _vorbis_get_multi(tags, "MUSICBRAINZ_ARTISTID"):
        result["musicbrainzartistid"] = mb_a_ids

    # Additional tags
    if barcode := _vorbis_get_multi(tags, "BARCODE"):
        result["barcode"] = barcode
    if isrc := _vorbis_get_multi(tags, "ISRC"):
        result["isrc"] = isrc

    # Date
    if date := _vorbis_get_single(tags, "DATE"):
        result["date"] = date

    # Lyrics
    if lyrics := _vorbis_get_single(tags, "LYRICS"):
        result["lyrics"] = lyrics

    if work := _vorbis_get_single(tags, "WORK"):
        result["work"] = work
    if bpm := _vorbis_get_single(tags, "BPM"):
        result["bpm"] = bpm

    # Compilation flag
    if compilation := _vorbis_get_single(tags, "COMPILATION"):
        result["compilation"] = compilation

    # album type may be multi-value (repeated fields); join them
    if releasetypes := _vorbis_get_multi(tags, "RELEASETYPE"):
        result["musicbrainzalbumtype"] = ";".join(releasetypes)

    # ReplayGain tags
    if rg_track := _vorbis_get_single(tags, "REPLAYGAIN_TRACK_GAIN"):
        result["replaygaintrackgain"] = rg_track
    if rg_album := _vorbis_get_single(tags, "REPLAYGAIN_ALBUM_GAIN"):
        result["replaygainalbumgain"] = rg_album

    # Sort tags
    if artistsort := _vorbis_get_multi(tags, "ARTISTSORT"):
        result["artistsort"] = artistsort
    if albumartistsort := _vorbis_get_multi(tags, "ALBUMARTISTSORT"):
        result["albumartistsort"] = albumartistsort
    if titlesort := _vorbis_get_single(tags, "TITLESORT"):
        result["titlesort"] = titlesort
    if albumsort := _vorbis_get_single(tags, "ALBUMSORT"):
        result["albumsort"] = albumsort

    # Audiobook credits and series, under whatever casing/separator the tagger favours
    audiobook_tags = _normalized_tag_values(
        tags.keys(),  # type: ignore[no-untyped-call]
        lambda key: _vorbis_get_multi(tags, key),
    )
    _store_audiobook_tags(
        result,
        _first_present(audiobook_tags.get, _NARRATOR_TAGS),
        _first_present(audiobook_tags.get, _WRITER_TAGS),
        audiobook_tags.get("composer"),
    )
    _store_series_tags(result, audiobook_tags)
    _store_rating(
        result,
        stars_from_fraction(_vorbis_get_single(tags, "FMPS_RATING")),
        stars_from_number(_vorbis_get_single(tags, "RATING")),
        # Picard and Quod Libet write one field per rater, as RATING:<email>: take the highest
        max(
            filter(
                None,
                (
                    stars_from_fraction(values[0])
                    for key, values in audiobook_tags.items()
                    if key.startswith("rating:")
                ),
            ),
            default=None,
        ),
    )

    return result


def _apev2_get_values(tags: APEv2, key: str) -> list[str]:
    """
    Get values from an APEv2 tag, splitting on null bytes for multi-value fields.

    :param tags: APEv2 tags object.
    :param key: Tag key (case-insensitive in APEv2).
    """
    if key not in tags:
        return []
    val = str(tags[key])
    # APEv2 uses null byte as separator for multiple values
    if "\x00" in val:
        return [v.strip() for v in val.split("\x00") if v.strip()]
    return [val] if val else []


def _apev2_get_single(tags: APEv2, key: str) -> str | None:
    """
    Get a single value from an APEv2 tag.

    :param tags: APEv2 tags object.
    :param key: Tag key.
    """
    values = _apev2_get_values(tags, key)
    return values[0] if values else None


def _apev2_get_multi(tags: APEv2, key: str) -> list[str] | None:
    """
    Get multiple values from an APEv2 tag.

    :param tags: APEv2 tags object.
    :param key: Tag key.
    """
    values = _apev2_get_values(tags, key)
    return values or None


def _parse_apev2_artist_tags(tags: APEv2, result: dict[str, Any]) -> None:
    """
    Parse artist-related tags from APEv2 tags into result dict.

    Handles null-separated multi-value Artist/Album Artist fields, as well as the
    explicit ARTISTS and ALBUMARTISTS tags which take precedence.

    :param tags: APEv2 tags object from mutagen.
    :param result: Dictionary to store parsed tags.
    """
    # Artist tags - support null-separated multi-value
    if artist_values := _apev2_get_multi(tags, "Artist"):
        if len(artist_values) > 1:
            result["artists"] = artist_values
        else:
            result["artist"] = artist_values[0]
    if albumartist_values := _apev2_get_multi(tags, "Album Artist"):
        if len(albumartist_values) > 1:
            result["albumartists"] = albumartist_values
        else:
            result["albumartist"] = albumartist_values[0]

    # Explicit multi-artist support (ARTISTS/ALBUMARTISTS tags take precedence)
    if artists := _apev2_get_multi(tags, "Artists"):
        result["artists"] = artists
    if albumartists := _apev2_get_multi(tags, "ALBUMARTISTS"):
        result["albumartists"] = albumartists


def _parse_apev2_musicbrainz_tags(tags: APEv2, result: dict[str, Any]) -> None:
    """
    Parse MusicBrainz ID tags from APEv2 tags into result dict.

    :param tags: APEv2 tags object from mutagen.
    :param result: Dictionary to store parsed tags.
    """
    # MusicBrainz IDs - single value
    if mb_albumid := _apev2_get_single(tags, "MUSICBRAINZ_ALBUMID"):
        result["musicbrainzalbumid"] = mb_albumid
    if mb_releasegroupid := _apev2_get_single(tags, "MUSICBRAINZ_RELEASEGROUPID"):
        result["musicbrainzreleasegroupid"] = mb_releasegroupid
    if mb_trackid := _apev2_get_single(tags, "MUSICBRAINZ_TRACKID"):
        # MUSICBRAINZ_TRACKID in APEv2 is actually the recording ID
        result["musicbrainzrecordingid"] = mb_trackid
    if mb_releasetrackid := _apev2_get_single(tags, "MUSICBRAINZ_RELEASETRACKID"):
        result["musicbrainzreleasetrackid"] = mb_releasetrackid

    # MusicBrainz IDs - multi-value (can have multiple artist IDs)
    if mb_artistid := _apev2_get_multi(tags, "MUSICBRAINZ_ARTISTID"):
        result["musicbrainzartistid"] = mb_artistid
    if mb_albumartistid := _apev2_get_multi(tags, "MUSICBRAINZ_ALBUMARTISTID"):
        result["musicbrainzalbumartistid"] = mb_albumartistid


def _parse_apev2_tags(tags: APEv2) -> dict[str, Any]:
    r"""
    Parse APEv2 tags into a normalized dictionary.

    APEv2 tags are used by WavPack, Musepack, Monkey's Audio, OptimFROG, and TAK.
    Multi-value fields use null byte (\x00) as separator.

    See: https://picard-docs.musicbrainz.org/en/appendices/tag_mapping.html

    :param tags: APEv2 tags object from mutagen.
    """
    result: dict[str, Any] = {}

    # Basic text tags
    if title := _apev2_get_single(tags, "Title"):
        result["title"] = title
    if album := _apev2_get_single(tags, "Album"):
        result["album"] = album

    # Artist tags (handles null-separated multi-value and the explicit ARTISTS tags)
    _parse_apev2_artist_tags(tags, result)

    # Genre (can be multi-value)
    if genre := _apev2_get_multi(tags, "Genre"):
        result["genre"] = genre

    _parse_apev2_musicbrainz_tags(tags, result)

    # Additional tags
    if barcode := _apev2_get_single(tags, "Barcode"):
        result["barcode"] = barcode
    if isrc := _apev2_get_multi(tags, "ISRC"):
        result["isrc"] = isrc

    # Track and disc numbers
    if track := _apev2_get_single(tags, "Track"):
        result["track"] = track
    if disc := _apev2_get_single(tags, "Disc"):
        result["disc"] = disc
    if disc_subtitle := _apev2_get_single(tags, "DiscSubtitle"):
        result["discsubtitle"] = disc_subtitle

    # Date
    if date := _apev2_get_single(tags, "Year"):
        result["date"] = date

    # Lyrics
    if lyrics := _apev2_get_single(tags, "Lyrics"):
        result["lyrics"] = lyrics

    # Compilation
    if compilation := _apev2_get_single(tags, "Compilation"):
        result["compilation"] = compilation

    # album type may be multi-value; join them
    if albumtypes := _apev2_get_multi(tags, "MUSICBRAINZ_ALBUMTYPE"):
        result["musicbrainzalbumtype"] = ";".join(albumtypes)

    # ReplayGain tags
    if rg_track := _apev2_get_single(tags, "REPLAYGAIN_TRACK_GAIN"):
        result["replaygaintrackgain"] = rg_track
    if rg_album := _apev2_get_single(tags, "REPLAYGAIN_ALBUM_GAIN"):
        result["replaygainalbumgain"] = rg_album

    # Sort tags
    if artistsort := _apev2_get_multi(tags, "ARTISTSORT"):
        result["artistsort"] = artistsort
    if albumartistsort := _apev2_get_multi(tags, "ALBUMARTISTSORT"):
        result["albumartistsort"] = albumartistsort
    if titlesort := _apev2_get_single(tags, "TITLESORT"):
        result["titlesort"] = titlesort
    if albumsort := _apev2_get_single(tags, "ALBUMSORT"):
        result["albumsort"] = albumsort

    # Audiobook credits and series, under whatever casing/separator the tagger favours
    audiobook_tags = _normalized_tag_values(
        tags.keys(),  # type: ignore[no-untyped-call]
        lambda key: _apev2_get_multi(tags, key),
    )
    _store_audiobook_tags(
        result,
        _first_present(audiobook_tags.get, _NARRATOR_TAGS),
        _first_present(audiobook_tags.get, _WRITER_TAGS),
        audiobook_tags.get("composer"),
    )
    _store_series_tags(result, audiobook_tags)
    _store_rating(
        result,
        stars_from_fraction(_apev2_get_single(tags, "FMPS_RATING")),
        stars_from_number(_apev2_get_single(tags, "RATING")),
    )

    return result


def _asf_get_values(tags: ASFTags, name: str) -> list[str]:
    """
    Get the values of an ASF attribute as text.

    :param tags: ASFTags from mutagen.
    :param name: Attribute name (case sensitive).
    """
    values = tags.get(name, [])  # type: ignore[no-untyped-call]
    return [text for value in values if (text := str(value))]


def _parse_asf_tags(tags: ASFTags) -> dict[str, Any]:
    """
    Parse ASF tags (WMA files) from mutagen ASFTags object.

    Only the tags ffprobe does not read in full are parsed here.
    See: https://picard-docs.musicbrainz.org/en/appendices/tag_mapping.html

    :param tags: The ASFTags object from mutagen.
    """
    result: dict[str, Any] = {}

    # Author and WM/AlbumArtist may hold one value per artist, of which ffprobe keeps the first
    if len(artists := _asf_get_values(tags, "Author")) > 1:
        result["artists"] = artists
    if len(albumartists := _asf_get_values(tags, "WM/AlbumArtist")) > 1:
        result["albumartists"] = albumartists

    # the explicit WM/ARTISTS and WM/ALBUMARTISTS take precedence over these
    for name, key in _ASF_LIST_ATTRIBUTES:
        if values := _asf_get_values(tags, name):
            result[key] = values
    for name, key in _ASF_SINGLE_ATTRIBUTES:
        if values := _asf_get_values(tags, name):
            result[key] = values[0]

    # Compilation flag, which Picard writes as text instead of a bool
    if compilation := _asf_get_values(tags, "WM/IsCompilation"):
        result["compilation"] = "1" if compilation[0] in ("1", "True") else "0"

    # album type may be multi-value; join them
    if albumtypes := _asf_get_values(tags, "MusicBrainz/Album Type"):
        result["musicbrainzalbumtype"] = ";".join(albumtypes)

    _store_rating(
        result, stars_from_wma(_first_value(_asf_get_values(tags, "WM/SharedUserRating")))
    )

    return result


def parse_tags_mutagen(input_file: str, fd: int | None = None) -> dict[str, Any]:
    """
    Parse tags from an audio file using Mutagen.

    Supports Vorbis comments (FLAC, OGG), ID3 tags (MP3), MP4 tags (AAC/M4A/ALAC),
    APEv2 tags (WavPack, Musepack, Monkey's Audio) and ASF tags (WMA).

    :param input_file: Path to the audio file.
    :param fd: An open descriptor of the audio file to read it through instead of its path.
    """
    import mutagen  # noqa: PLC0415
    from mutagen._vorbis import VCommentDict  # noqa: PLC0415
    from mutagen.apev2 import APEv2  # noqa: PLC0415
    from mutagen.asf import ASFTags  # noqa: PLC0415
    from mutagen.id3 import ID3Tags  # noqa: PLC0415
    from mutagen.mp4 import MP4Tags  # noqa: PLC0415

    result: dict[str, Any] = {}
    try:
        if fd is None:
            audio = mutagen.File(input_file)
        else:
            # named after the file, so mutagen can also tell the format from its extension
            with open(input_file, "rb", opener=lambda *_: os.dup(fd)) as file:
                audio = mutagen.File(file)
        if audio is None or not audio.tags:
            return result

        # Check if MP4/M4A/AAC file (uses MP4Tags)
        if isinstance(audio.tags, MP4Tags):
            result = _parse_mp4_tags(audio.tags)
        # Check if Vorbis comments (FLAC, OGG Vorbis, OGG Opus, etc.)
        elif isinstance(audio.tags, VCommentDict):
            result = _parse_vorbis_tags(audio.tags)
        # Check if APEv2 tags (WavPack, Musepack, Monkey's Audio, etc.)
        elif isinstance(audio.tags, APEv2):
            result = _parse_apev2_tags(audio.tags)
        # Check if ID3 tags (MP3, AIFF, WAV, etc.)
        elif isinstance(audio.tags, ID3Tags):
            result = _parse_id3_tags(audio.tags)
        # Check if ASF tags (WMA)
        elif isinstance(audio.tags, ASFTags):
            result = _parse_asf_tags(audio.tags)

        return result
    except Exception as err:  # noqa: BLE001 - mutagen raises undocumented errors
        LOGGER.debug("Error parsing mutagen tags for %s: %s", input_file, err)
        return result


def _format_uses_apev2(format_name: str) -> bool:
    """
    Check if an audio format exclusively uses APEv2 tags.

    These formats ONLY use APEv2 tags and cannot have cover art detected by ffprobe's
    video stream detection (unlike ID3's APIC which shows as mjpeg/png stream).

    Formats checked: WavPack, Musepack, Monkey's Audio, OptimFROG, TAK.
    Note: MP3 is NOT included as MP3 files almost always use ID3 tags, which are
    already handled by ffprobe. Checking all MP3 files would impact performance.

    :param format_name: The format name from ffprobe (e.g., "wv", "ape", "mpc").
    """
    # Map ffprobe format names to our check
    # wv is WavPack, ape is Monkey's Audio, mpc/mpc8 is Musepack,
    # tak is TAK and ofr is OptimFROG
    apev2_only_formats = {"wv", "ape", "mpc", "mpc8", "tak", "ofr"}
    return format_name.lower() in apev2_only_formats


def get_apev2_image(input_file: str) -> bytes | None:
    """
    Extract cover art from APEv2 tags using mutagen.

    APEv2 tags (used by WavPack, Musepack, etc.) store cover art differently
    than ID3 tags. FFmpeg does not expose these as video streams, so we use
    mutagen for direct extraction.

    :param input_file: Path to the local audio file.
    """
    import mutagen  # noqa: PLC0415

    audio = mutagen.File(input_file)
    if audio is None or not hasattr(audio, "tags") or audio.tags is None:
        return None

    # APEv2 cover art can use various tag names
    cover_tag_names = [
        "Cover Art (Front)",
        "COVER ART (FRONT)",
        "Cover Art (front)",
        "cover art (front)",
        "COVERART",
        "coverart",
    ]

    for tag_name in cover_tag_names:
        if tag_name in audio.tags:
            cover_data = audio.tags[tag_name].value
            if isinstance(cover_data, bytes):
                # APEv2 cover art format: description\x00image_data
                null_index = cover_data.find(b"\x00")
                if null_index != -1:
                    # Extract image data after the null-terminated description
                    return cover_data[null_index + 1 :]
                # No description field, return entire data as image
                return cover_data
    return None


async def get_embedded_image(
    input_file: str,
    opener: Callable[[str, int], int] | None = None,
    verify_ssl: bool = True,
) -> bytes | None:
    """
    Return embedded image data.

    Input_file may be an existing local file or an http(s) URL; any other input
    (such as an ffmpeg protocol locator) yields None.

    :param input_file: The local file or http(s) URL holding the image.
    :param opener: Opens input_file like the opener of open(), with the os.open flags, and
        returns its descriptor; the file is then only read through that descriptor.
    :param verify_ssl: Whether the certificate of an https source must be verified.
    """
    if has_control_chars(input_file):
        return None
    if opener is None:
        return await _get_embedded_image(input_file, input_file, verify_ssl=verify_ssl)
    fd = await open_in_thread(opener, input_file, os.O_RDONLY)
    try:
        return await _get_embedded_image(
            input_file, descriptor_path(fd), (fd,), verify_ssl=verify_ssl
        )
    finally:
        os.close(fd)


async def _get_embedded_image(
    input_file: str, source: str, pass_fds: tuple[int, ...] = (), verify_ssl: bool = True
) -> bytes | None:
    """Return the image embedded in input_file, read from source (opened with pass_fds)."""
    is_url = input_file.startswith(("http://", "https://"))
    if not is_url and not await asyncio.to_thread(os.path.isfile, source):
        return None
    # For APEv2-only formats, use mutagen since FFmpeg cannot extract APEv2 cover art
    # Only check files with extensions that exclusively use APEv2 tags to avoid
    # unnecessary blocking I/O for MP3/FLAC/OGG/etc files
    if not is_url:
        # Check file extension to determine if it's an APEv2-only format
        ext = input_file.lower().rsplit(".", 1)[-1] if "." in input_file else ""
        if _format_uses_apev2(ext):
            if img_data := await asyncio.to_thread(get_apev2_image, source):
                return img_data
        # FFmpeg skips MP4 cover art that has no image type, as Chapter and Verse writes it
        if ext in ("m4a", "m4b", "mp4") and (
            img_data := await asyncio.to_thread(_get_mp4_image, source)
        ):
            return img_data

    # Use FFmpeg for all other cases (URLs, ID3 tags, Vorbis comments, etc.)
    args = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        # applies to the input it precedes: a local file may not reach the network and a
        # URL may not open local files, whatever either of them references
        "-protocol_whitelist",
        "http,https,tcp,tls" if is_url else "file",
        *tls_verify_args(source, verify_ssl),
        *user_agent_args(source),
        "-i",
        source,
        "-an",
        "-vcodec",
        "mjpeg",
        "-f",
        "mjpeg",
        "-",
    ]
    async with AsyncProcess(
        args, stdin=False, stdout=True, stderr=None, name="ffmpeg_image", pass_fds=pass_fds
    ) as ffmpeg:
        return await ffmpeg.read(-1)


async def write_replaygain_track_gain(path: str, track_gain_db: float) -> bool:
    """
    Write the REPLAYGAIN_TRACK_GAIN tag to an audio file.

    Returns True when the tag was successfully written and saved, False
    when the file format is unsupported or the file cannot be written to.

    :param path: Absolute path to the audio file.
    :param track_gain_db: ReplayGain value in dB (gain correction, not loudness).
    """
    return await asyncio.to_thread(_write_replaygain_track_gain_sync, path, track_gain_db)


def _write_replaygain_track_gain_sync(path: str, track_gain_db: float) -> bool:
    import mutagen  # noqa: PLC0415
    from mutagen._vorbis import VCommentDict  # noqa: PLC0415
    from mutagen.apev2 import APEv2  # noqa: PLC0415

    # TXXX and UFID are ID3 frame classes pulled into mutagen.id3 via a dynamic
    # frames-table import that mypy's stubs do not follow, hence the attr-defined
    # ignores on the mutagen.id3 imports here and below.
    from mutagen.id3 import ID3, TXXX  # noqa: PLC0415
    from mutagen.mp4 import AtomDataType, MP4FreeForm, MP4Tags  # noqa: PLC0415

    try:
        audio = mutagen.File(path)
    except Exception as err:  # noqa: BLE001 - mutagen raises undocumented errors
        LOGGER.debug("mutagen could not open %s: %s", path, err)
        return False
    if audio is None:
        return False

    if audio.tags is None:
        try:
            audio.add_tags()
        except Exception as err:  # noqa: BLE001 - mutagen raises undocumented errors
            LOGGER.debug("could not initialise tags on %s: %s", path, err)
            return False

    # ReplayGain 2.0 format: "-5.30 dB" (two decimals, space, dB suffix)
    gain_str = f"{track_gain_db:.2f} dB"
    tags = audio.tags

    try:
        if isinstance(tags, ID3):
            tags.delall("TXXX:REPLAYGAIN_TRACK_GAIN")  # type: ignore[no-untyped-call]
            tags.add(  # type: ignore[no-untyped-call]
                TXXX(  # type: ignore[no-untyped-call]
                    encoding=3, desc="REPLAYGAIN_TRACK_GAIN", text=gain_str
                )
            )
        elif isinstance(tags, MP4Tags):
            tags["----:com.apple.iTunes:REPLAYGAIN_TRACK_GAIN"] = [
                MP4FreeForm(  # type: ignore[no-untyped-call]
                    gain_str.encode("utf-8"), dataformat=AtomDataType.UTF8
                )
            ]
        elif isinstance(tags, (VCommentDict, APEv2)):
            tags["REPLAYGAIN_TRACK_GAIN"] = gain_str
        else:
            return False
        audio.save()
        return True
    except (OSError, PermissionError) as err:
        LOGGER.debug("could not write replaygain tag to %s: %s", path, err)
        return False
    except Exception as err:  # noqa: BLE001 - mutagen raises undocumented errors
        LOGGER.warning("unexpected failure writing replaygain tag to %s: %s", path, err)
        return False


async def write_identifier_tags(
    path: str,
    *,
    mbid: str | None = None,
    acoustid: str | None = None,
    isrcs: list[str] | None = None,
    artist_mbids: list[str] | None = None,
) -> bool:
    """
    Write any combination of identifier tags to an audio file in a single open/save cycle.

    Supported identifiers: MusicBrainz Recording Id, AcoustID, ISRCs, MusicBrainz Artist Ids.
    Only identifiers passed as non-empty arguments are written; the rest are left untouched.

    Returns True when at least one tag was applied and the file was saved, False otherwise.

    :param path: Absolute path to the audio file.
    :param mbid: MusicBrainz Recording UUID to persist.
    :param acoustid: AcoustID UUID to persist.
    :param isrcs: ISRC codes to persist.
    :param artist_mbids: MusicBrainz Artist UUIDs to persist.
    """
    return await asyncio.to_thread(
        _write_identifier_tags_sync,
        path,
        mbid=mbid,
        acoustid=acoustid,
        isrcs=isrcs,
        artist_mbids=artist_mbids,
    )


def _open_mutagen_for_write(path: str) -> Any | None:
    """Open a file for tag writing, returning the mutagen object or None on failure."""
    import mutagen  # noqa: PLC0415

    try:
        audio = mutagen.File(path)
    # Broad: mutagen.File can raise format-specific parse errors, struct errors,
    # and IOError variants whose hierarchy is not stable across mutagen versions.
    except Exception as err:  # noqa: BLE001 - mutagen raises undocumented errors
        LOGGER.debug("mutagen could not open %s: %s", path, err)
        return None
    if audio is None:
        return None
    if audio.tags is None:
        try:
            audio.add_tags()
        # Broad: add_tags() can raise per-format exceptions that don't share a base class.
        except Exception as err:  # noqa: BLE001 - mutagen raises undocumented errors
            LOGGER.debug("could not initialise tags on %s: %s", path, err)
            return None
    return audio


def _write_identifier_tags_sync(
    path: str,
    *,
    mbid: str | None,
    acoustid: str | None,
    isrcs: list[str] | None,
    artist_mbids: list[str] | None,
) -> bool:
    audio = _open_mutagen_for_write(path)
    if audio is None:
        return False
    tags = audio.tags

    applied = False
    if mbid:
        applied = _apply_mbid_tag(tags, mbid) or applied
    if acoustid:
        applied = _apply_acoustid_tag(tags, acoustid) or applied
    if isrcs:
        applied = _apply_isrc_tag(tags, isrcs) or applied
    if artist_mbids:
        applied = _apply_artist_mbid_tag(tags, artist_mbids) or applied

    if not applied:
        return False

    try:
        audio.save()
        return True
    except (OSError, PermissionError) as err:
        LOGGER.debug("could not save identifier tags to %s: %s", path, err)
        return False
    # Broad boundary: mutagen's save() can raise per-format exceptions; logged as
    # warning so unexpected surprises are visible but never crash the scan.
    except Exception as err:  # noqa: BLE001 - mutagen raises undocumented errors
        LOGGER.warning("unexpected failure saving identifier tags to %s: %s", path, err)
        return False


def _apply_mbid_tag(tags: Any, mbid: str) -> bool:
    from mutagen._vorbis import VCommentDict  # noqa: PLC0415
    from mutagen.apev2 import APEv2  # noqa: PLC0415
    from mutagen.id3 import ID3, UFID  # noqa: PLC0415
    from mutagen.mp4 import AtomDataType, MP4FreeForm, MP4Tags  # noqa: PLC0415

    try:
        if isinstance(tags, ID3):
            # MusicBrainz Recording Id lives in a UFID frame (Picard convention).
            tags.delall("UFID:http://musicbrainz.org")  # type: ignore[no-untyped-call]
            tags.add(  # type: ignore[no-untyped-call]
                UFID(  # type: ignore[no-untyped-call]
                    owner="http://musicbrainz.org", data=mbid.encode("ascii")
                )
            )
        elif isinstance(tags, MP4Tags):
            tags["----:com.apple.iTunes:MusicBrainz Track Id"] = [
                MP4FreeForm(  # type: ignore[no-untyped-call]
                    mbid.encode("utf-8"), dataformat=AtomDataType.UTF8
                )
            ]
        elif isinstance(tags, (VCommentDict, APEv2)):
            # historic naming: this key holds the MusicBrainz Recording UUID, not the
            # track-in-release ID despite being spelled MUSICBRAINZ_TRACKID.
            tags["MUSICBRAINZ_TRACKID"] = mbid
        else:
            return False
        return True
    # Broad: mutagen's tag APIs are untyped and per-format exceptions don't share a base.
    except Exception as err:  # noqa: BLE001 - mutagen raises undocumented errors
        LOGGER.warning("unexpected failure applying MusicBrainz Recording Id: %s", err)
        return False


def _apply_acoustid_tag(tags: Any, acoustid: str) -> bool:
    from mutagen._vorbis import VCommentDict  # noqa: PLC0415
    from mutagen.apev2 import APEv2  # noqa: PLC0415
    from mutagen.id3 import ID3, TXXX  # noqa: PLC0415
    from mutagen.mp4 import AtomDataType, MP4FreeForm, MP4Tags  # noqa: PLC0415

    try:
        if isinstance(tags, ID3):
            tags.delall("TXXX:Acoustid Id")  # type: ignore[no-untyped-call]
            tags.add(  # type: ignore[no-untyped-call]
                TXXX(  # type: ignore[no-untyped-call]
                    encoding=3, desc="Acoustid Id", text=acoustid
                )
            )
        elif isinstance(tags, MP4Tags):
            tags["----:com.apple.iTunes:Acoustid Id"] = [
                MP4FreeForm(  # type: ignore[no-untyped-call]
                    acoustid.encode("utf-8"), dataformat=AtomDataType.UTF8
                )
            ]
        elif isinstance(tags, (VCommentDict, APEv2)):
            # Picard tag map: ACOUSTID_ID for both Vorbis Comments and APEv2.
            tags["ACOUSTID_ID"] = acoustid
        else:
            return False
        return True
    except Exception as err:  # noqa: BLE001 - mutagen raises undocumented errors
        LOGGER.warning("unexpected failure applying Acoustid Id: %s", err)
        return False


def _apply_isrc_tag(tags: Any, isrcs: list[str]) -> bool:
    from mutagen._vorbis import VCommentDict  # noqa: PLC0415
    from mutagen.apev2 import APEv2  # noqa: PLC0415
    from mutagen.id3 import ID3, TSRC  # noqa: PLC0415
    from mutagen.mp4 import AtomDataType, MP4FreeForm, MP4Tags  # noqa: PLC0415

    try:
        if isinstance(tags, ID3):
            # TSRC is ID3's dedicated ISRC frame; ID3v2.4 supports multiple values.
            tags.delall("TSRC")  # type: ignore[no-untyped-call]
            tags.add(TSRC(encoding=3, text=list(isrcs)))  # type: ignore[no-untyped-call]
        elif isinstance(tags, MP4Tags):
            tags["----:com.apple.iTunes:ISRC"] = [
                MP4FreeForm(  # type: ignore[no-untyped-call]
                    isrc.encode("utf-8"), dataformat=AtomDataType.UTF8
                )
                for isrc in isrcs
            ]
        elif isinstance(tags, (VCommentDict, APEv2)):
            tags["ISRC"] = list(isrcs)
        else:
            return False
        return True
    except Exception as err:  # noqa: BLE001 - mutagen raises undocumented errors
        LOGGER.warning("unexpected failure applying ISRC: %s", err)
        return False


def _apply_artist_mbid_tag(tags: Any, artist_mbids: list[str]) -> bool:
    from mutagen._vorbis import VCommentDict  # noqa: PLC0415
    from mutagen.apev2 import APEv2  # noqa: PLC0415
    from mutagen.id3 import ID3, TXXX  # noqa: PLC0415
    from mutagen.mp4 import AtomDataType, MP4FreeForm, MP4Tags  # noqa: PLC0415

    try:
        if isinstance(tags, ID3):
            tags.delall("TXXX:MusicBrainz Artist Id")  # type: ignore[no-untyped-call]
            tags.add(  # type: ignore[no-untyped-call]
                TXXX(  # type: ignore[no-untyped-call]
                    encoding=3, desc="MusicBrainz Artist Id", text=list(artist_mbids)
                )
            )
        elif isinstance(tags, MP4Tags):
            tags["----:com.apple.iTunes:MusicBrainz Artist Id"] = [
                MP4FreeForm(  # type: ignore[no-untyped-call]
                    artist_id.encode("utf-8"), dataformat=AtomDataType.UTF8
                )
                for artist_id in artist_mbids
            ]
        elif isinstance(tags, (VCommentDict, APEv2)):
            tags["MUSICBRAINZ_ARTISTID"] = list(artist_mbids)
        else:
            return False
        return True
    except Exception as err:  # noqa: BLE001 - mutagen raises undocumented errors
        LOGGER.warning("unexpected failure applying MusicBrainz Artist Id: %s", err)
        return False


def _parse_replaygain_gain(value: str) -> float:
    """
    Return the gain in dB of a ReplayGain gain tag.

    Accepts the standard form ("-5.30 dB") as well as the variants taggers write
    without a space before the unit ("-5.30dB") or without the unit at all ("-5.30").

    :param value: The raw tag value.
    :raises ValueError: When the value holds no number.
    """
    value = value.strip()
    if value[-2:].lower() == "db":
        value = value[:-2]
    return float(value)


def _parse_release_date(value: str) -> datetime | None:
    """Return a date tag as a datetime, or None if it does not hold a date."""
    value = value.strip()
    with suppress(ValueError):
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    # a date can be tagged to the month or to the year alone, which taggers write through as is
    if len(value) >= 7:
        with suppress(ValueError):
            return datetime.strptime(value[:7], "%Y-%m").replace(tzinfo=UTC)
    if len(value) >= 4 and (year := try_parse_int(value[:4], None)):
        with suppress(ValueError):
            return datetime(year, 1, 1, tzinfo=UTC)
    return None


def _get_mp4_image(path: str) -> bytes | None:
    """Return the first cover image of an MP4 file, or None when it has none or cannot be read."""
    from mutagen.mp4 import MP4  # noqa: PLC0415

    try:
        audio = MP4(path)  # type: ignore[no-untyped-call]
    except Exception as err:  # noqa: BLE001 - mutagen raises undocumented errors
        LOGGER.debug("Error reading cover art from %s: %s", path, err)
        return None
    covers = audio.tags.get("covr") if audio.tags else None
    return bytes(covers[0]) if covers else None
