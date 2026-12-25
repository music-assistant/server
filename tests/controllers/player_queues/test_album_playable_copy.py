"""Tests for playing an album its own service can not play from another streaming service."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import pytest
from music_assistant_models.enums import ExternalID, MediaType, ProviderFeature
from music_assistant_models.helpers import get_global_cache_value, set_global_cache_values
from music_assistant_models.media_items import (
    Album,
    ItemMapping,
    ProviderMapping,
    Track,
    UniqueList,
)

from music_assistant.controllers.music.controller import MusicController
from music_assistant.controllers.music.media.albums import AlbumsController
from music_assistant.controllers.player_queues.media_resolver import MediaResolver, ResolvedItem
from music_assistant.controllers.streams.constants import (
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
            AsyncMock(side_effect=lambda _item_id, instance_id, *_args: listings[instance_id]),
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
