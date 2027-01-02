"""
Controller that manages the builtin webserver that hosts the api and frontend.

Unlike the streamserver (which is as simple and unprotected as possible),
this webserver allows for more fine grained configuration to better secure it.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import inspect
import json
import math
import os
import re
import secrets
import socket
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterator, Mapping
from concurrent import futures
from contextlib import aclosing, contextmanager
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Final, cast
from urllib.parse import urlparse

import aiofiles
from aiohttp import hdrs, web
from mashumaro.exceptions import MissingField
from music_assistant_frontend import where as locate_frontend
from music_assistant_models.api import CommandMessage, ErrorResultMessage
from music_assistant_models.auth import Scope, UserRole
from music_assistant_models.config_entries import (
    ConfigActionResult,
    ConfigEntry,
    ConfigValueOption,
    ConfigValueType,
)
from music_assistant_models.enums import ConfigEntryType, EventType
from music_assistant_models.errors import (
    AudioError,
    AuthenticationFailed,
    AuthenticationRequired,
    InsufficientPermissions,
    InvalidCommand,
    InvalidDataError,
    MediaNotFoundError,
    MusicAssistantError,
    PlayerUnavailableError,
    ProviderUnavailableError,
    RateLimited,
    ResourceBusyError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)
from yarl import URL

from music_assistant.constants import (
    APP_MA_HOST,
    CONF_BIND_IP,
    CONF_BIND_PORT,
    CONF_VALUE_AUTO,
    DEFAULT_HOST,
    INGRESS_SERVER_PORT,
    RESOURCES_DIR,
    VERBOSE_LOG_LEVEL,
    WILDCARD_BIND_IPS,
)
from music_assistant.controllers.webserver.helpers.ssl import (
    create_server_ssl_context,
    format_certificate_info,
    verify_ssl_certificate,
)
from music_assistant.helpers.api import (
    api_error_message,
    parse_arguments,
    redact_json_secrets,
    run_api_command,
)
from music_assistant.helpers.json import json_dumps, json_loads
from music_assistant.helpers.provider_access import with_derived_provider_filter
from music_assistant.helpers.redirect_validation import (
    build_code_redirect_url,
    build_query_redirect_url,
    is_allowed_redirect_url,
    is_own_redirect_url,
)
from music_assistant.helpers.throttle_retry import RequestPriority, set_request_priority
from music_assistant.helpers.util import (
    format_ip_for_url,
    get_ip_addresses,
    get_publish_ip_candidates,
    is_public_url,
)
from music_assistant.helpers.webserver import Webserver
from music_assistant.models.core_controller import CoreController

from .api_docs import generate_commands_json, generate_openapi_spec, generate_schemas_json
from .auth import SIGN_IN_EXPIRED_MESSAGE, AuthenticationManager
from .helpers.api_output import api_output_context
from .helpers.auth_middleware import (
    get_authenticated_user,
    has_scope,
    is_request_from_ingress_proxy,
    resolve_command_impersonation,
    set_current_peer_address,
    set_current_token,
    set_current_user,
    set_impersonated_user,
)
from .helpers.auth_providers import AuthResult, BuiltinLoginProvider, get_ha_user_role
from .helpers.login_flow import (
    AuthTransport,
    LoginFlowError,
    RedirectTarget,
    is_valid_code_challenge,
)
from .provider_pages import PROVIDER_PAGE_ROUTE, ProviderPageManager
from .remote_access import RESERVED_CHANNEL_LABELS, RemoteAccessManager
from .sendspin_proxy import SendspinProxyHandler
from .websocket_client import WebsocketClientHandler

if TYPE_CHECKING:
    from pathlib import Path

    from aiohttp import ClientWebSocketResponse
    from music_assistant_models.auth import User
    from music_assistant_models.config_entries import CoreConfig

    from music_assistant import MusicAssistant
    from music_assistant.helpers.api import APICommandHandler
    from music_assistant.providers.sendspin.provider import SendspinProvider

DEFAULT_SERVER_PORT = 8095
CONF_BASE_URL = "base_url"
CONF_SERVER_NAME = "server_name"
CONF_EXTERNAL_URL = "external_url"
CONF_ENABLE_SSL = "enable_ssl"
CONF_SSL_CERTIFICATE = "ssl_certificate"
CONF_SSL_PRIVATE_KEY = "ssl_private_key"
CONF_ACTION_VERIFY_SSL = "verify_ssl"
MAX_PENDING_MSG = 512
FRONTEND_ASSETS_ROUTE: Final = "/assets"
CANCELLATION_ERRORS: Final = (asyncio.CancelledError, futures.CancelledError)
# Sendspin role family that carries the media commands (play/pause/volume and group switch);
# withheld from a browser/app player whose user may not control players.
_SENDSPIN_CONTROLLER_ROLE_FAMILY: Final = "controller"
# Seconds a remote access session gets to sign in after its Sendspin channel opened
_WEBRTC_SENDSPIN_SIGN_IN_TIMEOUT: Final = 10
# A preview URL only has to survive the hop from the API response to the audio element
# that plays it. It stays usable for the whole window rather than being single-use,
# because players routinely re-request a media URL they have already opened.
PREVIEW_TOKEN_TTL = 60
# Ceiling on live preview tokens. LIBRARY_READ is a guest scope, so minting is reachable by
# every signed-in client; the cap keeps a chatty or hostile one from growing the store.
MAX_PREVIEW_TOKENS = 500
# The public setup endpoint creates the first admin for whoever reaches it first, so it only
# stays open for a short while after the server starts.
SETUP_WINDOW_MINUTES = 15
SETUP_TIMED_OUT_MESSAGE = (
    f"Setup was not completed within {SETUP_WINDOW_MINUTES} minutes of Music Assistant "
    "starting. Restart Music Assistant to try again."
)
# The page that ends a sign-in test, which signs nobody in
SIGN_IN_TEST_DONE_HTML: Final = """
<html>
<body onload="window.close();">
    <h1>The sign-in worked</h1>
    <p>You may now close this window.</p>
