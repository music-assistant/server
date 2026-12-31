"""The aggregate: the query MA sends for one item, and what each answer of the proxy does."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qsl, urlsplit

import aiohttp
import pytest
from music_assistant_models.enums import MediaType

from music_assistant.controllers.cache import BYPASS_CACHE
from music_assistant.controllers.provider_proxy import ProviderProxyController
from music_assistant.controllers.provider_proxy import controller as controller_module
from music_assistant.controllers.provider_proxy.aggregate import (
    AggregateEvidence,
    ServiceLink,
    aggregate_query,
)
from music_assistant.controllers.provider_proxy.constants import (
    AGGREGATE_REFUSALS_TO_STOP,
    AGGREGATE_TIMEOUT,
    PROXY_URL_ENV,
)
from music_assistant.helpers.throttle_retry import RequestPriority, request_priority

from .conftest import BUDGET_429, PROXIED_BODY, Answer

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

    from .conftest import ManualClock, Rig

FIXTURES = Path(__file__).parents[2] / "fixtures" / "aggregate"
ALBUM_EVIDENCE = AggregateEvidence(
    mbid="7a3c5e7f-9b1d-4f3a-8c5e-7f9b1d3f5a04",
    release_group="1e5b7c9d-2f4a-4c6e-8a0b-3d5f7a9c1e03",
    barcodes=("00602547924094",),
)
ALBUM_SERVICES = ("spotify", "apple_music", "tidal", "deezer")
SHARED_404 = Answer(404, {}, {"statusCode": 404, "message": "Unknown provider"})


def _fixture(name: str) -> dict[str, Any]:
    """Return one of the shared aggregate fixtures."""
    fixture: dict[str, Any] = json.loads((FIXTURES / name).read_text())
    return fixture


def _answer(name: str) -> Answer:
    """Return the proxy's answer of a fixture, as the proxy sends it: without X-Cache."""
    return Answer(200, {}, _fixture(name)["answer"])


def _query(rig: Rig, index: int = -1) -> list[tuple[str, str]]:
    """Return the query of an aggregate request the fake proxy received, in its order."""
    return parse_qsl(urlsplit(rig.proxy.requests[index].raw_path).query)


@pytest.fixture
async def registered(rig: Rig) -> Rig:
    """Return the rig with the controller's key registered."""
    await rig.register()
    return rig


# the query


def test_query_keeps_the_lookup_order_and_drops_what_the_proxy_refuses() -> None:
    """Repeated values keep their order; a value the proxy would refuse is left out."""
    evidence = AggregateEvidence(
        mbid="not-a-uuid",
        urls=("https://www.deezer.com/album/1", "spotify:album:x", "https://tidal.com/album/2"),
        isrcs=("gbaye1900001", "GB-AYE-19-00002"),
        barcodes=("00602547924094",),
    )
    assert aggregate_query(MediaType.TRACK, evidence, ("spotify", "Not A Domain", "deezer")) == [
        ("url", "https://www.deezer.com/album/1"),
        ("url", "https://tidal.com/album/2"),
        ("isrc", "GBAYE1900001"),
        ("services", "spotify,deezer"),
    ]


def test_query_drops_a_barcode_and_an_isrc_written_with_other_digits() -> None:
    """Full-width digits, which a file tag can hold, are not digits to the proxy."""
    barcode = "\uff14\uff10\uff10\uff16\uff13\uff18\uff11\uff13\uff13\uff13\uff19\uff13\uff11"
    isrc = "USRC1\uff17607839"
    assert aggregate_query(MediaType.ALBUM, AggregateEvidence(barcodes=(barcode,)), ()) == []
    assert aggregate_query(MediaType.TRACK, AggregateEvidence(isrcs=(isrc,)), ()) == []


