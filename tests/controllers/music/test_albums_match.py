"""Tests for AlbumsController provider matching (explicit, IO-capable enrichment)."""

from __future__ import annotations

import logging
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import aiohttp
import pytest
from music_assistant_models.enums import AlbumType, ExternalID, MediaType, ProviderFeature
from music_assistant_models.errors import (
    MediaNotFoundError,
    RetriesExhausted,
)
from music_assistant_models.helpers import set_global_cache_values
from music_assistant_models.media_items import (
    Album,
    Artist,
    MediaItemMetadata,
    ProviderMapping,
    Track,
    UniqueList,
)

from music_assistant.controllers.music.constants import MATCH_SEARCH_LIMIT
from music_assistant.controllers.music.media.albums import AlbumsController
from music_assistant.helpers.compare import AlbumMatchEvidence
from music_assistant.providers.musicbrainz.models import (
    MusicBrainzBarcodeRelease,
    MusicBrainzRelation,
    MusicBrainzRelease,
    MusicBrainzReleaseGroup,
    MusicBrainzUrl,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from music_assistant.mass import MusicAssistant

MB_ALBUM_ID = "11111111-1111-1111-1111-111111111111"
SPOTIFY_ALBUM_URL = "https://open.spotify.com/album/7eyQXxuf2nGj9d2367Gi5f"
DEEZER_ALBUM_URL = "https://www.deezer.com/album/302127"
BASE_BARCODE = "888072439412"
OTHER_BARCODE = "075678643224"
THIRD_BARCODE = "093624912514"
FOURTH_BARCODE = "123456789012"
# the base library album is linked to one existing (already-loaded) provider
BASE_MAPPING = ProviderMapping(
    item_id="base-prov", provider_domain="tidal", provider_instance="tidal_1"
)
# every way a provider may spell out the retail suffix on one and the same album
RETAIL_SUFFIX_NAMES = [
    "Stargazing - EP",
    "Stargazing -EP",
    "Stargazing (EP)",
    "Stargazing [EP]",
    "Stargazing - Single",
    "Stargazing -Single",
    "Stargazing (Single)",
    "Stargazing [Single]",
    "Stargazing (single)",
]


@pytest.fixture(name="mass")
def mass_fixture(music_mass: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance: these tests only touch the library."""
    return music_mass


# ---------------------------------------------------------------------------
# builders
# ---------------------------------------------------------------------------


def _artist() -> Artist:
    """Return the single album artist shared by every fixture album."""
    return Artist(
        item_id="artist",
        provider="library",
        name="Sigur Rós",
        provider_mappings={
            ProviderMapping(item_id="artist", provider_domain="test", provider_instance="library")
        },
    )


def _album(
    item_id: str,
    provider: str,
    *,
    name: str = "( )",
    version: str = "",
    year: int | None = 2022,
    external_ids: set[tuple[ExternalID, str]] | None = None,
    barcodes: Sequence[str] = (),
    mappings: Sequence[ProviderMapping] | None = None,
) -> Album:
    """Build an Album for match-provider tests."""
    ext = set(external_ids or set())
    ext.update((ExternalID.BARCODE, barcode) for barcode in barcodes)
    if mappings is None:
        mappings = [
            ProviderMapping(item_id=item_id, provider_domain=provider, provider_instance=provider)
        ]
    return Album(
        item_id=item_id,
        provider=provider,
        name=name,
        version=version,
        year=year,
        external_ids=ext,
        artists=UniqueList([_artist()]),
        provider_mappings=set(mappings),
    )


def _library_album(
    *,
    version: str = "",
    external_ids: set[tuple[ExternalID, str]] | None = None,
    barcodes: Sequence[str] = (),
    mappings: Sequence[ProviderMapping] = (BASE_MAPPING,),
) -> Album:
    """Build the base (library) album under match."""
    return _album(
        "lib1",
        "library",
        version=version,
        external_ids=external_ids,
        barcodes=barcodes,
        mappings=mappings,
    )


def _track(
    number: int, *, isrc_prefix: str = "USRC17607", duration: int = 200, disc_number: int = 1
) -> Track:
    """Build one ordered album track with a distinct ISRC per position."""
    return Track(
        item_id=str(number),
        provider="spotify_1",
        name=f"Track {number}",
        duration=duration,
        disc_number=disc_number,
        track_number=number,
        external_ids={(ExternalID.ISRC, f"{isrc_prefix}{number:03d}")},
        provider_mappings={
            ProviderMapping(
                item_id=str(number), provider_domain="spotify", provider_instance="spotify_1"
            )
        },
    )


def _tracklist(count: int, *, isrc_prefix: str = "USRC17607", disc_number: int = 1) -> list[Track]:
    """Build an ordered tracklist of the given length."""
    return [
        _track(number, isrc_prefix=isrc_prefix, disc_number=disc_number)
        for number in range(1, count + 1)
    ]


def _mb_release(release_id: str, release_group_id: str) -> SimpleNamespace:
    """Return a stand-in for a parsed MusicBrainz release."""
    return SimpleNamespace(id=release_id, release_group=SimpleNamespace(id=release_group_id))


def _provider(*, barcode_lookup: bool = False) -> Mock:
    """Return a mock streaming MusicProvider for matching."""
    provider = Mock()
    provider.name = "Spotify"
    provider.instance_id = "spotify_1"
    provider.domain = "spotify"
    provider.supported_features = {ProviderFeature.SEARCH}
    if barcode_lookup:
        provider.supported_features.add(ProviderFeature.ALBUM_BY_EXTERNAL_ID)
    return provider


def _streaming_provider(instance_id: str) -> Mock:
    """Return a mock streaming provider instance eligible for album matching."""
    provider = Mock()
    provider.instance_id = instance_id
    provider.domain = instance_id.rsplit("_", 1)[0]
    provider.supported_features = {ProviderFeature.SEARCH}
    provider.supported_media_types = {MediaType.ALBUM}
    provider.is_streaming_provider = True
    return provider


def _mb(**releases_by_barcode: list[SimpleNamespace]) -> Mock:
    """Return a mock MusicBrainz provider answering barcode lookups from a mapping."""
    lookup = {BASE_BARCODE: [], OTHER_BARCODE: [], THIRD_BARCODE: [], **releases_by_barcode}
    musicbrainz = Mock()
    musicbrainz.get_releases_by_barcode = AsyncMock(side_effect=lambda barcode: lookup[barcode])
    return musicbrainz


def _loaded_provider(instance_id: str, *, available: bool = True) -> Mock:
    """Return a mock provider instance for the loaded-provider registry."""
    provider = Mock()
    provider.instance_id = instance_id
    provider.available = available
    return provider


@dataclass
class _Harness:
    """A controller under test together with its mocked IO boundaries."""

    ctrl: AlbumsController
    search: AsyncMock
    get_provider_item: AsyncMock
    get_provider_album_tracks: AsyncMock
    get_provider: Mock
    provider: Mock

    async def match(self, db_album: Album, *, strict: bool = True) -> list[ProviderMapping]:
        """Match against the single (streaming) provider the harness owns."""
        return await self.ctrl.match_provider(db_album, self.provider, strict)

    def album_track_calls(self) -> list[str]:
        """Return the album item ids passed to each provider album-track lookup."""
        return [call.args[0] for call in self.get_provider_album_tracks.await_args_list]


@contextmanager
def _harness(
    *,
    search_results: Sequence[Album],
    provider_items: dict[str, Album],
    provider_album_tracks: dict[str, list[Track] | Exception] | None = None,
    musicbrainz: Mock | None = None,
    loaded_instances: Sequence[str] = ("tidal_1",),
    provider_registry: dict[str, Mock] | None = None,
    barcode_lookups: dict[str, Album | Exception] | None = None,
    providers: Sequence[Mock] = (),
) -> Iterator[_Harness]:
    """
    Yield an AlbumsController with every IO boundary mocked.

    :param search_results: Sparse album search results returned to the prefilter.
    :param provider_items: Full provider albums keyed by their item id.
    :param provider_album_tracks: Provider album tracks (or an error to raise) keyed by
        album item id; the base album's mapping ids resolve here too.
    :param musicbrainz: Optional mock MusicBrainz provider.
    :param loaded_instances: Provider instance ids considered currently loaded and available.
    :param provider_registry: Explicit instance-id -> provider mock overrides.
    :param barcode_lookups: Full provider albums (or an error to raise) keyed by barcode;
        when given, the provider supports barcode lookups and answers them from here.
    :param providers: Loaded music provider instances that match_providers iterates.
    """
    album_tracks = provider_album_tracks or {}
    registry = {instance: _loaded_provider(instance) for instance in loaded_instances}
    registry.update(provider_registry or {})

    def _get_provider(domain: str, return_unavailable: bool = False) -> object | None:
        provider = registry.get(domain)
        if provider is None:
            return None
        return provider if (return_unavailable or provider.available) else None

    mass = Mock()
    mass.metadata.link_providers_via_musicbrainz = True
    mass.metadata.musicbrainz = musicbrainz
    mass.provider_proxy.active = False
    mass.get_provider = Mock(side_effect=_get_provider)
    mass.music.providers = list(providers)
    ctrl = AlbumsController.__new__(AlbumsController)
    ctrl.logger = logging.getLogger("test.albums.match")
    ctrl.mass = mass
    search = AsyncMock(return_value=list(search_results))
    get_provider_item = AsyncMock(
        side_effect=lambda item_id, _provider, **_kwargs: provider_items[item_id]
    )

    async def _album_tracks(item_id: str, *_rest: object) -> list[Track]:
        result = album_tracks.get(item_id, [])
        if isinstance(result, Exception):
            raise result
        return list(result)

    # a single recorder backs both the base mapping lookup (_get_provider_album_tracks)
    # and the candidate lookup (provider.get_album_tracks), so their calls stay ordered
    get_provider_album_tracks = AsyncMock(side_effect=_album_tracks)
    provider = _provider(barcode_lookup=barcode_lookups is not None)
    provider.get_album_tracks = get_provider_album_tracks
    if barcode_lookups is not None:

        async def _album_by_barcode(barcode: str, _external_id_type: ExternalID) -> Album | None:
            result = barcode_lookups.get(barcode)
            if isinstance(result, Exception):
                raise result
            return result

        provider.get_album_by_external_id = AsyncMock(side_effect=_album_by_barcode)
    with patch.multiple(
        ctrl,
        search=search,
        get_provider_item=get_provider_item,
        _get_provider_album_tracks=get_provider_album_tracks,
    ):
        yield _Harness(
            ctrl, search, get_provider_item, get_provider_album_tracks, mass.get_provider, provider
        )


# ---------------------------------------------------------------------------
# search-result prefilter
# ---------------------------------------------------------------------------


async def test_clear_no_match_search_result_skips_full_fetch() -> None:
    """A confidently non-matching search result is dropped before any full fetch."""
    other = _album("s1", "spotify_1", name="Takk...")
    with _harness(search_results=[other], provider_items={}) as harness:
        matches = await harness.match(_library_album())

    assert matches == []
    harness.get_provider_item.assert_not_awaited()


async def test_search_string_combines_artist_and_album_name() -> None:
    """The provider search is made on the album artist and the album name."""
    with _harness(search_results=[], provider_items={}) as harness:
        await harness.match(_library_album())

    harness.search.assert_awaited_once_with(
        "Sigur Rós - ( )", "spotify_1", limit=MATCH_SEARCH_LIMIT
    )


async def test_album_without_artists_searches_on_name_only() -> None:
    """An album that has no artists is still searchable instead of raising."""
    base = _library_album()
    base.artists = UniqueList()
    with _harness(search_results=[], provider_items={}) as harness:
        matches = await harness.match(base)

    assert matches == []
    harness.search.assert_awaited_once_with("( )", "spotify_1", limit=MATCH_SEARCH_LIMIT)


async def test_insufficient_search_result_proceeds_to_one_full_fetch() -> None:
    """An ambiguous search result is confirmed against exactly one full provider album."""
    base = _library_album(external_ids={(ExternalID.MB_ALBUM, MB_ALBUM_ID)})
    sparse = _album("s1", "spotify_1", version="Remaster")
    full = _album("s1", "spotify_1", external_ids={(ExternalID.MB_ALBUM, MB_ALBUM_ID)})
    with _harness(search_results=[sparse], provider_items={"s1": full}) as harness:
        matches = await harness.match(base)

    assert [mapping.item_id for mapping in matches] == ["s1"]
    harness.get_provider_item.assert_awaited_once()


async def test_full_item_match_uses_no_track_or_musicbrainz_calls() -> None:
    """A full album that matches on metadata never fetches tracks or hits MusicBrainz."""
    musicbrainz = _mb()
    base = _library_album(external_ids={(ExternalID.MB_ALBUM, MB_ALBUM_ID)})
    sparse = _album("s1", "spotify_1", version="Remaster")
    full = _album("s1", "spotify_1", external_ids={(ExternalID.MB_ALBUM, MB_ALBUM_ID)})
    with _harness(
        search_results=[sparse], provider_items={"s1": full}, musicbrainz=musicbrainz
    ) as harness:
        matches = await harness.match(base)

    assert [mapping.item_id for mapping in matches] == ["s1"]
    harness.get_provider_album_tracks.assert_not_awaited()
    musicbrainz.get_releases_by_barcode.assert_not_awaited()


# ---------------------------------------------------------------------------
# barcode lookup
# ---------------------------------------------------------------------------


async def test_barcode_hit_skips_the_search() -> None:
    """A barcode hit that agrees on the album's own metadata is mapped without any search."""
    base = _library_album(barcodes=[BASE_BARCODE])
    full = _album("s1", "spotify_1", barcodes=[BASE_BARCODE])
    with _harness(
        search_results=[], provider_items={"s1": full}, barcode_lookups={BASE_BARCODE: full}
    ) as harness:
        matches = await harness.match(base)

    assert [mapping.item_id for mapping in matches] == ["s1"]
    harness.provider.get_album_by_external_id.assert_awaited_once_with(
        BASE_BARCODE, ExternalID.BARCODE
    )
    harness.get_provider_album_tracks.assert_not_awaited()
    harness.search.assert_not_awaited()


async def test_barcode_hit_is_fetched_in_full_before_scoring() -> None:
    """A barcode hit is scored on the full provider album, not on the lookup's sparse result."""
    release_id = {(ExternalID.MB_ALBUM, MB_ALBUM_ID)}
    base = _library_album(barcodes=[BASE_BARCODE], external_ids=release_id)
    sparse = _album("s1", "spotify_1", version="Deluxe Edition", barcodes=[BASE_BARCODE])
    full = _album("s1", "spotify_1", barcodes=[BASE_BARCODE], external_ids=release_id)
    with _harness(
        search_results=[], provider_items={"s1": full}, barcode_lookups={BASE_BARCODE: sparse}
    ) as harness:
        matches = await harness.match(base)

    assert [mapping.item_id for mapping in matches] == ["s1"]
    harness.get_provider_item.assert_awaited_once_with("s1", "spotify_1", fallback=sparse)
    harness.get_provider_album_tracks.assert_not_awaited()


@pytest.mark.parametrize(
    ("candidate_isrc_prefix", "expected"), [("USRC17607", ["s1"]), ("USRC28718", [])]
)
async def test_queried_barcode_does_not_confirm_its_own_hit(
    candidate_isrc_prefix: str, expected: list[str]
) -> None:
    """A hit that only agrees on the queried barcode is decided by its tracklist."""
    base = _library_album(barcodes=[BASE_BARCODE])
    hit = _album("s1", "spotify_1", version="Deluxe Edition", year=2019, barcodes=[BASE_BARCODE])
    with _harness(
        search_results=[],
        provider_items={"s1": hit},
        provider_album_tracks={
            "base-prov": _tracklist(14),
            "s1": _tracklist(14, isrc_prefix=candidate_isrc_prefix),
        },
        barcode_lookups={BASE_BARCODE: hit},
    ) as harness:
        matches = await harness.match(base)

    assert [mapping.item_id for mapping in matches] == expected
    # the shared barcode alone never settles it: the tracklists are always compared
    assert harness.album_track_calls() == ["base-prov", "s1"]
    assert harness.search.await_count == (0 if expected else 1)


async def test_barcode_hit_without_match_evidence_falls_back_to_search() -> None:
    """A barcode hit the album evidence rejects still runs the regular search."""
    base = _library_album(barcodes=[BASE_BARCODE])
    other = _album("s1", "spotify_1", name="Takk...")
    with _harness(
        search_results=[], provider_items={"s1": other}, barcode_lookups={BASE_BARCODE: other}
    ) as harness:
        matches = await harness.match(base)

    assert matches == []
    harness.search.assert_awaited_once_with(
        "Sigur Rós - ( )", "spotify_1", limit=MATCH_SEARCH_LIMIT
    )


async def test_unavailable_barcode_hit_falls_back_to_search() -> None:
    """A barcode hit whose full provider album is not available is skipped for the search."""
    base = _library_album(barcodes=[BASE_BARCODE])
    sparse_hit = _album("s1", "spotify_1", barcodes=[BASE_BARCODE])
    unavailable = _album(
        "s1",
        "spotify_1",
        barcodes=[BASE_BARCODE],
        mappings=[
            ProviderMapping(
                item_id="s1",
                provider_domain="spotify",
                provider_instance="spotify_1",
                available=False,
            )
        ],
    )
    with _harness(
        search_results=[],
        provider_items={"s1": unavailable},
        barcode_lookups={BASE_BARCODE: sparse_hit},
    ) as harness:
        matches = await harness.match(base)

    assert matches == []
    harness.get_provider_item.assert_awaited_once()
    harness.search.assert_awaited_once()


async def test_barcode_hit_fetch_failure_falls_back_to_search() -> None:
    """A provider that cannot deliver the full album right now is left to the search."""
    base = _library_album(barcodes=[BASE_BARCODE])
    sparse_hit = _album("s1", "spotify_1", barcodes=[BASE_BARCODE])
    with _harness(
        search_results=[], provider_items={}, barcode_lookups={BASE_BARCODE: sparse_hit}
    ) as harness:
        harness.get_provider_item.side_effect = RetriesExhausted("rate limited")
        matches = await harness.match(base)

    assert matches == []
    harness.search.assert_awaited_once()


async def test_barcode_lookup_uses_the_canonical_upc() -> None:
    """A stored zero-padded EAN reaches the provider as its canonical 12-digit UPC."""
    base = _library_album(barcodes=[f"0{BASE_BARCODE}"])
    with _harness(search_results=[], provider_items={}, barcode_lookups={}) as harness:
        await harness.match(base)

    harness.provider.get_album_by_external_id.assert_awaited_once_with(
        BASE_BARCODE, ExternalID.BARCODE
    )


async def test_barcode_lookup_failures_fall_back_to_search() -> None:
    """A failing or empty barcode lookup is skipped for the next one and then the search."""
    base = _library_album(barcodes=[BASE_BARCODE, OTHER_BARCODE])
    with _harness(
        search_results=[],
        provider_items={},
        barcode_lookups={
            OTHER_BARCODE: RetriesExhausted("rate limited"),
            BASE_BARCODE: MediaNotFoundError("gone"),
        },
    ) as harness:
        matches = await harness.match(base)

    assert matches == []
    assert harness.provider.get_album_by_external_id.await_count == 2
    harness.search.assert_awaited_once()


async def test_barcode_lookup_transport_failure_falls_back_to_search() -> None:
    """A barcode lookup that fails on the connection is skipped for the search."""
    base = _library_album(barcodes=[BASE_BARCODE])
    with _harness(
        search_results=[],
        provider_items={},
        barcode_lookups={BASE_BARCODE: aiohttp.ClientConnectionError("connection reset")},
    ) as harness:
        matches = await harness.match(base)

    assert matches == []
    harness.search.assert_awaited_once()


async def test_barcode_lookup_status_error_is_not_skipped() -> None:
    """An HTTP status error the provider did not translate is not a lookup failure to skip."""
    base = _library_album(barcodes=[BASE_BARCODE])
    error = aiohttp.ClientResponseError(Mock(), (), status=500, message="Internal Server Error")
    with (
        _harness(
            search_results=[], provider_items={}, barcode_lookups={BASE_BARCODE: error}
        ) as harness,
        pytest.raises(aiohttp.ClientResponseError),
    ):
        await harness.match(base)


async def test_barcode_lookups_are_capped_per_provider() -> None:
    """At most three barcodes are looked up on a provider, in a deterministic order."""
    barcodes = [BASE_BARCODE, OTHER_BARCODE, THIRD_BARCODE, FOURTH_BARCODE]
    base = _library_album(barcodes=barcodes)
    with _harness(search_results=[], provider_items={}, barcode_lookups={}) as harness:
        await harness.match(base)

    looked_up = [call.args[0] for call in harness.provider.get_album_by_external_id.await_args_list]
    assert looked_up == sorted(barcodes)[:3]


async def test_provider_without_barcode_lookup_goes_straight_to_search() -> None:
    """A provider that does not support barcode lookups is only searched."""
    base = _library_album(barcodes=[BASE_BARCODE])
    with _harness(search_results=[], provider_items={}) as harness:
        harness.provider.get_album_by_external_id = AsyncMock(
            return_value=_album("s1", "spotify_1", barcodes=[BASE_BARCODE])
        )
        matches = await harness.match(base)

    assert matches == []
    harness.provider.get_album_by_external_id.assert_not_awaited()
    harness.search.assert_awaited_once()


# ---------------------------------------------------------------------------
# match_providers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mapping_available", "expected"),
    [(True, ["spotify_1"]), (False, ["tidal_1", "spotify_1"])],
)
async def test_match_providers_only_visits_domains_without_an_available_mapping(
    mapping_available: bool, expected: list[str]
) -> None:
    """A domain the album is already available on is skipped; an unavailable one is retried."""
    base = _library_album(
        mappings=[
            ProviderMapping(
                item_id="base-prov",
                provider_domain="tidal",
                provider_instance="tidal_1",
                available=mapping_available,
            )
        ]
    )
    providers = [_streaming_provider("tidal_1"), _streaming_provider("spotify_1")]
    match_provider = AsyncMock(return_value=[])
    with (
        _harness(search_results=[], provider_items={}, providers=providers) as harness,
        patch.multiple(harness.ctrl, _match_provider=match_provider),
    ):
        await harness.ctrl.match_providers(base)

    assert [call.args[1].instance_id for call in match_provider.await_args_list] == expected


async def test_match_providers_visits_a_matched_domain_once() -> None:
    """Once an instance matched, sibling instances of that domain are not tried again."""
    base = _library_album()
    providers = [_streaming_provider("spotify_1"), _streaming_provider("spotify_2")]
    match = [
        ProviderMapping(item_id="s1", provider_domain="spotify", provider_instance="spotify_1")
    ]
    match_provider = AsyncMock(return_value=match)
    add_provider_mappings = AsyncMock()
    with (
        _harness(search_results=[], provider_items={}, providers=providers) as harness,
        patch.multiple(
            harness.ctrl,
            _match_provider=match_provider,
            add_provider_mappings=add_provider_mappings,
        ),
    ):
        await harness.ctrl.match_providers(base)

    assert [call.args[1].instance_id for call in match_provider.await_args_list] == ["spotify_1"]
    add_provider_mappings.assert_awaited_once_with("lib1", match)


def _musicbrainz_release(*urls: str) -> Mock:
    """Return a mock MusicBrainz provider resolving every album to a release linked to the URLs."""
    musicbrainz = Mock()
    musicbrainz.aggregate_answer = Mock(return_value=nullcontext())
    musicbrainz.digital_edition = AsyncMock(return_value=None)
    musicbrainz.resolve_release = AsyncMock(
        return_value=MusicBrainzRelease(
            id=MB_ALBUM_ID,
            title="( )",
            relations=[
                MusicBrainzRelation(type="free streaming", url=MusicBrainzUrl(resource=url))
                for url in urls
            ],
        )
    )
    return musicbrainz


async def test_match_providers_links_musicbrainz_providers_before_searching() -> None:
    """The providers MusicBrainz links the album to are linked first and not searched."""
    base = _library_album()
    musicbrainz = _musicbrainz_release(SPOTIFY_ALBUM_URL)
    providers = [_streaming_provider("spotify_1"), _streaming_provider("deezer_1")]
    link = AsyncMock(
        return_value=[
            ProviderMapping(item_id="s1", provider_domain="spotify", provider_instance="spotify_1")
        ]
    )
    match_provider = AsyncMock(return_value=[])
    with (
        _harness(
            search_results=[], provider_items={}, musicbrainz=musicbrainz, providers=providers
        ) as harness,
        patch.multiple(
            harness.ctrl,
            link_musicbrainz_mappings=link,
            _match_provider=match_provider,
            get_library_album_tracks=AsyncMock(return_value=[]),
        ),
    ):
        await harness.ctrl.match_providers(base)

    musicbrainz.resolve_release.assert_awaited_once_with(base, explicit=False)
    link.assert_awaited_once_with(base, [SPOTIFY_ALBUM_URL])
    assert [call.args[1].instance_id for call in match_provider.await_args_list] == ["deezer_1"]


async def test_match_providers_links_the_digital_edition_after_the_release() -> None:
    """With the proxy on, the release group's digital edition links what the release does not."""
    base = _library_album()
    musicbrainz = _musicbrainz_release(SPOTIFY_ALBUM_URL)
    musicbrainz.digital_edition = AsyncMock(
        return_value=MusicBrainzBarcodeRelease(
            id="22222222-2222-2222-2222-222222222222",
            release_group=MusicBrainzReleaseGroup(
                id="33333333-3333-3333-3333-333333333333", title="( )"
            ),
            relations=[
                MusicBrainzRelation(type="free streaming", url=MusicBrainzUrl(resource=url))
                for url in (DEEZER_ALBUM_URL,)
            ],
        )
    )
    providers = [_streaming_provider("spotify_1"), _streaming_provider("deezer_1")]
    link = AsyncMock(
        side_effect=[
            [
                ProviderMapping(
                    item_id="s1", provider_domain="spotify", provider_instance="spotify_1"
                )
            ],
            [ProviderMapping(item_id="d1", provider_domain="deezer", provider_instance="deezer_1")],
        ]
    )
    match_provider = AsyncMock(return_value=[])
    db_tracks = [
        Mock(metadata=MediaItemMetadata(explicit=False)),
        Mock(metadata=MediaItemMetadata(explicit=True)),
    ]
    with (
        _harness(
            search_results=[], provider_items={}, musicbrainz=musicbrainz, providers=providers
        ) as harness,
        patch.multiple(
            harness.ctrl,
            link_musicbrainz_mappings=link,
            _match_provider=match_provider,
            get_library_album_tracks=AsyncMock(return_value=db_tracks),
        ),
    ):
        cast("Mock", harness.ctrl.mass).provider_proxy.active = True
        await harness.ctrl.match_providers(base)

    musicbrainz.resolve_release.assert_awaited_once_with(base, explicit=True)
    musicbrainz.digital_edition.assert_awaited_once_with(
        musicbrainz.resolve_release.return_value, 2, explicit=True
    )
    musicbrainz.aggregate_answer.assert_called_once_with(
        MediaType.ALBUM, musicbrainz.aggregate_evidence.return_value
    )
    assert [call.args[1] for call in link.await_args_list] == [
        [SPOTIFY_ALBUM_URL],
        [DEEZER_ALBUM_URL],
    ]
    match_provider.assert_not_awaited()


async def test_match_providers_has_no_edition_step_with_the_proxy_off() -> None:
    """With the proxy off only the album's own release is looked up."""
    musicbrainz = _musicbrainz_release(SPOTIFY_ALBUM_URL)
    base = _library_album()
    library_tracks = AsyncMock(return_value=[Mock(metadata=MediaItemMetadata(explicit=True))])
    with (
        _harness(
            search_results=[],
            provider_items={},
            musicbrainz=musicbrainz,
            providers=[_streaming_provider("spotify_1")],
        ) as harness,
        patch.multiple(
            harness.ctrl,
            link_musicbrainz_mappings=AsyncMock(return_value=[]),
            _match_provider=AsyncMock(return_value=[]),
            get_library_album_tracks=library_tracks,
        ),
    ):
        await harness.ctrl.match_providers(base)

    musicbrainz.resolve_release.assert_awaited_once_with(base, explicit=True)
    musicbrainz.digital_edition.assert_not_awaited()


async def test_match_providers_searches_every_provider_with_linking_disabled() -> None:
    """With the linking toggle off MusicBrainz is not consulted at all."""
    musicbrainz = _musicbrainz_release(SPOTIFY_ALBUM_URL)
    providers = [_streaming_provider("spotify_1"), _streaming_provider("deezer_1")]
    link = AsyncMock(return_value=[])
    match_provider = AsyncMock(return_value=[])
    with (
        _harness(
            search_results=[], provider_items={}, musicbrainz=musicbrainz, providers=providers
        ) as harness,
        patch.multiple(
            harness.ctrl, link_musicbrainz_mappings=link, _match_provider=match_provider
        ),
    ):
        cast("Mock", harness.ctrl.mass).metadata.link_providers_via_musicbrainz = False
        await harness.ctrl.match_providers(_library_album())

    musicbrainz.resolve_release.assert_not_awaited()
    link.assert_not_awaited()
    assert [call.args[1].instance_id for call in match_provider.await_args_list] == [
        "spotify_1",
        "deezer_1",
    ]


async def test_match_providers_searches_every_provider_without_musicbrainz() -> None:
    """Without a MusicBrainz provider the search leg behaves as before."""
    providers = [_streaming_provider("spotify_1"), _streaming_provider("deezer_1")]
    link = AsyncMock(return_value=[])
    match_provider = AsyncMock(return_value=[])
    with (
        _harness(search_results=[], provider_items={}, providers=providers) as harness,
        patch.multiple(
            harness.ctrl, link_musicbrainz_mappings=link, _match_provider=match_provider
        ),
    ):
        await harness.ctrl.match_providers(_library_album())

    link.assert_not_awaited()
    assert [call.args[1].instance_id for call in match_provider.await_args_list] == [
        "spotify_1",
        "deezer_1",
    ]


async def test_match_providers_merges_the_album_owning_a_confirmed_match(
    mass: MusicAssistant,
) -> None:
    """
    A confirmed match already owned by another library album merges, not duplicates.

    Drives the real `AlbumsController.match_providers` -> `add_provider_mappings` path
    end to end against a real (test) database, only stubbing the provider IO boundary
    (search/full-item fetch).
    """
    artist = await mass.music.artists.add_item_to_library(
        Artist(
            item_id="0",
            provider="library",
            name="Sigur Rós",
            provider_mappings={
                ProviderMapping(
                    item_id="artist", provider_domain="test", provider_instance="library"
                )
            },
        )
    )
    target = await mass.music.albums.add_item_to_library(
        Album(
            item_id="0",
            provider="library",
            name="( )",
            album_type=AlbumType.UNKNOWN,
            artists=UniqueList([artist]),
            provider_mappings={
                ProviderMapping(
                    item_id="qobuz-item", provider_domain="qobuz", provider_instance="qobuz_1"
                )
            },
        )
    )
    duplicate = await mass.music.albums.add_item_to_library(
        Album(
            item_id="0",
            provider="library",
            name="( )",
            album_type=AlbumType.ALBUM,
            artists=UniqueList([artist]),
            provider_mappings={
                ProviderMapping(
                    item_id="spotify-item",
                    provider_domain="spotify",
                    provider_instance="spotify_1",
                )
            },
        )
    )

    provider = Mock()
    provider.domain = "spotify"
    provider.instance_id = "spotify_1"
    provider.supported_features = {ProviderFeature.SEARCH}
    provider.supported_media_types = {MediaType.ALBUM}
    provider.is_streaming_provider = True

    search_result = Album(
        item_id="spotify-item",
        provider="spotify_1",
        name=target.name,
        artists=UniqueList([artist]),
        provider_mappings={
            ProviderMapping(
                item_id="spotify-item", provider_domain="spotify", provider_instance="spotify_1"
            )
        },
    )

    # both providers must be "available" for the match to be considered, and for
    # add_provider_mappings' subsequent uniqueness check to see qobuz_1's own mapping
    await set_global_cache_values({"available_providers": {"qobuz_1", "spotify_1"}})

    with (
        patch.object(mass.music.albums, "search", AsyncMock(return_value=[search_result])),
        patch.object(mass.music.albums, "get_provider_item", AsyncMock(return_value=search_result)),
        patch.object(type(mass.music), "providers", new_callable=PropertyMock) as providers_mock,
    ):
        providers_mock.return_value = [provider]
        await mass.music.albums.match_providers(target)

    # the duplicate row is gone: its mapping was transferred, not recreated
    with pytest.raises(MediaNotFoundError):
        await mass.music.albums.get_library_item(duplicate.item_id)
    merged = await mass.music.albums.get_library_item(target.item_id)
    assert {m.provider_instance for m in merged.provider_mappings} == {"qobuz_1", "spotify_1"}


# ---------------------------------------------------------------------------
# track-fingerprint resolution
# ---------------------------------------------------------------------------


async def test_ambiguous_albums_resolve_via_track_fingerprints() -> None:
    """The 14-track remaster vs deluxe-remaster case matches once tracklists agree."""
    musicbrainz = _mb()
    base = _library_album(version="2022 Remaster")
    sparse = _album("s1", "spotify_1", version="Deluxe 2022 Remaster")
    full = _album("s1", "spotify_1", version="Deluxe 2022 Remaster")
    with _harness(
        search_results=[sparse],
        provider_items={"s1": full},
        provider_album_tracks={"base-prov": _tracklist(14), "s1": _tracklist(14)},
        musicbrainz=musicbrainz,
    ) as harness:
        matches = await harness.match(base)

    assert [mapping.item_id for mapping in matches] == ["s1"]
    # base tracklist comes from the existing provider mapping, candidate from the match target
    assert harness.album_track_calls() == ["base-prov", "s1"]
    # a decisive fingerprint match must not fall through to MusicBrainz
    musicbrainz.get_releases_by_barcode.assert_not_awaited()


async def test_different_track_counts_do_not_map() -> None:
    """A complete 8-track album and a 14-track edition are never merged by fingerprints."""
    base = _library_album(version="2022 Remaster")
    sparse = _album("s1", "spotify_1", version="Deluxe 2022 Remaster")
    full = _album("s1", "spotify_1", version="Deluxe 2022 Remaster")
    with _harness(
        search_results=[sparse],
        provider_items={"s1": full},
        provider_album_tracks={"base-prov": _tracklist(8), "s1": _tracklist(14)},
    ) as harness:
        assert await harness.match(base) == []


async def test_conflicting_isrc_fingerprints_do_not_map() -> None:
    """Same-length tracklists with conflicting ISRCs are a different recording."""
    base = _library_album(version="2022 Remaster")
    sparse = _album("s1", "spotify_1", version="Deluxe 2022 Remaster")
    full = _album("s1", "spotify_1", version="Deluxe 2022 Remaster")
    with _harness(
        search_results=[sparse],
        provider_items={"s1": full},
        provider_album_tracks={
            "base-prov": _tracklist(14, isrc_prefix="USRC17607"),
            "s1": _tracklist(14, isrc_prefix="USRC28718"),
        },
    ) as harness:
        assert await harness.match(base) == []


async def test_base_tracks_fetched_once_across_candidates() -> None:
    """The base tracklist is fetched once even when several candidates need it."""
    base = _library_album(version="2022 Remaster")
    search_results = [
        _album(f"s{index}", "spotify_1", version="Deluxe 2022 Remaster") for index in range(1, 4)
    ]
    provider_items = {album.item_id: album for album in search_results}
    with _harness(
        search_results=search_results,
        provider_items=provider_items,
        # every candidate stays ambiguous (no tracks to compare against)
        provider_album_tracks={"base-prov": _tracklist(14)},
    ) as harness:
        await harness.match(base)

    # the base mapping is only fetched once, regardless of the number of candidates
    assert harness.album_track_calls().count("base-prov") == 1


async def test_base_tracks_use_first_trustworthy_loaded_mapping() -> None:
    """Base resolution deterministically skips unloaded/untrustworthy mappings."""
    base = _library_album(
        version="2022 Remaster",
        mappings=[
            ProviderMapping(item_id="a", provider_domain="aaa", provider_instance="aaa_1"),
            ProviderMapping(item_id="b", provider_domain="bbb", provider_instance="bbb_1"),
            ProviderMapping(item_id="c", provider_domain="ccc", provider_instance="ccc_1"),
        ],
    )
    sparse = _album("s1", "spotify_1", version="Deluxe 2022 Remaster")
    full = _album("s1", "spotify_1", version="Deluxe 2022 Remaster")
    with _harness(
        search_results=[sparse],
        provider_items={"s1": full},
        provider_album_tracks={
            # "a" is on an unloaded instance and must never be fetched
            "a": _tracklist(14),
            # "b" is loaded but its positions are untrustworthy (no disc numbers)
            "b": _tracklist(14, disc_number=0),
            "c": _tracklist(14),
            "s1": _tracklist(14),
        },
        loaded_instances=("bbb_1", "ccc_1", "tidal_1"),
    ) as harness:
        matches = await harness.match(base)

    assert [mapping.item_id for mapping in matches] == ["s1"]
    # unloaded "a" skipped before any fetch; "b" fetched but rejected; "c" used
    assert harness.album_track_calls() == ["b", "c", "s1"]


async def test_base_mapping_not_found_is_skipped() -> None:
    """A base mapping whose tracklist lookup 404s is skipped for the next mapping."""
    base = _library_album(
        version="2022 Remaster",
        mappings=[
            ProviderMapping(item_id="gone", provider_domain="aaa", provider_instance="aaa_1"),
            ProviderMapping(item_id="ok", provider_domain="bbb", provider_instance="bbb_1"),
        ],
    )
    sparse = _album("s1", "spotify_1", version="Deluxe 2022 Remaster")
    full = _album("s1", "spotify_1", version="Deluxe 2022 Remaster")
    with _harness(
        search_results=[sparse],
        provider_items={"s1": full},
        provider_album_tracks={
            "gone": MediaNotFoundError("gone"),
            "ok": _tracklist(14),
            "s1": _tracklist(14),
        },
        loaded_instances=("aaa_1", "bbb_1"),
    ) as harness:
        matches = await harness.match(base)

    assert [mapping.item_id for mapping in matches] == ["s1"]
    assert harness.album_track_calls() == ["gone", "ok", "s1"]


async def test_base_mapping_transient_error_is_skipped() -> None:
    """A transient base tracklist failure skips to the next mapping."""
    base = _library_album(
        version="2022 Remaster",
        mappings=[
            ProviderMapping(item_id="flaky", provider_domain="aaa", provider_instance="aaa_1"),
            ProviderMapping(item_id="ok", provider_domain="bbb", provider_instance="bbb_1"),
        ],
    )
    sparse = _album("s1", "spotify_1", version="Deluxe 2022 Remaster")
    full = _album("s1", "spotify_1", version="Deluxe 2022 Remaster")
    with _harness(
        search_results=[sparse],
        provider_items={"s1": full},
        provider_album_tracks={
            "flaky": RetriesExhausted("flaky"),
            "ok": _tracklist(14),
            "s1": _tracklist(14),
        },
        loaded_instances=("aaa_1", "bbb_1"),
    ) as harness:
        matches = await harness.match(base)

    assert [mapping.item_id for mapping in matches] == ["s1"]
    assert harness.album_track_calls() == ["flaky", "ok", "s1"]


async def test_base_mapping_skipped_when_exact_instance_not_loaded() -> None:
    """A mapping whose exact instance is not loaded is skipped, never a same-domain fallback."""
    base = _library_album(
        version="2022 Remaster",
        mappings=[
            ProviderMapping(item_id="wrong", provider_domain="aaa", provider_instance="aaa_1"),
            ProviderMapping(item_id="ok", provider_domain="bbb", provider_instance="bbb_1"),
        ],
    )
    sparse = _album("s1", "spotify_1", version="Deluxe 2022 Remaster")
    full = _album("s1", "spotify_1", version="Deluxe 2022 Remaster")
    with _harness(
        search_results=[sparse],
        provider_items={"s1": full},
        provider_album_tracks={"wrong": _tracklist(14), "ok": _tracklist(14), "s1": _tracklist(14)},
        loaded_instances=("bbb_1",),
        # aaa_1 resolves (same-domain fallback) to a different instance, so it must be skipped
        provider_registry={"aaa_1": _loaded_provider("other_1")},
    ) as harness:
        matches = await harness.match(base)

    assert [mapping.item_id for mapping in matches] == ["s1"]
    # "wrong" is never fetched because its exact instance isn't the one that resolved
    assert harness.album_track_calls() == ["ok", "s1"]


async def test_candidate_tracklist_not_found_falls_through_to_musicbrainz() -> None:
    """A candidate tracklist that 404s is treated as absent so MusicBrainz can decide."""
    musicbrainz = _mb(
        **{
            BASE_BARCODE: [_mb_release("rel-1", "rg-1")],
            OTHER_BARCODE: [_mb_release("rel-2", "rg-2")],
        }
    )
    base = _library_album(version="2022 Remaster", barcodes=[BASE_BARCODE])
    sparse = _album("s1", "spotify_1", version="Deluxe 2022 Remaster", barcodes=[OTHER_BARCODE])
    full = _album("s1", "spotify_1", version="Deluxe 2022 Remaster", barcodes=[OTHER_BARCODE])
    with _harness(
        search_results=[sparse],
        provider_items={"s1": full},
        provider_album_tracks={"base-prov": _tracklist(14), "s1": MediaNotFoundError("s1")},
        musicbrainz=musicbrainz,
    ) as harness:
        matches = await harness.match(base)

    # MusicBrainz was consulted despite the tracklist failure and its verdict
    # (disjoint release groups) was applied
    assert matches == []
    musicbrainz.get_releases_by_barcode.assert_awaited()


async def test_candidate_tracklist_transient_error_falls_through_to_musicbrainz() -> None:
    """A transient candidate tracklist failure is treated as absent so MusicBrainz can decide."""
    musicbrainz = _mb(
        **{
            BASE_BARCODE: [_mb_release("rel-1", "rg-1")],
            OTHER_BARCODE: [_mb_release("rel-2", "rg-2")],
        }
    )
    base = _library_album(version="2022 Remaster", barcodes=[BASE_BARCODE])
    sparse = _album("s1", "spotify_1", version="Deluxe 2022 Remaster", barcodes=[OTHER_BARCODE])
    full = _album("s1", "spotify_1", version="Deluxe 2022 Remaster", barcodes=[OTHER_BARCODE])
    with _harness(
        search_results=[sparse],
        provider_items={"s1": full},
        provider_album_tracks={"base-prov": _tracklist(14), "s1": TimeoutError()},
        musicbrainz=musicbrainz,
    ) as harness:
        matches = await harness.match(base)

    # MusicBrainz was consulted despite the tracklist failure and its verdict
    # (disjoint release groups) was applied
    assert matches == []
    musicbrainz.get_releases_by_barcode.assert_awaited()


async def test_candidate_tracklist_uses_matched_provider_not_same_domain_fallback() -> None:
    """The candidate tracklist is fetched from the matched provider, never a same-domain fallback."""
    # a second instance of the candidate's domain is registered in the loaded-provider
    # registry; re-resolving the candidate through it would fingerprint against the wrong
    # account and reject the correct match
    fallback = _loaded_provider("spotify_other")
    fallback.get_album_tracks = AsyncMock(return_value=_tracklist(14, isrc_prefix="USRC28718"))
    base = _library_album(version="2022 Remaster")
    sparse = _album("s1", "spotify_1", version="Deluxe 2022 Remaster")
    full = _album("s1", "spotify_1", version="Deluxe 2022 Remaster")
    with _harness(
        search_results=[sparse],
        provider_items={"s1": full},
        provider_album_tracks={"base-prov": _tracklist(14)},
        provider_registry={"spotify_1": fallback},
    ) as harness:
        # the matched provider itself returns the correct, agreeing tracklist
        harness.provider.get_album_tracks = AsyncMock(return_value=_tracklist(14))
        matches = await harness.match(base)

    assert [mapping.item_id for mapping in matches] == ["s1"]
    harness.provider.get_album_tracks.assert_awaited_once_with("s1")
    # the same-domain fallback is never consulted and the candidate domain is never re-resolved
    fallback.get_album_tracks.assert_not_awaited()
    assert all(call.args[0] != "spotify_1" for call in harness.get_provider.call_args_list)


# ---------------------------------------------------------------------------
# MusicBrainz last-resort evidence
# ---------------------------------------------------------------------------


@contextmanager
def _mb_harness(
    musicbrainz: Mock | None,
    *,
    base_barcodes: Sequence[str] = (BASE_BARCODE,),
    compare_barcodes: Sequence[str] = (OTHER_BARCODE,),
) -> Iterator[tuple[_Harness, Album]]:
    """Yield a harness plus base album whose only candidate is ambiguous past fingerprints."""
    base = _library_album(version="2022 Remaster", barcodes=base_barcodes)
    sparse = _album("s1", "spotify_1", version="Deluxe 2022 Remaster", barcodes=compare_barcodes)
    full = _album("s1", "spotify_1", version="Deluxe 2022 Remaster", barcodes=compare_barcodes)
    with _harness(
        search_results=[sparse],
        provider_items={"s1": full},
        # base tracklist present but candidate has none: fingerprint stays inconclusive
        provider_album_tracks={"base-prov": _tracklist(14), "s1": []},
        musicbrainz=musicbrainz,
    ) as harness:
        yield harness, base


async def test_shared_barcode_resolves_ambiguity_without_musicbrainz() -> None:
    """A shared barcode resolves an ambiguous edition wording without any lookups."""
    musicbrainz = _mb()
    with _mb_harness(musicbrainz, compare_barcodes=(BASE_BARCODE,)) as (harness, base):
        matches = await harness.match(base)

    assert [mapping.item_id for mapping in matches] == ["s1"]
    musicbrainz.get_releases_by_barcode.assert_not_awaited()


async def test_musicbrainz_multiple_releases_per_barcode_abstains() -> None:
    """A barcode resolving to several releases is ambiguous and must not match."""
    musicbrainz = _mb(
        **{
            BASE_BARCODE: [_mb_release("rel-1", "rg-1"), _mb_release("rel-2", "rg-1")],
            OTHER_BARCODE: [_mb_release("rel-3", "rg-1")],
        }
    )
    with _mb_harness(musicbrainz) as (harness, base):
        assert await harness.match(base) == []


async def test_musicbrainz_multiple_barcodes_are_all_considered() -> None:
    """Every canonical barcode on each album is used, not just the first."""
    musicbrainz = _mb(
        **{
            BASE_BARCODE: [_mb_release("rel-1", "rg-1")],
            THIRD_BARCODE: [_mb_release("rel-9", "rg-9")],
            OTHER_BARCODE: [_mb_release("rel-2", "rg-9")],
        }
    )
    with _mb_harness(
        musicbrainz, base_barcodes=(BASE_BARCODE, THIRD_BARCODE), compare_barcodes=(OTHER_BARCODE,)
    ) as (harness, base):
        assert await harness.match(base) == []
    queried = {call.args[0] for call in musicbrainz.get_releases_by_barcode.await_args_list}
    assert queried == {BASE_BARCODE, OTHER_BARCODE, THIRD_BARCODE}


async def test_musicbrainz_shared_release_group_alone_does_not_match() -> None:
    """Different specific releases in one release group must not identify an edition."""
    musicbrainz = _mb(
        **{
            BASE_BARCODE: [_mb_release("rel-1", "rg-9")],
            OTHER_BARCODE: [_mb_release("rel-2", "rg-9")],
        }
    )
    with _mb_harness(musicbrainz, compare_barcodes=(OTHER_BARCODE,)) as (harness, base):
        assert await harness.match(base) == []


async def test_musicbrainz_disjoint_release_groups_do_not_match() -> None:
    """Barcodes in entirely different release groups are negative evidence."""
    musicbrainz = _mb(
        **{
            BASE_BARCODE: [_mb_release("rel-1", "rg-1")],
            OTHER_BARCODE: [_mb_release("rel-2", "rg-2")],
        }
    )
    with _mb_harness(musicbrainz, compare_barcodes=(OTHER_BARCODE,)) as (harness, base):
        assert await harness.match(base) == []


async def test_musicbrainz_unresolved_barcode_abstains() -> None:
    """A barcode MusicBrainz cannot resolve abstains instead of guessing."""
    with _mb_harness(_mb()) as (harness, base):
        assert await harness.match(base) == []


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError(),
        aiohttp.ClientConnectionError("connection reset"),
        # MusicBrainz has no account to fail, so even an untranslated HTTP status error
        # only costs the optional evidence
        aiohttp.ClientResponseError(Mock(), (), status=500, message="Internal Server Error"),
    ],
)
async def test_musicbrainz_transport_error_abstains(error: Exception) -> None:
    """A MusicBrainz outage abstains rather than aborting the whole match."""
    musicbrainz = Mock()
    musicbrainz.get_releases_by_barcode = AsyncMock(side_effect=error)
    with _mb_harness(musicbrainz) as (harness, base):
        assert await harness.match(base) == []


