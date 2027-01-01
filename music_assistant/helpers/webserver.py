"""Base Webserver logic for an HTTPServer that can handle dynamic routes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Coroutine, Mapping
from typing import TYPE_CHECKING, Any, Final

from aiohttp import web

from music_assistant.constants import WILDCARD_BIND_IPS

if TYPE_CHECKING:
    import logging

    from aiohttp.typedefs import Handler


MAX_CLIENT_SIZE: Final = 1024**2 * 16
MAX_LINE_SIZE: Final = 24570

# grace period handlers get to finish before they are cancelled on shutdown
DEFAULT_SHUTDOWN_TIMEOUT: Final = 10

# Type alias for dynamic route handlers
DynamicRouteHandler = Callable[
    [web.Request], Coroutine[Any, Any, web.Response | web.StreamResponse]
]
# Type alias for a hook that adjusts every response before its headers are sent
ResponsePrepareHook = Callable[[web.Request, web.StreamResponse], Awaitable[None]]


REDACTED_HEADER_VALUE: Final = "<redacted>"
# the only request headers whose value is logged: any other one can hold a credential or name
# the user, such as the host names and the signed-in user that a reverse proxy adds
LOGGED_HEADERS: Final = frozenset(
    {
        "accept",
        "accept-encoding",
        "accept-language",
        "cache-control",
        "connection",
        "content-length",
        "content-type",
        "icy-metadata",
        "range",
        "sec-websocket-version",
        "upgrade",
        "user-agent",
        "x-forwarded-proto",
    }
)


def redact_sensitive_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """
    Return request headers with every value redacted that can be private.

    :param headers: Headers to prepare for logging.
    """
    return {
        key: value
        if key.lower() in LOGGED_HEADERS or key.lower().endswith(".dlna.org")
        else REDACTED_HEADER_VALUE
        for key, value in headers.items()
    }


class Webserver:
    """Base Webserver logic for an HTTPServer that can handle dynamic routes."""

    def __init__(
        self,
        logger: logging.Logger,
        enable_dynamic_routes: bool = False,
    ) -> None:
        """Initialize instance."""
        self.logger = logger
        # the below gets initialized in async setup
        self._apprunner: web.AppRunner | None = None
        self._webapp: web.Application | None = None
        self._tcp_site: web.TCPSite | None = None
        self._static_routes: list[tuple[str, str, Handler]] | None = None
        self._dynamic_routes: dict[str, DynamicRouteHandler] | None = (
            {} if enable_dynamic_routes else None
        )
        self._bind_port: int | None = None
        self._bind_ip: str | None = None
        self._ingress_tcp_site: web.TCPSite | None = None

    async def setup(
        self,
        bind_ip: str | None,
        bind_port: int,
        static_routes: list[tuple[str, str, Handler]] | None = None,
        static_content: tuple[str, str, str] | None = None,
        ingress_tcp_site_params: tuple[str, int] | None = None,
        app_state: dict[str, Any] | None = None,
        ssl_context: Any | None = None,
        response_prepare_hooks: list[ResponsePrepareHook] | None = None,
        require_bind_ip: bool = False,
    ) -> None:
        """
        Async initialize of module.

        :param bind_ip: IP address to bind to. An unavailable address falls back to all
            interfaces. The effective address is available as the ``bind_ip`` property.
        :param bind_port: Port to bind to, or 0 to let the OS assign a free one, which
            requires a specific ``bind_ip``. The assigned port is available as the
            ``port`` property.
        :param static_routes: List of static routes to register.
        :param static_content: Tuple of (path, directory, name) for static content.
        :param ingress_tcp_site_params: Tuple of (host, port) for ingress TCP site.
        :param app_state: Optional dict of key-value pairs to set on app before starting.
        :param ssl_context: Optional SSL context for HTTPS support.
        :param response_prepare_hooks: Hooks called with every response before its headers are
            sent, streaming and WebSocket responses included.
        :param require_bind_ip: Fail with the OSError of the bind when ``bind_ip`` is not
            available, in place of the fallback to all interfaces.
        """
        self._bind_port = bind_port
        self._static_routes = static_routes
        self._webapp = web.Application(
            logger=self.logger,
            client_max_size=MAX_CLIENT_SIZE,
            handler_args={
                "max_line_size": MAX_LINE_SIZE,
                "max_field_size": MAX_LINE_SIZE,
                # a request body is taken as sent, so MAX_CLIENT_SIZE limits what it takes
                "auto_decompress": False,
            },
        )
        # Set app state before starting
        if app_state:
            for key, value in app_state.items():
                self._webapp[key] = value
        for hook in response_prepare_hooks or ():
            self._webapp.on_response_prepare.append(hook)
        self._apprunner = web.AppRunner(
            self._webapp, access_log=None, shutdown_timeout=DEFAULT_SHUTDOWN_TIMEOUT
        )
        # add static routes
        if self._static_routes:
            for method, path, handler in self._static_routes:
                self._webapp.router.add_route(method, path, handler)
        if static_content:
            self._webapp.router.add_static(
                static_content[0], static_content[1], name=static_content[2]
            )
        # register catch-all route to handle dynamic routes (if enabled)
        if self._dynamic_routes is not None:
            self._webapp.router.add_route("*", "/{tail:.*}", self._handle_catch_all)
        await self._apprunner.setup()
        # set host to None to bind to all addresses on both IPv4 and IPv6
        host = None if bind_ip in WILDCARD_BIND_IPS else bind_ip
        if bind_port == 0 and host is None:
            # a wildcard bind gets one socket per address family, each with its own
            # OS-assigned port, so there is no single port to publish
            msg = "An OS-assigned port requires a specific bind address"
            raise ValueError(msg)
        try:
            self._tcp_site = web.TCPSite(
                self._apprunner, host=host, port=bind_port, ssl_context=ssl_context
            )
            await self._tcp_site.start()
        except OSError:
            if host is None or require_bind_ip:
                raise
            if bind_port == 0:
                # binding all interfaces is no fallback for an OS-assigned port
                raise
            # the configured interface is not available, retry on all interfaces
            self.logger.error(
                "Could not bind to %s, will start on all interfaces as fallback!", host
            )
            host = None
            self._tcp_site = web.TCPSite(
                self._apprunner, host=host, port=bind_port, ssl_context=ssl_context
            )
            await self._tcp_site.start()
        self._bind_ip = host
        # port 0 asks the OS for a free port, which it only picks at bind time
        if bind_port == 0:
            self._bind_port = self._apprunner.addresses[0][1]
        # start additional ingress TCP site if configured
        # this is only used if we're running in the context of an HA add-on
        # which proxies our frontend and api through ingress
        if ingress_tcp_site_params:
            # Store ingress site reference in app for security checks
            self._webapp["ingress_site"] = ingress_tcp_site_params
            self._ingress_tcp_site = web.TCPSite(
                self._apprunner,
                host=ingress_tcp_site_params[0],
                port=ingress_tcp_site_params[1],
            )
            await self._ingress_tcp_site.start()

    async def close(self) -> None:
        """Cleanup on exit."""
        # stop/clean webserver
        if self._tcp_site:
            await self._tcp_site.stop()
        if self._ingress_tcp_site:
            await self._ingress_tcp_site.stop()
        if self._apprunner:
            await self._apprunner.cleanup()
        if self._webapp:
            await self._webapp.shutdown()
            await self._webapp.cleanup()

    @property
    def port(self) -> int | None:
        """Return the port of this webserver."""
        return self._bind_port

    @property
    def bind_ip(self) -> str | None:
        """Return the IP address this webserver is bound to (None for all interfaces)."""
        return self._bind_ip

    def register_dynamic_route(
        self,
        path: str,
        handler: Callable[[web.Request], Coroutine[Any, Any, web.Response | web.StreamResponse]],
        method: str = "*",
    ) -> Callable[[], None]:
        """Register a dynamic route on the webserver, returns handler to unregister."""
        if self._dynamic_routes is None:
            msg = "Dynamic routes are not enabled"
            raise RuntimeError(msg)
        key = f"{method}.{path}"
        if key in self._dynamic_routes:
            msg = f"Route {path} already registered."
            raise RuntimeError(msg)
        self._dynamic_routes[key] = handler

        def _remove() -> None:
            assert self._dynamic_routes is not None  # for type checking
            self._dynamic_routes.pop(key, None)

        return _remove

    def unregister_dynamic_route(self, path: str, method: str = "*") -> None:
        """Unregister a dynamic route from the webserver."""
        if self._dynamic_routes is None:
            msg = "Dynamic routes are not enabled"
            raise RuntimeError(msg)
        key = f"{method}.{path}"
        self._dynamic_routes.pop(key, None)

    async def serve_static(self, file_path: str, request: web.Request) -> web.FileResponse:
        """Serve file response."""
        headers = {"Cache-Control": "no-cache"}
        return web.FileResponse(file_path, headers=headers)

    async def _handle_catch_all(self, request: web.Request) -> web.Response | web.StreamResponse:
        """Redirect request to correct destination."""
        # find handler for the request
        # Try exact match first
        for key in (f"{request.method}.{request.path}", f"*.{request.path}"):
            assert self._dynamic_routes is not None  # for type checking
            if handler := self._dynamic_routes.get(key):
                return await handler(request)
        # Try prefix match (for routes registered with /*)
        if self._dynamic_routes is not None:
            for route_key, handler in list(self._dynamic_routes.items()):
                method, path = route_key.split(".", 1)
                if method in (request.method, "*") and path.endswith("/*"):
                    prefix = path[:-2]
                    if request.path.startswith(prefix):
                        return await handler(request)
        # deny all other requests
        self.logger.warning(
            "Received unhandled %s request to %s from %s\nheaders: %s\n",
            request.method,
            request.path,
            request.remote,
            redact_sensitive_headers(request.headers),
        )
        return web.Response(status=404)
