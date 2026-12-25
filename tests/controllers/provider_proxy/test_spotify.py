"""Spotify's catalog requests through the provider proxy, as the Spotify session sends them."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from music_assistant_models.errors import MediaNotFoundError, MusicAssistantError, RetriesExhausted

from music_assistant.controllers.provider_proxy import (
    ProxyUnavailableError,
    controller,
    routes,
)
from music_assistant.helpers.throttle_retry import (
    RequestPriority,
    ThrottlerManager,
    request_priority,
)
from music_assistant.providers.spotify import session as spotify_session
from music_assistant.providers.spotify.session import SpotifySession

from .conftest import BUDGET_429, DIRECT_BODY, PROXIED_BODY, Answer

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from aiohttp import ClientHandlerType, ClientRequest, ClientResponse

    from .conftest import Rig

SPOTIFY_ROUTE = next(route for route in routes.ROUTES if route.key == "spotify")
USER_TOKEN = "user-token"
# the relayed answer of a Spotify that asks to wait
RELAYED_429 = Answer(429, {"X-Cache": "MISS", "Retry-After": "2"}, {"error": {"status": 429}})

# set while a request holds a slot of the session's throttler
_SLOT_HELD: ContextVar[bool] = ContextVar("SLOT_HELD", default=False)


class RecordingThrottler(ThrottlerManager):
    """A throttler that counts the slots it hands out, and marks the context while one is held."""

    def __init__(self, **kwargs: Any) -> None:
        """Initialize."""
        super().__init__(**kwargs)
        self.slots = 0

    @asynccontextmanager
    async def acquire(self, honored_until: float = 0.0) -> AsyncGenerator[float]:
        """Hand out a slot, marking the context while it is held."""
        async with super().acquire(honored_until) as delay:
            self.slots += 1
            token = _SLOT_HELD.set(True)
            try:
                yield delay
            finally:
                _SLOT_HELD.reset(token)


@pytest.fixture
async def spotify(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """Return the registered rig with the Spotify route, and the Spotify Web API at its provider."""
    await rig.register()
    rig.route = dataclasses.replace(SPOTIFY_ROUTE, hosts=rig.route.hosts)
    monkeypatch.setattr(routes, "ROUTES", (rig.route,))
    monkeypatch.setattr(spotify_session, "API_URL", str(rig.url("/v1")))
    return rig


@pytest.fixture
async def direct_calls(spotify: Rig) -> list[bool]:
    """
    Record, for each request the shared session sends to Spotify directly, whether it held a slot.

    The recording middleware follows the controller's, so it sees only the direct calls.
    """
    calls: list[bool] = []

    async def _record(req: ClientRequest, handler: ClientHandlerType) -> ClientResponse:
        calls.append(_SLOT_HELD.get())
        return await handler(req)

    await spotify.mass.http_session.close()
    spotify.mass._http_session = aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(limit=1),
        middlewares=(*spotify.controller.session_middlewares, _record),
    )
    return calls


async def test_catalog_request_of_the_shared_client_leaves_out_the_login(spotify: Rig) -> None:
    """The proxy answers a catalog request of the shared client, and never sees the user's token."""
    rig = spotify
    session = _make_session(rig, shared_app=True)
    assert await session.get("search", q="daft punk", type="artist") == PROXIED_BODY
    [seen] = rig.proxy.requests
    assert seen.raw_path == "/v1/spotify/v1/search?q=daft+punk&type=artist&market=NL&country=NL"
    assert seen.headers["Authorization"] == "Bearer token-1"
    assert not any(USER_TOKEN in value for value in seen.headers.values())
    assert rig.provider.requests == []


async def test_custom_client_id_goes_direct(spotify: Rig) -> None:
    """A catalog request of a custom Client ID goes directly, with the user's token."""
    rig = spotify
    assert await _make_session(rig, shared_app=False).get("tracks/abc") == DIRECT_BODY
    assert rig.proxy.requests == []
    assert rig.provider.requests[0].headers["Authorization"] == f"Bearer {USER_TOKEN}"


async def test_relayed_error_raises_media_not_found(spotify: Rig) -> None:
    """A 404 relayed with the proxy's own error body is an item Spotify does not have."""
    rig = spotify
    rig.proxy.answers.append(Answer(404, {"X-Cache": "MISS"}, {"error": "Upstream request failed"}))
    with pytest.raises(MediaNotFoundError, match="albums/abc not found"):
        await _make_session(rig, shared_app=True).get("albums/abc")
    assert rig.provider.requests == []