async def test_musicbrainz_skipped_without_a_configured_provider() -> None:
    """With no MusicBrainz provider configured the match simply abstains."""
    with _mb_harness(None) as (harness, base):
        assert await harness.match(base) == []


def _mb_evidence_ctrl(musicbrainz: Mock) -> AlbumsController:
    """Return a bare controller wired to a mock MusicBrainz provider."""
    mass = Mock()
    mass.metadata.musicbrainz = musicbrainz
    mass.get_provider = Mock(return_value=None)
    ctrl = AlbumsController.__new__(AlbumsController)
    ctrl.logger = logging.getLogger("test.albums.mb")
    ctrl.mass = mass
    return ctrl


async def test_musicbrainz_evidence_shared_single_release_matches() -> None:
    """A shared barcode resolving to exactly one specific release is positive evidence."""
    musicbrainz = _mb(**{BASE_BARCODE: [_mb_release("rel-1", "rg-1")]})
    ctrl = _mb_evidence_ctrl(musicbrainz)
    base = _library_album(barcodes=(BASE_BARCODE,))
    compare = _album("s1", "spotify_1", barcodes=(BASE_BARCODE,))

    assert await ctrl._musicbrainz_album_evidence(base, compare) == AlbumMatchEvidence.MATCH


async def test_musicbrainz_evidence_ambiguous_barcode_is_not_release_identity() -> None:
    """A shared barcode resolving to several releases never identifies a specific release."""
    musicbrainz = _mb(
        **{BASE_BARCODE: [_mb_release("rel-1", "rg-1"), _mb_release("rel-2", "rg-1")]}
    )
    ctrl = _mb_evidence_ctrl(musicbrainz)
    base = _library_album(barcodes=(BASE_BARCODE,))
    compare = _album("s1", "spotify_1", barcodes=(BASE_BARCODE,))

    assert await ctrl._musicbrainz_album_evidence(base, compare) == AlbumMatchEvidence.INSUFFICIENT


