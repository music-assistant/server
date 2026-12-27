"""Tests for the Tidal library sync marker."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from aiohttp import ClientResponse
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import MediaNotFoundError

from music_assistant.providers.tidal.api_client import TidalAPIClient
from music_assistant.providers.tidal.constants import OPEN_API_URL
from music_assistant.providers.tidal.library import TidalLibraryManager
from music_assistant.providers.tidal.provider import TidalProvider

MARKER_MEDIA_TYPES = [
    (MediaType.ARTIST, "userCollectionArtists", "artists"),
    (MediaType.ALBUM, "userCollectionAlbums", "albums"),
    (MediaType.TRACK, "userCollectionTracks", "tracks"),
]

ITEMS = [
    ("300", "2026-12-20T10:00:00.000Z"),
    ("200", "2026-11-02T08:30:00.000Z"),
    ("100", "2026-01-15T19:45:00.000Z"),
]


def _collection(
    resource: str,
    item_type: str,
    count: int | None,
    items: list[tuple[str, str]],
    last_modified: str | None = None,
) -> dict[str, Any]:
    """Return a userCollection resource document with its first page of item linkage."""
    attributes: dict[str, Any] = {}
    if count is not None:
        attributes["numberOfItems"] = count
    if last_modified is not None:
        attributes["lastModifiedAt"] = last_modified
    linkage = [{"id": i, "type": item_type, "meta": {"addedAt": a}} for i, a in items]
    return {
        "data": {
            "id": "12345",
            "type": resource,
            "attributes": attributes,
            "relationships": {
                "items": {
                    "data": linkage,
                    "links": {"self": f"/{resource}/me/relationships/items"},
                }
            },
        },
        "links": {"self": f"/{resource}/me"},
    }


def _serve(provider_mock: Mock, *bodies: dict[str, Any], status: int = 200) -> MagicMock:
    """Answer each HTTP request with the next body and return the request mock."""
    responses = iter(bodies)

    def _request(*_args: Any, **_kwargs: Any) -> AsyncMock:
        response = AsyncMock(spec=ClientResponse)
        response.status = status
        response.headers = {}
        response.json.return_value = next(responses, {})
        ctx = AsyncMock()
        ctx.__aenter__.return_value = response
        return ctx

    request = MagicMock(side_effect=_request)
    provider_mock.mass.http_session.request = request
    return request


@pytest.fixture
def library_manager(provider_mock: Mock) -> TidalLibraryManager:
    """Return a library manager that talks through a real (throttled) API client."""
    provider_mock.api = TidalAPIClient(provider_mock)
    return TidalLibraryManager(provider_mock)


async def _markers(
    library_manager: TidalLibraryManager,
    provider_mock: Mock,
    media_type: MediaType,
    *bodies: dict[str, Any],
) -> list[str | None]:
    """Return the marker of each given collection document."""
    _serve(provider_mock, *bodies)
    return [await library_manager.get_sync_marker(media_type) for _ in bodies]


@pytest.mark.parametrize(("media_type", "resource", "item_type"), MARKER_MEDIA_TYPES)
async def test_marker_stays_equal_for_unchanged_listing(
    library_manager: TidalLibraryManager,
    provider_mock: Mock,
    media_type: MediaType,
    resource: str,
    item_type: str,
) -> None:
    """The same collection gives the same marker."""
    body = _collection(resource, item_type, 3, ITEMS, "2026-12-20T10:00:00Z")
    first, second = await _markers(library_manager, provider_mock, media_type, body, body)
    assert first is not None
    assert first == second


@pytest.mark.parametrize(("media_type", "resource", "item_type"), MARKER_MEDIA_TYPES)
async def test_marker_changes_when_item_added(
    library_manager: TidalLibraryManager,
    provider_mock: Mock,
    media_type: MediaType,
    resource: str,
    item_type: str,
) -> None:
    """A new favourite changes the marker."""
    added = [("400", "2026-12-24T09:00:00.000Z"), *ITEMS]
    before, after = await _markers(
        library_manager,
        provider_mock,
        media_type,
        _collection(resource, item_type, 3, ITEMS),
        _collection(resource, item_type, 4, added),
    )
    assert None not in (before, after)
    assert before != after


@pytest.mark.parametrize(("media_type", "resource", "item_type"), MARKER_MEDIA_TYPES)
async def test_marker_changes_when_older_item_removed(
    library_manager: TidalLibraryManager,
    provider_mock: Mock,
    media_type: MediaType,
    resource: str,
    item_type: str,
) -> None:
    """Removing an item beyond the first page changes the marker through the count."""
    before, after = await _markers(
        library_manager,
        provider_mock,
        media_type,
        _collection(resource, item_type, 25, ITEMS),
        _collection(resource, item_type, 24, ITEMS),
    )
    assert None not in (before, after)
    assert before != after


@pytest.mark.parametrize(("media_type", "resource", "item_type"), MARKER_MEDIA_TYPES)
async def test_marker_changes_when_one_removed_and_another_added(
    library_manager: TidalLibraryManager,
    provider_mock: Mock,
    media_type: MediaType,
    resource: str,
    item_type: str,
) -> None:
    """A removal plus an addition keeps the count, yet changes the marker through the newest id."""
    # the added item has the removed one's date, so only its id tells them apart
    swapped = [("400", ITEMS[0][1]), *ITEMS[1:]]
    before, after = await _markers(
        library_manager,
        provider_mock,
        media_type,
        _collection(resource, item_type, 3, ITEMS),
        _collection(resource, item_type, 3, swapped),
    )
    assert None not in (before, after)
    assert before != after


@pytest.mark.parametrize(("media_type", "resource", "item_type"), MARKER_MEDIA_TYPES)
async def test_marker_changes_when_newest_item_added_again(
    library_manager: TidalLibraryManager,
    provider_mock: Mock,
    media_type: MediaType,
    resource: str,
    item_type: str,
) -> None:
    """Removing the newest item and adding it again changes the marker through its date."""
    added_again = [("300", "2026-12-24T09:00:00.000Z"), *ITEMS[1:]]
    before, after = await _markers(
        library_manager,
        provider_mock,
        media_type,
        _collection(resource, item_type, 3, ITEMS),
        _collection(resource, item_type, 3, added_again),
    )
    assert None not in (before, after)
    assert before != after


@pytest.mark.parametrize(("media_type", "resource", "item_type"), MARKER_MEDIA_TYPES)
async def test_marker_changes_with_last_modified(
    library_manager: TidalLibraryManager,
    provider_mock: Mock,
    media_type: MediaType,
    resource: str,
    item_type: str,
) -> None:
    """A collection Tidal reports as modified changes the marker."""
    before, after = await _markers(
        library_manager,
        provider_mock,
        media_type,
        _collection(resource, item_type, 3, ITEMS, "2026-12-20T10:00:00Z"),
        _collection(resource, item_type, 3, ITEMS, "2026-12-24T09:00:00Z"),
    )
    assert None not in (before, after)
    assert before != after


@pytest.mark.parametrize(("media_type", "resource", "item_type"), MARKER_MEDIA_TYPES)
async def test_marker_for_empty_collection(
    library_manager: TidalLibraryManager,
    provider_mock: Mock,
    media_type: MediaType,
    resource: str,
    item_type: str,
) -> None:
    """An empty collection still has a marker."""
    [marker] = await _markers(
        library_manager, provider_mock, media_type, _collection(resource, item_type, 0, [])
    )
    assert marker == "0|||"


@pytest.mark.parametrize(("media_type", "resource", "item_type"), MARKER_MEDIA_TYPES)
async def test_no_marker_without_count(
    library_manager: TidalLibraryManager,
    provider_mock: Mock,
    media_type: MediaType,
    resource: str,
    item_type: str,
) -> None:
    """An answer without the number of items gives no marker."""
    [marker] = await _markers(
        library_manager, provider_mock, media_type, _collection(resource, item_type, None, ITEMS)
    )
    assert marker is None


@pytest.mark.parametrize(("media_type", "resource", "item_type"), MARKER_MEDIA_TYPES)
async def test_no_marker_without_item_linkage(
    library_manager: TidalLibraryManager,
    provider_mock: Mock,
    media_type: MediaType,
    resource: str,
    item_type: str,
) -> None:
    """An answer without the item linkage gives no marker."""
    body = _collection(resource, item_type, 3, ITEMS)
    del body["data"]["relationships"]["items"]["data"]
    [marker] = await _markers(library_manager, provider_mock, media_type, body)
    assert marker is None


@pytest.mark.parametrize(
    "linkage",
    [
        [],
        [{"id": "300", "type": "tracks"}],
        [{"id": "300", "type": "tracks", "meta": {"addedAt": None}}],
        [{"type": "tracks", "meta": {"addedAt": ITEMS[0][1]}}],
    ],
    ids=["no_entries", "no_meta", "null_date", "no_id"],
)
async def test_no_marker_without_newest_item_of_filled_collection(
    library_manager: TidalLibraryManager, provider_mock: Mock, linkage: list[dict[str, Any]]
) -> None:
    """A filled collection without the id and date of its newest item gives no marker."""
    body = _collection("userCollectionTracks", "tracks", 3, ITEMS)
    body["data"]["relationships"]["items"]["data"] = linkage
    [marker] = await _markers(library_manager, provider_mock, MediaType.TRACK, body)
    assert marker is None


async def test_marker_with_null_last_modified(
    library_manager: TidalLibraryManager, provider_mock: Mock
) -> None:
    """A collection without a change date still has a marker of its count and newest item."""
    body = _collection("userCollectionTracks", "tracks", 3, ITEMS)
    body["data"]["attributes"]["lastModifiedAt"] = None
    [marker] = await _markers(library_manager, provider_mock, MediaType.TRACK, body)
    assert marker == f"3||{ITEMS[0][0]}|{ITEMS[0][1]}"


@pytest.mark.parametrize(("media_type", "resource", "item_type"), MARKER_MEDIA_TYPES)
async def test_marker_takes_one_throttled_request(
    library_manager: TidalLibraryManager,
    provider_mock: Mock,
    media_type: MediaType,
    resource: str,
    item_type: str,
) -> None:
    """The marker costs one request to the collection, through the API throttler."""
    request = _serve(provider_mock, _collection(resource, item_type, 3, ITEMS))
    acquire = AsyncMock(return_value=0.0)
    with patch("music_assistant.helpers.throttle_retry.Throttler.acquire", new=acquire):
        await library_manager.get_sync_marker(media_type)

    acquire.assert_awaited_once()
    request.assert_called_once()
    method, url = request.call_args.args
    assert (method, url) == ("GET", f"{OPEN_API_URL}/{resource}/me")
    assert request.call_args.kwargs["params"]["includeLinkage"] == "items"


async def test_marker_request_error_propagates(
    library_manager: TidalLibraryManager, provider_mock: Mock
) -> None:
    """A failed request raises instead of giving a marker."""
    _serve(provider_mock, {}, status=404)
    with pytest.raises(MediaNotFoundError):
        await library_manager.get_sync_marker(MediaType.TRACK)


async def test_provider_gives_no_marker_for_playlists() -> None:
    """Playlists get no marker and cost no request."""
    provider = object.__new__(TidalProvider)
    provider.library = Mock(get_sync_marker=AsyncMock(return_value="3|||"))

    assert await provider.get_library_sync_marker(MediaType.PLAYLIST) is None
    provider.library.get_sync_marker.assert_not_awaited()


@pytest.mark.parametrize("media_type", [MediaType.ARTIST, MediaType.ALBUM, MediaType.TRACK])
async def test_provider_marker_comes_from_library(media_type: MediaType) -> None:
    """Artists, albums and tracks take their marker from the library manager."""
    provider = object.__new__(TidalProvider)
    provider.library = Mock(get_sync_marker=AsyncMock(return_value="3|||"))

    assert await provider.get_library_sync_marker(media_type) == "3|||"
    provider.library.get_sync_marker.assert_awaited_once_with(media_type)