</body>
</html>
"""
# What the page says that asks before a sign-in returns to an address the server does not know
SIGN_IN_CONSENT_TEXTS: Final = {
    "login": {
        "{TITLE}": "Sign in at this address?",
        "{TEXT}": "Your sign-in to Music Assistant goes to:",
        "{QUESTION}": "Continue if you started this sign-in at that address and trust it. "
        "If not, choose Cancel.",
    },
    "link": {
        "{TITLE}": "Add this account to your user?",
        "{TEXT}": "You are adding the account you just signed in with to your Music Assistant "
        "user, and go back to:",
        "{QUESTION}": "Continue only if you started this yourself at this address. "
        "If not, choose Cancel.",
    },
}
# The line of that page for an address the External URL setting accepts
SIGN_IN_CONSENT_HINT_HTML: Final = (
    '<p class="consent-hint">Do you manage this server? Set this address as the External URL in '
    "the web server settings to skip this question.</p>"
)
# A click on that page hands a sign-in over, so it is never shown inside another page, and the
# address it links to does not learn the callback address
SIGN_IN_CONSENT_HEADERS: Final = {
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def _get_publish_addresses(
    bind_ip: str | None, publish_ip: str, publish_candidates: tuple[str, ...]
) -> list[str]:
    """
    Return the IP addresses the webserver should publish/advertise.

    :param bind_ip: The configured bind IP (None or a wildcard means all interfaces).
    :param publish_ip: The resolved primary publish IP.
    :param publish_candidates: Host addresses reachable from the local network, ranked.
    """
    addresses = [publish_ip]
    if bind_ip and bind_ip not in WILDCARD_BIND_IPS:
        return addresses
    # bound to all interfaces: also publish the primary address of the other
    # IP family (if any) so both IPv4-only and IPv6-only clients can connect
    publish_is_ipv6 = ":" in publish_ip
    for ip in publish_candidates:
        if (":" in ip) != publish_is_ipv6:
            addresses.append(ip)
            break
    return addresses


def _get_internal_connect_ip(bind_ip: str | None, publish_ip: str) -> str:
    """
    Return the IP address to reach a server running on this host.

    :param bind_ip: The server's configured bind IP (None or a wildcard means all interfaces).
    :param publish_ip: The server's resolved publish IP.
    """
    if bind_ip and bind_ip not in WILDCARD_BIND_IPS:
        # bound to one specific interface, so loopback would not reach the server
        return bind_ip
    # Use IPv6 loopback if publish_ip is IPv6 (indicates IPv6-only host)
    return "::1" if ":" in publish_ip else "127.0.0.1"


def _default_server_name() -> str:
    """Return the default friendly name for this server, derived from the hostname."""
    return f"Music Assistant ({socket.gethostname().split('.')[0]})"


def _locale_from_request(request: web.Request) -> str | None:
    """
    Determine the UI locale for an HTTP request from the standard ``Accept-Language`` header.

    Returns None when the header is absent, so the server falls back to the English source.

    :param request: The aiohttp request.
    """
    header = request.headers.get("Accept-Language")
    if not header:
        return None
    # take the first/highest-priority tag, dropping any quality factor ("nl-NL,nl;q=0.9" -> "nl-NL")
    locale = header.split(",", 1)[0].split(";", 1)[0].strip()
    return locale or None


class WebserverController(CoreController):
    """Core Controller that manages the builtin webserver that hosts the api and frontend."""

    domain: str = "webserver"

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize instance."""
        super().__init__(mass)
        self._server = Webserver(self.logger, enable_dynamic_routes=True)
        # WebRTC channel name -> (path, method) of the dynamic route it is bridged to
        self._webrtc_channel_routes: dict[str, tuple[str, str]] = {}
        self.clients: set[WebsocketClientHandler] = set()
        # The Sendspin connections this webserver forwards, keyed on the socket address
        # each was dialed from
        self._forwarded_sendspin_connections: dict[
            tuple[str, int], _ForwardedSendspinConnection
        ] = {}
        # who is connected to a websocket route that is not part of the API
        self._route_connections: set[_RouteConnection] = set()
        # the URL that the "auto" base_url setting resolves to, detected at setup
        self._auto_base_url: str = ""
        # whether SSL is switched on in the config, resolved at setup
        self._ssl_configured: bool = False
        # whether the webserver actually serves TLS, resolved at setup
        self._ssl_active: bool = False
        self.bind_ip: str | None = None
        self.publish_addresses: list[str] = []
        self.manifest.name = "Web Server (frontend and api)"
        self.manifest.description = (
            "The built-in webserver that hosts the Music Assistant Websockets API and frontend"
        )
        self.manifest.icon = "web-box"
        self.auth = AuthenticationManager(self)
        self.remote_access = RemoteAccessManager(self)
        self._sendspin_proxy = SendspinProxyHandler(self)
        self.provider_pages = ProviderPageManager(self)
        # the first-time setup makes exactly one admin, however many attempts arrive at once
        self._setup_lock = asyncio.Lock()
        self._setup_deadline = time.monotonic() + SETUP_WINDOW_MINUTES * 60
        # Preview tokens keyed on the token in the URL, value is
        # (provider instance id or domain, item id, monotonic expiry).
        self._preview_tokens: dict[str, tuple[str, str, float]] = {}

    @property
    def base_url(self) -> str:
        """Return the base_url for the webserver."""
        config = getattr(self, "config", None)
        if config is None:
            return ""
        base_url = str(config.get_value(CONF_BASE_URL) or CONF_VALUE_AUTO)
        if base_url == CONF_VALUE_AUTO:
            return self._auto_base_url
        return base_url.removesuffix("/")

    @property
    def server_name(self) -> str:
        """Return the friendly name of this server."""
        config = getattr(self, "config", None)
        if config is None:
            return _default_server_name()
        return str(config.get_value(CONF_SERVER_NAME) or "") or _default_server_name()

    @property
    def external_url(self) -> str | None:
        """Return the configured URL that reaches this server from the internet, if any."""
        config = getattr(self, "config", None)
        if config is None:
            return None
        external_url = str(config.get_value(CONF_EXTERNAL_URL) or "")
        return external_url.removesuffix("/") or None

    @property
    def internal_base_url(self) -> str:
        """Return the URL to reach this webserver's own API from this host."""
        # the advertised address is not necessarily dialable here: a configured base URL
        # routes out through DNS and a reverse proxy just to come back in, and a published
        # IP need not exist on this host at all (e.g. a container or NAT setup), so derive
        # the address from what the webserver actually binds to
        connect_ip = _get_internal_connect_ip(self.bind_ip, self.publish_ip)
        protocol = "https" if self._ssl_active else "http"
        return f"{protocol}://{format_ip_for_url(connect_ip)}:{self.publish_port}"

    def get_auth_callback_base(
        self,
        transport: AuthTransport,
        *,
        redirect_target: RedirectTarget = "server",
        return_url: str | None = None,
        request_host: str | None = None,
        https_only: bool = False,
    ) -> str | None:
        """
        Return the URL (without the callback path) a redirect sign-in returns the browser to.

        :param transport: How the client that starts the sign-in reaches the server.
        :param redirect_target: Where the client asked the browser to return to; "app" is
            only honoured over Remote Access.
        :param return_url: The URL the client returns to after signing in, if any.
        :param request_host: The host (and any port) the client used to reach the server.
        :param https_only: Whether the identity provider only returns to an https address.
        :return: The callback base, or None over Ingress, which offers no redirect sign-in,
            and when there is no https External URL for a provider that needs one.
        """
        if transport is AuthTransport.INGRESS:
            return None
        if transport is AuthTransport.REMOTE and redirect_target == "app":
            return APP_MA_HOST
        external_url = self.external_url
        if https_only:
            return external_url if urlparse(external_url or "").scheme == "https" else None
        if not external_url:
            return self.base_url
        if return_url and _url_origin(return_url) in (_url_origin(external_url), APP_MA_HOST):
            return external_url
        # A native app returns to its own URL scheme, so look at how its connection came in
        if transport is AuthTransport.REMOTE or (
            request_host and request_host.lower() == urlparse(external_url).netloc.lower()
        ):
            return external_url
        return self.base_url

    @property
    def internal_sendspin_url(self) -> str | None:
        """Return the URL to reach the in-process Sendspin server from this host, while it is loaded."""
        sendspin = cast("SendspinProvider | None", self.mass.get_provider("sendspin"))
        if sendspin is None:
            return None
        # the advertised address is not necessarily dialable here (e.g. a container or
        # NAT setup), so derive the address from what the Sendspin server actually binds to
        connect_ip = _get_internal_connect_ip(
            self.mass.streams.bind_ip, str(self.mass.streams.publish_ip)
        )
        return f"ws://{format_ip_for_url(connect_ip)}:{sendspin.server_port}/sendspin"

    def internal_sendspin_url_for_user(self, user: User) -> str | None:
        """
        Return the internal Sendspin URL to forward a browser/app player of this user to.

        A user who may not control players (such as a guest) is forwarded with the controller
        role withheld, so its player still plays and shows what is playing but can not send
        play/pause/volume or group-switch commands over its Sendspin connection, the same as
        the regular player and queue commands it may not use.

        :param user: The user behind the browser/app player.
        """
        base_url = self.internal_sendspin_url
        if base_url is None or has_scope(user, Scope.PLAYERS_CONTROL):
            return base_url
        # imported here, not at module load: aiosendspin comes in as a Sendspin-provider
        # dependency, and base_url is non-None only while that provider is loaded
        from aiosendspin.server import WITHHOLD_ROLES_QUERY_PARAM  # noqa: PLC0415

        return f"{base_url}?{WITHHOLD_ROLES_QUERY_PARAM}={_SENDSPIN_CONTROLLER_ROLE_FAMILY}"

    async def internal_sendspin_url_for_webrtc_session(self, session_id: str) -> str | None:
        """
        Return the internal Sendspin URL for the browser/app player on a WebRTC session.

        The user is the one signed in on the session's API channel. A session whose Sendspin
        channel opens before that channel has authenticated gets a short while to sign in,
        and this returns once it has or that time is up.

        :param session_id: The WebRTC gateway session carrying the player's Sendspin channel.
        :return: The URL, or None when the session did not sign in in time or no Sendspin
            server runs.
        """
        if self.internal_sendspin_url is None:
            self.logger.warning("No Sendspin server to connect WebRTC session %s to", session_id)
            return None
        try:
            async with asyncio.timeout(_WEBRTC_SENDSPIN_SIGN_IN_TIMEOUT):
                while (user := self._webrtc_session_user(session_id)) is None:
                    await asyncio.sleep(0.1)
        except TimeoutError:
            self.logger.debug(
                "WebRTC session %s did not sign in for its Sendspin channel", session_id
            )
            return None
        return self.internal_sendspin_url_for_user(user)

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return all Config Entries for this core module (if any)."""
        return await self._build_config_entries()

    async def handle_config_action(
        self, action: str
    ) -> tuple[ConfigEntry, ...] | ConfigActionResult | None:
        """Handle a one-shot action button press and report its outcome."""
        if action == CONF_ACTION_VERIFY_SSL:
            # the certificate/key are read from the stored config, so they must be saved
            # before verifying - the action no longer receives the (unsaved) form values
            certificate = str(self.get_config_value(CONF_SSL_CERTIFICATE) or "")
            private_key = str(self.get_config_value(CONF_SSL_PRIVATE_KEY) or "")
            if not certificate or not private_key:
                raise InvalidDataError(
                    "Save the certificate and private key first, then press Verify",
                    translation_key="ssl_not_saved",
                    translation_owner=self.translation_owner,
                )
            cert_info = await verify_ssl_certificate(certificate, private_key)
            if not cert_info.is_valid:
                # a result only ever reports success, so an unusable certificate must raise
                raise InvalidDataError(
                    f"Certificate verification failed: {cert_info.error_message}",
                    translation_key="ssl_verification_failed",
                    translation_args=[cert_info.error_message or ""],
                    translation_owner=self.translation_owner,
                )
            return ConfigActionResult(message=format_certificate_info(cert_info))
        return await super().handle_config_action(action)

    async def update_config(self, config: CoreConfig, changed_keys: set[str]) -> None:
        """Handle logic when the config is updated."""
        await super().update_config(config, changed_keys)
        # push fresh server info to connected clients when any advertised field changed
        if changed_keys & {
            f"values/{CONF_SERVER_NAME}",
            f"values/{CONF_BASE_URL}",
            f"values/{CONF_EXTERNAL_URL}",
        }:
            self.mass.signal_event(EventType.CORE_STATE_UPDATED, data=self.mass.get_server_info())

    async def setup(self, config: CoreConfig) -> None:  # noqa: PLR0915
        """Async initialize of module."""
        self.config = config
        # work out all routes
        routes: list[tuple[str, str, Callable[[web.Request], Awaitable[web.StreamResponse]]]] = []
        # frontend routes
        frontend_dir = locate_frontend()
        for filename in await asyncio.to_thread(_list_files, frontend_dir):
            if filename.endswith(".py"):
                continue
            filepath = os.path.join(frontend_dir, filename)
            handler = partial(self._server.serve_static, filepath)
            routes.append(("GET", f"/{filename}", handler))
        # add index (with onboarding check)
        self._index_path = os.path.join(frontend_dir, "index.html")
        routes.append(("GET", "/", self._handle_index))
        routes.append(("HEAD", "/", self._handle_index))
        # add logo
        logo_path = str(RESOURCES_DIR.joinpath("logo.png"))
        handler = partial(self._server.serve_static, logo_path)
        routes.append(("GET", "/logo.png", handler))
        # add common CSS for HTML resources
        common_css_path = str(RESOURCES_DIR.joinpath("common.css"))
        handler = partial(self._server.serve_static, common_css_path)
        routes.append(("GET", "/resources/common.css", handler))
        # add info
        routes.append(("GET", "/info", self._handle_server_info))
        routes.append(("OPTIONS", "/info", self._handle_cors_preflight))
        # add websocket api
        routes.append(("GET", "/ws", self._handle_ws_client))
        # the canonical /imageproxy/<image_id> form is registered as a dynamic
        # route on the webserver by MetaDataController.post_setup()
        # also host the audio preview service
        routes.append(("GET", "/preview", self.serve_preview_stream))
        # add jsonrpc api
        routes.append(("POST", "/api", self._handle_jsonrpc_api_command))
        # add api documentation
        routes.append(("GET", "/api-docs", self._handle_api_intro))
        routes.append(("GET", "/api-docs/", self._handle_api_intro))
        routes.append(("GET", "/api-docs/commands", self._handle_commands_reference))
        routes.append(("GET", "/api-docs/commands/", self._handle_commands_reference))
        routes.append(("GET", "/api-docs/commands.json", self._handle_commands_json))
        routes.append(("GET", "/api-docs/schemas", self._handle_schemas_reference))
        routes.append(("GET", "/api-docs/schemas/", self._handle_schemas_reference))
        routes.append(("GET", "/api-docs/schemas.json", self._handle_schemas_json))
        routes.append(("GET", "/api-docs/openapi.json", self._handle_openapi_spec))
        routes.append(("GET", "/api-docs/swagger", self._handle_swagger_ui))
        routes.append(("GET", "/api-docs/swagger/", self._handle_swagger_ui))
        # add authentication routes
        routes.append(("GET", "/login", self._handle_login_page))
        routes.append(("POST", "/auth/login", self._handle_auth_login))
        routes.append(("OPTIONS", "/auth/login", self._handle_cors_preflight))
        routes.append(("POST", "/auth/logout", self._handle_auth_logout))
        routes.append(("GET", "/auth/me", self._handle_auth_me))
        routes.append(("GET", "/auth/providers", self._handle_auth_providers))
        routes.append(("GET", "/auth/authorize", self._handle_auth_authorize))
        routes.append(("GET", "/auth/callback", self._handle_auth_callback))
        routes.append(("GET", "/auth/passkey", self._handle_passkey_page))
        routes.append(("POST", "/auth/passkey", self._handle_passkey_answer))
        # add first-time setup routes
        routes.append(("GET", "/setup", self._handle_setup_page))
        routes.append(("POST", "/setup", self._handle_setup))
        # add sendspin proxy route (authenticated WebSocket proxy to internal sendspin server)
        routes.append(("GET", "/sendspin", self._sendspin_proxy.handle_sendspin_proxy))
        # pages providers serve, behind a short-lived address (see provider_pages.py)
        routes.append(
            (
                "*",
                f"/{PROVIDER_PAGE_ROUTE}/{{session}}/{{tail:.*}}",
                self.provider_pages.handle_request,
            )
        )
        await self.auth.setup()
        # start the webserver
        if self.mass.running_as_hass_addon:
            # if we're running on the HA supervisor we start an additional TCP site
            # on the internal ("172.30.32.") IP for the HA ingress proxy - that address
            # lives on a docker bridge, so it needs the unfiltered adapter list
            all_ip_addresses = await get_ip_addresses(include_ipv6=True)
            ingress_host = next(
                (x for x in all_ip_addresses if x.startswith("172.30.32.")), all_ip_addresses[0]
            )
            ingress_tcp_site_params = (ingress_host, INGRESS_SERVER_PORT)
        else:
            ingress_tcp_site_params = None
        port_value = config.get_value(CONF_BIND_PORT)
        assert isinstance(port_value, int)
        self.publish_port = port_value
        bind_ip = cast("str | None", config.get_value(CONF_BIND_IP))
        # Create SSL context if SSL is enabled
        ssl_context = None
        self._ssl_configured = bool(config.get_value(CONF_ENABLE_SSL, False))
        if self._ssl_configured:
            ssl_context = await create_server_ssl_context(
                str(config.get_value(CONF_SSL_CERTIFICATE) or ""),
                str(config.get_value(CONF_SSL_PRIVATE_KEY) or ""),
                logger=self.logger,
            )
        # a missing or invalid certificate falls back to plain HTTP, so every URL we hand
        # out must follow the context that was actually created, not the configured value
        self._ssl_active = ssl_context is not None
        protocol = "https" if self._ssl_active else "http"
        publish_candidates = await get_publish_ip_candidates(include_ipv6=True)
        self._resolve_publish_state(bind_ip, publish_candidates, protocol)

        await self._server.setup(
            bind_ip=bind_ip,
            bind_port=self.publish_port,
            static_routes=routes,
            # add assets subdir as static_content
            static_content=(
                FRONTEND_ASSETS_ROUTE,
                os.path.join(frontend_dir, "assets"),
                "assets",
            ),
            ingress_tcp_site_params=ingress_tcp_site_params,
            # Add mass object to app for use by the auth helpers
            app_state={"mass": self.mass},
            ssl_context=ssl_context,
            response_prepare_hooks=[self.provider_pages.on_response_prepare, _cache_frontend_asset],
        )
        # adopt what the server actually bound to: a configured port of 0 is only resolved
        # by the OS at bind time and an unavailable bind IP falls back to all interfaces
        self.publish_port = cast("int", self._server.port)
        self._resolve_publish_state(self._server.bind_ip, publish_candidates, protocol)
        base_url = self.base_url
        # print a big fat message in the log where the webserver is running
        # because this is a common source of issues for people with more complex setups
        if not self.auth.has_users:
            self.logger.warning(
                "\n\n################################################################################\n"
                "###                           SETUP REQUIRED                                 ###\n"
                "################################################################################\n"
                "\n"
                "Music Assistant is running in setup mode.\n"
                "Please complete the setup by visiting:\n"
                "\n"
                "    %s/setup\n"
                "\n"
                "The setup page stays open for %s minutes. If it times out,\n"
                "restart Music Assistant to try again.\n"
                "\n"
                "################################################################################\n",
                base_url,
                SETUP_WINDOW_MINUTES,
            )
        else:
            self.logger.info(
                "\n"
                "################################################################################\n"
                "\n"
                "Webserver available on: %s\n"
                "\n"
                "If this address is incorrect, see the documentation on how to configure\n"
                "the Webserver in Settings --> System --> Network\n"
                "\n"
                "################################################################################\n",
                base_url,
            )

        raw_external_url = self.mass.config.get_raw_core_config_value(
            self.domain, CONF_EXTERNAL_URL
        )
        if not _is_valid_external_url(raw_external_url):
            # config parsing already dropped the invalid stored value; clear the stored
            # value too, so the setting reads back as empty and this warns only once
            self.logger.warning(
                "External URL %r in the network settings is not a public http(s) URL, clearing it",
                raw_external_url,
            )
            self.mass.config.set_raw_core_config_value(self.domain, CONF_EXTERNAL_URL, None)
        # Setup remote access after webserver is running
        await self.remote_access.setup()
        # signal fresh server info so a reload (e.g. changed bind/ssl config)
        # also refreshes the advertised urls and the mdns record
        self.mass.signal_event(EventType.CORE_STATE_UPDATED, data=self.mass.get_server_info())

    async def close(self) -> None:
        """Cleanup on exit."""
        await self.remote_access.close()
        for client in set(self.clients):
            await client.disconnect()
        await self._server.close()
        self.provider_pages.close()
        await self.auth.close()

    def register_dynamic_route(
        self,
        path: str,
        handler: Callable[[web.Request], Coroutine[Any, Any, web.Response | web.StreamResponse]],
        method: str = "*",
        *,
        webrtc_channel: str | None = None,
    ) -> Callable[[], None]:
        """
        Register a dynamic route on the webserver, returns a callback that unregisters it.

        :param path: The fixed path to serve.
        :param handler: The request handler.
        :param method: The HTTP method to serve, or ``*`` for all methods.
        :param webrtc_channel: Name under which remote access clients may open this WebSocket
            route with the label ``<name>`` or ``ws:<name>:<unique id>``. The route must serve
            GET on a fixed path, and the name must be unique and must not contain a colon.
        """
        if webrtc_channel is None:
            return self._server.register_dynamic_route(path, handler, method)
        if not webrtc_channel or ":" in webrtc_channel or webrtc_channel in RESERVED_CHANNEL_LABELS:
            msg = f"Invalid WebRTC channel name {webrtc_channel!r}"
            raise ValueError(msg)
        if method != "GET" or path.endswith("*"):
            msg = f"WebRTC channel {webrtc_channel} needs a fixed GET route, got {method} {path}"
            raise ValueError(msg)
        if webrtc_channel in self._webrtc_channel_routes:
            msg = f"WebRTC channel {webrtc_channel} already registered."
            raise RuntimeError(msg)
        remove_route = self._server.register_dynamic_route(path, handler, method)
        route = (path, method)
        self._webrtc_channel_routes[webrtc_channel] = route

        def _remove() -> None:
            if self._webrtc_channel_routes.get(webrtc_channel) is route:
                remove_route()
                del self._webrtc_channel_routes[webrtc_channel]

        return _remove

    def unregister_dynamic_route(self, path: str, method: str = "*") -> None:
        """
        Unregister a dynamic route from the webserver, along with its WebRTC channel (if any).

        :param path: The path the route was registered on.
        :param method: The HTTP method the route was registered for.
        """
        self._server.unregister_dynamic_route(path, method)
        for name, route in list(self._webrtc_channel_routes.items()):
            if route == (path, method):
                del self._webrtc_channel_routes[name]

    def get_webrtc_channel_route(self, session_id: str, name: str) -> str | None:
        """
        Return the local path of the WebSocket route a WebRTC session may open under a name.

        :param session_id: The WebRTC gateway session opening the channel.
        :param name: The registered name, with any ``ws:`` prefix and unique ID removed.
        :return: The path, or None when no route is registered under that name.
        :raises InsufficientPermissions: If the route exists but the session has not signed in.
        """
        route = self._webrtc_channel_routes.get(name)
        if route is None:
            return None
        if self._webrtc_session_user(session_id) is None:
            raise InsufficientPermissions("Sign in before opening a WebRTC route")
        return route[0]

    def register_websocket_client(self, client: WebsocketClientHandler) -> None:
        """Register a WebSocket client for tracking."""
        self.clients.add(client)

    def unregister_websocket_client(self, client: WebsocketClientHandler) -> None:
        """Unregister a WebSocket client."""
        self.clients.discard(client)

    def disconnect_websockets_for_token(self, token_id: str) -> None:
        """
        Disconnect all WebSocket clients that authenticated with the given token.

        The Sendspin connections forwarded for that token, and its connections to a route that
        uses `route_connection`, are closed as well.

        :param token_id: Id of the token that is no longer valid.
        """
        self._disconnect_websockets(lambda client: client.token_id == token_id, "token revocation")
        self._close_forwarded_sendspin_connections(lambda forwarded: forwarded.token_id == token_id)
        self._close_route_connections(lambda connection: connection.token_id == token_id)

    def disconnect_websockets_for_user(self, user_id: str) -> None:
        """
        Disconnect all WebSocket clients of the given user, and drop its provider page addresses.

        The Sendspin connections forwarded for that user, and its connections to a route that
        uses `route_connection`, are closed as well.

        Call this whenever the access of the user changes, so that nothing it opened before goes
        on with the access it had.

        :param user_id: Id of the user whose sessions must be closed.
        """
        self._disconnect_websockets(
            lambda client: (
                client.authenticated_user is not None
                and client.authenticated_user.user_id == user_id
            ),
            "user action",
        )
        self._close_forwarded_sendspin_connections(lambda forwarded: forwarded.user_id == user_id)
        self._close_route_connections(lambda connection: connection.user.user_id == user_id)
        self.provider_pages.drop_user(user_id)

    def update_active_user(self, user: User) -> None:
        """
        Apply the stored profile, preferences and player filter of a user to its live sessions.

        Call this after the user was changed in the database, so the change takes effect
        right away instead of only on the next connection. The user's own clients are sent
        a `USER_UPDATED` event, so they can reload the user. A changed role, or a disabled
        user, instead needs `disconnect_websockets_for_user`.

        :param user: The user as just read back from the database.
        """
        for client in list(self.clients):
            live_user = client.authenticated_user
            if live_user is None or live_user.user_id != user.user_id:
                continue
            # updated in place: the connection's context holds this very object
            live_user.username = user.username
            live_user.display_name = user.display_name
            live_user.avatar_url = user.avatar_url
            live_user.email = user.email
            live_user.has_password = user.has_password
            live_user.preferences = dict(user.preferences)
            live_user.player_filter[:] = user.player_filter
            self.logger.debug("Updated a live session of %s", live_user.username)
        self._close_route_connections(
            lambda connection: (
                connection.user.user_id == user.user_id
                and set(connection.user.player_filter) != set(user.player_filter)
            )
        )
        self.mass.signal_event(EventType.USER_UPDATED, object_id=user.user_id)

    @contextmanager
    def route_connection(
        self, ws: web.WebSocketResponse, user: User, token_id: str | None = None
    ) -> Iterator[None]:
        """
        Hold this while a user is connected to a websocket route that is not part of the API.

        The connection is closed together with the API connections of the user or token, and when
        the players the user may use change. A client that connects again signs in with the access
        it has by then.

        :param ws: The connection of the client.
        :param user: The user it signed in as.
        :param token_id: Id of the token it signed in with, None when it did without one.
        """
        connection = _RouteConnection(ws, user, token_id)
        self._route_connections.add(connection)
        try:
            yield
        finally:
            self._route_connections.discard(connection)

    @contextmanager
    def forwarded_sendspin_connection(
        self,
        forwarded_ws: ClientWebSocketResponse,
        is_own_api_connection: Callable[[WebsocketClientHandler], bool] | None = None,
        *,
        user_id: str | None = None,
        token_id: str | None = None,
    ) -> Iterator[None]:
        """
        Hold this while a browser or app player is forwarded to the internal Sendspin server.

        The player that connects over the forwarded connection is bound to the API connections
        of the same browser or app, which gives their user access to that player without
        modifying the user's player filter. The connection is closed together with the API
        connections of the user or token it is forwarded for.

        :param forwarded_ws: The webserver's own connection to the internal Sendspin server.
        :param is_own_api_connection: Returns True for an API connection of that browser or app,
            or None to bind the player to no API connection.
        :param user_id: Id of the user the connection is forwarded for, None when its session
            closes the connection itself.
        :param token_id: Id of the token the connection was authenticated with, if any.
        """
        # the Sendspin server sees the connection come in from the address it was dialed from
        dialed_from = _socket_address(forwarded_ws.get_extra_info("sockname"))
        self._forwarded_sendspin_connections[dialed_from] = _ForwardedSendspinConnection(
            forwarded_ws, is_own_api_connection, user_id, token_id
        )
        try:
            yield
        finally:
            self._forwarded_sendspin_connections.pop(dialed_from, None)

    def bind_forwarded_sendspin_player(
        self, connected_from: tuple[Any, ...] | None, player_id: str
    ) -> None:
        """
        Bind a Sendspin player to the API connections of the browser or app it runs in.

        The Sendspin provider calls this for every client that connects to its server. Only a
        client that came in over a connection this webserver forwards is bound.

        :param connected_from: The socket address the client connected from, when known.
        :param player_id: The id of the Sendspin player.
        """
        if connected_from is None:
            return
        forwarded = self._forwarded_sendspin_connections.get(_socket_address(connected_from))
        if forwarded is None:
            return
        forwarded.player_id = player_id
        if forwarded.is_own_api_connection is None:
            return
        for client in list(self.clients):
            if forwarded.is_own_api_connection(client):
                client.bind_sendspin_player(player_id)

    def bind_own_sendspin_player(self, client: WebsocketClientHandler) -> None:
        """
        Bind an API connection to the Sendspin player of the browser or app it belongs to.

        Call this when the connection signs in, as its player may have connected before it.

        :param client: The API connection that signed in.
        """
        for forwarded in self._forwarded_sendspin_connections.values():
            if forwarded.player_id is None or forwarded.is_own_api_connection is None:
                continue
            if forwarded.is_own_api_connection(client):
                client.bind_sendspin_player(forwarded.player_id)

    def create_preview_url(self, provider_instance_id_or_domain: str, item_id: str) -> str:
        """
        Return a short-lived path on this server that serves a preview clip of the given item.

        Relative on purpose: a client reaches this server through whatever address its own
        setup uses - Home Assistant ingress, a reverse proxy, or the remote connection - and
        the advertised base URL is not necessarily any of them.

        :param provider_instance_id_or_domain: Music provider that holds the item.
        :param item_id: Id of the item on that provider.
        """
        now = time.monotonic()
        # minting is the only regular traffic on this store, so it is where expired
        # tokens are swept as well
        for expired in [key for key, entry in self._preview_tokens.items() if entry[2] <= now]:
            del self._preview_tokens[expired]
        if len(self._preview_tokens) >= MAX_PREVIEW_TOKENS:
            # every token is still within its lifetime, so drop the oldest to make room
            # rather than letting a caller grow this without bound
            del self._preview_tokens[
                min(self._preview_tokens, key=lambda k: self._preview_tokens[k][2])
            ]
        token = secrets.token_urlsafe(16)
        self._preview_tokens[token] = (
            provider_instance_id_or_domain,
            item_id,
            now + PREVIEW_TOKEN_TTL,
        )
        return f"/preview?token={token}"

    async def serve_preview_stream(self, request: web.Request) -> web.StreamResponse:
        """Serve short preview sample."""
        if not (preview := self._resolve_preview_token(request.query.get("token", ""))):
            raise web.HTTPNotFound(reason="Unknown or expired preview token")
        provider_instance_id_or_domain, item_id = preview
        resp = web.StreamResponse(status=200, reason="OK", headers={"Content-Type": "audio/aac"})
        await resp.prepare(request)
        preview_stream = self.mass.streams.get_preview_stream(
            provider_instance_id_or_domain, item_id
        )
        # aclosing guarantees the preview stream (and the ffmpeg process behind it)
        # is torn down immediately when the client disconnects, instead of lingering
        # until garbage collection finalizes the abandoned generator.
        async with aclosing(preview_stream):
            async for chunk in preview_stream:
                await resp.write(chunk)
        return resp

    def _webrtc_session_user(self, session_id: str) -> User | None:
        """Return the authenticated user of the API session carrying a WebRTC gateway session."""
        for client in list(self.clients):
            if client.webrtc_session_id == session_id:
                return client.authenticated_user
        return None

    def _resolve_publish_state(
        self, bind_ip: str | None, publish_candidates: tuple[str, ...], protocol: str
    ) -> None:
        """
        Resolve the addresses and base URL to advertise for the given bind address.

        Reads ``self.publish_port``, so set that first.

        :param bind_ip: Address the webserver binds to (None or a wildcard means all interfaces).
        :param publish_candidates: Host addresses reachable from the local network, ranked.
        :param protocol: URL scheme the webserver serves.
        """
        self.bind_ip = bind_ip
        if bind_ip and bind_ip not in WILDCARD_BIND_IPS:
            self.publish_ip = bind_ip
        else:
            self.publish_ip = publish_candidates[0]
        self.publish_addresses = _get_publish_addresses(
            bind_ip, self.publish_ip, publish_candidates
        )
        self._auto_base_url = (
            f"{protocol}://{format_ip_for_url(self.publish_ip)}:{self.publish_port}"
        )

    async def _build_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Build this module's config entries."""
        ip_addresses = await get_ip_addresses(include_ipv6=True)
        return (
            ConfigEntry(
                key=CONF_SERVER_NAME,
                type=ConfigEntryType.STRING,
                default_value=_default_server_name(),
                # not required: clearing the value restores the default name
                required=False,
                requires_reload=False,
            ),
            ConfigEntry(
                key="webserver_warn",
                type=ConfigEntryType.ALERT,
                required=False,
                hidden=self._ssl_configured,
                depends_on=CONF_ENABLE_SSL,
                depends_on_value=False,
            ),
            ConfigEntry(
                key=CONF_BASE_URL,
                type=ConfigEntryType.STRING,
                default_value=CONF_VALUE_AUTO,
                advanced=True,
                requires_reload=False,
            ),
            ConfigEntry(
                key=CONF_EXTERNAL_URL,
                type=ConfigEntryType.STRING,
                required=False,
                advanced=True,
                requires_reload=False,
                validate=_is_valid_external_url,
            ),
            ConfigEntry(
                key=CONF_BIND_PORT,
                type=ConfigEntryType.INTEGER,
                default_value=DEFAULT_SERVER_PORT,
                advanced=True,
                requires_reload=True,
            ),
            ConfigEntry(
                key=CONF_ENABLE_SSL,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
                advanced=True,
                requires_reload=True,
            ),
            ConfigEntry(
                key="ssl_inactive_warn",
                type=ConfigEntryType.ALERT,
                required=False,
                hidden=not self._ssl_configured or self._ssl_active,
                advanced=True,
                depends_on=CONF_ENABLE_SSL,
            ),
            ConfigEntry(
                key=CONF_SSL_CERTIFICATE,
                type=ConfigEntryType.STRING,
                required=False,
                advanced=True,
                depends_on=CONF_ENABLE_SSL,
                requires_reload=True,
            ),
            ConfigEntry(
                key=CONF_SSL_PRIVATE_KEY,
                type=ConfigEntryType.SECURE_STRING,
                required=False,
                advanced=True,
                depends_on=CONF_ENABLE_SSL,
                requires_reload=True,
            ),
            ConfigEntry(
                key=CONF_ACTION_VERIFY_SSL,
                type=ConfigEntryType.ACTION,
                action=CONF_ACTION_VERIFY_SSL,
                advanced=True,
                depends_on=CONF_ENABLE_SSL,
                required=False,
            ),
            ConfigEntry(
                key=CONF_BIND_IP,
                type=ConfigEntryType.STRING,
                default_value=DEFAULT_HOST,
                options=[ConfigValueOption(x, title=x) for x in {DEFAULT_HOST, *ip_addresses}],
                category="generic",
                advanced=True,
                requires_reload=True,
            ),
        )

    async def _handle_cors_preflight(self, request: web.Request) -> web.Response:
        """Handle CORS preflight OPTIONS request."""
        return web.Response(
            status=200,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, Authorization",
                "Access-Control-Max-Age": "86400",  # Cache preflight for 24 hours
            },
        )

    async def _handle_server_info(self, request: web.Request) -> web.Response:
        """Handle request for server info."""
        server_info = self.mass.get_server_info()
        # Add CORS headers to allow frontend to call from any origin
        return web.json_response(
            server_info.to_dict(),
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, Authorization",
            },
        )

    async def _handle_ws_client(self, request: web.Request) -> web.WebSocketResponse:
        connection = WebsocketClientHandler(self, request)
        if lang := request.headers.get("Accept-Language"):
            self.mass.metadata.set_default_preferred_language(lang.split(",")[0])
        try:
            self.clients.add(connection)
            return await connection.handle_client()
        finally:
            self.clients.discard(connection)

    async def _handle_jsonrpc_api_command(self, request: web.Request) -> web.Response:
        """Handle incoming JSON RPC API command."""
        # These requests carry no connection identity, so the peer address is all an
        # unauthenticated handler has to tell one caller apart from another.
        set_current_peer_address(request.remote)
        # Fail early if we don't have any users yet
        if not self.auth.has_users:
            return web.Response(status=503, text="Setup required")
        if not request.can_read_body:
            return web.Response(status=400, text="Body required")
        cmd_data = await request.read()
        if self.logger.isEnabledFor(VERBOSE_LOG_LEVEL):
            self.logger.log(
                VERBOSE_LOG_LEVEL, "Received on JSONRPC API: %s", redact_json_secrets(cmd_data)
            )
        try:
            command_msg = CommandMessage.from_json(cmd_data)
        except ValueError:
            error = "Invalid JSON"
            self.logger.error("Unhandled JSONRPC API error: %s", error)
            return web.Response(status=400, text=error)
        except MissingField as e:
            # be forgiving if message_id is missing
            cmd_data_dict = json_loads(cmd_data)
            if e.field_name == "message_id" and "command" in cmd_data_dict:
                cmd_data_dict["message_id"] = "unknown"
                command_msg = CommandMessage.from_dict(cmd_data_dict)
            else:
                error = f"Missing field in JSON: {e.field_name}"
                self.logger.error("Unhandled JSONRPC API error: %s", error)
                return web.Response(status=400, text="Invalid JSON: missing required field")

        # work out handler for the given path/command
        handler = self.mass.command_handlers.get(command_msg.command)
        if handler is None:
            error = f"Invalid Command: {command_msg.command}"
            self.logger.error("Unhandled JSONRPC API error: %s", error)
            return await self._error_response(
                request, 400, api_error_message(command_msg.message_id, InvalidCommand(error))
            )

        # Check authentication if required
        if error_response := await self._authenticate_api_command(
            request, handler, command_msg.message_id
        ):
            return error_response
        set_request_priority(RequestPriority.NORMAL)

        try:
            # handle the optional impersonation argument for impersonation-enabled commands
            if handler.allow_impersonation and command_msg.args:
                if impersonation_user := await resolve_command_impersonation(
                    self.mass, command_msg.args, handler.required_scope
                ):
                    set_impersonated_user(impersonation_user)
            try:
                args = parse_arguments(handler.signature, handler.type_hints, command_msg.args)
            except (LookupError, TypeError, ValueError) as err:
                return await self._invalid_arguments_response(request, command_msg, err)
            result: Any = run_api_command(self.mass, handler, args)
            if hasattr(result, "__anext__"):
                # handle async generator (for really large listings)
                result = [item async for item in result]
            elif inspect.iscoroutine(result):
                result = await result
            # Determine the UI locale for this request from the HTTP headers and warm it up
            # so localized strings can be injected during dict serialization without disk I/O.
            locale = _locale_from_request(request)
            await self.mass.translations.ensure_locale_loaded(locale)
            return self._localized_json_response(result, locale)
        except MusicAssistantError as e:
            self.logger.warning("%s: %s", command_msg.command, e)
            return await self._command_error_response(request, command_msg.message_id, e)
        except Exception as e:
            # Return clean error message without stacktrace
            error_type = type(e).__name__
            error_msg = str(e)
            error = f"{error_type}: {error_msg}"
            self.logger.exception("Error executing command %s: %s", command_msg.command, error)
            return await self._error_response(
                request,
                500,
                ErrorResultMessage(command_msg.message_id, 999, "Internal server error"),
            )

    async def _authenticate_api_command(
        self, request: web.Request, handler: APICommandHandler, message_id: str
    ) -> web.Response | None:
        """
        Authenticate the request and check the handler's required scope.

        Sets the authenticated user in context and returns an error response
        if authentication or the scope check failed, None otherwise.
        """
        if not (handler.authenticated or handler.required_scope):
            return None
        auth_headers = {"WWW-Authenticate": 'Bearer realm="Music Assistant"'}
        try:
            user = await get_authenticated_user(request)
        except Exception:
            self.logger.exception("Authentication error")
            return await self._error_response(
                request,
                401,
                api_error_message(message_id, AuthenticationFailed("Authentication failed")),
                auth_headers,
            )

        if not user:
            return await self._error_response(
                request,
                401,
                api_error_message(message_id, AuthenticationRequired("Authentication required")),
                auth_headers,
            )

        # Set user and token in context and check the required scope
        set_current_user(user)
        auth_header = request.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            set_current_token(auth_header[7:])
        if handler.required_scope and not has_scope(user, handler.required_scope):
            error = InsufficientPermissions(
                f"This command requires the {handler.required_scope_label} scope"
            )
            return await self._error_response(request, 403, api_error_message(message_id, error))
        return None

    async def _command_error_response(
        self, request: web.Request, message_id: str, error: MusicAssistantError
    ) -> web.Response:
        """
        Answer an API command that raised the given error.

        :param request: The request of the command.
        :param message_id: The id of the command.
        :param error: The error the command raised.
        """
        headers = None
        if isinstance(error, ResourceTemporarilyUnavailable) and error.backoff_time:
            headers = {"Retry-After": str(math.ceil(error.backoff_time))}
        return await self._error_response(
            request, _error_status(error), api_error_message(message_id, error), headers
        )

    async def _invalid_arguments_response(
        self, request: web.Request, command_msg: CommandMessage, error: Exception
    ) -> web.Response:
        """
        Answer an API command whose arguments could not be parsed.

        :param request: The request of the command.
        :param command_msg: The command.
        :param error: The error the argument parser raised.
        """
        # like the websocket, answer with the parser's own text and no translation
        self.logger.warning("%s: %s", command_msg.command, error)
        # str() of a KeyError quotes its message
        details = error.args[0] if isinstance(error, KeyError) and error.args else str(error)
        return await self._error_response(
            request,
            400,
            ErrorResultMessage(command_msg.message_id, InvalidDataError.error_code, details),
        )

    async def _error_response(
        self,
        request: web.Request,
        status: int,
        error: ErrorResultMessage,
        headers: dict[str, str] | None = None,
    ) -> web.Response:
        """
        Answer an API command with an error, localized like the websocket API does.

        :param request: The request of the command.
        :param status: The HTTP status of the response.
        :param error: The error to send in the body.
        :param headers: Extra headers of the response.
        """
        locale = _locale_from_request(request)
        await self.mass.translations.ensure_locale_loaded(locale)
        return self._localized_json_response(error, locale, status, headers)

    def _localized_json_response(
        self,
        result: Any,
        locale: str | None,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> web.Response:
        """
        Serialize a command result to a JSON response the way an API client receives it.

        The result is serialized inside api_output_context for the given locale, which injects
        ``proxy_id``, localizes human-readable fields and names each queue by its player.
        """
        with api_output_context(self.mass, locale):
            return web.json_response(result, status=status, headers=headers, dumps=json_dumps)

    async def _handle_api_intro(self, request: web.Request) -> web.Response:
        """Handle request for API introduction/documentation page."""
        intro_html_path = str(RESOURCES_DIR.joinpath("api_docs.html"))
        # Read the template
        async with aiofiles.open(intro_html_path) as f:
            html_content = await f.read()

        # Replace placeholders (escape values to prevent XSS)
        html_content = html_content.replace("{VERSION}", html.escape(self.mass.version))
        html_content = html_content.replace("{BASE_URL}", html.escape(self.base_url))
        html_content = html_content.replace("{SERVER_HOST}", html.escape(request.host))

        return web.Response(text=html_content, content_type="text/html")

    async def _handle_openapi_spec(self, request: web.Request) -> web.Response:
        """Handle request for OpenAPI specification (generated on-the-fly)."""
        spec = generate_openapi_spec(
            self.mass.command_handlers, server_url=self.base_url, version=self.mass.version
        )
        return web.json_response(spec)

    async def _handle_commands_reference(self, request: web.Request) -> web.FileResponse:
        """Handle request for commands reference page."""
        commands_html_path = str(RESOURCES_DIR.joinpath("commands_reference.html"))
        return await self._server.serve_static(commands_html_path, request)

    async def _handle_commands_json(self, request: web.Request) -> web.Response:
        """Handle request for commands JSON data (generated on-the-fly)."""
        commands_data = generate_commands_json(self.mass.command_handlers)
        return web.json_response(commands_data)

    async def _handle_schemas_reference(self, request: web.Request) -> web.FileResponse:
        """Handle request for schemas reference page."""
        schemas_html_path = str(RESOURCES_DIR.joinpath("schemas_reference.html"))
        return await self._server.serve_static(schemas_html_path, request)

    async def _handle_schemas_json(self, request: web.Request) -> web.Response:
        """Handle request for schemas JSON data (generated on-the-fly)."""
        schemas_data = generate_schemas_json(self.mass.command_handlers)
        return web.json_response(schemas_data)

    async def _handle_swagger_ui(self, request: web.Request) -> web.FileResponse:
        """Handle request for Swagger UI."""
        swagger_html_path = str(RESOURCES_DIR.joinpath("swagger_ui.html"))
        return await self._server.serve_static(swagger_html_path, request)

    async def _render_error_page(
        self,
        error_message: str,
        status: int = 403,
        *,
        title: str = "Access Denied",
        back_url: str = "/",
        back_label: str = "Go to Home",
        root: str = "",
    ) -> web.Response:
        """
        Render a user-friendly error page with the given message.

        :param error_message: The error message to display to the user.
        :param status: HTTP status code for the response.
        :param title: The title above the message.
        :param back_url: The (validated) address the button leads to.
        :param back_label: The text of the button.
        :param root: The relative path from the page to the root of the server.
        """
        page = await render_template(
            "error.html",
            {
                "{TITLE}": html.escape(title),
                "{MESSAGE}": html.escape(error_message),
                "{BACK_URL}": html.escape(back_url),
                "{BACK_LABEL}": html.escape(back_label),
                "{ROOT}": html.escape(root),
            },
        )
        return web.Response(text=page, content_type="text/html", status=status)

    async def _handle_index(self, request: web.Request) -> web.StreamResponse:
        """Handle request for index page (Vue frontend)."""
        is_ingress_request = is_request_from_ingress_proxy(request)

        if (not self.auth.has_users or not self.mass.config.onboard_done) and is_ingress_request:
            # a non-admin user tries to access the index via HA ingress
            # while we're not yet onboarded, prevent that as it leads to a bad UX
            ingress_user_id = request.headers.get("X-Remote-User-ID", "")
            role = await get_ha_user_role(self.mass, ingress_user_id)
            if role != UserRole.ADMIN:
                return await self._render_error_page(
                    "Administrator permissions are required to complete the initial setup. "
                    "Please ask a Home Assistant administrator to complete the setup first."
                )
            # NOTE: For ingress admin user,
            # we allow access to index, user will be auto created and then forwarded to the
            # frontend (which will take care of onboarding)

        if not self.auth.has_users and not is_ingress_request:
            # non ingress request and no users yet, redirect to setup; the query
            # travels along as sent, so a reload keeps a client's return_url and device_name
            query = request.rel_url.raw_query_string
            location = f"setup?{query}" if query else "setup"
            return web.Response(status=302, headers={"Location": location})

        # Serve the Vue frontend index.html
        return await self._server.serve_static(self._index_path, request)

    async def _handle_login_page(self, request: web.Request) -> web.Response:
        """Handle request for login page (external client OAuth callback scenario)."""
        if not self.auth.has_users:
            # not yet onboarded (no first admin user exists), redirect to setup with the
            # client's hand-back, re-encoded so a return url with a query of its own survives;
            # the setup hands back a token, so not for a client that expects a one-time code
            hand_back = {
                key: value
                for key in ("return_url", "device_name")
                if (value := request.query.get(key)) and not request.query.get("code_challenge")
            }
            setup_url = str(URL("/setup").with_query(hand_back))
            return web.Response(status=302, headers={"Location": setup_url})
        return_url = request.query.get("return_url")
        if not return_url:
            # no client waits for the sign-in: the web app signs in itself and reads a join code
            query = request.rel_url.raw_query_string
            location = f"./?{query}" if query else "./"
            return web.Response(status=302, headers={"Location": location})
        # Serve login page for external clients
        consent_card = ""
        _, category = is_allowed_redirect_url(return_url, request, self.base_url, self.external_url)
        if category == "external":
            # Continue has no address of its own, the page signs in when it is clicked
            consent_card = await self._render_consent_card(return_url, None, "#")
        page = await render_template("login.html", {"{CONSENT_CARD}": consent_card})
        return web.Response(
            text=page,
            content_type="text/html",
            headers=SIGN_IN_CONSENT_HEADERS if consent_card else None,
        )

    async def _handle_auth_login(self, request: web.Request) -> web.Response:
        """
        Handle login request.

        A login with a return_url that is valid but not trusted is answered with
        confirm_return_url and no token, until the request holds return_url_confirmed.
        With a code_challenge the return_url gets a one-time code (auth/exchange) and no token
        is made.
        """
        # Block until onboarding is complete
        if not self.auth.has_users:
            return web.json_response(
                {"success": False, "error": "Setup required"},
                status=403,
                headers={
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Methods": "POST, OPTIONS",
                    "Access-Control-Allow-Headers": "Content-Type, Authorization",
                },
            )

        try:
            if not request.can_read_body:
                return web.Response(status=400, text="Body required")

            try:
                body = await request.json()
            except json.JSONDecodeError, UnicodeDecodeError, LookupError:
                body = None
            # an undecodable or non-object body is a client error, not a server fault
            if not isinstance(body, dict):
                return web.Response(
                    status=400,
                    text="Invalid request body",
                    headers={
                        "Access-Control-Allow-Origin": "*",
                        "Access-Control-Allow-Methods": "POST, OPTIONS",
                        "Access-Control-Allow-Headers": "Content-Type, Authorization",
                    },
                )
            provider_id = body.get("provider_id", "builtin")  # Default to built-in provider
            credentials = body.get("credentials", {})
            return_url = body.get("return_url")  # Optional return URL for redirect after login
            code_challenge = body.get("code_challenge")
            if error := _get_code_challenge_error(
                code_challenge, body.get("code_challenge_method"), return_url
            ):
                return web.json_response(
                    {"success": False, "error": error},
                    status=400,
                    headers={
                        "Access-Control-Allow-Origin": "*",
                        "Access-Control-Allow-Methods": "POST, OPTIONS",
                        "Access-Control-Allow-Headers": "Content-Type, Authorization",
                    },
                )

            # Authenticate with provider
            auth_result = await self.auth.authenticate_with_credentials(provider_id, credentials)

            if not auth_result.success or not auth_result.user:
                return web.json_response(
                    {"success": False, "error": auth_result.error},
                    status=401,
                    headers={
                        "Access-Control-Allow-Origin": "*",
                        "Access-Control-Allow-Methods": "POST, OPTIONS",
                        "Access-Control-Allow-Headers": "Content-Type, Authorization",
                    },
                )

            if return_url:
                # SECURITY (GHSA-j369-4c4w-7qmq): a token only goes to an address that is trusted
                # or that the user agreed to. is_allowed_redirect_url returns (True, "external")
                # for any other valid URL, so checking is_valid alone is not enough.
                is_valid, category = is_allowed_redirect_url(
                    return_url, request, self.base_url, self.external_url
                )
                if not is_valid:
                    return web.Response(status=400, text="Invalid return_url")
                if category != "trusted" and body.get("return_url_confirmed") is not True:
                    return web.json_response(
                        {"success": True, "confirm_return_url": True},
                        headers={
                            "Access-Control-Allow-Origin": "*",
                            "Access-Control-Allow-Methods": "POST, OPTIONS",
                            "Access-Control-Allow-Headers": "Content-Type, Authorization",
                        },
                    )

                if code_challenge:
                    state, code = self.auth.issue_sign_in_code(
                        provider_id, auth_result.user, return_url, code_challenge
                    )
                    return web.json_response(
                        {
                            "success": True,
                            "redirect_to": build_code_redirect_url(
                                return_url, code, {"state": state}
                            ),
                        },
                        headers={
                            "Access-Control-Allow-Origin": "*",
                            "Access-Control-Allow-Methods": "POST, OPTIONS",
                            "Access-Control-Allow-Headers": "Content-Type, Authorization",
                        },
                    )

            # Create token for user
            device_name = body.get(
                "device_name", f"{request.headers.get('User-Agent', 'Unknown')[:50]}"
            )
            token = await self.auth.create_token(auth_result.user, device_name)

            # Prepare response data
            response_data = {
                "success": True,
                "token": token,
                "user": with_derived_provider_filter(self.mass, auth_result.user).to_dict(),
            }

            # If return_url provided, append code parameter and return as redirect_to
            if return_url:
                redirect_url = build_code_redirect_url(return_url, token)

                response_data["redirect_to"] = redirect_url
                self.logger.debug(
                    "Login successful, returning redirect_to: %s",
                    redirect_url.replace(token, "***TOKEN***"),
                )

            # Add CORS headers to allow login from any origin
            return web.json_response(
                response_data,
                headers={
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Methods": "POST, OPTIONS",
                    "Access-Control-Allow-Headers": "Content-Type, Authorization",
                },
            )
        except RateLimited as err:
            return web.json_response(
                {"success": False, "error": str(err)},
                status=429,
                headers={
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Methods": "POST, OPTIONS",
                    "Access-Control-Allow-Headers": "Content-Type, Authorization",
                },
            )
        except Exception:
            self.logger.exception("Error during login")
            return web.json_response(
                {"success": False, "error": "Login failed"},
                status=500,
                headers={
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Methods": "POST, OPTIONS",
                    "Access-Control-Allow-Headers": "Content-Type, Authorization",
                },
            )

    async def _handle_auth_logout(self, request: web.Request) -> web.Response:
        """Handle logout request."""
        user = await get_authenticated_user(request)
        if not user:
            return web.Response(status=401, text="Not authenticated")

        # Get token from request
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:]
            # Find and revoke the token
            token_hash = hashlib.sha256(token.encode()).hexdigest()
            token_row = await self.auth.database.get_row("auth_tokens", {"token_hash": token_hash})
            if token_row:
                await self.auth.database.delete("auth_tokens", {"token_id": token_row["token_id"]})

                # Disconnect any WebSocket connections using this token
                self.disconnect_websockets_for_token(token_row["token_id"])

        return web.json_response({"success": True})

    async def _handle_auth_me(self, request: web.Request) -> web.Response:
        """Handle request for current user information."""
        user = await get_authenticated_user(request)
        if not user:
            return web.Response(status=401, text="Not authenticated")

        return web.json_response(with_derived_provider_filter(self.mass, user).to_dict())

    async def _handle_auth_providers(self, request: web.Request) -> web.Response:
        """Handle request for available login providers."""
        try:
            providers = await self.auth.get_login_providers()
            return web.json_response(providers)
        except Exception:
            self.logger.exception("Error getting auth providers")
            return web.json_response({"error": "Failed to get auth providers"}, status=500)

    async def _handle_auth_authorize(self, request: web.Request) -> web.Response:
        """Handle OAuth authorization request."""
        try:
            provider_id = request.query.get("provider_id")
            return_url = request.query.get("return_url")

            self.logger.debug(
                "OAuth authorize request: provider_id=%s, return_url=%s", provider_id, return_url
            )

            if not provider_id:
                return web.Response(status=400, text="provider_id required")

            # Validate return_url if provided
            if return_url:
                is_valid, _ = is_allowed_redirect_url(
                    return_url, request, self.base_url, self.external_url
                )
                if not is_valid:
                    return web.Response(status=400, text="Invalid return_url")

            code_challenge = request.query.get("code_challenge")
            if error := _get_code_challenge_error(
                code_challenge, request.query.get("code_challenge_method"), return_url
            ):
                return web.Response(status=400, text=error)

            transport = (
                AuthTransport.INGRESS
                if is_request_from_ingress_proxy(request)
                else AuthTransport.DIRECT
            )
            started = await self.auth.get_authorization_url(
                provider_id,
                return_url,
                transport=transport,
                code_challenge=code_challenge,
                from_sign_in_page=True,
            )
            if not started:
                return web.Response(
                    status=400, text="Provider does not support OAuth or is not configured"
                )

            return web.json_response({"authorization_url": started[0]})
        except LoginFlowError as err:
            return web.Response(status=400, text=str(err))
        except RateLimited:
            return web.Response(status=429, text="Too many sign-ins are pending, try again later")
        except Exception:
            self.logger.exception("Error during OAuth authorization")
            return web.json_response({"error": "Authorization failed"}, status=500)

    async def _handle_auth_callback(self, request: web.Request) -> web.Response:
        """Handle OAuth callback."""
        try:
            code = request.query.get("code")
            state = request.query.get("state")

            if error := request.query.get("error"):
                refused = (
                    self.auth.refuse_sign_in(state)
                    if state
                    else AuthResult(success=False, error="The sign-in was cancelled or refused")
                )
                self.logger.warning("Sign-in not completed, provider returned: %r", error[:100])
                return await self._answer_failed_sign_in(request, state, refused)

            if not code or not state:
                return web.Response(status=400, text="code and state required")

            auth_result = await self.auth.handle_oauth_callback(
                code, state, request.query.get("iss")
            )

            if auth_result.success and auth_result.purpose == "test":
                return web.Response(text=SIGN_IN_TEST_DONE_HTML, content_type="text/html")

            return await self._answer_sign_in(request, state, auth_result)
        except Exception:
            self.logger.exception("Error during OAuth callback")
            return await self._render_sign_in_error_page(
                "Something went wrong while signing in. Please try again.", status=500
            )

    async def _handle_passkey_page(self, request: web.Request) -> web.Response:
        """Handle request for the page that signs in with a passkey."""
        return await self._render_passkey_page(request.query.get("state", ""))

    async def _handle_passkey_answer(self, request: web.Request) -> web.Response:
        """Handle the answer of the page that signs in with a passkey."""
        state = request.query.get("state", "")
        form: Mapping[str, Any] = {}
        try:
            form = await request.post()
        except web.HTTPException:
            raise
        except Exception as err:  # noqa: BLE001 - a malformed form can raise about anything
            # handled as an answer without a passkey
            self.logger.debug("Unreadable answer of the passkey page: %s", type(err).__name__)
        try:
            try:
                credential = json_loads(str(form.get("credential", "")))
            except ValueError:
                credential = None
            result = await self.auth.finish_passkey_page_sign_in(
                state,
                str(form.get("challenge_id", "")),
                credential if isinstance(credential, dict) else {},
            )
            if not result.success and self.auth.get_passkey_page_sign_in(state):
                throttled = result.translation_key == RateLimited.translation_key
                return await self._render_passkey_page(
                    state, result.error, status=429 if throttled else 400
                )
            return await self._answer_sign_in(request, state, result)
        except Exception:
            self.logger.exception("Error during a sign-in with a passkey")
            return await self._render_sign_in_error_page(
                "Something went wrong while signing in. Please try again.", status=500
            )

    async def _render_passkey_page(
        self, state: str, error: str | None = None, status: int = 200
    ) -> web.Response:
        """
        Render the page that signs in with a passkey.

        :param state: The state of the sign-in the page is for.
        :param error: Why the previous try failed, if any.
        :param status: HTTP status code for the response.
        """
        pending = self.auth.get_passkey_page_sign_in(state)
        if not pending:
            return await self._render_sign_in_error_page(SIGN_IN_EXPIRED_MESSAGE)
        origin = str(URL(pending.redirect_uri).origin())
        nonce = secrets.token_urlsafe(16)
        page = await render_template(
            "passkey_sign_in.html",
            {
                "{PAGE_URL}": html.escape(
                    build_query_redirect_url(pending.redirect_uri, {"state": state})
                ),
                "{CANCEL_URL}": html.escape(
                    build_query_redirect_url("callback", {"error": "access_denied", "state": state})
                ),
                "{ORIGIN}": html.escape(origin),
                "{SCRIPT_ORIGIN}": _serialize_script_value(origin),
                "{STATE}": html.escape(state),
                "{ERROR}": html.escape(error or ""),
                "{ERROR_CLASS}": " show" if error else "",
                "{NONCE}": nonce,
            },
        )
        # no form-action: it would also hold for the redirect that returns to the client
        content_security_policy = (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'self'; img-src 'self'; "
            "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'"
        )
        return web.Response(
            text=page,
            content_type="text/html",
            status=status,
            headers={**SIGN_IN_CONSENT_HEADERS, "Content-Security-Policy": content_security_policy},
        )

    async def _answer_sign_in(
        self, request: web.Request, state: str, auth_result: AuthResult
    ) -> web.Response:
        """
        Answer the browser that completed a redirect sign-in, or failed to.

        :param request: The request the browser returned with.
        :param state: The state of the sign-in.
        :param auth_result: The result of the sign-in.
        """
        if auth_result.success and auth_result.authorization_code:
            return await self._hand_back_authorization_code(request, state, auth_result)

        if not auth_result.success or not auth_result.user:
            return await self._answer_failed_sign_in(request, state, auth_result)

        # Create token
        device_name = f"OAuth ({auth_result.provider_id})"
        token = await self.auth.create_token(auth_result.user, device_name)

        # Determine redirect URL (use return_url from OAuth flow or default to root)
        final_redirect_url = auth_result.return_url or "/"
        consent_card = ""

        # Validate redirect URL for security
        if auth_result.return_url:
            is_valid, category = is_allowed_redirect_url(
                auth_result.return_url, request, self.base_url, self.external_url
            )
            if not is_valid:
                self.logger.warning("Invalid return_url blocked: %s", auth_result.return_url)
                final_redirect_url = "/"
            elif category == "external":
                # External domain - require user consent
                consent_card = await self._render_consent_card(
                    auth_result.return_url,
                    state,
                    build_code_redirect_url(auth_result.return_url, token),
                )
        final_redirect_url = build_code_redirect_url(final_redirect_url, token)

        success_html = await render_template(
            "oauth_callback.html",
            {
                "{CONSENT_CARD}": consent_card,
                "{REQUIRES_CONSENT}": "true" if consent_card else "false",
                "{TOKEN}": _serialize_script_value(token),
                "{REDIRECT_URL}": _serialize_script_value(final_redirect_url),
            },
        )
        return web.Response(
            text=success_html,
            content_type="text/html",
            headers=SIGN_IN_CONSENT_HEADERS if consent_card else None,
        )

    async def _hand_back_authorization_code(
        self, request: web.Request, state: str, result: AuthResult
    ) -> web.Response:
        """
        Send the browser back to the client of a sign-in with its one-time code.

        :param request: The callback request.
        :param state: The state of the sign-in.
        :param result: The result of the sign-in, with its one-time code.
        """
        return_url = result.return_url or ""
        is_valid, category = is_allowed_redirect_url(
            return_url, request, self.base_url, self.external_url
        )
        if not is_valid or not result.authorization_code:
            return await self._render_sign_in_error_page("Invalid return_url")
        redirect_url = build_code_redirect_url(
            return_url, result.authorization_code, {"state": state}
        )
        is_link = result.purpose == "link"
        # a sign-in to link goes unasked only to this server itself or to the mobile app
        if category == "trusted" and (
            not is_link
            or is_own_redirect_url(return_url, request, self.base_url, self.external_url)
        ):
            return web.Response(status=302, headers={"Location": redirect_url})
        consent_card = await self._render_consent_card(
            return_url, state, redirect_url, is_link=is_link
        )
        page = await render_template("sign_in_consent.html", {"{CONSENT_CARD}": consent_card})
        return web.Response(text=page, content_type="text/html", headers=SIGN_IN_CONSENT_HEADERS)

    async def _render_consent_card(
        self, return_url: str, state: str | None, continue_url: str, *, is_link: bool = False
    ) -> str:
        """
        Return the HTML that asks whether a sign-in may go to an address.

        :param return_url: The validated http(s) URL the client returns to.
        :param state: The state of the sign-in, if the server gave it one.
        :param continue_url: The URL that hands the sign-in over.
        :param is_link: Whether the sign-in adds an account to a user.
        """
        cancel_query = {
            "error": "access_denied",
            "error_description": "The sign-in was cancelled",
        }
        if state:
            cancel_query["state"] = state
        cancel_url = build_query_redirect_url(return_url, cancel_query)
        address = str(URL(return_url).origin())
        return await render_template(
            "sign_in_consent_card.html",
            {
                **SIGN_IN_CONSENT_TEXTS["link" if is_link else "login"],
                "{ADDRESS}": html.escape(address),
                "{CONTINUE_URL}": html.escape(continue_url),
                "{CANCEL_URL}": html.escape(cancel_url),
                "{HINT}": SIGN_IN_CONSENT_HINT_HTML if _is_valid_external_url(address) else "",
            },
        )

    async def _answer_failed_sign_in(
        self, request: web.Request, state: str | None, result: AuthResult
    ) -> web.Response:
        """
        Tell the client of a sign-in why it failed, else the user on a page that leads back to it.

        :param request: The callback request.
        :param state: The state of the sign-in, if the browser returned with one.
        :param result: The failed sign-in.
        """
        reason = result.error or "Unknown error"
        if not result.return_url:
            return await self._render_sign_in_error_page(reason)
        is_valid, category = is_allowed_redirect_url(
            result.return_url, request, self.base_url, self.external_url
        )
        if not is_valid:
            return await self._render_sign_in_error_page(reason)
        if result.from_sign_in_page and not result.uses_one_time_code:
            # its return_url is the callback of a client, which only a sign-in leads to
            sign_in_page = str(URL("/login").with_query(return_url=result.return_url))
            return await self._render_sign_in_error_page(
                reason, back_url=sign_in_page, back_label="Back to the sign-in page"
            )
        if category != "trusted":
            origin = str(URL(result.return_url).origin())
            return await self._render_sign_in_error_page(
                reason, back_url=result.return_url, back_label=f"Back to {origin}"
            )
        if not state or not result.uses_one_time_code:
            return await self._render_sign_in_error_page(reason, back_url=result.return_url)
        redirect_url = build_query_redirect_url(
            result.return_url,
            {
                "error": result.translation_key or "authentication_failed",
                "error_description": reason,
                "state": state,
            },
        )
        return web.Response(status=302, headers={"Location": redirect_url})

    async def _render_sign_in_error_page(
        self,
        reason: str,
        status: int = 400,
        *,
        back_url: str = "/",
        back_label: str = "Back to Music Assistant",
    ) -> web.Response:
        """
        Render the error page of a sign-in that failed at the callback.

        :param reason: Why the sign-in failed.
        :param status: HTTP status code for the response.
        :param back_url: The (validated) address that leads back.
        :param back_label: The text of the button that leads back.
        """
        return await self._render_error_page(
            reason,
            status,
            title="Sign-in failed",
            back_url=back_url,
            back_label=back_label,
            root="../",
        )

    async def _handle_setup_page(self, request: web.Request) -> web.StreamResponse:
        """Handle request for the first-time setup page (the frontend's account step)."""
        # Setup forwards the admin token here with no consent step, so require a trusted destination.
        return_url = request.query.get("return_url")
        if return_url:
            _, category = is_allowed_redirect_url(
                return_url, request, self.base_url, self.external_url
            )
            if category != "trusted":
                return web.Response(status=400, text="Invalid return_url")

        if self.auth.has_users:
            # this should not happen, but guard anyways
            return await self._render_error_page("Setup has already been completed.")

        if not self._setup_window_open():
            return await self._render_error_page(SETUP_TIMED_OUT_MESSAGE)

        # the frontend recognizes the setup page by its path and opens the setup
        # wizard on the account step, so serve the app itself here
        return await self._server.serve_static(self._index_path, request)

    async def _handle_setup(self, request: web.Request) -> web.Response:
        """Handle first-time setup request to create admin user (non-ingress only)."""
        if self.auth.has_users:
            # a conflict tells the frontend the admin exists, so it offers the sign-in
            # instead of another attempt
            return web.json_response(
                {"success": False, "error": "Setup already completed"}, status=409
            )

        if not self._setup_window_open():
            return web.json_response(
                {"success": False, "error": SETUP_TIMED_OUT_MESSAGE}, status=403
            )

        if not request.can_read_body:
            return web.Response(status=400, text="Body required")

        try:
            body = await request.json()
        except json.JSONDecodeError, UnicodeDecodeError, LookupError:
            body = None
        # an undecodable or non-object body is a client error, not a server fault
        if not isinstance(body, dict):
            return web.Response(status=400, text="Invalid request body")
        username = body.get("username", "")
        password = body.get("password", "")
        display_name = body.get("display_name")
        device_name = body.get("device_name")
        if not (
            isinstance(username, str)
            and isinstance(password, str)
            and (display_name is None or isinstance(display_name, str))
            and (device_name is None or isinstance(device_name, str))
        ):
            return web.Response(status=400, text="Invalid request body")
        username = username.strip()
        display_name = (display_name or "").strip() or None

        # Validation
        if len(username) < 2:
            return web.json_response(
                {"success": False, "error": "Username must be at least 2 characters"}, status=400
            )

        if len(password) < 8:
            return web.json_response(
                {"success": False, "error": "Password must be at least 8 characters"}, status=400
            )

        try:
            builtin_provider = self.auth.login_providers.get("builtin")
            if not builtin_provider:
                return web.json_response(
                    {"success": False, "error": "Built-in auth provider not available"},
                    status=500,
                )

            if not isinstance(builtin_provider, BuiltinLoginProvider):
                return web.json_response(
                    {"success": False, "error": "Built-in provider configuration error"},
                    status=500,
                )

            user = await self._create_first_admin(
                builtin_provider, username, password, display_name
            )
            if user is None:
                return web.json_response(
                    {"success": False, "error": "Setup already completed"}, status=409
                )

            # Create token for the new admin
            if not device_name:
                device_name = f"Setup ({request.headers.get('User-Agent', 'Unknown')[:50]})"
            token = await self.auth.create_token(user, device_name)

            self.logger.info("First admin user created: %s", username)

            # Return token - frontend will complete onboarding via config/onboard_complete
            response_data: dict[str, Any] = {
                "success": True,
                "token": token,
                "user": with_derived_provider_filter(self.mass, user).to_dict(),
            }

            # Only forward the token to a trusted destination (no consent step here).
            return_url = body.get("return_url")
            if return_url and isinstance(return_url, str):
                _, category = is_allowed_redirect_url(
                    return_url, request, self.base_url, self.external_url
                )
                if category == "trusted":
                    response_data["redirect_to"] = build_code_redirect_url(
                        return_url, token, {"onboard": "true"}
                    )
                else:
                    self.logger.warning("Ignoring untrusted setup return_url: %s", return_url)

            return web.json_response(response_data)

        except Exception as e:
            self.logger.exception("Error during setup")
            return web.json_response(
                {"success": False, "error": f"Setup failed: {e!s}"}, status=500
            )

    async def _create_first_admin(
        self,
        provider: BuiltinLoginProvider,
        username: str,
        password: str,
        display_name: str | None,
    ) -> User | None:
        """
        Create the first admin account, or return None when the server already has a user.

        Attempts that arrive together are taken one at a time, so only one of them makes the admin.

        :param provider: The builtin login provider that stores the password.
        :param username: The username of the admin.
        :param password: The password of the admin.
        :param display_name: The display name of the admin, if any.
        """
        async with self._setup_lock:
            if self.auth.has_users:
                return None
            return await provider.create_user_with_password(
                username, password, role=UserRole.ADMIN, display_name=display_name
            )

    def _setup_window_open(self) -> bool:
        """Return whether the first-time setup still accepts the first admin."""
        return time.monotonic() < self._setup_deadline

    def _resolve_preview_token(self, token: str) -> tuple[str, str] | None:
        """Return the provider and item a preview token grants, or None when it is not valid."""
        if not token or not (entry := self._preview_tokens.get(token)):
            return None
        provider_instance_id_or_domain, item_id, expires = entry
        if time.monotonic() >= expires:
            del self._preview_tokens[token]
            return None
        return provider_instance_id_or_domain, item_id

    def _disconnect_websockets(
        self, predicate: Callable[[WebsocketClientHandler], bool], reason: str
    ) -> None:
        """
        Disconnect every live WebSocket client the given predicate selects.

        :param predicate: Returns True for each client that must be disconnected.
        :param reason: What ended the sessions, included in the log message.
        """
        for client in list(self.clients):
            if not predicate(client):
                continue
            user = client.authenticated_user
            self.logger.warning(
                "Disconnecting WebSocket client due to %s: %s",
                reason,
                user.username if user else "unknown",
            )
            client.cancel()

    def _close_forwarded_sendspin_connections(
        self, predicate: Callable[[_ForwardedSendspinConnection], bool]
    ) -> None:
        """
        Close every forwarded Sendspin connection the given predicate selects.

        :param predicate: Returns True for each connection that must be closed.
        """
        for forwarded in self._forwarded_sendspin_connections.values():
            if not predicate(forwarded):
                continue
            self.logger.debug(
                "Closing the forwarded Sendspin connection of player %s", forwarded.player_id
            )
            # whoever forwards the connection closes the client's side once this side ends
            self.mass.create_task(forwarded.forwarded_ws.close())

    def _close_route_connections(self, predicate: Callable[[_RouteConnection], bool]) -> None:
        """
        Close every connection to a route outside the API that the given predicate selects.

        :param predicate: Returns True for each connection that must be closed.
        """
        for connection in self._route_connections:
            if predicate(connection):
                self.logger.debug(
                    "Closing a connection of %s, as the access of the user changed",
                    connection.user.username,
                )
                self.mass.create_task(connection.ws.close())