async def test_musicbrainz_evidence_all_resolved_disjoint_groups_reject() -> None:
    """Disjoint release groups are negative evidence when every barcode resolved."""
    musicbrainz = _mb(
        **{
            BASE_BARCODE: [_mb_release("rel-1", "rg-1")],
            OTHER_BARCODE: [_mb_release("rel-2", "rg-2")],
        }
    )
    ctrl = _mb_evidence_ctrl(musicbrainz)
    base = _library_album(barcodes=(BASE_BARCODE,))
    compare = _album("s1", "spotify_1", barcodes=(OTHER_BARCODE,))

    assert await ctrl._musicbrainz_album_evidence(base, compare) == AlbumMatchEvidence.NO_MATCH


async def test_musicbrainz_evidence_unresolved_barcode_blocks_disjoint_rejection() -> None:
    """An unresolved barcode leaves the group sets incomplete, so it cannot reject."""
    musicbrainz = _mb(
        **{
            # BASE_BARCODE stays unresolved ([]); THIRD_BARCODE resolves to a distinct group
            THIRD_BARCODE: [_mb_release("rel-1", "rg-1")],
            OTHER_BARCODE: [_mb_release("rel-2", "rg-2")],
        }
    )
    ctrl = _mb_evidence_ctrl(musicbrainz)
    base = _library_album(barcodes=(BASE_BARCODE, THIRD_BARCODE))
    compare = _album("s1", "spotify_1", barcodes=(OTHER_BARCODE,))

    assert await ctrl._musicbrainz_album_evidence(base, compare) == AlbumMatchEvidence.INSUFFICIENT


