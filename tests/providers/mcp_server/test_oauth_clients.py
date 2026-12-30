"""Tests for the client ID metadata documents of the OAuth clients of the MCP server."""

from __future__ import annotations

import asyncio
import socket
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from aiohttp.resolver import DefaultResolver
from aiohttp.test_utils import TestServer
from music_assistant_models.errors import InvalidDataError

from music_assistant.helpers.json import json_dumps
from music_assistant.providers.mcp_server import oauth_clients
from music_assistant.providers.mcp_server.oauth_clients import (
    MAX_DOCUMENT_SIZE,
    OAuthClient,
    fetch_client,
    is_registered_redirect_uri,
    is_valid_client_id,
    is_valid_redirect_uri,
    parse_client_document,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

CLIENT_ID = "https://app.example.com/oauth/client.json"
DOCUMENT = {
    "client_id": CLIENT_ID,
    "client_name": "Example app",
    "redirect_uris": ["https://app.example.com/callback"],
}
# the documents of known apps, as they were published in December 2026
CLAUDE_CODE = {
    "client_id": "https://claude.ai/oauth/claude-code-client-metadata",
    "client_name": "Claude Code",
    "client_uri": "https://claude.ai",
    "redirect_uris": ["http://localhost/callback", "http://127.0.0.1/callback"],
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "application_type": "native",
    "token_endpoint_auth_method": "none",
}
CHATGPT = {
    "client_id": "https://chatgpt.com/oauth/client.json",
    "client_uri": "https://chatgpt.com/",
    "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"],
    "client_name": "ChatGPT",
    "token_endpoint_auth_method": "private_key_jwt",
    "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"],
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "token_endpoint_auth_signing_alg": "RS256",
    "jwks_uri": "https://chatgpt.com/oauth/jwks.json",
}
VS_CODE = {
    "client_name": "Visual Studio Code",
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "token_endpoint_auth_method": "none",
    "application_type": "native",
    "client_id": "https://vscode.dev/oauth/client-metadata.json",
    "client_uri": "https://vscode.dev/product",
    "redirect_uris": ["http://127.0.0.1:33418/", "https://vscode.dev/redirect"],
}


class DocumentHost:
    """A local server that stands in for the public host of a document."""

    def __init__(self) -> None:
        """Initialize the host with a valid document."""
        self.response = web.json_response(DOCUMENT)
        self.requests: list[web.Request] = []
        self.delay = 0.0
        # what closes the resolver of the server
        self.close_resolver = AsyncMock()

    async def handle(self, request: web.Request) -> web.Response:
        """
        Answer a request for the document.

        :param request: The request.
        """
        self.requests.append(request)
        await asyncio.sleep(self.delay)
        return self.response


@pytest.fixture
async def document_host() -> AsyncGenerator[DocumentHost]:
    """Provide the host that every client ID leads to, over http."""
    host = DocumentHost()
    app = web.Application()
    app.router.add_get("/{path:.*}", host.handle)
    read_document = oauth_clients._read_document
    async with TestServer(app) as server:
        lookup = AsyncMock(return_value=[_address("127.0.0.1", server.port or 0)])
        with (
            patch.object(DefaultResolver, "resolve", lookup),
            patch.object(DefaultResolver, "close", host.close_resolver),
            patch.object(oauth_clients, "_is_public_address", return_value=True),
            patch.object(
                oauth_clients,
                "_read_document",
                lambda url: read_document(url.replace("https:", "http:")),
            ),
        ):
            yield host


@pytest.mark.parametrize(
    ("document", "name", "host"),
    [
        (CLAUDE_CODE, "Claude Code", "claude.ai"),
        (CHATGPT, "ChatGPT", "chatgpt.com"),
        (VS_CODE, "Visual Studio Code", "vscode.dev"),
    ],
    ids=["claude_code", "chatgpt", "vs_code"],
)
def test_the_documents_of_known_apps_are_understood(
    document: dict[str, Any], name: str, host: str
) -> None:
    """
    How the app can prove who it is plays no part, as every app is a public client.

    :param document: The document of the app.
    :param name: The name of the app.
    :param host: The host of the document.
    """
    client = parse_client_document(document["client_id"], json_dumps(document).encode())

    assert client == OAuthClient(name, host, tuple(document["redirect_uris"]))


@pytest.mark.parametrize(
    "change",
    [
        {"client_id": f"{CLIENT_ID}/"},
        {"client_id": None},
        {"client_name": None},
        {"client_name": " \u202e\n"},
        {"client_name": 5},
        {"redirect_uris": None},
        {"redirect_uris": []},
        {"redirect_uris": "https://app.example.com/callback"},
        {"redirect_uris": ["https://app.example.com/callback", 5]},
    ],
)
def test_a_document_that_does_not_describe_the_app_is_refused(change: dict[str, Any]) -> None:
    """
    The document names its own address, the app and where it gets its answers.

    :param change: What is different from a valid document.
    """
    with pytest.raises(InvalidDataError):
        parse_client_document(CLIENT_ID, json_dumps({**DOCUMENT, **change}).encode())


