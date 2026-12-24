"""Test the request budget of the ARD Audiothek provider: the rate limit and episode cache."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import aiohttp
import pytest
from gql.transport.aiohttp import AIOHTTPTransport
from gql.transport.exceptions import TransportServerError
from graphql import ExecutionResult
from music_assistant_models.errors import RateLimited

from music_assistant.helpers.throttle_retry import ThrottlerManager
from music_assistant.mass import MusicAssistant
from music_assistant.providers.ard_audiothek import (
    SUPPORTED_FEATURES,
    ARDAudiothek,
)
from music_assistant.providers.ard_audiothek.auth import PlayHistoryEntry
from music_assistant.providers.ard_audiothek.database_queries import livestream_query

MODULE = "music_assistant.providers.ard_audiothek"
CONFIG = {"log_level": "INFO", "max_num_episodes": 0, "podcast_finished_time": 95}


def _episode(core_id: str, day: int) -> dict[str, Any]:
    """Return an API episode node published on the given day of September 2026."""
    return {
        "coreId": core_id,
        "assetId": f"asset-{core_id}",
        "title": f"Episode {core_id}",
        "status": "PUBLISHED",
        "publishDate": f"2026-09-{day:02d}T18:00:00+02:00",
        "duration": 1000,
        "summary": "",
        "audioList": [{"href": f"https://example.com/{core_id}.mp3", "audioBitrate": 128}],
        "imagesList": [],
    }


class _FakeApi:
    """The episode listing of one show, newest first, with every request it was sent."""

    def __init__(self, episodes: list[dict[str, Any]]) -> None:
        """Initialize the API with the episodes of the show."""
        self.episodes = episodes
        self.requests: list[dict[str, Any]] = []

    async def execute(self, query: Any) -> dict[str, Any]:
        """Answer a show query with the requested page."""
        variables = dict(query.variable_values)
        self.requests.append(variables)
        offset = variables.get("offset", 0)
        page = self.episodes[offset : offset + variables.get("first", len(self.episodes))]
        return {
            "show": {"title": "My Show", "items": {"totalCount": len(self.episodes), "nodes": page}}
        }


@pytest.fixture
async def cached_mass(mass_minimal: MusicAssistant) -> MusicAssistant:
    """Return a minimal server with a working cache."""
    await mass_minimal.cache._setup_database()
    return mass_minimal


def _provider(mass: MusicAssistant, api: _FakeApi) -> ARDAudiothek:
    """Return a signed in provider that reads from the given API and the server's cache."""
    config = Mock(instance_id="ard_audiothek--test", enabled=True)
    config.get_value.side_effect = lambda key, default=None: CONFIG.get(key, default)
    provider = ARDAudiothek(Mock(), Mock(domain="ard_audiothek"), config, SUPPORTED_FEATURES)
    provider.mass.cache = mass.cache
    session = Mock(execute=AsyncMock(side_effect=api.execute))
    client = Mock(__aenter__=AsyncMock(return_value=session), __aexit__=AsyncMock())
    provider.get_client = AsyncMock(return_value=client)  # type: ignore[method-assign]
    provider._update_progress = AsyncMock()  # type: ignore[method-assign]
    provider.remote_progress = {}
    provider._asset_ids = {}
    provider._durations = {}
    return provider


def _signed_out_provider() -> ARDAudiothek:
    """Return a provider without an account, whose clients send over the real transport."""
    config = Mock(instance_id="ard_audiothek--test", enabled=True)
    config.get_value.side_effect = lambda key, default=None: CONFIG.get(key, default)
    provider = ARDAudiothek(Mock(), Mock(domain="ard_audiothek"), config, SUPPORTED_FEATURES)
    provider.get_setup_value = Mock(return_value=None)  # type: ignore[method-assign]
    return provider


def _refused_answer(status: int, headers: dict[str, str]) -> MagicMock:
    """Return the HTTP answer of a request that ARD refused with the given status."""
    response = MagicMock(status=status, headers=headers)
    response.json = AsyncMock(side_effect=ValueError)
    response.raise_for_status.side_effect = aiohttp.ClientResponseError(Mock(), (), status=status)
    answer = MagicMock()
    answer.__aenter__ = AsyncMock(return_value=response)
    answer.__aexit__ = AsyncMock(return_value=None)
    return answer


async def test_graphql_requests_take_a_slot_of_the_rate_limit() -> None:
    """Every GraphQL request a client sends waits for a free slot of the shared rate limit."""
    events: list[str] = []

    @asynccontextmanager
    async def _acquire() -> AsyncGenerator[float]:
        events.append("slot")
        yield 0.0

    async def _send(*_args: Any, **_kwargs: Any) -> ExecutionResult:
        events.append("request")
        return ExecutionResult(data={"permanentLivestreamByCoreId": None})

    provider = _signed_out_provider()
    with (
        patch(f"{MODULE}.GRAPHQL_THROTTLER.acquire", _acquire),
        patch.object(AIOHTTPTransport, "execute", _send),
    ):
        for _ in range(2):
            async with await provider.get_client() as session:
                await session.execute(livestream_query)

    assert events == ["slot", "request", "slot", "request"]


