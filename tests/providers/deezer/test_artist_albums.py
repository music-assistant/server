"""Test the albums listed for a Deezer artist."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, Mock, call

from music_assistant.providers.deezer import media
from music_assistant.providers.deezer.media import DeezerMediaManager

if TYPE_CHECKING:
    import pytest

    from music_assistant.providers.deezer.provider import DeezerProvider


def _page(start: int, total: int) -> SimpleNamespace:
    """Return one page of 25 albums of an artist, as the GraphQL client parses it."""
    edges = [SimpleNamespace(node=SimpleNamespace(id=str(idx))) for idx in range(start, start + 25)]
    has_next_page = start + 25 < total
    page_info = SimpleNamespace(has_next_page=has_next_page, end_cursor=str(start + 25))
    return SimpleNamespace(albums=SimpleNamespace(edges=edges, page_info=page_info))


def _discography(provider: DeezerProvider, total: int) -> Mock:
    """Let the GraphQL client serve a discography of the given size, by cursor."""

    async def _get_artist(albums_after: str = "0", **_kwargs: Any) -> SimpleNamespace:
        return _page(int(albums_after), total)

    gql = provider.gql_client = Mock(
        get_artist=AsyncMock(side_effect=_get_artist),
        check_audiobook_ids=AsyncMock(return_value=set()),
    )
    return gql


async def test_get_artist_albums_stops_paging_at_limit(
    provider: DeezerProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A large discography stops paging once the album limit is reached."""
    monkeypatch.setattr(media, "parse_album", lambda _provider, node: node.id)
    gql = _discography(provider, 1000)
    get_artist_albums_page = cast("Any", DeezerMediaManager.get_artist_albums_page).__wrapped__

    albums, next_page = await get_artist_albums_page(DeezerMediaManager(provider), "123", None)

    assert albums == [str(idx) for idx in range(100)]
    assert next_page == "100"
    assert gql.get_artist.await_args_list == [
        call(artist_id="123"),
        call(artist_id="123", albums_after="25"),
        call(artist_id="123", albums_after="50"),
        call(artist_id="123", albums_after="75"),
    ]


async def test_a_next_page_continues_at_its_cursor(
    provider: DeezerProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A next page starts after the cursor it is asked for and ends with the discography."""
    monkeypatch.setattr(media, "parse_album", lambda _provider, node: node.id)
    gql = _discography(provider, 150)
    get_artist_albums_page = cast("Any", DeezerMediaManager.get_artist_albums_page).__wrapped__

    albums, next_page = await get_artist_albums_page(DeezerMediaManager(provider), "123", "100")

    assert albums == [str(idx) for idx in range(100, 150)]
    assert next_page is None
    assert gql.get_artist.await_args_list == [
        call(artist_id="123", albums_after="100"),
        call(artist_id="123", albums_after="125"),
    ]
    gql.check_audiobook_ids.assert_awaited_once_with([str(idx) for idx in range(100, 150)])
