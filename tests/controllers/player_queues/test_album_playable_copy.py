"""Tests for playing an album its own service can not play from another streaming service."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import pytest
from music_assistant_models.enums import ExternalID, MediaType, ProviderFeature
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.helpers import get_global_cache_value, set_global_cache_values
from music_assistant_models.media_items import (
    Album,
    Artist,
    ItemMapping,
    ProviderMapping,
    Track,
    UniqueList,
)

from music_assistant.controllers.music.controller import MusicController
from music_assistant.controllers.music.media.album_tracks import album_listing
from music_assistant.controllers.music.media.albums import AlbumsController
from music_assistant.controllers.player_queues.media_resolver import MediaResolver, ResolvedItem
from music_assistant.controllers.streams.constants import (
    CONF_ALBUM_SOURCE_ORDER,
    CONF_STREAM_SOURCE_MODE,
    CONF_UPGRADE_BELOW_QUALITY,
)
from music_assistant.controllers.streams.stream_sources import StreamSourceMode, UpgradeQuality
from music_assistant.helpers.provider_access import PlaybackSources
from music_assistant.mass import MusicAssistant

IHEART = "iheartradio--abc"
SPOTIFY = "spotify--def"


def _mapping(instance_id: str, item_id: str, available: bool = True) -> ProviderMapping:
    """Return a mapping of an item on the given provider instance."""
    return ProviderMapping(
        item_id=item_id,
        provider_domain=instance_id.split("--", maxsplit=1)[0],
        provider_instance=instance_id,
        available=available,
    )


def _album(available: bool = True) -> Album:
    """Return the album as iHeartRadio lists it, given as playable or not."""
    return Album(
        item_id="al1",
        provider=IHEART,
        name="Kind of Blue",
        artists=UniqueList(
            [
                ItemMapping(
                    item_id="ar1", provider=IHEART, name="Miles Davis", media_type=MediaType.ARTIST
                )
            ]
        ),
        provider_mappings={_mapping(IHEART, "al1", available)},
    )


def _listing(instance_id: str, prefix: str, available: bool) -> list[Track]:
    """Return the album's two tracks as the given service lists them."""
    tracks = []
    for position in (1, 2):
        track = Track(
            item_id=f"{prefix}{position}",
            provider=instance_id,
            name=f"Song {position}",
            external_ids={(ExternalID.ISRC, f"USSM1590000{position}")},
            provider_mappings={_mapping(instance_id, f"{prefix}{position}", available)},
        )
        track.disc_number, track.track_number = 1, position
        tracks.append(track)
    return tracks


@pytest.fixture(name="resolver")
async def resolver_fixture(music_mass: MusicAssistant) -> AsyncGenerator[MediaResolver]:
    """Return a resolver on a library-only instance, with iHeartRadio and Spotify loaded."""
    previous = get_global_cache_value("available_providers")
    await set_global_cache_values({"available_providers": {IHEART, SPOTIFY}})
    resolver = MediaResolver.__new__(MediaResolver)
    resolver.mass = music_mass
    resolver.queues = SimpleNamespace(domain="player_queues")  # type: ignore[assignment]
    resolver.logger = Mock()
    music_mass.streams = Mock()
    music_mass.streams.get_config_value = Mock(
        side_effect=lambda key, **_kwargs: {
            CONF_ALBUM_SOURCE_ORDER: [],
            CONF_STREAM_SOURCE_MODE: StreamSourceMode.BEST_QUALITY,
            CONF_UPGRADE_BELOW_QUALITY: UpgradeQuality.OFF,
        }[key]
    )
    yield resolver
    await set_global_cache_values({"available_providers": previous})


def _provider(instance_id: str) -> SimpleNamespace:
    """Return a loaded streaming service."""
    return SimpleNamespace(
        instance_id=instance_id,
        domain=instance_id.split("--", maxsplit=1)[0],
        name=instance_id,
        type=None,
        available=True,
        is_streaming_provider=True,
        supported_features={ProviderFeature.SEARCH},
        supported_media_types={MediaType.ALBUM, MediaType.TRACK},
    )


PROVIDERS = {IHEART: _provider(IHEART), SPOTIFY: _provider(SPOTIFY)}


