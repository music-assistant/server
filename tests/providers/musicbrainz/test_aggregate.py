"""The MusicBrainz lookups answered from the provider proxy's aggregate, before the mirror."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qsl

import pytest
from music_assistant_models.enums import ExternalID, MediaType
from music_assistant_models.media_items import (
    Album,
    Artist,
    ItemMapping,
    ProviderMapping,
    Track,
    UniqueList,
)

from music_assistant.controllers.provider_proxy.aggregate import (
    AggregateAnswer,
    AggregateEvidence,
    aggregate_query,
    parse_aggregate_answer,
)
from music_assistant.controllers.provider_proxy.constants import PROXY_URL_ENV
from music_assistant.providers.musicbrainz.api_client import (
    AggregateMissError,
    MusicBrainzAPIClient,
    request_key,
)
from music_assistant.providers.musicbrainz.provider import MusicbrainzProvider

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

FIXTURES = Path(__file__).parents[2] / "fixtures" / "aggregate"
ARTIST_NAME = "Synthetic Queen"
RELEASE_ID = "7a3c5e7f-9b1d-4f3a-8c5e-7f9b1d3f5a04"
DIGITAL_EDITION_ID = "2c4e6a8b-0d2f-4a6c-9e0a-2c4e6a8b0d05"
RECORDING_ID = "3b5d7f9a-1c3e-4b5d-9f7a-1c3e5b7d9f11"
ARTIST_ID = "4f1c9a2e-7b3d-4e8a-9c51-2d6f0b8e3a71"
RELEASE_KEY = (
    f"release/{RELEASE_ID}?inc=artist-credits+aliases+labels+release-groups+recordings+isrcs"
    "+url-rels+genres"
)
RELEASE_GROUP_KEY = (
    "release?inc=url-rels+media+release-groups&limit=100"
    "&release-group=1e5b7c9d-2f4a-4c6e-8a0b-3d5f7a9c1e03"
)
ARTIST_KEY = f"artist/{ARTIST_ID}?inc=aliases+tags+genres+url-rels"
RECORDING_KEY = f"recording/{RECORDING_ID}?inc=artists+releases+isrcs+url-rels+genres"
STREAMING_DOMAINS = ("spotify", "deezer", "tidal", "apple_music", "ytmusic", "qobuz")


def _fixture(name: str) -> dict[str, Any]:
    """Return one of the shared aggregate fixtures."""
    fixture: dict[str, Any] = json.loads((FIXTURES / name).read_text())
    return fixture


def _mapping(domain: str, item_id: str) -> ProviderMapping:
    """Return the mapping of an item on a provider."""
    return ProviderMapping(item_id=item_id, provider_domain=domain, provider_instance=domain)


def _album(*mappings: ProviderMapping, **external_ids: str) -> Album:
    """Return an album by the synthetic artist, with the given mappings and external ids."""
    return Album(
        item_id="1",
        provider="library",
        name="Synthetic Songs",
        artists=UniqueList([_artist_mapping()]),
        provider_mappings=set(mappings) or {_mapping("filesystem_local", "songs")},
        external_ids={(ExternalID(kind), value) for kind, value in external_ids.items()},
    )


def _track(*mappings: ProviderMapping, isrc: str, name: str = "First Synthetic") -> Track:
    """Return a track by the synthetic artist on its album."""
    return Track(
        item_id="1",
        provider="library",
        name=name,
        duration=215,
        artists=UniqueList([_artist_mapping()]),
        album=ItemMapping(
            item_id="1", provider="library", name="Synthetic Songs", media_type=MediaType.ALBUM
        ),
        provider_mappings=set(mappings),
        external_ids={(ExternalID.ISRC, isrc)},
    )


def _artist_mapping() -> ItemMapping:
    """Return the synthetic artist as an item mapping."""
    return ItemMapping(
        item_id="1", provider="library", name=ARTIST_NAME, media_type=MediaType.ARTIST
    )


# the item each fixture's request is built from
ITEMS: dict[str, tuple[MediaType, Album | Track | Artist]] = {
    "album-release-group.json": (
        MediaType.ALBUM,
        _album(
            musicbrainz_albumid=RELEASE_ID,
            musicbrainz_releasegroupid="1e5b7c9d-2f4a-4c6e-8a0b-3d5f7a9c1e03",
            barcode="00602547924094",
        ),
    ),
    "album-ambiguous.json": (MediaType.ALBUM, _album(_mapping("deezer", "90210001"))),
    "album-deferred.json": (MediaType.ALBUM, _album(_mapping("spotify", "2noRn2Aes5aoNVsU6iWThc"))),
    "artist-by-url.json": (
        MediaType.ARTIST,
        Artist(
            item_id="1",
            provider="library",
            name=ARTIST_NAME,
            provider_mappings={_mapping("spotify", "1dfeR4HaWDbWqFHLkxsg1d")},
        ),
    ),
    "track-by-isrc.json": (
        MediaType.TRACK,
        _track(_mapping("spotify", "3n3Ppam7vgaVa1iaRUc9Lp"), isrc="GBAYE1900001"),
    ),
    "track-nothing-found.json": (
        MediaType.TRACK,
        _track(_mapping("spotify", "7qiZfU4dY1lWllzX7mPBI3"), isrc="QZFZ22512345", name="Unknown"),
    ),
}


class Rig:
    """A MusicBrainz provider on a real cache, whose mirror fails on any request."""

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize with an active provider proxy that answers nothing yet."""
        self.mass = mass
        self.client = MusicBrainzAPIClient(mass)
        with patch.object(MusicbrainzProvider, "__init__", lambda *_a, **_kw: None):
            self.provider = MusicbrainzProvider.__new__(MusicbrainzProvider)
        self.provider.mass = mass
        self.provider.logger = Mock()
        self.provider._api_client = self.client
        self.mirror = AsyncMock(side_effect=self._unexpected_request)
        self.client._request = self.mirror  # type: ignore[method-assign]
        self.proxy = Mock(active=True, aggregate=AsyncMock(return_value=None))
        mass.provider_proxy = self.proxy
        mass.music = Mock(
            providers=[
                Mock(domain=domain, is_streaming_provider=True) for domain in STREAMING_DOMAINS
            ]
        )

    def answer(self, name: str) -> None:
        """Have the provider proxy answer with the aggregate of a fixture."""
        fixture = _fixture(name)["answer"]
        self.proxy.aggregate.return_value = parse_aggregate_answer(
            MediaType(fixture["kind"]), fixture
        )

    def mirror_answers(self, answers: dict[str, Any]) -> None:
        """Have the mirror answer the given requests, by request key."""

        async def _answer(endpoint: str, **params: str) -> Any:
            return answers[request_key(endpoint, params)]

        self.mirror.side_effect = _answer

    async def stored(self) -> None:
        """Wait until MA's own cache stored what was fetched."""
        while pending := [task for task in self.mass._tracked_tasks.values() if not task.done()]:
            await asyncio.gather(*pending)

    def mirror_keys(self) -> list[str]:
        """Return the keys of the requests the mirror received."""
        return [request_key(call.args[0], call.kwargs) for call in self.mirror.await_args_list]

    def response(self, name: str, key: str) -> Any:
        """Return the mirror's answer to a request in the aggregate of a fixture."""
        return _fixture(name)["answer"]["musicbrainz"]["responses"][key]["body"]

    @staticmethod
    async def _unexpected_request(endpoint: str, **params: str) -> Any:
        raise AssertionError(f"unexpected mirror request {request_key(endpoint, params)}")


