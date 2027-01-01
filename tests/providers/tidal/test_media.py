"""Test Tidal Media Manager."""

import itertools
import json
import pathlib
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
from aiohttp.client_exceptions import ClientError
from music_assistant_models.enums import ExternalID, MediaType
from music_assistant_models.errors import (
    LoginFailed,
    MediaNotFoundError,
    RateLimited,
    ResourceTemporarilyUnavailable,
)
from music_assistant_models.media_items import Playlist

from music_assistant.providers.tidal.jsonapi import JsonApiDocument
from music_assistant.providers.tidal.media import TidalMediaManager

FIXTURES_DIR = pathlib.Path(__file__).parent / "fixtures" / "v2"
LEGACY_FIXTURES_DIR = pathlib.Path(__file__).parent / "fixtures"
# Tidal rejects a search whose includes expand to more relationship paths than this
MAX_SEARCH_INCLUDES = 10


def _load_raw(name: str) -> dict[str, Any]:
    with open(FIXTURES_DIR / name) as f:
        data: dict[str, Any] = json.load(f)
        return data


def _load_doc(name: str) -> JsonApiDocument:
    return JsonApiDocument(_load_raw(name))


def _listing_doc(resources: list[dict[str, Any]]) -> JsonApiDocument:
    """Return a page of a listing that holds the given resources."""
    return JsonApiDocument(
        {
            "data": [{"id": item["id"], "type": item["type"]} for item in resources],
            "included": resources,
        }
    )


def _listed_album(number: int, *, atmos: bool = False) -> dict[str, Any]:
    """Return an album of a listing; the Atmos edition differs in its id and media tags only."""
    return {
        "id": f"{number}-atmos" if atmos else str(number),
        "type": "albums",
        "attributes": {
            "title": f"Album {number}",
            "albumType": "ALBUM",
            "mediaTags": ["DOLBY_ATMOS"] if atmos else ["LOSSLESS"],
        },
    }


def _listed_track(title: str, isrc: str | None, *, atmos: bool = False) -> dict[str, Any]:
    """Return a track of a listing, its id made of the title."""
    return {
        "id": f"{title}-atmos" if atmos else title,
        "type": "tracks",
        "attributes": {
            "title": title,
            "isrc": isrc,
            "duration": "PT3M0S",
            "mediaTags": ["DOLBY_ATMOS"] if atmos else ["LOSSLESS"],
        },
    }


def _break_resource(raw: dict[str, Any], resource_id: str) -> dict[str, Any]:
    """Blank the title of one included resource, which its parser cannot handle."""
    for resource in raw["included"]:
        if resource["id"] == resource_id:
            attributes = resource["attributes"]
            # artists carry a name where tracks and albums carry a title
            attributes["name" if "name" in attributes else "title"] = None
            return raw
    raise AssertionError(f"resource {resource_id} not in fixture")


def _corrupt_resource(
    raw: dict[str, Any], resource_id: str, attribute: str | None, value: Any
) -> dict[str, Any]:
    """Corrupt one included resource in a fixture."""
    for resource in raw["included"]:
        if resource["id"] != resource_id:
            continue
        if attribute is None:
            resource["attributes"] = value
        else:
            resource["attributes"][attribute] = value
        return raw
    raise AssertionError(f"resource {resource_id} not in fixture")


async def test_search(media_manager: TidalMediaManager, provider_mock: Mock) -> None:
    """Test search reads all types from the official searchResults endpoint."""
    provider_mock.api.get_jsonapi.return_value = _load_doc("search.json")

    results = await media_manager.search(
        "lukas graham",
        [MediaType.ARTIST, MediaType.ALBUM, MediaType.TRACK, MediaType.PLAYLIST],
        limit=5,
    )

    # 20 of each in the fixture, capped to the limit
    assert len(results.tracks) == 5
    assert len(results.albums) == 5
    assert len(results.artists) == 5
    assert len(results.playlists) == 5
    assert results.tracks[0].name == "7 Years"
    first_playlist = results.playlists[0]
    assert isinstance(first_playlist, Playlist)
    assert first_playlist.is_editable is False

    provider_mock.api.get_jsonapi.assert_called_with(
        "searchResults",
        params={"filter[query]": "lukas graham"},
        include=[
            "tracks.artists",
            "tracks.albums.coverArt",
            "albums.coverArt",
            "artists.profileArt",
            "playlists.coverArt",
        ],
    )


