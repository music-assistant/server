"""The share of the proxy budget that background work may spend."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import aiohttp
import pytest

from music_assistant.controllers.provider_proxy import controller as controller_module
from music_assistant.controllers.provider_proxy import routes, wait_for_background_share
from music_assistant.controllers.provider_proxy.constants import BACKGROUND_POINTS_PER_MINUTE
from music_assistant.controllers.provider_proxy.controller import ProxyBudgetUsedUpError
from music_assistant.controllers.provider_proxy.routes import ROUTES
from music_assistant.helpers.throttle_retry import (
    MAX_WAIT_TIME,
    RequestPriority,
    ThrottlerManager,
    request_priority,
    throttle_with_retries,
)

from .conftest import BUDGET_429, DIRECT_BODY, PROXIED_BODY, Answer, make_route

if TYPE_CHECKING:
    from .conftest import ManualClock, Rig

HIT = Answer(headers={"X-Cache": "HIT"})
# the highest price of a new key, in its first day
NEW_KEY_MAX_MULTIPLIER = 4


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


class HeldBackLookup:
    """A lookup that the proxy budget holds back with the given waits, then answers."""

    def __init__(self, *waits: int) -> None:
        """Initialize."""
        self.waits = list(waits)
        self.calls = 0

    async def __call__(self) -> str:
        """Raise the next wait, or answer once none is left."""
        self.calls += 1
        if self.waits:
            raise ProxyBudgetUsedUpError("held back", backoff_time=self.waits.pop(0))
        return "answer"


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the waits of wait_for_background_share instead of sleeping them."""
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr(controller_module, "sleep", fake_sleep)
    return slept


