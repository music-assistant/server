"""Tidal's Dolby Atmos editions, which are albums and tracks with an id of their own."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from music_assistant_models.enums import ContentType, SpatialFormat
from music_assistant_models.media_items import AudioFormat

from .constants import LOSSLESS_MEDIA_TAGS

if TYPE_CHECKING:
    from collections.abc import Collection

# what the media tags of an album or track and the audio mode of a stream call Dolby Atmos
DOLBY_ATMOS: Final[str] = "DOLBY_ATMOS"
ATMOS_VERSION: Final[str] = "Dolby Atmos"


def is_atmos_edition(media_tags: Collection[str] | None) -> bool:
    """
    Return whether an album or track is a Dolby Atmos edition.

    :param media_tags: The media tags of the album or track.
    """
    return (
        media_tags is not None
        and DOLBY_ATMOS in media_tags
        and LOSSLESS_MEDIA_TAGS.isdisjoint(media_tags)
    )


def atmos_version(title: str, version: str) -> str:
    """
    Return the version text of a Dolby Atmos edition, which tells it apart from the stereo one.

    A version that Tidal gives the edition stays part of it.

    :param title: The title of the album or track.
    :param version: The version of the album or track, empty when it has none.
    """
    if ATMOS_VERSION.casefold() in f"{title} {version}".casefold():
        return version
    return f"{version} {ATMOS_VERSION}".strip()


def atmos_audio_format() -> AudioFormat:
    """Return the format of a Dolby Atmos edition, a new one that the caller may change."""
    return AudioFormat(
        content_type=ContentType.EAC3,
        sample_rate=48000,
        channels=6,
        bit_rate=768,
        spatial_format=SpatialFormat.DOLBY_ATMOS,
    )