async def test_used_up_budget_holds_back_user_requests(spotify: Rig) -> None:
    """A user request waits out a used-up budget too: its direct call spends MA's app quota."""
    rig = spotify
    session = _make_session(rig, shared_app=True)
    rig.proxy.default_answer = BUDGET_429
    # it ends as a rate limit the retry helper gave up on, as callers outside the provider expect
    with pytest.raises(RetriesExhausted) as err:
        await session.get("artists/abc")
    assert err.value.translation_key == "rate_limited_minutes"
    assert err.value.translation_args == [2]
    # a failing proxy sends nothing directly during the wait either
    rig.proxy.default_answer = Answer(504, {}, {"message": "Gateway Timeout"})
    with pytest.raises(RetriesExhausted):
        await session.get("artists/abc/top-tracks")
    # nor does background work, which is refused without a request
    with request_priority(RequestPriority.LOW), pytest.raises(RetriesExhausted) as exhausted:
        await session.get("albums/abc")
    assert exhausted.value.translation_key == "rate_limited_minutes"
    assert rig.provider.requests == []
    # a user request's try and its turn each count their refusal
    assert rig.counters() == {"budget_limited": 5}
    # the wait holds back neither the session's other requests nor its throttler
    assert session.throttler.cooldown_remaining == 0
    assert await session.get("me") == DIRECT_BODY


async def test_answered_user_request_waits_for_nothing(spotify: Rig) -> None:
    """A user request the proxy answers needs no slot, and waits out no cooldown."""
    rig = spotify
    throttler = RecordingThrottler(rate_limit=1, period=3600)
    await throttler.throttler.acquire()
    throttler.set_cooldown(50)
    session = _make_session(rig, shared_app=True, throttler=throttler)
    for priority in (RequestPriority.NORMAL, RequestPriority.HIGH):
        with request_priority(priority):
            # far below the cooldown, with room for a stalled event loop on a busy CI runner
            assert await asyncio.wait_for(session.get("artists/abc"), 10) == PROXIED_BODY
    assert throttler.slots == 0
    assert len(rig.proxy.requests) == 2
    assert rig.provider.requests == []


async def test_background_request_takes_its_slot(spotify: Rig) -> None:
    """Background work keeps the pace: one slot, and one request to the proxy without a try."""
    rig = spotify
    throttler = RecordingThrottler(rate_limit=100, period=1)
    session = _make_session(rig, shared_app=True, throttler=throttler)
    with request_priority(RequestPriority.LOW):
        assert await session.get("artists/abc") == PROXIED_BODY
    assert throttler.slots == 1
    assert len(rig.proxy.requests) == 1