async def test_search_single_type_passes_query_verbatim(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test search requests only the includes for the wanted types, query as a filter."""
    provider_mock.api.get_jsonapi.return_value = _load_doc("search.json")

    results = await media_manager.search("AC/DC", [MediaType.ARTIST])

    assert results.tracks == []
    provider_mock.api.get_jsonapi.assert_called_with(
        "searchResults", params={"filter[query]": "AC/DC"}, include=["artists.profileArt"]
    )


@pytest.mark.parametrize(
    ("media_types", "expected_include"),
    [
        ([MediaType.ALBUM], ["albums.coverArt", "albums.artists"]),
        ([MediaType.PLAYLIST], ["playlists.coverArt", "playlists.owners"]),
        (
            [MediaType.ALBUM, MediaType.PLAYLIST],
            ["albums.coverArt", "albums.artists", "playlists.coverArt", "playlists.owners"],
        ),
    ],
)
async def test_search_adds_optional_includes_when_room(
    media_manager: TidalMediaManager,
    provider_mock: Mock,
    media_types: list[MediaType],
    expected_include: list[str],
) -> None:
    """Test search enriches albums and playlists when the include cap leaves room."""
    provider_mock.api.get_jsonapi.return_value = _load_doc("search.json")

    await media_manager.search("x", media_types)

    assert provider_mock.api.get_jsonapi.call_args.kwargs["include"] == expected_include


@pytest.mark.parametrize(
    "media_types",
    [
        list(combo)
        for size in range(1, 5)
        for combo in itertools.combinations(
            [MediaType.TRACK, MediaType.ALBUM, MediaType.ARTIST, MediaType.PLAYLIST], size
        )
    ],
)
async def test_search_includes_stay_under_cap(
    media_manager: TidalMediaManager, provider_mock: Mock, media_types: list[MediaType]
) -> None:
    """Test no combination of media types exceeds the expanded paths Tidal allows."""
    provider_mock.api.get_jsonapi.return_value = _load_doc("search.json")

    await media_manager.search("x", media_types)

    includes = provider_mock.api.get_jsonapi.call_args.kwargs["include"]
    expanded = {
        tuple(path.split(".")[: depth + 1])
        for path in includes
        for depth in range(len(path.split(".")))
    }
    assert len(expanded) <= MAX_SEARCH_INCLUDES


async def test_search_no_types_short_circuits(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test search with no supported media types does not hit the API."""
    results = await media_manager.search("x", [])

    assert results.tracks == []
    provider_mock.api.get_jsonapi.assert_not_called()


@patch("music_assistant.providers.tidal.media.parse_artist_v2")
async def test_get_artist(
    mock_parse_artist: Mock, media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test get_artist uses the official JSON:API endpoint."""
    doc = Mock()
    provider_mock.api.get_jsonapi.return_value = doc
    mock_parse_artist.return_value = Mock(item_id="1")

    artist = await media_manager.get_artist("1")

    assert artist.item_id == "1"
    provider_mock.api.get_jsonapi.assert_called_with(
        "artists/1", include=["profileArt", "biography"]
    )
    mock_parse_artist.assert_called_once_with(provider_mock, doc, doc.data)


@patch("music_assistant.providers.tidal.media.parse_album_v2")
async def test_get_album(
    mock_parse_album: Mock, media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test get_album uses the official JSON:API endpoint."""
    doc = Mock()
    provider_mock.api.get_jsonapi.return_value = doc
    mock_parse_album.return_value = Mock(item_id="1")

    album = await media_manager.get_album("1")

    assert album.item_id == "1"
    provider_mock.api.get_jsonapi.assert_called_with(
        "albums/1", include=["artists", "coverArt", "genres"]
    )
    mock_parse_album.assert_called_once_with(provider_mock, doc, doc.data)


async def test_get_track(media_manager: TidalMediaManager, provider_mock: Mock) -> None:
    """Test get_track fetches the track and its lyrics from the official API only."""
    provider_mock.api.get_jsonapi.return_value = _load_doc("track.json")

    track = await media_manager.get_track("58756128")

    assert track.item_id == "58756128"
    provider_mock.api.get_jsonapi.assert_called_once_with(
        "tracks/58756128",
        include=["artists", "albums", "albums.coverArt", "genres", "credits", "lyrics"],
    )
    provider_mock.api.get.assert_not_called()


@pytest.mark.parametrize(
    ("attributes", "expected_lyrics", "expected_lrc_lyrics"),
    [
        (
            {"text": "Plain", "lrcText": "[00:01.00]Synced", "technicalStatus": "OK"},
            "Plain",
            "[00:01.00]Synced",
        ),
        ({"text": "Plain", "lrcText": "[00:01.00]Synced"}, "Plain", "[00:01.00]Synced"),
        ({"text": "Plain", "technicalStatus": "OK"}, "Plain", None),
        ({"lrcText": "[00:01.00]Synced", "technicalStatus": "OK"}, None, "[00:01.00]Synced"),
        (
            {"text": "Plain", "lrcText": "[00:01.00]Synced", "technicalStatus": "ERROR"},
            None,
            None,
        ),
        (None, None, None),
    ],
    ids=["ok", "no_status", "text_only", "lrc_only", "not_ok", "null_attributes"],
)
async def test_get_track_lyrics(
    media_manager: TidalMediaManager,
    provider_mock: Mock,
    attributes: dict[str, Any] | None,
    expected_lyrics: str | None,
    expected_lrc_lyrics: str | None,
) -> None:
    """Test get_track applies the lyrics resource included with the track."""
    raw = _load_raw("track.json")
    raw["data"]["relationships"]["lyrics"] = {"data": [{"id": "1", "type": "lyrics"}]}
    raw["included"].append({"id": "1", "type": "lyrics", "attributes": attributes})
    provider_mock.api.get_jsonapi.return_value = JsonApiDocument(raw)

    track = await media_manager.get_track("58756128")

    assert track.metadata.lyrics == expected_lyrics
    assert track.metadata.lrc_lyrics == expected_lrc_lyrics


@pytest.mark.parametrize(
    "relationship",
    [None, {"data": []}, {"data": [{"id": "1", "type": "lyrics"}]}],
    ids=["no_relationship", "empty_linkage", "not_included"],
)
async def test_get_track_without_lyrics(
    media_manager: TidalMediaManager,
    provider_mock: Mock,
    relationship: dict[str, Any] | None,
) -> None:
    """Test get_track returns a track without lyrics when none are available."""
    raw = _load_raw("track.json")
    if relationship is not None:
        raw["data"]["relationships"]["lyrics"] = relationship
    provider_mock.api.get_jsonapi.return_value = JsonApiDocument(raw)

    track = await media_manager.get_track("58756128")

    assert track.metadata.lyrics is None
    assert track.metadata.lrc_lyrics is None


async def test_get_track_id_by_isrc(media_manager: TidalMediaManager, provider_mock: Mock) -> None:
    """Test get_track_id_by_isrc returns the first match's id."""
    provider_mock.api.get_jsonapi.return_value = JsonApiDocument(
        {
            "data": [
                {"id": "310381552", "type": "tracks"},
                {"id": "361832522", "type": "tracks"},
            ]
        }
    )

    track_id = await media_manager.get_track_id_by_isrc("USWB11506516")

    assert track_id == "310381552"
    provider_mock.api.get_jsonapi.assert_called_once_with(
        "tracks", params={"filter[isrc]": "USWB11506516"}
    )


async def test_get_track_id_by_isrc_not_found(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test get_track_id_by_isrc returns None when there is no match."""
    provider_mock.api.get_jsonapi.return_value = JsonApiDocument({"data": []})

    assert await media_manager.get_track_id_by_isrc("USWB11506516") is None


async def test_get_track_by_external_id(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test get_track_by_external_id normalizes a dashed ISRC and resolves via the first match."""
    provider_mock.api.get_jsonapi.return_value = JsonApiDocument(
        {
            "data": [
                {"id": "310381552", "type": "tracks"},
                {"id": "361832522", "type": "tracks"},
            ]
        }
    )

    result = await media_manager.get_track_by_external_id("US-WB1-15-06516", ExternalID.ISRC)

    assert result is provider_mock.get_track.return_value
    provider_mock.api.get_jsonapi.assert_called_once_with(
        "tracks", params={"filter[isrc]": "USWB11506516"}
    )
    provider_mock.get_track.assert_awaited_once_with("310381552")


async def test_get_track_by_external_id_not_found(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test get_track_by_external_id returns None when there is no ISRC match."""
    provider_mock.api.get_jsonapi.return_value = JsonApiDocument({"data": []})

    result = await media_manager.get_track_by_external_id("US-WB1-15-06516", ExternalID.ISRC)

    assert result is None
    provider_mock.get_track.assert_not_awaited()


async def test_get_track_by_external_id_wrong_type(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test get_track_by_external_id returns None for a non-ISRC external id type."""
    result = await media_manager.get_track_by_external_id("123456789012", ExternalID.BARCODE)

    assert result is None
    provider_mock.api.get_jsonapi.assert_not_called()


async def test_get_track_by_external_id_invalid_isrc(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test get_track_by_external_id returns None for a structurally invalid ISRC."""
    result = await media_manager.get_track_by_external_id("invalid-isrc", ExternalID.ISRC)

    assert result is None
    provider_mock.api.get_jsonapi.assert_not_called()


async def test_get_album_by_external_id(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test get_album_by_external_id resolves a barcode to the first match's album."""
    provider_mock.get_album = AsyncMock()
    provider_mock.api.get_jsonapi.return_value = JsonApiDocument(
        {"data": [{"id": "58756127", "type": "albums"}]}
    )

    result = await media_manager.get_album_by_external_id("00602547852748", ExternalID.BARCODE)

    assert result is provider_mock.get_album.return_value
    provider_mock.api.get_jsonapi.assert_called_once_with(
        "albums", params={"filter[barcodeId]": "602547852748"}
    )
    provider_mock.get_album.assert_awaited_once_with("58756127")


async def test_get_album_by_external_id_not_found(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test get_album_by_external_id returns None when there is no barcode match."""
    provider_mock.get_album = AsyncMock()
    provider_mock.api.get_jsonapi.return_value = JsonApiDocument({"data": []})

    result = await media_manager.get_album_by_external_id("00602547852748", ExternalID.BARCODE)

    assert result is None
    provider_mock.get_album.assert_not_awaited()


async def test_get_album_by_external_id_wrong_type(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test get_album_by_external_id returns None for a non-barcode external id type."""
    provider_mock.get_album = AsyncMock()

    result = await media_manager.get_album_by_external_id("US-WB1-15-06516", ExternalID.ISRC)

    assert result is None
    provider_mock.api.get_jsonapi.assert_not_called()
    provider_mock.get_album.assert_not_awaited()


async def test_get_album_by_external_id_invalid_barcode(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test get_album_by_external_id returns None for a structurally invalid barcode."""
    provider_mock.get_album = AsyncMock()

    result = await media_manager.get_album_by_external_id("invalid-barcode", ExternalID.BARCODE)

    assert result is None
    provider_mock.api.get_jsonapi.assert_not_called()
    provider_mock.get_album.assert_not_awaited()


async def test_get_album_tracks(media_manager: TidalMediaManager, provider_mock: Mock) -> None:
    """Test album tracks read from the official relationship endpoint with ordering."""
    doc = _load_doc("album_items.json")

    async def _pages(*_a: Any, **_k: Any) -> Any:
        yield doc

    provider_mock.api.paginate_jsonapi = _pages

    tracks = await media_manager.get_album_tracks("58756127")

    assert len(tracks) == 11
    assert tracks[0].name == "7 Years"
    assert tracks[0].track_number == 1
    assert tracks[0].disc_number == 1
    assert tracks[0].album is not None


async def test_get_album_tracks_skips_videos(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test a music video in the items relationship is not parsed as a track."""
    raw = _load_raw("album_items.json")
    raw["data"].insert(
        0, {"id": "99999", "type": "videos", "meta": {"volumeNumber": 1, "trackNumber": 1}}
    )
    raw["included"].append(
        {"id": "99999", "type": "videos", "attributes": {"title": "Bonus Video"}}
    )
    doc = JsonApiDocument(raw)

    async def _pages(*_a: Any, **_k: Any) -> Any:
        yield doc

    provider_mock.api.paginate_jsonapi = _pages

    tracks = await media_manager.get_album_tracks("58756127")

    assert len(tracks) == 11
    assert all(track.item_id != "99999" for track in tracks)


@pytest.mark.parametrize(
    ("attribute", "value"),
    [
        (None, None),
        ("copyright", "invalid"),
        ("externalLinks", ["invalid"]),
    ],
    ids=["null-attributes", "string-copyright", "string-external-link"],
)
async def test_get_album_tracks_skips_unparsable_track(
    attribute: str | None, value: Any, media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test one unusable track does not take the rest of the album down with it."""
    doc = JsonApiDocument(
        _corrupt_resource(_load_raw("album_items.json"), "58756128", attribute, value)
    )

    async def _pages(*_a: Any, **_k: Any) -> Any:
        yield doc

    provider_mock.api.paginate_jsonapi = _pages

    tracks = await media_manager.get_album_tracks("58756127")

    assert len(tracks) == 10
    assert all(track.item_id != "58756128" for track in tracks)
    provider_mock.logger.warning.assert_called_once()


def test_process_tracks_skips_track_with_invalid_media_metadata(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test a malformed playlist track is skipped without dropping valid siblings."""
    with open(LEGACY_FIXTURES_DIR / "tracks" / "track.json", encoding="utf-8") as f:
        malformed = json.load(f)
    malformed["item"]["mediaMetadata"] = "invalid"
    valid = {
        "id": 2,
        "title": "Valid Track",
        "duration": 120,
        "artists": [{"id": 2, "name": "Valid Artist"}],
    }

    tracks = media_manager._process_tracks([malformed, valid], 0)

    assert [track.item_id for track in tracks] == ["2"]
    provider_mock.logger.warning.assert_called_once()


def test_process_tracks_skips_track_with_invalid_item_wrapper(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test logging a malformed track wrapper does not abort the collection."""
    valid = {
        "id": 2,
        "title": "Valid Track",
        "duration": 120,
        "artists": [{"id": 2, "name": "Valid Artist"}],
    }

    tracks = media_manager._process_tracks([{"item": "invalid"}, valid], 0)

    assert [track.item_id for track in tracks] == ["2"]
    provider_mock.logger.warning.assert_called_once()


def test_process_tracks_skips_non_mapping_item(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test logging a non-mapping track does not abort the collection."""
    invalid = cast("dict[str, Any]", None)
    valid = {
        "id": 2,
        "title": "Valid Track",
        "duration": 120,
        "artists": [{"id": 2, "name": "Valid Artist"}],
    }

    tracks = media_manager._process_tracks([invalid, valid], 0)

    assert [track.item_id for track in tracks] == ["2"]
    provider_mock.logger.warning.assert_called_once()


@pytest.mark.parametrize(
    "error",
    [
        ClientError("connection lost"),
        LoginFailed("login failed"),
        RateLimited("rate limited", backoff_time=1),
        ResourceTemporarilyUnavailable("temporarily unavailable"),
        MediaNotFoundError("not found"),
    ],
    ids=lambda error: type(error).__name__,
)
@patch("music_assistant.providers.tidal.media.parse_track")
def test_process_tracks_propagates_fetch_errors(
    mock_parse_track: Mock,
    error: Exception,
    media_manager: TidalMediaManager,
) -> None:
    """Test fetch-level errors are never treated as skippable item errors."""
    mock_parse_track.side_effect = error

    with pytest.raises(type(error)):
        media_manager._process_tracks([{"id": "1"}], 0)


async def test_get_album_tracks_keeps_tracks_from_earlier_pages(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test an unusable track on a later page does not discard the earlier pages."""
    first_page = _load_doc("album_items.json")
    second_page = JsonApiDocument(
        {
            "data": [
                {"id": "998", "type": "tracks", "meta": {"volumeNumber": 1, "trackNumber": 12}},
                {"id": "999", "type": "tracks", "meta": {"volumeNumber": 1, "trackNumber": 13}},
            ],
            "included": [
                {"id": "998", "type": "tracks", "attributes": {"title": None}},
                {
                    "id": "999",
                    "type": "tracks",
                    "attributes": {"title": "Hidden Track", "duration": "PT3M0S"},
                },
            ],
        }
    )

    async def _pages(*_a: Any, **_k: Any) -> Any:
        yield first_page
        yield second_page

    provider_mock.api.paginate_jsonapi = _pages

    tracks = await media_manager.get_album_tracks("58756127")

    assert len(tracks) == 12
    assert tracks[0].name == "7 Years"
    assert tracks[-1].name == "Hidden Track"
    assert tracks[-1].track_number == 13


@pytest.mark.parametrize(
    "item_numbers",
    [(1, 2, 3, 4, 5), (1, 2, 1, 2, 1)],
    ids=["album_wide", "per_volume"],
)
async def test_get_album_tracks_numbers_tracks_per_volume(
    media_manager: TidalMediaManager, provider_mock: Mock, item_numbers: tuple[int, ...]
) -> None:
    """Test track numbers restart on each volume whichever way Tidal numbers them."""
    volumes = (1, 1, 2, 2, 3)
    doc = JsonApiDocument(
        {
            "data": [
                {
                    "id": str(idx),
                    "type": "tracks",
                    "meta": {"volumeNumber": volume, "trackNumber": number},
                }
                for idx, (volume, number) in enumerate(zip(volumes, item_numbers, strict=True))
            ],
            "included": [
                {
                    "id": str(idx),
                    "type": "tracks",
                    "attributes": {"title": f"Track {idx}", "duration": "PT3M0S"},
                }
                for idx in range(len(volumes))
            ],
        }
    )

    async def _pages(*_a: Any, **_k: Any) -> Any:
        yield doc

    provider_mock.api.paginate_jsonapi = _pages

    tracks = await media_manager.get_album_tracks("107050976")

    assert [(track.disc_number, track.track_number) for track in tracks] == [
        (1, 1),
        (1, 2),
        (2, 1),
        (2, 2),
        (3, 1),
    ]


@pytest.mark.parametrize("missing_number", [{"trackNumber": None}, {}], ids=["null", "absent"])
async def test_get_album_tracks_keeps_zero_for_a_missing_track_number(
    media_manager: TidalMediaManager, provider_mock: Mock, missing_number: dict[str, Any]
) -> None:
    """Test an item without a track number gets 0 and leaves its volume's numbering intact."""
    metas = [
        {"volumeNumber": 1, "trackNumber": 1},
        {"volumeNumber": 1, "trackNumber": 2},
        {"volumeNumber": 2, "trackNumber": 3},
        {"volumeNumber": 2, **missing_number},
        {"volumeNumber": 2, "trackNumber": 4},
    ]
    doc = JsonApiDocument(
        {
            "data": [
                {"id": str(idx), "type": "tracks", "meta": meta} for idx, meta in enumerate(metas)
            ],
            "included": [
                {
                    "id": str(idx),
                    "type": "tracks",
                    "attributes": {"title": f"Track {idx}", "duration": "PT3M0S"},
                }
                for idx in range(len(metas))
            ],
        }
    )

    async def _pages(*_a: Any, **_k: Any) -> Any:
        yield doc

    provider_mock.api.paginate_jsonapi = _pages

    tracks = await media_manager.get_album_tracks("107050976")

    assert [(track.disc_number, track.track_number) for track in tracks] == [
        (1, 1),
        (1, 2),
        (2, 1),
        (2, 0),
        (2, 2),
    ]


async def test_get_album_tracks_fetch_failure_propagates(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test a failure to read a page is raised instead of returning a partial album."""

    async def _pages(*_a: Any, **_k: Any) -> Any:
        yield _load_doc("album_items.json")
        raise ClientError("connection lost")

    provider_mock.api.paginate_jsonapi = _pages

    with pytest.raises(ClientError):
        await media_manager.get_album_tracks("58756127")


async def test_get_album_tracks_missing_album_still_not_found(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test an album that is gone is still reported as not found."""

    async def _pages(*_a: Any, **_k: Any) -> Any:
        for _ in ():  # never yields: the api client raises while fetching the first page
            yield
        raise MediaNotFoundError("Item not found: albums/1/relationships/items")

    provider_mock.api.paginate_jsonapi = _pages

    with pytest.raises(MediaNotFoundError):
        await media_manager.get_album_tracks("1")


async def test_get_artist_albums(media_manager: TidalMediaManager, provider_mock: Mock) -> None:
    """Test artist albums read from the official relationship endpoint."""
    doc = _load_doc("artist_albums.json")

    async def _pages(*_a: Any, **_k: Any) -> Any:
        yield doc

    provider_mock.api.paginate_jsonapi = _pages

    albums = await media_manager.get_artist_albums("4184211")

    # 20 resources, 8 real albums; the rest are quality-tier duplicates
    assert len(albums) == 8
    assert all(album.item_id for album in albums)


async def test_get_artist_albums_lists_atmos_editions(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """With Dolby Atmos on, each Atmos edition is listed right after the same stereo album."""
    doc = _load_doc("artist_albums.json")
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def _pages(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        yield doc

    provider_mock.api.paginate_jsonapi = _pages
    stereo = [album.item_id for album in await media_manager.get_artist_albums("4184211")]
    provider_mock.dolby_atmos_enabled = True
    albums = await media_manager.get_artist_albums("4184211")

    atmos_of = {
        "541781510": "541774424",
        "524821384": "526469854",
        "516642294": "516639641",
        "429400346": "429408903",
        "387207713": "387296967",
        "355219323": "360196518",
    }
    expected: list[tuple[str, str]] = []
    for item_id in stereo:
        expected.append((item_id, ""))
        if item_id in atmos_of:
            expected.append((atmos_of[item_id], "Dolby Atmos"))
    assert [(album.item_id, album.version) for album in albums] == expected
    # the setting changes nothing about the request
    assert calls[0] == calls[1]


async def test_atmos_editions_do_not_count_toward_the_album_limit(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """With Dolby Atmos on, a large discography holds the same albums from the same pages."""
    resources: list[dict[str, Any]] = []
    for number in range(150):
        resources.append(_listed_album(number))
        if number < 40:
            resources.append(_listed_album(number, atmos=True))
    pages_served = 0

    async def _pages(*_a: Any, **_k: Any) -> Any:
        nonlocal pages_served
        for page in itertools.batched(resources, 20, strict=False):
            pages_served += 1
            yield _listing_doc(list(page))

    provider_mock.api.paginate_jsonapi = _pages
    without_atmos = await media_manager.get_artist_albums("4184211")
    pages_without_atmos, pages_served = pages_served, 0
    provider_mock.dolby_atmos_enabled = True
    with_atmos = await media_manager.get_artist_albums("4184211")

    names = [album.name for album in without_atmos]
    assert names == [f"Album {number}" for number in range(100)]
    assert [album.name for album in with_atmos if not album.version] == names
    assert [album.item_id for album in with_atmos] == [
        item_id
        for number in range(100)
        for item_id in ([str(number), f"{number}-atmos"] if number < 40 else [str(number)])
    ]
    assert pages_served == pages_without_atmos == 7


async def test_parsing_a_listing_lets_other_tasks_run(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """A long listing hands the event loop back after each album it parses."""

    async def _pages(*_a: Any, **_k: Any) -> Any:
        yield _listing_doc([_listed_album(number) for number in range(30)])

    provider_mock.api.paginate_jsonapi = _pages
    with patch(
        "music_assistant.providers.tidal.media.asyncio.sleep", new_callable=AsyncMock
    ) as sleep:
        albums = await media_manager.get_artist_albums("4184211")

    assert len(albums) == 30
    assert sleep.await_args_list == [call(0)] * 30


@pytest.mark.parametrize(
    ("enabled", "expected"),
    [
        (False, [("1", ""), ("2-atmos", ""), ("3", "")]),
        (
            True,
            [("1", ""), ("1-atmos", "Dolby Atmos"), ("2-atmos", "Dolby Atmos"), ("3", "")],
        ),
    ],
)
async def test_get_artist_albums_atmos_edition_apart_from_its_stereo_one(
    media_manager: TidalMediaManager,
    provider_mock: Mock,
    enabled: bool,
    expected: list[tuple[str, str]],
) -> None:
    """An Atmos edition on a later page is found, and one without a stereo edition is kept."""

    async def _pages(*_a: Any, **_k: Any) -> Any:
        yield _listing_doc([_listed_album(1), _listed_album(2, atmos=True)])
        yield _listing_doc([_listed_album(3), _listed_album(1, atmos=True)])

    provider_mock.dolby_atmos_enabled = enabled
    provider_mock.api.paginate_jsonapi = _pages

    albums = await media_manager.get_artist_albums("4184211")

    assert [(album.item_id, album.version) for album in albums] == expected


@pytest.mark.parametrize(
    ("enabled", "expected"),
    [
        (False, ["own", "shared", "none", "last", "own-atmos"]),
        (
            True,
            ["own", "shared", "shared-atmos", "none", "none-atmos", "last", "own-atmos"],
        ),
    ],
)
async def test_get_artist_tracks_atmos_edition(
    media_manager: TidalMediaManager, provider_mock: Mock, enabled: bool, expected: list[str]
) -> None:
    """With Dolby Atmos on, both track listings of an artist have every Atmos edition."""
    doc = _listing_doc(
        [
            _listed_track("own", "USAAA2400001"),
            _listed_track("shared", "USAAA2400002"),
            _listed_track("none", None),
            _listed_track("last", "USAAA2400003"),
            _listed_track("own", "USAAA2400004", atmos=True),
            _listed_track("shared", "USAAA2400002", atmos=True),
            _listed_track("none", None, atmos=True),
        ]
    )

    async def _pages(*_a: Any, **_k: Any) -> Any:
        yield doc

    provider_mock.dolby_atmos_enabled = enabled
    provider_mock.api.paginate_jsonapi = _pages
    provider_mock.api.get_jsonapi.return_value = doc

    for tracks in (
        await media_manager.get_artist_tracks("4184211"),
        await media_manager.get_artist_toptracks("4184211"),
    ):
        assert [track.item_id for track in tracks] == expected
        for track in tracks:
            is_atmos = enabled and track.item_id.endswith("-atmos")
            assert track.version == ("Dolby Atmos" if is_atmos else "")


async def test_get_artist_toptracks(media_manager: TidalMediaManager, provider_mock: Mock) -> None:
    """Test artist top tracks read from the official relationship endpoint."""
    provider_mock.api.get_jsonapi.return_value = _load_doc("artist_toptracks.json")

    tracks = await media_manager.get_artist_toptracks("4184211")

    # one isrc collision in the fixture
    assert len(tracks) == 19
    provider_mock.api.get_jsonapi.assert_called_with(
        "artists/4184211/relationships/tracks",
        params={"collapseBy": "FINGERPRINT"},
        include=["tracks.artists", "tracks.albums.coverArt"],
        replace_media="tracks",
    )


async def test_get_artist_tracks(media_manager: TidalMediaManager, provider_mock: Mock) -> None:
    """Test the full artist track list paginated from the official relationship endpoint."""
    doc = _load_doc("artist_toptracks.json")
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def _pages(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        yield doc
        yield doc

    provider_mock.api.paginate_jsonapi = _pages

    tracks = await media_manager.get_artist_tracks("4184211")

    # same page twice: cross-page duplicates collapse too
    assert len(tracks) == 19
    assert all(track.item_id for track in tracks)
    assert calls == [
        (
            ("artists/4184211/relationships/tracks",),
            {
                "params": {"collapseBy": "FINGERPRINT"},
                "include": ["tracks.artists", "tracks.albums.coverArt"],
                "replace_media": "tracks",
            },
        )
    ]


async def test_get_artist_tracks_stops_at_the_limit(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """A long track list ends at the limit, without the pages beyond it being requested."""
    resources = [_listed_track(f"Track {number}", f"USAAA{number:07d}") for number in range(150)]
    pages_served = 0

    async def _pages(*_a: Any, **_k: Any) -> Any:
        nonlocal pages_served
        for page in itertools.batched(resources, 20, strict=False):
            pages_served += 1
            yield _listing_doc(list(page))

    provider_mock.api.paginate_jsonapi = _pages

    tracks = await media_manager.get_artist_tracks("4184211")

    assert [track.name for track in tracks] == [f"Track {number}" for number in range(100)]
    assert pages_served == 5


async def test_get_artist_albums_skips_unparsable_album(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """
    Test one unusable album does not empty the artist's discography.

    Album 402225791 has no quality variants, so the collapse cannot swap in a sibling.
    """
    doc = JsonApiDocument(_break_resource(_load_raw("artist_albums.json"), "402225791"))

    async def _pages(*_a: Any, **_k: Any) -> Any:
        yield doc

    provider_mock.api.paginate_jsonapi = _pages

    albums = await media_manager.get_artist_albums("4184211")

    assert len(albums) == 7
    assert all(album.item_id != "402225791" for album in albums)


async def test_get_artist_toptracks_skips_unparsable_track(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """
    Test one unusable track does not empty the artist's top tracks.

    Track 58503071 has a unique isrc, so the collapse cannot swap in a sibling.
    """
    provider_mock.api.get_jsonapi.return_value = JsonApiDocument(
        _break_resource(_load_raw("artist_toptracks.json"), "58503071")
    )

    tracks = await media_manager.get_artist_toptracks("4184211")

    assert len(tracks) == 18
    assert all(track.item_id != "58503071" for track in tracks)


async def test_get_artist_albums_skips_resource_with_null_attributes(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test a resource with null attributes cannot abort the whole listing."""
    raw = _load_raw("artist_albums.json")
    broken = {"type": "albums", "id": "999999999", "attributes": None}
    raw["data"].append({"type": "albums", "id": "999999999"})
    raw["included"].append(broken)
    doc = JsonApiDocument(raw)

    async def _pages(*_a: Any, **_k: Any) -> Any:
        yield doc

    provider_mock.api.paginate_jsonapi = _pages

    albums = await media_manager.get_artist_albums("4184211")

    assert len(albums) == 8
    provider_mock.logger.warning.assert_called_once()


async def test_get_artist_albums_stops_paging_at_limit(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test a large discography stops paging once the album limit is reached."""
    pages_served = 0

    async def _pages(*_a: Any, **_k: Any) -> Any:
        nonlocal pages_served
        for page in range(50):
            pages_served += 1
            ids = [str(page * 20 + idx) for idx in range(20)]
            yield JsonApiDocument(
                {
                    "data": [{"id": album_id, "type": "albums"} for album_id in ids],
                    "included": [
                        {
                            "id": album_id,
                            "type": "albums",
                            "attributes": {"title": f"Album {album_id}", "albumType": "ALBUM"},
                        }
                        for album_id in ids
                    ],
                }
            )

    provider_mock.api.paginate_jsonapi = _pages

    albums = await media_manager.get_artist_albums("4184211")

    assert len(albums) == 100
    assert albums[-1].item_id == "99"
    assert pages_served == 5


async def test_get_artist_toptracks_falls_back_to_sibling_variant(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test a broken winner falls back to its sibling (title is not part of the isrc key)."""
    provider_mock.api.get_jsonapi.return_value = JsonApiDocument(
        _break_resource(_load_raw("artist_toptracks.json"), "242149003")
    )

    tracks = await media_manager.get_artist_toptracks("4184211")

    assert len(tracks) == 19
    ids = {track.item_id for track in tracks}
    assert "242744824" in ids
    assert "242149003" not in ids


async def test_get_artist_toptracks_fetch_failure_propagates(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test a failure to read the top tracks is raised instead of reported as empty."""
    provider_mock.api.get_jsonapi.side_effect = ClientError("connection lost")

    with pytest.raises(ClientError):
        await media_manager.get_artist_toptracks("4184211")


async def test_get_similar_tracks_respects_limit(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test similar tracks are read from the official endpoint and capped to the limit."""
    provider_mock.api.get_jsonapi.return_value = _load_doc("similar_tracks.json")

    tracks = await media_manager.get_similar_tracks("58756128", limit=5)

    assert len(tracks) == 5


async def test_get_similar_tracks_fills_the_limit_around_an_unparsable_track(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test the limit is still filled when one of the similar tracks cannot be parsed."""
    raw = _load_raw("similar_tracks.json")
    provider_mock.api.get_jsonapi.return_value = JsonApiDocument(
        _break_resource(raw, raw["data"][0]["id"])
    )

    tracks = await media_manager.get_similar_tracks("58756128", limit=5)

    assert len(tracks) == 5
    assert all(track.item_id != raw["data"][0]["id"] for track in tracks)


async def test_get_similar_artists(media_manager: TidalMediaManager, provider_mock: Mock) -> None:
    """Test similar artists read from the official relationship endpoint."""
    provider_mock.api.get_jsonapi.return_value = _load_doc("similar_artists.json")

    artists = await media_manager.get_similar_artists("4184211")

    assert len(artists) == 20
    provider_mock.api.get_jsonapi.assert_called_with(
        "artists/4184211/relationships/similarArtists",
        include=["similarArtists.profileArt"],
    )


async def test_get_similar_artists_skips_unparsable_artist(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test one unusable artist does not empty the similar artists."""
    raw = _load_raw("similar_artists.json")
    provider_mock.api.get_jsonapi.return_value = JsonApiDocument(
        _break_resource(raw, raw["data"][0]["id"])
    )

    artists = await media_manager.get_similar_artists("4184211")

    assert len(artists) == 19
    assert all(artist.item_id != raw["data"][0]["id"] for artist in artists)


async def test_search_skips_unparsable_track(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test one unusable track does not drop the whole search result."""
    raw = _load_raw("search.json")
    broken_id = raw["data"][0]["relationships"]["tracks"]["data"][0]["id"]
    provider_mock.api.get_jsonapi.return_value = JsonApiDocument(_break_resource(raw, broken_id))

    results = await media_manager.search("lukas graham", [MediaType.TRACK], limit=5)

    assert len(results.tracks) == 4
    assert all(track.item_id != broken_id for track in results.tracks)


@patch("music_assistant.providers.tidal.media.parse_track_v2")
async def test_favorite_tracks_skips_unparsable_track(
    mock_parse_track: Mock, media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test one unusable favourite does not fail the whole favourites playlist."""
    doc = JsonApiDocument(
        {
            "data": [
                {"type": "tracks", "id": "1"},
                {"type": "tracks", "id": "2"},
                {"type": "tracks", "id": "3"},
            ],
            "included": [
                {"type": "tracks", "id": "1", "attributes": {}},
                {"type": "tracks", "id": "2", "attributes": {}},
                {"type": "tracks", "id": "3", "attributes": {}},
            ],
        }
    )

    async def _pages(*_a: Any, **_k: Any) -> Any:
        yield doc

    provider_mock.api.paginate_jsonapi = _pages
    mock_parse_track.side_effect = [Mock(item_id="1"), KeyError("id"), Mock(item_id="3")]

    tracks = await media_manager.get_playlist_tracks("favorite_tracks", page=0)

    assert [track.item_id for track in tracks] == ["1", "3"]
    assert [track.position for track in tracks] == [1, 2]


@patch("music_assistant.providers.tidal.media.parse_playlist")
async def test_get_playlist(
    mock_parse_playlist: Mock, media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test get_playlist."""
    provider_mock.api.get.return_value = {"uuid": "1", "title": "Test Playlist"}
    mock_parse_playlist.return_value = Mock(item_id="1")

    playlist = await media_manager.get_playlist("1")

    assert playlist.item_id == "1"
    provider_mock.api.get.assert_called_with("playlists/1")
    mock_parse_playlist.assert_called_once()


@patch("music_assistant.providers.tidal.media.parse_track")
async def test_get_playlist_tracks(
    mock_parse_track: Mock, media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test get_playlist_tracks."""
    provider_mock.api.get.return_value = {"items": [{"id": 1}]}
    mock_parse_track.return_value = Mock(item_id="1")

    tracks = await media_manager.get_playlist_tracks("1")

    assert len(tracks) == 1
    assert tracks[0].item_id == "1"
    provider_mock.api.get.assert_called_with(
        "playlists/1/tracks",
        params={"limit": 200, "offset": 0},
    )


async def test_get_playlist_favorite_tracks(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test get_playlist returns the virtual favorite tracks playlist without an API call."""
    playlist = await media_manager.get_playlist("favorite_tracks")

    assert playlist.item_id == "favorite_tracks"
    assert playlist.name == "Favorite Tracks"
    assert not playlist.is_editable
    provider_mock.api.get.assert_not_called()


@patch("music_assistant.providers.tidal.media.parse_track_v2")
async def test_get_playlist_tracks_favorite_tracks(
    mock_parse_track: Mock, media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test get_playlist_tracks walks the official collection with sequential positions."""
    doc = JsonApiDocument(
        {
            "data": [
                {"type": "tracks", "id": "1"},
                {"type": "tracks", "id": "2"},
            ],
            "included": [
                {"type": "tracks", "id": "1", "attributes": {}},
                {"type": "tracks", "id": "2", "attributes": {}},
            ],
        }
    )

    async def _pages(*_a: Any, **_k: Any) -> Any:
        yield doc

    provider_mock.api.paginate_jsonapi = _pages
    mock_parse_track.side_effect = [Mock(item_id="1"), Mock(item_id="2")]

    tracks = await media_manager.get_playlist_tracks("favorite_tracks", page=0)

    assert len(tracks) == 2
    assert tracks[0].item_id == "1"
    assert tracks[0].position == 1
    assert tracks[1].item_id == "2"
    assert tracks[1].position == 2


@patch("music_assistant.providers.tidal.media.parse_track_v2")
async def test_favorite_tracks_walk_feeds_churn_cache(
    mock_parse_track: Mock, media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """
    Test the favourites walk hands each linkage item to note_replaced_track.

    The read is made with replaceMedia, so Tidal already computed any stale->live
    replacement pairs; discarding them would waste the largest healing source.
    """
    items = [{"type": "tracks", "id": "1"}, {"type": "tracks", "id": "2"}]
    doc = JsonApiDocument(
        {
            "data": items,
            "included": [
                {"type": "tracks", "id": "1", "attributes": {}},
                {"type": "tracks", "id": "2", "attributes": {}},
            ],
        }
    )

    async def _pages(*_a: Any, **_k: Any) -> Any:
        yield doc

    provider_mock.api.paginate_jsonapi = _pages
    mock_parse_track.side_effect = [Mock(item_id="1"), Mock(item_id="2")]

    await media_manager.get_playlist_tracks("favorite_tracks", page=0)

    assert provider_mock.note_replaced_track.call_count == 2
    provider_mock.note_replaced_track.assert_any_call(items[0])
    provider_mock.note_replaced_track.assert_any_call(items[1])


async def test_get_playlist_tracks_favorite_tracks_later_page(
    media_manager: TidalMediaManager, provider_mock: Mock
) -> None:
    """Test get_playlist_tracks returns nothing for pages after the first, without a fetch."""
    provider_mock.api.paginate_jsonapi = Mock()

    tracks = await media_manager.get_playlist_tracks("favorite_tracks", page=1)

    assert tracks == []
    provider_mock.api.paginate_jsonapi.assert_not_called()