# ---------------------------------------------------------------------------
# library insert path
# ---------------------------------------------------------------------------


@dataclass
class _InsertHarness:
    """A controller under test on the library insert path, with its IO boundaries mocked."""

    ctrl: AlbumsController
    get_provider: Mock
    get_provider_album_tracks: AsyncMock
    get_library_items_by_query: AsyncMock

    def album_track_calls(self) -> list[str]:
        """Return the album item ids passed to each provider album-track lookup."""
        return [call.args[0] for call in self.get_provider_album_tracks.await_args_list]


def _library_candidate(
    *, version: str = "", year: int | None = 2022, barcodes: Sequence[str] = ()
) -> Album:
    """Build the existing library album a provider album is compared against."""
    return _album(
        "1", "library", version=version, year=year, barcodes=barcodes, mappings=[BASE_MAPPING]
    )


@contextmanager
def _insert_harness(
    *,
    candidates: Sequence[Album],
    provider_album_tracks: dict[str, list[Track] | Exception] | None = None,
    musicbrainz: Mock | None = None,
    incoming_instance: str = "spotify_1",
) -> Iterator[_InsertHarness]:
    """
    Yield an AlbumsController whose library lookups return the given name candidates.

    :param candidates: Library albums returned by the normalized-name lookup.
    :param provider_album_tracks: Provider album tracks (or an error to raise) keyed by
        album item id, for both the candidate and the base album's mappings.
    :param musicbrainz: Optional mock MusicBrainz provider.
    :param incoming_instance: Instance id the incoming album's provider reports as its own;
        a value other than "spotify_1" stands in for a same-domain fallback.
    """
    album_tracks = provider_album_tracks or {}

    async def _album_tracks(item_id: str, *_rest: object) -> list[Track]:
        result = album_tracks.get(item_id, [])
        if isinstance(result, Exception):
            raise result
        return list(result)

    # a single recorder backs both the base mapping lookup (_get_provider_album_tracks)
    # and the candidate lookup (provider.get_album_tracks), so their calls stay ordered
    get_provider_album_tracks = AsyncMock(side_effect=_album_tracks)
    get_library_items_by_query = AsyncMock(return_value=list(candidates))
    incoming_provider = _loaded_provider(incoming_instance)
    incoming_provider.get_album_tracks = get_provider_album_tracks
    registry = {"tidal_1": _loaded_provider("tidal_1"), "spotify_1": incoming_provider}

    def _get_provider(instance: str, **_kwargs: object) -> object:
        return registry.get(instance)

    mass = Mock()
    mass.metadata.musicbrainz = musicbrainz
    mass.get_provider = Mock(side_effect=_get_provider)
    ctrl = AlbumsController.__new__(AlbumsController)
    ctrl.logger = logging.getLogger("test.albums.insert")
    ctrl.mass = mass
    ctrl.db_table = "albums"
    with patch.multiple(
        ctrl,
        get_library_item_by_prov_id=AsyncMock(return_value=None),
        get_library_item_by_prov_mappings=AsyncMock(return_value=None),
        get_library_items_by_external_id=AsyncMock(return_value=[]),
        get_library_items_by_query=get_library_items_by_query,
        _get_provider_album_tracks=get_provider_album_tracks,
        # the insert path resolves an album from the library, it never searches a provider
        search=AsyncMock(side_effect=AssertionError("search during insert")),
        get_provider_item=AsyncMock(side_effect=AssertionError("provider fetch during insert")),
    ):
        yield _InsertHarness(
            ctrl, mass.get_provider, get_provider_album_tracks, get_library_items_by_query
        )