@pytest.fixture
async def rig(mass_minimal: MusicAssistant) -> Rig:
    """Return the rig on a fresh cache."""
    await mass_minimal.cache.setup(await mass_minimal.config.get_core_config("cache"))
    return Rig(mass_minimal)


# request keys and evidence


@pytest.mark.parametrize("vector", _fixture("request-keys.json")["vectors"])
def test_request_key_matches_the_shared_vectors(vector: dict[str, Any]) -> None:
    """A request is keyed exactly as the proxy keys the mirror's answer to it."""
    assert request_key(vector["endpoint"], vector["params"]) == vector["key"]


@pytest.mark.parametrize("name", sorted(ITEMS))
async def test_evidence_is_what_the_lookup_uses(rig: Rig, name: str) -> None:
    """The evidence of an item is the query the fixture's answer was planned from."""
    kind, item = ITEMS[name]
    query = aggregate_query(kind, rig.provider.aggregate_evidence(item), ())
    expected = parse_qsl(_fixture(name)["request"]["query"])
    assert query == [(key, value) for key, value in expected if key not in ("services", "priority")]


def test_evidence_takes_the_forms_the_lookup_requests() -> None:
    """ISRCs are sent normalized, a barcode with separators in the form MA's search covers."""
    with patch.object(MusicbrainzProvider, "__init__", lambda *_a, **_kw: None):
        provider = MusicbrainzProvider.__new__(MusicbrainzProvider)
    track = _track(isrc="gb-aye-19-00001")
    assert provider.aggregate_evidence(track).isrcs == ("GBAYE1900001",)
    album = _album(barcode="0602547-924094")
    assert provider.aggregate_evidence(album).barcodes == ("00602547924094",)
    various = Artist(
        item_id="1", provider="library", name="Various Artists", provider_mappings=set()
    )
    assert provider.aggregate_evidence(various) == AggregateEvidence(
        mbid="89ad4ac3-39f7-470e-963a-56509c546377"
    )


