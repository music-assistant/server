"""Tests for the worker's end of the analysis links: what a Music Assistant runs as a worker."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar, Self, cast
from unittest.mock import MagicMock, patch

import aiohttp
import pytest
from music_assistant_models.enums import CoreState, ProviderType
from music_assistant_models.errors import UnsupportedSystemError

from music_assistant import mass as mass_module
from music_assistant import providers as providers_package
from music_assistant.constants import ENCRYPT_SUFFIX
from music_assistant.controllers.streams import (
    analysis_worker_mode,
    analysis_worker_page,
    analysis_worker_servers,
    analysis_workers,
)
from music_assistant.controllers.streams.analysis_link import (
    CLOSE_NOT_PAIRED,
    CLOSE_UNSUPPORTED_PROTOCOL,
    AnalysisLink,
    AnalysisLinkError,
    MessageType,
)
from music_assistant.controllers.streams.analysis_worker_mode import (
    MAX_SESSIONS,
    AnalysisWorker,
    ServerPairing,
)
from music_assistant.controllers.streams.analysis_worker_servers import FoundServer
from music_assistant.controllers.streams.audio_analysis import MODEL_IDLE_UNLOAD_SECONDS
from music_assistant.helpers.util import purge_provider_modules
from music_assistant.mass import ANALYSIS_WORKER_DIR, PROVIDER_RETRY_DELAYS, MusicAssistant
from music_assistant.models.audio_analysis import AudioAnalysisData, AudioAnalysisError
from music_assistant.testing import _create_mock_zeroconf
from tests.controllers.streams import analysis_server_rig
from tests.controllers.streams.analysis_server_rig import (
    DOMAIN,
    OTHER,
    SERVER_ID,
    SETTINGS,
    STREAM_CHUNKS,
    VERSIONS,
    WORKER_ID,
    _analyse,
    _Config,
    _EchoProvider,
    _Rig,
    _start,
    _until,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
    from contextlib import AbstractContextManager

    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.controllers.streams.analysis_workers import WorkerConnection

# the in-process server the worker of a test is paired with
rig = analysis_server_rig.rig

PAIRING_KEY = "analysis_worker_pairing"
UNLOAD_TIMER = "analysis_worker_unload_idle_models"
# providers that need no models, in the layout of the providers folder of the server
FIXTURE_PROVIDERS = Path(__file__).parent / "fixtures" / "analysis_worker_providers"
# a second of analysis audio of the tracks of the rig
CHUNK_SIZE = 192000
# the start message of a track of one provider
START = (
    MessageType.START,
    json.dumps({"sample_rate": 48000, "duration": 3.0, "providers": {DOMAIN: {}}}).encode(),
)


class _WorkerConfig(_Config):
    """The parts of the config controller that a worker keeps its pairing with."""

    def __init__(self) -> None:
        super().__init__()
        # whether each save was to be written at once
        self.saves: list[bool] = []

        # the raw values of the core controllers, by controller and key
        self.core: dict[tuple[str, str], Any] = {}

    def remove(self, key: str) -> None:
        self.data.pop(key, None)

    def save(self, immediate: bool = False) -> None:
        self.saves.append(immediate)

    def get_raw_core_config_value(self, core_module: str, key: str, default: Any = None) -> Any:
        return self.core.get((core_module, key), default)


class _FoundServers:
    """The servers a test puts on the network of the worker, in place of those mDNS finds."""

    def __init__(self, _mass: MusicAssistant) -> None:
        self.servers: list[FoundServer] = []

    def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    def with_id(self, server_id: str) -> FoundServer | None:
        return next((s for s in self.servers if s.server_id == server_id), None)


class _WorkerProvider(_EchoProvider):
    """A provider as a worker runs it: with default settings, and a test can hold it up."""

    has_unloadable_models = True

    def __init__(self, mass: MusicAssistant, domain: str = DOMAIN) -> None:
        super().__init__(mass, domain)
        self.analysis_version = VERSIONS[domain]
        self.analysis_settings = tuple(SETTINGS[domain])
        cast("MagicMock", self.config).get_value = MagicMock(return_value="default")
        # the settings each session ran with
        self.settings_used: list[dict[str, Any]] = []
        # cleared to hold up the audio of a session, or its result
        self.may_process = asyncio.Event()
        self.may_process.set()
        self.may_finalize = asyncio.Event()
        self.may_finalize.set()
        # set once a session works on its result
        self.finalizing = asyncio.Event()
        self.chunks_taken = 0
        # the result is made once this many chunks arrived, None to make it at the end
        self.finish_after: int | None = None
        # how often work of a session was cancelled while it was held up
        self.cancelled = 0
        self.models_freed = 0

    async def process_pcm_chunk(self, session_id: str, pcm_chunk: bytes) -> None:
        self.chunks_taken += 1
        await self._held_up_by(self.may_process)
        await super().process_pcm_chunk(session_id, pcm_chunk)
        if self.chunks_taken == self.finish_after:
            await self.finalize(session_id)

    async def _start_analysis(
        self, session_id: str, streamdetails: StreamDetails, audio_format: AudioFormat
    ) -> bool:
        self.settings_used.append(
            {key: self._analysis_setting(session_id, key) for key in self.analysis_settings}
        )
        return await super()._start_analysis(session_id, streamdetails, audio_format)

    async def _finalize(self, session_id: str) -> AudioAnalysisData | None:
        self.finalizing.set()
        await self._held_up_by(self.may_finalize)
        return await super()._finalize(session_id)

    def _free_models(self) -> None:
        self.models_freed += 1

    async def _held_up_by(self, event: asyncio.Event) -> None:
        try:
            await event.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise


class _WatchedLink(AnalysisLink):
    """The link of a worker, which keeps what it received and whether it is read right now."""

    # every link that was opened, and how often one was asked for
    opened: ClassVar[list[_WatchedLink]] = []
    attempts: ClassVar[int] = 0

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.received: list[MessageType] = []
        self.reading = False
        _WatchedLink.opened.append(self)

    @classmethod
    async def connect(cls, *args: Any) -> Self:
        _WatchedLink.attempts += 1
        return await super().connect(*args)

    async def receive(self) -> tuple[MessageType, bytes]:
        self.reading = True
        try:
            message = await super().receive()
        finally:
            self.reading = False
        self.received.append(message[0])
        return message


class _ScriptedLink:
    """A link without a server: it hands out the messages of a script, then waits for its end."""

    def __init__(self, *messages: tuple[MessageType, bytes]) -> None:
        self._messages = list(messages)
        self._ended = asyncio.Event()
        self._end = AnalysisLinkError("The link is closed")
        self.sent: list[tuple[MessageType, Any]] = []
        self.closed = False

    def end(self, error: AnalysisLinkError) -> None:
        """End the link the way the server does."""
        self._end = error
        self._ended.set()

    async def receive(self) -> tuple[MessageType, bytes]:
        # a message takes a moment to arrive, in which the worker gets on with what it has
        await asyncio.sleep(0.01)
        if self._messages:
            return self._messages.pop(0)
        await self._ended.wait()
        raise self._end

    async def send(self, kind: MessageType, payload: dict[str, Any] | bytes = b"") -> None:
        self.sent.append((kind, payload))

    async def close(self) -> None:
        self.closed = True
        self._ended.set()


class _ScriptedLinks:
    """Stands in for the link class of the worker: every link it opens is the next of a script."""

    def __init__(self, *outcomes: _ScriptedLink | AnalysisLinkError) -> None:
        # an error is what opening the link fails with; after the script every link waits
        self._outcomes = list(outcomes)
        # when each link was asked for, on the clock of the loop, and the hello it was to say
        self.asked_at: list[float] = []
        self.hellos: list[dict[str, int]] = []
        # the address of the server each link was asked of
        self.asked_of: list[str] = []
        self.opened: list[_ScriptedLink] = []
        # cleared to hold up the answer of the server to every link that is asked for
        self.may_answer = asyncio.Event()
        self.may_answer.set()

    @property
    def waits(self) -> list[float]:
        """Return the seconds between every two links that were asked for."""
        return [later - sooner for sooner, later in itertools.pairwise(self.asked_at)]

    async def connect(self, *args: Any) -> _ScriptedLink:
        self.asked_at.append(asyncio.get_running_loop().time())
        self.hellos.append(args[4])
        self.asked_of.append(args[1])
        outcome = self._outcomes.pop(0) if self._outcomes else _ScriptedLink()
        await self.may_answer.wait()
        if isinstance(outcome, AnalysisLinkError):
            raise outcome
        self.opened.append(outcome)
        return outcome


class _Bench:
    """An analysis worker on a Music Assistant that is only what the worker uses of it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch
        self.mass = mass = MagicMock()
        mass.loop = asyncio.get_running_loop()
        self._tasks: list[asyncio.Task[Any]] = []
        mass.create_task = self._create_task
        # the timers the worker has set, by their id: the delay and what is called after it
        self.timers: dict[str, tuple[float, Callable[[], Coroutine[Any, Any, None]]]] = {}
        mass.call_later = lambda delay, target, task_id: self.timers.update(
            {task_id: (delay, target)}
        )
        mass.cancel_timer = lambda task_id: self.timers.pop(task_id, None)
        mass.config = self.config = _WorkerConfig()
        self.providers = {DOMAIN: _WorkerProvider(mass), OTHER: _WorkerProvider(mass, OTHER)}
        # what each load of a provider of this machine gives, the last one from then on:
        # True for the provider, None for none, an error that is raised
        self.loads: dict[str, list[Any]] = {DOMAIN: [True]}
        # holds up the load of a provider until it is set
        self.load_gates: dict[str, asyncio.Event] = {}
        # the domain of every load, and when it started on the clock of the loop
        self.loaded: list[tuple[str, float]] = []
        mass.get_provider_manifests.side_effect = lambda: [
            SimpleNamespace(type=ProviderType.MUSIC, domain="a_music_provider"),
            *(SimpleNamespace(type=ProviderType.AUDIO_ANALYSIS, domain=d) for d in self.loads),
        ]
        mass.load_worker_provider = self._load_provider
        self.worker = AnalysisWorker(mass)
        # the servers on the network of the worker
        self.found: list[FoundServer] = cast("_FoundServers", self.worker._servers).servers

    def pair(self, server: _Rig | None = None, key: bytes | None = None) -> ServerPairing:
        """Pair the worker with a server, or with an address where none is."""
        pairing = ServerPairing(
            SERVER_ID,
            server.url if server else "http://server.invalid",
            WORKER_ID,
            key or (server.paired.key if server else bytes(range(32))),
        )
        self.worker.store_pairing(pairing)
        return pairing

    async def start_paired(self, server: _Rig) -> None:
        """Start the worker and wait until the server holds its links, with every provider."""
        await self.worker.start()
        self.pair(server)
        offered = {domain: VERSIONS[domain] for domain in self.loads}
        await _wait_until(
            lambda: [conn.providers for conn in _idle(server)] == [offered] * 2,
            "the links of the worker",
        )

    def script_links(self, *outcomes: _ScriptedLink | AnalysisLinkError) -> _ScriptedLinks:
        """Let the worker open the links of a script in place of links to a server."""
        links = _ScriptedLinks(*outcomes)
        self._monkeypatch.setattr(analysis_worker_mode, "AnalysisLink", links)
        return links

    async def close(self) -> None:
        """Close the worker and end what it left running."""
        await self.worker.close()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def _create_task(
        self, coro: Coroutine[Any, Any, Any], task_name: str = "", eager_start: bool = True
    ) -> asyncio.Task[Any]:
        assert task_name
        self._tasks.append(asyncio.Task(coro, eager_start=eager_start))
        return self._tasks[-1]

    async def _load_provider(self, domain: str) -> _WorkerProvider | None:
        self.loaded.append((domain, self.mass.loop.time()))
        if domain in self.load_gates:
            await self.load_gates[domain].wait()
        outcomes = self.loads[domain]
        outcome = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return self.providers[domain] if outcome else None