async def test_insert_match_is_io_free_without_candidates() -> None:
    """An album with no same-name library candidate never reaches a provider."""
    with _insert_harness(candidates=[]) as harness:
        item = _album("a1", "spotify_1", barcodes=[BASE_BARCODE])

        assert await harness.ctrl._get_library_item_by_match(item) is None

    harness.get_provider.assert_not_called()
    assert harness.album_track_calls() == []


async def test_insert_match_looks_up_the_retail_suffix_spellings() -> None:
    """An album is sought under its plain title and every spelled-out retail suffix."""

    async def searched_names(harness: _InsertHarness, name: str) -> list[str]:
        assert (
            await harness.ctrl._get_library_item_by_match(_album("a1", "spotify_1", name=name))
            is None
        )
        params = harness.get_library_items_by_query.await_args_list[-1].kwargs["extra_query_params"]
        return list(params["search_names"])

    expected = ["stargazing", "stargazingep", "stargazingsingle"]
    with _insert_harness(candidates=[]) as harness:
        assert await searched_names(harness, "Stargazing") == expected
        for spelling in RETAIL_SUFFIX_NAMES:
            assert await searched_names(harness, spelling) == expected, spelling


@pytest.mark.parametrize("suffixed_name", RETAIL_SUFFIX_NAMES)
async def test_insert_match_links_a_spelled_out_retail_suffix_to_the_plain_title(
    mass: MusicAssistant, suffixed_name: str
) -> None:
    """A title naming the format joins the existing plain-title row instead of duplicating it."""
    artist = await mass.music.artists.add_item_to_library(
        Artist(
            item_id="0",
            provider="library",
            name="Kygo",
            provider_mappings={
                ProviderMapping(
                    item_id="artist", provider_domain="spotify", provider_instance="spotify_1"
                )
            },
        )
    )
    plain = await mass.music.albums.add_item_to_library(
        Album(
            item_id="0",
            provider="library",
            name="Stargazing",
            artists=UniqueList([artist]),
            provider_mappings={
                ProviderMapping(
                    item_id="plain", provider_domain="spotify", provider_instance="spotify_1"
                )
            },
        )
    )
    suffixed = await mass.music.albums.add_item_to_library(
        Album(
            item_id="suffixed",
            provider="apple_music_1",
            name=suffixed_name,
            artists=UniqueList([artist]),
            provider_mappings={
                ProviderMapping(
                    item_id="suffixed",
                    provider_domain="apple_music",
                    provider_instance="apple_music_1",
                )
            },
        )
    )

    assert suffixed.item_id == plain.item_id


