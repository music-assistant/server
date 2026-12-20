"""Tests for the requests the RadioBrowser provider sends to radio-browser.info."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientResponseError
from multidict import CIMultiDict
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import ProviderUnavailableError, RetriesExhausted
from radios import RadioBrowser, radio_browser

from music_assistant.helpers.throttle_retry import is_rate_limit_error
from music_assistant.providers.radiobrowser import SUPPORTED_FEATURES, RadioBrowserProvider
from tests.common import use_real_create_task

MIRROR = "de1.api.radio-browser.info"
STATION_UUID = "960e57c5-0601-11e8-ae97-52543be04c81"


@pytest.fixture(autouse=True)
def _mirror_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer the radios library's lookup of a mirror without DNS."""
    resolver = MagicMock()
    resolver.query = AsyncMock(return_value=[MagicMock(host=MIRROR)])
    monkeypatch.setattr(radio_browser, "DNSResolver", MagicMock(return_value=resolver))


async def test_rate_limit_stops_the_requests() -> None:
    """A 429 sends no further request, and holds back the next lookup for its Retry-After."""
    provider, request = await _make_provider()
    request.side_effect = _error_status(429, retry_after="120")
    with pytest.raises(RetriesExhausted) as raised:
        await provider.get_radio(STATION_UUID)
    assert is_rate_limit_error(raised.value)
    assert provider.throttler.cooldown_remaining == pytest.approx(120, abs=1)
    with pytest.raises(RetriesExhausted):
        await provider.get_stream_details(STATION_UUID, MediaType.RADIO)
    request.assert_awaited_once()


@pytest.mark.parametrize(
    "lookup",
    [
        pytest.param(lambda p: p.search("radio 1", [MediaType.RADIO]), id="search"),
        pytest.param(lambda p: p.browse("radiobrowser://popularity/popular"), id="popular"),
        pytest.param(lambda p: p.browse("radiobrowser://popularity/votes"), id="votes"),
        pytest.param(lambda p: p.browse("radiobrowser://category/country"), id="countries"),
        pytest.param(lambda p: p.browse("radiobrowser://category/country/nl"), id="country"),
        pytest.param(lambda p: p.browse("radiobrowser://category/language"), id="languages"),
        pytest.param(lambda p: p.browse("radiobrowser://category/language/dutch"), id="language"),
        pytest.param(lambda p: p.browse("radiobrowser://category/tag"), id="tags"),
        pytest.param(lambda p: p.browse("radiobrowser://category/tag/jazz"), id="tag"),
        pytest.param(lambda p: p.get_radio(STATION_UUID), id="radio"),
        pytest.param(
            lambda p: p.get_stream_details(STATION_UUID, MediaType.RADIO), id="stream_details"
        ),
    ],
)
async def test_no_lookup_reaches_radio_browser_during_a_cooldown(
    lookup: Callable[[RadioBrowserProvider], Awaitable[object]],
) -> None:
    """While radio-browser.info asked us to wait, no lookup is sent to it."""
    provider, request = await _make_provider()
    provider.throttler.set_cooldown(120)
    with pytest.raises(RetriesExhausted) as raised:
        await lookup(provider)
    assert is_rate_limit_error(raised.value)
    request.assert_not_awaited()


@pytest.mark.parametrize(
    ("failure", "expected_error", "expected_requests"),
    [
        pytest.param(TimeoutError, RetriesExhausted, 3, id="timeout"),
        pytest.param(lambda: _error_status(503), RetriesExhausted, 3, id="server_error"),
        pytest.param(lambda: _error_status(404), ProviderUnavailableError, 1, id="refused"),
    ],
)
async def test_only_the_throttler_retries_a_failed_request(
    failure: Callable[[], Exception],
    expected_error: type[Exception],
    expected_requests: int,
) -> None:
    """A timeout or server error is retried, each try a request of its own; a refusal is not."""
    provider, request = await _make_provider()
    provider.throttler.initial_backoff = 0
    request.side_effect = failure()
    with pytest.raises(expected_error):
        await provider.get_radio(STATION_UUID)
    assert request.await_count == expected_requests


def _error_status(status: int, retry_after: str | None = None) -> ClientResponseError:
    """Return the error aiohttp raises for an error status, as the radios library asks it to."""
    headers = CIMultiDict({"Retry-After": retry_after} if retry_after else {})
    return ClientResponseError(MagicMock(), (), status=status, headers=headers)


async def _make_provider() -> tuple[RadioBrowserProvider, AsyncMock]:
    """Return a RadioBrowser provider and the stand-in for the request its library sends."""
    mass = MagicMock()
    mass.provider_proxy.active = False
    mass.http_session.request = AsyncMock()
    mass.cache.get_with_freshness = AsyncMock(return_value=(None, False, False))
    mass.cache.set = AsyncMock()
    use_real_create_task(mass)
    manifest = MagicMock()
    manifest.domain = "radiobrowser"
    config = MagicMock()
    config.instance_id = "radiobrowser--test"
    config.get_value.side_effect = lambda key, default=None: (
        "GLOBAL" if key == "log_level" else default
    )
    provider = RadioBrowserProvider(mass, manifest, config, SUPPORTED_FEATURES)
    with patch.object(RadioBrowser, "stats", new_callable=AsyncMock):
        await provider.handle_async_init()
    return provider, mass.http_session.request
