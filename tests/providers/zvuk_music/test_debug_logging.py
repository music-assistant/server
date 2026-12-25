"""Tests for provider and API-client debug logging."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import ProviderUnavailableError
from zvuk_music.exceptions import BotDetectedError, RateLimitError

from music_assistant.providers.zvuk_music.api_client import (
    ZvukMusicClient,
    handle_zvuk_errors,
)
from music_assistant.providers.zvuk_music.provider import ZvukMusicProvider


@pytest.mark.asyncio
async def test_decorator_logs_completed_call(caplog: pytest.LogCaptureFixture) -> None:
    """Successful API calls log method name, duration and result summary."""
    caplog.set_level(logging.DEBUG)

    @handle_zvuk_errors()
    async def fake_call(_self: object) -> list[int]:
        return [1, 2]

    assert await fake_call(object()) == [1, 2]
    assert "fake_call completed in" in caplog.text
    assert "2 item(s)" in caplog.text


@pytest.mark.asyncio
async def test_decorator_logs_bot_detection_at_debug_level(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Bot-detection errors are logged at debug level, not as ERROR noise."""
    caplog.set_level(logging.DEBUG)

    @handle_zvuk_errors()
    async def blocked_call(_self: object) -> None:
        raise BotDetectedError("HTTP 418 anti-bot")

    with pytest.raises(ProviderUnavailableError):
        await blocked_call(object())

    assert "blocked_call" in caplog.text
    assert "bot protection" in caplog.text
    assert "HTTP 418" in caplog.text
    assert all(record.levelno < logging.ERROR for record in caplog.records)


def test_rate_limit_logs_cooldown_without_token(caplog: pytest.LogCaptureFixture) -> None:
    """Rate-limit cooldown is logged without leaking the token."""
    caplog.set_level(logging.WARNING)
    client = ZvukMusicClient(token="super-secret-token")

    wait = client._cool_down_if_rate_limited(RateLimitError("limit", retry_after=7))

    assert wait == 7
    assert "cooling down for 7 s" in caplog.text
    assert "super-secret-token" not in caplog.text


@pytest.mark.asyncio
async def test_connect_logs_without_token(caplog: pytest.LogCaptureFixture) -> None:
    """Connection logging includes status details but never the token."""
    caplog.set_level(logging.DEBUG)
    client = ZvukMusicClient(token="super-secret-token")
    inner = MagicMock()
    inner.init = AsyncMock(return_value=inner)
    inner.is_authorized = AsyncMock(return_value=True)
    profile = MagicMock()
    profile.id = 123
    inner.profile = profile

    with patch(
        "music_assistant.providers.zvuk_music.api_client.ClientAsync",
        return_value=inner,
    ):
        await client.connect()

    assert "Connecting to Zvuk Music client" in caplog.text
    assert "Connected to Zvuk Music as user 123" in caplog.text
    assert "super-secret-token" not in caplog.text


@pytest.mark.asyncio
async def test_client_and_decorator_log_through_provider_logger(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Client methods and the decorator log through the injected provider API logger."""
    provider_logger = logging.getLogger("music_assistant.test_provider")
    child_logger = provider_logger.getChild("api")
    caplog.set_level(logging.DEBUG, logger="music_assistant.test_provider")
    inner = MagicMock()
    inner.init = AsyncMock(return_value=inner)
    inner.is_authorized = AsyncMock(return_value=True)
    inner.profile = None
    client = ZvukMusicClient(token="super-secret-token", logger=child_logger)

    with patch(
        "music_assistant.providers.zvuk_music.api_client.ClientAsync",
        return_value=inner,
    ):
        await client.connect()

    @handle_zvuk_errors()
    async def sample(_self: object) -> list[int]:
        return [1]

    assert await sample(client) == [1]
    child_records = [
        record for record in caplog.records if record.name == "music_assistant.test_provider.api"
    ]
    messages = [record.getMessage() for record in child_records]
    assert any("Connecting to Zvuk Music client" in message for message in messages)
    assert any("sample completed in" in message for message in messages)
    assert all("super-secret-token" not in message for message in messages)


@pytest.mark.asyncio
async def test_iter_batched_logs_progress_and_missing_counts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Library sync logs batch totals, returned and missing item counts."""
    caplog.set_level(logging.DEBUG, logger="test.provider.logging")
    provider = Mock(spec=ZvukMusicProvider)
    provider.logger = logging.getLogger("test.provider.logging")
    provider.report_skipped_sync_item = Mock()
    provider._iter_batched = ZvukMusicProvider._iter_batched.__get__(provider, ZvukMusicProvider)
    raw_item = Mock()
    raw_item.id = "a"

    async def fetcher(_ids: list[str]) -> list[Mock]:
        return [raw_item]

    items = [
        item
        async for item in provider._iter_batched(
            ["a", "b"],
            fetcher,
            lambda _provider, raw: raw,
            MediaType.TRACK,
        )
    ]

    assert items == [raw_item]
    assert "Fetching 2 track item(s) from Zvuk in 1 batch(es)" in caplog.text
    assert "track batch 1/1: requested=2 returned=1 missing=1" in caplog.text
    provider.report_skipped_sync_item.assert_called_once()
