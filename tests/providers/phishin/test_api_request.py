"""Tests for the requests to Phish.in's API."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientResponseError
from music_assistant_models.errors import RetriesExhausted

from music_assistant.helpers.throttle_retry import is_rate_limit_error
from music_assistant.providers.phishin import SUPPORTED_FEATURES
from music_assistant.providers.phishin.helpers import api_request
from music_assistant.providers.phishin.provider import PhishInProvider


async def test_rate_limit_holds_back_the_next_request() -> None:
    """A 429 gives up with the rate limit, and holds back the next request for its Retry-After."""
    get = _answer_every_request(status=429, headers={"Retry-After": "120"})
    provider = _make_provider(get)
    with pytest.raises(RetriesExhausted) as raised:
        await api_request(provider, "/shows/1997-11-22")
    assert is_rate_limit_error(raised.value)
    assert provider.throttler.cooldown_remaining == pytest.approx(120, abs=1)
    with pytest.raises(RetriesExhausted):
        await api_request(provider, "/shows/1997-11-22")
    get.assert_called_once()


def _answer_every_request(status: int, headers: dict[str, str]) -> MagicMock:
    """Return a stand-in for the http session's get() that answers every request alike."""
    response = MagicMock(status=status, headers=headers)
    response.raise_for_status.side_effect = ClientResponseError(MagicMock(), (), status=status)
    answer = MagicMock()
    answer.__aenter__ = AsyncMock(return_value=response)
    answer.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=answer)


def _make_provider(get: MagicMock) -> PhishInProvider:
    """Return a Phish.in provider whose http session sends its requests to the given get()."""
    mass = MagicMock()
    mass.http_session.get = get
    manifest = MagicMock()
    manifest.domain = "phishin"
    config = MagicMock()
    config.instance_id = "phishin--test"
    config.get_value.side_effect = lambda key, default=None: (
        "GLOBAL" if key == "log_level" else default
    )
    return PhishInProvider(mass, manifest, config, SUPPORTED_FEATURES)
