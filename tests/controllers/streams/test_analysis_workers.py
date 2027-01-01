"""Tests for audio analysis on a paired worker: the link, the pool and the sessions on it."""

from __future__ import annotations

import asyncio
import itertools
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import numpy as np
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.media_items import AudioFormat

from music_assistant.constants import ENCRYPT_SUFFIX
from music_assistant.controllers.streams import analysis_link, analysis_workers
from music_assistant.controllers.streams.analysis_link import (
    CLOSE_NOT_PAIRED,
    CLOSE_UNSUPPORTED_PROTOCOL,
    LINK_ANSWER_SECONDS,
    LINK_PATH,
    MAX_FRAME_SIZE,
    AnalysisLink,
    AnalysisLinkError,
    MessageType,
    message_fields,
)
from music_assistant.controllers.streams.analysis_workers import (
    AnalysisWorkerPool,
    PairedWorker,
    WorkerConnection,
)
from music_assistant.controllers.streams.audio_analysis import (
    CHUNK_HANG_GUARD_SECONDS,
    AudioAnalysisController,
)
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.controller import StreamsController
from music_assistant.models.audio_analysis import AudioAnalysisData, AudioAnalysisError
from music_assistant.models.audio_analysis_provider import AudioAnalysisProvider

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Coroutine, Iterator

    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.mass import MusicAssistant

DOMAIN = "echo_analysis"
OTHER = "other_analysis"
WORKER_ID = "worker-1"
SERVER_ID = "server-1"
# the analysis_version of the providers of the rig, as a worker that runs both says hello
VERSIONS = {DOMAIN: 2, OTHER: 5}
# the settings of each provider that change its result
SETTINGS: dict[str, dict[str, Any]] = {DOMAIN: {"depth": "deep"}, OTHER: {"window": 4, "hop": 0.5}}
# 96 kHz stereo: its analysis audio is 48 kHz mono float, 192,000 bytes a second
STREAM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE, sample_rate=96000, bit_depth=16, channels=2
)
STREAM_CHUNKS = [
    np.random.default_rng(second).integers(-20000, 20000, 2 * 96000, dtype="<i2").tobytes()
    for second in range(3)
]
TRACK_MESSAGES = [MessageType.START, *[MessageType.AUDIO] * 3, MessageType.END]
# how the server closes the WebSocket of a worker it does not know
NOT_PAIRED = (CLOSE_NOT_PAIRED, b"Not paired with this server")
# a handshake message of either end: a key of 32 bytes and the 16 bytes that vouch for it
HANDSHAKE_MESSAGE_SIZE = 48


class _EchoProvider(AudioAnalysisProvider):
    """Provider without models: its result tells which analysis audio its hooks were handed."""

    takes_analysis_audio = True
    analysis_version = VERSIONS[DOMAIN]
    analysis_settings: tuple[str, ...] = ("depth",)

    def __init__(self, mass: MusicAssistant, domain: str = DOMAIN) -> None:
        manifest = MagicMock()
        manifest.domain = domain
        config = MagicMock()
        config.instance_id = domain
        values = {**SETTINGS[DOMAIN], **SETTINGS[OTHER]}
        config.get_value = MagicMock(side_effect=lambda key, *_: values.get(key))
        super().__init__(mass, manifest, config, set())
        self.available = True
        self.sample_rate = 0
        self.chunks: dict[str, list[bytes]] = {}
        # every session this provider analysed itself
        self.started: list[str] = []
        self.fail_with: AudioAnalysisError | None = None

    async def _start_analysis(
        self, session_id: str, streamdetails: StreamDetails, audio_format: AudioFormat
    ) -> bool:
        self.started.append(session_id)
        self.sample_rate = audio_format.sample_rate
        self.chunks[session_id] = []
        return True

    async def process_pcm_chunk(self, session_id: str, pcm_chunk: bytes) -> None:
        self.chunks[session_id].append(pcm_chunk)

    async def _finalize(self, session_id: str) -> AudioAnalysisData | None:
        if (chunks := self.chunks.pop(session_id, None)) is None:
            return None
        if self.fail_with is not None:
            raise self.fail_with
        return AudioAnalysisData(
            duration=sum(len(chunk) for chunk in chunks) / 4 / self.sample_rate,
            rms_energy=[float(np.abs(np.frombuffer(chunk, "<f4")).mean()) for chunk in chunks],
            extra_data={"sample_rate": self.sample_rate, "chunk_bytes": [len(c) for c in chunks]},
        )


class _OtherProvider(_EchoProvider):
    """A second provider of a track, with a version and settings of its own."""

    analysis_version = VERSIONS[OTHER]
    analysis_settings = ("window", "hop")

    def __init__(self, mass: MusicAssistant) -> None:
        super().__init__(mass, OTHER)