async def test_switched_off_proxy_makes_no_try(
    spotify: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the proxy is switched off, a user request takes its slot without a try."""
    rig = spotify
    _switch_off(rig, monkeypatch)
    tries: list[ClientRequest] = []

    async def _record_try(req: ClientRequest, _handler: ClientHandlerType) -> ClientResponse:
        tries.append(req)
        raise ProxyUnavailableError("inactive")

    monkeypatch.setattr(rig.controller, "_proxy_only", _record_try)
    throttler = RecordingThrottler(rate_limit=100, period=1)
    session = _make_session(rig, shared_app=True, throttler=throttler)
    with request_priority(RequestPriority.NORMAL):
        assert await session.get("artists/abc") == DIRECT_BODY
    assert tries == []
    assert throttler.slots == 1


async def test_fallback_waits_for_its_slot(spotify: Rig) -> None:
    """A user request the proxy cannot answer goes directly only once it holds a slot."""
    rig = spotify
    rig.proxy.default_answer = Answer(502, {"X-Cache": "MISS"}, {"error": "Upstream failed"})
    throttler = RecordingThrottler(rate_limit=1, period=1.5)
    await throttler.throttler.acquire()
    session = _make_session(rig, shared_app=True, throttler=throttler)
    request = asyncio.create_task(session.get("artists/abc"))
    await asyncio.sleep(0.5)
    assert not request.done()
    assert rig.provider.requests == []
    assert await request == DIRECT_BODY
    assert throttler.slots == 1
    assert len(rig.provider.requests) == 1


async def test_slot_wait_is_not_charged_to_the_request_timeout(
    spotify: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fallback that waits longer for its slot than its timeout allows still gets its answer."""
    rig = spotify
    monkeypatch.setattr(spotify_session, "GET_TIMEOUT", aiohttp.ClientTimeout(total=1))
    rig.proxy.default_answer = Answer(502, {"X-Cache": "MISS"}, {"error": "Upstream failed"})
    throttler = RecordingThrottler(rate_limit=1, period=2)
    await throttler.throttler.acquire()
    session = _make_session(rig, shared_app=True, throttler=throttler)
    started = time.monotonic()
    assert await session.get("artists/abc") == DIRECT_BODY
    assert time.monotonic() - started > 1.5


async def test_relayed_rate_limit_holds_back_direct_calls_only(spotify: Rig) -> None:
    """
    A relayed 429 arms the session's cooldown for its direct calls.

    Other user requests the proxy answers carry on meanwhile, and the limited request is
    retried in its turn.
    """
    rig = spotify
    rig.proxy.answers.append(RELAYED_429)
    throttler = RecordingThrottler(rate_limit=100, period=1, initial_backoff=1)
    session = _make_session(rig, shared_app=True, throttler=throttler)
    started = time.monotonic()
    limited = asyncio.create_task(session.get("artists/abc"))
    while throttler.cooldown_remaining == 0:
        await asyncio.sleep(0.01)
    assert await asyncio.wait_for(session.get("albums/abc"), 1) == PROXIED_BODY
    direct = asyncio.create_task(session.get("me"))
    await asyncio.sleep(0.5)
    assert rig.provider.requests == []
    assert await direct == DIRECT_BODY
    assert await limited == PROXIED_BODY
    assert time.monotonic() - started >= 2


def _break_proxy(answer: Answer) -> Callable[[Rig, pytest.MonkeyPatch], None]:
    """Return a setup that makes the proxy answer every request with the given answer."""

    def _setup(rig: Rig, _monkeypatch: pytest.MonkeyPatch) -> None:
        rig.proxy.default_answer = answer

    return _setup


def _time_out(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(controller, "PROXY_TIMEOUT", aiohttp.ClientTimeout(total=0.1))
    rig.proxy.default_answer = Answer(delay=0.5)


def _open_breaker(rig: Rig, _monkeypatch: pytest.MonkeyPatch) -> None:
    for _ in range(3):
        rig.controller._breaker.record_failure()


def _unregister(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _refuse(_rejected: str | None = None) -> str:
        raise ProxyUnavailableError("not_registered")

    monkeypatch.setattr(rig.controller._client, "get_token", _refuse)


def _switch_off(rig: Rig, _monkeypatch: pytest.MonkeyPatch) -> None:
    # an inactive proxy installs no middleware on the shared session
    rig.controller._base_url = ""
    rig.mass.http_session._middlewares = rig.mass.http_session._middlewares[-1:]


def _use_up_budget(rig: Rig, _monkeypatch: pytest.MonkeyPatch) -> None:
    rig.controller._budget_wait_until = time.monotonic() + 120
    rig.proxy.default_answer = BUDGET_429


PROXY_STATES: dict[str, Callable[[Rig, pytest.MonkeyPatch], None]] = {
    "answers": _break_proxy(Answer()),
    "not served": _break_proxy(Answer(404, {}, {"message": "Unknown provider"})),
    "refused": _break_proxy(Answer(400, {}, {"message": "Remove: header 'x'"})),
    "unauthorized twice": _break_proxy(Answer(401, {}, {"message": "invalid token"})),
    "502": _break_proxy(Answer(502, {"X-Cache": "MISS"}, {"error": "Upstream failed"})),
    "5xx of the proxy": _break_proxy(Answer(504, {}, {"message": "Gateway Timeout"})),
    "503 of the proxy": _break_proxy(
        Answer(503, {"X-Cache": "MISS"}, {"error": "Not served; retry"})
    ),
    "timeout": _time_out,
    "breaker open": _open_breaker,
    "not registered": _unregister,
    "proxy off": _switch_off,
    "budget used up": _use_up_budget,
}


@pytest.mark.parametrize("state", list(PROXY_STATES))
@pytest.mark.parametrize("endpoint", ["artists/abc", "me"])
@pytest.mark.parametrize("priority", list(RequestPriority))
async def test_nothing_reaches_spotify_without_a_slot(
    spotify: Rig,
    direct_calls: list[bool],
    monkeypatch: pytest.MonkeyPatch,
    priority: RequestPriority,
    endpoint: str,
    state: str,
) -> None:
    """Whatever the proxy does, every request that goes to Spotify directly holds a slot."""
    rig = spotify
    PROXY_STATES[state](rig, monkeypatch)
    session = _make_session(rig, shared_app=True, throttler=RecordingThrottler(rate_limit=100))
    with request_priority(priority), contextlib.suppress(MusicAssistantError):
        await session.get(endpoint)
    # a direct call the recording middleware did not see came from the try
    assert len(rig.provider.requests) == len(direct_calls)
    assert all(direct_calls)
    if endpoint == "me":
        assert len(direct_calls) == 1


def _make_session(
    rig: Rig, shared_app: bool, throttler: ThrottlerManager | None = None
) -> SpotifySession:
    """
    Return a Spotify session that sends its requests through the rig's shared http session.

    :param rig: The rig whose shared http session and provider proxy to use.
    :param shared_app: Return the session of the shared client instead of a custom Client ID.
    :param throttler: Throttler of the session, one that never holds back when omitted.
    """
    mass = MagicMock()
    mass.metadata.locale = "en_US"
    mass.http_session = rig.mass.http_session
    mass.provider_proxy = rig.controller
    return SpotifySession(
        mass,
        MagicMock(),
        "global" if shared_app else "dev",
        "shared client" if shared_app else "custom Client ID",
        throttler or ThrottlerManager(rate_limit=100, period=1),
        get_auth=AsyncMock(return_value={"access_token": USER_TOKEN}),
        on_unauthorized=MagicMock(),
        get_country=lambda: "NL",
        has_fallback=not shared_app,
        shared_app=shared_app,
    )
