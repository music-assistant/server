"""Tests for the requests the RadioBrowser provider sends to radio-browser.info."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientResponseError
from multidict import CIMultiDict
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import RetriesExhausted
from radios import RadioBrowser, RadioBrowserConnectionError

from music_assistant.helpers.throttle_retry import is_rate_limit_error
from music_assistant.providers.radiobrowser import SUPPORTED_FEATURES, RadioBrowserProvider
from tests.common import use_real_create_task

STATION_UUID = "960e57c5-0601-11e8-ae97-52543be04c81"


async def test_rate_limit_holds_back_the_next_lookup() -> None:
    """A 429 gives up with the rate limit, and holds back the next lookup for its Retry-After."""
    provider, radios = await _make_provider()
    radios.station.side_effect = _rate_limit_error("120")
    with pytest.raises(RetriesExhausted) as raised:
        await provider.get_radio(STATION_UUID)
    assert is_rate_limit_error(raised.value)
    assert provider.throttler.cooldown_remaining == pytest.approx(120, abs=1)
    with pytest.raises(RetriesExhausted):
        await provider.get_stream_details(STATION_UUID, MediaType.RADIO)
    radios.station.assert_awaited_once()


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
    provider, radios = await _make_provider()
    provider.throttler.set_cooldown(120)
    with pytest.raises(RetriesExhausted) as raised:
        await lookup(provider)
    assert is_rate_limit_error(raised.value)
    assert radios.mock_calls == []


def _rate_limit_error(retry_after: str) -> RadioBrowserConnectionError:
    """Return the error the radios library raises for a 429 answer."""
    cause = ClientResponseError(
        MagicMock(), (), status=429, headers=CIMultiDict({"Retry-After": retry_after})
    )
    error = RadioBrowserConnectionError(
        "Error occurred while communicating with the Radio Browser API"
    )
    error.__cause__ = cause
    return error


async def _make_provider() -> tuple[RadioBrowserProvider, MagicMock]:
    """Return a RadioBrowser provider and the stand-in for its radios library."""
    mass = MagicMock()
    mass.provider_proxy.active = False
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
    radios = MagicMock(spec=RadioBrowser)
    provider.radios = radios
    return provider, radios