async def render_template(name: str, values: dict[str, str]) -> str:
    """
    Return a HTML template of the server with its placeholders filled in.

    :param name: The file name of the template.
    :param values: The text of each placeholder, already escaped for the place it has.
    """
    async with aiofiles.open(str(RESOURCES_DIR.joinpath(name))) as f:
        template = await f.read()
    # in one pass, so that a placeholder inside a value stays as it is
    pattern = "|".join(re.escape(placeholder) for placeholder in values)
    return re.sub(pattern, lambda match: values[match.group()], template)


def _error_status(error: MusicAssistantError) -> int:
    """
    Return the HTTP status that answers a command that raised the given error.

    :param error: The error the command raised.
    """
    # music_provider imports this module through the tasks controller
    from music_assistant.models.music_provider import ProviderStreamLimitError  # noqa: PLC0415

    if isinstance(error, InsufficientPermissions):
        return 403
    if isinstance(error, (MediaNotFoundError, PlayerUnavailableError)):
        return 404
    # another stream or consumer holds what the command needs
    if isinstance(error, (ResourceBusyError, ProviderStreamLimitError)):
        return 409
    if isinstance(error, RateLimited):
        return 429
    # a failure upstream or in our own audio processing, not in the request
    if isinstance(error, (RetriesExhausted, AudioError)):
        return 502
    if isinstance(error, (ResourceTemporarilyUnavailable, ProviderUnavailableError)):
        return 503
    # the caller's own sign-in was checked before the command ran, so an authentication
    # error raised by a command concerns another account (a provider's) and is no 401
    return 400


