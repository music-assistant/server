"""Tests that a forced artist refresh follows its own link to another MusicBrainz artist."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from music_assistant_models.enums import ExternalID
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.helpers import set_global_cache_values
from music_assistant_models.media_items import Artist, ProviderMapping

from music_assistant.controllers.metadata.enrichment import MetadataEnrichmentMixin
from music_assistant.controllers.streams.audio_analysis import AudioAnalysisController
from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.musicbrainz.models import (
    MusicBrainzArtist,
    MusicBrainzRelation,
    MusicBrainzUrl,
)
from music_assistant.providers.musicbrainz.provider import IdentifiedArtist

TIDAL = "tidal--test"
YTMUSIC = "ytmusic--test"
SPOTIFY = "spotify--test"
FS = "filesystem_local--test"
# MusicBrainz linked the Tidal artist of Georgia Satellites to Faces (support issue #7254)
FACES_MBID = "8c7a8406-f15a-408d-b0f6-23be813bdddc"
FACES_DISCOGS = "40425"
GEORGIA_SATELLITES_MBID = "8444928a-9292-4b69-ac50-3e9b44cfa8de"
GEORGIA_SATELLITES_DISCOGS = "254467"
FACES_SPOTIFY_ID = "3v4feUQnU3VEUqFrjmtekL"
TIDAL_URL = "https://tidal.com/artist/15125"


def _mapping(instance_id: str, item_id: str, in_library: bool = False) -> ProviderMapping:
    """Return a provider mapping of the artist on the given provider instance."""
    return ProviderMapping(
        item_id=item_id,
        provider_domain=instance_id.split("--", maxsplit=1)[0],
        provider_instance=instance_id,
        in_library=in_library,
    )


OWN_TIDAL = _mapping(TIDAL, "15125", in_library=True)
OWN_YTMUSIC = _mapping(YTMUSIC, "UCFtQ_ao2P8LoMcvJLX2qf3Q", in_library=True)
FACES_SPOTIFY = _mapping(SPOTIFY, FACES_SPOTIFY_ID)


def _mb_artist(mbid: str, *urls: str) -> MusicBrainzArtist:
    """Return a MusicBrainz artist with the given URL relations."""
    return MusicBrainzArtist(
        id=mbid,
        name="Georgia Satellites",
        sort_name="Georgia Satellites",
        relations=[
            MusicBrainzRelation(type="streaming", url=MusicBrainzUrl(resource=url)) for url in urls
        ],
    )


FACES = _mb_artist(
    FACES_MBID,
    f"https://open.spotify.com/artist/{FACES_SPOTIFY_ID}",
    f"https://www.discogs.com/artist/{FACES_DISCOGS}",
)
GEORGIA_SATELLITES = _mb_artist(
    GEORGIA_SATELLITES_MBID,
    TIDAL_URL,
    f"https://www.discogs.com/artist/{GEORGIA_SATELLITES_DISCOGS}",
)


def _provider(instance_id: str, is_streaming: bool) -> MagicMock:
    """Return a music provider of the given kind."""
    provider = MagicMock(spec=MusicProvider)
    provider.instance_id = instance_id
    provider.domain = instance_id.split("--", maxsplit=1)[0]
    provider.available = True
    type(provider).is_streaming_provider = PropertyMock(return_value=is_streaming)
    return provider


PROVIDERS = {
    instance_id: _provider(instance_id, is_streaming=instance_id != FS)
    for instance_id in (TIDAL, YTMUSIC, SPOTIFY, FS)
}


@pytest.fixture
async def library(music_mass: MusicAssistant) -> AsyncIterator[MusicAssistant]:
    """Return a library-only instance whose mapping removals reach a real analysis database."""
    music_mass.streams = MagicMock()
    music_mass.streams.mass = music_mass
    music_mass.streams.audio_analysis = AudioAnalysisController(music_mass.streams)
    await music_mass.streams.audio_analysis.setup_database()
    await music_mass.cache._setup_database()
    await set_global_cache_values({"non_streaming_providers": {FS}})
    try:
        yield music_mass
    finally:
        await set_global_cache_values({"non_streaming_providers": set()})
        await music_mass.streams.audio_analysis.close()


@contextmanager
def _musicbrainz(identified: MusicBrainzArtist | None) -> Iterator[MagicMock]:
    """Serve the test providers and a MusicBrainz storing Faces as the artist's MusicBrainz id."""
    musicbrainz = MagicMock()
    musicbrainz.get_artist_details = AsyncMock(return_value=FACES)
    musicbrainz.identify_artist = AsyncMock(
        return_value=IdentifiedArtist(identified, False) if identified else None
    )
    providers: dict[str, Any] = {**PROVIDERS, "musicbrainz": musicbrainz}
    with (
        patch.object(
            MusicAssistant,
            "get_provider_instances",
            side_effect=lambda domain, *_args, **_kwargs: [
                provider for provider in PROVIDERS.values() if provider.domain == domain
            ],
        ),
        patch.object(
            MusicAssistant,
            "get_provider",
            side_effect=lambda instance_id, *_args, **_kwargs: providers.get(instance_id),
        ),
    ):
        yield musicbrainz


