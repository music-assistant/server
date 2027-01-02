"""The analysis workers that are paired with this server, and the links they keep open."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from aiohttp import web
from music_assistant_models.errors import InvalidDataError

from music_assistant.constants import CONF_CORE, MASS_LOGGER_NAME
from music_assistant.controllers.streams.analysis_link import (
    LINK_ANSWER_SECONDS,
    LINK_HEARTBEAT_SECONDS,
    LINK_KEY_SIZE,
    LINK_PATH,
    MAX_FRAME_SIZE,
    AnalysisLink,
    AnalysisLinkError,
    MessageType,
    message_fields,
)
from music_assistant.controllers.streams.analysis_pairing import PairRequests
from music_assistant.models.audio_analysis import AudioAnalysisData, AudioAnalysisError
from music_assistant.models.audio_analysis_provider import AnalysisAudio

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Mapping

    from music_assistant_models.media_items import AudioFormat

    from music_assistant.mass import MusicAssistant

    # Runs a blocking function off the event loop, as a provider does for its analysis work.
    type _Offload = Callable[..., Awaitable[Any]]
    # What a provider gets for a session: its result, the error of the worker or nothing.
    type _Answer = AudioAnalysisData | AudioAnalysisError | None

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.audio_analysis.workers")

# The paired workers, stored next to the config values of the streams controller.
_WORKERS_CONFIG_KEY: Final = f"{CONF_CORE}/streams/analysis_workers"
# Seconds a worker without a link still counts as connected: it opens a new link after every
# track, and one that dropped is opened again.
WORKER_GONE_SECONDS: Final = 10.0


@dataclass(frozen=True)
class PairedWorker:
    """An analysis worker that is paired with this server."""

    id: str
    name: str
    # what the worker proves it holds when it opens a link
    key: bytes = field(repr=False)
    # Unix time
    paired_at: int


class WorkerConnection:
    """
    A link that a paired worker keeps open, and the server end of the session it carries.

    A session is the analysis of one track by every provider that joins it before its audio
    starts. Nothing of the track is sent but its analysis audio and what join() takes.
    """

    def __init__(self, mass: MusicAssistant, worker: PairedWorker, link: AnalysisLink) -> None:
        """
        Initialize the connection of a link whose worker said hello.

        :param mass: The MusicAssistant instance.
        :param worker: The worker that opened the link.
        :param link: The link.
        """
        self.worker = worker
        # the analysis_version per provider domain the worker runs
        self.providers = link.providers
        # the session that took this link, None while it is idle; a link is used once
        self.session_id: str | None = None
        self._mass = mass
        self._link = link
        self._audio: AnalysisAudio | None = None
        self._duration: float | None = None
        # per provider of the session: its settings, the chunks it fed and its answer
        # (None when it left, has no result or the link ended)
        self._settings: dict[str, dict[str, Any]] = {}
        self._fed: dict[str, int] = {}
        self._answers: dict[str, asyncio.Future[_Answer]] = {}
        # the providers of the start message whose answer the worker still owes
        self._owed: set[str] = set()
        # keeps the stream in order: its start, each chunk once, its end
        self._lock = asyncio.Lock()
        self._chunks_sent = 0
        # ends the wait for the answers, set once the end of the audio is sent
        self._answers_due: asyncio.TimerHandle | None = None
        self._started = False
        self._ended = False
        self._closed = False

    @property
    def joined(self) -> bool:
        """Return whether a provider joined the session of this link."""
        return bool(self._answers)

    @property
    def started(self) -> bool:
        """Return whether the start message is sent, after which no provider can join."""
        return self._started

    @property
    def closed(self) -> bool:
        """Return whether the link has ended."""
        return self._closed

    def join(
        self,
        domain: str,
        settings: dict[str, Any],
        stream_format: AudioFormat,
        duration: float | None,
    ) -> None:
        """
        Add a provider to the session, which is possible until its start message is sent.

        :param domain: Domain of the provider.
        :param settings: The provider's settings that change the result.
        :param stream_format: PCM format of the stream that is fed.
        :param duration: Duration of the audio in seconds, if known.
        """
        if self._audio is None:
            self._audio = AnalysisAudio(stream_format)
            self._duration = duration
        self._settings[domain] = settings
        self._fed[domain] = 0
        self._answers[domain] = asyncio.get_running_loop().create_future()

    async def feed(self, domain: str, pcm_chunk: bytes, offload: _Offload) -> bool:
        """
        Take the next chunk of the stream from a provider of the session.

        Every provider feeds every chunk; the worker gets it once, as analysis audio. Returns
        once the worker has room for it, so a slow worker slows down the session. Returns
        False when the provider has its answer or the link has ended.

        :param domain: Domain of the provider that feeds.
        :param pcm_chunk: PCM of the stream, in the format given to join().
        :param offload: Runs a blocking function off the event loop.
        """
        answer = self._answers[domain]
        # the providers are fed the same chunks in the same order, so the count names the chunk
        index = self._fed[domain]
        self._fed[domain] = index + 1
        async with self._lock:
            if index == self._chunks_sent and not (self._ended or self._closed):
                await self._send_in_order(self._send_chunk(pcm_chunk, offload))
        return not answer.done()

    async def result(self, domain: str, offload: _Offload) -> AudioAnalysisData | None:
        """
        Return the result of a provider, after telling the worker that the audio is complete.

        Returns None when the worker has no result for it or the link has ended.

        :param domain: Domain of the provider.
        :param offload: Runs a blocking function off the event loop.
        :raises AudioAnalysisError: When the worker reports that the analysis failed.
        """
        answer = self._answers[domain]
        async with self._lock:
            # a provider that has its answer early leaves the audio going for the others
            if not (answer.done() or self._ended or self._closed):
                await self._send_in_order(self._send_end(offload))
        outcome = await answer
        if isinstance(outcome, AudioAnalysisError):
            raise outcome
        return outcome

    def leave(self, domain: str) -> None:
        """
        Take a provider out of the session; the link closes when no provider waits any more.

        :param domain: Domain of the provider.
        """
        if not self._started:
            self._settings.pop(domain, None)
        if not self._answers[domain].done():
            self._answers[domain].set_result(None)
        if all(answer.done() for answer in self._answers.values()):
            self.close()

    def close(self) -> None:
        """Close the link, which cancels its session on the worker."""
        self._end()
        self._mass.create_task(self._link.close())

    async def run(self) -> None:
        """
        Read the link until its session is done or the link ends.

        :raises AnalysisLinkError: When the link ends before every provider has its answer.
        """
        try:
            while True:
                answer = await self._read_answer(*await self._link.receive())
                if answer is None:
                    LOGGER.warning(
                        "Closing a link of analysis worker %s: it sent a message that is no "
                        "answer of its session",
                        self.worker.name,
                    )
                    return
                domain, outcome = answer
                self._owed.discard(domain)
                # dropped for a provider that left
                if not self._answers[domain].done():
                    self._answers[domain].set_result(outcome)
                if all(answer.done() for answer in self._answers.values()):
                    return
        finally:
            self._end()

    async def _read_answer(self, kind: MessageType, body: bytes) -> tuple[str, _Answer] | None:
        """Return the provider and the answer of a message, None when it is no owed answer."""
        try:
            domain, outcome = await asyncio.to_thread(_parse_answer, kind, body)
        except AnalysisLinkError, LookupError, TypeError, ValueError, OverflowError:
            return None
        # nothing is owed before the start message: a worker cannot ask for anything
        return (domain, outcome) if domain in self._owed else None

    async def _send_in_order(self, part: Coroutine[Any, Any, None]) -> None:
        """Send the next part of the stream; a part that is not sent whole ends the link."""
        try:
            await part
        except AnalysisLinkError:
            self.close()
        except BaseException:
            # the stream now misses audio or holds half a message
            self.close()
            raise

    async def _send_chunk(self, pcm_chunk: bytes, offload: _Offload) -> None:
        """Send a chunk of the stream as analysis audio."""
        assert self._audio is not None  # for type checking
        await self._send_audio(await offload(self._audio.convert, pcm_chunk))
        self._chunks_sent += 1

    async def _send_end(self, offload: _Offload) -> None:
        """Send the analysis audio that is still held back, then the end of the audio."""
        assert self._audio is not None  # for type checking
        loop = self._mass.loop
        # when the worker must have taken the end and have answered; a chunk of the stream
        # is a second of audio
        due = loop.time() + max(LINK_ANSWER_SECONDS, self._chunks_sent)
        try:
            async with asyncio.timeout_at(due):
                await self._send_audio(await offload(self._audio.flush))
                await self._link.send(MessageType.END)
        except TimeoutError:
            self._close_unanswered()
            return
        self._ended = True
        # the last answer can come in while the end is sent, which ends the link
        if not self._closed:
            self._answers_due = loop.call_at(due, self._close_unanswered)

    async def _send_audio(self, chunks: list[bytes]) -> None:
        """Send chunks of analysis audio, after the start message when they are the first."""
        assert self._audio is not None  # for type checking
        if not self._started:
            self._started = True
            self._owed = set(self._settings)
            await self._link.send(
                MessageType.START,
                {
                    "sample_rate": self._audio.audio_format.sample_rate,
                    "duration": self._duration,
                    "providers": self._settings,
                },
            )
        for chunk in chunks:
            await self._link.send(MessageType.AUDIO, chunk)

    def _close_unanswered(self) -> None:
        """Close the link of a worker that did not answer the end of the audio in time."""
        LOGGER.warning(
            "Closing a link of analysis worker %s: it did not answer the end of the audio in time",
            self.worker.name,
        )
        self.close()

    def _end(self) -> None:
        """Mark the link as ended: a provider without an answer gets none."""
        self._closed = True
        if self._answers_due is not None:
            self._answers_due.cancel()
        for answer in self._answers.values():
            if not answer.done():
                answer.set_result(None)


class AnalysisWorkerPool:
    """The paired analysis workers and their open links, handed out one per session."""

    def __init__(
        self, mass: MusicAssistant, on_provider_gained: Callable[[], None] | None = None
    ) -> None:
        """
        Initialize the pool.

        :param mass: The MusicAssistant instance.
        :param on_provider_gained: Called when the connected workers start to run a provider
            that none of them ran.
        """
        self.mass = mass
        # the workers that ask to be paired: an approval calls add_worker()
        self.pair_requests = PairRequests(mass, self)
        self._workers: dict[str, PairedWorker] = {}
        self._connections: list[WorkerConnection] = []
        self._on_provider_gained = on_provider_gained
        # per id of a connected worker: the analysis_version per provider domain it runs
        self._connected: dict[str, dict[str, int]] = {}
        # set when a link became free or a worker is gone, for who waits in reserve()
        self._links_changed = asyncio.Event()
        self._unregister_route: Callable[[], None] | None = None

    def setup(self) -> None:
        """Load the paired workers and open the routes their links and pair requests come in on."""
        self._workers = self._load_workers()
        # no sign-in on this route: a link proves in its handshake that it holds a worker's key
        self._unregister_route = self.mass.webserver.register_dynamic_route(
            LINK_PATH, self._handle_link, "GET"
        )
        self.pair_requests.setup()

    def close(self) -> None:
        """Close the routes, every link and every pair request."""
        if self._unregister_route is not None:
            self._unregister_route()
            self._unregister_route = None
        self.pair_requests.close()
        for connection in list(self._connections):
            connection.close()

    @property
    def workers(self) -> list[PairedWorker]:
        """Return the paired workers."""
        return list(self._workers.values())

    def add_worker(self, worker_id: str, name: str) -> PairedWorker:
        """
        Pair a worker, returning its record with the new key it opens its links with.

        An id that is paired already gets a new key and loses its open links.

        :param worker_id: The id the worker chose for itself.
        :param name: The name of the worker to show to the user.
        """
        worker = PairedWorker(worker_id, name, secrets.token_bytes(LINK_KEY_SIZE), int(time.time()))
        for connection in self.connections_of(worker_id):
            connection.close()
        self._workers[worker_id] = worker
        self._store_workers()
        return worker

    def remove_worker(self, worker_id: str) -> None:
        """
        Unpair a worker and close its links.

        :param worker_id: The id of the worker.
        """
        if self._workers.pop(worker_id, None) is None:
            return
        self._store_workers()
        for connection in self.connections_of(worker_id):
            connection.close()

    def connections_of(self, worker_id: str) -> list[WorkerConnection]:
        """
        Return the open links of a worker, idle and in use.

        :param worker_id: The id of the worker.
        """
        return [conn for conn in self._connections if conn.worker.id == worker_id]

    def take(self, session_id: str, domain: str, analysis_version: int) -> WorkerConnection | None:
        """
        Return the link a provider joins for a session, None when no worker takes it.

        The providers of a session share one link, until its start message is sent. A worker
        is used for a provider only when it runs it at the same analysis_version.

        :param session_id: The analysis session ID.
        :param domain: Domain of the provider.
        :param analysis_version: The analysis_version of the provider on this server.
        """
        joinable = [conn for conn in self._connections if not (conn.started or conn.closed)]
        for connection in joinable:
            if connection.session_id == session_id:
                # a track is on one worker: what that worker does not run gets no link
                runs_it = connection.providers.get(domain) == analysis_version
                return connection if runs_it else None
        for connection in joinable:
            if connection.session_id is None and (
                connection.providers.get(domain) == analysis_version
            ):
                connection.session_id = session_id
                return connection
        return None

    def runs(self, domain: str, analysis_version: int) -> bool:
        """
        Return whether a connected worker runs a provider at the given analysis_version.

        A worker is connected from its first link until it has had no link for
        WORKER_GONE_SECONDS.

        :param domain: Domain of the provider.
        :param analysis_version: The analysis_version of the provider on this server.
        """
        return any(
            providers.get(domain) == analysis_version for providers in self._connected.values()
        )

    async def reserve(
        self, session_id: str, providers: Mapping[str, int]
    ) -> WorkerConnection | None:
        """
        Return a link that is kept for a session, waiting until one is free.

        The providers of the session get the link from take(). Returns None when no connected
        worker runs any of the providers. A link that no provider joins goes back with release().

        :param session_id: The analysis session ID.
        :param providers: The analysis_version per domain of the providers of the session.
        """
        while any(self.runs(domain, version) for domain, version in providers.items()):
            for domain, version in providers.items():
                if (connection := self.take(session_id, domain, version)) is not None:
                    return connection
            await self._links_changed.wait()
        return None

    def release(self, connection: WorkerConnection) -> None:
        """
        Free a link from reserve() that no provider joined, for another session.

        :param connection: The link.
        """
        if not (connection.joined or connection.closed):
            connection.session_id = None
            self._wake_waiters()

    async def _handle_link(self, request: web.Request) -> web.WebSocketResponse:
        """Serve the link a worker opens: its handshake, then its one session."""
        websocket = web.WebSocketResponse(
            heartbeat=LINK_HEARTBEAT_SECONDS, max_msg_size=MAX_FRAME_SIZE
        )
        await websocket.prepare(request)
        # the record the handshake takes the key from
        paired: PairedWorker | None = None

        def _key_of(worker_id: str) -> bytes | None:
            nonlocal paired
            paired = self._workers.get(worker_id)
            return paired.key if paired else None

        try:
            link = await AnalysisLink.accept(websocket, _key_of)
            # not for a worker that was unpaired or paired again while its link opened
            if paired is not None and self._workers.get(paired.id) is paired:
                connection = WorkerConnection(self.mass, paired, link)
                self._connections.append(connection)
                LOGGER.debug("Analysis worker %s opened a link", paired.name)
                self._link_opened(connection)
                try:
                    await connection.run()
                finally:
                    self._connections.remove(connection)
                    if not self.connections_of(paired.id):
                        self.mass.call_later(
                            WORKER_GONE_SECONDS,
                            self._worker_gone,
                            paired.id,
                            task_id=_gone_timer_id(paired.id),
                        )
        except AnalysisLinkError as err:
            LOGGER.debug("Link of an analysis worker at %s ended: %s", request.remote, err)
        finally:
            await websocket.close()
        return websocket

    def _link_opened(self, connection: WorkerConnection) -> None:
        """Take in the link a worker opened: it is connected, and runs what this link says."""
        worker_id = connection.worker.id
        self.mass.cancel_timer(_gone_timer_id(worker_id))
        # a worker says hello again with every provider it has loaded since
        runs_more = not all(
            self.runs(domain, version) for domain, version in connection.providers.items()
        )
        self._connected[worker_id] = connection.providers
        self._wake_waiters()
        if runs_more and self._on_provider_gained is not None:
            self._on_provider_gained()

    def _worker_gone(self, worker_id: str) -> None:
        """Take a worker that opened no new link in time as no longer connected."""
        self._connected.pop(worker_id, None)
        self._wake_waiters()

    def _wake_waiters(self) -> None:
        """Let who waits in reserve() look again."""
        self._links_changed.set()
        self._links_changed = asyncio.Event()

    def _load_workers(self) -> dict[str, PairedWorker]:
        """Read the paired workers from the config; a record that cannot be read is skipped."""
        workers: dict[str, PairedWorker] = {}
        stored = self.mass.config.get(_WORKERS_CONFIG_KEY)
        for record in stored if isinstance(stored, list) else ():
            try:
                key = bytes.fromhex(self.mass.config.decrypt_string(record["key"]))
                worker = PairedWorker(
                    str(record["id"]), str(record["name"]), key, int(record["paired_at"])
                )
            except InvalidDataError, LookupError, TypeError, ValueError:
                LOGGER.warning("Skipping a paired analysis worker whose record cannot be read")
                continue
            workers[worker.id] = worker
        return workers

    def _store_workers(self) -> None:
        """Write the paired workers to the config, their keys encrypted."""
        config = self.mass.config
        # the records live next to the config values, so the block must parse as a CoreConfig
        config.ensure_core_config_base("streams")
        config.set(
            _WORKERS_CONFIG_KEY,
            [
                {
                    "id": worker.id,
                    "name": worker.name,
                    "key": config.encrypt_string(worker.key.hex()),
                    "paired_at": worker.paired_at,
                }
                for worker in self._workers.values()
            ],
            # without the delay of a config change, in which a crash would lose a pairing or
            # bring back a worker that was unpaired
            immediate=True,
        )


def _gone_timer_id(worker_id: str) -> str:
    """Return the id of the timer after which a worker without a link is gone."""
    return f"analysis_worker_gone_{worker_id}"


def _parse_answer(kind: MessageType, body: bytes) -> tuple[str, _Answer]:
    """Return the provider domain and the result or error a worker answered with."""
    if kind not in (MessageType.RESULT, MessageType.ERROR):
        raise ValueError(f"unexpected {kind.name} message")
    fields = message_fields(body)
    domain = str(fields["provider"])
    if kind is MessageType.RESULT:
        analysis = fields["analysis"]
        return domain, None if analysis is None else AudioAnalysisData.from_dict(analysis)
    retry_at = fields.get("retry_at")
    return domain, AudioAnalysisError(
        str(fields["reason"]),
        None if retry_at is None else datetime.fromtimestamp(retry_at, UTC),
    )
