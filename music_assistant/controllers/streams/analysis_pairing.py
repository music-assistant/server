"""The pair requests of analysis workers that wait for an approval on this server."""

from __future__ import annotations

import logging
from collections import deque
from typing import TYPE_CHECKING, Final

from aiohttp import web
from music_assistant_models.errors import ActionUnavailable

from music_assistant.constants import MASS_LOGGER_NAME
from music_assistant.controllers.streams.analysis_link import (
    CLOSE_PAIRING_REJECTED,
    CLOSE_TOO_MANY_PAIR_REQUESTS,
    LINK_HEARTBEAT_SECONDS,
    MAX_FRAME_SIZE,
    PAIR_PATH,
    PAIR_REQUEST_SECONDS,
    AnalysisLinkError,
    PairRequest,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from music_assistant.controllers.streams.analysis_workers import AnalysisWorkerPool
    from music_assistant.mass import MusicAssistant

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.audio_analysis.workers")

MAX_PENDING_REQUESTS: Final = 3
# Pair requests the server takes within PAIR_REQUEST_SECONDS. A request costs a key exchange,
# and a peer between a worker and the server needs about a million of them for a matching code.
MAX_RECENT_REQUESTS: Final = 10
_TOO_MANY_REQUESTS: Final = "Too many pair requests: try again in a few minutes"
_TRANSLATION_OWNER: Final = "core.streams"


class PairRequests:
    """The pair requests that wait for an approval in the settings of this server."""

    def __init__(self, mass: MusicAssistant, pool: AnalysisWorkerPool) -> None:
        """
        Initialize the pair requests.

        :param mass: The MusicAssistant instance.
        :param pool: The pool an approved worker is paired in.
        """
        self.mass = mass
        self._pool = pool
        # by the id of the worker
        self._pending: dict[str, PairRequest] = {}
        # when each of the last requests came in, on the clock of the event loop
        self._recent: deque[float] = deque(maxlen=MAX_RECENT_REQUESTS)
        self._unregister_route: Callable[[], None] | None = None

    def setup(self) -> None:
        """Open the route the pair requests come in on."""
        # no sign-in on this route: a worker has no user, and is paired only by an approval
        self._unregister_route = self.mass.webserver.register_dynamic_route(
            PAIR_PATH, self._handle_request, "GET"
        )

    def close(self) -> None:
        """Close the route and every pending request."""
        if self._unregister_route is not None:
            self._unregister_route()
            self._unregister_route = None
        for pair_request in self._pending.values():
            self.mass.create_task(pair_request.close())
        self._pending.clear()

    @property
    def pending(self) -> list[PairRequest]:
        """Return the requests that wait for an approval."""
        return list(self._pending.values())

    async def approve(self, worker_id: str) -> None:
        """
        Pair the worker of a pending request and hand it its key, which ends the request.

        :param worker_id: The id of the worker.
        :raises ActionUnavailable: When the request is gone or the worker did not get its key.
        """
        pair_request = self._take(worker_id)
        worker = self._pool.add_worker(worker_id, pair_request.name)
        delivered = False
        try:
            await pair_request.send_pairing(worker.key, self.mass.server_id)
            delivered = True
        except AnalysisLinkError as err:
            raise ActionUnavailable(
                "The analysis worker is gone",
                translation_key="analysis_worker_gone",
                translation_owner=_TRANSLATION_OWNER,
            ) from err
        finally:
            # a worker that never got its key is not paired
            if not delivered and worker in self._pool.workers:
                self._pool.remove_worker(worker_id)
            self.mass.create_task(pair_request.close())

    def reject(self, worker_id: str) -> None:
        """
        Close a pending request, telling its worker that it was rejected.

        :param worker_id: The id of the worker.
        :raises ActionUnavailable: When the request is gone.
        """
        reason = "The pair request was rejected in the settings of the server"
        self.mass.create_task(self._take(worker_id).close(CLOSE_PAIRING_REJECTED, reason))

    def _take(self, worker_id: str) -> PairRequest:
        """Return a pending request, which is no longer pending from here on."""
        if (pair_request := self._pending.pop(worker_id, None)) is None:
            raise ActionUnavailable(
                "This pair request is gone",
                translation_key="analysis_worker_request_gone",
                translation_owner=_TRANSLATION_OWNER,
            )
        return pair_request

    def _admits_request(self) -> bool:
        """Return whether one more request may come in now, which counts it."""
        now = self.mass.loop.time()
        recent_full = len(self._recent) == MAX_RECENT_REQUESTS and (
            now - self._recent[0] < PAIR_REQUEST_SECONDS
        )
        if recent_full or len(self._pending) >= MAX_PENDING_REQUESTS:
            return False
        self._recent.append(now)
        return True

    async def _handle_request(self, request: web.Request) -> web.WebSocketResponse:
        """Serve the pair request a worker opens, until it is approved, rejected or gone."""
        websocket = web.WebSocketResponse(
            heartbeat=LINK_HEARTBEAT_SECONDS, max_msg_size=MAX_FRAME_SIZE
        )
        await websocket.prepare(request)
        try:
            if not self._admits_request():
                await websocket.close(
                    code=CLOSE_TOO_MANY_PAIR_REQUESTS, message=_TOO_MANY_REQUESTS.encode()
                )
                return websocket
            pair_request = await PairRequest.accept(websocket)
            worker_id = pair_request.worker_id
            # a worker makes a new id for every request, so an id that is in use is refused
            if worker_id in self._pending or any(w.id == worker_id for w in self._pool.workers):
                return websocket
            # the requests that came in together can be more than may wait, and a pending
            # request is never pushed out by a new one
            if len(self._pending) >= MAX_PENDING_REQUESTS:
                await pair_request.close(CLOSE_TOO_MANY_PAIR_REQUESTS, _TOO_MANY_REQUESTS)
                return websocket
            self._pending[worker_id] = pair_request
            LOGGER.debug("Analysis worker %s asks to be paired", pair_request.name)
            try:
                await pair_request.wait()
            finally:
                if self._pending.get(worker_id) is pair_request:
                    del self._pending[worker_id]
        except AnalysisLinkError as err:
            LOGGER.debug("Pair request of an analysis worker at %s ended: %s", request.remote, err)
        finally:
            await websocket.close()
        return websocket