async def test_request_waiting_for_a_slot_is_sent_with_its_own_variables() -> None:
    """A request that waits for the rate limit is not sent with the variables of a later one."""
    sent: list[str] = []

    @asynccontextmanager
    async def _acquire() -> AsyncGenerator[float]:
        await asyncio.sleep(0)
        yield 0.0

    async def _send(_transport: Any, request: Any, **_kwargs: Any) -> ExecutionResult:
        sent.append(request.variable_values["coreId"])
        return ExecutionResult(data={"permanentLivestreamByCoreId": None})

    provider = _signed_out_provider()

    async def _request(core_id: str) -> None:
        async with await provider.get_client() as session:
            livestream_query.variable_values = {"coreId": core_id}
            await session.execute(livestream_query)

    with (
        patch(f"{MODULE}.GRAPHQL_THROTTLER.acquire", _acquire),
        patch.object(AIOHTTPTransport, "execute", _send),
    ):
        await asyncio.gather(_request("first"), _request("second"))

    assert sent == ["first", "second"]


async def test_wait_asked_by_ard_holds_back_the_next_requests() -> None:
    """After an answer that names a time to wait, no request is sent while that time runs."""
    post = Mock(return_value=_refused_answer(429, {"Retry-After": "120"}))
    provider = _signed_out_provider()

    with (
        patch(f"{MODULE}.GRAPHQL_THROTTLER", ThrottlerManager(rate_limit=5, period=1)),
        patch.object(aiohttp.ClientSession, "post", post),
    ):
        async with await provider.get_client() as session:
            with pytest.raises(RateLimited) as refused:
                await session.execute(livestream_query)
            with pytest.raises(RateLimited):
                await session.execute(livestream_query)

    assert refused.value.backoff_time == 120
    assert post.call_count == 1


async def test_too_many_requests_without_a_wait_holds_back_the_next_requests() -> None:
    """An answer that reports too many requests but names no wait still holds requests back."""
    throttler = ThrottlerManager(rate_limit=5, period=1)
    post = Mock(return_value=_refused_answer(429, {}))
    provider = _signed_out_provider()

    with (
        patch(f"{MODULE}.GRAPHQL_THROTTLER", throttler),
        patch.object(aiohttp.ClientSession, "post", post),
    ):
        async with await provider.get_client() as session:
            with pytest.raises(RateLimited):
                await session.execute(livestream_query)

    assert throttler.cooldown_remaining > 0


async def test_failed_request_that_asks_for_no_wait_holds_nothing_back() -> None:
    """A failed request that is no rate limit and names no wait leaves the next ones free."""
    throttler = ThrottlerManager(rate_limit=5, period=1)
    post = Mock(return_value=_refused_answer(500, {}))
    provider = _signed_out_provider()

    with (
        patch(f"{MODULE}.GRAPHQL_THROTTLER", throttler),
        patch.object(aiohttp.ClientSession, "post", post),
    ):
        async with await provider.get_client() as session:
            with pytest.raises(TransportServerError):
                await session.execute(livestream_query)

    assert throttler.cooldown_remaining == 0


async def test_wait_for_a_slot_is_not_part_of_the_time_limit_of_a_request() -> None:
    """A request that waited for the rate limit longer than a request may take is still sent."""

    @asynccontextmanager
    async def _acquire() -> AsyncGenerator[float]:
        await asyncio.sleep(0.02)
        yield 0.02

    async def _send(*_args: Any, **_kwargs: Any) -> ExecutionResult:
        return ExecutionResult(data={"permanentLivestreamByCoreId": None})

    provider = _signed_out_provider()
    with (
        patch(f"{MODULE}.GRAPHQL_REQUEST_TIMEOUT", 0.01),
        patch(f"{MODULE}.GRAPHQL_THROTTLER.acquire", _acquire),
        patch.object(AIOHTTPTransport, "execute", _send),
    ):
        client = await provider.get_client()
        async with client as session:
            result = await session.execute(livestream_query)

    assert result == {"permanentLivestreamByCoreId": None}
    assert client.execute_timeout is None