async def test_insert_match_keeps_an_ep_and_a_single_of_the_same_name_apart(
    mass: MusicAssistant,
) -> None:
    """An EP and a single sharing a base title are separate releases, not one library row."""
    artist = await mass.music.artists.add_item_to_library(
        Artist(
            item_id="0",
            provider="library",
            name="Kygo",
            provider_mappings={
                ProviderMapping(
                    item_id="artist", provider_domain="spotify", provider_instance="spotify_1"
                )
            },
        )
    )

    async def add(name: str, instance: str) -> Album:
        return await mass.music.albums.add_item_to_library(
            Album(
                item_id=f"{instance}-item",
                provider=instance,
                name=name,
                artists=UniqueList([artist]),
                provider_mappings={
                    ProviderMapping(
                        item_id=f"{instance}-item",
                        provider_domain=instance.rsplit("_", 1)[0],
                        provider_instance=instance,
                    )
                },
            )
        )

    ep = await add("Stargazing - EP", "apple_music_1")
    single = await add("Stargazing - Single", "tidal_1")
    assert ep.item_id != single.item_id

    # the plain spelling still joins one of them rather than becoming a third row
    plain = await add("Stargazing", "spotify_1")
    assert plain.item_id in {ep.item_id, single.item_id}


async def test_insert_match_does_not_escalate_an_unambiguous_candidate() -> None:
    """A candidate the albums' own metadata already decides is never escalated."""
    # a recording-changing edition conflict is decisive on metadata alone
    with _insert_harness(candidates=[_library_candidate(version="Live")]) as harness:
        item = _album("a1", "spotify_1", version="Deluxe")

        assert await harness.ctrl._get_library_item_by_match(item) is None

    harness.get_provider.assert_not_called()
    assert harness.album_track_calls() == []


