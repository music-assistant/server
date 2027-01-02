"""Tests for remote access feature."""

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from urllib.parse import urlparse

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from aiolibdatachannel import (
    DataChannel,
    IceServer,
    LogLevel,
    PeerConnection,
    RTCConfiguration,
    RTCError,
)
from cryptography.hazmat.primitives import serialization
from music_assistant_models.errors import InsufficientPermissions

from music_assistant.constants import CONF_CORE, VERBOSE_LOG_LEVEL
from music_assistant.controllers.webserver.remote_access import (
    CONF_ENABLED,
    CONF_KEY_MAIN,
    STARTUP_DELAY,
    TASK_ID_START_GATEWAY,
    RemoteAccessInfo,
    RemoteAccessManager,
)
from music_assistant.controllers.webserver.remote_access.gateway import (
    DATA_CHANNEL_CHUNK_SIZE,
    DATA_CHANNEL_INBOUND_MAX_BYTES,
    HTTP_PROXY_CONCURRENCY,
    WebRTCGateway,
    WebRTCSession,
    _is_usable_ice_url,
)
from music_assistant.helpers.webrtc_certificate import (
    _generate_certificate,
    _remote_id_from_certificate,
)

_GATEWAY_MODULE = "music_assistant.controllers.webserver.remote_access.gateway"


async def test_remote_id_from_certificate() -> None:
    """Test deterministic remote ID generation from a certificate."""
    _, cert = _generate_certificate()
    remote_id = _remote_id_from_certificate(cert)

    # Should be base32 encoded, uppercase, no padding
    assert remote_id.isalnum()
    assert remote_id == remote_id.upper()
    # 128 bits = 16 bytes -> 26 base32 chars (without padding)
    assert len(remote_id) == 26
    # deterministic: the same certificate always yields the same id
    assert _remote_id_from_certificate(cert) == remote_id


async def test_remote_access_info_dataclass() -> None:
    """Test RemoteAccessInfo dataclass."""
    info = RemoteAccessInfo(
        enabled=True,
        running=True,
        connected=False,
        remote_id="VVPN3TLP34YMGIZDINCEKQKSIR",
        using_ha_cloud=False,
        signaling_url="wss://signaling.music-assistant.io/ws",
    )

    assert info.enabled is True
    assert info.running is True
    assert info.connected is False
    assert info.remote_id == "VVPN3TLP34YMGIZDINCEKQKSIR"
    assert info.using_ha_cloud is False
    assert info.signaling_url == "wss://signaling.music-assistant.io/ws"


def _create_remote_access_manager() -> RemoteAccessManager:
    """Create an enabled remote access manager with mocked dependencies."""
    webserver = Mock()
    webserver.mass = Mock()
    webserver.logger = Mock()
    manager = RemoteAccessManager(webserver)
    manager._enabled = True
    return manager


def test_remote_access_debounces_restart_without_dropping_gateway() -> None:
    """Keep the active gateway connected while a replacement is being debounced."""
    manager = _create_remote_access_manager()
    gateway = Mock()
    gateway.stop = AsyncMock()
    manager.gateway = gateway

    manager._schedule_start()

    gateway.stop.assert_not_awaited()
    cast("Mock", manager.mass.cancel_timer).assert_called_once_with(TASK_ID_START_GATEWAY)
    cast("Mock", manager.mass.call_later).assert_called_once_with(
        STARTUP_DELAY,
        manager._restart_gateway,
        task_id=TASK_ID_START_GATEWAY,
    )


async def test_remote_access_stop_cancels_pending_restart() -> None:
    """Cancel a restart after its debounce timer has promoted it to a task."""
    manager = _create_remote_access_manager()
    gateway = Mock()
    gateway.stop = AsyncMock()
    manager.gateway = gateway

    await manager.stop()

    cast("Mock", manager.mass.cancel_timer).assert_called_once_with(TASK_ID_START_GATEWAY)
    cast("Mock", manager.mass.cancel_task).assert_called_once_with(TASK_ID_START_GATEWAY)
    gateway.stop.assert_awaited_once_with()
    assert manager.gateway is None


async def test_remote_access_serializes_concurrent_starts() -> None:
    """Create only one gateway when immediate start requests overlap."""
    manager = _create_remote_access_manager()
    start_entered = asyncio.Event()
    allow_start = asyncio.Event()
    gateway = Mock()
    gateway.is_running = True

    async def start_gateway() -> None:
        start_entered.set()
        await allow_start.wait()
        manager.gateway = gateway

    with patch.object(
        manager,
        "_start_gateway_locked",
        new=AsyncMock(side_effect=start_gateway),
    ) as start_gateway_locked:
        first_start = asyncio.create_task(manager._start_gateway())
        await start_entered.wait()
        second_start = asyncio.create_task(manager._start_gateway())
        await asyncio.sleep(0)
        allow_start.set()
        await asyncio.gather(first_start, second_start)

    start_gateway_locked.assert_awaited_once()


async def test_remote_access_provider_update_storm_schedules_one_restart() -> None:
    """Schedule one restart when concurrent provider updates detect the same mode change."""
    manager = _create_remote_access_manager()
    ice_servers = [{"urls": "turn:example.com"}]

    with (
        patch.object(
            manager,
            "_get_ha_cloud_status",
            new=AsyncMock(return_value=(True, ice_servers)),
        ),
        patch.object(manager, "_schedule_start") as schedule_start,
    ):
        await asyncio.gather(*(manager._on_providers_updated(Mock()) for _ in range(10)))

    schedule_start.assert_called_once_with()
    assert manager._target_using_ha_cloud is True


async def test_remote_access_skips_restart_after_mode_flap_settles() -> None:
    """Keep the current gateway when a fresh status check matches its active mode."""
    manager = _create_remote_access_manager()
    gateway = Mock()
    gateway.is_running = True
    manager.gateway = gateway
    manager._target_using_ha_cloud = True

    with (
        patch.object(
            manager,
            "_get_ha_cloud_status",
            new=AsyncMock(return_value=(False, None)),
        ),
        patch.object(
            manager,
            "_stop_gateway_locked",
            new=AsyncMock(),
        ) as stop_gateway,
        patch.object(
            manager,
            "_start_gateway_locked",
            new=AsyncMock(),
        ) as start_gateway,
    ):
        await manager._restart_gateway()

    stop_gateway.assert_not_awaited()
    start_gateway.assert_not_awaited()
    assert manager._target_using_ha_cloud is False


async def test_remote_access_gateway_uses_internal_sendspin_url(
    cert_pems: tuple[str, str],
) -> None:
    """Bridge the Sendspin data channel to the Sendspin server's current local URL."""
    internal_url = "ws://127.0.0.1:8927/sendspin"
    moved_url = "ws://127.0.0.1:9027/sendspin"
    manager = _create_remote_access_manager()
    manager._remote_id = "TEST-REMOTE-ID"
    cast("Mock", manager.webserver).internal_base_url = "http://127.0.0.1:8095"
    cast("Mock", manager.webserver).internal_sendspin_url_for_webrtc_session = AsyncMock(
        return_value=internal_url
    )

    with (
        patch(
            "music_assistant.controllers.webserver.remote_access"
            ".get_or_create_webrtc_certificate_pems",
            return_value=cert_pems,
        ),
        patch.object(manager, "_get_ha_cloud_status", new=AsyncMock(return_value=(False, None))),
        patch.object(WebRTCGateway, "start", new=AsyncMock()),
    ):
        await manager._start_gateway_locked()

    assert manager.gateway is not None
    assert manager.gateway._sendspin_url_callback is not None
    assert await manager.gateway._sendspin_url_callback("session-a") == internal_url
    # a Sendspin port change after the gateway started still reaches new sessions
    cast(
        "Mock", manager.webserver
    ).internal_sendspin_url_for_webrtc_session.return_value = moved_url
    assert await manager.gateway._sendspin_url_callback("session-a") == moved_url


async def test_remote_access_gateway_binds_a_sendspin_channel_to_its_api_channel(
    cert_pems: tuple[str, str],
) -> None:
    """A forwarded Sendspin connection is held for the API channel of the same session."""
    manager = _create_remote_access_manager()
    manager._remote_id = "TEST-REMOTE-ID"
    webserver = cast("Mock", manager.webserver)
    webserver.internal_base_url = "http://127.0.0.1:8095"

    with (
        patch(
            "music_assistant.controllers.webserver.remote_access"
            ".get_or_create_webrtc_certificate_pems",
            return_value=cert_pems,
        ),
        patch.object(manager, "_get_ha_cloud_status", new=AsyncMock(return_value=(False, None))),
        patch.object(WebRTCGateway, "start", new=AsyncMock()),
    ):
        await manager._start_gateway_locked()

    assert manager.gateway is not None
    forwarding = manager.gateway._sendspin_forwarding_callback
    assert forwarding is not None
    forwarded_ws = Mock()
    held = forwarding("session-a", forwarded_ws)

    assert held is webserver.forwarded_sendspin_connection.return_value
    (dialed_ws, is_own_api_connection), _ = webserver.forwarded_sendspin_connection.call_args
    assert dialed_ws is forwarded_ws
    assert is_own_api_connection(Mock(webrtc_session_id="session-a")) is True
    assert is_own_api_connection(Mock(webrtc_session_id="session-b")) is False


@pytest.mark.parametrize(
    ("internal_base_url", "expected"),
    [
        ("http://127.0.0.1:8095", "ws://127.0.0.1:8095/ws"),
        ("https://127.0.0.1:8095", "wss://127.0.0.1:8095/ws"),
    ],
)
async def test_remote_access_gateway_uses_internal_base_url(
    cert_pems: tuple[str, str],
    internal_base_url: str,
    expected: str,
) -> None:
    """Bridge the API data channel to the locally reachable webserver."""
    manager = _create_remote_access_manager()
    manager._remote_id = "TEST-REMOTE-ID"
    # an external base URL must never be dialed back into this host
    cast("Mock", manager.mass).webserver.base_url = "https://ma.example.com"
    cast("Mock", manager.webserver).internal_base_url = internal_base_url

    with (
        patch(
            "music_assistant.controllers.webserver.remote_access"
            ".get_or_create_webrtc_certificate_pems",
            return_value=cert_pems,
        ),
        patch.object(manager, "_get_ha_cloud_status", new=AsyncMock(return_value=(False, None))),
        patch.object(WebRTCGateway, "start", new=AsyncMock()),
    ):
        await manager._start_gateway_locked()

    assert manager.gateway is not None
    assert manager.gateway.local_ws_url == expected


async def test_webrtc_gateway_initialization(cert_pems: tuple[str, str]) -> None:
    """Test WebRTCGateway initializes correctly."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
        signaling_url="wss://test.example.com/ws",
        local_ws_url="ws://localhost:8095/ws",
    )

    assert gateway._remote_id == "TEST-REMOTE-ID"
    assert gateway.signaling_url == "wss://test.example.com/ws"
    assert gateway.local_ws_url == "ws://localhost:8095/ws"
    assert gateway.is_running is False
    assert gateway.is_connected is False
    assert len(gateway.ice_servers) > 0


async def test_webrtc_gateway_custom_ice_servers(cert_pems: tuple[str, str]) -> None:
    """Test WebRTCGateway accepts custom ICE servers."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    custom_ice_servers = [
        {"urls": "stun:custom.stun.server:3478"},
        {"urls": "turn:custom.turn.server:3478", "username": "user", "credential": "pass"},
    ]

    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
        ice_servers=custom_ice_servers,
    )

    assert gateway.ice_servers == custom_ice_servers


async def test_webrtc_gateway_local_ice_servers_skip_non_udp_turn(
    cert_pems: tuple[str, str],
) -> None:
    """Test the local peer connection only gets ICE servers libjuice can use."""
    cert_pem, key_pem = cert_pems
    cred = {"username": "u", "credential": "p"}
    # shape of what HA Link hands us: one UDP TURN url plus TCP/TLS variants
    ha_cloud_ice_servers = [
        {"urls": "stun:stun.cloudflare.com:3478"},
        {"urls": "turn:turn.cloudflare.com:3478?transport=udp", **cred},
        {"urls": "turn:turn.cloudflare.com:53", **cred},
        {"urls": "turn:turn.cloudflare.com:3478?transport=tcp", **cred},
        {"urls": "turns:turn.cloudflare.com:5349?transport=tcp", **cred},
        {"urls": "turns:turn.cloudflare.com:443?transport=tcp", **cred},
    ]

    gateway = WebRTCGateway(
        http_session=Mock(),
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
        ice_servers=ha_cloud_ice_servers,
    )

    assert [server.url for server in gateway._build_ice_servers(ha_cloud_ice_servers)] == [
        "stun:stun.cloudflare.com:3478",
        "turn:turn.cloudflare.com:3478?transport=udp",
        "turn:turn.cloudflare.com:53",
    ]
    # remote clients still get the unfiltered list, since browsers do support TCP/TLS TURN
    assert gateway.ice_servers == ha_cloud_ice_servers


@pytest.mark.parametrize(
    ("url", "usable"),
    [
        ("stun:stun.example.com:3478", True),
        ("turn:turn.example.com:3478", True),
        ("turn:turn.example.com:3478?transport=udp", True),
        # the transport parameter wins over the scheme, matching rtc::IceServer
        ("turns:turn.example.com:5349?transport=udp", True),
        ("turn:turn.example.com:3478?transport=tcp", False),
        ("turns:turn.example.com:5349", False),
        ("turn:turn.example.com:3478?transport=tls", False),
        ("https://turn.example.com", False),
    ],
)
def test_is_usable_ice_url(url: str, usable: bool) -> None:
    """Test only ICE server urls libjuice can actually use are kept."""
    assert _is_usable_ice_url(url) is usable


async def test_webrtc_gateway_start_stop(cert_pems: tuple[str, str]) -> None:
    """Test WebRTCGateway start and stop."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )

    # Mock the _run method to avoid actual connection
    with patch.object(gateway, "_run", new_callable=AsyncMock):
        await gateway.start()
        assert gateway.is_running is True
        assert gateway._run_task is not None

        await gateway.stop()
        assert gateway.is_running is False


@pytest.mark.parametrize(
    ("logger_level", "expected_rtc_level"),
    [
        (VERBOSE_LOG_LEVEL, LogLevel.VERBOSE),
        (logging.DEBUG, LogLevel.WARNING),
        (logging.INFO, LogLevel.ERROR),
        (logging.WARNING, LogLevel.ERROR),
    ],
)
async def test_webrtc_gateway_native_log_level(
    cert_pems: tuple[str, str], logger_level: int, expected_rtc_level: LogLevel
) -> None:
    """Test native libdatachannel logging is capped at ERROR unless debugging."""
    cert_pem, key_pem = cert_pems
    gateway = WebRTCGateway(
        http_session=Mock(),
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )
    gateway.logger = logging.getLogger("test_webrtc_native_log_level")
    gateway.logger.setLevel(logger_level)

    with (
        patch.object(gateway, "_run", new_callable=AsyncMock),
        patch(
            "music_assistant.controllers.webserver.remote_access.gateway.install_python_logger"
        ) as install_logger,
    ):
        await gateway.start()
        await gateway.stop()

    install_logger.assert_called_once_with(gateway.logger, level=expected_rtc_level)
    assert not gateway.logger.filters


async def test_webrtc_gateway_drops_benign_turn_warning_at_debug(
    cert_pems: tuple[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    """Test the benign Cloudflare CreatePermission warning is dropped at DEBUG level."""
    cert_pem, key_pem = cert_pems
    gateway = WebRTCGateway(
        http_session=Mock(),
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )
    gateway.logger = logging.getLogger("test_webrtc_benign_turn_warning")
    gateway.logger.setLevel(logging.DEBUG)

    with (
        patch.object(gateway, "_run", new_callable=AsyncMock),
        patch("music_assistant.controllers.webserver.remote_access.gateway.install_python_logger"),
    ):
        await gateway.start()
        with caplog.at_level(logging.DEBUG, logger="test_webrtc_benign_turn_warning"):
            gateway.logger.warning(
                "rtc::impl::IceTransport::LogCallback@390: "
                "juice: Got TURN CreatePermission error response, code=0"
            )
            gateway.logger.warning("juice: Lost connectivity")
        await gateway.stop()

    messages = [record.getMessage() for record in caplog.records if "juice" in record.getMessage()]
    assert messages == ["juice: Lost connectivity"]
    # stop() must remove the filter again
    assert not gateway.logger.filters


async def test_webrtc_gateway_handle_registration_message(cert_pems: tuple[str, str]) -> None:
    """Test WebRTCGateway handles registration confirmation."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )

    # Mock signaling WebSocket
    gateway._signaling_ws = Mock()

    message = {"type": "registered", "remoteId": "TEST-REMOTE-ID"}
    await gateway._handle_signaling_message(message)

    # Should log but not crash