# each lookup resolves from the answer alone


async def test_album_and_its_digital_edition_from_the_answer(rig: Rig) -> None:
    """A CD-tagged album resolves by its id, and its group's digital edition is read too."""
    rig.answer("album-release-group.json")
    kind, album = ITEMS["album-release-group.json"]
    assert isinstance(album, Album)

    async with rig.provider.aggregate_answer(kind, rig.provider.aggregate_evidence(album)):
        release = await rig.provider.resolve_release(album, library_track_count=3)
        assert release is not None
        assert release.id == RELEASE_ID
        edition = await rig.provider.digital_edition(release, 3)
        assert await rig.provider.digital_edition(release, 4) is None

    assert edition is not None
    assert edition.id == DIGITAL_EDITION_ID
    assert len(edition.relations or []) == 3
    rig.mirror.assert_not_awaited()
    rig.proxy.aggregate.assert_awaited_once_with(
        MediaType.ALBUM,
        rig.provider.aggregate_evidence(album),
        STREAMING_DOMAINS,
        group_listing=True,
    )


async def test_album_by_url_from_the_answer(rig: Rig) -> None:
    """An album found by its Deezer URL resolves without a mirror request."""
    rig.answer("album-ambiguous.json")
    _, album = ITEMS["album-ambiguous.json"]
    assert isinstance(album, Album)
    release = await rig.provider.resolve_release(album)
    assert release is not None
    assert release.id == DIGITAL_EDITION_ID
    rig.mirror.assert_not_awaited()


async def test_track_by_isrc_from_the_answer(rig: Rig) -> None:
    """A track found by its ISRC, past an unknown URL, resolves without a mirror request."""
    rig.answer("track-by-isrc.json")
    _, track = ITEMS["track-by-isrc.json"]
    assert isinstance(track, Track)
    recording = await rig.provider.resolve_recording(track, aggregate_only=True)
    assert recording is not None
    assert recording.id == RECORDING_ID
    rig.mirror.assert_not_awaited()


async def test_artist_by_url_from_the_answer(rig: Rig) -> None:
    """An artist found by its Spotify URL is identified without a mirror request."""
    rig.answer("artist-by-url.json")
    _, artist = ITEMS["artist-by-url.json"]
    assert isinstance(artist, Artist)
    identified = await rig.provider.identify_artist(artist, [], [])
    assert identified is not None
    assert identified.artist.id == ARTIST_ID
    assert not identified.by_name
    rig.mirror.assert_not_awaited()


async def test_nothing_found_leaves_only_the_name_search(rig: Rig) -> None:
    """Evidence that finds nothing spares its own requests; only the name search remains."""
    rig.answer("track-nothing-found.json")
    _, track = ITEMS["track-nothing-found.json"]
    assert isinstance(track, Track)

    assert await rig.provider.resolve_recording(track, aggregate_only=True) is None
    rig.mirror.assert_not_awaited()

    rig.mirror_answers({})
    rig.mirror.side_effect = None
    rig.mirror.return_value = None
    assert await rig.provider.resolve_recording(track) is None
    assert [key.split("=")[0] for key in rig.mirror_keys()] == ["recording?query"]


