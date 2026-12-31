"""Tests for the pending sign-ins, PKCE helpers and transport detection of the sign-in flow."""

from __future__ import annotations

import hashlib
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.auth import AuthProviderType
from music_assistant_models.errors import RateLimited

from music_assistant.controllers.webserver import websocket_client
from music_assistant.controllers.webserver.helpers import login_flow
from music_assistant.controllers.webserver.helpers.login_flow import (
    AUTHORIZATION_CODE_TTL,
    MAX_AUTHORIZATION_CODES,
    MAX_PENDING_LOGINS,
    PENDING_LOGIN_TTL,
    AuthorizationCodeStore,
    AuthTransport,
    ExternalIdentity,
    PendingLogin,
    PendingLoginStore,
    is_valid_code_challenge,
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
    ("code_challenge", "method", "expected"),
    [
        (RFC_7636_CHALLENGE, "S256", True),
        (RFC_7636_CHALLENGE, "plain", False),
        (RFC_7636_CHALLENGE, None, False),
        (RFC_7636_CHALLENGE[:-1], "S256", False),
        (f"{RFC_7636_CHALLENGE}\n", "S256", False),
        ("", "S256", False),
        (None, "S256", False),
        ([RFC_7636_CHALLENGE], "S256", False),
    ],
    ids=["valid", "plain", "no_method", "short", "newline", "empty", "missing", "list"],
)
def test_only_an_s256_code_challenge_is_valid(
    code_challenge: Any, method: Any, expected: bool
) -> None:
    """
    A code challenge is valid when it is the hash of a verifier and names its method.

    :param code_challenge: The code challenge the client sent.
    :param method: The method the client sent.
    :param expected: Whether a sign-in can start with it.
    """
    assert is_valid_code_challenge(code_challenge, method) is expected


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
    assert pending.state not in store._pending._entries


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

    assert list(store._pending._entries) == [pending.state]


def test_a_one_time_code_is_redeemed_once_with_its_verifier() -> None:
    """A code is good for one exchange with its state and verifier, and is stored hashed."""
    store = AuthorizationCodeStore()
    pending, identity = _verified_sign_in()
    code = store.issue(pending, identity)

    assert len(code) >= 43
    assert list(store._codes._entries) == [hashlib.sha256(code.encode()).hexdigest()]
    entry = store.redeem(code, pending.state, RFC_7636_VERIFIER)
    assert entry is not None
    assert entry.pending is pending
    assert entry.signed_in is identity
    assert store.redeem(code, pending.state, RFC_7636_VERIFIER) is None


@pytest.mark.parametrize(
    ("code", "state", "verifier", "age"),
    [
        (None, None, "x" * 43, 0),
        (None, "w.other", RFC_7636_VERIFIER, 0),
        ("unknown-code", None, RFC_7636_VERIFIER, 0),
        (None, None, RFC_7636_VERIFIER, AUTHORIZATION_CODE_TTL),
    ],
    ids=["wrong_verifier", "wrong_state", "unknown_code", "expired"],
)
def test_a_one_time_code_fails_alike_and_is_spent_by_any_attempt(
    code: str | None, state: str | None, verifier: str, age: float
) -> None:
    """
    A wrong verifier or state, an unknown code and an expired one fail, and spend the code.

    :param code: The code presented, None for the one that was issued.
    :param state: The state presented with the code, None for the one of the sign-in.
    :param verifier: The code verifier presented with the code.
    :param age: How many seconds after the code was issued it is presented.
    """
    store = AuthorizationCodeStore()
    pending, identity = _verified_sign_in()
    issued = store.issue(pending, identity)

    with _monotonic_after(age):
        assert store.redeem(code or issued, state or pending.state, verifier) is None
    if code is None:
        # a later attempt with the right state and verifier no longer works
        assert store.redeem(issued, pending.state, RFC_7636_VERIFIER) is None


def test_a_code_of_a_sign_in_without_a_challenge_is_never_redeemed() -> None:
    """A sign-in that was started without a code challenge has nothing to check a verifier with."""
    store = AuthorizationCodeStore()
    pending, identity = _verified_sign_in()
    pending.client_code_challenge = None
    code = store.issue(pending, identity)

    assert store.redeem(code, pending.state, RFC_7636_VERIFIER) is None


def test_codes_beyond_the_limit_are_refused_until_some_expire() -> None:
    """Issuing a code at the limit is refused, and accepted again once the open ones expired."""
    store = AuthorizationCodeStore()
    pending, identity = _verified_sign_in()
    for _ in range(MAX_AUTHORIZATION_CODES):
        store.issue(pending, identity)

    with pytest.raises(RateLimited):
        store.issue(pending, identity)
    with _monotonic_after(AUTHORIZATION_CODE_TTL):
        code = store.issue(pending, identity)
        assert len(store._codes._entries) == 1
        assert store.redeem(code, pending.state, RFC_7636_VERIFIER) is not None


def test_the_codes_of_a_provider_are_dropped_with_it() -> None:
    """Dropping a provider removes its open codes and leaves those of another provider."""
    store = AuthorizationCodeStore()
    pending, identity = _verified_sign_in("oidc--gone")
    other_pending, other_identity = _verified_sign_in("oidc--other")
    code = store.issue(pending, identity)
    other_code = store.issue(other_pending, other_identity)

    store.drop_provider("oidc--gone")

    assert store.redeem(code, pending.state, RFC_7636_VERIFIER) is None
    assert store.redeem(other_code, other_pending.state, RFC_7636_VERIFIER) is not None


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


def _ws_client(
    webserver: WebserverController, connected_from: tuple[Any, ...], session_id: str | None
) -> WebsocketClientHandler:
    """
    Return a websocket connection from the given address, claiming the given session.

    :param webserver: The webserver the connection is made to.
    :param connected_from: The socket address the connection came from.
    :param session_id: The WebRTC session id the connection claims, if any.
    """
    transport = MagicMock()
    transport.get_extra_info.side_effect = {"peername": connected_from}.get
    path = f"/ws?webrtc_session_id={session_id}" if session_id else "/ws"
    request = make_mocked_request("GET", path, app=web.Application(), transport=transport)
    return WebsocketClientHandler(webserver, request)


def _verified_sign_in(provider_id: str = "oidc--test") -> tuple[PendingLogin, ExternalIdentity]:
    """
    Return a sign-in that was started with the RFC 7636 challenge, and its identity.

    :param provider_id: The id of the login provider the sign-in is for.
    """
    pending = PendingLoginStore().start(
        provider_id,
        AuthTransport.DIRECT,
        "http://ma.local/cb",
        "verifier",
        client_code_challenge=RFC_7636_CHALLENGE,
    )
    identity = ExternalIdentity(AuthProviderType.OIDC, "https://idp.example", "sub-1")
    return pending, identity


@contextmanager
def _monotonic_after(seconds: float) -> Iterator[None]:
    """
    Make the stores of the sign-in flow see a clock the given number of seconds ahead.

    :param seconds: How far ahead of the real clock the clock of the stores runs.
    """
    clock = MagicMock(monotonic=MagicMock(return_value=time.monotonic() + seconds))
    with patch.object(login_flow, "time", clock):
        yield
