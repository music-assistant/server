"""Tests for linking an album its own sources can not play to the same album elsewhere."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import pytest
from music_assistant_models.enums import EventType, MediaType, ProviderFeature
from music_assistant_models.media_items import Album, ItemMapping, ProviderMapping, UniqueList

from music_assistant.constants import DB_TABLE_ALBUMS
from music_assistant.controllers.music.controller import MusicController
from music_assistant.controllers.music.media.albums import AlbumsController
from music_assistant.mass import MusicAssistant

IHEART = "iheartradio--abc"
SPOTIFY = "spotify--def"
OWN_SPOTIFY = "spotify--vwx"
QOBUZ = "qobuz--ghi"
TIDAL = "tidal--stu"
FILES = "filesystem_local--jkl"


def _provider(
    instance_id: str, streaming: bool = True, features: frozenset[ProviderFeature] | None = None
) -> SimpleNamespace:
    """Return a loaded music source."""
    return SimpleNamespace(
        instance_id=instance_id,
        domain=instance_id.split("--", maxsplit=1)[0],
        name=instance_id,
        available=True,
        is_streaming_provider=streaming,
        supported_features=features if features is not None else {ProviderFeature.SEARCH},
        supported_media_types={MediaType.ALBUM, MediaType.TRACK},
    )


PROVIDERS = [
    _provider(IHEART),
    _provider(FILES, streaming=False),
    _provider(TIDAL, features=frozenset()),
    _provider(SPOTIFY),
    _provider(OWN_SPOTIFY),
    _provider(QOBUZ),
]


def _mapping(instance_id: str, item_id: str, available: bool = True) -> ProviderMapping:
    """Return a mapping of an item on the given provider instance."""
    return ProviderMapping(
        item_id=item_id,
        provider_domain=instance_id.split("--", maxsplit=1)[0],
        provider_instance=instance_id,
        available=available,
    )


def _album(instance_id: str = IHEART, item_id: str = "al1") -> Album:
    """Return the album as the given service lists it."""
    return Album(
        item_id=item_id,
        provider=instance_id,
        name="Kind of Blue",
        artists=UniqueList(
            [
                ItemMapping(
                    item_id="ar1",
                    provider=instance_id,
                    name="Miles Davis",
                    media_type=MediaType.ARTIST,
                )
            ]
        ),
        provider_mappings={_mapping(instance_id, item_id)},
    )


@pytest.fixture(autouse=True)
def _memory_cache(music_mass: MusicAssistant) -> Iterator[None]:
    """Keep what is cached in memory, for the length of a test."""
    store: dict[str, Any] = {}

    async def _set(key: str, data: Any, **_kwargs: Any) -> None:
        store[key] = data

    with (
        patch.object(
            music_mass.cache, "get", AsyncMock(side_effect=lambda key, **_kwargs: store.get(key))
        ),
        patch.object(music_mass.cache, "set", AsyncMock(side_effect=_set)),
    ):
        yield


@contextmanager
def _album_matches(
    matches: dict[str, Any], providers: list[SimpleNamespace] = PROVIDERS
) -> Iterator[AsyncMock]:
    """
    Serve the given music sources, each matching the album as given.

    :param matches: The album id each provider instance matches, or the error its search raises.
    :param providers: The loaded music sources.
    """

    async def _match(
        _album: Album, provider: SimpleNamespace, *_args: Any
    ) -> list[ProviderMapping]:
        found = matches.get(provider.instance_id)
        if isinstance(found, Exception):
            raise found
        return [_mapping(provider.instance_id, found)] if found else []

    match = AsyncMock(side_effect=_match)
    with (
        patch.object(
            MusicController, "providers", new_callable=PropertyMock, return_value=providers
        ),
        patch.object(AlbumsController, "_match_provider", match),
    ):
        yield match


def _searched(match: AsyncMock) -> list[str]:
    """Return the provider instances the album was searched on, in turn."""
    return [call.args[1].instance_id for call in match.await_args_list]


async def test_the_copy_found_goes_on_a_row_outside_the_library(
    music_mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first other service with the album links it; the row is not in the library."""
    signal_event = Mock()
    monkeypatch.setattr(music_mass, "signal_event", signal_event)
    albums = music_mass.music.albums
    with _album_matches({QOBUZ: "q-al"}) as match:
        assert await albums.link_playable_copy(_album(), None, [])

    assert _searched(match) == [SPOTIFY, QOBUZ]
    row = await albums.get_library_item_by_prov_id("al1", IHEART)
    assert row is not None
    assert {(m.provider_instance, m.item_id) for m in row.provider_mappings} == {
        (IHEART, "al1"),
        (QOBUZ, "q-al"),
    }
    assert await albums.library_items() == []
    assert not [
        call for call in signal_event.call_args_list if call.args[0] == EventType.MEDIA_ITEM_ADDED
    ]