def test_query_holds_at_most_three_values_and_only_those_of_its_kind() -> None:
    """Each kind sends only its own parameters, at most three values of each."""
    evidence = AggregateEvidence(
        release_group="1e5b7c9d-2f4a-4c6e-8a0b-3d5f7a9c1e03",
        urls=tuple(f"https://www.deezer.com/artist/{index}" for index in range(5)),
        barcodes=("00602547924094",),
    )
    assert aggregate_query(MediaType.ARTIST, evidence, ()) == [
        ("url", f"https://www.deezer.com/artist/{index}") for index in range(3)
    ]


@pytest.mark.parametrize(
    ("url", "kept"),
    [
        pytest.param("https://www.deezer.com/album/" + "1" * 483, True, id="512 characters"),
        # 271 characters, but 513 UTF-16 code units, which is what the proxy counts
        pytest.param(
            "https://www.deezer.com/album/" + "\U0001f600" * 242, False, id="513 code units"
        ),
        pytest.param("https://www.deezer.com:99999/album/1", False, id="invalid port"),
        pytest.param("https://", False, id="no host"),
        pytest.param("https:/www.deezer.com/album/1", False, id="not absolute"),
    ],
)
def test_query_drops_a_url_the_proxy_refuses(url: str, kept: bool) -> None:
    """A URL longer than the proxy counts, or one it cannot parse, is left out."""
    query = aggregate_query(MediaType.ALBUM, AggregateEvidence(urls=(url,)), ())
    assert query == ([("url", url)] if kept else [])


def test_query_leaves_out_the_release_group_listing_only_for_an_album_that_asks() -> None:
    """An album asking without the listing gets listing=0; the other kinds never do."""
    assert ("listing", "0") not in aggregate_query(MediaType.ALBUM, ALBUM_EVIDENCE, ())
    assert ("listing", "0") in aggregate_query(
        MediaType.ALBUM, ALBUM_EVIDENCE, (), group_listing=False
    )
    mbid = AggregateEvidence(mbid=ALBUM_EVIDENCE.mbid)
    for kind in (MediaType.ARTIST, MediaType.TRACK):
        assert aggregate_query(kind, mbid, (), group_listing=False) == aggregate_query(
            kind, mbid, ()
        )


def test_query_without_evidence_is_empty() -> None:
    """Without evidence there is nothing to ask, whatever services are named."""
    assert aggregate_query(MediaType.ALBUM, AggregateEvidence(), ("spotify",)) == []
    assert aggregate_query(MediaType.PLAYLIST, ALBUM_EVIDENCE, ()) == []
    assert aggregate_query(MediaType.ALBUM, AggregateEvidence(), (), group_listing=False) == []


# an answer


async def test_answer_is_parsed(registered: Rig) -> None:
    """An answer of the proxy is read, with its responses and its summary per service."""
    rig = registered
    rig.proxy.answers.append(_answer("album-release-group.json"))

    answer = await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE, ALBUM_SERVICES)

    assert answer is not None
    assert answer.complete
    assert answer.mbid == ALBUM_EVIDENCE.mbid
    assert answer.via == "mbid"
    assert len(answer.responses) == 2
    assert answer.services["tidal"] == ServiceLink("not_linked")
    assert answer.services["spotify"] == ServiceLink(
        "linked",
        item_id="6i6folBtxKV28WX3msQ4FE",
        url="https://open.spotify.com/album/6i6folBtxKV28WX3msQ4FE",
        via="release_group",
    )
    [seen] = rig.proxy.requests
    assert seen.raw_path.startswith("/v1/aggregate/album?")
    assert seen.headers["Authorization"] == "Bearer token-1"
    assert seen.headers["Accept"] == "application/json"
    # the query of the fixture, which the proxy's plan answers
    assert _query(rig) == parse_qsl(_fixture("album-release-group.json")["request"]["query"])
    assert rig.counters() == {}
    assert dict(rig.controller._counters["aggregate"]) == {"complete": 1}


