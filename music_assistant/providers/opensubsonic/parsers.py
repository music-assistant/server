"""Parse objects from py-opensonic into Music Assistant types."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from music_assistant_models.enums import (
    AlbumType,
    ContentType,
    ImageType,
    LinkType,
    LyricsKind,
    MediaType,
)
from music_assistant_models.errors import InvalidDataError, MediaNotFoundError
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    ItemMapping,
    MediaItemImage,
    MediaItemLink,
    MediaItemLyrics,
    MediaItemLyricsAgent,
    MediaItemLyricsLine,
    MediaItemLyricsWord,
    MediaItemMetadata,
    Playlist,
    Podcast,
    PodcastEpisode,
    ProviderMapping,
    Radio,
    Track,
)

from music_assistant.constants import DEFAULT_AUDIOBOOK_PODCAST_GENRE, UNKNOWN_ARTIST
from music_assistant.helpers.lyrics import TrackLyrics
from music_assistant.helpers.rating import stars_from_scale
from music_assistant.helpers.tags import clean_mbid
from music_assistant.helpers.util import infer_album_type, parse_title_and_version

if TYPE_CHECKING:
    from libopensonic.media import AlbumID3 as SonicAlbum
    from libopensonic.media import AlbumInfo as SonicAlbumInfo
    from libopensonic.media import ArtistID3 as SonicArtist
    from libopensonic.media import ArtistInfo2 as SonicArtistInfo
    from libopensonic.media import Child as SonicSong
    from libopensonic.media import InternetRadioStation as SonicRadio
    from libopensonic.media import Playlist as SonicPlaylist
    from libopensonic.media import PodcastChannel as SonicPodcast
    from libopensonic.media import PodcastEpisode as SonicEpisode
    from libopensonic.media import StructuredLyrics


UNKNOWN_ARTIST_ID = "fake_artist_unknown"


# Because of some subsonic API weirdness, we have to lookup any podcast episode by finding it in
# the list of episodes in a channel, to facilitate, we will use both the episode id and the
# channel id concatenated as an episode id to MA
EP_CHAN_SEP = "$!$"


# We need the following prefix because of the way that Navidrome reports artists for individual
# tracks on Various Artists albums, see the note in the _parse_track() method and the handling
# in get_artist()
NAVI_VARIOUS_PREFIX = "MA-NAVIDROME-"


SUBSONIC_DOMAIN = "opensubsonic"

# Subsonic rates in whole stars, 1 to 5
HIGHEST_USER_RATING = 5


def get_item_mapping(instance_id: str, media_type: MediaType, key: str, name: str) -> ItemMapping:
    """Construct an ItemMapping for the specified media."""
    return ItemMapping(
        media_type=media_type,
        item_id=key,
        provider=instance_id,
        name=name,
    )


def parse_track(  # noqa: C901, PLR0912, PLR0915
    logger: logging.Logger,
    instance_id: str,
    sonic_song: SonicSong,
    album: Album | ItemMapping | None = None,
    lyrics: TrackLyrics | None = None,
) -> Track:
    """Parse an OpenSubsonic.Child into an MA Track."""
    # Unfortunately, the Song response type is not defined in the open subsonic spec so we have
    # implementations which disagree about where the album id for this song should be stored.
    # We accept either song.ablum_id or song.parent but prefer album_id.
    if not album:
        if sonic_song.album_id and sonic_song.album:
            album = get_item_mapping(
                instance_id, MediaType.ALBUM, sonic_song.album_id, sonic_song.album
            )
        elif sonic_song.parent and sonic_song.album:
            album = get_item_mapping(
                instance_id, MediaType.ALBUM, sonic_song.parent, sonic_song.album
            )

    metadata: MediaItemMetadata = MediaItemMetadata()

    if sonic_song.cover_art:
        metadata.add_image(
            MediaItemImage(
                type=ImageType.THUMB,
                path=sonic_song.cover_art,
                provider=instance_id,
                remotely_accessible=False,
            )
        )

    if lyrics:
        metadata.lyrics, metadata.lrc_lyrics, metadata.word_lyrics = lyrics

    if sonic_song.explicit_status and sonic_song.explicit_status != "clean":
        metadata.explicit = True

    if sonic_song.genre:
        if not metadata.genres:
            metadata.genres = set()
        metadata.genres.add(sonic_song.genre)

    if sonic_song.genres:
        if not metadata.genres:
            metadata.genres = set()
        for g in sonic_song.genres:
            metadata.genres.add(g.name)

    if sonic_song.moods:
        metadata.mood = sonic_song.moods[0]

    metadata.rating = stars_from_scale(sonic_song.user_rating, HIGHEST_USER_RATING)

    if sonic_song.contributors:
        if not metadata.performers:
            metadata.performers = set()
        for c in sonic_song.contributors:
            metadata.performers.add(c.artist.name)

    if isinstance(album, Album) and album.version:
        name = sonic_song.title
        version = album.version
    else:
        name, version = parse_title_and_version(sonic_song.title)

    track = Track(
        item_id=sonic_song.id,
        provider=instance_id,
        name=name,
        version=version,
        album=album,
        duration=sonic_song.duration or 0,
        disc_number=sonic_song.disc_number or 0,
        favorite=True if sonic_song.starred else None,
        metadata=metadata,
        provider_mappings={
            ProviderMapping(
                item_id=sonic_song.id,
                provider_domain=SUBSONIC_DOMAIN,
                provider_instance=instance_id,
                available=True,
                audio_format=AudioFormat(
                    content_type=ContentType.try_parse(sonic_song.content_type or "?"),
                    sample_rate=sonic_song.sampling_rate or 44100,
                    bit_depth=sonic_song.bit_depth or 16,
                    channels=sonic_song.channel_count or 2,
                    bit_rate=sonic_song.bit_rate,
                ),
            )
        },
        track_number=sonic_song.track or 0,
    )

    if mbid := clean_mbid(sonic_song.music_brainz_id, sonic_song.path or f"track {name}", logger):
        track.mbid = mbid

    if sonic_song.sort_name:
        track.sort_name = sonic_song.sort_name

    # We need to find an artist for this track but various implementations seem to disagree
    # about where the artist with the valid ID needs to be found. We will add any artist with
    # an ID and only use UNKNOWN if none are found.

    if sonic_song.artist_id:
        track.artists.append(
            get_item_mapping(
                instance_id,
                MediaType.ARTIST,
                sonic_song.artist_id,
                sonic_song.artist or UNKNOWN_ARTIST,
            )
        )

    if sonic_song.artists:
        for entry in sonic_song.artists:
            if entry.id == sonic_song.artist_id:
                continue
            if entry.id is not None and entry.name is not None:
                track.artists.append(
                    get_item_mapping(instance_id, MediaType.ARTIST, entry.id, entry.name)
                )

    if not track.artists:
        if sonic_song.artist and not sonic_song.artist_id:
            # This is how Navidrome handles tracks from albums which are marked
            # 'Various Artists'. Unfortunately, we cannot lookup this artist independently
            # because it will not have an entry in the artists table so the best we can do it
            # add a 'fake' id with the proper artist name and have get_artist() check for this
            # id and handle it locally.
            fake_id = f"{NAVI_VARIOUS_PREFIX}{sonic_song.artist}"
            artist = Artist(
                item_id=fake_id,
                provider=SUBSONIC_DOMAIN,
                name=sonic_song.artist,
                provider_mappings={
                    ProviderMapping(
                        item_id=fake_id,
                        provider_domain=SUBSONIC_DOMAIN,
                        provider_instance=instance_id,
                    )
                },
            )
        else:
            logger.info(
                "Unable to find artist ID for track '%s' with ID '%s'.",
                sonic_song.title,
                sonic_song.id,
            )
            artist = Artist(
                item_id=UNKNOWN_ARTIST_ID,
                name=UNKNOWN_ARTIST,
                provider=instance_id,
                provider_mappings={
                    ProviderMapping(
                        item_id=UNKNOWN_ARTIST_ID,
                        provider_domain=SUBSONIC_DOMAIN,
                        provider_instance=instance_id,
                    )
                },
            )

        track.artists.append(artist)
    return track


def parse_artist(
    instance_id: str,
    sonic_artist: SonicArtist,
    sonic_info: SonicArtistInfo | None = None,
    logger: logging.Logger | None = None,
) -> Artist:
    """Parse artist and artistInfo into a Music Assistant Artist."""
    metadata: MediaItemMetadata = MediaItemMetadata()

    if sonic_artist.cover_art:
        metadata.add_image(
            MediaItemImage(
                type=ImageType.THUMB,
                path=sonic_artist.cover_art,
                provider=instance_id,
                remotely_accessible=False,
            )
        )

    if sonic_info:
        if sonic_info.biography:
            metadata.description = sonic_info.biography

    artist = Artist(
        item_id=sonic_artist.id,
        name=sonic_artist.name,
        metadata=metadata,
        provider=SUBSONIC_DOMAIN,
        favorite=True if sonic_artist.starred else None,
        provider_mappings={
            ProviderMapping(
                item_id=sonic_artist.id,
                provider_domain=SUBSONIC_DOMAIN,
                provider_instance=instance_id,
            )
        },
        sort_name=sonic_artist.sort_name,
    )

    if mbid := clean_mbid(sonic_artist.music_brainz_id, f"artist {sonic_artist.name}", logger):
        artist.mbid = mbid

    return artist


def _map_release_type(sonic_album: SonicAlbum) -> AlbumType | None:
    """Map a release_type into AlbumType."""
    if sonic_album.release_types:
        # Convert release_types to lowercase, for comparisons
        lower_types = [item.lower() for item in sonic_album.release_types]

        for ma_album_type in (
            AlbumType.LIVE,
            AlbumType.SOUNDTRACK,
            AlbumType.COMPILATION,
            AlbumType.EP,
            AlbumType.SINGLE,
            AlbumType.ALBUM,
        ):
            if ma_album_type.value in lower_types:
                return ma_album_type
    return None


def parse_album(
    logger: logging.Logger,
    instance_id: str,
    sonic_album: SonicAlbum,
    sonic_info: SonicAlbumInfo | None = None,
) -> Album:
    """Parse album and albumInfo into a Music Assistant Album."""
    metadata: MediaItemMetadata = MediaItemMetadata()

    if sonic_album.cover_art:
        metadata.add_image(
            MediaItemImage(
                type=ImageType.THUMB,
                path=sonic_album.cover_art,
                provider=instance_id,
                remotely_accessible=False,
            ),
        )

    if sonic_info:
        if sonic_info.notes:
            metadata.description = sonic_info.notes

    if sonic_album.genre:
        if not metadata.genres:
            metadata.genres = set()
        metadata.genres.add(sonic_album.genre)

    if sonic_album.genres:
        if not metadata.genres:
            metadata.genres = set()
        for g in sonic_album.genres:
            metadata.genres.add(g.name)

    if sonic_album.moods:
        metadata.mood = sonic_album.moods[0]

    metadata.rating = stars_from_scale(sonic_album.user_rating, HIGHEST_USER_RATING)

    if sonic_album.version:
        name = sonic_album.name
        version = sonic_album.version
    else:
        name, version = parse_title_and_version(sonic_album.name)
        # A name that is only a bracketed version, like Navidrome's "[Unknown Album]",
        # stays whole: tracks take the album version as their own.
        if not name:
            name, version = sonic_album.name, ""

    album = Album(
        item_id=sonic_album.id,
        provider=SUBSONIC_DOMAIN,
        metadata=metadata,
        name=name,
        version=version,
        favorite=True if sonic_album.starred else None,
        provider_mappings={
            ProviderMapping(
                item_id=sonic_album.id,
                provider_domain=SUBSONIC_DOMAIN,
                provider_instance=instance_id,
            )
        },
        year=sonic_album.year,
    )

    if sonic_album.sort_name:
        album.sort_name = sonic_album.sort_name

    if mbid := clean_mbid(sonic_album.music_brainz_id, f"album {sonic_album.name}", logger):
        album.mbid = mbid

    if sonic_album.artist_id:
        album.artists.append(
            ItemMapping(
                media_type=MediaType.ARTIST,
                item_id=sonic_album.artist_id,
                provider=instance_id,
                name=sonic_album.artist or UNKNOWN_ARTIST,
            )
        )
    elif not sonic_album.artists:
        logger.info(
            "Unable to find an artist ID for album '%s' with ID '%s'.",
            sonic_album.name,
            sonic_album.id,
        )
        album.artists.append(
            Artist(
                item_id=UNKNOWN_ARTIST_ID,
                name=UNKNOWN_ARTIST,
                provider=instance_id,
                provider_mappings={
                    ProviderMapping(
                        item_id=UNKNOWN_ARTIST_ID,
                        provider_domain=SUBSONIC_DOMAIN,
                        provider_instance=instance_id,
                    )
                },
            )
        )

    if sonic_album.artists:
        for a in sonic_album.artists:
            if a.id == sonic_album.artist_id:
                continue
            album.artists.append(
                ItemMapping(
                    media_type=MediaType.ARTIST, item_id=a.id, provider=instance_id, name=a.name
                )
            )

    album_type = _map_release_type(sonic_album)

    if (album_type is None or album_type == AlbumType.ALBUM) and (
        sonic_album.is_compilation or sonic_album.artist == "Various Artists"
    ):
        album.album_type = AlbumType.COMPILATION
    elif album_type is not None:
        album.album_type = album_type

    inferred_type = infer_album_type(name, version)
    if inferred_type in (AlbumType.SOUNDTRACK, AlbumType.LIVE):
        album.album_type = inferred_type

    return album


def parse_radio(instance_id: str, sonic_station: SonicRadio) -> Radio:
    """Parse an OpenSubsonic internet radio station into an MA Radio item."""
    metadata: MediaItemMetadata = MediaItemMetadata()
    if sonic_station.cover_art:
        metadata.add_image(
            MediaItemImage(
                type=ImageType.THUMB,
                path=sonic_station.cover_art,
                provider=instance_id,
                remotely_accessible=False,
            )
        )

    radio = Radio(
        item_id=sonic_station.id,
        provider=instance_id,
        name=sonic_station.name,
        uri=sonic_station.stream_url,
        metadata=metadata,
        provider_mappings={
            ProviderMapping(
                item_id=sonic_station.id,
                provider_domain=SUBSONIC_DOMAIN,
                provider_instance=instance_id,
            )
        },
    )

    if sonic_station.home_page_url:
        radio.metadata.links = {
            MediaItemLink(type=LinkType.WEBSITE, url=sonic_station.home_page_url)
        }

    return radio


def parse_playlist(instance_id: str, sonic_playlist: SonicPlaylist) -> Playlist:
    """Parse subsonic Playlist into MA Playlist."""
    playlist = Playlist(
        item_id=sonic_playlist.id,
        provider=SUBSONIC_DOMAIN,
        name=sonic_playlist.name,
        is_editable=True,
        provider_mappings={
            ProviderMapping(
                item_id=sonic_playlist.id,
                provider_domain=SUBSONIC_DOMAIN,
                provider_instance=instance_id,
            )
        },
    )

    if sonic_playlist.comment:
        playlist.metadata.description = sonic_playlist.comment

    if sonic_playlist.cover_art:
        playlist.metadata.add_image(
            MediaItemImage(
                type=ImageType.THUMB,
                path=sonic_playlist.cover_art,
                provider=instance_id,
                remotely_accessible=False,
            )
        )

    return playlist


def parse_podcast(instance_id: str, sonic_podcast: SonicPodcast) -> Podcast:
    """Parse Subsonic PodcastChannel into MA Podcast."""
    if not sonic_podcast.title:
        raise InvalidDataError(
            f"Subsonic Podcast ({sonic_podcast.id})is missing required name field."
        )
    podcast = Podcast(
        item_id=sonic_podcast.id,
        provider=SUBSONIC_DOMAIN,
        name=sonic_podcast.title,
        uri=sonic_podcast.url,
        total_episodes=len(sonic_podcast.episode) if sonic_podcast.episode else 0,
        provider_mappings={
            ProviderMapping(
                item_id=sonic_podcast.id,
                provider_domain=SUBSONIC_DOMAIN,
                provider_instance=instance_id,
            )
        },
    )

    podcast.metadata.description = sonic_podcast.description
    podcast.metadata.genres = {DEFAULT_AUDIOBOOK_PODCAST_GENRE}

    if sonic_podcast.cover_art:
        podcast.metadata.add_image(
            MediaItemImage(
                type=ImageType.THUMB,
                path=sonic_podcast.cover_art,
                provider=instance_id,
                remotely_accessible=False,
            )
        )

    return podcast


def parse_epsiode(
    instance_id: str,
    sonic_episode: SonicEpisode,
    sonic_channel: SonicPodcast,
    position: int = 0,
) -> PodcastEpisode:
    """
    Parse an Open Subsonic Podcast Episode into an MA PodcastEpisode.

    :param position: The episode's listing position. Defaults to 0 (unknown).
    """
    eid = f"{sonic_episode.channel_id}{EP_CHAN_SEP}{sonic_episode.id}"
    if not sonic_channel.episode:
        raise MediaNotFoundError(f"Podcast Channel '{sonic_channel.id}' missing episode list")

    episode = PodcastEpisode(
        item_id=eid,
        provider=SUBSONIC_DOMAIN,
        name=sonic_episode.title,
        position=position,
        podcast=parse_podcast(instance_id, sonic_channel),
        provider_mappings={
            ProviderMapping(
                item_id=eid,
                provider_domain=SUBSONIC_DOMAIN,
                provider_instance=instance_id,
            )
        },
        duration=sonic_episode.duration or 0,
    )

    if sonic_episode.publish_date:
        episode.metadata.release_date = datetime.fromisoformat(sonic_episode.publish_date)

    if sonic_episode.description:
        episode.metadata.description = sonic_episode.description

    if sonic_episode.cover_art:
        episode.metadata.add_image(
            MediaItemImage(
                type=ImageType.THUMB,
                path=sonic_episode.cover_art,
                provider=instance_id,
                remotely_accessible=False,
            )
        )
    elif sonic_channel.cover_art:
        episode.metadata.add_image(
            MediaItemImage(
                type=ImageType.THUMB,
                path=sonic_channel.cover_art,
                provider=instance_id,
                remotely_accessible=False,
            )
        )

    return episode


def parse_structured_lyrics(lyrics: StructuredLyrics) -> tuple[str, bool]:
    """Parse the Open Subsonic Structured lyrics objest into MA Lyrics."""
    lines: list[str] = []
    if lyrics.synced:
        offset: int = int(lyrics.offset) if lyrics.offset else 0
        for line in lyrics.line:
            if line.start is None:
                raise InvalidDataError("Open Subsonic Synced lyric missing time index")
            # OpenSubsonic defines a positive offset as "lyrics appear
            # sooner", so it moves the displayed timing earlier.
            ms = max(0, int(line.start) - offset)
            dt = datetime.fromtimestamp(ms / 1000, tz=UTC)
            ts = dt.strftime("%M:%S.%f")[:-4]
            lines.append(f"[{ts}]{line.value}")
    else:
        for line in lyrics.line:
            lines.append(line.value)
    return ("\n".join(lines), lyrics.synced)


def parse_word_lyrics(lyrics: StructuredLyrics) -> MediaItemLyrics | None:
    """Parse one Open Subsonic structured lyrics entry into word-level lyrics."""
    offset = float(lyrics.offset or 0) / 1000
    agents = [
        MediaItemLyricsAgent(id=agent.id, role=agent.role, name=agent.name)
        for agent in lyrics.agents or []
    ]
    lines: dict[int, MediaItemLyricsLine] = {}
    for index, line in enumerate(lyrics.line):
        lines[index] = MediaItemLyricsLine(
            text=line.value,
            start=_lyrics_seconds(line.start, offset),
            end=_lyrics_seconds(line.end, offset),
        )
    seen: set[int] = set()
    extra: list[MediaItemLyricsLine] = []
    for cue_line in lyrics.cue_line or []:
        words = _parse_cue_words(cue_line, offset)
        if not words:
            continue
        existing = lines.get(cue_line.index)
        if cue_line.index not in seen and existing is not None:
            seen.add(cue_line.index)
            cue_start = _lyrics_seconds(cue_line.start, offset)
            cue_end = _lyrics_seconds(cue_line.end, offset)
            lines[cue_line.index] = replace(
                existing,
                # the per-agent cue line is the text its words spell out, not
                # the combined fallback line used by clients without agents
                text=cue_line.value or existing.text,
                start=cue_start if cue_start is not None else existing.start,
                end=cue_end if cue_end is not None else existing.end,
                words=words,
                agent_id=cue_line.agent_id,
            )
            continue
        extra.append(
            MediaItemLyricsLine(
                text=cue_line.value,
                start=_lyrics_seconds(cue_line.start, offset),
                end=_lyrics_seconds(cue_line.end, offset),
                words=words,
                agent_id=cue_line.agent_id,
            )
        )
    if not extra and not any(line.words for line in lines.values()):
        return None
    ordered = sorted(
        [*lines.values(), *extra],
        key=lambda line: (line.start is None, line.start or 0.0),
    )
    return MediaItemLyrics(
        lines=ordered,
        kind=LyricsKind(lyrics.kind or "main"),
        language=lyrics.lang or None,
        agents=agents or None,
    )


def _parse_cue_words(cue_line: Any, offset: float) -> list[MediaItemLyricsWord]:
    """Turn one cueLine into words, keeping text that sits between its cues."""
    cues = list(cue_line.cue or [])
    if not cues:
        return []
    value = cue_line.value or ""
    encoded = value.encode("utf-8")
    if not _cue_offsets_usable(cues, len(encoded)):
        # The offsets are malformed, so keep the cue values whole rather than
        # guessing which parts of the line are untimed.
        return [
            MediaItemLyricsWord(
                text=cue.value or "",
                start=_lyrics_seconds(cue.start, offset),
                end=_lyrics_seconds(cue.end, offset),
            )
            for cue in cues
        ]

    words: list[MediaItemLyricsWord] = []
    cursor = 0
    previous_end = _lyrics_seconds(cue_line.start, offset)
    for cue in cues:
        start = _lyrics_seconds(cue.start, offset)
        end = _lyrics_seconds(cue.end, offset)
        start_byte = cue.byte_start
        end_byte = cue.byte_end
        gap = encoded[cursor:start_byte].decode("utf-8", errors="replace")
        if gap:
            words.append(MediaItemLyricsWord(text=gap, start=previous_end, end=start))
        # byteEnd is inclusive; a server may count the end one past the string
        stop = min(end_byte + 1, len(encoded))
        text = encoded[start_byte:stop].decode("utf-8", errors="replace")
        cursor = stop
        words.append(MediaItemLyricsWord(text=text, start=start, end=end))
        previous_end = end if end is not None else start
    if cursor < len(encoded):
        trailing = encoded[cursor:].decode("utf-8", errors="replace")
        words.append(
            MediaItemLyricsWord(
                text=trailing,
                start=previous_end,
                end=_lyrics_seconds(cue_line.end, offset),
            )
        )
    return [word for word in words if word.text]


def _cue_offsets_usable(cues: list[Any], length: int) -> bool:
    """Whether every cue's byte range fits the line and does not overlap."""
    cursor = 0
    for cue in cues:
        start = cue.byte_start
        end = cue.byte_end
        if not (
            isinstance(start, int)
            and isinstance(end, int)
            and 0 <= start <= end <= length + 1
            and start >= cursor
        ):
            return False
        cursor = min(end + 1, length)
    return True


def _lyrics_seconds(value: float | None, offset: float) -> float | None:
    """Convert an Open Subsonic millisecond timestamp to seconds."""
    if value is None:
        return None
    # a positive offset makes the lyrics appear sooner, so it is subtracted
    return max(0.0, float(value) / 1000 - offset)
