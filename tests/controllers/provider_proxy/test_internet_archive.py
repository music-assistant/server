"""Internet Archive's searches and metadata through the provider proxy, as the provider sends them."""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from aiohttp import hdrs
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import MediaNotFoundError, RetriesExhausted
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.provider_proxy import routes
from music_assistant.helpers.throttle_retry import RequestPriority, request_priority
from music_assistant.providers.internet_archive import SUPPORTED_FEATURES, helpers
from music_assistant.providers.internet_archive.provider import InternetArchiveProvider

from .conftest import BUDGET_429, DIRECT_BODY, PROXIED_BODY, Answer

if TYPE_CHECKING:
    import aiohttp

    from .conftest import Rig

ARCHIVE_ROUTE = next(route for route in routes.ROUTES if route.key == "archive")
IDENTIFIER = "art_of_war_librivox"
CHAPTER_FILE = "art_of_war_01-02_sun_tzu.mp3"


@pytest.fixture
async def archive(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """Return the registered rig with the Internet Archive route, and archive.org at its provider."""
    await rig.register()
    rig.route = dataclasses.replace(ARCHIVE_ROUTE, hosts=rig.route.hosts)
    monkeypatch.setattr(routes, "ROUTES", (rig.route,))
    monkeypatch.setattr(helpers, "IA_SEARCH_URL", str(rig.url("/advancedsearch.php")))
    monkeypatch.setattr(helpers, "IA_METADATA_URL", str(rig.url("/metadata")))
    monkeypatch.setattr(helpers, "IA_DOWNLOAD_URL", str(rig.url("/download")))
    return rig


async def test_search_goes_through_the_proxy(archive: Rig) -> None:
    """The proxy answers a search, with the query exactly as the provider encodes it."""
    rig = archive
    provider = _make_provider(rig.mass.http_session)
    search = await provider._search(query="creator:(sun tzu)", rows=16, sort="downloads desc")
    assert search == PROXIED_BODY
    [seen] = rig.proxy.requests
    assert seen.raw_path == (
        "/v1/archive/advancedsearch.php"
        "?output=json&rows=16&page=1&q=creator:(sun+tzu)&sort=downloads+desc"
    )
    assert rig.provider.requests == []


async def test_metadata_goes_through_the_proxy(archive: Rig) -> None:
    """The proxy answers the metadata of an item."""
    rig = archive
    assert await _make_provider(rig.mass.http_session)._get_metadata(IDENTIFIER) == PROXIED_BODY
    [seen] = rig.proxy.requests
    assert seen.raw_path == f"/v1/archive/metadata/{IDENTIFIER}"
    assert rig.provider.requests == []


async def test_audiobook_chapters_stream_directly(archive: Rig) -> None:
    """The chapters of an audiobook stream directly, though fetched without a Range header."""
    rig = archive
    provider = _make_provider(rig.mass.http_session)
    streamdetails = StreamDetails(
        provider="internet_archive",
        item_id=IDENTIFIER,
        audio_format=AudioFormat(content_type=ContentType.UNKNOWN),
        media_type=MediaType.AUDIOBOOK,
        stream_type=StreamType.CUSTOM,
        data={
            "chapters": [provider.client.get_download_url(IDENTIFIER, CHAPTER_FILE)],
            "chapters_data": [],
        },
    )
    assert [chunk async for chunk in provider.get_audio_stream(streamdetails)]
    [direct] = rig.provider.requests
    assert direct.raw_path == f"/download/{IDENTIFIER}/{CHAPTER_FILE}"
    assert hdrs.RANGE not in direct.headers
    assert rig.proxy.requests == []


async def test_used_up_budget_sends_user_requests_directly(archive: Rig) -> None:
    """A used-up budget sends a user's request directly, as it spends no key; background waits."""
    rig = archive
    provider = _make_provider(rig.mass.http_session)
    rig.proxy.answers.append(BUDGET_429)
    assert await provider._get_metadata(IDENTIFIER) == DIRECT_BODY
    with request_priority(RequestPriority.LOW), pytest.raises(RetriesExhausted):
        await provider._get_metadata(IDENTIFIER)
    assert len(rig.provider.requests) == 1
    assert rig.counters() == {"fallback_budget": 1, "budget_limited": 1}


async def test_relayed_not_found_raises_media_not_found(archive: Rig) -> None:
    """A 404 that archive.org answers through the proxy is an item it does not have."""
    rig = archive
    rig.proxy.answers.append(Answer(404, {"X-Cache": "MISS"}, {"error": "Upstream request failed"}))
    with pytest.raises(MediaNotFoundError):
        await _make_provider(rig.mass.http_session)._get_metadata("missing")
    assert rig.provider.requests == []


def _make_provider(http_session: aiohttp.ClientSession) -> InternetArchiveProvider:
    """
    Return an Internet Archive provider that sends its requests through a shared http session.

    :param http_session: The shared http session.
    """
    mass = MagicMock()
    mass.http_session = http_session
    manifest = MagicMock()
    manifest.domain = "internet_archive"
    config = MagicMock()
    config.instance_id = "internet_archive--test"
    config.get_value.side_effect = lambda key, default=None: (
        "GLOBAL" if key == "log_level" else default
    )
    return InternetArchiveProvider(mass, manifest, config, SUPPORTED_FEATURES)
