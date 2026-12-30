"""Tests for the OAuth sign-in of the clients of the MCP server."""

from __future__ import annotations

import asyncio
import html
import re
import time
from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from http.cookies import SimpleCookie
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from aiohttp import ClientSession, DummyCookieJar
from music_assistant_models.auth import User, UserRole
from music_assistant_models.errors import InvalidDataError, RateLimited

from music_assistant.controllers.webserver import WebserverController
from music_assistant.controllers.webserver.controller import SIGN_IN_CONSENT_HEADERS
from music_assistant.controllers.webserver.helpers import login_flow
from music_assistant.controllers.webserver.helpers.auth_middleware import set_current_user
from music_assistant.controllers.webserver.helpers.auth_providers import BuiltinLoginProvider
from music_assistant.helpers.json import json_dumps, json_loads
from music_assistant.helpers.pkce import pkce_challenge
from music_assistant.mass import MusicAssistant
from music_assistant.providers.mcp_server import oauth
from music_assistant.providers.mcp_server.oauth_clients import OAuthClient

HOST = "ma.example.com"
ISSUER = f"https://{HOST}"
RESOURCE = f"{ISSUER}/mcp"
PASSWORD = "correct horse battery"
CLIENT_ID = "https://app.example.com/client.json"
REDIRECT_URI = "https://app.example.com/callback?tenant=a%2Bb"
CLIENT = OAuthClient("Example app", "app.example.com", (REDIRECT_URI, "http://127.0.0.1/callback"))
VERIFIER = "v" * 64
STATE = "a+b&c=%20d"
PLAIN_CHALLENGE = 'Bearer realm="Music Assistant"'
AUTHORIZE = {
    "response_type": "code",
    "client_id": CLIENT_ID,
    "redirect_uri": REDIRECT_URI,
    "code_challenge": pkce_challenge(VERIFIER),
    "code_challenge_method": "S256",
    "state": STATE,
    "resource": RESOURCE,
}

# what known apps register, as of December 2026
CURSOR = {
    "client_name": "Cursor",
    "redirect_uris": [
        "cursor://anysphere.cursor-mcp/oauth/callback",
        "https://www.cursor.com/agents/mcp/oauth/callback",
        "http://localhost:8787/callback",
    ],
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "token_endpoint_auth_method": "none",
}
GEMINI_CLI = {
    "client_name": "Gemini CLI MCP Client",
    "redirect_uris": ["http://localhost:7777/oauth/callback"],
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "token_endpoint_auth_method": "none",
    "scope": "",
}


@dataclass
class Answer:
    """What the server answered."""

    status: int
    headers: dict[str, str]
    text: str

    @property
    def json(self) -> dict[str, Any]:
        """Return the JSON object the answer holds."""
        data: dict[str, Any] = json_loads(self.text)
        return data

    @property
    def location(self) -> str:
        """Return where the browser is sent."""
        return self.headers["Location"]


class Browser:
    """A browser, or the app itself, that reaches the server at an address."""

    def __init__(self, mass: MusicAssistant, session: ClientSession) -> None:
        """
        Initialize a browser without cookies on the External URL.

        :param mass: The server.
        :param session: The HTTP session to send its requests with.
        """
        self.mass = mass
        self.session = session
        self.host = HOST
        self.cookies: dict[str, str] = {}

    async def get(self, url: str, **headers: str) -> Answer:
        """
        Open an address of the server.

        :param url: The path, or the full address on the External URL.
        :param headers: More headers.
        """
        return await self._request("GET", url, headers=headers)

    async def post(self, url: str, data: Any, **headers: str) -> Answer:
        """
        Post a form to the server.

        :param url: The path, or the full address on the External URL.
        :param data: The fields of the form.
        :param headers: More headers.
        """
        return await self._request("POST", url, data=data, headers=headers)

    async def register(self, body: Any) -> Answer:
        """
        Register an app.

        :param body: What describes the app, as bytes or as what is sent as JSON.
        """
        data = body if isinstance(body, bytes) else json_dumps(body).encode()
        headers = {"Content-Type": "application/json"}
        return await self._request("POST", "/oauth/register", data=data, headers=headers)

    async def authorize(self, **params: str | None) -> Answer:
        """
        Open the address an app starts at.

        :param params: What is different from a valid request, None to leave a parameter out.
        """
        query = {key: value for key, value in {**AUTHORIZE, **params}.items() if value is not None}
        return await self.get(f"/oauth/authorize?{urlencode(query)}")

    async def sign_in(self, login_url: str, username: str = "alice") -> str:
        """
        Sign in on the sign-in page and return the address it leads to.

        :param login_url: The address of the sign-in page.
        :param username: The name of the user.
        """
        assert login_url.startswith("/login?")
        assert (await self.get(login_url)).status == 200
        answer = await self._request(
            "POST",
            "/auth/login",
            json={
                "credentials": {"username": username, "password": PASSWORD},
                **_query(login_url),
            },
        )
        assert answer.json.keys() == {"success", "redirect_to"}, answer.text
        redirect_to: str = answer.json["redirect_to"]
        return redirect_to

    async def open_consent_page(self, **params: str | None) -> Answer:
        """
        Go from the app to the page that asks for the decision.

        :param params: What is different from a valid request.
        """
        started = await self.authorize(**params)
        return await self.get(await self.sign_in(started.location))

    async def decide(self, page: Answer, decision: str = "allow") -> Answer:
        """
        Press a button on the page that asks for the decision.

        :param page: The page.
        :param decision: The button.
        """
        return await self.post(
            "/oauth/consent", {"request": _request_id(page), "decision": decision}
        )

    async def get_code(self, **params: str | None) -> str:
        """
        Give an app access and return its code.

        :param params: What is different from a valid request.
        """
        answer = await self.decide(await self.open_consent_page(**params))
        return _query(answer.location)["code"]

    async def exchange(self, code: str, **params: str | None) -> Answer:
        """
        Trade a code for a token.

        :param code: The code.
        :param params: What is different from a valid request, None to leave a parameter out.
        """
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": VERIFIER,
            "resource": RESOURCE,
            **params,
        }
        return await self.post(
            "/oauth/token", {key: value for key, value in form.items() if value is not None}
        )

    async def list_tools(self, token: str | None) -> Answer:
        """
        Ask the MCP endpoint for its tools.

        :param token: The access token, if any.
        """
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        return await self._request("POST", "/mcp", json=message, headers=headers)

    async def _request(
        self, method: str, url: str, headers: dict[str, str] | None = None, **kwargs: Any
    ) -> Answer:
        """
        Send a request, without following a redirect.

        :param method: The HTTP method.
        :param url: The path, or the full address on the External URL.
        :param headers: The headers.
        :param kwargs: The body, for the session.
        """
        cookies = "; ".join(f"{name}={value}" for name, value in self.cookies.items())
        async with self.session.request(
            method,
            f"{self.mass.webserver.internal_base_url}{url.removeprefix(ISSUER)}",
            headers={
                "Host": self.host,
                **({"Cookie": cookies} if cookies else {}),
                **{name.replace("_", "-"): value for name, value in (headers or {}).items()},
            },
            allow_redirects=False,
            **kwargs,
        ) as response:
            for header in response.headers.getall("Set-Cookie", []):
                self.cookies.update({k: v.value for k, v in SimpleCookie(header).items()})
            return Answer(response.status, dict(response.headers), await response.text())