@pytest.fixture
async def registered(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """Return the rig with the controller's key registered, on a route with a miss cost of 5."""
    await rig.register()
    rig.route = make_route(rig.provider_server, miss_cost=5)
    monkeypatch.setattr(routes, "ROUTES", (rig.route,))
    return rig


@pytest.fixture(params=[(4, 0), (2, 24 * 3600)], ids=["4x", "2x"])
async def new_key(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> tuple[Rig, int]:
    """Return the rig with a new key registered, on a route with a miss cost of 5, and its price."""
    multiplier, age = request.param
    await rig.register_new_key(monkeypatch, age)
    rig.route = make_route(rig.provider_server, miss_cost=5)
    monkeypatch.setattr(routes, "ROUTES", (rig.route,))
    return rig, multiplier


async def _spend_the_share(rig: Rig) -> None:
    """Spend the 150 points of a full share with background misses of 5 points."""
    with request_priority(RequestPriority.LOW):
        for _ in range(30):
            assert await rig.get_json("/api/get") == PROXIED_BODY


async def _points_left(rig: Rig) -> Any:
    """Return the points left of the share, as the diagnostics show them."""
    return (await rig.controller.get_diagnostics())["background_points_left"]


async def test_background_spends_its_share_then_waits_for_the_refill(
    registered: Rig, clock: ManualClock
) -> None:
    """Background work spends 150 points, then is held back until the share refilled enough."""
    rig = registered
    await _spend_the_share(rig)
    with request_priority(RequestPriority.LOW):
        with pytest.raises(ProxyBudgetUsedUpError, match="its share") as err:
            await rig.get_json("/api/get")
        # 5 points at 30 points a minute
        assert err.value.backoff_time == 10
        clock.now += 4
        with pytest.raises(ProxyBudgetUsedUpError) as err:
            await rig.get_json("/api/get")
        assert err.value.backoff_time == 6
        clock.now += 6
        assert await rig.get_json("/api/get") == PROXIED_BODY
    assert len(rig.proxy.requests) == 31
    assert rig.provider.requests == []
    assert rig.counters() == {"miss": 31, "background_share_limited": 2}


@pytest.mark.usefixtures("clock")
async def test_a_burst_of_25_lastfm_lookups_passes_on_a_full_share(registered: Rig) -> None:
    """A full share takes a burst such as 25 lookups at Last.fm's miss cost of 5."""
    rig = registered
    with request_priority(RequestPriority.LOW):
        for _ in range(25):
            assert await rig.get_json("/api/get") == PROXIED_BODY
    assert await _points_left(rig) == 25
    assert "background_share_limited" not in rig.counters()


async def test_share_refills_30_points_a_minute_up_to_150(
    registered: Rig, clock: ManualClock
) -> None:
    """The share refills with 30 points a minute, and saves up no more than 150."""
    rig = registered
    await _spend_the_share(rig)
    clock.now += 60
    assert await _points_left(rig) == 30
    clock.now += 3600
    assert await _points_left(rig) == 150
    await _spend_the_share(rig)
    with request_priority(RequestPriority.LOW), pytest.raises(ProxyBudgetUsedUpError):
        await rig.get_json("/api/get")


@pytest.mark.usefixtures("clock")
async def test_share_refusal_starts_no_budget_wait(
    registered: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """A request the share holds back asks no wait of anything else and logs no warning."""
    rig = registered
    await _spend_the_share(rig)
    caplog.clear()
    with request_priority(RequestPriority.LOW), pytest.raises(ProxyBudgetUsedUpError):
        await rig.get_json("/api/get")
    assert [record for record in caplog.records if record.levelno >= logging.WARNING] == []
    diagnostics = await rig.controller.get_diagnostics()
    assert diagnostics["budget_wait_s"] == 0
    assert diagnostics["background_points_left"] == 0
    # a user request still goes to the proxy
    assert await rig.get_json("/api/get") == PROXIED_BODY
    assert len(rig.proxy.requests) == 31


@pytest.mark.parametrize(
    "answer",
    [
        HIT,
        # the proxy refuses the request before any fetch: it goes directly
        Answer(400, {}, {"statusCode": 400, "message": "Bad Request"}),
        Answer(404, {}, {"statusCode": 404, "message": "Unknown provider"}),
    ],
)
@pytest.mark.usefixtures("clock")
async def test_answer_without_a_fetch_gives_the_points_back(
    registered: Rig, answer: Answer
) -> None:
    """A request that led no fetch through the proxy spends none of the share."""
    rig = registered
    rig.proxy.default_answer = answer
    with request_priority(RequestPriority.LOW):
        for _ in range(31):
            await rig.get_json("/api/get")
    assert await _points_left(rig) == 150
    assert "background_share_limited" not in rig.counters()


@pytest.mark.parametrize(
    "failure",
    [
        # the provider fails behind the proxy, or the proxy fails after it was asked
        Answer(502, {"X-Cache": "MISS"}, {"error": "Upstream request failed"}),
        Answer(504, {}, {"message": "Gateway Timeout"}),
    ],
)
@pytest.mark.usefixtures("clock")
async def test_failed_request_keeps_the_points(registered: Rig, failure: Answer) -> None:
    """A request that fails spends the share, also between hits that keep the breaker closed."""
    rig = registered
    rig.proxy.answers.extend([failure, HIT, failure, HIT])
    with request_priority(RequestPriority.LOW):
        for expected in (DIRECT_BODY, PROXIED_BODY, DIRECT_BODY, PROXIED_BODY):
            assert await rig.get_json("/api/get") == expected
    assert await _points_left(rig) == 140


@pytest.mark.usefixtures("clock")
async def test_request_that_times_out_keeps_the_points(
    registered: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request the proxy does not answer in time spends the share: its fetch may have run."""
    rig = registered
    monkeypatch.setattr(controller_module, "PROXY_TIMEOUT", aiohttp.ClientTimeout(total=0.1))
    rig.proxy.answers.append(Answer(delay=0.5))
    with request_priority(RequestPriority.LOW):
        assert await rig.get_json("/api/get") == DIRECT_BODY
    assert await _points_left(rig) == 145


@pytest.mark.usefixtures("clock")
async def test_stale_answer_keeps_the_points(registered: Rig) -> None:
    """A stale answer spends the share: the proxy also serves one after a fetch that failed."""
    rig = registered
    rig.proxy.default_answer = Answer(headers={"X-Cache": "STALE"})
    with request_priority(RequestPriority.LOW):
        assert await rig.get_json("/api/get") == PROXIED_BODY
    assert await _points_left(rig) == 145


@pytest.mark.usefixtures("clock")
async def test_budget_refusal_gives_the_points_back(registered: Rig) -> None:
    """A request the proxy refuses for the used-up budget spends none of the share."""
    rig = registered
    rig.proxy.answers.append(BUDGET_429)
    with request_priority(RequestPriority.LOW), pytest.raises(ProxyBudgetUsedUpError):
        await rig.get_json("/api/get")
    assert await _points_left(rig) == 150


@pytest.mark.usefixtures("clock")
async def test_retry_with_a_new_token_is_paid_once(registered: Rig) -> None:
    """A request the proxy answers after a refused token takes its miss cost once."""
    rig = registered
    rig.proxy.answers.append(Answer(401, {}, {}))
    with request_priority(RequestPriority.LOW):
        assert await rig.get_json("/api/get") == PROXIED_BODY
    assert len(rig.proxy.requests) == 2
    assert await _points_left(rig) == 145


@pytest.mark.usefixtures("clock")
async def test_failed_retry_with_a_new_token_gives_the_points_back(registered: Rig) -> None:
    """A request that goes directly after a second refused token spends none of the share."""
    rig = registered
    rig.proxy.answers.extend([Answer(401, {}, {}), Answer(401, {}, {})])
    with request_priority(RequestPriority.LOW):
        assert await rig.get_json("/api/get") == DIRECT_BODY
    assert await _points_left(rig) == 150


@pytest.mark.usefixtures("clock")
async def test_user_requests_are_neither_held_back_nor_counted(registered: Rig) -> None:
    """User requests spend nothing of the share and go ahead once background work spent it."""
    rig = registered
    for _ in range(10):
        assert await rig.get_json("/api/get") == PROXIED_BODY
    assert await _points_left(rig) == 150
    await _spend_the_share(rig)
    for priority in (RequestPriority.NORMAL, RequestPriority.HIGH):
        with request_priority(priority):
            assert await rig.get_json("/api/get") == PROXIED_BODY
    assert await _points_left(rig) == 0
    assert rig.counters() == {"miss": 42}


async def test_throttled_background_call_sits_out_the_refill(
    registered: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A background call through throttle_with_retries waits for the share and goes ahead."""
    rig = registered
    await _spend_the_share(rig)
    # a miss cost of 1, so the refill takes 2 seconds
    rig.route = make_route(rig.provider_server, miss_cost=1)
    monkeypatch.setattr(routes, "ROUTES", (rig.route,))
    provider = ThrottledProvider(rig)
    with request_priority(RequestPriority.LOW):
        assert await provider.get_json("/api/get") == PROXIED_BODY
    assert rig.counters() == {"miss": 31, "background_share_limited": 1}
    assert provider.throttler.cooldown_remaining == 0


async def test_held_back_background_call_waits_and_is_repeated_until_it_answers(
    sleeps: list[float],
) -> None:
    """A background call held back for a short wait sleeps that wait and is sent again."""
    lookup = HeldBackLookup(7, MAX_WAIT_TIME)
    with request_priority(RequestPriority.LOW):
        assert await wait_for_background_share(lookup)() == "answer"
    assert lookup.calls == 3
    assert sleeps == [7, MAX_WAIT_TIME]


@pytest.mark.parametrize("priority", [RequestPriority.NORMAL, RequestPriority.HIGH])
async def test_held_back_user_call_raises_at_once(
    sleeps: list[float], priority: RequestPriority
) -> None:
    """A call that is not background work raises the wait instead of sitting it out."""
    lookup = HeldBackLookup(7)
    with request_priority(priority), pytest.raises(ProxyBudgetUsedUpError):
        await wait_for_background_share(lookup)()
    assert lookup.calls == 1
    assert sleeps == []


async def test_background_call_held_back_for_longer_than_max_wait_raises(
    sleeps: list[float],
) -> None:
    """A background call held back for longer than MAX_WAIT_TIME raises, as a used-up budget."""
    lookup = HeldBackLookup(MAX_WAIT_TIME + 1)
    with request_priority(RequestPriority.LOW), pytest.raises(ProxyBudgetUsedUpError):
        await wait_for_background_share(lookup)()
    assert lookup.calls == 1
    assert sleeps == []


async def test_background_burst_beyond_the_share_answers_every_lookup(
    registered: Rig, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """40 background lookups of 5 points sent at once all answer, the last ones after the refill."""
    rig = registered

    async def fake_sleep(delay: float) -> None:
        clock.now += delay
        await asyncio.sleep(0)

    monkeypatch.setattr(controller_module, "sleep", fake_sleep)

    @wait_for_background_share
    async def lookup() -> Any:
        return await rig.get_json("/api/get")

    with request_priority(RequestPriority.LOW):
        answers = await asyncio.gather(*(lookup() for _ in range(40)))
    assert answers == [PROXIED_BODY] * 40
    assert len(rig.proxy.requests) == 40
    assert rig.counters()["miss"] == 40
    assert rig.counters()["background_share_limited"] >= 10


@pytest.mark.usefixtures("clock")
async def test_new_key_background_miss_takes_the_new_key_price(new_key: tuple[Rig, int]) -> None:
    """A background miss of a new key takes its miss cost times the key's price multiplier."""
    rig, multiplier = new_key
    with request_priority(RequestPriority.LOW):
        assert await rig.get_json("/api/get") == PROXIED_BODY
    assert await _points_left(rig) == 150 - 5 * multiplier
    assert (await rig.controller.get_diagnostics())["price_multiplier"] == multiplier


@pytest.mark.usefixtures("clock")
async def test_new_key_hit_gives_the_new_key_price_back(new_key: tuple[Rig, int]) -> None:
    """A background hit of a new key spends none of the share."""
    rig, _multiplier = new_key
    rig.proxy.default_answer = HIT
    with request_priority(RequestPriority.LOW):
        for _ in range(31):
            assert await rig.get_json("/api/get") == PROXIED_BODY
    assert await _points_left(rig) == 150


@pytest.mark.usefixtures("clock")
async def test_new_key_failed_request_keeps_the_new_key_price(new_key: tuple[Rig, int]) -> None:
    """A background request of a new key that fails keeps its price, as the proxy charges it."""
    rig, multiplier = new_key
    rig.proxy.answers.append(Answer(502, {"X-Cache": "MISS"}, {"error": "Upstream request failed"}))
    with request_priority(RequestPriority.LOW):
        assert await rig.get_json("/api/get") == DIRECT_BODY
    assert await _points_left(rig) == 150 - 5 * multiplier


async def test_new_key_waits_for_the_refill_of_its_price(
    new_key: tuple[Rig, int], clock: ManualClock
) -> None:
    """Background work of a new key is held back until the share refilled its price."""
    rig, multiplier = new_key
    price = 5 * multiplier
    with request_priority(RequestPriority.LOW):
        for _ in range(150 // price):
            assert await rig.get_json("/api/get") == PROXIED_BODY
        with pytest.raises(ProxyBudgetUsedUpError) as err:
            await rig.get_json("/api/get")
        missing = price - 150 % price
        assert err.value.backoff_time == missing * 60 / BACKGROUND_POINTS_PER_MINUTE
        clock.now += err.value.backoff_time
        assert await rig.get_json("/api/get") == PROXIED_BODY
    # a user request is neither held back nor counted
    assert await rig.get_json("/api/get") == PROXIED_BODY
    assert await _points_left(rig) == 0
    assert rig.counters() == {"miss": 150 // price + 2, "background_share_limited": 1}


def test_every_share_wait_of_a_new_key_fits_in_max_wait_time() -> None:
    """The longest wait for the share, at a new key's highest price, is one callers sit out."""
    longest = max(route.miss_cost for route in ROUTES) * NEW_KEY_MAX_MULTIPLIER
    assert longest * 60 / BACKGROUND_POINTS_PER_MINUTE <= MAX_WAIT_TIME


async def test_new_key_lookup_from_an_empty_share_answers_after_the_wait(
    rig: Rig, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Last.fm lookup of a key in its first day waits 40 seconds on an empty share, then answers."""
    await rig.register_new_key(monkeypatch, 0)
    rig.route = make_route(rig.provider_server, miss_cost=5)
    monkeypatch.setattr(routes, "ROUTES", (rig.route,))
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)
        clock.now += delay

    monkeypatch.setattr(controller_module, "sleep", fake_sleep)

    @wait_for_background_share
    async def lookup() -> Any:
        return await rig.get_json("/api/get")

    with request_priority(RequestPriority.LOW):
        # 8 lookups of 20 points empty the share: its 150 points and 10 refilled in 20 seconds
        for _ in range(7):
            assert await lookup() == PROXIED_BODY
        clock.now += 20
        assert await lookup() == PROXIED_BODY
        assert await _points_left(rig) == 0
        assert await lookup() == PROXIED_BODY
    assert slept == [40]
    assert rig.counters() == {"miss": 9, "background_share_limited": 1}
