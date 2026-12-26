"""A fake provider proxy and a fake provider, around an active provider proxy controller."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import BaseTestServer, TestServer

from music_assistant.controllers.provider_proxy import (
    ProviderProxyController,
    breaker,
    client,
    routes,
)
from music_assistant.controllers.provider_proxy import controller as controller_module
from music_assistant.controllers.provider_proxy.client import ProxyUnavailableError
from music_assistant.controllers.provider_proxy.constants import (
    PROXY_URL_ENV,
    REGISTRATION_TASK_ID,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from yarl import URL

    from music_assistant.mass import MusicAssistant

# a body that only the provider sends, and one that only comes through the proxy
DIRECT_BODY = {"from": "provider"}
PROXIED_BODY = {"from": "proxy"}


@dataclass
class Answer:
    """A scripted answer of the fake proxy."""

    status: int = 200
    headers: dict[str, str] = field(default_factory=lambda: {"X-Cache": "MISS"})
    body: Any = field(default_factory=lambda: PROXIED_BODY)
    delay: float = 0.0


# when the proxy registered a new key: after the end of its rollout, so the key pays a new key's price
NEW_KEY_REGISTERED_AT = 1_900_000_000


def registration_answer(status: int = 201, issued_at: Any = NEW_KEY_REGISTERED_AT) -> Answer:
    """Return the proxy's answer to a registration, naming when it registered the key."""
    return Answer(status, {}, {"client_id": "thumbprint", "client_id_issued_at": issued_at})


# the proxy's own refusal of a request once the install's budget is used up, without X-Cache
BUDGET_429 = Answer(
    429,
    {"Retry-After": "120"},
    {"statusCode": 429, "error": "Too Many Requests", "message": "Request budget exhausted"},
)


@dataclass
class Seen:
    """A request the fake proxy or the fake provider received."""

    method: str
    raw_path: str
    headers: dict[str, str]


class FakeProxy:
    """Answers /register, /token and /v1 from scripts and records every request."""

    def __init__(self) -> None:
        """Initialize with answers that succeed."""
        self.registrations: list[dict[str, Any]] = []
        self.token_requests: list[dict[str, str]] = []
        self.requests: list[Seen] = []
        # scripted answers, used up in order; the default answer follows once they are
        self.register_answers: deque[Answer] = deque()
        self.token_answers: deque[Answer] = deque()
        self.answers: deque[Answer] = deque()
        self.default_answer = Answer()
        self.token_lifetime = 900
        self.app = web.Application()
        self.app.router.add_post("/register", self._register)
        self.app.router.add_post("/token", self._token)
        self.app.router.add_route("*", "/v1/{tail:.*}", self._provider)

    async def _register(self, request: web.Request) -> web.Response:
        self.registrations.append(await request.json())
        answer = self.register_answers.popleft() if self.register_answers else Answer(201, {}, {})
        return await _respond(answer)

    async def _token(self, request: web.Request) -> web.Response:
        self.token_requests.append(dict(await request.post()))  # type: ignore[arg-type]
        if self.token_answers:
            return await _respond(self.token_answers.popleft())
        body = {
            "access_token": f"token-{len(self.token_requests)}",
            "token_type": "Bearer",
            "expires_in": self.token_lifetime,
        }
        return web.json_response(body)

    async def _provider(self, request: web.Request) -> web.Response:
        self.requests.append(Seen(request.method, request.raw_path, dict(request.headers)))
        return await _respond(self.answers.popleft() if self.answers else self.default_answer)


class FakeProvider:
    """A provider that answers every request and records it."""

    def __init__(self) -> None:
        """Initialize."""
        self.requests: list[Seen] = []
        # the body of every answer
        self.body: Any = DIRECT_BODY
        self.app = web.Application()
        self.app.router.add_route("*", "/{tail:.*}", self._answer)

    async def _answer(self, request: web.Request) -> web.Response:
        self.requests.append(Seen(request.method, request.raw_path, dict(request.headers)))
        return web.json_response(self.body)


class ManualClock:
    """A monotonic clock the test moves by hand."""

    def __init__(self) -> None:
        """Initialize at an arbitrary time."""
        self.now = 1000.0

    def __call__(self) -> float:
        """Return the current time."""
        return self.now


