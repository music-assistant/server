"""Parse Jellyfin metadata into Music Assistant models."""

from __future__ import annotations

import logging
from logging import Logger
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from aiojellyfin import ImageType as JellyImageType
from music_assistant_models.enums import ContentType, ExternalID, ImageType, MediaType
from music_assistant_models.errors import InvalidDataError
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    ItemMapping,
    MediaItemImage,
    Playlist,
    ProviderMapping,
    Track,
    UniqueList,
)

from music_assistant.constants import UNKNOWN_ARTIST
from music_assistant.helpers.lyrics import convert_to_lrc_lyrics
from music_assistant.helpers.tags import clean_mbid
from music_assistant.helpers.util import parse_title_and_version

from .const import (
    DOMAIN,
    ITEM_KEY_ALBUM,
    ITEM_KEY_ALBUM_ARTIST,
    ITEM_KEY_ALBUM_ARTISTS,
    ITEM_KEY_ALBUM_ID,
    ITEM_KEY_ALBUM_NORMALIZATION_GAIN,
    ITEM_KEY_ARTIST_ITEMS,
    ITEM_KEY_CAN_DOWNLOAD,
    ITEM_KEY_CONTAINER,
    ITEM_KEY_ID,
    ITEM_KEY_IMAGE_TAGS,
    ITEM_KEY_INDEX_NUMBER,
    ITEM_KEY_MEDIA_CHANNELS,
    ITEM_KEY_MEDIA_CODEC,
    ITEM_KEY_MEDIA_SOURCES,
    ITEM_KEY_MEDIA_STREAM_TYPE,
    ITEM_KEY_MEDIA_STREAMS,
    ITEM_KEY_MUSICBRAINZ_ALBUM,
    ITEM_KEY_MUSICBRAINZ_ARTIST,
    ITEM_KEY_MUSICBRAINZ_RECORDING,
    ITEM_KEY_MUSICBRAINZ_RELEASE_GROUP,
    ITEM_KEY_MUSICBRAINZ_TRACK,
    ITEM_KEY_NAME,
    ITEM_KEY_OVERVIEW,
    ITEM_KEY_PARENT_INDEX_NUM,
    ITEM_KEY_PRODUCTION_YEAR,
    ITEM_KEY_PROVIDER_IDS,
    ITEM_KEY_RUNTIME_TICKS,
    ITEM_KEY_SORT_NAME,
    ITEM_KEY_TRACK_NORMALIZATION_GAIN,
    ITEM_KEY_USER_DATA,
    MEDIA_IMAGE_TYPES,
    USER_DATA_KEY_IS_FAVORITE,
)

if TYPE_CHECKING:
    from aiojellyfin import Album as JellyAlbum
    from aiojellyfin import Artist as JellyArtist
    from aiojellyfin import Connection
    from aiojellyfin import MediaItem as JellyMediaItem
    from aiojellyfin import Playlist as JellyPlaylist
    from aiojellyfin import Track as JellyTrack


