"""Synchronous, IO-free parsers turning Pandora payloads into Music Assistant media items."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from music_assistant_models.enums import ImageType
from music_assistant_models.media_items import (
    Album,
    Artist,
    MediaItemImage,
    ProviderMapping,
    Radio,
    Track,
)
from music_assistant_models.unique_list import UniqueList

from music_assistant.helpers.util import parse_title_and_version

if TYPE_CHECKING:
    from .provider import PandoraProvider


def parse_station(provider: PandoraProvider, station: dict[str, Any]) -> Radio:
    """Parse a station object into a dynamic radio station."""
    radio = Radio(
        item_id=station["stationId"],
        provider=provider.instance_id,
        name=station["name"],
        is_dynamic=True,
        provider_mappings={
            ProviderMapping(
                item_id=station["stationId"],
                provider_domain=provider.domain,
                provider_instance=provider.instance_id,
            )
        },
    )
    if (art := station.get("art")) and (image := _parse_art(provider, art)):
        radio.metadata.add_image(image)
    return radio


def parse_track(
    provider: PandoraProvider,
    obj: dict[str, Any],
    available: bool = True,
) -> Track:
    """
    Parse a raw fragment track into a Track.

    :param obj: One raw track from a Pandora fragment.
    :param available: Whether the track can be played from where it is listed.
    """
    name, version = parse_title_and_version(obj.get("songTitle") or "Unknown Song")
    track_id = obj["pandoraId"]
    track = Track(
        item_id=track_id,
        provider=provider.instance_id,
        name=name,
        version=version,
        duration=int(obj.get("trackLength") or 0),
        provider_mappings={
            ProviderMapping(
                item_id=track_id,
                provider_domain=provider.domain,
                provider_instance=provider.instance_id,
                audio_format=provider._audio_format(),
                url=obj.get("songDetailURL"),
                available=available,
            )
        },
    )
    if (album_art := obj.get("albumArt")) and (image := _parse_art(provider, album_art)):
        track.metadata.add_image(image)
    if artist_name := obj.get("artistName"):
        track.artists = UniqueList([parse_artist(provider, artist_name)])
    track.album = parse_album(provider, obj, track_id)
    return track


def parse_album(
    provider: PandoraProvider,
    obj: dict[str, Any],
    track_id: str,
) -> Album | None:
    """
    Parse the album a fragment track belongs to, if the API named one.

    :param obj: One raw track from a Pandora fragment.
    :param track_id: The track's own Pandora id, which the album is addressed by.
    """
    if not (url := obj.get("albumDetailURL")):
        return None
    name, version = parse_title_and_version(obj.get("albumTitle") or "Unknown Album")
    return Album(
        item_id=track_id,
        provider=provider.instance_id,
        name=name,
        version=version,
        provider_mappings={
            ProviderMapping(
                item_id=track_id,
                provider_domain=provider.domain,
                provider_instance=provider.instance_id,
                url=url,
            )
        },
    )


def parse_artist(provider: PandoraProvider, name: str) -> Artist:
    """
    Parse an artist.

    :param name: The artist's name, which is also its id.
    """
    return Artist(
        item_id=name,
        name=name,
        provider=provider.instance_id,
        provider_mappings={
            ProviderMapping(
                item_id=name,
                provider_domain=provider.domain,
                provider_instance=provider.instance_id,
            )
        },
    )


def _parse_art(provider: PandoraProvider, art: list[dict[str, Any]]) -> MediaItemImage | None:
    """Parse the thumbnail for a Pandora art list, if any entry names a URL."""
    art_url = next(
        (entry.get("url") for entry in art if entry.get("size") == 500), art[-1].get("url")
    )
    if not art_url:
        return None
    return MediaItemImage(
        type=ImageType.THUMB,
        path=str(art_url),
        provider=provider.instance_id,
        remotely_accessible=True,
    )
