"""Tests for the ICE server lookups a remote access client connection triggers."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import Mock, patch

import pytest
from cryptography.hazmat.primitives import serialization

from music_assistant.controllers.webserver.remote_access.gateway import WebRTCGateway
from music_assistant.helpers.webrtc_certificate import _generate_certificate

if TYPE_CHECKING:
    import aiohttp

STATIC_ICE_SERVERS = [{"urls": "stun:static.example.com:3478"}]


def _turn_servers(username: str) -> list[dict[str, Any]]:
    return [{"urls": "turn:turn.example.com:3478", "username": username, "credential": "secret"}]


@pytest.fixture(scope="module")
def cert_pems() -> tuple[str, str]:
    """Generate a throwaway DTLS cert/key as PEM strings for the gateway."""
    private_key, cert = _generate_certificate()
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode()
    key_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    return cert_pem, key_pem


class _FakeSignaling:
    """Signaling WebSocket stand-in that captures outbound JSON messages."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def send_json(self, data: dict[str, Any]) -> None:
        self.messages.append(data)


def _gateway(
    cert_pems: tuple[str, str], callback: Callable[[], Awaitable[list[dict[str, Any]]]]
) -> tuple[WebRTCGateway, _FakeSignaling]:
    cert_pem, key_pem = cert_pems
    gateway = WebRTCGateway(
        http_session=Mock(),
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
        ice_servers=STATIC_ICE_SERVERS,
        ice_servers_callback=callback,
    )
    signaling = _FakeSignaling()
    gateway._signaling_ws = cast("aiohttp.ClientWebSocketResponse", signaling)
    return gateway, signaling


async def test_client_connected_fetches_both_ice_server_sets_at_once(
    cert_pems: tuple[str, str],
) -> None:
    """The peer connection and the client each get their own lookup, run side by side."""
    started: list[int] = []
    both_started = asyncio.Event()

    async def callback() -> list[dict[str, Any]]:
        started.append(call := len(started) + 1)
        if len(started) == 2:
            both_started.set()
        # a lookup that waits for the other one only finishes when the two overlap
        async with asyncio.timeout(2):
            await both_started.wait()
        return _turn_servers(f"user-{call}")

    gateway, signaling = _gateway(cert_pems, callback)
    with patch.object(gateway, "_build_ice_servers", wraps=gateway._build_ice_servers) as build:
        await gateway._handle_signaling_message(
            {"type": "client-connected", "sessionId": "session-1"}
        )

    assert len(started) == 2
    assert build.call_args.args[0] == _turn_servers("user-1")
    assert signaling.messages == [
        {"type": "session-ready", "sessionId": "session-1", "iceServers": _turn_servers("user-2")}
    ]
    await gateway._close_session("session-1")


async def test_client_connected_falls_back_per_lookup(cert_pems: tuple[str, str]) -> None:
    """A failed lookup falls back to the static servers without affecting the other one."""
    calls = 0

    async def callback() -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("HA unreachable")
        return _turn_servers("client")

    gateway, signaling = _gateway(cert_pems, callback)
    with patch.object(gateway, "_build_ice_servers", wraps=gateway._build_ice_servers) as build:
        await gateway._handle_signaling_message(
            {"type": "client-connected", "sessionId": "session-1"}
        )

    assert calls == 2
    assert build.call_args.args[0] == STATIC_ICE_SERVERS
    assert "session-1" in gateway.sessions
    assert signaling.messages[0]["iceServers"] == _turn_servers("client")
    await gateway._close_session("session-1")


async def test_client_connected_cancelled_mid_lookup_leaves_nothing_behind(
    cert_pems: tuple[str, str],
) -> None:
    """Cancelling while a lookup runs cancels every lookup and creates no session."""
    started = 0
    cancelled = 0

    async def callback() -> list[dict[str, Any]]:
        nonlocal started, cancelled
        started += 1
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled += 1
            raise
        return []

    gateway, signaling = _gateway(cert_pems, callback)
    task = asyncio.create_task(
        gateway._handle_signaling_message({"type": "client-connected", "sessionId": "session-1"})
    )
    async with asyncio.timeout(2):
        while not started:
            await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert cancelled == started
    assert gateway.sessions == {}
    assert signaling.messages == []