@pytest.fixture
async def user(mass: MusicAssistant) -> User:
    """
    Return a user who signs in with a password.

    :param mass: The server.
    """
    return await _create_user(mass, "alice", UserRole.USER)


@pytest.fixture
async def session() -> AsyncGenerator[ClientSession]:
    """Provide an HTTP session that keeps no cookies."""
    async with ClientSession(cookie_jar=DummyCookieJar()) as client_session:
        yield client_session


@pytest.fixture
def fetch_client() -> Iterator[AsyncMock]:
    """Provide the lookup of an app, which finds the app of the tests."""
    with patch.object(oauth, "fetch_client", AsyncMock(return_value=CLIENT)) as mock:
        yield mock


@pytest.fixture
def external_url() -> Iterator[PropertyMock]:
    """Provide the External URL setting."""
    with patch.object(
        WebserverController, "external_url", PropertyMock(return_value=ISSUER)
    ) as mock:
        yield mock


@pytest.fixture
def browser(
    mass: MusicAssistant,
    session: ClientSession,
    user: User,  # noqa: ARG001
    fetch_client: AsyncMock,  # noqa: ARG001
    external_url: PropertyMock,  # noqa: ARG001
) -> Browser:
    """
    Provide the browser of the user, on a server that is set up for apps on the internet.

    :param mass: The server.
    :param session: The HTTP session.
    :param user: The user.
    :param fetch_client: The lookup of an app.
    :param external_url: The External URL setting.
    """
    return Browser(mass, session)


async def test_an_app_gets_from_the_refusal_to_the_tools(
    mass: MusicAssistant, browser: Browser, user: User
) -> None:
    """The app finds everything it needs, and nobody but the user gets a token on the way."""
    refused = await browser.list_tools(None)
    assert refused.status == 401
    challenge = refused.headers["WWW-Authenticate"]
    metadata_url = f"{ISSUER}/.well-known/oauth-protected-resource/mcp"
    assert challenge == f'{PLAIN_CHALLENGE}, resource_metadata="{metadata_url}"'

    resource = (await browser.get(metadata_url)).json
    assert resource == {
        "resource": RESOURCE,
        "authorization_servers": [ISSUER],
        "bearer_methods_supported": ["header"],
        "scopes_supported": ["mcp"],
        "resource_name": "Music Assistant",
    }
    server = (await browser.get(f"{ISSUER}/.well-known/oauth-authorization-server")).json
    assert server == {
        "issuer": ISSUER,
        "authorization_endpoint": f"{ISSUER}/oauth/authorize",
        "token_endpoint": f"{ISSUER}/oauth/token",
        "registration_endpoint": f"{ISSUER}/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": ["mcp"],
        "client_id_metadata_document_supported": True,
        "authorization_response_iss_parameter_supported": True,
    }

    page = await browser.open_consent_page()
    assert page.status == 200
    answer = await browser.decide(page)
    assert answer.status == 303
    assert answer.location.startswith(f"{REDIRECT_URI}&code=")
    returned = _query(answer.location)
    assert returned.keys() == {"tenant", "code", "state", "iss"}
    assert (returned["state"], returned["iss"]) == (STATE, ISSUER)
    assert await mass.webserver.auth.database.get_count("auth_tokens") == 0

    exchanged = await browser.exchange(returned["code"])
    assert exchanged.status == 200
    assert exchanged.headers["Cache-Control"] == "no-store"
    assert exchanged.headers["Pragma"] == "no-cache"
    token = exchanged.json.pop("access_token")
    assert exchanged.json == {
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": 365 * 24 * 3600,
        "scope": "mcp",
    }
    tools = await browser.list_tools(token)
    assert tools.status == 200
    assert tools.json["result"]["tools"]
    assert await mass.webserver.auth.authenticate_with_token(token) is None

    set_current_user(user)
    (listed,) = await mass.webserver.auth.get_user_tokens(user.user_id)
    assert (listed.name, listed.is_long_lived) == ("Example app (app.example.com)", True)
    await mass.webserver.auth.revoke_token(listed.token_id)
    revoked = await browser.list_tools(token)
    assert revoked.status == 401
    assert revoked.headers["WWW-Authenticate"] == (
        f'{PLAIN_CHALLENGE}, error="invalid_token", resource_metadata="{metadata_url}"'
    )


