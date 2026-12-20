"""Tests for the query parameters TuneIn requests carry."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from music_assistant.helpers.throttle_retry import Throttler
from music_assistant.providers.tunein import TuneInProvider


@pytest.fixture
def http_get(provider: TuneInProvider) -> Mock:
    """Stub the HTTP session of the provider and return its get mock."""
    response = Mock()
    response.json = AsyncMock(return_value={"body": []})
    request = MagicMock()
    request.__aenter__ = AsyncMock(return_value=response)
    request.__aexit__ = AsyncMock(return_value=None)
    get = Mock(return_value=request)
    mass = cast("Mock", provider.mass)
    mass.http_session.get = get
    mass.metadata.locale = "en_US"
    provider._throttler = Throttler(rate_limit=100, period=1)
    return get


def _sent_params(http_get: Mock) -> dict[str, Any]:
    params: dict[str, Any] = http_get.call_args.kwargs["params"]
    return params


async def test_presets_request_carries_username(provider: TuneInProvider, http_get: Mock) -> None:
    """The favourites listing is requested for the configured TuneIn user."""
    _ = [radio async for radio in provider.get_library_radios()]

    params = _sent_params(http_get)
    assert params["c"] == "presets"
    assert params["username"] == "tunein_user"
    assert params["partnerId"] == "1"


@pytest.mark.parametrize(
    ("endpoint", "extra_params"),
    [
        ("Browse.ashx", {}),
        ("Browse.ashx", {"c": "trending"}),
        ("Describe.ashx", {"c": "composite", "detail": "listing", "id": "s6707"}),
        ("Tune.ashx", {"id": "s6707"}),
        ("Search.ashx", {"query": "jazz"}),
    ],
)
async def test_shared_requests_omit_username(
    provider: TuneInProvider, http_get: Mock, endpoint: str, extra_params: dict[str, str]
) -> None:
    """Requests whose answer does not depend on the user go without the username."""
    await provider._TuneInProvider__get_data(endpoint, **extra_params)  # type: ignore[attr-defined]

    assert http_get.call_args.args[0] == f"https://opml.radiotime.com/{endpoint}"
    params = _sent_params(http_get)
    assert "username" not in params
    assert params["partnerId"] == "1"
    assert "ssl" not in http_get.call_args.kwargs
