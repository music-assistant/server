"""Turning what MPD reports about songs and playlists into Music Assistant media items."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote, unquote

from music_assistant_models.enums import ContentType, ExternalID, ImageType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    MediaItemImage,
    Playlist,
    ProviderMapping,
    Track,
    UniqueList,
)

from music_assistant.constants import UNKNOWN_ARTIST
from music_assistant.helpers.tags import AudioTags, clean_mbid
from music_assistant.helpers.util import parse_title_and_version, try_parse_int

# prefix of the image path of an album, which names the album instead of a song
ALBUM_IMAGE_PREFIX = "album:"

# keys of a song that describe the file, not its tags
_FILE_KEYS = frozenset(
    {"file", "last-modified", "added", "format", "time", "duration", "range", "directory"}
)
# multi-valued tags that AudioTags reads as a list under a key of their own
_LIST_TAGS = {"artist": "artists", "albumartist": "albumartists"}


class SongParser:
    """Parses the songs and playlists of one MPD server for one provider instance."""

    def __init__(self, instance_id: str, domain: str) -> None:
        """
        Initialize the parser.

        :param instance_id: The instance id of the provider.
        :param domain: The domain of the provider.
        """
        self.instance_id = instance_id
        self.domain = domain

    def track(self, song: dict[str, Any]) -> Track:
        """
        Return the track of a song of the MPD database.

        :param song: The song, as MPD reports it, e.g. by find or lsinfo.
        """
        uri = str(song["file"])
        if is_stream_uri(uri):
            return self.stream_track(song)
        tags = song_tags(song)
        name, version = parse_title_and_version(tags.title, tags.version)
        track = Track(
            item_id=uri,
            provider=self.instance_id,
            name=name,
            version=version,
            sort_name=tags.title_sort,
            duration=tags.duration or 0,
            disc_number=tags.disc or 0,
            disc_subtitle=tags.disc_subtitle,
            track_number=tags.track or 0,
            provider_mappings={
                ProviderMapping(
                    item_id=uri,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    audio_format=AudioFormat(
                        content_type=ContentType.try_parse(PurePosixPath(uri).suffix or "?"),
                        sample_rate=tags.sample_rate,
                        bit_depth=tags.bits_per_sample,
                        channels=tags.channels,
                    ),
                    details=_first(song, "last-modified"),
                )
            },
        )
        track.album = self.album(song)
        track.artists = UniqueList(
            self._artists(
                tags.artists or (UNKNOWN_ARTIST,),
                tags.musicbrainz_artistids,
                tags.artist_sort_names,
            )
        )
        if track.album is None:
            # without an album there is no album image to fall back to
            track.metadata.add_image(self._image(uri))
        if recording_mbid := clean_mbid(tags.musicbrainz_recordingid, uri):
            track.mbid = recording_mbid
        if release_track_mbid := clean_mbid(tags.musicbrainz_releasetrackid, uri):
            track.external_ids.add((ExternalID.MB_TRACK, release_track_mbid))
        track.metadata.genres = set(tags.genres)
        track.metadata.release_date = tags.release_date
        track.metadata.grouping = tags.get("grouping")
        track.metadata.description = tags.get("comment")
        return track

    def album(self, song: dict[str, Any]) -> Album | None:
        """
        Return the album a song belongs to, None if it has no album tag.

        :param song: The song, as MPD reports it.
        """
        if (prov_album_id := album_id(song)) is None:
            return None
        tags = song_tags(song)
        name, version = parse_title_and_version(str(tags.album), tags.version)
        album = Album(
            item_id=prov_album_id,
            provider=self.instance_id,
            name=name,
            version=version,
            sort_name=tags.album_sort,
            year=tags.year,
            album_type=tags.album_type,
            provider_mappings={
                ProviderMapping(
                    item_id=prov_album_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                )
            },
        )
        if tags.album_artists:
            album.artists = UniqueList(
                self._artists(
                    tags.album_artists,
                    tags.musicbrainz_albumartistids,
                    tags.album_artist_sort_names,
                )
            )
        else:
            album.artists = UniqueList(
                self._artists(
                    (tags.artists or (UNKNOWN_ARTIST,))[:1],
                    tags.musicbrainz_artistids[:1],
                    tags.artist_sort_names[:1],
                )
            )
        album.metadata.add_image(self._image(ALBUM_IMAGE_PREFIX + prov_album_id))
        if album_mbid := clean_mbid(tags.musicbrainz_albumid, str(song["file"])):
            album.mbid = album_mbid
        if releasegroup_mbid := clean_mbid(tags.musicbrainz_releasegroupid, str(song["file"])):
            album.add_external_id(ExternalID.MB_RELEASEGROUP, releasegroup_mbid)
        if tags.barcode:
            album.external_ids.add((ExternalID.BARCODE, tags.barcode))
        return album

    def artist(self, name: str, mbid: str | None = None, sort_name: str | None = None) -> Artist:
        """
        Return the artist of a name.

        :param name: The name of the artist, as the tags give it.
        :param mbid: The MusicBrainz id of the artist, if the tags give one.
        :param sort_name: The sort name of the artist, if the tags give one.
        """
        artist = Artist(
            item_id=name,
            provider=self.instance_id,
            name=name,
            sort_name=sort_name,
            provider_mappings={
                ProviderMapping(
                    item_id=name,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                )
            },
        )
        if cleaned_mbid := clean_mbid(mbid, f"tags of artist {name}"):
            artist.mbid = cleaned_mbid
        return artist

    def stream_track(self, entry: dict[str, Any]) -> Track:
        """
        Return the track of a stream URL of a stored playlist, such as a web radio station.

        :param entry: The playlist entry, as MPD reports it.
        """
        url = str(entry["file"])
        return Track(
            item_id=url,
            provider=self.instance_id,
            name=_first(entry, "title") or _first(entry, "name") or url,
            provider_mappings={
                ProviderMapping(
                    item_id=url,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                )
            },
        )

    def playlist(self, name: str, is_editable: bool) -> Playlist:
        """
        Return the playlist of a stored playlist of MPD.

        :param name: The name of the stored playlist.
        :param is_editable: Whether the provider may change the playlist.
        """
        return Playlist(
            item_id=name,
            provider=self.instance_id,
            name=name,
            owner="MPD",
            is_editable=is_editable,
            provider_mappings={
                ProviderMapping(
                    item_id=name,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                )
            },
        )

    def _artists(
        self, names: tuple[str, ...], mbids: tuple[str, ...], sort_names: tuple[str, ...]
    ) -> list[Artist]:
        """
        Return the artists of names, with the MusicBrainz ids and sort names given in tags.

        :param names: The artist names.
        :param mbids: The MusicBrainz ids, used only if there is one per name.
        :param sort_names: The sort names, used only if there is one per name.
        """
        if len(mbids) != len(names):
            mbids = ()
        if len(sort_names) != len(names):
            sort_names = ()
        return [
            self.artist(
                name,
                mbids[index] if mbids else None,
                sort_names[index] if sort_names else None,
            )
            for index, name in enumerate(names)
        ]

    def _image(self, path: str) -> MediaItemImage:
        """
        Return an image that the provider resolves through MPD.

        :param path: A song uri, or an album id behind ALBUM_IMAGE_PREFIX.
        """
        return MediaItemImage(
            type=ImageType.THUMB,
            path=path,
            provider=self.instance_id,
            remotely_accessible=False,
        )


def is_stream_uri(uri: str) -> bool:
    """
    Return whether a song uri is an http(s) stream URL rather than a file of the music directory.

    Other URLs, such as file:// ones, are never streamed as they are: they would let a stored
    playlist point outside the music directory.

    :param uri: The uri of the song.
    """
    return uri.lower().startswith(("http://", "https://"))


def album_id(song: dict[str, Any]) -> str | None:
    """
    Return the provider id of the album a song belongs to, None if it has no album tag.

    The album is identified by the album artist (or else the first of the artists) and the
    album name, the way MPD clients group albums.

    :param song: The song, as MPD reports it.
    """
    if not (album := _first(song, "album")):
        return None
    artist = _first(song, "albumartist")
    if not artist and _first(song, "artist"):
        # the first of the artists the tag names: "Singer feat. Guest" is on Singer's album
        artist = (song_tags(song).artists or ("",))[0]
    return f"{quote(artist or '', safe='')}/{quote(album, safe='')}"


def split_album_id(prov_album_id: str) -> tuple[str, str]:
    """
    Return the artist and album name an album id is made of.

    :param prov_album_id: The provider id of the album.
    :raises MediaNotFoundError: If the id is no album id of this provider.
    """
    artist, separator, album = prov_album_id.partition("/")
    if not separator or not album or "/" in album:
        raise MediaNotFoundError(f"Invalid album id: {prov_album_id}")
    return unquote(artist), unquote(album)


def song_tags(song: dict[str, Any]) -> AudioTags:
    """
    Return the tags of a song, in the form Music Assistant reads the tags of audio files.

    :param song: The song, as MPD reports it.
    """
    tags: dict[str, Any] = {}
    for key, value in song.items():
        if key in _FILE_KEYS:
            continue
        # MPD names the MusicBrainz tags musicbrainz_albumid, AudioTags musicbrainzalbumid
        tag = key.lower().replace("_", "")
        if isinstance(value, list):
            if tag in _LIST_TAGS:
                tags[_LIST_TAGS[tag]] = value
            tags[tag] = ";".join(value)
        else:
            tags[tag] = value
    sample_rate, bit_depth, channels = _audio_format(_first(song, "format"))
    duration = _first(song, "duration") or _first(song, "time")
    return AudioTags(
        raw=song,
        sample_rate=sample_rate,
        channels=channels,
        bits_per_sample=bit_depth,
        format=PurePosixPath(str(song.get("file", ""))).suffix.lstrip("."),
        bit_rate=None,
        duration=float(duration) if duration else None,
        tags=tags,
        has_cover_image=False,
        filename=str(song.get("file", "")),
    )


def _audio_format(value: str | None) -> tuple[int, int, int]:
    """
    Return sample rate, bit depth and channels of an MPD audio format such as "44100:16:2".

    :param value: The format, as MPD reports it; the bit depth may be "f" for floating point.
    """
    parts = (value or "").split(":")
    if len(parts) != 3:
        return 44100, 16, 2
    sample_rate = try_parse_int(parts[0], None) or 44100
    bit_depth = 32 if parts[1] == "f" else try_parse_int(parts[1], None) or 16
    channels = try_parse_int(parts[2], None) or 2
    return sample_rate, bit_depth, channels


def _first(song: dict[str, Any], key: str) -> str | None:
    """
    Return the first value of a tag of a song, None if it has none.

    :param song: The song, as MPD reports it.
    :param key: The (lower case) MPD tag name.
    """
    value = song.get(key)
    if isinstance(value, list):
        value = value[0] if value else None
    return str(value) if value else None
