"""Sends the catalog and metadata requests the routing table names through the provider proxy."""

from __future__ import annotations

import logging
import math
import os
from asyncio import sleep
from collections import Counter, defaultdict
from functools import partial, wraps
from time import monotonic
from typing import TYPE_CHECKING, Any, Final, NoReturn

from aiohttp import ClientError, hdrs
from music_assistant_models.errors import RateLimited, ResourceTemporarilyUnavailable
from yarl import URL

from music_assistant.controllers.cache.constants import BYPASS_CACHE
from music_assistant.helpers.json import json_loads
from music_assistant.helpers.throttle_retry import (
    MAX_RETRY_AFTER,
    MAX_WAIT_TIME,
    RequestPriority,
    current_priority,
    parse_retry_after,
    rate_limit_translation,
)
from music_assistant.models.core_controller import CoreController

from . import routes
from .aggregate import (
    AggregateAnswer,
    AggregateEvidence,
    InvalidAggregateError,
    aggregate_query,
    parse_aggregate_answer,
)
from .breaker import CircuitBreaker
from .client import ProxyClient, ProxyUnavailableError
from .constants import (
    AGGREGATE_MAX_COST,
    AGGREGATE_REFUSALS_TO_STOP,
    AGGREGATE_TIMEOUT,
    BACKGROUND_MAX_SAVED_POINTS,
    BACKGROUND_POINTS_KEPT_FROM_AGGREGATES,
    BACKGROUND_POINTS_PER_MINUTE,
    DEFAULT_RETRY_AFTER,
    DOMAIN,
    FAILURE_REASONS,
    NOT_SERVED_MARKER,
    NOT_SERVED_WAIT,
    PROXY_BASE_URL,
    PROXY_TIMEOUT,
    PROXY_URL_ENV,
    X_CACHE,
    X_CACHE_HIT,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Coroutine

    from aiohttp import (
        ClientHandlerType,
        ClientMiddlewareType,
        ClientRequest,
        ClientResponse,
        ClientTimeout,
    )
    from multidict import CIMultiDictProxy
    from music_assistant_models.config_entries import CoreConfig
    from music_assistant_models.enums import MediaType

    from music_assistant.helpers.json import SerializableType
    from music_assistant.mass import MusicAssistant


class ProxyBudgetUsedUpError(ResourceTemporarilyUnavailable):
    """
    The used-up proxy budget holds back this request for backoff_time seconds.

    The user sees the rate limit message, but it is not a RateLimited: the wait holds back
    only the requests the proxy would serve, never the provider's other calls through its
    throttler.
    """

    translation_key = RateLimited.translation_key


def wait_for_background_share[**P, R](
    func: Callable[P, Awaitable[R]],
) -> Callable[P, Coroutine[Any, Any, R]]:
    """
    Repeat a background call the proxy budget holds back for a short wait, until it answers.

    For the request method of a provider without retries of its own, whose background lookup
    would otherwise fail while the share of background work refills. A call that is not
    background work, or one held back for longer than MAX_WAIT_TIME, raises
    ProxyBudgetUsedUpError.
    """

    @wraps(func)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        while True:
            try:
                return await func(*args, **kwargs)
            except ProxyBudgetUsedUpError as err:
                if (
                    current_priority() is not RequestPriority.LOW
                    or err.backoff_time > MAX_WAIT_TIME
                ):
                    raise
                await sleep(err.backoff_time)

    return wrapper


# the state of the aggregate (refusal, breaker, counters) is kept under this route, which no
# provider request matches as it is not in the routing table; the direct call it falls back
# to is MA's own request to the MusicBrainz mirror, which spends no shared key
AGGREGATE_ROUTE: Final = routes.Route(
    key="aggregate",
    hosts=frozenset(),
    path_prefixes=(),
    miss_cost=AGGREGATE_MAX_COST,
    direct_spends_shared_key=False,
)


class ProviderProxyController(CoreController):
    """
    Sends the catalog and metadata requests the routing table names through the provider proxy.

    It is active once the hosted proxy's address is set, or a developer names a proxy in the
    MASS_PROVIDER_PROXY_URL environment variable; while inactive it does nothing at all.
    """

    domain: str = DOMAIN

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize the provider proxy controller."""
        super().__init__(mass)
        self.manifest.name = "Provider proxy"
        self.manifest.description = (
            "Sends catalog and metadata requests through the Music Assistant provider proxy."
        )
        self._base_url = (os.environ.get(PROXY_URL_ENV) or PROXY_BASE_URL).rstrip("/")
        self._client = ProxyClient(mass, self._base_url, self.logger)
        self._breaker = CircuitBreaker()
        self._route_breakers: defaultdict[str, CircuitBreaker] = defaultdict(CircuitBreaker)
        # monotonic time until which the proxy budget of this install is used up
        self._budget_wait_until = 0.0
        # the points background work may still spend, and the monotonic time they were counted at
        self._background_points: float = BACKGROUND_MAX_SAVED_POINTS
        self._background_points_at = 0.0
        # by route key: until when the proxy does not serve it, and whether the proxy refused it
        self._not_served_until: dict[str, float] = {}
        self._refused_routes: set[str] = set()
        self._aggregate_refusals_in_a_row = 0
        self._counters: defaultdict[str, Counter[str]] = defaultdict(Counter)
        self._invalid_aggregate_logged = False

    @property
    def active(self) -> bool:
        """Return whether the proxy is switched on, so requests may go through it."""
        return bool(self._base_url)

    @property
    def session_middlewares(self) -> tuple[ClientMiddlewareType, ...]:
        """Return the middlewares of the shared http sessions: none while the proxy is inactive."""
        return (self._middleware,) if self._base_url else ()

    @property
    def proxy_only_middlewares(self) -> tuple[ClientMiddlewareType, ...]:
        """
        Return the middlewares of a request that only the proxy may answer.

        Pass them as the request's own middlewares: the request returns the provider's answer
        through the proxy, or raises ProxyUnavailableError and is never sent to the provider.
        During a used-up budget it raises ProxyBudgetUsedUpError instead when the request's
        direct call would spend a shared key.
        """
        # never empty, as aiohttp sends a request without middlewares directly
        return (self._proxy_only,)

    async def setup(self, config: CoreConfig) -> None:
        """Log whether the proxy is active."""
        if self._base_url:
            self.logger.info(
                "Provider proxy active (%s)",
                PROXY_URL_ENV if os.environ.get(PROXY_URL_ENV) else "default address",
            )

    async def get_diagnostics(self) -> dict[str, SerializableType]:
        """Return the state of the provider proxy, without its address, key or token."""
        if not self._base_url:
            return {"active": False}
        return {
            "active": True,
            "default_address": self._base_url == PROXY_BASE_URL.rstrip("/"),
            "registered": self._client.registered,
            "revoked": self._client.revoked,
            "price_multiplier": self._client.price_multiplier,
            "token_valid": self._client.token_valid,
            "breaker_open_s": self._breaker.seconds_left if self._breaker.is_open else None,
            "budget_wait_s": max(0, math.ceil(self._budget_wait_until - monotonic())),
            "background_points_left": math.floor(self._refill_background_points()),
            "routes": {route.key: self._route_diagnostics(route) for route in routes.ROUTES},
            "aggregate": self._route_diagnostics(AGGREGATE_ROUTE),
        }

    async def aggregate(
        self,
        kind: MediaType,
        evidence: AggregateEvidence,
        services: Collection[str] = (),
        *,
        group_listing: bool = True,
    ) -> AggregateAnswer | None:
        """
        Return what the provider proxy knows of one item, or None when MA has to look it up itself.

        :param kind: ARTIST, ALBUM or TRACK.
        :param evidence: The item's identifiers, in the order MA's own lookup uses them.
        :param services: Domains of the install's streaming providers, for the summary per service.
        :param group_listing: Whether an album's aggregate includes the first page of its release
            group's releases.
        """
        if not self._base_url or not (
            query := aggregate_query(kind, evidence, services, group_listing=group_listing)
        ):
            return None
        if current_priority() is RequestPriority.LOW:
            query.append(("priority", "low"))
        if BYPASS_CACHE.get():
            query.append(("refresh", "1"))
        url = URL(f"{self._base_url}/v1/aggregate/{kind.value}").with_query(query)
        started = monotonic()
        reserved = 0
        try:
            reserved = self._check_usable(AGGREGATE_ROUTE)
            resp = await self._send_with_token(
                AGGREGATE_ROUTE,
                url,
                partial(routes.proxied_headers, {hdrs.ACCEPT: "application/json"}),
                AGGREGATE_TIMEOUT,
                is_answer=self._is_aggregate_answer,
            )
            body = await self._read_and_release(AGGREGATE_ROUTE, resp)
        except ProxyUnavailableError as err:
            if err.reason not in FAILURE_REASONS:
                self._give_back_background_points(reserved)
            self._counters[AGGREGATE_ROUTE.key][f"fallback_{err.reason}"] += 1
            return None
        except ProxyBudgetUsedUpError:
            # counted as budget_limited or background_share_limited
            self._give_back_background_points(reserved)
            return None
        self._record_success(AGGREGATE_ROUTE)
        self._aggregate_refusals_in_a_row = 0
        try:
            answer = parse_aggregate_answer(kind, json_loads(body))
        except (InvalidAggregateError, ValueError) as err:
            self._give_back_background_points(reserved)
            self._counters[AGGREGATE_ROUTE.key]["fallback_invalid"] += 1
            # a bug on one side, which would otherwise be logged for every item
            self.logger.log(
                logging.DEBUG if self._invalid_aggregate_logged else logging.WARNING,
                "The provider proxy answered an aggregate MA can not read (%s)",
                err,
            )
            self._invalid_aggregate_logged = True
            return None
        # what it spent at most, one point per response at the key's price: the answer does not
        # tell its hits from its fetches
        spent = min(len(answer.responses) * reserved // AGGREGATE_MAX_COST, reserved)
        self._give_back_background_points(reserved - spent)
        if answer.retry_after:
            self._extend_budget_wait(answer.retry_after)
        self._counters[AGGREGATE_ROUTE.key]["complete" if answer.complete else "incomplete"] += 1
        self.logger.debug(
            "%s aggregate through the proxy: complete %s, via %s, %d responses, services %s, "
            "in %d ms",
            kind.value,
            answer.complete,
            answer.via,
            len(answer.responses),
            {domain: link.status for domain, link in answer.services.items()} or "none",
            (monotonic() - started) * 1000,
        )
        return answer

    async def _middleware(self, req: ClientRequest, handler: ClientHandlerType) -> ClientResponse:
        """Send a request the routing table names through the proxy, any other directly."""
        if (route := routes.match_route(routes.ROUTES, req)) is None:
            return await handler(req)
        try:
            return await self._send_via_proxy(req, route)
        except ProxyUnavailableError as err:
            self._raise_if_budget_holds_back(route, err)
            self._counters[route.key][f"fallback_{err.reason}"] += 1
            # the provider's own request, untouched, with its own credentials
            return await handler(req)

    async def _proxy_only(self, req: ClientRequest, _handler: ClientHandlerType) -> ClientResponse:
        """
        Send a request through the proxy, never directly to the provider.

        :raises ProxyUnavailableError: The proxy cannot answer the request now.
        :raises ProxyBudgetUsedUpError: The proxy budget is used up and the request has to wait.
        """
        if not self._base_url:
            raise ProxyUnavailableError("inactive")
        if (route := routes.match_route(routes.ROUTES, req)) is None:
            raise ProxyUnavailableError("not_routed")
        try:
            return await self._send_via_proxy(req, route)
        except ProxyUnavailableError as err:
            self._raise_if_budget_holds_back(route, err)
            raise

    def _raise_if_budget_holds_back(self, route: routes.Route, err: ProxyUnavailableError) -> None:
        """
        Hold back the direct call of a request the proxy cannot answer, during a used-up budget.

        :param route: The route of the request.
        :param err: Why the proxy cannot answer the request.
        :raises ProxyBudgetUsedUpError: The direct call would spend the shared key the used-up
            budget protects.
        """
        budget_wait = self._budget_wait_until - monotonic()
        if budget_wait > 0 and route.direct_spends_shared_key:
            raise self._budget_limited(route, budget_wait) from err

    async def _send_via_proxy(self, req: ClientRequest, route: routes.Route) -> ClientResponse:
        """
        Return the provider's answer through the proxy.

        :raises ProxyUnavailableError: The request goes directly to the provider instead.
        :raises ProxyBudgetUsedUpError: The proxy budget is used up and the request has to wait.
        """
        reserved = self._check_usable(route)
        started = monotonic()
        try:
            resp = await self._send_with_token(
                route,
                routes.proxied_url(self._base_url, route, req.url),
                partial(routes.proxied_headers, req.headers),
                PROXY_TIMEOUT,
                is_answer=partial(self._is_provider_answer, route),
                method=req.method,
            )
        except ProxyBudgetUsedUpError:
            self._give_back_background_points(reserved)
            raise
        except ProxyUnavailableError as err:
            if err.reason not in FAILURE_REASONS:
                self._give_back_background_points(reserved)
            raise
        if resp.headers[X_CACHE].upper() == X_CACHE_HIT:
            self._give_back_background_points(reserved)
        self._record_success(route)
        if self._route_breakers[route.key].record_success():
            self.logger.info("The provider proxy serves %s again", route.key)
        self._counters[route.key][resp.headers[X_CACHE].lower()] += 1
        self.logger.debug(
            "%s %s through the proxy: %s %s in %d ms",
            route.key,
            req.url.path,
            resp.status,
            resp.headers[X_CACHE],
            (monotonic() - started) * 1000,
        )
        return resp

    async def _send_with_token(
        self,
        route: routes.Route,
        url: URL,
        headers: Callable[[str], dict[str, str]],
        timeout: ClientTimeout,
        *,
        is_answer: Callable[[ClientResponse], Awaitable[bool]],
        method: str = hdrs.METH_GET,
    ) -> ClientResponse:
        """
        Send a request to the proxy with a token, and return the answer it was sent for.

        :param route: The route the request counts towards.
        :param url: The proxy URL.
        :param headers: Returns the headers to send with a token.
        :param timeout: The timeout of the request.
        :param is_answer: Returns whether a response is the answer, rather than a refusal.
        :param method: The HTTP method.
        :raises ProxyUnavailableError: MA makes the request itself instead.
        :raises ProxyBudgetUsedUpError: The proxy budget is used up and the request has to wait.
        """
        rejected_token: str | None = None
        while True:
            token = await self._get_token(route, rejected_token)
            resp = await self._request(route, method, url, headers(token), timeout)
            if await is_answer(resp):
                return resp
            refusal = await self._read_and_release(route, resp)
            # a token the proxy no longer accepts, or one of an issuer it no longer is
            if resp.status == 401 or (resp.status == 400 and b"'authorization'" in refusal):
                if rejected_token is None:
                    # the try with a new token decides what the breaker counts
                    rejected_token = token
                    continue
                self._record_failure(route)
                raise ProxyUnavailableError("unauthorized")
            self._handle_refusal(route, resp.status, resp.headers)

    def _check_usable(self, route: routes.Route) -> int:
        """
        Check whether a request of the route may go to the proxy now.

        :returns: The points taken from the share of background work, to give back with
            _give_back_background_points when the request spends less.
        :raises ProxyUnavailableError: The request goes directly to the provider instead.
        :raises ProxyBudgetUsedUpError: The request is background work, and the proxy budget
            or the share of background work is used up.
        """
        budget_wait = self._budget_wait_until - monotonic()
        if budget_wait > 0 and current_priority() is RequestPriority.LOW:
            raise self._budget_limited(route, budget_wait)
        if route.key in self._refused_routes:
            raise ProxyUnavailableError("refused")
        if self._not_served_until.get(route.key, 0) > monotonic():
            raise ProxyUnavailableError("not_served")
        reserved = self._reserve_background_points(route)
        # asked last: a breaker whose pause ended lets only this one request try
        if not self._breaker.allows() or not self._route_breakers[route.key].allows():
            self._give_back_background_points(reserved)
            raise ProxyUnavailableError("breaker_open")
        return reserved

    def _reserve_background_points(self, route: routes.Route) -> int:
        """
        Take the proxy's price of a background request from the share of the budget it may spend.

        Give back what the request did not spend with _give_back_background_points; a request
        that is cancelled keeps its points, as the proxy may have led its fetch.

        :param route: The route of the request.
        :returns: The points taken: the route's miss cost times the price multiplier of the
            install's key for background work, 0 for a user request.
        :raises ProxyBudgetUsedUpError: Background work has spent its share for now.
        """
        if current_priority() is not RequestPriority.LOW:
            return 0
        price = route.miss_cost * self._client.price_multiplier
        # an aggregate leaves points for the other lookups: refused, it costs nothing, as MA then
        # looks the item up itself; at a new key's higher price it still runs from a full share
        needed = (
            min(price + BACKGROUND_POINTS_KEPT_FROM_AGGREGATES, BACKGROUND_MAX_SAVED_POINTS)
            if route is AGGREGATE_ROUTE
            else price
        )
        if (missing := needed - self._refill_background_points()) > 0:
            wait = missing * 60 / BACKGROUND_POINTS_PER_MINUTE
            self.logger.debug(
                "%s request held back %.1f seconds, background work spent its share of the "
                "provider proxy budget",
                route.key,
                wait,
            )
            raise self._budget_limited(
                route,
                wait,
                counter="background_share_limited",
                message="Background work spent its share of the provider proxy budget",
            )
        self._background_points -= price
        return price

    def _give_back_background_points(self, points: int) -> None:
        """Give back reserved points that a background request did not spend."""
        if points:
            self._background_points = min(
                self._refill_background_points() + points, BACKGROUND_MAX_SAVED_POINTS
            )

    def _refill_background_points(self) -> float:
        """Add what the share of background work refilled with since, and return its points."""
        now = monotonic()
        self._background_points = min(
            self._background_points
            + (now - self._background_points_at) * BACKGROUND_POINTS_PER_MINUTE / 60,
            BACKGROUND_MAX_SAVED_POINTS,
        )
        self._background_points_at = now
        return self._background_points

    async def _get_token(self, route: routes.Route, rejected_token: str | None) -> str:
        """Return a proxy token; an unreachable proxy counts as a failure of the proxy."""
        try:
            return await self._client.get_token(rejected_token)
        except ProxyUnavailableError as err:
            if err.reason == "unreachable" and not err.shared:
                self._record_failure(route)
            raise

    async def _request(
        self,
        route: routes.Route,
        method: str,
        url: URL,
        headers: dict[str, str],
        timeout: ClientTimeout,
    ) -> ClientResponse:
        """Send a request to the proxy, through the session that verifies its certificate."""
        try:
            return await self.mass.http_session.request(
                method,
                url,
                headers=headers,
                allow_redirects=False,
                timeout=timeout,
                middlewares=(_forget_proxy_token,),
            )
        except (ClientError, TimeoutError) as err:
            self._record_failure(route)
            raise ProxyUnavailableError("unreachable") from err

    async def _is_provider_answer(self, route: routes.Route, resp: ClientResponse) -> bool:
        """
        Return whether an answer of the proxy is the provider's own, to hand to the caller.

        :raises ProxyUnavailableError: The connection broke while reading.
        """
        if X_CACHE not in resp.headers or resp.status == 502:
            # the proxy answers a failure of its own key for the provider with the same 502
            return False
        # the proxy's own 503 did not ask the provider; any other 503 is the provider's
        return resp.status != 503 or NOT_SERVED_MARKER not in await self._read(route, resp)

    async def _is_aggregate_answer(self, resp: ClientResponse) -> bool:
        """Return whether an answer of the proxy is an aggregate."""
        return resp.status == 200

    async def _read_and_release(self, route: routes.Route, resp: ClientResponse) -> bytes:
        """
        Read the whole answer of the proxy, so its connection can be used again.

        :raises ProxyUnavailableError: The connection broke while reading.
        """
        try:
            return await self._read(route, resp)
        finally:
            resp.release()

    async def _read(self, route: routes.Route, resp: ClientResponse) -> bytes:
        """
        Read the body of an answer of the proxy; it stays readable for the caller.

        :raises ProxyUnavailableError: The connection broke while reading.
        """
        try:
            return await resp.read()
        except (ClientError, TimeoutError) as err:
            self._record_failure(route)
            raise ProxyUnavailableError("unreachable") from err

    def _handle_refusal(
        self, route: routes.Route, status: int, headers: CIMultiDictProxy[str]
    ) -> NoReturn:
        """
        Act on an answer of the proxy itself rather than of the provider.

        :raises ProxyUnavailableError: The request goes directly to the provider instead.
        :raises ProxyBudgetUsedUpError: The proxy budget is used up and the request has to wait.
        """
        # a 5xx without X-Cache comes from the proxy failing, or from what stands in front of it;
        # the aggregate's own breaker counts any 5xx, once
        if status >= 500 and (X_CACHE not in headers or route is AGGREGATE_ROUTE):
            self._record_failure(route)
        else:
            self._record_success(route)
        if status == 429:
            self._wait_for_budget(route, headers)
        if status == 400:
            if route is AGGREGATE_ROUTE:
                # an aggregate's query holds an item's own values, so a refusal is usually one
                # item with a value the proxy does not take; only a row of them is a mistake
                self._aggregate_refusals_in_a_row += 1
                if self._aggregate_refusals_in_a_row < AGGREGATE_REFUSALS_TO_STOP:
                    self.logger.debug("The provider proxy refused an aggregate query")
                    raise ProxyUnavailableError("refused")
            # the request carries something the proxy refuses: a mistake in the routing table
            self._refused_routes.add(route.key)
            self.logger.warning(
                "The provider proxy refused a request of %s, its requests go directly "
                "to the provider until the server restarts",
                route.key,
            )
            raise ProxyUnavailableError("refused")
        if status == 404:
            # this proxy does not serve the provider or the path
            self._not_served_until[route.key] = monotonic() + NOT_SERVED_WAIT
            self.logger.debug("The provider proxy does not serve %s", route.key)
            raise ProxyUnavailableError("not_served")
        # the provider fails behind the proxy, or the proxy's own key for it does
        if (
            status == 502
            and X_CACHE in headers
            and route is not AGGREGATE_ROUTE
            and self._route_breakers[route.key].record_failure()
        ):
            self.logger.warning(
                "The provider proxy fails for %s, its requests go directly to the provider",
                route.key,
            )
        raise ProxyUnavailableError("proxy_error")

    def _wait_for_budget(self, route: routes.Route, headers: CIMultiDictProxy[str]) -> NoReturn:
        """
        Wait out a used-up proxy budget: background work waits, a user request may go directly.

        :raises ProxyUnavailableError: A user request whose direct call spends no shared key.
        :raises ProxyBudgetUsedUpError: Any other request.
        """
        retry_after = parse_retry_after(headers.get(hdrs.RETRY_AFTER))
        wait = self._extend_budget_wait(retry_after or DEFAULT_RETRY_AFTER)
        if not route.direct_spends_shared_key and current_priority() is not RequestPriority.LOW:
            raise ProxyUnavailableError("budget")
        raise self._budget_limited(route, wait)

    def _extend_budget_wait(self, seconds: float) -> float:
        """
        Start or extend the wait of a used-up proxy budget, and return how long it lasts now.

        :param seconds: The wait the proxy asked for.
        """
        now = monotonic()
        wait = min(seconds, MAX_RETRY_AFTER)
        if self._budget_wait_until <= now:
            self.logger.warning(
                "The provider proxy budget of this server is used up for %s seconds", wait
            )
        # a later answer with a shorter wait does not end the wait sooner
        wait = max(wait, self._budget_wait_until - now)
        self._budget_wait_until = now + wait
        return wait

    def _route_diagnostics(self, route: routes.Route) -> dict[str, SerializableType]:
        """Return the state of one route: refused, not served, its breaker and its counters."""
        return {
            "refused": route.key in self._refused_routes,
            "not_served_s": max(
                0, math.ceil(self._not_served_until.get(route.key, 0) - monotonic())
            ),
            "breaker_open_s": (
                self._route_breakers[route.key].seconds_left
                if self._route_breakers[route.key].is_open
                else None
            ),
            "counters": dict(self._counters[route.key]),
        }

    def _budget_limited(
        self,
        route: routes.Route,
        wait: float,
        *,
        counter: str = "budget_limited",
        message: str = "The provider proxy budget is used up",
    ) -> ProxyBudgetUsedUpError:
        """
        Count a request the proxy budget holds back, and return the error for it.

        :param route: The route of the request.
        :param wait: Seconds until the request may be sent.
        :param counter: The route's counter the request counts under.
        :param message: What holds the request back.
        """
        self._counters[route.key][counter] += 1
        translation_key, translation_args = rate_limit_translation(wait)
        return ProxyBudgetUsedUpError(
            message,
            backoff_time=math.ceil(wait),
            translation_key=translation_key,
            translation_args=translation_args,
        )

    def _record_success(self, route: routes.Route) -> None:
        """Count an answer of the proxy as a whole, or of the aggregate on its own breaker."""
        if route is AGGREGATE_ROUTE:
            if self._route_breakers[route.key].record_success():
                self.logger.info("The provider proxy serves %s again", route.key)
        elif self._breaker.record_success():
            self.logger.info("The provider proxy works again")

    def _record_failure(self, route: routes.Route) -> None:
        """Count a failure of the proxy as a whole, or of the aggregate on its own breaker."""
        # an aggregate can fail on its own, e.g. by running into the proxy's deadline, so its
        # failures never send the provider routes directly
        if route is AGGREGATE_ROUTE:
            if self._route_breakers[route.key].record_failure():
                self.logger.warning(
                    "The provider proxy keeps failing for %s, MA looks items up itself for now",
                    route.key,
                )
        elif self._breaker.record_failure():
            self.logger.warning(
                "The provider proxy keeps failing, requests go directly to the providers for now"
            )


async def _forget_proxy_token(req: ClientRequest, handler: ClientHandlerType) -> ClientResponse:
    """Send a request to the proxy and drop its token, so its response does not show it."""
    try:
        return await handler(req)
    finally:
        # the request info of the response, and of an error raised for it, is a live view of
        # these headers
        req.headers.pop(hdrs.AUTHORIZATION, None)