@dataclass
class Rig:
    """An active controller between a fake provider and a fake proxy."""

    mass: MusicAssistant
    controller: ProviderProxyController
    proxy: FakeProxy
    provider: FakeProvider
    proxy_server: BaseTestServer
    provider_server: BaseTestServer
    route: routes.Route

    def url(self, path: str) -> URL:
        """Return the fake provider's URL of a path."""
        return self.provider_server.make_url(path)

    async def get_json(self, path: str, **kwargs: Any) -> Any:
        """Send a GET to the fake provider through the shared session, return the JSON body."""
        async with self.mass.http_session.get(self.url(path), **kwargs) as resp:
            return await resp.json()

    async def restart(self) -> None:
        """Replace the controller and the sessions by new ones, as a server restart does."""
        await _close_sessions(self.mass)
        self.controller = _start_controller(self.mass)

    async def register(self) -> None:
        """Register the controller's key with the fake proxy."""
        with pytest.raises(ProxyUnavailableError):
            await self.controller._client.get_token()
        await wait_for_registration(self.mass)
        assert self.controller._client.registered

    async def register_new_key(self, monkeypatch: pytest.MonkeyPatch, age: float) -> None:
        """
        Register the controller's key as a new key the proxy registered age seconds ago.

        :param monkeypatch: Sets the wall clock the price of the key is counted with.
        :param age: Seconds since the proxy registered the key.
        """
        self.proxy.register_answers.append(registration_answer())
        monkeypatch.setattr(client, "time", lambda: NEW_KEY_REGISTERED_AT + age)
        await self.register()

    def counters(self) -> dict[str, int]:
        """Return the counters of the test route."""
        return dict(self.controller._counters[self.route.key])


async def wait_for_registration(mass: MusicAssistant) -> None:
    """Wait for the scheduled registration to run."""
    for _ in range(10):
        await asyncio.sleep(0)
        if task := mass.get_task(REGISTRATION_TASK_ID):
            await task
            return
    raise AssertionError("no registration ran")


def make_route(provider_server: BaseTestServer, **overrides: Any) -> routes.Route:
    """Return a route for the fake provider."""
    values: dict[str, Any] = {
        "key": "test",
        "hosts": frozenset({provider_server.make_url("/").host_port_subcomponent}),
        "path_prefixes": ("/api/",),
        "miss_cost": 1,
        "app_key_headers": frozenset({"X-Api-Key"}),
        "app_key_params": frozenset({"api_key"}),
        "user_credential_headers": frozenset({"client-key"}),
        "user_credential_params": frozenset({"user_token"}),
    }
    return routes.Route(**(values | overrides))


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """Run the breakers and the waits of the controller on a clock the test moves by hand."""
    fake = ManualClock()
    monkeypatch.setattr(breaker, "monotonic", fake)
    monkeypatch.setattr(controller_module, "monotonic", fake)
    return fake


@pytest.fixture
async def rig(mass_minimal: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[Rig]:
    """Run an active controller with one test route, on sessions of one connection each."""
    proxy, provider = FakeProxy(), FakeProvider()
    # the first registration runs at once instead of within the spread
    monkeypatch.setattr(client, "_jitter", lambda _spread: 0)
    async with TestServer(proxy.app) as proxy_server, TestServer(provider.app) as provider_server:
        monkeypatch.setenv(PROXY_URL_ENV, str(proxy_server.make_url("/")))
        route = make_route(provider_server)
        monkeypatch.setattr(routes, "ROUTES", (route,))
        mass = mass_minimal
        controller = _start_controller(mass)
        try:
            yield Rig(mass, controller, proxy, provider, proxy_server, provider_server, route)
        finally:
            mass.cancel_timer(REGISTRATION_TASK_ID)
            mass.cancel_task(REGISTRATION_TASK_ID)
            await _close_sessions(mass)


def _start_controller(mass: MusicAssistant) -> ProviderProxyController:
    """Create the controller, and the shared sessions with its middleware."""
    controller = ProviderProxyController(mass)
    mass.provider_proxy = controller
    # one connection per session: a response that is not released blocks the next request
    mass._http_session = aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(limit=1), middlewares=controller.session_middlewares
    )
    mass._http_session_no_ssl = aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(limit=1), middlewares=controller.session_middlewares
    )
    return controller


async def _close_sessions(mass: MusicAssistant) -> None:
    """Close the shared sessions."""
    for session in (mass._http_session, mass._http_session_no_ssl):
        if session is not None:
            await session.close()


async def _respond(answer: Answer) -> web.Response:
    """Return a scripted answer."""
    if answer.delay:
        await asyncio.sleep(answer.delay)
    return web.json_response(answer.body, status=answer.status, headers=answer.headers)
