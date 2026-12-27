"""Player Provider for Sendspin."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from ipaddress import IPv4Address, ip_address
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, cast
from urllib.parse import urlsplit
from uuid import uuid4

from aiosendspin.models.core import ClientHelloPayload
from aiosendspin.models.core import DeviceInfo as SendspinDeviceInfo
from aiosendspin.models.player import ClientHelloPlayerSupport, SupportedAudioFormat
from aiosendspin.models.types import (
    AudioCodec,
    GoodbyeReason,
    PairAbortReason,
    PairingCodeFormat,
    PairMethod,
    PlayerCommand,
    has_role_family,
    role_family,
)
from aiosendspin.noise.driver import HandshakeAbortedError
from aiosendspin.noise.pairing import (
    InvalidPairingCodeError,
    LocalPairingAbortError,
    PairingAbortError,
    PairingAttempt,
    PairingError,
    PairingTimeoutError,
)
from aiosendspin.noise.pairing_token import decode_psk_token
from aiosendspin.noise.trust_store import FileServerPairingStore, PskCategory
from aiosendspin.server import (
    ClientAddedEvent,
    ClientConnectedEvent,
    ClientCredentialMismatchEvent,
    ClientDisconnectedEvent,
    ClientRemovedEvent,
    ClientUpdatedEvent,
    SendspinEvent,
    SendspinServer,
)
from aiosendspin.server.roles.player.events import MultichannelGroupChangedEvent
from aiosendspin.server.roles.registry import role_requires_pairing
from music_assistant_models.auth import Scope
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import (
    ChannelLayout,
    ConfigEntryType,
    EventType,
    IdentifierType,
    PlayerFeature,
    PlayerType,
    ProtocolRole,
    ProviderFeature,
    SpeakerChannel,
)
from music_assistant_models.errors import (
    InvalidCommand,
    InvalidDataError,
    PlayerUnavailableError,
    SetupFailedError,
    UnsupportedFeaturedException,
)

from music_assistant.constants import (
    CONF_ENTRY_MANUAL_DISCOVERY_IPS,
    CONF_LOG_LEVEL,
    CONF_PLAYER_PROTOCOLS,
    CONF_PROVIDERS,
    CONF_UNDERLYING_PLAYER_ID,
    CONF_ZEROCONF_INTERFACES,
    VERBOSE_LOG_LEVEL,
    WILDCARD_BIND_IPS,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.guest_access import (
    credential_owner,
    credential_owner_user_id,
    credential_owners_for_user_id,
    is_session_scoped_owner,
)
from music_assistant.helpers.util import (
    format_ip_for_url,
    get_zeroconf_args,
    is_locally_administered_mac,
    is_port_in_use,
    is_valid_mac_address,
    select_free_port,
)
from music_assistant.helpers.virtual_player import cleanup_virtual_player
from music_assistant.mass import MusicAssistant
from music_assistant.models.media_capabilities import AudioSourceMixin
from music_assistant.models.player import OWN_PROTOCOL_ROLES
from music_assistant.models.player_protocol import PlayerProtocol
from music_assistant.models.player_provider import PlayerProvider
from music_assistant.providers.sendspin.bridge_manager import (
    evaluate_bridge_of,
    evaluate_bridges_of_player,
    store_static_delay,
    stored_carrier_of,
)
from music_assistant.providers.sendspin.bridge_receiver_pair import BridgeReceiverAutoPairer
from music_assistant.providers.sendspin.bridge_role import (
    BRIDGE_BIT_DEPTH,
    BRIDGE_CHANNELS,
    BRIDGE_ROLE_ID,
    BRIDGE_SAMPLE_RATE,
    BridgePlayerRole,
)
from music_assistant.providers.sendspin.calibration import (
    CALIBRATION_SOURCE_ID,
    SendspinCalibration,
)
from music_assistant.providers.sendspin.constants import (
    BUILTIN_CLIENT_ROLE,
    CONF_ALLOW_LEGACY_CLIENTS,
    CONF_BRIDGE_RECEIVER_KEY,
    CONF_MULTI_CHANNEL_GROUP_ID,
    CONF_RELEASED_SPEAKERS,
    CONF_SENDSPIN_STATIC_DELAY,
    CONF_SPEAKER_CHANNEL,
    CONF_SPEAKER_CLIENT_ID,
    CONF_SPEAKER_NAME,
    CONF_SPEAKER_OUTPUT_DELAY,
    CONF_VIRTUAL_PLAYER_OWNER,
    DEFAULT_SERVER_PORT,
    MAX_RELEASED_GROUPS,
    MAX_SENDSPIN_STATIC_DELAY,
    MIN_SENDSPIN_STATIC_DELAY,
    MULTI_CHANNEL_ID_PREFIX,
    RELEASED_LET_GO,
    RELEASED_TO_CLEAR,
    VIRTUAL_PLAYER_ID_PREFIX,
)
from music_assistant.providers.sendspin.hass_auto_pair import HassAutoPairer
from music_assistant.providers.sendspin.helpers import (
    SecurityActionError,
    effective_pair_methods,
    error_alert,
)
from music_assistant.providers.sendspin.local_pair import LocalAutoPairer
from music_assistant.providers.sendspin.multi_channel import (
    LAYOUT_CHANNELS,
    SPEAKER_JOIN_GRACE,
    STEREO_PAIR,
    SendspinMultiChannelPlayer,
    SpeakerOutput,
    group_id_of,
    group_store,
    layout_of,
    new_group_id,
    playable_channel_counts,
    read_reported_set,
    report_agrees,
    reported_group,
    split_fits,
    stored_speakers,
    takes_channels,
)
from music_assistant.providers.sendspin.player import (
    SendspinBasePlayer,
    SendspinPlayer,
    SendspinSourcePlayer,
    SendspinVisualizerPlayer,
)
from music_assistant.providers.sendspin.security import (
    IDENTITY_FILENAME,
    get_or_create_server_identity,
)
from music_assistant.providers.sendspin.sources import SendspinSources

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Collection, Sequence

    from aiosendspin.models.player import MultichannelGroup
    from aiosendspin.noise.trust_store import ServerPairingStore
    from aiosendspin.server import ClientEvent
    from aiosendspin.server.audio import AudioFormat as SendspinAudioFormat
    from aiosendspin.server.client import SendspinClient
    from aiosendspin.server.server import ExternalStreamStartRequest
    from music_assistant_models.auth import User
    from music_assistant_models.config_entries import ConfigValueType, ProviderConfig
    from music_assistant_models.enums import MediaType
    from music_assistant_models.event import MassEvent
    from music_assistant_models.media_items import AudioSource
    from music_assistant_models.provider import ProviderManifest
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.controllers.webserver.auth import AuthenticationManager
    from music_assistant.helpers.live_timing import LiveTiming
    from music_assistant.models.player import Player
    from music_assistant.providers.hass import HomeAssistantProvider
    from music_assistant.providers.sendspin.announce import GroupAnnouncement


SUPPORTED_FEATURES = {
    ProviderFeature.SYNC_PLAYERS,
    ProviderFeature.AUDIO_SOURCE,
    ProviderFeature.CREATE_MULTI_CHANNEL_PLAYER,
}
DEFAULT_SENDSPIN_CLIENT_PORT = 8928
DEFAULT_SENDSPIN_CLIENT_PATH = "/sendspin"
VIRTUAL_PLAYER_REGISTER_TIMEOUT = 10.0
VIRTUAL_PLAYER_CLEANUP_DELAYS = (0.0, 0.5, 2.0)
WEB_PLAYER_CONNECT_TIMEOUT = 10.0
# Grace period so a network blip keeps the pairing record.
SESSION_PAIRING_EVICTION_GRACE = 120.0
HELD_ELSEWHERE_GOODBYE_REASONS = frozenset(
    {GoodbyeReason.ANOTHER_SERVER, GoodbyeReason.CONCURRENT_ATTEMPT}
)
# The device refused this server and will not reconnect on its own, so it is paired by dialing it.
REFUSED_GOODBYE_REASONS = frozenset(
    {GoodbyeReason.UNPAIRED, GoodbyeReason.PAIRING_REQUIRED, GoodbyeReason.UNAUTHORIZED}
)

PIN_REQUEST_FEEDBACK_TIMEOUT = 2
PIN_RETRY_IDLE_TIMEOUT = 300


@dataclass
class PinPairingSession:
    """State of an operator PIN pairing session for one client, across retry-in-place attempts."""

    client_id: str
    method: PairMethod
    pin_future: asyncio.Future[str]
    task: asyncio.Task[None] | None = None
    pin_request_event: asyncio.Event = field(default_factory=asyncio.Event)
    gesture_event: asyncio.Event = field(default_factory=asyncio.Event)
    pin_rejected_event: asyncio.Event = field(default_factory=asyncio.Event)
    error: Exception | None = None
    retryable: bool = False

    @property
    def attempt_running(self) -> bool:
        """Whether an attempt is currently in flight."""
        return self.task is not None and not self.task.done()

    @property
    def awaiting_first_message(self) -> bool:
        """Whether the attempt is still waiting for the client's first pairing message."""
        return (
            self.attempt_running
            and not self.gesture_event.is_set()
            and not self.pin_request_event.is_set()
        )

    @property
    def awaiting_gesture(self) -> bool:
        """Whether the client reported the attempt gesture-gated and still awaits a window."""
        return (
            self.attempt_running
            and self.gesture_event.is_set()
            and not self.pin_request_event.is_set()
        )

    @property
    def awaiting_pin(self) -> bool:
        """Whether the attempt is waiting for the operator to submit a PIN."""
        return self.attempt_running and not self.pin_future.done()

    @property
    def pin_rejected(self) -> bool:
        """Whether the device rejected the submitted PIN and the attempt asks for it again."""
        return self.attempt_running and self.pin_rejected_event.is_set()

    async def wait_first_message(self) -> None:
        """Resolve once the client asks for a gesture or the PIN, or the attempt ends."""
        await self._wait_events(self.gesture_event, self.pin_request_event)

    async def wait_pin_request(self) -> None:
        """Resolve once the client asks for the PIN, or the attempt ends."""
        await self._wait_events(self.pin_request_event)

    async def wait_pin_outcome(self) -> None:
        """Resolve once the attempt ends, or the device rejects the submitted PIN."""
        await self._wait_events(self.pin_rejected_event)

    @property
    def can_retry(self) -> bool:
        """Whether a failed attempt can be retried in place."""
        return self.task is not None and self.task.done() and self.retryable

    @property
    def finished(self) -> bool:
        """Whether the session reached a terminal outcome (no retry possible)."""
        return self.task is not None and self.task.done() and not self.retryable

    async def _wait_events(self, *events: asyncio.Event) -> None:
        """Resolve on the first of ``events`` or on the attempt ending, whichever comes first."""
        waiters: list[asyncio.Future[Any]] = [
            asyncio.ensure_future(event.wait()) for event in events
        ]
        if self.task is not None:
            # Shielded: dropping this wait must never cancel the pairing attempt.
            waiters.append(asyncio.shield(self.task))
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()


async def _poll_until[T](check: Callable[[], T | None], timeout: float) -> T | None:
    """Poll ``check`` every 0.1s until it returns a value, or ``None`` once ``timeout`` lapses."""
    try:
        async with asyncio.timeout(timeout):
            while True:
                if (result := check()) is not None:
                    return result
                await asyncio.sleep(0.1)
    except TimeoutError:
        return None


def _evict_session_pairing_task_id(client_id: str) -> str:
    """Task id for a client's delayed session-scoped pairing eviction."""
    return f"sendspin_evict_session_pairing_{client_id}"


def _pin_idle_task_id(client_id: str) -> str:
    """Timer/task id for a client's pairing-retry idle timeout."""
    return f"sendspin_pin_idle_{client_id}"


async def _evict_stale_pairings(
    pairing_store: ServerPairingStore, auth: AuthenticationManager
) -> tuple[int, int]:
    """
    Remove the pairing records whose owning authorization is gone.

    Session-scoped pairings live only as long as their client's connection, and no
    connection survives a restart. Account-bound ones do survive a restart, but not an
    account that was deleted or disabled while this provider was not there to hear it.

    :return: How many session-scoped and how many account-bound records were removed.
    """
    session_scoped = 0
    orphaned = 0
    for record in await pairing_store.list_records():
        if record.owner is None:
            continue
        if is_session_scoped_owner(record.owner):
            session_scoped += 1
        else:
            if await _owner_has_access(record.owner, auth):
                continue
            orphaned += 1
        await pairing_store.remove_record(record.client_id)
    return session_scoped, orphaned


async def _owner_has_access(owner: str, auth: AuthenticationManager) -> bool:
    """Return whether the account an owner id is bound to still has access."""
    user_id = credential_owner_user_id(owner)
    if user_id is None:
        # another kind of owner, whose lifetime is not ours to judge
        return True
    # get_user answers None for a deleted as well as a disabled account
    return await auth.get_user(user_id) is not None


def _manual_client_url(address: str) -> str:
    """Convert a manually configured Sendspin host/IP to a client WebSocket URL."""
    stripped_address = address.strip()
    if not stripped_address:
        raise ValueError("Address is empty")

    if "://" in stripped_address:
        return stripped_address

    try:
        parsed_ip = ip_address(stripped_address)
    except ValueError:
        pass
    else:
        return (
            f"ws://{format_ip_for_url(str(parsed_ip))}:"
            f"{DEFAULT_SENDSPIN_CLIENT_PORT}{DEFAULT_SENDSPIN_CLIENT_PATH}"
        )

    parsed_address = urlsplit(f"//{stripped_address}")
    if parsed_address.hostname is None:
        raise ValueError("Address does not contain a host")

    return (
        f"ws://{format_ip_for_url(parsed_address.hostname)}:"
        f"{parsed_address.port or DEFAULT_SENDSPIN_CLIENT_PORT}"
        f"{parsed_address.path or DEFAULT_SENDSPIN_CLIENT_PATH}"
    )