class _Config:
    """The parts of the config controller that the pool stores its workers with."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        # per key whether its last value was to be saved at once
        self.saved_at_once: dict[str, bool] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any, immediate: bool = False) -> None:
        self.data[key] = value
        self.saved_at_once[key] = immediate

    def ensure_core_config_base(self, core_module: str) -> None:
        pass

    def encrypt_string(self, value: str) -> str:
        return ENCRYPT_SUFFIX + value[::-1]

    def decrypt_string(self, value: str) -> str:
        return value.removeprefix(ENCRYPT_SUFFIX)[::-1]


class _Deadlines:
    """The asyncio of a module, which keeps every deadline that module takes."""

    def __init__(self) -> None:
        self.taken: list[asyncio.Timeout] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    def timeout(self, delay: float | None) -> asyncio.Timeout:
        self.taken.append(asyncio.timeout(delay))
        return self.taken[-1]

    def timeout_at(self, when: float | None) -> asyncio.Timeout:
        self.taken.append(asyncio.timeout_at(when))
        return self.taken[-1]


class _Socket:
    """A WebSocket without a network: it hands out its frames and keeps what it is sent."""

    def __init__(self, *frames: bytes | Callable[[list[bytes]], bytes]) -> None:
        # a frame that is a function is made from what was sent until then
        self._frames = list(frames)
        self.sent: list[bytes] = []
        # raised by every send, for a connection that is gone
        self.send_error: Exception | None = None
        # the code and the reason of its first close, which is the one a peer sees
        self.closed_with: tuple[int, bytes] | None = None

    async def receive(self) -> aiohttp.WSMessage:
        if not self._frames:
            return aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None)
        frame = self._frames.pop(0)
        data = frame if isinstance(frame, bytes) else frame(self.sent)
        return aiohttp.WSMessage(aiohttp.WSMsgType.BINARY, data, None)

    async def send_bytes(self, data: bytes) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(bytes(data))

    async def close(self, *, code: int = 1000, message: bytes = b"") -> bool:
        if self.closed_with is None:
            self.closed_with = (code, message)
        return True


class _Worker:
    """A worker on the connecting side of the link: it runs the providers of one track."""

    def __init__(self, link: AnalysisLink) -> None:
        self.link = link
        # the providers of the session that have not answered yet
        self.providers: dict[str, _EchoProvider] = {}
        self.received: list[tuple[MessageType, bytes]] = []
        # close the link once this many chunks arrived, None to stay to the end
        self.leave_after: int | None = None
        # per provider: answer once this many chunks arrived, while the audio goes on
        self.answer_early: dict[str, int] = {}
        # per provider: the error its analysis fails with
        self.fail_with: dict[str, AudioAnalysisError] = {}
        # per provider: the domain its answer names instead of its own
        self.answer_as: dict[str, str] = {}
        # cleared to hold back the answers that follow the end of the audio
        self.may_answer = asyncio.Event()
        self.may_answer.set()
        # what ended the link, when the server did
        self.ended: AnalysisLinkError | None = None
        self.task = asyncio.ensure_future(self._run())

    @property
    def kinds(self) -> list[MessageType]:
        """Return the kind of every message of the server, in order."""
        return [kind for kind, _ in self.received]

    @property
    def start(self) -> dict[str, Any]:
        """Return the fields of the start message."""
        return message_fields(self.received[0][1])

    @property
    def audio(self) -> list[int]:
        """Return the size of every audio message."""
        return [len(body) for kind, body in self.received if kind is MessageType.AUDIO]

    async def _run(self) -> None:
        try:
            start = message_fields((await self._receive())[1])
            audio_format = AudioFormat(
                content_type=ContentType.PCM_F32LE,
                sample_rate=start["sample_rate"],
                bit_depth=32,
                channels=1,
            )
            for domain in start["providers"]:
                self.providers[domain] = _EchoProvider(MagicMock(), domain)
                await self.providers[domain]._start_analysis("session", MagicMock(), audio_format)
            chunks = 0
            while (message := await self._receive())[0] is MessageType.AUDIO:
                chunks += 1
                for provider in self.providers.values():
                    await provider.process_pcm_chunk("session", message[1])
                if chunks == self.leave_after:
                    await self.link.close()
                    return
                for domain in [d for d, after in self.answer_early.items() if after == chunks]:
                    await self._answer(domain)
            await self.may_answer.wait()
            for domain in list(self.providers):
                await self._answer(domain)
        except AnalysisLinkError as err:
            self.ended = err

    async def _receive(self) -> tuple[MessageType, bytes]:
        message = await self.link.receive()
        self.received.append(message)
        return message

    async def _answer(self, domain: str) -> None:
        """Send the result or the error of a provider."""
        provider = self.providers.pop(domain)
        provider.fail_with = self.fail_with.get(domain)
        named = self.answer_as.get(domain, domain)
        try:
            analysis = await provider._finalize("session")
        except AudioAnalysisError as err:
            retry_at = err.retry_at.timestamp() if err.retry_at else None
            await self.link.send(
                MessageType.ERROR, {"provider": named, "reason": err.reason, "retry_at": retry_at}
            )
        else:
            assert analysis is not None
            await self.link.send(
                MessageType.RESULT, {"provider": named, "analysis": analysis.to_dict()}
            )


class _Rig:
    """An in-process server: the analysis controller and its pool behind a real web port."""

    def __init__(
        self,
        controller: AudioAnalysisController,
        config: _Config,
        url: str,
        http_session: aiohttp.ClientSession,
    ) -> None:
        self.controller = controller
        self.config = config
        self.pool = controller.worker_pool
        # the time on the clock of the server, which stands still
        self.now: float = controller.mass.loop.time()
        self.url = url
        self.http_session = http_session
        self.provider = _EchoProvider(controller.mass)
        self.other = _OtherProvider(controller.mass)
        self.paired = self.pool.add_worker(WORKER_ID, "Worker")
        self.workers: list[_Worker] = []

    async def connect(
        self,
        providers: dict[str, int] | None = None,
        link_class: type[AnalysisLink] = AnalysisLink,
        worker_id: str = WORKER_ID,
        key: bytes | None = None,
    ) -> _Worker:
        """Open a link the way a worker does and return its worker."""
        link = await link_class.connect(
            self.http_session, self.url, worker_id, key or self.paired.key, providers or VERSIONS
        )
        worker = _Worker(link)
        self.workers.append(worker)
        return worker

    async def connect_idle(self, providers: dict[str, int] | None = None) -> _Worker:
        """Open a link and wait until the pool holds it."""
        links = len(self.pool.connections_of(WORKER_ID))
        worker = await self.connect(providers)
        await _until(lambda: len(self.pool.connections_of(WORKER_ID)) > links)
        return worker

    def stored_for(self) -> list[str]:
        """Return the provider of every analysis that was stored, in order."""
        stored = self.controller.set_audio_analysis.await_args_list  # type: ignore[attr-defined]
        return [call.kwargs["aa_provider_domain"] for call in stored]

    def stored(self, domain: str = DOMAIN) -> AudioAnalysisData:
        """Return the analysis that was stored last for a provider."""
        stored = self.controller.set_audio_analysis.await_args_list  # type: ignore[attr-defined]
        analysis = [
            c.kwargs["analysis"] for c in stored if c.kwargs["aa_provider_domain"] == domain
        ]
        assert isinstance(analysis[-1], AudioAnalysisData)
        return analysis[-1]

    def stored_audio(self, domain: str) -> list[int]:
        """Return the size of every chunk of analysis audio in a provider's stored result."""
        extra_data = self.stored(domain).extra_data
        assert extra_data is not None
        chunk_bytes: list[int] = extra_data["chunk_bytes"]
        return chunk_bytes

    def timers_of(self, connection: WorkerConnection) -> list[tuple[Any, ...]]:
        """Return the arguments of every timer that was set to call a connection."""
        loop = cast("MagicMock", self.controller.mass.loop)
        return [
            call.args
            for call in loop.method_calls
            if any(getattr(argument, "__self__", None) is connection for argument in call.args)
        ]

    def nothing_recorded(self) -> bool:
        """Return whether no analysis was stored and no failure was recorded."""
        stored = self.controller.set_audio_analysis.await_count  # type: ignore[attr-defined]
        failed = self.controller.record_analysis_failure.await_count  # type: ignore[attr-defined]
        return (stored, failed) == (0, 0)


@pytest.fixture
async def rig() -> AsyncIterator[_Rig]:
    """Return a server with two providers and one paired worker that has no link yet."""
    mass = MagicMock()
    tasks: list[asyncio.Future[Any]] = []

    def _create_task(coro: Coroutine[Any, Any, Any]) -> asyncio.Future[Any]:
        tasks.append(asyncio.ensure_future(coro))
        return tasks[-1]

    mass.create_task = _create_task
    # ahead of the real clock, so that no deadline of a session passes by itself
    mass.loop.time.return_value = asyncio.get_running_loop().time() + 1000
    mass.config = config = _Config()
    mass.server_id = SERVER_ID
    streams = MagicMock()
    streams.mass = mass
    controller = AudioAnalysisController(streams)
    controller._database_ready = True
    controller.get_audio_analysis_version = AsyncMock(return_value=None)  # type: ignore[method-assign]
    controller.set_audio_analysis = AsyncMock()  # type: ignore[method-assign]
    controller.record_analysis_failure = AsyncMock()  # type: ignore[method-assign]
    mass.streams.audio_analysis = controller
    controller.worker_pool.setup()
    app = web.Application()
    for route in mass.webserver.register_dynamic_route.call_args_list:
        path, handler, method = route.args
        app.router.add_route(method, path, handler)
    async with TestServer(app) as server, aiohttp.ClientSession() as http_session:
        rig = _Rig(controller, config, str(server.make_url("")), http_session)
        providers = {DOMAIN: rig.provider, OTHER: rig.other}
        mass.get_providers.return_value = list(providers.values())
        mass.get_provider.side_effect = lambda provider_id, **_: providers.get(provider_id)
        try:
            yield rig
        finally:
            for worker in rig.workers:
                worker.task.cancel()
            await asyncio.gather(*(w.task for w in rig.workers), return_exceptions=True)
            await controller.close()
            for worker in rig.workers:
                await worker.link.close()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def _until(condition: Callable[[], bool]) -> None:
    """Return once a condition holds."""
    while not condition():
        await asyncio.sleep(0)