def parse_album(
    logger: Logger, instance_id: str, connection: Connection, jellyfin_album: JellyAlbum
) -> Album:
    """Parse a Jellyfin Album response to an Album model object."""
    album_id = jellyfin_album[ITEM_KEY_ID]
    name, version = parse_title_and_version(jellyfin_album[ITEM_KEY_NAME])
    album = Album(
        item_id=album_id,
        provider=instance_id,
        name=name,
        version=version,
        provider_mappings={
            ProviderMapping(
                item_id=str(album_id),
                provider_domain=DOMAIN,
                provider_instance=instance_id,
            )
        },
    )
    if ITEM_KEY_PRODUCTION_YEAR in jellyfin_album:
        album.year = jellyfin_album[ITEM_KEY_PRODUCTION_YEAR]
    album.metadata.images = _get_artwork(instance_id, connection, jellyfin_album)
    if ITEM_KEY_OVERVIEW in jellyfin_album:
        album.metadata.description = jellyfin_album[ITEM_KEY_OVERVIEW]
    if ITEM_KEY_MUSICBRAINZ_ALBUM in (jellyfin_album.get(ITEM_KEY_PROVIDER_IDS) or {}):
        try:
            album.add_external_id(
                ExternalID.MB_ALBUM,
                (jellyfin_album.get(ITEM_KEY_PROVIDER_IDS) or {})[ITEM_KEY_MUSICBRAINZ_ALBUM],
            )
        except InvalidDataError as error:
            logger.warning(
                "Jellyfin has an invalid musicbrainz album id for album %s",
                album.name,
                exc_info=error if logger.isEnabledFor(logging.DEBUG) else None,
            )
    if ITEM_KEY_MUSICBRAINZ_RELEASE_GROUP in (jellyfin_album.get(ITEM_KEY_PROVIDER_IDS) or {}):
        try:
            album.add_external_id(
                ExternalID.MB_RELEASEGROUP,
                (jellyfin_album.get(ITEM_KEY_PROVIDER_IDS) or {})[
                    ITEM_KEY_MUSICBRAINZ_RELEASE_GROUP
                ],
            )
        except InvalidDataError as error:
            logger.warning(
                "Jellyfin has an invalid musicbrainz id for album %s",
                album.name,
                exc_info=error if logger.isEnabledFor(logging.DEBUG) else None,
            )
    if ITEM_KEY_SORT_NAME in jellyfin_album:
        album.sort_name = jellyfin_album[ITEM_KEY_SORT_NAME]
    if ITEM_KEY_ALBUM_ARTIST in jellyfin_album and jellyfin_album.get(ITEM_KEY_ALBUM_ARTISTS):
        for album_artist in jellyfin_album[ITEM_KEY_ALBUM_ARTISTS]:
            album.artists.append(
                ItemMapping(
                    media_type=MediaType.ARTIST,
                    item_id=album_artist[ITEM_KEY_ID],
                    provider=instance_id,
                    name=album_artist[ITEM_KEY_NAME],
                )
            )
    elif len(jellyfin_album.get(ITEM_KEY_ARTIST_ITEMS, [])) >= 1:
        for artist_item in jellyfin_album[ITEM_KEY_ARTIST_ITEMS]:
            album.artists.append(
                ItemMapping(
                    media_type=MediaType.ARTIST,
                    item_id=artist_item[ITEM_KEY_ID],
                    provider=instance_id,
                    name=artist_item[ITEM_KEY_NAME],
                )
            )
    else:
        album.artists.append(_unknown_artist_mapping(instance_id))

    user_data = jellyfin_album.get(ITEM_KEY_USER_DATA, {})
    album.favorite = True if user_data.get(USER_DATA_KEY_IS_FAVORITE) else None
    return album


def parse_artist(
    logger: Logger, instance_id: str, connection: Connection, jellyfin_artist: JellyArtist
) -> Artist:
    """Parse a Jellyfin Artist response to Artist model object."""
    artist_id = jellyfin_artist[ITEM_KEY_ID]
    artist = Artist(
        item_id=artist_id,
        name=jellyfin_artist[ITEM_KEY_NAME],
        provider=instance_id,
        provider_mappings={
            ProviderMapping(
                item_id=str(artist_id),
                provider_domain=DOMAIN,
                provider_instance=instance_id,
            )
        },
    )
    if ITEM_KEY_OVERVIEW in jellyfin_artist:
        artist.metadata.description = jellyfin_artist[ITEM_KEY_OVERVIEW]
    if ITEM_KEY_MUSICBRAINZ_ARTIST in (jellyfin_artist.get(ITEM_KEY_PROVIDER_IDS) or {}):
        try:
            artist.mbid = (jellyfin_artist.get(ITEM_KEY_PROVIDER_IDS) or {})[
                ITEM_KEY_MUSICBRAINZ_ARTIST
            ]
        except InvalidDataError as error:
            logger.warning(
                "Jellyfin has an invalid musicbrainz id for artist %s",
                artist.name,
                exc_info=error if logger.isEnabledFor(logging.DEBUG) else None,
            )
    if ITEM_KEY_SORT_NAME in jellyfin_artist:
        artist.sort_name = jellyfin_artist[ITEM_KEY_SORT_NAME]
    artist.metadata.images = _get_artwork(instance_id, connection, jellyfin_artist)
    user_data = jellyfin_artist.get(ITEM_KEY_USER_DATA, {})
    artist.favorite = True if user_data.get(USER_DATA_KEY_IS_FAVORITE) else None
    return artist


def audio_format(track: JellyTrack) -> AudioFormat:
    """Build an AudioFormat model from a Jellyfin track."""
    streams = track.get(ITEM_KEY_MEDIA_STREAMS, [])
    audio_stream = next((s for s in streams if s.get(ITEM_KEY_MEDIA_STREAM_TYPE) == "Audio"), None)
    if audio_stream is None:
        return AudioFormat(content_type=ContentType.UNKNOWN)

    # content_type must reflect the delivered container (e.g. wav), not the raw audio
    # codec. Jellyfin serves the original container, so feeding ffmpeg the codec as the
    # input format would make it read container/header bytes as headerless PCM (white noise).
    sources = track.get(ITEM_KEY_MEDIA_SOURCES, [])
    container = sources[0].get(ITEM_KEY_CONTAINER) if sources else None
    codec = audio_stream.get(ITEM_KEY_MEDIA_CODEC)
    if container and container.lower() == "asf" and (codec or "").lower().startswith("wma"):
        container = "wma"

    return AudioFormat(
        content_type=(ContentType.try_parse(container) if container else ContentType.UNKNOWN),
        codec_type=(ContentType.try_parse(codec) if codec else ContentType.UNKNOWN),
        channels=audio_stream.get(ITEM_KEY_MEDIA_CHANNELS) or 2,
        sample_rate=audio_stream.get("SampleRate", 44100),
        bit_rate=audio_stream.get("BitRate"),
        bit_depth=audio_stream.get("BitDepth", 16),
    )


def parse_loudness(jellyfin_track: JellyTrack) -> tuple[float, float | None] | None:
    """Return track and optional album loudness in LUFS from Jellyfin's ReplayGain fields."""
    track_loudness = _gain_to_loudness(jellyfin_track.get(ITEM_KEY_TRACK_NORMALIZATION_GAIN))
    if track_loudness is None:
        return None
    return track_loudness, _gain_to_loudness(jellyfin_track.get(ITEM_KEY_ALBUM_NORMALIZATION_GAIN))


def parse_track(
    logger: Logger, instance_id: str, client: Connection, jellyfin_track: JellyTrack
) -> Track:
    """Parse a Jellyfin Track response to a Track model object."""
    available = jellyfin_track.get(ITEM_KEY_CAN_DOWNLOAD, True)
    name, version = parse_title_and_version(jellyfin_track[ITEM_KEY_NAME])
    track = Track(
        item_id=jellyfin_track[ITEM_KEY_ID],
        provider=instance_id,
        name=name,
        version=version,
        provider_mappings={
            ProviderMapping(
                item_id=jellyfin_track[ITEM_KEY_ID],
                provider_domain=DOMAIN,
                provider_instance=instance_id,
                available=available,
                audio_format=audio_format(jellyfin_track),
                url=f"{client.base_url}/web/#/details?id={jellyfin_track[ITEM_KEY_ID]}",
            )
        },
    )

    track.disc_number = jellyfin_track.get(ITEM_KEY_PARENT_INDEX_NUM, 0)
    track.track_number = jellyfin_track.get(ITEM_KEY_INDEX_NUMBER, 0)
    if track.track_number is not None and track.track_number >= 0:
        track.position = track.track_number

    track.metadata.images = _get_artwork(instance_id, client, jellyfin_track)

    if jellyfin_track.get(ITEM_KEY_ARTIST_ITEMS):
        for artist_item in jellyfin_track[ITEM_KEY_ARTIST_ITEMS]:
            track.artists.append(
                ItemMapping(
                    media_type=MediaType.ARTIST,
                    item_id=artist_item[ITEM_KEY_ID],
                    provider=instance_id,
                    name=artist_item[ITEM_KEY_NAME],
                )
            )
    else:
        track.artists.append(_unknown_artist_mapping(instance_id))

    if ITEM_KEY_ALBUM_ID in jellyfin_track:
        if not (album_name := jellyfin_track.get(ITEM_KEY_ALBUM)):
            logger.debug("Track %s has AlbumID but no AlbumName", track.name)
            album_name = f"Unknown Album ({jellyfin_track[ITEM_KEY_ALBUM_ID]})"
        track.album = ItemMapping(
            media_type=MediaType.ALBUM,
            item_id=jellyfin_track[ITEM_KEY_ALBUM_ID],
            provider=instance_id,
            name=album_name,
        )

    if ITEM_KEY_RUNTIME_TICKS in jellyfin_track:
        track.duration = int(
            jellyfin_track[ITEM_KEY_RUNTIME_TICKS] / 10000000
        )  # 10000000 ticks per second
    # MusicBrainzTrack is the id of the release track. Jellyfin reports the id of the
    # recording separately, and only since 10.11
    for provider_id_key, external_id_type in (
        (ITEM_KEY_MUSICBRAINZ_TRACK, ExternalID.MB_TRACK),
        (ITEM_KEY_MUSICBRAINZ_RECORDING, ExternalID.MB_RECORDING),
    ):
        if mbid := clean_mbid(
            (jellyfin_track.get(ITEM_KEY_PROVIDER_IDS) or {}).get(provider_id_key),
            f"track {track.name}",
            logger,
        ):
            track.add_external_id(external_id_type, mbid)
    user_data = jellyfin_track.get(ITEM_KEY_USER_DATA, {})
    track.favorite = True if user_data.get(USER_DATA_KEY_IS_FAVORITE) else None
    return track