@pytest.mark.parametrize("body", [b"", b"<html>", b"[]", b"\xff"])
def test_a_document_that_is_no_json_object_is_refused(body: bytes) -> None:
    """
    Only a JSON object describes an app.

    :param body: The content of the document.
    """
    with pytest.raises(InvalidDataError):
        parse_client_document(CLIENT_ID, body)


def test_the_name_of_an_app_is_one_short_line() -> None:
    """Characters that are not visible do not reach the page or the list of tokens."""
    document = {**DOCUMENT, "client_name": f"  My\n\u202eapp\x00 {'x' * 100}"}

    client = parse_client_document(CLIENT_ID, json_dumps(document).encode())

    assert client.name == f"My app {'x' * 57}"


@pytest.mark.parametrize(
    ("client_id", "expected"),
    [
        (CLIENT_ID, True),
        ("https://app.example.com:8443/client?version=2", True),
        ("https://app.example.com/", True),
        ("https://app1.example.com/doc", True),
        ("https://1password.com/doc", True),
        ("https://app.example.com", False),
        ("http://app.example.com/client.json", False),
        ("https://app.example.com/client.json#", False),
        ("https://app.example.com/client.json#part", False),
        ("https://user@app.example.com/client.json", False),
        ("https://user:secret@app.example.com/client.json", False),
        ("https://app.example.com/../client.json", False),
        ("https://app.example.com/a/./client.json", False),
        ("https://app.example.com/%2E%2e/client.json", False),
        ("https://app.example.com:port/client.json", False),
        ("https://app.example.com\\@other.example.com/client.json", False),
        ("https://app.example.com/client .json", False),
        ("https://app.example.com/client\n.json", False),
        ("https://localhost/client.json", False),
        ("https://nas.local/client.json", False),
        ("https://192.168.1.5/client.json", False),
        ("https://1.1.1.1/client.json", False),
        ("https://1.1.1.1./client.json", False),
        ("https://127.1/client.json", False),
        ("https://192.168.1/client.json", False),
        ("https://169.254.43518/client.json", False),
        ("https://2130706433/client.json", False),
        ("https://0x7f.1/client.json", False),
        ("https://127.0x1/client.json", False),
        ("https://127.0X1/client.json", False),
        ("https://0x7f000001/client.json", False),
        ("https://[2606:4700:4700::1111]/client.json", False),
        ("my-client", False),
        ("", False),
    ],
)
def test_a_client_id_is_the_address_of_a_public_document(client_id: str, expected: bool) -> None:
    """
    Any other client ID is refused before anything is sent.

    :param client_id: The client ID.
    :param expected: Whether it is accepted.
    """
    assert is_valid_client_id(client_id) is expected


@pytest.mark.parametrize(
    ("redirect_uri", "expected"),
    [
        ("https://app.example.com/callback?tenant=a%2Bb", True),
        ("http://localhost:53211/callback", True),
        ("http://127.0.0.1/callback", True),
        ("http://[::1]:53211/callback", True),
        ("http://app.example.com/callback", False),
        ("http://127.0.0.1.example.com/callback", False),
        ("http://127.0.0.2/callback", False),
        ("https://app.example.com/callback#part", False),
        ("https://user@app.example.com/callback", False),
        ("http://localhost@app.example.com/callback", False),
        ("https://app.example.com\\.other.example.com/", False),
        ("https://app.example.com/call back", False),
        ("cursor://callback", False),
        ("javascript:alert(1)", False),
        ("/callback", False),
        ("https:///callback", False),
        ("", False),
    ],
)
def test_an_answer_goes_over_https_or_to_this_computer(redirect_uri: str, expected: bool) -> None:
    """
    An address is clear about the host it leads to.

    :param redirect_uri: The address.
    :param expected: Whether it is accepted.
    """
    assert is_valid_redirect_uri(redirect_uri) is expected


