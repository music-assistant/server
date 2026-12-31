"""Tests for audio analysis on a paired worker: the link, the pool and the sessions on it."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import numpy as np
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.media_items import AudioFormat

from music_assistant.constants import ENCRYPT_SUFFIX
from music_assistant.controllers.streams import analysis_link
from music_assistant.controllers.streams.analysis_link import (
    CLOSE_NOT_PAIRED,
    CLOSE_UNSUPPORTED_PROTOCOL,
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
    from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine

    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.mass import MusicAssistant

DOMAIN = "echo_analysis"
WORKER_ID = "worker-1"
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
    analysis_version = 2
    analysis_settings = ("depth",)

    def __init__(self, mass: MusicAssistant) -> None:
        manifest = MagicMock()
        manifest.domain = DOMAIN
        config = MagicMock()
        config.instance_id = DOMAIN
        config.get_value = MagicMock(side_effect=lambda key, *_: {"depth": "deep"}.get(key))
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


class _Config:
    """The parts of the config controller that the pool stores its workers with."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value

    def ensure_core_config_base(self, core_module: str) -> None:
        pass

    def encrypt_string(self, value: str) -> str:
        return ENCRYPT_SUFFIX + value[::-1]

    def decrypt_string(self, value: str) -> str:
        return value.removeprefix(ENCRYPT_SUFFIX)[::-1]


class _Worker:
    """A worker that runs one session on the connecting side of the link, as worker mode does."""

    def __init__(self, link: AnalysisLink) -> None:
        self.link = link
        self.provider = _EchoProvider(MagicMock())
        self.received: list[tuple[MessageType, bytes]] = []
        # close the link once this many chunks arrived, None to stay to the end
        self.leave_after: int | None = None
        # what ended the link, when the server did
        self.ended: AnalysisLinkError | None = None
        self.task = asyncio.ensure_future(self._run())

    async def _run(self) -> None:
        try:
            start = message_fields((await self._receive())[1])
            audio_format = AudioFormat(
                content_type=ContentType.PCM_F32LE,
                sample_rate=start["sample_rate"],
                bit_depth=32,
                channels=1,
            )
            await self.provider._start_analysis("session", MagicMock(), audio_format)
            while (message := await self._receive())[0] is MessageType.AUDIO:
                await self.provider.process_pcm_chunk("session", message[1])
                if len(self.provider.chunks["session"]) == self.leave_after:
                    await self.link.close()
                    return
            try:
                analysis = await self.provider._finalize("session")
            except AudioAnalysisError as err:
                retry_at = err.retry_at.timestamp() if err.retry_at else None
                await self.link.send(
                    MessageType.ERROR, {"reason": err.reason, "retry_at": retry_at}
                )
            else:
                assert analysis is not None
                await self.link.send(MessageType.RESULT, {"analysis": analysis.to_dict()})
        except AnalysisLinkError as err:
            self.ended = err

    async def _receive(self) -> tuple[MessageType, bytes]:
        message = await self.link.receive()
        self.received.append(message)
        return message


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
        self.url = url
        self.http_session = http_session
        self.provider = _EchoProvider(controller.mass)
        self.paired = self.pool.add_worker(WORKER_ID, "Worker")
        self.workers: list[_Worker] = []

    async def connect(
        self,
        version: int = _EchoProvider.analysis_version,
        link_class: type[AnalysisLink] = AnalysisLink,
        worker_id: str = WORKER_ID,
        key: bytes | None = None,
    ) -> _Worker:
        """Open a link the way a worker does and return its worker."""
        link = await link_class.connect(
            self.http_session, self.url, worker_id, key or self.paired.key, {DOMAIN: version}
        )
        worker = _Worker(link)
        self.workers.append(worker)
        return worker

    async def connect_idle(self, version: int = _EchoProvider.analysis_version) -> _Worker:
        """Open a link and wait until the pool holds it."""
        links = len(self.pool.connections_of(WORKER_ID))
        worker = await self.connect(version)
        await _until(lambda: len(self.pool.connections_of(WORKER_ID)) > links)
        return worker

    def stored(self) -> AudioAnalysisData:
        """Return the analysis that was stored last."""
        analysis = self.controller.set_audio_analysis.await_args.kwargs["analysis"]  # type: ignore[attr-defined]
        assert isinstance(analysis, AudioAnalysisData)
        return analysis


