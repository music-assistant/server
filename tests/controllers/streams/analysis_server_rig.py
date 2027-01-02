"""An in-process server with analysis providers and a paired worker, for the analysis link tests."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import numpy as np
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.media_items import AudioFormat

from music_assistant.constants import ENCRYPT_SUFFIX
from music_assistant.controllers.streams.analysis_link import (
    AnalysisLink,
    AnalysisLinkError,
    MessageType,
    message_fields,
)
from music_assistant.controllers.streams.audio_analysis import AudioAnalysisController
from music_assistant.models.audio_analysis import AudioAnalysisData, AudioAnalysisError
from music_assistant.models.audio_analysis_provider import AudioAnalysisProvider

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Coroutine

    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.controllers.streams.analysis_workers import WorkerConnection
    from music_assistant.mass import MusicAssistant

DOMAIN = "echo_analysis"
OTHER = "other_analysis"
WORKER_ID = "worker-1"
SERVER_ID = "server-1"
SERVER_NAME = "Rig"
SERVER_VERSION = "2.12.0"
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
        timers: dict[str, tuple[Callable[..., Any], tuple[Any, ...]]],
    ) -> None:
        self.controller = controller
        self.config = config
        self.pool = controller.worker_pool
        # the time on the clock of the server, which stands still
        self.now: float = controller.mass.loop.time()
        self.url = url
        self.http_session = http_session
        # per id: the call of a timer of the server that is set, which fire_timer() makes
        self.timers = timers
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

    async def disconnect(self) -> None:
        """Close every link of the worker and wait until the pool holds none of them."""
        for worker in self.workers:
            await worker.link.close()
        await _until(lambda: not self.pool.connections_of(WORKER_ID))

    def fire_timer(self, task_id: str) -> None:
        """Let a timer of the server that is set go off now."""
        target, args = self.timers.pop(task_id)
        target(*args)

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

    def stored_of(self, session_id: str) -> dict[str, AudioAnalysisData]:
        """Return the analysis that was stored for a track, per provider."""
        stored = self.controller.set_audio_analysis.await_args_list  # type: ignore[attr-defined]
        item_id = _streamdetails(session_id).item_id
        return {
            call.kwargs["aa_provider_domain"]: call.kwargs["analysis"]
            for call in stored
            if call.kwargs["item_id"] == item_id
        }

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

    timers: dict[str, tuple[Callable[..., Any], tuple[Any, ...]]] = {}

    def _call_later(_delay: float, target: Callable[..., Any], *args: Any, task_id: str) -> None:
        timers[task_id] = (target, args)

    mass.create_task = _create_task
    # a timer of the server goes off when a test fires it
    mass.call_later = _call_later
    mass.cancel_timer = lambda task_id: timers.pop(task_id, None)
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
    app.router.add_get("/info", _handle_info)
    async with TestServer(app) as server, aiohttp.ClientSession() as http_session:
        rig = _Rig(controller, config, str(server.make_url("")), http_session, timers)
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


async def _handle_info(_request: web.Request) -> web.Response:
    """Answer the open /info of a server."""
    return web.json_response(
        {"server_id": SERVER_ID, "server_version": SERVER_VERSION, "name": SERVER_NAME}
    )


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