async def test_insert_match_escalates_ambiguous_candidate_to_existing_album() -> None:
    """An ambiguous edition with a matching tracklist is linked, not inserted again."""
    with _insert_harness(
        candidates=[_library_candidate()],
        # year drift alone is ambiguous; identical tracklists resolve it
        provider_album_tracks={"base-prov": _tracklist(10), "a1": _tracklist(10)},
    ) as harness:
        item = _album("a1", "spotify_1", year=2023)

        assert await harness.ctrl._get_library_item_by_match(item) == 1

    assert harness.album_track_calls() == ["base-prov", "a1"]


async def test_insert_match_keeps_ambiguous_candidate_with_conflicting_tracklist() -> None:
    """An ambiguous edition whose tracklist conflicts stays a separate library album."""
    with _insert_harness(
        candidates=[_library_candidate()],
        provider_album_tracks={"base-prov": _tracklist(10), "a1": _tracklist(14)},
    ) as harness:
        item = _album("a1", "spotify_1", year=2023)

        assert await harness.ctrl._get_library_item_by_match(item) is None

    # the tracklists must have been the thing that rejected it, not a skipped escalation
    assert harness.album_track_calls() == ["base-prov", "a1"]


async def test_insert_match_escalates_each_candidate_against_its_own_tracklist() -> None:
    """Every ambiguous candidate is fingerprinted against its own base tracklist."""
    first = _library_candidate()
    first.item_id = "7"
    first.provider_mappings = {
        ProviderMapping(item_id="other-prov", provider_domain="tidal", provider_instance="tidal_1")
    }
    with _insert_harness(
        candidates=[first, _library_candidate()],
        # only the second candidate shares the incoming tracklist
        provider_album_tracks={
            "other-prov": _tracklist(14),
            "base-prov": _tracklist(10),
            "a1": _tracklist(10),
        },
    ) as harness:
        item = _album("a1", "spotify_1", year=2023)

        assert await harness.ctrl._get_library_item_by_match(item) == 1

    assert harness.album_track_calls() == ["other-prov", "a1", "base-prov", "a1"]


