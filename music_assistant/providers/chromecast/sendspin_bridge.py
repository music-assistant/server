"""
Sendspin Bridge for Chromecast - allows Sendspin to stream to Chromecast devices.

This module enables Chromecast devices to be controlled via the Sendspin protocol.
Unlike the AirPlay bridge, audio is NOT streamed through this bridge. Instead,
the bridge launches the Sendspin Cast Receiver app on the Chromecast, which has
a built-in JS Sendspin client that connects directly to the server via WebSocket.

The bridge:
1. Registers Chromecast protocols as external Sendspin clients (using MAC as client_id)
2. The Sendspin provider creates a SendspinPlayer for this external client
3. That SendspinPlayer rides on the Chromecast protocol (its underlying protocol) and is
   attached to the player of that protocol as one of its outputs
4. When playback is requested, the Cast app is launched and asked for its identity: the
   client id (its own key) and pairing token its JS client connects and pairs with
5. The Sendspin provider binds that key to the external client and pairs the app with the
   token once it connects, and the bridge sends the app the server address
6. The server upgrades the client from bridge role to the JS client's player@v1 role
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from contextlib import suppress
from typing import TYPE_CHECKING, Any, ClassVar, cast

from aiosendspin.models.core import ClientHelloPayload
from aiosendspin.models.core import DeviceInfo as SendspinDeviceInfo
from aiosendspin.models.player import ClientHelloPlayerSupport, SupportedAudioFormat
from aiosendspin.models.types import AudioCodec, GoodbyeReason
from aiosendspin.server import ClientDisconnectedEvent, ClientRemovedEvent
from music_assistant_models.enums import IdentifierType
from music_assistant_models.errors import PlayerCommandFailed
from pychromecast.controllers import BaseController
from pychromecast.controllers.receiver import LAUNCH_CANCELLED
from pychromecast.error import PyChromecastError

from music_assistant.helpers.util import format_ip_for_url, is_valid_mac_address
from music_assistant.providers.chromecast.constants import get_cast_model_static_delay
from music_assistant.providers.sendspin.bridge_manager import SendspinBridgeManagerBase
from music_assistant.providers.sendspin.bridge_role import (
    BRIDGE_BIT_DEPTH,
    BRIDGE_CHANNELS,
    BRIDGE_ROLE_ID,
    BRIDGE_SAMPLE_RATE,
    BridgePlayerRole,
)
from music_assistant.providers.sendspin.constants import CONF_SENDSPIN_STATIC_DELAY
from music_assistant.providers.sendspin.helpers import (
    bridge_client_id_from_mac,
    bridge_client_id_from_uuid,
    holds_bridge_client,
)

from .constants import (
    APP_LAUNCH_TIMEOUT,
    CAST_APP_SYNC_TIMEOUT,
    CAST_STATUS_REFRESH_TIMEOUT,
    CONF_SENDSPIN_UNSUPPORTED,
    SENDSPIN_CAST_APP_ID,
    SENDSPIN_CAST_BLOCKLIST,
    SENDSPIN_CAST_EXPERIMENTAL_NOTE,
    SENDSPIN_CAST_NAMESPACE,
)

if TYPE_CHECKING:
    from aiosendspin.server import (
        ExternalStreamStartRequest,
        SendspinClient,
        SendspinEvent,
        SendspinServer,
    )
    from pychromecast.generated.cast_channel_pb2 import CastMessage

    from music_assistant.models.player import Player
    from music_assistant.models.player_protocol import PlayerProtocol
    from music_assistant.providers.sendspin.provider import SendspinProvider

    from .player import ChromecastPlayer
    from .provider import ChromecastProvider


_CAST_LOG_LEVEL_MAP: dict[str, int] = {
    "error": logging.ERROR,
    "warn": logging.WARNING,
    "info": logging.INFO,
    "debug": logging.DEBUG,
}

_PAIRING_TOKEN_VALUE = re.compile(r"""(['"]pairingToken['"]\s*:\s*['"])[^'"]*""")

# Player state fields the bridge policy of its Cast protocol depends on: its device, its
# other outputs (one of them may carry the Sendspin output of the player) and its
# availability.
_BRIDGE_POLICY_STATE_FIELDS = {
    "available",
    "device_info.identifiers",
    "device_info.manufacturer",
    "device_info.model",
    "output_protocols",
    "type",
}


class PairingTokenLogFilter(logging.Filter):
    """Blank the pairing token the Sendspin Cast app reports in pychromecast's message logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Replace the pairing token in the record's message, and keep the record."""
        message = record.getMessage()
        if "pairingToken" in message:
            record.msg = _PAIRING_TOKEN_VALUE.sub(r"\1<redacted>", message)
            record.args = None
        return True


class SendspinCastController(BaseController):
    """
    Handles messages from the Sendspin Cast receiver app.

    Processes receiver_log messages (forwarded console output) and
    status messages (connection state, errors) from the Cast app.
    """

    def __init__(
        self,
        logger: logging.Logger,
        on_fatal_audio_error: Callable[[], None] | None = None,
        on_cast_connected: Callable[[], None] | None = None,
        on_cast_synced: Callable[[], None] | None = None,
        on_cast_identity: Callable[[str, str], None] | None = None,
    ) -> None:
        """
        Initialize the controller.

        :param logger: Logger to forward Cast receiver messages to.
        :param on_fatal_audio_error: Callback when Cast app reports audio is unsupported.
        :param on_cast_connected: Callback when Cast app reports it connected to Sendspin.
        :param on_cast_synced: Callback for each report that the Cast app's clock is synchronized.
        :param on_cast_identity: Callback with the client id and pairing token the Cast app reports.
        """
        super().__init__(SENDSPIN_CAST_NAMESPACE)
        self._log = logger
        self._on_fatal_audio_error = on_fatal_audio_error
        self._on_cast_connected = on_cast_connected
        self._on_cast_synced = on_cast_synced
        self._on_cast_identity = on_cast_identity

    def receive_message(self, _message: CastMessage, data: dict[str, Any]) -> bool:
        """
        Handle incoming messages on the Sendspin namespace.

        :param _message: The raw Cast protocol message.
        :param data: The parsed JSON payload.
        """
        msg_type = data.get("type")
        if msg_type == "receiver_log":
            return self._handle_receiver_log(data)
        if msg_type == "status":
            return self._handle_status(data)
        if msg_type == "identity":
            return self._handle_identity(data)
        return False

    def _handle_receiver_log(self, data: dict[str, Any]) -> bool:
        """Forward a receiver console log to the Python logger."""
        level = _CAST_LOG_LEVEL_MAP.get(data.get("level", ""), logging.DEBUG)
        self._log.log(level, "[CastApp] %s", data.get("message", ""))
        if stack := data.get("stack"):
            self._log.log(level, "[CastApp] %s", stack)
        return True

    def _handle_identity(self, data: dict[str, Any]) -> bool:
        """Pass on the identity the Cast app reports, which carries its secret pairing token."""
        client_id = data.get("clientId")
        token = data.get("pairingToken")
        if not isinstance(client_id, str) or not isinstance(token, str):
            self._log.warning("[CastApp] Ignoring an incomplete identity report")
        elif self._on_cast_identity:
            self._on_cast_identity(client_id, token)
        # handled even when ignored, so the message (and its token) is never logged as unknown
        return True

    def _handle_status(self, data: dict[str, Any]) -> bool:
        """
        Handle a status message from the Cast receiver.

        Only errors are logged. Non-error statuses are sent every second and would be too noisy.
        """
        state = data.get("state")
        message = data.get("message", "")
        if state == "error":
            self._log.error("[CastApp] Error: %s", message)
            if "Audio output is not supported" in message and self._on_fatal_audio_error:
                self._on_fatal_audio_error()
        elif state == "connected" and self._on_cast_connected:
            self._on_cast_connected()
        elif (data.get("sync") or {}).get("synced") and self._on_cast_synced:
            self._on_cast_synced()
        return True


def get_bridge_client_id(cast_player: ChromecastPlayer) -> str | None:
    """
    Get the Sendspin bridge client ID for a Chromecast player.

    Uses MAC address for physical devices, UUID for groups (which have no MAC).

    :param cast_player: The Chromecast player to bridge.
    :return: The bridge client_id, or None if no valid identifier is available.
    """
    if cast_player.cast_info.is_audio_group:
        return bridge_client_id_from_uuid(str(cast_player.cast_info.uuid))
    cast_mac = cast_player.cast_info.mac_address
    if cast_mac and is_valid_mac_address(cast_mac):
        return bridge_client_id_from_mac(cast_mac)
    device_mac = cast_player.device_info.mac_address
    if device_mac and is_valid_mac_address(device_mac):
        return bridge_client_id_from_mac(device_mac)
    return None


def _identify_message() -> dict[str, Any]:
    """Build the message that asks the Sendspin Cast app for its identity."""
    return {"type": "identify"}


def is_sendspin_cast_blocked(manufacturer: str, model: str) -> bool:
    """
    Check if a device is blocked from the Sendspin Cast bridge.

    :param manufacturer: The device manufacturer name.
    :param model: The device model name.
    """
    for blocked_manufacturer, blocked_model in SENDSPIN_CAST_BLOCKLIST:
        if blocked_manufacturer in (manufacturer, "*") and blocked_model in (model, "*"):
            return True
    return False


def _build_bridge_hello(cast_player: ChromecastPlayer, bridge_client_id: str) -> ClientHelloPayload:
    """Build the Sendspin ClientHelloPayload used to register a Chromecast bridge."""
    return ClientHelloPayload(
        client_id=bridge_client_id,
        name=f"{cast_player.display_name} (Cast)",
        version=1,
        supported_roles=[BRIDGE_ROLE_ID],
        device_info=SendspinDeviceInfo(
            product_name="Chromecast Bridge",
            manufacturer=cast_player.device_info.manufacturer,
        ),
        player_support=ClientHelloPlayerSupport(
            supported_formats=[
                SupportedAudioFormat(
                    codec=AudioCodec.PCM,
                    channels=BRIDGE_CHANNELS,
                    sample_rate=BRIDGE_SAMPLE_RATE,
                    bit_depth=BRIDGE_BIT_DEPTH,
                )
            ],
            buffer_capacity=1_000,
            supported_commands=[],
        ),
    )


async def _apply_fatal_disconnect(client: SendspinClient, logger: logging.Logger) -> None:
    """Tear down playback for a dead Cast client: solo → stop, grouped → ungroup."""
    try:
        if len(client.group.clients) > 1:
            await client.ungroup()
        else:
            await client.group.stop()
    except Exception:
        logger.exception("Failed to tear down dead Cast client %s", client.client_id)


class SendspinChromecastBridge:
    """
    Manages the Sendspin to Chromecast bridge for a single player.

    This class handles:
    1. Registering the Chromecast player as an external Sendspin client
    2. Launching the Sendspin Cast Receiver app when playback is requested
    3. Asking the Cast app for its identity, which the Sendspin provider binds to the
       external client and pairs with
    4. Sending the server URL to the Cast app via custom namespace

    The Cast app's built-in JS client then connects to the Sendspin server under its own
    key, which the server attaches to the external client.
    """

    def __init__(
        self,
        provider: ChromecastProvider,
        cast_player: ChromecastPlayer,
        sendspin_server: SendspinServer,
        bridge_client_id: str,
    ) -> None:
        """
        Initialize the bridge.

        :param provider: The Chromecast provider instance.
        :param cast_player: The Chromecast player to bridge.
        :param sendspin_server: The Sendspin server to register with.
        :param bridge_client_id: The pre-resolved Sendspin client ID for this device.
        """
        self.provider = provider
        self.mass = provider.mass
        self.cast_player = cast_player
        self.sendspin_server = sendspin_server
        self.logger = provider.logger.getChild(f"bridge.{cast_player.protocol_id}")

        self._sendspin_client: SendspinClient | None = None
        self._bridge_client_id: str = bridge_client_id
        self._bridge_role: BridgePlayerRole | None = None
        self._launch_task: asyncio.Task[None] | None = None
        self._log_controller: SendspinCastController | None = None
        self._cast_app_was_active: bool = False
        # asked a running app it did not launch for its identity, and has no answer yet
        self._adopting_running_app: bool = False
        self._cast_app_connected: bool = False
        self._status_refreshes: int = 0
        self._event_unsub: Callable[[], None] | None = None
        self._cast_app_ready: asyncio.Future[None] | None = None

    def reset_cast_app_ready(self) -> asyncio.Future[None]:
        """
        Return a fresh cast-ready future, cancelling any prior pending one.

        If the Sendspin Cast app is running and connected to the Sendspin server,
        return a future that's already resolved so callers don't wait 30s for a
        "connected" status that won't fire again. Otherwise it resolves once the app
        can play what it receives.
        """
        prior = self._cast_app_ready
        if prior is not None and not prior.done():
            prior.cancel()
        fut: asyncio.Future[None] = self.mass.loop.create_future()
        if self.is_cast_app_serving:
            fut.set_result(None)
        else:
            # only a connected report after this reset may skip a launch
            self._cast_app_connected = False
        self._cast_app_ready = fut
        return fut

    def ensure_cast_app_ready(self) -> asyncio.Future[None]:
        """
        Return the current future, creating one only if missing.

        Leaves a resolved future intact so a stream-start fired after a
        successful connect doesn't replace it with a pending one that
        nothing will resolve.
        """
        fut = self._cast_app_ready
        if fut is None:
            fut = self.mass.loop.create_future()
            self._cast_app_ready = fut
        return fut

    @property
    def bridge_client_id(self) -> str:
        """Return the bridge client_id."""
        return self._bridge_client_id

    @property
    def is_registered(self) -> bool:
        """Return whether the bridge is registered with Sendspin."""
        return self._sendspin_client is not None

    @property
    def is_cast_app_active(self) -> bool:
        """Return whether the Sendspin Cast app is active on the device."""
        return self.cast_player.cc.app_id == SENDSPIN_CAST_APP_ID

    @property
    def is_cast_app_serving(self) -> bool:
        """Return whether the Sendspin Cast app runs and is connected and paired to the server."""
        client = self._sendspin_client
        return (
            self.cast_player.available
            and self.is_cast_app_active
            and client is not None
            and client.is_connected
            and client.is_paired
        )

    async def refresh_cast_app_state(self) -> None:
        """
        Ask the device which app runs now, and drop a connection whose app is gone.

        A speaker going into standby (e.g. Raumfeld eco mode) can kill the app without
        a goodbye: the cached Cast status and the Sendspin connection then still say it
        is running, and playback would go to a dead connection instead of launching it.
        When the device does not answer, the cached state is kept.
        """
        if not self.cast_player.available:
            return
        # The refreshed status reaches the app-gone handler before this method resumes,
        # and its teardown (stop or ungroup) would hit the playback about to start, so
        # it is held off while asking and an app found gone is handled here instead.
        self._status_refreshes += 1
        try:
            answered = await self._request_cast_status()
        finally:
            self._status_refreshes -= 1
        if not answered or self.is_cast_app_active:
            if self._cast_app_was_active and not (
                self.cast_player.available and self.is_cast_app_active
            ):
                # gone or disconnected while the device didn't answer: the usual
                # handling applies (a lost connection leaves the cached app id as is)
                self._handle_cast_app_gone(self.cast_player.cc.app_id)
            return
        self._cast_app_was_active = False
        self._cast_app_connected = False
        client = self._sendspin_client
        if client is not None and client.is_connected:
            self.logger.info(
                "Sendspin Cast app no longer running on %s — dropping its stale connection",
                self.cast_player.display_name,
            )
            client.detach_connection(GoodbyeReason.SHUTDOWN)

    def launch_cast_app(self) -> None:
        """
        Launch the Sendspin Cast app ahead of a stream, unless it is running and connected.

        Readiness is reported through the future returned by reset_cast_app_ready.
        """
        self.ensure_cast_app_ready()
        if self.is_cast_app_serving:
            self._resolve_cast_app_ready(None)
            return
        self._start_launch()

    async def start(self) -> None:
        """Register the Chromecast player as an external Sendspin client."""
        hello = _build_bridge_hello(self.cast_player, self._bridge_client_id)

        # Pre-register the Chromecast UUID so the resulting SendspinPlayer
        # carries it as a CAST_UUID identifier for cross-protocol matching.
        if sendspin_provider := cast("SendspinProvider | None", self.mass.get_provider("sendspin")):
            sendspin_provider.register_bridge_identifiers(
                self._bridge_client_id,
                {IdentifierType.CAST_UUID: str(self.cast_player.cast_info.uuid)},
            )
            sendspin_provider.register_bridge_underlying_protocol(
                self._bridge_client_id, self.cast_player.protocol_id
            )
            sendspin_provider.register_bridge_static_delay_default(
                self._bridge_client_id,
                get_cast_model_static_delay(
                    self.cast_player.device_info.manufacturer or "",
                    self.cast_player.device_info.model or "",
                ),
            )

        self.logger.debug(
            "Registering Sendspin bridge for %s with client_id=%s",
            self.cast_player.display_name,
            self._bridge_client_id,
        )

        self._sendspin_client = self.sendspin_server.register_external_player(
            hello, on_stream_start=self._on_stream_start
        )
        self._event_unsub = self.sendspin_server.add_event_listener(self._on_sendspin_event)

        # Role is created by register_external_player via the factory registry.
        # Retrieve it and set up audio requirements so the server considers
        # this client ready for streaming (even though audio chunks are no-ops
        # since the JS client handles actual audio playback).
        roles = self._sendspin_client.roles_by_family("player")
        if roles:
            self._bridge_role = cast("BridgePlayerRole", roles[0])
            self._bridge_role.setup_audio_requirements()

        # Register log controller to receive receiver_log messages from the Cast app
        self._log_controller = SendspinCastController(
            self.logger,
            on_fatal_audio_error=self._on_cast_fatal_audio_error,
            on_cast_connected=self._on_cast_connected,
            on_cast_synced=self._on_cast_synced,
            on_cast_identity=self._on_cast_identity,
        )
        self.cast_player.register_client_handler(self._log_controller)

        self.cast_player.on_app_status_changed = self.on_cast_status_changed
        if self.cast_player.cc.app_id == SENDSPIN_CAST_APP_ID:
            self._identify_running_app()

        self.logger.info(
            "Sendspin bridge registered for %s (client_id=%s)",
            self.cast_player.display_name,
            self._bridge_client_id,
        )

    async def stop(self) -> None:
        """Stop and unregister the Sendspin bridge."""
        self.cast_player.on_app_status_changed = None
        self._cast_app_connected = False

        if self._cast_app_ready is not None and not self._cast_app_ready.done():
            self._cast_app_ready.cancel()
        self._cast_app_ready = None

        if self._log_controller is not None:
            self.cast_player.unregister_client_handler(self._log_controller)
            self._log_controller = None

        if self._launch_task and not self._launch_task.done():
            self._launch_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._launch_task
            self._launch_task = None

        if self._event_unsub is not None:
            self._event_unsub()
            self._event_unsub = None

        if self._sendspin_client:
            if holds_bridge_client(self.mass, self._bridge_client_id, self.cast_player.protocol_id):
                await self.sendspin_server.remove_client(self._bridge_client_id)
            self._sendspin_client = None
            self._bridge_role = None

        self.logger.debug("Sendspin bridge stopped for %s", self.cast_player.display_name)

    def on_cast_status_changed(self, app_id: str | None) -> None:
        """
        Handle Cast app id change / connection loss (called from socket thread).

        :param app_id: The current Cast app id, or None if the device disconnected.
        """
        if app_id == SENDSPIN_CAST_APP_ID:
            if not self._cast_app_was_active:
                self.mass.loop.call_soon_threadsafe(self._identify_running_app)
            return
        if not self._cast_app_was_active:
            return
        self.mass.loop.call_soon_threadsafe(self._handle_cast_app_gone, app_id)

    async def push_runtime_config_update(self) -> None:
        """Push updated runtime config to active Cast app."""
        await self._send_sendspin_config_with_retry()

    def _on_sendspin_event(self, _server: SendspinServer, event: SendspinEvent) -> None:
        """Forget the app's connected report once its Sendspin connection drops."""
        if isinstance(event, ClientDisconnectedEvent) and event.client_id == self._bridge_client_id:
            self._cast_app_connected = False

    def _on_cast_fatal_audio_error(self) -> None:
        """Handle fatal audio error from Cast receiver (called from socket thread)."""
        self.mass.loop.call_soon_threadsafe(self.mass.create_task, self._handle_fatal_audio_error())

    async def _handle_fatal_audio_error(self) -> None:
        """
        Process fatal audio error on the event loop.

        Removes this device's Sendspin output and records that it cannot run the client,
        so the device is never offered Sendspin again.
        """
        self.logger.error(
            "Cast device %s does not support AudioContext — audio playback unavailable",
            self.cast_player.display_name,
        )
        # Bubbles up to the frontend toast via play_media / set_members awaiting this
        # future. Resolved before the re-evaluation below, which tears this bridge down.
        self._resolve_cast_app_ready(
            PlayerCommandFailed(
                f"Sendspin isn't supported on {self.cast_player.display_name}. "
                "Use the standard Cast protocol instead."
            )
        )
        await self._stop_offering_sendspin()

    async def _stop_offering_sendspin(self) -> None:
        """Record that this device cannot run the Sendspin client, and remove its Sendspin output."""
        # Recorded on the Cast player, not on the bridge: the re-evaluation below takes
        # the bridge away for good, so this device is never offered again.
        self.mass.config.set_protocol_value(
            self.cast_player.protocol_id, CONF_SENDSPIN_UNSUPPORTED, True
        )
        await self.provider.bridge_manager.evaluate_bridge(self.cast_player)

    def _identify_running_app(self) -> None:
        """Ask a Sendspin Cast app this bridge did not launch for its identity."""
        if self._cast_app_was_active or (self._launch_task and not self._launch_task.done()):
            # launched by this bridge, which asks for it itself
            return
        if self._sendspin_client is None:
            return
        self._cast_app_was_active = True
        self._adopting_running_app = True
        self.mass.create_task(self._send_app_message_with_retry(_identify_message))

    def _on_cast_identity(self, key_id: str, pairing_token: str) -> None:
        """Handle the identity the Cast app reports (called from socket thread)."""
        self.mass.loop.call_soon_threadsafe(
            self.mass.create_task, self._apply_cast_identity(key_id, pairing_token)
        )

    async def _apply_cast_identity(self, key_id: str, pairing_token: str) -> None:
        """Bind the Cast app's key to this bridge's client, then send the app its config."""
        if self._sendspin_client is None or not self.is_cast_app_active:
            return
        sendspin = cast("SendspinProvider | None", self.mass.get_provider("sendspin"))
        if sendspin is None:
            return
        if self._adopting_running_app:
            self._adopting_running_app = False
            if key_id != sendspin.bridge_receiver_key(self._bridge_client_id):
                # launched by another sender, such as another server: this bridge launches
                # its own app when it plays
                self._cast_app_was_active = False
                self.logger.debug(
                    "Leaving the Sendspin Cast app on %s alone: this server did not launch it",
                    self.cast_player.display_name,
                )
                return
        try:
            await sendspin.bind_bridge_receiver(self._bridge_client_id, key_id, pairing_token)
        except ValueError as err:
            self.logger.warning(
                "Cast app on %s reported an unusable identity: %s",
                self.cast_player.display_name,
                err,
            )
            return
        self.logger.debug(
            "Cast app on %s identified as Sendspin client %s",
            self.cast_player.display_name,
            key_id,
        )
        await self._send_sendspin_config_with_retry()

    def _on_cast_connected(self) -> None:
        """Handle Cast app "connected" status (called from socket thread)."""
        self.mass.loop.call_soon_threadsafe(self._mark_cast_app_connected)

    def _on_cast_synced(self) -> None:
        """Handle a Cast app "clock synchronized" report (called from socket thread)."""
        # reported every second for as long as the app runs
        if (ready := self._cast_app_ready) is not None and not ready.done():
            self.mass.loop.call_soon_threadsafe(self._mark_cast_app_synced)

    def _mark_cast_app_connected(self) -> None:
        """Mark the Cast app as connected, and give it time to synchronize its clock."""
        self._cast_app_connected = True
        # The app does not play audio that arrives before its clock is synchronized, and a
        # short clip arrives in full before then, so connected alone is not ready yet.
        if (ready := self._cast_app_ready) is not None and not ready.done():
            self.mass.loop.call_later(CAST_APP_SYNC_TIMEOUT, self._resolve_if_serving, ready)

    def _mark_cast_app_synced(self) -> None:
        """Resolve any pending future, unless the report is from an app that is going away."""
        if self.is_cast_app_serving:
            self._resolve_cast_app_ready(None)

    def _resolve_if_serving(self, ready: asyncio.Future[None]) -> None:
        """
        Resolve a cast-ready future once the app is connected and paired.

        :param ready: The future to resolve, unless it was resolved or cancelled meanwhile.
        """
        if not ready.done() and self.is_cast_app_serving:
            ready.set_result(None)

    def _resolve_cast_app_ready(self, error: BaseException | None) -> None:
        """
        Resolve the cast-ready future if still pending.

        :param error: Exception to set on the future, or None for success.
        """
        fut = self._cast_app_ready
        if fut is None or fut.done():
            return
        if error is None:
            fut.set_result(None)
        else:
            fut.set_exception(error)
            fut.exception()

    def _handle_cast_app_gone(self, app_id: str | None) -> None:
        """Process Cast app disappearance on the event loop."""
        if not self._cast_app_was_active or self._status_refreshes:
            # a status refresh in progress handles it once the device answered
            return
        self._cast_app_was_active = False
        self._cast_app_connected = False
        self.logger.info(
            "Sendspin Cast app no longer active on %s (app_id=%s) — detaching client",
            self.cast_player.display_name,
            app_id,
        )
        client = self._sendspin_client
        if client is not None:
            if client.is_connected:
                client.detach_connection(GoodbyeReason.SHUTDOWN)
            self.mass.create_task(_apply_fatal_disconnect(client, self.logger))
        # Bubbles up to the frontend toast via play_media / set_members awaiting this future.
        self._resolve_cast_app_ready(
            PlayerCommandFailed(
                f"Cast app on {self.cast_player.display_name} stopped before reporting ready."
            )
        )

    def _on_stream_start(self, request: ExternalStreamStartRequest) -> None:
        """
        Handle stream start request from Sendspin server.

        Called when Sendspin wants to play audio to this bridge player.
        Launches the Sendspin Cast Receiver app on the Chromecast device.
        The Cast app's JS client will connect to the server with the same
        client_id, taking over the connection from the bridge.
        """
        self.logger.debug("Sendspin stream start request for %s", self.cast_player.display_name)
        self.ensure_cast_app_ready()
        if self._cast_app_connected and self.is_cast_app_active:
            # the app reports connected just before the Sendspin server sees its
            # connection, so the stream start that follows still asks for a launch
            return
        self._start_launch()

    def _start_launch(self) -> None:
        """Start launching the Sendspin Cast app, unless a launch is already underway."""
        if not self.cast_player.available:
            self.logger.warning(
                "Cannot start Sendspin stream for %s: player not available",
                self.cast_player.display_name,
            )
            return
        if self._launch_task and not self._launch_task.done():
            # a fresh force-launch would kill the app the running launch is starting
            return
        self._launch_task = self.mass.create_task(self._launch_sendspin_app())

    async def _request_cast_status(self) -> bool:
        """Ask the device for its current status; return whether it answered."""
        loop = self.mass.loop
        replied = asyncio.Event()
        answered = False

        def on_status(success: bool, _response: dict[str, Any] | None) -> None:
            nonlocal answered
            answered = success
            loop.call_soon_threadsafe(replied.set)

        def ask() -> None:
            self.cast_player.cc.socket_client.receiver_controller.update_status(
                callback_function=on_status
            )

        try:
            await loop.run_in_executor(None, ask)
            await asyncio.wait_for(replied.wait(), timeout=CAST_STATUS_REFRESH_TIMEOUT)
        except (TimeoutError, PyChromecastError) as err:
            self.logger.debug(
                "Could not refresh the Cast status of %s: %s", self.cast_player.display_name, err
            )
            return False
        return answered

    async def _launch_sendspin_app(self) -> None:
        """Launch the Sendspin Cast Receiver app and send the server config."""
        self.cast_player.cancel_pending_app_quit()
        self._cast_app_connected = False
        self._adopting_running_app = False
        # a force-launch over a running app passes through an idle status, which must
        # not count as the app going away; a successful launch marks it active again
        self._cast_app_was_active = False
        try:
            # Launch the Sendspin Cast App on the Chromecast.
            # force_launch=True ensures the Cast device kills any running app
            # (including a stale Sendspin session) and starts a fresh instance,
            # so an explicit quit_app() beforehand is unnecessary.
            event = asyncio.Event()
            launched = False

            def launched_callback(
                success: bool,
                response: dict[str, Any] | None,  # noqa: ARG001
            ) -> None:
                nonlocal launched
                launched = success
                self.mass.loop.call_soon_threadsafe(event.set)

            def launch() -> None:
                self.logger.debug(
                    "Launching Sendspin Cast App on %s", self.cast_player.display_name
                )
                self.cast_player.cc.socket_client.receiver_controller.launch_app(
                    SENDSPIN_CAST_APP_ID,
                    force_launch=True,
                    callback_function=launched_callback,
                )

            await self.mass.loop.run_in_executor(None, launch)
            await asyncio.wait_for(event.wait(), timeout=APP_LAUNCH_TIMEOUT)
            if not launched:
                # e.g. CAST_INIT_TIMEOUT from a receiver whose Cast firmware is too old to
                # run the app: there is no app to send the config to, nor one that will
                # ever report ready, so fail the waiting command now
                failure = self.cast_player.cc.socket_client.receiver_controller.launch_failure
                reason = getattr(failure, "reason", None) or "no reason given"
                self.logger.warning(
                    "Cast device %s refused to start the Sendspin Cast App: %s",
                    self.cast_player.display_name,
                    reason,
                )
                # Bubbles up to the frontend toast via play_media / set_members awaiting
                # this future.
                self._resolve_cast_app_ready(
                    PlayerCommandFailed(
                        f"Sendspin could not start on {self.cast_player.display_name}: "
                        f"the Cast receiver refused the launch ({reason})."
                    )
                )
                # Without a launch error the connection dropped, and a cancelled launch gave
                # way to the launch of another app: neither says the device cannot run it.
                if failure is not None and failure.reason != LAUNCH_CANCELLED:
                    # a task of its own: removing the bridge cancels and awaits this launch
                    self.mass.create_task(self._stop_offering_sendspin())
                return
            # the config follows once the app answered with its identity
            await self._send_app_message_with_retry(_identify_message)
            self._cast_app_was_active = True

            self.logger.info(
                "Sendspin Cast App launched on %s (client_id=%s)",
                self.cast_player.display_name,
                self._bridge_client_id,
            )
        except TimeoutError:
            # a receiver whose Cast firmware is too old to run the app may never answer
            self.logger.warning(
                "Cast device %s did not answer the launch of the Sendspin Cast App",
                self.cast_player.display_name,
            )
            self._resolve_cast_app_ready(
                PlayerCommandFailed(
                    f"Sendspin could not start on {self.cast_player.display_name}: "
                    f"the Cast receiver did not answer the launch within "
                    f"{APP_LAUNCH_TIMEOUT:.0f} seconds."
                )
            )
            # a task of its own: removing the bridge cancels and awaits this launch
            self.mass.create_task(self._stop_offering_sendspin())
        except Exception as err:  # noqa: BLE001 - library code, a failed launch is only logged
            self.logger.error(
                "Failed to launch Sendspin Cast App on %s: %s",
                self.cast_player.display_name,
                err,
            )

    def _get_receiver_log_level(self) -> str:
        """Map the effective log level to a Cast receiver log level string."""
        effective = self.logger.getEffectiveLevel()
        if effective <= logging.DEBUG:
            return "debug"
        if effective <= logging.INFO:
            return "info"
        if effective <= logging.WARNING:
            return "warn"
        if effective <= logging.ERROR:
            return "error"
        return "off"

    async def _send_sendspin_config_with_retry(self) -> None:
        """Send the Sendspin config to the Cast app, retrying on failure."""
        await self._send_app_message_with_retry(self._build_sendspin_config)

    async def _send_app_message_with_retry(
        self, build_message: Callable[[], dict[str, Any]], max_attempts: int = 3
    ) -> None:
        """
        Send a message to the Cast app, retrying on failure.

        The Cast app may not have its custom message listener registered
        immediately after launch. Retry with delays to handle this.

        :param build_message: Builds the message to send, for each attempt.
        :param max_attempts: Maximum number of send attempts.
        """
        for attempt in range(max_attempts):
            try:
                await self._send_app_message(build_message())
                return
            except Exception as err:  # noqa: BLE001 - a failed attempt is retried
                if attempt < max_attempts - 1:
                    self.logger.debug(
                        "Message send attempt %d/%d failed for %s: %s, retrying...",
                        attempt + 1,
                        max_attempts,
                        self.cast_player.display_name,
                        err,
                    )
                    await asyncio.sleep(2)
                else:
                    self.logger.warning(
                        "Failed to send a message to the Cast app on %s after %d attempts: %s",
                        self.cast_player.display_name,
                        max_attempts,
                        err,
                    )

    def _build_sendspin_config(self) -> dict[str, Any]:
        """Build the config message with the server URL and settings for the Sendspin Cast app."""
        # The Sendspin server runs on its own port, NOT through
        # the MA webserver or streams server. Use publish_ip directly.
        publish_ip = self.mass.streams.publish_ip
        sendspin = cast("SendspinProvider | None", self.mass.get_provider("sendspin"))
        if sendspin is None:
            raise PlayerCommandFailed("The Sendspin provider is not loaded")
        # The Cast app appends `/sendspin` to the server URL itself.
        server_url = f"ws://{format_ip_for_url(publish_ip)}:{sendspin.server_port}"
        raw_delay = self.mass.config.get_protocol_value(
            self._bridge_client_id, CONF_SENDSPIN_STATIC_DELAY
        )
        if raw_delay is None:
            sync_delay = get_cast_model_static_delay(
                self.cast_player.device_info.manufacturer or "",
                self.cast_player.device_info.model or "",
            )
        else:
            sync_delay = int(cast("int", raw_delay))
        return {
            "type": "config",
            "serverUrl": server_url,
            "playerName": f"{self.cast_player.display_name} (Cast)",
            "syncDelay": sync_delay,
            "codecs": ["flac"],
            "receiverLogLevel": self._get_receiver_log_level(),
        }

    async def _send_app_message(self, message: dict[str, Any]) -> None:
        """
        Send a message to the Sendspin Cast app.

        :param message: The message to send.
        """

        def send() -> None:
            self.cast_player.cc.socket_client.send_app_message(SENDSPIN_CAST_NAMESPACE, message)

        await self.mass.loop.run_in_executor(None, send)
        if message["type"] == "config":
            self.logger.debug(
                "Sent Sendspin config to Cast app on %s: serverUrl=%s, syncDelay=%dms",
                self.cast_player.display_name,
                message["serverUrl"],
                message["syncDelay"],
            )


class SendspinBridgeManager(SendspinBridgeManagerBase[SendspinChromecastBridge]):
    """Manages Sendspin bridges for all Chromecast players."""

    bridge_priority: ClassVar[int] = 30

    experimental_note = SENDSPIN_CAST_EXPERIMENTAL_NOTE

    def __init__(self, provider: ChromecastProvider) -> None:
        """
        Initialize the bridge manager.

        :param provider: The Chromecast provider instance.
        """
        super().__init__(provider)
        self._rebridge_unsubs: dict[str, Callable[[], None]] = {}
        self._claimed_clients: dict[str, str] = {}
        self._skip_log_state: dict[str, tuple[str, ...]] = {}
        self._pending_bridge_evaluations: set[str] = set()

    async def remove_bridge(self, protocol_id: str, permanent: bool = False) -> None:
        """
        Remove the Sendspin bridge (or claimed client) of a Chromecast protocol.

        :param protocol_id: The id of the Chromecast protocol.
        :param permanent: Also remove the Sendspin output of its player with its config,
            when it rides on this protocol.
        """
        claimed_client_id = self._claimed_clients.pop(protocol_id, None)
        if claimed_client_id:
            if unsub := self._rebridge_unsubs.pop(claimed_client_id, None):
                with suppress(Exception):
                    unsub()
            if (sendspin_server := self.sendspin_server) and holds_bridge_client(
                self.mass, claimed_client_id, protocol_id
            ):
                with suppress(Exception):
                    await sendspin_server.remove_client(claimed_client_id)
            if permanent:
                await self._remove_client_protocol(protocol_id, claimed_client_id)
            self.logger.debug(
                "Claimed Sendspin client removed for Chromecast protocol %s", protocol_id
            )
        if (
            permanent
            and (client_id := self._client_ids.get(protocol_id))
            and (sendspin_provider := self.sendspin_provider)
        ):
            await sendspin_provider.forget_bridge_receiver(client_id)
        await super().remove_bridge(protocol_id, permanent=permanent)

    async def close(self) -> None:
        """Stop all bridges and unsubscribe event listeners."""
        for unsub in list(self._rebridge_unsubs.values()):
            with suppress(Exception):
                unsub()
        self._rebridge_unsubs.clear()
        self._claimed_clients.clear()
        self._skip_log_state.clear()
        self._pending_bridge_evaluations.clear()
        await super().close()

    def get_bridge_by_client_id(self, bridge_client_id: str) -> SendspinChromecastBridge | None:
        """
        Return the bridge whose `bridge_client_id` matches, if any.

        :param bridge_client_id: The Sendspin client_id used by a bridged Cast device.
        """
        for bridge in self._bridges.values():
            if bridge.bridge_client_id == bridge_client_id:
                return bridge
        return None

    def qualifies(self, protocol: PlayerProtocol) -> bool:
        """
        Return whether a Chromecast protocol qualifies for a Sendspin bridge.

        :param protocol: The Chromecast protocol to evaluate.
        """
        cast_player = cast("ChromecastPlayer", protocol)
        # Audio groups (non-stereo-pair) have their own playback mechanism
        if cast_player.cast_info.is_audio_group and not cast_player.cast_info.is_multichannel_group:
            return False

        if not get_bridge_client_id(cast_player):
            return False

        if self.mass.config.get_protocol_value(cast_player.protocol_id, CONF_SENDSPIN_UNSUPPORTED):
            # the receiver showed it cannot run the Sendspin client, so do not offer it
            if self._skip_log_state.get(cast_player.protocol_id) != ("unsupported",):
                self.logger.info(
                    "Skipping Sendspin Cast bridge for %s — the device cannot run Sendspin; "
                    "remove the player to retry",
                    cast_player.display_name,
                )
                self._skip_log_state[cast_player.protocol_id] = ("unsupported",)
            return False

        manufacturer = cast_player.device_info.manufacturer or ""
        model = cast_player.device_info.model or ""
        if is_sendspin_cast_blocked(manufacturer, model):
            blocklist_state = (manufacturer, model)
            if self._skip_log_state.get(cast_player.protocol_id) != blocklist_state:
                self.logger.debug(
                    "Skipping Sendspin Cast bridge for %s (%s / %s) — device is blocklisted",
                    cast_player.display_name,
                    manufacturer,
                    model,
                )
                self._skip_log_state[cast_player.protocol_id] = blocklist_state
            return False
        self._skip_log_state.pop(cast_player.protocol_id, None)
        return True

    def _own_client_id(self, protocol: PlayerProtocol) -> str | None:
        """Return the Sendspin client_id a bridge gives the device of a Chromecast protocol."""
        return get_bridge_client_id(cast("ChromecastPlayer", protocol))

    def _create_bridge(self, protocol: PlayerProtocol) -> SendspinChromecastBridge:
        """Create a bridge instance for a Chromecast protocol."""
        cast_player = cast("ChromecastPlayer", protocol)
        bridge_client_id = self.bridge_client_id(protocol)
        sendspin_server = self.sendspin_server
        # both guaranteed by qualifies/_lifecycle_allows_bridge
        assert bridge_client_id is not None
        assert sendspin_server is not None
        return SendspinChromecastBridge(
            cast("ChromecastProvider", self.provider),
            cast_player,
            sendspin_server,
            bridge_client_id,
        )

    def _has_bridge(self, protocol_id: str) -> bool:
        """Return whether a bridge or claimed client is in place for the protocol."""
        return protocol_id in self._bridges or protocol_id in self._claimed_clients

    async def _try_claim_existing(self, protocol: PlayerProtocol) -> bool:
        """
        Claim a Sendspin client that connected on its own (JS Cast receiver).

        Happens on MA restart when the JS Cast receiver reconnects to the
        Sendspin server before Chromecast discovery fires.

        :param protocol: The Chromecast protocol being bridged.
        :return: True when an existing client was claimed (skips bridge setup).
        """
        cast_player = cast("ChromecastPlayer", protocol)
        bridge_client_id = self.bridge_client_id(protocol)
        sendspin_server = self.sendspin_server
        sendspin_provider = self.sendspin_provider
        if bridge_client_id is None or sendspin_server is None or sendspin_provider is None:
            return False
        if not sendspin_server.get_client(bridge_client_id):
            return False
        if sendspin_server.is_external_player(bridge_client_id):
            # the client of another bridge of the device, which is no receiver to claim
            return False

        self.logger.info(
            "Sendspin client %s already registered — claiming existing player for %s",
            bridge_client_id,
            cast_player.display_name,
        )
        manufacturer = cast_player.device_info.manufacturer or ""
        model = cast_player.device_info.model or ""
        bridge_hello = _build_bridge_hello(cast_player, bridge_client_id)
        identifiers = {IdentifierType.CAST_UUID: str(cast_player.cast_info.uuid)}
        sendspin_provider.register_bridge_static_delay_default(
            bridge_client_id, get_cast_model_static_delay(manufacturer, model)
        )
        if not await sendspin_provider.apply_bridge_claim(
            bridge_client_id,
            identifiers,
            bridge_hello,
            underlying_protocol_id=cast_player.protocol_id,
        ):
            # SendspinPlayer registration still in flight
            # (`_handle_client_added` waits up to 5 s for hello).
            # Pre-register identifiers so `_create_player` attaches
            # CAST_UUID when it runs.
            sendspin_provider.register_bridge_identifiers(bridge_client_id, identifiers)
            sendspin_provider.register_bridge_underlying_protocol(
                bridge_client_id, cast_player.protocol_id
            )
        self._claimed_clients[cast_player.protocol_id] = bridge_client_id
        self._subscribe_rebridge_on_disconnect(cast_player, bridge_client_id)
        return True

    def _subscribe_rebridge_on_disconnect(
        self, cast_player: ChromecastPlayer, client_id: str
    ) -> None:
        """
        Subscribe a one-shot listener that evaluates the bridge again on client disconnect.

        After claiming an already-registered external client (JS Cast receiver),
        the bridge's on_stream_start launch handler is not wired. When the JS
        client eventually disconnects (idle exit, device reboot), evaluate the
        bridge again so the fresh-client path registers the external player with
        a proper launch handler.
        """
        sendspin_provider = self.sendspin_provider
        if sendspin_provider is None:
            return
        if existing := self._rebridge_unsubs.pop(client_id, None):
            with suppress(Exception):
                existing()
        server_api = sendspin_provider.server_api

        def _listener(_server: SendspinServer, event: SendspinEvent) -> None:
            if not isinstance(event, ClientRemovedEvent):
                return
            if event.client_id != client_id:
                return
            unsub = self._rebridge_unsubs.pop(client_id, None)
            if unsub is not None:
                with suppress(Exception):
                    unsub()
            self._claimed_clients.pop(cast_player.protocol_id, None)
            if self.provider.get_protocol(cast_player.protocol_id) is not cast_player:
                return
            if cast_player.protocol_id in self._bridges:
                return
            self.mass.create_task(self.evaluate_bridge(cast_player))

        event_unsub = server_api.add_event_listener(_listener)

        cast_app_was_active = cast_player.cc.app_id == SENDSPIN_CAST_APP_ID

        def _handle_app_gone(app_id: str | None) -> None:
            nonlocal cast_app_was_active
            if not cast_app_was_active:
                return
            cast_app_was_active = False
            self.logger.info(
                "Claimed Sendspin Cast client lost on %s (app_id=%s) — detaching",
                cast_player.display_name,
                app_id,
            )
            client = server_api.get_client(client_id)
            if client is not None:
                if client.is_connected:
                    client.detach_connection(GoodbyeReason.SHUTDOWN)
                self.mass.create_task(_apply_fatal_disconnect(client, self.logger))
            if cast_player.on_app_status_changed is _on_cast_status_changed:
                cast_player.on_app_status_changed = None

        def _on_cast_status_changed(app_id: str | None) -> None:
            nonlocal cast_app_was_active
            if app_id == SENDSPIN_CAST_APP_ID:
                # the claim usually comes before the first status of the device
                cast_app_was_active = True
                return
            if not cast_app_was_active:
                return
            self.mass.loop.call_soon_threadsafe(_handle_app_gone, app_id)

        cast_player.on_app_status_changed = _on_cast_status_changed

        def _combined_unsub() -> None:
            with suppress(Exception):
                event_unsub()
            if cast_player.on_app_status_changed is _on_cast_status_changed:
                cast_player.on_app_status_changed = None

        self._rebridge_unsubs[client_id] = _combined_unsub

    def _on_player_state_updated(
        self, updated_player: Player, changed_values: dict[str, tuple[Any, Any]]
    ) -> None:
        """Re-evaluate the bridges of a player's Cast protocols after a relevant state change."""
        if not changed_values.keys() & _BRIDGE_POLICY_STATE_FIELDS:
            return
        for protocol in list(updated_player.attached_protocols.values()):
            if protocol.provider is not self.provider:
                continue
            protocol_id = protocol.protocol_id
            self._pending_bridge_evaluations.add(protocol_id)
            self.mass.create_task(
                self._process_pending_bridge_evaluations(protocol_id),
                task_id=f"evaluate_chromecast_sendspin_bridge_{protocol_id}",
            )

    async def _process_pending_bridge_evaluations(self, protocol_id: str) -> None:
        """
        Reconcile all bridge policy updates queued for a Chromecast protocol.

        :param protocol_id: The id of the Chromecast protocol to reconcile.
        """
        while protocol_id in self._pending_bridge_evaluations:
            self._pending_bridge_evaluations.discard(protocol_id)
            protocol = self.provider.get_protocol(protocol_id)
            if protocol is None or protocol.provider is not self.provider:
                return
            await self.evaluate_bridge(protocol)