@pytest.fixture
async def bench(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Bench]:
    """Return a worker that is not started: it analyses two tracks at once on watched links."""
    monkeypatch.setattr(
        analysis_worker_mode,
        "create_clientsession",
        lambda _mass, verify_ssl: aiohttp.ClientSession(),  # noqa: ARG005
    )
    monkeypatch.setattr(analysis_worker_mode, "AnalysisLink", _WatchedLink)
    monkeypatch.setattr(analysis_worker_mode, "ServerFinder", _FoundServers)
    monkeypatch.setattr(analysis_worker_mode, "_session_count", lambda: 2)
    monkeypatch.setattr(_WatchedLink, "opened", [])
    monkeypatch.setattr(_WatchedLink, "attempts", 0)
    bench = _Bench(monkeypatch)
    try:
        yield bench
    finally:
        await bench.close()


@pytest.fixture
def fixture_providers() -> Iterator[None]:
    """Let a Music Assistant find the fixture providers in place of the providers of the server."""
    original_path = list(providers_package.__path__)
    imported_before = set(sys.modules)
    providers_package.__path__.append(str(FIXTURE_PROVIDERS))
    with patch.object(mass_module, "PROVIDERS_PATH", str(FIXTURE_PROVIDERS)):
        yield
    providers_package.__path__[:] = original_path
    for provider_dir in FIXTURE_PROVIDERS.iterdir():
        if f"music_assistant.providers.{provider_dir.name}" not in imported_before:
            purge_provider_modules(provider_dir.name)


