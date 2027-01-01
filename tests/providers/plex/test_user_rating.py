"""Tests for the star rating of Plex artists, albums and tracks."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock
from xml.etree import ElementTree as ET

import plexapi
import pytest
from plexapi.audio import Album as PlexAlbum
from plexapi.audio import Artist as PlexArtist
from plexapi.audio import Track as PlexTrack

from music_assistant.providers.plex import PlexProvider
from music_assistant.providers.plex.constants import (
    CONF_PLEX_FAVORITE_THRESHOLD,
    CONF_PLEX_UNLIKE_RATING,
)
from music_assistant.providers.plex.helpers import disable_plexapi_auto_reload


@pytest.fixture(autouse=True)
def _no_auto_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep plexapi from requesting the fields an item lacks, as the provider does."""
    monkeypatch.setattr(plexapi.CONFIG, "data", dict(plexapi.CONFIG.data))
    disable_plexapi_auto_reload()


@pytest.mark.parametrize(
    ("attrs", "expected"),
    [({"userRating": "7.0"}, 3.5), ({}, None)],
    ids=["rated by the user", "rated by others only"],
)
@pytest.mark.parametrize(
    ("plex_type", "parser"),
    [
        (PlexArtist, "_parse_artist"),
        (PlexAlbum, "_parse_album"),
        (PlexTrack, "_parse_track"),
    ],
)
async def test_user_rating_is_stored(
    plex_type: type[PlexArtist | PlexAlbum | PlexTrack],
    parser: str,
    attrs: dict[str, str],
    expected: float | None,
) -> None:
    """The rating of the user is stored in stars, the ratings of others are not."""
    data = ET.Element(
        "Track" if plex_type is PlexTrack else "Directory",
        {
            "key": "/library/metadata/1",
            "ratingKey": "1",
            "title": "Pulses",
            "parentKey": "/library/metadata/2",
            "grandparentKey": "/library/metadata/3",
            "rating": "9.0",
            "audienceRating": "9.0",
            "ratingCount": "9",
            **attrs,
        },
    )
    provider: Any = MagicMock(instance_id="plex--test", domain="plex")
    provider.config.get_value = {
        CONF_PLEX_FAVORITE_THRESHOLD: 8.0,
        CONF_PLEX_UNLIKE_RATING: 2.0,
    }.get

    item = await getattr(PlexProvider, parser)(provider, plex_type(MagicMock(), data))

    assert item.metadata.rating == expected


def test_provider_says_its_items_carry_a_rating() -> None:
    """A source whose parsers store the user's rating says so."""
    assert object.__new__(PlexProvider).provides_ratings is True
