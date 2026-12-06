"""The proxy-only middlewares: a request only the proxy may answer never goes to the provider."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import aiohttp
import pytest

from music_assistant.controllers.provider_proxy import (
    ProxyBudgetUsedUpError,
    ProxyUnavailableError,
    controller,
    routes,
)
from music_assistant.helpers.throttle_retry import RequestPriority, request_priority

from .conftest import BUDGET_429, PROXIED_BODY, Answer, make_route

if TYPE_CHECKING:
    from collections.abc import Callable

    from .conftest import Rig


@pytest.fixture
async def registered(rig: Rig) -> Rig:
    """Return the rig with the controller's key registered."""
    await rig.register()
    return rig


async def _get_proxy_only(rig: Rig, path: str) -> object:
    """Send a GET to the fake provider with the proxy-only middlewares, return the JSON body."""
    async with rig.mass.http_session.get(
        rig.url(path), middlewares=rig.controller.proxy_only_middlewares
    ) as resp:
        return await resp.json()


def _inactive(rig: Rig, _monkeypatch: pytest.MonkeyPatch) -> None:
    rig.controller._base_url = ""


def _not_registered(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _refuse(_rejected: str | None = None) -> str:
        raise ProxyUnavailableError("not_registered")

    monkeypatch.setattr(rig.controller._client, "get_token", _refuse)


def _breaker_open(rig: Rig, _monkeypatch: pytest.MonkeyPatch) -> None:
    for _ in range(3):
        rig.controller._breaker.record_failure()


def _timeout(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(controller, "PROXY_TIMEOUT", aiohttp.ClientTimeout(total=0.1))
    rig.proxy.default_answer = Answer(delay=0.5)


def _answers(answer: Answer) -> Callable[[Rig, pytest.MonkeyPatch], None]:
    def _set(rig: Rig, _monkeypatch: pytest.MonkeyPatch) -> None:
        rig.proxy.default_answer = answer

    return _set


@pytest.mark.parametrize(
    ("path", "setup", "reason"),
    [
        ("/api/get", _inactive, "inactive"),
        ("/other", _answers(Answer()), "not_routed"),
        ("/api/get", _not_registered, "not_registered"),
        ("/api/get", _breaker_open, "breaker_open"),
        ("/api/get", _timeout, "unreachable"),
        ("/api/get", _answers(Answer(404, {}, {"message": "Unknown provider"})), "not_served"),
        ("/api/get", _answers(Answer(400, {}, {"message": "Remove: header 'x'"})), "refused"),
        ("/api/get", _answers(Answer(401, {}, {"message": "invalid token"})), "unauthorized"),
        ("/api/get", _answers(Answer(502, {"X-Cache": "MISS"}, {})), "proxy_error"),
        ("/api/get", _answers(Answer(504, {}, {"message": "Gateway Timeout"})), "proxy_error"),
        (
            "/api/get",
            _answers(Answer(503, {"X-Cache": "MISS"}, {"error": "Not served; retry"})),
            "proxy_error",
        ),
    ],
    ids=[
        "inactive",
        "not routed",
        "not registered",
        "breaker open",
        "timeout",
        "not served",
        "refused",
        "unauthorized twice",
        "502",
        "5xx of the proxy",
        "503 of the proxy",
    ],
)
async def test_never_goes_to_the_provider(
    registered: Rig,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    setup: Callable[[Rig, pytest.MonkeyPatch], None],
    reason: str,
) -> None:
    """When the proxy cannot answer, the request raises and is not sent to the provider."""
    rig = registered
    setup(rig, monkeypatch)
    with pytest.raises(ProxyUnavailableError) as err:
        await _get_proxy_only(rig, path)
    assert err.value.reason == reason
    assert rig.provider.requests == []
    # the request that goes the usual way afterwards counts its own fallback, this one none
    assert not any(name.startswith("fallback_") for name in rig.counters())


async def test_answer_of_the_proxy_is_returned(registered: Rig) -> None:
    """The provider's answer through the proxy is handed to the caller."""
    rig = registered
    assert await _get_proxy_only(rig, "/api/get") == PROXIED_BODY
    assert len(rig.proxy.requests) == 1
    assert rig.provider.requests == []


@pytest.mark.parametrize(
    ("location", "proxy_requests"), [("/api/moved", 2), ("/other", 1)], ids=["routed", "other"]
)
async def test_redirect_never_goes_to_the_provider(
    registered: Rig, location: str, proxy_requests: int
) -> None:
    """A relayed redirect goes through the proxy too, or raises when the proxy cannot follow it."""
    rig = registered
    rig.proxy.answers.append(Answer(302, {"X-Cache": "MISS", "Location": location}, None))
    if proxy_requests == 2:
        assert await _get_proxy_only(rig, "/api/get") == PROXIED_BODY
    else:
        with pytest.raises(ProxyUnavailableError, match="not_routed"):
            await _get_proxy_only(rig, "/api/get")
    assert len(rig.proxy.requests) == proxy_requests
    assert rig.provider.requests == []


@pytest.mark.parametrize("priority", list(RequestPriority))
async def test_used_up_budget_ends_the_request(registered: Rig, priority: RequestPriority) -> None:
    """During a used-up budget the request ends with the wait, as its direct call would spend it."""
    rig = registered
    rig.proxy.answers.append(BUDGET_429)
    with request_priority(priority), pytest.raises(ProxyBudgetUsedUpError) as err:
        await _get_proxy_only(rig, "/api/get")
    assert err.value.backoff_time == 120
    assert err.value.translation_key == "rate_limited_minutes"
    assert err.value.translation_args == [2]
    # a failing proxy during the wait ends the request the same way
    rig.proxy.default_answer = Answer(504, {}, {"message": "Gateway Timeout"})
    with request_priority(priority), pytest.raises(ProxyBudgetUsedUpError):
        await _get_proxy_only(rig, "/api/get")
    assert rig.provider.requests == []
    assert rig.counters() == {"budget_limited": 2}


async def test_used_up_budget_without_shared_key_ends_the_try(
    registered: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A route whose direct call spends no shared key may go the usual way after the try."""
    rig = registered
    monkeypatch.setattr(
        routes, "ROUTES", (make_route(rig.provider_server, direct_spends_shared_key=False),)
    )
    rig.controller._budget_wait_until = time.monotonic() + 120
    rig.proxy.default_answer = Answer(504, {}, {"message": "Gateway Timeout"})
    with pytest.raises(ProxyUnavailableError, match="proxy_error"):
        await _get_proxy_only(rig, "/api/get")
    assert rig.provider.requests == []