async def test_a_404_entry_answers_none(registered: Rig) -> None:
    """A response the mirror answered with 404 is held as None."""
    rig = registered
    rig.proxy.answers.append(_answer("track-nothing-found.json"))

    answer = await rig.controller.aggregate(
        MediaType.TRACK, AggregateEvidence(isrcs=("QZFZ22512345",))
    )

    assert answer is not None
    assert answer.mbid is None
    assert answer.responses == {
        "url?inc=recording-rels&resource=https://open.spotify.com/track/7qiZfU4dY1lWllzX7mPBI3": (
            None
        ),
        "isrc/QZFZ22512345?inc=isrcs+artist-credits+url-rels": None,
    }


async def test_background_and_refresh_are_marked(registered: Rig) -> None:
    """Background work asks with priority=low, a forced refresh with refresh=1."""
    rig = registered
    rig.proxy.answers.append(_answer("album-release-group.json"))
    token = BYPASS_CACHE.set(True)
    try:
        with request_priority(RequestPriority.LOW):
            await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE)
    finally:
        BYPASS_CACHE.reset(token)
    assert _query(rig)[-2:] == [("priority", "low"), ("refresh", "1")]


async def test_an_album_can_be_asked_for_without_its_release_group_listing(
    registered: Rig,
) -> None:
    """An album asked for without the listing sends listing=0."""
    rig = registered
    rig.proxy.answers.append(_answer("album-release-group.json"))
    await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE, group_listing=False)
    assert ("listing", "0") in _query(rig)


async def test_without_evidence_nothing_is_asked(registered: Rig) -> None:
    """Without evidence the proxy is not asked."""
    rig = registered
    assert await rig.controller.aggregate(MediaType.ALBUM, AggregateEvidence()) is None
    assert rig.proxy.requests == []