async def _refresh(mass: MusicAssistant, *mappings: ProviderMapping) -> tuple[Artist, Artist]:
    """Store the artist with the ids of Faces, force a metadata refresh and return it before and after."""
    looked_up = {(ExternalID.MB_ARTIST, FACES_MBID), (ExternalID.DISCOGS, FACES_DISCOGS)}
    artist = await mass.music.artists.add_item_to_library(
        Artist(
            item_id="0",
            provider="library",
            name="Georgia Satellites",
            provider_mappings=set(mappings),
            external_ids=looked_up,
        )
    )
    enrichment = MetadataEnrichmentMixin()
    enrichment.mass = mass
    enrichment.logger = MagicMock()
    enrichment.config = MagicMock()
    enrichment.config.get_value = MagicMock(return_value=False)
    enrichment.preferred_language = "en"  # type: ignore[misc]
    enrichment.language_changed = 0  # type: ignore[misc]
    enrichment.providers = []  # type: ignore[misc]
    enrichment.link_providers_via_musicbrainz = True  # type: ignore[misc]
    with patch.object(
        mass.music.artists, "get_provider_item", AsyncMock(side_effect=MediaNotFoundError)
    ):
        await enrichment._update_artist_metadata(artist, force_refresh=True)
    return artist, await mass.music.artists.get_library_item(artist.item_id)


async def test_artist_moves_to_the_artist_its_own_link_leads_to(library: MusicAssistant) -> None:
    """The new id and its Discogs id come in; the old artist's id, Discogs id and link go."""
    with _musicbrainz(GEORGIA_SATELLITES) as musicbrainz:
        artist, stored = await _refresh(library, OWN_TIDAL, OWN_YTMUSIC, FACES_SPOTIFY)

    lookup = musicbrainz.identify_artist.await_args.args[0]
    assert lookup.mbid is None
    assert lookup.provider_mappings == {OWN_TIDAL, OWN_YTMUSIC}
    expected_ids = {
        (ExternalID.MB_ARTIST, GEORGIA_SATELLITES_MBID),
        (ExternalID.DISCOGS, GEORGIA_SATELLITES_DISCOGS),
    }
    assert stored.external_ids == expected_ids
    assert artist.external_ids == expected_ids
    assert {x.provider_instance for x in stored.provider_mappings} == {TIDAL, YTMUSIC}


async def test_artist_musicbrainz_still_answers_for_keeps_its_ids(
    library: MusicAssistant,
) -> None:
    """While the artist's own links still lead to the stored artist, nothing changes."""
    with _musicbrainz(FACES):
        _artist, stored = await _refresh(library, OWN_TIDAL, FACES_SPOTIFY)

    assert stored.external_ids == {
        (ExternalID.MB_ARTIST, FACES_MBID),
        (ExternalID.DISCOGS, FACES_DISCOGS),
    }
    assert {x.provider_instance for x in stored.provider_mappings} == {TIDAL, SPOTIFY}


async def test_artist_of_a_local_source_keeps_its_ids(library: MusicAssistant) -> None:
    """An artist a local source provides may have its ids from tags, so they are kept."""
    with _musicbrainz(GEORGIA_SATELLITES) as musicbrainz:
        _artist, stored = await _refresh(library, OWN_TIDAL, _mapping(FS, "georgia"))

    musicbrainz.identify_artist.assert_not_called()
    assert stored.mbid == FACES_MBID
    assert stored.get_external_id(ExternalID.DISCOGS) == FACES_DISCOGS
