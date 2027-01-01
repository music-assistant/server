"""Test what tells a Dolby Atmos edition of Tidal apart from its stereo edition."""

from __future__ import annotations

import json
import pathlib
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import pytest
from music_assistant_models.enums import ExternalID

from music_assistant.helpers.compare import (
    AlbumMatchEvidence,
    compare_album_evidence,
    compare_track,
    set_keep_remasters_apart,
)
from music_assistant.providers.tidal.atmos import atmos_version, is_atmos_edition
from music_assistant.providers.tidal.jsonapi import JsonApiDocument
from music_assistant.providers.tidal.parsers_v2 import parse_album, parse_track

if TYPE_CHECKING:
    from music_assistant_models.media_items import Album, Track

FIXTURES_DIR = pathlib.Path(__file__).parent / "fixtures" / "v2"


@pytest.mark.parametrize(
    ("media_tags", "expected"),
    [
        (["DOLBY_ATMOS"], True),
        (["LOSSLESS", "DOLBY_ATMOS"], False),
        (["HIRES_LOSSLESS", "DOLBY_ATMOS"], False),
        (["HI_RES_LOSSLESS", "DOLBY_ATMOS"], False),
        (["LOSSLESS"], False),
        ([], False),
        (None, False),
    ],
)
def test_is_atmos_edition(media_tags: list[str] | None, expected: bool) -> None:
    """Only an edition that Tidal does not offer in lossless stereo is an Atmos edition."""
    assert is_atmos_edition(media_tags) is expected


@pytest.mark.parametrize(
    ("title", "version", "expected"),
    [
        pytest.param("Some Album", "", "Dolby Atmos", id="no version"),
        pytest.param("Some Album", "Remastered", "Remastered Dolby Atmos", id="own version"),
        pytest.param("Some Album", "Dolby Atmos Mix", "Dolby Atmos Mix", id="version says it"),
        pytest.param("Some Album (DOLBY ATMOS)", "", "", id="title says it"),
        pytest.param("Atmosphere", "Atmospheric Mix", "Atmospheric Mix Dolby Atmos", id="alike"),
    ],
)
def test_atmos_version(title: str, version: str, expected: str) -> None:
    """The version text says Dolby Atmos once and keeps the version of the edition."""
    assert atmos_version(title, version) == expected


@pytest.mark.parametrize("keep_remasters_apart", [False, True])
@pytest.mark.parametrize("version", [None, "Remastered", "2015 Remaster", "Deluxe Edition"])
def test_editions_do_not_match(
    provider_mock: Mock,
    version: str | None,
    keep_remasters_apart: bool,
) -> None:
    """The stereo and the Atmos edition of an album and its tracks are told apart when enabled."""
    set_keep_remasters_apart(keep_remasters_apart)

    def _editions(enabled: bool) -> tuple[Album, Album, Track, Track]:
        provider_mock.dolby_atmos_enabled = enabled
        stereo, atmos = ["HIRES_LOSSLESS", "LOSSLESS"], ["DOLBY_ATMOS"]
        return (
            _parse_album(provider_mock, "1", version, stereo),
            _parse_album(provider_mock, "2", version, atmos),
            _parse_track(provider_mock, "11", version, stereo),
            _parse_track(provider_mock, "12", version, atmos),
        )

    stereo_album, atmos_album, stereo_track, atmos_track = _editions(enabled=True)
    assert compare_album_evidence(stereo_album, atmos_album) == AlbumMatchEvidence.NO_MATCH
    assert not compare_track(stereo_track, atmos_track)

    # nothing but the version text keeps the two apart
    stereo_album, atmos_album, stereo_track, atmos_track = _editions(enabled=False)
    assert compare_album_evidence(stereo_album, atmos_album) == AlbumMatchEvidence.MATCH
    assert compare_track(stereo_track, atmos_track)


@pytest.mark.parametrize("shared_barcode", [False, True])
def test_editions_of_one_album_as_tidal_lists_them(
    provider_mock: Mock, shared_barcode: bool
) -> None:
    """The Atmos edition of "Cheat Code" matches none of its lossless ones, which still match."""
    provider_mock.dolby_atmos_enabled = True
    with open(FIXTURES_DIR / "artist_albums.json") as f:
        doc = JsonApiDocument(json.load(f))
    albums = {
        resource["id"]: parse_album(provider_mock, doc, resource)
        for identifier in doc.data_list
        if (resource := doc.resolve(identifier)) and resource["attributes"]["title"] == "Cheat Code"
    }
    if shared_barcode:
        for album in albums.values():
            album.external_ids = {(ExternalID.BARCODE, "00602547852748")}
    atmos = albums.pop("360196518")
    first, *others = albums.values()

    assert len(others) == 2
    for album in (first, *others):
        assert compare_album_evidence(album, atmos) == AlbumMatchEvidence.NO_MATCH
    for album in others:
        assert compare_album_evidence(first, album) == AlbumMatchEvidence.MATCH


def _parse_album(
    provider: Mock, album_id: str, version: str | None, media_tags: list[str]
) -> Album:
    """Return an album as Tidal lists each of its editions."""
    attributes = {"title": "Some Album", "releaseDate": "2024-05-03"}
    doc = _document("albums", album_id, attributes, version, media_tags)
    return parse_album(provider, doc, doc.data)


def _parse_track(
    provider: Mock, track_id: str, version: str | None, media_tags: list[str]
) -> Track:
    """Return the track that both editions of the album start with."""
    attributes = {"title": "Some Track", "duration": "PT3M0S"}
    doc = _document("tracks", track_id, attributes, version, media_tags)
    track = parse_track(provider, doc, doc.data)
    track.disc_number = track.track_number = 1
    return track


def _document(
    resource_type: str,
    resource_id: str,
    attributes: dict[str, Any],
    version: str | None,
    media_tags: list[str],
) -> JsonApiDocument:
    """Return the answer of Tidal's official API for one edition of an album or track."""
    return JsonApiDocument(
        {
            "data": {
                "type": resource_type,
                "id": resource_id,
                "attributes": {**attributes, "version": version, "mediaTags": media_tags},
                "relationships": {
                    "artists": {"data": [{"type": "artists", "id": "9"}]},
                    # each edition of a track is on the album edition of its own
                    "albums": {"data": [{"type": "albums", "id": f"{resource_id}0"}]},
                },
            },
            "included": [
                {"type": "artists", "id": "9", "attributes": {"name": "Some Artist"}},
                {
                    "type": "albums",
                    "id": f"{resource_id}0",
                    "attributes": {"title": "Some Album"},
                },
            ],
        }
    )
