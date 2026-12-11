"""TheAudioDB's lookups through the provider proxy, as the TheAudioDB provider sends them."""

from __future__ import annotations

import dataclasses
from functools import partial
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import pytest
from aiohttp.test_utils import TestServer
from music_assistant_models.enums import ExternalID
from music_assistant_models.media_items import Album, Artist, ProviderMapping, Track

from music_assistant.controllers.provider_proxy import routes
from music_assistant.controllers.provider_proxy.constants import PROXY_URL_ENV
from music_assistant.controllers.provider_proxy.controller import ProxyBudgetUsedUpError
from music_assistant.helpers.throttle_retry import RequestPriority, Throttler, request_priority
from music_assistant.providers import theaudiodb
from music_assistant.providers.theaudiodb import SUPPORTED_FEATURES, AudioDbMetadataProvider
from music_assistant.testing import full_mass_context

from .conftest import BUDGET_429, Answer, FakeProvider, make_route

if TYPE_CHECKING:
    import pathlib

    import aiohttp

    from .conftest import Rig

THEAUDIODB_ROUTE = next(route for route in routes.ROUTES if route.key == "theaudiodb")
APP_KEY = "app-key"
ARTIST_MBID = "056e4f3e-d505-4dad-8ec1-d04f521cbb56"


@pytest.fixture
async def tadb(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """Return the registered rig with the TheAudioDB route, and TheAudioDB's API at its provider."""
    await rig.register()
    rig.route = dataclasses.replace(THEAUDIODB_ROUTE, hosts=rig.route.hosts)
    monkeypatch.setattr(routes, "ROUTES", (rig.route,))
    monkeypatch.setattr(theaudiodb, "API_BASE_URL", str(rig.url("/api/v2/json")))
    monkeypatch.setattr(theaudiodb, "app_var", lambda _name: APP_KEY)
    return rig


async def test_lookup_goes_through_the_proxy_without_the_app_key(tadb: Rig) -> None:
    """The proxy answers an artist lookup by MusicBrainz id, and never sees MA's key."""
    rig = tadb
    await _make_provider(rig.mass.http_session).get_artist_metadata(_artist(ARTIST_MBID))
    [seen] = rig.proxy.requests
    assert seen.raw_path == f"/v1/theaudiodb/api/v2/json/lookup/artist_mb/{ARTIST_MBID}"
    assert not any(APP_KEY in value for value in seen.headers.values())
    assert rig.provider.requests == []


async def test_name_search_goes_through_the_proxy(tadb: Rig) -> None:
    """An album search by a plain name goes through the proxy."""
    rig = tadb
    await _make_provider(rig.mass.http_session).get_album_metadata(_album("Discovery"))
    [seen] = rig.proxy.requests
    assert seen.raw_path == "/v1/theaudiodb/api/v2/json/search/album/Discovery"
    assert rig.provider.requests == []


@pytest.mark.parametrize(
    ("item", "raw_path"),
    [
        (Album, "/api/v2/json/search/album/100%25%20Hits"),
        (Track, "/api/v2/json/search/track/Either%2FOr"),
    ],
)
async def test_name_search_with_an_encoded_character_goes_direct(
    tadb: Rig, item: type[Album | Track], raw_path: str
) -> None:
    """A search for a name with a "%" or "/" goes directly, and the route keeps its proxy."""
    rig = tadb
    provider = _make_provider(rig.mass.http_session)
    if item is Album:
        await provider.get_album_metadata(_album("100% Hits"))
    else:
        await provider.get_track_metadata(_track("Either/Or"))
    [direct] = rig.provider.requests
    assert direct.raw_path == raw_path
    assert direct.headers["X-API-KEY"] == APP_KEY
    assert rig.proxy.requests == []
    assert rig.counters() == {}
    await provider.get_artist_metadata(_artist(ARTIST_MBID))
    assert len(rig.proxy.requests) == 1


async def test_used_up_budget_holds_back_lookups(tadb: Rig) -> None:
    """A used-up budget holds back lookups: their direct call spends MA's shared key."""
    rig = tadb
    provider = _make_provider(rig.mass.http_session)
    rig.proxy.answers.append(BUDGET_429)
    with request_priority(RequestPriority.LOW), pytest.raises(ProxyBudgetUsedUpError):
        await provider.get_artist_metadata(_artist(ARTIST_MBID))
    # a user request gets the wait too, and so does one while the proxy fails
    rig.proxy.default_answer = Answer(504, {}, {"message": "Gateway Timeout"})
    with pytest.raises(ProxyBudgetUsedUpError):
        await provider.get_album_metadata(_album("Discovery"))
    assert rig.provider.requests == []
    assert rig.counters() == {"budget_limited": 2}


async def test_switched_off_lookup_goes_direct_with_the_app_key(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a proxy address a lookup goes directly to TheAudioDB, with MA's key."""
    monkeypatch.delenv(PROXY_URL_ENV, raising=False)
    monkeypatch.setattr(theaudiodb, "app_var", lambda _name: APP_KEY)
    fake_tadb = FakeProvider()
    async with TestServer(fake_tadb.app) as server:
        route = dataclasses.replace(THEAUDIODB_ROUTE, hosts=make_route(server).hosts)
        monkeypatch.setattr(routes, "ROUTES", (route,))
        monkeypatch.setattr(theaudiodb, "API_BASE_URL", str(server.make_url("/api/v2/json")))
        async with full_mass_context(tmp_path) as mass:
            await _make_provider(mass.http_session).get_artist_metadata(_artist(ARTIST_MBID))
    [direct] = fake_tadb.requests
    assert direct.raw_path == f"/api/v2/json/lookup/artist_mb/{ARTIST_MBID}"
    assert direct.headers["X-API-KEY"] == APP_KEY


def _make_provider(http_session: aiohttp.ClientSession) -> AudioDbMetadataProvider:
    """
    Return a TheAudioDB provider with every lookup enabled, without its persistent cache.

    :param http_session: The shared http session the provider sends its requests through.
    """
    mass = MagicMock()
    mass.http_session = http_session
    manifest = MagicMock()
    manifest.domain = "theaudiodb"
    config = MagicMock()
    config.get_value.side_effect = lambda key: "GLOBAL" if key == "log_level" else True
    provider = AudioDbMetadataProvider(mass, manifest, config, SUPPORTED_FEATURES)
    provider.throttler = Throttler(rate_limit=100, period=1)
    get_data = cast("Any", AudioDbMetadataProvider._get_data).__wrapped__
    provider._get_data = partial(get_data, provider)  # type: ignore[method-assign]
    return provider


def _artist(mbid: str) -> Artist:
    """Return a library artist with its MusicBrainz id."""
    return Artist(
        item_id="1",
        provider="library",
        name="Daft Punk",
        external_ids={(ExternalID.MB_ARTIST, mbid)},
        provider_mappings=_mappings(),
    )


def _album(name: str) -> Album:
    """Return a library album without a MusicBrainz id, which TheAudioDB searches by name."""
    return Album(item_id="1", provider="library", name=name, provider_mappings=_mappings())


def _track(name: str) -> Track:
    """Return a library track without a MusicBrainz id, which TheAudioDB searches by name."""
    return Track(item_id="1", provider="library", name=name, provider_mappings=_mappings())


def _mappings() -> set[ProviderMapping]:
    """Return a single library provider mapping."""
    return {ProviderMapping(item_id="1", provider_domain="test", provider_instance="test")}
