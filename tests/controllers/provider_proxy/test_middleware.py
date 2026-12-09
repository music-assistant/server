"""The middleware: which requests go through the proxy, and what each answer of the proxy does."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any

import aiohttp
import pytest
from aiohttp import hdrs
from music_assistant_models.errors import RetriesExhausted
from yarl import URL

from music_assistant.controllers.provider_proxy import controller, routes
from music_assistant.controllers.provider_proxy.controller import ProxyBudgetUsedUpError
from music_assistant.helpers.throttle_retry import (
    RequestPriority,
    ThrottlerManager,
    is_rate_limit_error,
    request_priority,
    throttle_with_retries,
)

from .conftest import BUDGET_429, DIRECT_BODY, PROXIED_BODY, Answer, make_route

if TYPE_CHECKING:
    from .conftest import ManualClock, Rig

# the proxy's own refusals carry no X-Cache header
SHARED_404 = Answer(404, {}, {"statusCode": 404, "message": "Unknown provider"})


class ThrottledProvider:
    """A provider that sends its requests through a throttler with retries."""

    def __init__(self, rig: Rig) -> None:
        """Initialize."""
        self.rig = rig
        self.logger = logging.getLogger(__name__)
        self.throttler = ThrottlerManager(rate_limit=10)

    @throttle_with_retries
    async def get_json(self, path: str) -> Any:
        """Send a GET to the fake provider, return the JSON body."""
        return await self.rig.get_json(path)


@pytest.fixture
async def registered(rig: Rig) -> Rig:
    """Return the rig with the controller's key registered."""
    await rig.register()
    return rig


# the response of the proxy is handed to the caller as its own


async def test_served(registered: Rig) -> None:
    """A served request returns the proxy's answer with the app's key and the rest stripped."""
    rig = registered
    url = URL(f"{rig.url('/api/get')}?q=a%2Fb+c&api_key=secret&n=1", encoded=True)
    headers = {
        "X-Api-Key": "secret",
        "Accept": "application/json",
        "Accept-Language": "nl-NL",
        "X-Other": "kept-direct",
    }
    async with rig.mass.http_session.get(url, headers=headers) as resp:
        assert resp.status == 200
        assert await resp.json() == PROXIED_BODY
    [seen] = rig.proxy.requests
    assert seen.raw_path == "/v1/test/api/get?q=a%2Fb+c&n=1"
    assert seen.headers["Authorization"] == "Bearer token-1"
    assert seen.headers["Accept"] == "application/json"
    assert seen.headers["Accept-Language"] == "nl-NL"
    assert "X-Api-Key" not in seen.headers
    assert "X-Other" not in seen.headers
    assert rig.provider.requests == []
    assert rig.counters() == {"miss": 1}


async def test_served_releases_the_connection(registered: Rig) -> None:
    """The handed-over response frees its connection, read or not, with or without a context."""
    rig = registered
    for _ in range(3):
        async with asyncio.timeout(2), rig.mass.http_session.get(rig.url("/api/get")):
            pass
        async with asyncio.timeout(2):
            resp = await rig.mass.http_session.get(rig.url("/api/get"))
            await resp.read()
            resp.release()
    assert len(rig.proxy.requests) == 6


async def test_relative_redirect_follows_against_the_provider(registered: Rig) -> None:
    """A relayed redirect with a relative Location is followed against the provider's URL."""
    rig = registered
    rig.proxy.answers.append(Answer(302, {"X-Cache": "MISS", "Location": "/api/moved"}, None))
    assert await rig.get_json("/api/get") == PROXIED_BODY
    assert [seen.raw_path for seen in rig.proxy.requests] == [
        "/v1/test/api/get",
        "/v1/test/api/moved",
    ]
    assert rig.provider.requests == []