@contextmanager
def _services(
    music_mass: MusicAssistant, iheart_tracks: list[Track], spotify_album: str | None
) -> Iterator[AsyncMock]:
    """
    Serve iHeartRadio and Spotify, each listing the album as given.

    :param music_mass: The instance the services are loaded on.
    :param iheart_tracks: The tracks iHeartRadio lists of the album.
    :param spotify_album: The album id Spotify matches the album to, None for no match.
    """
    listings = {IHEART: iheart_tracks, SPOTIFY: _listing(SPOTIFY, "s", available=True)}

    async def _match(
        _album: Album, provider: SimpleNamespace, *_args: Any
    ) -> list[ProviderMapping]:
        if provider.instance_id == SPOTIFY and spotify_album:
            return [_mapping(SPOTIFY, spotify_album)]
        return []

    match = AsyncMock(side_effect=_match)
    store: dict[str, Any] = {}

    async def _cache_set(key: str, data: Any, **_kwargs: Any) -> None:
        store[key] = data

    with (
        patch.object(
            MusicController,
            "providers",
            new_callable=PropertyMock,
            return_value=list(PROVIDERS.values()),
        ),
        patch.object(
            music_mass,
            "get_provider",
            side_effect=lambda instance_id, **_kwargs: PROVIDERS.get(instance_id),
        ),
        patch.object(
            music_mass.cache, "get", AsyncMock(side_effect=lambda key, **_kwargs: store.get(key))
        ),
        patch.object(music_mass.cache, "set", AsyncMock(side_effect=_cache_set)),
        patch.object(
            AlbumsController,
            "_cached_provider_album",
            AsyncMock(
                side_effect=lambda _item_id, instance_id, *_args, **_kwargs: listings[instance_id]
            ),
        ),
        patch.object(
            AlbumsController,
            "_get_provider_album_tracks",
            AsyncMock(side_effect=lambda _item_id, instance_id: listings[instance_id]),
        ),
        patch.object(AlbumsController, "_match_provider", match),
        patch(
            f"{MediaResolver.__module__}.playback_sources_for",
            return_value=PlaybackSources(None, []),
        ),
    ):
        yield match


def _pins(resolved: list[ResolvedItem]) -> list[tuple[str | None, str | None]]:
    """Return the (provider instance, item id) each resolved item is pinned to."""
    return [
        (item.origin.provider_instance, item.origin.item_id) if item.origin else (None, None)
        for item in resolved
    ]


@pytest.mark.parametrize(
    ("album", "iheart_tracks"),
    [
        pytest.param(_album(), _listing(IHEART, "t", available=False), id="tracks unplayable"),
        pytest.param(_album(available=False), [], id="album unplayable"),
    ],
)
async def test_an_unplayable_album_plays_from_the_service_that_has_it(
    resolver: MediaResolver, album: Album, iheart_tracks: list[Track]
) -> None:
    """The copy is linked on a row outside the library; playing it again searches nothing."""
    music = resolver.mass.music
    with _services(resolver.mass, iheart_tracks, "s-al") as match:
        resolved = await resolver._resolve_media_items(album, start_item="t2")
        replayed = await resolver._resolve_media_items(album)

    assert _pins(resolved) == [(SPOTIFY, "s1"), (SPOTIFY, "s2")]
    assert {item.origin.container for item in resolved if item.origin} == {
        ItemMapping.from_item(album)
    }
    assert _pins(replayed) == _pins(resolved)
    assert match.await_count == 1
    row = await music.albums.get_library_item_by_prov_id("al1", IHEART)
    assert row is not None
    assert {(m.provider_instance, m.item_id) for m in row.provider_mappings} == {
        (IHEART, "al1"),
        (SPOTIFY, "s-al"),
    }
    assert await music.albums.library_items() == []


async def test_an_album_no_other_service_has_still_has_nothing_to_play(
    resolver: MediaResolver,
) -> None:
    """The miss is remembered, so playing the album again asks no service."""
    with _services(resolver.mass, _listing(IHEART, "t", available=False), None) as match:
        assert await resolver._resolve_media_items(_album()) == []
        assert await resolver._resolve_media_items(_album()) == []

    assert match.await_count == 1
    assert await resolver.mass.music.albums.get_library_item_by_prov_id("al1", IHEART) is None