async def test_inactive_asks_nothing(
    mass_minimal: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the proxy is switched off, no aggregate is asked for."""
    monkeypatch.delenv(PROXY_URL_ENV, raising=False)
    controller = ProviderProxyController(mass_minimal)
    assert not controller.active
    assert await controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
    assert await controller.get_diagnostics() == {"active": False}


@pytest.mark.parametrize(
    "body",
    [
        {**_fixture("album-release-group.json")["answer"], "version": 2},
        {**_fixture("album-release-group.json")["answer"], "kind": "track"},
        {**_fixture("album-release-group.json")["answer"], "complete": "yes"},
        {
            **_fixture("album-release-group.json")["answer"],
            "musicbrainz": {"id": None, "via": None, "responses": {"k": {"status": 500}}},
        },
        ["not", "an", "object"],
    ],
)
async def test_an_unreadable_answer_is_no_answer(
    registered: Rig, caplog: pytest.LogCaptureFixture, body: Any
) -> None:
    """An answer of another version or kind, or a malformed one, is counted and not used."""
    rig = registered
    rig.proxy.answers.extend([Answer(200, {}, body), Answer(200, {}, body)])
    with caplog.at_level(logging.DEBUG):
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
    assert rig.controller._counters["aggregate"]["fallback_invalid"] == 2
    # a bug on one side is warned about once, not for every item
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1


# a refusal of the proxy


async def test_a_400_only_fails_that_request(
    registered: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """A refused query is an item with a value the proxy does not take: the next one is asked."""
    rig = registered
    rig.proxy.answers.append(Answer(400, {}, {"message": "invalid parameter 'isrc'"}))
    rig.proxy.answers.append(_answer("album-release-group.json"))

    with caplog.at_level(logging.DEBUG):
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is not None

    assert len(rig.proxy.requests) == 2
    assert dict(rig.controller._counters["aggregate"]) == {"fallback_refused": 1, "complete": 1}
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
    diagnostics = cast("dict[str, Any]", await rig.controller.get_diagnostics())
    assert diagnostics["aggregate"]["refused"] is False


async def test_refusals_in_a_row_stop_aggregates_until_a_restart(
    registered: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """Refusals in a row are a bug on one side: aggregates stop, with one warning."""
    rig = registered
    refusal = Answer(400, {}, {"message": "invalid parameter 'isrc'"})
    rig.proxy.answers.extend([refusal] * AGGREGATE_REFUSALS_TO_STOP)

    for _ in range(AGGREGATE_REFUSALS_TO_STOP):
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
    assert len(rig.proxy.requests) == AGGREGATE_REFUSALS_TO_STOP
    assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None

    assert len(rig.proxy.requests) == AGGREGATE_REFUSALS_TO_STOP
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    diagnostics = cast("dict[str, Any]", await rig.controller.get_diagnostics())
    assert diagnostics["aggregate"]["refused"] is True


async def test_an_answer_starts_the_row_of_refusals_again(registered: Rig) -> None:
    """A 200 in between means the refusals were items, not the routing."""
    rig = registered
    refusal = Answer(400, {}, {"message": "invalid parameter 'isrc'"})
    rig.proxy.answers.extend([refusal] * (AGGREGATE_REFUSALS_TO_STOP - 1))
    rig.proxy.answers.append(_answer("album-release-group.json"))
    rig.proxy.answers.extend([refusal] * (AGGREGATE_REFUSALS_TO_STOP - 1))

    for _ in range(2 * AGGREGATE_REFUSALS_TO_STOP - 1):
        await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE)
    rig.proxy.answers.append(_answer("album-release-group.json"))

    assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is not None
    assert len(rig.proxy.requests) == 2 * AGGREGATE_REFUSALS_TO_STOP


async def test_a_shared_404_stops_aggregates_for_an_hour(
    registered: Rig, clock: ManualClock
) -> None:
    """A proxy that does not serve aggregates is not asked again for an hour."""
    rig = registered
    rig.proxy.answers.append(SHARED_404)

    assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
    assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
    assert len(rig.proxy.requests) == 1

    clock.now += 3601
    rig.proxy.answers.append(_answer("album-release-group.json"))
    assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is not None
    assert dict(rig.controller._counters["aggregate"]) == {
        "fallback_not_served": 2,
        "complete": 1,
    }


async def test_a_refused_token_is_renewed_once(registered: Rig) -> None:
    """A 401 gets a new token and one more try."""
    rig = registered
    rig.proxy.answers.extend([Answer(401, {}, {}), _answer("album-release-group.json")])

    assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is not None

    assert [seen.headers["Authorization"] for seen in rig.proxy.requests] == [
        "Bearer token-1",
        "Bearer token-2",
    ]


@pytest.mark.parametrize(
    "failure",
    [
        Answer(503, {}, {"message": "down"}),
        # the proxy marks a failure behind it as fetched
        Answer(502, {"X-Cache": "MISS"}, {"error": "Upstream request failed"}),
    ],
    ids=["proxy_failing", "provider_failing"],
)
async def test_a_failing_proxy_counts_towards_the_aggregate_breaker(
    registered: Rig, failure: Answer
) -> None:
    """A 5xx is no answer and counts once towards the aggregate's breaker only."""
    rig = registered
    rig.proxy.answers.extend([failure] * 3)

    for _ in range(3):
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
    assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None

    assert len(rig.proxy.requests) == 3
    assert dict(rig.controller._counters["aggregate"]) == {
        "fallback_proxy_error": 3,
        "fallback_breaker_open": 1,
    }
    # the provider routes still go through the proxy
    assert not rig.controller._breaker.is_open
    assert await rig.get_json("/api/get") == PROXIED_BODY


async def test_aggregate_timeouts_leave_the_provider_routes_alone(
    registered: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Aggregates that time out open the aggregate's breaker, not the proxy's."""
    rig = registered
    monkeypatch.setattr(controller_module, "AGGREGATE_TIMEOUT", aiohttp.ClientTimeout(total=0.1))
    rig.proxy.answers.extend([Answer(200, {}, {}, delay=0.5)] * 3)

    for _ in range(4):
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None

    assert dict(rig.controller._counters["aggregate"]) == {
        "fallback_unreachable": 3,
        "fallback_breaker_open": 1,
    }
    assert not rig.controller._breaker.is_open
    assert await rig.get_json("/api/get") == PROXIED_BODY
    assert rig.counters() == {"miss": 1}


def test_aggregate_timeout_leaves_room_beyond_the_proxy_deadline() -> None:
    """The proxy's 5 second deadline leaves at least 3 seconds for the trip and the body."""
    assert AGGREGATE_TIMEOUT.total is not None
    assert AGGREGATE_TIMEOUT.total - 5 >= 3


async def test_a_429_is_waited_out_by_background_work(registered: Rig) -> None:
    """A used-up budget is no answer; background aggregates wait it out without a request."""
    rig = registered
    rig.proxy.answers.append(BUDGET_429)

    assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
    with request_priority(RequestPriority.LOW):
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None

    assert len(rig.proxy.requests) == 1
    assert dict(rig.controller._counters["aggregate"]) == {
        "fallback_budget": 1,
        "budget_limited": 1,
    }


@pytest.mark.usefixtures("clock")
async def test_background_aggregate_spends_one_point_per_response(registered: Rig) -> None:
    """A background aggregate takes 12 points of the share and keeps one per response."""
    rig = registered
    rig.proxy.answers.append(_answer("album-release-group.json"))
    with request_priority(RequestPriority.LOW):
        answer = await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE)
    assert answer is not None
    assert len(answer.responses) == 2
    assert (await rig.controller.get_diagnostics())["background_points_left"] == 148


@pytest.mark.usefixtures("clock")
async def test_background_aggregate_without_answer_spends_nothing(registered: Rig) -> None:
    """A background aggregate the proxy refuses or answers unreadably spends none of the share."""
    rig = registered
    rig.proxy.answers.extend([Answer(200, {}, {"version": 99}), Answer(400, {}, {})])
    with request_priority(RequestPriority.LOW):
        for _ in range(2):
            assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
    assert len(rig.proxy.requests) == 2
    assert (await rig.controller.get_diagnostics())["background_points_left"] == 150


@pytest.mark.usefixtures("clock")
async def test_background_aggregate_that_fails_keeps_its_points(registered: Rig) -> None:
    """A background aggregate that fails spends the 12 points it took of the share."""
    rig = registered
    rig.proxy.answers.append(Answer(500, {}, {}))
    with request_priority(RequestPriority.LOW):
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
    assert (await rig.controller.get_diagnostics())["background_points_left"] == 138


async def test_background_aggregate_leaves_120_points_for_other_lookups(
    registered: Rig, clock: ManualClock
) -> None:
    """A background aggregate is no answer once taking 12 points would leave less than 120."""
    rig = registered
    with request_priority(RequestPriority.LOW):
        # 2 points each, from 150: 132 is the last that leaves 120 after taking 12
        for _ in range(10):
            rig.proxy.answers.append(_answer("album-release-group.json"))
            assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is not None
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
        # another lookup still goes ahead: 130 points left, 129 after it
        assert await rig.get_json("/api/get") == PROXIED_BODY
        # 3 points short, refilled in 6 seconds
        clock.now += 4
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
        clock.now += 2
        rig.proxy.answers.append(_answer("album-release-group.json"))
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is not None
    # a user's aggregate goes ahead whatever is left
    rig.proxy.answers.append(_answer("album-release-group.json"))
    assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is not None
    assert len(rig.proxy.requests) == 13
    assert dict(rig.controller._counters["aggregate"]) == {
        "complete": 12,
        "background_share_limited": 2,
    }
    assert rig.counters() == {"miss": 1}
    assert (await rig.controller.get_diagnostics())["budget_wait_s"] == 0


async def test_aggregate_the_share_holds_back_leaves_the_breaker_its_one_try(
    registered: Rig, clock: ManualClock
) -> None:
    """An aggregate the share holds back does not use the one try of an open breaker."""
    rig = registered
    rig.proxy.answers.extend([Answer(500, {}, {})] * 3)
    for _ in range(3):
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
    # the pause of the aggregate's breaker ends: the next aggregate may try
    clock.now += 60
    with request_priority(RequestPriority.LOW):
        # other lookups leave 131 points, one short of what an aggregate needs
        for _ in range(19):
            assert await rig.get_json("/api/get") == PROXIED_BODY
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
    rig.proxy.answers.append(_answer("album-release-group.json"))
    assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is not None
    assert dict(rig.controller._counters["aggregate"]) == {
        "fallback_proxy_error": 3,
        "background_share_limited": 1,
        "complete": 1,
    }


async def test_retry_after_extends_the_budget_wait(registered: Rig, clock: ManualClock) -> None:
    """An answer with retry_after starts the budget wait, which holds back background work."""
    rig = registered
    rig.proxy.answers.append(_answer("album-deferred.json"))

    with request_priority(RequestPriority.LOW):
        answer = await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE)
        assert answer is not None
        assert not answer.complete
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
        clock.now += 38
        rig.proxy.answers.append(_answer("album-release-group.json"))
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is not None

    assert len(rig.proxy.requests) == 2
    assert dict(rig.controller._counters["aggregate"]) == {
        "incomplete": 1,
        "budget_limited": 1,
        "complete": 1,
    }