def parse_lyrics(raw: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return (plain_lyrics, lrc_lyrics) from a Jellyfin lyrics response."""
    cues = raw.get("Lyrics") or []
    if not cues:
        return None, None
    plain = "\n".join(cue.get("Text") or "" for cue in cues)
    if not all(cue.get("Start") is not None for cue in cues):
        return plain, None
    lrc = convert_to_lrc_lyrics([(cue.get("Text") or "", cue["Start"] // 10_000) for cue in cues])
    return plain, lrc or None


def parse_playlist(
    instance_id: str, client: Connection, jellyfin_playlist: JellyPlaylist
) -> Playlist:
    """Parse a Jellyfin Playlist response to a Playlist object."""
    playlistid = jellyfin_playlist[ITEM_KEY_ID]
    playlist = Playlist(
        item_id=playlistid,
        provider=instance_id,
        name=jellyfin_playlist[ITEM_KEY_NAME],
        provider_mappings={
            ProviderMapping(
                item_id=playlistid,
                provider_domain=DOMAIN,
                provider_instance=instance_id,
            )
        },
    )
    if ITEM_KEY_OVERVIEW in jellyfin_playlist:
        playlist.metadata.description = jellyfin_playlist[ITEM_KEY_OVERVIEW]
    playlist.metadata.images = _get_artwork(instance_id, client, jellyfin_playlist)
    user_data = jellyfin_playlist.get(ITEM_KEY_USER_DATA, {})
    playlist.favorite = True if user_data.get(USER_DATA_KEY_IS_FAVORITE) else None
    playlist.is_editable = False
    return playlist


def set_api_key(url: str, api_key: str | None) -> str:
    """
    Return the URL with its Jellyfin auth query param replaced, or removed when api_key is None.

    :param url: Jellyfin media URL, with or without an auth query param.
    :param api_key: Access token to authenticate the URL with.
    """
    parsed = urlsplit(url)
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in ("api_key", "apikey")
    ]
    if api_key is not None:
        query.append(("apiKey", api_key))
    return urlunsplit(parsed._replace(query=urlencode(query)))


def _unknown_artist_mapping(instance_id: str) -> ItemMapping:
    return ItemMapping(
        media_type=MediaType.ARTIST,
        item_id=UNKNOWN_ARTIST,
        provider=instance_id,
        name=UNKNOWN_ARTIST,
    )


def _get_artwork(
    instance_id: str, client: Connection, media_item: JellyMediaItem
) -> UniqueList[MediaItemImage]:
    images: UniqueList[MediaItemImage] = UniqueList()

    for i, _ in enumerate(media_item.get("BackdropImageTags", [])):
        images.append(
            MediaItemImage(
                type=ImageType.FANART,
                path=set_api_key(
                    client.artwork(media_item[ITEM_KEY_ID], JellyImageType.Backdrop, index=i),
                    None,
                ),
                provider=instance_id,
                remotely_accessible=False,
            )
        )

    image_tags = media_item[ITEM_KEY_IMAGE_TAGS]
    for jelly_image_type, image_type in MEDIA_IMAGE_TYPES.items():
        if jelly_image_type in image_tags:
            images.append(
                MediaItemImage(
                    type=image_type,
                    path=set_api_key(
                        client.artwork(media_item[ITEM_KEY_ID], jelly_image_type), None
                    ),
                    provider=instance_id,
                    remotely_accessible=False,
                )
            )

    return images


def _gain_to_loudness(value: object) -> float | None:
    """Convert a Jellyfin normalization gain in dB to loudness in LUFS."""
    if not isinstance(value, (int, float)):
        return None
    # Jellyfin's gain targets the ReplayGain 2.0 reference level of -18 LUFS
    return -18.0 - float(value)
