"""Tests for which providers rank the top tracks of a library artist."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from aiohttp import ContentTypeError
from music_assistant_models.enums import ExternalID, ProviderFeature, ProviderType
from music_assistant_models.media_items import Artist, ProviderMapping, Track

from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

LASTFM = "lastfm_recommendations"
LISTENBRAINZ = "listenbrainz"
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
    mass._providers = {instance_id: source}
    return _load_metadata_provider(mass, LASTFM, "Last.fm pick")


def _load_metadata_provider(mass: MusicAssistant, domain: str, *names: str) -> MagicMock:
    """Load a metadata provider that ranks library tracks with the given names."""
    provider = MagicMock()
    provider.instance_id = provider.domain = domain
    provider.type = ProviderType.METADATA
    provider.priority = 50
    provider.available = True
    provider.supported_features = {ProviderFeature.ARTIST_TOPTRACKS}
    provider.get_artist_toptracks = AsyncMock(
        return_value=[_track("library", name) for name in names]
    )
    mass._providers[domain] = provider
    return provider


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

    listing = await mass.music.artists.get_library_artist_toptracks(artist.item_id)

    assert [track.name for track in listing.items] == ["Last.fm pick"]
    assert listing.complete
    lastfm.get_artist_toptracks.assert_awaited_once()


@pytest.mark.parametrize(
    ("lastfm_names", "listenbrainz_names"),
    [
        (["Creep"], ["Karma Police", "Creep", "No Surprises"]),
        (["Karma Police", "Creep", "No Surprises"], ["Creep"]),
        (["Karma Police", "Creep", "No Surprises"], []),
    ],
    ids=["second is longer", "first is longer", "second has none"],
)
async def test_longest_ranking_of_the_metadata_providers_is_listed(
    music_mass_with_cache: MusicAssistant,
    lastfm_names: list[str],
    listenbrainz_names: list[str],
) -> None:
    """The tracks are in the order of one ranking, a shorter one moves none of them up."""
    mass = music_mass_with_cache
    artist = await _add_artist(mass, "filesystem_local--files")
    _load_providers(mass, "filesystem_local--files", set())
    _load_metadata_provider(mass, LASTFM, *lastfm_names)
    _load_metadata_provider(mass, LISTENBRAINZ, *listenbrainz_names)

    listing = await mass.music.artists.get_library_artist_toptracks(artist.item_id)

    assert [track.name for track in listing.items] == ["Karma Police", "Creep", "No Surprises"]
    assert listing.complete


async def test_provider_filter_leaves_the_other_metadata_providers_out(
    music_mass_with_cache: MusicAssistant,
) -> None:
    """A listing limited to a provider is that provider's, also when another ranks more tracks."""
    mass = music_mass_with_cache
    artist = await _add_artist(mass, "filesystem_local--files")
    _load_providers(mass, "filesystem_local--files", set())
    listenbrainz = _load_metadata_provider(mass, LISTENBRAINZ, "Karma Police", "Creep")

    listing = await mass.music.artists.get_library_artist_toptracks(
        artist.item_id, provider_filter=LASTFM
    )

    assert [track.name for track in listing.items] == ["Last.fm pick"]
    listenbrainz.get_artist_toptracks.assert_not_awaited()


@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG])
async def test_failed_provider_is_logged_in_one_line(
    music_mass_with_cache: MusicAssistant, caplog: pytest.LogCaptureFixture, level: int
) -> None:
    """The warning about a provider that failed says why, the traceback is for debug level."""
    mass = music_mass_with_cache
    artist = await _add_artist(mass, "filesystem_local--files")
    lastfm = _load_providers(mass, "filesystem_local--files", set())
    # what reading an HTML page as JSON raises
    lastfm.get_artist_toptracks.side_effect = ContentTypeError(
        Mock(), (), status=200, message="Attempt to decode JSON with unexpected mimetype: text/html"
    )

    with caplog.at_level(level, logger=mass.music.artists.logger.name):
        listing = await mass.music.artists.get_library_artist_toptracks(artist.item_id)

    assert listing.items == []
    # so it is not kept
    assert not listing.complete
    (warning,) = [record for record in caplog.records if "Error fetching" in record.message]
    assert warning.levelno == logging.WARNING
    assert "ContentTypeError" in warning.message
    assert "unexpected mimetype: text/html" in warning.message
    assert bool(warning.exc_info) is (level == logging.DEBUG)