def _get_code_challenge_error(
    code_challenge: Any, code_challenge_method: Any, return_url: str | None
) -> str | None:
    """
    Return why a sign-in can not be started with what the client sent for a one-time code.

    :param code_challenge: The PKCE code challenge the client sent, if any.
    :param code_challenge_method: The method of the code challenge the client sent, if any.
    :param return_url: The URL the client returns to after signing in, if any.
    :return: The reason in English, None when the sign-in can start.
    """
    if not code_challenge and not code_challenge_method:
        return None
    if not is_valid_code_challenge(code_challenge, code_challenge_method):
        return "Invalid code_challenge"
    return None if return_url else "code_challenge requires a return_url"


def _serialize_script_value(value: str) -> str:
    """Serialize a string for use inside an HTML script element."""
    return (
        json_dumps(value)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _is_valid_external_url(value: ConfigValueType) -> bool:
    """Return whether a configured external URL is empty or an http(s) URL on a public host."""
    if not value:
        return True
    return isinstance(value, str) and is_public_url(value)


def _url_origin(url: str) -> str:
    """
    Return the origin (scheme and host, including any port) of a URL.

    :param url: The URL to get the origin of.
    """
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}".lower()


@dataclass
class _ForwardedSendspinConnection:
    """A Sendspin connection this webserver forwards for a browser or app player."""

    # the webserver's own connection to the Sendspin server
    forwarded_ws: ClientWebSocketResponse
    # tells whether an API connection belongs to that browser or app, None to bind to none
    is_own_api_connection: Callable[[WebsocketClientHandler], bool] | None
    # the user and token the connection was authenticated with
    user_id: str | None
    token_id: str | None
    # the player that connected over it
    player_id: str | None = None


@dataclass(frozen=True, eq=False)
class _RouteConnection:
    """The connection of a signed-in user to a websocket route that is not part of the API."""

    ws: web.WebSocketResponse
    # as it was at the sign-in
    user: User
    token_id: str | None


def _socket_address(address: tuple[Any, ...]) -> tuple[str, int]:
    """Return the host and port of a socket address (an IPv6 address holds more than that)."""
    return address[0], address[1]


def _list_files(directory: Path) -> list[str]:
    """
    Return the names of the files directly inside a directory.

    :param directory: The directory to list.
    """
    return next(os.walk(directory))[2]


async def _cache_frontend_asset(request: web.Request, response: web.StreamResponse) -> None:
    """
    Let the browser keep a frontend asset for a year without asking for it again.

    :param request: The request answered.
    :param response: The response about to send its headers.
    """
    # the name of an asset holds a hash of its content, so a changed file has another name
    if request.path.startswith(f"{FRONTEND_ASSETS_ROUTE}/") and response.status < 400:
        response.headers[hdrs.CACHE_CONTROL] = "public, max-age=31536000, immutable"
