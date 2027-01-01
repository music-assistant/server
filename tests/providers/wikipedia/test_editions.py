"""Tests for the Wikipedia edition the provider reads a biography from."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.media_items import Artist, MediaItemMetadata

from music_assistant.mass import MusicAssistant
from music_assistant.providers.musicbrainz.models import MusicBrainzRelation, MusicBrainzUrl
from music_assistant.providers.wikipedia import SUPPORTED_FEATURES, WikipediaMetadataProvider

ARTIST_MBID = "5b11f4ce-a62d-471e-81fc-a69a8278c7da"
NORWEGIAN_BIO = {"query": {"pages": {"1": {"extract": "Nirvana var et amerikansk rockeband."}}}}


@pytest.mark.parametrize(
    ("relations", "answers", "requests"),
    [
        (
            [
                MusicBrainzRelation(
                    type="wikipedia",
                    url=MusicBrainzUrl(resource="https://no.wikipedia.org/wiki/Nirvana_(band)"),
                )
            ],
            [NORWEGIAN_BIO],
            [("https://no.wikipedia.org/w/api.php", None)],
        ),
        (
            [
                MusicBrainzRelation(
                    type="wikidata",
                    url=MusicBrainzUrl(resource="https://www.wikidata.org/wiki/Q11649"),
                )
            ],
            [
                {"entities": {"Q11649": {"sitelinks": {"nowiki": {"title": "Nirvana (band)"}}}}},
                NORWEGIAN_BIO,
            ],
            [
                ("https://www.wikidata.org/w/api.php", "enwiki|nowiki"),
                ("https://no.wikipedia.org/w/api.php", None),
            ],
        ),
    ],
    ids=["musicbrainz", "wikidata"],
)
async def test_norwegian_bio_comes_from_the_no_edition(
    mass_minimal: MusicAssistant,
    relations: list[MusicBrainzRelation],
    answers: list[dict[str, Any]],
    requests: list[tuple[str, str | None]],
) -> None:
    """Music Assistant's Norwegian (nb) reads Wikipedia's Norwegian edition, which is no."""
    await mass_minimal.cache._setup_database()
    mass = MagicMock(cache=mass_minimal.cache, create_task=mass_minimal.create_task)
    mass.metadata.preferred_language = "nb"
    manifest = MagicMock(domain="wikipedia")
    config = MagicMock(instance_id="wikipedia")
    config.get_value.return_value = "GLOBAL"
    provider = WikipediaMetadataProvider(mass, manifest, config, SUPPORTED_FEATURES)
    provider._musicbrainz_relations = AsyncMock(return_value=relations)  # type: ignore[method-assign]
    get_json = AsyncMock(side_effect=answers)
    provider._get_json = get_json  # type: ignore[method-assign]
    artist = Artist(item_id="1", provider="library", name="Nirvana", provider_mappings=set())
    artist.mbid = ARTIST_MBID

    metadata = await provider.get_artist_metadata(artist)

    assert metadata == MediaItemMetadata(
        description="Nirvana var et amerikansk rockeband.", description_language="nb"
    )
    # each request's URL, and the editions it asks Wikidata for
    assert [
        (call.args[0], call.kwargs["params"].get("sitefilter")) for call in get_json.await_args_list
    ] == requests