async def test_webrtc_gateway_handle_error_message(cert_pems: tuple[str, str]) -> None:
    """Test WebRTCGateway handles error messages."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )

    message = {"type": "error", "message": "Test error"}
    # Should log error but not crash
    await gateway._handle_signaling_message(message)


async def test_webrtc_gateway_create_session(cert_pems: tuple[str, str]) -> None:
    """Test WebRTCGateway creates sessions for clients."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )

    session_id = "test-session-123"
    with patch.object(gateway, "_get_fresh_ice_servers", AsyncMock(return_value=[])):
        await gateway._create_session(session_id)

        assert session_id in gateway.sessions
        assert gateway.sessions[session_id].session_id == session_id
        assert gateway.sessions[session_id].pc is not None

        # Cleanup
        await gateway._close_session(session_id)


async def test_webrtc_gateway_close_session(cert_pems: tuple[str, str]) -> None:
    """Test WebRTCGateway closes sessions properly."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )

    session_id = "test-session-456"
    with patch.object(gateway, "_get_fresh_ice_servers", AsyncMock(return_value=[])):
        await gateway._create_session(session_id)
        assert session_id in gateway.sessions

        await gateway._close_session(session_id)
        assert session_id not in gateway.sessions


async def test_webrtc_gateway_close_nonexistent_session(cert_pems: tuple[str, str]) -> None:
    """Test WebRTCGateway handles closing non-existent session gracefully."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )

    # Should not raise an error
    await gateway._close_session("nonexistent-session")


async def test_webrtc_gateway_default_ice_servers(cert_pems: tuple[str, str]) -> None:
    """Test WebRTCGateway uses default ICE servers."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )

    assert len(gateway.ice_servers) > 0
    # Should have at least one STUN server
    assert any("stun:" in server["urls"] for server in gateway.ice_servers)


async def test_webrtc_gateway_handle_client_connected(cert_pems: tuple[str, str]) -> None:
    """Test WebRTCGateway handles client-connected message."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    fresh_ice_servers = [{"urls": "stun:fresh.example.com:3478"}]
    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
        ice_servers_callback=AsyncMock(return_value=fresh_ice_servers),
    )
    signaling = _FakeSignaling()
    gateway._signaling_ws = cast("aiohttp.ClientWebSocketResponse", signaling)

    message = {"type": "client-connected", "sessionId": "test-session"}
    await gateway._handle_signaling_message(message)

    # Session should be created
    assert "test-session" in gateway.sessions
    assert signaling.messages == [
        {"type": "session-ready", "sessionId": "test-session", "iceServers": fresh_ice_servers}
    ]

    # Cleanup
    await gateway._close_session("test-session")


async def test_webrtc_gateway_handle_client_disconnected(cert_pems: tuple[str, str]) -> None:
    """Test WebRTCGateway handles client-disconnected message."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )

    with patch.object(gateway, "_get_fresh_ice_servers", AsyncMock(return_value=[])):
        # Create a session first
        session_id = "test-disconnect-session"
        await gateway._create_session(session_id)
        assert session_id in gateway.sessions

        # Handle disconnect
        message = {"type": "client-disconnected", "sessionId": session_id}
        await gateway._handle_signaling_message(message)

        # Session should be removed
        assert session_id not in gateway.sessions


async def test_webrtc_gateway_reconnection_logic(cert_pems: tuple[str, str]) -> None:
    """Test WebRTCGateway has proper reconnection backoff."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )

    # Check initial reconnect delay
    assert gateway._current_reconnect_delay == 10

    # Simulate multiple failed connections (without actually connecting)
    initial_delay = gateway._current_reconnect_delay
    gateway._current_reconnect_delay = min(
        gateway._current_reconnect_delay * 2, gateway._max_reconnect_delay
    )

    assert gateway._current_reconnect_delay == initial_delay * 2

    # Should not exceed max
    for _ in range(10):
        gateway._current_reconnect_delay = min(
            gateway._current_reconnect_delay * 2, gateway._max_reconnect_delay
        )

    assert gateway._current_reconnect_delay <= gateway._max_reconnect_delay


async def test_webrtc_gateway_backoff_grows_until_registration_confirmed(
    cert_pems: tuple[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    """Test the reconnect delay only resets once the signaling server confirms registration."""
    cert_pem, key_pem = cert_pems
    rate_limited = [
        aiohttp.WSMessage(aiohttp.WSMsgType.CLOSE, 4029, "Rate limited. Try again in 240 seconds."),
        aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None),
    ]
    registered = [
        aiohttp.WSMessage(
            aiohttp.WSMsgType.TEXT,
            json.dumps({"type": "registered", "remoteId": "TEST-REMOTE-ID"}),
            None,
        ),
        aiohttp.WSMessage(aiohttp.WSMsgType.CLOSE, 1006, "Abnormal closure"),
        aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None),
    ]
    scripts = iter([rate_limited, rate_limited, rate_limited, registered])
    http_session = Mock()
    http_session.ws_connect = AsyncMock(
        side_effect=lambda *_args, **_kwargs: _FakeSignalingWS(next(scripts))
    )
    gateway = WebRTCGateway(
        http_session=http_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )
    delays: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) == 4:
            gateway._running = False

    gateway._running = True
    with (
        patch(
            "music_assistant.controllers.webserver.remote_access.gateway.asyncio.sleep",
            _fake_sleep,
        ),
        caplog.at_level(logging.WARNING, logger=gateway.logger.name),
    ):
        await gateway._run()

    assert delays == [10, 20, 40, 10]
    assert any(
        "4029" in record.getMessage()
        and "Rate limited. Try again in 240 seconds." in record.getMessage()
        for record in caplog.records
    )


async def test_webrtc_gateway_handle_offer_without_session(cert_pems: tuple[str, str]) -> None:
    """Test WebRTCGateway handles offer for non-existent session gracefully."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )

    # Try to handle offer for non-existent session
    offer_data = {"sdp": "test-sdp", "type": "offer"}
    await gateway._handle_offer("nonexistent-session", offer_data)

    # Should not crash


async def test_webrtc_gateway_handle_ice_candidate_without_session(
    cert_pems: tuple[str, str],
) -> None:
    """Test WebRTCGateway handles ICE candidate for non-existent session gracefully."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )

    # Try to handle ICE candidate for non-existent session
    candidate_data = {
        "candidate": "candidate:1 1 UDP 1234 192.168.1.1 12345 typ host",
        "sdpMid": "0",
        "sdpMLineIndex": 0,
    }
    await gateway._handle_ice_candidate("nonexistent-session", candidate_data)

    # Should not crash


@pytest.mark.parametrize(
    "malicious_path",
    [
        "@evil.com",  # netloc becomes basic-auth creds, evil.com becomes the host
        "//evil.com",  # protocol-relative URL pointing at another host
        "@evil.com/foo",
        "//evil.com/foo",
    ],
)
async def test_http_proxy_request_cannot_change_host(
    cert_pems: tuple[str, str], malicious_path: str
) -> None:
    """An attacker-controlled proxy path must never change the target host (SSRF guard)."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    captured_url: dict[str, str] = {}

    def fake_request(_method: str, url: str, **_kwargs: object) -> AsyncMock:
        captured_url["url"] = url
        response = AsyncMock()
        response.status = 200
        response.headers = {}
        response.read = AsyncMock(return_value=b"")
        ctx = AsyncMock()
        ctx.__aenter__ = AsyncMock(return_value=response)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx

    mock_session.request = fake_request

    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
        local_ws_url="ws://localhost:8095/ws",
    )

    await gateway._handle_http_proxy_request(
        None, {"id": "1", "method": "GET", "path": malicious_path}
    )

    parsed = urlparse(captured_url["url"])
    assert parsed.hostname == "localhost"
    assert parsed.port == 8095
    assert parsed.username is None
    assert "evil.com" not in (parsed.netloc or "")


async def test_http_proxy_request_keeps_the_unverified_dial_on_this_host(
    cert_pems: tuple[str, str],
) -> None:
    """The proxy must not carry its unverified TLS dial off this host."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    captured_kwargs: dict[str, object] = {}

    def fake_request(_method: str, _url: str, **kwargs: object) -> AsyncMock:
        captured_kwargs.update(kwargs)
        response = AsyncMock()
        response.status = 200
        response.headers = {}
        response.read = AsyncMock(return_value=b"")
        ctx = AsyncMock()
        ctx.__aenter__ = AsyncMock(return_value=response)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx

    mock_session.request = fake_request

    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
        local_ws_url="wss://127.0.0.1:8095/ws",
    )

    await gateway._handle_http_proxy_request(None, {"id": "1", "method": "GET", "path": "/info"})

    assert captured_kwargs["ssl"] is False
    assert captured_kwargs["allow_redirects"] is False


async def test_http_proxy_request_drops_hop_by_hop_headers(cert_pems: tuple[str, str]) -> None:
    """Connection-level headers from the peer never reach the local request, others do."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    captured_kwargs: dict[str, Any] = {}

    def fake_request(_method: str, _url: str, **kwargs: object) -> AsyncMock:
        captured_kwargs.update(kwargs)
        response = AsyncMock()
        response.status = 200
        response.headers = {}
        response.read = AsyncMock(return_value=b"")
        ctx = AsyncMock()
        ctx.__aenter__ = AsyncMock(return_value=response)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx

    mock_session.request = fake_request

    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
        local_ws_url="ws://localhost:8095/ws",
    )

    headers = {
        "host": "evil.com",
        "Connection": "Upgrade, X-Nominated",
        "X-Nominated": "also hop-by-hop",
        "Transfer-Encoding": "chunked",
        "Authorization": "Bearer abc",
    }
    await gateway._handle_http_proxy_request(
        None, {"id": "1", "method": "GET", "path": "/info", "headers": headers}
    )

    assert captured_kwargs["headers"] == {"Authorization": "Bearer abc"}


async def test_local_websocket_dial_skips_certificate_verification(
    cert_pems: tuple[str, str],
) -> None:
    """Reach the local API on the bind address, which no certificate is issued for."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    captured_kwargs: dict[str, object] = {}

    async def fake_ws_connect(_url: str, **kwargs: object) -> AsyncMock:
        captured_kwargs.update(kwargs)
        return AsyncMock()

    mock_session.ws_connect = fake_ws_connect

    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
        local_ws_url="wss://127.0.0.1:8095/ws",
    )
    session = WebRTCSession(session_id="s1", pc=Mock())
    channel = MagicMock()
    channel.wait_open = AsyncMock()

    with patch.object(gateway, "_schedule_close"):
        await gateway._bridge_ma_api(session, channel)

    assert captured_kwargs["ssl"] is False


# ---- aiolibdatachannel loopback tests --------------------------------------
#
# These exercise the migrated gateway against real loopback PeerConnections
# (offerer = browser role, answerer = gateway role) rather than mocking the
# WebRTC layer. ICE servers are stubbed to [] so gathering completes on host
# candidates only (fast, offline).


@pytest.fixture(scope="session")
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


def _sha256_fingerprint(cert_pem: str) -> str:
    """Compute the uppercase colon-separated SHA-256 fingerprint of a PEM certificate."""
    body = "".join(line for line in cert_pem.splitlines() if line and not line.startswith("-----"))
    der = base64.b64decode(body)
    digest = hashlib.sha256(der).hexdigest().upper()
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


class _FakeSignaling:
    """Signaling WebSocket stand-in that captures outbound JSON messages."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def send_json(self, data: dict[str, Any]) -> None:
        self.messages.append(data)

    @property
    def answers(self) -> list[dict[str, Any]]:
        return [m for m in self.messages if m.get("type") == "answer"]


class _FakeSignalingWS:
    """Signaling WebSocket stand-in that replays a scripted sequence of received frames."""

    def __init__(self, script: list[aiohttp.WSMessage]) -> None:
        self.closed = False
        self.close_code: int | None = None
        self.sent: list[dict[str, Any]] = []
        self._script = iter(script)

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True

    def exception(self) -> BaseException | None:
        return None

    async def receive(self) -> aiohttp.WSMessage:
        msg = next(self._script)
        if msg.type == aiohttp.WSMsgType.CLOSE:
            self.close_code = msg.data
        elif msg.type == aiohttp.WSMsgType.CLOSED:
            self.closed = True
        return msg


class _FakeLocalWS:
    """Minimal aiohttp WebSocket stand-in for channel-bridging tests."""

    def __init__(self) -> None:
        self.closed = False
        self.sent: list[str | bytes] = []
        self._incoming: asyncio.Queue[SimpleNamespace | None] = asyncio.Queue()

    async def send_str(self, data: str) -> None:
        self.sent.append(data)

    async def send_bytes(self, data: bytes) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True
        self._incoming.put_nowait(None)

    def feed_text(self, data: str) -> None:
        """Queue a text message as if the local server sent it."""
        self._incoming.put_nowait(SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=data))

    def feed_bytes(self, data: bytes) -> None:
        """Queue a binary message as if the local server sent it."""
        self._incoming.put_nowait(SimpleNamespace(type=aiohttp.WSMsgType.BINARY, data=data))

    def __aiter__(self) -> AsyncIterator[SimpleNamespace]:
        return self

    async def __anext__(self) -> SimpleNamespace:
        msg = await self._incoming.get()
        if msg is None:
            raise StopAsyncIteration
        return msg


class _FakeBidiChannel:
    """
    Async-iterable data-channel stand-in for bridging tests.

    Drives the gateway's channel->local pump without a real WebRTC handshake: feed
    inbound messages with :meth:`feed`, end the stream with :meth:`close`, and read
    what the gateway sent back on ``sent``.
    """

    def __init__(self, label: str = "ma-api", max_message_size: int = 256 * 1024) -> None:
        self.label = label
        self.is_open = True
        self.is_closed = False
        self.closed = False
        self.max_message_size = max_message_size
        self.sent: list[str | bytes] = []
        self._inbound: asyncio.Queue[str | bytes | None] = asyncio.Queue()

    async def wait_open(self) -> None:
        return

    async def send(self, data: str | bytes) -> None:
        # a real send always suspends, which is what lets concurrent senders interleave
        await asyncio.sleep(0)
        self.sent.append(data)

    def feed(self, message: str | bytes) -> None:
        """Queue an inbound message as if the browser sent it over the channel."""
        self._inbound.put_nowait(message)

    def close(self) -> None:
        self.closed = True
        self.is_closed = True
        self.is_open = False
        self._inbound.put_nowait(None)

    async def aclose(self) -> None:
        self.close()

    def __aiter__(self) -> AsyncIterator[str | bytes]:
        return self

    async def __anext__(self) -> str | bytes:
        message = await self._inbound.get()
        if message is None:
            raise StopAsyncIteration
        return message


class _FakeHttpSession:
    """ClientSession stand-in handing out one fake WebSocket per dialed url."""

    def __init__(self) -> None:
        self.dialed: list[str] = []
        self.dial_kwargs: list[dict[str, Any]] = []
        self.websockets: dict[str, _FakeLocalWS] = {}
        self.requested: list[str] = []
        # method and keyword arguments of each local request
        self.request_args: list[tuple[str, dict[str, Any]]] = []
        self.response_body = b""
        self.bodies: dict[str, bytes] = {}

    async def ws_connect(self, url: str, **kwargs: Any) -> _FakeLocalWS:
        self.dialed.append(url)
        self.dial_kwargs.append(kwargs)
        local_ws = _FakeLocalWS()
        self.websockets[url] = local_ws
        return local_ws

    def request(self, method: str, url: str, **kwargs: Any) -> AsyncMock:
        """Serve this url's entry in ``bodies``, falling back to ``response_body``."""
        self.requested.append(url)
        self.request_args.append((method, kwargs))
        response = AsyncMock()
        response.status = 200
        response.headers = {"Content-Type": "image/jpeg"}
        response.read = AsyncMock(return_value=self.bodies.get(url, self.response_body))
        ctx = AsyncMock()
        ctx.__aenter__ = AsyncMock(return_value=response)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx


class _FakePeerConnection:
    """PeerConnection stand-in that runs gateway-spawned pumps as asyncio tasks."""

    def __init__(self) -> None:
        self._tasks: list[asyncio.Task[None]] = []
        self._incoming: asyncio.Queue[_FakeBidiChannel] = asyncio.Queue()

    def spawn_task(self, coro: Coroutine[Any, Any, None]) -> None:
        self._tasks.append(asyncio.ensure_future(coro))

    def offer_channel(self, channel: _FakeBidiChannel) -> None:
        """Offer a data channel as if the browser had opened it."""
        self._incoming.put_nowait(channel)

    async def incoming_data_channels(self) -> AsyncIterator[DataChannel]:
        while True:
            yield cast("DataChannel", await self._incoming.get())

    async def aclose(self) -> None:
        for task in self._tasks:
            task.cancel()
        # await cancellation so no pump task lingers past teardown
        await asyncio.gather(*self._tasks, return_exceptions=True)