async def test_request_without_an_answer_times_out() -> None:
    """A request that gets no answer within the time limit of a request fails."""

    async def _send(*_args: Any, **_kwargs: Any) -> ExecutionResult:
        await asyncio.sleep(1)
        return ExecutionResult(data={})

    provider = _signed_out_provider()
    with (
        patch(f"{MODULE}.GRAPHQL_REQUEST_TIMEOUT", 0.01),
        patch(f"{MODULE}.GRAPHQL_THROTTLER", ThrottlerManager(rate_limit=5, period=1)),
        patch.object(AIOHTTPTransport, "execute", _send),
    ):
        async with await provider.get_client() as session:
            with pytest.raises(TimeoutError):
                await session.execute(livestream_query)


async def test_unchanged_show_is_served_from_the_cache_with_live_progress(
    cached_mass: MusicAssistant,
) -> None:
    """A second listing of an unchanged show costs one request and shows the current progress."""
    api = _FakeApi([_episode("b", 2), _episode("a", 1)])
    provider = _provider(cached_mass, api)
    first = [ep async for ep in provider.get_podcast_episodes("show-1")]
    api.requests.clear()
    provider._asset_ids = {}

    def _listened_on_another_device() -> None:
        provider.remote_progress = {"asset-a": PlayHistoryEntry(False, 330.0, None)}

    provider._update_progress = AsyncMock(  # type: ignore[method-assign]
        side_effect=_listened_on_another_device
    )

    second = [ep async for ep in provider.get_podcast_episodes("show-1")]

    assert [request["first"] for request in api.requests] == [1]
    assert [ep.item_id for ep in second] == [ep.item_id for ep in first] == ["b", "a"]
    assert [ep.position for ep in second] == [2, 1]
    assert {ep.item_id: ep.resume_position_ms for ep in second} == {"a": 330000, "b": 0}


async def test_cached_listing_holds_no_audio_files(cached_mass: MusicAssistant) -> None:
    """The cached listing of a show holds its episodes without their audio files."""
    provider = _provider(cached_mass, _FakeApi([_episode("b", 2), _episode("a", 1)]))

    _ = [ep async for ep in provider.get_podcast_episodes("show-1")]

    cached = await cached_mass.cache.get("podcast_episodes.show-1", provider=provider.instance_id)
    assert [episode["coreId"] for episode in cached] == ["b", "a"]
    assert not any("audioList" in episode for episode in cached)


async def test_new_episode_reads_the_pages_again(cached_mass: MusicAssistant) -> None:
    """A show that gained an episode is read again, also when it dropped its oldest one."""
    api = _FakeApi([_episode("b", 2), _episode("a", 1)])
    provider = _provider(cached_mass, api)
    _ = [ep async for ep in provider.get_podcast_episodes("show-1")]
    api.episodes = [_episode("c", 3), _episode("b", 2)]
    api.requests.clear()

    listed = [ep async for ep in provider.get_podcast_episodes("show-1")]

    assert len(api.requests) == 2
    assert [ep.item_id for ep in listed] == ["c", "b"]


async def test_newest_episode_that_gets_its_audio_reads_the_pages_again(
    cached_mass: MusicAssistant,
) -> None:
    """An episode that was listed without audio shows up once its audio is there."""
    api = _FakeApi([_episode("b", 2) | {"audioList": []}, _episode("a", 1)])
    provider = _provider(cached_mass, api)
    first = [ep async for ep in provider.get_podcast_episodes("show-1")]
    api.episodes = [_episode("b", 2), _episode("a", 1)]
    api.requests.clear()

    listed = [ep async for ep in provider.get_podcast_episodes("show-1")]

    assert [ep.item_id for ep in first] == ["a"]
    assert len(api.requests) == 2
    assert [ep.item_id for ep in listed] == ["b", "a"]


async def test_changed_count_reads_the_pages_again(cached_mass: MusicAssistant) -> None:
    """A show whose episode count changed is read again."""
    api = _FakeApi([_episode("b", 2), _episode("a", 1)])
    provider = _provider(cached_mass, api)
    _ = [ep async for ep in provider.get_podcast_episodes("show-1")]
    api.episodes = [_episode("b", 2)]
    api.requests.clear()

    listed = [ep async for ep in provider.get_podcast_episodes("show-1")]

    assert len(api.requests) == 2
    assert [ep.item_id for ep in listed] == ["b"]


async def test_refresh_reads_the_pages_again(cached_mass: MusicAssistant) -> None:
    """A forced refresh reads the whole listing, even when the show looks unchanged."""
    api = _FakeApi([_episode("b", 2), _episode("a", 1)])
    provider = _provider(cached_mass, api)
    _ = [ep async for ep in provider.get_podcast_episodes("show-1")]
    api.requests.clear()

    async with cached_mass.cache.handle_refresh(True):
        listed = [ep async for ep in provider.get_podcast_episodes("show-1")]

    assert len(api.requests) == 2
    assert [ep.item_id for ep in listed] == ["b", "a"]