async def test_an_incomplete_answer_misses_what_it_deferred(rig: Rig) -> None:
    """A deferred release group listing is no edition, and is not fetched from the mirror."""
    rig.answer("album-deferred.json")
    kind, album = ITEMS["album-deferred.json"]
    assert isinstance(album, Album)
    async with rig.provider.aggregate_answer(kind, rig.provider.aggregate_evidence(album)):
        release = await rig.provider.resolve_release(album)
        assert release is not None
        assert await rig.provider.digital_edition(release, 3) is None
    rig.mirror.assert_not_awaited()


# the mirror client


async def test_an_answered_request_is_cached_without_a_mirror_request(rig: Rig) -> None:
    """A request the answer holds is served from it and stays in MA's own cache."""
    rig.answer("album-release-group.json")
    params = {
        "release-group": "1e5b7c9d-2f4a-4c6e-8a0b-3d5f7a9c1e03",
        "inc": "url-rels+media+release-groups",
        "limit": "100",
    }
    async with rig.client.aggregate_scope(MediaType.ALBUM, AggregateEvidence(mbid=RELEASE_ID)):
        listing = await rig.client.get_data("release", **params)
    assert listing["release-count"] == 3
    await rig.stored()
    # outside the scope the answer is gone, MA's own cache still has it
    assert await rig.client.get_data("release", **params) == listing
    rig.mirror.assert_not_awaited()


async def test_a_request_the_answer_lacks_goes_to_the_mirror(rig: Rig) -> None:
    """A request the answer does not hold is asked of the mirror, as without the proxy."""
    rig.answer("album-release-group.json")
    endpoint = f"artist/{ARTIST_ID}?inc=aliases+tags+genres+url-rels"
    rig.mirror_answers({endpoint: {"id": ARTIST_ID}})
    async with rig.client.aggregate_scope(MediaType.ALBUM, AggregateEvidence(mbid=RELEASE_ID)):
        assert await rig.client.get_data(endpoint) == {"id": ARTIST_ID}
    assert rig.mirror_keys() == [endpoint]


async def test_aggregate_only_raises_for_a_missing_request_and_caches_nothing(rig: Rig) -> None:
    """In an aggregate-only scope a request the answer lacks raises, and is asked later."""
    rig.answer("album-deferred.json")
    evidence = AggregateEvidence(urls=("https://open.spotify.com/album/2noRn2Aes5aoNVsU6iWThc",))
    async with rig.client.aggregate_scope(MediaType.ALBUM, evidence, aggregate_only=True):
        with pytest.raises(AggregateMissError):
            await rig.client.get_data(RELEASE_GROUP_KEY)
    rig.mirror.assert_not_awaited()

    rig.mirror_answers({RELEASE_GROUP_KEY: {"releases": []}})
    assert await rig.client.get_data(RELEASE_GROUP_KEY) == {"releases": []}
    assert rig.mirror_keys() == [RELEASE_GROUP_KEY]


async def test_the_proxy_is_asked_only_on_a_cache_miss(rig: Rig) -> None:
    """While MA's own cache answers every request, no aggregate is asked for."""
    rig.mirror_answers({RELEASE_KEY: {"id": RELEASE_ID, "title": "Synthetic Songs"}})
    await rig.client.get_data(RELEASE_KEY)
    await rig.stored()
    async with rig.client.aggregate_scope(MediaType.ALBUM, AggregateEvidence(mbid=RELEASE_ID)):
        await rig.client.get_data(RELEASE_KEY)
    rig.proxy.aggregate.assert_not_awaited()


@pytest.mark.parametrize("group_listing", [True, False])
async def test_the_answer_passes_on_whether_the_group_listing_is_asked(
    rig: Rig, group_listing: bool
) -> None:
    """The aggregate is asked with the group listing unless the answer leaves it out."""
    rig.mirror_answers({RELEASE_KEY: {"id": RELEASE_ID}})
    async with rig.provider.aggregate_answer(
        MediaType.ALBUM, AggregateEvidence(mbid=RELEASE_ID), group_listing=group_listing
    ):
        await rig.client.get_data(RELEASE_KEY)
    assert rig.proxy.aggregate.await_args.kwargs == {"group_listing": group_listing}


