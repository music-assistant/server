"""
The OAuth clients of the builtin MCP server.

A client is described by a client ID metadata document, or it registers itself. The client ID of a
registered client holds its description, so the server does not keep it.
"""

from __future__ import annotations

import base64
import hmac
import socket
from dataclasses import dataclass
from ipaddress import IPv4Address, ip_address
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import unquote, urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar, TCPConnector
from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.resolver import DefaultResolver
from music_assistant_models.errors import InvalidDataError
from yarl import URL

from music_assistant.helpers import ssl as ssl_util
from music_assistant.helpers.json import json_dumps, json_loads
from music_assistant.helpers.util import is_public_url

if TYPE_CHECKING:
    from aiohttp import StreamReader

DOCUMENT_TIMEOUT: Final = 5
MAX_DOCUMENT_SIZE: Final = 64 * 1024
MAX_CLIENT_NAME_LENGTH: Final = 64
# The name of a registered app that did not give one
UNNAMED_CLIENT: Final = "Unnamed app"
# Characters of an address that a registered app can get its answer at
MAX_REDIRECT_URI_LENGTH: Final = 512
LOOPBACK_HOSTS: Final = frozenset({"localhost", "127.0.0.1", "::1"})


@dataclass(frozen=True)
class OAuthClient:
    """An app that asks a user for access, as it describes itself."""

    name: str  # what the app calls itself
    host: str | None  # where its document is published, None for a registered app
    redirect_uris: tuple[str, ...]


async def fetch_client(client_id: str) -> OAuthClient:
    """
    Return the client a client ID belongs to, from the document that is published there.

    :param client_id: The client ID, which is the URL of the document.
    :raises InvalidDataError: If the client ID or its document is not valid.
    """
    if not is_document_url(client_id):
        raise InvalidDataError("The client_id is not the address of a client document")
    try:
        body = await _read_document(client_id)
    except (ClientError, OSError, ValueError) as err:
        raise InvalidDataError("The document that describes the app could not be read") from err
    return parse_client_document(client_id, body)


def parse_client_document(client_id: str, body: bytes) -> OAuthClient:
    """
    Return the client that a client ID metadata document describes.

    :param client_id: The (valid) client ID the document was read from.
    :param body: The content of the document.
    :raises InvalidDataError: If the document does not describe that client.
    """
    try:
        document = json_loads(body)
    except ValueError as err:
        raise InvalidDataError("The document that describes the app is not JSON") from err
    if not isinstance(document, dict) or document.get("client_id") != client_id:
        raise InvalidDataError("The document that describes the app belongs to another app")
    name = _clean_name(document.get("client_name"))
    redirect_uris = document.get("redirect_uris")
    if (
        not name
        or not isinstance(redirect_uris, list)
        or not redirect_uris
        or not all(isinstance(uri, str) for uri in redirect_uris)
    ):
        raise InvalidDataError("The document that describes the app is not complete")
    return OAuthClient(
        name=name, host=urlsplit(client_id).netloc, redirect_uris=tuple(redirect_uris)
    )


def parse_registration(body: bytes) -> OAuthClient:
    """
    Return the client that a registration describes.

    The client has only those of its addresses that an app can get its answer at, possibly none.

    :param body: The content of the registration request.
    :raises InvalidDataError: If it is not the description of an app.
    """
    try:
        metadata = json_loads(body)
    except ValueError as err:
        raise InvalidDataError("The description of the app is not JSON") from err
    if not isinstance(metadata, dict):
        raise InvalidDataError("The description of the app is not a JSON object")
    name = metadata.get("client_name", "")
    redirect_uris = metadata.get("redirect_uris", [])
    if not isinstance(name, str) or not isinstance(redirect_uris, list):
        raise InvalidDataError("client_name is not a text or redirect_uris is not a list")
    accepted = [
        uri
        for uri in redirect_uris
        if isinstance(uri, str)
        and len(uri) <= MAX_REDIRECT_URI_LENGTH
        and is_valid_redirect_uri(uri)
    ]
    return OAuthClient(
        name=_clean_name(name) or UNNAMED_CLIENT,
        host=None,
        redirect_uris=tuple(dict.fromkeys(accepted)),
    )


def create_client_id(client: OAuthClient, issuer: str, key: bytes) -> str:
    """
    Return the client ID of a registered client, which holds its name and addresses.

    :param client: The client.
    :param issuer: The issuer the client registers with.
    :param key: The key to sign the client ID with.
    """
    record = _encode(json_dumps([client.name, client.redirect_uris]).encode())
    return f"{record}.{_sign(record, issuer, key)}"


def read_client_id(client_id: str, issuer: str, key: bytes) -> OAuthClient | None:
    """
    Return the registered client a client ID was made for, None if it was not made with this key.

    :param client_id: The client ID as the client sent it.
    :param issuer: The issuer the client sent it to.
    :param key: The key to check the signature with.
    """
    record, _, signature = client_id.partition(".")
    if not client_id.isascii() or not hmac.compare_digest(signature, _sign(record, issuer, key)):
        return None
    name, redirect_uris = json_loads(base64.urlsafe_b64decode(f"{record}=="))
    return OAuthClient(name=name, host=None, redirect_uris=tuple(redirect_uris))


def is_document_url(client_id: str) -> bool:
    """
    Return whether a client ID is the URL of a client ID metadata document on a public host.

    :param client_id: The client ID as the client sent it.
    """
    if not _is_plain_url(client_id):
        return False
    url = urlsplit(client_id)
    if url.scheme != "https" or not url.path or not is_public_url(f"https://{url.netloc}"):
        return False
    if any(unquote(segment) in (".", "..") for segment in url.path.split("/")):
        return False
    # a host name is required, as the check of the address is made on the result of its lookup: an
    # IPv6 address has a colon, and every notation of an IPv4 address ends with a number
    host = (url.hostname or "").rstrip(".")
    last_label = host.rpartition(".")[2]
    return not (":" in host or last_label.isdigit() or last_label.startswith("0x"))


def is_valid_redirect_uri(redirect_uri: str) -> bool:
    """
    Return whether an app can get its answer at an address: https, or http on this computer.

    :param redirect_uri: The address as the client sent it.
    """
    if not _is_plain_url(redirect_uri):
        return False
    url = urlsplit(redirect_uri)
    return url.scheme == "https" or (url.scheme == "http" and is_loopback_uri(redirect_uri))


def is_loopback_uri(uri: str) -> bool:
    """
    Return whether a URL leads to the computer that opens it.

    :param uri: The URL.
    """
    return urlsplit(uri).hostname in LOOPBACK_HOSTS


def is_registered_redirect_uri(redirect_uri: str, client: OAuthClient) -> bool:
    """
    Return whether a client lists an address as one it can get its answer at.

    The port of an http address on this computer is left out of the comparison, as an app
    listens on any free one.

    :param redirect_uri: The (valid) address the client asks for.
    :param client: The client.
    """
    if redirect_uri in client.redirect_uris:
        return True
    if not redirect_uri.startswith("http:"):
        return False
    wanted = _without_port(redirect_uri)
    return any(
        _without_port(registered) == wanted
        for registered in client.redirect_uris
        if registered.startswith("http:") and is_valid_redirect_uri(registered)
    )


async def read_limited(content: StreamReader, max_size: int) -> bytes:
    """
    Return all of a description of an app that is being received.

    :param content: Where the description is read from.
    :param max_size: The number of bytes it may have.
    :raises InvalidDataError: If it is larger.
    """
    body = bytearray()
    async for chunk in content.iter_any():
        body += chunk
        if len(body) > max_size:
            raise InvalidDataError("The description of the app is too large")
    return bytes(body)


class _PublicResolver(AbstractResolver):
    """Resolver that only returns addresses on the internet, which are the ones connected to."""

    def __init__(self) -> None:
        """Initialize the resolver."""
        self._resolver = DefaultResolver()

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        """
        Return the public addresses of a host.

        :param host: The host name.
        :param port: The port to connect to.
        :param family: The address family to look up.
        :raises OSError: If the host has no public address.
        """
        results = await self._resolver.resolve(host, port, family)
        if public := [result for result in results if _is_public_address(result["host"])]:
            return public
        raise OSError(f"{host} has no public address")

    async def close(self) -> None:
        """Release the resolver."""
        await self._resolver.close()


async def _read_document(url: str) -> bytes:
    """
    Return the content of a document on the internet.

    :param url: The URL of the document.
    :raises InvalidDataError: If the answer is not a document or it is too large.
    :raises ClientError: If the request fails.
    :raises OSError: If the host can not be reached in time.
    """
    # a session of its own: no cookies, no proxy or credentials from the environment, and only
    # connections to public addresses
    resolver = _PublicResolver()
    try:
        connector = TCPConnector(resolver=resolver, ssl=ssl_util.client_context())
        async with (
            ClientSession(
                connector=connector,
                cookie_jar=DummyCookieJar(),
                timeout=ClientTimeout(total=DOCUMENT_TIMEOUT),
                headers={"Accept": "application/json", "Accept-Encoding": "identity"},
                auto_decompress=False,
            ) as session,
            session.get(URL(url, encoded=True), allow_redirects=False) as response,
        ):
            if response.status != 200:
                raise InvalidDataError("The document that describes the app could not be read")
            return await read_limited(response.content, MAX_DOCUMENT_SIZE)
    finally:
        # the connector leaves a resolver it was given open
        await resolver.close()


def _is_public_address(address: str) -> bool:
    """
    Return whether an IP address is one of a single host on the internet.

    :param address: The IP address.
    """
    ip = ip_address(address)
    if isinstance(ip, IPv4Address):
        return ip.is_global and not ip.is_multicast
    # 2000::/3 holds the addresses of hosts; outside of it are also those that stand for an IPv4
    # address on the local network (NAT64), which count as global
    return ip.is_global and ip.packed[0] >> 5 == 1


def _is_plain_url(url: str) -> bool:
    """
    Return whether every reader of a URL sees the same host in it, and it has no fragment.

    :param url: The URL.
    """
    if any(not "\x21" <= char <= "\x7e" or char in '\\#"<>' for char in url):
        return False
    try:
        parts = urlsplit(url)
        # reading the port raises on a malformed one
        _ = parts.port
        host = URL(url, encoded=True).host
    except ValueError:
        return False
    return bool(host) and host == parts.hostname and "@" not in parts.netloc


def _without_port(uri: str) -> tuple[str, str]:
    """
    Return the host of a URL as it is written, and what follows it, without the port.

    :param uri: The URL, without credentials.
    """
    url = urlsplit(uri)
    host = url.netloc if url.port is None else url.netloc.rpartition(":")[0]
    return host, uri.split(url.netloc, 1)[1]


def _clean_name(name: Any) -> str:
    """
    Return the name of an app on one line, empty when it has none.

    :param name: The name as the app gives it.
    """
    if not isinstance(name, str):
        return ""
    printable = "".join(char if char.isprintable() else " " for char in name)
    return " ".join(printable.split())[:MAX_CLIENT_NAME_LENGTH].strip()


def _sign(record: str, issuer: str, key: bytes) -> str:
    """
    Return the signature of the record in a client ID.

    :param record: The record, which has no spaces.
    :param issuer: The issuer the client ID is for.
    :param key: The key to sign with.
    """
    return _encode(hmac.digest(key, f"{issuer} {record}".encode(), "sha256"))


def _encode(data: bytes) -> str:
    """
    Return data as text that can be used in a URL as it is.

    :param data: The data.
    """
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()