@pytest.fixture(params=[(4, 0), (2, 24 * 3600)], ids=["4x", "2x"])
async def new_key(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> tuple[Rig, int]:
    """Return the rig with a new key registered, and the key's price multiplier."""
    multiplier, age = request.param
    await rig.register_new_key(monkeypatch, age)
    return rig, multiplier


@pytest.mark.usefixtures("clock")
async def test_new_key_aggregate_settles_at_the_new_key_price(new_key: tuple[Rig, int]) -> None:
    """A background aggregate of a new key keeps the key's price of one point per response."""
    rig, multiplier = new_key
    rig.proxy.answers.append(_answer("album-release-group.json"))
    with request_priority(RequestPriority.LOW):
        answer = await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE)
    assert answer is not None
    assert len(answer.responses) == 2
    assert (await rig.controller.get_diagnostics())["background_points_left"] == (
        150 - 2 * multiplier
    )


@pytest.mark.usefixtures("clock")
async def test_new_key_aggregate_without_answer_spends_nothing(new_key: tuple[Rig, int]) -> None:
    """A background aggregate of a new key that the proxy refuses spends none of the share."""
    rig, _multiplier = new_key
    rig.proxy.answers.append(Answer(400, {}, {}))
    with request_priority(RequestPriority.LOW):
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
    assert len(rig.proxy.requests) == 1
    assert (await rig.controller.get_diagnostics())["background_points_left"] == 150