def page_on_a_free_port() -> AbstractContextManager[object]:
    """Let the page of a worker listen on a free port of this machine only, not on port 8095."""
    return patch.multiple(analysis_worker_page, DEFAULT_HOST="127.0.0.1", DEFAULT_SERVER_PORT=0)


async def _wait_until(condition: Callable[[], bool], what: str) -> None:
    """Return once a condition holds, and fail the test when it does not come to hold."""
    try:
        async with asyncio.timeout(10):
            await _until(condition)
    except TimeoutError:
        pytest.fail(f"Waited in vain for {what}")


async def _run_track(session_id: str, *providers: _EchoProvider, chunks: int = 3) -> None:
    """Run a track through providers of the server, and fail the test when it does not end."""
    audio = (STREAM_CHUNKS * chunks)[:chunks]
    try:
        async with asyncio.timeout(10):
            await _start(session_id, *providers)
            for chunk in audio:
                await asyncio.gather(*(p.feed_pcm_chunk(session_id, chunk) for p in providers))
            await asyncio.gather(*(p.finalize(session_id) for p in providers))
    except TimeoutError:
        pytest.fail(f"Track {session_id} did not come to its end")


def _idle(server: _Rig) -> list[WorkerConnection]:
    """Return the links of the worker that wait at the server for a track."""
    return [
        conn
        for conn in server.pool.connections_of(WORKER_ID)
        if conn.session_id is None and not conn.closed
    ]


def _links_with_a_track() -> list[_WatchedLink]:
    """Return the links of the worker that got a track."""
    return [link for link in _WatchedLink.opened if link.received]


async def test_worker_analyses_a_track_with_every_provider_of_its_session(
    rig: _Rig, bench: _Bench
) -> None:
    """Both providers of a track get its audio off one link, and run with the server's settings."""
    await _analyse("local", rig.provider, rig.other)
    local = rig.stored_of("local")
    assert set(local) == {DOMAIN, OTHER}
    bench.loads[OTHER] = [True]
    await bench.start_paired(rig)

    await _run_track("remote", rig.provider, rig.other)

    assert rig.provider.started == rig.other.started == ["local"]
    assert rig.stored_of("remote") == local
    assert bench.providers[DOMAIN].settings_used == [SETTINGS[DOMAIN]]
    assert bench.providers[OTHER].settings_used == [SETTINGS[OTHER]]
    [link] = _links_with_a_track()
    assert link.received == [MessageType.START, *[MessageType.AUDIO] * 3, MessageType.END]
    assert [domain for domain, _ in bench.loaded] == [DOMAIN, OTHER]


async def test_a_used_link_is_replaced_by_a_new_one(rig: _Rig, bench: _Bench) -> None:
    """The worker keeps a link waiting for every track it analyses at once."""
    await bench.start_paired(rig)
    assert len(_WatchedLink.opened) == 2

    await _run_track("first", rig.provider)
    await _wait_until(lambda: len(_idle(rig)) == 2, "a link in place of the used one")
    await _run_track("second", rig.provider)
    await _wait_until(lambda: len(_idle(rig)) == 2, "a link in place of the used one")

    assert rig.provider.started == []
    assert len(_WatchedLink.opened) == 4
    assert len(rig.pool.connections_of(WORKER_ID)) == 2
    assert bench.worker.link_problem is None


