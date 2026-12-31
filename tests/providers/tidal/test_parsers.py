"""Test we can parse Tidal models into Music Assistant models."""

import json
import pathlib
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import pytest
from music_assistant_models.enums import ContentType, SpatialFormat

from music_assistant.providers.tidal.atmos import atmos_audio_format
from music_assistant.providers.tidal.parsers import (
    parse_album,
    parse_artist,
    parse_playlist,
    parse_track,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from music_assistant_models.media_items import Album, Track
    from syrupy.assertion import SnapshotAssertion

FIXTURES_DIR = pathlib.Path(__file__).parent / "fixtures"
ARTIST_FIXTURES = list(FIXTURES_DIR.glob("artists/*.json"))
ALBUM_FIXTURES = list(FIXTURES_DIR.glob("albums/*.json"))
TRACK_FIXTURES = list(FIXTURES_DIR.glob("tracks/*.json"))
PLAYLIST_FIXTURES = list(FIXTURES_DIR.glob("playlists/*.json"))


@pytest.mark.parametrize("example", ARTIST_FIXTURES, ids=lambda val: str(val.stem))
def test_parse_artist(
    example: pathlib.Path, provider_mock: Mock, snapshot: SnapshotAssertion
) -> None:
    """Test we can parse artists."""
    with open(example, encoding="utf-8") as f:
        data = json.load(f)
    parsed = parse_artist(provider_mock, data).to_dict()
    assert snapshot == parsed


@pytest.mark.parametrize("example", ALBUM_FIXTURES, ids=lambda val: str(val.stem))
def test_parse_album(
    example: pathlib.Path, provider_mock: Mock, snapshot: SnapshotAssertion
) -> None:
    """Test we can parse albums."""
    with open(example, encoding="utf-8") as f:
        data = json.load(f)
    parsed = parse_album(provider_mock, data).to_dict()
    assert snapshot == parsed


@pytest.mark.parametrize("example", TRACK_FIXTURES, ids=lambda val: str(val.stem))
def test_parse_track(
    example: pathlib.Path, provider_mock: Mock, snapshot: SnapshotAssertion
) -> None:
    """Test we can parse tracks."""
    with open(example, encoding="utf-8") as f:
        data = json.load(f)
    parsed = parse_track(provider_mock, data).to_dict()
    assert snapshot == parsed


@pytest.mark.parametrize("example", PLAYLIST_FIXTURES, ids=lambda val: str(val.stem))
def test_parse_playlist(
    example: pathlib.Path, provider_mock: Mock, snapshot: SnapshotAssertion
) -> None:
    """Test we can parse playlists."""
    with open(example, encoding="utf-8") as f:
        data = json.load(f)

    is_mix = "mix" in example.name
    parsed = parse_playlist(provider_mock, data, is_mix=is_mix).to_dict()
    assert snapshot == parsed


def test_parse_track_partial_album(provider_mock: Mock) -> None:
    """Test track parsing tolerates partial album objects."""
    track_obj = {
        "id": 123,
        "title": "Test Track",
        "duration": 100,
        "artists": [{"id": 1, "name": "Test Artist", "picture": None}],
        "album": {"id": 456},  # No title or cover
    }

    track = parse_track(provider_mock, track_obj)

    assert track.album is not None
    assert track.album.item_id == "456"
    assert track.album.name == ""

    # An album without an id is useless: no mapping should be created
    track_obj["album"] = {"title": "Test Album"}
    track = parse_track(provider_mock, track_obj)
    assert track.album is None


def test_parse_track_skips_artist_with_null_name(provider_mock: Mock) -> None:
    """Test a malformed artist does not prevent parsing the containing track."""
    with open(TRACK_FIXTURES[0], encoding="utf-8") as f:
        data = json.load(f)
    data["item"]["artists"][0]["name"] = None

    track = parse_track(provider_mock, data)

    assert track.artists == []
    provider_mock.logger.warning.assert_called_once()


@pytest.mark.parametrize("parse", [parse_album, parse_track])
def test_parse_atmos_edition(
    provider_mock: Mock, parse: Callable[[Mock, dict[str, Any]], Album | Track]
) -> None:
    """With Dolby Atmos on, an Atmos edition says so in its version and its format."""
    provider_mock.dolby_atmos_enabled = True

    item = parse(
        provider_mock,
        {"id": 1, "title": "Test (Remastered)", "mediaMetadata": {"tags": ["DOLBY_ATMOS"]}},
    )

    (mapping,) = item.provider_mappings
    assert (item.name, item.version) == ("Test", "Remastered Dolby Atmos")
    assert mapping.item_id == "1"
    assert mapping.audio_format == atmos_audio_format()
    assert mapping.audio_format.spatial_format == SpatialFormat.DOLBY_ATMOS


@pytest.mark.parametrize("parse", [parse_album, parse_track])
@pytest.mark.parametrize(
    ("enabled", "tags"),
    [
        (False, ["DOLBY_ATMOS"]),
        (True, ["DOLBY_ATMOS", "LOSSLESS"]),
        (True, ["DOLBY_ATMOS", "HI_RES_LOSSLESS"]),
        (True, ["LOSSLESS"]),
    ],
)
def test_parse_stereo_edition(
    provider_mock: Mock,
    parse: Callable[[Mock, dict[str, Any]], Album | Track],
    enabled: bool,
    tags: list[str],
) -> None:
    """A stereo edition, and every edition with Dolby Atmos off, is lossless stereo."""
    provider_mock.dolby_atmos_enabled = enabled

    item = parse(provider_mock, {"id": 1, "title": "Test", "mediaMetadata": {"tags": tags}})

    (mapping,) = item.provider_mappings
    assert item.version == ""
    assert mapping.audio_format.content_type == ContentType.FLAC
    assert mapping.audio_format.channels == 2
    assert mapping.audio_format.spatial_format is None
