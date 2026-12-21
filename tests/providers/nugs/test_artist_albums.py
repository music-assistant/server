"""Test the albums listed for a Nugs.net artist."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from music_assistant_models.enums import ListingType, SortDirection, SortField

from music_assistant.controllers.music.listing import apply_listing
from music_assistant.providers.nugs import NugsProvider


async def test_get_artist_albums_stops_paging_at_limit(provider: NugsProvider) -> None:
    """A large discography stops paging once the album limit is reached."""

    async def _get_data(_nugs_api: str, _endpoint: str, **kwargs: Any) -> dict[str, Any]:
        offset, limit = kwargs["offset"], kwargs["limit"]
        items = [{"id": str(idx)} for idx in range(offset, min(offset + limit, 1000))]
        return {"total": 1000, "items": items}

    provider._get_data = AsyncMock(side_effect=_get_data)  # type: ignore[method-assign]
    provider._parse_album = Mock(side_effect=lambda item: item["id"])  # type: ignore[method-assign]
    get_artist_albums = cast("Any", NugsProvider.get_artist_albums).__wrapped__

    albums = await get_artist_albums(provider, "1125")

    assert albums == [str(idx) for idx in range(100)]
    assert provider._get_data.await_count == 1


async def test_artist_albums_sort_newest_show_first(provider: NugsProvider) -> None:
    """Shows of one year sort by their date, newest first, like the artist page asks."""
    dates = ["2026-12-12", "2026-12-06", "2026-11-11", "2026-10-02", "2026-10-01", "2025-12-04"]
    items = [
        {
            "id": str(idx),
            "type": "show",
            "title": f"{date[5:7].lstrip('0')}-{date[8:].lstrip('0')}-{date[:4]} Some Venue",
            "performanceDate": f"{date}T00:00:00",
            "albumReleaseDate": None,
            "artist": {"id": "1084", "name": "Spafford"},
        }
        for idx, date in enumerate(dates)
    ]
    provider._get_data = AsyncMock(return_value={"total": len(items), "items": items})  # type: ignore[method-assign]
    get_artist_albums = cast("Any", NugsProvider.get_artist_albums).__wrapped__

    albums = apply_listing(
        await get_artist_albums(provider, "1084"),
        ListingType.ARTIST_ALBUMS,
        sort_field=SortField.RELEASE_DATE,
        sort_direction=SortDirection.DESC,
        limit=5,
    )

    assert [album.item_id for album in albums] == ["0", "1", "2", "3", "4"]


@pytest.mark.parametrize(
    "date_fields",
    [
        {"performanceDate": "2026-12-12T00:00:00"},  # releases/recent show
        {"performanceDate": None, "albumReleaseDate": "2026-12-12T00:00:00"},  # studio album
        {"performanceDate": "12/12/2026", "performanceDateYear": "2026"},  # shows/{id}
        {"performanceDate": None, "releaseDateFormatted": "2026/12/12"},  # shows/{id} album
    ],
)
def test_parse_album_release_date(provider: NugsProvider, date_fields: dict[str, Any]) -> None:
    """Every date spelling of the Nugs API gives the album its release date and year."""
    album = provider._parse_album(
        {"id": "1", "title": "Show", "artistID": None, "artistName": None, **date_fields}
    )

    assert album.metadata.release_date == datetime(2026, 12, 12, tzinfo=UTC)
    assert album.year == 2026