def _streamdetails(session_id: str) -> MagicMock:
    """Return the stream details of a track, with nothing in them that may reach a worker."""
    streamdetails = MagicMock()
    streamdetails.media_type = MediaType.TRACK
    streamdetails.item_id = f"secret-item-{session_id}"
    streamdetails.provider = "secret-provider"
    streamdetails.uri = f"secret://track/{session_id}"
    streamdetails.queue_id = "secret-queue"
    streamdetails.duration = 3.0
    return streamdetails


async def _start(session_id: str, *providers: _EchoProvider) -> None:
    """Offer a track to providers the way the controller does: one after the other."""
    for provider in providers:
        assert await provider.start_analysis(session_id, _streamdetails(session_id), STREAM_FORMAT)


async def _analyse(session_id: str, *providers: _EchoProvider) -> None:
    """Run a track through providers the way the controller does: every chunk to each of them."""
    await _start(session_id, *providers)
    for chunk in STREAM_CHUNKS:
        await asyncio.gather(*(p.feed_pcm_chunk(session_id, chunk) for p in providers))
    await asyncio.gather(*(p.finalize(session_id) for p in providers))


async def test_session_on_a_worker_stores_the_result_of_a_local_run(rig: _Rig) -> None:
    """A worker gets the analysis audio a local run gets, and its result is stored the same."""
    await _analyse("local", rig.provider)
    local = rig.stored()
    assert rig.provider.started == ["local"]

    worker = await rig.connect_idle()
    await _analyse("remote", rig.provider)

    assert rig.provider.started == ["local"]
    await worker.task
    # a second of 96 kHz stereo leaves as a second of mono 32-bit float at 48 kHz
    assert worker.audio == [192000, 192000, 192000]
    assert rig.stored() == local
    assert local.extra_data == {"sample_rate": 48000, "chunk_bytes": worker.audio}
    stored = rig.controller.set_audio_analysis.await_args.kwargs  # type: ignore[attr-defined]
    assert (stored["item_id"], stored["analysis_version"]) == ("secret-item-remote", 2)
    await _until(lambda: not rig.pool.connections_of(WORKER_ID))


@pytest.mark.parametrize("order", ["together", "in_turn", "one_ahead"])
async def test_providers_of_a_track_share_a_link_that_gets_its_audio_once(
    rig: _Rig, order: str
) -> None:
    """Every provider feeds every chunk, at its own pace; the worker gets each chunk once."""
    await _analyse("local", rig.provider)
    local = rig.stored()
    worker = await rig.connect_idle()
    providers = [rig.provider, rig.other]

    if order == "together":
        await _analyse("track", *providers)
    else:
        await _start("track", *providers)
    if order == "in_turn":
        for index, chunk in enumerate(STREAM_CHUNKS):
            # another provider is the first with every next chunk
            for provider in providers[::-1] if index % 2 else providers:
                await provider.feed_pcm_chunk("track", chunk)
        for provider in providers:
            await provider.finalize("track")
    if order == "one_ahead":
        for provider in providers:
            for chunk in STREAM_CHUNKS:
                await provider.feed_pcm_chunk("track", chunk)
            await provider.finalize("track")

    await worker.task
    assert worker.kinds == TRACK_MESSAGES
    assert worker.audio == [192000, 192000, 192000]
    assert (rig.provider.started, rig.other.started) == (["local"], [])
    assert sorted(rig.stored_for()) == [DOMAIN, DOMAIN, OTHER]
    assert rig.stored(DOMAIN) == local
    assert rig.stored(OTHER) == local


async def test_start_message_names_nothing_of_the_track(rig: _Rig) -> None:
    """A worker is told the format, the duration and each provider's settings, nothing else."""
    worker = await rig.connect_idle()
    await _analyse("remote", rig.provider, rig.other)
    await worker.task

    assert worker.kinds == TRACK_MESSAGES
    assert worker.start == {"sample_rate": 48000, "duration": 3.0, "providers": SETTINGS}
    assert not any(b"secret" in body for _, body in worker.received)


@pytest.mark.parametrize(
    "size", [0, analysis_link._FRAME_PART_SIZE - 1, analysis_link._FRAME_PART_SIZE, 192000]
)
async def test_chunk_is_joined_from_its_frames(rig: _Rig, size: int) -> None:
    """A chunk of any size arrives as the one chunk it was sent as."""
    worker = await rig.connect_idle()
    worker.task.cancel()
    await asyncio.gather(worker.task, return_exceptions=True)
    (connection,) = rig.pool.connections_of(WORKER_ID)
    chunk = np.random.default_rng(size).bytes(size)

    await connection._link.send(MessageType.AUDIO, chunk)

    assert await worker.link.receive() == (MessageType.AUDIO, chunk)
    assert MAX_FRAME_SIZE < 192000


@pytest.mark.parametrize(
    ("worker_id", "key"), [(WORKER_ID, bytes(32)), ("stranger", None)], ids=["key", "id"]
)
async def test_wrong_key_or_unknown_id_ends_at_the_handshake(
    rig: _Rig, worker_id: str, key: bytes | None
) -> None:
    """A worker with another key, or with an id that is not paired, gets no link."""
    with pytest.raises(AnalysisLinkError) as refused:
        await rig.connect(worker_id=worker_id, key=key)

    assert refused.value.close_code == CLOSE_NOT_PAIRED
    assert rig.pool.take("track", DOMAIN, 2) is None


async def test_nothing_but_a_handshake_is_accepted(rig: _Rig) -> None:
    """A WebSocket that sends anything else first is closed, even with a handshake after it."""
    noise = analysis_link._start_noise(WORKER_ID, rig.paired.key, initiator=True)
    async with rig.http_session.ws_connect(f"{rig.url}{LINK_PATH}") as websocket:
        await websocket.send_str('{"command": "players/all"}')
        await websocket.send_bytes(WORKER_ID.encode())
        await websocket.send_bytes(bytes(noise.write_message()))

        assert (await websocket.receive()).type is aiohttp.WSMsgType.CLOSE
    assert rig.pool.take("track", DOMAIN, 2) is None