@pytest.mark.parametrize(
    ("redirect_uri", "expected"),
    [
        ("https://app.example.com/callback?a=1", True),
        ("https://app.example.com/callback", False),
        ("https://app.example.com/callback?a=1&b=2", False),
        ("https://app.example.com:8443/callback?a=1", False),
        ("https://app.example.com/callback/?a=1", False),
        ("https://APP.example.com/callback?a=1", False),
        ("http://localhost/callback", True),
        ("http://localhost:53211/callback", True),
        ("http://localhost:53211/other", False),
        ("http://localhost:53211/callback?a=1", False),
        ("https://localhost:53211/callback", False),
        ("http://127.0.0.1:53211/callback", False),
        ("http://[::1]:53211/callback", True),
    ],
)
def test_an_address_is_registered_as_it_is_written(redirect_uri: str, expected: bool) -> None:
    """
    Only the port of an http address on this computer may differ.

    :param redirect_uri: The address the app asks for.
    :param expected: Whether it is one of the app.
    """
    client = OAuthClient(
        "App",
        "app.example.com",
        (
            "https://app.example.com/callback?a=1",
            "http://localhost/callback",
            "http://[::1]:1/callback",
        ),
    )

    assert is_registered_redirect_uri(redirect_uri, client) is expected


async def test_a_document_is_read_from_its_own_address(document_host: DocumentHost) -> None:
    """The request holds nothing about the server or its user."""
    client = await fetch_client(CLIENT_ID)

    assert client == OAuthClient(
        "Example app", "app.example.com", ("https://app.example.com/callback",)
    )
    (request,) = document_host.requests
    assert request.path_qs == "/oauth/client.json"
    assert request.headers["Host"].partition(":")[0] == "app.example.com"
    assert not request.headers.keys() & {"Cookie", "Authorization", "Referer"}
    document_host.close_resolver.assert_awaited_once_with()


async def test_a_document_is_known_by_its_content(document_host: DocumentHost) -> None:
    """A host may label the JSON as plain text."""
    document_host.response = web.Response(text=json_dumps(DOCUMENT), content_type="text/plain")

    assert (await fetch_client(CLIENT_ID)).name == "Example app"


@pytest.mark.parametrize(
    "response",
    [
        web.json_response(DOCUMENT, status=404),
        web.json_response(DOCUMENT, status=302, headers={"Location": "/other"}),
        web.json_response({**DOCUMENT, "x": "x" * MAX_DOCUMENT_SIZE}),
    ],
    ids=["not_found", "redirect", "too_large"],
)
async def test_an_answer_that_is_not_the_document_is_refused(
    document_host: DocumentHost, response: web.Response
) -> None:
    """
    The document is read from the address itself, up to a size.

    :param response: What the host answers.
    """
    document_host.response = response

    with pytest.raises(InvalidDataError):
        await fetch_client(CLIENT_ID)

    assert len(document_host.requests) == 1
    document_host.close_resolver.assert_awaited_once_with()


async def test_a_host_that_does_not_answer_is_given_up_on(document_host: DocumentHost) -> None:
    """The user does not wait for a host that takes too long."""
    document_host.delay = 1

    with (
        patch.object(oauth_clients, "DOCUMENT_TIMEOUT", 0.05),
        pytest.raises(InvalidDataError, match="could not be read"),
    ):
        await fetch_client(CLIENT_ID)

    document_host.close_resolver.assert_awaited_once_with()


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.5",
        "192.168.1.5",
        "169.254.169.254",
        "100.64.0.5",
        "0.0.0.0",
        "224.0.0.251",
        "255.255.255.255",
        "::1",
        "::",
        "fe80::1%1",
        "fd00::5",
        "fec0::1",
        "ff0e::1",
        "::ffff:192.168.1.5",
        "::192.168.1.5",
        "64:ff9b::c0a8:105",
        "2002:c0a8:105::1",
        "2001:db8::1",
    ],
)
async def test_a_name_that_leads_to_another_network_is_not_connected_to(address: str) -> None:
    """
    The address is checked that is connected to, whatever the name looks like.

    :param address: The address the name leads to.
    """
    lookup = AsyncMock(return_value=[_address(address, 443)])
    with (
        patch.object(DefaultResolver, "resolve", lookup),
        patch("aiohttp.connector.TCPConnector._wrap_create_connection") as connect,
        pytest.raises(InvalidDataError),
    ):
        await fetch_client(CLIENT_ID)

    lookup.assert_awaited_once()
    connect.assert_not_called()


async def test_only_the_public_addresses_of_a_name_are_used() -> None:
    """A name with several addresses is connected to at the public ones."""
    lookup = AsyncMock(
        return_value=[
            _address(address, 443) for address in ("10.0.0.5", "1.1.1.1", "2606:4700:4700::1111")
        ]
    )
    with patch.object(DefaultResolver, "resolve", lookup):
        resolver = oauth_clients._PublicResolver()
        results = await resolver.resolve("app.example.com", 443)
        await resolver.close()

    assert [result["host"] for result in results] == ["1.1.1.1", "2606:4700:4700::1111"]


def _address(host: str, port: int) -> dict[str, Any]:
    """
    Return a result of a lookup.

    :param host: The IP address.
    :param port: The port.
    """
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    return {
        "hostname": "app.example.com",
        "host": host,
        "port": port,
        "family": family,
        "proto": 0,
        "flags": 0,
    }