async def test_concurrent_and_nested_requests_share_one_aggregate(rig: Rig) -> None:
    """Requests in one scope, and in a scope for the same item within it, ask once."""
    rig.answer("album-release-group.json")
    evidence = AggregateEvidence(mbid=RELEASE_ID)
    async with (
        rig.client.aggregate_scope(MediaType.ALBUM, evidence),
        rig.client.aggregate_scope(MediaType.ALBUM, evidence, aggregate_only=True),
    ):
        await asyncio.gather(
            rig.client.get_data(RELEASE_KEY), rig.client.get_data(RELEASE_GROUP_KEY)
        )
    rig.proxy.aggregate.assert_awaited_once()
    rig.mirror.assert_not_awaited()


async def test_a_scope_for_another_item_asks_for_its_own(rig: Rig) -> None:
    """A scope for another item within a scope gets an aggregate of its own."""
    rig.answer("album-release-group.json")
    async with rig.client.aggregate_scope(MediaType.ALBUM, AggregateEvidence(mbid=RELEASE_ID)):
        await rig.client.get_data(RELEASE_KEY)
        async with rig.client.aggregate_scope(
            MediaType.ALBUM, AggregateEvidence(mbid=DIGITAL_EDITION_ID)
        ):
            await rig.client.get_data(RELEASE_GROUP_KEY)
    assert rig.proxy.aggregate.await_count == 2


@pytest.mark.parametrize(
    ("kind", "evidence", "key", "asks"),
    [
        # the lookups of the item's evidence and the details of its own id
        (MediaType.ARTIST, AggregateEvidence(mbid=ARTIST_ID), ARTIST_KEY, True),
        (
            MediaType.ARTIST,
            AggregateEvidence(urls=("https://www.deezer.com/artist/1",)),
            "url?inc=artist-rels&resource=https://www.deezer.com/artist/1",
            True,
        ),
        (MediaType.ALBUM, AggregateEvidence(mbid=RELEASE_ID), RELEASE_KEY, True),
        (
            MediaType.ALBUM,
            AggregateEvidence(barcodes=("00602547924094",)),
            "release?limit=100&query=barcode:00602547924094 OR barcode:602547924094",
            True,
        ),
        (MediaType.ALBUM, AggregateEvidence(mbid=RELEASE_ID), RELEASE_GROUP_KEY, True),
        (MediaType.TRACK, AggregateEvidence(mbid=RECORDING_ID), RECORDING_KEY, True),
        (
            MediaType.TRACK,
            AggregateEvidence(isrcs=("GBAYE1900001",)),
            "isrc/GBAYE1900001?inc=isrcs+artist-credits+url-rels",
            True,
        ),
        # an artist found through a reference item, and that item's own details
        (MediaType.ARTIST, AggregateEvidence(), ARTIST_KEY, False),
        (MediaType.ARTIST, AggregateEvidence(), RELEASE_KEY, False),
        # a group's edition, a later page of the group and a name search
        (MediaType.ALBUM, AggregateEvidence(mbid=DIGITAL_EDITION_ID), RELEASE_KEY, False),
        (
            MediaType.ALBUM,
            AggregateEvidence(mbid=RELEASE_ID),
            "release?inc=url-rels+media+release-groups&limit=100&offset=100"
            "&release-group=1e5b7c9d-2f4a-4c6e-8a0b-3d5f7a9c1e03",
            False,
        ),
        (
            MediaType.ALBUM,
            AggregateEvidence(mbid=RELEASE_ID),
            'release?limit=100&query=release:"Synthetic Songs" AND artist:"Synthetic Queen"',
            False,
        ),
        # a recording past the ISRC's first two, and a lookup of another kind
        (MediaType.TRACK, AggregateEvidence(isrcs=("GBAYE1900001",)), RECORDING_KEY, False),
        (
            MediaType.TRACK,
            AggregateEvidence(mbid=RECORDING_ID),
            "url?inc=release-rels&resource=https://www.deezer.com/album/1",
            False,
        ),
    ],
)
async def test_only_a_request_the_aggregate_is_built_from_asks_for_it(
    rig: Rig, kind: MediaType, evidence: AggregateEvidence, key: str, asks: bool
) -> None:
    """A lookup of the item's evidence or of its own id asks; any other request goes direct."""
    rig.mirror.side_effect = None
    rig.mirror.return_value = {}
    async with rig.client.aggregate_scope(kind, evidence):
        await rig.client.get_data(key)
    assert rig.proxy.aggregate.await_count == int(asks)
    assert rig.mirror_keys() == [key]