async def test_unknown_protocol_is_refused_with_a_reason(rig: _Rig) -> None:
    """A worker that speaks another protocol is told so and gets no session."""

    class _OtherProtocolLink(AnalysisLink):
        async def send(self, kind: MessageType, payload: dict[str, Any] | bytes = b"") -> None:
            assert isinstance(payload, dict)
            await super().send(kind, {**payload, "protocol": 99})

    worker = await rig.connect(link_class=_OtherProtocolLink)
    await _until(lambda: worker.task.done() or bool(rig.pool.connections_of(WORKER_ID)))

    assert rig.pool.connections_of(WORKER_ID) == []
    await worker.task
    assert worker.ended is not None
    assert worker.ended.close_code == CLOSE_UNSUPPORTED_PROTOCOL
    assert "Unsupported link protocol 99, this server speaks 1" in str(worker.ended)
    assert rig.pool.take("track", DOMAIN, 2) is None


@pytest.mark.parametrize("joined", [False, True], ids=["idle", "joined"])
async def test_worker_cannot_ask_for_anything(rig: _Rig, joined: bool) -> None:
    """A worker that sends a message before a session started on its link loses the link."""
    worker = await rig.connect_idle()
    if joined:
        await _start("track", rig.provider)
    analysis = AudioAnalysisData(duration=3.0).to_dict()

    await worker.link.send(MessageType.RESULT, {"provider": DOMAIN, "analysis": analysis})
    await worker.task

    assert worker.ended is not None
    assert worker.received == []
    await _until(lambda: not rig.pool.connections_of(WORKER_ID))
    await rig.provider.feed_pcm_chunk("track", STREAM_CHUNKS[0])
    assert "track" not in rig.provider._sessions
    assert rig.nothing_recorded()