async def test_a_provider_that_stands_still_keeps_the_link_of_its_track(
    rig: _Rig, bench: _Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audio of a track is read on while a provider is not ready for it, which answers pings."""
    # the server pings a link that is silent this long and ends it half as long after an
    # unanswered ping
    monkeypatch.setattr(analysis_workers, "LINK_HEARTBEAT_SECONDS", 0.6)
    await bench.start_paired(rig)
    provider = bench.providers[DOMAIN]
    provider.may_process.clear()
    send_pong = aiohttp.ClientWebSocketResponse.pong

    with patch.object(
        aiohttp.ClientWebSocketResponse, "pong", autospec=True, side_effect=send_pong
    ) as pong:
        track = asyncio.ensure_future(_run_track("track", rig.provider, chunks=6))
        await _wait_until(lambda: provider.chunks_taken == 1, "the first chunk at the provider")
        [link] = _links_with_a_track()
        [connection] = [conn for conn in rig.pool.connections_of(WORKER_ID) if conn.session_id]
        await _wait_until(
            lambda: (
                sum(call.args[0] is link._websocket for call in pong.call_args_list) >= 2
                or connection.closed
            ),
            "the answers to two pings on the link of the track",
        )

    assert not connection.closed
    assert link.received == [MessageType.START, *[MessageType.AUDIO] * 6, MessageType.END]
    provider.may_process.set()
    await track
    assert rig.stored_audio(DOMAIN) == [CHUNK_SIZE] * 6


async def test_a_slow_provider_holds_up_the_read_of_its_link(
    rig: _Rig, bench: _Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the chunks that may wait for a provider, here two, the audio stays at the server."""
    monkeypatch.setattr(analysis_worker_mode, "_CHUNKS_AHEAD", 2)
    await bench.start_paired(rig)
    provider = bench.providers[DOMAIN]
    provider.may_process.clear()

    track = asyncio.ensure_future(_run_track("track", rig.provider, chunks=6))
    await _wait_until(lambda: provider.chunks_taken == 1, "the first chunk at the provider")
    [link] = _links_with_a_track()
    await _wait_until(lambda: link.received.count(MessageType.AUDIO) == 4, "the fourth chunk")
    # long enough for the rest of the audio to arrive, if it were read
    await asyncio.sleep(0.2)

    # one chunk is at the provider, two wait for it and the fourth waits for a place
    assert link.received.count(MessageType.AUDIO) == 4
    assert not link.reading
    provider.may_process.set()
    await track
    assert rig.stored_audio(DOMAIN) == [CHUNK_SIZE] * 6


async def test_worker_answers_a_ping_while_a_provider_works_on_its_result(
    rig: _Rig, bench: _Bench
) -> None:
    """The link is read on after the end of the audio, which is what answers a ping."""
    await bench.start_paired(rig)
    provider = bench.providers[DOMAIN]
    provider.may_finalize.clear()
    track = asyncio.ensure_future(_run_track("track", rig.provider))
    await provider.finalizing.wait()
    [connection] = [conn for conn in rig.pool.connections_of(WORKER_ID) if conn.session_id]
    send_pong = aiohttp.ClientWebSocketResponse.pong

    with patch.object(
        aiohttp.ClientWebSocketResponse, "pong", autospec=True, side_effect=send_pong
    ) as pong:
        await connection._link._websocket.ping(b"still there?")
        await _wait_until(
            lambda: [call.args[1] for call in pong.call_args_list] == [b"still there?"],
            "the answer to the ping",
        )

    provider.may_finalize.set()
    await track
    assert rig.stored_audio(DOMAIN) == [CHUNK_SIZE] * 3


async def test_a_link_that_ends_cancels_the_work_on_its_track(rig: _Rig, bench: _Bench) -> None:
    """When the server closes the link of a track, the providers stop working on it."""
    await bench.start_paired(rig)
    provider = bench.providers[DOMAIN]
    provider.may_finalize.clear()
    track = asyncio.ensure_future(_run_track("track", rig.provider))
    await provider.finalizing.wait()
    [connection] = [conn for conn in rig.pool.connections_of(WORKER_ID) if conn.session_id]

    connection.close()

    await _wait_until(lambda: provider.cancelled == 1, "the end of the work of the provider")
    assert provider._sessions == {}
    await track
    assert rig.nothing_recorded()
    # the end of a track is no problem of the link: a new one is opened at once
    await _wait_until(lambda: len(_idle(rig)) == 2, "a link in place of the closed one")
    assert bench.worker.link_problem is None


async def test_a_provider_that_is_done_early_leaves_the_audio_to_the_other(
    rig: _Rig, bench: _Bench
) -> None:
    """A provider that has its result takes no more audio and does not hold up the other."""
    bench.loads[OTHER] = [True]
    await bench.start_paired(rig)
    bench.providers[DOMAIN].finish_after = 1

    await _run_track("track", rig.provider, rig.other, chunks=6)

    assert rig.stored_audio(DOMAIN) == [CHUNK_SIZE]
    assert rig.stored_audio(OTHER) == [CHUNK_SIZE] * 6
    assert bench.providers[DOMAIN].chunks_taken == 1


async def test_the_failure_of_a_provider_reaches_the_server_with_its_retry_time(
    rig: _Rig, bench: _Bench
) -> None:
    """A provider that fails on the worker is recorded at the server, the other one is stored."""
    bench.loads[OTHER] = [True]
    await bench.start_paired(rig)
    retry_at = datetime(2027, 1, 2, 3, 4, 5, tzinfo=UTC)
    bench.providers[DOMAIN].fail_with = AudioAnalysisError("no beat found", retry_at)

    await _run_track("track", rig.provider, rig.other)

    assert rig.stored_for() == [OTHER]
    failure = rig.controller.record_analysis_failure.await_args.kwargs  # type: ignore[attr-defined]
    assert (failure["aa_provider_domain"], failure["reason"]) == (DOMAIN, "no beat found")
    assert failure["retry_at"] == retry_at


async def test_worker_offers_the_providers_that_are_loaded(rig: _Rig, bench: _Bench) -> None:
    """A link says hello with what is loaded then; a provider that loads later renews the links."""
    bench.loads[OTHER] = [True]
    bench.load_gates[OTHER] = asyncio.Event()
    await bench.worker.start()
    bench.pair(rig)
    await _wait_until(lambda: len(_idle(rig)) == 2, "the links of the worker")
    assert [conn.providers for conn in _idle(rig)] == [{DOMAIN: VERSIONS[DOMAIN]}] * 2
    assert bench.worker.providers == {DOMAIN: VERSIONS[DOMAIN]}

    bench.load_gates[OTHER].set()

    await _wait_until(
        lambda: [conn.providers for conn in _idle(rig)] == [VERSIONS] * 2,
        "links that offer both providers",
    )
    assert bench.worker.providers == VERSIONS
    assert len(rig.pool.connections_of(WORKER_ID)) == 2


@pytest.mark.parametrize(
    "outcome",
    [UnsupportedSystemError("Needs more memory"), None],
    ids=["not supported", "no provider for a worker"],
)
async def test_a_provider_that_does_not_run_here_is_left_out(
    virtual_clock: None,  # noqa: ARG001
    bench: _Bench,
    outcome: Exception | None,
) -> None:
    """A provider this machine can not run is loaded once and never offered."""
    bench.loads = {DOMAIN: [outcome]}
    links = bench.script_links()
    await bench.worker.start()
    bench.pair()

    await asyncio.sleep(10 * sum(PROVIDER_RETRY_DELAYS))

    assert [domain for domain, _ in bench.loaded] == [DOMAIN]
    assert bench.worker.providers == {}
    # without a provider the worker has nothing to offer, so it opens no link
    assert links.asked_at == []


async def test_a_provider_that_fails_to_load_is_loaded_again(
    virtual_clock: None,  # noqa: ARG001
    bench: _Bench,
) -> None:
    """A provider whose load fails is tried again with a growing wait, and offered once loaded."""
    failures = len(PROVIDER_RETRY_DELAYS) + 1
    bench.loads = {DOMAIN: [*[RuntimeError("No connection to the model host")] * failures, True]}
    links = bench.script_links()
    await bench.worker.start()
    bench.pair()
    started = bench.mass.loop.time()

    await asyncio.sleep(10 * sum(PROVIDER_RETRY_DELAYS))

    times = [at - started for _, at in bench.loaded]
    waits = [later - sooner for sooner, later in itertools.pairwise(times)]
    assert waits == pytest.approx([*PROVIDER_RETRY_DELAYS, PROVIDER_RETRY_DELAYS[-1]])
    assert links.hellos == [{DOMAIN: VERSIONS[DOMAIN]}] * 2
    assert min(links.asked_at) - started == pytest.approx(times[-1])


@pytest.mark.parametrize("most_spread", [False, True], ids=["least spread", "most spread"])
async def test_a_link_that_fails_is_opened_again_after_a_growing_wait(
    virtual_clock: None,  # noqa: ARG001
    bench: _Bench,
    monkeypatch: pytest.MonkeyPatch,
    most_spread: bool,
) -> None:
    """Every failure in a row doubles the wait up to a minute, and a link that opens resets it."""
    spreads: list[tuple[float, float]] = []

    def _spread(low: float, high: float) -> float:
        spreads.append((low, high))
        return high if most_spread else low

    monkeypatch.setattr("random.uniform", _spread)
    spread = 1.25 if most_spread else 1.0
    down = AnalysisLinkError("Could not reach the server: down")
    first, second = _ScriptedLink(), _ScriptedLink()
    links = bench.script_links(*[down] * 8, first, second, down)
    await bench.worker.start()
    bench.pair()

    await asyncio.sleep(500)

    # the ninth link opens, and the second link of the worker follows it at once
    # a minute is the longest wait, whatever its spread
    grown = [min(wait * spread, 60) for wait in (1, 2, 4, 8, 16, 32, 64, 128)]
    assert links.waits == pytest.approx([*grown, 0])
    assert bench.worker.link_problem is None
    assert set(spreads) == {(1.0, 1.25)}

    # links the server ends while they wait for a track are one failure, the first in a row
    ended_at = bench.mass.loop.time()
    first.end(AnalysisLinkError("The server closed the link"))
    second.end(AnalysisLinkError("The server closed the link"))
    await asyncio.sleep(500)

    again = [spread, spread + 2 * spread]
    assert [at - ended_at for at in links.asked_at[10:]] == pytest.approx([*again, again[1]])
    assert first.closed
    assert second.closed
    assert len(links.opened) == 4


async def test_the_reason_of_a_missing_link_is_kept_while_the_worker_has_none(
    virtual_clock: None,  # noqa: ARG001
    bench: _Bench,
) -> None:
    """The worker tells why it has no link to its server, until it has one again."""
    links = bench.script_links(*[AnalysisLinkError("Could not reach the server: down")] * 3)
    await bench.worker.start()
    bench.pair()

    await asyncio.sleep(2)
    assert len(links.asked_at) == 2
    assert bench.worker.link_problem == "Could not reach the server: down"

    await asyncio.sleep(100)
    assert len(links.opened) == 2
    assert bench.worker.link_problem is None


async def test_a_worker_the_server_does_not_know_drops_its_pairing(
    rig: _Rig, bench: _Bench
) -> None:
    """A worker whose key the server refuses forgets its pairing and stops asking for links."""
    await bench.worker.start()

    bench.pair(rig, key=bytes(32))

    await _wait_until(lambda: bench.worker.pairing is None, "the drop of the pairing")
    assert PAIRING_KEY not in bench.config.data
    # the record is gone from the disk at once, as a restart would bring the key back
    assert bench.config.saves == [True]
    assert _WatchedLink.attempts == 1
    assert AnalysisWorker(bench.mass)._load_pairing() is None


async def test_a_refused_protocol_keeps_the_pairing_and_is_tried_once_a_minute(
    virtual_clock: None,  # noqa: ARG001
    bench: _Bench,
) -> None:
    """A server that speaks another protocol is asked again without haste, and the reason kept."""
    reason = "Unsupported link protocol 99, this server speaks 1: update Music Assistant"

    def _refused() -> _ScriptedLink:
        link = _ScriptedLink()
        link.end(AnalysisLinkError(reason, CLOSE_UNSUPPORTED_PROTOCOL))
        return link

    links = bench.script_links(*[_refused() for _ in range(6)])
    await bench.worker.start()
    pairing = bench.pair()

    await asyncio.sleep(150)

    # the refusal follows the hello, so both links of a round are opened before it is known
    assert links.waits[:5] == pytest.approx([0, 60, 0, 60, 0], abs=0.05)
    assert bench.worker.pairing == pairing
    assert bench.config.data[PAIRING_KEY]["worker_id"] == WORKER_ID


async def test_a_refused_protocol_is_told_as_the_reason(
    virtual_clock: None,  # noqa: ARG001
    bench: _Bench,
) -> None:
    """The reason a server gives for its refusal is what the worker tells."""
    reason = "Unsupported link protocol 99, this server speaks 1: update Music Assistant"
    refused = [_ScriptedLink(), _ScriptedLink()]
    links = bench.script_links(*refused, AnalysisLinkError("Could not reach the server: down"))
    await bench.worker.start()
    bench.pair()
    for link in refused:
        link.end(AnalysisLinkError(reason, CLOSE_UNSUPPORTED_PROTOCOL))

    await asyncio.sleep(30)

    assert len(links.asked_at) == 2
    assert bench.worker.link_problem == reason


@pytest.mark.parametrize(
    "first_message",
    [
        (MessageType.END, START[1]),
        (MessageType.START, b"[]"),
        (MessageType.START, json.dumps({"sample_rate": 48000, "duration": 3.0}).encode()),
        (MessageType.START, json.dumps({"sample_rate": "fast", "providers": {}}).encode()),
    ],
    ids=["no start", "no fields", "no providers", "no sample rate"],
)
async def test_a_link_that_does_not_start_with_a_valid_start_is_closed(
    virtual_clock: None,  # noqa: ARG001
    bench: _Bench,
    first_message: tuple[MessageType, bytes],
) -> None:
    """A link whose first message starts no track is closed and counts as one that failed."""
    link = _ScriptedLink(first_message)
    links = bench.script_links(link)
    await bench.worker.start()
    bench.pair()

    await asyncio.sleep(0.5)

    assert link.closed
    assert link.sent == []
    assert bench.providers[DOMAIN].started == []
    assert len(links.opened) == 2

    await asyncio.sleep(1)
    assert len(links.opened) == 3


@pytest.mark.parametrize(
    "message",
    [(MessageType.RESULT, b"{}"), START],
    ids=["a result", "a second start"],
)
async def test_a_message_out_of_place_ends_the_track_of_its_link(
    virtual_clock: None,  # noqa: ARG001
    bench: _Bench,
    message: tuple[MessageType, bytes],
) -> None:
    """A link that carries anything but the audio of its track and its end is closed."""
    bench.providers[DOMAIN].may_process.clear()
    link = _ScriptedLink(START, (MessageType.AUDIO, b"\x00" * 8), message)
    links = bench.script_links(link)
    await bench.worker.start()
    bench.pair()

    await asyncio.sleep(0.5)

    assert link.closed
    assert link.sent == []
    assert bench.providers[DOMAIN].cancelled == 1
    assert bench.providers[DOMAIN]._sessions == {}
    # the track had started, so this is no failure to reach the server
    assert len(links.opened) == 3


async def test_audio_after_the_end_of_a_track_closes_its_link(
    virtual_clock: None,  # noqa: ARG001
    bench: _Bench,
) -> None:
    """The end of the audio is final: a link that sends more is closed."""
    bench.providers[DOMAIN].may_finalize.clear()
    audio = (MessageType.AUDIO, b"\x00" * 8)
    link = _ScriptedLink(START, audio, (MessageType.END, b""), audio)
    bench.script_links(link)
    await bench.worker.start()
    bench.pair()

    await asyncio.sleep(0.5)

    assert link.closed
    assert link.sent == []
    assert bench.providers[DOMAIN].cancelled == 1


async def test_a_track_of_a_provider_that_is_gone_gets_an_answer_without_a_result(
    virtual_clock: None,  # noqa: ARG001
    bench: _Bench,
) -> None:
    """A provider the worker does not run answers with no result, so the server does not wait."""
    start = json.dumps({"sample_rate": 48000, "duration": None, "providers": {OTHER: {}}}).encode()
    link = _ScriptedLink((MessageType.START, start), (MessageType.END, b""))
    bench.script_links(link)
    await bench.worker.start()
    bench.pair()

    await asyncio.sleep(0.5)

    assert link.sent == [(MessageType.RESULT, {"provider": OTHER, "analysis": None})]
    assert not link.closed


async def test_models_are_unloaded_once_no_track_was_analysed_for_a_while(
    rig: _Rig, bench: _Bench
) -> None:
    """The wait for the unload starts when the worker has no track left, and a track ends it."""
    await bench.start_paired(rig)
    provider = bench.providers[DOMAIN]
    # counted from the load as well, for a worker that never gets a track
    assert bench.timers[UNLOAD_TIMER][0] == MODEL_IDLE_UNLOAD_SECONDS
    provider.may_finalize.clear()

    track = asyncio.ensure_future(_run_track("track", rig.provider))
    await provider.finalizing.wait()
    assert bench.timers == {}
    provider.may_finalize.set()
    await track
    await _wait_until(lambda: UNLOAD_TIMER in bench.timers, "the wait for the unload")

    delay, unload = bench.timers[UNLOAD_TIMER]
    assert delay == MODEL_IDLE_UNLOAD_SECONDS
    assert provider.models_freed == 0
    await unload()
    assert provider.models_freed == 1


async def test_models_stay_loaded_while_a_track_is_analysed(rig: _Rig, bench: _Bench) -> None:
    """An unload that comes due while a track is analysed frees nothing."""
    await bench.start_paired(rig)
    provider = bench.providers[DOMAIN]
    _, unload = bench.timers[UNLOAD_TIMER]
    provider.may_finalize.clear()
    track = asyncio.ensure_future(_run_track("track", rig.provider))
    await provider.finalizing.wait()

    await unload()

    assert provider.models_freed == 0
    provider.may_finalize.set()
    await track


async def test_a_stored_pairing_is_used_at_the_next_start(rig: _Rig, bench: _Bench) -> None:
    """A pairing is written at once with its key encrypted, and a worker that starts reads it."""
    await bench.worker.start()
    assert bench.worker.pairing is None
    pairing = bench.pair(rig)
    await _wait_until(lambda: len(_idle(rig)) == 2, "the links of the worker")
    await bench.worker.close()
    await _wait_until(lambda: rig.pool.connections_of(WORKER_ID) == [], "the end of the links")

    record = bench.config.data[PAIRING_KEY]
    assert bench.config.saved_at_once[PAIRING_KEY]
    assert record["key"].startswith(ENCRYPT_SUFFIX)
    assert rig.paired.key.hex() not in json.dumps(record)
    assert {**record, "key": ""} == {
        "server_id": SERVER_ID,
        "server_url": rig.url,
        "worker_id": WORKER_ID,
        "key": "",
    }

    bench.worker = AnalysisWorker(bench.mass)
    await bench.worker.start()

    assert bench.worker.pairing == pairing
    await _wait_until(lambda: len(_idle(rig)) == 2, "the links of the worker that started")


@pytest.mark.parametrize(
    "record",
    [
        {"server_id": SERVER_ID, "server_url": "http://server", "key": "00" * 32},
        {"server_id": SERVER_ID, "server_url": "http://server", "worker_id": "w", "key": "xyz"},
        "worker-1",
    ],
    ids=["no worker id", "no key", "no record"],
)
async def test_a_pairing_that_can_not_be_read_counts_as_none(bench: _Bench, record: Any) -> None:
    """A worker with a damaged pairing starts as one that is not paired."""
    bench.config.data[PAIRING_KEY] = record
    links = bench.script_links()

    await bench.worker.start()

    assert bench.worker.pairing is None
    assert links.asked_at == []


async def test_a_new_pairing_replaces_the_links_of_the_last_one(
    virtual_clock: None,  # noqa: ARG001
    bench: _Bench,
) -> None:
    """Pairing again closes the links to the earlier server and opens them to the new one."""
    links = bench.script_links()
    await bench.worker.start()
    bench.pair()
    await asyncio.sleep(1)
    earlier = list(links.opened)

    bench.worker.store_pairing(ServerPairing("server-2", "http://other.invalid", "worker-2", b"k"))
    await asyncio.sleep(1)

    assert [link.closed for link in earlier] == [True, True]
    assert [link.closed for link in links.opened[2:]] == [False, False]
    assert bench.config.data[PAIRING_KEY]["server_id"] == "server-2"


async def test_a_refusal_of_an_earlier_pairing_leaves_the_new_pairing(
    virtual_clock: None,  # noqa: ARG001
    bench: _Bench,
) -> None:
    """A server that refuses a link of a pairing that was replaced meanwhile costs nothing."""
    not_paired = AnalysisLinkError("Handshake with the server failed", CLOSE_NOT_PAIRED)
    links = bench.script_links(not_paired)
    links.may_answer.clear()
    await bench.worker.start()
    bench.pair()
    await asyncio.sleep(1)
    assert links.asked_of == ["http://server.invalid"]

    new = ServerPairing("server-2", "http://other.invalid", "worker-2", b"k")
    bench.worker.store_pairing(new)
    links.may_answer.set()
    answered_at = bench.mass.loop.time()
    await asyncio.sleep(1)

    assert bench.worker.pairing == new
    assert bench.config.data[PAIRING_KEY]["server_id"] == "server-2"
    assert bench.worker.link_problem is None
    # its links are opened at once, as no link to this server has failed
    assert links.asked_of[1:] == ["http://other.invalid"] * 2
    assert [at - answered_at for at in links.asked_at[1:]] == pytest.approx([0, 0])
    assert [link.closed for link in links.opened] == [False, False]


async def test_closing_the_worker_ends_its_links_and_the_work_on_them(
    rig: _Rig, bench: _Bench
) -> None:
    """A worker that closes cancels its tracks, closes its links and loads nothing more."""
    bench.loads[OTHER] = [True]
    bench.load_gates[OTHER] = asyncio.Event()
    await bench.worker.start()
    bench.pair(rig)
    await _wait_until(lambda: len(_idle(rig)) == 2, "the links of the worker")
    provider = bench.providers[DOMAIN]
    provider.may_finalize.clear()
    track = asyncio.ensure_future(_run_track("track", rig.provider))
    await provider.finalizing.wait()

    await bench.worker.close()

    assert provider.cancelled == 1
    await _wait_until(lambda: rig.pool.connections_of(WORKER_ID) == [], "the end of the links")
    await track
    bench.load_gates[OTHER].set()
    await asyncio.sleep(0)
    assert bench.worker.providers == {DOMAIN: VERSIONS[DOMAIN]}
    assert bench.timers == {}


@pytest.mark.parametrize(
    ("cores", "tracks"),
    [(1, 1), (2, 1), (4, 2), (6, 3), (8, MAX_SESSIONS), (64, MAX_SESSIONS)],
)
def test_worker_analyses_a_track_per_two_cores(cores: int, tracks: int) -> None:
    """A worker analyses one track per two cores at once, four at most."""
    with patch("os.process_cpu_count", return_value=cores):
        assert analysis_worker_mode._session_count() == tracks


def _files_in(folder: Path) -> list[str]:
    """Return the names of what a folder holds."""
    return sorted(path.name for path in folder.iterdir())


async def test_worker_mode_boots_and_analyses_for_the_server_it_is_paired_with(  # noqa: PLR0915
    rig: _Rig,
    tmp_path: Path,
    fixture_providers: None,  # noqa: ARG001
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A Music Assistant that starts as a worker analyses a track of its server like that server."""
    caplog.set_level(logging.INFO, "music_assistant.analysis_worker")
    await _analyse("local", rig.provider)
    local = rig.stored_of("local")
    assert list(local) == [DOMAIN]
    data, cache = tmp_path / "data", tmp_path / "cache"
    links = analysis_worker_mode._session_count()
    whole_file = "music_assistant.providers.whole_file_analysis"
    threads_before = set(threading.enumerate())
    zeroconfs: list[MagicMock] = []

    def _zeroconf(**_: Any) -> MagicMock:
        zeroconfs.append(_create_mock_zeroconf())
        return zeroconfs[-1]

    async def _started_worker() -> MusicAssistant:
        mass = MusicAssistant(str(data), str(cache))
        try:
            await mass.start_analysis_worker()
        except BaseException:
            await mass.stop_analysis_worker()
            raise
        return mass

    with (
        patch(
            "music_assistant.controllers.discovery.controller.AsyncZeroconf", side_effect=_zeroconf
        ),
        patch.object(analysis_worker_servers, "AsyncServiceBrowser", autospec=True) as browser,
        page_on_a_free_port(),
        patch("torch.set_num_threads"),
        patch("torch.set_num_interop_threads"),
        patch("torch.backends.nnpack.set_flags"),
    ):
        mass = await _started_worker()
        try:
            worker = mass.analysis_worker
            states = [mass.state]
            assert worker.pairing is None
            page = f"http://127.0.0.1:{mass.analysis_worker_page.port}"
            async with rig.http_session.get(f"{page}/status") as response:
                assert (await response.json())["view"] == "pair"
            await _wait_until(
                lambda: (
                    worker.providers == {DOMAIN: 2}
                    and sum("does not run on this" in text for text in caplog.messages) == 2
                ),
                "the end of the load of every provider",
            )
            # the provider that takes no analysis audio was left alone before its init
            assert sys.modules[whole_file].INITIALIZED == []
            assert [prov.domain for prov in mass.providers] == [DOMAIN]
            # a worker keeps its files apart from those of a server on the same folders
            assert _files_in(data) == _files_in(cache) == [ANALYSIS_WORKER_DIR]
            assert "settings.json" in _files_in(data / ANALYSIS_WORKER_DIR)

            worker.store_pairing(ServerPairing(SERVER_ID, rig.url, WORKER_ID, rig.paired.key))
            await _wait_until(lambda: len(_idle(rig)) == links, "the links of the worker")
            await _run_track("remote", rig.provider)

            assert rig.provider.started == ["local"]
            assert rig.stored_of("remote") == local
        finally:
            await mass.stop_analysis_worker()
        assert [*states, mass.state] == [CoreState.RUNNING, CoreState.STOPPED]
        assert worker._http_session is not None
        assert worker._http_session.closed
        with pytest.raises(aiohttp.ClientConnectorError):
            await rig.http_session.get(f"{page}/status")
        await _wait_until(lambda: rig.pool.connections_of(WORKER_ID) == [], "the end of the links")

        # a worker that starts again is still paired, until the server removes it
        mass = await _started_worker()
        try:
            worker = mass.analysis_worker
            assert worker.pairing == ServerPairing(SERVER_ID, rig.url, WORKER_ID, rig.paired.key)
            await _wait_until(lambda: len(_idle(rig)) == links, "the links after a restart")
            rig.pool.remove_worker(WORKER_ID)
            await _wait_until(lambda: worker.pairing is None, "the drop of the pairing")
        finally:
            await mass.stop_analysis_worker()

    settings = json.loads((data / ANALYSIS_WORKER_DIR / "settings.json").read_text())
    assert PAIRING_KEY not in settings
    # a worker announces nothing: its zeroconf only looks names up
    assert len(zeroconfs) == 2
    for zeroconf in zeroconfs:
        zeroconf.async_register_service.assert_not_awaited()
        zeroconf.async_close.assert_awaited_once()
    # it only looks for the servers it can be paired with
    assert [call.args[1] for call in browser.call_args_list] == ["_mass._tcp.local."] * 2
    assert browser.return_value.async_cancel.await_count == 2
    left = [t.name for t in set(threading.enumerate()) - threads_before if not t.daemon]
    # but for the threads of the process that outlive every Music Assistant in it
    assert [name for name in left if not name.startswith(("asyncio_", "module_import"))] == []