def _register_bridge_session(
    gateway: WebRTCGateway, session_id: str, channel: _FakeBidiChannel
) -> WebRTCSession:
    """Register a session backed by a fake PeerConnection and ma-api channel."""
    session = WebRTCSession(
        session_id=session_id,
        pc=cast("PeerConnection", _FakePeerConnection()),
        data_channel=cast("DataChannel", channel),
    )
    gateway.sessions[session_id] = session
    return session


def _register_routed_session(
    gateway: WebRTCGateway, session_id: str
) -> tuple[WebRTCSession, _FakePeerConnection]:
    """Register a session that routes the data channels offered to its PeerConnection."""
    pc = _FakePeerConnection()
    session = WebRTCSession(session_id=session_id, pc=cast("PeerConnection", pc))
    gateway.sessions[session_id] = session
    pc.spawn_task(gateway._accept_channels(session))
    return session, pc


async def _wait_for(predicate: Callable[[], bool], timeout: float = 15.0) -> None:
    """Poll ``predicate`` until it is true or the timeout elapses."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met within timeout")


async def test_handle_offer_answers_with_pinned_fingerprint(cert_pems: tuple[str, str]) -> None:
    """The answer SDP carries the DTLS fingerprint of the configured certificate (pinning)."""
    cert_pem, key_pem = cert_pems
    gateway = WebRTCGateway(
        http_session=Mock(),
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )
    signaling = _FakeSignaling()
    gateway._signaling_ws = cast("aiohttp.ClientWebSocketResponse", signaling)
    offerer = PeerConnection(RTCConfiguration())
    session_id = "fingerprint-session"
    try:
        await offerer.create_data_channel("ma-api")
        offer = await offerer.create_offer()
        with patch.object(gateway, "_get_fresh_ice_servers", AsyncMock(return_value=[])):
            await gateway._create_session(session_id)
            await asyncio.wait_for(
                gateway._handle_offer(session_id, {"sdp": offer.sdp, "type": "offer"}),
                timeout=15,
            )

        assert len(signaling.answers) == 1
        answer = signaling.answers[0]
        assert answer["sessionId"] == session_id
        assert answer["data"]["type"] == "answer"
        fingerprint_line = next(
            line for line in answer["data"]["sdp"].splitlines() if line.startswith("a=fingerprint:")
        )
        assert _sha256_fingerprint(cert_pem) in fingerprint_line
    finally:
        await gateway._close_session(session_id)
        await offerer.aclose()


async def test_ma_api_channel_bridges_to_local_ws(cert_pems: tuple[str, str]) -> None:
    """Messages flow both ways across the ma-api data channel and the local WebSocket."""
    cert_pem, key_pem = cert_pems
    fake_ws = _FakeLocalWS()
    http_session = Mock()
    http_session.ws_connect = AsyncMock(
        return_value=cast("aiohttp.ClientWebSocketResponse", fake_ws)
    )
    gateway = WebRTCGateway(
        http_session=http_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )
    channel = _FakeBidiChannel()
    session = _register_bridge_session(gateway, "bridge-session", channel)
    bridge = asyncio.ensure_future(gateway._bridge_ma_api(session, cast("DataChannel", channel)))
    try:
        await _wait_for(lambda: session.local_ws is not None)

        # browser -> local WebSocket
        channel.feed("from browser")
        await _wait_for(lambda: fake_ws.sent == ["from browser"])

        # local WebSocket -> browser
        fake_ws.feed_text("from local")
        await _wait_for(lambda: channel.sent == ["from local"])
    finally:
        channel.close()
        await asyncio.wait_for(bridge, timeout=5)
        await _wait_for(lambda: "bridge-session" not in gateway.sessions)


def test_build_ice_servers_maps_dicts() -> None:
    """ICE server dicts map to one IceServer per url, preserving TURN credentials."""
    gateway = WebRTCGateway(
        http_session=Mock(),
        remote_id="TEST-REMOTE-ID",
        cert_pem="cert",
        key_pem="key",
    )
    servers: list[dict[str, Any]] = [
        {"urls": "stun:stun.example.com:3478"},
        {"urls": "turn:turn.example.com:3478", "username": "user", "credential": "pass"},
        {
            "urls": ["stun:a.example.com:3478", "turn:b.example.com:3478"],
            "username": "u2",
            "credential": "c2",
        },
    ]

    result = gateway._build_ice_servers(servers)

    assert all(isinstance(server, IceServer) for server in result)
    # the two-url entry fans out, so 1 + 1 + 2 = 4 IceServers
    assert len(result) == 4
    assert result[0] == IceServer(url="stun:stun.example.com:3478")
    assert result[1] == IceServer(
        url="turn:turn.example.com:3478", username="user", credential="pass"
    )
    # to_url() inlines the TURN credentials for libdatachannel
    assert result[1].to_url() == "turn:user:pass@turn.example.com:3478"
    # list urls share the entry's credentials
    assert result[2] == IceServer(url="stun:a.example.com:3478", username="u2", credential="c2")
    assert result[3] == IceServer(url="turn:b.example.com:3478", username="u2", credential="c2")


async def test_session_closes_when_ma_api_channel_closes(cert_pems: tuple[str, str]) -> None:
    """Closing the browser ma-api channel tears down the whole gateway session."""
    cert_pem, key_pem = cert_pems
    fake_ws = _FakeLocalWS()
    http_session = Mock()
    http_session.ws_connect = AsyncMock(
        return_value=cast("aiohttp.ClientWebSocketResponse", fake_ws)
    )
    gateway = WebRTCGateway(
        http_session=http_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )
    channel = _FakeBidiChannel()
    session = _register_bridge_session(gateway, "channel-close-session", channel)
    bridge = asyncio.ensure_future(gateway._bridge_ma_api(session, cast("DataChannel", channel)))
    await _wait_for(lambda: session.local_ws is not None)

    # the browser closes the ma-api channel -> the whole session is torn down
    channel.close()

    await _wait_for(lambda: "channel-close-session" not in gateway.sessions)
    assert "channel-close-session" not in gateway.sessions
    await asyncio.wait_for(bridge, timeout=5)


# ---- channel routing -------------------------------------------------------

LOCAL_WS_URL = "ws://127.0.0.1:8095/ws"
SENDSPIN_URL = "ws://127.0.0.1:8927/sendspin"


async def _signed_in_sendspin_url(_session_id: str) -> str | None:
    """Answer like the webserver does for a signed-in session."""
    return SENDSPIN_URL


def _routing_gateway(
    cert_pems: tuple[str, str],
    http_session: _FakeHttpSession | aiohttp.ClientSession,
    local_ws_url: str = LOCAL_WS_URL,
    sendspin_forwarding_callback: Callable[
        [str, aiohttp.ClientWebSocketResponse], contextlib.AbstractContextManager[None]
    ]
    | None = None,
    sendspin_url_callback: Callable[[str], Awaitable[str | None]] = _signed_in_sendspin_url,
) -> WebRTCGateway:
    """Create a gateway whose local WebSockets are all served by the given HTTP session."""
    cert_pem, key_pem = cert_pems
    return WebRTCGateway(
        http_session=cast("aiohttp.ClientSession", http_session),
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
        local_ws_url=local_ws_url,
        sendspin_url_callback=sendspin_url_callback,
        sendspin_forwarding_callback=sendspin_forwarding_callback,
    )


async def test_sendspin_channel_bridges_to_the_sendspin_server(cert_pems: tuple[str, str]) -> None:
    """A sendspin channel is bridged to the internal sendspin server in both directions."""
    http_session = _FakeHttpSession()
    url_session_ids: list[str] = []

    async def _sendspin_url(session_id: str) -> str:
        url_session_ids.append(session_id)
        return SENDSPIN_URL

    gateway = _routing_gateway(cert_pems, http_session, sendspin_url_callback=_sendspin_url)
    _session, pc = _register_routed_session(gateway, "sendspin-session")
    channel = _FakeBidiChannel(label="sendspin")
    pc.offer_channel(channel)
    try:
        await _wait_for(lambda: SENDSPIN_URL in http_session.websockets)
        local_ws = http_session.websockets[SENDSPIN_URL]
        # the url is resolved for this very session, so its signed-in user decides the roles
        assert url_session_ids == ["sendspin-session"]

        # the first message of the client is forwarded verbatim
        init = json.dumps({"type": "client/init", "payload": {"client_id": "web-player-1"}})
        channel.feed(init)
        await _wait_for(lambda: local_ws.sent == [init])

        # audio keeps flowing in both directions, text and binary alike
        channel.feed(b"\x01\x02")
        await _wait_for(lambda: local_ws.sent == [init, b"\x01\x02"])
        local_ws.feed_text('{"type":"hello"}')
        local_ws.feed_bytes(b"\x03\x04")
        await _wait_for(lambda: channel.sent == ['{"type":"hello"}', b"\x03\x04"])
    finally:
        await gateway._close_session("sendspin-session")


@pytest.mark.parametrize("ended_by", ["browser", "local", "session"])
async def test_sendspin_channel_is_held_as_forwarded_while_it_is_bridged(
    cert_pems: tuple[str, str], ended_by: str
) -> None:
    """The forwarding callback spans the bridge of a channel, from before its first message."""
    http_session = _FakeHttpSession()
    # what the local WebSocket had been sent each time the callback's context was entered
    sent_on_entry: list[list[str | bytes]] = []
    held: list[tuple[str, _FakeLocalWS]] = []

    @contextlib.contextmanager
    def _forwarding(session_id: str, local_ws: aiohttp.ClientWebSocketResponse) -> Iterator[None]:
        fake_ws = cast("_FakeLocalWS", local_ws)
        sent_on_entry.append(list(fake_ws.sent))
        held.append((session_id, fake_ws))
        try:
            yield
        finally:
            held.remove((session_id, fake_ws))

    gateway = _routing_gateway(cert_pems, http_session, sendspin_forwarding_callback=_forwarding)
    _session, pc = _register_routed_session(gateway, "forwarded-session")
    channel = _FakeBidiChannel(label="sendspin")
    # the first message of the client is already waiting when the bridge comes up
    channel.feed('{"type":"client/init"}')
    pc.offer_channel(channel)
    try:
        await _wait_for(lambda: SENDSPIN_URL in http_session.websockets)
        local_ws = http_session.websockets[SENDSPIN_URL]
        await _wait_for(lambda: local_ws.sent == ['{"type":"client/init"}'])
        assert sent_on_entry == [[]]
        assert held == [("forwarded-session", local_ws)]

        if ended_by == "browser":
            channel.close()
        elif ended_by == "local":
            await local_ws.close()
        else:
            await gateway._close_session("forwarded-session")
        await _wait_for(lambda: not held)
        assert len(sent_on_entry) == 1
    finally:
        await gateway._close_session("forwarded-session")


async def test_sendspin_server_sees_a_bridged_channel_come_from_the_forwarded_address(
    cert_pems: tuple[str, str],
) -> None:
    """The Sendspin server sees a channel connect from the local address of its WebSocket."""
    seen_from: asyncio.Queue[tuple[Any, ...]] = asyncio.Queue()
    dialed_from: list[tuple[Any, ...]] = []

    async def _sendspin_server(request: web.Request) -> web.WebSocketResponse:
        wsock = web.WebSocketResponse()
        await wsock.prepare(request)
        async for _msg in wsock:
            seen_from.put_nowait(wsock.get_extra_info("peername"))
        return wsock

    @contextlib.contextmanager
    def _forwarding(_session_id: str, local_ws: aiohttp.ClientWebSocketResponse) -> Iterator[None]:
        dialed_from.append(local_ws.get_extra_info("sockname"))
        yield

    app = web.Application()
    app.router.add_get("/sendspin", _sendspin_server)
    async with TestServer(app) as server, aiohttp.ClientSession() as http_session:
        sendspin_url = str(server.make_url("/sendspin"))

        async def _sendspin_url(_session_id: str) -> str:
            return sendspin_url

        gateway = _routing_gateway(
            cert_pems,
            http_session,
            sendspin_forwarding_callback=_forwarding,
            sendspin_url_callback=_sendspin_url,
        )
        _session, pc = _register_routed_session(gateway, "real-socket-session")
        channel = _FakeBidiChannel(label="sendspin")
        channel.feed('{"type":"client/init"}')
        pc.offer_channel(channel)
        try:
            peername = await asyncio.wait_for(seen_from.get(), 5)
            assert [address[:2] for address in dialed_from] == [peername[:2]]
        finally:
            await gateway._close_session("real-socket-session")


async def test_only_the_api_connection_the_gateway_opened_is_the_gateway_connection(
    cert_pems: tuple[str, str],
) -> None:
    """The API server tells the gateway's connection for a session from another that names it."""
    connected: asyncio.Queue[tuple[str | None, tuple[Any, ...]]] = asyncio.Queue()

    async def _api_server(request: web.Request) -> web.WebSocketResponse:
        wsock = web.WebSocketResponse()
        await wsock.prepare(request)
        connected.put_nowait(
            (request.query.get("webrtc_session_id"), wsock.get_extra_info("peername"))
        )
        async for _msg in wsock:
            pass
        return wsock

    app = web.Application()
    app.router.add_get("/ws", _api_server)
    async with TestServer(app) as server, aiohttp.ClientSession() as http_session:
        local_ws_url = str(server.make_url("/ws"))
        manager = _create_remote_access_manager()
        manager.gateway = gateway = _routing_gateway(cert_pems, http_session, local_ws_url)
        session, pc = _register_routed_session(gateway, "real-socket-session")
        pc.offer_channel(_FakeBidiChannel())
        try:
            gateway_connection = await asyncio.wait_for(connected.get(), 5)
            await _wait_for(lambda: session.local_ws is not None)
            async with http_session.ws_connect(
                f"{local_ws_url}?webrtc_session_id=real-socket-session"
            ):
                naming_connection = await asyncio.wait_for(connected.get(), 5)

                assert manager.is_gateway_connection(*gateway_connection) is True
                assert manager.is_gateway_connection(*naming_connection) is False
        finally:
            await gateway._close_session("real-socket-session")


async def test_sendspin_channel_dials_the_url_current_when_it_opens(
    cert_pems: tuple[str, str],
) -> None:
    """A sendspin channel reaches the Sendspin server on the port it moved to after startup."""
    moved_url = "ws://127.0.0.1:9027/sendspin"
    http_session = _FakeHttpSession()
    sendspin_url = SENDSPIN_URL

    async def _current_sendspin_url(_session_id: str) -> str:
        return sendspin_url

    gateway = _routing_gateway(cert_pems, http_session, sendspin_url_callback=_current_sendspin_url)
    sendspin_url = moved_url
    _session, pc = _register_routed_session(gateway, "moved-sendspin-session")
    pc.offer_channel(_FakeBidiChannel(label="sendspin"))
    try:
        await _wait_for(lambda: moved_url in http_session.websockets)
        assert SENDSPIN_URL not in http_session.websockets
    finally:
        await gateway._close_session("moved-sendspin-session")


async def test_sendspin_channel_is_held_until_its_session_has_a_url(
    cert_pems: tuple[str, str],
) -> None:
    """A sendspin channel reaches the Sendspin server only once its session got a URL."""
    http_session = _FakeHttpSession()
    signed_in = asyncio.Event()

    async def _sendspin_url(_session_id: str) -> str:
        await signed_in.wait()
        return SENDSPIN_URL

    gateway = _routing_gateway(cert_pems, http_session, sendspin_url_callback=_sendspin_url)
    session, pc = _register_routed_session(gateway, "early-sendspin-session")
    channel = _FakeBidiChannel(label="sendspin")
    pc.offer_channel(channel)
    try:
        await _wait_for(lambda: "sendspin" in session.channels)
        # what the client already sends stays on the channel until the bridge is up
        channel.feed('{"type":"client/init"}')
        await asyncio.sleep(0.1)
        assert http_session.dialed == []
        assert channel.closed is False

        signed_in.set()
        await _wait_for(lambda: SENDSPIN_URL in http_session.websockets)
        local_ws = http_session.websockets[SENDSPIN_URL]
        await _wait_for(lambda: local_ws.sent == ['{"type":"client/init"}'])
    finally:
        await gateway._close_session("early-sendspin-session")


async def test_closing_the_session_ends_a_held_sendspin_channel(
    cert_pems: tuple[str, str],
) -> None:
    """A sendspin channel still waiting for its URL goes away with its session."""
    http_session = _FakeHttpSession()
    signed_in = asyncio.Event()

    async def _sendspin_url(_session_id: str) -> str:
        await signed_in.wait()
        return SENDSPIN_URL

    gateway = _routing_gateway(cert_pems, http_session, sendspin_url_callback=_sendspin_url)
    session, pc = _register_routed_session(gateway, "closing-sendspin-session")
    pc.offer_channel(_FakeBidiChannel(label="sendspin"))
    await _wait_for(lambda: "sendspin" in session.channels)

    await gateway._close_session("closing-sendspin-session")
    signed_in.set()
    await asyncio.sleep(0.1)

    assert http_session.dialed == []
    assert not session.channels


