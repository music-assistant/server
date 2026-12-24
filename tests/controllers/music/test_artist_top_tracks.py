"""Tests for which providers rank the top tracks of a library artist."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

from music_assistant_models.enums import ExternalID, ProviderFeature, ProviderType
from music_assistant_models.media_items import Artist, ProviderMapping, Track

from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

LASTFM = "lastfm_recommendations"
RADIOHEAD_MBID = "a74b1b7f-71a5-4011-9441-d0b5e4122711"


def _load_providers(
    mass: MusicAssistant, instance_id: str, features: set[ProviderFeature]
) -> MagicMock:
    """Load a music source with the given features and a Last.fm, which is returned."""
    source = MagicMock(spec=MusicProvider)
    source.instance_id = instance_id
    source.domain = instance_id.split("--", maxsplit=1)[0]
    source.type = ProviderType.MUSIC
    source.available = True
    source.is_streaming_provider = False
    source.supported_features = features
    lastfm = MagicMock()
    lastfm.instance_id = lastfm.domain = LASTFM
    lastfm.type = ProviderType.METADATA
    lastfm.available = True
    lastfm.supported_features = {ProviderFeature.ARTIST_TOPTRACKS}
    lastfm.get_artist_toptracks = AsyncMock(return_value=[_track("library", "Last.fm pick")])
    mass._providers = {instance_id: source, LASTFM: lastfm}
    return lastfm


def _track(provider: str, name: str) -> Track:
    return Track(item_id=name, provider=provider, name=name, provider_mappings=set())


async def _add_artist(mass: MusicAssistant, instance_id: str) -> Artist:
    """Add an artist with a MusicBrainz id from the given source to the library."""
    return await mass.music.artists.add_item_to_library(
        Artist(
            item_id="radiohead",
            provider=instance_id,
            name="Radiohead",
            external_ids={(ExternalID.MB_ARTIST, RADIOHEAD_MBID)},
            provider_mappings={
                ProviderMapping(
                    item_id="radiohead",
                    provider_domain=instance_id.split("--", maxsplit=1)[0],
                    provider_instance=instance_id,
                    in_library=True,
                )
            },
        )
    )


async def test_music_providers_that_rank_the_artist_come_first(
    music_mass_with_cache: MusicAssistant,
) -> None:
    """The metadata providers are not asked for an artist a music provider ranks the tracks of."""
    mass = music_mass_with_cache
    artist = await _add_artist(mass, "spotify--1")
    lastfm = _load_providers(mass, "spotify--1", {ProviderFeature.ARTIST_TOPTRACKS})

    with patch.object(
        mass.music.artists,
        "get_provider_artist_toptracks",
        AsyncMock(return_value=[_track("spotify--1", "Ranked")]),
    ):
        listing = await mass.music.artists.get_library_artist_toptracks(artist.item_id)

    assert [track.name for track in listing.items] == ["Ranked"]
    assert listing.complete
    lastfm.get_artist_toptracks.assert_not_awaited()


async def test_metadata_providers_rank_the_tracks_when_no_music_provider_does(
    music_mass_with_cache: MusicAssistant,
) -> None:
    """The ranking of an artist from local files comes from the metadata providers alone."""
    mass = music_mass_with_cache
    artist = await _add_artist(mass, "filesystem_local--files")
    lastfm = _load_providers(mass, "filesystem_local--files", set())
    mass._http_session = http_session = MagicMock()

    listing = await mass.music.artists.get_library_artist_toptracks(artist.item_id)

    assert [track.name for track in listing.items] == ["Last.fm pick"]
    assert listing.complete
    lastfm.get_artist_toptracks.assert_awaited_once()
    http_session.get.assert_not_called()
