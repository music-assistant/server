"""
The worker's end of the analysis links: what a Music Assistant runs as an analysis worker.

An analysis worker only analyses audio for the server it is paired with. AnalysisWorker
loads the analysis providers this machine can run, sends the pair request that pairs it with
a server, keeps links open to that server and runs the session each link carries. The README
of this package describes the link and what a worker gets.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
from contextlib import suppress
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.enums import ContentType, ProviderType
from music_assistant_models.errors import (
    ActionUnavailable,
    InvalidDataError,
    UnsupportedSystemError,
)
from music_assistant_models.media_items import AudioFormat

from music_assistant.constants import MASS_LOGGER_NAME
from music_assistant.controllers.streams.analysis_link import (
    CLOSE_NOT_PAIRED,
    CLOSE_PAIRING_EXPIRED,
    CLOSE_PAIRING_REJECTED,
    CLOSE_UNSUPPORTED_PROTOCOL,
    AnalysisLink,
    AnalysisLinkError,
    MessageType,
    PairRequest,
    message_fields,
)
from music_assistant.controllers.streams.analysis_worker_servers import (
    FoundServer,
    ServerFinder,
    ServerNotFoundError,
    server_at,
)
from music_assistant.controllers.streams.audio_analysis import MODEL_IDLE_UNLOAD_SECONDS
from music_assistant.helpers.aiohttp_client import create_clientsession
from music_assistant.mass import PROVIDER_RETRY_DELAYS
from music_assistant.models.audio_analysis import AudioAnalysisError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Coroutine

    from aiohttp import ClientSession

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.audio_analysis import AudioAnalysisData
    from music_assistant.models.audio_analysis_provider import AudioAnalysisProvider

    # the audio of a session as one provider gets it: its chunks, then None at the end
    type _AudioQueue = asyncio.Queue[bytes | None]

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.analysis_worker")

# Most tracks a worker analyses at once, whatever its core count: a provider holds the
# features of a whole track in memory until its result is made.
MAX_SESSIONS: Final = 4
# Chunks of audio, of at most a second each, that wait for a provider before the link is read
# no further. A bound, as a track of hours for a provider without a duration limit would fill
# the memory. Ten minutes (at most 115 MB a session), so that a normal track never holds up
# the read and the worker answers pings while a provider loads its models or waits for a slot.
_CHUNKS_AHEAD: Final = 600
# Seconds before a link is opened again after one failed: doubled for every failure in a
# row, up to the maximum.
_RETRY_SECONDS_MIN: Final = 1.0
_RETRY_SECONDS_MAX: Final = 60.0
# The pairing, in the settings of the worker.
_PAIRING_CONFIG_KEY: Final = "analysis_worker_pairing"
_IDLE_UNLOAD_TIMER_ID: Final = "analysis_worker_unload_idle_models"


@dataclass(frozen=True)
class ServerPairing:
    """The server an analysis worker is paired with, as the approval of a pair request gave it."""

    server_id: str
    # the base URL of the web port of the server
    server_url: str
    # the id this worker is paired under
    worker_id: str
    # what this worker proves it holds when it opens a link
    key: bytes = field(repr=False)


class PairState(StrEnum):
    """Where a pair request of an analysis worker stands."""

    WAITING = "waiting"
    APPROVED = "approved"
    REFUSED = "refused"
    EXPIRED = "expired"
    FAILED = "failed"


@dataclass
class PairAttempt:
    """The pair request an analysis worker sent last."""

    # the address of the server, as it was given
    address: str
    state: PairState = PairState.WAITING
    # the server at that address, once it answered
    server: FoundServer | None = None
    # the six digits the settings of the server show too, once the request is open
    code: str | None = None
    # why the request failed
    reason: str | None = None


# the state of a pair request by the close code the server ends it with
_PAIR_STATE_OF_CLOSE: Final[dict[int | None, PairState]] = {
    CLOSE_PAIRING_REJECTED: PairState.REFUSED,
    CLOSE_PAIRING_EXPIRED: PairState.EXPIRED,
}


class AnalysisWorker:
    """
    The analysis worker this Music Assistant runs as.

    It keeps as many links open as it analyses tracks at once. A link waits at the server for
    a track, carries its session and is then replaced by a new one.
    """

    def __init__(self, mass: MusicAssistant) -> None:
        """
        Initialize the worker.

        :param mass: The MusicAssistant instance.
        """
        self.mass = mass
        self._pairing: ServerPairing | None = None
        self._providers: dict[str, AudioAnalysisProvider] = {}
        self._max_sessions = _session_count()
        self._http_session: ClientSession | None = None
        # the provider loads and the task that opens the links
        self._tasks: list[asyncio.Task[None]] = []
        # the open links: those that wait for a track and those that run its session
        self._idle_links: set[asyncio.Task[None]] = set()
        self._busy_links: set[asyncio.Task[None]] = set()
        # set when a link may have to be opened
        self._links_wanted = asyncio.Event()
        self._retry_delay = _RETRY_SECONDS_MIN
        # the time on the loop before which no link is opened
        self._retry_at = 0.0
        self._retry_timer: asyncio.TimerHandle | None = None
        # why the last link failed, reset by a link that got a track
        self._link_problem: str | None = None
        self._servers = ServerFinder(mass)
        self._pair_attempt: PairAttempt | None = None
        self._pair_task: asyncio.Task[None] | None = None
        # why each provider that a worker could run does not run here, None while it loads
        self._provider_problems: dict[str, str | None] = {}
        self._tracks_analysed = 0

    async def start(self) -> None:
        """Load the providers this machine can run and open the links of a stored pairing."""
        # a link proves in its handshake who the server is, so its certificate need not
        self._http_session = create_clientsession(self.mass, verify_ssl=False)
        self._pairing = self._load_pairing()
        if self._pairing is None:
            LOGGER.info("This analysis worker is not paired with a server")
        else:
            LOGGER.info("Paired with the server at %s", self._pairing.server_url)
        for manifest in self.mass.get_provider_manifests():
            if manifest.type == ProviderType.AUDIO_ANALYSIS:
                self._provider_problems[manifest.domain] = None
                self._start_task(self._load_provider(manifest.domain), f"load_{manifest.domain}")
        self._servers.start()
        self._start_task(self._keep_links_open(), "links")

    async def close(self) -> None:
        """Close every link, which ends its session, and stop loading providers."""
        tasks = [*self._tasks, *self._idle_links, *self._busy_links]
        if self._pair_task is not None:
            tasks.append(self._pair_task)
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._servers.close()
        if self._retry_timer is not None:
            self._retry_timer.cancel()
        self.mass.cancel_timer(_IDLE_UNLOAD_TIMER_ID)
        if self._http_session is not None:
            await self._http_session.close()

    @property
    def pairing(self) -> ServerPairing | None:
        """Return the server this worker is paired with, None when it is not paired."""
        return self._pairing

    @property
    def providers(self) -> dict[str, int]:
        """Return the analysis_version per domain of the providers this worker runs right now."""
        return {domain: prov.analysis_version for domain, prov in self._providers.items()}

    @property
    def provider_problems(self) -> dict[str, str | None]:
        """
        Return why each provider that a worker could run does not run here.

        The reason per domain, None for a provider that still loads.
        """
        return dict(self._provider_problems)

    @property
    def connected(self) -> bool:
        """Return whether this worker has a link to its server."""
        return bool(self._idle_links or self._busy_links)

    @property
    def link_problem(self) -> str | None:
        """Return why this worker has no link to the server, None while it has one."""
        return None if self.connected else self._link_problem

    @property
    def tracks_in_progress(self) -> int:
        """Return how many tracks this worker analyses right now."""
        return len(self._busy_links)

    @property
    def tracks_analysed(self) -> int:
        """Return how many tracks this worker analysed since it started."""
        return self._tracks_analysed

    @property
    def servers(self) -> list[FoundServer]:
        """Return the servers on the network of this machine, by name."""
        return self._servers.servers

    @property
    def pair_attempt(self) -> PairAttempt | None:
        """Return the pair request this worker sent last, None when it sent none."""
        return self._pair_attempt

    @property
    def can_pair(self) -> bool:
        """Return whether this worker may send a pair request now."""
        attempt = self._pair_attempt
        if attempt is not None and attempt.state is PairState.WAITING:
            return False
        # a worker with a link is unpaired in the settings of its server, while a server
        # that is gone for good must not keep its worker
        return self._pairing is None or self.link_problem is not None

    async def request_pairing(self, address: str, name: str) -> None:
        """
        Send a pair request to a server, where it waits for its approval.

        Returns once the request is open or has failed, which pair_attempt tells. An
        approved request pairs this worker with the server.

        :param address: The URL of the server, or its host with or without a port.
        :param name: The name of this worker to show in the settings of the server.
        :raises ActionUnavailable: When this worker may not send a pair request now.
        """
        if not self.can_pair:
            raise ActionUnavailable("This analysis worker can not send a pair request now")
        assert self._http_session is not None  # for type checking
        attempt = self._pair_attempt = PairAttempt(address)
        try:
            # a pair request only goes to what answers as a Music Assistant server
            attempt.server = await server_at(self._http_session, address)
            request = await PairRequest.open(self._http_session, attempt.server.url, name)
        except (ServerNotFoundError, AnalysisLinkError) as err:
            attempt.state, attempt.reason = PairState.FAILED, str(err)
            LOGGER.warning("The pair request to %s failed: %s", address, _with_cause(err))
            return
        if self._pair_attempt is not attempt:
            # cancelled while it was opened
            await request.close()
            return
        attempt.code = request.code
        self._pair_task = self.mass.create_task(
            self._await_approval(attempt, request), task_name="analysis_worker_pair_request"
        )

    def cancel_pair_request(self) -> None:
        """Take back the pair request that waits for its approval, if there is one."""
        attempt = self._pair_attempt
        if attempt is None or attempt.state is not PairState.WAITING:
            return
        self._pair_attempt = None
        if self._pair_task is not None:
            # which closes the request at the server
            self._pair_task.cancel()

    def store_pairing(self, pairing: ServerPairing) -> None:
        """
        Pair this worker with a server and open its links to it.

        An earlier pairing is replaced and its links are closed.

        :param pairing: What the approval of a pair request gave this worker.
        """
        self._save_pairing(pairing)
        self._use_pairing(pairing)

    def drop_pairing(self) -> None:
        """Forget the server this worker is paired with and close its links."""
        self.mass.config.remove(_PAIRING_CONFIG_KEY)
        # at once: a crash before the save would bring back a key the server refuses
        self.mass.config.save(immediate=True)
        self._use_pairing(None)

    async def _await_approval(self, attempt: PairAttempt, request: PairRequest) -> None:
        """Wait until the server ends a pair request, and pair with it when it approved."""
        assert attempt.server is not None  # for type checking
        try:
            key, server_id = await request.outcome()
        except AnalysisLinkError as err:
            attempt.state = _PAIR_STATE_OF_CLOSE.get(err.close_code, PairState.FAILED)
            attempt.reason = str(err)
            LOGGER.info("The pair request to %s ended: %s", attempt.server.url, err)
            return
        attempt.state = PairState.APPROVED
        LOGGER.info("The server at %s approved the pair request", attempt.server.url)
        self.store_pairing(ServerPairing(server_id, attempt.server.url, request.worker_id, key))

    def _save_pairing(self, pairing: ServerPairing) -> None:
        """Write a pairing to the settings."""
        config = self.mass.config
        config.set(
            _PAIRING_CONFIG_KEY,
            {
                "server_id": pairing.server_id,
                "server_url": pairing.server_url,
                "worker_id": pairing.worker_id,
                "key": config.encrypt_string(pairing.key.hex()),
            },
            # without the delay of a config change, in which a crash would lose the pairing
            immediate=True,
        )

    def _use_pairing(self, pairing: ServerPairing | None) -> None:
        """Go on with another pairing, or with none: the open links are of the last one."""
        self._pairing = pairing
        for task in [*self._idle_links, *self._busy_links]:
            if task is not asyncio.current_task():
                task.cancel()
        self._retry_delay = _RETRY_SECONDS_MIN
        self._retry_at = 0.0
        self._link_problem = None
        self._links_wanted.set()

    def _load_pairing(self) -> ServerPairing | None:
        """Read the pairing from the settings; one that cannot be read counts as none."""
        record = self.mass.config.get(_PAIRING_CONFIG_KEY)
        if record is None:
            return None
        try:
            key = bytes.fromhex(self.mass.config.decrypt_string(record["key"]))
            return ServerPairing(
                str(record["server_id"]), str(record["server_url"]), str(record["worker_id"]), key
            )
        except InvalidDataError, LookupError, TypeError, ValueError:
            LOGGER.warning("The stored pairing of this worker cannot be read: pair it again")
            return None

    def _start_task(self, work: Coroutine[Any, Any, None], name: str) -> None:
        """Run work of the worker in a task that close() ends."""
        self._tasks.append(self.mass.create_task(work, task_name=f"analysis_worker_{name}"))

    async def _load_provider(self, domain: str) -> None:
        """Load a provider, again after a failure, until it runs or proves not to run here."""
        attempt = 0
        while True:
            try:
                provider = await self.mass.load_worker_provider(domain)
            except UnsupportedSystemError as err:
                LOGGER.info("Provider %s does not run on this machine: %s", domain, err)
                self._provider_problems[domain] = str(err)
                return
            except Exception as err:
                # loading is provider code, with an open-ended failure surface
                delay = PROVIDER_RETRY_DELAYS[min(attempt, len(PROVIDER_RETRY_DELAYS) - 1)]
                attempt += 1
                reason = str(err) or type(err).__name__
                self._provider_problems[domain] = f"Could not load, trying again: {reason}"
                LOGGER.warning(
                    "Provider %s failed to load, next try in %s seconds: %s",
                    domain,
                    delay,
                    reason,
                    exc_info=err if LOGGER.isEnabledFor(logging.DEBUG) else None,
                )
                await asyncio.sleep(delay)
                continue
            if provider is None:
                LOGGER.info("Provider %s does not run on this analysis worker", domain)
                # by its design, which is no problem of this machine
                del self._provider_problems[domain]
                return
            LOGGER.info("Loaded provider %s", domain)
            del self._provider_problems[domain]
            self._providers[domain] = provider
            self._models_are_idle()
            # a link that waits for a track said hello without this provider
            for task in self._idle_links:
                task.cancel()
            self._links_wanted.set()
            return

    async def _keep_links_open(self) -> None:
        """Open a link whenever the worker has fewer than it analyses tracks at once."""
        while True:
            self._links_wanted.clear()
            await self._open_links()
            await self._links_wanted.wait()

    async def _open_links(self) -> None:
        """Open the links that are missing, until one fails or has to wait for its retry."""
        assert self._http_session is not None  # for type checking
        loop = self.mass.loop
        while (
            (pairing := self._pairing) is not None
            and (providers := self.providers)
            and len(self._idle_links) + len(self._busy_links) < self._max_sessions
        ):
            if self._retry_at > loop.time():
                if self._retry_timer is not None:
                    self._retry_timer.cancel()
                self._retry_timer = loop.call_at(self._retry_at, self._links_wanted.set)
                return
            try:
                link, server_url = await self._connect(pairing, providers)
            except AnalysisLinkError as err:
                # a failure of a pairing that was replaced meanwhile says nothing about this one
                if self._pairing is pairing:
                    self._link_failed(err)
                continue
            if self._pairing is not pairing or self.providers != providers:
                # what the hello said is out of date already
                await link.close()
                continue
            if server_url != pairing.server_url:
                LOGGER.info("The server moved to %s", server_url)
                self._pairing = replace(pairing, server_url=server_url)
                self._save_pairing(self._pairing)
            self._retry_delay = _RETRY_SECONDS_MIN
            LOGGER.debug("Opened a link to the server")
            # started at once, so that the link counts before the next one is opened
            self.mass.create_task(
                self._run_link(link), task_name="analysis_worker_link", eager_start=True
            )

    async def _connect(
        self, pairing: ServerPairing, providers: dict[str, int]
    ) -> tuple[AnalysisLink, str]:
        """Open a link to the server and return it with the address that answered."""
        assert self._http_session is not None  # for type checking
        hello = (pairing.worker_id, pairing.key, providers)
        try:
            link = await AnalysisLink.connect(self._http_session, pairing.server_url, *hello)
        except AnalysisLinkError as err:
            # a server that is not at its address may announce itself at another one
            moved = self._servers.with_id(pairing.server_id)
            if err.close_code is not None or moved is None or moved.url == pairing.server_url:
                raise
            with suppress(AnalysisLinkError):
                return await AnalysisLink.connect(self._http_session, moved.url, *hello), moved.url
            # only the address this worker was paired at tells why it has no link
            raise
        return link, pairing.server_url

    def _link_failed(self, err: AnalysisLinkError) -> None:
        """Take in why a link could not be opened, or was closed before it got a track."""
        if err.close_code == CLOSE_NOT_PAIRED:
            LOGGER.warning(
                "The server does not know this worker (any more): pair it with the server again"
            )
            self.drop_pairing()
            return
        if (problem := str(err)) != self._link_problem:
            self._link_problem = problem
            LOGGER.warning("No link to the server: %s", _with_cause(err))
        now = self.mass.loop.time()
        if self._retry_at > now:
            # links that end together are one failure
            return
        if err.close_code == CLOSE_UNSUPPORTED_PROTOCOL:
            # an update of either machine solves it, which no retry can hurry
            delay = _RETRY_SECONDS_MAX
        else:
            spread = random.uniform(1.0, 1.25)  # noqa: S311 - retry jitter
            delay = min(self._retry_delay * spread, _RETRY_SECONDS_MAX)
            self._retry_delay = min(self._retry_delay * 2, _RETRY_SECONDS_MAX)
        self._retry_at = now + delay

    async def _run_link(self, link: AnalysisLink) -> None:
        """Wait on a link for its track and run the session; the link is closed afterwards."""
        task = asyncio.current_task()
        assert task is not None  # for type checking
        self._idle_links.add(task)
        try:
            # reading is what answers the pings of the server while the link waits
            audio_format, duration, settings = _read_start(*await link.receive())
            self._idle_links.discard(task)
            self._busy_links.add(task)
            self._link_problem = None
            self.mass.cancel_timer(_IDLE_UNLOAD_TIMER_ID)
            LOGGER.debug("Analysing a track for the server with %s", ", ".join(settings))
            await self._run_session(link, audio_format, duration, settings)
        except AnalysisLinkError as err:
            if task in self._idle_links:
                self._link_failed(err)
            else:
                LOGGER.debug("The link of a track ended: %s", err)
        finally:
            self._idle_links.discard(task)
            if task in self._busy_links:
                self._busy_links.discard(task)
                self._models_are_idle()
            self._links_wanted.set()
            await link.close()

    async def _run_session(
        self,
        link: AnalysisLink,
        audio_format: AudioFormat,
        duration: float | None,
        settings: dict[str, dict[str, Any]],
    ) -> None:
        """Hand the audio of a track to its providers until the link ends, which ends their work."""
        # keeps the frames of two answers apart
        send_lock = asyncio.Lock()
        queues: list[_AudioQueue] = []
        tasks: list[asyncio.Task[bool]] = []
        for domain, values in settings.items():
            queues.append(asyncio.Queue(_CHUNKS_AHEAD))
            answer = self._answer(
                link, send_lock, domain, values, queues[-1], audio_format, duration
            )
            tasks.append(self.mass.create_task(answer, task_name="analysis_worker_session"))
        try:
            ended = False
            while True:
                # reading on after the end of the audio answers the pings while the providers
                # compute; the server closes the link once it has their answers
                kind, body = await link.receive()
                if ended or kind not in (MessageType.AUDIO, MessageType.END):
                    raise AnalysisLinkError(f"Received a {kind.name} message out of place")
                ended = kind is MessageType.END
                for queue in queues:
                    # a full queue holds up the read, which makes the server wait with its
                    # audio; the queue of a provider that is done takes nothing
                    with suppress(asyncio.QueueShutDown):
                        await queue.put(None if ended else body)
        finally:
            for task in tasks:
                task.cancel()
            answers = await asyncio.gather(*tasks, return_exceptions=True)
            if any(answer is True for answer in answers):
                self._tracks_analysed += 1

    async def _answer(
        self,
        link: AnalysisLink,
        send_lock: asyncio.Lock,
        domain: str,
        settings: dict[str, Any],
        queue: _AudioQueue,
        audio_format: AudioFormat,
        duration: float | None,
    ) -> bool:
        """
        Analyse the audio of a session with one provider and send its result or its error.

        Returns whether the server got a result.
        """
        kind = MessageType.RESULT
        answer: dict[str, Any] = {"provider": domain, "analysis": None}
        analysis: AudioAnalysisData | None = None
        try:
            # a provider that unloaded since the hello has no result
            if (provider := self._providers.get(domain)) is not None:
                analysis = await provider.analyse(
                    _queued_audio(queue), audio_format, duration, settings
                )
        except AudioAnalysisError as err:
            kind = MessageType.ERROR
            retry_at = None if err.retry_at is None else err.retry_at.timestamp()
            answer = {"provider": domain, "reason": err.reason, "retry_at": retry_at}
        finally:
            # this provider takes no more audio, while the audio may go on for another
            queue.shutdown(immediate=True)
        if analysis is not None:
            answer["analysis"] = await asyncio.to_thread(analysis.to_dict)
        # a link that is gone ends the session where it is read
        with suppress(AnalysisLinkError):
            async with send_lock:
                await link.send(kind, answer)
            return analysis is not None
        return False

    def _models_are_idle(self) -> None:
        """Start the wait after which idle models are unloaded, unless a track is analysed."""
        if not self._busy_links:
            self.mass.call_later(
                MODEL_IDLE_UNLOAD_SECONDS, self._unload_idle_models, task_id=_IDLE_UNLOAD_TIMER_ID
            )

    async def _unload_idle_models(self) -> None:
        """Free the models of every provider; the next track loads them again."""
        for provider in list(self._providers.values()):
            if provider.has_unloadable_models and not self._busy_links:
                await provider.unload_idle_models()


def _read_start(
    kind: MessageType, body: bytes
) -> tuple[AudioFormat, float | None, dict[str, dict[str, Any]]]:
    """Return the audio format, the duration and the settings per provider of a start message."""
    if kind is not MessageType.START:
        raise AnalysisLinkError(f"Received a {kind.name} message out of place")
    fields = message_fields(body)
    try:
        audio_format = AudioFormat(
            content_type=ContentType.PCM_F32LE,
            sample_rate=int(fields["sample_rate"]),
            bit_depth=32,
            channels=1,
        )
        duration = None if fields["duration"] is None else float(fields["duration"])
        settings = {str(domain): dict(values) for domain, values in fields["providers"].items()}
    except (AttributeError, LookupError, TypeError, ValueError) as err:
        raise AnalysisLinkError("Received a start message that is not valid") from err
    return audio_format, duration, settings


async def _queued_audio(queue: _AudioQueue) -> AsyncIterator[bytes]:
    """Yield the audio of a session as it comes in, up to its end."""
    while (chunk := await queue.get()) is not None:
        yield chunk


def _with_cause(err: Exception) -> str:
    """Return an error for the log: with what caused it, which its own text leaves out."""
    return f"{err} ({err.__cause__})" if err.__cause__ else str(err)


def _session_count() -> int:
    """Return how many tracks this machine analyses at once: one per two cores."""
    cores = os.process_cpu_count() or os.cpu_count() or 4
    return max(1, min(MAX_SESSIONS, cores // 2))