async def test_sendspin_channel_without_a_url_is_closed(cert_pems: tuple[str, str]) -> None:
    """A sendspin channel whose session gets no URL is closed, and a later one is served."""
    http_session = _FakeHttpSession()
    sendspin_url: str | None = None
    forwarded: list[str] = []

    async def _sendspin_url(_session_id: str) -> str | None:
        return sendspin_url

    @contextlib.contextmanager
    def _forwarding(session_id: str, _local_ws: aiohttp.ClientWebSocketResponse) -> Iterator[None]:
        forwarded.append(session_id)
        yield

    gateway = _routing_gateway(
        cert_pems,
        http_session,
        sendspin_forwarding_callback=_forwarding,
        sendspin_url_callback=_sendspin_url,
    )
    session, pc = _register_routed_session(gateway, "refused-sendspin-session")
    channel = _FakeBidiChannel(label="sendspin")
    channel.feed('{"type":"client/init"}')
    pc.offer_channel(channel)
    try:
        await _wait_for(lambda: channel.closed)
        assert http_session.dialed == []
        # a client only retries after a plain close, so nothing is sent on the channel
        assert channel.sent == []
        assert "sendspin" not in session.channels
        assert forwarded == []

        sendspin_url = SENDSPIN_URL
        pc.offer_channel(_FakeBidiChannel(label="sendspin"))
        await _wait_for(lambda: SENDSPIN_URL in http_session.websockets)
        await _wait_for(lambda: forwarded == ["refused-sendspin-session"])
    finally:
        await gateway._close_session("refused-sendspin-session")


@pytest.mark.parametrize(
    ("local_ws_url", "expected_url"),
    [
        ("ws://127.0.0.1:8095/ws", "ws://127.0.0.1:8095/live_announcement"),
        # an https webserver is still dialed on its bind address, which no cert covers
        ("wss://127.0.0.1:8095/ws", "wss://127.0.0.1:8095/live_announcement"),
    ],
)
async def test_live_announcement_channel_bridges_to_the_webserver(
    cert_pems: tuple[str, str], local_ws_url: str, expected_url: str
) -> None:
    """A live announcement channel reaches the webserver route that takes the audio."""
    http_session = _FakeHttpSession()
    sendspin_forwarding = Mock()
    gateway = _live_announcement_gateway(
        cert_pems,
        http_session,
        "announce-session",
        local_ws_url=local_ws_url,
        sendspin_forwarding_callback=sendspin_forwarding,
    )
    _session, pc = _register_routed_session(gateway, "announce-session")
    channel = _FakeBidiChannel(label="live_announcement")
    pc.offer_channel(channel)
    try:
        await _wait_for(lambda: expected_url in http_session.websockets)
        local_ws = http_session.websockets[expected_url]
        assert http_session.dial_kwargs == [{"ssl": False}]

        # the client authenticates on the route itself, so its handshake passes through
        handshake = [
            json.dumps({"type": "auth", "token": "t"}),
            json.dumps({"type": "start", "player_id": "player1", "sample_rate": 16000}),
        ]
        for message in handshake:
            channel.feed(message)
        await _wait_for(lambda: local_ws.sent == handshake)
        # only a sendspin channel counts as a forwarded Sendspin connection
        sendspin_forwarding.assert_not_called()

        # spoken audio goes up, the route's replies come back
        channel.feed(b"\x00\x01")
        await _wait_for(lambda: local_ws.sent == [*handshake, b"\x00\x01"])
        local_ws.feed_text('{"type":"started"}')
        await _wait_for(lambda: channel.sent == ['{"type":"started"}'])
    finally:
        await gateway._close_session("announce-session")


@pytest.mark.parametrize("closed_by", ["browser", "local"])
async def test_closing_a_bridged_channel_leaves_the_api_session_up(
    cert_pems: tuple[str, str], closed_by: str
) -> None:
    """Losing a bridged WebSocket tears down that bridge only, never the API session."""
    http_session = _FakeHttpSession()
    gateway = _routing_gateway(cert_pems, http_session)
    session, pc = _register_routed_session(gateway, "mixed-session")
    api_channel = _FakeBidiChannel()
    sendspin_channel = _FakeBidiChannel(label="sendspin")
    pc.offer_channel(api_channel)
    pc.offer_channel(sendspin_channel)
    try:
        await _wait_for(
            lambda: session.local_ws is not None and SENDSPIN_URL in http_session.dialed
        )
        sendspin_ws = http_session.websockets[SENDSPIN_URL]

        if closed_by == "browser":
            sendspin_channel.close()
        else:
            await sendspin_ws.close()
        await _wait_for(lambda: not session.channels)

        assert sendspin_ws.closed is True
        assert sendspin_channel.closed is True
        # the API session is untouched: still registered, still bridged, channel still open
        assert "mixed-session" in gateway.sessions
        assert session.local_ws is not None
        assert cast("_FakeLocalWS", session.local_ws).closed is False
        assert api_channel.closed is False
    finally:
        await gateway._close_session("mixed-session")


async def test_the_first_channel_is_the_api_channel_whatever_its_label(
    cert_pems: tuple[str, str],
) -> None:
    """Clients may label their API channel freely, so the first channel bridges to the API."""
    http_session = _FakeHttpSession()
    gateway = _routing_gateway(cert_pems, http_session)
    session, pc = _register_routed_session(gateway, "labelled-session")
    channel = _FakeBidiChannel(label="ma-api-v2")
    pc.offer_channel(channel)
    try:
        await _wait_for(lambda: session.local_ws is not None)
        assert session.data_channel is cast("DataChannel", channel)
        assert http_session.dialed == [f"{LOCAL_WS_URL}?webrtc_session_id=labelled-session"]
    finally:
        await gateway._close_session("labelled-session")


async def test_unknown_channel_label_cannot_replace_the_api_channel(
    cert_pems: tuple[str, str],
) -> None:
    """A channel this server has no route for is refused instead of hijacking the session."""
    http_session = _FakeHttpSession()
    gateway = _routing_gateway(cert_pems, http_session)
    session, pc = _register_routed_session(gateway, "unknown-session")
    api_channel = _FakeBidiChannel()
    unknown_channel = _FakeBidiChannel(label="channel-from-the-future")
    pc.offer_channel(api_channel)
    try:
        await _wait_for(lambda: session.local_ws is not None)
        pc.offer_channel(unknown_channel)
        await _wait_for(lambda: unknown_channel.closed)

        assert session.data_channel is cast("DataChannel", api_channel)
        assert "unknown-session" in gateway.sessions
        # only the API channel was ever bridged
        assert http_session.dialed == [f"{LOCAL_WS_URL}?webrtc_session_id=unknown-session"]
    finally:
        await gateway._close_session("unknown-session")


VIZ_URL = "ws://127.0.0.1:8095/milkdrop_visualizer"


def _websocket_route_gateway(
    cert_pems: tuple[str, str], http_session: _FakeHttpSession
) -> WebRTCGateway:
    """Create a routing gateway with one registered WebSocket route, milkdrop_visualizer."""
    gateway = _routing_gateway(cert_pems, http_session)
    routes = {"milkdrop_visualizer": "/milkdrop_visualizer"}
    gateway._websocket_route_callback = lambda _session_id, name: routes.get(name)
    return gateway


async def test_a_registered_websocket_route_channel_bridges_text_and_binary(
    cert_pems: tuple[str, str],
) -> None:
    """A ws:<name>:<id> channel reaches the route registered under name, in both directions."""
    http_session = _FakeHttpSession()
    gateway = _websocket_route_gateway(cert_pems, http_session)
    session, pc = _register_routed_session(gateway, "viz-session")
    api_channel = _FakeBidiChannel()
    viz_channel = _FakeBidiChannel(label="ws:milkdrop_visualizer:3f1c")
    pc.offer_channel(api_channel)
    pc.offer_channel(viz_channel)
    try:
        await _wait_for(lambda: VIZ_URL in http_session.websockets)
        local_ws = http_session.websockets[VIZ_URL]
        assert http_session.dial_kwargs[-1] == {"ssl": False}

        auth = json.dumps({"type": "auth", "token": "t", "player": "player1"})
        viz_channel.feed(auth)
        await _wait_for(lambda: local_ws.sent == [auth])
        local_ws.feed_text('{"type": "auth_ok"}')
        local_ws.feed_bytes(b"\x16frame")
        await _wait_for(lambda: viz_channel.sent == ['{"type": "auth_ok"}', b"\x16frame"])
        assert session.data_channel is cast("DataChannel", api_channel)
    finally:
        await gateway._close_session("viz-session")


async def test_websocket_route_channels_with_their_own_ids_run_side_by_side(
    cert_pems: tuple[str, str],
) -> None:
    """A player switch opens the next channel before the old one is gone; both are served."""
    http_session = _FakeHttpSession()
    dialed: list[_FakeLocalWS] = []
    connect = http_session.ws_connect

    async def ws_connect(url: str, **kwargs: Any) -> _FakeLocalWS:
        dialed.append(await connect(url, **kwargs))
        return dialed[-1]

    http_session.ws_connect = ws_connect  # type: ignore[method-assign]
    gateway = _websocket_route_gateway(cert_pems, http_session)
    session, pc = _register_routed_session(gateway, "switch-session")
    old_channel = _FakeBidiChannel(label="ws:milkdrop_visualizer:old")
    new_channel = _FakeBidiChannel(label="ws:milkdrop_visualizer:new")
    pc.offer_channel(_FakeBidiChannel())
    pc.offer_channel(old_channel)
    pc.offer_channel(new_channel)
    try:
        await _wait_for(lambda: len(dialed) == 3)
        assert set(session.channels) == {old_channel.label, new_channel.label}

        old_channel.close()
        await _wait_for(lambda: set(session.channels) == {new_channel.label})
        assert dialed[1].closed is True
        assert dialed[2].closed is False
        assert new_channel.closed is False
    finally:
        await gateway._close_session("switch-session")


@pytest.mark.parametrize(
    "label",
    ["ws:unregistered:1", "ws:milkdrop_visualizer", "ws:milkdrop_visualizer:", "ws:"],
)
@pytest.mark.parametrize("opened_first", [True, False])
async def test_an_unroutable_websocket_route_channel_is_refused(
    cert_pems: tuple[str, str], label: str, opened_first: bool
) -> None:
    """A ws: label without a registered name or an id is closed and never taken for the API."""
    http_session = _FakeHttpSession()
    gateway = _websocket_route_gateway(cert_pems, http_session)
    session, pc = _register_routed_session(gateway, "refused-session")
    api_channel = _FakeBidiChannel()
    channel = _FakeBidiChannel(label=label)
    if not opened_first:
        pc.offer_channel(api_channel)
        await _wait_for(lambda: session.local_ws is not None)
    pc.offer_channel(channel)
    if opened_first:
        pc.offer_channel(api_channel)
    try:
        await _wait_for(lambda: channel.closed and session.local_ws is not None)
        assert session.data_channel is cast("DataChannel", api_channel)
        assert "refused-session" in gateway.sessions
        assert http_session.dialed == [f"{LOCAL_WS_URL}?webrtc_session_id=refused-session"]
    finally:
        await gateway._close_session("refused-session")


async def test_a_reused_websocket_route_label_is_refused(cert_pems: tuple[str, str]) -> None:
    """A second channel with a label still in use is refused, leaving the first one bridged."""
    http_session = _FakeHttpSession()
    gateway = _websocket_route_gateway(cert_pems, http_session)
    session, pc = _register_routed_session(gateway, "reuse-session")
    first = _FakeBidiChannel(label="ws:milkdrop_visualizer:1")
    second = _FakeBidiChannel(label="ws:milkdrop_visualizer:1")
    pc.offer_channel(_FakeBidiChannel())
    pc.offer_channel(first)
    try:
        await _wait_for(lambda: VIZ_URL in http_session.websockets)
        pc.offer_channel(second)
        await _wait_for(lambda: second.closed)
        assert session.channels[first.label].channel is cast("DataChannel", first)
        assert first.closed is False
    finally:
        await gateway._close_session("reuse-session")


LIVE_ANNOUNCEMENT_URL = "ws://127.0.0.1:8095/live_announcement"


def _live_announcement_gateway(
    cert_pems: tuple[str, str],
    http_session: _FakeHttpSession,
    signed_in_session: str,
    **kwargs: Any,
) -> WebRTCGateway:
    """Create a routing gateway where only the given session may open live_announcement."""
    gateway = _routing_gateway(cert_pems, http_session, **kwargs)

    def lookup(session_id: str, name: str) -> str | None:
        if name != "live_announcement":
            return None
        if session_id != signed_in_session:
            raise InsufficientPermissions
        return "/live_announcement"

    gateway._websocket_route_callback = lookup
    return gateway


@pytest.mark.parametrize(
    ("first_label", "second_label"),
    [
        ("live_announcement", "live_announcement"),
        ("live_announcement", "ws:live_announcement:2"),
        ("ws:live_announcement:1", "live_announcement"),
        ("ws:live_announcement:1", "ws:live_announcement:2"),
    ],
)
async def test_live_announcement_channels_are_tracked_by_full_label(
    cert_pems: tuple[str, str],
    first_label: str,
    second_label: str,
) -> None:
    """Only identical labels collide, and closing one frees its label for reuse."""
    http_session = _FakeHttpSession()
    gateway = _live_announcement_gateway(cert_pems, http_session, "announce-session")
    session, pc = _register_routed_session(gateway, "announce-session")
    first = _FakeBidiChannel(label=first_label)
    pc.offer_channel(_FakeBidiChannel())
    pc.offer_channel(first)
    try:
        await _wait_for(lambda: LIVE_ANNOUNCEMENT_URL in http_session.websockets)
        local_ws = http_session.websockets[LIVE_ANNOUNCEMENT_URL]

        second = _FakeBidiChannel(label=second_label)
        pc.offer_channel(second)
        await _wait_for(
            lambda: second.closed or http_session.dialed.count(LIVE_ANNOUNCEMENT_URL) > 1
        )
        assert second.closed == (first_label == second_label)
        assert first.closed is False

        first.close()
        await _wait_for(lambda: local_ws.closed and first_label not in session.channels)
        assert "announce-session" in gateway.sessions
        pc.offer_channel(_FakeBidiChannel(label=first_label))
        await _wait_for(lambda: first_label in session.channels)
        assert set(session.channels) == {first_label, second_label}
    finally:
        await gateway._close_session("announce-session")


@pytest.mark.parametrize("opened_first", [True, False])
@pytest.mark.parametrize("label", ["live_announcement", "ws:live_announcement:1"])
async def test_a_live_announcement_channel_needs_a_signed_in_session(
    cert_pems: tuple[str, str], opened_first: bool, label: str
) -> None:
    """Until its session signs in, live_announcement is refused and never taken for the API."""
    http_session = _FakeHttpSession()
    gateway = _live_announcement_gateway(cert_pems, http_session, "other-session")
    session, pc = _register_routed_session(gateway, "unsigned-session")
    api_channel = _FakeBidiChannel()
    channel = _FakeBidiChannel(label=label)
    if not opened_first:
        pc.offer_channel(api_channel)
        await _wait_for(lambda: session.local_ws is not None)
    pc.offer_channel(channel)
    if opened_first:
        pc.offer_channel(api_channel)
    try:
        await _wait_for(lambda: channel.closed and session.local_ws is not None)
        assert session.data_channel is cast("DataChannel", api_channel)
        assert http_session.dialed == [f"{LOCAL_WS_URL}?webrtc_session_id=unsigned-session"]
    finally:
        await gateway._close_session("unsigned-session")


async def test_remote_access_gateway_looks_up_websocket_routes_on_the_webserver(
    cert_pems: tuple[str, str],
) -> None:
    """A restarted gateway resolves routes from the webserver's live registrations."""
    manager = _create_remote_access_manager()
    manager._remote_id = "TEST-REMOTE-ID"
    webserver = cast("Mock", manager.webserver)
    webserver.internal_base_url = "http://127.0.0.1:8095"
    webserver.get_webrtc_channel_route = Mock(return_value="/milkdrop_visualizer")

    with (
        patch(
            "music_assistant.controllers.webserver.remote_access"
            ".get_or_create_webrtc_certificate_pems",
            return_value=cert_pems,
        ),
        patch.object(manager, "_get_ha_cloud_status", new=AsyncMock(return_value=(False, None))),
        patch.object(WebRTCGateway, "start", new=AsyncMock()),
        patch.object(WebRTCGateway, "stop", new=AsyncMock()),
    ):
        await manager._start_gateway_locked()
        await manager._start_gateway_locked()

    assert manager.gateway is not None
    assert manager.gateway._websocket_route_callback is not None
    assert manager.gateway._websocket_route_callback("session-a", "milkdrop_visualizer") == (
        "/milkdrop_visualizer"
    )
    webserver.get_webrtc_channel_route.assert_called_once_with("session-a", "milkdrop_visualizer")


