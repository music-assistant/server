"""
Remote Access subcomponent for the Webserver Controller.

This module manages WebRTC-based remote access to Music Assistant instances.
It connects to a signaling server and handles incoming WebRTC connections,
bridging them to the local WebSocket API.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from awesomeversion import AwesomeVersion
from mashumaro import DataClassDictMixin
from music_assistant_models.auth import Scope
from music_assistant_models.enums import EventType

from music_assistant.constants import CONF_CORE
from music_assistant.helpers.webrtc_certificate import (
    get_or_create_remote_id,
    get_or_create_webrtc_certificate_pems,
)

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from aiohttp import ClientWebSocketResponse
    from music_assistant_models.event import MassEvent

    from music_assistant.controllers.webserver import WebserverController
    from music_assistant.controllers.webserver.remote_access.gateway import WebRTCGateway
    from music_assistant.providers.hass import HomeAssistantProvider

# Signaling server URL
SIGNALING_SERVER_URL = "wss://signaling.music-assistant.io/ws"

CHANNEL_API = "ma-api"
CHANNEL_SENDSPIN = "sendspin"
CHANNEL_HTTP_PROXY = "http_proxy"
RESERVED_CHANNEL_LABELS = frozenset({CHANNEL_API, CHANNEL_SENDSPIN, CHANNEL_HTTP_PROXY})

CONF_KEY_MAIN = "remote_access"
CONF_ENABLED = "enabled"

TASK_ID_START_GATEWAY = "remote_access_start_gateway"
STARTUP_DELAY = 5


@dataclass
class RemoteAccessInfo(DataClassDictMixin):
    """Remote Access information dataclass."""

    enabled: bool
    running: bool
    connected: bool
    remote_id: str
    using_ha_cloud: bool
    signaling_url: str


class RemoteAccessManager:
    """Manages WebRTC-based remote access for the webserver."""

    def __init__(self, webserver: WebserverController) -> None:
        """Initialize the remote access manager."""
        self.webserver = webserver
        self.mass = webserver.mass
        self.logger = webserver.logger.getChild("remote_access")
        self.gateway: WebRTCGateway | None = None
        self._gateway_lock = asyncio.Lock()
        self._remote_id: str
        self._cert_pem: str
        self._key_pem: str
        self._enabled: bool = False
        self._using_ha_cloud: bool = False
        self._target_using_ha_cloud: bool = False
        self._on_unload_callbacks: list[Callable[[], None]] = []

    async def setup(self) -> None:
        """Initialize the remote access manager."""
        # derive the Remote ID without importing aiolibdatachannel, so a disabled instance
        # never spins up the native lib's thread pool while remote_access/info still works
        self._remote_id = get_or_create_remote_id(self.mass.storage_path)

        enabled_value = self.mass.config.get(f"{CONF_CORE}/{CONF_KEY_MAIN}/{CONF_ENABLED}", False)
        self._enabled = bool(enabled_value)
        self._register_api_commands()
        self.mass.subscribe(self._on_providers_updated, EventType.PROVIDERS_UPDATED)
        if self._enabled:
            self._schedule_start()

    async def close(self) -> None:
        """Cleanup on exit."""
        self._enabled = False
        await self.stop()
        for unload_cb in self._on_unload_callbacks:
            unload_cb()

    async def stop(self) -> None:
        """Stop the remote access gateway."""
        self.mass.cancel_timer(TASK_ID_START_GATEWAY)
        self.mass.cancel_task(TASK_ID_START_GATEWAY)
        async with self._gateway_lock:
            await self._stop_gateway_locked()

    async def get_ice_servers(self) -> list[dict[str, str]]:
        """
        Get ICE servers for WebRTC connections.

        Returns HA Link TURN servers if available, otherwise returns public STUN servers.
        This method can be called regardless of whether remote access is enabled.

        :return: List of ICE server configurations.
        """
        # Default public STUN servers
        default_ice_servers: list[dict[str, str]] = [
            {"urls": "stun:stun.l.google.com:19302"},
            {"urls": "stun:stun.cloudflare.com:3478"},
            {"urls": "stun:stun.home-assistant.io:3478"},
        ]

        # Try to get HA Link ICE servers
        _, ice_servers = await self._get_ha_cloud_status()
        if ice_servers:
            return ice_servers

        return default_ice_servers

    @property
    def is_enabled(self) -> bool:
        """Return whether WebRTC remote access is enabled."""
        return self._enabled

    @property
    def is_running(self) -> bool:
        """Return whether the gateway is running."""
        return self.gateway is not None and self.gateway.is_running

    @property
    def is_connected(self) -> bool:
        """Return whether the gateway is connected to the signaling server."""
        return self.gateway is not None and self.gateway.is_connected

    @property
    def remote_id(self) -> str:
        """Return the current Remote ID."""
        return self._remote_id

    def is_gateway_connection(
        self, webrtc_session_id: str | None, connected_from: tuple[Any, ...] | None
    ) -> bool:
        """
        Return whether a websocket connection is the one the gateway opened for a live session.

        :param webrtc_session_id: The WebRTC session id the connection claims to belong to.
        :param connected_from: The socket address the connection came from.
        """
        if self.gateway is None or not webrtc_session_id or connected_from is None:
            return False
        session = self.gateway.sessions.get(webrtc_session_id)
        if session is None or session.local_ws is None:
            return False
        # the gateway's own connection never leaves this host, so the server sees it come from
        # the socket address the gateway dialed from (the first two fields: host and port)
        dialed_from = session.local_ws.get_extra_info("sockname")
        return dialed_from is not None and dialed_from[:2] == connected_from[:2]

    def _schedule_start(self) -> None:
        """Schedule a debounced gateway restart."""
        self.mass.cancel_timer(TASK_ID_START_GATEWAY)
        self.logger.debug("Scheduling remote access gateway start in %s seconds", STARTUP_DELAY)
        self.mass.call_later(
            STARTUP_DELAY,
            self._restart_gateway,
            task_id=TASK_ID_START_GATEWAY,
        )

    def _can_start_gateway(self) -> bool:
        """Return whether remote access currently allows a gateway start."""
        return self._enabled

    async def _start_gateway(self) -> None:
        """Start the remote access gateway if it is not already running."""
        self.mass.cancel_timer(TASK_ID_START_GATEWAY)
        async with self._gateway_lock:
            if self.is_running:
                self.logger.debug("Remote access gateway is already running")
                return
            await self._start_gateway_locked()

    async def _restart_gateway(self) -> None:
        """Replace the remote access gateway with a freshly configured instance."""
        async with self._gateway_lock:
            if self.is_running:
                ha_cloud_available, ice_servers = await self._get_ha_cloud_status()
                self._target_using_ha_cloud = bool(ha_cloud_available and ice_servers)
                if self._target_using_ha_cloud == self._using_ha_cloud:
                    self.logger.debug("Remote access mode settled before restart")
                    return
            await self._stop_gateway_locked()
            await self._start_gateway_locked()

    async def _start_gateway_locked(self) -> None:
        """Start the remote access gateway while holding the lifecycle lock."""
        if not self._can_start_gateway():
            self.logger.debug("Remote access disabled, skipping start")
            return

        if self.gateway is not None:
            await self._stop_gateway_locked()

        # imported here so the native WebRTC lib (and its thread pool) is only loaded
        # when remote access is actually enabled, never at idle
        from music_assistant.controllers.webserver.remote_access.gateway import (  # noqa: PLC0415
            WebRTCGateway,
        )

        self._cert_pem, self._key_pem = get_or_create_webrtc_certificate_pems(
            self.mass.storage_path
        )

        # resolved once, at gateway start: this follows the webserver's bind address, which
        # can only change through a reload of the webserver - and that restarts this gateway
        local_ws_url = self.webserver.internal_base_url.replace("http", "ws", 1) + "/ws"

        ha_cloud_available, ice_servers = await self._get_ha_cloud_status()
        using_ha_cloud = bool(ha_cloud_available and ice_servers)
        self._target_using_ha_cloud = using_ha_cloud
        if not self._can_start_gateway():
            self.logger.debug("Remote access disabled while preparing gateway")
            return

        mode = "optimized" if using_ha_cloud else "basic"
        self.logger.info("Starting remote access in %s mode", mode)

        gateway = WebRTCGateway(
            http_session=self.mass.http_session,
            remote_id=self._remote_id,
            cert_pem=self._cert_pem,
            key_pem=self._key_pem,
            signaling_url=SIGNALING_SERVER_URL,
            local_ws_url=local_ws_url,
            sendspin_url_callback=self.webserver.internal_sendspin_url_for_webrtc_session,
            ice_servers=ice_servers,
            # Pass callback to get fresh ICE servers for each client connection
            # This ensures TURN credentials are always valid
            ice_servers_callback=self.get_ice_servers if ha_cloud_available else None,
            # Pass callback to bind the player on a session's Sendspin channel to its API channel
            sendspin_forwarding_callback=self._forwarded_sendspin_connection,
            websocket_route_callback=self.webserver.get_webrtc_channel_route,
        )

        try:
            await gateway.start()
        except BaseException:
            await gateway.stop()
            raise
        if not self._can_start_gateway():
            await gateway.stop()
            return
        self.gateway = gateway
        self._using_ha_cloud = using_ha_cloud

    async def _stop_gateway_locked(self) -> None:
        """Stop the remote access gateway while holding the lifecycle lock."""
        if self.gateway is None:
            return
        gateway = self.gateway
        await gateway.stop()
        self.gateway = None

    def _forwarded_sendspin_connection(
        self, session_id: str, forwarded_ws: ClientWebSocketResponse
    ) -> AbstractContextManager[None]:
        """Return what to hold while a session's Sendspin channel is forwarded over forwarded_ws."""
        return self.webserver.forwarded_sendspin_connection(
            forwarded_ws, lambda client: client.webrtc_session_id == session_id
        )

    async def _on_providers_updated(self, event: MassEvent) -> None:
        """
        Handle providers updated event to detect HA Link status changes.

        :param event: The providers updated event.
        """
        if not self._enabled:
            return

        # Check if HA Link status changed
        ha_cloud_available, ice_servers = await self._get_ha_cloud_status()
        new_using_ha_cloud = bool(ha_cloud_available and ice_servers)

        if new_using_ha_cloud != self._target_using_ha_cloud:
            self._target_using_ha_cloud = new_using_ha_cloud
            self.logger.info("HA Link status changed, restarting remote access")
            self._schedule_start()

    async def _get_ha_cloud_status(self) -> tuple[bool, list[dict[str, str]] | None]:
        """
        Get Home Assistant Link status and ICE servers.

        :return: Tuple of (ha_cloud_available, ice_servers).
        """
        ha_provider = cast("HomeAssistantProvider | None", self.mass.get_provider("hass"))
        if not ha_provider:
            return False, None
        try:
            hass_client = ha_provider.hass
            if not hass_client or not hass_client.connected:
                return False, None

            result = await hass_client.send_command("cloud/status")
            logged_in = result.get("logged_in", False)
            active_subscription = result.get("active_subscription", False)
            if not (logged_in and active_subscription):
                return False, None
            # HA Link is available, get ICE servers
            # The cloud/webrtc/ice_servers command was added in HA 2025.12.0b6
            if AwesomeVersion(hass_client.version) >= AwesomeVersion("2025.12.0b6"):
                if ice_servers := await hass_client.send_command("cloud/webrtc/ice_servers"):
                    return True, ice_servers
            else:
                self.logger.debug(
                    "HA version %s not supported for optimized WebRTC mode "
                    "(requires 2025.12.0b6 or later)",
                    hass_client.version,
                )
            self.logger.debug("HA Link available but no ICE servers returned")
        except Exception:
            self.logger.exception("Error getting HA Link status")
        return False, None

    def _register_api_commands(self) -> None:
        """Register API commands for remote access."""

        async def get_remote_access_info() -> RemoteAccessInfo:
            """Get remote access information."""
            return RemoteAccessInfo(
                enabled=self.is_enabled,
                running=self.is_running,
                connected=self.is_connected,
                remote_id=self._remote_id,
                using_ha_cloud=self._using_ha_cloud,
                signaling_url=SIGNALING_SERVER_URL,
            )

        async def configure_remote_access(enabled: bool) -> RemoteAccessInfo:
            """
            Configure remote access settings.

            :param enabled: Enable or disable remote access.
            """
            changed = self._enabled != enabled
            self._enabled = enabled
            self.mass.config.set(f"{CONF_CORE}/{CONF_KEY_MAIN}/{CONF_ENABLED}", enabled)
            if self._enabled and not self.is_running:
                await self._start_gateway()
            elif not self._enabled:
                await self.stop()
            if changed:
                self.mass.signal_event(
                    EventType.CORE_STATE_UPDATED, data=self.mass.get_server_info()
                )
            return await get_remote_access_info()

        self._on_unload_callbacks.append(
            self.mass.register_api_command(
                "remote_access/info", get_remote_access_info, required_scope=Scope.SYSTEM_MANAGE
            )
        )
        self._on_unload_callbacks.append(
            self.mass.register_api_command(
                "remote_access/configure",
                configure_remote_access,
                required_scope=Scope.SYSTEM_MANAGE,
            )
        )