async def test_a_registered_app_gets_from_the_refusal_to_the_tools(
    mass: MusicAssistant, browser: Browser, user: User, fetch_client: AsyncMock
) -> None:
    """An app without a document registers first, and the rest of the sign-in is the same."""
    refused = await browser.list_tools(None)
    (metadata_url,) = re.findall(
        r'resource_metadata="([^"]+)"', refused.headers["WWW-Authenticate"]
    )
    (issuer,) = (await browser.get(metadata_url)).json["authorization_servers"]
    server = (await browser.get(f"{issuer}/.well-known/oauth-authorization-server")).json
    assert server["registration_endpoint"] == f"{ISSUER}/oauth/register"
    client_id = (await browser.register(GEMINI_CLI)).json["client_id"]
    # the app listens on another port than the one it registered with
    app = {"client_id": client_id, "redirect_uri": "http://localhost:53211/oauth/callback"}

    page = await browser.open_consent_page(**app)
    answer = await browser.decide(page)
    assert answer.location.startswith(f"{app['redirect_uri']}?code=")
    exchanged = await browser.exchange(_query(answer.location)["code"], **app)

    assert exchanged.status == 200
    token = exchanged.json["access_token"]
    tools = await browser.list_tools(token)
    assert tools.status == 200
    assert tools.json["result"]["tools"]
    fetch_client.assert_not_awaited()
    # a client ID gives no access, and a token is no client ID
    assert (await browser.list_tools(client_id)).status == 401
    assert (await browser.authorize(client_id=token)).status == 400
    set_current_user(user)
    (listed,) = await mass.webserver.auth.get_user_tokens(user.user_id)
    assert listed.name == "Gemini CLI MCP Client (localhost:53211)"


