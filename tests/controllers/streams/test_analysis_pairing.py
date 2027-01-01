"""Tests for pairing an analysis worker: the request, its code and the lines in the settings."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from music_assistant_models.enums import ConfigEntryType
from music_assistant_models.errors import ActionUnavailable

from music_assistant.controllers.streams import analysis_link, controller
from music_assistant.controllers.streams.analysis_link import (
    CLOSE_PAIRING_EXPIRED,
    CLOSE_PAIRING_REJECTED,
    CLOSE_TOO_MANY_PAIR_REQUESTS,
    CLOSE_UNSUPPORTED_PROTOCOL,
    LINK_PROTOCOL,
    PAIR_PATH,
    PAIR_REQUEST_SECONDS,
    AnalysisLink,
    AnalysisLinkError,
    PairRequest,
)
from music_assistant.controllers.streams.analysis_pairing import (
    MAX_PENDING_REQUESTS,
    MAX_RECENT_REQUESTS,
)
from music_assistant.controllers.streams.analysis_worker_settings import (
    handle_worker_config_action,
    worker_config_entries,
)
from tests.controllers.streams import analysis_server_rig
from tests.controllers.streams.analysis_server_rig import (
    DOMAIN,
    SERVER_ID,
    VERSIONS,
    WORKER_ID,
    _Rig,
    _start,
    _until,
)
from tests.controllers.streams.test_analysis_workers import _Deadlines, _Socket, _spoil

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Coroutine

    from music_assistant.controllers.streams.controller import StreamsController

# the in-process server of the link tests, which serves the pair requests as well
rig = analysis_server_rig.rig

# makes of the fields of a message what a test sends in their place
type _Bend = Callable[[dict[str, Any]], Any]

KEY = bytes(range(100, 132))
PLAIN_CLOSE = (1000, b"")
TOO_MANY = b"Too many pair requests: try again in a few minutes"
STRINGS = Path(controller.__file__).with_name("strings.json")


class _ByHand:
    """One end of a pair request made by hand, so that a test can bend each of its messages."""

    def __init__(self, *, worker: bool) -> None:
        self.noise = analysis_link._start_pair_noise(initiator=worker)
        self.random = bytes(range(32)) if worker else bytes(range(32, 64))
        self.worker_id = "0123456789abcdef" * 2
        # what the other end sent, as far as it was read
        self.received: list[dict[str, Any]] = []

    @property
    def handshake_hash(self) -> bytes:
        """Return the hash of the handshake, which is done."""
        return bytes(self.noise.get_handshake_hash())

    def seal(self, fields: Any) -> bytes:
        """Return a message with these fields."""
        return bytes(self.noise.encrypt(json.dumps(fields).encode()))

    def unseal(self, frame: bytes) -> dict[str, Any]:
        """Return the fields of a message of the other end."""
        self.received.append(json.loads(bytes(self.noise.decrypt(frame))))
        return self.received[-1]

    # the worker end

    def first(self) -> bytes:
        """Return the handshake message of a worker."""
        return bytes(self.noise.write_message())

    def hello_fields(self) -> dict[str, Any]:
        """Return the fields of the hello of a worker, once it has the answer to its handshake."""
        return {
            "protocol": LINK_PROTOCOL,
            "id": self.worker_id,
            "name": "By hand",
            "commitment": analysis_link._commitment(self.handshake_hash, self.random).hex(),
        }

    def hello(self, answer: bytes, bend: _Bend | None = None) -> bytes:
        """Return the hello of a worker, bent if asked."""
        self.noise.read_message(answer)
        return self.seal(_bent(self.hello_fields(), bend))

    def reveal(self, challenge: bytes, bend: _Bend | None = None) -> bytes:
        """Return the reveal of a worker, bent if asked."""
        self.unseal(challenge)
        return self.seal(_bent({"random": self.random.hex()}, bend))

    # the server end

    def answer(self, first: bytes) -> bytes:
        """Return the answer of a server to the handshake message of a worker."""
        self.noise.read_message(first)
        return bytes(self.noise.write_message())

    def challenge(self, hello: bytes, bend: _Bend | None = None) -> bytes:
        """Return the random value of a server, bent if asked."""
        self.unseal(hello)
        return self.seal(_bent({"random": self.random.hex()}, bend))

    def pairing(self, reveal: bytes, bend: _Bend | None = None) -> bytes:
        """Return what an approval sends, bent if asked."""
        self.unseal(reveal)
        return self.seal(_bent({"key": KEY.hex(), "server_id": SERVER_ID}, bend))


def _bent(fields: dict[str, Any], bend: _Bend | None) -> Any:
    """Return the fields of a message, or what a test makes of them."""
    return fields if bend is None else bend(fields)


def _with(field: str, value: Any) -> _Bend:
    """Return a bend that gives a field another value."""
    return lambda fields: fields | {field: value}


def _without(field: str) -> _Bend:
    """Return a bend that leaves a field out."""
    return lambda fields: {key: value for key, value in fields.items() if key != field}


def _instead(message: Any) -> _Bend:
    """Return a bend that sends something else in place of the fields."""
    return lambda _: message


@pytest.fixture
async def opened(rig: _Rig) -> AsyncIterator[list[Any]]:  # noqa: ARG001 - closes before the rig
    """Return a list for the requests and WebSockets a test opens, which are closed after it."""
    requests: list[Any] = []
    yield requests
    for request in requests:
        await request.close()


def _pending(rig: _Rig) -> list[PairRequest]:
    """Return the requests that wait on the server."""
    return rig.pool.pair_requests.pending


async def _request(rig: _Rig, opened: list[Any], name: str = "Mac mini") -> PairRequest:
    """Open a pair request the way a worker does and wait until it waits on the server."""
    waiting = len(_pending(rig))
    opened.append(await PairRequest.open(rig.http_session, rig.url, name))
    await _until(lambda: len(_pending(rig)) > waiting)
    return cast("PairRequest", opened[-1])


async def _connect(rig: _Rig, opened: list[Any]) -> aiohttp.ClientWebSocketResponse:
    """Open a WebSocket to the route of the pair requests, which hands the test its pongs."""
    opened.append(await rig.http_session.ws_connect(f"{rig.url}{PAIR_PATH}", autoping=False))
    return cast("aiohttp.ClientWebSocketResponse", opened[-1])


async def _by_hand(
    rig: _Rig,
    opened: list[Any],
    worker: _ByHand,
    hello: _Bend | None = None,
    reveal: _Bend | None = None,
    until: str = "reveal",
) -> aiohttp.ClientWebSocketResponse:
    """Send a pair request by hand, up to and including the message that is named."""
    websocket = await _connect(rig, opened)
    await websocket.send_bytes(worker.first())
    if until == "first":
        return websocket
    await websocket.send_bytes(worker.hello(await websocket.receive_bytes(), hello))
    if until == "hello":
        return websocket
    await websocket.send_bytes(worker.reveal(await websocket.receive_bytes(), reveal))
    return websocket


async def _close_of(websocket: aiohttp.ClientWebSocketResponse) -> tuple[Any, Any]:
    """Return the code and the reason the server closed a WebSocket with."""
    # a server that goes on with the request answers the ping instead
    await websocket.ping()
    frame = await websocket.receive()
    assert frame.type is aiohttp.WSMsgType.CLOSE, frame
    return frame.data, frame.extra


def _code(handshake_hash: bytes, worker_random: bytes, server_random: bytes) -> str:
    """Return the code of a pair request, worked out apart from the code under test."""
    digest = hashlib.sha256(b"pair-code" + handshake_hash + worker_random + server_random)
    return f"{int.from_bytes(digest.digest()[:8]) % 1_000_000:06d}"


async def test_approved_request_pairs_the_worker(rig: _Rig, opened: list[Any]) -> None:
    """Both ends show one code; an approval hands the worker a key that opens its links."""
    request = await _request(rig, opened)
    (pending,) = _pending(rig)
    assert (pending.worker_id, pending.name) == (request.worker_id, "Mac mini")
    assert pending.code == request.code
    assert re.fullmatch(r"[0-9]{6}", request.code)
    assert re.fullmatch(r"[0-9a-f]{32}", request.worker_id)
    outcome = asyncio.ensure_future(request.outcome())

    await rig.pool.pair_requests.approve(request.worker_id)

    key, server_id = await outcome
    assert server_id == SERVER_ID
    assert _pending(rig) == []
    paired = rig.pool.workers[-1]
    assert (paired.id, paired.name, paired.key) == (request.worker_id, "Mac mini", key)
    stored = rig.config.data["core/streams/analysis_workers"]
    assert [record["id"] for record in stored] == [WORKER_ID, request.worker_id]
    assert rig.config.saved_at_once == {"core/streams/analysis_workers": True}
    await rig.connect(worker_id=request.worker_id, key=key)
    await _until(lambda: len(rig.pool.connections_of(request.worker_id)) == 1)


async def test_every_request_gets_an_id_and_a_code_of_its_own(rig: _Rig, opened: list[Any]) -> None:
    """A worker makes a new id for every request, and its code is made anew as well."""
    requests = []
    for _ in range(MAX_PENDING_REQUESTS):
        requests.append(await PairRequest.open(rig.http_session, rig.url, "Mac mini"))
        opened.append(requests[-1])

    assert len({request.worker_id for request in requests}) == MAX_PENDING_REQUESTS
    await _until(lambda: len(_pending(rig)) == MAX_PENDING_REQUESTS)
    # three codes of six digits that are equal by chance: once in a million million runs
    assert len({request.code for request in requests}) > 1


async def test_rejected_request_tells_the_worker(rig: _Rig, opened: list[Any]) -> None:
    """A rejection closes the request with a reason, and pairs nothing."""
    request = await _request(rig, opened)
    outcome = asyncio.ensure_future(request.outcome())

    rig.pool.pair_requests.reject(request.worker_id)

    with pytest.raises(AnalysisLinkError, match="rejected in the settings") as refused:
        await outcome
    assert refused.value.close_code == CLOSE_PAIRING_REJECTED
    assert _pending(rig) == []
    assert [worker.id for worker in rig.pool.workers] == [WORKER_ID]


async def test_request_expires(rig: _Rig, opened: list[Any]) -> None:
    """A request that is not answered in its time is closed with a reason, and pairs nothing."""
    deadlines = _Deadlines()
    with patch.object(analysis_link, "asyncio", deadlines):
        request = await _request(rig, opened)
        # the upgrade request of the worker, the handshake of each end, and the time the
        # request may wait on the server
        *_, expiry = sorted(deadlines.taken, key=lambda deadline: cast("float", deadline.when()))
        assert len(deadlines.taken) == 4
        now = asyncio.get_running_loop().time()
        waits = cast("float", expiry.when()) - now
        assert PAIR_REQUEST_SECONDS - 60 < waits <= PAIR_REQUEST_SECONDS
        outcome = asyncio.ensure_future(request.outcome())

        expiry.reschedule(now)

        with pytest.raises(AnalysisLinkError, match="expired") as refused:
            await outcome
    assert refused.value.close_code == CLOSE_PAIRING_EXPIRED
    await _until(lambda: _pending(rig) == [])
    with pytest.raises(ActionUnavailable):
        await rig.pool.pair_requests.approve(request.worker_id)
    assert [worker.id for worker in rig.pool.workers] == [WORKER_ID]


async def test_fourth_request_is_refused_while_three_wait(rig: _Rig, opened: list[Any]) -> None:
    """A request beyond the three that may wait is refused with a reason; the three stay."""
    waiting = [await _request(rig, opened, f"Worker {n}") for n in range(MAX_PENDING_REQUESTS)]

    with pytest.raises(AnalysisLinkError, match=TOO_MANY.decode()) as refused:
        await PairRequest.open(rig.http_session, rig.url, "One more")

    assert refused.value.close_code == CLOSE_TOO_MANY_PAIR_REQUESTS
    assert [pending.name for pending in _pending(rig)] == ["Worker 0", "Worker 1", "Worker 2"]
    # a place that comes free is taken by the next request
    rig.pool.pair_requests.reject(waiting[0].worker_id)
    await _request(rig, opened, "One more")
    assert [pending.name for pending in _pending(rig)] == ["Worker 1", "Worker 2", "One more"]


async def test_requests_that_come_in_together_do_not_exceed_the_three(
    rig: _Rig, opened: list[Any]
) -> None:
    """Of four requests that are under way at once, the last to complete is refused."""
    workers = [_ByHand(worker=True) for _ in range(MAX_PENDING_REQUESTS + 1)]
    websockets = []
    for number, worker in enumerate(workers):
        worker.worker_id = f"{number:032x}"
        websockets.append(await _by_hand(rig, opened, worker, until="hello"))
    assert _pending(rig) == []

    for worker, websocket in zip(workers, websockets, strict=True):
        waiting = len(_pending(rig))
        await websocket.send_bytes(worker.reveal(await websocket.receive_bytes()))
        if worker is not workers[-1]:
            await _until(lambda waiting=waiting: len(_pending(rig)) > waiting)  # type: ignore[misc]

    assert await _close_of(websockets[-1]) == (CLOSE_TOO_MANY_PAIR_REQUESTS, TOO_MANY.decode())
    assert [pending.worker_id for pending in _pending(rig)] == [w.worker_id for w in workers[:3]]


async def test_only_so_many_requests_are_taken_in_the_time_of_one(
    rig: _Rig, opened: list[Any]
) -> None:
    """A peer cannot keep asking: its requests are counted, whether they complete or not."""
    for _ in range(MAX_RECENT_REQUESTS):
        await (await _connect(rig, opened)).close()

    with pytest.raises(AnalysisLinkError, match=TOO_MANY.decode()) as refused:
        await PairRequest.open(rig.http_session, rig.url, "One more")
    assert refused.value.close_code == CLOSE_TOO_MANY_PAIR_REQUESTS

    loop = cast("MagicMock", rig.controller.mass.loop)
    loop.time.return_value += PAIR_REQUEST_SECONDS - 1
    with pytest.raises(AnalysisLinkError, match=TOO_MANY.decode()):
        await PairRequest.open(rig.http_session, rig.url, "One more")
    # a second past the time of a request: a sum of floats does not land exactly on it
    loop.time.return_value += 2
    await _request(rig, opened, "One more")
    assert [pending.name for pending in _pending(rig)] == ["One more"]


@pytest.mark.parametrize("known", ["paired", "waiting"])
async def test_request_with_an_id_that_is_in_use_is_refused(
    rig: _Rig, opened: list[Any], known: str
) -> None:
    """A request cannot take the id of a paired worker or of a request that waits."""
    worker = _ByHand(worker=True)
    if known == "paired":
        rig.pool.add_worker(worker.worker_id, "Paired")
    else:
        await _by_hand(rig, opened, _ByHand(worker=True))
        await _until(lambda: len(_pending(rig)) == 1)
    waiting = _pending(rig)
    paired = rig.pool.workers

    websocket = await _by_hand(rig, opened, worker)

    assert await _close_of(websocket) == (1000, "")
    assert _pending(rig) == waiting
    assert rig.pool.workers == paired


async def test_name_of_a_worker_is_made_fit_to_show(rig: _Rig, opened: list[Any]) -> None:
    """Control characters are taken out of the name of a worker, and it is cut to size."""
    name = "\x1b[31mMac\x00 mini\n\u202e\u2028" + "x" * 100

    await _request(rig, opened, name)

    (pending,) = _pending(rig)
    assert pending.name == "[31mMac mini" + "x" * 52
    assert len(pending.name) == 64


async def test_request_whose_connection_closes_is_gone_at_once(
    rig: _Rig, opened: list[Any]
) -> None:
    """A worker that goes away takes its request with it."""
    request = await _request(rig, opened)

    await request.close()

    await _until(lambda: _pending(rig) == [])
    with pytest.raises(ActionUnavailable, match="This pair request is gone"):
        await rig.pool.pair_requests.approve(request.worker_id)
    with pytest.raises(ActionUnavailable, match="This pair request is gone"):
        rig.pool.pair_requests.reject(request.worker_id)
    assert [worker.id for worker in rig.pool.workers] == [WORKER_ID]


async def test_worker_has_nothing_to_say_while_it_waits(rig: _Rig, opened: list[Any]) -> None:
    """A message of a worker whose request waits ends the request."""
    worker = _ByHand(worker=True)
    websocket = await _by_hand(rig, opened, worker)
    await _until(lambda: len(_pending(rig)) == 1)

    await websocket.send_bytes(worker.seal({"key": "please"}))

    assert await _close_of(websocket) == (1000, "")
    await _until(lambda: _pending(rig) == [])


async def test_reveal_that_does_not_match_the_commitment_ends_the_request(
    rig: _Rig, opened: list[Any]
) -> None:
    """A worker that reveals another value than it committed to gets no code on the server."""
    worker = _ByHand(worker=True)

    websocket = await _by_hand(rig, opened, worker, reveal=_with("random", bytes(32).hex()))

    assert await _close_of(websocket) == (1000, "")
    assert _pending(rig) == []
    # the request itself is one the server takes
    await _by_hand(rig, opened, _ByHand(worker=True))
    await _until(lambda: len(_pending(rig)) == 1)


@pytest.mark.parametrize("choice", ["own_values", "value_of_the_server", "values_of_the_ends"])
async def test_peer_in_the_middle_cannot_make_the_two_codes_equal(
    rig: _Rig, opened: list[Any], choice: str
) -> None:
    """A peer that runs a handshake with each end gets two codes, whatever values it sends on."""
    seen: dict[str, Any] = {}

    async def _in_the_middle(request: web.Request) -> web.WebSocketResponse:
        to_worker = web.WebSocketResponse()
        await to_worker.prepare(request)
        as_server, as_worker = _ByHand(worker=False), _ByHand(worker=True)
        to_server = await _connect(rig, opened)
        await to_server.send_bytes(as_worker.first())
        as_worker.noise.read_message(await to_server.receive_bytes())
        await to_worker.send_bytes(as_server.answer(await to_worker.receive_bytes()))
        hello = as_server.unseal(await to_worker.receive_bytes())
        own_hello = as_worker.hello_fields() | {"id": hello["id"], "name": hello["name"]}
        if choice == "values_of_the_ends":
            # the commitment of the worker, to reveal its value to the server later on
            own_hello["commitment"] = hello["commitment"]
        await to_server.send_bytes(as_worker.seal(own_hello))
        server_random = bytes.fromhex(as_worker.unseal(await to_server.receive_bytes())["random"])
        if choice != "own_values":
            as_server.random = server_random
        await to_worker.send_bytes(as_server.seal({"random": as_server.random.hex()}))
        worker_random = bytes.fromhex(as_server.unseal(await to_worker.receive_bytes())["random"])
        if choice == "values_of_the_ends":
            as_worker.random = worker_random
        await to_server.send_bytes(as_worker.seal({"random": as_worker.random.hex()}))
        # what each end makes its code of
        seen["of_worker"] = (as_server.handshake_hash, worker_random, as_server.random)
        seen["of_server"] = (as_worker.handshake_hash, as_worker.random, server_random)
        seen["to_server"] = to_server
        # until the worker closes its request
        await to_worker.receive()
        return to_worker

    app = web.Application()
    app.router.add_get(PAIR_PATH, _in_the_middle)
    async with TestServer(app) as middle:
        request = await PairRequest.open(rig.http_session, str(middle.make_url("")), "Mac mini")
        try:
            await _until(lambda: "to_server" in seen)
            assert request.code == _code(*seen["of_worker"])
            if choice == "values_of_the_ends":
                # a commitment holds for the handshake it was made in
                assert await _close_of(seen["to_server"]) == (1000, "")
                assert _pending(rig) == []
            else:
                await _until(lambda: len(_pending(rig)) == 1)
                (pending,) = _pending(rig)
                assert pending.code == _code(*seen["of_server"])
                # the handshake of each end is in its code, and the peer holds two of them
                assert seen["of_server"][0] != seen["of_worker"][0]
        finally:
            await request.close()


def test_code_depends_on_the_handshake_and_on_both_random_values() -> None:
    """Another handshake or another value of either end gives another code."""
    values = (bytes(32), bytes(range(32)), bytes(range(32, 64)))

    codes = {
        (h, w, s): analysis_link._pair_code(h, w, s) for h in values for w in values for s in values
    }

    assert codes == {(h, w, s): _code(h, w, s) for h, w, s in codes}
    assert len(set(codes.values())) == len(codes) == 27
    assert all(re.fullmatch(r"[0-9]{6}", code) for code in codes.values())
    # digits in front that are zero are part of the code
    assert analysis_link._pair_code(bytes(32), bytes(32), (1039).to_bytes(32)) == "000571"


@pytest.mark.parametrize("gone", ["connection", "not_taken", "cancelled"])
async def test_approval_whose_key_cannot_be_sent_pairs_nothing(rig: _Rig, gone: str) -> None:
    """An approval whose key cannot be sent pairs no worker, and keeps no record of it."""
    socket = _Socket()
    blocked = asyncio.Event()

    async def _never_taken(_: bytes) -> None:
        blocked.set()
        await asyncio.Event().wait()

    if gone == "connection":
        socket.send_error = aiohttp.ClientConnectionResetError("Cannot write to closing transport")
    else:
        socket.send_bytes = _never_taken  # type: ignore[method-assign, assignment]
    worker_id = "ab" * 16
    noise = MagicMock()
    noise.encrypt.return_value = b"sealed"
    pair_request = PairRequest(cast("web.WebSocketResponse", socket), noise, worker_id, "Mac", "1")
    requests = rig.pool.pair_requests
    requests._pending[worker_id] = pair_request
    deadlines = _Deadlines()

    with patch.object(analysis_link, "asyncio", deadlines):
        approval = asyncio.ensure_future(requests.approve(worker_id))
        if gone != "connection":
            await blocked.wait()
            # the key is with the paired worker while it is handed over
            assert [worker.id for worker in rig.pool.workers] == [WORKER_ID, worker_id]
        if gone == "not_taken":
            (deadline,) = deadlines.taken
            deadline.reschedule(asyncio.get_running_loop().time())
        if gone == "cancelled":
            approval.cancel()
        with pytest.raises((asyncio.CancelledError, ActionUnavailable)) as failed:
            await approval

    if gone == "cancelled":
        assert isinstance(failed.value, asyncio.CancelledError)
    else:
        assert cast("ActionUnavailable", failed.value).translation_key == "analysis_worker_gone"
    assert [worker.id for worker in rig.pool.workers] == [WORKER_ID]
    stored = rig.config.data["core/streams/analysis_workers"]
    assert [record["id"] for record in stored] == [WORKER_ID]
    assert rig.config.saved_at_once == {"core/streams/analysis_workers": True}
    assert requests.pending == []
    # the request is closed in a task of its own, which ran before the approval was over
    assert socket.closed_with == PLAIN_CLOSE


@pytest.mark.parametrize("stage", ["first", "hello", "reveal"])
async def test_request_has_one_deadline_until_its_code_that_a_ping_does_not_move(
    rig: _Rig, opened: list[Any], stage: str
) -> None:
    """A peer that only pings, at any point before the code, is closed in time."""
    worker = _ByHand(worker=True)
    deadlines = _Deadlines()
    frame = None
    with patch.object(analysis_link, "asyncio", deadlines):
        websocket = await _connect(rig, opened)
        if stage != "first":
            await websocket.send_bytes(worker.first())
            answer = await websocket.receive_bytes()
            if stage == "reveal":
                await websocket.send_bytes(worker.hello(answer))
                worker.unseal(await websocket.receive_bytes())
        # a pong tells that the server reads the WebSocket, on the time of its handshake
        await websocket.ping()
        assert (await websocket.receive()).type is aiohttp.WSMsgType.PONG
        (deadline,) = deadlines.taken
        deadline.reschedule(asyncio.get_running_loop().time() + 0.01)
        # far more pings than the time that is left has room for
        for _ in range(20000):
            await websocket.ping()
            frame = await websocket.receive()
            if frame.type is aiohttp.WSMsgType.CLOSE:
                break

    assert frame is not None
    assert frame.type is aiohttp.WSMsgType.CLOSE
    assert _pending(rig) == []


async def test_worker_gives_up_on_a_server_that_says_nothing() -> None:
    """A worker does not wait on a server that opens the WebSocket and never answers."""
    started = asyncio.Event()

    async def _silent(request: web.Request) -> web.WebSocketResponse:
        websocket = web.WebSocketResponse()
        await websocket.prepare(request)
        async for _ in websocket:
            # the worker sent its handshake message
            started.set()
        return websocket

    app = web.Application()
    app.router.add_get(PAIR_PATH, _silent)
    deadlines = _Deadlines()
    async with TestServer(app) as server, aiohttp.ClientSession() as http_session:
        with patch.object(analysis_link, "asyncio", deadlines):
            url = str(server.make_url(""))
            opening = asyncio.ensure_future(PairRequest.open(http_session, url, "Mac mini"))
            await started.wait()
            # the WebSocket is open, so what runs is the deadline of the handshake
            assert len(deadlines.taken) == 2
            deadlines.taken[1].reschedule(asyncio.get_running_loop().time())
            with pytest.raises(AnalysisLinkError, match="not completed in time"):
                await opening


@pytest.mark.parametrize("opens", ["pair_request", "link"])
async def test_worker_gives_up_on_a_server_that_does_not_answer_its_request(opens: str) -> None:
    """A worker does not wait on a server that takes its connection and never answers it."""
    connected, done = asyncio.Event(), asyncio.Event()

    async def _never_answers(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connected.set()
        await done.wait()
        writer.close()

    server = await asyncio.start_server(_never_answers, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    deadlines = _Deadlines()
    async with server, aiohttp.ClientSession() as http_session:
        with patch.object(analysis_link, "asyncio", deadlines):
            worker: Coroutine[Any, Any, object]
            if opens == "link":
                worker = AnalysisLink.connect(http_session, url, WORKER_ID, KEY, VERSIONS)
            else:
                worker = PairRequest.open(http_session, url, "Mac mini")
            opening = asyncio.ensure_future(worker)
            try:
                await connected.wait()
                (deadline,) = deadlines.taken
                now = asyncio.get_running_loop().time()
                waits = cast("float", deadline.when()) - now
                assert 0 < waits <= analysis_link._HANDSHAKE_TIMEOUT

                deadline.reschedule(now)

                with pytest.raises(AnalysisLinkError, match="it did not answer in time"):
                    await opening
            finally:
                opening.cancel()
                done.set()


async def test_worker_does_not_wait_for_an_answer_without_end(rig: _Rig, opened: list[Any]) -> None:
    """A worker gives up a request the server neither answers nor closes, and closes it."""
    request = await _request(rig, opened)
    deadlines = _Deadlines()

    with patch.object(analysis_link, "asyncio", deadlines):
        outcome = asyncio.ensure_future(request.outcome())
        # the wait starts with its deadline
        await asyncio.sleep(0)
        (deadline,) = deadlines.taken
        now = asyncio.get_running_loop().time()
        # the server closes a request of its own accord before the worker gives up on it
        assert cast("float", deadline.when()) - now > PAIR_REQUEST_SECONDS
        deadline.reschedule(now)
        with pytest.raises(AnalysisLinkError, match="did not answer the pair request in time"):
            await outcome

    await _until(lambda: _pending(rig) == [])


async def test_closing_the_pool_closes_the_route_and_the_requests(
    rig: _Rig, opened: list[Any]
) -> None:
    """The route of the pair requests is released with that of the links."""
    request = await _request(rig, opened)
    outcome = asyncio.ensure_future(request.outcome())
    webserver = cast("MagicMock", rig.controller.mass.webserver)
    routes = [call.args[0] for call in webserver.register_dynamic_route.call_args_list]
    assert routes == [analysis_link.LINK_PATH, PAIR_PATH]

    rig.pool.close()

    assert webserver.register_dynamic_route.return_value.call_count == 2
    assert _pending(rig) == []
    with pytest.raises(AnalysisLinkError):
        await outcome


# what is no message of a pair request at all
NO_FIELDS: tuple[Any, ...] = ([], "text", 5, None, {})


def _frame_sizes() -> dict[str, int]:
    """Return the size of each frame of a pair request, by the name of its message."""
    worker, server = _ByHand(worker=True), _ByHand(worker=False)
    frames = {"handshake": worker.first()}
    frames["answer"] = server.answer(frames["handshake"])
    frames["hello"] = worker.hello(frames["answer"])
    frames["challenge"] = server.challenge(frames["hello"])
    frames["reveal"] = worker.reveal(frames["challenge"])
    frames["pairing"] = server.pairing(frames["reveal"])
    return {message: len(frame) for message, frame in frames.items()}


def _bent_messages_of_a_worker() -> dict[tuple[str, str], _Bend]:
    """Return what a peer can send as the hello and the reveal of a worker, each with its name."""
    not_fit: dict[str, tuple[Any, ...]] = {
        "id": (None, 5, "", "0123", "0" * 31, "0" * 33, "A" * 32, "g" * 32, "0" * 32 + "\n", []),
        "name": (None, 5, "", "   ", "\x00\x1f\n", ["Mac"]),
        "commitment": (None, 5, "", "zz" * 32, "00" * 31, "00" * 33, [0]),
    }
    bends: dict[tuple[str, str], _Bend] = {}
    for field, values in not_fit.items():
        bends["hello", f"without {field}"] = _without(field)
        for value in values:
            bends["hello", f"{field} {value!r}"] = _with(field, value)
    for message in ("hello", "reveal"):
        # a hello without fields has no protocol number, which is refused with a reason
        for fields in NO_FIELDS[: -1 if message == "hello" else None]:
            bends[message, f"{fields!r}"] = _instead(fields)
    for value in (None, 5, "zz" * 32, "00" * 31, bytes(32).hex()):
        bends["reveal", f"random {value!r}"] = _with("random", value)
    return bends


async def test_whatever_a_peer_sends_as_a_pair_request_ends_it() -> None:
    """Whatever comes in place of a message of a worker, the server closes the request."""

    async def _ending(
        message: str,
        spoil: Callable[[bytes], bytes] | None = None,
        bend: _Bend | None = None,
    ) -> tuple[str, Any, int]:
        """Return the error a request ends in, how it is closed and what the peer was sent."""
        worker = _ByHand(worker=True)
        frames: dict[str, Callable[[list[bytes]], bytes]] = {"handshake": lambda _: worker.first()}
        if message != "handshake":
            frames["hello"] = lambda sent: worker.hello(
                sent[0], bend if message == "hello" else None
            )
        if message == "reveal":
            frames["reveal"] = lambda sent: worker.reveal(sent[1], bend)
        if spoil is not None:
            valid = frames[message]
            frames[message] = lambda sent: spoil(valid(sent))
        socket = _Socket(*frames.values())
        try:
            await PairRequest.accept(cast("web.WebSocketResponse", socket))
        except Exception as err:  # noqa: BLE001 - the test is about which error it is
            return type(err).__name__, socket.closed_with, len(socket.sent)
        return "none", socket.closed_with, len(socket.sent)

    sizes = _frame_sizes()
    endings: dict[tuple[str, str], tuple[str, Any, int]] = {}
    for message in ("handshake", "hello", "reveal"):
        for what, spoil in _spoil(sizes[message]):
            endings[message, what] = await _ending(message, spoil)
    for (message, what), bend in _bent_messages_of_a_worker().items():
        endings[message, what] = await _ending(message, bend=bend)

    # the request itself is taken: the server sent its handshake and its random value
    assert await _ending("reveal") == ("none", None, 2)
    refused = b"Unsupported protocol: update Music Assistant on both machines"
    other_protocols = [_with("protocol", protocol) for protocol in (None, 0, 2, "1", [1])]
    for bend in (*other_protocols, _without("protocol"), _instead({})):
        assert await _ending("hello", bend=bend) == (
            "AnalysisLinkError",
            (CLOSE_UNSUPPORTED_PROTOCOL, refused),
            1,
        )
    # a handshake of another worker is as good as this one, and gets its answer; the random
    # value of the server is sent for a hello only, and nothing after it
    sent = {"handshake": (0, 1), "hello": (1,), "reveal": (2,)}
    odd = {
        case: ending
        for case, ending in endings.items()
        if ending[:2] != ("AnalysisLinkError", PLAIN_CLOSE) or ending[2] not in sent[case[0]]
    }
    assert odd == {}
    assert len(endings) == 1435


async def test_whatever_a_server_answers_to_a_pair_request_ends_it() -> None:
    """Whatever comes in place of a message of the server, the worker closes the request."""
    http_session = MagicMock()
    http_session.ws_connect = AsyncMock()

    async def _ending(
        message: str,
        spoil: Callable[[bytes], bytes] | None = None,
        bend: _Bend | None = None,
    ) -> tuple[str, Any, int]:
        """Return the error a request ends in, how it is closed and what the server was sent."""
        server = _ByHand(worker=False)
        frames: dict[str, Callable[[list[bytes]], bytes]] = {
            "answer": lambda sent: server.answer(sent[0])
        }
        if message != "answer":
            frames["challenge"] = lambda sent: server.challenge(
                sent[1], bend if message == "challenge" else None
            )
        if message == "pairing":
            frames["pairing"] = lambda sent: server.pairing(sent[2], bend)
        if spoil is not None:
            valid = frames[message]
            frames[message] = lambda sent: spoil(valid(sent))
        socket = _Socket(*frames.values())
        http_session.ws_connect.return_value = socket
        try:
            request = await PairRequest.open(http_session, "http://server", "Mac mini")
            assert await request.outcome() == (KEY, SERVER_ID)
        except Exception as err:  # noqa: BLE001 - the test is about which error it is
            return f"{type(err).__name__}: {err}", socket.closed_with, len(socket.sent)
        return "none", socket.closed_with, len(socket.sent)

    sizes = _frame_sizes()
    endings: dict[tuple[str, str], tuple[str, Any, int]] = {}
    for message in ("answer", "challenge", "pairing"):
        for what, spoil in _spoil(sizes[message]):
            endings[message, what] = await _ending(message, spoil)
        for fields in NO_FIELDS if message != "answer" else ():
            endings[message, f"{fields!r}"] = await _ending(message, bend=_instead(fields))
    not_fit: dict[tuple[str, str], tuple[Any, ...]] = {
        ("challenge", "random"): (None, 5, "zz" * 32, "00" * 31),
        ("pairing", "key"): (None, 5, "zz" * 32, KEY.hex()[2:], KEY.hex() + "00"),
        ("pairing", "server_id"): (None, 5, ["server"]),
    }
    for (message, field), values in not_fit.items():
        for value in values:
            endings[message, f"{field} {value!r}"] = await _ending(
                message, bend=_with(field, value)
            )
    for field in ("key", "server_id"):
        endings["pairing", f"without {field}"] = await _ending("pairing", bend=_without(field))

    # the exchange itself is taken, and the request is closed once it has its outcome
    assert await _ending("pairing") == ("none", PLAIN_CLOSE, 3)
    # a worker reveals its random value for the random value of the server only
    not_valid = "AnalysisLinkError: Received a message that is not valid"
    expected = {
        "answer": ("AnalysisLinkError: Handshake with the server failed", PLAIN_CLOSE, 1),
        "challenge": (not_valid, PLAIN_CLOSE, 2),
        "pairing": (not_valid, PLAIN_CLOSE, 3),
    }
    odd = {case: ending for case, ending in endings.items() if ending != expected[case[0]]}
    assert odd == {}
    assert len(endings) == 1335


@pytest.mark.parametrize("end", ["server", "worker"])
async def test_connection_that_is_gone_in_a_pair_request_is_a_closed_link(end: str) -> None:
    """A pair request whose connection drops ends as a link that closed."""
    socket = _Socket(_ByHand(worker=True).first())
    socket.send_error = aiohttp.ClientConnectionResetError("Cannot write to closing transport")
    http_session = MagicMock()
    http_session.ws_connect = AsyncMock(return_value=socket)
    if end == "server":
        request = PairRequest.accept(cast("web.WebSocketResponse", socket))
    else:
        request = PairRequest.open(http_session, "http://server", "Mac mini")

    with pytest.raises(AnalysisLinkError, match="The link is closed"):
        await request

    assert socket.closed_with == PLAIN_CLOSE


async def test_error_in_the_code_of_a_pair_request_is_not_a_refusal() -> None:
    """An error that is no answer to what the peer sent is raised as it is."""
    worker = _ByHand(worker=True)
    socket = _Socket(
        lambda _: worker.first(),
        lambda sent: worker.hello(sent[0]),
        lambda sent: worker.reveal(sent[1]),
    )

    with (
        patch.object(analysis_link, "_pair_code", side_effect=LookupError("broken")),
        pytest.raises(LookupError, match="broken"),
    ):
        await PairRequest.accept(cast("web.WebSocketResponse", socket))

    assert socket.closed_with == PLAIN_CLOSE


def _lines(rig: _Rig) -> list[tuple[str, ConfigEntryType, str | None, list[str] | None]]:
    """Return the key, the type, the text and its arguments of every line of the workers."""
    return [
        (entry.key, entry.type, entry.translation_key, entry.translation_params)
        for entry in worker_config_entries(rig.pool)
    ]


async def test_settings_show_nothing_without_a_request_or_a_worker(rig: _Rig) -> None:
    """The settings get no line while no worker is paired and none asks to be."""
    rig.pool.remove_worker(WORKER_ID)

    assert worker_config_entries(rig.pool) == []


async def test_settings_show_a_request_with_its_code_and_its_buttons(
    rig: _Rig, opened: list[Any]
) -> None:
    """A request that waits shows its name and code, with a button to approve or reject it."""
    rig.pool.remove_worker(WORKER_ID)
    name = "Mac (Office) [1](http://mini) <b>*1* \\n&"
    request = await _request(rig, opened, name)

    worker_id = request.worker_id
    # the line is read as Markdown, in which the name of a worker is text and nothing else
    shown = (
        "Mac &#40;Office&#41; &#91;1&#93;&#40;http&#58;&#47;&#47;mini&#41; "
        "&#60;b&#62;&#42;1&#42; &#92;n&#38;"
    )
    assert _lines(rig) == [
        (
            f"analysis_worker_request_{worker_id}",
            ConfigEntryType.LABEL,
            "analysis_worker_request",
            [shown, request.code],
        ),
        (
            f"analysis_worker_approve_{worker_id}",
            ConfigEntryType.ACTION,
            "analysis_worker_approve",
            [name],
        ),
        (
            f"analysis_worker_reject_{worker_id}",
            ConfigEntryType.ACTION,
            "analysis_worker_reject",
            [name],
        ),
    ]
    entries = worker_config_entries(rig.pool)
    assert {entry.category for entry in entries} == {"audio_analysis"}
    assert not any(entry.destructive for entry in entries)


@pytest.mark.parametrize("state", ["not_connected", "connected", "analyzing", "update"])
async def test_settings_show_a_paired_worker_with_its_state(rig: _Rig, state: str) -> None:
    """A paired worker shows what its links tell, with a button to remove it."""
    if state == "update":
        # a worker that runs one provider at another version, next to a link that is in order
        await rig.connect_idle({DOMAIN: VERSIONS[DOMAIN] + 1})
    if state != "not_connected":
        await rig.connect_idle()
    if state == "analyzing":
        await rig.connect_idle()
        await _start("track", rig.provider)

    entries = worker_config_entries(rig.pool)

    assert _lines(rig) == [
        (
            f"analysis_worker_state_{WORKER_ID}",
            ConfigEntryType.LABEL,
            f"analysis_worker_{state}",
            ["Worker"],
        ),
        (
            f"analysis_worker_remove_{WORKER_ID}",
            ConfigEntryType.ACTION,
            "analysis_worker_remove",
            ["Worker"],
        ),
    ]
    assert [entry.destructive for entry in entries] == [False, True]
    assert {entry.category for entry in entries} == {"audio_analysis"}


async def test_every_line_of_the_workers_has_its_text(rig: _Rig, opened: list[Any]) -> None:
    """Every text a line, a button or an error of the workers names is in the strings."""
    strings = json.loads(STRINGS.read_text())["config_entries"]
    errors = json.loads(STRINGS.read_text())["errors"]
    states = ("not_connected", "connected", "analyzing", "update")
    rig.pool.remove_worker(WORKER_ID)
    await _request(rig, opened)

    with patch(
        "music_assistant.controllers.streams.analysis_worker_settings._state_of",
        side_effect=states,
    ):
        for _ in states:
            rig.pool.add_worker(f"{len(rig.pool.workers):032x}", "Worker")
        texts = {entry.translation_key for entry in worker_config_entries(rig.pool)}

    assert len(texts) == 8
    for text in texts:
        assert "{0}" in strings[text]["label"], text
    assert "{1}" in strings["analysis_worker_request"]["label"]
    with pytest.raises(ActionUnavailable) as gone:
        rig.pool.pair_requests.reject("no such request")
    assert {gone.value.translation_key, "analysis_worker_gone"} <= errors.keys()
    assert gone.value.translation_owner == "core.streams"


async def test_buttons_of_the_settings_approve_reject_and_remove(
    rig: _Rig, opened: list[Any]
) -> None:
    """Each button does what it says, for the worker its key names."""
    approved, rejected = await _request(rig, opened, "One"), await _request(rig, opened, "Two")
    outcomes = [asyncio.ensure_future(request.outcome()) for request in (approved, rejected)]
    await rig.connect_idle()
    (connection,) = rig.pool.connections_of(WORKER_ID)

    for action in (
        f"analysis_worker_approve_{approved.worker_id}",
        f"analysis_worker_reject_{rejected.worker_id}",
        f"analysis_worker_remove_{WORKER_ID}",
    ):
        assert await handle_worker_config_action(rig.pool, action)

    key, _ = await outcomes[0]
    with pytest.raises(AnalysisLinkError, match="rejected"):
        await outcomes[1]
    assert [(worker.id, worker.key) for worker in rig.pool.workers] == [(approved.worker_id, key)]
    assert connection.closed
    assert [line[0] for line in _lines(rig)] == [
        f"analysis_worker_state_{approved.worker_id}",
        f"analysis_worker_remove_{approved.worker_id}",
    ]
    # a button of a request that is gone tells so, and an action of something else is left alone
    with pytest.raises(ActionUnavailable, match="This pair request is gone"):
        await handle_worker_config_action(rig.pool, f"analysis_worker_reject_{rejected.worker_id}")
    assert not await handle_worker_config_action(rig.pool, "analysis_worker_request_1")
    assert not await handle_worker_config_action(rig.pool, "reset")


async def test_settings_of_the_streams_controller_hold_the_workers(
    streams_controller: StreamsController,
) -> None:
    """The lines of the workers are in the settings, and are shown again after an action."""
    pool = streams_controller.audio_analysis.worker_pool
    worker = pool.add_worker("ab" * 16, "Mac mini")
    lines = [f"analysis_worker_state_{worker.id}", f"analysis_worker_remove_{worker.id}"]

    before = [entry.key for entry in await streams_controller.get_config_entries()]
    after = await streams_controller.handle_config_action(lines[1])

    assert before[-2:] == lines
    assert pool.workers == []
    assert isinstance(after, tuple)
    assert [entry.key for entry in after] == before[:-2]
    with pytest.raises(ActionUnavailable):
        await streams_controller.handle_config_action("no_such_action")