async def test_raise_for_status_on_relayed_error(registered: Rig) -> None:
    """raise_for_status applies to a relayed error, and its connection is freed."""
    rig = registered
    for _ in range(2):
        rig.proxy.answers.append(Answer(404, {"X-Cache": "MISS"}, {"error": "not found"}))
        with pytest.raises(aiohttp.ClientResponseError) as err:
            async with (
                asyncio.timeout(2),
                rig.mass.http_session.get(rig.url("/api/get"), raise_for_status=True),
            ):
                pass
        assert err.value.status == 404
    assert rig.provider.requests == []


async def test_relayed_error_holds_no_proxy_token(registered: Rig) -> None:
    """The error raise_for_status raises for a relayed answer does not show the proxy token."""
    rig = registered
    rig.proxy.answers.append(Answer(404, {"X-Cache": "MISS"}, {"error": "not found"}))
    with pytest.raises(aiohttp.ClientResponseError) as err:
        await rig.get_json("/api/get", raise_for_status=True)
    token = rig.controller._client._token
    assert token
    assert token not in repr(err.value)
    assert token not in str(err.value)


async def test_streamed_body(registered: Rig) -> None:
    """A large answer through the proxy streams in full, its request info without the token."""
    rig = registered
    body = [{"n": n, "text": "x" * 100} for n in range(5000)]
    rig.proxy.answers.append(Answer(body=body))
    async with rig.mass.http_session.get(rig.url("/api/get")) as resp:
        assert hdrs.AUTHORIZATION not in resp.request_info.headers
        chunks = [chunk async for chunk in resp.content.iter_chunked(4096)]
    assert len(chunks) > 1
    assert json.loads(b"".join(chunks)) == body


async def test_head_stays_direct(registered: Rig) -> None:
    """A HEAD request goes directly: some refusals of the proxy are told apart by their body."""
    rig = registered
    async with rig.mass.http_session.head(rig.url("/api/get")) as resp:
        assert resp.status == 200
    assert rig.proxy.requests == []
    assert [seen.method for seen in rig.provider.requests] == ["HEAD"]


async def test_proxy_leg_uses_the_verified_session(registered: Rig) -> None:
    """A request on the session without certificate checks reaches the proxy through the other."""
    rig = registered
    sent: dict[str, list[str]] = {"verified": [], "no_ssl": []}

    def recorder(name: str) -> aiohttp.TraceConfig:
        async def on_request_start(_session: Any, _ctx: Any, params: Any) -> None:
            sent[name].append(params.url.path)

        trace = aiohttp.TraceConfig()
        trace.on_request_start.append(on_request_start)
        trace.freeze()
        return trace

    rig.mass.http_session._trace_configs.append(recorder("verified"))
    rig.mass.http_session_no_ssl._trace_configs.append(recorder("no_ssl"))
    async with rig.mass.http_session_no_ssl.get(rig.url("/api/get")) as resp:
        assert await resp.json() == PROXIED_BODY
    assert sent == {"verified": ["/token", "/v1/test/api/get"], "no_ssl": ["/api/get"]}


async def test_caller_timeout_ends_the_request(registered: Rig) -> None:
    """The caller's own timeout covers the proxy, and raises instead of going directly."""
    rig = registered
    rig.proxy.answers.append(Answer(delay=0.5))
    with pytest.raises(TimeoutError):
        await rig.get_json("/api/get", timeout=aiohttp.ClientTimeout(total=0.1))
    assert rig.provider.requests == []


# requests that stay direct


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("GET", "/other", {}),
        ("GET", "/api", {}),
        ("POST", "/api/get", {}),
        ("GET", "/api/get", {"data": b"body"}),
        ("GET", "/api/get", {"headers": {"Range": "bytes=0-"}}),
        ("GET", "/api/get", {"headers": {"client_key": "personal"}}),
        ("GET", "/api/get?user_token=personal", {}),
        ("GET", "/api/get?USER_TOKEN=personal", {}),
        ("GET", "/api/get?access_token=user", {}),
        ("GET", "/api/get?Token=user", {}),
        ("GET", "/api/get?sk=session&api_sig=signed", {}),
        ("GET", "/api/get", {"headers": {"Authorization": "Bearer user"}}),
        ("GET", "/api/get", {"headers": {"Cookie": "session=user"}}),
    ],
)
async def test_stays_direct(
    registered: Rig, method: str, path: str, kwargs: dict[str, Any]
) -> None:
    """A request the table does not name, or one that carries a credential, stays direct."""
    rig = registered
    async with rig.mass.http_session.request(method, rig.url(path), **kwargs) as resp:
        assert await resp.json() == DIRECT_BODY
    assert rig.proxy.requests == []
    assert rig.counters() == {}