@pytest.fixture
async def rig() -> AsyncIterator[_Rig]:
    """Return a server with one paired worker that has no link yet."""
    mass = MagicMock()
    tasks: list[asyncio.Future[Any]] = []

    def _create_task(coro: Coroutine[Any, Any, Any]) -> asyncio.Future[Any]:
        tasks.append(asyncio.ensure_future(coro))
        return tasks[-1]

    mass.create_task = _create_task
    mass.config = config = _Config()
    streams = MagicMock()
    streams.mass = mass
    controller = AudioAnalysisController(streams)
    controller._database_ready = True
    controller.get_audio_analysis_version = AsyncMock(return_value=None)  # type: ignore[method-assign]
    controller.set_audio_analysis = AsyncMock()  # type: ignore[method-assign]
    controller.record_analysis_failure = AsyncMock()  # type: ignore[method-assign]
    mass.streams.audio_analysis = controller
    controller.worker_pool.setup()
    path, handler, method = mass.webserver.register_dynamic_route.call_args.args
    app = web.Application()
    app.router.add_route(method, path, handler)
    async with TestServer(app) as server, aiohttp.ClientSession() as http_session:
        rig = _Rig(controller, config, str(server.make_url("")), http_session)
        mass.get_providers.return_value = [rig.provider]
        mass.get_provider.return_value = rig.provider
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


async def _analyse(provider: _EchoProvider, session_id: str) -> None:
    """Run a track through a provider the way the controller does."""
    assert await provider.start_analysis(session_id, _streamdetails(session_id), STREAM_FORMAT)
    for chunk in STREAM_CHUNKS:
        await provider.feed_pcm_chunk(session_id, chunk)
    await provider.finalize(session_id)


async def test_session_on_a_worker_stores_the_result_of_a_local_run(rig: _Rig) -> None:
    """A worker gets the analysis audio a local run gets, and its result is stored the same."""
    await _analyse(rig.provider, "local")
    local = rig.stored()
    assert rig.provider.started == ["local"]

    worker = await rig.connect_idle()
    await _analyse(rig.provider, "remote")

    assert rig.provider.started == ["local"]
    await worker.task
    # a second of 96 kHz stereo leaves as a second of mono 32-bit float at 48 kHz
    sent = [len(body) for kind, body in worker.received if kind is MessageType.AUDIO]
    assert sent == [192000, 192000, 192000]
    assert rig.stored() == local
    assert local.extra_data == {"sample_rate": 48000, "chunk_bytes": sent}
    stored = rig.controller.set_audio_analysis.await_args.kwargs  # type: ignore[attr-defined]
    assert (stored["item_id"], stored["analysis_version"]) == ("secret-item-remote", 2)
    await _until(lambda: not rig.pool.connections_of(WORKER_ID))


async def test_start_message_names_nothing_of_the_track(rig: _Rig) -> None:
    """A worker is told the provider, the format, the duration and the settings, nothing else."""
    worker = await rig.connect_idle()
    await _analyse(rig.provider, "remote")
    await worker.task

    kinds = [kind for kind, _ in worker.received]
    assert kinds == [MessageType.START, *[MessageType.AUDIO] * 3, MessageType.END]
    assert message_fields(worker.received[0][1]) == {
        "provider": DOMAIN,
        "sample_rate": 48000,
        "duration": 3.0,
        "settings": {"depth": "deep"},
    }
    assert not any(b"secret" in body for _, body in worker.received)


@pytest.mark.parametrize(
    "size", [0, analysis_link._FRAME_PART_SIZE - 1, analysis_link._FRAME_PART_SIZE, 192000]
)
async def test_chunk_is_joined_from_its_frames(rig: _Rig, size: int) -> None:
    """A chunk of any size arrives as the one chunk it was sent as."""
    worker = await rig.connect_idle()
    worker.task.cancel()
    await asyncio.gather(worker.task, return_exceptions=True)
    connection = rig.pool.take(DOMAIN, 2)
    assert connection is not None
    chunk = np.random.default_rng(size).bytes(size)

    assert await connection.send_audio(chunk)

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
    assert rig.pool.take(DOMAIN, 2) is None


async def test_nothing_but_a_handshake_is_accepted(rig: _Rig) -> None:
    """A WebSocket that sends anything else first is closed, even with a handshake after it."""
    noise = analysis_link._start_noise(WORKER_ID, rig.paired.key, initiator=True)
    async with rig.http_session.ws_connect(f"{rig.url}{LINK_PATH}") as websocket:
        await websocket.send_str('{"command": "players/all"}')
        await websocket.send_bytes(WORKER_ID.encode())
        await websocket.send_bytes(bytes(noise.write_message()))

        assert (await websocket.receive()).type is aiohttp.WSMsgType.CLOSE
    assert rig.pool.take(DOMAIN, 2) is None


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
    assert rig.pool.take(DOMAIN, 2) is None


async def test_worker_cannot_ask_for_anything(rig: _Rig) -> None:
    """A worker that sends a message before it was handed a session loses its link."""
    worker = await rig.connect_idle()

    await worker.link.send(MessageType.START, {"provider": DOMAIN})
    await worker.task

    assert worker.ended is not None
    assert worker.received == []
    await _until(lambda: not rig.pool.connections_of(WORKER_ID))