@pytest.mark.parametrize(
    ("metadata", "name", "redirect_uris"),
    [
        (CURSOR, "Cursor", CURSOR["redirect_uris"][1:]),
        (GEMINI_CLI, "Gemini CLI MCP Client", GEMINI_CLI["redirect_uris"]),
        (
            {
                "client_name": f"{'a' * 70}",
                "redirect_uris": [REDIRECT_URI],
                "token_endpoint_auth_method": "client_secret_basic",
                "client_id": "my-client",
            },
            "a" * 64,
            [REDIRECT_URI],
        ),
    ],
    ids=["cursor", "gemini_cli", "other"],
)
async def test_an_app_hears_what_it_is_registered_with(
    browser: Browser, metadata: dict[str, Any], name: str, redirect_uris: list[str]
) -> None:
    """
    The answer says what is used, not what the app asked for, and gives no secret.

    :param metadata: What the app describes itself with.
    :param name: The name it gets.
    :param redirect_uris: The addresses it gets.
    """
    answer = await browser.register(metadata)

    assert answer.status == 201
    assert answer.headers["Content-Type"].startswith("application/json")
    assert (answer.headers["Cache-Control"], answer.headers["Pragma"]) == ("no-store", "no-cache")
    client_id = answer.json["client_id"]
    assert answer.json == {
        "client_id": client_id,
        "client_name": name,
        "redirect_uris": redirect_uris,
        "grant_types": ["authorization_code"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    for redirect_uri in redirect_uris:
        page = await browser.open_consent_page(client_id=client_id, redirect_uri=redirect_uri)
        assert page.status == 200, redirect_uri


@pytest.mark.parametrize(
    ("body", "error", "reason"),
    [
        (b"client_name=App", "invalid_client_metadata", "not JSON"),
        ([], "invalid_client_metadata", "not a JSON object"),
        ({**CURSOR, "client_name": 1}, "invalid_client_metadata", "client_name is not a text"),
        ({"client_name": "App"}, "invalid_redirect_uri", "no address"),
        ({"redirect_uris": ["app://callback"]}, "invalid_redirect_uri", "no address"),
        (
            {"redirect_uris": ["https://app.example.com/".ljust(513, "a")]},
            "invalid_redirect_uri",
            "no address of at most 512 characters that uses https, or http on this computer",
        ),
    ],
    ids=["no_json", "no_object", "name", "no_addresses", "no_usable_address", "long_address"],
)
async def test_an_app_hears_why_it_is_not_registered(
    browser: Browser, body: Any, error: str, reason: str
) -> None:
    """
    The answer has the error code of the specification.

    :param body: What the app sends.
    :param error: The error code that is expected.
    :param reason: What the description says.
    """
    answer = await browser.register(body)

    assert answer.status == 400
    assert answer.json.keys() == {"error", "error_description"}
    assert answer.json["error"] == error
    assert reason in answer.json["error_description"]
    assert answer.headers["Cache-Control"] == "no-store"


async def test_a_registration_that_can_not_be_unpacked_is_refused(browser: Browser) -> None:
    """The app hears it as for any other content that is not a description."""
    body = json_dumps(GEMINI_CLI).encode()

    answer = await browser.post("/oauth/register", body, Content_Encoding="gzip")

    assert answer.status == 400
    assert answer.json == {
        "error": "invalid_client_metadata",
        "error_description": "The description of the app could not be read",
    }


@pytest.mark.parametrize("path", ["/oauth/token", "/oauth/consent"])
async def test_a_form_that_can_not_be_unpacked_is_refused(browser: Browser, path: str) -> None:
    """
    It is answered as a form without content.

    :param path: Where the form goes.
    """
    form = {"Content_Type": "application/x-www-form-urlencoded", "Content_Encoding": "gzip"}

    answer = await browser.post(path, b"grant_type=authorization_code", **form)

    assert answer.status == 400


@pytest.mark.parametrize("path", ["/oauth/register", "/oauth/token", "/oauth/consent"])
async def test_a_connection_that_is_lost_is_no_error_of_the_server(
    mass: MusicAssistant, browser: Browser, caplog: pytest.LogCaptureFixture, path: str
) -> None:
    """
    Nothing is logged about a request that does not arrive completely.

    :param path: Where the request goes.
    """
    address = urlsplit(mass.webserver.internal_base_url)
    _, writer = await asyncio.open_connection(address.hostname, address.port)
    writer.write(
        f"POST {path} HTTP/1.1\r\nHost: {HOST}\r\nContent-Length: 100\r\n"
        "Content-Type: application/x-www-form-urlencoded\r\n\r\n{".encode()
    )
    await writer.drain()
    # the server is reading the rest by the time the connection is closed
    await asyncio.sleep(0.05)
    writer.close()
    await writer.wait_closed()
    await asyncio.sleep(0.05)

    assert (await browser.register(GEMINI_CLI)).status == 201
    assert [record.getMessage() for record in caplog.records if record.exc_info] == []


async def test_a_registration_has_a_limited_size(browser: Browser) -> None:
    """The largest one that is accepted has exactly the size of the limit."""
    body = json_dumps(GEMINI_CLI).encode().ljust(oauth.MAX_REGISTRATION_SIZE)

    accepted = await browser.register(body)
    refused = await browser.register(body + b" ")

    assert accepted.status == 201
    assert (refused.status, refused.json.get("error")) == (400, "invalid_client_metadata")
    assert "too large" in refused.json["error_description"]


async def test_a_registered_app_has_a_limited_number_of_addresses(browser: Browser) -> None:
    """Addresses that are left out do not count."""
    redirect_uris = [f"https://app.example.com/{n}" for n in range(oauth.MAX_REDIRECT_URIS)]

    accepted = await browser.register({"redirect_uris": [*redirect_uris, "app://callback"]})
    refused = await browser.register({"redirect_uris": [*redirect_uris, "https://example.com/"]})

    assert accepted.json["redirect_uris"] == redirect_uris
    assert (refused.status, refused.json.get("error")) == (400, "invalid_redirect_uri")
    assert "more than 10 addresses" in refused.json["error_description"]


async def test_the_client_id_of_a_registered_app_has_a_limited_length(browser: Browser) -> None:
    """An app gets to the tools with the longest client ID there is."""
    redirect_uris = [f"https://app.example.com/{n}".ljust(495, "a") for n in range(3)]
    metadata = {"client_name": "App", "redirect_uris": redirect_uris}

    accepted = await browser.register(metadata)
    refused = await browser.register(
        {**metadata, "redirect_uris": [*redirect_uris[:2], f"{redirect_uris[2]}a"]}
    )

    app = {"client_id": accepted.json["client_id"], "redirect_uri": redirect_uris[2]}
    assert len(app["client_id"]) == oauth.MAX_CLIENT_ID_LENGTH == 2048
    exchanged = await browser.exchange(await browser.get_code(**app), **app)
    assert (await browser.list_tools(exchanged.json["access_token"])).status == 200
    assert (refused.status, refused.json.get("error")) == (400, "invalid_redirect_uri")
    assert "too long together" in refused.json["error_description"]


async def test_a_registered_app_gets_no_answer_at_another_address(
    browser: Browser, fetch_client: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    """The address in the request has to be one it is registered with."""
    client_id = (await browser.register(CURSOR)).json["client_id"]

    for redirect_uri, host in (
        (REDIRECT_URI, "app.example.com"),
        ("http://127.0.0.1:8787/callback", "127.0.0.1:8787"),
    ):
        page = await browser.open_consent_page(client_id=client_id, redirect_uri=redirect_uri)
        assert page.status == 400
        assert "an address that is not its own" in page.text
        assert "Location" not in page.headers
        assert f"Refused the MCP client 'Cursor ({host})': The app asked for" in caplog.text
    assert client_id not in caplog.text
    fetch_client.assert_not_awaited()


async def test_a_registration_is_not_kept_by_the_server(
    mass: MusicAssistant, browser: Browser, external_url: PropertyMock
) -> None:
    """The client ID is all there is, so it works after a restart, at the same address."""
    client_id = (await browser.register(GEMINI_CLI)).json["client_id"]
    app = {"client_id": client_id, "redirect_uri": GEMINI_CLI["redirect_uris"][0]}
    provider = mass.get_provider("mcp_server")
    assert provider is not None

    await mass.unload_provider(provider.instance_id)
    await mass.load_provider(provider.instance_id)

    assert (await browser.authorize(**app)).status == 302
    external_url.return_value = "https://new.example.com"
    browser.host = "new.example.com"
    moved = await browser.authorize(**app, resource="https://new.example.com/mcp")
    assert moved.status == 400
    assert "client_id is not known to this server" in moved.text


@pytest.mark.parametrize(
    ("external_url_value", "host", "headers"),
    [
        (None, HOST, {}),
        (f"http://{HOST}", HOST, {}),
        (f"{ISSUER}/music", HOST, {}),
        (ISSUER, "192.168.1.50:8095", {}),
        (ISSUER, f"{HOST}:8443", {}),
        (f"{ISSUER}:8443", HOST, {}),
        (ISSUER, HOST, {"X_Forwarded_Host": "other.example.com"}),
    ],
    ids=["none", "http", "path", "lan", "other_port", "no_port", "forwarded_for_another"],
)
async def test_an_app_can_not_sign_in_at_another_address(
    browser: Browser,
    external_url: PropertyMock,
    external_url_value: str | None,
    host: str,
    headers: dict[str, str],
) -> None:
    """
    The routes are there for a request to the https External URL only.

    :param external_url_value: The External URL setting.
    :param host: The host the request is sent to.
    :param headers: More headers of the request.
    """
    external_url.return_value = external_url_value
    browser.host = host

    for path in (
        "/.well-known/oauth-protected-resource/mcp",
        "/.well-known/oauth-authorization-server",
        f"/oauth/authorize?{urlencode(AUTHORIZE)}",
        "/oauth/consent",
    ):
        assert (await browser.get(path, **headers)).status == 404, path
    for path in ("/oauth/register", "/oauth/consent", "/oauth/token"):
        assert (await browser.post(path, {}, **headers)).status == 404, path
    refused = await browser._request("POST", "/mcp", json={}, headers=headers)
    assert refused.status == 401
    assert refused.headers["WWW-Authenticate"] == PLAIN_CHALLENGE
    assert browser.cookies == {}


@pytest.mark.parametrize(
    ("external_url_value", "host", "headers", "issuer"),
    [
        ("https://MA.example.com/", HOST, {}, ISSUER),
        (f"{ISSUER}:443", HOST, {}, ISSUER),
        (f"{ISSUER}:8443", f"{HOST}:8443", {}, f"{ISSUER}:8443"),
        (ISSUER, "10.0.0.5:8095", {"X_Forwarded_Host": HOST}, ISSUER),
    ],
    ids=["other_spelling", "default_port", "port", "forwarded"],
)
async def test_the_address_is_compared_by_what_it_means(
    browser: Browser,
    external_url: PropertyMock,
    external_url_value: str,
    host: str,
    headers: dict[str, str],
    issuer: str,
) -> None:
    """
    Capitals, the port of https and a reverse proxy make no difference.

    :param external_url_value: The External URL setting.
    :param host: The host the request is sent to.
    :param headers: More headers of the request.
    :param issuer: The issuer that is expected.
    """
    external_url.return_value = external_url_value
    browser.host = host

    metadata = await browser.get("/.well-known/oauth-authorization-server", **headers)

    assert metadata.json["issuer"] == issuer


@pytest.mark.parametrize(
    "params",
    [
        {"response_type": None},
        {"response_type": "token"},
        {"client_id": None},
        {"client_id": "my-client"},
        {"client_id": "WyJBcHAiLFtdXQ.c2lnbmF0dXJl"},
        {"redirect_uri": None},
        {"redirect_uri": "app://callback"},
        {"redirect_uri": "http://app.example.com/callback"},
        {"code_challenge": None},
        {"code_challenge": "short"},
        {"code_challenge_method": None},
        {"code_challenge_method": "plain"},
        {"resource": f"{RESOURCE}/"},
        {"resource": "https://other.example.com/mcp"},
    ],
)
async def test_a_request_that_can_not_be_used_stays_on_the_server(
    browser: Browser, params: dict[str, str | None]
) -> None:
    """
    The address in the request is not checked yet, so the browser does not go there.

    :param params: What is different from a valid request.
    """
    answer = await browser.authorize(**params)

    assert answer.status == 400
    assert "Location" not in answer.headers
    assert "No access given" in answer.text
    assert answer.headers.items() >= SIGN_IN_CONSENT_HEADERS.items()
    assert _links(answer) == ["/"]


@pytest.mark.parametrize("name", [*AUTHORIZE, "scope"])
async def test_a_parameter_is_given_once(browser: Browser, name: str) -> None:
    """
    A repeated parameter is refused, also with the same value.

    :param name: The name of the parameter.
    """
    params = {**AUTHORIZE, "scope": "mcp"}
    query = urlencode([*params.items(), (name, params[name])])

    answer = await browser.get(f"/oauth/authorize?{query}")

    assert answer.status == 400
    assert f"{name} is given more than once" in answer.text


@pytest.mark.parametrize("scope", ["", "mcp", "admin mcp:write"])
async def test_the_scope_an_app_asks_for_makes_no_difference(browser: Browser, scope: str) -> None:
    """
    The answer names the one scope there is, as do extra parameters nobody knows.

    :param scope: The scope the app asks for.
    """
    code = await browser.get_code(scope=scope, resource=None, prompt="consent", state=None)

    exchanged = await browser.exchange(
        code, resource=None, scope=scope, client_assertion="x", client_assertion_type="y"
    )

    assert exchanged.json["scope"] == "mcp"


async def test_the_page_says_who_gets_what(browser: Browser, fetch_client: AsyncMock) -> None:
    """The name is a claim of the app, so the addresses and the user are there as well."""
    redirect_uri = f"{REDIRECT_URI}&lang='en'"
    fetch_client.return_value = OAuthClient(
        '<b>"App"</b> {USERNAME}', "app.example.com", (redirect_uri,)
    )

    page = await browser.open_consent_page(redirect_uri=redirect_uri)

    text = _text(page)
    assert 'An app that calls itself <b>"App"</b> {USERNAME} asks for access.' in text
    assert f"Its description is published at {CLIENT_ID}. It gets its answer at:" in text
    assert f"It gets its answer at: {redirect_uri} It can use" in text
    assert (
        "<span>https://</span>app.example.com"
        "<span>/callback?tenant=a%2Bb&amp;lang=&#x27;en&#x27;</span>"
    ) in page.text
    assert "the tools of the MCP server as your user alice" in text
    assert "for 1 year" in text
    assert "Allow it only if you started this yourself and trust this address." in text
    assert "<b>" not in page.text
    assert page.headers.items() >= SIGN_IN_CONSENT_HEADERS.items()


async def test_the_page_of_a_registered_app_is_about_its_address(browser: Browser) -> None:
    """Nothing but the address tells who the app is."""
    # on a host that many people share, only the path tells whose address it is
    redirect_uri = "https://script.google.com/macros/s/AKfycb-example/exec"
    metadata = {"client_name": '<b>"App"</b> {USERNAME}', "redirect_uris": [redirect_uri]}
    client_id = (await browser.register(metadata)).json["client_id"]

    page = await browser.open_consent_page(client_id=client_id, redirect_uri=redirect_uri)

    text = _text(page)
    assert 'An app that calls itself <b>"App"</b> {USERNAME} asks for access. Any app can' in text
    assert f"go by the address it gets its answer at: {redirect_uri} It can use" in text
    assert "<span>https://</span>script.google.com<span>/macros/" in page.text
    assert "Allow it only if you started this yourself and trust this address." in text
    assert "description is published" not in text
    assert client_id not in page.text
    assert "<b>" not in page.text


async def test_the_page_asks_about_an_app_on_the_computer_of_the_user(browser: Browser) -> None:
    """Any app can listen there, so the user has to know it was started."""
    redirect_uri = "http://127.0.0.1:53211/callback"

    page = await browser.open_consent_page(redirect_uri=redirect_uri)
    answer = await browser.decide(page)

    assert f"It gets its answer at: {redirect_uri} It can use" in _text(page)
    assert "<span>http://</span>127.0.0.1:53211<span>/callback</span>" in page.text
    assert "This app runs on the computer you use now." in _text(page)
    assert answer.location.startswith(f"{redirect_uri}?code=")
    code = _query(answer.location)["code"]
    # the port counts once the app has its code
    refused = await browser.exchange(code, redirect_uri="http://127.0.0.1:53212/callback")
    assert refused.json["error"] == "invalid_grant"


async def test_the_app_hears_that_the_user_said_no(mass: MusicAssistant, browser: Browser) -> None:
    """The app gets no code, and the user is not asked again for the same request."""
    page = await browser.open_consent_page()

    denied = await browser.decide(page, "deny")
    again = await browser.decide(page)

    assert denied.status == 303
    assert denied.location.startswith(f"{REDIRECT_URI}&error=access_denied")
    returned = _query(denied.location)
    assert (returned["state"], returned["iss"]) == (STATE, ISSUER)
    assert "code" not in returned
    assert again.status == 400
    assert "Location" not in again.headers
    assert await mass.webserver.auth.database.get_count("auth_tokens") == 0


async def test_a_request_is_decided_about_once(browser: Browser) -> None:
    """Two answers at the same moment give the app one code."""
    page = await browser.open_consent_page()

    answers = await asyncio.gather(*(browser.decide(page) for _ in range(5)))

    assert sorted(answer.status for answer in answers) == [303, 400, 400, 400, 400]
    assert (await browser.get(f"/oauth/consent?request={_request_id(page)}")).status == 400


async def test_a_form_without_a_decision_leaves_the_request_open(browser: Browser) -> None:
    """Only one of the buttons of the page decides."""
    page = await browser.open_consent_page()

    assert (await browser.decide(page, "maybe")).status == 400
    assert (await browser.decide(page)).status == 303


async def test_the_page_can_be_reloaded(browser: Browser, fetch_client: AsyncMock) -> None:
    """The page keeps the user and the app it was first shown for."""
    started = await browser.authorize()
    returned = await browser.sign_in(started.location)
    fetch_client.side_effect = _slow_client

    pages = await asyncio.gather(*(browser.get(returned) for _ in range(3)))
    pages.append(await browser.get(returned))

    assert {page.status for page in pages} == {200}
    assert len({page.text for page in pages}) == 1
    fetch_client.assert_awaited_once_with(CLIENT_ID)


async def test_two_apps_are_given_access_at_the_same_time(browser: Browser) -> None:
    """The browser has one cookie, which each request keeps to."""
    first = await browser.authorize(state="first")
    cookies = dict(browser.cookies)
    second = await browser.authorize(state="second")

    assert "Set-Cookie" not in second.headers
    assert browser.cookies == cookies
    states = []
    for started in (second, first):
        page = await browser.get(await browser.sign_in(started.location))
        states.append(_query((await browser.decide(page)).location)["state"])
    assert states == ["second", "first"]


async def test_the_cookie_belongs_to_this_host_only(browser: Browser) -> None:
    """The browser returns it over https, from the sign-in page as well, and to no script."""
    started = await browser.authorize()

    name, _, rest = started.headers["Set-Cookie"].partition("=")
    value, *attributes = rest.split("; ")
    assert name == "__Host-mcp_browser"
    assert len(value) == 43
    assert set(attributes) == {"HttpOnly", "Path=/", "SameSite=Lax", "Secure"}


@pytest.mark.parametrize("cookies", [{}, {"__Host-mcp_browser": "x" * 43}], ids=["none", "other"])
async def test_a_request_stays_in_the_browser_it_was_started_in(
    browser: Browser, session: ClientSession, fetch_client: AsyncMock, cookies: dict[str, str]
) -> None:
    """
    Another browser gets neither the page nor a say in it.

    :param cookies: The cookies of the other browser.
    """
    other = Browser(browser.mass, session)
    other.cookies = cookies
    started = await browser.authorize()
    returned = await browser.sign_in(started.location)

    assert (await other.get(returned)).status == 400
    fetch_client.assert_not_awaited()
    # the browser that started it still can
    page = await browser.get(returned)
    assert page.status == 200
    assert (await other.decide(page)).status == 400
    assert (await browser.decide(page)).status == 303


@pytest.mark.parametrize("role", [UserRole.GUEST, UserRole.SERVICE])
async def test_an_account_that_is_no_person_gives_no_access(
    mass: MusicAssistant, browser: Browser, fetch_client: AsyncMock, role: UserRole
) -> None:
    """
    Another user can sign in for the same request.

    :param role: The role of the account.
    """
    await _create_user(mass, "shared", role)
    started = await browser.authorize()

    refused = await browser.get(await browser.sign_in(started.location, "shared"))

    assert refused.status == 400
    assert "This user can not give an app access" in refused.text
    fetch_client.assert_not_awaited()
    (login_url,) = _links(refused)
    page = await browser.get(await browser.sign_in(login_url))
    assert "as your user alice" in _text(page)


async def test_a_sign_in_that_did_not_succeed_can_be_tried_again(
    browser: Browser, fetch_client: AsyncMock
) -> None:
    """The page gives the reason and leads back to the sign-in page."""
    started = await browser.authorize()
    consent_url = _query(started.location)["return_url"]

    failed = await browser.get(f"{consent_url}&error=x&error_description=No+%3Cb%3Eaccount")
    no_code = await browser.get(consent_url)
    wrong_code = await browser.get(f"{consent_url}&code=x&state=y")

    for page in (failed, no_code, wrong_code):
        assert page.status == 400
        assert _links(page) == [started.location]
    assert "No &lt;b&gt;account" in failed.text
    fetch_client.assert_not_awaited()
    assert (await browser.get(await browser.sign_in(started.location))).status == 200


@pytest.mark.parametrize(
    "lookup",
    [
        {"side_effect": InvalidDataError("The document could not be read")},
        {"return_value": replace(CLIENT, redirect_uris=("https://app.example.com/other",))},
    ],
    ids=["no_document", "other_address"],
)
async def test_an_app_that_is_not_who_it_says_gets_no_answer(
    browser: Browser,
    fetch_client: AsyncMock,
    caplog: pytest.LogCaptureFixture,
    lookup: dict[str, Any],
) -> None:
    """
    The request ends there, without a second look at the app.

    :param lookup: What the lookup of the app finds.
    """
    fetch_client.configure_mock(**lookup)
    started = await browser.authorize()
    returned = await browser.sign_in(started.location)

    page = await browser.get(returned)

    assert page.status == 400
    assert "Access can not be given to it" in page.text
    assert f"Refused the MCP client '{CLIENT_ID}': The " in caplog.text
    assert _links(page) == ["/"]
    assert (await browser.get(returned)).status == 400
    assert (await browser.get(await browser.sign_in(started.location))).status == 400
    fetch_client.assert_awaited_once()


@pytest.mark.parametrize(
    ("params", "error"),
    [
        ({"grant_type": None}, "invalid_request"),
        ({"grant_type": "refresh_token"}, "unsupported_grant_type"),
        ({"client_id": None}, "invalid_request"),
        ({"code_verifier": None}, "invalid_request"),
        ({"code_verifier": ""}, "invalid_request"),
        ({"resource": f"{RESOURCE}/"}, "invalid_target"),
        ({"client_id": "https://other.example.com/client.json"}, "invalid_grant"),
        ({"redirect_uri": "https://app.example.com/callback"}, "invalid_grant"),
        ({"code_verifier": "w" * 64}, "invalid_grant"),
        ({"code": "unknown"}, "invalid_grant"),
        ({"code": None}, "invalid_request"),
    ],
)
async def test_a_code_works_for_the_app_that_asked_for_it(
    mass: MusicAssistant, browser: Browser, params: dict[str, str | None], error: str
) -> None:
    """
    The app gets the error code of the specification and no token.

    :param params: What is different from a valid request.
    :param error: The error code.
    """
    code = await browser.get_code()

    refused = await browser.exchange(**{"code": code, **params})  # type: ignore[arg-type]

    assert refused.status == 400
    assert refused.json["error"] == error
    assert refused.headers["Cache-Control"] == "no-store"
    assert refused.headers["Pragma"] == "no-cache"
    assert await mass.webserver.auth.database.get_count("auth_tokens") == 0
    # a code that was tried with something else is used up
    is_used_up = error == "invalid_grant" and "code" not in params
    assert (await browser.exchange(code)).status == (400 if is_used_up else 200)


async def test_a_code_works_once(mass: MusicAssistant, browser: Browser) -> None:
    """Also when it is used several times at the same moment."""
    code = await browser.get_code()

    answers = await asyncio.gather(
        *(browser.exchange(code, redirect_uri=None, resource=None) for _ in range(5))
    )

    assert sorted(answer.status for answer in answers) == [200, 400, 400, 400, 400]
    assert await mass.webserver.auth.database.get_count("auth_tokens") == 1


@pytest.mark.parametrize("name", ["code", "client_id", "resource"])
async def test_the_token_request_has_each_parameter_once(browser: Browser, name: str) -> None:
    """
    A repeated parameter is refused, also with the same value.

    :param name: The name of the parameter.
    """
    form = {
        "grant_type": "authorization_code",
        "code": "x",
        "client_id": CLIENT_ID,
        "code_verifier": VERIFIER,
        "resource": RESOURCE,
    }

    refused = await browser.post("/oauth/token", [*form.items(), (name, form[name])])

    assert refused.status == 400
    expected = "invalid_target" if name == "resource" else "invalid_request"
    assert refused.json["error"] == expected


async def test_the_token_request_is_a_form(browser: Browser) -> None:
    """Another body is an invalid request."""
    answers = [
        await browser._request("POST", "/oauth/token", json={"grant_type": "authorization_code"}),
        await browser._request(
            "POST",
            "/oauth/token",
            data=b"code=%ff\xff",
            headers={"Content-Type": "application/x-www-form-urlencoded; charset=unknown"},
        ),
    ]

    assert [(answer.status, answer.json["error"]) for answer in answers] == [
        (400, "invalid_request")
    ] * 2


@pytest.mark.parametrize("header", ["Basic eDp5", "Bearer x"])
async def test_an_app_does_not_prove_who_it_is(browser: Browser, header: str) -> None:
    """
    A request with something to prove it is handled as one without.

    :param header: The Authorization header of the token request.
    """
    form = {
        "grant_type": "authorization_code",
        "code": await browser.get_code(),
        "client_id": CLIENT_ID,
        "client_secret": "y",
        "code_verifier": VERIFIER,
    }

    exchanged = await browser.post("/oauth/token", form, Authorization=header)

    assert exchanged.status == 200
    assert (await browser.list_tools(exchanged.json["access_token"])).status == 200


@pytest.mark.parametrize("change", [{"enabled": 0}, {"role": "guest"}, None])
async def test_the_user_is_looked_at_again_for_the_token(
    mass: MusicAssistant, browser: Browser, user: User, change: dict[str, Any] | None
) -> None:
    """
    A user who may not give access any more ends the exchange.

    :param change: What changed for the user, None when the user is gone.
    """
    code = await browser.get_code()
    database = mass.webserver.auth.database
    if change:
        await database.update("users", {"user_id": user.user_id}, change)
    else:
        await database.delete("users", {"user_id": user.user_id})

    refused = await browser.exchange(code)

    assert refused.json["error"] == "invalid_grant"
    assert await database.get_count("auth_tokens") == 0


async def test_the_external_url_changes_during_a_sign_in(
    browser: Browser, external_url: PropertyMock
) -> None:
    """What was started at the old address ends there, also a token that worked on the LAN."""
    page = await browser.open_consent_page()
    code = await browser.get_code()
    token = (await browser.exchange(await browser.get_code())).json["access_token"]
    browser.host = "192.168.1.50:8095"
    assert (await browser.list_tools(token)).status == 200
    browser.host = "new.example.com"
    external_url.return_value = "https://new.example.com"

    assert (await browser.decide(page)).status == 400
    refused = await browser.exchange(code, resource=None)
    assert refused.json["error"] == "invalid_grant"
    assert (await browser.list_tools(token)).status == 401


async def test_a_token_for_the_server_still_works_on_the_endpoint(
    mass: MusicAssistant, browser: Browser, user: User, external_url: PropertyMock
) -> None:
    """A token the user made keeps working, with and without an External URL."""
    token = await mass.webserver.auth.create_token(user, "Mine", is_long_lived=True)

    assert (await browser.list_tools(token)).status == 200
    external_url.return_value = None
    assert (await browser.list_tools(token)).status == 200


async def test_requests_expire(browser: Browser) -> None:
    """A request and a code are of use for a while only."""
    page = await browser.open_consent_page()
    code = await browser.get_code()

    with _later(oauth.GRANT_TTL):
        assert (await browser.exchange(code)).json["error"] == "invalid_grant"
    with _later(oauth.AUTHORIZATION_TTL):
        assert (await browser.decide(page)).status == 400


async def test_the_number_of_open_requests_is_limited(browser: Browser) -> None:
    """Those that are open keep working, and there is room again once some expired."""
    page = await browser.open_consent_page()
    for _ in range(oauth.MAX_AUTHORIZATIONS - 1):
        assert (await browser.authorize()).status == 302

    refused = await browser.authorize()

    assert refused.status == 429
    assert "Location" not in refused.headers
    assert (await browser.decide(page)).status == 303
    assert (await browser.authorize()).status == 302
    assert (await browser.authorize()).status == 429
    with _later(oauth.AUTHORIZATION_TTL):
        assert (await browser.authorize()).status == 302


async def test_the_app_hears_that_too_many_codes_are_open(browser: Browser) -> None:
    """The app can ask again later."""
    page = await browser.open_consent_page()

    with patch.object(login_flow.ExpiringStore, "add", side_effect=RateLimited("Too many")):
        answer = await browser.decide(page)

    returned = _query(answer.location)
    assert returned["error"] == "temporarily_unavailable"
    assert (returned["state"], returned["iss"]) == (STATE, ISSUER)


async def test_a_server_without_users_signs_nobody_in(
    mass: MusicAssistant, session: ClientSession, external_url: PropertyMock
) -> None:
    """The first user is made in the web app."""
    assert external_url
    assert not mass.webserver.auth.has_users

    answer = await Browser(mass, session).authorize()

    assert answer.status == 503
    assert "Location" not in answer.headers


async def test_nothing_that_gives_access_is_logged(
    browser: Browser, caplog: pytest.LogCaptureFixture
) -> None:
    """The log says who gave what access, without the codes and the token."""
    page = await browser.open_consent_page()
    code = _query((await browser.decide(page)).location)["code"]
    token = (await browser.exchange(code)).json["access_token"]

    messages = "\n".join(
        record.getMessage() for record in caplog.records if "aiohttp" not in record.name
    )
    assert "User 'alice' gave 'Example app (app.example.com)' access to the MCP server" in messages
    for secret in (code, token, *browser.cookies.values()):
        assert secret not in messages


async def test_the_routes_go_with_the_provider(mass: MusicAssistant, browser: Browser) -> None:
    """A server without the MCP server offers no sign-in for it."""
    provider = mass.get_provider("mcp_server")
    assert provider is not None
    assert (await browser.get("/.well-known/oauth-authorization-server")).status == 200

    await mass.unload_provider(provider.instance_id)

    assert (await browser.get("/.well-known/oauth-authorization-server")).status == 404
    assert (await browser.authorize()).status == 404


async def test_a_reload_of_the_provider_ends_what_is_open(
    mass: MusicAssistant, browser: Browser
) -> None:
    """Nothing of a sign-in is kept, and the next one completes."""
    page = await browser.open_consent_page()
    code = await browser.get_code()
    provider = mass.get_provider("mcp_server")
    assert provider is not None

    await mass.unload_provider(provider.instance_id)
    await mass.load_provider(provider.instance_id)

    assert mass.get_provider("mcp_server") not in (None, provider)
    assert (await browser.decide(page)).status == 400
    assert (await browser.exchange(code)).json["error"] == "invalid_grant"
    token = (await browser.exchange(await browser.get_code())).json["access_token"]
    assert (await browser.list_tools(token)).status == 200


async def _create_user(mass: MusicAssistant, username: str, role: UserRole) -> User:
    """
    Create a user who signs in with a password.

    :param mass: The server.
    :param username: The name of the user.
    :param role: The role of the user.
    """
    builtin = mass.webserver.auth.login_providers["builtin"]
    assert isinstance(builtin, BuiltinLoginProvider)
    return await builtin.create_user_with_password(username, PASSWORD, role=role)


async def _slow_client(_: str) -> OAuthClient:
    """Return the app of the tests after a moment."""
    await asyncio.sleep(0.05)
    return CLIENT


@contextmanager
def _later(seconds: float) -> Iterator[None]:
    """
    Move the clock of the sign-ins of apps forward.

    :param seconds: How far.
    """
    now = time.monotonic()
    clock = MagicMock(monotonic=lambda: now + seconds)
    with patch.object(oauth, "time", clock), patch.object(login_flow, "time", clock):
        yield


def _request_id(page: Answer) -> str:
    """
    Return the id of the request a page asks about.

    :param page: The page.
    """
    match = re.search(r'name="request" value="([^"]+)"', page.text)
    assert match is not None, page.text
    return match[1]


def _links(page: Answer) -> list[str]:
    """
    Return the addresses the links of a page lead to.

    :param page: The page.
    """
    return [html.unescape(link) for link in re.findall(r'<a [^>]*?href="([^"]*)"', page.text)]


def _text(page: Answer) -> str:
    """
    Return the text of a page as the user reads it.

    :param page: The page.
    """
    return " ".join(html.unescape(re.sub(r"<[^>]*>", "", page.text)).split())


def _query(url: str) -> dict[str, str]:
    """
    Return the query parameters of a URL.

    :param url: The URL.
    """
    return {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}