async def test_answer_that_is_not_owed_ends_the_link(
    rig: _Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """A worker that answers for a provider that is not in its session loses the link."""
    worker = await rig.connect_idle()
    worker.answer_as = {DOMAIN: "stranger"}

    await _analyse("track", rig.provider, rig.other)

    assert "it sent a message that is no answer of its session" in caplog.text
    assert "track" not in rig.provider._sessions
    assert "track" not in rig.other._sessions
    assert rig.nothing_recorded()


async def test_worker_with_another_analysis_version_is_not_used(rig: _Rig) -> None:
    """A provider runs locally while the worker runs another version of it, and the pool tells."""
    await rig.connect_idle({DOMAIN: 1})

    await _analyse("local", rig.provider)

    assert rig.provider.started == ["local"]
    assert [conn.providers for conn in rig.pool.connections_of(WORKER_ID)] == [{DOMAIN: 1}]


@pytest.mark.parametrize("first", [DOMAIN, OTHER])
@pytest.mark.parametrize("hello", [{DOMAIN: 2}, {DOMAIN: 2, OTHER: 4}], ids=["absent", "version"])
async def test_provider_the_worker_does_not_run_stays_on_the_server(
    rig: _Rig, hello: dict[str, int], first: str
) -> None:
    """A provider the worker of a track does not run analyses here, the other on the worker."""
    worker = await rig.connect_idle(hello)
    providers = [rig.provider, rig.other]

    await _analyse("track", *(providers if first == DOMAIN else providers[::-1]))

    await worker.task
    assert (rig.provider.started, rig.other.started) == ([], ["track"])
    assert worker.start["providers"] == {DOMAIN: SETTINGS[DOMAIN]}
    assert worker.audio == [192000, 192000, 192000]
    assert sorted(rig.stored_for()) == [DOMAIN, OTHER]
    assert rig.stored(DOMAIN) == rig.stored(OTHER)


async def test_link_carries_one_track(rig: _Rig) -> None:
    """A link is used for one track: a second track at the same time runs on the server."""
    await rig.connect_idle()

    await _start("first", rig.provider)
    await _start("second", rig.provider)

    assert rig.provider.started == ["second"]
    assert [conn.session_id for conn in rig.pool.connections_of(WORKER_ID)] == ["first"]


async def test_session_on_a_worker_loads_no_models_on_the_server(rig: _Rig) -> None:
    """A provider loads its models for a track it analyses itself, not for one on a worker."""
    await rig.connect_idle()
    rig.provider.has_unloadable_models = True
    rig.provider.ensure_models_loaded = AsyncMock(return_value=True)  # type: ignore[method-assign]

    await _start("remote", rig.provider)

    rig.provider.ensure_models_loaded.assert_not_awaited()
    await _start("local", rig.provider)
    rig.provider.ensure_models_loaded.assert_awaited_once_with()
    assert rig.provider.started == ["local"]


async def test_track_of_a_provider_that_does_not_analyse_here_waits_for_a_worker(
    rig: _Rig,
) -> None:
    """A provider that does not analyse here declines a track, and a worker gets its next play."""
    rig.provider.analyses_locally = False
    rig.provider.has_unloadable_models = True
    rig.provider.ensure_models_loaded = AsyncMock(return_value=True)  # type: ignore[method-assign]

    accepted = await rig.provider.start_analysis("track", _streamdetails("track"), STREAM_FORMAT)

    assert accepted is False
    assert "track" not in rig.provider._sessions
    assert rig.nothing_recorded()
    worker = await rig.connect_idle()
    await _analyse("track", rig.provider)
    await worker.task
    assert rig.provider.started == []
    rig.provider.ensure_models_loaded.assert_not_awaited()
    assert rig.stored_for() == [DOMAIN]
    assert rig.stored().extra_data == {"sample_rate": 48000, "chunk_bytes": worker.audio}
    rig.controller.record_analysis_failure.assert_not_awaited()  # type: ignore[attr-defined]


async def test_provider_that_does_not_analyse_here_skips_a_worker_with_another_version(
    rig: _Rig,
) -> None:
    """A worker that runs another version of the provider leaves its track unanalysed."""
    await rig.connect_idle({DOMAIN: 1})
    rig.provider.analyses_locally = False

    accepted = await rig.provider.start_analysis("track", _streamdetails("track"), STREAM_FORMAT)

    assert accepted is False
    assert rig.provider.started == []
    assert rig.nothing_recorded()
    assert [conn.session_id for conn in rig.pool.connections_of(WORKER_ID)] == [None]


async def test_session_id_that_comes_back_after_the_start_gets_a_fresh_link(rig: _Rig) -> None:
    """A track that plays again while its last session waits for the worker gets another link."""
    workers = [await rig.connect_idle(), await rig.connect_idle()]
    first, second = rig.pool.connections_of(WORKER_ID)
    workers[0].may_answer.clear()
    await _start("track", rig.provider)
    for chunk in STREAM_CHUNKS:
        await rig.provider.feed_pcm_chunk("track", chunk)
    waiting = asyncio.ensure_future(rig.provider.finalize("track"))
    await _until(lambda: MessageType.END in workers[0].kinds)
    assert rig.provider._sessions["track"].worker is first

    await _start("track", rig.provider)

    assert rig.provider._sessions["track"].worker is second
    assert rig.provider.started == []
    workers[0].may_answer.set()
    await waiting
    assert rig.stored_for() == [DOMAIN]
    # the answer of the earlier session leaves the new one alone
    assert rig.provider._sessions["track"].worker is second
    assert not second.closed
    for chunk in STREAM_CHUNKS:
        await rig.provider.feed_pcm_chunk("track", chunk)
    await rig.provider.finalize("track")
    assert rig.stored_for() == [DOMAIN, DOMAIN]
    assert [worker.kinds for worker in workers] == [TRACK_MESSAGES, TRACK_MESSAGES]


async def test_provider_gets_its_answer_while_the_audio_goes_on_for_the_other(rig: _Rig) -> None:
    """A provider whose answer comes early is done with it; the other still gets all the audio."""
    worker = await rig.connect_idle()
    # the first second of analysis audio leaves with the second chunk of the stream
    worker.answer_early = {DOMAIN: 1}
    (connection,) = rig.pool.connections_of(WORKER_ID)
    await _start("track", rig.provider, rig.other)
    for chunk in STREAM_CHUNKS[:2]:
        await rig.provider.feed_pcm_chunk("track", chunk)
        await rig.other.feed_pcm_chunk("track", chunk)
    await _until(lambda: connection._answers[DOMAIN].done())

    # the provider that has its answer is the one that hands over the next chunk
    await rig.provider.feed_pcm_chunk("track", STREAM_CHUNKS[2])

    assert rig.stored_for() == [DOMAIN]
    assert "track" not in rig.provider._sessions
    assert not connection.closed
    await rig.other.feed_pcm_chunk("track", STREAM_CHUNKS[2])
    await rig.other.feed_pcm_chunk("track", STREAM_CHUNKS[0])
    await rig.other.finalize("track")
    await worker.task
    assert worker.kinds == [MessageType.START, *[MessageType.AUDIO] * 4, MessageType.END]
    assert rig.stored_for() == [DOMAIN, OTHER]
    assert rig.stored_audio(DOMAIN) == [192000]
    assert rig.stored_audio(OTHER) == [192000] * 4


@pytest.mark.parametrize("started", [False, True], ids=["before_the_start", "after_the_start"])
async def test_provider_that_leaves_keeps_the_link_for_the_other(rig: _Rig, started: bool) -> None:
    """A provider that is cancelled leaves the session; the other still gets its result."""
    worker = await rig.connect_idle()
    (connection,) = rig.pool.connections_of(WORKER_ID)
    await _start("track", rig.provider, rig.other)
    if started:
        await rig.provider.feed_pcm_chunk("track", STREAM_CHUNKS[0])

    await rig.provider.cancel("track")

    assert not connection.closed
    for chunk in STREAM_CHUNKS:
        await rig.other.feed_pcm_chunk("track", chunk)
    await rig.other.finalize("track")
    await worker.task
    assert worker.kinds == TRACK_MESSAGES
    # a provider that left before the start is not in it; an answer for one that left is dropped
    assert list(worker.start["providers"]) == ([DOMAIN, OTHER] if started else [OTHER])
    assert rig.stored_for() == [OTHER]
    assert rig.stored_audio(OTHER) == [192000, 192000, 192000]
    rig.controller.record_analysis_failure.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.parametrize("ending", ["cancel", "abort", "unload", "finalize_while_unloading"])
async def test_session_that_ends_early_closes_the_link(rig: _Rig, ending: str) -> None:
    """A session on a worker that is cancelled, aborted or unloaded ends there, without a result."""
    worker = await rig.connect_idle()
    (connection,) = rig.pool.connections_of(WORKER_ID)
    await _start("remote", rig.provider)
    await rig.provider.feed_pcm_chunk("remote", STREAM_CHUNKS[0])

    if ending == "cancel":
        await rig.provider.cancel("remote")
    elif ending == "abort":
        await rig.provider.abort("remote", "no audio")
    elif ending == "unload":
        await rig.provider.unload()
    else:
        rig.provider.unloading = True
        await rig.provider.finalize("remote")

    assert connection.closed
    await worker.task
    assert worker.ended is not None
    await _until(lambda: not rig.pool.connections_of(WORKER_ID))
    rig.controller.set_audio_analysis.assert_not_awaited()  # type: ignore[attr-defined]
    recorded = rig.controller.record_analysis_failure.await_count  # type: ignore[attr-defined]
    assert recorded == (1 if ending == "abort" else 0)


async def test_lost_link_records_no_failure(rig: _Rig) -> None:
    """A link that is lost in the middle of a session leaves the track for a later run."""
    worker = await rig.connect_idle()
    worker.leave_after = 1

    await _analyse("remote", rig.provider, rig.other)

    assert (rig.provider.started, rig.other.started) == ([], [])
    assert "remote" not in rig.provider._sessions
    assert "remote" not in rig.other._sessions
    assert rig.nothing_recorded()


async def test_error_of_the_worker_is_recorded_for_its_provider_only(rig: _Rig) -> None:
    """An analysis that fails on the worker is recorded like one that fails on the server."""
    worker = await rig.connect_idle()
    retry_at = datetime(2027, 1, 2, 3, 4, 5, tzinfo=UTC)
    worker.fail_with = {DOMAIN: AudioAnalysisError("no beat found", retry_at)}

    await _analyse("remote", rig.provider, rig.other)

    assert rig.stored_for() == [OTHER]
    rig.controller.record_analysis_failure.assert_awaited_once()  # type: ignore[attr-defined]
    failure = rig.controller.record_analysis_failure.await_args.kwargs  # type: ignore[attr-defined]
    assert (failure["item_id"], failure["aa_provider_domain"]) == ("secret-item-remote", DOMAIN)
    assert (failure["reason"], failure["retry_at"]) == ("no beat found", retry_at)


async def test_stuck_worker_is_dropped_by_the_hang_guard(rig: _Rig) -> None:
    """A worker that takes no audio is dropped by the hang guard, for every provider of the track."""
    worker = await rig.connect_idle()
    send = AnalysisLink.send
    # every task that waits on a send the worker never takes
    stuck: list[asyncio.Task[Any] | None] = []
    # the guard time of every chunk whose hand-over waited on such a send
    ran_out: list[float] = []

    async def _never_taken(
        link: AnalysisLink, kind: MessageType, payload: dict[str, Any] | bytes = b""
    ) -> None:
        if kind is MessageType.AUDIO:
            stuck.append(asyncio.current_task())
            await asyncio.Event().wait()
        await send(link, kind, payload)

    class _Asyncio:
        """The asyncio of the controller, with a hang guard that runs out on a stuck send."""

        def __getattr__(self, name: str) -> Any:
            return getattr(asyncio, name)

        async def wait_for(self, awaitable: Coroutine[Any, Any, None], timeout: float) -> None:
            feed = asyncio.ensure_future(awaitable)
            await _until(lambda: feed.done() or feed in stuck)
            if feed.done():
                return await feed
            ran_out.append(timeout)
            feed.cancel()
            await asyncio.gather(feed, return_exceptions=True)
            raise TimeoutError

    audio_buffer = AudioBuffer(STREAM_FORMAT)
    streamdetails = _streamdetails("remote")
    with (
        patch.object(AnalysisLink, "send", _never_taken),
        patch("music_assistant.controllers.streams.audio_analysis.asyncio", _Asyncio()),
    ):
        await rig.controller.start_analysis(audio_buffer, streamdetails)
        for chunk in STREAM_CHUNKS:
            await audio_buffer._put(chunk)
        await audio_buffer._set_eof()
        await worker.task

    # the provider that sent the chunk ran into the guard, which ended the link for both
    assert ran_out == [CHUNK_HANG_GUARD_SECONDS]
    assert worker.ended is not None
    assert worker.kinds == [MessageType.START]
    assert list(worker.start["providers"]) == [DOMAIN, OTHER]
    for provider in (rig.provider, rig.other):
        await _until(lambda provider=provider: streamdetails.uri not in provider._sessions)  # type: ignore[misc]
    assert rig.nothing_recorded()


@pytest.mark.parametrize(("least", "due_in"), [(300.0, 300.0), (1.0, 3)], ids=["least", "length"])
async def test_worker_that_never_answers_loses_its_link_in_time(
    rig: _Rig, caplog: pytest.LogCaptureFixture, least: float, due_in: float
) -> None:
    """A worker that takes the end of the audio and then never answers is not waited on forever."""
    worker = await rig.connect_idle()
    worker.may_answer.clear()
    (connection,) = rig.pool.connections_of(WORKER_ID)
    loop = cast("MagicMock", rig.controller.mass.loop)
    deadlines = _Deadlines()
    with (
        patch.object(analysis_workers, "LINK_ANSWER_SECONDS", least),
        patch.object(analysis_workers, "asyncio", deadlines),
    ):
        await _start("track", rig.provider, rig.other)
        for chunk in STREAM_CHUNKS:
            await rig.provider.feed_pcm_chunk("track", chunk)
            await rig.other.feed_pcm_chunk("track", chunk)
        # the clock goes on from here, each time it is read
        loop.time.side_effect = itertools.count(rig.now, 50.0).__next__
        waiting = asyncio.gather(rig.provider.finalize("track"), rig.other.finalize("track"))
        await _until(lambda: connection._ended)
    due = rig.timers_of(connection)
    # the three seconds of audio that were sent, or the least a worker gets when that is more,
    # from the moment the server started to send the end
    assert [when for when, _ in due] == [rig.now + due_in]
    assert [deadline.when() for deadline in deadlines.taken] == [rig.now + due_in]
    assert not waiting.done()

    due[0][1]()

    assert connection.closed
    await waiting
    assert caplog.text.count("Worker: it did not answer the end of the audio in time") == 1
    loop.call_at.return_value.cancel.assert_called_with()
    await _until(lambda: not rig.pool.connections_of(WORKER_ID))
    assert "track" not in rig.provider._sessions
    assert "track" not in rig.other._sessions
    assert rig.nothing_recorded()


@pytest.mark.parametrize("held", [MessageType.AUDIO, MessageType.END], ids=["audio", "end"])
async def test_end_of_the_audio_that_is_not_taken_ends_the_link_in_time(
    rig: _Rig, caplog: pytest.LogCaptureFixture, held: MessageType
) -> None:
    """A worker that takes no more data at the end of the audio is not waited on forever."""
    worker = await rig.connect_idle()
    (connection,) = rig.pool.connections_of(WORKER_ID)
    send = AnalysisLink.send
    stuck = asyncio.Event()

    async def _never_taken(
        link: AnalysisLink, kind: MessageType, payload: dict[str, Any] | bytes = b""
    ) -> None:
        if kind is held:
            stuck.set()
            await asyncio.Event().wait()
        await send(link, kind, payload)

    deadlines = _Deadlines()
    await _start("track", rig.provider, rig.other)
    for chunk in STREAM_CHUNKS:
        await rig.provider.feed_pcm_chunk("track", chunk)
        await rig.other.feed_pcm_chunk("track", chunk)
    with (
        patch.object(AnalysisLink, "send", _never_taken),
        patch.object(analysis_workers, "asyncio", deadlines),
    ):
        waiting = asyncio.gather(rig.provider.finalize("track"), rig.other.finalize("track"))
        await stuck.wait()
        # the end is sent on the time a worker gets for its answers
        assert [deadline.when() for deadline in deadlines.taken] == [rig.now + LINK_ANSWER_SECONDS]
        deadlines.taken[0].reschedule(asyncio.get_running_loop().time())
        await waiting

    assert not connection._lock.locked()
    assert connection.closed
    assert caplog.text.count("Worker: it did not answer the end of the audio in time") == 1
    assert rig.timers_of(connection) == []
    await worker.task
    assert worker.ended is not None
    assert MessageType.END not in worker.kinds
    await _until(lambda: not rig.pool.connections_of(WORKER_ID))
    assert "track" not in rig.provider._sessions
    assert "track" not in rig.other._sessions
    assert rig.nothing_recorded()
    await rig.connect_idle()
    assert rig.pool.take("next", DOMAIN, VERSIONS[DOMAIN]) is not None


async def test_last_answer_while_the_end_is_sent_leaves_no_deadline(
    rig: _Rig, caplog: pytest.LogCaptureFixture
) -> None:
    """A worker that has answered before the server is back from sending the end is done."""
    await rig.connect_idle()
    (connection,) = rig.pool.connections_of(WORKER_ID)
    send = AnalysisLink.send
    back = asyncio.Event()

    async def _slow_to_return(
        link: AnalysisLink, kind: MessageType, payload: dict[str, Any] | bytes = b""
    ) -> None:
        await send(link, kind, payload)
        if kind is MessageType.END:
            await back.wait()

    with patch.object(AnalysisLink, "send", _slow_to_return):
        await _start("track", rig.provider, rig.other)
        for chunk in STREAM_CHUNKS:
            await rig.provider.feed_pcm_chunk("track", chunk)
            await rig.other.feed_pcm_chunk("track", chunk)
        waiting = asyncio.gather(rig.provider.finalize("track"), rig.other.finalize("track"))
        # both answers are in, which ends the link
        await _until(lambda: connection.closed)
        back.set()
        await waiting

    assert sorted(rig.stored_for()) == [DOMAIN, OTHER]
    assert rig.timers_of(connection) == []
    assert "in time" not in caplog.text


async def test_start_that_is_cancelled_releases_the_link(rig: _Rig) -> None:
    """A session whose start is cancelled half-way ends on the providers that had accepted it."""
    worker = await rig.connect_idle({DOMAIN: VERSIONS[DOMAIN]})
    (connection,) = rig.pool.connections_of(WORKER_ID)
    loading = asyncio.Event()

    async def _load_models() -> bool:
        loading.set()
        await asyncio.Event().wait()
        return True

    rig.other.has_unloadable_models = True
    rig.other.ensure_models_loaded = _load_models  # type: ignore[method-assign]
    rig.other.cancel = AsyncMock()  # type: ignore[method-assign]
    streamdetails = _streamdetails("remote")
    start = asyncio.ensure_future(
        rig.controller.start_analysis(AudioBuffer(STREAM_FORMAT), streamdetails)
    )
    await loading.wait()
    assert rig.provider._sessions[streamdetails.uri].worker is connection

    start.cancel()
    await asyncio.gather(start, return_exceptions=True)

    assert start.cancelled()
    assert streamdetails.uri not in rig.provider._sessions
    # it had not accepted the session, and may hold another one under this key
    rig.other.cancel.assert_not_awaited()
    assert connection.closed
    await worker.task
    assert worker.ended is not None
    assert worker.received == []
    await _until(lambda: not rig.pool.connections_of(WORKER_ID))
    await rig.connect_idle()
    assert rig.pool.take("next", DOMAIN, VERSIONS[DOMAIN]) is not None
    assert rig.nothing_recorded()


@pytest.mark.parametrize("stage", ["handshake", "hello"])
async def test_handshake_has_one_deadline_that_a_ping_does_not_move(rig: _Rig, stage: str) -> None:
    """A peer that only pings, before its handshake or before its hello, is closed in time."""
    noise = analysis_link._start_noise(WORKER_ID, rig.paired.key, initiator=True)
    deadlines = _Deadlines()
    frame = None
    with patch.object(analysis_link, "asyncio", deadlines):
        async with rig.http_session.ws_connect(
            f"{rig.url}{LINK_PATH}", autoping=False
        ) as websocket:
            if stage == "hello":
                await websocket.send_bytes(WORKER_ID.encode())
                await websocket.send_bytes(bytes(noise.write_message()))
                # the answer of the server, which took the handshake and waits for the hello
                assert (await websocket.receive()).type is aiohttp.WSMsgType.BINARY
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
    assert frame.data != CLOSE_NOT_PAIRED
    assert rig.pool.connections_of(WORKER_ID) == []


async def test_worker_gives_up_on_a_server_that_says_nothing() -> None:
    """A worker does not wait on a server that opens the WebSocket and never answers."""
    started = asyncio.Event()

    async def _silent(request: web.Request) -> web.WebSocketResponse:
        websocket = web.WebSocketResponse()
        await websocket.prepare(request)
        async for _ in websocket:
            # the worker sent its id
            started.set()
        return websocket

    app = web.Application()
    app.router.add_get(LINK_PATH, _silent)
    deadlines = _Deadlines()
    async with TestServer(app) as server, aiohttp.ClientSession() as http_session:
        url = str(server.make_url(""))
        with patch.object(analysis_link, "asyncio", deadlines):
            opening = asyncio.ensure_future(
                AnalysisLink.connect(http_session, url, WORKER_ID, bytes(32), VERSIONS)
            )
            await started.wait()
            # the WebSocket is open, so what runs is the deadline of the handshake
            assert len(deadlines.taken) == 2
            deadlines.taken[1].reschedule(asyncio.get_running_loop().time())
            with pytest.raises(AnalysisLinkError, match="not completed in time"):
                await opening


async def test_paired_workers_are_stored_with_their_key_encrypted(rig: _Rig) -> None:
    """A paired worker is read back from the config, where its key is not readable."""
    (record,) = rig.config.data["core/streams/analysis_workers"]

    assert {key: record[key] for key in ("id", "name", "paired_at")} == {
        "id": WORKER_ID,
        "name": "Worker",
        "paired_at": rig.paired.paired_at,
    }
    assert record["key"].startswith(ENCRYPT_SUFFIX)
    assert rig.paired.key.hex() not in record["key"]
    # not after the delay of a config change: a crash in that time would lose the pairing
    assert rig.config.saved_at_once == {"core/streams/analysis_workers": True}
    reloaded = AnalysisWorkerPool(rig.controller.mass)
    reloaded.setup()
    assert reloaded.workers == [rig.paired]
    assert isinstance(rig.paired, PairedWorker)
    assert len(rig.paired.key) == 32


async def test_removed_worker_loses_its_links(rig: _Rig) -> None:
    """Unpairing a worker closes its links and refuses new ones."""
    worker = await rig.connect_idle()
    (connection,) = rig.pool.connections_of(WORKER_ID)
    assert isinstance(connection, WorkerConnection)

    rig.pool.remove_worker(WORKER_ID)

    assert connection.closed
    await worker.task
    assert worker.ended is not None
    assert rig.pool.workers == []
    assert rig.config.data["core/streams/analysis_workers"] == []
    with pytest.raises(AnalysisLinkError):
        await rig.connect()


async def test_worker_that_is_paired_again_loses_the_links_of_its_old_key(rig: _Rig) -> None:
    """Pairing an id again closes its links, the one in use too, and its old key is no key."""
    workers = [await rig.connect_idle(), await rig.connect_idle()]
    await _start("track", rig.provider, rig.other)
    await rig.provider.feed_pcm_chunk("track", STREAM_CHUNKS[0])
    in_use, idle = rig.pool.connections_of(WORKER_ID)
    assert (in_use.session_id, idle.session_id) == ("track", None)
    old_key = rig.paired.key

    renewed = rig.pool.add_worker(WORKER_ID, "Worker")

    assert renewed.key != old_key
    assert (in_use.closed, idle.closed) == (True, True)
    for worker in workers:
        await worker.task
        assert worker.ended is not None
    await _until(lambda: not rig.pool.connections_of(WORKER_ID))
    await asyncio.gather(rig.provider.finalize("track"), rig.other.finalize("track"))
    assert "track" not in rig.provider._sessions
    assert "track" not in rig.other._sessions
    assert rig.nothing_recorded()
    with pytest.raises(AnalysisLinkError) as refused:
        await rig.connect(key=old_key)
    assert refused.value.close_code == CLOSE_NOT_PAIRED
    rig.paired = renewed
    await rig.connect_idle()
    assert rig.pool.take("next", DOMAIN, VERSIONS[DOMAIN]) is not None


@pytest.mark.parametrize("change", ["removed", "paired_again"])
async def test_link_that_opens_while_its_pairing_ends_is_not_used(rig: _Rig, change: str) -> None:
    """A link is used for the pairing it proved the key of, which can end while the link opens."""
    noise = analysis_link._start_noise(WORKER_ID, rig.paired.key, initiator=True)
    async with rig.http_session.ws_connect(f"{rig.url}{LINK_PATH}") as websocket:
        await websocket.send_bytes(WORKER_ID.encode())
        await websocket.send_bytes(bytes(noise.write_message()))
        noise.read_message((await websocket.receive()).data)
        if change == "removed":
            rig.pool.remove_worker(WORKER_ID)
        else:
            rig.paired = rig.pool.add_worker(WORKER_ID, "Worker")

        hello = {"protocol": analysis_link.LINK_PROTOCOL, "providers": VERSIONS}
        await AnalysisLink(websocket, noise, WORKER_ID, VERSIONS).send(MessageType.HELLO, hello)
        answer = asyncio.ensure_future(websocket.receive())
        await _until(lambda: answer.done() or bool(rig.pool.connections_of(WORKER_ID)))

        assert rig.pool.connections_of(WORKER_ID) == []
        assert (await answer).type is aiohttp.WSMsgType.CLOSE
    assert rig.pool.take("track", DOMAIN, VERSIONS[DOMAIN]) is None
    if change == "paired_again":
        await rig.connect_idle()
        assert rig.pool.take("track", DOMAIN, VERSIONS[DOMAIN]) is not None


def _spoil(
    message_size: int = HANDSHAKE_MESSAGE_SIZE,
) -> Iterator[tuple[str, Callable[[bytes], bytes]]]:
    """Return the ways to make a message of that size into one that is none, each with its name."""

    def _replace(other: bytes, _: bytes) -> bytes:
        return other

    def _cut(size: int, message: bytes) -> bytes:
        return message[:size]

    def _extend(message: bytes) -> bytes:
        return message + bytes(1)

    def _change_bit(index: int, message: bytes) -> bytes:
        changed = bytes((message[index] ^ (1 << index % 8),))
        return message[:index] + changed + message[index + 1 :]

    random = np.random.default_rng(1)
    for size in (*range(130), 1000, 65000):
        yield f"{size} random bytes", partial(_replace, random.bytes(size))
        yield f"{size} zero bytes", partial(_replace, bytes(size))
    for size in range(message_size):
        yield f"cut to {size} bytes", partial(_cut, size)
    yield "a byte more", _extend
    for index in range(message_size):
        yield f"a changed bit in byte {index}", partial(_change_bit, index)


async def test_handshake_that_is_none_is_refused_like_a_wrong_key() -> None:
    """Whatever a peer sends as its handshake, the server ends it the way it ends a wrong key."""
    key = bytes(range(32))

    def _first_message(worker_id: str = WORKER_ID, key: bytes = key) -> bytes:
        noise = analysis_link._start_noise(worker_id, key, initiator=True)
        return bytes(noise.write_message())

    async def _ending(worker_id: bytes, message: bytes) -> tuple[str, Any, int]:
        """Return the error a handshake ends in, how it is closed and what the peer was sent."""
        socket = _Socket(worker_id, message)
        try:
            await AnalysisLink.accept(cast("web.WebSocketResponse", socket), {WORKER_ID: key}.get)
        except Exception as err:  # noqa: BLE001 - the test is about which error it is
            return type(err).__name__, socket.closed_with, len(socket.sent)
        return "none", socket.closed_with, len(socket.sent)

    valid = _first_message()
    assert len(valid) == HANDSHAKE_MESSAGE_SIZE
    # a peer that holds the key can send, as its own key of this link, bytes that are no key:
    # that shows when the server makes its answer
    forged = analysis_link._start_noise(WORKER_ID, key, initiator=True)
    forged.noise_protocol.handshake_state.e = SimpleNamespace(public_bytes=bytes(32))
    cases = {what: spoil(valid) for what, spoil in _spoil()}
    cases["another key"] = _first_message(key=bytes(32))
    cases["the handshake of another id"] = _first_message("worker-2")
    cases["a key that is no key"] = bytes(forged.write_message())
    ids = {
        "an id that is not paired": (b"worker-2", _first_message("worker-2")),
        "no id": (b"", valid),
        "an id that is no text": (b"\xff\xfe\x00", valid),
        "a long id": (bytes(60000), valid),
    }

    endings = {what: await _ending(WORKER_ID.encode(), message) for what, message in cases.items()}
    endings |= {what: await _ending(*case) for what, case in ids.items()}

    # the handshake itself gets its answer, and ends here for want of a hello
    assert await _ending(WORKER_ID.encode(), valid) == ("AnalysisLinkError", (1000, b""), 1)
    refused = ("AnalysisLinkError", NOT_PAIRED, 0)
    assert {what: ending for what, ending in endings.items() if ending != refused} == {}
    assert len(endings) == 368


async def test_answer_that_is_no_handshake_ends_the_link_of_a_worker() -> None:
    """Whatever a server answers to the handshake of a worker, the worker ends the link."""
    key = bytes(range(32))

    def _answer(sent: list[bytes]) -> bytes:
        noise = analysis_link._start_noise(WORKER_ID, key, initiator=False)
        noise.read_message(sent[1])
        return bytes(noise.write_message())

    http_session = MagicMock()
    http_session.ws_connect = AsyncMock()

    async def _ending(spoil: Callable[[bytes], bytes]) -> tuple[str, Any, int]:
        """Return the error a handshake ends in, how it is closed and what the server was sent."""

        def _spoiled_answer(sent: list[bytes]) -> bytes:
            return spoil(_answer(sent))

        socket = _Socket(_spoiled_answer)
        http_session.ws_connect.return_value = socket
        try:
            await AnalysisLink.connect(http_session, "http://server", WORKER_ID, key, VERSIONS)
        except Exception as err:  # noqa: BLE001 - the test is about which error it is
            return f"{type(err).__name__}: {err}", socket.closed_with, len(socket.sent)
        return "none", socket.closed_with, len(socket.sent)

    endings = {what: await _ending(spoil) for what, spoil in _spoil()}

    # the handshake itself is taken: the hello follows it
    assert await _ending(bytes) == ("none", None, 3)
    failed = ("AnalysisLinkError: Handshake with the server failed", (1000, b""), 2)
    assert {what: ending for what, ending in endings.items() if ending != failed} == {}
    assert len(endings) == 361


@pytest.mark.parametrize("end", ["server", "worker"])
async def test_connection_that_is_gone_in_the_handshake_is_a_closed_link(end: str) -> None:
    """A handshake whose connection drops is a link that closed, not a worker that is refused."""
    key = bytes(range(32))
    noise = analysis_link._start_noise(WORKER_ID, key, initiator=True)
    socket = _Socket(WORKER_ID.encode(), bytes(noise.write_message()))
    socket.send_error = aiohttp.ClientConnectionResetError("Cannot write to closing transport")
    http_session = MagicMock()
    http_session.ws_connect = AsyncMock(return_value=socket)
    if end == "server":
        handshake = AnalysisLink.accept(cast("web.WebSocketResponse", socket), {WORKER_ID: key}.get)
    else:
        handshake = AnalysisLink.connect(http_session, "http://server", WORKER_ID, key, VERSIONS)

    with pytest.raises(AnalysisLinkError, match="The link is closed"):
        await handshake

    assert socket.closed_with == (1000, b"")


async def test_error_in_the_code_of_the_handshake_is_not_a_refusal() -> None:
    """An error that is no answer to what the peer sent is raised as it is."""
    noise = analysis_link._start_noise(WORKER_ID, bytes(32), initiator=True)
    socket = _Socket(WORKER_ID.encode(), bytes(noise.write_message()))

    with pytest.raises(LookupError, match="broken"):
        await AnalysisLink.accept(
            cast("web.WebSocketResponse", socket), MagicMock(side_effect=LookupError("broken"))
        )

    assert socket.closed_with == (1000, b"")


async def test_route_of_workers_opens_with_the_streams_controller() -> None:
    """The streams controller opens the route of analysis workers when it starts."""
    streams = MagicMock()
    streams._audio_analysis.setup_database = AsyncMock()

    await StreamsController.post_setup(streams)

    streams._audio_analysis.worker_pool.setup.assert_called_once_with()