async def test_open_linked_copy_lists_and_queues_only_its_own_tracks(
    resolver: MediaResolver,
) -> None:
    """Opening a linked album by URI keeps its own track ids, disc order and starting item."""
    albums = resolver.mass.music.albums
    album = _album()
    next(iter(album.provider_mappings)).in_library = True
    album.provider_mappings.add(_mapping(SPOTIFY, "other"))
    tracks = _listing(IHEART, "t", available=True)
    tracks[0].disc_number = 2
    tracks[0].favorite = True
    with (
        _services(resolver.mass, tracks, "other"),
        patch.object(albums, "get_visible_library_item_by_prov_id", AsyncMock(return_value=album)),
        patch.object(albums, "get_library_album_tracks", AsyncMock(return_value=tracks[:1])),
    ):
        album.provider = "library"
        album.item_id = "12"
        opened = await albums.get("al1", IHEART, allow_update_metadata=False, recursive=False)
        assert opened.provider == IHEART
        assert [track.item_id for track in await albums.tracks("al1", IHEART)] == ["t2", "t1"]
        assert await albums.tracks("al1", IHEART, in_library_only=True) == tracks[:1]
        assert await albums.tracks("al1", IHEART, favorite=True) == tracks[:1]
        resolved = await resolver._resolve_media_items(opened)
        assert _pins(resolved) == [(IHEART, "t2"), (IHEART, "t1")]
        assert all(entry.strict_album_source for entry in resolved)
        assert _pins(await resolver._resolve_media_items(opened, start_item="t1")) == [
            (IHEART, "t1")
        ]
        with (
            patch(
                f"{MediaResolver.__module__}.playback_sources_for",
                return_value=PlaybackSources([SPOTIFY], []),
            ),
            pytest.raises(MediaNotFoundError),
        ):
            await resolver._resolve_media_items(opened)
        next(iter(tracks[0].provider_mappings)).available = False
        with pytest.raises(MediaNotFoundError):
            await resolver._resolve_media_items(opened)
        tracks.clear()
        with pytest.raises(MediaNotFoundError):
            await resolver._resolve_media_items(opened)


@pytest.mark.parametrize(("length", "expected"), [(2, SPOTIFY), (1, IHEART)])
async def test_album_preference_requires_a_complete_listing(
    resolver: MediaResolver, length: int, expected: str
) -> None:
    """Try sources in saved order, skipping stale accounts and listings missing a track."""
    tracks = _listing(IHEART, "i", available=True)
    other = _listing(SPOTIFY, "s", available=True)[:length]
    listing = album_listing([], [(IHEART, tracks), (SPOTIFY, other)])
    values = {
        CONF_ALBUM_SOURCE_ORDER: ["gone", SPOTIFY, IHEART],
        CONF_STREAM_SOURCE_MODE: StreamSourceMode.BEST_QUALITY,
        CONF_UPGRADE_BELOW_QUALITY: UpgradeQuality.OFF,
    }
    with (
        _services(resolver.mass, tracks, "other"),
        patch.object(
            resolver.mass.streams, "get_config_value", side_effect=lambda key, **_kw: values[key]
        ),
    ):
        source, served = await resolver._album_source(listing, listing.tracks, None, None)
        assert source == expected
        assert len(served) == 2
        values[CONF_STREAM_SOURCE_MODE] = StreamSourceMode.BEST_QUALITY_PER_TRACK
        source, _ = await resolver._album_source(listing, listing.tracks, None, None)
        assert source is None


async def test_saved_album_version_uri_round_trips_through_the_library(
    resolver: MediaResolver,
) -> None:
    """An album card from the database reaches the queue on the selected account."""
    music = resolver.mass.music
    album = _album()
    artist = Artist(
        item_id="ar1",
        provider=IHEART,
        name="Miles Davis",
        provider_mappings={_mapping(IHEART, "ar1")},
    )
    album.artists = UniqueList([await music.artists.add_item_to_library(artist)])
    next(iter(album.provider_mappings)).in_library = True
    album.provider_mappings.add(_mapping(SPOTIFY, "sp-al"))
    row = await music.albums.add_item_to_library(album)
    with (
        _services(resolver.mass, _listing(IHEART, "i", available=True), "sp-al"),
        patch.object(music, "get_unique_providers", return_value=[]),
    ):
        cards = await music.albums.versions(row.item_id, "library")
        assert {card.provider for card in cards} == {IHEART, SPOTIFY}
        card = next(card for card in cards if card.provider == SPOTIFY)
        assert card.uri
        opened = await music.get_item_by_uri(card.uri)
        assert isinstance(opened, Album)
        assert opened.uri == card.uri
        resolved = await resolver._resolve_media_items(opened)
        assert _pins(resolved) == [(SPOTIFY, "s1"), (SPOTIFY, "s2")]
        assert (await music.albums.get(row.item_id, "library")).provider == "library"
