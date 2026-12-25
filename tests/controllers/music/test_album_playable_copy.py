"""Tests for linking an album its own sources can not play to the same album elsewhere."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager, nullcontext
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
from music_assistant.providers.musicbrainz.models import (
    MusicBrainzBarcodeRelease,
    MusicBrainzRelation,
    MusicBrainzRelease,
    MusicBrainzReleaseGroup,
    MusicBrainzUrl,
)

IHEART = "iheartradio--abc"
SPOTIFY = "spotify--def"
OWN_SPOTIFY = "spotify--vwx"
QOBUZ = "qobuz--ghi"
TIDAL = "tidal--stu"
FILES = "filesystem_local--jkl"
SPOTIFY_URL = "https://open.spotify.com/album/1weenld61qoidwYuZ1GESA"
QOBUZ_URL = "https://open.qobuz.com/album/0886443927087"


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


# the albums MusicBrainz links the album to, from the provider proxy's aggregate


def _release(*urls: str) -> MusicBrainzRelease:
    """Return a release linked to the given URLs."""
    return MusicBrainzRelease(
        id="11111111-1111-1111-1111-111111111111",
        title="Kind of Blue",
        relations=_relations(urls),
    )


def _relations(urls: Iterable[str]) -> list[MusicBrainzRelation]:
    """Return URL relations to the given URLs."""
    return [MusicBrainzRelation(type="streaming", url=MusicBrainzUrl(resource=url)) for url in urls]


@contextmanager
def _musicbrainz_links(
    music_mass: MusicAssistant,
    release: MusicBrainzRelease | None,
    served: dict[str, Album],
    *,
    proxy_active: bool = True,
) -> Iterator[Mock]:
    """
    Have MusicBrainz link the album as the release does, from the provider proxy's aggregate.

    :param music_mass: The MusicAssistant instance.
    :param release: The release the album resolves to, None for none.
    :param served: The album each provider instance serves, by instance id.
    :param proxy_active: Whether the provider proxy is switched on.
    """
    musicbrainz = Mock()
    musicbrainz.aggregate_answer = Mock(return_value=nullcontext())
    musicbrainz.resolve_release = AsyncMock(return_value=release)
    musicbrainz.digital_edition = AsyncMock(return_value=None)
    by_url = {SPOTIFY_URL: (SPOTIFY, "s-al"), QOBUZ_URL: (QOBUZ, "q-al")}

    async def _mappings_from_urls(
        _mass: Any, urls: Iterable[str], _media_type: MediaType, exclude_domains: set[str]
    ) -> list[ProviderMapping]:
        return [
            _mapping(*by_url[url])
            for url in urls
            if by_url[url][0].split("--", maxsplit=1)[0] not in exclude_domains
        ]

    async def _provider_item(_item_id: str, instance_id: str, **kwargs: Any) -> Album:
        assert kwargs == {"allow_fallback": False, "strict_provider_instance": True}
        return served[instance_id]

    with (
        patch.object(music_mass, "provider_proxy", Mock(active=proxy_active)),
        patch.object(AlbumsController, "_musicbrainz_link_provider", return_value=musicbrainz),
        patch(
            "music_assistant.controllers.music.media.albums.provider_mappings_from_urls",
            AsyncMock(side_effect=_mappings_from_urls),
        ),
        patch.object(AlbumsController, "get_provider_item", AsyncMock(side_effect=_provider_item)),
    ):
        yield musicbrainz


async def test_a_copy_musicbrainz_links_is_linked_without_a_search(
    music_mass: MusicAssistant,
) -> None:
    """The album the release links on another service is linked before any search."""
    albums = music_mass.music.albums
    album = _album()
    with (
        _album_matches({QOBUZ: "q-al"}) as match,
        _musicbrainz_links(
            music_mass, _release(SPOTIFY_URL), {SPOTIFY: _album(SPOTIFY, "s-al")}
        ) as musicbrainz,
    ):
        assert await albums.link_playable_copy(album, None, [])

    match.assert_not_awaited()
    musicbrainz.resolve_release.assert_awaited_once_with(album, explicit=False, aggregate_only=True)
    musicbrainz.aggregate_answer.assert_called_once_with(
        MediaType.ALBUM, musicbrainz.aggregate_evidence.return_value, aggregate_only=True
    )
    row = await albums.get_library_item_by_prov_id("al1", IHEART)
    assert row is not None
    assert (SPOTIFY, "s-al") in {(m.provider_instance, m.item_id) for m in row.provider_mappings}


async def test_an_unavailable_linked_copy_leaves_the_search_to_find_one(
    music_mass: MusicAssistant,
) -> None:
    """A linked album its service does not serve links nothing; the services are searched."""
    unavailable = _album(SPOTIFY, "s-al")
    unavailable.provider_mappings = {_mapping(SPOTIFY, "s-al", available=False)}
    with (
        _album_matches({QOBUZ: "q-al"}) as match,
        _musicbrainz_links(music_mass, _release(SPOTIFY_URL), {SPOTIFY: unavailable}),
    ):
        assert await music_mass.music.albums.link_playable_copy(_album(), None, [])

    assert _searched(match) == [SPOTIFY, QOBUZ]


@pytest.mark.parametrize("explicit", [False, True])
async def test_a_library_album_is_linked_through_its_digital_edition(
    music_mass: MusicAssistant, explicit: bool
) -> None:
    """For a library album, the group's digital edition links what the release does not."""
    albums = music_mass.music.albums
    library_album = await albums.add_item_to_library(_album())
    release = _release()
    with (
        _album_matches({}) as match,
        _musicbrainz_links(music_mass, release, {QOBUZ: _album(QOBUZ, "q-al")}) as musicbrainz,
        patch.object(
            AlbumsController,
            "get_library_album_tracks",
            AsyncMock(return_value=[Mock(metadata=Mock(explicit=explicit))] * 4),
        ),
    ):
        musicbrainz.digital_edition.return_value = MusicBrainzBarcodeRelease(
            id="22222222-2222-2222-2222-222222222222",
            release_group=MusicBrainzReleaseGroup(
                id="33333333-3333-3333-3333-333333333333", title="Kind of Blue"
            ),
            relations=_relations([QOBUZ_URL]),
        )
        assert await albums.link_playable_copy(library_album, None, [])

    match.assert_not_awaited()
    musicbrainz.resolve_release.assert_awaited_once_with(
        library_album, explicit=explicit, aggregate_only=True
    )
    musicbrainz.digital_edition.assert_awaited_once_with(release, 4, explicit=explicit)
    row = await albums.get_library_item(library_album.item_id)
    assert (QOBUZ, "q-al") in {(m.provider_instance, m.item_id) for m in row.provider_mappings}


async def test_with_the_proxy_off_musicbrainz_is_not_consulted(
    music_mass: MusicAssistant,
) -> None:
    """While the provider proxy is switched off, the services are searched as before."""
    with (
        _album_matches({QOBUZ: "q-al"}) as match,
        _musicbrainz_links(
            music_mass,
            _release(SPOTIFY_URL),
            {SPOTIFY: _album(SPOTIFY, "s-al")},
            proxy_active=False,
        ) as musicbrainz,
    ):
        assert await music_mass.music.albums.link_playable_copy(_album(), None, [])

    musicbrainz.resolve_release.assert_not_awaited()
    assert _searched(match) == [SPOTIFY, QOBUZ]