class SendspinProvider(AudioSourceMixin, PlayerProvider):
    """Player Provider for Sendspin, which also delivers the line-ins of its clients."""

    protocol_priority: ClassVar[int | None] = 40
    reload_on_streams_network_change = True
    server_api: SendspinServer
    unregister_cbs: list[Callable[[], None]]
    _pending_unregisters: dict[str, asyncio.Event]
    _bridge_identifiers: dict[str, dict[IdentifierType, str]]
    _bridge_underlying_protocols: dict[str, str]
    _bridge_holders: dict[str, str]
    _bridge_waiters: dict[str, dict[str, Callable[[], None]]]
    _bridge_locks: dict[str, asyncio.Lock]
    _bridge_static_delay_defaults: dict[str, int]
    _client_event_versions: dict[str, int]
    _client_event_task_counts: dict[str, int]
    _clients_to_add_after_event: set[str]
    _manual_ip_config: tuple[str, ...]
    _virtual_players: dict[str, str]
    _held_elsewhere: set[str]
    _held_unapproved: set[str]
    _held_paired: set[str]
    _refused_here: dict[str, GoodbyeReason]
    _unencrypted_clients: set[str]
    _announced_clients: set[str]
    _unloading: bool
    _hass_available: bool
    _server_start_failed: bool
    server_port: int

    def __init__(
        self, mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
    ) -> None:
        """Initialize a new Sendspin player provider."""
        super().__init__(mass, manifest, config, SUPPORTED_FEATURES)
        # Handle config option for manual IP's. Read a default here: at construction the
        # config only carries the server defaults + stored raw values (the provider's typed
        # option entries are resolved and applied by the config controller right after this).
        manual_ip_config = cast(
            "list[str]", config.get_value(CONF_ENTRY_MANUAL_DISCOVERY_IPS.key) or []
        )
        self._manual_ip_config = tuple(address for address in manual_ip_config if address.strip())
        self._pending_unregisters = {}
        self._bridge_identifiers = {}
        self._bridge_underlying_protocols = {}
        # bridge client id -> the protocol whose bridge registered or claimed it last
        self._bridge_holders = {}
        # bridge client id -> protocol id -> what to do once its holder lets it go
        self._bridge_waiters = {}
        # player id -> the lock its bridges hand its Sendspin output over under
        self._bridge_locks = {}
        self._bridge_static_delay_defaults = {}
        self._bridge_player_types: dict[str, PlayerType] = {}
        self._client_event_versions = {}
        self._client_event_task_counts = {}
        self._clients_to_add_after_event = set()
        self._virtual_players = {}
        # speaker client id -> the protocol id of the multi-channel player it belongs to
        self._multi_channel_speakers: dict[str, str] = {}
        # speaker client id -> the group id of each set it was let go of -> the state of that group
        self._released_speakers: dict[str, dict[str, str]] = {}
        # speaker client id -> the group sent to it last over its connection, None for a removal
        self._sent_groups: dict[str, MultichannelGroup | None] = {}
        # client id -> the removal of the listener that follows the groups the client reports
        self._report_listeners: dict[str, Callable[[], None]] = {}
        # one look at a time for the speakers that report a group
        self._find_set_lock = asyncio.Lock()
        # protocol ids of the multi-channel players being combined from a group their speakers report
        self._sets_forming_from_reports: set[str] = set()
        # group ids reported by speakers that could not be combined, not tried again until a restart
        self._failed_reported_groups: set[str] = set()
        # speakers of a set taken apart while they were away, registered once they are back
        self._held_elsewhere = set()
        self._held_unapproved = set()
        self._held_paired = set()
        self._refused_here = {}
        self._unencrypted_clients = set()
        self._announced_clients = set()
        # The announcements of group players that are mixed into playback sessions, by the
        # id of the group player (see announce.py).
        self.group_announcements: dict[str, GroupAnnouncement] = {}
        # Shared instants (server clock, in microseconds) of the announcements of group
        # players, by group player id and the key of the announcement audio: the sessions
        # that play for one group start the clip together (see shared_announcement_instant).
        self.announce_plans: dict[tuple[str, str], int] = {}
        self._pin_sessions: dict[str, PinPairingSession] = {}
        self._pending_pairing_evictions: set[str] = set()
        self._running_pairing_evictions: set[asyncio.Task[None]] = set()
        self._unloading = False
        self._hass_available = False
        self._server_start_failed = False
        self.server_port = DEFAULT_SERVER_PORT
        self._hass_auto_pairer = HassAutoPairer(self)
        self._local_auto_pairer = LocalAutoPairer(self)
        self._bridge_receiver_pairer = BridgeReceiverAutoPairer(self)
        # bridge client id -> the key its receiver app reported last
        self._bridge_receiver_keys: dict[str, str] = {}
        self.sources = SendspinSources(self)
        self.calibration = SendspinCalibration(self)
        self.unregister_cbs = []

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to configure this provider."""
        return (
            CONF_ENTRY_MANUAL_DISCOVERY_IPS,
            ConfigEntry(
                key=CONF_ALLOW_LEGACY_CLIENTS,
                type=ConfigEntryType.BOOLEAN,
                default_value=True,
                advanced=True,
            ),
        )

    async def handle_async_init(self) -> None:
        """Load the persistent server identity and pairing store, then create the server."""
        self._set_aiosendspin_log_level()
        self._bridge_receiver_keys = self._read_bridge_receiver_keys()
        await self.calibration.setup()
        storage_dir = Path(self.mass.storage_path) / "sendspin"
        identity_path = storage_dir / IDENTITY_FILENAME
        try:
            identity = await asyncio.to_thread(get_or_create_server_identity, storage_dir)
        except ValueError as err:
            raise SetupFailedError(
                f"The Sendspin server identity at {identity_path} is corrupt: {err}. Restore it "
                "from a backup, or remove the file to start fresh - every paired device will "
                "then need to be re-paired."
            ) from err
        except OSError as err:
            raise SetupFailedError(
                f"Could not read the Sendspin server identity at {identity_path}: {err}. Fix the "
                "file-access problem and reload; do not delete the file or every paired device "
                "will need to be re-paired."
            ) from err
        pairing_store_path = storage_dir / "pairing_store.json"
        try:
            pairing_store = await FileServerPairingStore.open(pairing_store_path)
        except (ValueError, TypeError, KeyError) as err:
            raise SetupFailedError(
                f"The Sendspin pairing store at {pairing_store_path} is corrupt: {err}. Restore it "
                "from a backup, or remove the file to start fresh - this discards all pairings and "
                "unpaired-access approvals."
            ) from err
        except OSError as err:
            raise SetupFailedError(
                f"Could not read the Sendspin pairing store at {pairing_store_path}: {err}. Fix the "
                "file-access problem and reload; do not delete the file or all pairings will be "
                "lost."
            ) from err
        session_scoped, orphaned = await _evict_stale_pairings(
            pairing_store, self.mass.webserver.auth
        )
        if session_scoped:
            self.logger.info(
                "Removed %d session-scoped pairing(s) from a previous run", session_scoped
            )
        if orphaned:
            self.logger.info("Removed %d pairing(s) of a deleted or disabled account", orphaned)
        allow_legacy_clients = cast("bool", self.config.get_value(CONF_ALLOW_LEGACY_CLIENTS, True))
        self.server_api = SendspinServer(
            self.mass.loop,
            identity,
            self.mass.webserver.server_name,
            self.mass.http_session,
            pairing_store=pairing_store,
            allow_unencrypted=allow_legacy_clients,
            allow_noncompliant_clients=allow_legacy_clients,
            languages=self._spoken_pin_languages(),
            clock=self.mass.timeline_clock,
        )
        self.unregister_cbs = [
            self.server_api.add_event_listener(self.event_cb),
            # the clients that play a stream would take minutes to settle on a new rate
            self.mass.timeline_clock.add_rate_listener(pinned=self._streams_audio),
            self.mass.subscribe(self._on_providers_updated, EventType.PROVIDERS_UPDATED),
            self.mass.subscribe(self._on_queue_updated, EventType.QUEUE_UPDATED),
            self.mass.subscribe(self._on_player_updated, EventType.PLAYER_UPDATED),
            self.mass.subscribe(self._on_player_config_updated, EventType.PLAYER_CONFIG_UPDATED),
            self.mass.subscribe(self._on_player_removed, EventType.PLAYER_REMOVED),
            self.mass.subscribe(self._on_core_state_updated, EventType.CORE_STATE_UPDATED),
            self.mass.players.subscribe_player_state_update(self._on_player_state_updated),
        ]
        # seed the hass availability snapshot so the first (un)load is seen as a change
        hass = self.mass.get_provider("hass")
        self._hass_available = hass is not None and hass.available
        if self._hass_available:
            self._hass_auto_pairer.subscribe()
        # pick the port before the provider is registered, so every URL built for this
        # server names it. Clients find the server over mDNS, which announces this port.
        bind_ip = self.mass.streams.bind_ip
        if await is_port_in_use(DEFAULT_SERVER_PORT, bind_ip):
            try:
                port = await select_free_port(
                    DEFAULT_SENDSPIN_CLIENT_PORT + 1, DEFAULT_SERVER_PORT + 100, bind_ip
                )
            except OSError:
                # a bad bind address fails every probe, and the bind itself reports why
                self.logger.debug("No free port found, binding the default Sendspin port")
            else:
                self.server_port = port
                self.logger.warning(
                    "Port %d is in use, starting the Sendspin server on port %d instead",
                    DEFAULT_SERVER_PORT,
                    port,
                )

    async def update_config(self, config: ProviderConfig, changed_keys: set[str]) -> None:
        """Handle logic when the config is updated."""
        await super().update_config(config, changed_keys)
        # a log level(-only) change does not reload the provider,
        # so realign aiosendspin's logger here
        if f"values/{CONF_LOG_LEVEL}" in changed_keys:
            self._set_aiosendspin_log_level()

    def event_cb(self, server: SendspinServer, event: SendspinEvent) -> None:  # noqa: PLR0915
        """Event callback registered to the sendspin server."""
        match event:
            case ClientAddedEvent(client_id):
                self._announced_clients.add(client_id)
                self._follow_reports_of(client_id)
                event_version = self._begin_client_event(client_id)
                self.mass.create_task(self._handle_client_added(client_id, event_version))
            case ClientRemovedEvent(client_id):
                self._announced_clients.discard(client_id)
                if (remove_listener := self._report_listeners.pop(client_id, None)) is not None:
                    remove_listener()
                self._set_held_elsewhere(client_id, held=False)
                self._unencrypted_clients.discard(client_id)
                self._refresh_speaker(client_id)
                event_version = self._begin_client_event(client_id)
                self.mass.create_task(self._handle_client_removed(client_id, event_version))
            case ClientUpdatedEvent(client_id):
                # a client without a protocol is set up by its add, which reads the latest hello
                if self.get_protocol(client_id) is None:
                    return
                event_version = self._begin_client_event(client_id)
                self.mass.create_task(self._handle_client_updated(client_id, event_version))
            case ClientCredentialMismatchEvent(client_id):
                # The device lost its half of the pairing; it plays again once re-paired.
                self.logger.info("Client %s can no longer use its pairing", client_id)
                self.mass.create_task(self._refresh_player(client_id))
            case ClientConnectedEvent(client_id):
                # a new connection may have lost what was sent over the one before
                self._sent_groups.pop(client_id, None)
                client = self.server_api.get_client(client_id)
                if client is not None and client.connection_security is None:
                    self._unencrypted_clients.add(client_id)
                else:
                    self._unencrypted_clients.discard(client_id)
                connection = client.connection if client is not None else None
                if connection is not None and not connection.is_server_initiated:
                    # a browser or app player comes in through the webserver, which binds the
                    # player to the API connections of that browser or app
                    self.mass.webserver.bind_forwarded_sendspin_player(
                        connection.websocket_connection.get_extra_info("peername"), client_id
                    )
                self._set_held_elsewhere(client_id, held=False)
                # aiosendspin announces a client once while it keeps it, so a client whose
                # player was removed meanwhile gets a new one here
                if client_id in self._announced_clients:
                    self._add_client_without_protocol(client_id)
                # A reconnect within aiosendspin's cleanup delay reuses the player, and this
                # event fires before the new connection's roles are attached.
                self.mass.loop.call_soon(self._refresh_player_state, client_id)
                self.mass.loop.call_soon(self._set_format_again, client_id)
                self.mass.loop.call_soon(self._hass_auto_pairer.on_client_connected, client_id)
                self.mass.loop.call_soon(self._local_auto_pairer.on_client_connected, client_id)
                self.mass.loop.call_soon(
                    self._bridge_receiver_pairer.on_client_connected, client_id
                )
                # a client that reports the group it reported before raises no event for it
                self.mass.call_later(
                    SPEAKER_JOIN_GRACE,
                    self._follow_reported_group,
                    client_id,
                    task_id=f"sendspin_reported_group_{client_id}",
                )
            case ClientDisconnectedEvent(client_id, goodbye_reason):
                self._refresh_speaker(client_id)
                self._set_held_elsewhere(
                    client_id,
                    held=goodbye_reason in HELD_ELSEWHERE_GOODBYE_REASONS | REFUSED_GOODBYE_REASONS,
                )
                if goodbye_reason in REFUSED_GOODBYE_REASONS and client_id in self._held_elsewhere:
                    self._refused_here[client_id] = goodbye_reason
                    self.mass.loop.call_soon(self._refresh_player_state, client_id)
                self._pending_pairing_evictions.add(client_id)
                self.mass.call_later(
                    SESSION_PAIRING_EVICTION_GRACE,
                    self._evict_session_pairing,
                    client_id,
                    task_id=_evict_session_pairing_task_id(client_id),
                )
            case _:
                self.logger.error("Unknown sendspin event: %s", event)

    async def discover_players(self) -> None:
        """
        Attach the clients that are here and have no attached protocol.

        That is a connected client and a client registered in-process (a bridge, a light,
        a virtual player), whose player was removed, enabled again or whose output was
        switched on again. A bridge client that is not registered because its output is
        switched off is set up again by the bridge manager of the protocol it rides on.
        """
        for client in self.server_api.clients:
            client_id = client.client_id
            if client.is_connected or self.server_api.is_external_player(client_id):
                self._add_client_without_protocol(client_id)
        for client_id in self.mass.config.get_protocol_ids_of_provider(self.instance_id):
            underlying_id = self.mass.config.get_protocol_value(
                client_id, CONF_UNDERLYING_PLAYER_ID
            )
            if (
                isinstance(underlying_id, str)
                and self.server_api.get_client(client_id) is None
                and self.mass.players.wants_protocol(client_id)
            ):
                await evaluate_bridge_of(self.mass, underlying_id)

    def register_bridge_identifiers(
        self, client_id: str, identifiers: dict[IdentifierType, str]
    ) -> None:
        """
        Pre-register extra identifiers for a bridge client.

        Called by bridge managers (Chromecast, AirPlay) before registering an
        external player, so that the resulting SendspinPlayer carries the
        protocol-specific identifiers of the device it bridges.

        :param client_id: The bridge client_id that will be used for registration.
        :param identifiers: Extra identifiers to attach to the SendspinPlayer.
        """
        self._bridge_identifiers[client_id] = identifiers

    async def bind_bridge_receiver(self, client_id: str, key_id: str, pairing_token: str) -> None:
        """
        Make the receiver app a bridge launched on its device the Sendspin client of the bridge.

        The app connects under its own key. Its connections count as the bridge client from
        now on, and it is paired with its token as soon as it connects. The pairing of a key
        the app reported before is removed.

        :param client_id: The bridge client id, registered as an external player.
        :param key_id: The client id the receiver app reported, which is its public key.
        :param pairing_token: The pairing token the receiver app reported.
        :raises ValueError: If the bridge client is not registered or the key is malformed.
        """
        self.server_api.bind_external_player_key(client_id, key_id)
        self._bridge_receiver_pairer.keep_token(client_id, pairing_token)
        previous_key = self._bridge_receiver_keys.get(client_id)
        if previous_key != key_id:
            self._bridge_receiver_keys[client_id] = key_id
            self.mass.config.set_protocol_value(client_id, CONF_BRIDGE_RECEIVER_KEY, key_id)
        if self.server_api.get_client(key_id) is not None:
            # the app connected under its key before this bridge knew it, such as after a
            # restart, and reconnects as the bridge client now
            await self.server_api.remove_client(key_id)
            await self.mass.players.remove_protocol(key_id)
        if previous_key is not None and previous_key != key_id:
            await self.server_api.pairing_store.remove_record(previous_key)

    async def forget_bridge_receiver(self, client_id: str) -> None:
        """
        Remove the pairing of the receiver app of a bridge client that is removed for good.

        :param client_id: The bridge client id.
        """
        self._bridge_receiver_pairer.forget_token(client_id)
        if (key_id := self._bridge_receiver_keys.pop(client_id, None)) is not None:
            await self.server_api.pairing_store.remove_record(key_id)

    def bridge_receiver_key(self, client_id: str) -> str | None:
        """
        Return the key the receiver app of a bridge client reported last, if any.

        :param client_id: The bridge client id.
        """
        return self._bridge_receiver_keys.get(client_id)

    def pairing_id(self, client_id: str) -> str:
        """
        Return the id the pairing store keeps the pairing of a client under.

        :param client_id: The Sendspin client id.
        """
        return self.server_api.external_player_key(client_id) or client_id

    def register_bridge_underlying_protocol(
        self, client_id: str, underlying_protocol_id: str
    ) -> None:
        """
        Pre-register the protocol a bridge client runs on top of.

        Called by bridge managers before registering an external player, so that
        the resulting SendspinPlayer is attached to the player of that protocol.

        :param client_id: The bridge client_id that will be used for registration.
        :param underlying_protocol_id: The id of the protocol the bridge rides on.
        """
        self._bridge_underlying_protocols[client_id] = underlying_protocol_id

    def hold_bridge_client(
        self, client_id: str, protocol_id: str, *, takes_output: bool = True
    ) -> None:
        """
        Record the protocol whose bridge registered or claimed a bridge client last.

        Called by the bridge managers once a bridge registered its client, or claimed one that
        connected on its own. That bridge holds the client until another one registers it.

        :param client_id: The bridge client id.
        :param protocol_id: The id of the protocol the bridge rides on.
        :param takes_output: Whether the Sendspin output of the client moves over to this
            protocol, when another protocol held the client or the output still rides on one.
        """
        previous_holder = self._bridge_holders.get(client_id)
        self._bridge_holders[client_id] = protocol_id
        if not takes_output:
            return
        output = self.mass.players.get_protocol(client_id)
        rides_elsewhere = output is not None and output.underlying_protocol_id not in (
            None,
            protocol_id,
        )
        if previous_holder not in (None, protocol_id) or rides_elsewhere:
            self.refresh_bridge_client(client_id)

    def get_bridge_holder(self, client_id: str) -> str | None:
        """
        Return the id of the protocol whose bridge holds a bridge client, if any.

        :param client_id: The bridge client id.
        """
        return self._bridge_holders.get(client_id)

    def release_bridge_client(self, client_id: str, protocol_id: str) -> None:
        """
        Forget the holder of a bridge client once its bridge is gone.

        Nothing happens while the bridge of another protocol holds the client.

        :param client_id: The bridge client id.
        :param protocol_id: The id of the protocol whose bridge is gone.
        """
        if self._bridge_holders.get(client_id) == protocol_id:
            del self._bridge_holders[client_id]
            self.wake_bridge_waiters(client_id)

    def wake_bridge_waiters(self, client_id: str) -> None:
        """
        Call back, once, the protocols that wait for a bridge client to be let go.

        :param client_id: The bridge client id.
        """
        for callback in self._bridge_waiters.pop(client_id, {}).values():
            callback()

    def wait_for_bridge_client(
        self, client_id: str, protocol_id: str, callback: Callable[[], None]
    ) -> bool:
        """
        Call back once, when the bridge that holds a bridge client lets it go.

        :param client_id: The bridge client id.
        :param protocol_id: The id of the protocol that waits for it; a later wait of the same
            protocol leaves this one in place.
        :param callback: What to call.
        :return: Whether the protocol did not wait for the client yet.
        """
        waiters = self._bridge_waiters.setdefault(client_id, {})
        if protocol_id in waiters:
            return False
        waiters[protocol_id] = callback
        return True

    def stop_waiting_for_bridge_client(self, client_id: str, protocol_id: str) -> None:
        """
        Forget that a protocol waits for a bridge client.

        :param client_id: The bridge client id.
        :param protocol_id: The id of the protocol that waits for it.
        """
        if (waiters := self._bridge_waiters.get(client_id)) is not None:
            waiters.pop(protocol_id, None)
            if not waiters:
                del self._bridge_waiters[client_id]

    def bridge_lock(self, player_id: str) -> asyncio.Lock:
        """
        Return the lock under which the bridges of a player hand its Sendspin output over.

        :param player_id: Id of the player.
        """
        return self._bridge_locks.setdefault(player_id, asyncio.Lock())

    def refresh_bridge_client(self, client_id: str) -> None:
        """
        Give a bridge client its Sendspin protocol again, riding on the protocol of its holder.

        For a client id another bridge registered while the client was registered already:
        Sendspin reports no event for that, so its protocol still rides on the protocol of the
        bridge before.

        :param client_id: The bridge client id.
        """
        if holder := self._bridge_holders.get(client_id):
            # also for a refresh that follows one still waiting to register its protocol
            self._bridge_underlying_protocols[client_id] = holder
        event_version = self._begin_client_event(client_id)
        self.mass.create_task(self._handle_client_added(client_id, event_version))

    def register_bridge_static_delay_default(self, client_id: str, default_ms: int) -> None:
        """
        Register a protocol-specific default static delay for a bridge client.

        If the SendspinPlayer already exists, the default is applied immediately;
        otherwise it is stashed and picked up when the player is created.

        :param client_id: The bridge client_id for which the default applies.
        :param default_ms: Model-specific default static delay in milliseconds.
        """
        existing = self.get_protocol(client_id)
        if isinstance(existing, SendspinPlayer):
            existing.static_delay_default_ms = default_ms
            # If no user-set value exists, push the new default to the device now
            # so already-connected clients pick it up without a config edit.
            if self.mass.config.get_protocol_value(client_id, CONF_SENDSPIN_STATIC_DELAY) is None:
                self.mass.create_task(existing._apply_static_delay())
            return
        self._bridge_static_delay_defaults[client_id] = default_ms

    def supports_player_static_delay(self, protocol_id: str) -> bool:
        """
        Return whether a static delay can be read from and written to the given output.

        Never raises. Says nothing about whether the output is available, and the answer
        of a client can change when it reconnects.

        :param protocol_id: Id of the Sendspin protocol to check.
        """
        protocol = self.mass.players.get_protocol(protocol_id)
        return isinstance(protocol, SendspinPlayer) and protocol.supports_static_delay

    def is_player_client_disconnected(self, protocol_id: str) -> bool:
        """
        Return whether the device behind a Sendspin output has dropped its connection.

        Its player stays available for a while after that. Never true for an output
        that is driven in-process, such as a bridge.

        :param protocol_id: Id of the Sendspin protocol to check.
        """
        protocol = self.get_protocol(protocol_id)
        return (
            isinstance(protocol, SendspinBasePlayer)
            and not protocol.api.is_connected
            and not self.server_api.is_external_player(protocol_id)
        )

    def get_player_static_delay_carrier(self, protocol_id: str) -> str | None:
        """
        Return the id of the protocol that carries a Sendspin output now, None for a client.

        :param protocol_id: Id of the Sendspin protocol to inspect.
        :raises PlayerUnavailableError: No available protocol with this id exists.
        :raises UnsupportedFeaturedException: The protocol is not a Sendspin player, or its
            player role does not accept a static delay.
        """
        return self._static_delay_carrier(self._static_delay_player(protocol_id))

    def get_player_static_delay(self, protocol_id: str) -> int:
        """
        Return the static delay a Sendspin output carries now, in milliseconds.

        For a bridged speaker that is the delay of the protocol that carries the output now.

        :param protocol_id: Id of the Sendspin protocol to inspect.
        :raises PlayerUnavailableError: No available protocol with this id exists.
        :raises UnsupportedFeaturedException: The protocol is not a Sendspin player, or its
            player role does not accept a static delay.
        :return: The static delay in effect for this output, which is its model-specific
            default until the user or a calibration sets one.
        """
        player = self._static_delay_player(protocol_id)
        return cast(
            "int",
            player.config.get_value(CONF_SENDSPIN_STATIC_DELAY, player.static_delay_default_ms),
        )

    def store_player_static_delay(
        self, protocol_id: str, delay_ms: int, *, carrier_id: str | None = None
    ) -> bool:
        """
        Store the static delay of a Sendspin output without pushing it to a device.

        A bridge is given it when it registers again. A Sendspin client of its own keeps
        its own delay, which replaces this one when it registers again.

        :param protocol_id: Id of the Sendspin protocol the delay belongs to.
        :param delay_ms: Delay to keep, in whole milliseconds, within 0-5000 inclusive.
        :param carrier_id: Id of the protocol that carried the output when the delay was
            read, None for a Sendspin client of its own.
        :raises InvalidDataError: delay_ms falls outside the supported range.
        :return: Whether the delay is stored, which it is not for an output that only
            exists while its device is connected.
        """
        self._check_static_delay_range(protocol_id, delay_ms)
        return store_static_delay(self.mass, protocol_id, carrier_id, delay_ms)

    async def set_player_static_delay(
        self, protocol_id: str, delay_ms: int, *, carrier_id: str | None = None
    ) -> None:
        """
        Set the static delay of a Sendspin output and push it to the device.

        A static delay advances a player: a larger value makes its sound leave earlier.

        :param protocol_id: Id of the Sendspin protocol to adjust.
        :param delay_ms: Delay to apply, in whole milliseconds, within 0-5000 inclusive.
        :param carrier_id: Id of the protocol the delay belongs to, for a bridged speaker.
            A delay of a protocol that does not carry the output now is stored for when
            it does again, and nothing is pushed. None for whatever carries it now.
        :raises PlayerUnavailableError: No available protocol with this id exists, the
            output is being handed over to another protocol and no carrier was named, or
            nothing is stored of the output to keep the delay of another carrier in.
        :raises UnsupportedFeaturedException: The protocol is not a Sendspin player, or its
            player role does not accept a static delay.
        :raises InvalidDataError: delay_ms falls outside the supported range.
        """
        player = self._static_delay_player(protocol_id)
        self._check_static_delay_range(protocol_id, delay_ms)
        current_carrier_id = self._static_delay_carrier(player)
        # What is stored of an output moves to its next carrier ahead of the client that
        # registers for it. Until then this client still plays over the carrier before,
        # with the delay of that one in the config copy it holds.
        handing_over = current_carrier_id != player.underlying_protocol_id
        if handing_over and carrier_id is None:
            msg = f"Player {protocol_id} is being handed over to another protocol"
            raise PlayerUnavailableError(msg)
        if carrier_id is not None and (handing_over or carrier_id != current_carrier_id):
            self.logger.info(
                "Keeping static delay of %s ms of %s for %s", delay_ms, player.name, carrier_id
            )
            if not store_static_delay(self.mass, protocol_id, carrier_id, delay_ms):
                msg = f"Nothing is stored of player {protocol_id} to keep a static delay in"
                raise PlayerUnavailableError(msg)
            return
        if delay_ms == self.get_player_static_delay(protocol_id):
            return
        self.logger.info("Applying static delay of %s ms to %s", delay_ms, player.name)
        # the stored value, which also updates the config copy the push reads, then the
        # push. Not a config save, which refuses a browser tab or an app.
        self.mass.config.set_protocol_value(protocol_id, CONF_SENDSPIN_STATIC_DELAY, delay_ms)
        if delay_ms != self.get_player_static_delay(protocol_id):
            msg = f"Static delay of {delay_ms} ms did not reach the config of player {protocol_id}"
            raise UnsupportedFeaturedException(msg)
        await player._apply_static_delay()

    def register_bridge_player_type(self, client_id: str, player_type: PlayerType) -> None:
        """
        Pre-register a PlayerType override for a bridge client.

        Called by bridge managers to set the player type for the resulting
        player (e.g. PlayerType.LIGHT for Hue Entertainment bridges).
        """
        self._bridge_player_types[client_id] = player_type

    async def apply_bridge_claim(
        self,
        client_id: str,
        identifiers: dict[IdentifierType, str],
        bridge_hello: ClientHelloPayload,
        underlying_protocol_id: str,
    ) -> bool:
        """
        Post-claim an already-registered SendspinPlayer as a bridge client.

        Used when a bridge manager reaches setup_bridge AFTER the external client
        has already connected on its own (e.g. a JS Cast receiver reconnecting to
        the server before the Chromecast bridge could register). Attaches the
        bridge's protocol-specific identifiers so cross-protocol matching can
        link the SendspinPlayer to its native peer, and replays the bridge
        hello's supported_commands restriction on the player features.

        :param client_id: The Sendspin client_id whose player should be claimed.
        :param identifiers: Protocol-specific identifiers (e.g. CAST_UUID) to
            attach to the player for cross-protocol matching.
        :param bridge_hello: The bridge's intended ClientHelloPayload. Its
            player_support.supported_commands gates which volume/mute features
            the player is allowed to expose.
        :param underlying_protocol_id: The id of the protocol the bridge rides on, whose
            player the claimed client then belongs to.
        :return: True if a matching SendspinPlayer was found and updated.
        """
        player = self.get_protocol(client_id)
        if not isinstance(player, SendspinPlayer):
            return False
        for id_type, id_value in identifiers.items():
            player.device_info.add_identifier(id_type, id_value)
        moves = underlying_protocol_id != player.underlying_protocol_id
        bridge_supported_commands: list[PlayerCommand] = []
        if bridge_hello.player_support:
            bridge_supported_commands = list(bridge_hello.player_support.supported_commands or [])
        player.control_features_pinned = True
        if PlayerCommand.VOLUME in bridge_supported_commands:
            player._attr_supported_features.add(PlayerFeature.VOLUME_SET)
        else:
            player._attr_supported_features.discard(PlayerFeature.VOLUME_SET)
        if PlayerCommand.MUTE in bridge_supported_commands:
            player._attr_supported_features.add(PlayerFeature.VOLUME_MUTE)
        else:
            player._attr_supported_features.discard(PlayerFeature.VOLUME_MUTE)
        # Expose the claimed player as a protocol bridge, not a standalone web
        # player. A JS Cast receiver advertises product_name="Web Browser" and
        # would otherwise be classified as is_builtin_client (a hidden player of its
        # own). As a bridge it is an output of the player of its Cast device.
        player.ride_on(underlying_protocol_id)
        player._attr_role = ProtocolRole.AUDIO
        self.logger.info(
            "Bridge claim applied to existing SendspinPlayer %s (client_id=%s)",
            player.display_name,
            client_id,
        )
        if moves:
            # it belongs to another player now: the one of the protocol it rides on
            await self.mass.players.unregister(client_id)
        await self.mass.players.register(player)
        return True

    async def create_virtual_player(
        self,
        owner_instance_id: str,
        display_name: str,
        player_id: str | None = None,
    ) -> str:
        """
        Create a hidden, server-side virtual Sendspin player.

        A virtual player owns its own PlayerQueue and leads a native Sendspin
        group, but never renders audio itself: the audio stream is delivered to
        the guest players that are attached to it through standard grouping.
        It is hidden from the UI and not exposed to Home Assistant by default,
        and is automatically removed when the owning provider unloads.

        :param owner_instance_id: Instance id of the (loaded) provider that owns
            the virtual player and controls its lifecycle.
        :param display_name: Human readable name for the virtual player.
        :param player_id: Optional stable id for the virtual player; a random id
            is generated when omitted. The id is always prefixed with
            ``VIRTUAL_PLAYER_ID_PREFIX``.
        :return: The player_id of the registered virtual player.
        :raises SetupFailedError: If the virtual player can not be created.
        """
        if (owner := self.mass.get_provider(owner_instance_id)) is None:
            raise SetupFailedError(f"Owner provider {owner_instance_id} is not loaded")
        if owner.instance_id != owner_instance_id and (
            len(self.mass.get_provider_instances(owner.domain)) > 1
        ):
            raise SetupFailedError(
                f"Multiple instances exist for {owner_instance_id}: pass an exact instance id"
            )
        # normalize a provider domain to the actual instance id
        owner_instance_id = owner.instance_id
        if player_id is None:
            player_id = uuid4().hex
        elif not re.fullmatch(r"[a-zA-Z0-9_-]+", player_id):
            raise SetupFailedError(
                f"Invalid player_id {player_id}: only alphanumerics, '_' and '-' are allowed"
            )
        if not player_id.startswith(VIRTUAL_PLAYER_ID_PREFIX):
            player_id = f"{VIRTUAL_PLAYER_ID_PREFIX}{player_id}"
        if player_id in self._virtual_players or self.server_api.get_client(player_id) is not None:
            raise SetupFailedError(f"Virtual player {player_id} already exists")
        # a persisted config may only be reclaimed by the same owner
        stored_owner = self._get_virtual_player_config_owner(player_id)
        if stored_owner is not None and stored_owner != owner_instance_id:
            raise SetupFailedError(f"Virtual player {player_id} is owned by {stored_owner}")
        self._virtual_players[player_id] = owner_instance_id
        try:
            self._register_virtual_player_client(player_id, display_name)
            await self._wait_for_virtual_player(player_id)
        except asyncio.CancelledError:
            await self._cleanup_failed_virtual_player_creation(player_id)
            raise
        except Exception as err:
            await self._cleanup_failed_virtual_player_creation(player_id)
            if isinstance(err, SetupFailedError):
                raise
            raise SetupFailedError(f"Failed to create virtual player {player_id}") from err
        # persist the owner so orphaned configs can be swept after a restart
        self.mass.config.set_protocol_value(player_id, CONF_VIRTUAL_PLAYER_OWNER, owner_instance_id)
        self.logger.info("Virtual player %s created for %s", player_id, owner_instance_id)
        return player_id

    async def remove_virtual_player(self, player_id: str) -> None:
        """
        Remove a virtual Sendspin player and permanently delete its configuration.

        :param player_id: The player_id returned by create_virtual_player.
        :raises ValueError: If the given player_id is not a (known) virtual player.
        """
        if not player_id.startswith(VIRTUAL_PLAYER_ID_PREFIX) or (
            player_id not in self._virtual_players
            and self._get_virtual_player_config_owner(player_id) is None
        ):
            raise ValueError(f"{player_id} is not a virtual player")
        # remove the protocol first so the client removed event handler only finds
        # it gone, also its config when the player was never attached
        await self.mass.players.remove_protocol(player_id)
        if self.server_api.get_client(player_id) is not None:
            await self.server_api.remove_client(player_id)
        self._virtual_players.pop(player_id, None)
        self.logger.info("Virtual player %s removed", player_id)

    def is_virtual_player(self, player_id: str) -> bool:
        """Return whether the given player_id belongs to a registered virtual player."""
        return player_id in self._virtual_players

    async def create_multi_channel_player(
        self,
        name: str,
        speakers: dict[str, tuple[SpeakerChannel, ...]],
        *,
        group_id: str | None = None,
    ) -> Player:
        """
        Combine Sendspin speakers into one new multi-channel player.

        Each speaker loses its own Sendspin protocol to the new player, and a player that has
        no other protocol left goes with it. Speakers combined from the group they report get
        that group back untouched when combining fails. A new player of one speaker on front
        center with a subwoofer plays front left and right on that speaker when it takes
        two-channel audio. In a player with a centre, surround or rear speakers a speaker
        plays any channels of the layout, more than one when it takes audio of that many
        channels.

        :param name: Name of the new player.
        :param speakers: The channels each speaker plays, in the order of its stream, by its
            client id.
        :param group_id: The group id the speakers report, for a set made elsewhere; a new one
            when None.
        :raises InvalidDataError: When the channels make up no layout a player can have, or a
            speaker can not play its channels.
        :raises UnsupportedFeaturedException: When a client is no Sendspin speaker of its own.
        :raises PlayerUnavailableError: When a speaker is not connected.
        """
        if (layout := layout_of(speakers.values())) is None:
            raise InvalidDataError(
                "These speakers make up none of the layouts a multi-channel player can have",
                translation_key="multi_channel_no_layout",
                translation_owner=self.translation_owner,
            )
        members = [self._get_multi_channel_speaker(client_id) for client_id in speakers]
        if group_id is None and layout == ChannelLayout.LAYOUT_1_1:
            # a speaker that takes two channels plays them rather than their mono sum
            speakers = {
                member.protocol_id: STEREO_PAIR
                if channels == (SpeakerChannel.FRONT_CENTER,) and takes_channels(member.api, 2)
                else channels
                for member, channels in zip(members, speakers.values(), strict=True)
            }
        for member, channels in zip(members, speakers.values(), strict=True):
            self._check_speaker_channels(member, channels, layout)
        from_reports = group_id is not None
        group_id = group_id or new_group_id()
        protocol_id = f"{MULTI_CHANNEL_ID_PREFIX}{group_id}"
        values: dict[str, ConfigValueType] = {CONF_MULTI_CHANNEL_GROUP_ID: group_id}
        for number, (member, channels) in enumerate(
            zip(members, speakers.values(), strict=True), start=1
        ):
            values[CONF_SPEAKER_CLIENT_ID.format(n=number)] = member.protocol_id
            values[CONF_SPEAKER_NAME.format(n=number)] = member.display_name
            values[CONF_SPEAKER_CHANNEL.format(n=number)] = [channel.value for channel in channels]
            values[CONF_SPEAKER_OUTPUT_DELAY.format(n=number)] = member.config.get_value(
                CONF_SENDSPIN_STATIC_DELAY, member.static_delay_default_ms
            )
        self.mass.config.create_protocol_record(
            protocol_id,
            provider=self.instance_id,
            player_id=None,
            role=ProtocolRole.NATIVE,
            default_name=name,
        )
        self.mass.config.set(f"{CONF_PLAYER_PROTOCOLS}/{protocol_id}/values", values)
        self._multi_channel_speakers.update(dict.fromkeys(speakers, protocol_id))
        if from_reports:
            self._sets_forming_from_reports.add(protocol_id)
        try:
            self._register_virtual_player_client(
                protocol_id, name, product_name="Multi-channel player"
            )
            player = await self._wait_for_virtual_player(protocol_id)
            await cast("SendspinMultiChannelPlayer", self.get_protocol(protocol_id)).take_speakers()
        except BaseException:
            if from_reports:
                # its speakers come back as players of their own, which would combine them again
                self._failed_reported_groups.add(group_id)
            await self.mass.players.remove_protocol(protocol_id)
            await self.release_multi_channel_player(protocol_id)
            raise
        finally:
            self._sets_forming_from_reports.discard(protocol_id)
        self.logger.info("Multi-channel player %s created", name)
        return player

    async def add_multi_channel_speakers(
        self, protocol_id: str, speakers: dict[str, tuple[SpeakerChannel, ...]]
    ) -> None:
        """
        Add Sendspin speakers to a multi-channel player, each on channels of its own.

        Each speaker loses its own Sendspin protocol to the player, and a player that has no
        other protocol left goes with it. When one of them is refused, none is added.

        :param protocol_id: Id of the protocol of the multi-channel player.
        :param speakers: The channels each speaker plays, in the order of its stream, by its
            client id.
        :raises UnsupportedFeaturedException: When the player is no multi-channel player of
            this provider, or a client is no Sendspin speaker of its own.
        :raises PlayerUnavailableError: When a speaker is not connected.
        :raises InvalidDataError: When the channels make up no layout a player can have, or a
            speaker can not play its channels.
        """
        await self._add_speakers_to_set(protocol_id, speakers, from_reports=False)

    async def remove_multi_channel_speakers(
        self, protocol_id: str, numbers: tuple[int, ...]
    ) -> None:
        """
        Let speakers of a multi-channel player go, which plays on with its other speakers.

        A speaker that is connected registers as a Sendspin client of its own again, one that
        is away does so when it connects. When one of them can not go, all of them stay.

        :param protocol_id: Id of the protocol of the multi-channel player.
        :param numbers: The number of each speaker in the record of the player.
        :raises UnsupportedFeaturedException: When the player is no multi-channel player of
            this provider.
        :raises InvalidDataError: When the player has no such speaker, or its other speakers
            make up no layout a player can have.
        """
        set_player = self._get_multi_channel_player(protocol_id)
        client_ids = set_player.remove_speakers(numbers)
        for client_id in client_ids:
            del self._multi_channel_speakers[client_id]
            await self._release_speaker(client_id, group_id_of(protocol_id))
        # the speakers that stay hold the group of the player as it is now
        set_player.store_group()
        await self._signal_multi_channel_config_updated(set_player)
        self.logger.info(
            "Speaker %s removed from multi-channel player %s",
            ", ".join(client_ids),
            set_player.display_name,
        )

    async def release_multi_channel_player(self, protocol_id: str) -> None:
        """
        Let the speakers of a multi-channel player go, as the player is removed for good.

        A speaker that is connected registers as a Sendspin client of its own again, one that
        is away does so when it connects.

        :param protocol_id: Id of the protocol of the multi-channel player.
        """
        speaker_ids = [
            client_id
            for client_id, set_id in self._multi_channel_speakers.items()
            if set_id == protocol_id
        ]
        for client_id in speaker_ids:
            del self._multi_channel_speakers[client_id]
        if self.server_api.get_client(protocol_id) is not None:
            await self.server_api.remove_client(protocol_id)
        # a group Music Assistant did not store stays on the speakers of a set it failed to combine
        group_id = (
            None if protocol_id in self._sets_forming_from_reports else group_id_of(protocol_id)
        )
        for client_id in speaker_ids:
            await self._release_speaker(client_id, group_id)
        self.logger.info("Multi-channel player %s removed", protocol_id)

    def get_multi_channel_layouts(self) -> dict[ChannelLayout, tuple[SpeakerChannel, ...]]:
        """Return the layouts of a multi-channel player, each with its channels in order."""
        return dict(LAYOUT_CHANNELS)

    def get_multi_channel_candidates(self) -> list[str]:
        """Return the client ids of the speakers that can go up in a new multi-channel player."""
        return [
            protocol.protocol_id
            for protocol in self.protocols
            if self._multi_channel_refusal(protocol.protocol_id) is None
        ]

    def get_multi_channel_candidate_channel_counts(self, protocol_id: str) -> list[int]:
        """
        Return how many channels a speaker can play together, each count in ascending order.

        :param protocol_id: The client id of a speaker that can go up in a multi-channel player.
        """
        return playable_channel_counts(self._get_multi_channel_speaker(protocol_id).api)

    async def get_client_session_format(
        self, client_id: str, start_streamdetails: StreamDetails
    ) -> tuple[SendspinAudioFormat, AudioCodec] | None:
        """
        Return the Sendspin format and codec a client plays in a session starting with an item.

        A speaker of a multi-channel player follows the sample rate of that player.

        :param client_id: The client id.
        :param start_streamdetails: Stream details of the first item of the session.
        :return: The format and codec, or None when the format of the client does not follow
            the session.
        """
        if (protocol_id := self.multi_channel_player_of(client_id)) is not None:
            set_player = self.get_protocol(protocol_id)
            if isinstance(set_player, SendspinMultiChannelPlayer) and set_player.plays_with(
                client_id
            ):
                return await set_player.get_speaker_session_format(client_id, start_streamdetails)
            return None
        player = self.get_protocol(client_id)
        if isinstance(player, SendspinPlayer):
            return await player.get_session_format(start_streamdetails)
        return None

    def multi_channel_player_of(self, client_id: str) -> str | None:
        """
        Return the protocol id of the multi-channel player a speaker belongs to.

        :param client_id: The client id of the speaker.
        """
        return self._multi_channel_speakers.get(client_id)

    def write_group(
        self,
        client: SendspinClient,
        group: MultichannelGroup,
        layout: ChannelLayout | None,
        *,
        edited: bool = False,
    ) -> None:
        """
        Store the multichannel group of a set on a speaker of it that lets a server store it.

        A speaker is not sent the group it was sent last over its connection again. While
        nothing was sent to it over that connection, it gets none it reports already, and a
        group that was not changed here only when it reports another group or other channels.

        :param client: The client of the speaker.
        :param group: The group.
        :param layout: The layout the speakers of the set make together.
        :param edited: The set was changed here, so the speaker gets the name of the group too,
            and the names its channels have in that layout.
        """
        reported = reported_group(client)
        if client.client_id not in self._sent_groups and (
            reported == group if edited else report_agrees(reported, group, layout)
        ):
            return
        self._send_group(client, group)

    def is_silent_client(self, client_id: str) -> bool:
        """
        Return whether a client renders no audio.

        That is a virtual or a multi-channel player, or a client without the player role,
        such as a display or a visualizer.

        :param client_id: The client id.
        """
        if client_id in self._virtual_players or client_id.startswith(MULTI_CHANNEL_ID_PREFIX):
            return True
        client = self.server_api.get_client(client_id)
        return client is not None and not has_role_family("player", client.negotiated_role_ids)

    def layout_owner(self, client_id: str) -> PlayerProtocol | None:
        """
        Return the protocol that has the layout a client plays in.

        That is its multi-channel player for a speaker that is in the group of that player,
        and the protocol of the client itself otherwise.

        :param client_id: The client id.
        """
        if (
            (protocol_id := self._multi_channel_speakers.get(client_id)) is not None
            and isinstance(set_player := self.get_protocol(protocol_id), SendspinMultiChannelPlayer)
            and set_player.plays_with(client_id)
        ):
            return set_player
        return self.get_protocol(client_id)

    def speaker_output(self, client_id: str) -> SpeakerOutput:
        """
        Return what a client plays, and the protocol whose output settings it plays with.

        A speaker of a multi-channel player plays with the settings of that player, while it
        is in the group of that player.

        :param client_id: The client id.
        """
        owner = self.layout_owner(client_id)
        if isinstance(owner, SendspinMultiChannelPlayer) and owner.protocol_id != client_id:
            return owner.speaker_output(client_id)
        return SpeakerOutput(client_id)

    def is_held_elsewhere(self, client_id: str) -> bool:
        """Return whether another server holds this client."""
        return client_id in self._held_elsewhere and client_id not in self._refused_here

    def is_held_unapproved(self, client_id: str) -> bool:
        """Return whether the client is held elsewhere or refused us, unpaired and unapproved."""
        return client_id in self._held_unapproved

    def is_held_unpaired(self, client_id: str) -> bool:
        """Return whether the client is held elsewhere or refused us, and is not paired here."""
        return client_id in self._held_elsewhere and client_id not in self._held_paired

    def refused_reason(self, client_id: str) -> GoodbyeReason | None:
        """Return why this client refused this server, while it will not reconnect on its own."""
        return self._refused_here.get(client_id)

    def get_pin_session(self, client_id: str) -> PinPairingSession | None:
        """Return the in-flight or just-finished PIN pairing session for a client."""
        return self._pin_sessions.get(client_id)

    def clear_pin_session(self, client_id: str) -> None:
        """Drop a finished PIN pairing session (after its outcome has been shown)."""
        session = self._pin_sessions.get(client_id)
        if session is not None and session.finished:
            self._cancel_pin_idle_timeout(client_id)
            self._pin_sessions.pop(client_id, None)

    async def start_pin_pairing(self, client_id: str) -> PinPairingSession:
        """
        Begin (or retry in place) an operator PIN pairing attempt with a connected or held client.

        Returns once the client has asked for the PIN, the attempt has failed, or a short
        feedback window has elapsed, so the caller's first render reflects whether the
        device-side pairing gesture is still pending. The attempt keeps running until the PIN
        is supplied via submit_pin (or it times out / is cancelled). A session left retryable
        by a failed attempt is resumed in place, preserving the picked method.
        """
        session = self._pin_sessions.get(client_id)
        if session is not None and session.can_retry:
            self._begin_pin_attempt(session)
            await self._pin_request_feedback(session)
            return session
        if session is not None and session.attempt_running:
            return session
        client = self.server_api.get_client(client_id)
        # A disconnected client keeps its last hello, so info alone does not prove it is connected.
        # A held one is dialed for the pairing, at the address this server dialed it before.
        info = None
        if client is not None and (
            client.is_connected
            or (
                client_id in self._held_elsewhere
                and self.server_api.get_client_url(client_id) is not None
            )
        ):
            info = client.info_or_none
        if info is None:
            raise SecurityActionError("pairing_error_not_connected")
        offered = effective_pair_methods(info)
        method = self._pick_pin_method(offered)
        session = PinPairingSession(
            client_id=client_id,
            method=method,
            pin_future=self.mass.loop.create_future(),
        )
        self._pin_sessions[client_id] = session
        self._begin_pin_attempt(session)
        await self._pin_request_feedback(session)
        return session

    def submit_pin(self, client_id: str, pin: str) -> None:
        """Deliver the operator-entered PIN to the in-flight pairing attempt."""
        session = self._pin_sessions.get(client_id)
        if session is None or session.task is None:
            raise SecurityActionError("pairing_error_no_pin_session")
        if not session.pin_future.done():
            session.pin_rejected_event.clear()
            session.pin_future.set_result(pin.strip())

    async def cancel_pin_pairing(self, client_id: str) -> None:
        """Abort an in-flight or parked PIN pairing session, restoring normal service."""
        session = self._pin_sessions.pop(client_id, None)
        if session is None:
            return
        self._cancel_pin_idle_timeout(client_id)
        await self._end_pairing_quietly(client_id)
        if session.task is not None:
            client = self.server_api.get_client(client_id)
            if client is None or client.connection is None:
                # end_pairing only reaches an attached connection, so withdraw a pairing dial.
                session.task.cancel()
            await asyncio.wait((session.task,))
        await self._refresh_player(client_id)

    async def pair_with_token(
        self, client_id: str, token_value: str, owner: str | None = None
    ) -> None:
        """
        Pair a connected or held client using its pasted pairing token.

        :param client_id: The client to pair.
        :param token_value: The client's pairing token.
        :param owner: Application-defined authorization id to bind the pairing to;
            ``None`` is a standalone pairing.
        """
        session = self._pin_sessions.get(client_id)
        if session is not None and session.attempt_running:
            raise SecurityActionError("pairing_error_concurrent")
        try:
            token = decode_psk_token(token_value)
        except ValueError as err:
            raise SecurityActionError("pairing_error_token_invalid") from err
        if token.client_id != self.pairing_id(client_id):
            raise SecurityActionError("pairing_error_token_mismatch")
        try:
            await self.server_api.initiate_pairing(
                client_id,
                PairingAttempt(
                    PairMethod.PAIRING_PSK,
                    client_id=token.client_id,
                    pairing_psk=token.pairing_psk,
                    owner=owner,
                ),
            )
        except PairingAbortError:
            # Token pairing is single-shot; unpark the connection before surfacing the failure.
            await self._end_pairing_quietly(client_id)
            raise
        except HandshakeAbortedError as err:
            # A client that does not recognize the token's PSK closes the connection
            # without an application-level error (spec); the server has disconnected it.
            raise PairingError(
                "the token was rejected by the device; make sure it is correct"
            ) from err
        except ValueError as err:
            # A held device that this server has no address to dial at.
            raise SecurityActionError("pairing_error_generic") from err
        await self._refresh_player(client_id)

    async def unpair_client(self, client_id: str) -> None:
        """Drop the pairing with a connected client (both sides forget the credential)."""
        await self.server_api.unpair(client_id)
        await self._refresh_player(client_id)

    async def set_unpaired_approval(
        self, client_id: str, enabled: bool, *, allow_input: bool = False
    ) -> None:
        """
        Approve or revoke unpaired (unauthenticated) playback for a client.

        :param client_id: The client to approve or revoke.
        :param enabled: Whether the client may play without pairing.
        :param allow_input: Whether an approved client may also send its audio input.
        """
        if enabled:
            await self.server_api.approve_unpaired(
                client_id, approved_roles=frozenset({"source"} if allow_input else ())
            )
            # A device that refused this server only comes back when dialed.
            if client_id in self._refused_here and (
                url := self.server_api.get_client_url(client_id)
            ):
                self.server_api.connect_to_client(url)
        else:
            await self.server_api.revoke_unpaired(client_id)
        await self._refresh_player(client_id)

    async def on_protocol_removed(self, protocol_id: str) -> None:
        """Drop the pairing and guest approval of a removed player's device."""
        # also reached for a bridge whose underlying protocol was never set up again
        await self.forget_bridge_receiver(protocol_id)
        if await self.server_api.pairing_store.record_by_client_id(protocol_id) is not None:
            await self._drop_pairing(protocol_id)
            self.logger.info(
                "Removed the pairing of client %s: its player was removed", protocol_id
            )
        await self.server_api.revoke_unpaired(protocol_id)
        await self._refresh_player(protocol_id)

    async def pair_web_player(self, pairing_token: str) -> None:
        """
        Pair the built-in web player that minted the given pairing token.

        :param pairing_token: The calling web player's version 0 pairing token.
        """
        # The token names the client it belongs to, so this works on every transport,
        # including Ingress where the session carries no client id at all.
        try:
            client_id = decode_psk_token(pairing_token).client_id
        except ValueError as err:
            raise InvalidCommand(
                "The pairing token is not valid",
                translation_key="pairing_error_token_invalid",
                translation_owner=self.translation_owner,
            ) from err
        player = await self._await_connected_client(client_id)
        if not player.is_builtin_client:
            raise InvalidCommand(f"Client {client_id} is not a built-in client")
        security = player.api.connection_security
        # An unencrypted client cannot hold a pairing, same as the setup flow refuses it
        if security is None:
            return
        record = await self.server_api.pairing_store.record_by_client_id(client_id)
        # The pairing is bound to the caller's account: a guest's ends with their
        # session or access, a full user's with their account. Only pairings made
        # through the settings/setup flow are standalone.
        user = get_current_user()
        owner = credential_owner(user) if user is not None else None
        # We already paired this web player so no action needed. A record on its own is not
        # enough: the client can have lost its half, leaving a record it cannot authenticate.
        # A record bound to another account is re-paired instead (a browser keeps its
        # identity across logins), so the lifetime always follows the current caller.
        if (
            security.psk_category is PskCategory.LONG_TERM
            and record is not None
            and (record.owner is None or record.owner == owner)
        ):
            return
        try:
            await self.pair_with_token(client_id, pairing_token, owner=owner)
        except (
            SecurityActionError,
            PairingError,
            HandshakeAbortedError,
            TimeoutError,
            OSError,
        ) as err:
            # Report the reason without the request, which carries the pairing token.
            alert = error_alert(err)
            raise InvalidCommand(
                f"Cannot pair web player {client_id}",
                translation_key=alert.key,
                translation_args=alert.params,
                translation_owner=self.translation_owner,
            ) from err
        # The handshake takes a moment, in which an eviction can have missed this record.
        if owner is not None and not await _owner_has_access(owner, self.mass.webserver.auth):
            await self._evict_pairings_for_owner(owner)

    async def loaded_in_mass(self) -> None:
        """Call after the provider has been loaded."""
        await super().loaded_in_mass()
        self.unregister_cbs.append(
            self.mass.register_api_command(
                "sendspin/pair_web_player",
                self.pair_web_player,
                # Guests pair their own web player too, since party mode plays through Sendspin.
                required_scope=Scope.PLAYERS_READ,
            )
        )
        # Pairings bound to a user's access must not outlive it (guest access switched
        # off, account deleted, all sessions revoked).
        self.unregister_cbs.append(
            self.mass.webserver.auth.subscribe_user_access_revoked(self._on_user_access_revoked)
        )
        await self._remove_orphan_virtual_player_configs()
        self.sources.start()
        await self.calibration.start()
        # the speakers of the stored multi-channel players are known before any of them connects
        self._restore_multi_channel_players()
        zeroconf_interfaces: list[str] | None = None
        # a specific bind IP keeps the Sendspin mDNS on that address
        if self.mass.streams.bind_ip in WILDCARD_BIND_IPS:
            use_all_interfaces = (
                self.mass.config.get_raw_core_config_value(
                    "discovery", CONF_ZEROCONF_INTERFACES, "default"
                )
                == "all"
            )
            # looked up on each load, so a reload picks up the current addresses
            interfaces = get_zeroconf_args(use_all_interfaces)["interfaces"]
            if isinstance(interfaces, list):
                # the Sendspin server runs its mDNS on IPv4 only
                zeroconf_interfaces = [
                    ip for ip in interfaces if isinstance(ip_address(ip), IPv4Address)
                ] or None
        # Start server for handling incoming Sendspin connections from clients
        # and mDNS discovery of new clients
        try:
            await self.server_api.start_server(
                port=self.server_port,
                host=self.mass.streams.bind_ip,
                advertise_addresses=[self.mass.streams.publish_ip],
                zeroconf_interfaces=zeroconf_interfaces,
            )
        except OSError as err:
            self._server_start_failed = True
            # without its listener every Sendspin player fails silently,
            # so surface this as a provider error the user can see
            self.unload_with_error(
                SetupFailedError(
                    f"Could not start the Sendspin server on port {self.server_port}: {err}"
                )
            )
            return
        for address in self._manual_ip_config:
            try:
                url = _manual_client_url(address)
            except ValueError as err:
                self.logger.warning(
                    "Ignoring invalid manual Sendspin client address %s: %s", address, err
                )
                continue
            self.logger.debug("Connecting to manually configured Sendspin client at %s", url)
            self.server_api.connect_to_client(url, retry_initial_connection=True)

    async def unload(self, is_removed: bool = False) -> None:
        """
        Handle unload/close of the provider.

        Called when provider is deregistered (e.g. MA exiting or config reloading).

        :param is_removed: True when the provider is removed from the configuration.
        """
        self._unloading = True
        # first, while the speakers of a running calibration can still be given back
        await self.calibration.close()
        # call_later timers are not swept by mass.stop(), so cancel them explicitly here.
        for session in self._pin_sessions.values():
            if session.task is not None:
                session.task.cancel()
            self._cancel_pin_idle_timeout(session.client_id)
        self._pin_sessions.clear()
        for client_id in self._pending_pairing_evictions:
            self.mass.cancel_timer(_evict_session_pairing_task_id(client_id))
        self._pending_pairing_evictions.clear()
        self._hass_auto_pairer.close()
        self._local_auto_pairer.close()
        self._bridge_receiver_pairer.close()
        await self.sources.stop()
        if self._running_pairing_evictions:
            await asyncio.gather(*self._running_pairing_evictions, return_exceptions=True)
        # Stop the Sendspin server. A failed start already cleaned up after itself,
        # and closing it then raises (aiosendspin keeps a stale site reference).
        if not self._server_start_failed:
            await self.server_api.close()

        for cb in self.unregister_cbs:
            cb()
        self.unregister_cbs = []
        for remove_listener in self._report_listeners.values():
            remove_listener()
        self._report_listeners.clear()
        self._client_event_task_counts.clear()
        self._client_event_versions.clear()
        self._clients_to_add_after_event.clear()
        self._virtual_players.clear()
        self._multi_channel_speakers.clear()
        self._released_speakers.clear()
        self._sent_groups.clear()
        self._bridge_waiters.clear()

    async def get_audio_sources(self) -> list[AudioSource]:
        """Return the line-ins of the connected and approved held clients, and the calibration track."""
        return [*await self.sources.get_audio_sources(), self.calibration.audio_source]

    def get_player_input_sources(self, player_id: str) -> list[AudioSource]:
        """Return the line-in of the Sendspin client of the given player."""
        return self.sources.get_player_input_sources(player_id)

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Return the StreamDetails of a Sendspin line-in, or of the calibration track."""
        if item_id == CALIBRATION_SOURCE_ID:
            return self.calibration.get_stream_details()
        return await self.sources.get_stream_details(item_id, media_type)

    async def on_source_selected(
        self, source_id: str, player_id: str, owner_player_id: str, stream_session_id: str
    ) -> None:
        """Claim a Sendspin line-in and ask its client to start streaming."""
        if source_id == CALIBRATION_SOURCE_ID:
            self.calibration.on_source_selected(owner_player_id, stream_session_id)
            return
        await self.sources.on_source_selected(
            source_id, player_id, owner_player_id, stream_session_id
        )

    async def on_source_unselected(
        self, source_id: str, owner_player_id: str, stream_session_id: str
    ) -> None:
        """Release a Sendspin line-in when its stream is torn down."""
        if source_id == CALIBRATION_SOURCE_ID:
            self.calibration.on_source_unselected(owner_player_id, stream_session_id)
            return
        await self.sources.on_source_unselected(source_id, owner_player_id, stream_session_id)

    def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """Return the PCM of a Sendspin line-in or the calibration track; neither can seek."""
        if streamdetails.item_id == CALIBRATION_SOURCE_ID:
            return self.calibration.get_audio_stream()
        return self.sources.get_audio_stream(streamdetails)

    def get_audio_source_timing(self, streamdetails: StreamDetails) -> LiveTiming | None:
        """Return the play times of a Sendspin line-in; the calibration track has none."""
        return self.sources.get_timing(streamdetails.item_id)

    def on_audio_source_silence(
        self,
        streamdetails: StreamDetails,
        stream: AsyncGenerator[bytes],
        position: int,
        frames: int,
    ) -> None:
        """Account for silence the server inserts while a line-in sends nothing."""
        self.sources.on_silence(stream, position, frames)

    def _static_delay_player(self, protocol_id: str) -> SendspinPlayer:
        """
        Return the Sendspin player behind a static delay read or write.

        :param protocol_id: Id of the Sendspin protocol to resolve.
        :raises PlayerUnavailableError: No available protocol with this id exists.
        :raises UnsupportedFeaturedException: The protocol is not a Sendspin player, or its
            player role does not accept a static delay.
        """
        player = self.mass.players.get_protocol(protocol_id)
        if player is None or not player.available:
            msg = f"Player {protocol_id} is not available"
            raise PlayerUnavailableError(msg)
        if not isinstance(player, SendspinPlayer):
            msg = f"Player {protocol_id} is not a Sendspin player"
            raise UnsupportedFeaturedException(msg)
        # A player whose role won't take a static delay has no config entry for it, so a
        # write would report success while changing nothing and a read would only ever
        # see the default.
        if not player.supports_static_delay:
            msg = f"Player {protocol_id} does not accept a Sendspin static delay"
            raise UnsupportedFeaturedException(msg)
        return player

    def _static_delay_carrier(self, player: SendspinPlayer) -> str | None:
        """
        Return the id of the protocol the stored static delay of an output belongs to.

        :param player: The Sendspin player of the output.
        :return: The id of the carrier, None for a Sendspin client of its own.
        """
        if (live_carrier_id := player.underlying_protocol_id) is None:
            return None
        # what is stored names the next carrier ahead of the client during a hand-over
        return stored_carrier_of(self.mass, player.protocol_id) or live_carrier_id

    @staticmethod
    def _check_static_delay_range(protocol_id: str, delay_ms: int) -> None:
        """
        Raise when a static delay falls outside the range Sendspin carries.

        :param protocol_id: Id of the Sendspin protocol the delay is for.
        :param delay_ms: The delay to check, in milliseconds.
        :raises InvalidDataError: delay_ms falls outside the supported range.
        """
        if not MIN_SENDSPIN_STATIC_DELAY <= delay_ms <= MAX_SENDSPIN_STATIC_DELAY:
            msg = (
                f"Static delay {delay_ms} ms for player {protocol_id} is outside the supported "
                f"range of {MIN_SENDSPIN_STATIC_DELAY}-{MAX_SENDSPIN_STATIC_DELAY} ms"
            )
            raise InvalidDataError(msg)

    def _set_aiosendspin_log_level(self) -> None:
        """Keep aiosendspin's (very chatty) logging quiet unless verbose logging is enabled."""
        # aiosendspin logs every protocol message of every client session at debug
        # level, so only pass that through when verbose logging is enabled
        if self.logger.isEnabledFor(VERBOSE_LOG_LEVEL):
            logging.getLogger("aiosendspin").setLevel(logging.DEBUG)
        else:
            logging.getLogger("aiosendspin").setLevel(self.logger.level + 10)

    def _streams_audio(self) -> bool:
        """Return whether the Sendspin server streams audio to any of its groups."""
        return any(client.group.has_active_stream for client in self.server_api.clients)

    def _add_client_without_protocol(self, client_id: str) -> None:
        """Add a client that has no protocol, unless its player does not want one."""
        # a speaker of a multi-channel player is left to that player
        if self.get_protocol(client_id) is not None or client_id in self._multi_channel_speakers:
            return
        if client_id in self._client_event_versions:
            # its add, update or removal that is being handled may be past its checks already,
            # so the client is looked at again once that is done
            self._clients_to_add_after_event.add(client_id)
            return
        if not self.mass.players.wants_protocol(client_id):
            return
        event_version = self._begin_client_event(client_id)
        self.mass.create_task(self._handle_client_added(client_id, event_version))

    def _begin_client_event(self, client_id: str) -> int:
        """Increment version and in-flight task count for a client event."""
        version = self._client_event_versions.get(client_id, 0) + 1
        self._client_event_versions[client_id] = version
        self._client_event_task_counts[client_id] = (
            self._client_event_task_counts.get(client_id, 0) + 1
        )
        return version

    def _finish_client_event(self, client_id: str) -> None:
        """Drop in-flight bookkeeping and prune version state when idle."""
        task_count = self._client_event_task_counts.get(client_id, 0)
        if task_count <= 1:
            self._client_event_task_counts.pop(client_id, None)
            self._client_event_versions.pop(client_id, None)
            if client_id in self._clients_to_add_after_event:
                self._clients_to_add_after_event.discard(client_id)
                client = self.server_api.get_client(client_id)
                if client is not None and (
                    client.is_connected or self.server_api.is_external_player(client_id)
                ):
                    self._add_client_without_protocol(client_id)
            return
        self._client_event_task_counts[client_id] = task_count - 1

    def _is_current_client_event(self, client_id: str, event_version: int) -> bool:
        """Return True if the event version is still the latest for the client."""
        return self._client_event_versions.get(client_id) == event_version

    async def _apply_hass_esphome_enrichment(self, players: Sequence[SendspinBasePlayer]) -> None:
        """
        Apply Home Assistant-sourced enrichment to ESPHome-backed Sendspin players.

        Applies the HA display name. Players are correlated by the MAC address they
        report.
        """
        mac_players = [
            (player, mac_address)
            for player in players
            if (mac_address := _reported_mac_address(player))
        ]
        if not mac_players:
            return
        hass = cast("HomeAssistantProvider | None", self.mass.get_provider("hass"))
        if hass is None or not hass.available:
            return
        try:
            device_infos = await hass.get_media_player_device_infos(
                [mac_address for _, mac_address in mac_players], platform="esphome"
            )
        except Exception as err:  # noqa: BLE001 - the home assistant enrichment is optional
            self.logger.warning("Failed to apply Home Assistant enrichment: %s", err)
            return
        for player, mac_address in mac_players:
            device_info = device_infos.get(mac_address)
            if device_info is not None and device_info["name"]:
                player._attr_name = device_info["name"]

    async def _refresh_hass_esphome_enrichment(self) -> None:
        """Re-apply the HA enrichment to all registered players that report a MAC address (in place)."""
        players = [
            player
            for player in self.protocols
            if isinstance(player, SendspinBasePlayer) and _reported_mac_address(player)
        ]
        if not players:
            return
        await self._apply_hass_esphome_enrichment(players)
        for player in players:
            player.update_state()

    def _create_player(
        self,
        client_id: str,
        sendspin_client: SendspinClient,
        existing_player: PlayerProtocol | None,
        initial_hello: ClientHelloPayload | None = None,
    ) -> SendspinBasePlayer:
        """
        Create the appropriate player class based on client roles.

        Priority: player role -> SendspinPlayer, metadata role -> DISPLAY,
        visualizer role -> VISUALIZER, source role -> SendspinSourcePlayer,
        artwork role -> DISPLAY, color role -> LIGHT, controller role -> CONTROLLER.
        Bridge-registered type overrides the default.
        """
        extra_ids = self._bridge_identifiers.pop(client_id, None)
        bridge_player_type = self._bridge_player_types.pop(client_id, None)
        underlying_protocol_id = self._bridge_underlying_protocols.pop(client_id, None)
        if underlying_protocol_id is None and existing_player is not None:
            underlying_protocol_id = existing_player.underlying_protocol_id
        if underlying_protocol_id is None:
            # a bridge client that connects before its bridge is set up, such as a Cast
            # receiver app that reconnects first after a restart
            stored_underlying_id = self.mass.config.get_protocol_value(
                client_id, CONF_UNDERLYING_PLAYER_ID
            )
            if isinstance(stored_underlying_id, str):
                underlying_protocol_id = stored_underlying_id
        # a bridge that takes over the client of another bridge brings its own controls and
        # default delay
        previous_player = (
            existing_player
            if isinstance(existing_player, SendspinPlayer)
            and existing_player.underlying_protocol_id == underlying_protocol_id
            else None
        )
        static_delay_default_ms = self._bridge_static_delay_defaults.pop(client_id, None)
        if static_delay_default_ms is None and previous_player is not None:
            static_delay_default_ms = previous_player.static_delay_default_ms

        # Select on negotiated (not active) roles: activation follows pairing/trust state,
        # which must not change the player class.
        negotiated_families = {
            role_family(role_id) for role_id in sendspin_client.negotiated_role_ids
        }
        has_player_role = "player" in negotiated_families
        has_metadata_role = "metadata" in negotiated_families
        has_visualizer_role = "visualizer" in negotiated_families

        player: SendspinBasePlayer
        if client_id.startswith(MULTI_CHANNEL_ID_PREFIX):
            player = SendspinMultiChannelPlayer(self, client_id, initial_hello=initial_hello)
        elif has_player_role:
            audio_player = SendspinPlayer(self, client_id, initial_hello=initial_hello)
            if previous_player is not None:
                audio_player.preserve_control_features_from(previous_player)
            player = audio_player
        elif has_metadata_role or has_visualizer_role:
            default_type = PlayerType.DISPLAY if has_metadata_role else PlayerType.VISUALIZER
            viz_player = SendspinVisualizerPlayer(self, client_id, initial_hello=initial_hello)
            viz_player._attr_type = bridge_player_type or default_type
            player = viz_player
        elif "source" in negotiated_families:
            # Capture-only device: a SendspinPlayer here would advertise playback it
            # cannot do. It registers as an audio input instead.
            player = SendspinSourcePlayer(self, client_id, initial_hello=initial_hello)
        elif negotiated_families & {"artwork", "color", "controller"}:
            # Without an audio sink it can follow a group but never play or lead one.
            default_type = (
                PlayerType.DISPLAY
                if "artwork" in negotiated_families
                else PlayerType.LIGHT
                if "color" in negotiated_families
                else PlayerType.CONTROLLER
            )
            viz_player = SendspinVisualizerPlayer(self, client_id, initial_hello=initial_hello)
            viz_player._attr_type = bridge_player_type or default_type
            player = viz_player
        else:
            audio_player = SendspinPlayer(self, client_id, initial_hello=initial_hello)
            if previous_player is not None:
                audio_player.preserve_control_features_from(previous_player)
            player = audio_player

        if extra_ids:
            for id_type, id_value in extra_ids.items():
                player.device_info.add_identifier(id_type, id_value)
        if underlying_protocol_id is not None:
            player.ride_on(underlying_protocol_id)
        if static_delay_default_ms is not None and isinstance(player, SendspinPlayer):
            player.static_delay_default_ms = static_delay_default_ms
        player._attr_role = (
            ProtocolRole.NATIVE if player.session_only else self._device_role(player)
        )
        return player

    @staticmethod
    def _pick_pin_method(offered: Collection[PairMethod]) -> PairMethod:
        """Select the usable PIN method from the client's offer."""
        for method in (PairMethod.DYNAMIC_PAIRING_CODE, PairMethod.STATIC_PAIRING_CODE):
            if method in offered:
                return method
        raise SecurityActionError("pairing_error_no_pin_method")

    def _begin_pin_attempt(self, session: PinPairingSession) -> None:
        """Start or restart a pairing attempt for the session, resetting per-attempt state."""
        self._cancel_pin_idle_timeout(session.client_id)
        session.error = None
        session.retryable = False
        session.pin_request_event.clear()
        session.gesture_event.clear()
        session.pin_rejected_event.clear()
        if session.pin_future.done():
            session.pin_future = self.mass.loop.create_future()
        session.task = self.mass.create_task(self._run_pin_pairing(session))

    async def _pin_request_feedback(self, session: PinPairingSession) -> None:
        """Wait briefly for the attempt to reach the PIN wait (or end), for an accurate render."""
        if session.task is None:
            return
        waiter = self.mass.create_task(session.wait_first_message())
        try:
            await asyncio.wait((waiter,), timeout=PIN_REQUEST_FEEDBACK_TIMEOUT)
        finally:
            waiter.cancel()

    async def _run_pin_pairing(self, session: PinPairingSession) -> None:
        """Run one PIN pairing attempt, classifying the outcome for the UI."""

        def pin_provider() -> asyncio.Future[str]:
            # Invoked once the client's pair-init has arrived (post-gesture), then again for
            # every dynamic PIN round the device starts after rejecting the submitted PIN.
            if session.pin_request_event.is_set():
                session.pin_future = self.mass.loop.create_future()
                session.pin_rejected_event.set()
            session.pin_request_event.set()
            return session.pin_future

        def on_pair_pending(_message: str | None) -> None:
            session.gesture_event.set()

        try:
            await self.server_api.initiate_pairing(
                session.client_id,
                PairingAttempt(
                    session.method,
                    pairing_code_provider=pin_provider,
                    pairing_format=PairingCodeFormat.DIGITS
                    if session.method is PairMethod.DYNAMIC_PAIRING_CODE
                    else None,
                    on_pair_pending=on_pair_pending,
                ),
            )
        except (PairingTimeoutError, InvalidPairingCodeError) as err:
            # The device never answered or the PIN was malformed; aiosendspin cancelled the
            # attempt in band and left pairing, so the connection is still usable and a retry
            # can start afresh.
            session.error = err
            self.logger.debug("PIN pairing with %s did not complete: %s", session.client_id, err)
            session.retryable = True
            self._arm_pin_idle_timeout(session)
        except PairingAbortError as err:
            if (
                isinstance(err, LocalPairingAbortError)
                and err.reason is PairAbortReason.USER_CANCELLED
            ):
                # Our own end_pairing cancelled this attempt; the connection is already restored.
                return
            session.error = err
            self.logger.debug("PIN pairing with %s aborted: %s", session.client_id, err)
            session.retryable = True
            self._arm_pin_idle_timeout(session)
        except Exception as err:  # noqa: BLE001 - library code, any other failure ends the pairing
            # A non-abort failure: the server has already disconnected the client.
            session.error = err
            self.logger.debug("PIN pairing with %s failed: %s", session.client_id, err)
        else:
            await self._refresh_player(session.client_id)
        finally:
            if not session.pin_future.done():
                session.pin_future.cancel()

    def _spoken_pin_languages(self) -> tuple[str, ...]:
        """
        Return the language preference for a spoken dynamic PIN, most preferred first.

        The metadata locale is the only server-wide language setting, so it stands in for the
        operator's own preference.
        """
        locale = self.mass.metadata.locale.replace("_", "-")
        language = locale.split("-")[0]
        return (locale, language) if language != locale else (locale,)

    def _arm_pin_idle_timeout(self, session: PinPairingSession) -> None:
        """Schedule restoration of the connection if a failed attempt is left unretried."""
        self.mass.call_later(
            PIN_RETRY_IDLE_TIMEOUT,
            self._pin_idle_timeout,
            session,
            task_id=_pin_idle_task_id(session.client_id),
        )

    def _cancel_pin_idle_timeout(self, client_id: str) -> None:
        """Cancel a pairing idle timeout, whether still pending or already firing."""
        task_id = _pin_idle_task_id(client_id)
        self.mass.cancel_timer(task_id)
        self.mass.cancel_task(task_id)

    async def _pin_idle_timeout(self, session: PinPairingSession) -> None:
        """Terminate an abandoned retryable session, restoring the connection to service."""
        session.retryable = False
        session.error = TimeoutError("timed out waiting for a pairing retry")
        await self._end_pairing_quietly(session.client_id)
        await self._refresh_player(session.client_id)

    async def _end_pairing_quietly(self, client_id: str) -> None:
        """End pairing on a client, tolerating an already-gone connection."""
        try:
            await self.server_api.end_pairing(client_id)
        except Exception as err:  # noqa: BLE001 - ending the pairing is best effort
            self.logger.debug("Ending pairing for %s failed: %s", client_id, err)

    async def _refresh_player(self, client_id: str) -> None:
        """Re-evaluate a registered player after a pairing/trust change (in place)."""
        if client_id in self._held_elsewhere:
            await self._refresh_held_trust(client_id)
        player = self.get_protocol(client_id)
        if not isinstance(player, SendspinBasePlayer) or player.player is None:
            return
        # A trust change (de)activates roles; role instances are recreated on activation,
        # so pushed config (preferred format, static delay) must be re-applied. A role
        # that accepts a static delay only now has no entry for it in the config yet, and
        # loading the config again applies it as well.
        if isinstance(player, SendspinPlayer) and await player.load_static_delay_entry():
            return
        await player.on_config_updated()
        player.update_state()

    def _set_held_elsewhere(self, client_id: str, *, held: bool) -> None:
        # A legacy unencrypted client plays without any pairing or approval.
        if held and client_id not in self._unencrypted_clients:
            self._held_elsewhere.add(client_id)
            self.mass.create_task(self._refresh_held_trust(client_id))
            return
        self._held_elsewhere.discard(client_id)
        self._held_unapproved.discard(client_id)
        self._held_paired.discard(client_id)
        self._refused_here.pop(client_id, None)

    async def _refresh_held_trust(self, client_id: str) -> None:
        store = self.server_api.pairing_store
        paired = await store.record_by_client_id(client_id) is not None
        unapproved = not paired and await store.unpaired_approval(client_id) is None
        if client_id not in self._held_elsewhere:
            return
        changed = unapproved != (client_id in self._held_unapproved) or paired != (
            client_id in self._held_paired
        )
        self._held_unapproved.discard(client_id)
        self._held_paired.discard(client_id)
        if unapproved:
            self._held_unapproved.add(client_id)
        if paired:
            self._held_paired.add(client_id)
        if changed:
            self._refresh_player_state(client_id)

    def _refresh_player_state(self, client_id: str) -> None:
        """Recalculate a registered player's state for its client's new connection."""
        player = self.get_protocol(client_id)
        if isinstance(player, SendspinBasePlayer):
            player.update_state()
        self._refresh_speaker(client_id)

    def _set_format_again(self, client_id: str) -> None:
        """Set the format of a client again whose connection came back while it is sent audio."""
        owner = self.layout_owner(client_id)
        if isinstance(owner, SendspinMultiChannelPlayer) and owner.protocol_id != client_id:
            owner.on_speaker_reconnected(client_id)
        elif isinstance(owner, SendspinPlayer):
            owner.on_reconnected()

    def _refresh_speaker(self, client_id: str) -> None:
        """Let a multi-channel player follow a speaker of it that connected or went away."""
        if (protocol_id := self._multi_channel_speakers.get(client_id)) is not None and (
            isinstance(set_player := self.get_protocol(protocol_id), SendspinMultiChannelPlayer)
        ):
            set_player.on_speaker_changed(client_id)

    def _on_user_access_revoked(self, user: User) -> None:
        """Handle a user's access being withdrawn (tokens revoked or account deleted)."""
        # Both owner forms, so the match cannot depend on the user's role at mint time.
        for owner in credential_owners_for_user_id(user.user_id):
            task = self.mass.create_task(self._evict_pairings_for_owner(owner))
            self._running_pairing_evictions.add(task)
            task.add_done_callback(self._running_pairing_evictions.discard)

    async def _drop_pairing(self, client_id: str) -> None:
        """Drop the pairing of a client, and its own half too when it is connected."""
        try:
            await self.server_api.unpair(client_id)
        except ValueError:
            # Not connected: there is no client half to notify, drop only our record.
            await self.server_api.pairing_store.remove_record(client_id)

    async def _evict_pairings_for_owner(self, owner: str) -> None:
        """Drop every pairing bound to ``owner``, unpairing connected clients in-band."""
        if self._unloading:
            return
        pairing_store = self.server_api.pairing_store
        for record in await pairing_store.records_by_owner(owner):
            # records_by_owner was read once: only withdraw what this owner still holds.
            current = await pairing_store.record_by_client_id(record.client_id)
            if current is None or current.owner != owner:
                continue
            await self._drop_pairing(record.client_id)
            self.logger.info(
                "Removed the pairing of client %s: its owner's access was revoked",
                record.client_id,
            )
            await self._refresh_player(record.client_id)

    async def _evict_session_pairing(self, client_id: str) -> None:
        """Drop a disconnected client's session-scoped pairing (a no-op for durable ones)."""
        self._pending_pairing_evictions.discard(client_id)
        if self._unloading:
            return
        client = self.server_api.get_client(client_id)
        if client is not None and client.is_connected:
            # Already reconnected: the pairing lives until the connection truly ends.
            return
        record = await self.server_api.pairing_store.record_by_client_id(client_id)
        if record is None or record.owner is None or not is_session_scoped_owner(record.owner):
            return
        await self.server_api.pairing_store.remove_record(client_id)
        self.logger.info("Removed the session-scoped pairing of client %s on disconnect", client_id)
        await self._refresh_player(client_id)

    async def _await_connected_client(self, client_id: str) -> SendspinBasePlayer:
        """Return a client's fully registered player, waiting for its connection to land first."""

        # A web player asks to be paired a beat before its Sendspin handshake lands, and
        # the pairing refresh needs a fully registered player to re-apply config onto.
        def _registered_player() -> SendspinBasePlayer | None:
            client = self.server_api.get_client(client_id)
            if client is None or not client.is_connected:
                return None
            player = self.get_protocol(client_id)
            if isinstance(player, SendspinBasePlayer) and player.player is not None:
                return player
            return None

        player = await _poll_until(_registered_player, WEB_PLAYER_CONNECT_TIMEOUT)
        if player is None:
            raise InvalidCommand(f"Client {client_id} did not register")
        return player

    async def _handle_client_added(self, client_id: str, event_version: int) -> None:
        """Handle a new client connection asynchronously."""
        try:
            if self._unloading:
                return
            sendspin_client = self.server_api.get_client(client_id)
            if sendspin_client is None:
                self.logger.debug("Client %s disconnected before add handling started", client_id)
                return
            bridge_hello_snapshot = None
            if (
                client_id in self._bridge_identifiers
                and (bridge_hello := sendspin_client.info_or_none) is not None
            ):
                # Snapshot the bridges hello before a reconnect can overwrite it
                bridge_hello_snapshot = deepcopy(bridge_hello)
            if pending_event := self._pending_unregisters.get(client_id):
                self.logger.debug(
                    "Waiting for pending unregister of %s before registering", client_id
                )
                await pending_event.wait()
                if not self._is_current_client_event(client_id, event_version):
                    self.logger.debug("Skipping stale add event for %s after waiting", client_id)
                    return
            # Check if client still exists (may have disconnected while waiting)
            sendspin_client = self.server_api.get_client(client_id)
            if sendspin_client is None:
                self.logger.debug("Client %s disconnected before hello completed", client_id)
                return
            if not await self._await_client_hello(client_id, sendspin_client):
                return
            if not self._is_current_client_event(client_id, event_version):
                self.logger.debug("Skipping stale add event for %s", client_id)
                return
            if client_id in self._multi_channel_speakers:
                # a speaker of a multi-channel player is no protocol of its own
                await self._auto_trust_guest_access(client_id, sendspin_client, event_version)
                self._refresh_speaker(client_id)
                return
            existing_player = self.get_protocol(client_id)
            preserved_identifiers = (
                dict(existing_player.device_info.identifiers) if existing_player is not None else {}
            )
            if existing_player is not None:
                # the new object takes the place of the attached one on its player
                self.logger.debug("Refreshing existing player object for %s", client_id)
            player = self._create_player(
                client_id, sendspin_client, existing_player, bridge_hello_snapshot
            )
            for id_type, id_value in preserved_identifiers.items():
                player.device_info.add_identifier(id_type, id_value)
            # asked with the object: a browser is no output of the player its config names
            if not self.mass.players.wants_protocol(client_id, player):
                # nothing is set up for a client of a disabled player or a switched off output
                self.logger.debug("Ignoring disabled sendspin client: %s", client_id)
                return
            # the client can report its state before the attach, while the protocol does not
            # follow it yet, and a later connection of it may not report it again
            if isinstance(player, SendspinPlayer):
                player.take_volume_reports()
            try:
                await self._auto_trust_guest_access(client_id, sendspin_client, event_version)
                self.logger.debug("Client %s connected", client_id)
                await self._apply_hass_esphome_enrichment([player])
                if not self._is_current_client_event(client_id, event_version):
                    self.logger.debug(
                        "Skipping stale add event for %s after HA enrichment", client_id
                    )
                    return
                if client_id in self._multi_channel_speakers:
                    # it went up in a multi-channel player meanwhile
                    return
                await self.mass.players.register(player)
                # it can go up in a set from now on
                self._look_for_set_of(client_id)
            finally:
                if (
                    isinstance(player, SendspinPlayer)
                    and self.mass.players.get_protocol(client_id) is not player
                ):
                    # neither attached nor held: no attach or detach of it ends this
                    player.stop_taking_volume_reports()
        finally:
            self._finish_client_event(client_id)

    async def _await_client_hello(self, client_id: str, sendspin_client: SendspinClient) -> bool:
        """
        Wait for a just-connected client's hello, reporting whether it arrived.

        ``ClientAddedEvent`` fires before the hello handshake completes, so everything
        that reads the client's advertisement has to wait for it first.

        :param client_id: The connected client, for logging.
        :param sendspin_client: The client whose hello is awaited.
        """
        for _ in range(50):  # Wait up to 5 seconds
            if sendspin_client.info_or_none is not None:
                return True
            await asyncio.sleep(0.1)
        self.logger.warning("Client %s hello not received within timeout", client_id)
        return False

    async def _auto_trust_guest_access(
        self, client_id: str, sendspin_client: SendspinClient, event_version: int
    ) -> None:
        """
        Approve a device that offers guest access, so it plays without any setup step.

        This approval only carries playback and the device stays free to withdraw it,
        so there is nothing for the user to decide. A device with a role that needs pairing,
        such as a line-in, is left to the setup step instead.

        :param client_id: The connected client to approve.
        :param sendspin_client: That client, for its hello and negotiated roles.
        :param event_version: The client event this runs for, re-checked before writing.
        """
        info = sendspin_client.info_or_none
        if info is None or not info.unpaired_access.enabled:
            return
        # A live long-term handshake is the only proof of a pairing: a record can outlive the
        # client's own half, and that device reconnects as a guest needing approval again.
        security = sendspin_client.connection_security
        if security is not None and security.psk_category is PskCategory.LONG_TERM:
            return
        if any(role_requires_pairing(role_id) for role_id in sendspin_client.negotiated_role_ids):
            return
        if await self.server_api.pairing_store.unpaired_approval(client_id) is not None:
            return
        if not self._is_current_client_event(client_id, event_version):
            # the store reads above suspended; the hello this decision rests on may be gone
            self.logger.debug("Skipping stale guest approval for %s", client_id)
            return
        self.logger.debug("Approving guest access for %s", client_id)
        await self.server_api.approve_unpaired(client_id)

    async def _handle_client_removed(self, client_id: str, event_version: int) -> None:
        """Handle a client disconnection asynchronously."""
        try:
            if self._unloading:
                return
            self.logger.debug("Client %s disconnected", client_id)
            if not self._is_current_client_event(client_id, event_version):
                self.logger.debug("Skipping stale remove event for %s", client_id)
                return
            unregister_event = asyncio.Event()
            self._pending_unregisters[client_id] = unregister_event
            try:
                await self.mass.players.unregister(client_id)
            finally:
                self._pending_unregisters.pop(client_id, None)
                unregister_event.set()
        finally:
            self._finish_client_event(client_id)

    async def _handle_client_updated(self, client_id: str, event_version: int) -> None:
        """Handle a client whose hello payload changed on reconnect."""
        try:
            if self._unloading:
                return
            if pending_event := self._pending_unregisters.get(client_id):
                self.logger.debug("Waiting for pending unregister of %s before updating", client_id)
                await pending_event.wait()
                if not self._is_current_client_event(client_id, event_version):
                    self.logger.debug("Skipping stale update event for %s after waiting", client_id)
                    return
            sendspin_client = self.server_api.get_client(client_id)
            if sendspin_client is None:
                return
            if not self._is_current_client_event(client_id, event_version):
                self.logger.debug("Skipping stale update event for %s", client_id)
                return
            existing_player = self.get_protocol(client_id)
            if not isinstance(existing_player, SendspinBasePlayer):
                return
            previous_device_info = existing_player.device_info
            was_session_only = existing_player.session_only
            existing_player._refresh_client_info(sendspin_client)
            await self._auto_trust_guest_access(client_id, sendspin_client, event_version)
            if isinstance(existing_player, SendspinPlayer):
                existing_player.restore_bridge_identity(previous_device_info)
            await self._apply_hass_esphome_enrichment([existing_player])
            if not self._is_current_client_event(client_id, event_version):
                self.logger.debug("Skipping stale update event for %s after refresh", client_id)
                return
            if client_id in self._multi_channel_speakers:
                # it went up in a multi-channel player meanwhile
                return
            if was_session_only != existing_player.session_only:
                # whether it is a player of its own while connected is fixed at attach
                existing_player._attr_underlying_protocol_id = None
                existing_player._attr_role = (
                    ProtocolRole.NATIVE
                    if existing_player.session_only
                    else self._device_role(existing_player)
                )
                await self.mass.players.unregister(client_id)
            await self.mass.players.register(existing_player)
        finally:
            self._finish_client_event(client_id)

    def _get_virtual_player_config_owner(self, player_id: str) -> str | None:
        """Return the owner instance id from a stored virtual player config, if any."""
        raw_conf = self.mass.config.get_protocol_record(player_id)
        if raw_conf is None or raw_conf.get("provider") != self.instance_id:
            return None
        values = raw_conf.get("values")
        if not isinstance(values, dict):
            return None
        return cast("str | None", values.get(CONF_VIRTUAL_PLAYER_OWNER))

    def _register_virtual_player_client(
        self, player_id: str, display_name: str, product_name: str = "Virtual Player"
    ) -> None:
        """Register the silent external Sendspin client backing a virtual or multi-channel player."""
        hello = ClientHelloPayload(
            client_id=player_id,
            name=display_name,
            version=1,
            supported_roles=[BRIDGE_ROLE_ID, BUILTIN_CLIENT_ROLE],
            device_info=SendspinDeviceInfo(
                product_name=product_name,
                manufacturer="Music Assistant",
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
        sendspin_client = self.server_api.register_external_player(
            hello, on_stream_start=self._on_virtual_player_stream_start
        )
        for role in sendspin_client.roles_by_family("player"):
            if not isinstance(role, BridgePlayerRole):
                continue
            # audio delivered to the role is simply discarded: the virtual player
            # only anchors the group, the members receive the actual stream
            role.set_callbacks(
                on_audio_chunk=_virtual_player_noop,
                on_volume_change=_virtual_player_noop,
                on_mute_change=_virtual_player_noop,
                on_stream_start=_virtual_player_noop,
                on_stream_end=_virtual_player_noop,
            )
            role.setup_audio_requirements()
            role.set_timing(required_lead_time_ms=0, min_buffer_ms=0)
            break

    async def _wait_for_virtual_player(self, protocol_id: str) -> Player:
        """Wait until the player of a silent client is registered in MA with its queue."""

        def _registered() -> Player | None:
            player = self.mass.players.get_player_by_protocol(protocol_id)
            if (
                player is not None
                and self.mass.player_queues.get(
                    self.mass.player_queues.queue_id_for(player.player_id)
                )
                is not None
            ):
                return player
            return None

        if (player := await _poll_until(_registered, VIRTUAL_PLAYER_REGISTER_TIMEOUT)) is None:
            raise SetupFailedError(f"Virtual player {protocol_id} was not registered in time")
        return player

    async def _cleanup_failed_virtual_player_creation(self, player_id: str) -> None:
        """
        Remove a virtual player after its creation does not complete.

        :param player_id: Virtual player to remove.
        """
        await cleanup_virtual_player(
            player_id,
            VIRTUAL_PLAYER_CLEANUP_DELAYS,
            self.is_virtual_player,
            self.remove_virtual_player,
            self.logger,
            "Could not clean up failed virtual player creation %s: %s",
        )

    def _get_multi_channel_player(self, protocol_id: str) -> SendspinMultiChannelPlayer:
        """
        Return the protocol of a multi-channel player of this provider.

        :param protocol_id: Id of the protocol of the multi-channel player.
        :raises UnsupportedFeaturedException: When it is no multi-channel player of this provider.
        """
        set_player = self.get_protocol(protocol_id)
        if not isinstance(set_player, SendspinMultiChannelPlayer):
            raise UnsupportedFeaturedException(
                f"{protocol_id} is no multi-channel player of this provider"
            )
        return set_player

    async def _signal_multi_channel_config_updated(
        self, set_player: SendspinMultiChannelPlayer
    ) -> None:
        """Tell the listeners that the speakers of a multi-channel player changed, as a save does."""
        if (player := set_player.player) is not None:
            self.mass.signal_event(
                EventType.PLAYER_CONFIG_UPDATED,
                object_id=player.player_id,
                data=await self.mass.config.get_player_config(player.player_id),
            )

    async def _release_speaker(self, client_id: str, group_id: str | None) -> None:
        """
        Let a speaker go that belongs to no multi-channel player anymore, as a client of its own.

        :param client_id: The client id of the speaker.
        :param group_id: The group id of the multi-channel player it belonged to. It is removed from
            the speaker once it is connected, also after a restart, until the speaker confirms once
            that it holds it no more, and the speaker is never combined into that group again by
            itself. None leaves the speaker its group.
        """
        client = self.server_api.get_client(client_id)
        confirmed = False
        if group_id is not None:
            # one that can store a group may not have answered a group sent to it yet, so only
            # what one that can not reports counts as confirmed
            confirmed = (
                client is not None
                and client.is_connected
                and group_store(client) is None
                and ((reported := reported_group(client)) is None or reported.id != group_id)
            )
            released = self._released_speakers.setdefault(client_id, {})
            # the newest last, as the oldest goes first beyond the bound
            released.pop(group_id, None)
            released[group_id] = RELEASED_LET_GO if confirmed else RELEASED_TO_CLEAR
            while len(released) > MAX_RELEASED_GROUPS:
                del released[next(iter(released))]
            self._store_released_speakers()
        if client is None:
            return
        client.assigned_multichannel_group_id = None
        if group_id is not None and not confirmed:
            self._send_group(client, None)
        await client.ungroup()
        if client.is_connected:
            self._add_client_without_protocol(client_id)

    def _follow_reported_group(self, client_id: str) -> None:
        """
        Follow the multichannel group a connected client reports.

        Call it on a report of the client, and once the client reported its state on a new
        connection. The report of a speaker of a set starts the reading of the group of that
        set again. A speaker let go of a set that still reports the group of that set gets it
        removed, until it reports no group or another one once; that group is left alone then,
        also when another server stores it on the speaker again. The speakers that report a
        group they were never let go of are combined into its multi-channel player once they make
        up a layout.

        :param client_id: The client id.
        """
        if (client := self.server_api.get_client(client_id)) is None or not client.is_connected:
            return
        reported = reported_group(client)
        if (protocol_id := self._multi_channel_speakers.get(client_id)) is not None:
            if reported is not None and reported.id == group_id_of(protocol_id):
                # with what it reports, speakers that wait can make the group of its set whole
                self.mass.create_task(self._find_reported_set(reported.id))
            return
        released = self._released_speakers.get(client_id, {})
        confirmed = [
            group_id
            for group_id, state in released.items()
            if state == RELEASED_TO_CLEAR and (reported is None or reported.id != group_id)
        ]
        for group_id in confirmed:
            released[group_id] = RELEASED_LET_GO
        if confirmed:
            self._store_released_speakers()
        if reported is None:
            return
        if released.get(reported.id) == RELEASED_TO_CLEAR:
            self._send_group(client, None)
        elif reported.id not in released:
            self.mass.create_task(self._find_reported_set(reported.id))

    def _look_for_set_of(self, client_id: str) -> None:
        """Look for the multi-channel player of the group a connected client reports."""
        if (
            (client := self.server_api.get_client(client_id)) is not None
            and client.is_connected
            and (reported := reported_group(client)) is not None
        ):
            self.mass.create_task(self._find_reported_set(reported.id))

    async def _find_reported_set(self, group_id: str) -> None:
        """
        Combine the connected speakers that report a group into the multi-channel player of it.

        The group is read as a whole: the speakers its player holds already, and every speaker
        that reports it. That happens only when each of those other speakers can go up in a
        set and was not let go of that group, and all speakers together make up a layout in
        which each of them can play its channels. A speaker the player holds can get other
        channels by it (see `read_reported_set`).

        :param group_id: The group id the speakers report.
        """
        protocol_id = f"{MULTI_CHANNEL_ID_PREFIX}{group_id}"
        async with self._find_set_lock:
            if self._unloading or group_id in self._failed_reported_groups:
                return
            reported = {
                client.client_id: group
                for client in self.server_api.clients
                if client.is_connected
                and (group := reported_group(client)) is not None
                and group.id == group_id
            }
            record = self.mass.config.get_protocol_record(protocol_id)
            held = stored_speakers((record or {}).get("values") or {})
            if (whole := read_reported_set(held, reported)) is None:
                return
            # the speakers the set does not hold yet; one of another set that reports the group
            # refuses to go up in it below
            speakers = dict(list(whole.items())[len(held) :])
            layout = layout_of(whole.values())
            if (
                not speakers
                or any(
                    group_id in self._released_speakers.get(client_id, {}) for client_id in speakers
                )
                or any(self._multi_channel_refusal(client_id) is not None for client_id in speakers)
                or any(
                    self._speaker_channels_refusal(
                        cast("SendspinPlayer", self.get_protocol(client_id)), channels, layout
                    )
                    is not None
                    for client_id, channels in speakers.items()
                )
            ):
                return
            if record is not None:
                if isinstance(self.get_protocol(protocol_id), SendspinMultiChannelPlayer):
                    await self._add_speakers_to_set(
                        protocol_id,
                        speakers,
                        from_reports=True,
                        held={
                            speaker.client_id: whole[speaker.client_id]
                            for speaker in held
                            if whole[speaker.client_id] != speaker.channels
                        },
                    )
                return
            names = [name for client_id in speakers if (name := reported[client_id].name)]
            name = (
                names[0]
                if names
                else " + ".join(
                    cast("SendspinPlayer", self.get_protocol(client_id)).display_name
                    for client_id in speakers
                )
            )
            self.logger.info("Combining the speakers that report the multichannel group %s", name)
            try:
                await self.create_multi_channel_player(name, speakers, group_id=group_id)
            except Exception as err:  # noqa: BLE001 - its speakers stay players of their own
                self.logger.warning(
                    "Could not combine the speakers that report the multichannel group %s: %s",
                    name,
                    err,
                )

    async def _add_speakers_to_set(
        self,
        protocol_id: str,
        speakers: dict[str, tuple[SpeakerChannel, ...]],
        *,
        from_reports: bool,
        held: dict[str, tuple[SpeakerChannel, ...]] | None = None,
    ) -> None:
        """
        Add Sendspin speakers to a multi-channel player, as add_multi_channel_speakers() does.

        :param protocol_id: Id of the protocol of the multi-channel player.
        :param speakers: The channels each speaker plays, in the order of its stream, by its
            client id.
        :param from_reports: The speakers report the group of the player, so nothing is stored
            on a speaker for it. Else the addition is a change made here, and every speaker of
            the player gets the group with the name of the player.
        :param held: Other channels for speakers the player has already, by client id, as the
            group the speakers report gives them.
        """
        set_player = self._get_multi_channel_player(protocol_id)
        members = {
            self._get_multi_channel_speaker(client_id): channels
            for client_id, channels in speakers.items()
        }
        layout = set_player.layout_with(speakers.values(), held)
        for member, channels in members.items():
            self._check_speaker_channels(member, channels, layout)
        set_player.add_speakers(members, held=held)
        group_id = group_id_of(protocol_id)
        for client_id in speakers:
            self._multi_channel_speakers[client_id] = protocol_id
            # combined into the group on purpose, the speaker may hold it again
            if (released := self._released_speakers.get(client_id)) is not None and (
                released.pop(group_id, None) is not None
            ):
                if not released:
                    del self._released_speakers[client_id]
                self._store_released_speakers()
        await set_player.take_speakers()
        if not from_reports:
            set_player.store_group()
        await self._signal_multi_channel_config_updated(set_player)
        self.logger.info(
            "Speaker %s added to multi-channel player %s",
            ", ".join(member.display_name for member in members),
            set_player.display_name,
        )

    def _follow_reports_of(self, client_id: str) -> None:
        """Follow the groups a client reports, from its first state on and also without a protocol."""
        if (client := self.server_api.get_client(client_id)) is None:
            return
        if (remove_listener := self._report_listeners.pop(client_id, None)) is not None:
            remove_listener()

        def _on_client_event(_client: SendspinClient, event: ClientEvent) -> None:
            if isinstance(event, MultichannelGroupChangedEvent):
                self._follow_reported_group(client_id)

        self._report_listeners[client_id] = client.add_event_listener(_on_client_event)

    def _send_group(self, client: SendspinClient, group: MultichannelGroup | None) -> None:
        """Send a group to a speaker that lets a server store it, unless it was sent that group last."""
        client_id = client.client_id
        if (store := group_store(client)) is None or (
            client_id in self._sent_groups and self._sent_groups[client_id] == group
        ):
            return
        store.set_multichannel_group(group)
        self._sent_groups[client_id] = group

    def _read_bridge_receiver_keys(self) -> dict[str, str]:
        """Return the key the receiver app of each bridge client reported last, by client id."""
        keys: dict[str, str] = {}
        for client_id in self.mass.config.get_protocol_ids_of_provider(self.instance_id):
            key_id = self.mass.config.get_protocol_value(client_id, CONF_BRIDGE_RECEIVER_KEY)
            if isinstance(key_id, str):
                keys[client_id] = key_id
        return keys

    def _read_released_speakers(self) -> dict[str, dict[str, str]]:
        """Return the stored speakers let go of a multi-channel player, leaving out what is damaged."""
        raw = self.mass.config.get_raw_provider_config_value(
            self.instance_id, CONF_RELEASED_SPEAKERS
        )
        try:
            stored = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            stored = raw
        released: dict[str, dict[str, str]] = {}
        damaged = raw is not None and not isinstance(stored, dict)
        for client_id, groups in stored.items() if isinstance(stored, dict) else ():
            if not isinstance(groups, dict):
                damaged = True
                continue
            entries = list(groups.items())
            kept = {
                group_id: state
                for group_id, state in entries
                if isinstance(group_id, str) and state in (RELEASED_TO_CLEAR, RELEASED_LET_GO)
            }
            damaged = damaged or not kept or len(kept) != len(entries)
            if kept:
                released[client_id] = dict(list(kept.items())[-MAX_RELEASED_GROUPS:])
        if damaged:
            self.logger.warning(
                "Left out what is damaged of the stored speakers let go of a multi-channel "
                "player: %s",
                raw,
            )
        return released

    def _store_released_speakers(self) -> None:
        """Store the speakers let go of a multi-channel player that may still report its group."""
        self.mass.config.set_raw_provider_config_value(
            self.instance_id, CONF_RELEASED_SPEAKERS, json.dumps(self._released_speakers)
        )

    def _get_multi_channel_speaker(self, client_id: str) -> SendspinPlayer:
        """
        Return the protocol of a client that can be a speaker of a multi-channel player.

        :param client_id: The client id of the speaker.
        :raises UnsupportedFeaturedException: When the client is no Sendspin speaker of its own.
        :raises PlayerUnavailableError: When the speaker is not connected.
        """
        if (refusal := self._multi_channel_refusal(client_id)) is not None:
            raise refusal
        return cast("SendspinPlayer", self.get_protocol(client_id))

    def _multi_channel_refusal(
        self, client_id: str
    ) -> UnsupportedFeaturedException | PlayerUnavailableError | None:
        """
        Return why a client can not be a speaker of a new multi-channel player, None if it can.

        :param client_id: The client id of the speaker.
        """
        protocol = self.get_protocol(client_id)
        name = protocol.display_name if protocol is not None else client_id
        if client_id in self._multi_channel_speakers:
            return UnsupportedFeaturedException(
                f"{name} is part of a multi-channel player already",
                translation_key="multi_channel_speaker_taken",
                translation_owner=self.translation_owner,
                translation_args=[name],
            )
        # a bridge rides on another protocol of its device, a web player is a session
        if (
            not isinstance(protocol, SendspinPlayer)
            or isinstance(protocol, SendspinMultiChannelPlayer)
            or protocol.underlying_protocol_id is not None
            or protocol.session_only
            or not protocol.api.roles_by_family("player")
        ):
            return UnsupportedFeaturedException(
                f"{name} can not be a speaker of a multi-channel player",
                translation_key="multi_channel_not_a_speaker",
                translation_owner=self.translation_owner,
                translation_args=[name],
            )
        if protocol.player is None or not protocol.api.is_connected or protocol.needs_setup:
            return PlayerUnavailableError(
                f"{name} is not available",
                translation_key="multi_channel_speaker_unavailable",
                translation_owner=self.translation_owner,
                translation_args=[name],
            )
        return None

    def _check_speaker_channels(
        self,
        member: SendspinPlayer,
        channels: tuple[SpeakerChannel, ...],
        layout: ChannelLayout | None,
    ) -> None:
        """
        Check that a speaker can play the channels of a multi-channel player it goes up in.

        :param member: The Sendspin protocol of the speaker.
        :param channels: The channels it plays, in the order of its stream.
        :param layout: The layout the speakers of the player make together.
        :raises InvalidDataError: When it can not play them.
        """
        if (refusal := self._speaker_channels_refusal(member, channels, layout)) is not None:
            raise refusal

    def _speaker_channels_refusal(
        self,
        member: SendspinPlayer,
        channels: tuple[SpeakerChannel, ...],
        layout: ChannelLayout | None,
    ) -> InvalidDataError | None:
        """
        Return why a speaker can not play channels of a multi-channel player, None if it can.

        In a stereo pair and next to a subwoofer alone a speaker plays one channel, or front
        left and right. In a layout with a centre, surround or rear speakers it plays any
        channels of the layout. More than one channel takes a client that takes audio of
        that many channels.

        :param member: The Sendspin protocol of the speaker.
        :param channels: The channels it plays, in the order of its stream.
        :param layout: The layout the speakers of the player make together.
        """
        name = member.display_name
        if not split_fits(layout, channels):
            return InvalidDataError(
                f"{name} can play one channel, or front left and front right",
                translation_key="multi_channel_speaker_channels",
                translation_owner=self.translation_owner,
                translation_args=[name],
            )
        if len(channels) > 1 and not takes_channels(member.api, len(channels)):
            if channels == STEREO_PAIR:
                return InvalidDataError(
                    f"{name} takes no two-channel audio, so it can not play front left and "
                    "front right",
                    translation_key="multi_channel_speaker_one_channel",
                    translation_owner=self.translation_owner,
                    translation_args=[name],
                )
            return InvalidDataError(
                f"{name} takes no audio of {len(channels)} channels, so it can not play that "
                "many together",
                translation_key="multi_channel_speaker_channel_count",
                translation_owner=self.translation_owner,
                translation_args=[name, str(len(channels))],
            )
        return None

    def _restore_multi_channel_players(self) -> None:
        """
        Register the silent clients of the stored multi-channel players.

        The speakers let go of a multi-channel player that may still report its group are read too.
        """
        self._released_speakers = self._read_released_speakers()
        for protocol_id in self.mass.config.get_protocol_ids_of_provider(self.instance_id):
            if not protocol_id.startswith(MULTI_CHANNEL_ID_PREFIX):
                continue
            record = self.mass.config.get_protocol_record(protocol_id) or {}
            for speaker in stored_speakers(record.get("values") or {}):
                self._multi_channel_speakers[speaker.client_id] = protocol_id
            self._register_virtual_player_client(
                protocol_id,
                str(record.get("default_name") or protocol_id),
                product_name="Multi-channel player",
            )

    def _on_virtual_player_stream_start(self, _request: ExternalStreamStartRequest) -> None:
        """Accept stream start requests for virtual players (nothing to connect)."""

    async def _on_providers_updated(self, event: MassEvent) -> None:
        """Handle a change in the loaded providers."""
        # during (server) shutdown all providers unload; the startup sweep
        # takes care of configs whose owner is really gone
        if self._unloading or self.mass.closing:
            return
        # remove virtual players whose owning provider is no longer loaded
        for player_id, owner_instance_id in list(self._virtual_players.items()):
            if self.mass.get_provider(owner_instance_id) is not None:
                continue
            self.logger.debug(
                "Removing virtual player %s: owner %s unloaded", player_id, owner_instance_id
            )
            await self.remove_virtual_player(player_id)
        # (re)apply the HA-backed enrichment when the hass plugin (un)loads
        hass = self.mass.get_provider("hass")
        hass_available = hass is not None and hass.available
        if hass_available != self._hass_available:
            self._hass_available = hass_available
            await self._refresh_hass_esphome_enrichment()
            if hass_available:
                self._hass_auto_pairer.subscribe()
            else:
                self._hass_auto_pairer.unsubscribe()

    def _on_queue_updated(self, event: MassEvent) -> None:
        """Forward a queue change to the Sendspin players, so repeat and shuffle stay current."""
        if (queue_id := event.object_id) is None:
            return
        for player in self.protocols:
            if isinstance(player, SendspinPlayer):
                player.on_queue_updated(queue_id)

    def _on_player_state_updated(
        self, updated_player: Player, changed_values: dict[str, tuple[Any, Any]]
    ) -> None:
        """
        Rename the Sendspin groups after a change of a group player or of who it holds.

        A renamed multi-channel player is stored with its new name on its speakers.
        """
        if changed_values.keys().isdisjoint(("active_group", "name")):
            return
        for protocol in self.protocols:
            if isinstance(protocol, SendspinBasePlayer):
                protocol.refresh_group_name()
            if (
                "name" in changed_values
                and isinstance(protocol, SendspinMultiChannelPlayer)
                and protocol.player is updated_player
            ):
                protocol.store_group()

    def _on_player_updated(self, event: MassEvent) -> None:
        """Forward a player change to the Sendspin players, so their controls follow its source."""
        if (player_id := event.object_id) is None:
            return
        for player in self.protocols:
            if isinstance(player, SendspinPlayer):
                player.on_player_updated(player_id)

    async def _on_player_config_updated(self, event: MassEvent) -> None:
        """
        Let a player follow its saved config.

        That reaches its bridges, such as an output switched off, and an input of it that
        plays, such as one that takes the new name of its player.
        """
        if self._unloading or self.mass.closing or (player_id := event.object_id) is None:
            return
        self.sources.on_player_config_updated(player_id)
        await evaluate_bridges_of_player(self.mass, player_id)

    async def _on_core_state_updated(self, event: MassEvent) -> None:
        """Rename the Sendspin server after the Music Assistant server was renamed."""
        name = self.mass.webserver.server_name
        if name != self.server_api.name:
            await self.server_api.set_name(name)

    async def _on_player_removed(self, event: MassEvent) -> None:
        """Let the speakers go of a multi-channel player that is removed for good."""
        # a set that is disabled has no protocol object, so its removal reaches no on_remove
        for protocol_id in set(self._multi_channel_speakers.values()):
            record = self.mass.config.get_protocol_record(protocol_id)
            if record is None or record.get("player_id") == event.object_id:
                await self.release_multi_channel_player(protocol_id)

    async def _remove_orphan_virtual_player_configs(self) -> None:
        """Delete stored configs of virtual players whose owner provider is gone."""
        for player_id in self.mass.config.get_protocol_ids_of_provider(self.instance_id):
            owner_instance_id = self._get_virtual_player_config_owner(player_id)
            if owner_instance_id is None:
                continue
            if self.mass.config.get(f"{CONF_PROVIDERS}/{owner_instance_id}") is not None:
                # owner still configured; it will recreate its virtual players
                continue
            self.logger.debug("Removing orphan virtual player config %s", player_id)
            await self.mass.players.remove_protocol(player_id)

    def _device_role(self, protocol: SendspinBasePlayer) -> ProtocolRole:
        """
        Return the role the Sendspin protocol of a client that is no session of its own has.

        A bridge client rides on another protocol of its device, and a client of a device
        whose player has a protocol of its own from another provider plays as an output of
        that player: both are audio protocols. So is a client with a hardware MAC address
        that is seen for the first time, which joins the player of its device when there is
        one. Any other client is the native protocol of its player.

        :param protocol: The protocol of the client.
        """
        if protocol.underlying_protocol_id is not None:
            return ProtocolRole.AUDIO
        record = self.mass.config.get_protocol_record(protocol.protocol_id)
        if record is None or not (player_id := record.get("player_id")):
            # without a hardware MAC address nothing else can tie it to a device
            mac_address = _reported_mac_address(protocol)
            if mac_address is None or is_locally_administered_mac(mac_address):
                return ProtocolRole.NATIVE
            return ProtocolRole.AUDIO
        for other_id in self.mass.config.get_protocol_ids_of_player(player_id):
            other = self.mass.config.get_protocol_record(other_id) or {}
            if (
                other_id != protocol.protocol_id
                and other.get("provider") != self.instance_id
                and other.get("role") in OWN_PROTOCOL_ROLES
            ):
                return ProtocolRole.AUDIO
        return ProtocolRole.NATIVE


def _reported_mac_address(player: SendspinBasePlayer) -> str | None:
    """Return the lowercased MAC address a client uses as id or reports in its hello."""
    if is_valid_mac_address(player.protocol_id):
        return player.protocol_id.lower()
    info = player.api.info_or_none
    mac_address = info.device_info.mac_address if info and info.device_info else None
    if not mac_address or not is_valid_mac_address(mac_address):
        return None
    return mac_address.lower()


def _virtual_player_noop(*_args: object) -> None:
    """No-op callback for virtual players, which never render audio locally."""