@pytest.mark.usefixtures("clock")
async def test_new_key_aggregate_that_fails_keeps_the_new_key_price(
    new_key: tuple[Rig, int],
) -> None:
    """A background aggregate of a new key that fails keeps 12 points at the key's price."""
    rig, multiplier = new_key
    rig.proxy.answers.append(Answer(500, {}, {}))
    with request_priority(RequestPriority.LOW):
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
    assert len(rig.proxy.requests) == 1
    assert (await rig.controller.get_diagnostics())["background_points_left"] == (
        150 - 12 * multiplier
    )


async def test_aggregate_of_a_key_in_its_first_day_runs_from_a_full_share(
    rig: Rig, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At 4x, which would leave less than 120 points, an aggregate runs from a full share."""
    await rig.register_new_key(monkeypatch, 0)
    with request_priority(RequestPriority.LOW):
        rig.proxy.answers.append(_answer("album-release-group.json"))
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is not None
        # 2 responses at 4x leave 142 points: 8 short of a full share, refilled in 16 seconds
        clock.now += 15
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is None
        clock.now += 1
        rig.proxy.answers.append(_answer("album-release-group.json"))
        assert await rig.controller.aggregate(MediaType.ALBUM, ALBUM_EVIDENCE) is not None
    assert len(rig.proxy.requests) == 2
    assert dict(rig.controller._counters["aggregate"]) == {
        "complete": 2,
        "background_share_limited": 1,
    }
