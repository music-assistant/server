"""The page an analysis worker serves: what it does, and the way to pair it with a server."""

from __future__ import annotations

import errno
import logging
import socket
from functools import partial
from typing import TYPE_CHECKING, Any, Final

from aiohttp import web
from music_assistant_models.errors import ActionUnavailable

from music_assistant.constants import MASS_LOGGER_NAME, MASS_LOGO, RESOURCES_DIR
from music_assistant.controllers.streams.analysis_worker_mode import PairState
from music_assistant.helpers.webserver import Webserver

if TYPE_CHECKING:
    from music_assistant.controllers.streams.analysis_worker_mode import AnalysisWorker
    from music_assistant.mass import MusicAssistant

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.analysis_worker")

_PAGE_FILE: Final = str(RESOURCES_DIR.joinpath("analysis_worker.html"))
_STYLE_FILE: Final = str(RESOURCES_DIR.joinpath("common.css"))
# the page loads nothing from elsewhere and only talks to the worker it is served from
_PAGE_HEADERS: Final = {
    "Cache-Control": "no-cache",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self' 'unsafe-inline'; script-src 'unsafe-inline'; "
        "img-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'"
    ),
}

# what the page shows when the worker refuses what it asked
_NOT_NOW: Final = "This worker can not send a pair request now."
_NOT_OWN_PAGE: Final = (
    "The worker only takes this from its own page. Open this page at the address of the "
    "machine the worker runs on, and try again."
)


class AnalysisWorkerPage:
    """
    The web page of an analysis worker.

    It shows what the worker does and sends its pair request. It has no sign-in: a worker
    has no users, and the page can do no more than ask a server to pair this worker.
    """

    def __init__(self, mass: MusicAssistant, worker: AnalysisWorker) -> None:
        """
        Initialize the page.

        :param mass: The MusicAssistant instance.
        :param worker: The worker the page is of.
        """
        self.mass = mass
        self._worker = worker
        self._server = Webserver(LOGGER)

    async def start(self, bind_ip: str, port: int) -> None:
        """
        Start serving the page.

        :param bind_ip: The IP address to listen on. The page never listens wider than this.
        :param port: The port to listen on.
        :raises OSError: When the page can not listen there: with EADDRINUSE for a port that
            is in use, with EADDRNOTAVAIL for an address this machine does not have.
        """
        try:
            await self._server.setup(
                bind_ip,
                port,
                static_routes=[
                    ("GET", "/", self._handle_page),
                    ("GET", "/logo.png", partial(self._server.serve_static, MASS_LOGO)),
                    (
                        "GET",
                        "/resources/common.css",
                        partial(self._server.serve_static, _STYLE_FILE),
                    ),
                    ("GET", "/status", self._handle_status),
                    ("POST", "/pair", self._handle_pair),
                    ("POST", "/cancel", self._handle_cancel),
                ],
                # a page without a sign-in must not end up on a network the user did not choose
                require_bind_ip=True,
            )
        except OSError as err:
            if err.errno is not None:
                raise
            # asyncio gives the bind to an address this machine does not have no error number
            raise OSError(
                errno.EADDRNOTAVAIL, f"This machine does not have the address {bind_ip}"
            ) from err
        LOGGER.info("The page of this analysis worker is on port %s of this machine", self.port)

    async def close(self) -> None:
        """Stop serving the page."""
        await self._server.close()

    @property
    def port(self) -> int | None:
        """Return the port the page is served on, None before it is."""
        return self._server.port

    async def _handle_page(self, request: web.Request) -> web.FileResponse:
        """Serve the page."""
        return web.FileResponse(_PAGE_FILE, headers=_PAGE_HEADERS)

    async def _handle_status(self, request: web.Request) -> web.Response:
        """Serve what the page shows."""
        return web.json_response(self._status())

    async def _handle_pair(self, request: web.Request) -> web.Response:
        """Send a pair request to the server the page names."""
        body = await _body_of_own_page(request)
        address, name = body.get("server"), body.get("name")
        if not (isinstance(address, str) and address.strip() and isinstance(name, str)):
            raise web.HTTPBadRequest(text="Give the address of a server and a name")
        try:
            await self._worker.request_pairing(address, name.strip() or _default_name())
        except ActionUnavailable as err:
            raise web.HTTPConflict(text=_NOT_NOW) from err
        return web.json_response(self._status())

    async def _handle_cancel(self, request: web.Request) -> web.Response:
        """Take back the pair request that waits for its approval."""
        await _body_of_own_page(request)
        self._worker.cancel_pair_request()
        return web.json_response(self._status())

    def _status(self) -> dict[str, Any]:
        """Return what the page shows: nothing of a track but counts, and never the key."""
        worker = self._worker
        pairing, attempt = worker.pairing, worker.pair_attempt
        waiting = attempt is not None and attempt.state is PairState.WAITING
        if waiting and attempt is not None and attempt.code:
            view = "request"
        elif pairing is None or waiting or worker.can_pair:
            view = "pair"
        else:
            view = "paired"
        providers = [
            {"name": self._provider_name(domain), "version": version, "problem": None}
            for domain, version in worker.providers.items()
        ]
        providers += [
            # a provider without a version and without a problem still loads
            {"name": self._provider_name(domain), "version": None, "problem": problem}
            for domain, problem in worker.provider_problems.items()
        ]
        return {
            "view": view,
            "version": self.mass.version,
            "name": _default_name(),
            "can_pair": worker.can_pair,
            "servers": [
                {"name": server.name, "url": server.url, "version": server.version}
                for server in worker.servers
            ],
            "pair_request": attempt
            and {
                "state": attempt.state,
                "code": attempt.code,
                "reason": attempt.reason,
                "server_name": attempt.server.name if attempt.server else attempt.address,
                "server_url": attempt.server.url if attempt.server else None,
                "server_version": attempt.server.version if attempt.server else None,
            },
            "pairing": pairing
            and {
                # as the server announces it, which it only does while it runs
                "server_name": next(
                    (
                        server.name
                        for server in worker.servers
                        if server.server_id == pairing.server_id
                    ),
                    None,
                ),
                "server_url": pairing.server_url,
                "connected": worker.connected,
                "problem": worker.link_problem,
            },
            "providers": sorted(providers, key=lambda provider: provider["name"]),
            "tracks_in_progress": worker.tracks_in_progress,
            "tracks_analysed": worker.tracks_analysed,
        }

    def _provider_name(self, domain: str) -> str:
        """Return the name of a provider as the settings of a server show it."""
        return self.mass.get_provider_manifest(domain).name


async def _body_of_own_page(request: web.Request) -> dict[str, Any]:
    """Return the JSON body of a request that changes something, refusing all but the page's."""
    # a page elsewhere in the browser of the user could post to this worker too; the scheme
    # is left out, as a proxy in front of the worker may have changed it
    if request.headers.get("Origin", "").partition("://")[2] != request.host:
        raise web.HTTPForbidden(text=_NOT_OWN_PAGE)
    # which a form of another page can not send
    if request.content_type != "application/json":
        raise web.HTTPUnsupportedMediaType(text="Send JSON")
    try:
        body = await request.json()
    except ValueError as err:
        raise web.HTTPBadRequest(text="Send JSON") from err
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="Send a JSON object")
    return body


def _default_name() -> str:
    """Return the name the page suggests for this worker: the name of this machine."""
    return socket.gethostname().split(".")[0] or "Analysis worker"
