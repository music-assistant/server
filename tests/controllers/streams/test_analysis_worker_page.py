"""Tests for how an analysis worker is paired: its pair request, the servers it finds, its page."""

from __future__ import annotations

import asyncio
import errno
import logging
import re
import socket
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from music_assistant_models.errors import ActionUnavailable, UnsupportedSystemError
from zeroconf import ServiceStateChange

from music_assistant.controllers.streams import analysis_link, analysis_worker_servers
from music_assistant.controllers.streams.analysis_link import (
    CLOSE_UNSUPPORTED_PROTOCOL,
    AnalysisLinkError,
    PairRequest,
)
from music_assistant.controllers.streams.analysis_worker_mode import (
    PairAttempt,
    PairState,
    ServerPairing,
)
from music_assistant.controllers.streams.analysis_worker_page import AnalysisWorkerPage
from music_assistant.controllers.streams.analysis_worker_servers import (
    MASS_SERVICE_TYPE,
    FoundServer,
    ServerFinder,
    ServerNotFoundError,
    server_at,
)
from music_assistant.models.audio_analysis import AudioAnalysisError
from music_assistant.testing import _create_mock_zeroconf
from tests.controllers.streams import analysis_server_rig, test_analysis_worker_mode
from tests.controllers.streams.analysis_server_rig import (
    DOMAIN,
    OTHER,
    SERVER_ID,
    SERVER_NAME,
    SERVER_VERSION,
    VERSIONS,
    WORKER_ID,
    _Rig,
)
from tests.controllers.streams.test_analysis_worker_mode import (
    PAIRING_KEY,
    _Bench,
    _run_track,
    _wait_until,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

# the in-process server, and the worker that is not started yet
rig = analysis_server_rig.rig
bench = test_analysis_worker_mode.bench

WORKER_VERSION = "2.12.0"
# where no server listens
NO_SERVER = "http://127.0.0.1:1"


def _pending(server: _Rig) -> list[PairRequest]:
    """Return the pair requests that wait at the server."""
    return server.pool.pair_requests.pending


def _attempt(bench: _Bench) -> PairAttempt:
    """Return the pair request the worker sent last."""
    attempt = bench.worker.pair_attempt
    assert attempt is not None
    return attempt


def _can_pair(bench: _Bench) -> bool:
    """Return whether the worker may send a pair request now."""
    return bench.worker.can_pair


async def _request(bench: _Bench, server: _Rig, name: str = "Mac mini") -> PairRequest:
    """Let the worker send a pair request and return it as it waits at the server."""
    await bench.worker.request_pairing(server.url, name)
    await _wait_until(lambda: len(_pending(server)) == 1, "the pair request at the server")
    return _pending(server)[0]


@dataclass
class _OtherSite:
    """Something at an address that is no Music Assistant server."""

    url: str
    # the paths that were asked of it
    asked: list[str]


@pytest.fixture
async def other_site(request: pytest.FixtureRequest) -> AsyncIterator[_OtherSite]:
    """Return a site whose /info answers with the status and the body of the parameter."""
    status, body = request.param
    asked: list[str] = []

    async def _answer(request: web.Request) -> web.Response:
        asked.append(request.path)
        if request.path == "/info":
            return web.Response(status=status, text=body, content_type="application/json")
        return web.Response(status=404)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", _answer)
    async with TestServer(app) as server:
        yield _OtherSite(str(server.make_url("")).rstrip("/"), asked)


async def test_an_approved_pair_request_pairs_the_worker(rig: _Rig, bench: _Bench) -> None:
    """A request shows the code of the server, and its approval opens the links of the worker."""
    await bench.worker.start()
    assert _can_pair(bench)
    assert bench.worker.pair_attempt is None

    # typed without its scheme
    await bench.worker.request_pairing(rig.url.removeprefix("http://"), "Mac mini")
    await _wait_until(lambda: len(_pending(rig)) == 1, "the pair request at the server")
    [request] = _pending(rig)

    attempt = _attempt(bench)
    found = FoundServer(SERVER_ID, SERVER_NAME, SERVER_VERSION, rig.url.rstrip("/"))
    assert (attempt.state, attempt.server, attempt.reason) == (PairState.WAITING, found, None)
    assert attempt.code == request.code
    assert re.fullmatch(r"\d{6}", request.code)
    assert request.name == "Mac mini"
    assert not _can_pair(bench)
    assert PAIRING_KEY not in bench.config.data

    await rig.pool.pair_requests.approve(request.worker_id)
    await _wait_until(lambda: bench.worker.pairing is not None, "the pairing of the worker")

    paired = next(worker for worker in rig.pool.workers if worker.id == request.worker_id)
    assert bench.worker.pairing == ServerPairing(
        SERVER_ID, rig.url.rstrip("/"), request.worker_id, paired.key
    )
    assert attempt.state is PairState.APPROVED
    assert bench.config.data[PAIRING_KEY]["worker_id"] == request.worker_id
    await _wait_until(
        lambda: len(rig.pool.connections_of(request.worker_id)) == 2, "the links of the worker"
    )
    assert bench.worker.connected
    assert not _can_pair(bench)


async def test_a_rejected_pair_request_leaves_the_worker_unpaired(rig: _Rig, bench: _Bench) -> None:
    """A request that is rejected in the settings of the server pairs nothing, and says so."""
    await bench.worker.start()
    request = await _request(bench, rig)

    rig.pool.pair_requests.reject(request.worker_id)
    await _wait_until(lambda: _attempt(bench).state is not PairState.WAITING, "the rejection")

    assert _attempt(bench).state is PairState.REFUSED
    assert bench.worker.pairing is None
    assert PAIRING_KEY not in bench.config.data
    assert _can_pair(bench)


async def test_a_pair_request_that_expires_is_not_sent_again(
    rig: _Rig, bench: _Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request nobody approved in time ends as expired, and the worker sends no new one."""
    monkeypatch.setattr(analysis_link, "PAIR_REQUEST_SECONDS", 0.2)
    await bench.worker.start()
    await _request(bench, rig)

    await _wait_until(lambda: _attempt(bench).state is not PairState.WAITING, "the expiry")
    await asyncio.sleep(0.3)

    assert _attempt(bench).state is PairState.EXPIRED
    assert bench.worker.pairing is None
    assert _can_pair(bench)
    assert _pending(rig) == []
    # every pair request the server ever took
    assert len(rig.pool.pair_requests._recent) == 1


async def test_a_cancelled_pair_request_is_gone_at_the_server(rig: _Rig, bench: _Bench) -> None:
    """Taking a request back closes it at the server, which can then not approve it any more."""
    await bench.worker.start()
    request = await _request(bench, rig)

    bench.worker.cancel_pair_request()

    assert bench.worker.pair_attempt is None
    await _wait_until(lambda: _pending(rig) == [], "the end of the request at the server")
    with pytest.raises(ActionUnavailable):
        await rig.pool.pair_requests.approve(request.worker_id)
    assert bench.worker.pairing is None
    assert _can_pair(bench)


async def test_only_one_pair_request_waits_at_a_time(rig: _Rig, bench: _Bench) -> None:
    """While a request waits for its approval the worker sends no second one."""
    await bench.worker.start()
    request = await _request(bench, rig)

    with pytest.raises(ActionUnavailable):
        await bench.worker.request_pairing(rig.url, "Once more")

    assert _pending(rig) == [request]
    assert _attempt(bench).code == request.code


async def test_a_pair_request_to_an_address_without_a_server_fails(bench: _Bench) -> None:
    """An address where nothing answers gets no pair request, and the reason names it."""
    await bench.worker.start()

    await bench.worker.request_pairing(NO_SERVER, "Mac mini")

    attempt = _attempt(bench)
    assert attempt.state is PairState.FAILED
    assert attempt.reason == f"Could not reach a Music Assistant server at {NO_SERVER}"
    assert (attempt.server, attempt.code) == (None, None)
    assert _can_pair(bench)


@pytest.mark.parametrize(
    "other_site",
    [
        (404, "{}"),
        (200, "<html>A router</html>"),
        (200, '["server_id"]'),
        (200, '{"server_version": "2.12.0"}'),
        (200, '{"server_id": "some-id"}'),
        (200, '{"server_id": 7, "server_version": "2.12.0"}'),
    ],
    ids=["no info", "a web page", "a list", "no id", "no version", "an id that is no text"],
    indirect=True,
)
async def test_a_pair_request_only_goes_to_a_music_assistant_server(
    bench: _Bench, other_site: _OtherSite
) -> None:
    """What does not answer its /info as a Music Assistant server is never asked to pair."""
    await bench.worker.start()

    await bench.worker.request_pairing(other_site.url, "Mac mini")

    attempt = _attempt(bench)
    assert attempt.state is PairState.FAILED
    assert attempt.reason == f"{other_site.url} does not answer as a Music Assistant server"
    assert other_site.asked == ["/info"]


@pytest.mark.parametrize(
    "other_site",
    [(200, '{"server_id": "some-id", "server_version": "2.11.0"}')],
    ids=["a server without the routes of a worker"],
    indirect=True,
)
async def test_a_server_that_answers_but_opens_no_connection_is_not_called_unreachable(
    bench: _Bench, other_site: _OtherSite, caplog: pytest.LogCaptureFixture
) -> None:
    """A server that answers without opening the connection is told apart, in plain words."""
    caplog.set_level(logging.WARNING, "music_assistant.analysis_worker")
    not_opened = (
        "The server answered, but did not open the connection. It may run an older "
        "Music Assistant, or a proxy in front of it may not pass WebSockets"
    )
    await bench.worker.start()

    await bench.worker.request_pairing(other_site.url, "Mac mini")

    attempt = _attempt(bench)
    assert (attempt.state, attempt.reason) == (PairState.FAILED, not_opened)
    # what the server said is for the log
    [logged] = [text for text in caplog.messages if text.startswith("The pair request to")]
    assert logged.startswith(f"The pair request to {other_site.url} failed: {not_opened} (404, ")

    # a link says the same as a pair request
    bench.worker.store_pairing(ServerPairing(SERVER_ID, other_site.url, WORKER_ID, bytes(32)))
    await _wait_until(lambda: bench.worker.link_problem is not None, "the failure of a link")
    assert bench.worker.link_problem == not_opened


async def test_a_link_that_is_closed_without_a_reason_says_no_more(
    rig: _Rig, bench: _Bench
) -> None:
    """A server that closes its links without a word leaves no empty reason behind."""
    await bench.start_paired(rig)

    for connection in rig.pool.connections_of(WORKER_ID):
        connection.close()
    await _wait_until(lambda: bench.worker.link_problem is not None, "the end of the links")

    assert bench.worker.link_problem == "Closed by the other end"


async def test_a_pair_request_the_server_has_no_room_for_fails(rig: _Rig, bench: _Bench) -> None:
    """A server that takes no more pair requests tells the worker why."""
    others = [await PairRequest.open(rig.http_session, rig.url, f"Other {n}") for n in range(3)]
    await _wait_until(lambda: len(_pending(rig)) == 3, "the requests of the other workers")
    await bench.worker.start()
    try:
        await bench.worker.request_pairing(rig.url, "Mac mini")
    finally:
        for other in others:
            await other.close()

    attempt = _attempt(bench)
    assert attempt.state is PairState.FAILED
    assert attempt.reason is not None
    assert "Too many pair requests" in attempt.reason
    assert attempt.code is None


async def test_a_worker_with_a_link_sends_no_pair_request(rig: _Rig, bench: _Bench) -> None:
    """A worker that analyses for its server is unpaired there, not from its own page."""
    await bench.start_paired(rig)
    assert not _can_pair(bench)

    with pytest.raises(ActionUnavailable):
        await bench.worker.request_pairing(rig.url, "Mac mini")

    assert _pending(rig) == []
    assert bench.worker.pair_attempt is None


async def test_a_worker_without_a_link_can_be_paired_again(rig: _Rig, bench: _Bench) -> None:
    """A worker whose server is gone takes the pairing of a new request in place of the old."""
    await bench.worker.start()
    bench.pair()
    assert not _can_pair(bench)
    await _wait_until(lambda: bench.worker.link_problem is not None, "the failure of a link")
    assert _can_pair(bench)

    request = await _request(bench, rig)
    await rig.pool.pair_requests.approve(request.worker_id)
    await _wait_until(
        lambda: len(rig.pool.connections_of(request.worker_id)) == 2, "the links of the worker"
    )

    pairing = bench.worker.pairing
    assert pairing is not None
    assert (pairing.server_url, pairing.worker_id) == (rig.url.rstrip("/"), request.worker_id)
    assert bench.worker.link_problem is None


async def test_closing_the_worker_takes_its_pair_request_back(rig: _Rig, bench: _Bench) -> None:
    """A worker that stops leaves no request waiting, at the server or in a task of its own."""
    await bench.worker.start()
    await _request(bench, rig)

    await bench.worker.close()

    assert bench.worker._pair_task is not None
    assert bench.worker._pair_task.cancelled()
    await _wait_until(lambda: _pending(rig) == [], "the end of the request at the server")


async def test_worker_counts_the_tracks_it_analysed(rig: _Rig, bench: _Bench) -> None:
    """A track counts while it is analysed, and as analysed once the server got a result."""
    await bench.start_paired(rig)
    provider = bench.providers[DOMAIN]
    assert (bench.worker.tracks_in_progress, bench.worker.tracks_analysed) == (0, 0)

    provider.may_finalize.clear()
    track = asyncio.ensure_future(_run_track("first", rig.provider))
    await _wait_until(provider.finalizing.is_set, "the work on the result")
    assert (bench.worker.tracks_in_progress, bench.worker.tracks_analysed) == (1, 0)
    provider.may_finalize.set()
    await track
    await _wait_until(lambda: bench.worker.tracks_in_progress == 0, "the end of the track")
    assert bench.worker.tracks_analysed == 1

    # a track no provider made a result of is not an analysed track
    provider.fail_with = AudioAnalysisError("no beat found")
    await _run_track("second", rig.provider)
    await _wait_until(lambda: bench.worker.tracks_in_progress == 0, "the end of the track")
    assert bench.worker.tracks_analysed == 1


async def test_worker_tells_why_a_provider_does_not_run(bench: _Bench) -> None:
    """A provider this machine can not run has its reason, one that still loads has none yet."""
    bench.loads = {
        DOMAIN: [True],
        OTHER: [True],
        "needs_memory": [UnsupportedSystemError("Needs 8 GB of memory")],
        "whole_file": [None],
        "broken": [RuntimeError("No connection to the model host")],
    }
    bench.load_gates[OTHER] = asyncio.Event()
    bench.script_links()

    await bench.worker.start()

    assert bench.worker.providers == {DOMAIN: VERSIONS[DOMAIN]}
    assert bench.worker.provider_problems == {
        OTHER: None,
        "needs_memory": "Needs 8 GB of memory",
        "broken": "Could not load, trying again: No connection to the model host",
    }
    # a provider that never runs on a worker is no problem of this one
    assert [domain for domain, _ in bench.loaded].count("whole_file") == 1
    bench.load_gates[OTHER].set()
    await _wait_until(lambda: OTHER in bench.worker.providers, "the load of the provider")
    assert OTHER not in bench.worker.provider_problems


async def test_worker_follows_its_server_to_the_address_it_announces(
    rig: _Rig, bench: _Bench
) -> None:
    """A server that is gone from its address is found by its id, and its new address kept."""
    bench.found.append(FoundServer("another-server", "Other", SERVER_VERSION, NO_SERVER))
    bench.found.append(FoundServer(SERVER_ID, SERVER_NAME, SERVER_VERSION, rig.url))
    await bench.worker.start()

    stale = bench.pair(key=rig.paired.key)

    await _wait_until(lambda: len(rig.pool.connections_of(WORKER_ID)) == 2, "the links")
    assert stale.server_url != rig.url
    assert bench.worker.pairing == ServerPairing(SERVER_ID, rig.url, WORKER_ID, rig.paired.key)
    assert bench.config.data[PAIRING_KEY]["server_url"] == rig.url
    assert bench.config.saved_at_once[PAIRING_KEY]
    assert bench.worker.link_problem is None


async def test_worker_stays_at_its_address_without_its_server_elsewhere(
    rig: _Rig, bench: _Bench
) -> None:
    """Another server on the network is never taken for the server of the worker."""
    bench.found.append(FoundServer("another-server", "Other", SERVER_VERSION, rig.url))
    await bench.worker.start()

    stale = bench.pair(key=rig.paired.key)
    await _wait_until(lambda: bench.worker.link_problem is not None, "the failure of a link")

    assert bench.worker.pairing == stale
    assert rig.pool.connections_of(WORKER_ID) == []


async def test_a_refusal_at_an_announced_address_does_not_unpair_the_worker(
    rig: _Rig, bench: _Bench, caplog: pytest.LogCaptureFixture
) -> None:
    """Only the address a worker was paired at can tell it that it is not paired any more."""
    caplog.set_level(logging.WARNING, "music_assistant.analysis_worker")
    bench.found.append(FoundServer(SERVER_ID, SERVER_NAME, SERVER_VERSION, rig.url))
    await bench.worker.start()

    # with a key the server at the announced address does not know
    stale = bench.pair()
    await _wait_until(
        lambda: bench.worker.link_problem is not None or bench.worker.pairing is None,
        "the failure of a link",
    )

    assert bench.worker.pairing == stale
    # in plain words: what the network said is for the log
    assert bench.worker.link_problem == "Could not reach the server"
    [logged] = [text for text in caplog.messages if text.startswith("No link to the server")]
    assert logged.startswith("No link to the server: Could not reach the server (")
    assert "server.invalid" in logged


async def test_a_server_that_answers_is_not_looked_for_elsewhere(bench: _Bench) -> None:
    """A server that refuses a link at its own address is not asked at another one."""
    bench.found.append(FoundServer(SERVER_ID, SERVER_NAME, SERVER_VERSION, NO_SERVER))
    refused = AnalysisLinkError("Unsupported protocol", CLOSE_UNSUPPORTED_PROTOCOL)
    links = bench.script_links(refused, refused)
    await bench.worker.start()

    stale = bench.pair()
    await _wait_until(lambda: bench.worker.link_problem is not None, "the refusal")

    assert links.asked_of == [stale.server_url]
    assert bench.worker.pairing == stale


class _Announced:
    """The lookup of a mDNS service, which answers with what a test lets a server announce."""

    # by the name of the service: its properties, addresses and port, None without an answer
    services: ClassVar[dict[str, tuple[dict[str, str | None], list[str], int] | None]] = {}

    def __init__(self, service_type: str, name: str) -> None:
        assert service_type == MASS_SERVICE_TYPE
        self._service = _Announced.services[name]
        self.decoded_properties, self._addresses, self.port = self._service or ({}, [], 0)

    async def async_request(self, _zeroconf: Any, _timeout: float) -> bool:
        return self._service is not None

    def parsed_addresses(self, _version: Any) -> list[str]:
        return self._addresses


@dataclass
class _Network:
    """The mDNS of a test: what the servers on it announce."""

    browser: MagicMock

    def announce(
        self,
        service: str,
        change: ServiceStateChange = ServiceStateChange.Added,
        answers: bool = True,
        **properties: str | None,
    ) -> None:
        """
        Tell the finder that the service of a server came, changed or left.

        :param service: The id of the server, which its service is named after.
        :param change: What happened to the service.
        :param answers: Whether the service answers when it is looked up.
        :param properties: What the service says of its server, on top of or in place of its id.
        """
        name = f"{service}.{MASS_SERVICE_TYPE}"
        described = {"server_id": service, "server_version": SERVER_VERSION, **properties}
        _Announced.services[name] = (described, ["192.0.2.7"], 8095) if answers else None
        [handler] = self.browser.call_args.kwargs["handlers"]
        handler(
            zeroconf=MagicMock(), service_type=MASS_SERVICE_TYPE, name=name, state_change=change
        )


@pytest.fixture
def network(bench: _Bench, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Network]:
    """Let the worker of the bench look for servers on a network without any real mDNS."""
    monkeypatch.setattr(_Announced, "services", {})
    bench.mass.discovery.aiozc = _create_mock_zeroconf()
    with (
        patch.object(analysis_worker_servers, "AsyncServiceBrowser", autospec=True) as browser,
        patch.object(analysis_worker_servers, "AsyncServiceInfo", _Announced),
    ):
        bench.worker._servers = ServerFinder(bench.mass)
        yield _Network(browser)


async def test_finder_lists_the_servers_that_announce_themselves(
    bench: _Bench, network: _Network
) -> None:
    """A server is listed with the address it gives out, follows its changes and leaves again."""
    finder = bench.worker._servers
    finder.start()
    zeroconf = bench.mass.discovery.aiozc.zeroconf
    assert network.browser.call_args.args == (zeroconf, MASS_SERVICE_TYPE)
    assert finder.servers == []

    network.announce("id-b", name="Study", base_url="https://192.0.2.9:8095/")
    network.announce("id-a", name="attic")
    # what names no server, and what does not answer when it is looked up
    network.announce("id-c", name="No id", server_id=None)
    network.announce("id-e", answers=False)
    await asyncio.sleep(0)

    attic = FoundServer("id-a", "attic", SERVER_VERSION, "http://192.0.2.7:8095")
    study = FoundServer("id-b", "Study", SERVER_VERSION, "https://192.0.2.9:8095")
    assert bench.worker.servers == [attic, study]
    assert finder.with_id("id-b") == study
    assert finder.with_id("id-e") is None

    network.announce("id-b", ServiceStateChange.Updated, name="Study", base_url="http://192.0.2.10")
    network.announce("id-a", ServiceStateChange.Removed)
    await asyncio.sleep(0)

    assert finder.servers == [FoundServer("id-b", "Study", SERVER_VERSION, "http://192.0.2.10")]

    await finder.close()
    network.browser.return_value.async_cancel.assert_awaited_once_with()


async def test_worker_finds_the_new_address_of_its_server_on_the_network(
    rig: _Rig, bench: _Bench, network: _Network
) -> None:
    """A worker whose server got another address connects to the one the server announces."""
    await bench.worker.start()
    network.announce(SERVER_ID, name=SERVER_NAME, base_url=rig.url)

    bench.pair(key=rig.paired.key)

    await _wait_until(lambda: len(rig.pool.connections_of(WORKER_ID)) == 2, "the links")
    pairing = bench.worker.pairing
    assert pairing is not None
    assert pairing.server_url == rig.url.rstrip("/")


@pytest.mark.parametrize(
    ("address", "url"),
    [
        ("192.0.2.7", "http://192.0.2.7:8095"),
        (" mass.local:8123 ", "http://mass.local:8123"),
        ("https://music.example.com/some/page?x=1", "https://music.example.com"),
        ("http://192.0.2.7", "http://192.0.2.7"),
    ],
)
async def test_an_address_stands_for_the_web_port_of_a_server(address: str, url: str) -> None:
    """A host without a port means the web port of a server, a URL is taken by its origin."""
    asked: list[str] = []

    class _Session:
        def get(self, asked_url: str, **_: Any) -> Any:
            asked.append(asked_url)
            raise aiohttp.ClientConnectionError

    with pytest.raises(ServerNotFoundError, match="Could not reach a Music Assistant server"):
        await server_at(_Session(), address)  # type: ignore[arg-type]

    assert asked == [f"{url}/info"]


@pytest.mark.parametrize("address", ["", "   ", "ftp://192.0.2.7", "http://", "fe80::1"])
async def test_what_is_no_address_of_a_server_is_not_asked(address: str) -> None:
    """Only a host or a web address is asked whether it is a server."""
    with pytest.raises(ServerNotFoundError, match="is not the address of a server"):
        await server_at(MagicMock(spec=[]), address)


@dataclass
class _Page:
    """The page of the worker of the bench, as a browser reaches it."""

    page: AnalysisWorkerPage
    session: aiohttp.ClientSession
    url: str

    async def status(self) -> dict[str, Any]:
        """Return what the page shows now."""
        async with self.session.get(f"{self.url}/status") as response:
            assert response.status == 200
            status: dict[str, Any] = await response.json()
            return status

    async def post(self, path: str, origin: str | None = "", **fields: Any) -> tuple[int, str]:
        """
        Post JSON to a route of the page and return the status and the text of the answer.

        :param path: The route.
        :param origin: The Origin of the request, that of the page by default, None for none.
        :param fields: The fields of the JSON body.
        """
        headers = {} if origin is None else {"Origin": origin or self.url}
        async with self.session.post(
            f"{self.url}/{path}", headers=headers, json=fields
        ) as response:
            return response.status, await response.text()


@pytest.fixture
async def page(bench: _Bench) -> AsyncIterator[_Page]:
    """Return the page of the worker of the bench, which is started, on a free port."""
    bench.mass.version = WORKER_VERSION
    bench.mass.get_provider_manifest.side_effect = lambda domain: SimpleNamespace(
        name=domain.replace("_", " ").title()
    )
    bench.loads[OTHER] = [UnsupportedSystemError("Needs 8 GB of memory")]
    await bench.worker.start()
    worker_page = AnalysisWorkerPage(bench.mass, bench.worker)
    await worker_page.start("127.0.0.1", 0)
    try:
        async with aiohttp.ClientSession() as session:
            yield _Page(worker_page, session, f"http://127.0.0.1:{worker_page.port}")
    finally:
        await worker_page.close()


async def test_page_is_one_document_that_talks_to_its_worker_only(page: _Page) -> None:
    """The page loads nothing from elsewhere, and its browser is told to keep it that way."""
    async with page.session.get(page.url) as response:
        assert response.status == 200
        assert response.content_type == "text/html"
        policy = response.headers["Content-Security-Policy"]
        document = await response.text()

    assert "default-src 'none'" in policy
    assert "connect-src 'self'" in policy
    assert "frame-ancestors 'none'" in policy
    assert re.findall(r"""(?:src|href)=["']([^"']+)""", document) == [
        "resources/common.css",
        "logo.png",
    ]
    assert "://" not in document
    assert re.findall(r"""fetch\(([^,)]+)""", document) == ['"status"', "path"]
    for asset in ("resources/common.css", "logo.png"):
        async with page.session.get(f"{page.url}/{asset}") as response:
            assert response.status == 200


async def test_page_uses_no_class_that_its_stylesheet_hides(page: _Page) -> None:
    """The stylesheet of the server hides some classes until asked: the page uses none of them."""
    async with page.session.get(page.url) as response:
        document = await response.text()
    async with page.session.get(f"{page.url}/resources/common.css") as response:
        stylesheet = await response.text()

    hidden = set(re.findall(r"^\.([\w-]+) \{[^}]*display: none", stylesheet, re.MULTILINE))
    used = {name for names in re.findall(r'class="([^"]+)"', document) for name in names.split()}
    assert "error" in hidden
    assert used & hidden == set()


async def test_page_of_a_worker_that_is_not_paired(bench: _Bench, page: _Page) -> None:
    """An unpaired worker shows the servers it found, and a name for itself to pair under."""
    bench.found.append(FoundServer("id-a", "Attic", "2.12.1", "http://192.0.2.7:8095"))

    assert await page.status() == {
        "view": "pair",
        "version": WORKER_VERSION,
        "name": socket.gethostname().split(".")[0],
        "can_pair": True,
        "servers": [{"name": "Attic", "url": "http://192.0.2.7:8095", "version": "2.12.1"}],
        "pair_request": None,
        "pairing": None,
        "providers": [
            {"name": "Echo Analysis", "version": VERSIONS[DOMAIN], "problem": None},
            {"name": "Other Analysis", "version": None, "problem": "Needs 8 GB of memory"},
        ],
        "tracks_in_progress": 0,
        "tracks_analysed": 0,
    }


async def test_page_sends_the_pair_request_and_shows_its_code(
    rig: _Rig, bench: _Bench, page: _Page
) -> None:
    """The page pairs the worker: it shows the code of the request, then the server it has."""
    assert (await page.post("pair", server=rig.url, name="  Mac mini "))[0] == 200
    await _wait_until(lambda: len(_pending(rig)) == 1, "the pair request at the server")
    [request] = _pending(rig)
    assert request.name == "Mac mini"

    shown = await page.status()
    assert shown["view"] == "request"
    assert shown["can_pair"] is False
    assert shown["pair_request"] == {
        "state": "waiting",
        "code": request.code,
        "reason": None,
        "server_name": SERVER_NAME,
        "server_url": rig.url.rstrip("/"),
        "server_version": SERVER_VERSION,
    }

    await rig.pool.pair_requests.approve(request.worker_id)
    await _wait_until(
        lambda: len(rig.pool.connections_of(request.worker_id)) == 2, "the links of the worker"
    )
    await _run_track("track", rig.provider)
    await _wait_until(lambda: bench.worker.tracks_analysed == 1, "the end of the track")

    shown = await page.status()
    assert shown["view"] == "paired"
    assert shown["pairing"] == {
        "server_name": None,
        "server_url": rig.url.rstrip("/"),
        "connected": True,
        "problem": None,
    }
    assert (shown["tracks_in_progress"], shown["tracks_analysed"]) == (0, 1)
    assert shown["pair_request"]["state"] == "approved"
    # a worker with a link is not paired again from its page
    assert await page.post("pair", server=rig.url, name="Mac mini") == (
        409,
        "This worker can not send a pair request now.",
    )
    assert _pending(rig) == []
    # what the page gets never holds the key, and nothing names the track
    pairing = bench.worker.pairing
    assert pairing is not None
    async with page.session.get(f"{page.url}/status") as response:
        text = await response.text()
    assert pairing.key.hex() not in text
    assert "key" not in text
    assert "secret" not in text


async def test_page_answers_a_pair_request_it_refuses_in_its_own_words(
    bench: _Bench, page: _Page
) -> None:
    """Nothing of an error of the worker reaches the answer of the page."""
    refusal = ActionUnavailable("What went wrong inside")
    with patch.object(bench.worker, "request_pairing", AsyncMock(side_effect=refusal)):
        answer = await page.post("pair", server=NO_SERVER, name="Mac mini")

    assert answer == (409, "This worker can not send a pair request now.")


async def test_page_names_the_server_the_worker_is_paired_with(bench: _Bench, page: _Page) -> None:
    """The page shows the name its server announces, which no other server stands in for."""
    pairing = bench.pair()
    bench.found.append(FoundServer("id-other", "Attic", "2.12.1", pairing.server_url))
    assert (await page.status())["pairing"]["server_name"] is None

    bench.found.append(FoundServer(SERVER_ID, "Living room", "2.12.0", pairing.server_url))

    shown = (await page.status())["pairing"]
    assert (shown["server_name"], shown["server_url"]) == ("Living room", pairing.server_url)


async def test_page_suggests_the_name_of_this_machine(rig: _Rig, page: _Page) -> None:
    """A pair request without a name goes out under the name of the machine."""
    assert (await page.post("pair", server=rig.url, name=" "))[0] == 200

    await _wait_until(lambda: len(_pending(rig)) == 1, "the pair request at the server")
    assert [request.name for request in _pending(rig)] == [socket.gethostname().split(".")[0]]


async def test_page_takes_its_pair_request_back(rig: _Rig, page: _Page) -> None:
    """Cancelling on the page closes the request at the server and offers to pair again."""
    await page.post("pair", server=rig.url, name="Mac mini")
    await _wait_until(lambda: len(_pending(rig)) == 1, "the pair request at the server")

    assert (await page.post("cancel"))[0] == 200

    await _wait_until(lambda: _pending(rig) == [], "the end of the request at the server")
    shown = await page.status()
    assert (shown["view"], shown["pair_request"], shown["can_pair"]) == ("pair", None, True)


async def test_page_shows_why_a_pair_request_failed(page: _Page) -> None:
    """A request that could not be sent leaves its reason on the page, which offers a new one."""
    assert (await page.post("pair", server=NO_SERVER, name="Mac mini"))[0] == 200

    shown = await page.status()
    assert (shown["view"], shown["can_pair"]) == ("pair", True)
    assert shown["pair_request"] == {
        "state": "failed",
        "code": None,
        "reason": f"Could not reach a Music Assistant server at {NO_SERVER}",
        "server_name": NO_SERVER,
        "server_url": None,
        "server_version": None,
    }


async def test_page_of_a_paired_worker_without_a_link_offers_to_pair_again(
    bench: _Bench, page: _Page
) -> None:
    """A worker that can not reach its server says why, and can be paired with another one."""
    stale = bench.pair()
    assert (await page.status())["view"] == "paired"
    await _wait_until(lambda: bench.worker.link_problem is not None, "the failure of a link")

    shown = await page.status()

    assert (shown["view"], shown["can_pair"]) == ("pair", True)
    assert shown["pairing"]["server_url"] == stale.server_url
    assert shown["pairing"]["connected"] is False
    assert shown["pairing"]["problem"] == "Could not reach the server"


@pytest.mark.parametrize("path", ["pair", "cancel"])
@pytest.mark.parametrize(
    "origin",
    [None, "null", "http://evil.example", "http://127.0.0.1", "http://127.0.0.1:1"],
    ids=["no origin", "an opaque origin", "another site", "no port", "another port"],
)
async def test_page_refuses_a_change_that_is_not_its_own(
    rig: _Rig, bench: _Bench, page: _Page, path: str, origin: str | None
) -> None:
    """A page elsewhere in the browser of the user can not make the worker do anything."""
    if path == "cancel":
        await _request(bench, rig)

    status, text = await page.post(path, origin, server=rig.url, name="Mac mini")

    assert (status, text) == (
        403,
        "The worker only takes this from its own page. Open this page at the address of the "
        "machine the worker runs on, and try again.",
    )
    # no pair request was sent, and the one that waited was not taken back
    assert len(_pending(rig)) == (1 if path == "cancel" else 0)
    assert len(rig.pool.pair_requests._recent) == (1 if path == "cancel" else 0)


@pytest.mark.parametrize("path", ["pair", "cancel"])
@pytest.mark.parametrize(
    "content_type",
    ["application/x-www-form-urlencoded", "text/plain", "multipart/form-data; boundary=x"],
)
async def test_page_takes_a_change_as_json_only(
    rig: _Rig, bench: _Bench, page: _Page, path: str, content_type: str
) -> None:
    """What a form of another page could send is refused, whatever it holds."""
    if path == "cancel":
        await _request(bench, rig)
    body = f'{{"server": "{rig.url}", "name": "Mac mini"}}'

    async with page.session.post(
        f"{page.url}/{path}",
        data=body,
        headers={"Origin": page.url, "Content-Type": content_type},
    ) as response:
        assert response.status == 415

    assert len(_pending(rig)) == (1 if path == "cancel" else 0)


@pytest.mark.parametrize(
    "body",
    ["not json", '["a list"]', "{}", '{"server": " ", "name": "x"}', '{"server": 7, "name": "x"}'],
)
async def test_page_refuses_a_pair_request_it_can_not_read(
    rig: _Rig, page: _Page, body: str
) -> None:
    """A body that names no server sends nothing."""
    async with page.session.post(
        f"{page.url}/pair",
        data=body,
        headers={"Origin": page.url, "Content-Type": "application/json"},
    ) as response:
        assert response.status == 400

    assert len(rig.pool.pair_requests._recent) == 0


async def test_page_listens_on_the_address_and_port_it_is_started_with(bench: _Bench) -> None:
    """The page is served where the start of the worker says, and nowhere else."""
    worker_page = AnalysisWorkerPage(bench.mass, bench.worker)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]
    bench.mass.version = WORKER_VERSION
    await worker_page.start("127.0.0.1", free_port)
    try:
        assert worker_page.port == free_port
        assert worker_page._server.bind_ip == "127.0.0.1"
        async with (
            aiohttp.ClientSession() as session,
            session.get(f"http://127.0.0.1:{free_port}/status") as response,
        ):
            assert response.status == 200
    finally:
        await worker_page.close()


@pytest.mark.parametrize("address", ["0.0.0.0", "127.0.0.1"], ids=["every", "a chosen one"])
async def test_page_does_not_start_on_a_port_that_is_in_use(bench: _Bench, address: str) -> None:
    """A port that is taken fails the start with the error of the system, and leaves nothing."""
    worker_page = AnalysisWorkerPage(bench.mass, bench.worker)
    with socket.socket() as holder:
        holder.bind((address, 0))
        holder.listen()
        taken_port = holder.getsockname()[1]

        with pytest.raises(OSError, match="in use") as refused:
            await worker_page.start(address, taken_port)

    assert refused.value.errno == errno.EADDRINUSE
    await worker_page.close()


async def test_page_does_not_start_on_an_address_this_machine_does_not_have(
    bench: _Bench,
) -> None:
    """The page never listens wider than asked: an address that is not there fails the start."""
    worker_page = AnalysisWorkerPage(bench.mass, bench.worker)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]

    with pytest.raises(OSError, match="does not have the address") as refused:
        await worker_page.start("192.0.2.7", free_port)

    assert refused.value.errno == errno.EADDRNOTAVAIL
    assert "192.0.2.7" in str(refused.value)
    async with aiohttp.ClientSession() as session:
        with pytest.raises(aiohttp.ClientConnectorError):
            await session.get(f"http://127.0.0.1:{free_port}/status")
    await worker_page.close()