def _proxy_request(request_id: str, path: str, **fields: Any) -> str:
    """
    Build the http-proxy-request message a client sends for a proxied path.

    :param fields: Message fields to add or override, such as ``method`` or ``body``.
    """
    return json.dumps(
        {"type": "http-proxy-request", "id": request_id, "method": "GET", "path": path, **fields}
    )


def _body_delivered(sent: list[str | bytes], size: int) -> bool:
    """Return whether the binary frames sent so far add up to a whole body of ``size``."""
    return sum(len(m) for m in sent if isinstance(m, bytes)) >= size


def _read_proxy_response(sent: list[str | bytes]) -> tuple[dict[str, Any], bytes]:
    """
    Read the binary-framed response a client would reassemble from the proxy channel.

    :param sent: Messages the gateway sent, starting at the response's JSON header.
    """
    header = json.loads(cast("str", sent[0]))
    body = b""
    for message in sent[1:]:
        assert isinstance(message, bytes), f"expected a binary body frame, got {message!r}"
        body += message
        if len(body) >= header["size"]:
            break
    assert len(body) == header["size"]
    return header, body


async def test_http_proxy_channel_answers_on_its_own_channel(cert_pems: tuple[str, str]) -> None:
    """A proxied request on the http proxy channel is answered there, not on the API channel."""
    http_session = _FakeHttpSession()
    http_session.response_body = b"\xff\xd8jpeg-bytes"
    gateway = _routing_gateway(cert_pems, http_session)
    session, pc = _register_routed_session(gateway, "proxy-session")
    api_channel = _FakeBidiChannel()
    proxy_channel = _FakeBidiChannel(label="http_proxy")
    pc.offer_channel(api_channel)
    pc.offer_channel(proxy_channel)
    try:
        await _wait_for(lambda: session.local_ws is not None)

        proxy_channel.feed(_proxy_request("img-1", "/imageproxy/abc"))
        await _wait_for(lambda: len(proxy_channel.sent) >= 2)

        assert http_session.requested == ["http://127.0.0.1:8095/imageproxy/abc"]
        response, body = _read_proxy_response(proxy_channel.sent)
        assert response["type"] == "http-proxy-response"
        assert response["id"] == "img-1"
        assert response["status"] == 200
        # the body rides as raw binary, so it costs its own size on the wire and no more
        assert body == b"\xff\xd8jpeg-bytes"
        assert "body" not in response
        # the image never touches the API channel, nor the local API WebSocket
        assert api_channel.sent == []
        assert cast("_FakeLocalWS", session.local_ws).sent == []
    finally:
        await gateway._close_session("proxy-session")


@pytest.mark.parametrize("times_out", [False, True])
async def test_http_proxy_keeps_the_query_out_of_the_log(
    cert_pems: tuple[str, str], caplog: pytest.LogCaptureFixture, times_out: bool
) -> None:
    """The authorization code of a provider setup is delivered, but never logged."""
    http_session = _FakeHttpSession()
    gateway = _routing_gateway(cert_pems, http_session)
    channel = _FakeBidiChannel()
    request = json.loads(_proxy_request("cb-1", "/setup_flow/callback/abc?code=secret-code"))
    with caplog.at_level(logging.DEBUG):
        if times_out:
            with patch.object(http_session, "request", side_effect=TimeoutError):
                await gateway._handle_http_proxy_request(cast("Any", channel), request)
        else:
            await gateway._handle_http_proxy_request(cast("Any", channel), request)
            assert http_session.requested == [
                "http://127.0.0.1:8095/setup_flow/callback/abc?code=secret-code"
            ]

    assert "/setup_flow/callback/abc" in caplog.text
    assert "secret-code" not in caplog.text


async def test_http_proxy_request_on_the_api_channel_is_still_answered(
    cert_pems: tuple[str, str],
) -> None:
    """Clients that predate the http proxy channel keep proxying over the API channel."""
    http_session = _FakeHttpSession()
    http_session.response_body = b"legacy-body"
    gateway = _routing_gateway(cert_pems, http_session)
    session, pc = _register_routed_session(gateway, "legacy-session")
    api_channel = _FakeBidiChannel()
    pc.offer_channel(api_channel)
    try:
        await _wait_for(lambda: session.local_ws is not None)

        api_channel.feed(_proxy_request("img-2", "/imageproxy/def"))
        await _wait_for(lambda: bool(api_channel.sent))

        assert http_session.requested == ["http://127.0.0.1:8095/imageproxy/def"]
        response = json.loads(cast("str", api_channel.sent[0]))
        assert response["type"] == "http-proxy-response"
        assert response["id"] == "img-2"
        assert bytes.fromhex(response["body"]) == b"legacy-body"
        # the proxy request is served here, never forwarded to the local API WebSocket
        assert cast("_FakeLocalWS", session.local_ws).sent == []
    finally:
        await gateway._close_session("legacy-session")


async def test_http_proxy_channel_reports_a_failed_fetch_on_its_own_channel(
    cert_pems: tuple[str, str],
) -> None:
    """A fetch that raises still answers the client, on the channel it asked over."""
    http_session = _FakeHttpSession()
    http_session.request = Mock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]
    gateway = _routing_gateway(cert_pems, http_session)
    session, pc = _register_routed_session(gateway, "proxy-error-session")
    api_channel = _FakeBidiChannel()
    proxy_channel = _FakeBidiChannel(label="http_proxy")
    pc.offer_channel(api_channel)
    pc.offer_channel(proxy_channel)
    try:
        await _wait_for(lambda: session.local_ws is not None)

        proxy_channel.feed(_proxy_request("img-3", "/imageproxy/boom"))
        await _wait_for(lambda: len(proxy_channel.sent) >= 2)

        response, body = _read_proxy_response(proxy_channel.sent)
        assert response["id"] == "img-3"
        assert response["status"] == 500
        assert body == b"Internal server error"
        assert api_channel.sent == []
    finally:
        await gateway._close_session("proxy-error-session")


@pytest.mark.parametrize("label", ["http_proxy", "ma-api"])
async def test_http_proxy_request_body_reaches_the_local_request(
    cert_pems: tuple[str, str], label: str
) -> None:
    """A request body arrives at the local request, on either channel a client proxies over."""
    http_session = _FakeHttpSession()
    gateway = _routing_gateway(cert_pems, http_session)
    _session, pc = _register_routed_session(gateway, "proxy-body-session")
    channel = _FakeBidiChannel(label=label)
    pc.offer_channel(channel)
    request_body = '{"name": "Café"}'.encode()
    try:
        channel.feed(
            _proxy_request(
                "post-1",
                "/provider_page/abc/save",
                method="POST",
                headers={"Content-Type": "application/json"},
                body=base64.b64encode(request_body).decode(),
            )
        )
        await _wait_for(lambda: bool(channel.sent))

        assert http_session.requested == ["http://127.0.0.1:8095/provider_page/abc/save"]
        method, kwargs = http_session.request_args[0]
        assert method == "POST"
        assert kwargs.get("data") == request_body
    finally:
        await gateway._close_session("proxy-body-session")


async def test_http_proxy_request_without_a_body_sends_none(cert_pems: tuple[str, str]) -> None:
    """A request without a body makes a local request without one."""
    http_session = _FakeHttpSession()
    gateway = _routing_gateway(cert_pems, http_session)
    _session, pc = _register_routed_session(gateway, "proxy-no-body-session")
    proxy_channel = _FakeBidiChannel(label="http_proxy")
    pc.offer_channel(proxy_channel)
    try:
        proxy_channel.feed(_proxy_request("get-1", "/imageproxy/abc"))
        await _wait_for(lambda: bool(proxy_channel.sent))

        _method, kwargs = http_session.request_args[0]
        assert kwargs.get("data") is None
    finally:
        await gateway._close_session("proxy-no-body-session")


@pytest.mark.parametrize("encoded_body", ["not base64!", "abc", 42])
async def test_http_proxy_request_with_an_undecodable_body_is_answered_with_400(
    cert_pems: tuple[str, str], encoded_body: Any
) -> None:
    """A body that is not base64 is refused with a 400 and never reaches the local server."""
    http_session = _FakeHttpSession()
    gateway = _routing_gateway(cert_pems, http_session)
    _session, pc = _register_routed_session(gateway, "proxy-bad-body-session")
    proxy_channel = _FakeBidiChannel(label="http_proxy")
    pc.offer_channel(proxy_channel)
    try:
        proxy_channel.feed(
            _proxy_request("post-2", "/provider_page/abc/save", method="POST", body=encoded_body)
        )
        await _wait_for(lambda: bool(proxy_channel.sent))

        response = json.loads(cast("str", proxy_channel.sent[0]))
        assert response["id"] == "post-2"
        assert response["status"] == 400
        assert http_session.requested == []
    finally:
        await gateway._close_session("proxy-bad-body-session")


async def test_http_proxy_channel_splits_a_large_body_into_binary_frames(
    cert_pems: tuple[str, str],
) -> None:
    """A body past the channel's message limit arrives as raw frames that concatenate back."""
    http_session = _FakeHttpSession()
    http_session.response_body = bytes(range(256)) * 2048  # 512 KiB
    gateway = _routing_gateway(cert_pems, http_session)
    session, pc = _register_routed_session(gateway, "proxy-large-session")
    proxy_channel = _FakeBidiChannel(label="http_proxy")
    pc.offer_channel(proxy_channel)
    try:
        await _wait_for(lambda: "http_proxy" in session.channels)

        proxy_channel.feed(_proxy_request("img-5", "/imageproxy/large"))
        await _wait_for(
            lambda: _body_delivered(proxy_channel.sent, len(http_session.response_body))
        )

        response, body = _read_proxy_response(proxy_channel.sent)
        assert response["size"] == len(http_session.response_body)
        assert body == http_session.response_body
        frames = proxy_channel.sent[1:]
        assert all(len(frame) <= proxy_channel.max_message_size for frame in frames)
        # the wire cost is the body itself, not the ~2.7x a hex-in-base64 response took
        assert sum(len(frame) for frame in frames) == len(http_session.response_body)
    finally:
        await gateway._close_session("proxy-large-session")


async def test_http_proxy_channel_honours_the_negotiated_message_limit(
    cert_pems: tuple[str, str],
) -> None:
    """A peer that advertises a small limit gets frames it can actually accept."""
    http_session = _FakeHttpSession()
    http_session.response_body = b"x" * (200 * 1024)
    gateway = _routing_gateway(cert_pems, http_session)
    session, pc = _register_routed_session(gateway, "proxy-small-frames-session")
    # what a peer that advertises no a=max-message-size in its SDP is assumed to accept
    proxy_channel = _FakeBidiChannel(label="http_proxy", max_message_size=64 * 1024)
    pc.offer_channel(proxy_channel)
    try:
        await _wait_for(lambda: "http_proxy" in session.channels)

        proxy_channel.feed(_proxy_request("img-6", "/imageproxy/small-frames"))
        await _wait_for(
            lambda: _body_delivered(proxy_channel.sent, len(http_session.response_body))
        )

        _, body = _read_proxy_response(proxy_channel.sent)
        assert body == http_session.response_body
        assert all(len(frame) <= 64 * 1024 for frame in proxy_channel.sent[1:])
    finally:
        await gateway._close_session("proxy-small-frames-session")


async def test_http_proxy_channel_never_interleaves_two_responses(
    cert_pems: tuple[str, str],
) -> None:
    """Body frames carry no request id, so each response must reach the client in one run."""
    http_session = _FakeHttpSession()
    http_session.bodies = {
        "http://127.0.0.1:8095/imageproxy/one": b"1" * (300 * 1024),
        "http://127.0.0.1:8095/imageproxy/two": b"2" * (300 * 1024),
    }
    gateway = _routing_gateway(cert_pems, http_session)
    session, pc = _register_routed_session(gateway, "proxy-concurrent-session")
    proxy_channel = _FakeBidiChannel(label="http_proxy")
    pc.offer_channel(proxy_channel)
    try:
        await _wait_for(lambda: "http_proxy" in session.channels)

        proxy_channel.feed(_proxy_request("img-one", "/imageproxy/one"))
        proxy_channel.feed(_proxy_request("img-two", "/imageproxy/two"))
        await _wait_for(lambda: sum(isinstance(m, str) for m in proxy_channel.sent) == 2)
        await _wait_for(lambda: len(proxy_channel.sent) >= 6)

        # split at the second header: each response owns an unbroken run of body frames
        second = next(i for i, m in enumerate(proxy_channel.sent) if i and isinstance(m, str))
        first_header, first_body = _read_proxy_response(proxy_channel.sent[:second])
        second_header, second_body = _read_proxy_response(proxy_channel.sent[second:])
        assert {first_header["id"], second_header["id"]} == {"img-one", "img-two"}
        # each body is one repeated byte, so any interleaving shows up as a mixed run
        filler = {"img-one": ord("1"), "img-two": ord("2")}
        assert set(first_body) == {filler[first_header["id"]]}
        assert set(second_body) == {filler[second_header["id"]]}
        assert len(first_body) == len(second_body) == 300 * 1024
    finally:
        await gateway._close_session("proxy-concurrent-session")


@pytest.mark.parametrize(
    "junk",
    [
        "not json at all",
        json.dumps(["not", "a", "dict"]),
        json.dumps({"type": "something-else"}),
        b"\x00\x01binary",
    ],
)
async def test_http_proxy_channel_survives_junk(
    cert_pems: tuple[str, str], junk: str | bytes
) -> None:
    """Anything that is not a proxy request is ignored without killing the channel."""
    http_session = _FakeHttpSession()
    http_session.response_body = b"still-here"
    gateway = _routing_gateway(cert_pems, http_session)
    session, pc = _register_routed_session(gateway, "proxy-junk-session")
    proxy_channel = _FakeBidiChannel(label="http_proxy")
    pc.offer_channel(proxy_channel)
    try:
        await _wait_for(lambda: "http_proxy" in session.channels)

        proxy_channel.feed(junk)
        proxy_channel.feed(_proxy_request("img-4", "/imageproxy/ok"))
        await _wait_for(lambda: len(proxy_channel.sent) >= 2)

        response, body = _read_proxy_response(proxy_channel.sent)
        assert response["id"] == "img-4"
        assert body == b"still-here"
    finally:
        await gateway._close_session("proxy-junk-session")


async def test_closing_the_http_proxy_channel_leaves_the_api_session_up(
    cert_pems: tuple[str, str],
) -> None:
    """Losing the http proxy channel tears down that channel only, never the API session."""
    http_session = _FakeHttpSession()
    gateway = _routing_gateway(cert_pems, http_session)
    session, pc = _register_routed_session(gateway, "proxy-close-session")
    api_channel = _FakeBidiChannel()
    proxy_channel = _FakeBidiChannel(label="http_proxy")
    pc.offer_channel(api_channel)
    pc.offer_channel(proxy_channel)
    try:
        await _wait_for(lambda: "http_proxy" in session.channels)

        proxy_channel.close()
        await _wait_for(lambda: not session.channels)

        assert "proxy-close-session" in gateway.sessions
        assert session.local_ws is not None
        assert api_channel.closed is False
    finally:
        await gateway._close_session("proxy-close-session")


async def test_a_second_http_proxy_channel_is_refused(cert_pems: tuple[str, str]) -> None:
    """A duplicate label is refused so the running handler is never left untracked."""
    http_session = _FakeHttpSession()
    gateway = _routing_gateway(cert_pems, http_session)
    session, pc = _register_routed_session(gateway, "duplicate-session")
    first = _FakeBidiChannel(label="http_proxy")
    second = _FakeBidiChannel(label="http_proxy")
    pc.offer_channel(first)
    try:
        await _wait_for(lambda: "http_proxy" in session.channels)
        pc.offer_channel(second)
        await _wait_for(lambda: second.closed)

        assert first.closed is False
        assert session.channels["http_proxy"].channel is cast("DataChannel", first)
    finally:
        await gateway._close_session("duplicate-session")


class _StallingProxyChannel(_FakeBidiChannel):
    """
    Proxy-channel stand-in whose sends park until the test lets them through.

    Stands in for a client that stopped draining what it asked for: a real ``send`` then
    waits on the channel's drain event, which is what parks the gateway's write-back.

    :param stall_after: Let this many messages through before parking, matching a real
        channel that only waits once its buffer holds something.
    """

    def __init__(self, stall_after: int = 0) -> None:
        super().__init__(label="http_proxy")
        self.drained = asyncio.Event()
        self.abandoned = 0
        self._stall_after = stall_after

    async def send(self, data: str | bytes) -> None:
        if len(self.sent) >= self._stall_after:
            try:
                await self.drained.wait()
            except asyncio.CancelledError:
                self.abandoned += 1
                raise
        await super().send(data)