async def test_worker_with_another_analysis_version_is_not_used(rig: _Rig) -> None:
    """A provider runs locally while the worker runs another version of it, and the pool tells."""
    await rig.connect_idle(version=1)

    await _analyse(rig.provider, "local")

    assert rig.provider.started == ["local"]
    assert [conn.providers for conn in rig.pool.connections_of(WORKER_ID)] == [{DOMAIN: 1}]


async def test_busy_worker_leaves_the_next_session_local(rig: _Rig) -> None:
    """A link carries one session: a second session at the same time runs on the server."""
    await rig.connect_idle()

    assert await rig.provider.start_analysis("first", _streamdetails("first"), STREAM_FORMAT)
    assert await rig.provider.start_analysis("second", _streamdetails("second"), STREAM_FORMAT)

    assert rig.provider.started == ["second"]
    assert [conn.in_use for conn in rig.pool.connections_of(WORKER_ID)] == [True]


@pytest.mark.parametrize("ending", ["cancel", "abort", "unload", "finalize_while_unloading"])
async def test_session_that_ends_early_closes_the_link(rig: _Rig, ending: str) -> None:
    """A session on a worker that is cancelled, aborted or unloaded ends there, without a result."""
    worker = await rig.connect_idle()
    (connection,) = rig.pool.connections_of(WORKER_ID)
    assert await rig.provider.start_analysis("remote", _streamdetails("remote"), STREAM_FORMAT)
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

    assert not await connection.send_audio(b"")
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

    await _analyse(rig.provider, "remote")

    assert rig.provider.started == []
    assert "remote" not in rig.provider._sessions
    rig.controller.set_audio_analysis.assert_not_awaited()  # type: ignore[attr-defined]
    rig.controller.record_analysis_failure.assert_not_awaited()  # type: ignore[attr-defined]


async def test_error_of_the_worker_is_recorded_with_its_retry_time(rig: _Rig) -> None:
    """An analysis that fails on the worker is recorded like one that fails on the server."""
    worker = await rig.connect_idle()
    retry_at = datetime(2027, 1, 2, 3, 4, 5, tzinfo=UTC)
    worker.provider.fail_with = AudioAnalysisError("no beat found", retry_at)

    await _analyse(rig.provider, "remote")

    rig.controller.set_audio_analysis.assert_not_awaited()  # type: ignore[attr-defined]
    failure = rig.controller.record_analysis_failure.await_args.kwargs  # type: ignore[attr-defined]
    assert (failure["item_id"], failure["aa_provider_domain"]) == ("secret-item-remote", DOMAIN)
    assert (failure["reason"], failure["retry_at"]) == ("no beat found", retry_at)


async def test_stuck_worker_is_dropped_by_the_hang_guard(rig: _Rig) -> None:
    """A worker that takes no audio holds up its own session only, until the hang guard ends it."""
    worker = await rig.connect_idle()
    send = AnalysisLink.send
    # the task that waits on the send the worker never takes
    stuck: asyncio.Future[asyncio.Task[Any] | None] = asyncio.get_running_loop().create_future()
    # the guard time of every chunk whose hand-over waited on that send
    ran_out: list[float] = []

    async def _never_taken(
        link: AnalysisLink, kind: MessageType, payload: dict[str, Any] | bytes = b""
    ) -> None:
        if kind is MessageType.AUDIO:
            if not stuck.done():
                stuck.set_result(asyncio.current_task())
            await asyncio.Event().wait()
        await send(link, kind, payload)

    class _Asyncio:
        """The asyncio of the controller, with a hang guard that runs out on the stuck send."""

        def __getattr__(self, name: str) -> Any:
            return getattr(asyncio, name)

        async def wait_for(self, awaitable: Awaitable[None], timeout: float) -> None:
            feed = asyncio.ensure_future(awaitable)
            either: list[asyncio.Future[Any]] = [feed, stuck]
            await asyncio.wait(either, return_when=asyncio.FIRST_COMPLETED)
            if not (stuck.done() and stuck.result() is feed):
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

    assert ran_out == [CHUNK_HANG_GUARD_SECONDS]
    assert worker.ended is not None
    assert [kind for kind, _ in worker.received] == [MessageType.START]
    await _until(lambda: streamdetails.uri not in rig.provider._sessions)
    rig.controller.set_audio_analysis.assert_not_awaited()  # type: ignore[attr-defined]
    rig.controller.record_analysis_failure.assert_not_awaited()  # type: ignore[attr-defined]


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

    assert not await connection.send_audio(b"")
    await worker.task
    assert worker.ended is not None
    assert rig.pool.workers == []
    assert rig.config.data["core/streams/analysis_workers"] == []
    with pytest.raises(AnalysisLinkError):
        await rig.connect()


async def test_route_of_workers_opens_with_the_streams_controller() -> None:
    """The streams controller opens the route of analysis workers when it starts."""
    streams = MagicMock()
    streams._audio_analysis.setup_database = AsyncMock()

    await StreamsController.post_setup(streams)

    streams._audio_analysis.worker_pool.setup.assert_called_once_with()
