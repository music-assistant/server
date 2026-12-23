"""Sendspin Player implementation."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import replace
from io import BytesIO
from typing import TYPE_CHECKING, Any, ClassVar, cast

from aiosendspin.models import AudioCodec, MediaCommand
from aiosendspin.models.core import DynamicPairMethodDescriptor
from aiosendspin.models.types import (
    ArtworkSource,
    GoodbyeReason,
    PairAbortReason,
    PairMethod,
    PlaybackStateType,
    PlayerCommand,
    has_role_family,
    role_family,
)
from aiosendspin.models.types import RepeatMode as SendspinRepeatMode
from aiosendspin.models.visualizer import BeatAvailability, BeatTiming
from aiosendspin.noise.driver import HandshakeAbortedError
from aiosendspin.noise.pairing import (
    SERVER_FIRST_MESSAGE_TIMEOUT_S,
    SERVER_GESTURE_TIMEOUT_S,
    InvalidPairingCodeError,
    PairingAbortError,
    PairingError,
)
from aiosendspin.noise.pairing_code import DYNAMIC_DIGITS, STATIC_DIGITS
from aiosendspin.noise.trust_store import PskCategory
from aiosendspin.server import ClientEvent, GroupEvent, SendspinGroup, VolumeChangedEvent
from aiosendspin.server.audio import AudioFormat as SendspinAudioFormat
from aiosendspin.server.client import DisconnectBehaviour
from aiosendspin.server.events import (
    ClientGroupChangedEvent,
    GroupDeletedEvent,
    GroupMemberAddedEvent,
    GroupMemberRemovedEvent,
    GroupStateChangedEvent,
)
from aiosendspin.server.push_stream import StreamStoppedError
from aiosendspin.server.roles import (
    ArtworkGroupRole,
    ColorGroupRole,
    ControllerEvent,
    ControllerGroupRole,
    ControllerNextEvent,
    ControllerPauseEvent,
    ControllerPlayEvent,
    ControllerPreviousEvent,
    ControllerRepeatEvent,
    ControllerSeekEvent,
    ControllerSeekRelativeEvent,
    ControllerShuffleEvent,
    ControllerStopEvent,
    MetadataGroupRole,
    VisualizerGroupRole,
)
from aiosendspin.server.roles.color.state import Color
from aiosendspin.server.roles.metadata.state import Metadata
from aiosendspin.server.roles.player.events import OutputDelayChangedEvent
from aiosendspin.server.roles.player.types import PlayerRoleProtocol
from aiosendspin.server.roles.player.v1 import PlayerPersistentState, PlayerV1Role
from music_assistant_models.config_entries import (
    ConfigActionResult,
    ConfigEntry,
    ConfigValueOption,
    ConfigValueType,
)
from music_assistant_models.constants import PLAYER_CONTROL_NONE
from music_assistant_models.enums import (
    ConfigEntryType,
    ContentType,
    EventType,
    IdentifierType,
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
    ProviderType,
    RepeatMode,
)
from music_assistant_models.errors import MediaNotFoundError, PlayerCommandFailed
from music_assistant_models.media_items import Album, Artist, is_track
from music_assistant_models.player import DeviceInfo, PlayerSource
from PIL import Image

from music_assistant.constants import (
    ATTR_ANNOUNCEMENT_HELD_QUEUE,
    ATTR_ANNOUNCEMENT_IN_PROGRESS,
    CHANNEL_ORDER_FLAC,
    CONF_ALLOW_AUDIO_ANALYSIS,
    CONF_CHANNEL_ORDER,
    CONF_ENTRY_CROSSFADE_DIFFERENT_SAMPLE_RATES,
    CONF_PLAYBACK_QUALITY,
    CONF_SURROUND_OUTPUT,
    SURROUND_OFF,
    PlaybackMethod,
    PlaybackQuality,
)
from music_assistant.controllers.config.players import create_playback_quality_config_entry
from music_assistant.controllers.streams.audio import bit_depth_of_source
from music_assistant.controllers.streams.audio_analysis import SMART_FADES_ANALYSIS_DOMAIN
from music_assistant.helpers.player import get_active_queue_or_source
from music_assistant.helpers.surround import (
    FLAC_CHANNEL_NAMES,
    PLAY_CHANNEL_TONE_PREFIX,
    TONE_LABELS,
    TONE_SECONDS,
    mapped_wire_index,
    output_channel_count,
    tone_pcm,
)
from music_assistant.helpers.util import is_valid_mac_address
from music_assistant.models.player import (
    MEDIA_IDENTITY_KEYS,
    Player,
    PlayerMedia,
)
from music_assistant.models.player_protocol import (
    AnnouncementFeature,
    PlayableFormat,
    PlayerProtocol,
    playable_formats_for,
)
from music_assistant.models.player_state import POSITION_JUMP_THRESHOLD
from music_assistant.models.setup_flow import FINISH_STEP_SILENT, AbortFlow, StepExpiredError
from music_assistant.models.troubleshoot import PROBLEM_OUT_OF_SYNC, TroubleshootProblem

from . import announce
from .bridge_manager import evaluate_bridge_of, hand_static_delay_over
from .bridge_role import BridgePlayerRole
from .constants import (
    BRIDGE_PREFIX,
    CONF_ACTION_SOURCE_INPUT_DISABLE,
    CONF_ACTION_SOURCE_INPUT_ENABLE,
    CONF_ACTION_UNPAIR,
    CONF_CONNECT_METHOD,
    CONF_PAIRING_PIN,
    CONF_PAIRING_TOKEN,
    CONF_SENDSPIN_STATIC_DELAY,
    CONF_SOURCE_AUTOSTART_TARGET,
    CONF_SOURCE_INPUT_ACTION,
    CONF_SOURCE_INPUT_DECLINED,
    CONF_SOURCE_NAME,
    CONF_VIRTUAL_PLAYER_OWNER,
    CONNECT_METHOD_PAIR,
    CONNECT_METHOD_UNPAIRED,
    CONNECT_METHOD_UNPAIRED_WITH_INPUT,
    CONNECT_METHOD_UNPAIRED_WITHOUT_INPUT,
    DEFAULT_SENDSPIN_STATIC_DELAY,
    DEFAULT_SOURCE_NAME,
    MAX_SENDSPIN_STATIC_DELAY,
    MIN_SENDSPIN_STATIC_DELAY,
    PAIR_METHOD_PIN,
    PAIR_METHOD_TOKEN,
    SOURCE_AUTOSTART_OFF,
    SOURCE_INPUT_DISMISS,
    SOURCE_INPUT_PAIR,
    TROUBLESHOOT_SENDSPIN_SYNC_STEP_ID,
)
from .helpers import (
    AlertText,
    SecurityActionError,
    action_entry,
    alert_entry,
    effective_pair_methods,
    error_alert,
    mac_from_bridge_client_id,
    pin_code_format,
)
from .playback import (
    ANCHOR_REBASE_SIGNIFICANT_US,
    SendspinPlaybackSession,
    later_item_sample_rate,
)

# Supported group commands for Sendspin players
SUPPORTED_GROUP_COMMANDS = [
    MediaCommand.PLAY,
    MediaCommand.PAUSE,
    MediaCommand.STOP,
    MediaCommand.NEXT,
    MediaCommand.PREVIOUS,
    MediaCommand.REPEAT_OFF,
    MediaCommand.REPEAT_ONE,
    MediaCommand.REPEAT_ALL,
    MediaCommand.SHUFFLE,
    MediaCommand.UNSHUFFLE,
    MediaCommand.SEEK,
    MediaCommand.SEEK_RELATIVE,
]

# Player features each accepted volume/mute command exposes.
_CONTROL_FEATURES = {
    PlayerCommand.VOLUME: PlayerFeature.VOLUME_SET,
    PlayerCommand.MUTE: PlayerFeature.VOLUME_MUTE,
}

# A player that accepts either command takes the configured delay.
_OUTPUT_DELAY_COMMANDS = frozenset({PlayerCommand.SET_OUTPUT_DELAY, PlayerCommand.SET_STATIC_DELAY})

# A crossfade is mixed at one sample rate before it reaches a Sendspin client.
_CROSSFADE_DIFFERENT_SAMPLE_RATES_HIDDEN = ConfigEntry.from_dict(
    {**CONF_ENTRY_CROSSFADE_DIFFERENT_SAMPLE_RATES.to_dict(), "hidden": True}
)

# Player types that can render a line-in, so groups and pairs stay selectable.
SOURCE_AUTOSTART_TARGET_TYPES = {
    PlayerType.PLAYER,
    PlayerType.MULTI_CHANNEL,
    PlayerType.GROUP,
}


# Seconds the setup flow gives the operator to enter the PIN. Advisory: the authoritative end
# is the device's own attempt timeout (spec-recommended 2 minutes), which aborts the attempt.
PAIR_PIN_ENTRY_TIMEOUT = 120.0
# Seconds the setup flow waits for pairing to complete after the PIN is submitted.
PAIR_CONFIRM_TIMEOUT = 30.0
# Seconds a Cast-bridged member gets to report its Sendspin app ready.
CAST_APP_READY_TIMEOUT = 30.0
# Seconds a playback start is held back for the Sendspin apps of the Cast-bridged
# members of its group.
CAST_MEMBERS_READY_TIMEOUT = 10.0

# PlayerMedia fields behind MEDIA_IDENTITY_KEYS, derived so the same-item check in
# play_media() cannot drift from what update_state() treats as a media change.
_MEDIA_IDENTITY_FIELDS = tuple(
    sorted(key.partition(".")[2] for key in MEDIA_IDENTITY_KEYS if "." in key)
)

# Terminal pairing-error slugs that map to a dedicated setup_flow.abort reason;
# anything else falls back to the generic "pairing_failed" abort.
_PAIRING_ABORT_REASONS = {
    "pairing_error_concurrent": "pairing_error_concurrent",
    "pairing_error_no_pin_method": "no_pair_methods",
    "pairing_error_not_connected": "pairing_error_not_connected",
}

# How the operator gets a method's secret, per the device's own descriptor hints: where a
# configured secret is found, or which channel conveys a per-session PIN. Values outside these
# maps render nothing.
_SECRET_HINT_LABELS = {
    PairMethod.STATIC_PAIRING_CODE: {
        "device": "static_pin_location_device",
        "leaflet": "static_pin_location_leaflet",
        "operator": "static_pin_location_operator",
    },
    PairMethod.DYNAMIC_PAIRING_CODE: {
        "display": "dynamic_pin_channel_display",
        "speaker": "dynamic_pin_channel_speaker",
    },
    PairMethod.PAIRING_PSK: {
        "device": "pairing_psk_location_device",
        "leaflet": "pairing_psk_location_leaflet",
        "operator": "pairing_psk_location_operator",
    },
}

# A device conveying the PIN both ways needs a label naming both, since the operator can use
# either; every other combination is described well enough by the device's first hint.
_BOTH_PIN_CHANNELS = "dynamic_pin_channel_display_speaker"


def _pin_error_slug(error: Exception | None) -> str:
    """Return the strings.json errors slug for a retryable PIN failure (re-rendered form)."""
    if error is None:
        return "pairing_error_generic"
    if isinstance(error, InvalidPairingCodeError):
        return "invalid_value"
    return error_alert(error).key


def _refused_as_busy(error: Exception | None) -> bool:
    """Return whether the device refused the pairing because it is busy with another server."""
    return (
        isinstance(error, PairingAbortError) and error.reason is PairAbortReason.CONCURRENT_ATTEMPT
    )


def _pairing_abort_reason(error: Exception | None) -> str:
    """Return the setup_flow.abort reason slug for a terminal pairing failure."""
    if error is None:
        return "pairing_failed"
    key = error.alert_key if isinstance(error, SecurityActionError) else error_alert(error).key
    return _PAIRING_ABORT_REASONS.get(key, "pairing_failed")


def _group_leader_id(clients: Iterable[SendspinClient]) -> str | None:
    """Return the id of the client that leads these group clients."""
    clients = list(clients)
    # a display or visualizer can follow the group but only an audio player leads it
    leader = next(
        (c for c in clients if has_role_family("player", c.negotiated_role_ids)),
        clients[0] if clients else None,
    )
    return leader.client_id if leader else None


def _member_clients(
    provider: SendspinProvider, clients: Iterable[SendspinClient]
) -> list[SendspinClient]:
    """
    Return the group clients that are members of their own.

    The speakers of a multi-channel player are members through that player.

    :param provider: The Sendspin provider.
    :param clients: The clients of a group.
    """
    return [c for c in clients if provider.multi_channel_player_of(c.client_id) is None]


def _known_duration(media: PlayerMedia) -> float | None:
    """Return the duration of the media in seconds, or None when the player does not know it."""
    # some players report a duration of -1 for a stream without a known length
    return media.duration if media.duration and media.duration > 0 else None


def _controller_commands(playing: PlayerQueue | PlayerSource | None) -> list[MediaCommand]:
    """Return the controller commands a source can handle, all of them for a queue or no source."""
    if not isinstance(playing, PlayerSource):
        return SUPPORTED_GROUP_COMMANDS
    source = playing
    supported = {
        # a stopped player starts a source that cannot pause again, unless only its device can
        MediaCommand.PLAY: source.can_play_pause or not source.passive,
        MediaCommand.PAUSE: source.can_play_pause,
        MediaCommand.NEXT: source.can_next_previous,
        MediaCommand.PREVIOUS: source.can_next_previous,
        MediaCommand.REPEAT_OFF: source.can_repeat,
        MediaCommand.REPEAT_ONE: source.can_repeat,
        MediaCommand.REPEAT_ALL: source.can_repeat,
        MediaCommand.SHUFFLE: source.can_shuffle,
        MediaCommand.UNSHUFFLE: source.can_shuffle,
        MediaCommand.SEEK: source.can_seek,
        MediaCommand.SEEK_RELATIVE: source.can_seek,
    }
    return [command for command in SUPPORTED_GROUP_COMMANDS if supported.get(command, True)]


def _content_type(codec: AudioCodec) -> ContentType:
    """Return the content type of a Sendspin codec."""
    # every codec the server encodes (PCM, FLAC, Opus) has a content type of the same value
    return ContentType(codec.value)


if TYPE_CHECKING:
    from aiosendspin.models.core import ClientHelloPayload
    from aiosendspin.models.player import SupportedAudioFormat
    from aiosendspin.noise.trust_store import ServerPairingRecord
    from aiosendspin.server.client import SendspinClient
    from music_assistant_models.event import MassEvent
    from music_assistant_models.media_items import MediaItemPalette
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.controllers.player_queues.state import PlayerQueueData
    from music_assistant.models.setup_flow import SetupSession
    from music_assistant.providers.chromecast.sendspin_bridge import (
        SendspinBridgeManager,
        SendspinChromecastBridge,
    )

    from .provider import PinPairingSession, SendspinProvider


class SendspinBasePlayer(PlayerProtocol):
    """
    Base class for Sendspin players in Music Assistant.

    Provides shared device-info, group membership, and event handling logic
    that is common to both audio and non-audio (visualizer) player types.
    """

    api: SendspinClient
    unsub_event_cb: Callable[[], None] | None = None
    unsub_group_event_cb: Callable[[], None] | None = None
    is_web_player: bool = False
    # transient alert produced by the most recent security action, surfaced on the next
    # config-entries render (the settings page re-renders after invoking an action)
    _pending_security_alert: AlertText | None = None

    def __init__(
        self,
        provider: SendspinProvider,
        protocol_id: str,
        initial_hello: ClientHelloPayload | None = None,
    ) -> None:
        """
        Initialize the base Sendspin player.

        :param provider: The Sendspin provider instance.
        :param protocol_id: The client id of the Sendspin client.
        :param initial_hello: Optional hello payload from the client.
        """
        super().__init__(provider, protocol_id)
        sendspin_client = provider.server_api.get_client(protocol_id)
        assert sendspin_client is not None
        self.api = sendspin_client
        self.unsub_event_cb = None
        self.unsub_group_event_cb = None
        self.logger = self.provider.logger.getChild(protocol_id)
        self._attr_power_control = PLAYER_CONTROL_NONE
        self._refresh_client_info(sendspin_client, hello_payload=initial_hello)

    @property
    def left_group_by_itself(self) -> bool:
        """Return whether the client left its group by itself and stays out until regrouped."""
        return self.api.previous_group_id is not None

    def event_cb(self, client: SendspinClient, event: ClientEvent) -> None:
        """Event callback registered to the sendspin client."""
        match event:
            case ClientGroupChangedEvent(new_group=new_group):
                if self.unsub_group_event_cb is not None:
                    self.unsub_group_event_cb()
                self.unsub_group_event_cb = new_group.add_event_listener(self.group_event_cb)
                self._on_group_changed(new_group)
                self.update_state()

    def group_event_cb(self, group: SendspinGroup, event: GroupEvent) -> None:
        """Event callback registered to the sendspin group this player belongs to."""
        if self.synced_to is not None:
            # Only handle group events as the leader, except for:
            # - GroupMemberRemovedEvent: to handle being removed from a group
            # - GroupStateChangedEvent: to update playback state when leader stops/disconnects
            if not isinstance(event, (GroupMemberRemovedEvent, GroupStateChangedEvent)):
                return
        match event:
            case GroupStateChangedEvent(playback_state=playback_state):
                match playback_state:
                    case PlaybackStateType.PLAYING:
                        self._attr_playback_state = PlaybackState.PLAYING
                    case PlaybackStateType.STOPPED:
                        self._attr_playback_state = PlaybackState.IDLE
                        self._attr_elapsed_time = 0
                        self._attr_elapsed_time_last_updated = time.time()
                        self._on_group_stopped()
                self.update_state()
            case GroupMemberAddedEvent(client_id=client_id):
                # a speaker of a multi-channel player is a member through that player
                if (
                    cast("SendspinProvider", self.provider).multi_channel_player_of(client_id)
                    is None
                ):
                    members = _member_clients(
                        cast("SendspinProvider", self.provider), group.clients
                    )
                    is_group_leader = _group_leader_id(members) == self.protocol_id
                    if is_group_leader and (
                        not self._attr_group_members
                        or self._attr_group_members[0] != self.protocol_id
                    ):
                        self._attr_group_members = [self.protocol_id, *self._attr_group_members]
                    if client_id not in self._attr_group_members:
                        self._attr_group_members.append(client_id)
                        self.update_state()
                self._schedule_membership_sync(group)
            case GroupMemberRemovedEvent(client_id=client_id):
                self.mass.create_task(self._handle_group_member_removed(group, client_id))
                self._schedule_membership_sync(group)
            case GroupDeletedEvent():
                pass

    def refresh_group_name(self) -> None:
        """Name the Sendspin group of this client after the group player that holds it."""
        group = self.api.group
        provider = cast("SendspinProvider", self.provider)
        # a client can stay in the group without a player, such as one that was disabled
        players = {
            client.client_id: protocol.player
            for client in _member_clients(provider, group.clients)
            if (protocol := provider.get_protocol(client.client_id)) and protocol.player
        }
        leader_id = _group_leader_id(c for c in group.clients if c.client_id in players)
        group_id = players[leader_id].active_group if leader_id else None
        group_player = self.mass.players.get_player(group_id) if group_id else None
        group.set_group_name(group_player.name if group_player else None)

    async def on_attach(self, player: Player) -> None:
        """Follow the client and its group while the protocol is attached."""
        # an object that attaches again (a role change) subscribes again
        self._unsubscribe_client_callbacks()
        self._subscribe_client_callbacks()
        self.refresh_group_name()

    async def on_detach(self) -> None:
        """Stop following the client and its group."""
        await super().on_detach()
        self._unsubscribe_client_callbacks()
        self.refresh_group_name()

    def ride_on(self, underlying_protocol_id: str) -> None:
        """
        Make this client the bridge of another protocol of its device.

        A bridge is an audio output of the player of the protocol it rides on and is kept
        track of while away, also when its client reports as a browser (the Sendspin Cast
        receiver app does).

        :param underlying_protocol_id: Id of the protocol the bridge rides on.
        """
        self._attr_underlying_protocol_id = underlying_protocol_id
        self.is_web_player = False
        self._attr_hidden_by_default = False
        self._attr_private = False
        self._attr_expose_to_ha_by_default = True
        self._attr_session_only = False

    @property
    def can_hand_over_session(self) -> bool:
        """Return True: the Sendspin group plays on for its members when its leader leaves."""
        return True

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the codecs the client offers while connected, in the order it lists them."""
        codecs: list[ContentType] = []
        if (player_role := self._player_role) is not None:
            codecs = [_content_type(fmt.codec) for fmt in player_role.get_supported_formats() or []]
        # the pairs are the codec the client is streamed in now. Each codec still
        # carries the channel counts it offers, so six-channel FLAC can be a 5.1 stream
        # without changing the rates the other codecs report. Counts the server does
        # not store, including mono, stay off the list, and a codec that names none
        # of 2, 4, 6 and 8 keeps the stereo default.
        rates = self._played_sample_rates(player_role)
        supported = list(player_role.get_supported_formats() or []) if player_role else []
        if not supported:
            return playable_formats_for(codecs or [ContentType.UNKNOWN], rates)
        formats: list[PlayableFormat] = []
        for codec in dict.fromkeys(_content_type(fmt.codec) for fmt in supported):
            channels = tuple(
                sorted(
                    {
                        fmt.channels
                        for fmt in supported
                        if _content_type(fmt.codec) == codec and fmt.channels in (2, 4, 6, 8)
                    }
                )
            ) or (2,)
            formats.extend(playable_formats_for((codec,), rates, channels=channels))
        return formats

    @property
    def default_playback_quality(self) -> PlaybackQuality:
        """Return the level of the codec the client prefers, the one of its first format."""
        if (player_role := self._player_role) is not None and (
            formats := player_role.get_supported_formats()
        ):
            return PlaybackQuality.from_codec(_content_type(formats[0].codec))
        return super().default_playback_quality

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """Return the playback methods, without track by track: the audio is pushed to it."""
        return super().playback_methods - {PlaybackMethod.TRACK_BY_TRACK}

    @property
    def uses_http_streaming(self) -> bool:
        """Return False: the audio is pushed to it over the Sendspin connection."""
        return False

    @property
    def needs_setup(self) -> bool:
        """
        Whether the device is encrypted but not yet usable for playback.

        A device that offers neither guest access nor a completed pairing still connects,
        but the server activates no roles for it. Reporting needs_setup keeps it out of the
        ready-to-play targets while its settings (and the pairing actions) stay reachable.
        A device with an undecided audio input reports it too: guest access carries a line-in
        only once approved, so the choice between approving and pairing has to be made once.
        Legacy unencrypted devices, the built-in web player, and any other device already
        playing through guest access can play as-is. A device another server holds reports
        it while this server has neither paired nor approved it.
        """
        if self._is_bridge_or_web_player:
            return False

        # Deliberately no is_connected gate: between a (re)connect's hello and its first
        # client/state, security and active roles are already valid while is_connected is not.

        if self.api.connection_security is None:
            return cast("SendspinProvider", self.provider).is_held_unapproved(self.protocol_id)
        # Deliberately also while the device already plays: the audio input cannot be
        # split out of the setup state, so the one-time input choice is prompted for here.
        return not self.api.active_roles or self._source_input_pending

    @property
    def replaces_enqueued_media(self) -> bool:
        """Return if the player can replace its next item, which every audio role must cut."""
        return self._attr_replaces_enqueued_media and all(
            role.supports_timestamped_clear()
            for client in self.api.group.clients
            for role in client.active_roles
            if role.get_audio_requirements() is not None
        )

    @property
    def setup_reason(self) -> str | None:
        """Return the reason this device needs setup (pairing), or None when it does not."""
        return "pairing_required" if self.needs_setup else None

    @property
    def setup_flow_available(self) -> bool:
        """Whether the flow would do anything but abort: pair, decide, or explain a dead end."""
        security = self.api.connection_security
        if self._is_bridge_or_web_player:
            return False
        provider = cast("SendspinProvider", self.provider)
        if security is None:
            return provider.is_held_unpaired(self.protocol_id) and (
                provider.is_held_unapproved(self.protocol_id) or self._pairing_method() is not None
            )
        if security.psk_category is PskCategory.LONG_TERM:
            return False
        # needs_setup keeps the flow reachable for a device that offers nothing at all, so
        # the abort can explain why it cannot be used rather than leaving a bare badge.
        return self._pairing_method() is not None or self._source_input_pending or self.needs_setup

    async def get_config_entries(self) -> list[ConfigEntry]:
        """Return all (provider/player specific) Config Entries for the player."""
        entries = await super().get_config_entries()
        entries.extend(await self._get_security_config_entries())
        entries.extend(self._get_source_autostart_config_entries())
        families = self._negotiated_families()
        if "source" in families:
            # a device that only captures is named by its player, which is the input itself
            if "player" in families:
                entries.append(
                    ConfigEntry(
                        key=CONF_SOURCE_NAME,
                        type=ConfigEntryType.STRING,
                        default_value=DEFAULT_SOURCE_NAME,
                    )
                )
            entries.append(
                ConfigEntry(
                    key=CONF_ALLOW_AUDIO_ANALYSIS,
                    type=ConfigEntryType.BOOLEAN,
                    default_value=True,
                    required=False,
                )
            )
            # an entry for the decline keeps it in the config of a client nothing is stored
            # for yet, so it is stored once the user declines the input
            entries.append(
                ConfigEntry(
                    key=CONF_SOURCE_INPUT_DECLINED,
                    type=ConfigEntryType.BOOLEAN,
                    default_value=False,
                    required=False,
                    hidden=True,
                )
            )
        return entries

    async def on_config_updated(self) -> None:
        """Handle logic when the PlayerConfig is first loaded or updated."""
        # an input that is playing holds the source it was selected with
        cast("SendspinProvider", self.provider).sources.on_client_config_updated(self.protocol_id)

    async def handle_config_action(
        self, action: str
    ) -> list[ConfigEntry] | ConfigActionResult | None:
        """Run an unpair/input action, then re-render the entries."""
        if self.api.connection is not None:
            provider = cast("SendspinProvider", self.provider)
            alert = await self._handle_security_action(provider, action)
            if alert is not None:
                self._pending_security_alert = alert
        return await self.get_config_entries()

    async def run_setup_flow(self, session: SetupSession) -> None:
        """
        Drive approval or pairing for this encrypted Sendspin device.

        An unapproved device shows a one-time consent step that allows it to play,
        with secure pairing offered as an optional extra; a device without guest access whose
        only pending part is its audio input picks between pairing and declining the input.
        A paired device must be unpaired before it can pair again. Pairing succeeds
        as a side effect of the provider pairing calls;
        declining the audio input persists via the player config. Bridge/web players
        and unencrypted (legacy) connections have nothing to pair. A device another server
        holds, or one that refused this server, is dialed for the pairing. A device whose
        line-in was allowed and can sense a signal then picks where that line-in plays
        automatically.

        :param session: The setup flow session used to interact with the user.
        """
        security = self.api.connection_security
        provider = cast("SendspinProvider", self.provider)
        if self._is_bridge_or_web_player:
            raise AbortFlow("nothing_to_configure")
        held = security is None
        if held and not provider.is_held_unpaired(self.protocol_id):
            raise AbortFlow("nothing_to_configure")
        record = await provider.server_api.pairing_store.record_by_client_id(self.protocol_id)
        if (
            security is not None
            and security.psk_category is PskCategory.LONG_TERM
            and record is not None
        ):
            raise AbortFlow("already_paired")
        method = self._pairing_method()
        wants_pairing = True
        # A held device has no roles here, so an approval it already has leaves only pairing.
        if held:
            unapproved = provider.is_held_unapproved(self.protocol_id)
            input_pending = False
        else:
            unapproved = not self.api.active_roles
            input_pending = self._source_input_pending
        # A pairing record the device lost blocks guest playback until it is re-paired or removed.
        if record is None and self._offers_unpaired_consent and (unapproved or input_pending):
            # Finishing approves guest access and settles the audio input.
            wants_pairing = await self._run_consent_step(
                session, provider, offer_pairing=method is not None
            )
        elif not unapproved and input_pending:
            # the device already plays, only its audio input is pending
            if await self._run_source_input_step(session, offer_pair=method is not None):
                session.finish_step_id = FINISH_STEP_SILENT
                await session.finish({})
                return
        if not wants_pairing:
            # a one-click allow needs no success screen, the device just becomes usable
            session.finish_step_id = FINISH_STEP_SILENT
            await session.finish({})
            return
        if method is None:
            raise AbortFlow("no_pair_methods")
        if method == PAIR_METHOD_TOKEN:
            await self._run_token_pairing_flow(session, provider)
        else:
            await self._run_pin_pairing_flow(session, provider)
        await self._run_source_autostart_step(session)
        await session.finish({})

    def _get_source_autostart_config_entries(self) -> list[ConfigEntry]:
        """Return the line-in autostart entries for source clients, or a note when they cannot sense a signal."""
        if "source" not in self._negotiated_families():
            return []
        if not self._supports_line_sense():
            return [ConfigEntry(key="source_autostart_unavailable", type=ConfigEntryType.LABEL)]
        # A source that is also a player defaults to playing on itself: the player it belongs to.
        own_target = (
            self.player.player_id
            if self.player is not None and "player" in self._negotiated_families()
            else None
        )
        options = [
            ConfigValueOption(SOURCE_AUTOSTART_OFF),
            # Lead with the device's own player, so the default sits at the top of the list.
            # It is offered even while unavailable, as it is during the device's own setup.
            *([ConfigValueOption(own_target, translation_key="this_device")] if own_target else []),
            *(
                ConfigValueOption(player.player_id, title=player.name)
                for player in sorted(
                    self.mass.players.all_players(False, False),
                    key=lambda player: player.name.lower(),
                )
                # Only players that render audio, so lights, displays and other
                # capture-only clients are not offered as somewhere to play a line-in.
                if player.type in SOURCE_AUTOSTART_TARGET_TYPES and player.player_id != own_target
            ),
        ]
        return [
            ConfigEntry(
                key=CONF_SOURCE_AUTOSTART_TARGET,
                type=ConfigEntryType.STRING,
                options=options,
                default_value=own_target or SOURCE_AUTOSTART_OFF,
            ),
        ]

    def _negotiated_families(self) -> set[str]:
        """Role families the client negotiated, which survive an inactive/unpaired state."""
        return {role_family(role_id) for role_id in self.api.negotiated_role_ids}

    def _supports_line_sense(self) -> bool:
        """Whether this client has a source role that reports line-in signal presence."""
        if "source" not in self._negotiated_families():
            return False
        info = self.api.info_or_none
        if info is None:
            return False
        # Clients on the current spec always report a signal and send no source@v1_support.
        if info.source_support is None:
            return True
        features = info.source_support.features
        return bool(features and features.line_sense)

    @property
    def _is_bridge_or_web_player(self) -> bool:
        """Whether this is a protocol bridge or built-in web/app player (skips pairing setup)."""
        return self.protocol_id.startswith(BRIDGE_PREFIX) or self.is_web_player

    @property
    def _offers_unpaired_consent(self) -> bool:
        """Whether a one-click consent (instead of pairing) can make this device usable."""
        info = self.api.info_or_none
        return info is not None and info.unpaired_access.enabled

    @property
    def _source_input_pending(self) -> bool:
        """Whether the device's audio input awaits pairing or an explicit decline."""
        if "source" not in self._negotiated_families():
            return False
        if self.api.roles_by_family("source"):
            return False
        return not self.mass.config.get_protocol_value(
            self.protocol_id, CONF_SOURCE_INPUT_DECLINED, False
        )

    async def _run_consent_step(
        self, session: SetupSession, provider: SendspinProvider, *, offer_pairing: bool
    ) -> bool:
        """Show the one-time consent step; return True when the user chose to pair instead."""
        families = self._negotiated_families()
        has_input = "source" in families
        if not has_input:
            options = [ConfigValueOption(value=CONNECT_METHOD_UNPAIRED)]
        else:
            options = [ConfigValueOption(value=CONNECT_METHOD_UNPAIRED_WITH_INPUT)]
            # Without its input, a capture-only device would be approved for nothing.
            if families - {"source"}:
                options.append(ConfigValueOption(value=CONNECT_METHOD_UNPAIRED_WITHOUT_INPUT))
        if offer_pairing:
            options.append(ConfigValueOption(value=CONNECT_METHOD_PAIR))
        entries = []
        if len(options) > 1:
            entries.append(
                ConfigEntry(
                    key=CONF_CONNECT_METHOD,
                    type=ConfigEntryType.STRING,
                    required=True,
                    options=options,
                    expanded_options=True,
                )
            )
        # A device with an audio input needs its own wording; the rest of the page is shared.
        step_id = "approve_device_source" if has_input else "approve_device"
        values = await session.form(
            entries, step_id=step_id, last_step=not self._supports_line_sense()
        )
        method = str(values.get(CONF_CONNECT_METHOD, options[0].value))
        if method == CONNECT_METHOD_PAIR:
            return True
        allow_input = method == CONNECT_METHOD_UNPAIRED_WITH_INPUT
        if has_input:
            await self._save_user_choice(CONF_SOURCE_INPUT_DECLINED, not allow_input)
        await provider.set_unpaired_approval(
            self.protocol_id, enabled=True, allow_input=allow_input
        )
        if allow_input:
            await self._run_source_autostart_step(session)
        return False

    async def _run_source_input_step(self, session: SetupSession, *, offer_pair: bool) -> bool:
        """Ask what to do with the pending audio input; return True when it was declined."""
        options = [ConfigValueOption(value=SOURCE_INPUT_PAIR)] if offer_pair else []
        options.append(ConfigValueOption(value=SOURCE_INPUT_DISMISS))
        values = await session.form(
            [
                ConfigEntry(
                    key=CONF_SOURCE_INPUT_ACTION,
                    type=ConfigEntryType.STRING,
                    required=True,
                    options=options,
                    expanded_options=True,
                )
            ],
            step_id="source_input",
        )
        if str(values[CONF_SOURCE_INPUT_ACTION]) != SOURCE_INPUT_DISMISS:
            return False
        await self._save_user_choice(CONF_SOURCE_INPUT_DECLINED, True)
        self.update_state()
        return True

    async def _run_source_autostart_step(self, session: SetupSession) -> None:
        """Ask where the line-in plays automatically, for a device that can sense a signal on it."""
        if not self._supports_line_sense():
            return
        entry = self._get_source_autostart_config_entries()[0]
        entry.value = session.context.values.get(CONF_SOURCE_AUTOSTART_TARGET)
        values = await session.form([entry], step_id="source_autostart", last_step=True)
        target = values[CONF_SOURCE_AUTOSTART_TARGET]
        # Keep the default unstored, as the settings page does, so it follows the device's player.
        await self._save_user_choice(
            CONF_SOURCE_AUTOSTART_TARGET, None if target == entry.default_value else target
        )

    async def _save_user_choice(self, key: str, value: ConfigValueType) -> None:
        """
        Store a value the user chose for this client, the way a save of its settings does.

        The first choice that is not the default stores the config of a client that only
        exists while it is connected; going back to the default stores nothing for it.

        :param key: Key of a config entry the client declares.
        :param value: The chosen value: None or False for the default.
        """
        if (
            value is not None
            and value is not False
            and self.player is not None
            and self.mass.config.get_protocol_record(self.protocol_id) is None
        ):
            await self.mass.config.save_player_config(self.player.player_id, {key: value})
            return
        self.mass.config.set_protocol_value(self.protocol_id, key, value)

    def _subscribe_client_callbacks(self) -> None:
        """Subscribe to client and group events for the currently bound client."""
        self.api.disconnect_behaviour = DisconnectBehaviour.UNGROUP
        self.unsub_event_cb = self.api.add_event_listener(self.event_cb)
        self.unsub_group_event_cb = self.api.group.add_event_listener(self.group_event_cb)

    def _unsubscribe_client_callbacks(self) -> None:
        """Unsubscribe any active client and group listeners."""
        if self.unsub_event_cb is not None:
            with suppress(Exception):
                self.unsub_event_cb()
            self.unsub_event_cb = None
        if self.unsub_group_event_cb is not None:
            with suppress(Exception):
                self.unsub_group_event_cb()
            self.unsub_group_event_cb = None

    def _refresh_client_info(
        self,
        sendspin_client: SendspinClient,
        hello_payload: ClientHelloPayload | None = None,
    ) -> None:
        """
        Refresh shared player attributes from a Sendspin client hello/info payload.

        :param sendspin_client: The Sendspin client instance.
        :param hello_payload: Optional hello payload to use instead of client info.
        """
        client_info = hello_payload or sendspin_client.info
        preserved_identifiers = dict(self._attr_device_info.identifiers)
        self._attr_name = client_info.name
        if device_info := client_info.device_info:
            self._attr_device_info = DeviceInfo(
                model=device_info.product_name or "Unknown model",
                manufacturer=device_info.manufacturer or "Unknown Manufacturer",
                software_version=device_info.software_version,
            )
        else:
            self._attr_device_info = DeviceInfo()
        for id_type, id_value in preserved_identifiers.items():
            self._attr_device_info.add_identifier(id_type, id_value)
        # Add the client id as MAC identifier for protocol linking (if it's a valid MAC)
        # This enables linking with bridged players (e.g., AirPlay via Sendspin bridge)
        bridge_mac = mac_from_bridge_client_id(self.protocol_id)
        if IdentifierType.MAC_ADDRESS not in self._attr_device_info.identifiers:
            if bridge_mac:
                self._attr_device_info.add_identifier(IdentifierType.MAC_ADDRESS, bridge_mac)
            elif is_valid_mac_address(self.protocol_id):
                self._attr_device_info.add_identifier(IdentifierType.MAC_ADDRESS, self.protocol_id)
            elif (mac := device_info.mac_address if device_info else None) and (
                is_valid_mac_address(mac)
            ):
                self._attr_device_info.add_identifier(IdentifierType.MAC_ADDRESS, mac)
        if not self.protocol_id.startswith(BRIDGE_PREFIX) and not is_valid_mac_address(
            self.protocol_id
        ):
            # Several clients can share a host and its MAC address (software players), so
            # one whose id is not its MAC address names its own instance. A device whose
            # id was its MAC address keeps its player when it comes back under its key id,
            # as its stored identity holds no instance id to rule that out.
            self._attr_device_info.add_identifier(IdentifierType.UUID, self.protocol_id)
        self._attr_available = True

    @property
    def _artwork_role(self) -> ArtworkGroupRole | None:
        """Get the ArtworkGroupRole for this player's group."""
        role = self.api.group.group_role("artwork")
        if isinstance(role, ArtworkGroupRole):
            return role
        return None

    @property
    def _metadata_role(self) -> MetadataGroupRole | None:
        """Get the MetadataGroupRole for this player's group."""
        role = self.api.group.group_role("metadata")
        if isinstance(role, MetadataGroupRole):
            return role
        return None

    @property
    def _color_role(self) -> ColorGroupRole | None:
        """Get the ColorGroupRole for this player's group."""
        role = self.api.group.group_role("color")
        if isinstance(role, ColorGroupRole):
            return role
        return None

    @property
    def _visualizer_role(self) -> VisualizerGroupRole | None:
        """Get the VisualizerGroupRole for this player's group."""
        role = self.api.group.group_role("visualizer")
        if isinstance(role, VisualizerGroupRole):
            return role
        return None

    @property
    def _controller_role(self) -> ControllerGroupRole | None:
        """Get the ControllerGroupRole for this player's group."""
        role = self.api.group.group_role("controller")
        if isinstance(role, ControllerGroupRole):
            return role
        return None

    @property
    def _player_role(self) -> PlayerRoleProtocol | None:
        """Get the player role for this client (not group role)."""
        for role in self.api.roles_by_family("player"):
            if isinstance(role, PlayerRoleProtocol):
                return role
        return None

    def _played_sample_rates(self, player_role: PlayerRoleProtocol | None) -> list[tuple[int, int]]:
        """
        Return the (sample_rate, bit_depth) pairs the player is streamed in.

        :param player_role: The player role of this client, None while it has none.
        """
        return [(44100, 16)]

    def _on_group_changed(self, new_group: SendspinGroup) -> None:
        """
        Handle group change logic.

        Syncs playback state from the new group and schedules membership sync.
        Override in subclasses for additional behaviour.

        :param new_group: The new group this player has been assigned to.
        """
        # Sync playback state from the new group
        match new_group.playback_state:
            case PlaybackStateType.PLAYING:
                self._attr_playback_state = PlaybackState.PLAYING
            case PlaybackStateType.STOPPED:
                self._attr_playback_state = PlaybackState.IDLE
                self._attr_elapsed_time = 0
                self._attr_elapsed_time_last_updated = time.time()
        # Update in case this is a newly created group
        # GroupMemberAddedEvent or GroupMemberRemovedEvent will be fired before this
        # so group members are already up to date at this point
        self._schedule_membership_sync(new_group)

    def _on_group_stopped(self) -> None:
        """Handle the group transitioning to STOPPED state."""

    async def _sync_membership_from_group(self, group: SendspinGroup) -> None:
        """
        Sync MA player group membership from authoritative group state.

        :param group: The Sendspin group to sync from.
        """
        # Ignore stale events from a group we no longer belong to.
        if group is not self.api.group:
            return
        members = _member_clients(cast("SendspinProvider", self.provider), group.clients)
        followers = [c.client_id for c in members if c.client_id != self.protocol_id]
        is_leader = _group_leader_id(members) == self.protocol_id
        desired_group_members = [self.protocol_id, *followers] if is_leader else []
        if self._attr_group_members != desired_group_members:
            self._attr_group_members = desired_group_members
            self.update_state()

    def _schedule_membership_sync(self, group: SendspinGroup) -> None:
        """Schedule a coalesced membership reconciliation task for this player."""
        self.mass.create_task(
            self._sync_membership_from_group(group),
            task_id=f"sendspin_membership_sync_{self.protocol_id}",
            abort_existing=True,
        )
        # a new group or leader needs the name also when no player state changes with it
        self.refresh_group_name()

    async def _handle_group_member_removed(self, group: SendspinGroup, client_id: str) -> None:
        """Handle a group member being removed asynchronously."""
        if client_id == self.protocol_id:
            was_leader = (
                bool(self._attr_group_members) and self._attr_group_members[0] == self.protocol_id
            )
            if was_leader and len(group.clients) > 0:
                # We were removed as the group leader but other clients remain.
                # Don't stop the group -- the PushStream keeps running for
                # remaining members (playback session was transferred in set_members).
                self.logger.debug(
                    "Player %s removed as group leader; group continues for remaining members",
                    self.protocol_id,
                )
            elif not was_leader:
                self.logger.debug(
                    "Player %s removed from group as non-leader; keeping old group playing",
                    self.protocol_id,
                )
            # Clear members for our detached/solo state.
            self._attr_group_members = []
            self.update_state()
        elif client_id in self._attr_group_members:
            # Someone else left our group
            self._attr_group_members.remove(client_id)
            self.update_state()

    async def _get_security_config_entries(self) -> list[ConfigEntry]:
        """Build the pairing/security section entries."""
        if self._is_bridge_or_web_player:
            return []
        provider = cast("SendspinProvider", self.provider)
        # surface (and clear) any alert produced by the most recent action
        alert: AlertText | None = self._pending_security_alert
        self._pending_security_alert = None
        status, actions = await self._security_state_entries(provider)
        entries = [status] if status is not None else []
        if alert is not None:
            entries.append(alert_entry(alert))
        return entries + actions

    async def _security_state_entries(
        self, provider: SendspinProvider
    ) -> tuple[ConfigEntry | None, list[ConfigEntry]]:
        """Return the current security-status entry and the available action entries."""
        refused_reason = provider.refused_reason(self.protocol_id)
        if refused_reason is GoodbyeReason.UNPAIRED:
            status_key = (
                "security_status_was_unpaired_guest"
                if self._offers_unpaired_consent
                else "security_status_was_unpaired"
            )
            return ConfigEntry(key=status_key, type=ConfigEntryType.LABEL), []
        if refused_reason is GoodbyeReason.PAIRING_REQUIRED:
            return ConfigEntry(
                key="security_status_guest_access_off", type=ConfigEntryType.LABEL
            ), []
        if refused_reason is not None:
            return ConfigEntry(key="security_status_refused", type=ConfigEntryType.LABEL), []
        if provider.is_held_unapproved(self.protocol_id):
            return ConfigEntry(
                key="security_status_held_unapproved", type=ConfigEntryType.LABEL
            ), []
        # Only starting playback on a held device dials it back.
        if (
            provider.is_held_elsewhere(self.protocol_id)
            and PlayerFeature.PLAY_MEDIA in self.supported_features
        ):
            return ConfigEntry(key="security_status_held_elsewhere", type=ConfigEntryType.LABEL), []
        if not self.api.is_connected:
            # The action dropped the connection; the client will reconnect
            return ConfigEntry(key="security_status_disconnected", type=ConfigEntryType.LABEL), []

        security = self.api.connection_security
        if security is None:
            return ConfigEntry(key="security_status_unencrypted", type=ConfigEntryType.ALERT), []

        record = await provider.server_api.pairing_store.record_by_client_id(self.protocol_id)

        # psk_category is fixed at handshake time: right after an unpair the live connection
        # still reports LONG_TERM while the record is already gone. The settings view refetches
        # in exactly that window and will not observe the later reconnect until reopened, so
        # require the record too or else render the unpaired end state immediately.
        if security.psk_category is PskCategory.LONG_TERM and record is not None:
            return (
                ConfigEntry(key="security_status_paired", type=ConfigEntryType.LABEL),
                [action_entry(CONF_ACTION_UNPAIR, advanced=True)],
            )
        if record is not None:
            # The device lost its half of this pairing, so it cannot play while the record remains.
            return (
                ConfigEntry(key="security_status_pairing_lost", type=ConfigEntryType.LABEL),
                [action_entry(CONF_ACTION_UNPAIR)],
            )

        unpaired_approval = await provider.server_api.pairing_store.unpaired_approval(
            self.protocol_id
        )
        if unpaired_approval is None:
            return None, []
        # Whether the device keeps offering guest access is the device's own call, so guest
        # access itself has no revoke action here - only the option to upgrade to a pairing,
        # if it offers one.
        status_key = (
            "security_status_guest_pairable"
            if self._pairing_method() is not None
            else "security_status_guest"
        )
        actions: list[ConfigEntry] = []
        if "source" in self._negotiated_families():
            actions.append(
                action_entry(
                    CONF_ACTION_SOURCE_INPUT_DISABLE
                    if "source" in unpaired_approval.approved_roles
                    else CONF_ACTION_SOURCE_INPUT_ENABLE
                )
            )
        return ConfigEntry(key=status_key, type=ConfigEntryType.LABEL), actions

    async def _handle_security_action(
        self, provider: SendspinProvider, action: str
    ) -> AlertText | None:
        """Execute an unpair/input action, returning a localized alert on failure."""
        try:
            if action == CONF_ACTION_UNPAIR:
                await provider.unpair_client(self.protocol_id)
            elif action in (CONF_ACTION_SOURCE_INPUT_ENABLE, CONF_ACTION_SOURCE_INPUT_DISABLE):
                allow_input = action == CONF_ACTION_SOURCE_INPUT_ENABLE
                # Set the decline before revoking and clear it only after approving, so the
                # device never drops back to needs_setup, not even when the call fails.
                if not allow_input:
                    await self._save_user_choice(CONF_SOURCE_INPUT_DECLINED, True)
                await provider.set_unpaired_approval(
                    self.protocol_id, enabled=True, allow_input=allow_input
                )
                if allow_input:
                    await self._save_user_choice(CONF_SOURCE_INPUT_DECLINED, False)
        except (
            HandshakeAbortedError,
            PairingError,
            TimeoutError,
            OSError,
            SecurityActionError,
            ValueError,
        ) as err:
            return error_alert(err)
        return None

    def _pairing_method(self) -> str | None:
        """Return how the setup flow pairs the device, or None when it offers no usable method."""
        pair_methods = effective_pair_methods(self.api.info_or_none)
        if pair_methods.keys() & {
            PairMethod.DYNAMIC_PAIRING_CODE,
            PairMethod.STATIC_PAIRING_CODE,
        }:
            return PAIR_METHOD_PIN
        # The token is meant for automated pairing, so offer it only when no PIN method is usable.
        if PairMethod.PAIRING_PSK in pair_methods:
            return PAIR_METHOD_TOKEN
        return None

    async def _pairing_succeeded(
        self,
        provider: SendspinProvider,
        pin_session: PinPairingSession,
        previous_record: ServerPairingRecord | None,
    ) -> bool:
        """
        Whether the attempt finished cleanly, or a new long-term pairing record now exists.

        :param previous_record: The record held before the flow started, which a client that
            can no longer use it still leaves in place.
        """
        if pin_session.finished and pin_session.error is None:
            return True
        if pin_session.can_retry:
            return False
        # a confirm wait that outlived its deadline: a new record is the proof of success
        record = await provider.server_api.pairing_store.record_by_client_id(self.protocol_id)
        return record is not None and record != previous_record

    async def _run_pin_pairing_flow(
        self,
        session: SetupSession,
        provider: SendspinProvider,
    ) -> None:
        """
        Pair via PIN: the device wait, PIN entry and the retry-in-place loop.

        A retryable failure re-renders the PIN form (start_pin_pairing resumes the session in
        place); a terminal failure aborts the flow and an expired device wait propagates as a
        timed_out abort. On any non-success exit the finally tears down a device-side session
        still in flight - including when the flow is cancelled.
        """
        succeeded = False
        errors: dict[str, str] | None = None
        previous_record = await provider.server_api.pairing_store.record_by_client_id(
            self.protocol_id
        )
        try:
            while True:
                try:
                    pin_session = await provider.start_pin_pairing(self.protocol_id)
                except SecurityActionError as err:
                    raise AbortFlow(_pairing_abort_reason(err)) from err
                await self._await_pin_request(session, pin_session)
                if not pin_session.awaiting_pin:
                    # The attempt ended before a PIN could be entered.
                    if await self._pairing_succeeded(provider, pin_session, previous_record):
                        succeeded = True
                        return
                    # A busy device ends the flow, since a retry would dial it again.
                    busy = _refused_as_busy(pin_session.error)
                    if pin_session.can_retry and not busy:
                        errors = {"base": _pin_error_slug(pin_session.error)}
                        continue
                    raise AbortFlow(_pairing_abort_reason(pin_session.error))
                try:
                    pin_values = await session.form(
                        self._pin_form_entries(provider, pin_session),
                        step_id="enter_dynamic_pin"
                        if pin_session.method is PairMethod.DYNAMIC_PAIRING_CODE
                        else "enter_pin",
                        errors=errors,
                        expires_in=PAIR_PIN_ENTRY_TIMEOUT,
                    )
                except StepExpiredError:
                    # The countdown mirrors the device's attempt timeout, which aborts the
                    # attempt around now; retry in place rather than dropping the flow.
                    errors = {"base": "pairing_error_timeout"}
                    continue
                errors = None
                try:
                    provider.submit_pin(self.protocol_id, str(pin_values[CONF_PAIRING_PIN]).strip())
                except SecurityActionError as err:
                    # the session ended underneath us (cancelled/timed out); start afresh
                    errors = {"base": err.alert_key}
                    continue
                task = pin_session.task
                if task is not None and not task.done():
                    # Wait on the pairing task: the step deadline must not cancel it.
                    with suppress(StepExpiredError):
                        await session.progress_until(
                            pin_session.wait_pin_outcome(),
                            step_id="confirming",
                            text="confirming",
                            expires_in=PAIR_CONFIRM_TIMEOUT,
                        )
                if pin_session.pin_rejected:
                    # the device runs another round against the same PIN it shows
                    errors = {"base": "pairing_error_pin_mismatch"}
                    continue
                if await self._pairing_succeeded(provider, pin_session, previous_record):
                    succeeded = True
                    return
                if pin_session.can_retry:
                    errors = {"base": _pin_error_slug(pin_session.error)}
                    continue
                raise AbortFlow(_pairing_abort_reason(pin_session.error))
        finally:
            if succeeded:
                provider.clear_pin_session(self.protocol_id)
            elif provider.get_pin_session(self.protocol_id) is not None:
                await provider.cancel_pin_pairing(self.protocol_id)

    async def _run_token_pairing_flow(
        self, session: SetupSession, provider: SendspinProvider
    ) -> None:
        """Pair via a pasted pairing token, re-rendering the form on a recoverable failure."""
        errors: dict[str, str] | None = None
        while True:
            token_values = await session.form(
                [
                    ConfigEntry(
                        key=CONF_PAIRING_TOKEN,
                        type=ConfigEntryType.STRING,
                        required=True,
                        translation_key=self._secret_hint_key(PairMethod.PAIRING_PSK),
                    )
                ],
                step_id="enter_token",
                errors=errors,
            )
            try:
                await provider.pair_with_token(
                    self.protocol_id, str(token_values[CONF_PAIRING_TOKEN]).strip()
                )
            except (
                SecurityActionError,
                PairingError,
                HandshakeAbortedError,
                TimeoutError,
                OSError,
            ) as err:
                # A busy device ends the flow, since a resubmit would dial it again.
                if _refused_as_busy(err):
                    raise AbortFlow("pairing_error_concurrent") from err
                errors = {"base": error_alert(err).key}
                continue
            return

    async def _await_pin_request(
        self,
        session: SetupSession,
        pin_session: PinPairingSession,
    ) -> None:
        """Wait until the device asks for its PIN, showing what it is waiting on."""
        if pin_session.awaiting_first_message:
            await session.progress_until(
                pin_session.wait_first_message(),
                step_id="awaiting_device",
                text="awaiting_device",
                expires_in=SERVER_FIRST_MESSAGE_TIMEOUT_S,
            )
        if pin_session.awaiting_gesture:
            await session.progress_until(
                pin_session.wait_pin_request(),
                step_id="awaiting_gesture",
                text="awaiting_gesture",
                expires_in=SERVER_GESTURE_TIMEOUT_S,
            )

    def _pin_form_entries(
        self, provider: SendspinProvider, pin_session: PinPairingSession
    ) -> list[ConfigEntry]:
        """Return the PIN form fields, labelled with how the operator gets the PIN."""
        pin_length = (
            DYNAMIC_DIGITS
            if pin_session.method is PairMethod.DYNAMIC_PAIRING_CODE
            else STATIC_DIGITS
        )
        return [
            ConfigEntry(
                key=CONF_PAIRING_PIN,
                type=ConfigEntryType.PAIRING_CODE,
                required=True,
                format=pin_code_format(pin_length),
                translation_key=self._secret_hint_key(pin_session.method),
            )
        ]

    def _secret_hint_key(self, method: PairMethod) -> str | None:
        """
        Return the translation slug labelling the field with where the secret comes from.

        None when the device gave no usable hint, which leaves the field on its own
        generic label.
        """
        descriptor = effective_pair_methods(self.api.info_or_none).get(method)
        if isinstance(descriptor, DynamicPairMethodDescriptor):
            hints: list[str] | None = descriptor.out_channels
        elif descriptor is not None:
            hints = descriptor.locations
        else:
            return None
        labels = _SECRET_HINT_LABELS[method]
        known = [hint for hint in hints or [] if hint in labels]
        if method is PairMethod.DYNAMIC_PAIRING_CODE and set(known) >= {"display", "speaker"}:
            return _BOTH_PIN_CHANNELS
        return labels[known[0]] if known else None