async def test_insert_match_falls_through_to_musicbrainz_on_transient_error() -> None:
    """A tracklist that is temporarily unavailable leaves the decision to MusicBrainz."""
    with _insert_harness(
        candidates=[_library_candidate(barcodes=(BASE_BARCODE,))],
        provider_album_tracks={"base-prov": RetriesExhausted("provider unreachable")},
        musicbrainz=_mb(
            **{
                BASE_BARCODE: [_mb_release("rel-1", "rg-1")],
                OTHER_BARCODE: [_mb_release("rel-1", "rg-1")],
            }
        ),
    ) as harness:
        item = _album("a1", "spotify_1", year=2023, barcodes=(OTHER_BARCODE,))

        assert await harness.ctrl._get_library_item_by_match(item) == 1


async def test_insert_match_abstains_when_musicbrainz_is_not_loaded() -> None:
    """Without MusicBrainz an unresolved album is added rather than guessed."""
    with _insert_harness(candidates=[_library_candidate(barcodes=(BASE_BARCODE,))]) as harness:
        item = _album("a1", "spotify_1", year=2023, barcodes=(OTHER_BARCODE,))

        assert await harness.ctrl._get_library_item_by_match(item) is None


async def test_insert_match_escalates_to_musicbrainz_when_tracklists_are_absent() -> None:
    """With no usable tracklist, a shared MusicBrainz release still links the album."""
    with _insert_harness(
        # no tracklist is available on either side, so only MusicBrainz can decide
        candidates=[_library_candidate(barcodes=(BASE_BARCODE,))],
        musicbrainz=_mb(
            **{
                BASE_BARCODE: [_mb_release("rel-1", "rg-1")],
                OTHER_BARCODE: [_mb_release("rel-1", "rg-1")],
            }
        ),
    ) as harness:
        item = _album("a1", "spotify_1", year=2023, barcodes=(OTHER_BARCODE,))

        assert await harness.ctrl._get_library_item_by_match(item) == 1


async def test_insert_match_skips_escalation_when_exact_instance_not_loaded() -> None:
    """A same-domain fallback is never fingerprinted as the incoming album's provider."""
    with _insert_harness(
        candidates=[_library_candidate()],
        provider_album_tracks={"base-prov": _tracklist(10), "a1": _tracklist(10)},
        # the loaded instance reports a different id: a second account of the same domain
        incoming_instance="spotify_2",
    ) as harness:
        item = _album("a1", "spotify_1", year=2023)

        assert await harness.ctrl._get_library_item_by_match(item) is None

    assert harness.album_track_calls() == []