async def test_cloudflare_bot_cookie_never_reaches_the_proxy(registered: Rig) -> None:
    """A request with only Cloudflare's bot cookie goes through the proxy, without the cookie."""
    rig = registered
    assert await rig.get_json("/api/get", headers={"Cookie": "__cf_bm=bot"}) == PROXIED_BODY
    [seen] = rig.proxy.requests
    assert hdrs.COOKIE not in seen.headers
    assert rig.provider.requests == []


async def test_prefix_matches_whole_segments(
    registered: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prefix without a trailing slash matches itself and below, not a longer segment."""
    rig = registered
    monkeypatch.setattr(
        routes, "ROUTES", (make_route(rig.provider_server, path_prefixes=("/api/get",)),)
    )
    assert await rig.get_json("/api/getx") == DIRECT_BODY
    assert await rig.get_json("/api/get") == PROXIED_BODY
    assert await rig.get_json("/api/get/1") == PROXIED_BODY
    assert len(rig.proxy.requests) == 2


async def test_app_key_in_authorization_is_replaced(
    registered: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An Authorization header the route names as the app's key goes through, replaced."""
    rig = registered
    monkeypatch.setattr(
        routes,
        "ROUTES",
        (make_route(rig.provider_server, app_key_headers=frozenset({"authorization"})),),
    )
    headers = {"Authorization": "Bearer app-key"}
    assert await rig.get_json("/api/get", headers=headers) == PROXIED_BODY
    assert rig.proxy.requests[0].headers["Authorization"] == "Bearer token-1"


async def test_app_key_in_a_credential_parameter_is_stripped(
    registered: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A credential parameter the route names as the app's key goes through, without it."""
    rig = registered
    monkeypatch.setattr(
        routes, "ROUTES", (make_route(rig.provider_server, app_key_params=frozenset({"token"})),)
    )
    assert await rig.get_json("/api/get?TOKEN=app-key&q=1") == PROXIED_BODY
    assert rig.proxy.requests[0].raw_path == "/v1/test/api/get?q=1"


@pytest.mark.parametrize("login", ["Authorization", "X-User-Login"])
async def test_login_to_the_shared_app_never_reaches_the_proxy(
    registered: Rig, monkeypatch: pytest.MonkeyPatch, login: str
) -> None:
    """A request made on the shared app goes through the proxy without the user's login."""
    rig = registered
    route = make_route(rig.provider_server, shared_app_login_headers=frozenset({login.lower()}))
    monkeypatch.setattr(routes, "ROUTES", (route,))
    with routes.on_shared_app():
        assert await rig.get_json("/api/get", headers={login: "user-login"}) == PROXIED_BODY
    [seen] = rig.proxy.requests
    assert seen.headers["Authorization"] == "Bearer token-1"
    assert not any("user-login" in value for value in seen.headers.values())
    assert rig.provider.requests == []


@pytest.mark.parametrize("login", ["Authorization", "X-User-Login"])
async def test_login_to_the_shared_app_stays_direct_on_another_app(
    registered: Rig, monkeypatch: pytest.MonkeyPatch, login: str
) -> None:
    """A request with the login that is not made on the shared app goes directly with it."""
    rig = registered
    route = make_route(rig.provider_server, shared_app_login_headers=frozenset({login}))
    monkeypatch.setattr(routes, "ROUTES", (route,))
    assert await rig.get_json("/api/get", headers={login: "user-login"}) == DIRECT_BODY
    with routes.on_shared_app(False):
        assert await rig.get_json("/api/get", headers={login: "user-login"}) == DIRECT_BODY
    assert rig.proxy.requests == []
    assert [seen.headers[login] for seen in rig.provider.requests] == ["user-login"] * 2


async def test_direct_fallback_keeps_the_login_to_the_shared_app(
    registered: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request made on the shared app that the proxy cannot serve goes directly with its login."""
    rig = registered
    route = make_route(rig.provider_server, shared_app_login_headers=frozenset({"Authorization"}))
    monkeypatch.setattr(routes, "ROUTES", (route,))
    rig.proxy.answers.append(Answer(502, {"X-Cache": "MISS"}, {"error": "Upstream request failed"}))
    headers = {"Authorization": "Bearer user-login"}
    with routes.on_shared_app():
        assert await rig.get_json("/api/get", headers=headers) == DIRECT_BODY
    assert rig.proxy.requests[0].headers["Authorization"] == "Bearer token-1"
    assert rig.provider.requests[0].headers["Authorization"] == "Bearer user-login"
    assert rig.counters() == {"fallback_proxy_error": 1}


async def test_not_registered_goes_direct(rig: Rig) -> None:
    """Until the key is registered, a routed request goes directly."""
    assert await rig.get_json("/api/get") == DIRECT_BODY
    assert rig.proxy.requests == []
    assert rig.counters() == {"fallback_not_registered": 1}


# answers of the proxy


@pytest.mark.parametrize(
    ("answer", "counter"),
    [
        (Answer(headers={"X-Cache": "HIT"}), "hit"),
        (Answer(headers={"X-Cache": "STALE", "Age": "999999"}), "stale"),
        (Answer(404, {"X-Cache": "MISS"}, {"error": "not found"}), "miss"),
        (Answer(429, {"X-Cache": "MISS"}, {"error": "slow down"}), "miss"),
        (Answer(500, {"X-Cache": "MISS"}, {"error": "Upstream request failed"}), "miss"),
        (Answer(503, {"X-Cache": "MISS", "Retry-After": "30"}, {"error": "busy"}), "miss"),
    ],
)
async def test_provider_answers_are_handed_over(
    registered: Rig, answer: Answer, counter: str
) -> None:
    """An answer that carries X-Cache is the provider's, and reaches the caller as it is."""
    rig = registered
    rig.proxy.answers.append(answer)
    async with rig.mass.http_session.get(rig.url("/api/get")) as resp:
        assert resp.status == answer.status
        assert all(resp.headers[name] == value for name, value in answer.headers.items())
        assert await resp.json() == answer.body
    assert rig.provider.requests == []
    assert rig.counters() == {counter: 1}


async def test_shared_404_is_not_served_for_an_hour(registered: Rig, clock: ManualClock) -> None:
    """The proxy's own 404 sends the request directly, and the next ones without asking."""
    rig = registered
    rig.proxy.answers.append(SHARED_404)
    assert await rig.get_json("/api/get") == DIRECT_BODY
    assert await rig.get_json("/api/get") == DIRECT_BODY
    assert len(rig.proxy.requests) == 1
    assert len(rig.provider.requests) == 2
    assert rig.counters() == {"fallback_not_served": 2}
    clock.now += 3601
    assert await rig.get_json("/api/get") == PROXIED_BODY


async def test_proxy_400_refuses_the_route(
    registered: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """The proxy's own 400 is a mistake in the table: the route goes direct until a restart."""
    rig = registered
    rig.proxy.answers.append(Answer(400, {}, {"message": "Remove: header 'x-api-key'"}))
    with caplog.at_level(logging.WARNING):
        assert await rig.get_json("/api/get") == DIRECT_BODY
        assert await rig.get_json("/api/get") == DIRECT_BODY
    assert len(rig.proxy.requests) == 1
    assert rig.counters() == {"fallback_refused": 2}
    assert len([rec for rec in caplog.records if "refused a request of test" in rec.message]) == 1


@pytest.mark.parametrize(
    "refusal",
    [
        Answer(401, {"WWW-Authenticate": 'Bearer error="invalid_token"'}, {"message": "expired"}),
        Answer(400, {}, {"message": "Remove: header 'authorization'"}),
    ],
)
async def test_refused_token_is_renewed_once(registered: Rig, refusal: Answer) -> None:
    """A refused token is replaced by a new one, and the request tried once more."""
    rig = registered
    rig.proxy.answers.append(refusal)
    assert await rig.get_json("/api/get") == PROXIED_BODY
    assert [seen.headers["Authorization"] for seen in rig.proxy.requests] == [
        "Bearer token-1",
        "Bearer token-2",
    ]
    assert rig.provider.requests == []


async def test_second_refused_token_goes_direct(registered: Rig) -> None:
    """When the new token is refused too, the request goes directly."""
    rig = registered
    rig.proxy.answers.extend([Answer(401, {}, {}), Answer(401, {}, {})])
    assert await rig.get_json("/api/get") == DIRECT_BODY
    assert len(rig.proxy.requests) == 2
    assert rig.counters() == {"fallback_unauthorized": 1}


async def test_budget_429_background_waits(registered: Rig) -> None:
    """Background work gets the budget wait, and during it is refused without a request."""
    rig = registered
    rig.proxy.answers.append(BUDGET_429)
    with request_priority(RequestPriority.LOW):
        with pytest.raises(ProxyBudgetUsedUpError) as err:
            await rig.get_json("/api/get")
        assert err.value.backoff_time == 120
        with pytest.raises(ProxyBudgetUsedUpError) as err:
            await rig.get_json("/api/get")
        assert 0 < err.value.backoff_time <= 120
    assert len(rig.proxy.requests) == 1
    assert rig.provider.requests == []
    assert rig.counters() == {"budget_limited": 2}


async def test_budget_429_user_request_with_shared_key_waits(registered: Rig) -> None:
    """A user request whose direct call spends a shared key gets the budget wait too."""
    rig = registered
    rig.proxy.answers.append(BUDGET_429)
    with pytest.raises(ProxyBudgetUsedUpError):
        await rig.get_json("/api/get")
    assert rig.provider.requests == []
    # a user request keeps asking the proxy while the budget is used up: hits stay free
    rig.proxy.answers.append(Answer(headers={"X-Cache": "HIT"}))
    assert await rig.get_json("/api/get") == PROXIED_BODY
    assert len(rig.proxy.requests) == 2


async def test_budget_429_user_request_without_shared_key_goes_direct(
    registered: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user request whose direct call spends no shared key goes directly."""
    rig = registered
    route = make_route(rig.provider_server, direct_spends_shared_key=False)
    monkeypatch.setattr(routes, "ROUTES", (route,))
    rig.proxy.answers.append(BUDGET_429)
    assert await rig.get_json("/api/get") == DIRECT_BODY
    assert rig.counters() == {"fallback_budget": 1}
    # background work of the same route still waits
    with request_priority(RequestPriority.LOW), pytest.raises(ProxyBudgetUsedUpError):
        await rig.get_json("/api/get")
    assert len(rig.proxy.requests) == 1


async def test_budget_wait_outlasts_a_failing_proxy(registered: Rig) -> None:
    """While the budget wait lasts, a failing proxy sends no request directly with a shared key."""
    rig = registered
    rig.proxy.answers.append(BUDGET_429)
    with pytest.raises(ProxyBudgetUsedUpError):
        await rig.get_json("/api/get")
    rig.proxy.default_answer = Answer(504, {}, {"message": "Gateway Timeout"})
    with pytest.raises(ProxyBudgetUsedUpError) as err:
        await rig.get_json("/api/get")
    assert 0 < err.value.backoff_time <= 120
    assert len(rig.proxy.requests) == 2
    assert rig.provider.requests == []
    assert rig.counters() == {"budget_limited": 2}


async def test_shorter_budget_wait_does_not_end_the_wait(
    registered: Rig, clock: ManualClock
) -> None:
    """A later 429 with a shorter Retry-After does not end the budget wait sooner."""
    rig = registered
    rig.proxy.answers.extend([BUDGET_429, Answer(429, {"Retry-After": "1"}, BUDGET_429.body)])
    with pytest.raises(ProxyBudgetUsedUpError):
        await rig.get_json("/api/get")
    with pytest.raises(ProxyBudgetUsedUpError) as err:
        await rig.get_json("/api/get")
    assert err.value.backoff_time == 120
    clock.now += 2
    with request_priority(RequestPriority.LOW), pytest.raises(ProxyBudgetUsedUpError):
        await rig.get_json("/api/get")
    assert len(rig.proxy.requests) == 2


async def test_budget_wait_ends(registered: Rig, clock: ManualClock) -> None:
    """Background work goes to the proxy again once the wait is over."""
    rig = registered
    rig.proxy.answers.append(BUDGET_429)
    with request_priority(RequestPriority.LOW):
        with pytest.raises(ProxyBudgetUsedUpError):
            await rig.get_json("/api/get")
        clock.now += 121
        assert await rig.get_json("/api/get") == PROXIED_BODY


async def test_budget_wait_arms_no_provider_cooldown(registered: Rig) -> None:
    """A budget wait sets no cooldown on the provider's throttler, so its other calls go ahead."""
    rig = registered
    provider = ThrottledProvider(rig)
    rig.proxy.answers.append(BUDGET_429)
    with request_priority(RequestPriority.LOW):
        # the 429 starts the wait, during which the next call is refused without a request
        for _ in range(2):
            with pytest.raises(RetriesExhausted) as err:
                await provider.get_json("/api/get")
            assert err.value.translation_key == "rate_limited_minutes"
    assert len(rig.proxy.requests) == 1
    assert provider.throttler.cooldown_remaining == 0
    # a direct call goes ahead, and so does a user request, which still asks the proxy
    assert await provider.get_json("/other") == DIRECT_BODY
    assert await provider.get_json("/api/get") == PROXIED_BODY


async def test_short_budget_wait_keeps_the_rate_limit_message(registered: Rig) -> None:
    """A budget wait that uses up the last attempt still ends in the rate limit message."""
    rig = registered
    provider = ThrottledProvider(rig)
    provider.throttler = ThrottlerManager(rate_limit=10, low_priority_retry_attempts=1)
    rig.proxy.answers.append(Answer(429, {"Retry-After": "30"}, BUDGET_429.body))
    with request_priority(RequestPriority.LOW), pytest.raises(RetriesExhausted) as err:
        await provider.get_json("/api/get")
    assert is_rate_limit_error(err.value)
    assert provider.throttler.cooldown_remaining == 0


async def test_502_opens_the_route_breaker(registered: Rig, clock: ManualClock) -> None:
    """A 502 goes direct; three in a row stop asking the proxy for the route until a pause ends."""
    rig = registered
    rig.proxy.default_answer = Answer(
        502, {"X-Cache": "MISS"}, {"error": "Upstream request failed"}
    )
    for _ in range(4):
        assert await rig.get_json("/api/get") == DIRECT_BODY
    assert len(rig.proxy.requests) == 3
    assert rig.counters() == {"fallback_proxy_error": 3, "fallback_breaker_open": 1}
    # the global breaker stays closed: the proxy itself answers
    assert not rig.controller._breaker.is_open
    clock.now += 61
    rig.proxy.default_answer = Answer()
    assert await rig.get_json("/api/get") == PROXIED_BODY
    assert not rig.controller._route_breakers["test"].is_open


async def test_proxy_503_goes_direct_without_breaker(registered: Rig) -> None:
    """The proxy's own 503 goes direct each time, and opens no breaker."""
    rig = registered
    rig.proxy.default_answer = Answer(
        503, {"X-Cache": "MISS", "Retry-After": "1"}, {"error": "Not served; retry"}
    )
    for _ in range(4):
        assert await rig.get_json("/api/get") == DIRECT_BODY
    assert len(rig.proxy.requests) == 4
    assert rig.counters() == {"fallback_proxy_error": 4}
    assert not rig.controller._breaker.is_open


@pytest.mark.parametrize(
    ("answer", "proxy_requests", "reason"),
    [
        (Answer(504, {}, {"message": "Gateway Timeout"}), 3, "proxy_error"),
        (Answer(502, {}, {"message": "Bad Gateway"}), 3, "proxy_error"),
        (Answer(401, {}, {"message": "invalid token"}), 6, "unauthorized"),
    ],
)
async def test_proxy_failures_open_the_breaker(
    registered: Rig, answer: Answer, proxy_requests: int, reason: str
) -> None:
    """A 5xx without X-Cache, or a refused new token, three times in a row opens its breaker."""
    rig = registered
    rig.proxy.default_answer = answer
    for _ in range(4):
        assert await rig.get_json("/api/get") == DIRECT_BODY
    assert len(rig.proxy.requests) == proxy_requests
    assert rig.counters() == {f"fallback_{reason}": 3, "fallback_breaker_open": 1}
    assert rig.controller._breaker.is_open


async def test_proxy_timeout_goes_direct(registered: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A proxy slower than its own timeout is passed by, within the caller's timeout."""
    rig = registered
    monkeypatch.setattr(controller, "PROXY_TIMEOUT", aiohttp.ClientTimeout(total=0.1))
    rig.proxy.answers.append(Answer(delay=0.5))
    assert await rig.get_json("/api/get", timeout=aiohttp.ClientTimeout(total=5)) == DIRECT_BODY
    assert rig.counters() == {"fallback_unreachable": 1}


async def test_unreachable_proxy_opens_the_breaker(registered: Rig, clock: ManualClock) -> None:
    """An unreachable proxy is passed by; three failures stop asking it until a pause ends."""
    rig = registered
    # a valid token is held, so only the provider requests fail
    assert await rig.get_json("/api/get") == PROXIED_BODY
    await rig.proxy_server.close()
    for _ in range(4):
        assert await rig.get_json("/api/get") == DIRECT_BODY
    assert rig.counters() == {
        "miss": 1,
        "fallback_unreachable": 3,
        "fallback_breaker_open": 1,
    }
    assert rig.controller._breaker.is_open
    # once the pause is over one request tries the proxy again, and a failure doubles the pause
    clock.now += 61
    assert await rig.get_json("/api/get") == DIRECT_BODY
    assert rig.controller._breaker.seconds_left == 120


async def test_unreachable_token_endpoint_counts_as_failure(rig: Rig) -> None:
    """A token request that cannot reach the proxy counts towards its breaker."""
    await rig.register()
    await rig.proxy_server.close()
    for _ in range(4):
        assert await rig.get_json("/api/get") == DIRECT_BODY
    assert rig.counters() == {"fallback_unreachable": 3, "fallback_breaker_open": 1}


async def test_requests_sharing_a_failed_token_request_count_once(rig: Rig) -> None:
    """Requests that waited for one failed token request count as one failure of the proxy."""
    await rig.register()
    await rig.proxy_server.close()
    results = await asyncio.gather(*(rig.get_json("/api/get") for _ in range(3)))
    assert results == [DIRECT_BODY] * 3
    assert not rig.controller._breaker.is_open
    # two more failed token requests make three in a row, which opens the breaker
    for _ in range(3):
        assert await rig.get_json("/api/get") == DIRECT_BODY
    assert rig.counters() == {"fallback_unreachable": 5, "fallback_breaker_open": 1}