class SendspinPlayer(SendspinBasePlayer):
    """A sendspin audio player in Music Assistant."""

    last_sent_artwork_url: str | None = None
    last_sent_artist_artwork_url: str | None = None
    _last_beat_queue_item_id: str | None = None
    _last_beat_anchor_us: int | None = None
    # Background poller that retries _send_beat_schedule when analysis is
    # not yet available. Cancelled on track change / stop / successful push.
    _beat_retry_task: asyncio.Task[None] | None = None
    # Queue item the current poller is targeting (so a track switch cancels it).
    _beat_retry_queue_item_id: str | None = None
    _metadata_generation: int = 0
    # Bumped by every play_media, stop command and group change, so a start still waiting
    # for the Cast app or for the outgoing playback to end can tell it was stopped, replaced
    # or regrouped meanwhile. A group stop counts only while the app is waited for: during
    # the status refresh before it, the outgoing session's natural end stops the group
    # too and must not drop the start.
    _play_generation: int = 0
    _pending_cast_app_ready: asyncio.Future[Any] | None = None
    _content_takeover_pending: bool = False
    # Item (uri and queue item id) of the metadata last published to the group.
    _published_item: tuple[str, str | None] | None = None
    # The metadata last published, also while it is still scheduled to take effect.
    _published_metadata: Metadata | None = None
    # Server-clock time that metadata takes effect at, when it was scheduled ahead.
    _published_effective_us: int | None = None
    # Queue item id, server-clock start and start position in ms of the metadata scheduled
    # on the group.
    _scheduled_item: tuple[str | None, int, int] | None = None
    # Album artwork URL scheduled on the group, the server-clock time it takes effect, and
    # whether its image loaded.
    _scheduled_artwork: tuple[str | None, int, bool] | None = None
    # The queue the metadata last published was held for at the position of an announcement.
    _published_held_queue_id: str | None = None
    playback_session: SendspinPlaybackSession
    # set once the format a client asks for could not be read from its player role
    _requested_format_unreadable: ClassVar[bool] = False
    static_delay_default_ms: int = DEFAULT_SENDSPIN_STATIC_DELAY
    # the static delay a native client and its config last agreed on, None until it reported one
    _agreed_static_delay: int | None = None
    # Volume/mute features fixed by a hello command list instead of following client/state
    control_features_pinned: bool = False
    # stops taking the volume reports of the client before the protocol follows it itself
    _stop_taking_volume_reports: Callable[[], None] | None = None
    # sample rate the Sendspin format follows, set by the item the session sends
    _session_sample_rate: int | None = None
    # bit depth a lossless output of that session has, None when it has no first item: a
    # bridge reads it
    session_bit_depth: int | None = None

    def __init__(
        self,
        provider: SendspinProvider,
        player_id: str,
        initial_hello: ClientHelloPayload | None = None,
    ) -> None:
        """Initialize the Player."""
        super().__init__(provider, player_id, initial_hello)
        self._attr_can_group_with = {provider.instance_id}
        hello_payload = initial_hello or self.api.info
        self.playback_session = SendspinPlaybackSession(self)
        self._attr_supported_features = {
            PlayerFeature.PLAY_MEDIA,
            PlayerFeature.SET_MEMBERS,
            PlayerFeature.MULTI_DEVICE_DSP,
        }
        if not provider.server_api.allow_noncompliant_clients:
            # Items played one by one switch format within the stream, which legacy
            # clients cannot follow.
            self._attr_supported_features |= {
                PlayerFeature.ENQUEUE,
                PlayerFeature.GAPLESS_PLAYBACK,
            }
            self._attr_replaces_enqueued_media = True
        self._metadata_generation = 0
        self._content_takeover_pending = False
        self._metadata_lock = asyncio.Lock()
        self._channel_tone_guard = asyncio.Lock()
        if hello_payload.player_support:
            _supported_commands = hello_payload.player_support.supported_commands
            # Only bridge and older clients list the commands in the hello; the others
            # declare them in client/state, which the volume events follow.
            if _supported_commands is not None:
                self.control_features_pinned = True
                self._sync_control_features(_supported_commands)
            elif (player_role := self._player_role) is not None:
                self._sync_control_features(player_role.state_supported_commands)

    @property
    def default_playback_quality(self) -> PlaybackQuality:
        """Return the level of the codec the client picks itself, while the server sets none."""
        if (player_role := self._player_role) is not None and (
            own := self._default_format(player_role)
        ) is not None:
            return PlaybackQuality.from_codec(_content_type(own.codec))
        return super().default_playback_quality

    @property
    def declares_supported_sample_rates(self) -> bool:
        """Return True: the playable formats hold the Sendspin formats this player plays."""
        return True

    @property
    def supports_static_delay(self) -> bool:
        """Return whether the live player role accepts a static delay."""
        player_role = self._player_role
        return player_role is not None and not _OUTPUT_DELAY_COMMANDS.isdisjoint(
            player_role.state_supported_commands
        )

    def preserve_control_features_from(self, other: SendspinPlayer) -> None:
        """Keep the first registration's volume/mute features as a workaround for Cast."""
        if not other.control_features_pinned:
            return
        self.control_features_pinned = True
        for feature in (PlayerFeature.VOLUME_SET, PlayerFeature.VOLUME_MUTE):
            if feature in other.supported_features:
                self._attr_supported_features.add(feature)
            else:
                self._attr_supported_features.discard(feature)

    @property
    def supported_features(self) -> set[PlayerFeature]:
        """Return the supported features of the player."""
        features = super().supported_features
        # An announcement is mixed into the audio the player's session is sending, so
        # that is only offered while there is such audio. Without it, the players
        # controller plays the announcement its own way.
        if announce.offers_announcement(self):
            return {*features, PlayerFeature.PLAY_ANNOUNCEMENT}
        return features

    @property
    def announcement_features(self) -> set[AnnouncementFeature]:
        """
        Return how the player plays an announcement that is mixed into its playback.

        It starts together with the other players of its session and of its group, and
        gets its volume when the player has a volume to set.
        """
        if not announce.offers_announcement(self):
            return super().announcement_features
        features = {AnnouncementFeature.COORDINATES_START}
        if announce.volume_can_be_set(self):
            features |= {
                AnnouncementFeature.SUPPORTS_VOLUME,
                AnnouncementFeature.APPLIES_VOLUME,
            }
        return features

    @property
    def output_delay_us(self) -> int:
        """Return how long before its timestamp the player plays audio, in microseconds."""
        provider = cast("SendspinProvider", self.provider)
        # the clients that play for this player: itself, or the speakers of a set
        return max(
            (
                role.get_output_delay_us()
                for client in self.api.group.clients
                if provider.speaker_output(client.client_id)[0] == self.protocol_id
                for role in client.roles_by_family("player")
            ),
            default=0,
        )

    def session_players(self) -> list[SendspinPlayer]:
        """Return the players that play in the Sendspin group of this one, its leader first."""
        provider = cast("SendspinProvider", self.provider)
        members = _member_clients(provider, self.api.group.clients)
        leader_id = _group_leader_id(members)
        players = [
            protocol
            for client in members
            if isinstance(protocol := provider.get_protocol(client.client_id), SendspinPlayer)
        ]
        return sorted(players, key=lambda protocol: protocol.protocol_id != leader_id)

    async def play_announcement(
        self, announcement: PlayerMedia, volume_level: int | None = None
    ) -> None:
        """Handle (provider native) playback of an announcement on given player."""
        await announce.play_announcement(self, announcement, volume_level)

    def restore_bridge_identity(self, previous_device_info: DeviceInfo) -> None:
        """
        Keep a bridge client a bridge after its client sent a new hello.

        :param previous_device_info: The device info the client had before the new hello.
        """
        if (underlying_protocol_id := self.underlying_protocol_id) is None:
            return
        refreshed_identifiers = dict(self._attr_device_info.identifiers)
        self._attr_device_info = DeviceInfo(
            model=previous_device_info.model,
            manufacturer=previous_device_info.manufacturer,
            software_version=self._attr_device_info.software_version,
        )
        for id_type, id_value in refreshed_identifiers.items():
            self._attr_device_info.add_identifier(id_type, id_value)
        self.ride_on(underlying_protocol_id)

    async def load_static_delay_entry(self) -> bool:
        """
        Load the config again when the player accepts a static delay it has no entry for.

        :return: Whether the config was loaded again.
        """
        # a client that is paired, or reports its commands, after it registered declares
        # the entry too late for the config that was loaded then
        if (
            self.player is None
            or not self.supports_static_delay
            or CONF_SENDSPIN_STATIC_DELAY in self.config.values
        ):
            return False
        await self.mass.players.on_protocol_config_change(self.protocol_id, set())
        return True

    def event_cb(self, client: SendspinClient, event: ClientEvent) -> None:
        """Event callback registered to the sendspin client."""
        match event:
            case VolumeChangedEvent(volume=volume, muted=muted):
                self._take_reported_volume(volume, muted)
                self.update_state()
                # a report of the client is also where the commands it accepts arrive
                self._schedule_static_delay_entry()
            case OutputDelayChangedEvent(output_delay_ms=delay_ms):
                self.logger.debug("Output delay changed to %d ms", delay_ms)
                if CONF_SENDSPIN_STATIC_DELAY not in self.config.values:
                    # the entry is loaded with the delay the device reports
                    self._schedule_static_delay_entry()
                    return
                self._agreed_static_delay = delay_ms
                if delay_ms != self.config.get_value(
                    CONF_SENDSPIN_STATIC_DELAY, self.static_delay_default_ms
                ):
                    self.mass.config.set_protocol_value(
                        self.protocol_id, CONF_SENDSPIN_STATIC_DELAY, delay_ms
                    )
            case _:
                super().event_cb(client, event)

    def group_event_cb(self, group: SendspinGroup, event: GroupEvent) -> None:
        """Event callback registered to the sendspin group this player belongs to."""
        super().group_event_cb(group, event)
        match event:
            case GroupStateChangedEvent(playback_state=PlaybackStateType.PLAYING) if (
                self.synced_to is None and self._player_playing
            ):
                # Push progress explicitly: current_media's identity is unchanged across
                # pause/resume so update_state() above won't debounce a metadata push
                # through the normal media-changed callback.
                self.mass.create_task(
                    self.send_current_media_metadata(),
                    task_id=f"sendspin_metadata_{self.protocol_id}",
                    abort_existing=True,
                )
            case ControllerEvent() as controller_event:
                if self.synced_to is None:
                    self.mass.create_task(self._handle_controller_event(controller_event))

    async def volume_set(self, volume_level: int) -> None:
        """Handle VOLUME_SET command on the player."""
        roles = self.api.roles_by_family("player")
        for role in roles:
            role.set_player_volume(volume_level)

    async def volume_mute(self, muted: bool) -> None:
        """Handle VOLUME MUTE command on the player."""
        roles = self.api.roles_by_family("player")
        for role in roles:
            role.set_player_mute(muted)
        # Native clients don't always emit a VolumeChangedEvent in response to a
        # mute command, so update our state directly to keep MA in sync.
        self._attr_volume_muted = muted
        self.update_state()

    async def stop(self) -> None:
        """Stop command."""
        self.logger.debug("Received STOP command on player %s", self.display_name)
        await self._stop_playback(hold=False)

    async def hold(self) -> None:
        """
        Silence the player while what it plays is paused, ready for a play_media to play on.

        The group stream ends as on a stop, while bridged players keep the connection to
        their device for the resume.
        """
        self.logger.debug("Received HOLD command on player %s", self.display_name)
        await self._stop_playback(hold=True)

    async def play_media(self, media: PlayerMedia) -> None:
        """Play media command."""
        self.logger.debug(
            "Received PLAY_MEDIA command on player %s with uri %s", self.display_name, media.uri
        )

        # Cast-only: launch the Sendspin Cast app, also on the group members, and wait for
        # it before start(). The stream would otherwise run on while the app launches
        # (several seconds), and the device would miss the start of the track, or all of
        # a short one. The fresh future also cancels any stale pending one from a previous
        # timed-out attempt.
        bridge = (
            mgr.get_bridge_by_client_id(self.protocol_id)
            if (mgr := self._get_cast_bridge_manager())
            else None
        )
        member_bridges = self._cast_bridges_to_wait_for()
        self._play_generation += 1
        generation = self._play_generation
        cast_app_ready: asyncio.Future[None] | None = None
        members_ready: dict[SendspinChromecastBridge, asyncio.Future[None]] = {}
        if bridges := [b for b in (bridge, *member_bridges) if b is not None]:
            await asyncio.gather(*(b.refresh_cast_app_state() for b in bridges))
            if generation != self._play_generation:
                # stopped or replaced during the refresh
                return
            if bridge is not None:
                cast_app_ready = bridge.reset_cast_app_ready()
            members_ready = {
                b: ready for b in member_bridges if not (ready := b.reset_cast_app_ready()).done()
            }

        prev_media_identity = self._media_identity()
        self._attr_current_media = media
        self._attr_elapsed_time = None
        self._attr_elapsed_time_last_updated = None

        bridges_to_launch = list(members_ready)
        if bridge is not None and cast_app_ready is not None and not cast_app_ready.done():
            bridges_to_launch.append(bridge)
        if bridges_to_launch:
            # End the current playback rather than keep its stream for a successor:
            # the device isn't receiving it, its progress would run on under the new
            # media while the app launches, and a failed launch would leave it open.
            await self.playback_session.cancel("new media requested")
            if generation != self._play_generation:
                # stopped or regrouped during the cancel: don't launch for it
                return
            for bridge_to_launch in bridges_to_launch:
                bridge_to_launch.launch_cast_app()
        if cast_app_ready is not None and not await self._wait_for_cast_app(
            cast_app_ready, generation
        ):
            return
        if members_ready and not await self._wait_for_member_cast_apps(members_ready, generation):
            return

        # The spec reserves stream/end for queue-empty, not track changes.
        await self.playback_session.cancel("new media requested", keep_stream=True)
        if generation != self._play_generation:
            # stopped, replaced or regrouped during the cancel: don't start it
            return
        await self.playback_session.start(media)
        self.update_state()
        if (
            self.synced_to is None
            and self._media_identity() == prev_media_identity
            # A player that is not playing yet gets the push from its group's PLAYING event.
            and self._player_playing
        ):
            # Push progress explicitly: a seek restarts the item that is already playing,
            # so current_media's identity is unchanged and update_state() won't debounce
            # a metadata push through the normal media-changed callback. A changed
            # identity is left to that callback, so a track change pushes only once.
            self.mass.create_task(
                self.send_current_media_metadata(),
                task_id=f"sendspin_metadata_{self.protocol_id}",
                abort_existing=True,
            )

    async def enqueue_next_media(self, media: PlayerMedia) -> None:
        """Handle enqueuing of the next queue item on the player."""
        if self.playback_session.set_next_media(media):
            return
        if await self.playback_session.replace_next_media(media):
            return
        if not media.source_id or (queue := self.mass.player_queues.get(media.source_id)) is None:
            return
        # Restart from the current position like a seek, after which the queue hands over the
        # new next item again.
        self.logger.debug(
            "The stream cannot take the next item anymore, restarting %s at %.1fs",
            self.display_name,
            queue.corrected_elapsed_time,
        )
        position = int(queue.corrected_elapsed_time)
        if queue.current_item is not None and queue.current_item.duration:
            # the position can run past the reported duration, which a seek refuses
            position = min(position, int(queue.current_item.duration))
        self.mass.create_task(self.mass.player_queues.seek(queue.queue_id, position))

    async def on_config_updated(self) -> None:
        """Handle logic when the PlayerConfig is first loaded or updated."""
        await super().on_config_updated()
        await self._apply_preferred_format()
        if (reported_delay := self._own_static_delay()) is None:
            # a bridge, whose delay Music Assistant keeps, or a client that takes none
            await self._apply_static_delay()
        elif self._agreed_static_delay not in (None, self._configured_static_delay):
            # the user changed the delay
            await self._apply_static_delay()
        else:
            # A native client keeps its own delay, also one another server set, and brings it
            # along: at registration, and when a pairing or a save that left the delay alone
            # loads the config again. Music Assistant only sends a delay the user changes.
            self._agreed_static_delay = reported_delay
            if reported_delay != self._configured_static_delay:
                # also updates the in-place config entry the player reads
                self.mass.config.set_protocol_value(
                    self.protocol_id, CONF_SENDSPIN_STATIC_DELAY, reported_delay
                )
        if (
            # only for a config change: at attach the Cast app got its config at launch
            self.unsub_event_cb is not None
            and (mgr := self._get_cast_bridge_manager())
            and (bridge := mgr.get_bridge_by_client_id(self.protocol_id))
            and bridge.is_cast_app_active
        ):
            self.mass.create_task(
                bridge.push_runtime_config_update(),
                task_id=f"chromecast_sendspin_config_update_{self.protocol_id}",
                abort_existing=True,
            )

    async def follow_session_sample_rate(
        self,
        item_streamdetails: StreamDetails | None,
        *,
        crossfade_enabled: bool = False,
        overlay_active: bool = False,
        later_item: bool = False,
    ) -> None:
        """
        Match the Sendspin format to the sample rate of the item the session sends.

        The rate is that of the item, snapped to a rate the player plays, in the codec of its
        playback quality setting; a later item switches it only up, to a higher rate. Without
        an item, the client plays its own first format in that codec.

        :param item_streamdetails: Stream details of the item the session sends, if any.
        :param crossfade_enabled: Whether the session blends the audio of its items.
        :param overlay_active: Whether an audio overlay is mixed into the session.
        :param later_item: The item follows another one this player played in the session.
        """
        if later_item and any(
            isinstance(role, BridgePlayerRole) for role in self.api.roles_by_family("player")
        ):
            # a bridge restarts its stream to change formats, so it keeps the session's first one
            return
        if item_streamdetails is None:
            self._session_sample_rate = None
            self.session_bit_depth = None
        else:
            pcm_format = await self.mass.streams.audio.select_flow_pcm_format(
                self,
                start_streamdetails=item_streamdetails,
                crossfade_enabled=crossfade_enabled,
                overlay_active=overlay_active,
            )
            sample_rate = pcm_format.sample_rate
            if later_item and self._session_sample_rate is not None:
                sample_rate = later_item_sample_rate(sample_rate, self._session_sample_rate)
            self._session_sample_rate = sample_rate
            # the codec only stands for a lossless one here
            output_format = await self.mass.streams.audio.get_output_format(
                "flac",
                self,
                sample_rate,
                pcm_format.bit_depth,
                media_type=item_streamdetails.media_type,
                source_bit_depth=bit_depth_of_source(item_streamdetails),
            )
            self.session_bit_depth = output_format.bit_depth
        await self._apply_preferred_format()

    async def get_session_format(
        self, start_streamdetails: StreamDetails
    ) -> tuple[SendspinAudioFormat, AudioCodec] | None:
        """
        Return the Sendspin format and codec this player plays in a session starting with an item.

        :param start_streamdetails: Stream details of the first item of the session.
        :return: The format and codec, or None for a client without a player role.
        """
        if (player_role := self._player_role) is None:
            return None
        pcm_format = await self.mass.streams.audio.select_flow_pcm_format(
            self, start_streamdetails=start_streamdetails
        )
        return self._played_session_format(player_role, pcm_format.sample_rate)

    def surround_session_channels(self) -> int:
        """
        Return the channel count a session with this client plays.

        Stereo, unless surround output is on and the client offers that layout in
        the codec it is streamed in. A grouped player keeps that count.
        """
        if (player_role := self._player_role) is None:
            return 2
        setting = self.mass.config.get_protocol_value(
            self.protocol_id, CONF_SURROUND_OUTPUT, SURROUND_OFF
        )
        return output_channel_count(
            setting, (fmt.channels for fmt in self._codec_formats(player_role))
        )

    def surround_group_channels(self) -> int:
        """
        Return the widest layout any client in this Sendspin group plays.

        The session is opened at that width. A client that plays fewer channels
        is asked for its own count and receives the conversion of the session.
        """
        widest = self.surround_session_channels()
        group = getattr(self.api, "group", None)
        if group is None:
            return widest
        provider = cast("SendspinProvider", self.provider)
        for client in group.clients:
            if provider.is_silent_client(client.client_id):
                continue
            protocol = self.mass.players.get_protocol(client.client_id)
            if isinstance(protocol, SendspinPlayer) and protocol is not self:
                widest = max(widest, protocol.surround_session_channels())
        return widest

    async def on_group_content_takeover(self) -> object:
        """Clear the protocol snapshot before a new content owner joins."""
        async with self._metadata_lock:
            self._metadata_generation += 1
            generation = self._metadata_generation
            self._content_takeover_pending = True
            try:
                await self._clear_current_media_metadata()
            except BaseException:
                if generation == self._metadata_generation:
                    self._content_takeover_pending = False
                raise
            return generation

    async def on_group_content_takeover_finished(self, token: object) -> None:
        """Release the pending takeover when its playback transaction ends."""
        if not isinstance(token, int):
            return
        should_publish = False
        async with self._metadata_lock:
            if token == self._metadata_generation:
                self._content_takeover_pending = False
                should_publish = self._player_media is not None
                self._publish_source_controls()
        if should_publish:
            self.mass.create_task(
                self.send_current_media_metadata(),
                task_id=f"sendspin_metadata_{self.protocol_id}",
                abort_existing=True,
            )

    async def on_group_content_takeover_aborted(self, token: object) -> None:
        """Cancel a takeover generation without republishing the previous content."""
        if not isinstance(token, int):
            return
        async with self._metadata_lock:
            if token == self._metadata_generation:
                self._metadata_generation += 1
                self._content_takeover_pending = False
                self._publish_source_controls()

    async def set_members(
        self,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """Handle SET_MEMBERS command on the player."""
        for player_id in player_ids_to_remove or []:
            member_player = cast(
                "SendspinPlayer", self.provider.get_protocol(player_id, raise_unavailable=True)
            )

            # Dynamic leader switch: transfer the active playback session to the
            # next remaining group member before removing ourselves from the group.
            # This keeps the PushStream alive for the remaining members.
            if (
                player_id == self.protocol_id
                and self.playback_session.playback_task is not None
                and not self.playback_session.playback_task.done()
            ):
                new_owner_id = _group_leader_id(
                    c
                    for c in _member_clients(
                        cast("SendspinProvider", self.provider), self.api.group.clients
                    )
                    if c.client_id != self.protocol_id
                )
                new_owner = new_owner_id and self.provider.get_protocol(new_owner_id)
                if isinstance(new_owner, SendspinPlayer):
                    self.logger.info(
                        "Transferring playback session to %s for dynamic leader switch",
                        new_owner.display_name,
                    )
                    await self.playback_session.transfer_to(new_owner)
                    new_owner.playback_session = self.playback_session
                    self.playback_session = SendspinPlaybackSession(self)

            await self.api.group.remove_client(member_player.api)
            # An explicit removal ends playback for that member; a bridge among
            # its roles must silence its device now rather than play out the
            # audio it still holds buffered. A move to another group passes
            # here too (the controller ungroups before it adds) and trades its
            # warm transport handover for that immediate silence.
            self._notify_bridges_explicit_stop([member_player.api])
        # Cast-only: reset futures before add so a fatal error on a Cast-bridged
        # member (e.g. AudioContext unsupported) raises PlayerCommandFailed.
        # Only track readiness while streaming, only then add_client launches the app.
        bridge_manager = self._get_cast_bridge_manager()
        pending_cast: list[tuple[SendspinPlayer, asyncio.Future[None]]] = []
        try:
            for player_id in player_ids_to_add or []:
                member_player = cast(
                    "SendspinPlayer",
                    self.provider.get_protocol(player_id, raise_unavailable=True),
                )
                if (
                    self.api.group.has_active_stream
                    and bridge_manager
                    and (bridge := bridge_manager.get_bridge_by_client_id(player_id))
                ):
                    # a stale connection would keep add_client from launching the app
                    await bridge.refresh_cast_app_state()
                    # the stream may have ended meanwhile, and add_client then launches nothing
                    if self.api.group.has_active_stream:
                        pending_cast.append((member_player, bridge.reset_cast_app_ready()))
                await self.api.group.add_client(member_player.api)

            if pending_cast:
                # asyncio.wait leaves the futures untouched: the stuck list below needs
                # them intact, and a waiter that adopts them makes asyncio report a member
                # failing afterwards to the loop exception handler as well
                await asyncio.wait(
                    [f for _, f in pending_cast],
                    timeout=CAST_APP_READY_TIMEOUT,
                    return_when=asyncio.FIRST_EXCEPTION,
                )
                for _, ready in pending_cast:
                    if ready.done():
                        # a member's own failure outranks the readiness timeout
                        ready.result()
                if stuck := [m.display_name for m, f in pending_cast if not f.done()]:
                    raise PlayerCommandFailed(  # noqa: TRY301 - triggers member rollback below
                        f"Cast app on {', '.join(stuck)} did not report ready within 30s",
                        translation_key="cast_app_members_not_ready",
                        translation_owner=self.translation_owner,
                        translation_args=[", ".join(stuck)],
                    )
        except BaseException:
            # Roll back Cast members we just added so a failed group operation
            # doesn't leave dead members in the Sendspin group.
            for member, _ in pending_cast:
                with suppress(Exception):
                    await self.api.group.remove_client(member.api)
            raise
        finally:
            for _, f in pending_cast:
                if not f.done():
                    f.cancel()
        # self.group_members will be updated by the group event callback

    def on_player_media_updated(self) -> None:
        """Handle callback when the current media of the player is updated."""
        if self.synced_to is not None:
            # Only leader sends metadata
            return
        self.mass.create_task(
            self.send_current_media_metadata(),
            task_id=f"sendspin_metadata_{self.protocol_id}",
            abort_existing=True,
        )

    def on_flow_timeline_changed(self) -> None:
        """Re-publish position and beat schedule after the flow stream's timeline was set or moved."""
        if self.synced_to is not None:
            return
        self.mass.create_task(
            self._refresh_beat_schedule(),
            task_id=f"sendspin_beat_rebase_{self.protocol_id}",
            abort_existing=True,
        )
        # The position published at the play or seek command predates the audio.
        self._schedule_position_republish()

    def on_first_audio_heard(self) -> None:
        """Re-publish the position once a new stream's first audio is heard."""
        if self.synced_to is not None:
            return
        # The correction is smaller than a position jump, so nothing re-bases the queue on
        # it by itself. The queue belongs to the player this protocol is attached to, whose
        # state only follows on a deferred update: bring it up to date first.
        if (player := self.player) is not None:
            player.update_state(force_update=True)
            self.mass.players.on_player_position_jumped(player)
        # What was published at the play or seek command predates the audio, and the
        # queue may only now place the track in the flow stream.
        self._schedule_position_republish()

    def on_upcoming_item_changed(self) -> None:
        """Schedule the metadata of the item that plays next in the playback session."""
        # legacy clients never get the next item's metadata ahead
        if self.synced_to is not None or PlaybackMethod.PLAYER_QUEUE not in self.playback_methods:
            return
        self.mass.create_task(
            self._schedule_upcoming_metadata(),
            task_id=f"sendspin_upcoming_metadata_{self.protocol_id}",
            abort_existing=True,
        )

    def announcement_held(self) -> bool:
        """Return whether an announcement holds the queue this player plays from."""
        if self.player is None or not (
            queue_id := self.player.extra_data.get(ATTR_ANNOUNCEMENT_HELD_QUEUE)
        ):
            return False
        return (
            self._announcement_held_position_ms(self.mass.player_queues.get(queue_id)) is not None
        )

    def on_queue_updated(self, queue_id: str) -> None:
        """Push the repeat and shuffle state of the queue this player is playing."""
        current_media = self._player_media
        queue = self.mass.player_queues.get(queue_id)
        if (
            current_media is None
            and queue_id == self._published_held_queue_id
            and self.synced_to is None
            and self._announcement_held_position_ms(queue) is None
        ):
            # the announcement is over and the music did not come back: clear what was held
            self.mass.create_task(
                self.send_current_media_metadata(),
                task_id=f"sendspin_metadata_{self.protocol_id}",
                abort_existing=True,
            )
            return
        if (
            self.synced_to is not None
            or self._content_takeover_pending
            or current_media is None
            or current_media.source_id != queue_id
            or not current_media.queue_item_id
        ):
            return
        repeat, shuffle = self._repeat_shuffle(queue)
        self._publish_repeat_shuffle(repeat, shuffle=shuffle)
        if self._published_held != (self._announcement_held_position_ms(queue) is not None):
            self.mass.create_task(
                self.send_current_media_metadata(),
                task_id=f"sendspin_metadata_{self.protocol_id}",
                abort_existing=True,
            )

    def on_player_updated(self, player_id: str) -> None:
        """Follow the controls, repeat, shuffle and position of the source this player plays."""
        if (
            self._content_takeover_pending
            or (player := self.player) is None
            or (owner := self._playback_owner()) is None
            or player_id not in (player.player_id, owner.player_id)
        ):
            return
        self._publish_source_controls()
        # An external source can seek without restarting its stream. A queue item's
        # position follows the flow stream's timeline instead.
        if (
            self.synced_to is None
            and (media := self._player_media) is not None
            and not media.queue_item_id
            and (metadata_role := self._metadata_role) is not None
            and (published_ms := metadata_role.track_progress) is not None
        ):
            position_ms = self._compute_track_progress_ms(media, is_playing=self._player_playing)
            if duration := _known_duration(media):
                position_ms = min(position_ms, round(duration * 1000))
            if abs(position_ms - published_ms) > POSITION_JUMP_THRESHOLD * 1000:
                # Joins a send already in flight, which reads the position once its lookups end.
                self.mass.create_task(
                    self.send_current_media_metadata(),
                    task_id=f"sendspin_metadata_{self.protocol_id}",
                )

    async def send_current_media_metadata(self) -> None:
        """Send the current media metadata to the sendspin group."""
        if not self.available or self._content_takeover_pending:
            return
        generation = self._metadata_generation
        current_media = self._player_media
        if current_media is None:
            if self._published_held and self.announcement_held():
                # the clip of an announcement ended and the music is not back yet: the held
                # track stays on the clients instead of an empty one
                return
            async with self._metadata_lock:
                await self._clear_current_media_metadata(generation=generation)
            return
        media_identity = self._media_identity()
        # check if we are playing a MA queue item
        queue_item: QueueItem | None = None
        queue: PlayerQueue | None = None
        if current_media.source_id and current_media.queue_item_id:
            queue = self.mass.player_queues.get(current_media.source_id)
            queue_item = self.mass.player_queues.get_item(
                current_media.source_id, current_media.queue_item_id
            )

        # Runs even without a queue item so radio / Spotify Connect streams still get art.
        await self._send_album_artwork(current_media, generation=generation)
        if not self._metadata_publish_allowed(generation):
            return
        await self._send_artist_artwork(queue_item, generation=generation)
        if not self._metadata_publish_allowed(generation):
            return

        album_artist = await self._album_artist(queue_item)
        if not self._metadata_publish_allowed(generation):
            return

        # Pair the position with the playing state, which may have changed during the lookups.
        if (
            current_media := self._player_media
        ) is None or self._media_identity() != media_identity:
            return
        is_playing = self._player_playing
        metadata = self._build_current_media_metadata(
            current_media,
            queue_item,
            album_artist,
            is_playing=is_playing,
        )
        track_progress = metadata.track_progress
        if track_progress is None:
            return
        metadata, timestamp_us, held_ms = self._held_or_anchored(
            metadata, queue, queue_item, is_playing=is_playing
        )
        if held_ms is not None:
            track_progress, is_playing = held_ms, False

        if not self._metadata_publish_allowed(generation):
            return

        async with self._metadata_lock:
            if not self._metadata_publish_allowed(generation):
                return

            if (controller_role := self._controller_role) is not None:
                duration = _known_duration(current_media)
                controller_role.set_seek_max_ms(round(duration * 1000) if duration else None)
            if (metadata_role := self._metadata_role) is not None:
                metadata_role.set_metadata(metadata, timestamp_us=timestamp_us)
                self._published_item = (current_media.uri, current_media.queue_item_id)
                self._published_metadata = metadata
                self._published_effective_us = timestamp_us
                self._published_held_queue_id = (
                    current_media.source_id if held_ms is not None else None
                )
                # this metadata replaces the scheduled metadata
                self._scheduled_item = None
        self.on_upcoming_item_changed()

        if not self._metadata_publish_allowed(generation):
            return
        # Read only now, so a change published by on_queue_updated meanwhile is not undone.
        repeat, shuffle = self._repeat_shuffle(queue or self._active_queue_or_source())
        self._publish_repeat_shuffle(repeat, shuffle=shuffle)

        # Send color palette derived from the cover art (already computed by
        # the players controller with the Sendspin defined minimum contrast values).
        if (
            self._metadata_publish_allowed(generation)
            and (color_role := self._color_role) is not None
        ):
            self._send_color_palette(color_role, current_media.palette)

        if self._metadata_publish_allowed(generation):
            await self._send_beat_schedule(
                queue, queue_item, track_progress, is_playing, generation=generation
            )

    async def get_config_entries(self) -> list[ConfigEntry]:
        """Return all (provider/player specific) Config Entries for the player."""
        entries: list[ConfigEntry] = []
        entries.extend(await super().get_config_entries())
        player_role = self._player_role
        if self.playback_quality_codecs:
            # a new level applies to the stream that plays, which a restart would only cut off
            quality_entry = create_playback_quality_config_entry(self)
            quality_entry.requires_reload = False
            # a bridge takes uncompressed audio only: the protocol it rides on sets the quality
            quality_entry.hidden = isinstance(player_role, BridgePlayerRole)
            entries.append(quality_entry)
        entries.append(_CROSSFADE_DIFFERENT_SAMPLE_RATES_HIDDEN)

        if self.supports_static_delay:
            entries.append(
                ConfigEntry(
                    key=CONF_SENDSPIN_STATIC_DELAY,
                    type=ConfigEntryType.INTEGER,
                    required=False,
                    default_value=self.static_delay_default_ms,
                    range=(MIN_SENDSPIN_STATIC_DELAY, MAX_SENDSPIN_STATIC_DELAY),
                    immediate_apply=True,
                    # Not a advanced option since this will only show up for players where it is likely
                    # necessary to adjust the delay.
                    advanced=False,
                )
            )
        elif player_role is None and not self.api.is_connected:
            # aiosendspin keeps the commands the device last reported after its roles detach.
            player_state = self.api.get_role_state("player", PlayerPersistentState)
            if player_state is not None and not _OUTPUT_DELAY_COMMANDS.isdisjoint(
                player_state.state_supported_commands
            ):
                entries.append(
                    ConfigEntry(
                        key="sendspin_static_delay_disconnected", type=ConfigEntryType.LABEL
                    )
                )
        if cast("SendspinProvider", self.provider).is_virtual_player(self.protocol_id):
            # an entry for the owner keeps it in the config of a player nothing is stored for
            # yet, so it is stored once the config of the player is changed
            entries.append(
                ConfigEntry(
                    key=CONF_VIRTUAL_PLAYER_OWNER,
                    type=ConfigEntryType.STRING,
                    required=False,
                    hidden=True,
                )
            )

        return entries

    async def handle_config_action(
        self, action: str
    ) -> list[ConfigEntry] | ConfigActionResult | None:
        """Play a channel-order tone, or run one of the connection actions."""
        if action.startswith(PLAY_CHANNEL_TONE_PREFIX):
            return await self._play_channel_tone(action.removeprefix(PLAY_CHANNEL_TONE_PREFIX))
        return await super().handle_config_action(action)

    async def get_troubleshoot_problems(self) -> list[TroubleshootProblem]:
        """Return the problems the troubleshooter offers for a player playing through Sendspin."""
        # the delay is only offered for a device that takes it
        player_role = self._player_role
        if player_role is None or _OUTPUT_DELAY_COMMANDS.isdisjoint(
            player_role.state_supported_commands
        ):
            return []
        return [
            TroubleshootProblem(
                PROBLEM_OUT_OF_SYNC,
                settings={CONF_SENDSPIN_STATIC_DELAY: None},
                handover_step_id=(
                    TROUBLESHOOT_SENDSPIN_SYNC_STEP_ID if await self._can_be_measured() else None
                ),
            )
        ]

    def take_volume_reports(self) -> None:
        """
        Take the volume and mute its client reports until the protocol follows its client.

        For a new protocol object, also while it waits for its player. It ends when the
        protocol is attached or detached, or with stop_taking_volume_reports.
        """

        def _on_client_event(_client: SendspinClient, event: ClientEvent) -> None:
            if isinstance(event, VolumeChangedEvent):
                self._take_reported_volume(event.volume, event.muted)

        self.stop_taking_volume_reports()
        self._stop_taking_volume_reports = self.api.add_event_listener(_on_client_event)

    def stop_taking_volume_reports(self) -> None:
        """Stop taking the volume reports of the client, see take_volume_reports."""
        if (stop := self._stop_taking_volume_reports) is not None:
            self._stop_taking_volume_reports = None
            stop()

    def ride_on(self, underlying_protocol_id: str) -> None:
        """
        Make this client the bridge of another protocol of its device.

        A static delay the user set belongs to the protocol that carries the output: once
        another protocol carries it, the delay set for the protocol before is put aside, and
        the one set while the new protocol carried it before is back.

        :param underlying_protocol_id: Id of the protocol the bridge rides on.
        """
        super().ride_on(underlying_protocol_id)
        hand_static_delay_over(self.mass, self.protocol_id, underlying_protocol_id)

    async def on_attach(self, player: Player) -> None:
        """Follow the client, from the volume, mute and controls it declares now."""
        await super().on_attach(player)
        self.stop_taking_volume_reports()
        # a protocol attached again missed what its client reported while it was detached
        if (role := self._player_role) is not None:
            if (volume := role.get_player_volume()) is not None:
                self._attr_volume_level = volume
            if (muted := role.get_player_muted()) is not None:
                self._attr_volume_muted = muted
            # none declared can also be a newer connection that has not declared them yet
            if not self.control_features_pinned and role.state_supported_commands:
                self._sync_control_features(role.state_supported_commands)

    async def on_detach(self) -> None:
        """End the playback session of the protocol when it is detached from its player."""
        self.stop_taking_volume_reports()
        await self.playback_session.close()
        await super().on_detach()
        if (underlying_id := self.underlying_protocol_id) and not (
            self.mass.players.wants_protocol(self.protocol_id)
            and self.mass.config.is_protocol_switched_on(underlying_id)
        ):
            # this output was switched off: the bridge it rides on goes with it
            # the protocol it rides on was switched off: another bridge may take the device
            self.mass.create_task(evaluate_bridge_of(self.mass, underlying_id))

    def _subscribe_client_callbacks(self) -> None:
        """Subscribe to client and group events for the currently bound client."""
        super()._subscribe_client_callbacks()
        self.api.disconnect_behaviour = DisconnectBehaviour.STOP
        self._publish_source_controls()

    def _refresh_client_info(
        self,
        sendspin_client: SendspinClient,
        hello_payload: ClientHelloPayload | None = None,
    ) -> None:
        """Refresh player attributes from a Sendspin client hello/info payload."""
        super()._refresh_client_info(sendspin_client, hello_payload=hello_payload)
        client_info = hello_payload or sendspin_client.info
        if device_info := client_info.device_info:
            # determine if this is a web/app player based on product name or manufacturer
            # TODO: make this part of the spec and let clients explicitly report if they
            # are a web/app player instead of relying on heuristics
            self.is_web_player = (
                device_info.product_name
                in (
                    "Web Browser",
                    "Web Player",
                    "Mobile Application",
                    "PWA",
                )
                or device_info.manufacturer == "Music Assistant"
            )
        else:
            self.is_web_player = False
        if client_info.player_support:
            for role in sendspin_client.roles_by_family("player"):
                volume = role.get_player_volume()
                muted = role.get_player_muted()
                if volume is not None:
                    self._attr_volume_level = volume
                if muted is not None:
                    self._attr_volume_muted = muted
                if volume is not None or muted is not None:
                    break
        # virtual players are server-owned anchors that follow the same
        # hidden/standalone semantics as web players, without relying on the
        # device-info heuristics above
        is_standalone = self.is_web_player or cast(
            "SendspinProvider", self.provider
        ).is_virtual_player(self.protocol_id)
        # the migration of the split stores the same for a kept player of an older version
        # (SESSION_ONLY_DEFAULTS in controllers/config/player_split.py): keep them in line
        self._attr_expose_to_ha_by_default = not is_standalone
        self._attr_hidden_by_default = is_standalone
        self._attr_private = is_standalone
        self._attr_session_only = is_standalone

    def _on_group_changed(self, new_group: SendspinGroup) -> None:
        """Handle group change with controller commands and playback session cancellation."""
        # a start waiting for the Cast app or the outgoing playback was meant for the old group
        self._abort_pending_cast_start()
        self._publish_source_controls()
        # Cancel active playback - push stream belongs to the old group
        self.mass.create_task(self.playback_session.cancel("group changed"))
        # the artwork sent so far went to the old group, so the next send reaches the new one
        self.last_sent_artwork_url = None
        self.last_sent_artist_artwork_url = None
        self._scheduled_artwork = None
        super()._on_group_changed(new_group)

    def _on_group_stopped(self) -> None:
        """Cancel playback session when group stops and we are the leader."""
        if self.synced_to is not None:
            return
        if self._pending_cast_app_ready is not None:
            # the outgoing playback was already cancelled for the launch, so this stop
            # is an explicit one
            self._abort_pending_cast_start()
        # Bind the cancel to the session task that is live right now: by the time
        # the deferred task below runs, play_media may already have started a fresh
        # session, which must not be torn down by this stale group-stopped event.
        stale_task = self.playback_session.playback_task
        if stale_task is None or stale_task.done():
            return
        self.mass.create_task(self._cancel_stale_playback_session(stale_task))

    async def _cancel_stale_playback_session(self, task: asyncio.Task[None]) -> None:
        """Cancel the playback session only if the given task is still the active one."""
        if self.playback_session.playback_task is not task:
            return
        await self.playback_session.cancel("group stopped")

    async def _handle_controller_event(self, event: ControllerEvent) -> None:
        """Handle a controller event from the ControllerGroupRole."""
        if self.player is None:
            return
        player_id = self.player.player_id
        queue = self.mass.player_queues.get_active_queue(player_id)
        match event:
            case ControllerPlayEvent():
                await self.mass.players.cmd_play(player_id)
            case ControllerPauseEvent():
                await self.mass.players.cmd_pause(player_id)
            case ControllerStopEvent():
                await self.mass.players.cmd_stop(player_id)
            case ControllerNextEvent():
                await self.mass.players.cmd_next_track(player_id)
            case ControllerPreviousEvent():
                await self.mass.players.cmd_previous_track(player_id)
            case ControllerRepeatEvent(mode=mode):
                match mode:
                    case SendspinRepeatMode.OFF:
                        await self.mass.players.cmd_repeat(player_id, RepeatMode.OFF)
                    case SendspinRepeatMode.ONE:
                        await self.mass.players.cmd_repeat(player_id, RepeatMode.ONE)
                    case SendspinRepeatMode.ALL:
                        await self.mass.players.cmd_repeat(player_id, RepeatMode.ALL)
            case ControllerShuffleEvent(shuffle=shuffle):
                await self.mass.players.cmd_shuffle(player_id, shuffle_enabled=shuffle)
            case ControllerSeekEvent(position_ms=position_ms):
                await self._seek(player_id, queue, position_ms)
            case ControllerSeekRelativeEvent(offset_ms=offset_ms) if queue:
                target_ms = int(queue.corrected_elapsed_time * 1000) + offset_ms
                await self._seek(player_id, queue, target_ms)
            case ControllerSeekRelativeEvent(offset_ms=offset_ms):
                await self.mass.players.cmd_skip(player_id, round(offset_ms / 1000))

    async def _seek(self, player_id: str, queue: PlayerQueue | None, position_ms: int) -> None:
        """Seek what the player plays, clamped to the duration of the item."""
        duration: float | None
        if queue:
            if not (queue.current_item and queue.current_item.duration):
                return
            duration = queue.current_item.duration
        else:
            duration = _known_duration(media) if (media := self._player_media) else None
        position_ms = max(0, position_ms)
        if duration:
            # Clamp in case the duration changed after we advertised the seek range.
            position_ms = min(position_ms, int(duration * 1000))
        await self.mass.players.cmd_seek(player_id, position_ms // 1000)

    async def _sync_membership_from_group(self, group: SendspinGroup) -> None:
        """Sync MA/player + playback session membership from authoritative group state."""
        # Ignore stale events from a group we no longer belong to.
        if group is not self.api.group:
            return
        provider = cast("SendspinProvider", self.provider)
        members = _member_clients(provider, group.clients)
        followers = [c.client_id for c in members if c.client_id != self.protocol_id]
        is_leader = _group_leader_id(members) == self.protocol_id
        desired_group_members = [self.protocol_id, *followers] if is_leader else []
        # the speakers of a multi-channel player play for it, which renders nothing itself
        desired_session_members = (
            [
                c.client_id
                for c in group.clients
                if c.client_id != self.protocol_id and not provider.is_silent_client(c.client_id)
            ]
            if is_leader
            else []
        )
        if self._attr_group_members != desired_group_members:
            self._attr_group_members = desired_group_members
            self.update_state()
        # Only use STOP when we actually lead other members.
        self.api.disconnect_behaviour = (
            DisconnectBehaviour.STOP
            if is_leader and len(desired_session_members) > 0
            else DisconnectBehaviour.UNGROUP
        )
        await self.playback_session.sync_members(set(desired_session_members))
        if is_leader and desired_session_members:
            for client in group.clients:
                if provider.is_silent_client(client.client_id):
                    continue
                member = self.mass.players.get_protocol(client.client_id)
                if isinstance(member, SendspinPlayer):
                    await member._apply_preferred_format()
            await self._restart_for_group_width()

    async def _restart_for_group_width(self) -> None:
        """Restart playback when a membership change alters the session width."""
        session = self.playback_session
        if not session.playback_task or session.playback_task.done():
            return
        if session._pcm_format.channels == self.surround_group_channels():
            return
        media = self.current_media
        if media is None or not media.source_id:
            return
        queue = self.mass.player_queues.get(media.source_id)
        if queue is None:
            return
        position = int(queue.corrected_elapsed_time)
        if queue.current_item is not None and queue.current_item.duration:
            position = min(position, int(queue.current_item.duration))
        self.mass.create_task(self.mass.player_queues.seek(queue.queue_id, position))

    async def _stop_playback(self, *, hold: bool) -> None:
        """
        End the group stream and the playback session.

        :param hold: The stop stands in for a pause: bridges are told to hold instead of stop.
        """
        # A new item scheduled for its first audio is not shown yet: the group stop below
        # freezes what is in effect (the previous item) and drops the scheduled one.
        update_pending = self._metadata_update_pending()
        if self.player is not None:
            self.player.mark_stop_called()
        self._abort_pending_cast_start()
        self._attr_current_media = None
        self._attr_playback_state = PlaybackState.IDLE
        self._attr_elapsed_time = 0
        self._attr_elapsed_time_last_updated = time.time()
        self.update_state()
        async with self._metadata_lock:
            self._metadata_generation += 1
            self._content_takeover_pending = False
            # A queue parked on its item keeps showing it, frozen where playback stopped.
            if self._player_media is None:
                await self._clear_current_media_metadata(generation=self._metadata_generation)
            else:
                self._cancel_beat_retry()
                self._last_beat_queue_item_id = None
                self._last_beat_anchor_us = None
                if (visualizer_role := self._visualizer_role) is not None:
                    visualizer_role.clear_beat_schedule()
        # group.stop() snapshots the live position, which it can only do while the push
        # stream is up - cancelling first leaves it re-emitting a stale anchor. Teardown
        # goes in finally so a failing group stop can't strand the session, and nothing
        # may await between the two: the STOPPED event cancels this session inline, and a
        # suspension in between would let that cancel cut pipeline teardown short.
        try:
            await self.api.group.stop(keep_progress=True)
        finally:
            # Bridge members buffer seconds of audio on their downstream protocol
            # and keep that transport warm across stream ends; a user stop must
            # reach them so the device is silenced now instead of playing out its
            # buffer. Synchronous, so nothing suspends before the cancel below.
            self._notify_bridges_explicit_stop(self.api.group.clients, hold=hold)
            await self.playback_session.cancel("stop command")
            # A group stop that raised before ending the stream left the notify
            # above without effect (the bridges still saw themselves streaming).
            # The cancel is what ends the stream on that path, so deliver the
            # notify again; bridges already torn down ignore it.
            self._notify_bridges_explicit_stop(self.api.group.clients, hold=hold)
        # The stop cancelled any push still loading, or a scheduled update, either of which
        # may have left the previous item.
        if (
            self.synced_to is None
            and self._published_item is not None
            and (media := self._player_media) is not None
            and ((media.uri, media.queue_item_id) != self._published_item or update_pending)
        ):
            self.mass.create_task(
                self.send_current_media_metadata(),
                task_id=f"sendspin_metadata_{self.protocol_id}",
                abort_existing=True,
            )

    def _notify_bridges_explicit_stop(
        self, clients: Iterable[SendspinClient], *, hold: bool = False
    ) -> None:
        """
        Tell bridge roles among the given clients that playback was explicitly stopped.

        :param clients: The Sendspin clients whose bridge roles to notify.
        :param hold: The stop stands in for a pause: notify a hold instead.
        """
        for client in list(clients):
            for role in client.roles_by_family("player"):
                if not isinstance(role, BridgePlayerRole):
                    continue
                try:
                    if hold:
                        role.notify_hold()
                    else:
                        role.notify_explicit_stop()
                except Exception:
                    # Best effort: one bridge failing must not keep the stop
                    # from reaching the other members or the session teardown.
                    self.logger.exception(
                        "Error notifying bridge %s of an explicit stop", client.client_id
                    )

    @property
    def _player_media(self) -> PlayerMedia | None:
        """Return the media the player this protocol is attached to shows, if any."""
        return self.player.current_media if self.player is not None else None

    @property
    def _player_playing(self) -> bool:
        """Return whether the player this protocol is attached to is playing."""
        return self.player is not None and self.player.playback_state == PlaybackState.PLAYING

    @property
    def _published_held(self) -> bool:
        """Return whether the metadata last published was held at the position of an announcement."""
        return self._published_held_queue_id is not None

    @staticmethod
    def _announcement_held_position_ms(queue: PlayerQueue | None) -> int | None:
        """Return the position in ms an announcement holds the queue at, None if it does not."""
        if queue is None or not queue.extra_attributes.get(ATTR_ANNOUNCEMENT_IN_PROGRESS):
            return None
        return max(0, int(queue.elapsed_time * 1000))

    def _held_or_anchored(
        self,
        metadata: Metadata,
        queue: PlayerQueue | None,
        queue_item: QueueItem | None,
        *,
        is_playing: bool,
    ) -> tuple[Metadata, int | None, int | None]:
        """
        Return the metadata to publish, the server-clock time it takes effect at and the held position.

        :param metadata: The metadata of the track as the player plays it.
        :param queue: The queue the track plays from.
        :param queue_item: The queue item of the track.
        :param is_playing: Whether the player is playing.
        """
        held_ms = self._announcement_held_position_ms(queue)
        if held_ms is None:
            metadata, timestamp_us = self._timeline_anchored(
                metadata, queue, queue_item, is_playing=is_playing
            )
            return metadata, timestamp_us, None
        # the clip of an announcement plays on the device: the track stands still where
        # the music resumes from, instead of counting along with the clip
        return replace(metadata, track_progress=held_ms, playback_speed=0), None, held_ms

    def _media_identity(self) -> tuple[object, ...] | None:
        """Return the current media values that trigger on_player_media_updated when changed."""
        if (current_media := self._player_media) is None:
            return None
        return tuple(getattr(current_media, field) for field in _MEDIA_IDENTITY_FIELDS)

    def _get_cast_bridge_manager(self) -> SendspinBridgeManager | None:
        """Return the Chromecast provider's Sendspin bridge manager, if loaded."""
        chromecast_provider = self.mass.get_provider("chromecast")
        if chromecast_provider is None:
            return None
        manager = getattr(chromecast_provider, "bridge_manager", None)
        if manager is None:
            return None
        return cast("SendspinBridgeManager", manager)

    async def _wait_for_cast_app(
        self, cast_app_ready: asyncio.Future[None], generation: int
    ) -> bool:
        """
        Wait for the Sendspin Cast app to report ready, cancelling playback if it doesn't.

        :param cast_app_ready: The bridge's cast-ready future.
        :param generation: The play_media call's playback generation.
        :return: Whether playback should still start: False once stopped or replaced.
        """
        self._pending_cast_app_ready = cast_app_ready
        try:
            await asyncio.wait_for(asyncio.shield(cast_app_ready), timeout=CAST_APP_READY_TIMEOUT)
        except BaseException as exc:
            task = asyncio.current_task()
            # a stop or a newer play cancels the future; a failed launch is this call's
            # to report, also when it already withdrew this output and so regrouped it
            launch_failed = cast_app_ready.done() and not cast_app_ready.cancelled()
            if (
                generation != self._play_generation
                and not launch_failed
                and not (task and task.cancelling())
            ):
                # stopped or replaced while waiting; whoever did that owns the cleanup
                return False
            if not cast_app_ready.done():
                cast_app_ready.cancel()
            # Cancel the playback session so we don't keep streaming to a
            # device that never reported ready.
            with suppress(Exception):
                await self.playback_session.cancel("cast app readiness failed")
            if isinstance(exc, TimeoutError):
                raise PlayerCommandFailed(
                    f"Cast app on {self.display_name} did not report ready within 30s",
                    translation_key="cast_app_not_ready",
                    translation_owner=self.translation_owner,
                    translation_args=[self.display_name],
                ) from None
            raise
        finally:
            if self._pending_cast_app_ready is cast_app_ready:
                self._pending_cast_app_ready = None
        return generation == self._play_generation

    def _cast_bridges_to_wait_for(self) -> list[SendspinChromecastBridge]:
        """
        Return the bridges of the other group members whose Cast app a playback start waits for.

        Empty while the group plays, so that a member that does not come up only holds back a
        start from idle, not every track change and seek.
        """
        if not (mgr := self._get_cast_bridge_manager()) or self.api.group.has_active_stream:
            return []
        bridges = (
            mgr.get_bridge_by_client_id(client.client_id)
            for client in self.api.group.clients
            if client is not self.api
        )
        return [b for b in bridges if b is not None and b.cast_player.available]

    async def _wait_for_member_cast_apps(
        self,
        members_ready: dict[SendspinChromecastBridge, asyncio.Future[None]],
        generation: int,
    ) -> bool:
        """
        Give the Sendspin Cast apps of the group members time to report ready.

        Playback starts without a member that fails or does not make it in time.

        :param members_ready: The cast-ready future of each member to wait for, by its bridge.
        :param generation: The play_media call's playback generation.
        :return: Whether playback should still start: False once stopped or replaced.
        """
        waiter = asyncio.ensure_future(
            asyncio.wait(members_ready.values(), timeout=CAST_MEMBERS_READY_TIMEOUT)
        )
        self._pending_cast_app_ready = waiter
        try:
            # unlike awaiting the waiter itself, this returns when an abort cancels it
            await asyncio.wait([waiter])
        finally:
            waiter.cancel()
            if self._pending_cast_app_ready is waiter:
                self._pending_cast_app_ready = None
        if generation != self._play_generation:
            return False
        if late := [
            bridge.cast_player.display_name
            for bridge, ready in members_ready.items()
            if not ready.done()
        ]:
            self.logger.warning(
                "Starting playback on %s without waiting longer for the Cast app on %s",
                self.display_name,
                ", ".join(late),
            )
        return True

    def _abort_pending_cast_start(self) -> None:
        """Drop a playback start that waits for a Cast app or for the outgoing playback to end."""
        self._play_generation += 1
        if (pending := self._pending_cast_app_ready) is not None and not pending.done():
            pending.cancel()

    async def _apply_preferred_format(self) -> None:
        """Set the client's format for the playback quality setting and the session sample rate."""
        player_role = self._player_role
        if player_role is None:
            return
        player_role.set_preferred_format(
            *self._session_format(player_role, self._session_sample_rate)
        )

    def _played_session_format(
        self,
        player_role: PlayerRoleProtocol,
        session_sample_rate: int,
        channels: int | None = None,
    ) -> tuple[SendspinAudioFormat, AudioCodec] | None:
        """
        Return the format and codec a client plays in a session at a sample rate.

        :param player_role: The player role of the client.
        :param session_sample_rate: The sample rate of the session.
        :param channels: The number of channels the client must be streamed in, None for any.
        :return: The format and codec, or None for a client that lists no format.
        """
        audio_format, codec = self._session_format(player_role, session_sample_rate, channels)
        if audio_format is not None and codec is not None:
            return audio_format, codec
        if (default := self._default_format(player_role)) is None:
            return None
        return (
            SendspinAudioFormat(
                sample_rate=default.sample_rate,
                bit_depth=default.bit_depth,
                channels=default.channels,
            ),
            default.codec,
        )

    def _uses_surround_session_format(self) -> bool:
        """Return whether this player asks a client for its surround width."""
        return True

    def _session_format(
        self,
        player_role: PlayerRoleProtocol,
        session_sample_rate: int | None,
        channels: int | None = None,
    ) -> tuple[SendspinAudioFormat | None, AudioCodec | None]:
        """
        Return the client's format for a session sample rate, or (None, None) for its default.

        Only the formats the client is streamed in are considered (see `_stream_formats`).
        A surround layout is taken at the session rate when the client offers it there,
        and otherwise at the nearest rate the client offers it, because the PCM the
        server opens is already that width. Without a surround layout, a session whose
        rate is not the client's first format uses the format of that rate.

        :param player_role: The player role of this client.
        :param session_sample_rate: The sample rate the session follows, None for none.
        :param channels: The number of channels the client must be streamed in, None for any.
        """
        formats = self._stream_formats(player_role, channels)
        if not formats:
            return None, None
        default = formats[0]
        wanted = self.surround_session_channels()
        # a combined set stays stereo, and a speaker on one channel takes the format
        # it lists. Prefer that listed count, not the set width of two.
        if channels is not None:
            prefer_channels = channels
        elif self._uses_surround_session_format():
            prefer_channels = wanted
        else:
            prefer_channels = default.channels
        candidates = [fmt for fmt in formats if fmt.sample_rate == session_sample_rate]
        own = self._default_format(player_role)
        # Surround off, or a stereo member of a wide group, must not leave the client
        # on a wider format it lists or asks for first. Returning none lets that
        # client play the wider default while the session carries stereo.
        listed_wider = default.channels != wanted or (own is not None and own.channels != wanted)
        if wanted <= 2 and (
            self.surround_group_channels() > 2
            or (self._uses_surround_session_format() and listed_wider)
        ):
            stereo = [fmt for fmt in formats if fmt.channels == 2] or [
                fmt for fmt in formats if fmt.channels <= 2
            ]
            at_rate = [fmt for fmt in stereo if fmt.sample_rate == session_sample_rate]
            chosen = at_rate or stereo
            if chosen:
                best = max(chosen, key=lambda fmt: fmt.bit_depth)
                return (
                    SendspinAudioFormat(
                        sample_rate=best.sample_rate,
                        bit_depth=best.bit_depth,
                        channels=best.channels,
                    ),
                    best.codec,
                )
        wide = (
            [fmt for fmt in formats if fmt.channels == wanted]
            if self._uses_surround_session_format() and wanted > 2
            else []
        )
        at_rate = [fmt for fmt in wide if fmt.sample_rate == session_sample_rate]
        if at_rate:
            # the session rate has a format of the surround layout, which wins over a
            # stereo format at the same rate
            best = max(at_rate, key=lambda fmt: fmt.bit_depth)
        elif wide:
            # the server's PCM is already this width, so a stereo format at the
            # session rate must not become the format the client is asked to play
            if session_sample_rate is None:
                best = max(wide, key=lambda fmt: fmt.bit_depth)
            else:
                best = max(
                    wide,
                    key=lambda fmt: (
                        -abs(fmt.sample_rate - session_sample_rate),
                        fmt.bit_depth,
                    ),
                )
        elif candidates and session_sample_rate != default.sample_rate:
            best = max(candidates, key=lambda fmt: (fmt.channels == prefer_channels, fmt.bit_depth))
        elif (
            own is not None
            and own.codec == default.codec
            and (channels is None or own.channels == channels)
            and (not self._uses_surround_session_format() or own.channels == wanted)
        ):
            # the codec the client picks itself: it plays its own format in it while the
            # server sets none
            return None, None
        else:
            best = default
        audio_format = SendspinAudioFormat(
            sample_rate=best.sample_rate, bit_depth=best.bit_depth, channels=best.channels
        )
        return audio_format, best.codec

    def _default_format(self, player_role: PlayerRoleProtocol) -> SupportedAudioFormat | None:
        """
        Return the format the client plays while the server sets none.

        :param player_role: The player role of this client.
        """
        formats = player_role.get_supported_formats() or []
        # the player role picks the format the client asks for before its first choice
        requested = self._requested_format(player_role)
        return next(
            (fmt for fmt in formats if requested is not None and requested.matches(fmt)),
            formats[0] if formats else None,
        )

    def _requested_format(self, player_role: PlayerRoleProtocol) -> SupportedAudioFormat | None:
        """
        Return the format the client asks for in its client/state, None without one.

        :param player_role: The player role of this client.
        """
        if not isinstance(player_role, PlayerV1Role):
            return None
        # the player role keeps this format to itself
        try:
            return player_role._client_format
        except AttributeError:
            if not SendspinPlayer._requested_format_unreadable:
                SendspinPlayer._requested_format_unreadable = True
                self.logger.warning(
                    "Cannot read the format Sendspin clients ask for, the sample rate of "
                    "a group's next session is predicted from their first choice"
                )
            return None

    def _played_sample_rates(self, player_role: PlayerRoleProtocol | None) -> list[tuple[int, int]]:
        """
        Return the (sample_rate, bit_depth) pairs of the client's formats in its streamed codec.

        :param player_role: The player role of this client, None while it has none.
        """
        # not cached: the player role / reported formats can change after the
        # client (re)registers, so we always re-resolve from the live role state
        if player_role is None:
            return [(44100, 16)]
        formats = self._codec_formats(player_role)
        return sorted({(fmt.sample_rate, fmt.bit_depth) for fmt in formats}) or [(44100, 16)]

    def _stream_formats(
        self, player_role: PlayerRoleProtocol, channels: int | None = None
    ) -> list[SupportedAudioFormat]:
        """
        Return the formats the client can be streamed in, in client priority order.

        Those are its formats in the codec it is streamed in (see `_codec_formats`). With a
        number of channels, only the formats with that many channels count; when that codec has
        none, those in the codec of the first one the client lists.

        :param player_role: The player role of this client.
        :param channels: The number of channels the client must be streamed in, None for any.
        """
        formats = self._codec_formats(player_role)
        if channels is None:
            return formats
        if fitting := [fmt for fmt in formats if fmt.channels == channels]:
            return fitting
        fitting = [
            fmt for fmt in player_role.get_supported_formats() or [] if fmt.channels == channels
        ]
        return [fmt for fmt in fitting if fmt.codec == fitting[0].codec]

    def _codec_formats(self, player_role: PlayerRoleProtocol) -> list[SupportedAudioFormat]:
        """
        Return the client's formats in the codec it is streamed in, in client priority order.

        That is the codec of the playback quality setting when the client offers it, else the
        codec the client picks itself.

        :param player_role: The player role of this client.
        """
        formats = player_role.get_supported_formats() or []
        # the stored level rather than the default of the entry: that default is worked out
        # when the client attaches, before the client has said which format it asks for
        level = self.mass.config.get_protocol_value(self.protocol_id, CONF_PLAYBACK_QUALITY)
        picked = [
            fmt for fmt in formats if PlaybackQuality.from_codec(_content_type(fmt.codec)) == level
        ]
        if picked:
            return picked
        own = self._default_format(player_role)
        return [fmt for fmt in formats if own is not None and fmt.codec == own.codec]

    def _schedule_static_delay_entry(self) -> None:
        """Load the static delay entry of a registered player that only now accepts a delay."""
        if (
            self.player is None
            or not self.supports_static_delay
            or CONF_SENDSPIN_STATIC_DELAY in self.config.values
        ):
            return
        self.mass.create_task(
            self.load_static_delay_entry(),
            task_id=f"sendspin_static_delay_entry_{self.protocol_id}",
        )

    def _own_static_delay(self) -> int | None:
        """
        Return the static delay a native client keeps itself, in milliseconds.

        None for a bridge, whose delay Music Assistant keeps, and for a client that accepts none.
        """
        if self.underlying_protocol_id is not None:
            return None
        player_role = self._player_role
        if player_role is None or not self.supports_static_delay:
            return None
        return player_role.get_output_delay_ms()

    @property
    def _configured_static_delay(self) -> int:
        """Return the static delay of the config, in milliseconds."""
        return cast(
            "int",
            self.config.get_value(CONF_SENDSPIN_STATIC_DELAY, self.static_delay_default_ms),
        )

    async def _apply_static_delay(self) -> None:
        """Read config and send the output delay command if supported."""
        player_role = self._player_role
        if player_role is None:
            return

        config_value = self._configured_static_delay
        player_role.set_output_delay(config_value)
        if self.supports_static_delay:
            self._agreed_static_delay = config_value

    async def _can_be_measured(self) -> bool:
        """Return whether Sendspin Sync can measure this player against another speaker."""
        if self.player is None:
            return False
        # as the page of Sendspin Sync lists them, so the two never disagree
        calibration = cast("SendspinProvider", self.provider).calibration
        eligible = {speaker.player_id for speaker in await calibration.get_eligible_players()}
        return self.player.player_id in eligible and len(eligible) > 1

    def _take_reported_volume(self, volume: int, muted: bool) -> None:
        """Take the volume and mute the client reported, and the controls it declares with them."""
        self._attr_volume_level = volume
        self._attr_volume_muted = muted
        if not self.control_features_pinned and (role := self._player_role) is not None:
            self._sync_control_features(role.state_supported_commands)

    def _sync_control_features(self, commands: Iterable[PlayerCommand]) -> None:
        """Expose volume/mute control exactly for the commands the player accepts."""
        accepted = set(commands)
        for command, feature in _CONTROL_FEATURES.items():
            if command in accepted:
                self._attr_supported_features.add(feature)
            else:
                self._attr_supported_features.discard(feature)

    async def _publish_artwork(
        self,
        image: Image.Image | None,
        artwork_url: str | None,
        generation: int,
        *,
        artist: bool = False,
    ) -> None:
        """Publish artwork and update its cache after a successful setter call."""
        async with self._metadata_lock:
            if not self._metadata_publish_allowed(generation):
                return
            artwork_role = self._artwork_role
            if artwork_role is None:
                return
            if artist:
                await artwork_role.set_artist_artwork(image)
                self.last_sent_artist_artwork_url = artwork_url
            else:
                await artwork_role.set_album_artwork(image)
                self.last_sent_artwork_url = artwork_url
                self._scheduled_artwork = None

    async def _send_album_artwork(
        self, current_media: PlayerMedia, *, generation: int | None = None
    ) -> str | None:
        """
        Send album artwork to the sendspin group.

        :param current_media: The current player media.
        :param generation: Metadata generation allowed to publish.
        """
        generation = self._metadata_generation if generation is None else generation
        self._settle_scheduled_artwork()
        # image_url is resolved per-source upstream (radio / Spotify Connect / queue items).
        artwork_url = current_media.image_url
        if self._metadata_publish_allowed(generation) and artwork_url != self.last_sent_artwork_url:
            image = (
                await self._fetch_album_artwork(artwork_url) if artwork_url is not None else None
            )
            if image is not None:
                await self._publish_artwork(image, artwork_url, generation)
            elif self.last_sent_artwork_url is not None:
                # a failed load records no URL, so the next push loads it again
                await self._publish_artwork(None, None, generation)

        return artwork_url

    async def _fetch_album_artwork(self, artwork_url: str) -> Image.Image | None:
        """
        Return the album artwork at the given URL, or None when it cannot be loaded.

        :param artwork_url: The resolved image URL of the media.
        """
        # Fetch from the resolved URL so the bytes match artwork_url, even when
        # radio now-playing art differs from the queue item's own image.
        try:
            image_data = await self.mass.metadata.get_thumbnail(artwork_url, provider="builtin")
        except MediaNotFoundError, ValueError:
            # artwork file is gone or can't be decoded; skip rather than crash the send
            return None
        if not isinstance(image_data, bytes):
            return None
        # decode through the guard so undecodable art (e.g. SVG) is skipped, not crashed
        return await self._decode_artwork(image_data)

    async def _schedule_upcoming_metadata(self) -> None:
        """Schedule the metadata and album artwork of the next session item at its start."""
        generation = self._metadata_generation
        published_item = self._published_item
        upcoming = self.playback_session.upcoming_item()
        # Clients hold one scheduled update, so wait until the playing item is published.
        if self._metadata_update_pending():
            return
        if (
            upcoming is None
            or published_item is None
            or published_item[1] != upcoming[0].queue_item_id
        ):
            await self._cancel_upcoming_metadata(generation)
            return
        _, media, start_us = upcoming
        if (
            (player := self.player) is None
            or not media.source_id
            or not media.queue_item_id
            or (queue := self.mass.player_queues.get(media.source_id)) is None
            or (queue_item := self.mass.player_queues.get_item(queue.queue_id, media.queue_item_id))
            is None
        ):
            await self._cancel_upcoming_metadata(generation)
            return
        next_media = player.queue_item_media(queue, queue_item)
        self._settle_scheduled_artwork()
        scheduled_artwork = self._scheduled_artwork[:2] if self._scheduled_artwork else None
        artwork: tuple[str | None, int] | None = None
        if next_media.image_url != self.last_sent_artwork_url:
            artwork = (next_media.image_url, start_us)
        # A crossfade starts the item's own audio past its start.
        start_ms = (
            int(queue_item.streamdetails.seek_position * 1000) if queue_item.streamdetails else 0
        )
        scheduled_item = (media.queue_item_id, start_us, start_ms)
        if self._scheduled_item == scheduled_item and scheduled_artwork == artwork:
            return
        album_artist = await self._album_artist(queue_item)
        metadata = replace(
            self._build_current_media_metadata(
                next_media, queue_item, album_artist, is_playing=self._player_playing
            ),
            track_progress=start_ms,
        )
        image: Image.Image | None = None
        if artwork is not None and artwork != scheduled_artwork and next_media.image_url:
            image = await self._fetch_album_artwork(next_media.image_url)
        async with self._metadata_lock:
            if (
                not self._metadata_publish_allowed(generation)
                or self._published_item != published_item
            ):
                return
            if (metadata_role := self._metadata_role) is not None:
                metadata_role.set_metadata(metadata, timestamp_us=start_us)
                self._scheduled_item = scheduled_item
            scheduled_artwork = self._scheduled_artwork[:2] if self._scheduled_artwork else None
            if (artwork_role := self._artwork_role) is not None and artwork != scheduled_artwork:
                # aiosendspin takes the change before it sends, so record it before awaiting
                self._scheduled_artwork = None if artwork is None else (*artwork, image is not None)
                if artwork is None:
                    await artwork_role.cancel_scheduled(ArtworkSource.ALBUM)
                else:
                    await artwork_role.set_album_artwork(image, timestamp_us=start_us)

    async def _cancel_upcoming_metadata(self, generation: int) -> None:
        """
        Cancel the metadata and album artwork scheduled for the next item.

        :param generation: Metadata generation allowed to publish.
        """
        self._settle_scheduled_artwork()
        if self._scheduled_item is None and self._scheduled_artwork is None:
            return
        async with self._metadata_lock:
            if not self._metadata_publish_allowed(generation):
                return
            if (metadata_role := self._metadata_role) is not None:
                metadata_role.cancel_scheduled()
            scheduled_artwork, self._scheduled_artwork = self._scheduled_artwork, None
            self._scheduled_item = None
            if scheduled_artwork is not None and (artwork_role := self._artwork_role):
                await artwork_role.cancel_scheduled(ArtworkSource.ALBUM)

    def _settle_scheduled_artwork(self) -> None:
        """Count the scheduled album artwork as sent once its start time has passed."""
        if self._scheduled_artwork is None:
            return
        artwork_url, start_us, loaded = self._scheduled_artwork
        provider = cast("SendspinProvider", self.provider)
        if start_us <= provider.server_api.clock.now_us():
            # a URL that failed to load is not counted as sent, so the next push loads it again
            self.last_sent_artwork_url = artwork_url if loaded else None
            self._scheduled_artwork = None

    async def _album_artist(self, queue_item: QueueItem | None) -> str | None:
        """
        Return the album artist of a queue item's track, if known.

        :param queue_item: The queue item to look up.
        """
        if not queue_item or not queue_item.media_item or not is_track(queue_item.media_item):
            return None
        album_mapping = queue_item.media_item.album
        if album_mapping is None:
            return None
        full_album: Album | None
        if isinstance(album_mapping, Album):
            full_album = album_mapping
        else:
            result = await self.mass.music.get_library_item_by_prov_id(
                MediaType.ALBUM, album_mapping.item_id, album_mapping.provider
            )
            full_album = result if isinstance(result, Album) else None
        if full_album and full_album.artists:
            return full_album.artist_str
        return None

    async def _send_artist_artwork(
        self, current_item: QueueItem | None, *, generation: int | None = None
    ) -> None:
        """Send artist artwork to the sendspin group."""
        generation = self._metadata_generation if generation is None else generation
        artist_artwork_url: str | None = None

        if (
            current_item is not None
            and current_item.media_item is not None
            and is_track(current_item.media_item)
        ):
            artists = current_item.media_item.artists
            if artists:
                primary_artist = artists[0]
                # Prefer a full library artist (has reliable up-to-date artwork) over
                # the ItemMapping in the queue item, which often has image=None.
                result = await self.mass.music.get_library_item_by_prov_id(
                    MediaType.ARTIST, primary_artist.item_id, primary_artist.provider
                )
                artist_item = result if isinstance(result, Artist) else None
                image = artist_item.image if artist_item is not None else primary_artist.image
                if image is not None:
                    artist_artwork_url = self.mass.metadata.get_image_url(image)

        if (
            self._metadata_publish_allowed(generation)
            and artist_artwork_url != self.last_sent_artist_artwork_url
        ):
            artist_image: Image.Image | None = None
            if artist_artwork_url is not None:
                # Fetch bytes from the already-resolved URL to avoid the secondary
                # provider lookup that get_image_data_for_item triggers for ItemMappings.
                try:
                    artist_image_data = await self.mass.metadata.get_thumbnail(
                        artist_artwork_url, provider="builtin"
                    )
                except MediaNotFoundError, ValueError:
                    # artwork file is gone or can't be decoded; clear rather than crash the send
                    artist_image_data = None
                if isinstance(artist_image_data, bytes):
                    artist_image = await self._decode_artwork(artist_image_data)
            if artist_image is not None:
                await self._publish_artwork(
                    artist_image, artist_artwork_url, generation, artist=True
                )
            elif self.last_sent_artist_artwork_url is not None:
                await self._publish_artwork(None, None, generation, artist=True)

    async def _decode_artwork(self, image_data: bytes) -> Image.Image | None:
        """
        Decode artwork bytes into a Pillow image, returning None if undecodable.

        :param image_data: Raw image bytes to decode.
        """

        def _open() -> Image.Image:
            img = Image.open(BytesIO(image_data))
            img.load()
            return img

        try:
            return await asyncio.to_thread(_open)
        except (OSError, ValueError) as err:
            self.logger.debug("Skipping undecodable artwork: %s", err)
            return None

    def _metadata_update_pending(self) -> bool:
        """Return whether the metadata last published is still scheduled to take effect."""
        if self._published_effective_us is None:
            return False
        provider = cast("SendspinProvider", self.provider)
        return self._published_effective_us > provider.server_api.clock.now_us()

    def _metadata_publish_allowed(self, generation: int) -> bool:
        """Return whether a metadata task still owns the current snapshot."""
        return generation == self._metadata_generation and not self._content_takeover_pending

    def _build_current_media_metadata(
        self,
        current_media: PlayerMedia,
        queue_item: QueueItem | None,
        album_artist: str | None = None,
        *,
        is_playing: bool,
    ) -> Metadata:
        """Build metadata for the current media item."""
        track_number: int | None = None
        year: int | None = None
        if queue_item and queue_item.media_item and is_track(queue_item.media_item):
            track = queue_item.media_item
            track_number = track.track_number or None
            if track.album is not None:
                year = track.album.year
        track_duration_ms = round((_known_duration(current_media) or 0) * 1000)
        is_playing = self._player_playing
        track_progress = self._compute_track_progress_ms(current_media, is_playing=is_playing)
        if track_duration_ms:
            track_progress = min(track_progress, track_duration_ms)
        speed = (
            float(queue_item.extra_attributes.get("playback_speed") or 1.0) if queue_item else 1.0
        )

        return Metadata(
            title=current_media.title,
            artist=current_media.artist,
            album_artist=album_artist,
            album=current_media.album,
            artwork_url=current_media.image_url,
            year=year,
            track=track_number,
            track_duration=track_duration_ms,
            track_progress=track_progress,
            playback_speed=round(speed * 1000) if is_playing else 0,
        )

    async def _clear_current_media_metadata(self, *, generation: int | None = None) -> None:
        """Clear all metadata and artwork from the sendspin group."""
        if generation is not None and generation != self._metadata_generation:
            return
        # Stop any in-flight beat-analysis polling task
        self._cancel_beat_retry()
        if (metadata_role := self._metadata_role) is not None:
            metadata_role.clear()
        if (visualizer_role := self._visualizer_role) is not None:
            visualizer_role.clear_beat_schedule()
            # Reset to PENDING so beats are re-deferred until the next track's analysis lands.
            visualizer_role.set_beat_availability(BeatAvailability.PENDING)
        if (artwork_role := self._artwork_role) is not None:
            await artwork_role.set_album_artwork(None)
            await artwork_role.set_artist_artwork(None)
        if (color_role := self._color_role) is not None:
            color_role.clear()
        if (controller_role := self._controller_role) is not None:
            controller_role.set_seek_max_ms(None)
        self.last_sent_artwork_url = None
        self.last_sent_artist_artwork_url = None
        self._published_item = None
        self._published_metadata = None
        self._published_held_queue_id = None
        self._published_effective_us = None
        self._scheduled_item = None
        self._scheduled_artwork = None
        self._last_beat_queue_item_id = None
        self._last_beat_anchor_us = None

    @staticmethod
    def _repeat_shuffle(
        playing: PlayerQueue | PlayerSource | None,
    ) -> tuple[SendspinRepeatMode, bool]:
        """Return the repeat mode and shuffle state of a queue or source in Sendspin terms."""
        repeat = SendspinRepeatMode.OFF
        if playing and playing.repeat_mode == RepeatMode.ALL:
            repeat = SendspinRepeatMode.ALL
        elif playing and playing.repeat_mode == RepeatMode.ONE:
            repeat = SendspinRepeatMode.ONE
        return repeat, bool(playing and playing.shuffle_enabled)

    def _playback_owner(self) -> Player | None:
        """Return the sync leader of this player or the group that holds it, else the player."""
        if (player := self.player) is None:
            return None
        return self.mass.players.get_playback_owner(player)

    def _active_queue_or_source(self) -> PlayerQueue | PlayerSource | None:
        """Return the queue the player plays, or else the source it plays."""
        if (player := self.player) is None:
            return None
        return get_active_queue_or_source(self.mass, player)

    def _publish_source_controls(self) -> None:
        """Advertise the commands of what the player plays, with its repeat and shuffle state."""
        # the controls belong to the whole group, so a member that just joined does not set them
        if (controller_role := self._controller_role) is None or _group_leader_id(
            _member_clients(cast("SendspinProvider", self.provider), self.api.group.clients)
        ) != self.protocol_id:
            return
        playing = self._active_queue_or_source()
        controller_role.set_supported_commands(_controller_commands(playing))
        repeat, shuffle = self._repeat_shuffle(playing)
        self._publish_repeat_shuffle(repeat, shuffle=shuffle)

    def _publish_repeat_shuffle(self, repeat: SendspinRepeatMode, *, shuffle: bool) -> None:
        """Push repeat/shuffle to the controller state."""
        if (controller_role := self._controller_role) is not None:
            controller_role.set_repeat(repeat)
            controller_role.set_shuffle(shuffle=shuffle)

    def _send_color_palette(
        self, color_role: ColorGroupRole, palette: MediaItemPalette | None
    ) -> None:
        """Push the palette already attached to current_media to the sendspin group."""
        if palette is None:
            color_role.clear()
            return
        color_role.set_color(
            Color(
                background_dark=palette.background_dark,
                background_light=palette.background_light,
                primary=palette.primary,
                accent=palette.accent,
                on_dark=palette.on_dark,
                on_light=palette.on_light,
            )
        )

    def _compute_track_progress_ms(self, current_media: PlayerMedia, *, is_playing: bool) -> int:
        """
        Resolve current track position in ms from queue/media elapsed time.

        Prefer queue/media elapsed as source of truth. Only interpolate while
        actively playing; for paused/idle states keep the last fixed position.
        """
        elapsed_time: float | None = (
            float(current_media.elapsed_time) if current_media.elapsed_time is not None else None
        )
        if is_playing and (corrected := current_media.corrected_elapsed_time) is not None:
            elapsed_time = corrected
        if elapsed_time is None:
            elapsed_time = self.corrected_elapsed_time if is_playing else self.elapsed_time
        return max(0, int(elapsed_time * 1000)) if elapsed_time is not None else 0

    async def _refresh_beat_schedule(self) -> None:
        """
        Re-attempt beat hydration only, without re-pushing metadata/artwork.

        Lighter than `send_current_media_metadata`: the retry poller uses this so
        late-arriving analysis lands without re-running the full pipeline.
        """
        current_media = self._player_media
        if current_media is None:
            return
        queue_item: QueueItem | None = None
        queue: PlayerQueue | None = None
        if current_media.source_id and current_media.queue_item_id:
            queue = self.mass.player_queues.get(current_media.source_id)
            queue_item = self.mass.player_queues.get_item(
                current_media.source_id, current_media.queue_item_id
            )
        if self._announcement_held_position_ms(queue) is not None:
            return
        is_playing = self._player_playing
        track_progress = self._compute_track_progress_ms(current_media, is_playing=is_playing)
        await self._send_beat_schedule(
            queue, queue_item, track_progress, is_playing, generation=self._metadata_generation
        )

    @staticmethod
    def _flow_track_offset_us(
        pq_data: PlayerQueueData | None, queue_item: QueueItem, flow_position_s: float
    ) -> int | None:
        """
        Return the current track's flow-stream start offset (minus file seek), in µs.

        Sums the streamed duration of every track committed before the current
        one in the queue-flow stream, so beats anchor to this track's start
        rather than the first track's. Returns None when the flow log hasn't
        recorded this track yet, so the caller falls back to the progress anchor.
        A track that appears more than once resolves to its latest pass that has
        started by ``flow_position_s``, the flow-stream position playing now.

        A track whose intro was crossfade-trimmed loses its raw seek position
        (only the elapsed-inflated value survives), so its anchor can be off by
        up to the crossfade duration. Exact handling needs a raw-seek field on
        the flow log entry.
        """
        if (
            start := SendspinPlayer._flow_track_start(pq_data, queue_item, flow_position_s)
        ) is None:
            return None
        track_flow_start_s, file_seek_s = start
        return int((track_flow_start_s - file_seek_s) * 1_000_000)

    @staticmethod
    def _flow_track_start(
        pq_data: PlayerQueueData | None, queue_item: QueueItem, flow_position_s: float
    ) -> tuple[float, float] | None:
        """
        Return where the current track starts in the flow stream, and its file seek position.

        The start is stream-time (the flow log counts streamed seconds), the seek media-time.
        See `_flow_track_offset_us` for which pass of a repeated track is taken.
        """
        if pq_data is None or queue_item.streamdetails is None:
            return None
        log = pq_data.flow_mode_stream_log
        match_index: int | None = None
        track_flow_start_s = 0.0
        entry_start_s = 0.0
        for index, entry in enumerate(log):
            if entry.queue_item_id == queue_item.queue_item_id and (
                match_index is None or entry_start_s <= flow_position_s
            ):
                match_index, track_flow_start_s = index, entry_start_s
            entry_start_s += entry.seconds_streamed or 0.0
        if match_index is None:
            return None
        file_seek_s = log[match_index].seek_position
        if file_seek_s is None:
            file_seek_s = float(queue_item.streamdetails.seek_position or 0)
        return track_flow_start_s, file_seek_s

    def _timeline_anchored(
        self,
        metadata: Metadata,
        queue: PlayerQueue | None,
        queue_item: QueueItem | None,
        *,
        is_playing: bool,
    ) -> tuple[Metadata, int | None]:
        """
        Return the metadata with its position taken from the flow stream's timeline.

        The queue's position counts from the play or seek command, before the audio was even
        prepared; the timeline knows when the track is heard. Also returns the server-clock
        time the metadata takes effect at: when the track isn't audible yet, then.
        Unchanged (and None) while the timeline doesn't place the track.

        :param metadata: Metadata with the queue's position.
        :param queue: The queue the track plays from.
        :param queue_item: The track playing now.
        :param is_playing: Whether the player is playing.
        """
        if not is_playing or queue_item is None:
            return metadata, None
        if queue_item.streamdetails is not None and queue_item.streamdetails.stream_metadata:
            # A radio station that reports each song: the position is the song's, not the
            # time since the station started.
            return metadata, None
        provider = cast("SendspinProvider", self.provider)
        now_us = provider.server_api.clock.now_us()
        if (start := self._timeline_track_start_us(queue, queue_item, now_us)) is None:
            return metadata, None
        track_start_us, file_seek_s = start
        seek_ms = int(file_seek_s * 1000)
        if track_start_us > now_us:
            return replace(metadata, track_progress=seek_ms), track_start_us
        # The timeline runs in stream-time; the position is media-time, like the queue's.
        speed = float(queue_item.extra_attributes.get("playback_speed") or 1.0)
        progress_ms = seek_ms + int((now_us - track_start_us) * speed) // 1000
        if metadata.track_duration:
            progress_ms = min(progress_ms, metadata.track_duration)
        return replace(metadata, track_progress=progress_ms), None

    def _timeline_track_anchor_us(
        self, queue: PlayerQueue | None, queue_item: QueueItem, now_us: int
    ) -> int | None:
        """
        Return the server-clock time at which the current track's file position 0 plays.

        Taken from the flow stream's audio timeline, so it matches what players hear.
        None until the first chunk commits, or while the flow log hasn't recorded the track.

        :param queue: The queue the track plays from.
        :param queue_item: The track playing now.
        :param now_us: The server clock now.
        """
        if (start := self._timeline_track_start_us(queue, queue_item, now_us)) is None:
            return None
        track_start_us, file_seek_s = start
        return track_start_us - int(file_seek_s * 1_000_000)

    def _timeline_track_start_us(
        self, queue: PlayerQueue | None, queue_item: QueueItem, now_us: int
    ) -> tuple[int, float] | None:
        """
        Return the server-clock time the current track's audio starts, and its seek position.

        None until the first chunk commits, or while the track's start isn't known yet.

        :param queue: The queue the track plays from.
        :param queue_item: The track playing now.
        :param now_us: The server clock now.
        """
        if (
            queue is not None
            and not queue.flow_mode
            and PlaybackMethod.PLAYER_QUEUE in self.playback_methods
        ):
            item_start_us = self.playback_session.item_start_us(queue_item.queue_item_id, now_us)
            if item_start_us is None or queue_item.streamdetails is None:
                return None
            if (
                queue.current_item is not None
                and queue.current_item.queue_item_id == queue_item.queue_item_id
            ):
                # the next play of an item that repeats itself moves the start of its stream
                # details while the play before it runs on
                return item_start_us, self.mass.player_queues.current_play_start(queue.queue_id)
            return item_start_us, queue_item.streamdetails.seek_position
        timeline_start_us = self.playback_session.flow_track_anchor_us(0)
        if timeline_start_us is None:
            return None
        pq_data = self.mass.player_queues.queue_data_or_none(queue.queue_id) if queue else None
        start = self._flow_track_start(
            pq_data, queue_item, (now_us - timeline_start_us) / 1_000_000
        )
        if start is None:
            return None
        track_flow_start_s, file_seek_s = start
        return timeline_start_us + int(track_flow_start_s * 1_000_000), file_seek_s

    def _schedule_position_republish(self) -> None:
        """Re-publish the position from the flow stream's timeline, without the artwork."""
        self.mass.create_task(
            self._republish_position(),
            task_id=f"sendspin_position_{self.protocol_id}",
            abort_existing=True,
        )

    async def _republish_position(self) -> None:
        """
        Move the published position of the current item onto the flow stream's timeline.

        Only the position changed, so the artwork and library lookups of a full metadata
        send are not redone: at the start of a stream they compete with the audio, and
        aborting a send that is still decoding artwork wastes that work. While the current
        item is not published yet, the full send in flight (or a new one) places it.

        Built from what this player published rather than from the role's metadata, which
        is only what is in effect now: a new track scheduled for when it is heard would
        otherwise be replaced by the previous track's metadata.
        """
        media = self._player_media
        metadata_role = self._metadata_role
        if media is None or metadata_role is None:
            return
        published = self._published_metadata
        if published is None or (media.uri, media.queue_item_id) != self._published_item:
            # Joins a send already in flight instead of aborting it.
            self.mass.create_task(
                self.send_current_media_metadata(),
                task_id=f"sendspin_metadata_{self.protocol_id}",
            )
            return
        generation = self._metadata_generation
        queue: PlayerQueue | None = None
        queue_item: QueueItem | None = None
        if media.source_id and media.queue_item_id:
            queue = self.mass.player_queues.get(media.source_id)
            queue_item = self.mass.player_queues.get_item(media.source_id, media.queue_item_id)
        if self._announcement_held_position_ms(queue) is not None:
            # the timeline now is the one of the clip, the track stands still where it is held
            return
        # Drop the stored timestamp: the position from the timeline counts as of now.
        base = replace(published, timestamp_us=None)
        metadata, timestamp_us = self._timeline_anchored(
            base,
            queue,
            queue_item,
            is_playing=self._player_playing,
        )
        if metadata is base:
            # The timeline doesn't place the track (yet): what was published stands.
            return
        async with self._metadata_lock:
            if (
                not self._metadata_publish_allowed(generation)
                or (media.uri, media.queue_item_id) != self._published_item
            ):
                return
            metadata_role.set_metadata(metadata, timestamp_us=timestamp_us)
            self._published_metadata = metadata
            self._published_effective_us = timestamp_us
            self._published_held_queue_id = None
            self._scheduled_item = None
        self.on_upcoming_item_changed()

    async def _send_beat_schedule(
        self,
        queue: PlayerQueue | None,
        queue_item: QueueItem | None,
        track_progress_ms: int,
        is_playing: bool,
        *,
        generation: int | None = None,
    ) -> None:
        """Hydrate per-track beat timings from audio analysis and push to visualizer."""
        generation = self._metadata_generation if generation is None else generation
        if not self._metadata_publish_allowed(generation):
            return
        visualizer_role = self._visualizer_role
        if visualizer_role is None:
            return
        if not is_playing or queue_item is None or queue_item.streamdetails is None:
            visualizer_role.clear_beat_schedule()
            self._last_beat_queue_item_id = None
            self._last_beat_anchor_us = None
            self._cancel_beat_retry()
            return
        # smart_fades is the only AA provider that emits beats. Without it, no
        # beats will ever arrive for this source.
        if not any(
            p.available and p.domain == "smart_fades"
            for p in self.mass.get_providers(ProviderType.AUDIO_ANALYSIS)
        ):
            visualizer_role.clear_beat_schedule()
            visualizer_role.set_beat_availability(BeatAvailability.UNAVAILABLE)
            self._last_beat_queue_item_id = None
            self._last_beat_anchor_us = None
            self._cancel_beat_retry()
            return
        provider = cast("SendspinProvider", self.provider)
        now_us = provider.server_api.clock.now_us()
        # Anchor beats to the current track's spot in the flow stream's audio
        # timeline. Falls back to the progress-derived anchor until the first
        # chunk commits or while the flow log hasn't recorded this track yet.
        anchor_us = self._timeline_track_anchor_us(queue, queue_item, now_us)
        if anchor_us is None:
            anchor_us = now_us - track_progress_ms * 1000
        # Re-push only on track change, seek or timeline rebase (anchor jumps beyond natural drift).
        if (
            queue_item.queue_item_id == self._last_beat_queue_item_id
            and self._last_beat_anchor_us is not None
            and abs(anchor_us - self._last_beat_anchor_us) < ANCHOR_REBASE_SIGNIFICANT_US
        ):
            return
        sd = queue_item.streamdetails
        analysis = await self.mass.streams.audio_analysis.get_audio_analysis(
            sd.item_id,
            sd.provider,
            media_type=sd.media_type,
            priority=(SMART_FADES_ANALYSIS_DOMAIN,),
        )
        if not self._metadata_publish_allowed(generation):
            return
        # A rebase refresh is not cancelled by a track change, so drop it if the track moved on.
        live_media = self._player_media
        if live_media is None or live_media.queue_item_id != queue_item.queue_item_id:
            return
        if analysis is None or analysis.beats is None or len(analysis.beats) == 0:
            visualizer_role.clear_beat_schedule()
            # Analysis may still be running (offline NN takes ~5-10 s). Kick a
            # poller so beats land once available, without waiting for the
            # next player media update.
            # This could be solved more elegantly with an event instead of this
            # poller, but that means changes outside the sendspin provider, which
            # is riskier.
            self._schedule_beat_retry(queue_item.queue_item_id)
            return  # don't poison the cache; retry asynchronously
        # Analysis is in — no more retries needed.
        self._cancel_beat_retry()
        downbeats = (
            {float(d) for d in analysis.downbeats} if analysis.downbeats is not None else set()
        )
        beats: list[BeatTiming] = []
        for b in analysis.beats:
            beat_us = int(anchor_us + float(b) * 1_000_000)
            if beat_us < now_us:
                continue
            beats.append(BeatTiming(timestamp_us=beat_us, is_downbeat=float(b) in downbeats))
        if not self._metadata_publish_allowed(generation):
            return
        visualizer_role.clear_beat_schedule()
        if beats:
            visualizer_role.append_beat_schedule(beats)
        self._last_beat_queue_item_id = queue_item.queue_item_id
        self._last_beat_anchor_us = anchor_us

    # Initial backoff for the beat-analysis poller. The neural beat tracker
    # in smart_fades takes ~5-10 s; retry every 3 s until it lands. Capped so
    # tracks that won't ever have analysis don't poll forever.
    _BEAT_RETRY_INTERVAL_S: ClassVar[float] = 3.0
    _BEAT_RETRY_MAX_ATTEMPTS: ClassVar[int] = 30  # ~90 s of wait

    def _schedule_beat_retry(self, queue_item_id: str) -> None:
        """
        Start the background poller for late-arriving beat analysis.

        If a poller is already running for this queue item, no-op.
        """
        if (
            self._beat_retry_task is not None
            and not self._beat_retry_task.done()
            and self._beat_retry_queue_item_id == queue_item_id
        ):
            return
        self._cancel_beat_retry()
        self._beat_retry_queue_item_id = queue_item_id
        self._beat_retry_task = asyncio.create_task(self._beat_retry_loop(queue_item_id))

    def _cancel_beat_retry(self) -> None:
        """Cancel the beat-analysis poller if running."""
        if self._beat_retry_task is not None and not self._beat_retry_task.done():
            self._beat_retry_task.cancel()
        self._beat_retry_task = None
        self._beat_retry_queue_item_id = None

    async def _beat_retry_loop(self, queue_item_id: str) -> None:
        """Retry beat-schedule hydration until beats land or the track changes."""
        try:
            for _ in range(self._BEAT_RETRY_MAX_ATTEMPTS):
                await asyncio.sleep(self._BEAT_RETRY_INTERVAL_S)
                if self._beat_retry_queue_item_id != queue_item_id:
                    return  # superseded by another poller
                current = self.current_media
                if current is None or current.queue_item_id != queue_item_id:
                    return  # track changed
                if self._last_beat_queue_item_id == queue_item_id:
                    return  # beats were pushed via some other path
                # Re-attempt beat hydration only; _send_beat_schedule will push
                # beats now or schedule another retry.
                try:
                    await self._refresh_beat_schedule()
                except Exception:
                    self.logger.exception("Beat-schedule retry failed for %s", queue_item_id)
                    continue
                if self._last_beat_queue_item_id == queue_item_id:
                    return
            # Cap exhausted without beats landing. Flip the visualizer to
            # UNAVAILABLE so clients (Hue, web) stop waiting and the peak
            # walker / static palette path takes over for this track.
            if (
                self._beat_retry_queue_item_id == queue_item_id
                and (current := self.current_media) is not None
                and current.queue_item_id == queue_item_id
                and (visualizer_role := self._visualizer_role) is not None
            ):
                visualizer_role.set_beat_availability(BeatAvailability.UNAVAILABLE)
        except asyncio.CancelledError:
            return
        finally:
            if self._beat_retry_queue_item_id == queue_item_id:
                self._beat_retry_queue_item_id = None

    async def _play_channel_tone(self, name: str) -> ConfigActionResult:
        """
        Sound one channel of the layout the client can play, after the saved channel order.

        The burst is the same one the channel map uses to find a speaker: noise
        with a gap for a full-range channel, and a 60 Hz pulse for the subwoofer.
        Playback has to be stopped first. The client's format is put back afterwards.
        """
        label = TONE_LABELS.get(name, name)
        # The saved layout against every format the client offers, not the codec of
        # the current quality setting. Opus stays stereo, and a tone still has to
        # reach the speakers the surround setting names. A stored 7.1 on a client
        # that offers six channels sounds the 5.1 layout the buttons name.
        setting = self.mass.config.get_protocol_value(
            self.protocol_id, CONF_SURROUND_OUTPUT, SURROUND_OFF
        )
        if self._channel_tone_busy():
            return _tone_result(
                "tone_busy",
                "Stop playback before playing a test tone.",
            )
        role = self._player_role
        if role is None or not self.api.is_connected:
            return _tone_result(
                "tone_unavailable",
                "This player is not connected, or it does not offer that layout.",
            )
        offered = [fmt.channels for fmt in role.get_supported_formats() or []]
        count = output_channel_count(setting, offered)
        names = FLAC_CHANNEL_NAMES.get(count)
        if names is None or name not in names:
            return _tone_result("tone_unavailable", "This layout has no such channel.", [label])
        wire = _tone_wire_format(role.get_supported_formats() or [], count)
        if wire is None:
            return _tone_result(
                "tone_unavailable",
                "This player is not connected, or it does not offer that layout.",
            )
        order = self.mass.config.get_protocol_value(
            self.protocol_id, CONF_CHANNEL_ORDER, CHANNEL_ORDER_FLAC
        )
        position = mapped_wire_index(count, names.index(name), order)
        pcm = tone_pcm(
            count,
            position,
            wire.sample_rate,
            wire.bit_depth // 8,
            bass=name == "LFE",
        )
        audio_format = SendspinAudioFormat(
            sample_rate=wire.sample_rate,
            bit_depth=wire.bit_depth,
            channels=count,
        )
        lock = self._channel_tone_guard
        if lock.locked():
            return _tone_result("tone_busy", "Stop playback before playing a test tone.")
        async with lock:
            if not role.set_preferred_format(audio_format, wire.codec):
                return _tone_result(
                    "tone_unavailable",
                    "This player is not connected, or it does not offer that layout.",
                )
            stream = self.api.group.start_stream()
            failed = False
            try:
                stream.prepare_audio(pcm, audio_format)
                await stream.commit_audio()
                await stream.sleep_to_limit_buffer(2_000_000)
                await asyncio.sleep(TONE_SECONDS + 0.25)
            except (StreamStoppedError, OSError, RuntimeError, ValueError) as err:
                self.logger.debug("Channel tone failed: %s", err)
                failed = True
            finally:
                with suppress(StreamStoppedError, OSError, RuntimeError):
                    await self.api.group.stop()
                with suppress(OSError, RuntimeError):
                    await self._apply_preferred_format()
            if failed:
                return _tone_result("tone_failed", "The test tone did not play.")
        return _tone_result(
            "tone_played",
            f"Played the {label} tone. The channel order decides which speaker sounds.",
            [label],
        )

    def _channel_tone_busy(self) -> bool:
        """Return whether a stream is already using this player."""
        if self.playback_state != PlaybackState.IDLE:
            return True
        return bool(self.api.group.has_active_stream)


class SendspinVisualizerPlayer(SendspinBasePlayer):
    """A non-audio Sendspin player for display, visualizer, lighting and controller devices."""

    _attr_type = PlayerType.VISUALIZER
    # keep in line with SESSION_ONLY_DEFAULTS in controllers/config/player_split.py
    _attr_hidden_by_default = False
    _attr_expose_to_ha_by_default = False
    _attr_session_only = True

    def __init__(
        self,
        provider: SendspinProvider,
        player_id: str,
        initial_hello: ClientHelloPayload | None = None,
    ) -> None:
        """
        Initialize the visualizer player.

        :param provider: The Sendspin provider instance.
        :param player_id: The unique player identifier.
        :param initial_hello: Optional hello payload from the client.
        """
        super().__init__(provider, player_id, initial_hello)
        self._attr_can_group_with = {provider.instance_id}
        self._attr_supported_features = {PlayerFeature.SET_MEMBERS}

    async def set_members(
        self,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """Handle SET_MEMBERS command for the visualizer player."""
        for player_id in player_ids_to_remove or []:
            member = self.provider.get_protocol(player_id, raise_unavailable=True)
            if isinstance(member, SendspinBasePlayer):
                await self.api.group.remove_client(member.api)
        for player_id in player_ids_to_add or []:
            member = self.provider.get_protocol(player_id, raise_unavailable=True)
            if isinstance(member, SendspinBasePlayer):
                await self.api.group.add_client(member.api)

    def group_event_cb(self, group: SendspinGroup, event: GroupEvent) -> None:
        """Handle standalone display Play commands."""
        super().group_event_cb(group, event)
        if (
            isinstance(event, ControllerPlayEvent)
            and group is self.api.group
            and self.synced_to is None
            and _group_leader_id(group.clients) == self.protocol_id
        ):
            self.mass.create_task(self._play_static_group())

    _unsub_player_events: Callable[[], None] | None = None

    def _subscribe_client_callbacks(self) -> None:
        """Subscribe to events and advertise standalone display controls."""
        super()._subscribe_client_callbacks()
        if self._unsub_player_events is None:
            self._unsub_player_events = self.mass.subscribe(
                self._on_players_changed,
                (
                    EventType.PLAYER_ADDED,
                    EventType.PLAYER_UPDATED,
                    EventType.PLAYER_REMOVED,
                    EventType.PLAYER_CONFIG_UPDATED,
                ),
            )
        self._set_display_commands(self.api.group)

    def _unsubscribe_client_callbacks(self) -> None:
        """Remove client, group, and player event listeners."""
        super()._unsubscribe_client_callbacks()
        if self._unsub_player_events is not None:
            self._unsub_player_events()
            self._unsub_player_events = None

    def _on_players_changed(self, event: MassEvent) -> None:
        """Refresh standalone controls when configured playback targets change."""
        self._set_display_commands(self.api.group)

    def _on_group_changed(self, new_group: SendspinGroup) -> None:
        """Refresh controls when the display changes groups."""
        self._set_display_commands(new_group)
        super()._on_group_changed(new_group)

    def _set_display_commands(self, group: SendspinGroup) -> None:
        """Advertise standalone Play only with exactly one configured target."""
        # Supported commands belong to the entire group, so a display follower
        # must not replace the audio leader's controls, even before membership sync.
        if (
            group is self.api.group
            and _group_leader_id(group.clients) == self.protocol_id
            and (controller_role := self._controller_role) is not None
        ):
            controller_role.set_supported_commands(
                [MediaCommand.PLAY] if len(self._static_group_targets()) == 1 else []
            )

    def _static_group_targets(self) -> list[Player]:
        """Return enabled, available static groups containing this display."""
        return [
            player
            for player in self.mass.players.iter_players(
                return_unavailable=False, return_disabled=False
            )
            if player.type == PlayerType.GROUP
            and self.player is not None
            and self.player.player_id in player.static_group_members
        ]

    async def _play_static_group(self) -> None:
        """Play the single available configured group containing this display."""
        groups = self._static_group_targets()
        if len(groups) != 1:
            self.logger.debug(
                "Cannot route Play from display %s: expected one available configured group, "
                "found %s (%s)",
                self.protocol_id,
                len(groups),
                ", ".join(player.player_id for player in groups) or "none",
            )
            return
        await self.mass.players.cmd_play(groups[0].player_id)


def _tone_result(key: str, message: str, args: list[str] | None = None) -> ConfigActionResult:
    """Return the message a channel-tone button shows."""
    return ConfigActionResult(
        message=message,
        translation_key=key,
        translation_args=args or [],
        translation_owner="provider.sendspin",
    )


def _tone_wire_format(
    formats: list[SupportedAudioFormat], channels: int
) -> SupportedAudioFormat | None:
    """
    Return the format a tone is sent in.

    A 48 kHz 16-bit format wins. 44.1 kHz is used only when the client does not
    offer 48 kHz at this channel count. PCM is preferred to FLAC at the same rate.

    :param formats: The formats the client offers.
    :param channels: The channel count of the layout.
    """
    matches = [
        fmt
        for fmt in formats
        if fmt.channels == channels
        and fmt.codec in (AudioCodec.PCM, AudioCodec.FLAC)
        and fmt.bit_depth in (16, 24, 32)
    ]
    if not matches:
        return None
    return max(
        matches,
        key=lambda fmt: (
            fmt.sample_rate == 48000,
            fmt.bit_depth == 16,
            fmt.codec == AudioCodec.PCM,
            -abs(fmt.sample_rate - 48000),
        ),
    )


class SendspinSourcePlayer(SendspinBasePlayer):
    """
    A capture-only Sendspin player for clients that just feed audio in.

    Renders nothing and is never a playback or grouping target. It is listed as an
    audio input so its pairing, enabling and line-in autostart settings are easy to
    reach. The Sendspin provider exposes the audio itself, as a line-in source.
    """

    _attr_type = PlayerType.SOURCE
    # keep in line with SESSION_ONLY_DEFAULTS in controllers/config/player_split.py
    _attr_hidden_by_default = True
    _attr_expose_to_ha_by_default = False
    _attr_session_only = True