async def test_a_later_identification_step_does_not_ask_again(rig: Rig) -> None:
    """Once its URL found nothing, an artist found through a reference album asks no more."""
    url_key = "url?inc=artist-rels&resource=https://open.spotify.com/artist/1dfeR4HaWDbWqFHLkxsg1d"
    rig.proxy.aggregate.return_value = AggregateAnswer(
        kind=MediaType.ARTIST,
        complete=True,
        mbid=None,
        via=None,
        responses={url_key: None},
        services={},
    )
    _, artist = ITEMS["artist-by-url.json"]
    assert isinstance(artist, Artist)
    assert await rig.provider.identify_artist(artist, [], []) is None
    await rig.stored()

    rig.mirror_answers(
        {
            RELEASE_KEY: rig.response("album-release-group.json", RELEASE_KEY),
            ARTIST_KEY: rig.response("artist-by-url.json", ARTIST_KEY),
        }
    )
    ref_album = _album(musicbrainz_albumid=RELEASE_ID)
    identified = await rig.provider.identify_artist(artist, [ref_album], [])

    assert identified is not None
    assert identified.artist.id == ARTIST_ID
    rig.proxy.aggregate.assert_awaited_once()
    assert rig.mirror_keys() == [RELEASE_KEY, ARTIST_KEY]


async def test_a_call_joining_an_aggregate_only_fetch_asks_again(rig: Rig) -> None:
    """A normal call that shares the fetch of an aggregate-only call still gets its answer."""
    proxy_asked, proxy_answers = asyncio.Event(), asyncio.Event()

    async def _slow_aggregate(*_args: Any, **_kwargs: Any) -> None:
        proxy_asked.set()
        await proxy_answers.wait()

    rig.proxy.aggregate.side_effect = _slow_aggregate
    body = rig.response("album-release-group.json", RELEASE_KEY)
    rig.mirror_answers({RELEASE_KEY: body})

    async def _aggregate_only_call() -> Any:
        async with rig.client.aggregate_scope(
            MediaType.ALBUM, AggregateEvidence(mbid=RELEASE_ID), aggregate_only=True
        ):
            return await rig.client.get_data(RELEASE_KEY)

    # every call misses MA's own cache at once, so the normal call joins the running fetch
    with patch.object(
        rig.mass.cache, "get_with_freshness", AsyncMock(return_value=(None, False, False))
    ):
        leader = asyncio.create_task(_aggregate_only_call())
        await proxy_asked.wait()
        joined = asyncio.create_task(rig.client.get_data(RELEASE_KEY))
        for _ in range(5):
            await asyncio.sleep(0)
        proxy_answers.set()
        with pytest.raises(AggregateMissError):
            await leader
        assert await joined == body
    assert rig.mirror_keys() == [RELEASE_KEY]


# the switch


async def test_switched_off_makes_no_aggregate_request(
    rig: Rig, mass_minimal: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the proxy is switched off, lookups run as without it and fallbacks find nothing."""
    monkeypatch.delenv(PROXY_URL_ENV, raising=False)
    from music_assistant.controllers.provider_proxy import (  # noqa: PLC0415
        ProviderProxyController,
    )

    controller = ProviderProxyController(mass_minimal)
    mass_minimal.provider_proxy = controller
    kind, album = ITEMS["album-release-group.json"]
    assert isinstance(album, Album)
    release_body = _fixture("album-release-group.json")["answer"]["musicbrainz"]["responses"][
        RELEASE_KEY
    ]["body"]
    rig.mirror_answers({RELEASE_KEY: release_body})

    with patch.object(controller, "aggregate", wraps=controller.aggregate) as aggregate:
        assert await rig.provider.resolve_release(album, aggregate_only=True) is None
        rig.mirror.assert_not_awaited()
        async with rig.provider.aggregate_answer(kind, rig.provider.aggregate_evidence(album)):
            release = await rig.provider.resolve_release(album)
            assert release is not None
            assert await rig.provider.digital_edition(release, 3) is None
        _, track = ITEMS["track-by-isrc.json"]
        assert isinstance(track, Track)
        assert await rig.provider.resolve_recording(track, aggregate_only=True) is None

    aggregate.assert_not_called()
    assert rig.mirror_keys() == [RELEASE_KEY]
