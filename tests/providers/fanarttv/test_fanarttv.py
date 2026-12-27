"""Tests for the fanart.tv metadata provider."""

from contextlib import asynccontextmanager
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.errors import ResourceTemporarilyUnavailable

from music_assistant.controllers.provider_proxy import controller as provider_proxy_controller
from music_assistant.controllers.provider_proxy.controller import ProxyBudgetUsedUpError
from music_assistant.helpers.throttle_retry import RequestPriority, request_priority
from music_assistant.providers.fanarttv import SUPPORTED_FEATURES, FanartTvMetadataProvider
from tests.common import use_real_create_task, wait_for_cache_writes

ARTIST_MBID = "7cf0ea9d-86b9-4dad-ba9e-2355a64899ea"
ARTWORK = {"artistthumb": [{"id": "1", "url": "https://assets.fanart.tv/thumb.jpg"}]}


class _Cache:
    """Dict-backed stand-in for the cache that `@use_cache` reads and writes."""

    def __init__(self) -> None:
        self.rows: dict[str, Any] = {}

    async def get_with_freshness(self, key: str, **_: Any) -> tuple[Any, bool, bool]:
        if key in self.rows:
            return self.rows[key], True, True
        return None, False, False

    async def set(self, key: str, data: Any, **_: Any) -> None:
        self.rows[key] = data


class _Response:
    """Stand-in for an aiohttp response."""

    def __init__(self, status: int, body: Any) -> None:
        self.status = status
        self._body = body

    async def json(self) -> Any:
        return self._body

    async def text(self) -> str:
        return str(self._body)


@pytest.fixture
def provider() -> FanartTvMetadataProvider:
    """Return a provider with mocked dependencies and a working cache."""
    mass = MagicMock()
    mass.http_session = MagicMock()
    mass.cache = _Cache()
    use_real_create_task(mass)
    config = MagicMock()
    config.get_value.return_value = None
    instance = FanartTvMetadataProvider(
        mass, MagicMock(domain="fanarttv"), config, SUPPORTED_FEATURES
    )
    instance.throttler = MagicMock()
    instance.throttler.__aenter__ = AsyncMock()
    instance.throttler.__aexit__ = AsyncMock(return_value=False)
    return instance


def _answer_with(provider: FanartTvMetadataProvider, status: int, body: Any) -> MagicMock:
    """Make every request of the provider answer with the given status and body."""

    @asynccontextmanager
    async def _get(*_: Any, **__: Any) -> Any:
        yield _Response(status, body)

    get = MagicMock(side_effect=_get)
    cast("MagicMock", provider.mass.http_session).get = get
    return get


async def _lookup_twice(
    provider: FanartTvMetadataProvider,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Look up the artist twice, letting the cache store what the first lookup fetched."""
    first = await provider._get_data(f"music/{ARTIST_MBID}")
    await wait_for_cache_writes(provider.mass)
    second = await provider._get_data(f"music/{ARTIST_MBID}")
    return first, second


async def test_answer_is_returned_and_cached(provider: FanartTvMetadataProvider) -> None:
    """A 200 answer is returned and served from the cache afterwards."""
    get = _answer_with(provider, 200, ARTWORK)

    first, second = await _lookup_twice(provider)

    assert first == ARTWORK
    assert second == ARTWORK
    assert get.call_count == 1


@pytest.mark.parametrize(
    ("status", "body"),
    [(200, {}), (404, {"status": "error", "error message": "Not found"})],
)
async def test_unknown_id_is_cached_as_empty_result(
    provider: FanartTvMetadataProvider, status: int, body: dict[str, Any]
) -> None:
    """An id fanart.tv does not know is an empty result, which is kept."""
    get = _answer_with(provider, status, body)

    first, second = await _lookup_twice(provider)

    assert first == {}
    assert second == {}
    assert get.call_count == 1


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (429, {"error": "rate limit"}),
        (500, {"error": "Internal Server Error"}),
        (401, {"error": "invalid API key"}),
        (403, {"error": "forbidden"}),
    ],
)
async def test_error_answer_is_a_temporary_failure_and_not_cached(
    provider: FanartTvMetadataProvider, status: int, body: dict[str, Any]
) -> None:
    """An error answer, JSON or not, is a temporary failure and is asked for again next time."""
    get = _answer_with(provider, status, body)

    for _ in range(2):
        with pytest.raises(ResourceTemporarilyUnavailable):
            await provider._get_data(f"music/{ARTIST_MBID}")
        await wait_for_cache_writes(provider.mass)

    assert get.call_count == 2


async def test_rate_limit_text_in_a_200_answer_is_a_temporary_failure(
    provider: FanartTvMetadataProvider,
) -> None:
    """A rate limit message in an otherwise regular answer is a temporary failure too."""
    get = _answer_with(provider, 200, {"error": "You have reached your limit"})

    for _ in range(2):
        with pytest.raises(ResourceTemporarilyUnavailable):
            await provider._get_data(f"music/{ARTIST_MBID}")
        await wait_for_cache_writes(provider.mass)

    assert get.call_count == 2


async def test_personal_key_is_sent_in_the_header_fanart_tv_reads(
    provider: FanartTvMetadataProvider,
) -> None:
    """A personal key set by the user is sent to fanart.tv as its client-key header."""
    cast("MagicMock", provider.config).get_value.return_value = "personal-key"
    get = _answer_with(provider, 200, ARTWORK)

    await provider._get_data(f"music/{ARTIST_MBID}")

    assert get.call_args.kwargs["headers"]["client-key"] == "personal-key"


async def test_held_back_background_lookup_is_repeated(
    provider: FanartTvMetadataProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A background lookup the proxy budget holds back for a short wait is sent again."""
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr(provider_proxy_controller, "sleep", fake_sleep)
    requests = 0

    @asynccontextmanager
    async def _get(*_: Any, **__: Any) -> Any:
        nonlocal requests
        requests += 1
        if requests == 1:
            raise ProxyBudgetUsedUpError("held back", backoff_time=4)
        yield _Response(200, ARTWORK)

    cast("MagicMock", provider.mass.http_session).get = MagicMock(side_effect=_get)

    with request_priority(RequestPriority.LOW):
        assert await provider._get_data(f"music/{ARTIST_MBID}") == ARTWORK
    assert requests == 2
    assert slept == [4]
