"""Tests for starting a Spotify audiobook the account may not play."""

import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientConnectionError
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import (
    AudioError,
    InvalidDataError,
    LoginFailed,
    MediaNotFoundError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)

from music_assistant.controllers.cache import BYPASS_CACHE
from music_assistant.providers.spotify import provider as provider_module
from music_assistant.providers.spotify.provider import SpotifyProvider

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


def _chapters(*playable: bool | None) -> list[dict[str, Any]]:
    """
    Return the chapters of an audiobook as the Spotify API lists them.

    :param playable: What Spotify says about each chapter, None when it says nothing.
    """
    chapters: list[dict[str, Any]] = []
    for idx, is_playable in enumerate(playable, start=1):
        chapter: dict[str, Any] = {"id": f"chapter{idx}", "duration_ms": 60000}
        if is_playable is not None:
            chapter["is_playable"] = is_playable
        if is_playable is False:
            chapter["restrictions"] = {"reason": "payment_required"}
        chapters.append(chapter)
    return chapters


def _make_provider(
    cached: list[dict[str, Any]], live: list[dict[str, Any]] | Exception
) -> tuple[SpotifyProvider, AsyncMock]:
    """
    Return a Spotify provider and its mocked chapter listing.

    :param cached: The chapters the cache holds.
    :param live: The chapters Spotify lists now, or the error it answers with.
    """
    provider = object.__new__(SpotifyProvider)
    provider.config = MagicMock(instance_id="spotify--test")
    provider.config.name = "Spotify Test"
    provider.manifest = MagicMock(domain="spotify")
    provider.logger = MagicMock()
    provider._audiobooks_supported = True
    provider.backend = MagicMock()
    provider.mass = MagicMock()

    @asynccontextmanager
    async def _handle_refresh(bypass: bool) -> AsyncGenerator[None]:
        token = BYPASS_CACHE.set(bypass)
        try:
            yield
        finally:
            BYPASS_CACHE.reset(token)

    provider.mass.cache.handle_refresh = _handle_refresh

    async def _get_chapters(_item_id: str) -> list[dict[str, Any]]:
        if not BYPASS_CACHE.get():
            return cached
        if isinstance(live, Exception):
            raise live
        return live

    get_chapters = AsyncMock(side_effect=_get_chapters)
    provider._get_audiobook_chapters_data = get_chapters  # type: ignore[method-assign]
    return provider, get_chapters


async def test_audiobook_the_account_may_not_play_is_refused() -> None:
    """An audiobook without a playable chapter fails at once, with an error that names why."""
    blocked = _chapters(False, False)
    provider, _get_chapters = _make_provider(cached=blocked, live=blocked)

    with pytest.raises(AudioError) as exc_info:
        await provider.get_stream_details("book1", MediaType.AUDIOBOOK)

    assert exc_info.value.translation_key == "audiobook_not_playable"
    assert exc_info.value.translation_args == ["Spotify Test"]


@pytest.mark.parametrize(
    "error",
    [
        ClientConnectionError(),
        TimeoutError(),
        ResourceTemporarilyUnavailable("Try again later"),
        RetriesExhausted("Gave up"),
    ],
    ids=["connection", "timeout", "unavailable", "retries_exhausted"],
)
async def test_audiobook_is_refused_when_spotify_cannot_be_asked_again(error: Exception) -> None:
    """The cached answer stands when Spotify does not give a new one."""
    provider, _get_chapters = _make_provider(cached=_chapters(False), live=error)

    with pytest.raises(AudioError, match="not available"):
        await provider.get_stream_details("book1", MediaType.AUDIOBOOK)


async def test_audiobook_is_refused_when_spotify_keeps_the_second_check_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Spotify that does not answer does not hold up the error for long."""
    monkeypatch.setattr(provider_module, "AUDIOBOOK_RECHECK_TIMEOUT", 0.01)
    blocked = _chapters(False)
    provider, get_chapters = _make_provider(cached=blocked, live=blocked)

    async def _never_answers(_item_id: str) -> list[dict[str, Any]]:
        if BYPASS_CACHE.get():
            await asyncio.Event().wait()
        return blocked

    get_chapters.side_effect = _never_answers

    async with asyncio.timeout(5):
        with pytest.raises(AudioError, match="not available"):
            await provider.get_stream_details("book1", MediaType.AUDIOBOOK)


@pytest.mark.parametrize(
    "error",
    [LoginFailed("Login rejected"), InvalidDataError("Invalid response")],
    ids=["login_failed", "invalid_data"],
)
async def test_other_errors_of_the_second_check_are_not_hidden(error: Exception) -> None:
    """A failed login or a bad answer is reported as such, not as a limit of the plan."""
    provider, _get_chapters = _make_provider(cached=_chapters(False), live=error)

    with pytest.raises(type(error)):
        await provider.get_stream_details("book1", MediaType.AUDIOBOOK)


async def test_audiobook_removed_since_it_was_cached_is_not_found() -> None:
    """A blocked audiobook Spotify no longer has is reported as missing, not as blocked."""
    provider, _get_chapters = _make_provider(cached=_chapters(False), live=[])

    with pytest.raises(MediaNotFoundError):
        await provider.get_stream_details("book1", MediaType.AUDIOBOOK)


async def test_audiobook_plays_once_the_account_gained_access() -> None:
    """Chapters cached as not playable do not keep an audiobook from playing later on."""
    provider, get_chapters = _make_provider(
        cached=_chapters(False, False), live=_chapters(True, True)
    )

    streamdetails = await provider.get_stream_details("book1", MediaType.AUDIOBOOK)

    assert streamdetails.data["chapters"] == [
        "spotify:episode:chapter1",
        "spotify:episode:chapter2",
    ]
    assert get_chapters.await_count == 2


@pytest.mark.parametrize(
    "playable",
    [(True, True), (None, None), (True, False), (False, True)],
    ids=["playable", "not_reported", "first_playable", "last_playable"],
)
async def test_audiobook_with_a_playable_chapter_starts_from_the_cache(
    playable: tuple[bool | None, ...],
) -> None:
    """An audiobook that is not entirely blocked starts without asking Spotify again."""
    chapters = _chapters(*playable)
    provider, get_chapters = _make_provider(cached=chapters, live=chapters)

    streamdetails = await provider.get_stream_details("book1", MediaType.AUDIOBOOK)

    assert len(streamdetails.data["chapters"]) == 2
    get_chapters.assert_awaited_once_with("book1")
