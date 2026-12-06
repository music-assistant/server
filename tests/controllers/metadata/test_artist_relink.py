"""Tests that refreshing an artist follows its own pages to another MusicBrainz artist."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from music_assistant_models.enums import ExternalID, ImageType, LinkType, MediaType
from music_assistant_models.errors import InvalidDataError, ResourceTemporarilyUnavailable
from music_assistant_models.helpers import set_global_cache_values
from music_assistant_models.media_items import (
    Artist,
    MediaItemImage,
    MediaItemLink,
    MediaItemMetadata,
    ProviderMapping,
)
from music_assistant_models.unique_list import UniqueList

from music_assistant.controllers.metadata.enrichment import MetadataEnrichmentMixin
from music_assistant.controllers.provider_proxy.aggregate import AggregateEvidence
from music_assistant.controllers.streams.audio_analysis import AudioAnalysisController
from music_assistant.mass import MusicAssistant
from music_assistant.models.metadata_provider import MetadataProvider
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
FANARTTV = "fanarttv"
# MusicBrainz linked the Tidal artist of Georgia Satellites to Faces (support issue #7254)
FACES_MBID = "8c7a8406-f15a-408d-b0f6-23be813bdddc"
FACES_DISCOGS = "40425"
GEORGIA_SATELLITES_MBID = "8444928a-9292-4b69-ac50-3e9b44cfa8de"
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


OWN_TIDAL = _mapping(TIDAL, "15125")
OWN_YTMUSIC = _mapping(YTMUSIC, "UCFtQ_ao2P8LoMcvJLX2qf3Q")
FACES_SPOTIFY = _mapping(SPOTIFY, FACES_SPOTIFY_ID)


def _image(provider: str, path: str) -> MediaItemImage:
    """Return an artist image of the given provider."""
    return MediaItemImage(type=ImageType.THUMB, path=path, provider=provider)


def _mb_artist(mbid: str, name: str, *urls: str) -> MusicBrainzArtist:
    """Return a MusicBrainz artist with the given URL relations."""
    return MusicBrainzArtist(
        id=mbid,
        name=name,
        sort_name=name,
        relations=[
            MusicBrainzRelation(type="streaming", url=MusicBrainzUrl(resource=url)) for url in urls
        ],
    )


FACES = _mb_artist(
    FACES_MBID,
    "Faces",
    f"https://open.spotify.com/artist/{FACES_SPOTIFY_ID}",
    f"https://www.discogs.com/artist/{FACES_DISCOGS}",
)
GEORGIA_SATELLITES = _mb_artist(GEORGIA_SATELLITES_MBID, "The Georgia Satellites", TIDAL_URL)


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


def _online_metadata_provider() -> MagicMock:
    """Return an online metadata provider that names its images by domain."""
    provider = MagicMock(spec=MetadataProvider)
    provider.domain = FANARTTV
    provider.instance_id = FANARTTV
    provider.is_local = False
    return provider


@pytest.fixture
async def library(music_mass: MusicAssistant) -> AsyncIterator[MusicAssistant]:
    """Return a library-only instance with a real metadata relink and analysis database."""
    music_mass.streams = MagicMock()
    music_mass.streams.mass = music_mass
    music_mass.streams.audio_analysis = AudioAnalysisController(music_mass.streams)
    await music_mass.streams.audio_analysis.setup_database()
    await music_mass.cache._setup_database()
    await set_global_cache_values({"non_streaming_providers": {FS}})
    enrichment = MetadataEnrichmentMixin()
    enrichment.mass = music_mass
    enrichment.logger = MagicMock()
    enrichment.config = MagicMock()
    enrichment.providers = [_online_metadata_provider()]  # type: ignore[misc]
    enrichment.link_providers_via_musicbrainz = True  # type: ignore[misc]
    metadata = cast("MagicMock", music_mass.metadata)
    metadata.follow_musicbrainz_relink = enrichment.follow_musicbrainz_relink
    metadata.enrichment = enrichment
    try:
        yield music_mass
    finally:
        await set_global_cache_values({"non_streaming_providers": set()})
        await music_mass.streams.audio_analysis.close()


@contextmanager
def _musicbrainz(
    identified: MusicBrainzArtist | None,
    by_name: bool = False,
    error: Exception | None = None,
    stored: MusicBrainzArtist = FACES,
) -> Iterator[MagicMock]:
    """Serve the test providers and a MusicBrainz knowing the artist's stored MusicBrainz id."""
    musicbrainz = MagicMock()
    musicbrainz.get_artist_details = AsyncMock(return_value=stored, side_effect=error)
    musicbrainz.identify_artist = AsyncMock(
        return_value=IdentifiedArtist(identified, by_name) if identified else None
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


async def _broken_artist(mass: MusicAssistant, *mappings: ProviderMapping) -> Artist:
    """Store Georgia Satellites as a lookup left it: with the ids, images and links of Faces."""
    return await mass.music.artists.add_item_to_library(
        Artist(
            item_id="0",
            provider="library",
            name="Georgia Satellites",
            provider_mappings=set(mappings),
            external_ids={(ExternalID.MB_ARTIST, FACES_MBID), (ExternalID.DISCOGS, FACES_DISCOGS)},
            metadata=MediaItemMetadata(
                images=UniqueList(
                    [
                        _image(FANARTTV, "faces-fanart.jpg"),
                        _image(SPOTIFY, "faces-spotify.jpg"),
                        _image(TIDAL, "georgia-tidal.jpg"),
                    ]
                ),
                links={
                    MediaItemLink(type=LinkType.WIKIPEDIA, url="https://en.wikipedia.org/Faces")
                },
                description="Faces were an English rock band formed in 1969.",
            ),
        )
    )


async def test_artist_moves_to_the_artist_its_own_pages_lead_to(library: MusicAssistant) -> None:
    """The new id comes in; the old artist's id, Discogs id, page, images and links go."""
    artist = await _broken_artist(library, OWN_TIDAL, OWN_YTMUSIC, FACES_SPOTIFY)

    with _musicbrainz(GEORGIA_SATELLITES) as musicbrainz:
        moved = await library.metadata.follow_musicbrainz_relink(artist)

    lookup = musicbrainz.identify_artist.await_args.args[0]
    assert lookup.mbid is None
    assert lookup.provider_mappings == {OWN_TIDAL, OWN_YTMUSIC}
    stored = await library.music.artists.get_library_item(artist.item_id)
    assert moved == stored
    assert stored.external_ids == {(ExternalID.MB_ARTIST, GEORGIA_SATELLITES_MBID)}
    assert {x.provider_instance for x in stored.provider_mappings} == {TIDAL, YTMUSIC}
    assert [image.path for image in stored.metadata.images or []] == ["georgia-tidal.jpg"]
    assert not stored.metadata.links
    assert stored.metadata.description is None


async def test_artist_moves_when_its_stored_artist_has_two_links_on_a_service(
    library: MusicAssistant,
) -> None:
    """Each page the stored artist lists counts as its own, also on a service it has two on."""
    faces_with_two_spotify_links = _mb_artist(
        FACES_MBID,
        "Faces",
        f"https://open.spotify.com/artist/{FACES_SPOTIFY_ID}",
        "https://open.spotify.com/artist/4Z8W4fKeB5YxbusRsdQVPb",
    )
    artist = await _broken_artist(library, OWN_TIDAL, OWN_YTMUSIC, FACES_SPOTIFY)

    with _musicbrainz(GEORGIA_SATELLITES, stored=faces_with_two_spotify_links) as musicbrainz:
        await library.metadata.follow_musicbrainz_relink(artist)

    lookup = musicbrainz.identify_artist.await_args.args[0]
    assert lookup.provider_mappings == {OWN_TIDAL, OWN_YTMUSIC}
    stored = await library.music.artists.get_library_item(artist.item_id)
    assert stored.mbid == GEORGIA_SATELLITES_MBID
    assert {x.provider_instance for x in stored.provider_mappings} == {TIDAL, YTMUSIC}


@pytest.mark.parametrize(
    ("identified", "by_name"),
    [(FACES, False), (None, False), (GEORGIA_SATELLITES, True)],
    ids=["still_the_stored_artist", "not_found", "found_by_name_only"],
)
async def test_artist_keeps_its_ids_without_a_move(
    library: MusicAssistant, identified: MusicBrainzArtist | None, by_name: bool
) -> None:
    """Nothing changes unless the artist's own pages lead to another artist."""
    artist = await _broken_artist(library, OWN_TIDAL, FACES_SPOTIFY)

    with _musicbrainz(identified, by_name):
        await library.metadata.follow_musicbrainz_relink(artist)

    stored = await library.music.artists.get_library_item(artist.item_id)
    assert stored.mbid == FACES_MBID
    assert stored.get_external_id(ExternalID.DISCOGS) == FACES_DISCOGS
    assert {x.provider_instance for x in stored.provider_mappings} == {TIDAL, SPOTIFY}
    assert len(stored.metadata.images or []) == 3


async def test_artist_of_a_local_source_keeps_its_ids(library: MusicAssistant) -> None:
    """An artist a local source provides may have its ids from tags, so they are kept."""
    artist = await _broken_artist(library, OWN_TIDAL, _mapping(FS, "georgia"))

    with _musicbrainz(GEORGIA_SATELLITES) as musicbrainz:
        await library.metadata.follow_musicbrainz_relink(artist)

    musicbrainz.get_artist_details.assert_not_called()
    stored = await library.music.artists.get_library_item(artist.item_id)
    assert stored.mbid == FACES_MBID


async def test_stored_artist_is_read_through_its_aggregate(library: MusicAssistant) -> None:
    """The stored artist is read within the aggregate of its id, as its forced refresh is."""
    artist = await _broken_artist(library, OWN_TIDAL, OWN_YTMUSIC, FACES_SPOTIFY)

    with _musicbrainz(GEORGIA_SATELLITES) as musicbrainz:
        musicbrainz.aggregate_evidence.side_effect = lambda item: AggregateEvidence(mbid=item.mbid)
        scope = musicbrainz.aggregate_answer.return_value
        scope.__aenter__.side_effect = lambda: musicbrainz.get_artist_details.assert_not_awaited()
        await library.metadata.follow_musicbrainz_relink(artist)

    musicbrainz.aggregate_answer.assert_called_once_with(
        MediaType.ARTIST, AggregateEvidence(mbid=FACES_MBID)
    )
    scope.__aexit__.assert_awaited_once()
    musicbrainz.get_artist_details.assert_awaited_once_with(FACES_MBID)


@pytest.mark.parametrize(
    "error",
    [ResourceTemporarilyUnavailable("busy"), InvalidDataError("not found")],
    ids=["unreachable", "id_unknown"],
)
async def test_musicbrainz_without_an_answer_keeps_everything(
    library: MusicAssistant, error: Exception
) -> None:
    """A MusicBrainz that cannot be reached or no longer knows the id leaves the artist as is."""
    artist = await _broken_artist(library, OWN_TIDAL, FACES_SPOTIFY)

    with _musicbrainz(GEORGIA_SATELLITES, error=error):
        assert await library.metadata.follow_musicbrainz_relink(artist) == artist

    stored = await library.music.artists.get_library_item(artist.item_id)
    assert stored.mbid == FACES_MBID


async def test_artist_backed_by_a_page_in_the_library_stays(library: MusicAssistant) -> None:
    """A page the stored artist lists that is in the library keeps the artist where it is."""
    stored_artists_page = _mapping(SPOTIFY, FACES_SPOTIFY_ID, in_library=True)
    artist = await _broken_artist(library, OWN_TIDAL, stored_artists_page)

    with _musicbrainz(GEORGIA_SATELLITES) as musicbrainz:
        await library.metadata.follow_musicbrainz_relink(artist)

    musicbrainz.identify_artist.assert_not_called()
    stored = await library.music.artists.get_library_item(artist.item_id)
    assert stored.mbid == FACES_MBID
    assert stored.get_external_id(ExternalID.DISCOGS) == FACES_DISCOGS
    assert {x.provider_instance for x in stored.provider_mappings} == {TIDAL, SPOTIFY}


async def test_pages_stay_when_linking_through_musicbrainz_is_off(
    library: MusicAssistant,
) -> None:
    """Without linking through MusicBrainz no page was added by it, so none is removed."""
    cast("MagicMock", library.metadata).enrichment.link_providers_via_musicbrainz = False
    artist = await _broken_artist(library, OWN_TIDAL, FACES_SPOTIFY)

    with _musicbrainz(GEORGIA_SATELLITES):
        await library.metadata.follow_musicbrainz_relink(artist)

    stored = await library.music.artists.get_library_item(artist.item_id)
    assert stored.mbid == GEORGIA_SATELLITES_MBID
    assert {x.provider_instance for x in stored.provider_mappings} == {TIDAL, SPOTIFY}


async def test_moved_artist_merges_with_the_one_carrying_its_new_id(
    library: MusicAssistant,
) -> None:
    """A library artist that already has the new id takes the moved artist in."""
    existing = await library.music.artists.add_item_to_library(
        Artist(
            item_id="0",
            provider="library",
            name="The Georgia Satellites",
            provider_mappings={_mapping(FS, "georgia")},
            external_ids={(ExternalID.MB_ARTIST, GEORGIA_SATELLITES_MBID)},
        )
    )
    artist = await _broken_artist(library, OWN_TIDAL, FACES_SPOTIFY)
    tidal_page = Artist(
        item_id="15125", provider=TIDAL, name="Georgia Satellites", provider_mappings={OWN_TIDAL}
    )

    with (
        _musicbrainz(GEORGIA_SATELLITES),
        # the one page left is read again once the other is removed
        patch.object(
            library.music.artists, "get_provider_item", AsyncMock(return_value=tidal_page)
        ),
    ):
        moved = await library.metadata.follow_musicbrainz_relink(artist)

    assert moved.item_id == existing.item_id
    assert {x.provider_instance for x in moved.provider_mappings} == {FS, TIDAL}


async def test_refresh_takes_nothing_from_the_old_artists_page(library: MusicAssistant) -> None:
    """Even when Faces' page would be read first, the refreshed artist shows nothing of Faces."""
    artist = await _broken_artist(library, OWN_TIDAL, FACES_SPOTIFY)
    pages = {
        FACES_SPOTIFY_ID: Artist(
            item_id=FACES_SPOTIFY_ID,
            provider=SPOTIFY,
            name="Faces",
            provider_mappings={FACES_SPOTIFY},
            metadata=MediaItemMetadata(images=UniqueList([_image(SPOTIFY, "faces-2.jpg")])),
        ),
        "15125": Artist(
            item_id="15125",
            provider=TIDAL,
            name="Georgia Satellites",
            provider_mappings={OWN_TIDAL},
        ),
    }
    read: list[str] = []

    async def _page(item_id: str, *_args: Any, **_kwargs: Any) -> Artist:
        read.append(item_id)
        return pages[item_id]

    # without the relink, Faces' page would be the first one read
    with (
        _musicbrainz(GEORGIA_SATELLITES),
        patch.object(
            ProviderMapping,
            "priority",
            property(lambda mapping: 1 if mapping.item_id == FACES_SPOTIFY_ID else 0),
        ),
        patch.object(
            library.music,
            "_visible_provider_for",
            side_effect=lambda mapping: PROVIDERS[mapping.provider_instance],
        ),
        patch.object(library.music.artists, "get_provider_item", AsyncMock(side_effect=_page)),
        patch.object(library.music.artists, "match_providers", AsyncMock()),
        patch("music_assistant.controllers.music.controller.invalidate_listings", AsyncMock()),
    ):
        library.metadata.update_metadata = AsyncMock()  # type: ignore[method-assign]
        await library.music.refresh_item(artist)

    stored = await library.music.artists.get_library_item(artist.item_id)
    assert FACES_SPOTIFY_ID not in read
    assert stored.name == "Georgia Satellites"
    assert stored.mbid == GEORGIA_SATELLITES_MBID
    assert {x.provider_instance for x in stored.provider_mappings} == {TIDAL}
    assert [image.path for image in stored.metadata.images or []] == ["georgia-tidal.jpg"]
