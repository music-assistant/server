"""
OAuth sign-in for the clients of the builtin MCP server.

An app opens /oauth/authorize in the browser of a user, who signs in on the sign-in page of the
server and decides about the access. The app then trades its code for an access token that works
on the MCP endpoint only.
"""

from __future__ import annotations

import asyncio
import hmac
import html
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

from aiohttp import web
from multidict import MultiDict
from music_assistant_models.errors import AuthenticationFailed, InvalidDataError, RateLimited
from yarl import URL

from music_assistant.constants import MASS_LOGGER_NAME
from music_assistant.controllers.webserver.auth import TOKEN_LONG_LIVED_EXPIRATION
from music_assistant.controllers.webserver.controller import (
    SIGN_IN_CONSENT_HEADERS,
    render_template,
)
from music_assistant.controllers.webserver.helpers.login_flow import (
    ExpiringStore,
    hash_code,
    is_valid_code_challenge,
    verify_pkce,
)
from music_assistant.controllers.webserver.identities import can_have_identities
from music_assistant.helpers.json import json_dumps
from music_assistant.helpers.pkce import generate_pkce_pair, pkce_challenge
from music_assistant.helpers.redirect_validation import build_query_redirect_url

from .auth import MCP_PATH, get_request_issuer, get_resource
from .oauth_clients import (
    MAX_REDIRECT_URI_LENGTH,
    OAuthClient,
    create_client_id,
    fetch_client,
    is_document_url,
    is_loopback_uri,
    is_registered_redirect_uri,
    is_valid_redirect_uri,
    parse_registration,
    read_client_id,
    read_limited,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Mapping

    from multidict import MultiMapping
    from music_assistant_models.auth import User

    from music_assistant.mass import MusicAssistant

RESOURCE_METADATA_PATH: Final = f"/.well-known/oauth-protected-resource{MCP_PATH}"
SERVER_METADATA_PATH: Final = "/.well-known/oauth-authorization-server"
REGISTRATION_PATH: Final = "/oauth/register"
AUTHORIZE_PATH: Final = "/oauth/authorize"
CONSENT_PATH: Final = "/oauth/consent"
TOKEN_PATH: Final = "/oauth/token"  # noqa: S105

SCOPE: Final = "mcp"
# What the key that signs the client IDs of registered apps is for
CLIENT_ID_PURPOSE: Final = "MCP OAuth client ID, version 1"
# Bytes of the request an app registers itself with
MAX_REGISTRATION_SIZE: Final = 16 * 1024
# Addresses a registered app can have
MAX_REDIRECT_URIS: Final = 10
# Characters of the client ID of a registered app, which has to fit in a URL
MAX_CLIENT_ID_LENGTH: Final = 2048
# Seconds a user has to sign in and decide, and how many may be doing so at once
AUTHORIZATION_TTL: Final = 600
MAX_AUTHORIZATIONS: Final = 100
# Seconds an app has to trade its code for a token, and how many codes may be open at once
GRANT_TTL: Final = 300
MAX_GRANTS: Final = 100
# What an app hears when no more sign-ins can be open
STORE_FULL_MESSAGE: Final = "Too many sign-ins are open"
# The cookie that ties a sign-in to the browser that started it
BROWSER_COOKIE: Final = "__Host-mcp_browser"
BROWSER_ID_RE: Final = re.compile(r"[A-Za-z0-9_-]{43}")

AUTHORIZE_PARAMETERS: Final = (
    "response_type",
    "client_id",
    "redirect_uri",
    "code_challenge",
    "code_challenge_method",
    "state",
    "scope",
    "resource",
)
TOKEN_PARAMETERS: Final = (
    "grant_type",
    "code",
    "client_id",
    "redirect_uri",
    "code_verifier",
    "resource",
)
REGISTERED_INTRODUCTION: Final = (
    "Any app can use that name, so go by the address it gets its answer at:"
)
LOOPBACK_QUESTION: Final = (
    "This app runs on the computer you use now. Allow it only if you started it there yourself."
)
REMOTE_QUESTION: Final = "Allow it only if you started this yourself and trust this address."

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.mcp_server")


@dataclass
class PendingAuthorization:
    """A request of an app for access, waiting for the user to sign in and decide."""

    request_id: str
    browser_id: str
    issuer: str
    client_id: str
    redirect_uri: str
    code_challenge: str
    state: str | None
    expires_at: float  # monotonic
    # the PKCE code verifier of the sign-in of the user, which never leaves the server
    sign_in_verifier: str
    # who signed in and the verified app, once the browser returned from the sign-in page
    user_id: str | None = None
    client: OAuthClient | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class Grant:
    """The access a user gave to an app, waiting for the app to trade its code for a token."""

    issuer: str
    client_id: str
    token_name: str  # what the user finds the access by in the list of tokens
    redirect_uri: str
    code_challenge: str
    user_id: str
    expires_at: float  # monotonic


class OAuthError(Exception):
    """A request of an app that is refused, with the error code of the OAuth specification."""

    def __init__(self, code: str, description: str) -> None:
        """
        Initialize the error.

        :param code: The error code.
        :param description: The reason in English.
        """
        super().__init__(description)
        self.code = code


class OAuthServer:
    """Let a user give an app access to the MCP endpoint, on the External URL of the server."""

    def __init__(self, mass: MusicAssistant) -> None:
        """
        Initialize the server.

        :param mass: The Music Assistant instance.
        """
        self.mass = mass
        self._authorizations: ExpiringStore[PendingAuthorization] = ExpiringStore(
            MAX_AUTHORIZATIONS, STORE_FULL_MESSAGE
        )
        self._grants: ExpiringStore[Grant] = ExpiringStore(MAX_GRANTS, STORE_FULL_MESSAGE)

    @property
    def routes(
        self,
    ) -> tuple[tuple[str, Callable[[web.Request], Coroutine[Any, Any, web.Response]], str], ...]:
        """Return the path, handler and method of each route to serve."""
        return (
            (RESOURCE_METADATA_PATH, self.handle_resource_metadata, "GET"),
            (SERVER_METADATA_PATH, self.handle_server_metadata, "GET"),
            (REGISTRATION_PATH, self.handle_register, "POST"),
            (AUTHORIZE_PATH, self.handle_authorize, "GET"),
            (CONSENT_PATH, self.handle_consent_page, "GET"),
            (CONSENT_PATH, self.handle_decision, "POST"),
            (TOKEN_PATH, self.handle_token, "POST"),
        )

    async def handle_resource_metadata(self, request: web.Request) -> web.Response:
        """
        Tell an app where it gets access to the MCP endpoint (RFC 9728).

        :param request: The aiohttp request.
        """
        if not (issuer := get_request_issuer(self.mass, request)):
            return web.Response(status=404)
        return _json_response(
            {
                "resource": get_resource(issuer),
                "authorization_servers": [issuer],
                "bearer_methods_supported": ["header"],
                "scopes_supported": [SCOPE],
                "resource_name": "Music Assistant",
            }
        )

    async def handle_server_metadata(self, request: web.Request) -> web.Response:
        """
        Tell an app how it gets access (RFC 8414).

        :param request: The aiohttp request.
        """
        if not (issuer := get_request_issuer(self.mass, request)):
            return web.Response(status=404)
        return _json_response(
            {
                "issuer": issuer,
                "authorization_endpoint": f"{issuer}{AUTHORIZE_PATH}",
                "token_endpoint": f"{issuer}{TOKEN_PATH}",
                "registration_endpoint": f"{issuer}{REGISTRATION_PATH}",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"],
                "scopes_supported": [SCOPE],
                "client_id_metadata_document_supported": True,
                "authorization_response_iss_parameter_supported": True,
            }
        )

    async def handle_register(self, request: web.Request) -> web.Response:
        """
        Give an app that has no document of its own a client ID (RFC 7591).

        :param request: The aiohttp request.
        """
        if not (issuer := get_request_issuer(self.mass, request)):
            return web.Response(status=404)
        try:
            client_id, client = await self._register_client(request, issuer)
        except OAuthError as err:
            return _refusal(err)
        return _json_response(
            {
                "client_id": client_id,
                "client_name": client.name,
                "redirect_uris": client.redirect_uris,
                "grant_types": ["authorization_code"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
            status=201,
        )

    async def handle_authorize(self, request: web.Request) -> web.Response:
        """
        Send the browser an app opened to the sign-in page of the server.

        :param request: The aiohttp request.
        """
        if not (issuer := get_request_issuer(self.mass, request)):
            return web.Response(status=404)
        if not self.mass.webserver.auth.has_users:
            return await _error_page("This server is not set up yet.", 503)
        try:
            params = _read_parameters(request.query, AUTHORIZE_PARAMETERS)
            _check_authorize_parameters(params, get_resource(issuer))
            self._check_client_id(params.get("client_id", ""), issuer)
        except OAuthError as err:
            # the address in the request is not known to be one of the app, so it is not used
            return await _error_page(f"The app sent a request that can not be used: {err}.")
        browser_id = request.cookies.get(BROWSER_COOKIE, "")
        is_new_browser = not BROWSER_ID_RE.fullmatch(browser_id)
        if is_new_browser:
            browser_id = secrets.token_urlsafe(32)
        pending = PendingAuthorization(
            request_id=secrets.token_urlsafe(32),
            browser_id=browser_id,
            issuer=issuer,
            client_id=params["client_id"],
            redirect_uri=params["redirect_uri"],
            code_challenge=params["code_challenge"],
            state=params.get("state"),
            expires_at=time.monotonic() + AUTHORIZATION_TTL,
            sign_in_verifier=generate_pkce_pair()[0],
        )
        try:
            self._authorizations.add(pending.request_id, pending)
        except RateLimited:
            return await _error_page("Too many sign-ins are open. Please try again later.", 429)
        response = web.Response(
            status=302, headers={**SIGN_IN_CONSENT_HEADERS, "Location": _sign_in_url(pending)}
        )
        if is_new_browser:
            response.set_cookie(
                BROWSER_COOKIE, browser_id, secure=True, httponly=True, samesite="Lax", path="/"
            )
        return response

    async def handle_consent_page(self, request: web.Request) -> web.Response:
        """
        Ask the user who signed in whether the app gets access.

        :param request: The request the browser returned with from the sign-in page.
        """
        if not (issuer := get_request_issuer(self.mass, request)):
            return web.Response(status=404)
        request_id = request.query.get("request", "")
        if not (pending := self._get_pending(request, issuer, request_id)):
            return await _expired_page()
        try:
            # a page that is reloaded while the app is looked up waits for that
            async with pending.lock:
                if self._authorizations.get(request_id) is not pending:
                    return await _expired_page()
                if pending.client is None:
                    await self._complete_sign_in(pending, request.query)
        except AuthenticationFailed as err:
            return await _error_page(
                str(err), back_url=_sign_in_url(pending), back_label="Sign in again"
            )
        except InvalidDataError as err:
            self._authorizations.pop(request_id)
            registered = self._read_client_id(pending.client_id, pending.issuer)
            app = _label(registered, pending.redirect_uri) if registered else pending.client_id
            LOGGER.info("Refused the MCP client '%s': %s", app, err)
            return await _error_page(f"{err}. Access can not be given to it.")
        user = await self.mass.webserver.auth.get_user(pending.user_id or "")
        if user is None or pending.client is None:
            return await _expired_page()
        return await _consent_page(pending, pending.client, user)

    async def handle_decision(self, request: web.Request) -> web.Response:
        """
        Send the browser back to the app with what the user decided.

        :param request: The request with the form of the consent page.
        """
        if not (issuer := get_request_issuer(self.mass, request)):
            return web.Response(status=404)
        form = await _read_form(request)
        request_id = str(form.get("request", ""))
        decision = form.get("decision")
        pending = self._get_pending(request, issuer, request_id)
        if not pending or not pending.client or not pending.user_id:
            return await _expired_page()
        if decision not in ("allow", "deny"):
            return await _error_page("No decision was made.")
        # a request is decided about once
        self._authorizations.pop(request_id)
        if decision == "deny":
            return _return_to_app(
                pending, {"error": "access_denied", "error_description": "The user said no"}
            )
        code = secrets.token_urlsafe(32)
        grant = Grant(
            issuer=issuer,
            client_id=pending.client_id,
            token_name=_label(pending.client, pending.redirect_uri),
            redirect_uri=pending.redirect_uri,
            code_challenge=pending.code_challenge,
            user_id=pending.user_id,
            expires_at=time.monotonic() + GRANT_TTL,
        )
        try:
            self._grants.add(hash_code(code), grant)
        except RateLimited as err:
            return _return_to_app(
                pending, {"error": "temporarily_unavailable", "error_description": str(err)}
            )
        return _return_to_app(pending, {"code": code})

    async def handle_token(self, request: web.Request) -> web.Response:
        """
        Trade the code of an app for its access token.

        :param request: The aiohttp request.
        """
        if not (issuer := get_request_issuer(self.mass, request)):
            return web.Response(status=404)
        form = await _read_form(request)
        try:
            params = _read_parameters(form, TOKEN_PARAMETERS)
            _check_token_parameters(params, get_resource(issuer))
            grant, user = await self._redeem_code(params, issuer)
        except OAuthError as err:
            return _refusal(err)
        token = await self.mass.webserver.auth.create_token(
            user, grant.token_name, is_long_lived=True, resource=get_resource(issuer)
        )
        LOGGER.info("User '%s' gave '%s' access to the MCP server", user.username, grant.token_name)
        return _json_response(
            {
                "access_token": token,
                "token_type": "Bearer",
                "expires_in": TOKEN_LONG_LIVED_EXPIRATION * 24 * 3600,
                "scope": SCOPE,
            }
        )

    @property
    def _client_id_key(self) -> bytes:
        """Return the key that signs the client IDs of registered apps."""
        return self.mass.webserver.auth.jwt_helper.derive_key(CLIENT_ID_PURPOSE)

    async def _register_client(self, request: web.Request, issuer: str) -> tuple[str, OAuthClient]:
        """
        Return the client ID for an app that registers itself, and the app as it is known by it.

        :param request: The request that describes the app.
        :param issuer: The issuer of the request.
        :raises OAuthError: If the app can not be registered.
        """
        try:
            client = parse_registration(await read_limited(request.content, MAX_REGISTRATION_SIZE))
        except InvalidDataError as err:
            raise OAuthError("invalid_client_metadata", str(err)) from err
        except (ConnectionError, web.RequestPayloadError) as err:
            reason = "The description of the app could not be read"
            raise OAuthError("invalid_client_metadata", reason) from err
        if not client.redirect_uris:
            reason = (
                f"redirect_uris has no address of at most {MAX_REDIRECT_URI_LENGTH} characters "
                "that uses https, or http on this computer"
            )
            raise OAuthError("invalid_redirect_uri", reason)
        if len(client.redirect_uris) > MAX_REDIRECT_URIS:
            reason = f"redirect_uris has more than {MAX_REDIRECT_URIS} addresses"
            raise OAuthError("invalid_redirect_uri", reason)
        client_id = create_client_id(client, issuer, self._client_id_key)
        if len(client_id) > MAX_CLIENT_ID_LENGTH:
            raise OAuthError("invalid_redirect_uri", "the redirect_uris are too long together")
        return client_id, client

    def _check_client_id(self, client_id: str, issuer: str) -> None:
        """
        Check that an app is known by a document or registered with this server.

        :param client_id: The client ID of the app.
        :param issuer: The issuer of the request that holds it.
        :raises OAuthError: If it is neither.
        """
        if not is_document_url(client_id) and self._read_client_id(client_id, issuer) is None:
            raise OAuthError("invalid_request", "client_id is not known to this server")

    def _read_client_id(self, client_id: str, issuer: str) -> OAuthClient | None:
        """
        Return the registered app a client ID belongs to, None if this server did not make it.

        :param client_id: The client ID.
        :param issuer: The issuer of the request that holds it.
        """
        return read_client_id(client_id, issuer, self._client_id_key)

    def _get_pending(
        self, request: web.Request, issuer: str, request_id: str
    ) -> PendingAuthorization | None:
        """
        Return an open request of an app, if this browser started it.

        :param request: The request of the browser.
        :param issuer: The issuer of the request of the browser.
        :param request_id: The id of the request of the app.
        """
        pending = self._authorizations.get(request_id)
        browser_id = request.cookies.get(BROWSER_COOKIE, "")
        if (
            pending is None
            or pending.issuer != issuer
            or not hmac.compare_digest(pending.browser_id.encode(), browser_id.encode())
        ):
            return None
        return pending

    async def _complete_sign_in(
        self, pending: PendingAuthorization, query: Mapping[str, str]
    ) -> None:
        """
        Store who signed in and which app asks for access with the request of the app.

        :param pending: The request of the app.
        :param query: The query the browser returned with from the sign-in page.
        :raises AuthenticationFailed: If the sign-in did not succeed, it can be tried again.
        :raises InvalidDataError: If the app can not be given access.
        """
        if "error" in query:
            reason = query.get("error_description") or "The sign-in did not succeed"
            raise AuthenticationFailed(reason)
        user = await self.mass.webserver.auth.redeem_sign_in_code(
            query.get("state", ""), query.get("code", ""), pending.sign_in_verifier
        )
        if not can_have_identities(user):
            raise AuthenticationFailed("This user can not give an app access")
        # only now, so that a visitor who can not sign in never makes the server send a request
        client = self._read_client_id(pending.client_id, pending.issuer) or await fetch_client(
            pending.client_id
        )
        if not is_registered_redirect_uri(pending.redirect_uri, client):
            raise InvalidDataError("The app asked for an answer at an address that is not its own")
        pending.user_id = user.user_id
        pending.client = client

    async def _redeem_code(self, params: dict[str, str], issuer: str) -> tuple[Grant, User]:
        """
        Use up the code of an app and return what it was given for, and by whom.

        :param params: The parameters of the token request.
        :param issuer: The issuer of the token request.
        :raises OAuthError: If the code is not valid for the request.
        """
        grant = self._grants.pop(hash_code(params["code"]))
        if (
            grant is None
            or grant.issuer != issuer
            or grant.client_id != params["client_id"]
            or params.get("redirect_uri", grant.redirect_uri) != grant.redirect_uri
            or not verify_pkce(params["code_verifier"], grant.code_challenge)
        ):
            raise OAuthError("invalid_grant", "The code is not valid (any more)")
        user = await self.mass.webserver.auth.get_user(grant.user_id)
        if user is None or not can_have_identities(user):
            raise OAuthError("invalid_grant", "The user can not give access (any more)")
        return grant, user


def get_challenge(mass: MusicAssistant, request: web.Request) -> str:
    """
    Return the WWW-Authenticate header for a request to the MCP endpoint that is not signed in.

    :param mass: The Music Assistant instance.
    :param request: The request.
    """
    challenge = 'Bearer realm="Music Assistant"'
    if not (issuer := get_request_issuer(mass, request)):
        return challenge
    if request.headers.get("Authorization", "").lower().startswith("bearer "):
        challenge += ', error="invalid_token"'
    return f'{challenge}, resource_metadata="{issuer}{RESOURCE_METADATA_PATH}"'


def _read_parameters(source: MultiMapping[Any], names: tuple[str, ...]) -> dict[str, str]:
    """
    Return the parameters of a request that have a value.

    :param source: The query or form of the request.
    :param names: The names of the parameters to read, which may each be given once.
    :raises OAuthError: If a parameter is given more than once.
    """
    params: dict[str, str] = {}
    for name in names:
        values = [value for value in source.getall(name, []) if value]
        if len(values) > 1:
            code = "invalid_target" if name == "resource" else "invalid_request"
            raise OAuthError(code, f"{name} is given more than once")
        if values:
            params[name] = values[0]
    return params


def _check_authorize_parameters(params: dict[str, str], resource: str) -> None:
    """
    Check the request of an app for access, except for who the app is.

    :param params: The parameters of the request.
    :param resource: The URL of the resource access can be given to.
    :raises OAuthError: If the request can not be used.
    """
    if params.get("response_type") != "code":
        raise OAuthError("unsupported_response_type", "response_type is not code")
    if not is_valid_redirect_uri(params.get("redirect_uri", "")):
        raise OAuthError("invalid_request", "redirect_uri is missing or not supported")
    if not is_valid_code_challenge(
        params.get("code_challenge"), params.get("code_challenge_method")
    ):
        raise OAuthError("invalid_request", "a code_challenge with the method S256 is required")
    _check_resource(params, resource)


def _check_token_parameters(params: dict[str, str], resource: str) -> None:
    """
    Check the request of an app for its token, except for the code itself.

    :param params: The parameters of the request.
    :param resource: The URL of the resource access can be given to.
    :raises OAuthError: If the request can not be used.
    """
    if "grant_type" not in params:
        raise OAuthError("invalid_request", "grant_type is required")
    if params["grant_type"] != "authorization_code":
        raise OAuthError("unsupported_grant_type", "grant_type is not authorization_code")
    for name in ("code", "client_id", "code_verifier"):
        if name not in params:
            raise OAuthError("invalid_request", f"{name} is required")
    _check_resource(params, resource)


def _check_resource(params: dict[str, str], resource: str) -> None:
    """
    Check the resource an app asks access to, which it may leave out.

    :param params: The parameters of the request.
    :param resource: The URL of the resource access can be given to.
    :raises OAuthError: If it is another resource.
    """
    if params.get("resource", resource) != resource:
        raise OAuthError("invalid_target", f"resource is not {resource}")


async def _read_form(request: web.Request) -> MultiMapping[Any]:
    """
    Return the form a request holds, empty when it can not be read.

    :param request: The request.
    """
    if request.content_type != "application/x-www-form-urlencoded":
        return MultiDict()
    try:
        return await request.post()
    except ValueError, LookupError, ConnectionError, web.RequestPayloadError:
        return MultiDict()


def _label(client: OAuthClient, redirect_uri: str) -> str:
    """
    Return what the user and the log know an app by: its name, and a host that belongs to it.

    :param client: The app.
    :param redirect_uri: The address the app asks an answer at.
    """
    return f"{client.name} ({client.host or urlsplit(redirect_uri).netloc})"


def _sign_in_url(pending: PendingAuthorization) -> str:
    """
    Return the address of the sign-in page that leads to the consent page.

    :param pending: The request of the app.
    """
    consent_url = URL(f"{pending.issuer}{CONSENT_PATH}").with_query(request=pending.request_id)
    return str(
        URL("/login").with_query(
            return_url=str(consent_url),
            code_challenge=pkce_challenge(pending.sign_in_verifier),
            code_challenge_method="S256",
        )
    )


def _return_to_app(pending: PendingAuthorization, answer: dict[str, str]) -> web.Response:
    """
    Return the response that sends the browser back to the app.

    :param pending: The request of the app, of which the address is verified.
    :param answer: The parameters of the answer.
    """
    if pending.state is not None:
        answer["state"] = pending.state
    answer["iss"] = pending.issuer
    location = build_query_redirect_url(pending.redirect_uri, answer)
    return web.Response(status=303, headers={**SIGN_IN_CONSENT_HEADERS, "Location": location})


async def _consent_page(
    pending: PendingAuthorization, client: OAuthClient, user: User
) -> web.Response:
    """
    Return the page that asks whether an app gets access.

    :param pending: The request of the app.
    :param client: The app.
    :param user: The user who signed in.
    """
    is_loopback = is_loopback_uri(pending.redirect_uri)
    introduction = REGISTERED_INTRODUCTION
    if client.host:
        introduction = (
            f"Its description is published at <strong>{html.escape(pending.client_id)}</strong>. "
            "It gets its answer at:"
        )
    page = await render_template(
        "oauth_consent.html",
        {
            "{CLIENT_NAME}": html.escape(client.name),
            "{INTRODUCTION}": introduction,
            "{RETURN_ADDRESS}": _address_html(pending.redirect_uri),
            "{USERNAME}": html.escape(user.username),
            "{QUESTION}": LOOPBACK_QUESTION if is_loopback else REMOTE_QUESTION,
            "{REQUEST_ID}": html.escape(pending.request_id),
        },
    )
    return web.Response(text=page, content_type="text/html", headers=SIGN_IN_CONSENT_HEADERS)


def _address_html(url: str) -> str:
    """
    Return the HTML that shows an address in full, in which its host stands out.

    :param url: The address.
    """
    host = urlsplit(url).netloc
    scheme, _, rest = url.partition("//")
    path = rest.removeprefix(host)
    return (
        f"<span>{html.escape(scheme)}//</span>{html.escape(host)}<span>{html.escape(path)}</span>"
    )


async def _expired_page() -> web.Response:
    """Return the page for a request of an app that this browser can not go on with."""
    return await _error_page(
        "This request has expired, was already decided about or was started in another browser. "
        "Please start again in the app."
    )


async def _error_page(
    reason: str,
    status: int = 400,
    *,
    back_url: str = "/",
    back_label: str = "Back to Music Assistant",
) -> web.Response:
    """
    Return the page that tells the user why an app gets no access.

    :param reason: The reason in English.
    :param status: The HTTP status of the response.
    :param back_url: The address on this server the button leads to.
    :param back_label: The text of the button.
    """
    page = await render_template(
        "error.html",
        {
            "{TITLE}": "No access given",
            "{MESSAGE}": html.escape(reason),
            "{BACK_URL}": html.escape(back_url),
            "{BACK_LABEL}": html.escape(back_label),
            "{ROOT}": "../",
        },
    )
    return web.Response(
        text=page, content_type="text/html", status=status, headers=SIGN_IN_CONSENT_HEADERS
    )


def _refusal(error: OAuthError) -> web.Response:
    """
    Return the response that tells an app why its request is refused.

    :param error: The error.
    """
    return _json_response({"error": error.code, "error_description": str(error)}, status=400)


def _json_response(data: dict[str, Any], status: int = 200) -> web.Response:
    """
    Return a JSON response that is not kept by a cache.

    :param data: The data.
    :param status: The HTTP status.
    """
    return web.Response(
        status=status,
        text=json_dumps(data),
        content_type="application/json",
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )
