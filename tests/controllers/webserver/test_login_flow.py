"""Tests for the pending sign-ins, PKCE helpers and transport detection of the sign-in flow."""

from __future__ import annotations

import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.api import CommandMessage
from music_assistant_models.errors import RateLimited

from music_assistant.controllers.webserver import websocket_client
from music_assistant.controllers.webserver.helpers import login_flow
from music_assistant.controllers.webserver.helpers.login_flow import (
    MAX_PENDING_LOGINS,
    PENDING_LOGIN_TTL,
    AuthTransport,
    PendingLoginStore,
    verify_pkce,
)
from music_assistant.controllers.webserver.websocket_client import WebsocketClientHandler
from music_assistant.helpers.pkce import pkce_challenge

if TYPE_CHECKING:
    from collections.abc import Iterator

    from music_assistant.controllers.webserver.controller import WebserverController

# the code verifier and challenge of RFC 7636, appendix B
RFC_7636_VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
RFC_7636_CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_pkce_challenge_matches_the_rfc_example() -> None:
    """The S256 challenge of the RFC 7636 example verifier is the one the RFC lists."""
    assert pkce_challenge(RFC_7636_VERIFIER) == RFC_7636_CHALLENGE
    assert verify_pkce(RFC_7636_VERIFIER, RFC_7636_CHALLENGE)
    assert not verify_pkce("another-verifier", RFC_7636_CHALLENGE)


@pytest.mark.parametrize(
    "verifier", ["short", "x" * 129, "ü" * 43], ids=["short", "long", "non_ascii"]
)
def test_verify_pkce_refuses_a_verifier_outside_rfc_7636(verifier: str) -> None:
    """
    A verifier outside the RFC 7636 syntax is refused, even when its challenge matches.

    :param verifier: The code verifier presented.
    """
    assert not verify_pkce(verifier, pkce_challenge(verifier))


@pytest.mark.parametrize(
    ("return_url", "prefix"),
    [
        (None, "w."),
        ("https://app.music-assistant.io/#/home", "w."),
        ("musicassistant://auth/callback", "n."),
    ],
)
def test_state_prefix_follows_the_return_url(return_url: str | None, prefix: str) -> None:
    """
    A sign-in returning to the mobile app gets an "n." state, any other a "w." state.

    :param return_url: The URL the sign-in returns to.
    :param prefix: The expected state prefix.
    """
    pending = PendingLoginStore().start(
        "homeassistant",
        AuthTransport.DIRECT,
        "http://ma.local/cb",
        "verifier",
        return_url=return_url,
    )

    assert pending.state.startswith(prefix)
    assert len(pending.state) > 40


def test_a_pending_sign_in_is_used_once() -> None:
    """Popping a pending sign-in returns it once."""
    store = PendingLoginStore()
    pending = store.start("homeassistant", AuthTransport.DIRECT, "http://ma.local/cb", "verifier")

    assert store.pop(pending.state) is pending
    assert store.pop(pending.state) is None
    assert store.pop("w.unknown") is None


def test_an_expired_sign_in_is_not_returned() -> None:
    """A pending sign-in popped after its lifetime is refused and removed."""
    store = PendingLoginStore()
    pending = store.start("homeassistant", AuthTransport.DIRECT, "http://ma.local/cb", "verifier")

    with _monotonic_after(PENDING_LOGIN_TTL):
        assert store.pop(pending.state) is None
    assert pending.state not in store._pending


def test_starts_beyond_the_limit_are_refused_until_some_expire() -> None:
    """A start at the limit is refused, and accepted again once the pending ones expired."""
    store = PendingLoginStore()
    for _ in range(MAX_PENDING_LOGINS):
        store.start("homeassistant", AuthTransport.DIRECT, "http://ma.local/cb", "verifier")

    with pytest.raises(RateLimited):
        store.start("homeassistant", AuthTransport.DIRECT, "http://ma.local/cb", "verifier")
    with _monotonic_after(PENDING_LOGIN_TTL):
        pending = store.start(
            "homeassistant", AuthTransport.DIRECT, "http://ma.local/cb", "verifier"
        )

    assert list(store._pending) == [pending.state]


@pytest.mark.parametrize(
    ("dialed_from", "connected_from", "session_id", "expected"),
    [
        (("127.0.0.1", 50001), ("127.0.0.1", 50001), "live", AuthTransport.REMOTE),
        (("::1", 50001, 0, 0), ("::1", 50001, 0, 0), "live", AuthTransport.REMOTE),
        (("192.168.1.10", 50001), ("192.168.1.10", 50001), "live", AuthTransport.REMOTE),
        (("127.0.0.1", 50001), ("127.0.0.1", 50002), "live", AuthTransport.DIRECT),
        (("127.0.0.1", 50001), ("192.168.1.20", 50001), "live", AuthTransport.DIRECT),
        (None, ("127.0.0.1", 50001), "live", AuthTransport.DIRECT),
        (("127.0.0.1", 50001), ("127.0.0.1", 50001), "gone", AuthTransport.DIRECT),
        (("127.0.0.1", 50001), ("127.0.0.1", 50001), None, AuthTransport.DIRECT),
    ],
    ids=[
        "loopback",
        "ipv6_loopback",
        "bind_ip",
        "other_connection_from_the_gateway_address",
        "other_peer",
        "gateway_connection_not_open",
        "spoofed_session",
        "no_session",
    ],
)
async def test_remote_access_is_detected_from_the_gateway_connection(
    webserver: WebserverController,
    dialed_from: tuple[Any, ...] | None,
    connected_from: tuple[Any, ...],
    session_id: str | None,
    expected: AuthTransport,
) -> None:
    """
    A connection is remote only when it is the one the gateway opened for a session it knows.

    :param dialed_from: The socket address the gateway dialed its connection for the session
        from, or None when it has not opened one.
    :param connected_from: The socket address the connection came from.
    :param session_id: The WebRTC session id the connection claims, if any.
    :param expected: The expected transport.
    """
    local_ws = None
    if dialed_from is not None:
        local_ws = MagicMock()
        local_ws.get_extra_info.side_effect = {"sockname": dialed_from}.get
    webserver.remote_access.gateway = MagicMock(sessions={"live": MagicMock(local_ws=local_ws)})
    client = _ws_client(webserver, connected_from, session_id)

    assert client.auth_transport is expected
    assert client.webrtc_session_id == (session_id if expected is AuthTransport.REMOTE else None)


async def test_no_remote_access_without_a_gateway(webserver: WebserverController) -> None:
    """Without a running gateway no connection is remote."""
    client = _ws_client(webserver, ("127.0.0.1", 50001), "live")

    assert client.auth_transport is AuthTransport.DIRECT


async def test_an_ingress_connection_is_ingress(webserver: WebserverController) -> None:
    """A connection from the ingress proxy is an ingress connection."""
    with patch.object(websocket_client, "is_request_from_ingress_proxy", return_value=True):
        client = _ws_client(webserver, ("172.30.32.2", 50001), None)

    assert client.auth_transport is AuthTransport.INGRESS


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"Host": "192.168.1.10:8095"}, "http://192.168.1.10:8095"),
        (
            {"Host": "192.168.1.10:8095", "Origin": "https://ma.example.com"},
            "https://ma.example.com",
        ),
        ({"Host": "192.168.1.10:8095", "Origin": "null"}, "http://192.168.1.10:8095"),
        (
            {
                "Host": "127.0.0.1:8095",
                "X-Forwarded-Host": "ma.example.com, proxy.local",
                "X-Forwarded-Proto": "https, http",
            },
            "https://ma.example.com",
        ),
    ],
    ids=["host", "origin_header", "opaque_origin", "forwarded"],
)
def test_request_origin(headers: dict[str, str], expected: str) -> None:
    """
    The origin is the Origin header, else the (forwarded) scheme and host of the request.

    :param headers: The request headers.
    :param expected: The expected origin.
    """
    request = make_mocked_request("GET", "/ws", headers=headers)

    assert login_flow.get_request_origin(request) == expected


async def test_a_websocket_command_carries_the_transport_and_origin(
    webserver: WebserverController,
) -> None:
    """Each websocket command sets the transport and origin of its own connection."""
    client = _ws_client(webserver, ("192.168.1.20", 51000), None, {"Host": "192.168.1.10:8095"})
    login_flow.set_auth_request_context(AuthTransport.INGRESS, "https://stale.example")
    msg = CommandMessage(message_id="1", command="auth/providers", args={})
    seen: list[tuple[AuthTransport, str | None]] = []

    def _run_handler(*_args: object) -> None:
        seen.append(login_flow.get_auth_request_context())

    handler = MagicMock(authenticated=False, required_scope=None)
    with (
        patch.object(webserver.mass, "command_handlers", {"auth/providers": handler}),
        patch.object(webserver.mass, "create_task"),
        patch.object(client, "_run_handler", MagicMock(side_effect=_run_handler)),
    ):
        await client._handle_command(msg)
    login_flow.set_auth_request_context(AuthTransport.DIRECT, None)

    assert seen == [(AuthTransport.DIRECT, "http://192.168.1.10:8095")]


def _ws_client(
    webserver: WebserverController,
    connected_from: tuple[Any, ...],
    session_id: str | None,
    headers: dict[str, str] | None = None,
) -> WebsocketClientHandler:
    """
    Return a websocket connection from the given address, claiming the given session.

    :param webserver: The webserver the connection is made to.
    :param connected_from: The socket address the connection came from.
    :param session_id: The WebRTC session id the connection claims, if any.
    :param headers: The headers of the websocket upgrade request, if any.
    """
    transport = MagicMock()
    transport.get_extra_info.side_effect = {"peername": connected_from}.get
    path = f"/ws?webrtc_session_id={session_id}" if session_id else "/ws"
    request = make_mocked_request(
        "GET", path, headers=headers, app=web.Application(), transport=transport
    )
    return WebsocketClientHandler(webserver, request)


@contextmanager
def _monotonic_after(seconds: float) -> Iterator[None]:
    """
    Make the pending sign-ins see a clock the given number of seconds ahead.

    :param seconds: How far ahead of the real clock the pending sign-ins' clock runs.
    """
    clock = MagicMock(monotonic=MagicMock(return_value=time.monotonic() + seconds))
    with patch.object(login_flow, "time", clock):
        yield
