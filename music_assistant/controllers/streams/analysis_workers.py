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
    LINK_HEARTBEAT_SECONDS,
    LINK_KEY_SIZE,
    LINK_PATH,
    MAX_FRAME_SIZE,
    AnalysisLink,
    AnalysisLinkError,
    MessageType,
    message_fields,
)
from music_assistant.models.audio_analysis import AudioAnalysisData, AudioAnalysisError

if TYPE_CHECKING:
    from collections.abc import Callable

    from music_assistant.mass import MusicAssistant

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.audio_analysis.workers")

# The paired workers, stored next to the config values of the streams controller.
_WORKERS_CONFIG_KEY: Final = f"{CONF_CORE}/streams/analysis_workers"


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
    A link that a paired worker keeps open, and the server end of the one session it carries.

    Nothing of the track is sent but what start() and send_audio() take.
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
        # whether a session took this link; a link is used once
        self.in_use = False
        self._mass = mass
        self._link = link
        # the answer of the worker, None when the link ends without one
        self._answer: asyncio.Future[tuple[MessageType, bytes] | None] = (
            asyncio.get_running_loop().create_future()
        )

    async def start(
        self, provider: str, sample_rate: int, duration: float | None, settings: dict[str, Any]
    ) -> bool:
        """
        Start the session on the worker, returning whether the worker still takes it.

        :param provider: Domain of the provider that analyses.
        :param sample_rate: Sample rate of the analysis audio that follows.
        :param duration: Duration of the audio in seconds, if known.
        :param settings: The provider's settings that change the result.
        """
        return await self._send(
            MessageType.START,
            {
                "provider": provider,
                "sample_rate": sample_rate,
                "duration": duration,
                "settings": settings,
            },
        )

    async def send_audio(self, chunk: bytes) -> bool:
        """
        Send a chunk of analysis audio, returning whether the worker still takes audio.

        Returns once the worker has room for it, so a slow worker slows down its sender.

        :param chunk: Mono 32-bit float PCM at the sample rate given to start().
        """
        return await self._send(MessageType.AUDIO, chunk)

    async def result(self) -> AudioAnalysisData | None:
        """
        Tell the worker that the audio is complete and return its result.

        Returns None when the worker has no result or its link is lost.

        :raises AudioAnalysisError: When the worker reports that the analysis failed.
        """
        await self._send(MessageType.END)
        if (answer := await self._answer) is None:
            return None
        try:
            return await asyncio.to_thread(_read_answer, *answer)
        except (AnalysisLinkError, LookupError, TypeError, ValueError, OverflowError) as err:
            LOGGER.warning("Worker %s sent an answer that is not valid: %s", self.worker.name, err)
            return None

    def close(self) -> None:
        """Close the link, which cancels its session on the worker."""
        self._set_answer(None)
        self._mass.create_task(self._link.close())

    async def run(self) -> None:
        """
        Read the link until its session ends: by the worker's answer or by the end of the link.

        :raises AnalysisLinkError: When the link ends without an answer.
        """
        try:
            # a worker only ever answers its session: whatever it sends ends its link
            self._set_answer(await self._link.receive())
        finally:
            self._set_answer(None)

    def _set_answer(self, answer: tuple[MessageType, bytes] | None) -> None:
        """Set what ended the session, None for the end of the link: the first call counts."""
        if not self._answer.done():
            self._answer.set_result(answer)

    async def _send(self, kind: MessageType, payload: dict[str, Any] | bytes = b"") -> bool:
        """Send a message, returning False when the session has ended or the link is lost."""
        if self._answer.done():
            return False
        try:
            await self._link.send(kind, payload)
        except AnalysisLinkError:
            return False
        return True


class AnalysisWorkerPool:
    """The paired analysis workers and their open links, handed out one per session."""

    def __init__(self, mass: MusicAssistant) -> None:
        """
        Initialize the pool.

        :param mass: The MusicAssistant instance.
        """
        self.mass = mass
        self._workers: dict[str, PairedWorker] = {}
        self._connections: list[WorkerConnection] = []
        self._unregister_route: Callable[[], None] | None = None

    def setup(self) -> None:
        """Load the paired workers and open the route their links come in on."""
        self._workers = self._load_workers()
        # no sign-in on this route: a link proves in its handshake that it holds a worker's key
        self._unregister_route = self.mass.webserver.register_dynamic_route(
            LINK_PATH, self._handle_link, "GET"
        )

    def close(self) -> None:
        """Close the route and every link."""
        if self._unregister_route is not None:
            self._unregister_route()
            self._unregister_route = None
        for connection in list(self._connections):
            connection.close()

    @property
    def workers(self) -> list[PairedWorker]:
        """Return the paired workers."""
        return list(self._workers.values())

    def add_worker(self, worker_id: str, name: str) -> PairedWorker:
        """
        Pair a worker, returning its record with the new key it opens its links with.

        :param worker_id: The id the worker chose for itself.
        :param name: The name of the worker to show to the user.
        """
        worker = PairedWorker(worker_id, name, secrets.token_bytes(LINK_KEY_SIZE), int(time.time()))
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

    def take(self, domain: str, analysis_version: int) -> WorkerConnection | None:
        """
        Return an idle link for a session of a provider, None when no worker has one.

        A worker is used for a provider only when it runs it at the same analysis_version.

        :param domain: Domain of the provider.
        :param analysis_version: The analysis_version of the provider on this server.
        """
        for connection in self._connections:
            if not connection.in_use and connection.providers.get(domain) == analysis_version:
                connection.in_use = True
                return connection
        return None

    async def _handle_link(self, request: web.Request) -> web.WebSocketResponse:
        """Serve the link a worker opens: its handshake, then its one session."""
        websocket = web.WebSocketResponse(
            heartbeat=LINK_HEARTBEAT_SECONDS, max_msg_size=MAX_FRAME_SIZE
        )
        await websocket.prepare(request)
        try:
            link = await AnalysisLink.accept(websocket, self._key_of)
            # None for a worker that was unpaired while its link opened
            if (worker := self._workers.get(link.worker_id)) is not None:
                connection = WorkerConnection(self.mass, worker, link)
                self._connections.append(connection)
                LOGGER.debug("Analysis worker %s opened a link", worker.name)
                try:
                    await connection.run()
                finally:
                    self._connections.remove(connection)
        except AnalysisLinkError as err:
            LOGGER.debug("Link of an analysis worker at %s ended: %s", request.remote, err)
        finally:
            await websocket.close()
        return websocket

    def _key_of(self, worker_id: str) -> bytes | None:
        """Return the key of a paired worker, None for an unknown id."""
        worker = self._workers.get(worker_id)
        return worker.key if worker else None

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
        )


def _read_answer(kind: MessageType, body: bytes) -> AudioAnalysisData | None:
    """Return the result a worker answered with, raising the error it reported instead."""
    if kind is MessageType.RESULT:
        analysis = message_fields(body)["analysis"]
        return None if analysis is None else AudioAnalysisData.from_dict(analysis)
    if kind is MessageType.ERROR:
        fields = message_fields(body)
        retry_at = fields.get("retry_at")
        raise AudioAnalysisError(
            str(fields["reason"]),
            None if retry_at is None else datetime.fromtimestamp(retry_at, UTC),
        )
    raise ValueError(f"unexpected {kind.name} message")