async def test_only_the_users_allowed_services_are_searched_their_own_first(
    music_mass: MusicAssistant,
) -> None:
    """One account per service, the album's own service, local and unsearchable ones never."""
    with _album_matches({}) as match:
        assert not await music_mass.music.albums.link_playable_copy(
            _album(), [IHEART, FILES, TIDAL, SPOTIFY, OWN_SPOTIFY], [OWN_SPOTIFY]
        )

    assert _searched(match) == [OWN_SPOTIFY]


async def test_a_service_without_the_album_is_not_searched_again(
    music_mass: MusicAssistant,
) -> None:
    """A miss is remembered per service, so playing the album again asks no service."""
    albums = music_mass.music.albums
    with _album_matches({}) as match:
        assert not await albums.link_playable_copy(_album(), None, [])
        assert not await albums.link_playable_copy(_album(), None, [])

    assert _searched(match) == [SPOTIFY, QOBUZ]
    assert await albums.get_library_item_by_prov_id("al1", IHEART) is None


async def test_a_service_that_fails_is_skipped_and_asked_again_next_time(
    music_mass: MusicAssistant,
) -> None:
    """A failed search is not remembered as a miss; the next service is tried."""
    albums = music_mass.music.albums
    with _album_matches({SPOTIFY: TimeoutError()}) as match:
        assert not await albums.link_playable_copy(_album(), None, [])
        assert not await albums.link_playable_copy(_album(), None, [])

    assert _searched(match) == [SPOTIFY, QOBUZ, SPOTIFY]


async def test_a_library_album_gets_the_copy_on_its_own_row(
    music_mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A library album is not given a second row; clients learn it became playable."""
    albums = music_mass.music.albums
    library_album = await albums.add_item_to_library(_album())
    signal_event = Mock()
    monkeypatch.setattr(music_mass, "signal_event", signal_event)
    with _album_matches({SPOTIFY: "s-al"}):
        assert await albums.link_playable_copy(library_album, None, [])

    assert await music_mass.music.database.get_count(DB_TABLE_ALBUMS) == 1
    row = await albums.get_library_item(library_album.item_id)
    assert (SPOTIFY, "s-al") in {(m.provider_instance, m.item_id) for m in row.provider_mappings}
    assert [
        call.args[1]
        for call in signal_event.call_args_list
        if call.args[0] == EventType.MEDIA_ITEM_UPDATED
    ] == [library_album.uri]


async def test_a_copy_another_library_album_holds_is_not_linked(
    music_mass: MusicAssistant,
) -> None:
    """The two albums are not merged; the service counts as not having a copy."""
    albums = music_mass.music.albums
    other = _album(SPOTIFY, "s-al")
    other.name = "Kind of Blue (Legacy Edition)"
    await albums.add_item_to_library(other)
    with _album_matches({SPOTIFY: "s-al"}, [_provider(SPOTIFY)]) as match:
        assert not await albums.link_playable_copy(_album(), None, [])
        assert not await albums.link_playable_copy(_album(), None, [])

    assert match.await_count == 1
    row = await albums.get_library_item_by_prov_id("al1", IHEART)
    assert row is not None
    assert {m.provider_instance for m in row.provider_mappings} == {IHEART}


async def test_a_copy_the_library_album_already_holds_counts_as_linked(
    music_mass: MusicAssistant,
) -> None:
    """An album the library already has from the matched service plays from that copy."""
    albums = music_mass.music.albums
    await albums.add_item_to_library(_album(SPOTIFY, "s-al"))
    with _album_matches({SPOTIFY: "s-al"}, [_provider(SPOTIFY)]) as match:
        assert await albums.link_playable_copy(_album(), None, [])

    assert match.await_count == 1
    assert await music_mass.music.database.get_count(DB_TABLE_ALBUMS) == 1
    row = await albums.get_library_item_by_prov_id("al1", IHEART)
    assert row is not None
    assert {m.provider_instance for m in row.provider_mappings} == {IHEART, SPOTIFY}


async def test_an_album_without_artists_is_not_searched_for(music_mass: MusicAssistant) -> None:
    """Without an artist the album can not be matched."""
    album = _album()
    album.artists.clear()
    with _album_matches({QOBUZ: "q-al"}) as match:
        assert not await music_mass.music.albums.link_playable_copy(album, None, [])

    match.assert_not_awaited()