async def test_a_client_that_stops_draining_does_not_hold_the_proxy_channel(
    cert_pems: tuple[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    """A response the client never takes is abandoned instead of parking the send lock."""
    gateway = _proxy_gateway(cert_pems)
    gateway.logger = logging.getLogger("test_webrtc_stalled_send")
    # the header goes out and the body frame is what parks, as on a channel that only waits
    # once its buffer holds something
    channel = _StallingProxyChannel(stall_after=1)
    send_lock = asyncio.Lock()

    with (
        patch(f"{_GATEWAY_MODULE}.HTTP_PROXY_SEND_TIMEOUT", 0.05),
        caplog.at_level(logging.WARNING, logger="test_webrtc_stalled_send"),
    ):
        await asyncio.wait_for(
            gateway._send_http_proxy_response(
                cast("DataChannel", channel), "img-stalled", 200, {}, b"art-bytes", send_lock
            ),
            timeout=5,
        )

    # the reply ends short of its announced size rather than half-way into a frame
    assert json.loads(cast("str", channel.sent[0]))["size"] == len(b"art-bytes")
    assert channel.sent[1:] == []
    assert not send_lock.locked()
    assert "Timeout sending proxy response img-stalled" in caplog.text


async def test_a_stalled_response_does_not_block_the_next_one(cert_pems: tuple[str, str]) -> None:
    """One wedged response must not stop the rest of the art for the life of the session."""
    http_session = _FakeHttpSession()
    http_session.response_body = b"\xff\xd8second-image"
    gateway = _routing_gateway(cert_pems, http_session)
    session, pc = _register_routed_session(gateway, "proxy-stalled-session")
    proxy_channel = _StallingProxyChannel(stall_after=1)
    pc.offer_channel(proxy_channel)
    try:
        await _wait_for(lambda: "http_proxy" in session.channels)

        with patch(f"{_GATEWAY_MODULE}.HTTP_PROXY_SEND_TIMEOUT", 0.05):
            proxy_channel.feed(_proxy_request("img-stalls", "/imageproxy/stalls"))
            await _wait_for(lambda: proxy_channel.abandoned >= 1)

        proxy_channel.drained.set()
        proxy_channel.feed(_proxy_request("img-next", "/imageproxy/next"))
        await _wait_for(lambda: len(proxy_channel.sent) >= 3)

        # the abandoned reply is the header alone; the next one follows it whole
        assert json.loads(cast("str", proxy_channel.sent[0]))["id"] == "img-stalls"
        response, body = _read_proxy_response(proxy_channel.sent[1:])
        assert response["id"] == "img-next"
        assert body == b"\xff\xd8second-image"
    finally:
        await gateway._close_session("proxy-stalled-session")


async def test_a_stalled_response_frees_its_slot_for_other_requests(
    cert_pems: tuple[str, str],
) -> None:
    """Wedged write-backs must not leave the gateway-wide proxy budget exhausted."""
    http_session = _FakeHttpSession()
    http_session.response_body = b"art-bytes"
    gateway = _routing_gateway(cert_pems, http_session)
    channel = _StallingProxyChannel()
    send_lock = asyncio.Lock()

    with patch(f"{_GATEWAY_MODULE}.HTTP_PROXY_SEND_TIMEOUT", 0.05):
        # take the whole budget, so a single slot left behind is enough to fail this
        requests = [
            asyncio.ensure_future(
                gateway._handle_http_proxy_request(
                    cast("DataChannel", channel),
                    {"id": f"img-{index}", "method": "GET", "path": f"/imageproxy/{index}"},
                    send_lock,
                )
            )
            for index in range(HTTP_PROXY_CONCURRENCY)
        ]
        try:
            await asyncio.wait_for(asyncio.gather(*requests), timeout=15)
        finally:
            for request in requests:
                request.cancel()

    for _ in range(HTTP_PROXY_CONCURRENCY):
        await asyncio.wait_for(gateway._http_proxy_semaphore.acquire(), timeout=5)


async def test_http_proxy_fetch_carries_an_explicit_timeout(cert_pems: tuple[str, str]) -> None:
    """The proxied fetch must be bounded rather than left on aiohttp's five minute default."""
    cert_pem, key_pem = cert_pems
    mock_session = Mock()
    captured_kwargs: dict[str, Any] = {}

    def fake_request(_method: str, _url: str, **kwargs: Any) -> AsyncMock:
        captured_kwargs.update(kwargs)
        response = AsyncMock()
        response.status = 200
        response.headers = {}
        response.read = AsyncMock(return_value=b"")
        ctx = AsyncMock()
        ctx.__aenter__ = AsyncMock(return_value=response)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx

    mock_session.request = fake_request

    gateway = WebRTCGateway(
        http_session=mock_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )

    await gateway._handle_http_proxy_request(None, {"id": "1", "method": "GET", "path": "/info"})

    timeout = cast("aiohttp.ClientTimeout", captured_kwargs["timeout"])
    assert timeout.total is not None
    assert timeout.total < 300


async def test_a_timed_out_fetch_answers_the_client(cert_pems: tuple[str, str]) -> None:
    """A fetch that runs out of time still answers, so the client is not left waiting."""

    def timing_out_request(_method: str, _url: str, **_kwargs: Any) -> AsyncMock:
        # aiohttp hands out its context manager first and only raises once the body is read
        response = AsyncMock()
        response.status = 200
        response.headers = {}
        response.read = AsyncMock(side_effect=TimeoutError)
        ctx = AsyncMock()
        ctx.__aenter__ = AsyncMock(return_value=response)
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx

    http_session = _FakeHttpSession()
    http_session.request = timing_out_request  # type: ignore[assignment]
    gateway = _routing_gateway(cert_pems, http_session)
    session, pc = _register_routed_session(gateway, "proxy-timeout-session")
    proxy_channel = _FakeBidiChannel(label="http_proxy")
    pc.offer_channel(proxy_channel)
    try:
        await _wait_for(lambda: "http_proxy" in session.channels)

        proxy_channel.feed(_proxy_request("img-slow", "/imageproxy/slow"))
        await _wait_for(lambda: len(proxy_channel.sent) >= 2)

        response, body = _read_proxy_response(proxy_channel.sent)
        assert response["id"] == "img-slow"
        assert response["status"] == 504
        assert body == b"Gateway Timeout"
    finally:
        await gateway._close_session("proxy-timeout-session")


class _FakeDataChannel:
    """
    Data channel stand-in that captures outbound messages for proxy tests.

    :param close_after: Close the channel once this many messages have been sent.
    """

    def __init__(self, max_message_size: int = 256 * 1024, close_after: int | None = None) -> None:
        self.is_closed = False
        self.max_message_size = max_message_size
        self.sent: list[str] = []
        # the gateway consults the channel once per outbound message, so this counts how far
        # a send loop got even when the messages themselves are discarded
        self.open_checks = 0
        self._is_open = True
        self._close_after = close_after

    @property
    def is_open(self) -> bool:
        self.open_checks += 1
        return self._is_open

    async def send(self, data: str) -> None:
        self.sent.append(data)
        if self._close_after is not None and len(self.sent) >= self._close_after:
            self._is_open = False
            self.is_closed = True


def _proxy_gateway(cert_pems: tuple[str, str]) -> WebRTCGateway:
    cert_pem, key_pem = cert_pems
    return WebRTCGateway(
        http_session=Mock(),
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )


def _reassemble_chunks(frames: list[str]) -> str:
    """Reassemble __chunk__ frames back into the original text (base64 -> bytes -> utf-8)."""
    parsed = [json.loads(f) for f in frames]
    assert all(f["type"] == "__chunk__" for f in parsed)
    assert len({f["id"] for f in parsed}) == 1
    count = parsed[0]["count"]
    parts: list[bytes] = [b""] * count
    for frame in parsed:
        parts[frame["seq"]] = base64.b64decode(frame["b64"])
    return b"".join(parts).decode()


async def test_http_proxy_response_small_body_single_message(
    cert_pems: tuple[str, str],
) -> None:
    """A body within the chunk size is sent as one http-proxy-response message."""
    gateway = _proxy_gateway(cert_pems)
    channel = _FakeDataChannel()
    body = b"\x00\x01\x02small-body"

    await gateway._send_http_proxy_response(
        cast("DataChannel", channel), "req-small", 200, {"X-Test": "y"}, body
    )

    assert len(channel.sent) == 1
    msg = json.loads(channel.sent[0])
    assert msg["type"] == "http-proxy-response"
    assert msg["id"] == "req-small"
    assert msg["status"] == 200
    assert msg["headers"] == {"X-Test": "y"}
    assert bytes.fromhex(msg["body"]) == body


async def test_http_proxy_response_large_body_chunked(cert_pems: tuple[str, str]) -> None:
    """A large HTTP-proxy response is split into base64 chunk frames the client reassembles."""
    gateway = _proxy_gateway(cert_pems)
    channel = _FakeDataChannel()
    # big body -> big JSON message
    body = bytes(range(256)) * ((DATA_CHANNEL_CHUNK_SIZE * 5) // 512)

    await gateway._send_http_proxy_response(cast("DataChannel", channel), "req-big", 200, {}, body)

    assert len(channel.sent) > 1
    assert all(json.loads(m)["type"] == "__chunk__" for m in channel.sent)
    # every serialized frame must stay under the negotiated 256 KiB data-channel limit
    assert all(len(m.encode()) < 256 * 1024 for m in channel.sent)

    reassembled = json.loads(_reassemble_chunks(channel.sent))
    assert reassembled["type"] == "http-proxy-response"
    assert reassembled["id"] == "req-big"
    assert reassembled["status"] == 200
    assert bytes.fromhex(reassembled["body"]) == body


async def test_send_chunked_small_message_passthrough(cert_pems: tuple[str, str]) -> None:
    """A message within the limit is sent verbatim, not chunked."""
    gateway = _proxy_gateway(cert_pems)
    channel = _FakeDataChannel()
    await gateway._send_chunked(cast("DataChannel", channel), '{"event":"player_updated"}')
    assert channel.sent == ['{"event":"player_updated"}']


async def test_send_chunked_large_message_chunked(cert_pems: tuple[str, str]) -> None:
    """A large message is chunked and reassembles byte-identically (multibyte-safe)."""
    gateway = _proxy_gateway(cert_pems)
    channel = _FakeDataChannel()
    # multibyte payload so chunk boundaries fall mid-character, exercising the byte-level split
    text = '{"data":"' + "音楽" * DATA_CHANNEL_CHUNK_SIZE + '"}'

    await gateway._send_chunked(cast("DataChannel", channel), text)

    assert len(channel.sent) > 1
    assert all(len(m.encode()) < 256 * 1024 for m in channel.sent)
    assert _reassemble_chunks(channel.sent) == text


async def test_send_chunked_keeps_the_framing_released_clients_expect(
    cert_pems: tuple[str, str],
) -> None:
    """Against the 256 KiB limit every browser advertises, the frames must not move."""
    gateway = _proxy_gateway(cert_pems)
    channel = _FakeDataChannel()
    text = '{"event":"' + "x" * (DATA_CHANNEL_CHUNK_SIZE * 2 + 5000) + '"}'
    data = text.encode()

    await gateway._send_chunked(cast("DataChannel", channel), text)

    # the exact wire format the bundled frontend and the mobile app reassemble: 64 KiB pieces,
    # numbered from zero within a group id that counts up per message
    assert channel.sent == [
        json.dumps(
            {
                "type": "__chunk__",
                "id": 1,
                "seq": seq,
                "count": 3,
                "b64": base64.b64encode(
                    data[seq * DATA_CHANNEL_CHUNK_SIZE : (seq + 1) * DATA_CHANNEL_CHUNK_SIZE]
                ).decode(),
            }
        )
        for seq in range(3)
    ]
    # a full piece has always serialised well past 64 KiB, which only a peer advertising no
    # limit of its own would reject
    assert len(channel.sent[0].encode()) == 87447


async def test_send_chunked_honours_the_negotiated_message_limit(
    cert_pems: tuple[str, str],
) -> None:
    """A peer that advertises no limit in its SDP gets frames it can actually accept."""
    gateway = _proxy_gateway(cert_pems)
    # what libdatachannel assumes when the peer advertises no a=max-message-size
    channel = _FakeDataChannel(max_message_size=64 * 1024)
    text = '{"data":"' + "音楽" * DATA_CHANNEL_CHUNK_SIZE + '"}'

    await gateway._send_chunked(cast("DataChannel", channel), text)

    assert len(channel.sent) > 1
    assert all(len(m.encode()) <= channel.max_message_size for m in channel.sent)
    assert _reassemble_chunks(channel.sent) == text


async def test_send_chunked_passthrough_stops_at_the_negotiated_limit(
    cert_pems: tuple[str, str],
) -> None:
    """A message past a small peer's limit is chunked rather than sent whole."""
    gateway = _proxy_gateway(cert_pems)
    channel = _FakeDataChannel(max_message_size=16 * 1024)
    text = '{"data":"' + "x" * (32 * 1024) + '"}'

    await gateway._send_chunked(cast("DataChannel", channel), text)

    assert len(channel.sent) > 1
    assert all(len(m.encode()) <= channel.max_message_size for m in channel.sent)
    assert _reassemble_chunks(channel.sent) == text


async def test_send_chunked_stops_framing_once_the_channel_closes(
    cert_pems: tuple[str, str],
) -> None:
    """A channel that goes away mid-message stops the loop instead of encoding the rest."""
    gateway = _proxy_gateway(cert_pems)
    channel = _FakeDataChannel(close_after=1)
    text = '{"data":"' + "x" * (DATA_CHANNEL_CHUNK_SIZE * 10) + '"}'

    await gateway._send_chunked(cast("DataChannel", channel), text)

    assert len(channel.sent) == 1
    # the guard and the send of the first piece, then the guard again: the other ten pieces
    # are never framed
    assert channel.open_checks == 3


_INBOUND_SENTINEL = "sentinel"
_MISSING = object()


def _chunk_frame(group_id: Any, seq: Any, count: Any, piece: bytes) -> str:
    """Build a client __chunk__ frame carrying ``piece``."""
    return json.dumps(
        {
            "type": "__chunk__",
            "id": group_id,
            "seq": seq,
            "count": count,
            "b64": base64.b64encode(piece).decode(),
        }
    )


@contextlib.asynccontextmanager
async def _inbound_pump(
    cert_pems: tuple[str, str],
) -> AsyncIterator[tuple[WebRTCGateway, _FakeBidiChannel, _FakeLocalWS, WebRTCSession]]:
    """Run the real ma-api bridge against fakes and tear it down afterwards."""
    fake_ws = _FakeLocalWS()
    http_session = Mock()
    http_session.ws_connect = AsyncMock(
        return_value=cast("aiohttp.ClientWebSocketResponse", fake_ws)
    )
    cert_pem, key_pem = cert_pems
    gateway = WebRTCGateway(
        http_session=http_session, remote_id="TEST-REMOTE-ID", cert_pem=cert_pem, key_pem=key_pem
    )
    channel = _FakeBidiChannel()
    session = _register_bridge_session(gateway, "inbound-session", channel)
    bridge = asyncio.ensure_future(gateway._bridge_ma_api(session, cast("DataChannel", channel)))
    try:
        await _wait_for(lambda: session.local_ws is not None)
        yield gateway, channel, fake_ws, session
    finally:
        channel.close()
        await asyncio.wait_for(bridge, timeout=5)
        await _wait_for(lambda: "inbound-session" not in gateway.sessions)


async def _forwarded(channel: _FakeBidiChannel, fake_ws: _FakeLocalWS) -> list[str | bytes]:
    """Return what reached the local WS so far; the sentinel proves the pump kept running."""
    channel.feed(_INBOUND_SENTINEL)
    await _wait_for(lambda: bool(fake_ws.sent) and fake_ws.sent[-1] == _INBOUND_SENTINEL)
    return fake_ws.sent[:-1]


async def _chunked_frames(gateway: WebRTCGateway, text: str) -> list[str]:
    """Chunk ``text`` with the real outbound sender."""
    out = _FakeDataChannel()
    await gateway._send_chunked(cast("DataChannel", out), text)
    assert len(out.sent) > 1
    return out.sent


async def _assert_session_closed(
    gateway: WebRTCGateway, fake_ws: _FakeLocalWS, caplog: pytest.LogCaptureFixture
) -> None:
    """Assert a chunk violation ended the pump and tore the session down with nothing forwarded."""
    await _wait_for(lambda: "inbound-session" not in gateway.sessions)
    assert fake_ws.sent == []
    assert "Closing session inbound-session" in caplog.text


async def test_inbound_chunks_reassemble_in_order(cert_pems: tuple[str, str]) -> None:
    """Frames from the outbound sender reassemble byte-identically, even split mid-character."""
    text = '{"data":"' + "音楽" * DATA_CHANNEL_CHUNK_SIZE + '"}'
    async with _inbound_pump(cert_pems) as (gateway, channel, fake_ws, session):
        for frame in await _chunked_frames(gateway, text):
            channel.feed(frame)
        assert await _forwarded(channel, fake_ws) == [text]
        assert session.chunk_group is None


async def test_inbound_back_to_back_messages_both_arrive(cert_pems: tuple[str, str]) -> None:
    """A second chunked message may start right after the first completes."""
    text_a = "音楽" * DATA_CHANNEL_CHUNK_SIZE
    text_b = "b" * (DATA_CHANNEL_CHUNK_SIZE * 2)
    async with _inbound_pump(cert_pems) as (gateway, channel, fake_ws, _session):
        for frame in await _chunked_frames(gateway, text_a) + await _chunked_frames(
            gateway, text_b
        ):
            channel.feed(frame)
        assert await _forwarded(channel, fake_ws) == [text_a, text_b]


async def test_inbound_empty_piece_is_accepted(cert_pems: tuple[str, str]) -> None:
    """An empty piece inside a valid group is harmless."""
    async with _inbound_pump(cert_pems) as (_gateway, channel, fake_ws, _session):
        channel.feed(_chunk_frame(1, 0, 3, b"ab"))
        channel.feed(_chunk_frame(1, 1, 3, b""))
        channel.feed(_chunk_frame(1, 2, 3, b"cd"))
        assert await _forwarded(channel, fake_ws) == ["abcd"]


async def test_inbound_one_byte_under_the_cap_is_forwarded(cert_pems: tuple[str, str]) -> None:
    """The largest message aiohttp still accepts goes through."""
    total = DATA_CHANNEL_INBOUND_MAX_BYTES - 1
    piece_size = DATA_CHANNEL_CHUNK_SIZE
    count = -(-total // piece_size)
    async with _inbound_pump(cert_pems) as (_gateway, channel, fake_ws, _session):
        for seq in range(count):
            size = min(piece_size, total - seq * piece_size)
            channel.feed(_chunk_frame(1, seq, count, b"x" * size))
        assert await _forwarded(channel, fake_ws) == ["x" * total]


async def test_inbound_exactly_the_cap_closes_the_session(
    cert_pems: tuple[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    """Aiohttp rejects a message of exactly the cap, so the gateway ends the session first."""
    total = DATA_CHANNEL_INBOUND_MAX_BYTES
    piece_size = DATA_CHANNEL_CHUNK_SIZE
    count = -(-total // piece_size)
    async with _inbound_pump(cert_pems) as (gateway, channel, fake_ws, _session):
        for seq in range(count):
            channel.feed(_chunk_frame(1, seq, count, b"x" * piece_size))
        await _assert_session_closed(gateway, fake_ws, caplog)


def _malformed_frame(**overrides: Any) -> str:
    frame: dict[str, Any] = {"type": "__chunk__", "id": 1, "seq": 0, "count": 2, "b64": "aGk="}
    frame.update(overrides)
    return json.dumps({k: v for k, v in frame.items() if v is not _MISSING})


@pytest.mark.parametrize(
    "frames",
    [
        [_chunk_frame(1, 0, 3, b"a"), _chunk_frame(1, 2, 3, b"c")],
        [_chunk_frame(1, 0, 2, b"a"), _chunk_frame(1, 0, 2, b"a")],
        [_chunk_frame(1, 0, 3, b"a"), _chunk_frame(1, 1, 3, b"b"), _chunk_frame(1, 1, 3, b"b")],
        [_chunk_frame(1, 0, 2, b"a"), _chunk_frame(2, 0, 2, b"a")],
        [_chunk_frame(1, 1, 2, b"b")],
        [_chunk_frame(1, 0, 2, b"a"), _chunk_frame(2, 1, 2, b"b")],
        [_chunk_frame(1, 0, 2, b"a"), _chunk_frame(1, 1, 3, b"b")],
        [_malformed_frame(count=0)],
        [_malformed_frame(id=[1])],
        [_malformed_frame(id=_MISSING)],
        [_malformed_frame(id="1")],
        [_malformed_frame(seq="0")],
        [_malformed_frame(seq=_MISSING)],
        [_malformed_frame(count="2")],
        [_malformed_frame(b64=5)],
        [_malformed_frame(b64="not base64!")],
        [_chunk_frame(1, 0, 1, b"\xff\xfe")],
    ],
    ids=[
        "out-of-order",
        "duplicate-seq-zero",
        "duplicate-seq",
        "new-group-while-open",
        "no-group-open",
        "group-id-changes",
        "count-changes",
        "count-zero",
        "id-unhashable",
        "id-missing",
        "id-string",
        "seq-string",
        "seq-missing",
        "count-string",
        "b64-not-string",
        "b64-invalid",
        "invalid-utf8",
    ],
)
async def test_inbound_chunk_violation_closes_the_session(
    cert_pems: tuple[str, str], caplog: pytest.LogCaptureFixture, frames: list[str]
) -> None:
    """Any broken framing ends the session instead of forwarding or guessing."""
    async with _inbound_pump(cert_pems) as (gateway, channel, fake_ws, session):
        for frame in frames:
            channel.feed(frame)
        await _assert_session_closed(gateway, fake_ws, caplog)
        assert session.chunk_group is None


async def test_inbound_plain_messages_pass_through(cert_pems: tuple[str, str]) -> None:
    """Anything that is not a chunk frame is forwarded verbatim and in order."""
    messages: list[str | bytes] = [
        "plain text",
        '{"command":"players/all","message_id":1}',
        b"\x00\x01binary",
        '{"type":"something-else","id":1}',
    ]
    async with _inbound_pump(cert_pems) as (_gateway, channel, fake_ws, session):
        for message in messages:
            channel.feed(message)
        assert await _forwarded(channel, fake_ws) == messages
        assert session.chunk_group is None


async def test_dropped_message_is_logged_with_its_size_on_the_wire(
    cert_pems: tuple[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    """The size in the drop warning counts bytes, so it can be read against the channel limit."""
    gateway = _proxy_gateway(cert_pems)
    gateway.logger = logging.getLogger("test_webrtc_dropped_message_size")
    channel = Mock()
    channel.is_open = True
    channel.send = AsyncMock(side_effect=RTCError("message too large"))
    # 100 characters, 300 bytes once encoded
    text = "音" * 100

    with caplog.at_level(logging.WARNING, logger="test_webrtc_dropped_message_size"):
        await gateway._send_on_channel(cast("DataChannel", channel), text)

    assert "Dropping 300-byte data channel message" in caplog.text


async def test_ma_api_channel_chunks_within_the_negotiated_limit(
    cert_pems: tuple[str, str],
) -> None:
    """A large API event reaches a peer that advertises no limit instead of being dropped."""
    cert_pem, key_pem = cert_pems
    fake_ws = _FakeLocalWS()
    http_session = Mock()
    http_session.ws_connect = AsyncMock(
        return_value=cast("aiohttp.ClientWebSocketResponse", fake_ws)
    )
    gateway = WebRTCGateway(
        http_session=http_session,
        remote_id="TEST-REMOTE-ID",
        cert_pem=cert_pem,
        key_pem=key_pem,
    )
    # what libdatachannel assumes when the peer advertises no a=max-message-size
    channel = _FakeBidiChannel(max_message_size=64 * 1024)
    session = _register_bridge_session(gateway, "small-limit-session", channel)
    bridge = asyncio.ensure_future(gateway._bridge_ma_api(session, cast("DataChannel", channel)))
    try:
        await _wait_for(lambda: session.local_ws is not None)

        event = json.dumps({"event": "queue_updated", "data": "x" * (200 * 1024)})
        fake_ws.feed_text(event)
        await _wait_for(
            lambda: bool(channel.sent) and len(channel.sent) == json.loads(channel.sent[0])["count"]
        )

        frames = cast("list[str]", channel.sent)
        assert all(len(frame.encode()) <= channel.max_message_size for frame in frames)
        assert _reassemble_chunks(frames) == event
    finally:
        channel.close()
        await asyncio.wait_for(bridge, timeout=5)
        await _wait_for(lambda: "small-limit-session" not in gateway.sessions)


def _hass_provider(
    cloud_status: dict[str, Any] | None = None,
    ice_servers: list[dict[str, str]] | None = None,
    version: str = "2026.11.0",
    connected: bool = True,
) -> Mock:
    """Build a Home Assistant provider whose client answers the cloud commands."""
    responses = {
        "cloud/status": (
            cloud_status
            if cloud_status is not None
            else {"logged_in": True, "active_subscription": True}
        ),
        "cloud/webrtc/ice_servers": ice_servers,
    }
    provider = Mock()
    provider.hass.connected = connected
    provider.hass.version = version
    provider.hass.send_command = AsyncMock(side_effect=lambda command: responses[command])
    return provider


TURN_SERVERS = [{"urls": "turn:turn.example.com:3478", "username": "u", "credential": "c"}]


class TestHaCloudStatus:
    """The HA Link check decides between optimized (TURN) and basic remote access."""

    @pytest.mark.parametrize(
        ("provider_kwargs", "expected"),
        [
            (None, (False, None)),
            ({"connected": False}, (False, None)),
            ({"cloud_status": {"logged_in": True}}, (False, None)),
            ({"cloud_status": {"active_subscription": True}}, (False, None)),
            ({"ice_servers": TURN_SERVERS, "version": "2025.12.0b5"}, (False, None)),
            ({"ice_servers": []}, (False, None)),
            ({"ice_servers": TURN_SERVERS}, (True, TURN_SERVERS)),
            ({"ice_servers": TURN_SERVERS, "version": "2025.12.0b6"}, (True, TURN_SERVERS)),
        ],
        ids=[
            "no_hass",
            "not_connected",
            "no_subscription",
            "not_logged_in",
            "ha_too_old",
            "no_ice_servers",
            "cloud",
            "oldest_supported_ha",
        ],
    )
    async def test_status(
        self,
        provider_kwargs: dict[str, Any] | None,
        expected: tuple[bool, list[dict[str, str]] | None],
    ) -> None:
        """Only a logged in, subscribed HA new enough to hand out TURN servers counts."""
        manager = _create_remote_access_manager()
        provider = None if provider_kwargs is None else _hass_provider(**provider_kwargs)
        cast("Mock", manager.mass).get_provider.return_value = provider

        assert await manager._get_ha_cloud_status() == expected

    async def test_failing_ha_command_counts_as_no_cloud(self) -> None:
        """An error talking to Home Assistant is logged and falls back to basic mode."""
        manager = _create_remote_access_manager()
        provider = _hass_provider()
        provider.hass.send_command = AsyncMock(side_effect=RuntimeError("connection lost"))
        cast("Mock", manager.mass).get_provider.return_value = provider

        assert await manager._get_ha_cloud_status() == (False, None)
        cast("Mock", manager.logger).exception.assert_called_once()

    @pytest.mark.parametrize("cloud", [True, False], ids=["cloud", "no_cloud"])
    async def test_ice_servers(self, cloud: bool) -> None:
        """HA Link TURN servers are handed out when available, public STUN servers otherwise."""
        manager = _create_remote_access_manager()
        cast("Mock", manager.mass).get_provider.return_value = (
            _hass_provider(ice_servers=TURN_SERVERS) if cloud else None
        )

        ice_servers = await manager.get_ice_servers()

        if cloud:
            assert ice_servers == TURN_SERVERS
        else:
            assert ice_servers
            assert all(server["urls"].startswith("stun:") for server in ice_servers)


async def _set_up_manager(
    enabled: bool,
) -> tuple[RemoteAccessManager, dict[str, Any], dict[str, Mock]]:
    """
    Run setup of a manager with the given stored setting.

    :param enabled: The stored remote access setting.
    :returns: The manager, its registered command handlers and the unregister callback of each.
    """
    manager = _create_remote_access_manager()
    mass = cast("Mock", manager.mass)
    mass.config.get.return_value = enabled
    commands: dict[str, Any] = {}
    unregister: dict[str, Mock] = {}

    def register(command: str, handler: Any, **_kwargs: Any) -> Mock:
        commands[command] = handler
        unregister[command] = Mock()
        return unregister[command]

    mass.register_api_command.side_effect = register
    with patch(
        "music_assistant.controllers.webserver.remote_access.get_or_create_remote_id",
        return_value="TEST-REMOTE-ID",
    ):
        await manager.setup()
    return manager, commands, unregister


class TestRemoteAccessManagerLifecycle:
    """Setup, the API commands and the gateway start conditions of the manager."""

    @pytest.mark.parametrize("enabled", [True, False])
    async def test_setup_starts_the_gateway_only_when_enabled(self, enabled: bool) -> None:
        """Setup schedules a gateway start only when remote access is turned on."""
        manager, _, _ = await _set_up_manager(enabled)

        assert manager.is_enabled is enabled
        assert manager.remote_id == "TEST-REMOTE-ID"
        assert cast("Mock", manager.mass).call_later.called is enabled

    async def test_info_reports_the_state(self) -> None:
        """The info command reports the current state and Remote ID."""
        manager, commands, _ = await _set_up_manager(enabled=True)
        manager.gateway = Mock(is_running=True, is_connected=False)

        info = await commands["remote_access/info"]()

        assert info == RemoteAccessInfo(
            enabled=True,
            running=True,
            connected=False,
            remote_id="TEST-REMOTE-ID",
            using_ha_cloud=False,
            signaling_url="wss://signaling.music-assistant.io/ws",
        )

    async def test_configure_turns_remote_access_on_and_off(self) -> None:
        """Turning remote access on starts the gateway and stores it, turning it off stops it."""
        manager, commands, _ = await _set_up_manager(enabled=False)
        mass = cast("Mock", manager.mass)
        with (
            patch.object(manager, "_start_gateway", new=AsyncMock()) as start_gateway,
            patch.object(manager, "stop", new=AsyncMock()) as stop,
        ):
            info = await commands["remote_access/configure"](enabled=True)
            assert info.enabled is True
            start_gateway.assert_awaited_once()
            mass.config.set.assert_called_with(f"{CONF_CORE}/{CONF_KEY_MAIN}/{CONF_ENABLED}", True)
            mass.signal_event.assert_called_once()

            await commands["remote_access/configure"](enabled=False)
            stop.assert_awaited_once()
            assert mass.signal_event.call_count == 2

    async def test_configure_without_a_change_sends_no_event(self) -> None:
        """Turning remote access off while it is off does not announce a change."""
        manager, commands, _ = await _set_up_manager(enabled=False)

        with patch.object(manager, "stop", new=AsyncMock()):
            await commands["remote_access/configure"](enabled=False)

        cast("Mock", manager.mass).signal_event.assert_not_called()

    async def test_close_stops_and_unregisters(self) -> None:
        """Closing turns remote access off, stops the gateway and removes the commands."""
        manager, _, unregister = await _set_up_manager(enabled=True)

        with patch.object(manager, "stop", new=AsyncMock()) as stop:
            await manager.close()

        assert manager.is_enabled is False
        stop.assert_awaited_once()
        assert set(unregister) == {"remote_access/info", "remote_access/configure"}
        for unregister_command in unregister.values():
            unregister_command.assert_called_once()

    async def test_disabled_manager_starts_no_gateway(self) -> None:
        """A start request while remote access is off starts nothing."""
        manager = _create_remote_access_manager()
        manager._enabled = False

        with patch(f"{_GATEWAY_MODULE}.WebRTCGateway") as gateway_class:
            await manager._start_gateway_locked()

        gateway_class.assert_not_called()

    async def test_restart_with_a_new_mode_replaces_the_gateway(self) -> None:
        """A restart after HA Link came or went replaces the running gateway."""
        manager = _create_remote_access_manager()
        gateway = Mock(is_running=True)
        manager.gateway = gateway

        with (
            patch.object(
                manager, "_get_ha_cloud_status", new=AsyncMock(return_value=(True, TURN_SERVERS))
            ),
            patch.object(manager, "_stop_gateway_locked", new=AsyncMock()) as stop_gateway,
            patch.object(manager, "_start_gateway_locked", new=AsyncMock()) as start_gateway,
        ):
            await manager._restart_gateway()

        stop_gateway.assert_awaited_once()
        start_gateway.assert_awaited_once()

    async def test_restart_without_a_gateway_starts_one(self, cert_pems: tuple[str, str]) -> None:
        """The scheduled start at boot, with no gateway yet, starts one."""
        manager = _create_remote_access_manager()
        manager._remote_id = "TEST-REMOTE-ID"
        cast("Mock", manager.webserver).internal_base_url = "http://127.0.0.1:8095"

        with (
            patch(
                "music_assistant.controllers.webserver.remote_access"
                ".get_or_create_webrtc_certificate_pems",
                return_value=cert_pems,
            ),
            patch.object(
                manager, "_get_ha_cloud_status", new=AsyncMock(return_value=(False, None))
            ),
            patch.object(WebRTCGateway, "start", new=AsyncMock()) as start,
        ):
            await manager._restart_gateway()

        start.assert_awaited_once()
        assert isinstance(manager.gateway, WebRTCGateway)

    async def test_no_gateway_when_turned_off_during_the_cloud_check(self) -> None:
        """Remote access turned off while the HA Link status is fetched starts no gateway."""
        manager = _create_remote_access_manager()
        cast("Mock", manager.webserver).internal_base_url = "http://127.0.0.1:8095"

        async def turn_off_during_check() -> tuple[bool, None]:
            manager._enabled = False
            return False, None

        with (
            patch(
                "music_assistant.controllers.webserver.remote_access"
                ".get_or_create_webrtc_certificate_pems",
                return_value=("cert", "key"),
            ),
            patch.object(
                manager, "_get_ha_cloud_status", new=AsyncMock(side_effect=turn_off_during_check)
            ),
            patch(f"{_GATEWAY_MODULE}.WebRTCGateway") as gateway_class,
        ):
            await manager._start_gateway_locked()

        gateway_class.assert_not_called()
        assert manager.gateway is None

    async def test_gateway_that_fails_to_start_is_stopped(self, cert_pems: tuple[str, str]) -> None:
        """A gateway whose start fails is stopped again and not kept."""
        manager = _create_remote_access_manager()
        manager._remote_id = "TEST-REMOTE-ID"
        cast("Mock", manager.webserver).internal_base_url = "http://127.0.0.1:8095"

        with (
            patch(
                "music_assistant.controllers.webserver.remote_access"
                ".get_or_create_webrtc_certificate_pems",
                return_value=cert_pems,
            ),
            patch.object(
                manager, "_get_ha_cloud_status", new=AsyncMock(return_value=(False, None))
            ),
            patch.object(WebRTCGateway, "start", new=AsyncMock(side_effect=OSError("no lib"))),
            patch.object(WebRTCGateway, "stop", new=AsyncMock()) as stop,
            pytest.raises(OSError, match="no lib"),
        ):
            await manager._start_gateway_locked()

        stop.assert_awaited_once()

    async def test_gateway_is_dropped_when_turned_off_while_starting(
        self, cert_pems: tuple[str, str]
    ) -> None:
        """A gateway that finished starting after remote access was turned off is stopped."""
        manager = _create_remote_access_manager()
        manager._remote_id = "TEST-REMOTE-ID"
        cast("Mock", manager.webserver).internal_base_url = "http://127.0.0.1:8095"

        async def turn_off_while_starting() -> None:
            manager._enabled = False

        with (
            patch(
                "music_assistant.controllers.webserver.remote_access"
                ".get_or_create_webrtc_certificate_pems",
                return_value=cert_pems,
            ),
            patch.object(
                manager, "_get_ha_cloud_status", new=AsyncMock(return_value=(False, None))
            ),
            patch.object(
                WebRTCGateway, "start", new=AsyncMock(side_effect=turn_off_while_starting)
            ),
            patch.object(WebRTCGateway, "stop", new=AsyncMock()) as stop,
        ):
            await manager._start_gateway_locked()

        stop.assert_awaited_once()
        assert manager.gateway is None

    @pytest.mark.parametrize(
        ("session_id", "connected_from", "expected"),
        [
            ("session-1", ("127.0.0.1", 50001), True),
            ("session-1", ("::1", 50001, 0, 0), False),
            ("session-2", ("127.0.0.1", 50002), True),
            ("session-2", ("127.0.0.1", 50001), False),
            ("session-3", ("127.0.0.1", 50001), False),
            ("session-4", ("127.0.0.1", 50001), False),
            ("session-5", ("127.0.0.1", 50001), False),
            ("session-1", ("192.168.1.50", 50001), False),
            ("session-1", None, False),
            (None, ("127.0.0.1", 50001), False),
        ],
        ids=[
            "gateway",
            "other_address_family",
            "gateway_of_another_session",
            "connection_of_another_session",
            "connection_not_open",
            "connection_closed",
            "unknown_session",
            "other_host",
            "no_address",
            "no_session",
        ],
    )
    def test_gateway_connection_is_recognized(
        self, session_id: str | None, connected_from: tuple[Any, ...] | None, expected: bool
    ) -> None:
        """Only the connection the gateway opened for a live session is the gateway's."""
        manager = _create_remote_access_manager()
        manager.gateway = Mock(
            sessions={
                "session-1": Mock(local_ws=_dialed_ws(("127.0.0.1", 50001))),
                "session-2": Mock(local_ws=_dialed_ws(("127.0.0.1", 50002))),
                "session-3": Mock(local_ws=None),
                "session-4": Mock(local_ws=_dialed_ws(None)),
            }
        )

        assert manager.is_gateway_connection(session_id, connected_from) is expected


def _dialed_ws(dialed_from: tuple[Any, ...] | None) -> Mock:
    """
    Return a stub of a websocket connection dialed from the given socket address.

    :param dialed_from: The local socket address of the connection, None once it is closed.
    """
    dialed_ws = Mock()
    dialed_ws.get_extra_info.side_effect = {"sockname": dialed_from}.get
    return dialed_ws


def _gateway(cert_pems: tuple[str, str], **kwargs: Any) -> WebRTCGateway:
    """Build a gateway with the given options on a mocked http session."""
    cert_pem, key_pem = cert_pems
    kwargs.setdefault("http_session", Mock())
    return WebRTCGateway(remote_id="TEST-REMOTE-ID", cert_pem=cert_pem, key_pem=key_pem, **kwargs)


def _ws_message(msg_type: aiohttp.WSMsgType, data: Any = None) -> aiohttp.WSMessage:
    """Build a received WebSocket frame."""
    return aiohttp.WSMessage(msg_type, data, None)


class TestSignalingConnection:
    """The gateway's connection to the signaling server and how it ends."""

    async def test_registers_and_reconnects_after_a_lost_connection(
        self, cert_pems: tuple[str, str]
    ) -> None:
        """The gateway registers its Remote ID and ICE servers, and asks to reconnect when cut off."""
        signaling = _FakeSignalingWS([_ws_message(aiohttp.WSMsgType.CLOSED)])
        http_session = Mock()
        http_session.ws_connect = AsyncMock(return_value=signaling)
        gateway = _gateway(cert_pems, http_session=http_session)
        gateway._running = True

        assert await gateway._connect_to_signaling() is True

        assert signaling.sent == [
            {
                "type": "register-server",
                "remoteId": "TEST-REMOTE-ID",
                "iceServers": gateway.ice_servers,
            }
        ]

    async def test_replaced_connection_does_not_reconnect(self, cert_pems: tuple[str, str]) -> None:
        """A connection the server replaced with a newer one from this server stops the run loop."""
        signaling = _FakeSignalingWS(
            [_ws_message(aiohttp.WSMsgType.CLOSE, WebRTCGateway.CLOSE_CODE_REPLACED)]
        )
        http_session = Mock()
        http_session.ws_connect = AsyncMock(return_value=signaling)
        gateway = _gateway(cert_pems, http_session=http_session)
        gateway._running = True
        # a run loop that does reconnect is stopped at its first wait instead of spinning
        sleep = AsyncMock(side_effect=lambda _: setattr(gateway, "_running", False))

        with patch(f"{_GATEWAY_MODULE}.asyncio.sleep", sleep):
            await gateway._run()

        sleep.assert_not_awaited()
        assert gateway.is_running is False

    @pytest.mark.parametrize(
        "error", [TimeoutError(), aiohttp.ClientConnectionError("refused"), RuntimeError("bug")]
    )
    async def test_failed_connect_is_retried(
        self, cert_pems: tuple[str, str], error: Exception
    ) -> None:
        """A connection that cannot be made asks to be retried and leaves no state behind."""
        http_session = Mock()
        http_session.ws_connect = AsyncMock(side_effect=error)
        gateway = _gateway(cert_pems, http_session=http_session)
        gateway._running = True

        assert await gateway._connect_to_signaling() is True
        assert gateway._connecting is False

    async def test_connection_made_after_stop_is_closed(self, cert_pems: tuple[str, str]) -> None:
        """A connection that completes after the gateway stopped is closed without registering."""
        signaling = _FakeSignalingWS([])
        http_session = Mock()
        http_session.ws_connect = AsyncMock(return_value=signaling)
        gateway = _gateway(cert_pems, http_session=http_session)
        gateway._running = False

        assert await gateway._connect_to_signaling() is False
        assert signaling.closed
        assert not signaling.sent

    async def test_message_loop_survives_odd_frames(self, cert_pems: tuple[str, str]) -> None:
        """Pings, pongs, unknown frames and a message that fails to handle do not end the loop."""
        gateway = _gateway(cert_pems)
        signaling = _FakeSignalingWS(
            [
                _ws_message(aiohttp.WSMsgType.PING),
                _ws_message(aiohttp.WSMsgType.PONG),
                _ws_message(aiohttp.WSMsgType.BINARY, b"\x00"),
                _ws_message(aiohttp.WSMsgType.TEXT, "not json"),
                _ws_message(aiohttp.WSMsgType.TEXT, json.dumps({"type": "registered"})),
                _ws_message(aiohttp.WSMsgType.CLOSED),
            ]
        )

        close_code = await gateway._signaling_message_loop(
            cast("aiohttp.ClientWebSocketResponse", signaling)
        )

        assert close_code is None
        # the frames after the bad ones were still handled
        assert gateway.is_connected is True

    @pytest.mark.parametrize("msg_type", [aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR])
    async def test_message_loop_ends_on_closing_or_error(
        self, cert_pems: tuple[str, str], msg_type: aiohttp.WSMsgType
    ) -> None:
        """Our own close in progress, or a broken socket, ends the loop without a close code."""
        gateway = _gateway(cert_pems)
        unread = _ws_message(aiohttp.WSMsgType.TEXT, "never read")
        signaling = _FakeSignalingWS([_ws_message(msg_type), unread])

        close_code = await gateway._signaling_message_loop(
            cast("aiohttp.ClientWebSocketResponse", signaling)
        )

        assert close_code is None
        assert await signaling.receive() is unread

    async def test_stop_closes_sessions_and_the_signaling_connection(
        self, cert_pems: tuple[str, str]
    ) -> None:
        """Stopping closes every session, the signaling connection and the run loop."""
        gateway = _gateway(cert_pems)
        signaling = _FakeSignalingWS([])
        gateway._signaling_ws = cast("aiohttp.ClientWebSocketResponse", signaling)
        _register_bridge_session(gateway, "session-1", _FakeBidiChannel())
        gateway._run_task = asyncio.create_task(asyncio.sleep(3600))
        gateway._running = True

        await gateway.stop()

        assert not gateway.sessions
        assert signaling.closed
        assert gateway._run_task.cancelled()
        assert gateway._signaling_ws is None


class TestSignalingMessages:
    """How the gateway answers the messages the signaling server relays."""

    @pytest.mark.parametrize(
        "callback",
        [AsyncMock(side_effect=RuntimeError("cloud down")), AsyncMock(return_value=[])],
        ids=["failing", "empty"],
    )
    async def test_cached_ice_servers_when_fresh_ones_fail(
        self, cert_pems: tuple[str, str], callback: AsyncMock
    ) -> None:
        """When fresh ICE servers cannot be had, the ones from registration are used."""
        gateway = _gateway(cert_pems, ice_servers=TURN_SERVERS, ice_servers_callback=callback)

        assert await gateway._get_fresh_ice_servers() == TURN_SERVERS

    @pytest.mark.parametrize(
        "message",
        [
            {"type": "ping"},
            {"type": "client-connected"},
            {"type": "offer", "sessionId": "session-1", "data": None},
            {"type": "offer", "sessionId": "session-1", "data": {"type": "offer"}},
            {"type": "ice-candidate", "sessionId": "session-1", "data": None},
            {"type": "error", "message": "Unknown remote id"},
        ],
        ids=[
            "ping",
            "no_session_id",
            "offer_without_data",
            "offer_without_sdp",
            "candidate_without_data",
            "error",
        ],
    )
    async def test_incomplete_messages_are_ignored(
        self, cert_pems: tuple[str, str], message: dict[str, Any]
    ) -> None:
        """Keepalives, errors and messages missing their session or data change nothing."""
        gateway = _gateway(cert_pems)
        signaling = _FakeSignaling()
        gateway._signaling_ws = cast("aiohttp.ClientWebSocketResponse", signaling)
        pc = Mock(closed=False)
        pc.set_remote_description = AsyncMock()
        pc.add_remote_candidate = AsyncMock()
        session = WebRTCSession(session_id="session-1", pc=pc)
        gateway.sessions["session-1"] = session

        with patch.object(gateway, "_create_session", new=AsyncMock()) as create_session:
            await gateway._handle_signaling_message(message)

        create_session.assert_not_awaited()
        pc.set_remote_description.assert_not_awaited()
        pc.add_remote_candidate.assert_not_awaited()
        assert not signaling.messages
        assert gateway.sessions == {"session-1": session}

    async def test_offer_that_fails_closes_the_session(self, cert_pems: tuple[str, str]) -> None:
        """An offer the connection cannot take ends the session."""
        gateway = _gateway(cert_pems)
        gateway._signaling_ws = cast("aiohttp.ClientWebSocketResponse", _FakeSignaling())
        pc = Mock(closed=False)
        pc.set_remote_description = AsyncMock(side_effect=RTCError("bad sdp"))
        pc.aclose = AsyncMock()
        gateway.sessions["session-1"] = WebRTCSession(session_id="session-1", pc=pc)

        await gateway._handle_offer("session-1", {"sdp": "v=0", "type": "offer"})

        assert "session-1" not in gateway.sessions
        pc.aclose.assert_awaited_once()

    async def test_offer_for_a_session_closed_meanwhile_is_not_answered(
        self, cert_pems: tuple[str, str]
    ) -> None:
        """An offer whose session closed while it was being taken gets no answer."""
        gateway = _gateway(cert_pems)
        signaling = _FakeSignaling()
        gateway._signaling_ws = cast("aiohttp.ClientWebSocketResponse", signaling)
        pc = Mock(closed=False)

        async def close_meanwhile(*_args: Any) -> None:
            gateway.sessions.pop("session-1")

        pc.set_remote_description = AsyncMock(side_effect=close_meanwhile)
        pc.set_local_description = AsyncMock()
        gateway.sessions["session-1"] = WebRTCSession(session_id="session-1", pc=pc)

        await gateway._handle_offer("session-1", {"sdp": "v=0", "type": "offer"})

        pc.set_local_description.assert_not_awaited()
        assert not signaling.messages

    @pytest.mark.parametrize(
        ("candidate", "expected_mid"),
        [
            ({"candidate": "candidate:1 1 UDP 1 192.168.1.10 5000 typ host", "sdpMid": "0"}, "0"),
            ({"candidate": "candidate:1 1 UDP 1 192.168.1.10 5000 typ host"}, ""),
        ],
        ids=["with_mid", "without_mid"],
    )
    async def test_remote_candidate_is_added(
        self, cert_pems: tuple[str, str], candidate: dict[str, Any], expected_mid: str
    ) -> None:
        """A client's ICE candidate is handed to its connection as is."""
        gateway = _gateway(cert_pems)
        pc = Mock(closed=False)
        pc.add_remote_candidate = AsyncMock()
        gateway.sessions["session-1"] = WebRTCSession(session_id="session-1", pc=pc)

        await gateway._handle_signaling_message(
            {"type": "ice-candidate", "sessionId": "session-1", "data": candidate}
        )

        pc.add_remote_candidate.assert_awaited_once_with(candidate["candidate"], expected_mid)

    @pytest.mark.parametrize(
        ("closed", "candidate"),
        [(True, {"candidate": "candidate:1"}), (False, {"sdpMid": "0"})],
        ids=["closed_connection", "empty_candidate"],
    )
    async def test_remote_candidate_is_skipped(
        self, cert_pems: tuple[str, str], closed: bool, candidate: dict[str, Any]
    ) -> None:
        """A candidate for a closed connection, or without a candidate line, is skipped."""
        gateway = _gateway(cert_pems)
        pc = Mock(closed=closed)
        pc.add_remote_candidate = AsyncMock()
        gateway.sessions["session-1"] = WebRTCSession(session_id="session-1", pc=pc)

        await gateway._handle_ice_candidate("session-1", candidate)

        pc.add_remote_candidate.assert_not_awaited()

    async def test_remote_candidate_that_fails_keeps_the_session(
        self, cert_pems: tuple[str, str]
    ) -> None:
        """A candidate the connection rejects is logged and the session stays up."""
        gateway = _gateway(cert_pems)
        pc = Mock(closed=False)
        pc.add_remote_candidate = AsyncMock(side_effect=RTCError("bad candidate"))
        gateway.sessions["session-1"] = WebRTCSession(session_id="session-1", pc=pc)

        await gateway._handle_ice_candidate("session-1", {"candidate": "candidate:1"})

        assert "session-1" in gateway.sessions
