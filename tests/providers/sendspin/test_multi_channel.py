"""Tests for the multi-channel players the Sendspin provider combines from Sendspin speakers."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiosendspin.models.core import ClientHelloPayload
from aiosendspin.models.core import DeviceInfo as SendspinDeviceInfo
from aiosendspin.models.player import (
    ClientHelloPlayerSupport,
    MultichannelGroup,
    MultichannelSpeaker,
    SupportedAudioFormat,
    multichannel_group_violation,
)
from aiosendspin.models.types import AudioCodec, PlaybackStateType, PlayerCommand
from aiosendspin.noise.trust_store import UnpairedApproval
from aiosendspin.server import (
    ClientAddedEvent,
    ClientConnectedEvent,
    ClientDisconnectedEvent,
    ClientUpdatedEvent,
)
from aiosendspin.server import client as sendspin_client_module
from aiosendspin.server.audio import AudioFormat as SendspinAudioFormat
from aiosendspin.server.events import GroupMemberAddedEvent
from aiosendspin.server.roles.player.events import (
    MultichannelGroupChangedEvent,
    OutputDelayChangedEvent,
)
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import (
    ChannelLayout,
    ConfigEntryType,
    ContentType,
    EventType,
    IdentifierType,
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
    ProtocolRole,
    ProviderType,
    SpeakerChannel,
)
from music_assistant_models.errors import (
    InvalidConfigValueError,
    InvalidDataError,
    MusicAssistantError,
    PlayerUnavailableError,
    SetupFailedError,
    UnsupportedFeaturedException,
)
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import (
    CONF_CROSSOVER_FREQUENCY,
    CONF_HIGH_PASS_MAIN_SPEAKERS,
    CONF_OUTPUT_CHANNELS,
    CONF_PLAYER_PROTOCOLS,
    CONF_PROVIDERS,
    CONF_SMOOTH_VOLUME,
    CONF_SUBWOOFER_LEVEL,
    CONF_SUBWOOFER_OWN_CROSSOVER,
)
from music_assistant.controllers.players.volume_glide import glide_steps
from music_assistant.models.player import PlayerMedia
from music_assistant.models.player_provider import PlayerProvider
from music_assistant.providers.sendspin import multi_channel
from music_assistant.providers.sendspin import provider as provider_module
from music_assistant.providers.sendspin.bridge_role import BRIDGE_ROLE_ID, BridgePlayerRole
from music_assistant.providers.sendspin.constants import (
    BUILTIN_CLIENT_ROLE,
    CONF_MULTI_CHANNEL_GROUP_ID,
    CONF_RELEASED_SPEAKERS,
    MULTI_CHANNEL_ID_PREFIX,
    RELEASED_LET_GO,
    RELEASED_TO_CLEAR,
)
from music_assistant.providers.sendspin.multi_channel import (
    SendspinMultiChannelPlayer,
    SetSpeaker,
)
from music_assistant.providers.sendspin.playback import SendspinPlaybackSession
from music_assistant.providers.sendspin.player import (
    SendspinPlayer,
    _group_leader_id,
    _member_clients,
)
from music_assistant.providers.sendspin.provider import SendspinProvider
from tests.common import MockProtocol

from .test_pairing_eviction import _record

if TYPE_CHECKING:
    from collections.abc import Callable

    from music_assistant_models.event import MassEvent

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player
    from music_assistant.models.player_protocol import PlayerProtocol

LEFT = "speaker-left"
RIGHT = "speaker-right"
CENTER = "speaker-center"
SUB = "speaker-sub"
DEN = "speaker-den"
BRIDGE = "spb_a0b765001122"
WEB = "browser-player"
# the group id of a set made elsewhere: by another server or on the speakers
ELSEWHERE = "E" * 43
# a hardware MAC address, which ties the outputs of one device to one player
SPEAKER_MAC = "a0:b7:65:00:11:22"
SPEAKER_FORMAT = SupportedAudioFormat(
    codec=AudioCodec.FLAC, channels=2, sample_rate=48000, bit_depth=24
)
# the format of a speaker that takes one channel only
MONO_FORMAT = SupportedAudioFormat(
    codec=AudioCodec.FLAC, channels=1, sample_rate=48000, bit_depth=24
)
FLAC_44K = SupportedAudioFormat(codec=AudioCodec.FLAC, channels=2, sample_rate=44100, bit_depth=16)
FLAC_96K = SupportedAudioFormat(codec=AudioCodec.FLAC, channels=2, sample_rate=96000, bit_depth=24)
# the formats of a speaker that plays one channel and two, listing one channel first
MONO_FIRST = [
    SupportedAudioFormat(codec=AudioCodec.FLAC, channels=1, sample_rate=48000, bit_depth=16),
    SupportedAudioFormat(codec=AudioCodec.FLAC, channels=2, sample_rate=48000, bit_depth=16),
    SupportedAudioFormat(codec=AudioCodec.FLAC, channels=1, sample_rate=96000, bit_depth=24),
    SupportedAudioFormat(codec=AudioCodec.FLAC, channels=2, sample_rate=96000, bit_depth=24),
]
STEREO_FIRST = [MONO_FIRST[1], MONO_FIRST[0], MONO_FIRST[3], MONO_FIRST[2]]
# the channels of a speaker that plays the left and right channel of the stream
LEFT_AND_RIGHT = (SpeakerChannel.FRONT_LEFT, SpeakerChannel.FRONT_RIGHT)
# the channels of a speaker that plays one channel
FL, FR, FC, LFE = (
    (SpeakerChannel.FRONT_LEFT,),
    (SpeakerChannel.FRONT_RIGHT,),
    (SpeakerChannel.FRONT_CENTER,),
    (SpeakerChannel.LFE,),
)
PAN_LEFT = "pan=stereo|c0=FL|c1=FL"
PAN_RIGHT = "pan=stereo|c0=FR|c1=FR"
MONO_SUM = "pan=stereo|c0=0.5*FL+0.5*FR|c1=0.5*FL+0.5*FR"
CROSSOVER_KEYS = [
    CONF_SUBWOOFER_OWN_CROSSOVER,
    CONF_HIGH_PASS_MAIN_SPEAKERS,
    CONF_CROSSOVER_FREQUENCY,
    CONF_SUBWOOFER_LEVEL,
]

pytestmark = pytest.mark.usefixtures("virtual_clock")


class _SpeakerRole(BridgePlayerRole):
    """The player role of a Sendspin speaker, with what a device declares in its state."""

    formats: list[SupportedAudioFormat]
    volume_commands: list[int]
    mute_commands: list[bool]
    delay_commands: list[int]
    # levels and delays sent that the speaker reports once the test lets it, None for at once
    unreported: list[tuple[int | None, bool | None]] | None
    unreported_delays: list[int] | None
    # whether the speaker reports a mute it gets, which not every client does
    reports_mute: bool
    # whether the speaker lets a server store its group, and reports a group it gets at once
    stores_group: bool
    reports_group: bool
    group_commands: list[MultichannelGroup | None]
    # groups sent that the speaker did not answer yet
    pending_groups: list[MultichannelGroup | None]
    multichannel_group: MultichannelGroup | None
    preferred_formats: list[tuple[SendspinAudioFormat | None, AudioCodec | None]]

    @property
    def state_supported_commands(self) -> list[PlayerCommand]:
        """Return the commands the speaker accepts."""
        commands = [PlayerCommand.VOLUME, PlayerCommand.MUTE, PlayerCommand.SET_OUTPUT_DELAY]
        if self.stores_group:
            commands.append(PlayerCommand.SET_MULTICHANNEL_GROUP)
        return commands

    def set_multichannel_group(self, group: MultichannelGroup | None) -> None:
        """Take a group the server stores on the speaker, refusing one aiosendspin refuses."""
        if group is not None and (violation := multichannel_group_violation(group)) is not None:
            raise ValueError(f"multichannel_group {violation}")
        if (
            group is not None
            and len(group.speakers) > 1
            and not any(fmt.channels == len(group.speakers) for fmt in self.formats)
        ):
            raise ValueError(f"player has no supported format with {len(group.speakers)} channels")
        self.group_commands.append(group)
        if self.reports_group:
            # a speaker answers once the command reached it, after this call
            asyncio.get_running_loop().call_soon(self.report_group, group)
        else:
            self.pending_groups.append(group)

    def answer_group(self) -> None:
        """Report the oldest group sent that the speaker did not answer yet."""
        self.report_group(self.pending_groups.pop(0))

    def report_group(self, group: MultichannelGroup | None) -> None:
        """Report a group, one the server stored or one set up elsewhere."""
        self.multichannel_group = group
        self.emit_client_event(MultichannelGroupChangedEvent(multichannel_group=group))

    def get_output_delay_ms(self) -> int:
        """Return the output delay of the speaker."""
        return cast("int", getattr(self, "output_delay_ms", 0))

    def set_output_delay(self, delay_ms: int) -> None:
        """Take an output delay the server sends, and report it back."""
        self.delay_commands.append(delay_ms)
        if self.unreported_delays is None:
            self.report_delay(delay_ms)
        else:
            self.unreported_delays.append(delay_ms)

    def report_delay(self, delay_ms: int) -> None:
        """Report an output delay, one the server sent or one set on the speaker itself."""
        self.output_delay_ms = delay_ms
        self.emit_client_event(OutputDelayChangedEvent(output_delay_ms=delay_ms))

    def report_next_delay(self) -> None:
        """Report the oldest delay sent that the speaker did not report yet."""
        assert self.unreported_delays
        self.report_delay(self.unreported_delays.pop(0))

    def get_supported_formats(self) -> list[SupportedAudioFormat]:
        """Return the formats the speaker plays."""
        return self.formats

    def set_preferred_format(
        self, audio_format: SendspinAudioFormat | None, codec: AudioCodec | None = None
    ) -> bool:
        """Take the format the server prefers."""
        self.preferred_formats.append((audio_format, codec))
        return True

    def set_player_volume(self, volume: int) -> None:
        """Take a volume the server sends, and report it back."""
        self.volume_commands.append(volume)
        if self.unreported is None:
            super().set_player_volume(volume)
        else:
            self.unreported.append((volume, None))

    def set_player_mute(self, muted: bool) -> None:
        """Take a mute the server sends, and report it back if the speaker does."""
        self.mute_commands.append(muted)
        if not self.reports_mute:
            return
        if self.unreported is None:
            super().set_player_mute(muted)
        else:
            self.unreported.append((None, muted))

    def report_next(self) -> None:
        """Apply the oldest level sent that the speaker did not report yet, and report both."""
        assert self.unreported
        volume, muted = self.unreported.pop(0)
        self.update_player_state(volume=volume, muted=muted)


def _connection() -> MagicMock:
    """Return the connection of a speaker, which the server closes when it stops."""
    return MagicMock(disconnect=AsyncMock())


def _sendspin(mass: MusicAssistant) -> SendspinProvider:
    """Return the loaded Sendspin provider."""
    provider = mass.get_provider("sendspin")
    assert provider is not None
    return cast("SendspinProvider", provider)


async def _wait_for(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    """Wait until a condition holds."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if condition():
            return
        await asyncio.sleep(0.02)
    raise TimeoutError("Condition not met within timeout")


def _player_id(sendspin: SendspinProvider, client_id: str) -> str:
    """Return the id of the player of a Sendspin client."""
    protocol = sendspin.get_protocol(client_id)
    assert protocol is not None
    assert protocol.player is not None
    return protocol.player.player_id


async def _add_speaker(  # noqa: PLR0913
    sendspin: SendspinProvider,
    client_id: str,
    name: str,
    *,
    volume: int = 40,
    builtin_client: bool = False,
    mac_address: str | None = None,
    as_player: bool = True,
    stores_group: bool = False,
    reports_group: bool = True,
    group: MultichannelGroup | None = None,
    formats: list[SupportedAudioFormat] | None = None,
) -> _SpeakerRole:
    """
    Let a Sendspin speaker connect.

    :param client_id: The client id of the speaker.
    :param name: The name it reports.
    :param volume: The volume it is at.
    :param builtin_client: It announces itself as a built-in client.
    :param mac_address: The MAC address it reports.
    :param as_player: Wait until it is a player of its own.
    :param stores_group: It lets a server store its group.
    :param reports_group: It reports a group it gets at once, not once the test lets it.
    :param group: The group it reports.
    :param formats: The formats it plays, a two-channel format when None.
    """
    formats = formats or [SPEAKER_FORMAT]
    hello = ClientHelloPayload(
        client_id=client_id,
        name=name,
        version=1,
        supported_roles=[BRIDGE_ROLE_ID, *([BUILTIN_CLIENT_ROLE] if builtin_client else [])],
        device_info=SendspinDeviceInfo(
            product_name="Speaker", manufacturer="Acme", mac_address=mac_address
        ),
        player_support=ClientHelloPlayerSupport(supported_formats=formats, buffer_capacity=1_000),
    )
    client = sendspin.server_api.register_external_player(
        hello, on_stream_start=lambda _request: None
    )
    role = cast("Any", client.roles_by_family("player")[0])
    role.__class__ = _SpeakerRole
    role.formats = formats
    role.volume_commands = []
    role.mute_commands = []
    role.delay_commands = []
    role.unreported = None
    role.unreported_delays = None
    role.reports_mute = True
    role.stores_group = stores_group
    role.reports_group = reports_group
    role.group_commands = []
    role.pending_groups = []
    role.multichannel_group = group
    role.preferred_formats = []
    role._volume = volume
    client._connection = _connection()
    client._connected = True
    sendspin.event_cb(sendspin.server_api, ClientConnectedEvent(client_id))
    if as_player:
        await _wait_for(
            lambda: (
                (protocol := sendspin.get_protocol(client_id)) is not None
                and protocol.player is not None
                and protocol.player.initialized.is_set()
                and protocol.player.available
            )
        )
    return cast("_SpeakerRole", role)


async def _add_airplay_output(mass: MusicAssistant, mac_address: str) -> PlayerProtocol:
    """
    Let an AirPlay receiver of a speaker register, as another output of its device.

    :param mass: The server.
    :param mac_address: The MAC address of the device.
    """
    instance_id = "airplay--speaker"
    mass.config.set(
        f"{CONF_PROVIDERS}/{instance_id}",
        {"type": "player", "domain": "airplay", "instance_id": instance_id, "enabled": True},
    )
    config = ProviderConfig(
        values={},
        type=ProviderType.PLAYER,
        domain="airplay",
        instance_id=instance_id,
        name="AirPlay",
    )
    provider = PlayerProvider(mass, mass.get_provider_manifest("airplay"), config)
    provider.available = True
    mass._providers[instance_id] = provider
    protocol = MockProtocol(
        cast("Any", provider),
        "ap_kitchen_left",
        "Kitchen left",
        role=ProtocolRole.AUDIO,
        identifiers={IdentifierType.MAC_ADDRESS: mac_address},
    )
    await mass.players.register(protocol)
    await _wait_for(lambda: protocol.player is not None and protocol.player.initialized.is_set())
    return protocol


def _track(sample_rate: int) -> StreamDetails:
    """Return the stream details of a track at a sample rate."""
    return StreamDetails(
        provider="test",
        item_id=str(sample_rate),
        audio_format=AudioFormat(
            content_type=ContentType.FLAC, sample_rate=sample_rate, bit_depth=16
        ),
        media_type=MediaType.TRACK,
        duration=300,
    )


def _go_away(sendspin: SendspinProvider, client_id: str) -> None:
    """Let a connected speaker drop off the network."""
    client = cast("Any", sendspin.server_api.get_client(client_id))
    client._connection = None
    client._connected = False
    sendspin.event_cb(sendspin.server_api, ClientDisconnectedEvent(client_id, None))


def _come_back(sendspin: SendspinProvider, client_id: str) -> None:
    """Let a speaker that dropped off the network connect again."""
    client = cast("Any", sendspin.server_api.get_client(client_id))
    client._connection = _connection()
    client._connected = True
    sendspin.event_cb(sendspin.server_api, ClientConnectedEvent(client_id))


def _set_of(sendspin: SendspinProvider, player: Player) -> SendspinMultiChannelPlayer:
    """Return the protocol of a multi-channel player."""
    protocol = player.own_protocol
    assert protocol is not None
    set_protocol = sendspin.get_protocol(protocol.protocol_id)
    assert isinstance(set_protocol, SendspinMultiChannelPlayer)
    return set_protocol


def _plays(sendspin: SendspinProvider, client_id: str) -> tuple[str, SpeakerChannel | None, bool]:
    """
    Return what a client plays of a stereo stream.

    :return: The protocol whose settings it plays with, its channel (None for every channel)
        and whether a subwoofer takes over its bass.
    """
    output = sendspin.speaker_output(client_id)
    assert (output.wire_channels, output.layout, output.stereo_sources) == (None, None, None)
    assert output.channels is None or len(output.channels) == 1
    channel = output.channels[0] if output.channels is not None else None
    return output.protocol_id, channel, output.with_subwoofer


def _group_client_ids(protocol: SendspinMultiChannelPlayer) -> set[str]:
    """Return the client ids in the Sendspin group a multi-channel player plays in."""
    return {client.client_id for client in protocol.api.group.clients}


async def _compose(
    mass: MusicAssistant, sendspin: SendspinProvider, *, stores_group: bool = False
) -> tuple[Player, _SpeakerRole, _SpeakerRole]:
    """
    Combine a left and a right speaker into the multi-channel player Kitchen.

    :param stores_group: The speakers let a server store their group.
    """
    left = await _add_speaker(sendspin, LEFT, "Kitchen left", volume=30, stores_group=stores_group)
    right = await _add_speaker(
        sendspin, RIGHT, "Kitchen right", volume=60, stores_group=stores_group
    )
    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {
            _player_id(sendspin, LEFT): SpeakerChannel.FRONT_LEFT,
            _player_id(sendspin, RIGHT): SpeakerChannel.FRONT_RIGHT,
        },
    )
    await _combined(mass, _set_of(sendspin, player), {LEFT, RIGHT})
    return player, left, right


async def _compose_with_subwoofer(
    mass: MusicAssistant, sendspin: SendspinProvider, *, center: bool = False
) -> Player:
    """
    Combine speakers and the subwoofer Kitchen sub into the multi-channel player Kitchen.

    :param center: Combine one center speaker that takes one channel only with the subwoofer,
        instead of a left and a right one.
    """
    channels = (
        {CENTER: SpeakerChannel.FRONT_CENTER}
        if center
        else {LEFT: SpeakerChannel.FRONT_LEFT, RIGHT: SpeakerChannel.FRONT_RIGHT}
    )
    channels[SUB] = SpeakerChannel.LFE
    for client_id in channels:
        await _add_speaker(
            sendspin,
            client_id,
            client_id.replace("speaker-", "Kitchen "),
            formats=[MONO_FORMAT] if client_id == CENTER else None,
        )
    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {_player_id(sendspin, client_id): channel for client_id, channel in channels.items()},
    )
    await _combined(mass, _set_of(sendspin, player), set(channels))
    return player


def _speakers_of(mass: MusicAssistant, set_protocol: SendspinMultiChannelPlayer) -> dict[str, Any]:
    """Return the client id and the channels a set has stored of each of its speakers."""
    values = (mass.config.get_protocol_record(set_protocol.protocol_id) or {})["values"]
    return {key: value for key, value in values.items() if key.endswith(("_client_id", "_channel"))}


async def _combined(
    mass: MusicAssistant, set_protocol: SendspinMultiChannelPlayer, client_ids: set[str]
) -> None:
    """
    Wait until the speakers of a new set play in its group, with no restart left waiting.

    :param set_protocol: The protocol of the set.
    :param client_ids: The client ids of its speakers.
    """
    await _wait_for(lambda: client_ids <= _group_client_ids(set_protocol))
    # the speakers that joined one by one ask for a restart, which a test would take for its own
    mass.cancel_timer(f"sendspin_mc_channels_{set_protocol.protocol_id}")


def _stored_group(
    set_protocol: SendspinMultiChannelPlayer, channel: SpeakerChannel, name: str = "Kitchen"
) -> MultichannelGroup:
    """
    Return the group a set stores on a speaker of it.

    :param set_protocol: The protocol of the set.
    :param channel: The channel of the speaker.
    :param name: The name of the set.
    """
    return MultichannelGroup(
        id=set_protocol.protocol_id.removeprefix(MULTI_CHANNEL_ID_PREFIX),
        name=name,
        speakers=[MultichannelSpeaker(channel=channel.value)],
    )


def _reported(
    *channels: str, group_id: str = ELSEWHERE, name: str | None = "Living room"
) -> MultichannelGroup:
    """
    Return a group a speaker reports, as another server or its firmware set it up.

    :param channels: The channel of each speaker the client drives.
    :param group_id: The group id.
    :param name: The name of the set.
    """
    return MultichannelGroup(
        id=group_id,
        name=name,
        speakers=[MultichannelSpeaker(channel=channel) for channel in channels],
    )


def _held(**channels: tuple[SpeakerChannel, ...]) -> list[SetSpeaker]:
    """Return the speakers the record of a set holds, each on its channels by its client id."""
    return [
        SetSpeaker(number=number, client_id=client_id, name=client_id, channels=speaker_channels)
        for number, (client_id, speaker_channels) in enumerate(channels.items(), start=1)
    ]


def _found_set(
    sendspin: SendspinProvider, group_id: str = ELSEWHERE
) -> SendspinMultiChannelPlayer | None:
    """Return the protocol of the attached multi-channel player of a group, if there is one."""
    protocol = sendspin.get_protocol(f"{MULTI_CHANNEL_ID_PREFIX}{group_id}")
    if isinstance(protocol, SendspinMultiChannelPlayer) and protocol.player is not None:
        return protocol
    return None


async def _wait_for_found_set(sendspin: SendspinProvider) -> None:
    """Wait until the group made elsewhere is an available player, and its combining is done."""
    await _wait_for(
        lambda: (
            (found := _found_set(sendspin)) is not None
            and found.player is not None
            and found.player.available
            and not sendspin._find_set_lock.locked()
        )
    )


async def _assert_no_set_found(
    mass: MusicAssistant, sendspin: SendspinProvider, *client_ids: str
) -> None:
    """Give the speakers time to be looked at, and check that each is a player of its own."""
    await asyncio.sleep(0.3)
    assert mass.config.get_protocol_record(f"{MULTI_CHANNEL_ID_PREFIX}{ELSEWHERE}") is None
    for client_id in client_ids:
        assert sendspin.multi_channel_player_of(client_id) is None
        protocol = sendspin.get_protocol(client_id)
        assert protocol is not None
        assert protocol.player is not None


def _released(mass: MusicAssistant, sendspin: SendspinProvider) -> dict[str, dict[str, str]]:
    """Return the stored groups the speakers were let go of, with the state of each."""
    stored = mass.config.get_raw_provider_config_value(sendspin.instance_id, CONF_RELEASED_SPEAKERS)
    return cast("dict[str, dict[str, str]]", json.loads(stored)) if isinstance(stored, str) else {}


def _group_id(player: Player) -> str:
    """Return the group id of a multi-channel player."""
    protocol = player.own_protocol
    assert protocol is not None
    return protocol.protocol_id.removeprefix(MULTI_CHANNEL_ID_PREFIX)


async def _wait_for_own_players(sendspin: SendspinProvider, *client_ids: str) -> None:
    """Wait until each speaker is a player of its own."""
    await _wait_for(
        lambda: all(
            (protocol := sendspin.get_protocol(client_id)) is not None
            and protocol.player is not None
            for client_id in client_ids
        )
    )


async def _remove_set(mass: MusicAssistant, sendspin: SendspinProvider, player: Player) -> None:
    """Take a set apart, and wait until its connected speakers are players of their own."""
    await mass.players.remove(player.player_id)
    await _wait_for(
        lambda: all(
            (protocol := sendspin.get_protocol(client_id)) is not None
            and protocol.player is not None
            for client_id in (LEFT, RIGHT)
            if (client := sendspin.server_api.get_client(client_id)) is not None
            and client.is_connected
        )
    )


def _filters(set_protocol: SendspinMultiChannelPlayer, client_id: str) -> list[Any]:
    """Return the filters a client plays with in the session of a set, biquads by kind."""
    session = set_protocol.playback_session
    filters: list[Any] = []
    for param in session._read_pipeline_config(client_id).filter_params:
        if not isinstance(param, str) or not param.startswith("biquad="):
            filters.append(param)
            continue
        coefficients = dict(part.split("=") for part in param.removeprefix("biquad=").split(":"))
        w_0 = math.acos(-float(coefficients["a1"]) / 2)
        kind = "high-pass" if float(coefficients["b1"]) < 0 else "low-pass"
        filters.append(f"{kind} {w_0 * session._pcm_format.sample_rate / (2 * math.pi):.0f} Hz")
    return filters


async def _load_stored_set(
    mass: MusicAssistant, channels: dict[str, Any], *, stores_group: bool = False
) -> tuple[SendspinMultiChannelPlayer, _SpeakerRole]:
    """
    Load the multi-channel player Kitchen from a stored record, and let its speakers connect.

    :param channels: The stored channel value of each speaker, by its client id.
    :param stores_group: The speakers let a server store their group.
    :return: The protocol of the set and the player role of its first speaker.
    """
    sendspin = _sendspin(mass)
    instance_id = sendspin.instance_id
    await mass.unload_provider(instance_id)
    group_id = "A" * 43
    set_id = f"{MULTI_CHANNEL_ID_PREFIX}{group_id}"
    values: dict[str, Any] = {CONF_MULTI_CHANNEL_GROUP_ID: group_id}
    for number, (client_id, channel) in enumerate(channels.items(), start=1):
        values[f"speaker_{number}_client_id"] = client_id
        values[f"speaker_{number}_name"] = client_id
        values[f"speaker_{number}_channel"] = channel
    mass.config.create_protocol_record(
        set_id,
        provider=instance_id,
        player_id=None,
        role=ProtocolRole.NATIVE,
        default_name="Kitchen",
    )
    mass.config.set(f"{CONF_PLAYER_PROTOCOLS}/{set_id}/values", values)
    await mass.load_provider(instance_id)
    sendspin = _sendspin(mass)
    roles = [
        await _add_speaker(
            sendspin, client_id, client_id, as_player=False, stores_group=stores_group
        )
        for client_id in channels
    ]
    await _wait_for(
        lambda: (
            isinstance(set_protocol := sendspin.get_protocol(set_id), SendspinMultiChannelPlayer)
            and set_protocol.player is not None
            and set(channels) <= _group_client_ids(set_protocol)
        )
    )
    return cast("SendspinMultiChannelPlayer", sendspin.get_protocol(set_id)), roles[0]


async def _channel_options(mass: MusicAssistant, player: Player) -> list[list[Any]]:
    """Return the options of the channel setting of each speaker of a set."""
    config = await mass.config.get_player_config(player.player_id)
    return [
        [option.value for option in entry.options]
        for key, entry in config.values.items()
        if key.endswith("_channel_setting")
    ]


@pytest.fixture(autouse=True)
def _quick_speaker_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let a speaker that connects again and a channel change take effect at once."""
    monkeypatch.setattr(multi_channel, "SPEAKER_JOIN_GRACE", 0.05)
    monkeypatch.setattr(provider_module, "SPEAKER_JOIN_GRACE", 0.05)
    monkeypatch.setattr(multi_channel, "CHANNEL_CHANGE_DEBOUNCE", 0.05)
    monkeypatch.setattr(multi_channel, "SPEAKER_GROUP_SETTLE", 0.05)


async def test_two_speakers_combine_into_one_multi_channel_player(mass: MusicAssistant) -> None:
    """
    Two Sendspin speakers become one stereo multi-channel player.

    Their own players go, the player of the set leads a Sendspin group with them, and the
    set has the volume of the speaker the user started from.
    """
    sendspin = _sendspin(mass)
    left = await _add_speaker(sendspin, LEFT, "Kitchen left", volume=30)
    right = await _add_speaker(sendspin, RIGHT, "Kitchen right", volume=60)
    left_player_id, right_player_id = _player_id(sendspin, LEFT), _player_id(sendspin, RIGHT)

    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {left_player_id: SpeakerChannel.FRONT_LEFT, right_player_id: SpeakerChannel.FRONT_RIGHT},
    )

    set_protocol = _set_of(sendspin, player)
    await _wait_for(lambda: {LEFT, RIGHT} <= _group_client_ids(set_protocol))
    assert (player.type, player.channel_layout) == (PlayerType.MULTI_CHANNEL, ChannelLayout.STEREO)
    assert (player.name, player.available) == ("Kitchen", True)
    assert player.hide_in_ui is False
    assert mass.players.get_player(left_player_id) is None
    assert mass.players.get_player(right_player_id) is None
    assert sendspin.get_protocol(LEFT) is None
    assert mass.config.get_protocol_record(LEFT) is None
    assert mass.config.get_protocol_record(RIGHT) is None
    assert not {LEFT, RIGHT} & set(set_protocol.group_members)
    assert player.volume_level == 30
    assert (left.volume_commands, right.volume_commands) == ([], [30])
    values = (mass.config.get_protocol_record(set_protocol.protocol_id) or {})["values"]
    group_id = values[CONF_MULTI_CHANNEL_GROUP_ID]
    assert len(group_id) == 43
    assert set_protocol.protocol_id == f"{MULTI_CHANNEL_ID_PREFIX}{group_id}"
    assert {key: value for key, value in values.items() if key.startswith("speaker_")} == {
        "speaker_1_client_id": LEFT,
        "speaker_1_name": "Kitchen left",
        "speaker_1_channel": ["front_left"],
        "speaker_1_output_delay": 0,
        "speaker_2_client_id": RIGHT,
        "speaker_2_name": "Kitchen right",
        "speaker_2_channel": ["front_right"],
        "speaker_2_output_delay": 0,
    }


async def test_combining_and_taking_apart_keep_the_pairing_of_each_speaker(
    mass: MusicAssistant,
) -> None:
    """
    A speaker keeps its pairing or its approval as a guest when it goes up in a set and back.

    A speaker without either can no longer connect.
    """
    sendspin = _sendspin(mass)
    store = sendspin.server_api.pairing_store
    await _add_speaker(sendspin, LEFT, "Kitchen left")
    await _add_speaker(sendspin, RIGHT, "Kitchen right")
    left_record = _record(LEFT)
    await store.store_record(left_record)
    await store.add_unpaired_approval(UnpairedApproval(client_id=RIGHT))

    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {
            _player_id(sendspin, LEFT): SpeakerChannel.FRONT_LEFT,
            _player_id(sendspin, RIGHT): SpeakerChannel.FRONT_RIGHT,
        },
    )
    await _wait_for(lambda: {LEFT, RIGHT} <= _group_client_ids(_set_of(sendspin, player)))

    assert await store.record_by_client_id(LEFT) == left_record, (
        "combining dropped the pairing of the left speaker"
    )
    assert await store.unpaired_approval(RIGHT) is not None, (
        "combining dropped the guest approval of the right speaker"
    )

    await mass.players.remove(player.player_id)
    await _wait_for(
        lambda: all(
            (protocol := sendspin.get_protocol(client_id)) is not None
            and protocol.player is not None
            for client_id in (LEFT, RIGHT)
        )
    )

    assert await store.record_by_client_id(LEFT) == left_record, (
        "taking the set apart dropped the pairing of the left speaker"
    )
    assert await store.unpaired_approval(RIGHT) is not None, (
        "taking the set apart dropped the guest approval of the right speaker"
    )


async def test_a_speaker_with_another_output_keeps_its_player_with_that_output(
    mass: MusicAssistant,
) -> None:
    """
    A speaker whose player has another output keeps that player when it goes up in a set.

    Only its Sendspin output moves into the set, and it comes back to the same player when
    the set is taken apart.
    """
    sendspin = _sendspin(mass)
    airplay = await _add_airplay_output(mass, SPEAKER_MAC)
    await _add_speaker(sendspin, LEFT, "Kitchen left", mac_address=SPEAKER_MAC)
    await _add_speaker(sendspin, RIGHT, "Kitchen right")
    await _wait_for(
        lambda: (
            (protocol := sendspin.get_protocol(LEFT)) is not None
            and protocol.player is airplay.player
        )
    )
    assert airplay.player is not None
    left_player_id = airplay.player.player_id

    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {
            left_player_id: SpeakerChannel.FRONT_LEFT,
            _player_id(sendspin, RIGHT): SpeakerChannel.FRONT_RIGHT,
        },
    )
    await _wait_for(lambda: {LEFT, RIGHT} <= _group_client_ids(_set_of(sendspin, player)))

    left_player = mass.players.get_player(left_player_id)
    assert left_player is not None, "the player of the speaker went with its Sendspin output"
    assert set(left_player.attached_protocols) == {airplay.protocol_id}

    await mass.players.remove(player.player_id)
    await _wait_for(
        lambda: (
            (protocol := sendspin.get_protocol(LEFT)) is not None and protocol.player is not None
        )
    )

    protocol = sendspin.get_protocol(LEFT)
    assert protocol is not None
    assert protocol.player is not None
    assert protocol.player.player_id == left_player_id, (
        "the Sendspin output came back as a player of its own"
    )
    assert set(protocol.player.attached_protocols) == {airplay.protocol_id, LEFT}


@pytest.mark.parametrize(
    ("refusal", "error"),
    [
        ("one channel twice", InvalidDataError),
        ("one speaker", InvalidDataError),
        ("an offline speaker", PlayerUnavailableError),
        ("a web player", UnsupportedFeaturedException),
    ],
)
async def test_speakers_that_can_not_be_combined_are_left_as_they_are(
    mass: MusicAssistant, refusal: str, error: type[Exception]
) -> None:
    """A request the speakers can not make a multi-channel player of changes nothing."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left")
    await _add_speaker(
        sendspin,
        RIGHT,
        "Kitchen right",
        builtin_client=refusal == "a web player",
    )
    left_player_id, right_player_id = _player_id(sendspin, LEFT), _player_id(sendspin, RIGHT)
    members: dict[str, SpeakerChannel | list[SpeakerChannel]] = {
        left_player_id: SpeakerChannel.FRONT_LEFT
    }
    if refusal == "one channel twice":
        members[right_player_id] = SpeakerChannel.FRONT_LEFT
    elif refusal != "one speaker":
        members[right_player_id] = SpeakerChannel.FRONT_RIGHT
    if refusal == "an offline speaker":
        _go_away(sendspin, RIGHT)

    with pytest.raises(error):
        await mass.players.create_multi_channel_player("sendspin", "Kitchen", members)

    assert mass.players.get_player(left_player_id) is not None
    assert mass.players.get_player(right_player_id) is not None
    assert not [
        protocol_id
        for protocol_id in mass.config.get_protocol_ids_of_provider(sendspin.instance_id)
        if protocol_id.startswith(MULTI_CHANNEL_ID_PREFIX)
    ]


async def test_taking_a_set_apart_gives_its_speakers_players_of_their_own(
    mass: MusicAssistant,
) -> None:
    """Removing the player of a set lets its speakers come back as new players."""
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    set_id = _set_of(sendspin, player).protocol_id

    await mass.players.remove(player.player_id)

    await _wait_for(
        lambda: all(
            (protocol := sendspin.get_protocol(client_id)) is not None
            and protocol.player is not None
            for client_id in (LEFT, RIGHT)
        )
    )
    assert mass.players.get_player(player.player_id) is None
    assert sendspin.server_api.get_client(set_id) is None
    assert mass.config.get_protocol_record(set_id) is None
    assert sendspin.multi_channel_player_of(LEFT) is None
    left_player = mass.players.get_player(_player_id(sendspin, LEFT))
    assert left_player is not None
    assert left_player.type == PlayerType.PLAYER
    # each in a group of its own again
    assert len(sendspin.get_protocol(LEFT).api.group.clients) == 1  # type: ignore[union-attr]


async def test_removing_the_player_a_speaker_keeps_for_another_output_leaves_it_in_its_set(
    mass: MusicAssistant,
) -> None:
    """
    Removing the player a speaker of a set keeps for another output leaves the speaker in its set.

    It keeps its pairing, also after the discovery that follows the removal.
    """
    sendspin = _sendspin(mass)
    store = sendspin.server_api.pairing_store
    airplay = await _add_airplay_output(mass, SPEAKER_MAC)
    await _add_speaker(sendspin, LEFT, "Kitchen left", mac_address=SPEAKER_MAC)
    await _add_speaker(sendspin, RIGHT, "Kitchen right")
    await _wait_for(
        lambda: (
            (protocol := sendspin.get_protocol(LEFT)) is not None
            and protocol.player is airplay.player
        )
    )
    assert airplay.player is not None
    left_player_id = airplay.player.player_id
    left_record = _record(LEFT)
    await store.store_record(left_record)
    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {
            left_player_id: SpeakerChannel.FRONT_LEFT,
            _player_id(sendspin, RIGHT): SpeakerChannel.FRONT_RIGHT,
        },
    )
    set_protocol = _set_of(sendspin, player)
    await _wait_for(lambda: {LEFT, RIGHT} <= _group_client_ids(set_protocol))

    await mass.players.remove(left_player_id)
    mass.cancel_timer(f"discover_players_{sendspin.instance_id}")
    await sendspin.discover_players()
    await asyncio.sleep(0.1)

    assert mass.players.get_player(left_player_id) is None
    assert await store.record_by_client_id(LEFT) == left_record
    assert sendspin.get_protocol(LEFT) is None
    assert sendspin.multi_channel_player_of(LEFT) == set_protocol.protocol_id
    assert set_protocol.speaker_channel(LEFT) == SpeakerChannel.FRONT_LEFT
    assert LEFT in _group_client_ids(set_protocol)


@pytest.mark.parametrize(
    ("failing_step", "error"),
    [
        pytest.param("wait", SetupFailedError, id="player of the set not registered in time"),
        pytest.param("take", RuntimeError, id="taking the speakers fails after it took them"),
    ],
)
async def test_combining_that_fails_gives_the_speakers_players_of_their_own(
    mass: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    failing_step: str,
    error: type[Exception],
) -> None:
    """Combining speakers that fails on the way leaves no set, and each speaker its own player."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left")
    await _add_speaker(sendspin, RIGHT, "Kitchen right")
    speakers: dict[str, SpeakerChannel | list[SpeakerChannel]] = {
        _player_id(sendspin, LEFT): SpeakerChannel.FRONT_LEFT,
        _player_id(sendspin, RIGHT): SpeakerChannel.FRONT_RIGHT,
    }
    wait_for_player = sendspin._wait_for_virtual_player
    handle_client_added = sendspin._handle_client_added
    registrations: list[asyncio.Task[None]] = []

    async def note_registration(client_id: str, event_version: int) -> None:
        if client_id.startswith(MULTI_CHANNEL_ID_PREFIX):
            registrations.append(cast("asyncio.Task[None]", asyncio.current_task()))
        await handle_client_added(client_id, event_version)

    async def fail_on_the_way(protocol_id: str) -> Player:
        if failing_step == "wait":
            raise SetupFailedError(f"Virtual player {protocol_id} was not registered in time")
        player = await wait_for_player(protocol_id)
        set_protocol = cast("SendspinMultiChannelPlayer", sendspin.get_protocol(protocol_id))
        take_speakers = set_protocol.take_speakers

        async def take_then_fail(*, rejoin: bool = False) -> None:
            await take_speakers(rejoin=rejoin)
            # the speakers have no player of their own any longer
            assert sendspin.get_protocol(LEFT) is None
            assert sendspin.get_protocol(RIGHT) is None
            raise RuntimeError("Taking the speakers failed")

        monkeypatch.setattr(set_protocol, "take_speakers", take_then_fail)
        return player

    monkeypatch.setattr(sendspin, "_handle_client_added", note_registration)
    monkeypatch.setattr(sendspin, "_wait_for_virtual_player", fail_on_the_way)

    with pytest.raises(error):
        await mass.players.create_multi_channel_player("sendspin", "Kitchen", speakers)
    # a registration of the set that is still under way ends first
    await asyncio.gather(*registrations)

    assert not [
        protocol_id
        for protocol_id in mass.config.get(CONF_PLAYER_PROTOCOLS) or {}
        if protocol_id.startswith(MULTI_CHANNEL_ID_PREFIX)
    ]
    assert sendspin.multi_channel_player_of(LEFT) is None
    assert sendspin.multi_channel_player_of(RIGHT) is None
    await _wait_for(
        lambda: all(
            (protocol := sendspin.get_protocol(client_id)) is not None
            and protocol.player is not None
            and protocol.player.type == PlayerType.PLAYER
            for client_id in (LEFT, RIGHT)
        )
    )


async def test_a_speaker_that_is_away_leaves_every_channel_to_the_other(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    While a speaker of a set is away the other plays every channel, until it is back.

    The set shows the speaker as offline and starts the stream again for each change, and
    a speaker that is back takes the volume of the set.
    """
    sendspin = _sendspin(mass)
    player, _, right = await _compose(mass, sendspin)
    restart = AsyncMock()
    monkeypatch.setattr(mass.players, "on_player_dsp_change", restart)
    set_protocol = _set_of(sendspin, player)
    session = set_protocol.playback_session
    assert _plays(sendspin, LEFT) == (
        set_protocol.protocol_id,
        SpeakerChannel.FRONT_LEFT,
        False,
    )
    assert "pan=stereo|c0=FL|c1=FL" in session._read_pipeline_config(LEFT).filter_params

    _go_away(sendspin, RIGHT)

    assert _plays(sendspin, LEFT) == (set_protocol.protocol_id, None, False)
    assert not session._read_pipeline_config(LEFT).requires_transform
    entries = {entry.key: entry for entry in await set_protocol.get_config_entries()}
    assert (entries["speaker_1_state"].default_value, entries["speaker_2_state"].default_value) == (
        "online",
        "offline",
    )
    assert mass.players.get_player(player.player_id).available  # type: ignore[union-attr]
    await _wait_for(lambda: restart.await_count == 1)
    restart.assert_awaited_with(player.player_id)

    # it comes back with the volume it kept
    right._volume = 80
    _come_back(sendspin, RIGHT)

    assert _plays(sendspin, LEFT) == (
        set_protocol.protocol_id,
        SpeakerChannel.FRONT_LEFT,
        False,
    )
    await _wait_for(lambda: right.get_player_volume() == 30)
    await _wait_for(lambda: restart.await_count == 2)
    assert mass.players.get_player(player.player_id).volume_level == 30  # type: ignore[union-attr]


async def test_a_speaker_that_rejoins_as_a_session_starts_does_not_restart_it(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A speaker that comes back as a playback session starts plays in it without a restart.

    The session plays the channels of the speakers as they are when it starts, so a restart
    that was pending for a change before it is dropped as well.
    """
    monkeypatch.setattr(multi_channel, "CHANNEL_CHANGE_DEBOUNCE", 0.5)
    sendspin = _sendspin(mass)
    restart = AsyncMock()
    monkeypatch.setattr(mass.players, "on_player_dsp_change", restart)
    player, _, _ = await _compose(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    left_client = sendspin.server_api.get_client(LEFT)
    assert left_client is not None
    await left_client.handle_availability_change(False)
    await left_client.handle_availability_change(True)
    await asyncio.sleep(0.2)

    await set_protocol.playback_session._follow_session_sample_rate(
        [client.client_id for client in set_protocol.api.group.clients]
    )

    assert LEFT in _group_client_ids(set_protocol)
    await asyncio.sleep(0.8)
    restart.assert_not_awaited()


async def test_both_speakers_away_make_the_set_unavailable(mass: MusicAssistant) -> None:
    """A set with none of its speakers connected is unavailable."""
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)

    _go_away(sendspin, LEFT)
    _go_away(sendspin, RIGHT)

    await _wait_for(
        lambda: not mass.players.get_player(player.player_id).available  # type: ignore[union-attr]
    )


async def test_a_set_keeps_one_volume_for_its_speakers(mass: MusicAssistant) -> None:
    """
    A volume set on the set reaches every speaker, and one set on a speaker itself the others.

    The level a speaker reports back from the set is not sent on again.
    """
    sendspin = _sendspin(mass)
    player, left, right = await _compose(mass, sendspin)
    right.volume_commands.clear()

    await mass.players.cmd_volume_set(player.player_id, 50)

    assert (left.volume_commands, right.volume_commands) == ([50], [50])

    # turned up on the dial of the left speaker
    left.update_player_state(volume=70)
    await _wait_for(
        lambda: mass.players.get_player(player.player_id).volume_level == 70  # type: ignore[union-attr]
    )

    assert (left.volume_commands, right.volume_commands) == ([50], [50, 70])
    assert (left.get_player_volume(), right.get_player_volume()) == (70, 70)


async def test_a_late_report_of_a_level_the_set_sent_changes_nothing(
    mass: MusicAssistant,
) -> None:
    """
    A speaker that reports an older level the set sent leaves the set at its newer level.

    A speaker reports a level some time after the set sent it, by when the set may have
    sent a newer one, so the speakers never send each other levels back and forth.
    """
    sendspin = _sendspin(mass)
    player, left, right = await _compose(mass, sendspin)
    right.unreported = []
    left.volume_commands.clear()
    right.volume_commands.clear()

    await mass.players.cmd_volume_set(player.player_id, 50)
    await mass.players.cmd_volume_set(player.player_id, 60)
    right.report_next()
    await asyncio.sleep(0.1)

    assert mass.players.get_player(player.player_id).volume_level == 60  # type: ignore[union-attr]
    right.report_next()
    await asyncio.sleep(0.1)
    assert (left.volume_commands, right.volume_commands) == ([50, 60], [50, 60])
    assert mass.players.get_player(player.player_id).volume_level == 60  # type: ignore[union-attr]


async def test_a_set_glides_its_volume_on_every_speaker(mass: MusicAssistant) -> None:
    """
    Each step of a smooth volume transition of a set reaches every speaker, once.

    The set shows the level it glides to, while its speakers report the steps.
    """
    sendspin = _sendspin(mass)
    # a server for spec-compliant clients only, whose clients take smooth volume transitions
    sendspin.server_api._allow_noncompliant_clients = False
    player, left, right = await _compose(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    assert set_protocol.supports_feature(PlayerFeature.SMOOTH_VOLUME)
    mass.config.set_player_value(player.player_id, CONF_SMOOTH_VOLUME, True)
    set_protocol._attr_playback_state = PlaybackState.PLAYING
    set_protocol.update_state()
    left.volume_commands.clear()
    right.volume_commands.clear()

    await mass.players.cmd_volume_set(player.player_id, 70)
    assert mass.players.get_player(player.player_id).volume_level == 70  # type: ignore[union-attr]
    await asyncio.sleep(0.2)
    assert mass.players.get_player(player.player_id).volume_level == 70  # type: ignore[union-attr]
    await asyncio.sleep(1)

    levels = [level for _, level in glide_steps(30, 70)]
    assert (left.volume_commands, right.volume_commands) == (levels, levels)
    assert mass.players.get_player(player.player_id).volume_level == 70  # type: ignore[union-attr]


async def test_a_channel_set_on_a_speaker_swaps_with_the_speaker_that_had_it(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Giving a speaker the channel of the other speaker swaps their channels."""
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    restart = AsyncMock()
    monkeypatch.setattr(mass.players, "on_player_dsp_change", restart)

    await mass.config.save_player_config(
        player.player_id, {"speaker_1_channel_setting": "front_right"}
    )

    assert _plays(sendspin, LEFT)[1] == SpeakerChannel.FRONT_RIGHT
    assert _plays(sendspin, RIGHT)[1] == SpeakerChannel.FRONT_LEFT
    await _wait_for(lambda: restart.await_count == 1)


@pytest.mark.parametrize(
    ("submitted", "rejected"),
    [
        pytest.param(
            {"speaker_1_channel_setting": None, "speaker_2_channel_setting": None},
            False,
            id="settings reset",
        ),
        pytest.param(
            {"speaker_1_channel_setting": "", "speaker_2_channel_setting": ""},
            True,
            id="settings blank",
        ),
        pytest.param(
            {"speaker_1_channel_setting": "rear_left"}, True, id="no channel of the layout"
        ),
        pytest.param(
            {"speaker_1_channel": None, "speaker_2_channel": None}, False, id="record reset"
        ),
        pytest.param({"speaker_1_channel": "", "speaker_2_channel": ""}, False, id="record blank"),
    ],
)
async def test_a_config_save_without_a_channel_keeps_the_channels_of_a_set(
    mass: MusicAssistant, submitted: dict[str, Any], rejected: bool
) -> None:
    """
    A save that resets or blanks the channels of a set keeps them, and its layout with them.

    The stored record keeps them, which the set plays again after a restart.
    """
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    set_id = _set_of(sendspin, player).protocol_id

    if rejected:
        with pytest.raises(InvalidConfigValueError, match="speaker_1_channel_setting"):
            await mass.config.save_player_config(player.player_id, submitted)
    else:
        await mass.config.save_player_config(player.player_id, submitted)

    values = (mass.config.get_protocol_record(set_id) or {})["values"]
    channels = [speaker.channels for speaker in multi_channel.stored_speakers(values)]
    assert channels == [(SpeakerChannel.FRONT_LEFT,), (SpeakerChannel.FRONT_RIGHT,)]
    assert multi_channel.layout_of(channels) == ChannelLayout.STEREO
    assert player.channel_layout == ChannelLayout.STEREO
    assert not [key for key in values if key.endswith("_channel_setting")]


@pytest.mark.parametrize("blank", [None, ""])
async def test_a_config_save_keeps_the_speakers_and_the_group_id_of_a_set(
    mass: MusicAssistant, blank: str | None
) -> None:
    """A save that resets or blanks the client ids, names and group id of a set changes nothing."""
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    stored = dict((mass.config.get_protocol_record(set_protocol.protocol_id) or {})["values"])

    await mass.config.save_player_config(
        player.player_id,
        {
            CONF_MULTI_CHANNEL_GROUP_ID: blank,
            **{f"speaker_{n}_{field}": blank for n in (1, 2) for field in ("client_id", "name")},
        },
    )

    assert (mass.config.get_protocol_record(set_protocol.protocol_id) or {})["values"] == stored
    assert set_protocol.speaker_channel(LEFT) == SpeakerChannel.FRONT_LEFT
    assert set_protocol.speaker_channel(RIGHT) == SpeakerChannel.FRONT_RIGHT
    assert sendspin.multi_channel_player_of(LEFT) == set_protocol.protocol_id
    assert sendspin.multi_channel_player_of(RIGHT) == set_protocol.protocol_id


async def test_each_speaker_of_a_set_shows_its_state_name_channel_and_delay(
    mass: MusicAssistant,
) -> None:
    """The config of a set has an entry for the state, name, channel and delay of each speaker."""
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)

    config = await mass.config.get_player_config(player.player_id)

    assert [
        (key, entry.type, entry.value)
        for key, entry in config.values.items()
        if key.startswith("speaker_")
    ] == [
        ("speaker_1_state", ConfigEntryType.LABEL, "online"),
        ("speaker_1_display_name", ConfigEntryType.LABEL, "Kitchen left"),
        ("speaker_1_channel_setting", ConfigEntryType.STRING, "front_left"),
        ("speaker_1_output_delay", ConfigEntryType.INTEGER, 0),
        ("speaker_2_state", ConfigEntryType.LABEL, "online"),
        ("speaker_2_display_name", ConfigEntryType.LABEL, "Kitchen right"),
        ("speaker_2_channel_setting", ConfigEntryType.STRING, "front_right"),
        ("speaker_2_output_delay", ConfigEntryType.INTEGER, 0),
    ]


async def test_a_config_save_keeps_the_names_of_the_speakers_of_a_set(
    mass: MusicAssistant,
) -> None:
    """A save of the config of a set keeps the stored name of each speaker, which shows again."""
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    set_id = _set_of(sendspin, player).protocol_id

    await mass.config.save_player_config(
        player.player_id,
        {
            "speaker_1_output_delay": 120,
            "speaker_1_display_name": None,
            "speaker_2_display_name": "Somebody else",
        },
    )

    values = (mass.config.get_protocol_record(set_id) or {})["values"]
    assert (values["speaker_1_name"], values["speaker_2_name"]) == ("Kitchen left", "Kitchen right")
    config = await mass.config.get_player_config(player.player_id)
    assert config.get_value("speaker_1_display_name") == "Kitchen left"
    assert config.get_value("speaker_2_display_name") == "Kitchen right"


async def test_a_channel_the_other_speaker_takes_back_stays_with_it(mass: MusicAssistant) -> None:
    """
    A channel one speaker takes back from the other stays with it.

    A later save of another setting of the set changes no channel.
    """
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    await mass.config.save_player_config(
        player.player_id, {"speaker_1_channel_setting": "front_right"}
    )
    await mass.config.save_player_config(
        player.player_id, {"speaker_2_channel_setting": "front_right"}
    )

    await mass.config.save_player_config(player.player_id, {"speaker_1_output_delay": 120})

    assert _plays(sendspin, LEFT)[1] == SpeakerChannel.FRONT_LEFT
    assert _plays(sendspin, RIGHT)[1] == SpeakerChannel.FRONT_RIGHT


@pytest.mark.parametrize(
    ("formats", "predicted_rate"),
    [
        pytest.param([FLAC_44K, FLAC_96K], 96000, id="speakers that play 96 kHz"),
        pytest.param([FLAC_44K], 44100, id="speakers that play 44.1 kHz only"),
    ],
)
async def test_a_set_steps_up_to_the_sample_rate_of_a_track_its_speakers_play(
    mass: MusicAssistant, formats: list[SupportedAudioFormat], predicted_rate: int
) -> None:
    """
    A set that plays 44.1 kHz picks 96 kHz for a 96 kHz track when its speakers play it.

    A regular player does the same, and the flow stream starts again at the higher rate.
    """
    sendspin = _sendspin(mass)
    player, left, right = await _compose(mass, sendspin)
    left.formats = right.formats = formats
    session = _set_of(sendspin, player).playback_session

    assert await session.get_session_sample_rate(_track(44100)) == 44100
    assert await session.get_session_sample_rate(_track(96000)) == predicted_rate


async def test_an_output_delay_goes_to_its_speaker_and_back(mass: MusicAssistant) -> None:
    """The output delay of a speaker of a set is sent to it and follows what it reports."""
    sendspin = _sendspin(mass)
    player, left, _ = await _compose(mass, sendspin)

    await mass.config.save_player_config(player.player_id, {"speaker_1_output_delay": 120})

    assert left.get_output_delay_ms() == 120


@pytest.mark.parametrize("speakers_first", [False, True])
async def test_a_set_comes_back_after_a_restart_whatever_connects_first(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, speakers_first: bool
) -> None:
    """
    After a restart a set is the same player again, with its speakers, in either order.

    A speaker that connects before its set is there is no player of its own.
    """
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    instance_id = sendspin.instance_id
    await mass.unload_provider(instance_id)
    deferred: list[tuple[str, str, str]] = []
    register_client = SendspinProvider._register_virtual_player_client
    if speakers_first:

        def _defer(
            _self: SendspinProvider,
            player_id: str,
            display_name: str,
            product_name: str = "Virtual Player",
        ) -> None:
            deferred.append((player_id, display_name, product_name))

        monkeypatch.setattr(SendspinProvider, "_register_virtual_player_client", _defer)

    await mass.load_provider(instance_id)
    sendspin = _sendspin(mass)
    if not speakers_first:
        await _wait_for(
            lambda: (protocol := player.own_protocol) is not None and protocol.player is not None
        )
    await _add_speaker(sendspin, LEFT, "Kitchen left", as_player=False)
    await _add_speaker(sendspin, RIGHT, "Kitchen right", as_player=False)
    if speakers_first:
        await asyncio.sleep(0.2)
        assert sendspin.get_protocol(LEFT) is None
        assert sendspin.get_protocol(RIGHT) is None
        monkeypatch.setattr(SendspinProvider, "_register_virtual_player_client", register_client)
        for args in deferred:
            sendspin._register_virtual_player_client(*args)

    await _wait_for(
        lambda: (
            (restored := mass.players.get_player(player.player_id)) is not None
            and restored.own_protocol is not None
            and {LEFT, RIGHT} <= _group_client_ids(_set_of(sendspin, restored))
        )
    )
    restored = mass.players.get_player(player.player_id)
    assert restored is not None
    assert (restored.type, restored.available) == (PlayerType.MULTI_CHANNEL, True)
    assert sendspin.get_protocol(LEFT) is None
    assert sendspin.get_protocol(RIGHT) is None


async def test_a_set_leads_other_sendspin_players(mass: MusicAssistant) -> None:
    """
    Another Sendspin player joins the group of a set, which lists that player but no speaker.

    The session of the set plays for its speakers and the other player, and a leader that
    leaves hands its session to the other player rather than to a speaker.
    """
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    await _add_speaker(sendspin, DEN, "Den")
    den_player_id = _player_id(sendspin, DEN)
    set_protocol = _set_of(sendspin, player)
    await _wait_for(
        lambda: den_player_id in mass.players.get_player(player.player_id).can_group_with  # type: ignore[union-attr]
    )

    await mass.players.cmd_set_members(player.player_id, player_ids_to_add=[den_player_id])

    await _wait_for(lambda: DEN in set_protocol.playback_session._members)
    state = mass.players.get_player(player.player_id)
    assert state is not None
    assert state.group_members == [player.player_id, den_player_id]
    assert mass.players.get_player(den_player_id).synced_to == player.player_id  # type: ignore[union-attr]
    assert set_protocol.playback_session._members == {LEFT, RIGHT, DEN}
    clients = _member_clients(sendspin, set_protocol.api.group.clients)
    assert _group_leader_id(c for c in clients if c.client_id != set_protocol.protocol_id) == DEN


async def test_a_set_that_joins_another_leader_brings_its_speakers(mass: MusicAssistant) -> None:
    """
    A set that joins another Sendspin player plays there with its speakers.

    The leader lists the set and not its speakers, and the speakers leave with the set.
    """
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    await _add_speaker(sendspin, DEN, "Den")
    den_player_id = _player_id(sendspin, DEN)
    set_protocol = _set_of(sendspin, player)
    den = sendspin.get_protocol(DEN)
    assert den is not None

    await mass.players.cmd_set_members(den_player_id, player_ids_to_add=[player.player_id])

    await _wait_for(lambda: {DEN, LEFT, RIGHT} <= _group_client_ids(set_protocol))
    await _wait_for(lambda: LEFT in cast("Any", den).playback_session._members)
    assert den.group_members == [DEN, set_protocol.protocol_id]
    assert mass.players.get_player(player.player_id).synced_to == den_player_id  # type: ignore[union-attr]
    assert cast("Any", den).playback_session._members == {LEFT, RIGHT}

    await mass.players.cmd_set_members(den_player_id, player_ids_to_remove=[player.player_id])

    await _wait_for(
        lambda: _group_client_ids(set_protocol) == {set_protocol.protocol_id, LEFT, RIGHT}
    )


async def test_a_set_plays_in_a_sync_group(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A set in a sync group plays in the group on its leader, together with its speakers.

    No player of the group lists a speaker of the set.
    """
    sendspin = _sendspin(mass)
    started: list[str] = []

    async def _start(self: SendspinPlaybackSession, _media: PlayerMedia, **_kwargs: Any) -> None:
        started.append(self.player.protocol_id)
        self.player._attr_playback_state = PlaybackState.PLAYING
        self.player.update_state()

    monkeypatch.setattr(SendspinPlaybackSession, "start", _start)
    player, _, _ = await _compose(mass, sendspin)
    await _add_speaker(sendspin, DEN, "Den")
    den_player_id = _player_id(sendspin, DEN)
    set_protocol = _set_of(sendspin, player)
    group = await mass.players.create_group_player(
        "sync_group", "Downstairs", [player.player_id, den_player_id], dynamic=True
    )

    await mass.players.play_media(group.player_id, PlayerMedia(uri="http://test/track.mp3"))

    await _wait_for(lambda: {DEN, LEFT, RIGHT} <= _group_client_ids(set_protocol))
    assert started
    leader = sendspin.get_protocol(started[0])
    assert leader is not None
    await _wait_for(lambda: len(leader.group_members) == 2)
    assert set(leader.group_members) == {set_protocol.protocol_id, DEN}


async def test_a_set_plays_in_a_universal_group(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A set in a universal group plays the stream of the group, as any player does."""
    sendspin = _sendspin(mass)
    started: dict[str, PlayerMedia] = {}

    async def _start(self: SendspinPlaybackSession, media: PlayerMedia, **_kwargs: Any) -> None:
        started[self.player.protocol_id] = media
        self.player._attr_playback_state = PlaybackState.PLAYING
        self.player.update_state()

    monkeypatch.setattr(SendspinPlaybackSession, "start", _start)
    player, _, _ = await _compose(mass, sendspin)
    await _add_speaker(sendspin, DEN, "Den")
    set_protocol = _set_of(sendspin, player)
    await mass.config._create_provider_instance("universal_group", {})
    group = await mass.players.create_group_player(
        "universal_group", "Everywhere", [player.player_id, _player_id(sendspin, DEN)]
    )

    await mass.players.play_media(group.player_id, PlayerMedia(uri="http://test/track.mp3"))

    await _wait_for(lambda: set_protocol.protocol_id in started and DEN in started)
    assert started[set_protocol.protocol_id].custom_data == {"ugp_player_id": group.player_id}
    assert {LEFT, RIGHT} <= _group_client_ids(set_protocol)


async def test_a_speaker_being_combined_can_not_go_up_in_a_second_set(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second request for a speaker that a first request is combining is refused."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left")
    await _add_speaker(sendspin, RIGHT, "Kitchen right")
    await _add_speaker(sendspin, DEN, "Den")
    left_id, right_id, den_id = (_player_id(sendspin, c) for c in (LEFT, RIGHT, DEN))
    # the first request waits for the client of its set
    deferred: list[tuple[SendspinProvider, str, str, str]] = []
    register_client = SendspinProvider._register_virtual_player_client

    def _defer(
        self: SendspinProvider,
        player_id: str,
        display_name: str,
        product_name: str = "Virtual Player",
    ) -> None:
        deferred.append((self, player_id, display_name, product_name))

    monkeypatch.setattr(SendspinProvider, "_register_virtual_player_client", _defer)
    first = asyncio.create_task(
        mass.players.create_multi_channel_player(
            "sendspin",
            "Kitchen",
            {left_id: SpeakerChannel.FRONT_LEFT, right_id: SpeakerChannel.FRONT_RIGHT},
        )
    )
    await _wait_for(lambda: bool(deferred))

    with pytest.raises(UnsupportedFeaturedException):
        await mass.players.create_multi_channel_player(
            "sendspin",
            "Den pair",
            {left_id: SpeakerChannel.FRONT_LEFT, den_id: SpeakerChannel.FRONT_RIGHT},
        )

    monkeypatch.setattr(SendspinProvider, "_register_virtual_player_client", register_client)
    for args in deferred:
        register_client(*args)
    player = await first
    await _wait_for(lambda: {LEFT, RIGHT} <= _group_client_ids(_set_of(sendspin, player)))
    assert sendspin.multi_channel_player_of(DEN) is None
    assert mass.players.get_player(den_id) is not None


async def test_a_speaker_away_when_its_set_is_taken_apart_stays_once_it_is_back(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A speaker that is away when its set is taken apart is a player of its own once it is back.

    It comes back by itself, also after the discovery that follows the removal. The server
    keeps a client a while after it drops off; one that comes back within that time keeps its
    client, so nothing of its first connection removes it later.
    """
    monkeypatch.setattr(sendspin_client_module, "CLIENT_CLEANUP_DELAY", 0.5)
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    right_client = cast("Any", sendspin.server_api.get_client(RIGHT))
    # a speaker on the network, which the server keeps for a while after it drops off
    sendspin.server_api._external_stream_start_cbs.pop(RIGHT)
    right_client.detach_connection(None)

    await mass.players.remove(player.player_id)
    # the discovery that follows the removal runs while the speaker is still away
    mass.cancel_timer(f"discover_players_{sendspin.instance_id}")
    await sendspin.discover_players()
    await asyncio.sleep(0.1)
    if (client := cast("Any", sendspin.server_api.get_client(RIGHT))) is not None:
        # a connection within the cleanup delay takes the kept client back
        client._cancel_cleanup()
        client._connection = _connection()
        client._connected = True
        sendspin.event_cb(sendspin.server_api, ClientConnectedEvent(RIGHT))
    else:
        await _add_speaker(sendspin, RIGHT, "Kitchen right", as_player=False)

    await _wait_for(
        lambda: (
            (protocol := sendspin.get_protocol(RIGHT)) is not None and protocol.player is not None
        )
    )
    await asyncio.sleep(0.8)
    assert sendspin.server_api.get_client(RIGHT) is not None
    assert sendspin.get_protocol(RIGHT) is not None


async def test_a_level_sent_again_before_the_speaker_reports_is_not_dropped(
    mass: MusicAssistant,
) -> None:
    """
    A level the set sends back before a speaker reported the one before reaches the speaker.

    The late report of the level before leaves the set at its last level.
    """
    sendspin = _sendspin(mass)
    player, left, right = await _compose(mass, sendspin)
    right.unreported = []
    left.volume_commands.clear()
    right.volume_commands.clear()

    await mass.players.cmd_volume_set(player.player_id, 50)
    await mass.players.cmd_volume_set(player.player_id, 30)

    assert right.volume_commands == [50, 30]
    right.report_next()
    right.report_next()
    await asyncio.sleep(0.1)
    assert (left.volume_commands, right.volume_commands) == ([50, 30], [50, 30])
    assert mass.players.get_player(player.player_id).volume_level == 30  # type: ignore[union-attr]


async def test_a_mute_right_after_a_volume_change_keeps_the_set_muted(
    mass: MusicAssistant,
) -> None:
    """
    A mute sent before the speakers report a volume change keeps the set and its speakers muted.

    The report of the volume still carries the mute the speaker had before. An unmute set on a
    speaker afterwards still reaches the set and the other speakers.
    """
    sendspin = _sendspin(mass)
    player, left, right = await _compose(mass, sendspin)
    left.unreported = []
    right.unreported = []

    await mass.players.cmd_volume_set(player.player_id, 45)
    await mass.players.cmd_volume_mute(player.player_id, True)
    for speaker in (left, right):
        speaker.report_next()
        speaker.report_next()

    assert (left.mute_commands, right.mute_commands) == ([True], [True])
    assert mass.players.get_player(player.player_id).volume_muted is True  # type: ignore[union-attr]

    # unmuted with the button of the right speaker
    right.update_player_state(muted=False)

    assert mass.players.get_player(player.player_id).volume_muted is False  # type: ignore[union-attr]
    assert left.mute_commands == [True, False]


async def test_an_unmute_reaches_a_speaker_that_does_not_report_its_mute(
    mass: MusicAssistant,
) -> None:
    """A speaker that never reports a mute it gets still gets the unmute after it."""
    sendspin = _sendspin(mass)
    player, left, right = await _compose(mass, sendspin)
    right.reports_mute = False

    await mass.players.cmd_volume_mute(player.player_id, True)
    await mass.players.cmd_volume_mute(player.player_id, False)

    assert (left.mute_commands, right.mute_commands) == ([True, False], [True, False])


async def test_a_mute_set_on_a_speaker_that_does_not_report_its_mutes_reaches_the_set(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A mute set on a speaker that never reports the mutes it gets goes to the set and the others.

    The mutes the set sent it are forgotten once the speaker would have reported them.
    """
    monkeypatch.setattr(multi_channel, "UNREPORTED_EXPIRY", 0.2)
    sendspin = _sendspin(mass)
    player, left, right = await _compose(mass, sendspin)
    right.reports_mute = False
    await mass.players.cmd_volume_mute(player.player_id, True)
    await mass.players.cmd_volume_mute(player.player_id, False)
    await asyncio.sleep(0.3)

    # muted with the button of the right speaker
    right.update_player_state(muted=True)

    await _wait_for(
        lambda: mass.players.get_player(player.player_id).volume_muted is True  # type: ignore[union-attr]
    )
    assert left.mute_commands == [True, False, True]


async def test_an_output_delay_sent_again_before_the_speaker_reports_is_not_dropped(
    mass: MusicAssistant,
) -> None:
    """
    A delay set back before a speaker reported the one before reaches the speaker.

    The late reports of the delays the set sent leave the delay that is set in place.
    """
    sendspin = _sendspin(mass)
    player, _, right = await _compose(mass, sendspin)
    right.unreported_delays = []
    right.delay_commands.clear()

    for delay_ms in (120, 0, 120):
        await mass.config.save_player_config(player.player_id, {"speaker_2_output_delay": delay_ms})

    assert right.delay_commands == [120, 0, 120]
    set_id = _set_of(sendspin, player).protocol_id
    right.report_next_delay()
    right.report_next_delay()
    assert mass.config.get_protocol_value(set_id, "speaker_2_output_delay") == 120
    right.report_next_delay()
    assert mass.config.get_protocol_value(set_id, "speaker_2_output_delay") == 120


async def test_a_speaker_that_drops_off_before_it_reports_gets_the_state_again(
    mass: MusicAssistant,
) -> None:
    """
    A speaker that drops off before it reports what the set sent gets it again once it is back.

    What was sent over the connection that ended may never have arrived.
    """
    sendspin = _sendspin(mass)
    player, _, right = await _compose(mass, sendspin)
    right.unreported = []
    right.unreported_delays = []
    right.reports_mute = False
    right.volume_commands.clear()
    right.delay_commands.clear()
    await mass.players.cmd_volume_set(player.player_id, 50)
    await mass.players.cmd_volume_mute(player.player_id, True)
    await mass.config.save_player_config(player.player_id, {"speaker_2_output_delay": 120})

    _go_away(sendspin, RIGHT)
    _come_back(sendspin, RIGHT)

    await _wait_for(lambda: len(right.volume_commands) == 2)
    assert right.volume_commands == [50, 50]
    assert right.mute_commands == [True, True]
    assert right.delay_commands == [120, 120]


async def test_a_delay_a_speaker_reports_itself_is_stored_for_it(mass: MusicAssistant) -> None:
    """An output delay set on a speaker itself is stored as the delay of that speaker."""
    sendspin = _sendspin(mass)
    player, left, _ = await _compose(mass, sendspin)

    left.report_delay(250)

    set_id = _set_of(sendspin, player).protocol_id
    assert mass.config.get_protocol_value(set_id, "speaker_1_output_delay") == 250


async def test_a_speaker_that_becomes_unavailable_is_away_until_the_next_playback(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A speaker that becomes unavailable leaves every channel to the other speaker.

    It plays with the settings of the set no more, does not come back when it is available
    again or when the set changes group, and comes back when the next playback session starts.
    """
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    restart = AsyncMock()
    monkeypatch.setattr(mass.players, "on_player_dsp_change", restart)
    set_protocol = _set_of(sendspin, player)
    set_id = set_protocol.protocol_id
    left_client = sendspin.server_api.get_client(LEFT)
    assert left_client is not None

    # it plays its line-in
    await left_client.handle_availability_change(False)

    await _wait_for(lambda: _plays(sendspin, RIGHT) == (set_id, None, False))
    assert LEFT not in _group_client_ids(set_protocol)
    assert _plays(sendspin, LEFT) == (LEFT, None, False)
    await _wait_for(lambda: restart.await_count == 1)

    await left_client.handle_availability_change(True)
    await asyncio.sleep(0.2)
    # as when the set joins or leaves a group
    await set_protocol.take_speakers()
    assert LEFT not in _group_client_ids(set_protocol)

    await set_protocol.playback_session._follow_session_sample_rate(
        [client.client_id for client in set_protocol.api.group.clients]
    )

    assert LEFT in _group_client_ids(set_protocol)
    assert _plays(sendspin, LEFT) == (set_id, SpeakerChannel.FRONT_LEFT, False)


async def test_a_speaker_that_is_unavailable_when_combined_is_taken_once_it_is_available(
    mass: MusicAssistant,
) -> None:
    """A speaker that was unavailable when the set took it never left: it is taken on return."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left")
    await _add_speaker(sendspin, RIGHT, "Kitchen right")
    left_client = sendspin.server_api.get_client(LEFT)
    assert left_client is not None
    # it plays its line-in
    await left_client.set_availability(False)
    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {
            _player_id(sendspin, LEFT): SpeakerChannel.FRONT_LEFT,
            _player_id(sendspin, RIGHT): SpeakerChannel.FRONT_RIGHT,
        },
    )
    set_protocol = _set_of(sendspin, player)
    await _wait_for(lambda: RIGHT in _group_client_ids(set_protocol))
    assert LEFT not in _group_client_ids(set_protocol)

    await left_client.handle_availability_change(True)

    await _wait_for(lambda: LEFT in _group_client_ids(set_protocol))
    assert _plays(sendspin, LEFT) == (
        set_protocol.protocol_id,
        SpeakerChannel.FRONT_LEFT,
        False,
    )


async def test_a_switch_on_a_speaker_moves_its_set_into_another_group(
    mass: MusicAssistant,
) -> None:
    """A switch on one speaker moves the set with all its speakers into the group it picks."""
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    await _add_speaker(sendspin, DEN, "Den")
    den = sendspin.get_protocol(DEN)
    den_client = sendspin.server_api.get_client(DEN)
    left_client = sendspin.server_api.get_client(LEFT)
    assert den is not None
    assert den_client is not None
    assert left_client is not None
    # a group that plays is a group its switch offers
    den_client.group._set_playback_state(PlaybackStateType.PLAYING)

    await left_client.handle_switch_command()

    await _wait_for(lambda: den.group_members == [DEN, set_protocol.protocol_id])
    # past the time a speaker in another group is followed
    await asyncio.sleep(0.2)
    assert _group_client_ids(set_protocol) == {DEN, set_protocol.protocol_id, LEFT, RIGHT}
    assert mass.players.get_player(player.player_id).synced_to == _player_id(sendspin, DEN)  # type: ignore[union-attr]


async def test_a_switch_on_a_speaker_of_a_set_that_plays_alone_keeps_the_set_together(
    mass: MusicAssistant,
) -> None:
    """A set that plays in a group of its own stays there when one of its speakers switches."""
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    left_client = sendspin.server_api.get_client(LEFT)
    assert left_client is not None
    set_group = set_protocol.api.group
    set_group._set_playback_state(PlaybackStateType.PLAYING)

    await left_client.handle_switch_command()

    await asyncio.sleep(0.2)
    assert set_protocol.api.group is set_group
    assert _group_client_ids(set_protocol) == {set_protocol.protocol_id, LEFT, RIGHT}


async def test_removing_a_disabled_set_gives_its_speakers_back(mass: MusicAssistant) -> None:
    """The speakers of a set that is disabled are players of their own once it is removed."""
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    instance_id = sendspin.instance_id
    await mass.config.save_player_config(player.player_id, {"enabled": False})
    await mass.unload_provider(instance_id)
    await mass.load_provider(instance_id)
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left", as_player=False)
    await _add_speaker(sendspin, RIGHT, "Kitchen right", as_player=False)
    await asyncio.sleep(0.2)
    assert sendspin.get_protocol(LEFT) is None

    await mass.players.remove(player.player_id)

    await _wait_for(
        lambda: all(
            (protocol := sendspin.get_protocol(client_id)) is not None
            and protocol.player is not None
            for client_id in (LEFT, RIGHT)
        )
    )


@pytest.mark.parametrize("event", ["added", "updated"])
async def test_a_speaker_combined_while_its_client_is_handled_stays_in_its_set(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """A speaker that goes up in a set while a new connection of it is handled is no player."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left")
    await _add_speaker(sendspin, RIGHT, "Kitchen right")
    left_id, right_id = _player_id(sendspin, LEFT), _player_id(sendspin, RIGHT)
    entered, release = asyncio.Event(), asyncio.Event()

    async def _slow_enrichment(players: list[Any]) -> None:
        if any(player.protocol_id == LEFT for player in players):
            entered.set()
            await release.wait()

    monkeypatch.setattr(sendspin, "_apply_hass_esphome_enrichment", _slow_enrichment)
    sendspin.event_cb(
        sendspin.server_api,
        ClientAddedEvent(LEFT) if event == "added" else ClientUpdatedEvent(LEFT),
    )
    await asyncio.wait_for(entered.wait(), 5)
    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {left_id: SpeakerChannel.FRONT_LEFT, right_id: SpeakerChannel.FRONT_RIGHT},
    )
    set_protocol = _set_of(sendspin, player)
    await _wait_for(lambda: {LEFT, RIGHT} <= _group_client_ids(set_protocol))

    release.set()
    await asyncio.sleep(0.2)

    assert sendspin.get_protocol(LEFT) is None
    assert mass.config.get_protocol_record(LEFT) is None


async def test_a_speaker_let_go_while_its_client_is_handled_gets_a_player_of_its_own(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A speaker removed from a set while its own player is still being set up gets one again."""
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    entered, release = asyncio.Event(), asyncio.Event()
    on_player_register = mass.player_queues.on_player_register

    # the saved queue is restored after the player is published, as the last step of its setup
    async def _slow_queue_restore(registered: Player) -> None:
        if SUB in registered.attached_protocols:
            entered.set()
            await release.wait()
        await on_player_register(registered)

    monkeypatch.setattr(mass.player_queues, "on_player_register", _slow_queue_restore)
    await _add_speaker(sendspin, SUB, "Kitchen sub")
    await asyncio.wait_for(entered.wait(), 5)
    await mass.players.add_multi_channel_speaker(
        player.player_id, _player_id(sendspin, SUB), SpeakerChannel.LFE
    )
    await mass.players.remove_multi_channel_speaker(player.player_id, 3)

    release.set()

    await _wait_for_own_players(sendspin, SUB)


async def test_a_set_that_leaves_its_group_while_playing_hands_the_playback_to_the_other_player(
    mass: MusicAssistant,
) -> None:
    """A set that leads a playing group and leaves it hands its playback to the other player."""
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    await _add_speaker(sendspin, DEN, "Den")
    den_player_id = _player_id(sendspin, DEN)
    set_protocol = _set_of(sendspin, player)
    den = cast("Any", sendspin.get_protocol(DEN))
    await _wait_for(
        lambda: den_player_id in mass.players.get_player(player.player_id).can_group_with  # type: ignore[union-attr]
    )
    await mass.players.cmd_set_members(player.player_id, player_ids_to_add=[den_player_id])
    await _wait_for(lambda: DEN in set_protocol.playback_session._members)
    session = set_protocol.playback_session
    session.playback_task = asyncio.create_task(asyncio.sleep(30))
    try:
        await set_protocol.set_members(player_ids_to_remove=[set_protocol.protocol_id])

        assert den.playback_session is session
        assert session.player is den
        await _wait_for(
            lambda: _group_client_ids(set_protocol) == {set_protocol.protocol_id, LEFT, RIGHT}
        )
        assert [client.client_id for client in den.api.group.clients] == [DEN]
    finally:
        session.playback_task.cancel()


async def test_only_speakers_that_can_go_up_in_a_set_are_candidates(
    mass: MusicAssistant,
) -> None:
    """
    A connected Sendspin speaker of its own is a candidate for a new set.

    A bridge, a web player, a speaker that is away and a set itself are not, nor are the
    speakers of a set.
    """
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    await _add_speaker(sendspin, DEN, "Den")
    await _add_speaker(sendspin, WEB, "Browser", builtin_client=True)
    airplay = await _add_airplay_output(mass, SPEAKER_MAC)
    sendspin.register_bridge_underlying_protocol(BRIDGE, airplay.protocol_id)
    await _add_speaker(sendspin, BRIDGE, "Kitchen left", as_player=False)
    await _wait_for(
        lambda: (
            (protocol := sendspin.get_protocol(BRIDGE)) is not None and protocol.player is not None
        )
    )
    plain = "speaker-plain"
    await _add_speaker(sendspin, plain, "Office")
    _go_away(sendspin, DEN)

    candidates = sendspin.get_multi_channel_candidates()

    assert candidates == [plain], {
        "set": _set_of(sendspin, player).protocol_id in candidates,
        "bridge": BRIDGE in candidates,
        "web player": WEB in candidates,
        "away": DEN in candidates,
    }


async def test_a_set_can_not_go_up_in_another_set(mass: MusicAssistant) -> None:
    """A multi-channel player is refused as a speaker of another one, as no speaker at all."""
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    await _add_speaker(sendspin, DEN, "Den")

    with pytest.raises(UnsupportedFeaturedException):
        await mass.players.create_multi_channel_player(
            "sendspin",
            "Everywhere",
            {
                player.player_id: SpeakerChannel.FRONT_LEFT,
                _player_id(sendspin, DEN): SpeakerChannel.FRONT_RIGHT,
            },
        )


async def test_a_speaker_being_combined_is_no_candidate(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A speaker that a request is combining into a set is no candidate for another set."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left")
    await _add_speaker(sendspin, RIGHT, "Kitchen right")
    await _add_speaker(sendspin, DEN, "Den")
    deferred: list[tuple[SendspinProvider, str, str, str]] = []
    register_client = SendspinProvider._register_virtual_player_client

    def _defer(
        self: SendspinProvider,
        player_id: str,
        display_name: str,
        product_name: str = "Virtual Player",
    ) -> None:
        deferred.append((self, player_id, display_name, product_name))

    monkeypatch.setattr(SendspinProvider, "_register_virtual_player_client", _defer)
    combining = asyncio.create_task(
        mass.players.create_multi_channel_player(
            "sendspin",
            "Kitchen",
            {
                _player_id(sendspin, LEFT): SpeakerChannel.FRONT_LEFT,
                _player_id(sendspin, RIGHT): SpeakerChannel.FRONT_RIGHT,
            },
        )
    )
    await _wait_for(lambda: bool(deferred))

    assert sendspin.get_multi_channel_candidates() == [DEN]

    monkeypatch.setattr(SendspinProvider, "_register_virtual_player_client", register_client)
    for args in deferred:
        register_client(*args)
    await combining


async def test_a_left_a_right_and_a_subwoofer_combine_into_a_2_1_player(
    mass: MusicAssistant,
) -> None:
    """
    A left and a right speaker and a subwoofer become one 2.1 multi-channel player.

    The subwoofer plays the bass of the mono sum, and the main speakers leave it to it.
    """
    sendspin = _sendspin(mass)

    player = await _compose_with_subwoofer(mass, sendspin)

    set_protocol = _set_of(sendspin, player)
    set_id = set_protocol.protocol_id
    assert (player.type, player.channel_layout) == (
        PlayerType.MULTI_CHANNEL,
        ChannelLayout.LAYOUT_2_1,
    )
    values = (mass.config.get_protocol_record(set_id) or {})["values"]
    assert [values[f"speaker_{n}_channel"] for n in (1, 2, 3)] == [
        ["front_left"],
        ["front_right"],
        ["lfe"],
    ]
    assert not set(CROSSOVER_KEYS) & set(values)
    assert [_plays(sendspin, client_id) for client_id in (LEFT, RIGHT, SUB)] == [
        (set_id, SpeakerChannel.FRONT_LEFT, True),
        (set_id, SpeakerChannel.FRONT_RIGHT, True),
        (set_id, SpeakerChannel.LFE, True),
    ]
    assert _filters(set_protocol, LEFT) == [PAN_LEFT, "high-pass 80 Hz", "high-pass 80 Hz"]
    assert _filters(set_protocol, RIGHT) == [PAN_RIGHT, "high-pass 80 Hz", "high-pass 80 Hz"]
    assert _filters(set_protocol, SUB) == [MONO_SUM, "low-pass 80 Hz", "low-pass 80 Hz"]


async def test_a_speaker_and_a_subwoofer_combine_into_a_1_1_player(mass: MusicAssistant) -> None:
    """A speaker on the center channel and a subwoofer become one 1.1 multi-channel player."""
    sendspin = _sendspin(mass)

    player = await _compose_with_subwoofer(mass, sendspin, center=True)

    set_protocol = _set_of(sendspin, player)
    assert player.channel_layout == ChannelLayout.LAYOUT_1_1
    assert _plays(sendspin, CENTER) == (
        set_protocol.protocol_id,
        SpeakerChannel.FRONT_CENTER,
        True,
    )
    assert _filters(set_protocol, CENTER) == [MONO_SUM, "high-pass 80 Hz", "high-pass 80 Hz"]
    assert _filters(set_protocol, SUB) == [MONO_SUM, "low-pass 80 Hz", "low-pass 80 Hz"]


def test_a_stored_speaker_holds_a_list_of_channels_or_one_channel_as_2_11_stored_it() -> None:
    """A speaker holds the channels its record lists, and a string of 2.11 as a list of one."""
    speakers = multi_channel.stored_speakers(
        {
            "speaker_1_client_id": CENTER,
            "speaker_1_channel": "front_center",
            "speaker_2_client_id": LEFT,
            "speaker_2_channel": ["front_left", "front_right"],
            "speaker_3_client_id": SUB,
            "speaker_3_channel": ["lfe"],
        }
    )

    assert [speaker.channels for speaker in speakers] == [
        (SpeakerChannel.FRONT_CENTER,),
        (SpeakerChannel.FRONT_LEFT, SpeakerChannel.FRONT_RIGHT),
        (SpeakerChannel.LFE,),
    ]


@pytest.mark.parametrize(
    ("speaker_channels", "layout"),
    [
        pytest.param(
            [LEFT_AND_RIGHT, (SpeakerChannel.LFE,)],
            ChannelLayout.LAYOUT_2_1,
            id="a stereo speaker and a subwoofer",
        ),
        pytest.param(
            [(SpeakerChannel.FRONT_CENTER,), (SpeakerChannel.LFE,)],
            ChannelLayout.LAYOUT_1_1,
            id="a center speaker and a subwoofer",
        ),
        pytest.param([LEFT_AND_RIGHT], None, id="a stereo speaker alone"),
        pytest.param(
            [LEFT_AND_RIGHT, (SpeakerChannel.FRONT_RIGHT,), (SpeakerChannel.LFE,)],
            None,
            id="a channel twice",
        ),
    ],
)
def test_the_layout_of_a_set_is_every_channel_of_its_speakers_once(
    speaker_channels: list[tuple[SpeakerChannel, ...]], layout: ChannelLayout | None
) -> None:
    """The layout of at least two speakers is each channel of all of them, every one once."""
    assert multi_channel.layout_of(speaker_channels) == layout


@pytest.mark.parametrize(
    ("record", "reports", "speakers"),
    [
        pytest.param(
            [],
            {"right": _reported("front_right"), "left": _reported("front_left")},
            {"left": FL, "right": FR},
            id="a stereo pair, in the order of the layout",
        ),
        pytest.param(
            [],
            {
                "sub": _reported("lfe"),
                "right": _reported("front_right"),
                "left": _reported("front_left"),
            },
            {"left": FL, "right": FR, "sub": LFE},
            id="a 2.1 of three speakers",
        ),
        pytest.param(
            [],
            {"sub": _reported("lfe"), "main": _reported("front_left", "front_right")},
            {"main": LEFT_AND_RIGHT, "sub": LFE},
            id="a 2.1 of a speaker on left and right with a subwoofer",
        ),
        pytest.param(
            [],
            {"sub": _reported("lfe"), "center": _reported("front_center")},
            {"center": FC, "sub": LFE},
            id="a 1.1",
        ),
        pytest.param(
            _held(left=FL, right=FR),
            {"sub": _reported("lfe")},
            {"left": FL, "right": FR, "sub": LFE},
            id="a subwoofer next to the pair of the record, which reports nothing",
        ),
        pytest.param(
            _held(left=FL, right=FR),
            {
                "sub": _reported("lfe"),
                "left": _reported("front_left"),
                "right": _reported("front_right"),
            },
            {"left": FL, "right": FR, "sub": LFE},
            id="a subwoofer next to the pair of the record, which reports the record",
        ),
        pytest.param(
            _held(right=FR, left=FL),
            {"left": _reported("front_right"), "sub": _reported("lfe")},
            {"right": FR, "left": FL, "sub": LFE},
            id="a speaker of the record keeps its channels, whatever it reports",
        ),
        pytest.param(
            _held(left=FL, right=FR),
            {"left": _reported("front_left"), "right": _reported("front_right")},
            {"left": FL, "right": FR},
            id="the record alone",
        ),
        pytest.param([], {}, None, id="nothing"),
        pytest.param([], {"left": _reported("front_left")}, None, id="one speaker"),
        pytest.param(
            [],
            {"left": _reported("front_left"), "right": _reported("front_left")},
            None,
            id="one channel twice",
        ),
        pytest.param(
            [],
            {"left": _reported("front_left"), "sub": _reported("lfe")},
            None,
            id="a left speaker and a subwoofer without the right one",
        ),
        pytest.param(
            [],
            {"left": _reported("front_left"), "right": _reported("front_wide_right")},
            None,
            id="a channel of a newer spec",
        ),
        pytest.param(
            [],
            {"main": _reported("front_left", "front_right"), "right": _reported("front_right")},
            None,
            id="a speaker on left and right next to a right one",
        ),
        pytest.param(
            _held(left=FL, right=FR),
            {"den": _reported("side_left")},
            None,
            id="one surround speaker next to the pair of the record",
        ),
        pytest.param(
            _held(left=FL, right=FR),
            {"sub": _reported("lfe"), "den": _reported("lfe")},
            None,
            id="two subwoofers next to the pair of the record",
        ),
        pytest.param(
            _held(left=FL, right=FR),
            {"den": _reported("front_left")},
            None,
            id="a channel the record holds already",
        ),
        pytest.param(
            _held(center=FC, sub=LFE),
            {"left": _reported("front_left")},
            None,
            id="a left speaker next to the 1.1 of the record",
        ),
    ],
)
def test_a_reported_group_is_read_as_a_whole(
    record: list[SetSpeaker],
    reports: dict[str, MultichannelGroup],
    speakers: dict[str, tuple[SpeakerChannel, ...]] | None,
) -> None:
    """
    The speakers of a record and the other speakers that report its group make up the set.

    The speakers of the record come first, the other ones after them in the order of the layout,
    and there is no set when all of them together make up no layout.
    """
    read = multi_channel.read_reported_set(record, reports)

    assert read == speakers
    assert read is None or list(read) == list(cast("dict[str, Any]", speakers))


@pytest.mark.parametrize(
    ("reported", "agrees"),
    [
        pytest.param(_reported("front_left", "front_right"), True, id="the same group"),
        pytest.param(
            _reported("front_left", "front_right", name="Lounge"), True, id="another name"
        ),
        pytest.param(_reported("front_left", "front_right", name=None), True, id="no name"),
        pytest.param(None, False, id="no group"),
        pytest.param(
            _reported("front_left", "front_right", group_id="H" * 43), False, id="another group"
        ),
        pytest.param(_reported("front_left"), False, id="one of its channels"),
        pytest.param(_reported("front_right", "front_left"), False, id="its channels swapped"),
        pytest.param(_reported("front_left", "front_right", "lfe"), False, id="a channel more"),
    ],
)
def test_a_report_agrees_with_the_group_of_a_set_whatever_its_name(
    reported: MultichannelGroup | None, agrees: bool
) -> None:
    """A speaker reports the group of its set when the id and its channels in order are the same."""
    group = _reported("front_left", "front_right")

    assert multi_channel.report_agrees(reported, group, ChannelLayout.STEREO) is agrees


@pytest.mark.parametrize(
    ("center_channel", "formats", "layout", "stored", "channel", "filters"),
    [
        pytest.param(
            SpeakerChannel.FRONT_CENTER,
            None,
            ChannelLayout.LAYOUT_2_1,
            ["front_left", "front_right"],
            None,
            ["high-pass 80 Hz", "high-pass 80 Hz"],
            id="center on a two-channel speaker",
        ),
        pytest.param(
            [SpeakerChannel.FRONT_LEFT, SpeakerChannel.FRONT_RIGHT],
            None,
            ChannelLayout.LAYOUT_2_1,
            ["front_left", "front_right"],
            None,
            ["high-pass 80 Hz", "high-pass 80 Hz"],
            id="left and right asked for",
        ),
        pytest.param(
            SpeakerChannel.FRONT_CENTER,
            [MONO_FORMAT],
            ChannelLayout.LAYOUT_1_1,
            ["front_center"],
            SpeakerChannel.FRONT_CENTER,
            [MONO_SUM, "high-pass 80 Hz", "high-pass 80 Hz"],
            id="center on a one-channel speaker",
        ),
    ],
)
async def test_a_speaker_with_a_subwoofer_plays_left_and_right_when_it_takes_two_channels(
    mass: MusicAssistant,
    center_channel: SpeakerChannel | list[SpeakerChannel],
    formats: list[SupportedAudioFormat] | None,
    layout: ChannelLayout,
    stored: list[str],
    channel: SpeakerChannel | None,
    filters: list[str],
) -> None:
    """
    One speaker with a subwoofer plays front left and right when it takes two-channel audio.

    It gets the stereo signal as it is, high-passed for the subwoofer, and holds both channels
    in the group stored on it. A speaker that takes one channel plays the mono sum on center.
    """
    sendspin = _sendspin(mass)
    center = await _add_speaker(
        sendspin, CENTER, "Kitchen center", stores_group=True, formats=formats
    )
    await _add_speaker(sendspin, SUB, "Kitchen sub")

    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {
            _player_id(sendspin, CENTER): center_channel,
            _player_id(sendspin, SUB): SpeakerChannel.LFE,
        },
    )

    set_protocol = _set_of(sendspin, player)
    await _wait_for(lambda: {CENTER, SUB} <= _group_client_ids(set_protocol))
    assert player.channel_layout == layout
    values = (mass.config.get_protocol_record(set_protocol.protocol_id) or {})["values"]
    assert (values["speaker_1_channel"], values["speaker_2_channel"]) == (stored, ["lfe"])
    assert _plays(sendspin, CENTER) == (set_protocol.protocol_id, channel, True)
    assert _filters(set_protocol, CENTER) == filters
    assert center.group_commands[-1] == MultichannelGroup(
        id=multi_channel.group_id_of(set_protocol.protocol_id),
        name="Kitchen",
        speakers=[MultichannelSpeaker(channel=value) for value in stored],
    )


@pytest.mark.parametrize(
    ("request_kind", "translation_key"),
    [
        ("a list other than left and right", "multi_channel_speaker_channels"),
        ("left and right on a one-channel speaker", "multi_channel_speaker_one_channel"),
        # the players controller refuses it before the provider gets it
        ("a channel twice", "invalid_data"),
        ("one speaker on left and right alone", "multi_channel_no_layout"),
        # one channel twice in the list of one speaker is the provider's to refuse
        ("a channel twice on one speaker", "multi_channel_no_layout"),
    ],
)
async def test_channels_a_speaker_can_not_hold_are_refused(
    mass: MusicAssistant, request_kind: str, translation_key: str
) -> None:
    """A speaker holds one channel, or left and right when it takes two-channel audio."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left")
    await _add_speaker(sendspin, RIGHT, "Kitchen right")
    await _add_speaker(sendspin, CENTER, "Kitchen center", formats=[MONO_FORMAT])
    await _add_speaker(sendspin, SUB, "Kitchen sub")
    pair = [SpeakerChannel.FRONT_LEFT, SpeakerChannel.FRONT_RIGHT]
    requests: dict[str, dict[str, SpeakerChannel | list[SpeakerChannel]]] = {
        "a list other than left and right": {
            LEFT: [SpeakerChannel.FRONT_LEFT, SpeakerChannel.LFE],
            RIGHT: SpeakerChannel.FRONT_RIGHT,
        },
        "left and right on a one-channel speaker": {CENTER: pair, SUB: SpeakerChannel.LFE},
        "a channel twice": {
            LEFT: pair,
            RIGHT: SpeakerChannel.FRONT_RIGHT,
            SUB: SpeakerChannel.LFE,
        },
        "one speaker on left and right alone": {LEFT: pair},
        "a channel twice on one speaker": {
            LEFT: [SpeakerChannel.FRONT_LEFT, SpeakerChannel.FRONT_LEFT],
            RIGHT: SpeakerChannel.FRONT_RIGHT,
        },
    }
    members = requests[request_kind]

    with pytest.raises(InvalidDataError) as refusal:
        await mass.players.create_multi_channel_player(
            "sendspin",
            "Kitchen",
            {_player_id(sendspin, client_id): channel for client_id, channel in members.items()},
        )

    assert refusal.value.translation_key == translation_key
    for client_id in members:
        assert sendspin.multi_channel_player_of(client_id) is None
        assert _player_id(sendspin, client_id)


async def test_the_subwoofer_of_a_stereo_speaker_stays_in_its_set(mass: MusicAssistant) -> None:
    """A stereo speaker alone makes up no set, so its subwoofer can not be removed from it."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, CENTER, "Kitchen center")
    await _add_speaker(sendspin, SUB, "Kitchen sub")
    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {
            _player_id(sendspin, CENTER): [SpeakerChannel.FRONT_LEFT, SpeakerChannel.FRONT_RIGHT],
            _player_id(sendspin, SUB): SpeakerChannel.LFE,
        },
    )
    set_id = _set_of(sendspin, player).protocol_id
    stored = dict((mass.config.get_protocol_record(set_id) or {})["values"])

    with pytest.raises(InvalidDataError) as refusal:
        await mass.players.remove_multi_channel_speaker(player.player_id, 2)

    assert refusal.value.translation_key == "multi_channel_last_speakers"
    assert (mass.config.get_protocol_record(set_id) or {})["values"] == stored
    assert player.channel_layout == ChannelLayout.LAYOUT_2_1
    assert sendspin.multi_channel_player_of(SUB) == set_id


async def test_a_stored_1_1_set_plays_mono_until_its_speaker_is_set_to_left_and_right(
    mass: MusicAssistant,
) -> None:
    """
    A 1.1 set stored by 2.11 keeps playing the mono sum on its two-channel speaker.

    Its channel setting offers left and right together, which makes it a 2.1 set; the
    subwoofer then swaps with the channels of the speaker as one choice.
    """
    set_protocol, center = await _load_stored_set(
        mass, {CENTER: "front_center", SUB: "lfe"}, stores_group=True
    )
    sendspin = _sendspin(mass)
    set_id = set_protocol.protocol_id
    player = set_protocol.player
    assert player is not None
    assert (player.channel_layout, _plays(sendspin, CENTER)) == (
        ChannelLayout.LAYOUT_1_1,
        (set_id, SpeakerChannel.FRONT_CENTER, True),
    )
    assert _filters(set_protocol, CENTER) == [MONO_SUM, "high-pass 80 Hz", "high-pass 80 Hz"]
    assert await _channel_options(mass, player) == [
        ["front_left||front_right", "front_center", "lfe"],
        ["front_center", "lfe"],
    ]

    await mass.config.save_player_config(
        player.player_id, {"speaker_1_channel_setting": "front_left||front_right"}
    )

    values = (mass.config.get_protocol_record(set_id) or {})["values"]
    assert (values["speaker_1_channel"], values["speaker_2_channel"]) == (
        ["front_left", "front_right"],
        "lfe",
    )
    assert (player.channel_layout, _plays(sendspin, CENTER)) == (
        ChannelLayout.LAYOUT_2_1,
        (set_id, None, True),
    )
    assert _filters(set_protocol, CENTER) == ["high-pass 80 Hz", "high-pass 80 Hz"]
    assert center.group_commands[-1] == MultichannelGroup(
        id=multi_channel.group_id_of(set_id),
        name="Kitchen",
        speakers=[
            MultichannelSpeaker(channel="front_left"),
            MultichannelSpeaker(channel="front_right"),
        ],
    )
    assert await _channel_options(mass, player) == [
        ["front_left||front_right", "front_center", "lfe"],
        ["front_left||front_right", "lfe"],
    ]

    await mass.config.save_player_config(
        player.player_id, {"speaker_2_channel_setting": "front_left||front_right"}
    )

    assert [_plays(sendspin, client_id)[1] for client_id in (CENTER, SUB)] == [
        SpeakerChannel.LFE,
        None,
    ]

    await mass.config.save_player_config(
        player.player_id, {"speaker_1_channel_setting": "front_left||front_right"}
    )
    await mass.config.save_player_config(
        player.player_id, {"speaker_1_channel_setting": "front_center"}
    )

    assert (player.channel_layout, _plays(sendspin, CENTER)) == (
        ChannelLayout.LAYOUT_1_1,
        (set_id, SpeakerChannel.FRONT_CENTER, True),
    )


@pytest.mark.parametrize(
    ("formats", "requested", "center_format"),
    [
        pytest.param(
            MONO_FIRST,
            None,
            SendspinAudioFormat(sample_rate=96000, bit_depth=24, channels=1),
            id="one channel listed first",
        ),
        pytest.param(
            STEREO_FIRST,
            MONO_FIRST[0],
            SendspinAudioFormat(sample_rate=96000, bit_depth=24, channels=2),
            id="one channel asked for",
        ),
    ],
)
async def test_a_speaker_on_left_and_right_is_streamed_in_two_channels(
    mass: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    formats: list[SupportedAudioFormat],
    requested: SupportedAudioFormat | None,
    center_format: SendspinAudioFormat,
) -> None:
    """
    A speaker on left and right is streamed in a two-channel format at every sample rate.

    Also a speaker that lists or asks for a one-channel format first; back on center it is
    streamed as any speaker on one channel.
    """
    monkeypatch.setattr(SendspinPlayer, "_requested_format", lambda _player, _role: requested)
    stereo_48k = (SendspinAudioFormat(sample_rate=48000, bit_depth=16, channels=2), AudioCodec.FLAC)
    stereo_96k = (SendspinAudioFormat(sample_rate=96000, bit_depth=24, channels=2), AudioCodec.FLAC)
    sendspin = _sendspin(mass)
    center = await _add_speaker(sendspin, CENTER, "Kitchen center", formats=formats)
    await _add_speaker(sendspin, SUB, "Kitchen sub")
    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {
            _player_id(sendspin, CENTER): SpeakerChannel.FRONT_CENTER,
            _player_id(sendspin, SUB): SpeakerChannel.LFE,
        },
    )
    set_protocol = _set_of(sendspin, player)
    await _wait_for(lambda: {CENTER, SUB} <= _group_client_ids(set_protocol))

    assert player.channel_layout == ChannelLayout.LAYOUT_2_1
    assert center.preferred_formats[-1] == stereo_48k

    await set_protocol.follow_session_sample_rate(_track(48000))
    assert center.preferred_formats[-1] == stereo_48k
    await set_protocol.follow_session_sample_rate(_track(96000))
    assert center.preferred_formats[-1] == stereo_96k
    assert await set_protocol.get_speaker_session_format(CENTER, _track(48000)) == stereo_48k

    _go_away(sendspin, CENTER)
    center.preferred_formats.clear()
    _come_back(sendspin, CENTER)
    await _wait_for(lambda: bool(center.preferred_formats))
    assert center.preferred_formats[-1] == stereo_96k

    await mass.config.save_player_config(
        player.player_id, {"speaker_1_channel_setting": "front_center"}
    )
    assert center.preferred_formats[-1] == (center_format, AudioCodec.FLAC)

    await mass.config.save_player_config(
        player.player_id, {"speaker_1_channel_setting": "front_left||front_right"}
    )
    assert center.preferred_formats[-1] == stereo_96k


async def test_a_speaker_on_left_and_right_that_lists_two_channels_first_plays_its_own_format(
    mass: MusicAssistant,
) -> None:
    """A speaker on left and right plays its own format when it has two channels."""
    sendspin = _sendspin(mass)
    center = await _add_speaker(sendspin, CENTER, "Kitchen center", formats=STEREO_FIRST)
    await _add_speaker(sendspin, SUB, "Kitchen sub")
    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {
            _player_id(sendspin, CENTER): SpeakerChannel.FRONT_CENTER,
            _player_id(sendspin, SUB): SpeakerChannel.LFE,
        },
    )
    set_protocol = _set_of(sendspin, player)
    await _wait_for(lambda: {CENTER, SUB} <= _group_client_ids(set_protocol))

    assert player.channel_layout == ChannelLayout.LAYOUT_2_1
    assert center.preferred_formats[-1] == (None, None)
    await set_protocol.follow_session_sample_rate(_track(48000))
    assert center.preferred_formats[-1] == (None, None)


async def test_a_speaker_on_left_and_right_falls_back_to_the_codec_of_its_first_stereo_format(
    mass: MusicAssistant,
) -> None:
    """
    A speaker on left and right is streamed in the codec of its first two-channel format.

    That is when the codec it is streamed in otherwise has no two-channel format.
    """
    sendspin = _sendspin(mass)
    center = await _add_speaker(
        sendspin,
        CENTER,
        "Kitchen center",
        formats=[
            MONO_FIRST[0],
            MONO_FIRST[2],
            SupportedAudioFormat(
                codec=AudioCodec.OPUS, channels=2, sample_rate=48000, bit_depth=16
            ),
            SupportedAudioFormat(codec=AudioCodec.PCM, channels=2, sample_rate=96000, bit_depth=24),
        ],
    )
    await _add_speaker(sendspin, SUB, "Kitchen sub")
    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {
            _player_id(sendspin, CENTER): SpeakerChannel.FRONT_CENTER,
            _player_id(sendspin, SUB): SpeakerChannel.LFE,
        },
    )
    set_protocol = _set_of(sendspin, player)
    await _wait_for(lambda: {CENTER, SUB} <= _group_client_ids(set_protocol))
    opus = (SendspinAudioFormat(sample_rate=48000, bit_depth=16, channels=2), AudioCodec.OPUS)

    assert player.channel_layout == ChannelLayout.LAYOUT_2_1
    assert center.preferred_formats[-1] == opus
    assert await set_protocol.get_speaker_session_format(CENTER, _track(96000)) == opus


async def test_a_one_channel_speaker_is_not_offered_left_and_right(mass: MusicAssistant) -> None:
    """The channel setting of a speaker that takes one channel only has no left and right."""
    sendspin = _sendspin(mass)
    player = await _compose_with_subwoofer(mass, sendspin, center=True)

    assert await _channel_options(mass, player) == [
        ["front_center", "lfe"],
        ["front_center", "lfe"],
    ]
    with pytest.raises(InvalidConfigValueError, match="speaker_1_channel_setting"):
        await mass.config.save_player_config(
            player.player_id, {"speaker_1_channel_setting": "front_left||front_right"}
        )
    assert player.channel_layout == ChannelLayout.LAYOUT_1_1


@pytest.mark.parametrize(
    "channels",
    [
        pytest.param({LEFT: SpeakerChannel.FRONT_LEFT, SUB: SpeakerChannel.LFE}, id="no right"),
        pytest.param({SUB: SpeakerChannel.LFE}, id="a subwoofer alone"),
        pytest.param({CENTER: SpeakerChannel.FRONT_CENTER}, id="a center speaker alone"),
        pytest.param(
            {
                LEFT: SpeakerChannel.FRONT_LEFT,
                RIGHT: SpeakerChannel.FRONT_RIGHT,
                CENTER: SpeakerChannel.SIDE_LEFT,
                SUB: SpeakerChannel.LFE,
            },
            id="one surround speaker with a pair",
        ),
        pytest.param(
            {
                LEFT: SpeakerChannel.FRONT_LEFT,
                RIGHT: SpeakerChannel.FRONT_RIGHT,
                CENTER: SpeakerChannel.LFE,
                SUB: SpeakerChannel.LFE,
            },
            id="two subwoofers",
        ),
    ],
)
async def test_speakers_with_a_subwoofer_that_make_no_layout_are_left_as_they_are(
    mass: MusicAssistant, channels: dict[str, SpeakerChannel]
) -> None:
    """A request whose channels make up no layout with a subwoofer changes nothing."""
    sendspin = _sendspin(mass)
    for client_id in channels:
        await _add_speaker(sendspin, client_id, client_id)

    with pytest.raises(InvalidDataError):
        await mass.players.create_multi_channel_player(
            "sendspin",
            "Kitchen",
            {_player_id(sendspin, client_id): channel for client_id, channel in channels.items()},
        )

    assert all(sendspin.get_protocol(client_id) is not None for client_id in channels)
    assert not [
        protocol_id
        for protocol_id in mass.config.get_protocol_ids_of_provider(sendspin.instance_id)
        if protocol_id.startswith(MULTI_CHANNEL_ID_PREFIX)
    ]


@pytest.mark.parametrize(
    ("away", "outputs", "state_key"),
    [
        pytest.param(
            SUB,
            {
                LEFT: (SpeakerChannel.FRONT_LEFT, False, [PAN_LEFT]),
                RIGHT: (SpeakerChannel.FRONT_RIGHT, False, [PAN_RIGHT]),
            },
            "subwoofer_offline",
            id="the subwoofer",
        ),
        pytest.param(
            RIGHT,
            {
                LEFT: (None, True, ["high-pass 80 Hz", "high-pass 80 Hz"]),
                SUB: (SpeakerChannel.LFE, True, [MONO_SUM, "low-pass 80 Hz", "low-pass 80 Hz"]),
            },
            "speaker_offline",
            id="a main speaker",
        ),
    ],
)
async def test_a_set_with_a_subwoofer_plays_on_while_a_speaker_is_away(
    mass: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    away: str,
    outputs: dict[str, tuple[SpeakerChannel | None, bool, list[str]]],
    state_key: str,
) -> None:
    """
    Without its subwoofer a set plays the full range, without a main speaker every channel.

    The other main speaker plays every channel and still leaves the bass to the subwoofer.
    The set stays available, says what plays while the speaker is offline, and starts the
    stream again as the speaker goes and as it comes back.
    """
    sendspin = _sendspin(mass)
    player = await _compose_with_subwoofer(mass, sendspin)
    restart = AsyncMock()
    monkeypatch.setattr(mass.players, "on_player_dsp_change", restart)
    set_protocol = _set_of(sendspin, player)
    set_id = set_protocol.protocol_id

    _go_away(sendspin, away)

    for client_id, (channel, with_subwoofer, filters) in outputs.items():
        assert _plays(sendspin, client_id) == (set_id, channel, with_subwoofer)
        assert _filters(set_protocol, client_id) == filters
    entries = {entry.key: entry for entry in await set_protocol.get_config_entries()}
    number = 3 if away == SUB else 2
    assert entries[f"speaker_{number}_state"].translation_key == state_key
    assert mass.players.get_player(player.player_id).available  # type: ignore[union-attr]
    await _wait_for(lambda: restart.await_count == 1)

    _come_back(sendspin, away)

    await _wait_for(lambda: _plays(sendspin, LEFT) == (set_id, SpeakerChannel.FRONT_LEFT, True))
    assert _filters(set_protocol, LEFT) == [PAN_LEFT, "high-pass 80 Hz", "high-pass 80 Hz"]
    await _wait_for(lambda: restart.await_count == 2)


@pytest.mark.parametrize("center", [False, True], ids=["2.1", "1.1"])
async def test_a_set_whose_main_speakers_are_away_is_unavailable(
    mass: MusicAssistant, center: bool
) -> None:
    """A set is unavailable while none of its main speakers is connected, its subwoofer alone."""
    sendspin = _sendspin(mass)
    player = await _compose_with_subwoofer(mass, sendspin, center=center)

    for client_id in [CENTER] if center else [LEFT, RIGHT]:
        _go_away(sendspin, client_id)

    await _wait_for(
        lambda: not mass.players.get_player(player.player_id).available  # type: ignore[union-attr]
    )
    entries = {entry.key: entry for entry in await _set_of(sendspin, player).get_config_entries()}
    assert entries["speaker_1_state"].translation_key == (
        "only_speaker_offline" if center else "speaker_offline"
    )


@pytest.mark.parametrize(
    ("center", "away", "stops"),
    [
        pytest.param(False, [LEFT, RIGHT], True, id="both main speakers of a 2.1 set"),
        pytest.param(True, [CENTER], True, id="the speaker of a 1.1 set"),
        pytest.param(False, [RIGHT], False, id="one main speaker"),
        pytest.param(False, [SUB], False, id="the subwoofer"),
    ],
)
async def test_a_playing_set_stops_once_none_of_its_main_speakers_is_left(
    mass: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    center: bool,
    away: list[str],
    stops: bool,
) -> None:
    """
    A playing set whose main speakers are all away stops, so its subwoofer is not left alone.

    It stays unavailable until a main speaker is back. A set with a main speaker left plays on.
    """
    sendspin = _sendspin(mass)
    player = await _compose_with_subwoofer(mass, sendspin, center=center)
    set_protocol = _set_of(sendspin, player)
    stop = AsyncMock(side_effect=set_protocol.stop)
    monkeypatch.setattr(set_protocol, "stop", stop)
    set_protocol._attr_playback_state = PlaybackState.PLAYING
    set_protocol.update_state()

    for client_id in away:
        _go_away(sendspin, client_id)

    state = mass.players.get_player(player.player_id)
    assert state is not None
    if stops:
        await _wait_for(lambda: state.playback_state == PlaybackState.IDLE)
        stop.assert_awaited_once()
        assert not state.available
    else:
        await asyncio.sleep(0.2)
        stop.assert_not_awaited()
        assert (state.playback_state, state.available) == (PlaybackState.PLAYING, True)


@pytest.mark.parametrize(
    "follows",
    [
        pytest.param(True, id="in the group of another player"),
        pytest.param(False, id="in its own group"),
    ],
)
async def test_a_subwoofer_leaves_the_group_while_no_main_speaker_is_connected(
    mass: MusicAssistant, follows: bool
) -> None:
    """
    The subwoofer of a set whose main speakers are all away leaves the group it plays in.

    So it does not play the bass alone for a player the set follows, which plays on. The set
    stays a member, a new playback session does not bring the subwoofer back, and it is back
    with the first main speaker.
    """
    sendspin = _sendspin(mass)
    player = await _compose_with_subwoofer(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    den = None
    if follows:
        await _add_speaker(sendspin, DEN, "Den")
        den = sendspin.get_protocol(DEN)
        assert den is not None
        await mass.players.cmd_set_members(
            _player_id(sendspin, DEN), player_ids_to_add=[player.player_id]
        )
        await _wait_for(lambda: {DEN, LEFT, RIGHT, SUB} <= _group_client_ids(set_protocol))

    for client_id in (LEFT, RIGHT):
        _go_away(sendspin, client_id)

    await _wait_for(lambda: SUB not in _group_client_ids(set_protocol))
    await set_protocol.take_speakers(rejoin=True)
    assert SUB not in _group_client_ids(set_protocol)
    if den is not None:
        assert den.group_members == [DEN, set_protocol.protocol_id]

    _come_back(sendspin, LEFT)

    await _wait_for(lambda: SUB in _group_client_ids(set_protocol))
    assert set_protocol.speaker_channel(SUB) == SpeakerChannel.LFE
    if den is not None:
        assert DEN in _group_client_ids(set_protocol)


@pytest.mark.parametrize(
    "center",
    [
        pytest.param(False, id="both main speakers of a 2.1 set"),
        pytest.param(True, id="the speaker of a 1.1 set"),
    ],
)
async def test_a_subwoofer_leaves_the_group_while_the_main_speakers_play_elsewhere(
    mass: MusicAssistant, center: bool
) -> None:
    """
    The subwoofer leaves the group while every main speaker is connected but out of it.

    A main speaker that plays its own input stays connected, so the set stays available. A
    playback session that starts meanwhile takes no subwoofer alone, and the subwoofer is back
    with the first main speaker a session takes back.
    """
    sendspin = _sendspin(mass)
    player = await _compose_with_subwoofer(mass, sendspin, center=center)
    set_protocol = _set_of(sendspin, player)
    main_ids = [CENTER] if center else [LEFT, RIGHT]
    main_clients = [sendspin.server_api.get_client(client_id) for client_id in main_ids]

    for client in main_clients:
        assert client is not None
        # it plays its line-in
        await client.handle_availability_change(False)

    await _wait_for(lambda: SUB not in _group_client_ids(set_protocol))
    state = mass.players.get_player(player.player_id)
    assert state is not None
    assert state.available
    await set_protocol.take_speakers(rejoin=True)
    assert SUB not in _group_client_ids(set_protocol)

    assert main_clients[0] is not None
    await main_clients[0].handle_availability_change(True)
    await set_protocol.take_speakers(rejoin=True)

    assert {main_ids[0], SUB} <= _group_client_ids(set_protocol)
    assert set_protocol.speaker_channel(SUB) == SpeakerChannel.LFE


async def test_a_main_speaker_that_comes_back_by_itself_brings_the_subwoofer_back(
    mass: MusicAssistant,
) -> None:
    """
    A main speaker that moves back into the group by itself plays with its set again.

    It left to play its own input, and its switch moves it back into the group the set shares
    with another player: the subwoofer that was set aside is back with it, and the speaker
    stays through a change of group.
    """
    sendspin = _sendspin(mass)
    player = await _compose_with_subwoofer(mass, sendspin, center=True)
    set_protocol = _set_of(sendspin, player)
    await _add_speaker(sendspin, DEN, "Den")
    await mass.players.cmd_set_members(
        _player_id(sendspin, DEN), player_ids_to_add=[player.player_id]
    )
    await _wait_for(lambda: {DEN, CENTER, SUB} <= _group_client_ids(set_protocol))
    center = sendspin.server_api.get_client(CENTER)
    assert center is not None
    # it plays its line-in
    await center.handle_availability_change(False)
    await _wait_for(lambda: SUB not in _group_client_ids(set_protocol))
    await center.handle_availability_change(True)

    await center.handle_switch_command()

    await _wait_for(lambda: {CENTER, SUB} <= _group_client_ids(set_protocol))
    assert set_protocol.speaker_channel(SUB) == SpeakerChannel.LFE
    # as when the set joins or leaves a group
    await set_protocol.take_speakers()
    assert {CENTER, SUB} <= _group_client_ids(set_protocol)


async def test_a_speaker_comes_back_by_itself_to_a_set_whose_group_holds_no_other_player(
    mass: MusicAssistant,
) -> None:
    """
    A speaker's switch moves it back into the group of its set while no other speaker is there.

    Both speakers of a stereo pair left to play their own input, so the group of the set holds
    only the set itself.
    """
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    left_client = sendspin.server_api.get_client(LEFT)
    right_client = sendspin.server_api.get_client(RIGHT)
    assert left_client is not None
    assert right_client is not None
    for client in (left_client, right_client):
        # it plays its line-in
        await client.handle_availability_change(False)
    await _wait_for(lambda: {LEFT, RIGHT} <= set_protocol._left)
    assert _group_client_ids(set_protocol) == {set_protocol.protocol_id}
    await left_client.handle_availability_change(True)

    await left_client.handle_switch_command()

    await _wait_for(lambda: LEFT not in set_protocol._left)
    # it plays every channel while the other speaker is away
    assert _plays(sendspin, LEFT) == (set_protocol.protocol_id, None, False)
    # as when the set joins or leaves a group
    await set_protocol.take_speakers()
    assert _group_client_ids(set_protocol) == {set_protocol.protocol_id, LEFT}


async def test_a_subwoofer_that_was_set_aside_does_not_come_back_alone(
    mass: MusicAssistant,
) -> None:
    """
    A subwoofer that was set aside leaves again when it moves back into the group by itself.

    Its switch offers the group the set shares with another player, which plays on while the
    main speaker of the set plays its own input.
    """
    sendspin = _sendspin(mass)
    player = await _compose_with_subwoofer(mass, sendspin, center=True)
    set_protocol = _set_of(sendspin, player)
    await _add_speaker(sendspin, DEN, "Den")
    await mass.players.cmd_set_members(
        _player_id(sendspin, DEN), player_ids_to_add=[player.player_id]
    )
    await _wait_for(lambda: {DEN, CENTER, SUB} <= _group_client_ids(set_protocol))
    center = sendspin.server_api.get_client(CENTER)
    subwoofer = sendspin.server_api.get_client(SUB)
    assert center is not None
    assert subwoofer is not None
    # it plays its line-in
    await center.handle_availability_change(False)
    await _wait_for(lambda: SUB not in _group_client_ids(set_protocol))
    set_protocol.api.group._set_playback_state(PlaybackStateType.PLAYING)

    await subwoofer.handle_switch_command()

    assert SUB in _group_client_ids(set_protocol)
    await _wait_for(lambda: SUB not in _group_client_ids(set_protocol))


async def test_a_subwoofer_that_left_by_itself_is_back_at_the_next_playback(
    mass: MusicAssistant,
) -> None:
    """
    A new playback session takes back a subwoofer that left by itself, whatever its number.

    The subwoofer is the first speaker of the set here, so it is looked at before the main
    speakers that it can not play without.
    """
    sendspin = _sendspin(mass)
    channels = {
        SUB: SpeakerChannel.LFE,
        LEFT: SpeakerChannel.FRONT_LEFT,
        RIGHT: SpeakerChannel.FRONT_RIGHT,
    }
    for client_id in channels:
        await _add_speaker(sendspin, client_id, client_id.replace("speaker-", "Kitchen "))
    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {_player_id(sendspin, client_id): channel for client_id, channel in channels.items()},
    )
    set_protocol = _set_of(sendspin, player)
    await _wait_for(lambda: set(channels) <= _group_client_ids(set_protocol))
    clients = [sendspin.server_api.get_client(client_id) for client_id in channels]
    for client in clients:
        assert client is not None
        await client.handle_availability_change(False)
    await _wait_for(lambda: not set(channels) & _group_client_ids(set_protocol))
    await asyncio.sleep(0.2)
    for client in clients:
        assert client is not None
        await client.handle_availability_change(True)

    await set_protocol.take_speakers(rejoin=True)

    assert set(channels) <= _group_client_ids(set_protocol)


@pytest.mark.parametrize(
    ("client_id", "channel"),
    [
        pytest.param(SUB, SpeakerChannel.LFE, id="the subwoofer"),
        pytest.param(LEFT, SpeakerChannel.FRONT_LEFT, id="a main speaker"),
    ],
)
async def test_a_speaker_that_joins_its_set_plays_its_channel_from_the_start(
    mass: MusicAssistant, client_id: str, channel: SpeakerChannel
) -> None:
    """
    A speaker that comes back to its set plays with the settings of the set from the start.

    The session plans a joining speaker as soon as the group lists it, before the speaker
    names that group; a subwoofer planned as a speaker of its own would play the full range
    until the stream starts again.
    """
    sendspin = _sendspin(mass)
    player = await _compose_with_subwoofer(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    planned: list[tuple[str, SpeakerChannel | None, bool]] = []

    def _plan_the_joiner(_group: Any, event: Any) -> None:
        if isinstance(event, GroupMemberAddedEvent) and event.client_id == client_id:
            planned.append(_plays(sendspin, client_id))

    client = sendspin.server_api.get_client(client_id)
    assert client is not None
    unsubscribe = set_protocol.api.group.add_event_listener(_plan_the_joiner)
    try:
        _go_away(sendspin, client_id)
        # a speaker that says goodbye leaves for a group of its own, as the server lets it
        await client.ungroup()
        await asyncio.sleep(0.2)
        _come_back(sendspin, client_id)
        await _wait_for(lambda: bool(planned))
    finally:
        unsubscribe()

    assert planned == [(set_protocol.protocol_id, channel, True)]


async def test_a_set_with_a_subwoofer_has_the_settings_of_its_crossover(
    mass: MusicAssistant,
) -> None:
    """
    A set with a subwoofer has the settings of how it splits the bass, above its speakers.

    Each speaker can take the channel of the subwoofer.
    """
    sendspin = _sendspin(mass)
    player = await _compose_with_subwoofer(mass, sendspin)

    config = await mass.config.get_player_config(player.player_id)

    keys = [key for key in config.values if key in CROSSOVER_KEYS or key.startswith("speaker_")]
    assert keys[:5] == [*CROSSOVER_KEYS, "speaker_1_state"]
    assert [(config.values[key].type, config.values[key].value) for key in CROSSOVER_KEYS] == [
        (ConfigEntryType.BOOLEAN, False),
        (ConfigEntryType.BOOLEAN, True),
        (ConfigEntryType.INTEGER, 80),
        (ConfigEntryType.INTEGER, 0),
    ]
    frequency = config.values[CONF_CROSSOVER_FREQUENCY]
    assert [(option.value, option.title) for option in frequency.options][::4] == [
        (40, "40 Hz"),
        (80, "80 Hz"),
        (120, "120 Hz"),
        (160, "160 Hz"),
        (200, "200 Hz"),
    ]
    assert len(frequency.options) == 17
    assert config.values[CONF_SUBWOOFER_LEVEL].range == (-12, 0)
    assert [option.value for option in config.values["speaker_3_channel_setting"].options] == [
        "front_left",
        "front_right",
        "lfe",
    ]


@pytest.mark.parametrize(
    ("values", "left", "subwoofer"),
    [
        pytest.param(
            {CONF_CROSSOVER_FREQUENCY: 120},
            [PAN_LEFT, "high-pass 120 Hz", "high-pass 120 Hz"],
            [MONO_SUM, "low-pass 120 Hz", "low-pass 120 Hz"],
            id="crossover",
        ),
        pytest.param(
            {CONF_SUBWOOFER_LEVEL: -4},
            [PAN_LEFT, "high-pass 80 Hz", "high-pass 80 Hz"],
            [MONO_SUM, "low-pass 80 Hz", "low-pass 80 Hz", "volume=-4dB"],
            id="level",
        ),
        pytest.param(
            {CONF_SUBWOOFER_OWN_CROSSOVER: True},
            [PAN_LEFT, "high-pass 80 Hz", "high-pass 80 Hz"],
            [MONO_SUM],
            id="own crossover",
        ),
        pytest.param(
            {CONF_HIGH_PASS_MAIN_SPEAKERS: False},
            [PAN_LEFT],
            [MONO_SUM, "low-pass 80 Hz"],
            id="main speakers at full range",
        ),
    ],
)
async def test_a_changed_crossover_starts_the_stream_of_a_set_again(
    mass: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    values: dict[str, Any],
    left: list[str],
    subwoofer: list[str],
) -> None:
    """A change of how a set splits the bass starts its stream again, which plays with it."""
    sendspin = _sendspin(mass)
    restart = AsyncMock()
    monkeypatch.setattr(mass.players, "on_player_dsp_change", restart)
    player = await _compose_with_subwoofer(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    # the speakers that join one by one start the stream again once, as the set is combined
    await asyncio.sleep(0.2)
    restart.reset_mock()

    await mass.config.save_player_config(player.player_id, values)

    await _wait_for(lambda: restart.await_count == 1)
    restart.assert_awaited_with(player.player_id)
    assert _filters(set_protocol, LEFT) == left
    assert _filters(set_protocol, SUB) == subwoofer


async def test_a_save_that_keeps_the_crossover_of_a_set_leaves_its_stream_as_it_is(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A save that leaves the crossover of a set as it plays does not start the stream again.

    Such as a save of another setting, or a reset of a setting to the default it has.
    """
    sendspin = _sendspin(mass)
    restart = AsyncMock()
    monkeypatch.setattr(mass.players, "on_player_dsp_change", restart)
    player = await _compose_with_subwoofer(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    await mass.config.save_player_config(player.player_id, {CONF_CROSSOVER_FREQUENCY: 120})
    await mass.config.save_player_config(player.player_id, {CONF_CROSSOVER_FREQUENCY: 80})
    await asyncio.sleep(0.2)
    restart.reset_mock()

    await mass.config.save_player_config(player.player_id, {CONF_CROSSOVER_FREQUENCY: None})
    await mass.config.save_player_config(player.player_id, {"speaker_1_output_delay": 120})
    await asyncio.sleep(0.2)

    restart.assert_not_awaited()
    values = (mass.config.get_protocol_record(set_protocol.protocol_id) or {})["values"]
    assert CONF_CROSSOVER_FREQUENCY not in values
    assert _filters(set_protocol, SUB) == [MONO_SUM, "low-pass 80 Hz", "low-pass 80 Hz"]


async def test_a_channel_set_on_the_subwoofer_swaps_it_with_the_speaker_that_had_it(
    mass: MusicAssistant,
) -> None:
    """Giving the subwoofer the channel of a main speaker makes that speaker the subwoofer."""
    sendspin = _sendspin(mass)
    player = await _compose_with_subwoofer(mass, sendspin)
    set_protocol = _set_of(sendspin, player)

    await mass.config.save_player_config(
        player.player_id, {"speaker_3_channel_setting": "front_left"}
    )

    assert _plays(sendspin, SUB)[1] == SpeakerChannel.FRONT_LEFT
    assert _plays(sendspin, LEFT)[1] == SpeakerChannel.LFE
    assert _filters(set_protocol, LEFT) == [MONO_SUM, "low-pass 80 Hz", "low-pass 80 Hz"]
    assert player.channel_layout == ChannelLayout.LAYOUT_2_1


@pytest.mark.parametrize(
    ("subwoofer", "submitted", "channels"),
    [
        pytest.param(
            True,
            {"speaker_1_channel_setting": "lfe", "speaker_2_channel_setting": "lfe"},
            None,
            id="both main speakers on the channel of the subwoofer",
        ),
        pytest.param(
            False,
            {
                "speaker_1_channel_setting": "front_right",
                "speaker_2_channel_setting": "front_right",
            },
            [SpeakerChannel.FRONT_RIGHT, SpeakerChannel.FRONT_LEFT],
            id="the channel a speaker of a pair has set for both",
        ),
        pytest.param(
            False,
            {"speaker_1_channel_setting": "front_right", "speaker_2_channel_setting": "front_left"},
            [SpeakerChannel.FRONT_RIGHT, SpeakerChannel.FRONT_LEFT],
            id="a pair swapped in one save",
        ),
        pytest.param(
            True,
            {"speaker_1_channel_setting": "front_right", "speaker_3_channel_setting": "front_left"},
            [SpeakerChannel.FRONT_RIGHT, SpeakerChannel.LFE, SpeakerChannel.FRONT_LEFT],
            id="two channels of a 2.1 set in one save",
        ),
    ],
)
async def test_channels_set_in_one_save_are_taken_only_as_a_layout(
    mass: MusicAssistant,
    subwoofer: bool,
    submitted: dict[str, Any],
    channels: list[SpeakerChannel] | None,
) -> None:
    """
    The channels set for several speakers in one save are taken when they make up a layout.

    Channels that make up none change nothing: the set keeps its channels, its layout, its
    settings and its availability.
    """
    sendspin = _sendspin(mass)
    if subwoofer:
        player = await _compose_with_subwoofer(mass, sendspin)
    else:
        player, _, _ = await _compose(mass, sendspin)
    set_id = _set_of(sendspin, player).protocol_id
    layout = player.channel_layout
    assert layout is not None
    before = [
        speaker.channels[0]
        for speaker in multi_channel.stored_speakers(
            (mass.config.get_protocol_record(set_id) or {})["values"]
        )
    ]

    await mass.config.save_player_config(player.player_id, submitted)

    values = (mass.config.get_protocol_record(set_id) or {})["values"]
    stored = [speaker.channels[0] for speaker in multi_channel.stored_speakers(values)]
    assert stored == (channels or before)
    assert not [key for key in values if key.endswith("_channel_setting")]
    assert _plays(sendspin, LEFT)[1] == stored[0]
    state = mass.players.get_player(player.player_id)
    assert state is not None
    assert (state.channel_layout, state.available) == (layout, True)
    config = await mass.config.get_player_config(player.player_id)
    setting = config.values["speaker_1_channel_setting"]
    assert [option.value for option in setting.options] == [
        channel.value for channel in multi_channel.LAYOUT_CHANNELS[layout]
    ]
    assert setting.value == stored[0].value


async def test_a_stored_stereo_pair_plays_as_it_did(mass: MusicAssistant) -> None:
    """
    A stereo pair stored without any setting of a subwoofer loads and plays as it did.

    It has no settings of a crossover, its record stays as it is, and its speakers play their
    channel at the full range.
    """
    sendspin = _sendspin(mass)
    instance_id = sendspin.instance_id
    await mass.unload_provider(instance_id)
    group_id = "A" * 43
    set_id = f"{MULTI_CHANNEL_ID_PREFIX}{group_id}"
    stored = {
        CONF_MULTI_CHANNEL_GROUP_ID: group_id,
        "speaker_1_client_id": LEFT,
        "speaker_1_name": "Kitchen left",
        "speaker_1_channel": "front_left",
        "speaker_1_output_delay": 0,
        "speaker_2_client_id": RIGHT,
        "speaker_2_name": "Kitchen right",
        "speaker_2_channel": "front_right",
        "speaker_2_output_delay": 0,
    }
    mass.config.create_protocol_record(
        set_id,
        provider=instance_id,
        player_id=None,
        role=ProtocolRole.NATIVE,
        default_name="Kitchen",
    )
    mass.config.set(f"{CONF_PLAYER_PROTOCOLS}/{set_id}/values", dict(stored))

    await mass.load_provider(instance_id)
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left", as_player=False)
    await _add_speaker(sendspin, RIGHT, "Kitchen right", as_player=False)

    await _wait_for(
        lambda: (
            isinstance(set_protocol := sendspin.get_protocol(set_id), SendspinMultiChannelPlayer)
            and set_protocol.player is not None
            and {LEFT, RIGHT} <= _group_client_ids(set_protocol)
        )
    )
    set_protocol = cast("SendspinMultiChannelPlayer", sendspin.get_protocol(set_id))
    player = set_protocol.player
    assert player is not None
    assert (player.type, player.channel_layout) == (PlayerType.MULTI_CHANNEL, ChannelLayout.STEREO)
    values = (mass.config.get_protocol_record(set_id) or {})["values"]
    assert {key: values[key] for key in stored} == stored
    assert not set(CROSSOVER_KEYS) & set(values)
    config = await mass.config.get_player_config(player.player_id)
    assert not set(CROSSOVER_KEYS) & set(config.values)
    assert CONF_OUTPUT_CHANNELS in config.values
    assert _plays(sendspin, LEFT) == (set_id, SpeakerChannel.FRONT_LEFT, False)
    assert _filters(set_protocol, LEFT) == [PAN_LEFT]
    assert _filters(set_protocol, RIGHT) == [PAN_RIGHT]


async def test_a_set_with_a_subwoofer_splits_the_bass_only_between_its_own_speakers(
    mass: MusicAssistant,
) -> None:
    """Another player in the group of a set with a subwoofer plays the full range."""
    sendspin = _sendspin(mass)
    player = await _compose_with_subwoofer(mass, sendspin)
    await _add_speaker(sendspin, DEN, "Den")
    den_player_id = _player_id(sendspin, DEN)
    set_protocol = _set_of(sendspin, player)
    await _wait_for(
        lambda: den_player_id in mass.players.get_player(player.player_id).can_group_with  # type: ignore[union-attr]
    )

    await mass.players.cmd_set_members(player.player_id, player_ids_to_add=[den_player_id])

    await _wait_for(lambda: DEN in set_protocol.playback_session._members)
    assert _plays(sendspin, DEN) == (DEN, None, False)
    assert _filters(set_protocol, DEN) == []
    assert _filters(set_protocol, LEFT) == [PAN_LEFT, "high-pass 80 Hz", "high-pass 80 Hz"]
    assert _filters(set_protocol, SUB) == [MONO_SUM, "low-pass 80 Hz", "low-pass 80 Hz"]


async def test_a_subwoofer_added_to_a_playing_pair_makes_it_a_2_1_player(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A subwoofer added to a stereo pair takes the bass, and the pair leaves it to it.

    The subwoofer loses its own player to the set, takes the volume of the set, and plays the
    bass from its first audio on; the stream starts again for the crossover of the others.
    Clients are told of the new config of the set, as a save tells them.
    """
    sendspin = _sendspin(mass)
    restart = AsyncMock()
    monkeypatch.setattr(mass.players, "on_player_dsp_change", restart)
    player, _, _ = await _compose(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    subwoofer = await _add_speaker(sendspin, SUB, "Kitchen sub", volume=70)
    sub_player_id = _player_id(sendspin, SUB)
    await asyncio.sleep(0.2)
    restart.reset_mock()
    saved: list[MassEvent] = []
    mass.subscribe(saved.append, EventType.PLAYER_CONFIG_UPDATED, player.player_id)
    planned: list[tuple[str, SpeakerChannel | None, bool]] = []

    def _plan_the_joiner(_group: Any, event: Any) -> None:
        if isinstance(event, GroupMemberAddedEvent) and event.client_id == SUB:
            planned.append(_plays(sendspin, SUB))

    set_protocol.api.group.add_event_listener(_plan_the_joiner)

    await mass.players.add_multi_channel_speaker(
        player.player_id, sub_player_id, SpeakerChannel.LFE
    )

    assert planned == [(set_protocol.protocol_id, SpeakerChannel.LFE, True)]

    await _wait_for(lambda: bool(saved))
    assert saved[-1].data.values["speaker_3_channel_setting"].value == "lfe"

    await _wait_for(lambda: SUB in _group_client_ids(set_protocol))
    assert player.channel_layout == ChannelLayout.LAYOUT_2_1
    assert mass.players.get_player(sub_player_id) is None
    assert sendspin.get_protocol(SUB) is None
    values = (mass.config.get_protocol_record(set_protocol.protocol_id) or {})["values"]
    assert {key: value for key, value in values.items() if key.startswith("speaker_3_")} == {
        "speaker_3_client_id": SUB,
        "speaker_3_name": "Kitchen sub",
        "speaker_3_channel": ["lfe"],
        "speaker_3_output_delay": 0,
    }
    assert subwoofer.volume_commands == [30]
    assert _filters(set_protocol, LEFT) == [PAN_LEFT, "high-pass 80 Hz", "high-pass 80 Hz"]
    assert _filters(set_protocol, SUB) == [MONO_SUM, "low-pass 80 Hz", "low-pass 80 Hz"]
    await _wait_for(lambda: restart.await_count == 1)
    restart.assert_awaited_with(player.player_id)


@pytest.mark.parametrize("away", [False, True], ids=["connected", "away"])
async def test_a_subwoofer_removed_from_a_set_is_a_player_of_its_own_again(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, away: bool
) -> None:
    """
    A subwoofer removed from a 2.1 set comes back as a player of its own, the set as a pair.

    One that is away comes back as its own player once it connects. The main speakers play the
    full range from a new stream, and clients are told of the new config of the set.
    """
    sendspin = _sendspin(mass)
    restart = AsyncMock()
    monkeypatch.setattr(mass.players, "on_player_dsp_change", restart)
    player = await _compose_with_subwoofer(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    if away:
        _go_away(sendspin, SUB)
    await asyncio.sleep(0.2)
    restart.reset_mock()
    saved: list[MassEvent] = []
    mass.subscribe(saved.append, EventType.PLAYER_CONFIG_UPDATED, player.player_id)

    await mass.players.remove_multi_channel_speaker(player.player_id, 3)

    await _wait_for(lambda: bool(saved))
    assert "speaker_2_state" in saved[-1].data.values
    assert not [key for key in saved[-1].data.values if key.startswith("speaker_3_")]
    assert player.channel_layout == ChannelLayout.STEREO
    assert sendspin.multi_channel_player_of(SUB) is None
    values = (mass.config.get_protocol_record(set_protocol.protocol_id) or {})["values"]
    assert not [key for key in values if key.startswith("speaker_3_")]
    config = await mass.config.get_player_config(player.player_id)
    assert not set(CROSSOVER_KEYS) & set(config.values)
    assert _filters(set_protocol, LEFT) == [PAN_LEFT]
    if away:
        _come_back(sendspin, SUB)
    else:
        await _wait_for(lambda: restart.await_count == 1)
    await _wait_for(
        lambda: (
            (protocol := sendspin.get_protocol(SUB)) is not None
            and protocol.player is not None
            and protocol.player.available
        )
    )
    assert SUB not in _group_client_ids(set_protocol)
    assert {LEFT, RIGHT} <= _group_client_ids(set_protocol)


async def test_the_speakers_after_a_removed_one_move_up_a_number(mass: MusicAssistant) -> None:
    """
    The speakers after a speaker that is removed move up a number, with all their values.

    The settings of the set name them by their new numbers.
    """
    sendspin = _sendspin(mass)
    for client_id in (SUB, LEFT, RIGHT):
        await _add_speaker(sendspin, client_id, client_id.replace("speaker-", "Kitchen "))
    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {
            _player_id(sendspin, SUB): SpeakerChannel.LFE,
            _player_id(sendspin, LEFT): SpeakerChannel.FRONT_LEFT,
            _player_id(sendspin, RIGHT): SpeakerChannel.FRONT_RIGHT,
        },
    )
    set_protocol = _set_of(sendspin, player)
    await _wait_for(lambda: {SUB, LEFT, RIGHT} <= _group_client_ids(set_protocol))
    await mass.config.save_player_config(
        player.player_id,
        {"speaker_1_output_delay": 10, "speaker_2_output_delay": 20, "speaker_3_output_delay": 30},
    )

    await mass.players.remove_multi_channel_speaker(player.player_id, 1)

    values = (mass.config.get_protocol_record(set_protocol.protocol_id) or {})["values"]
    assert {key: value for key, value in values.items() if key.startswith("speaker_")} == {
        "speaker_1_client_id": LEFT,
        "speaker_1_name": "Kitchen left",
        "speaker_1_channel": ["front_left"],
        "speaker_1_output_delay": 20,
        "speaker_2_client_id": RIGHT,
        "speaker_2_name": "Kitchen right",
        "speaker_2_channel": ["front_right"],
        "speaker_2_output_delay": 30,
    }
    config = await mass.config.get_player_config(player.player_id)
    assert [
        (key, entry.value) for key, entry in config.values.items() if key.startswith("speaker_")
    ] == [
        ("speaker_1_state", "online"),
        ("speaker_1_display_name", "Kitchen left"),
        ("speaker_1_channel_setting", "front_left"),
        ("speaker_1_output_delay", 20),
        ("speaker_2_state", "online"),
        ("speaker_2_display_name", "Kitchen right"),
        ("speaker_2_channel_setting", "front_right"),
        ("speaker_2_output_delay", 30),
    ]
    assert _plays(sendspin, RIGHT) == (
        set_protocol.protocol_id,
        SpeakerChannel.FRONT_RIGHT,
        False,
    )


@pytest.mark.parametrize(
    ("addition", "error"),
    [
        pytest.param("one surround speaker", InvalidDataError, id="one surround speaker"),
        pytest.param("a second left speaker", InvalidDataError, id="a channel taken"),
        pytest.param("another set", UnsupportedFeaturedException, id="another set"),
        pytest.param("an offline speaker", PlayerUnavailableError, id="offline"),
    ],
)
async def test_a_speaker_the_set_can_not_take_is_left_as_it_is(
    mass: MusicAssistant, addition: str, error: type[Exception]
) -> None:
    """A speaker whose channel makes up no layout with a set, or that can not go up in it, stays."""
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    set_id = _set_of(sendspin, player).protocol_id
    stored = dict((mass.config.get_protocol_record(set_id) or {})["values"])
    await _add_speaker(sendspin, DEN, "Den")
    speaker_player_id = _player_id(sendspin, DEN)
    channel = {
        "one surround speaker": SpeakerChannel.SIDE_LEFT,
        "a second left speaker": SpeakerChannel.FRONT_LEFT,
    }.get(addition, SpeakerChannel.LFE)
    if addition == "another set":
        await _add_speaker(sendspin, SUB, "Den sub")
        other = await mass.players.create_multi_channel_player(
            "sendspin",
            "Den",
            {
                speaker_player_id: SpeakerChannel.FRONT_CENTER,
                _player_id(sendspin, SUB): SpeakerChannel.LFE,
            },
        )
        speaker_player_id = other.player_id
    elif addition == "an offline speaker":
        _go_away(sendspin, DEN)

    with pytest.raises(error):
        await mass.players.add_multi_channel_speaker(player.player_id, speaker_player_id, channel)

    assert (mass.config.get_protocol_record(set_id) or {})["values"] == stored
    assert player.channel_layout == ChannelLayout.STEREO
    assert sendspin.multi_channel_player_of(DEN) != set_id


@pytest.mark.parametrize(
    ("center", "number"),
    [
        pytest.param(False, 1, id="a main speaker of a 2.1 set"),
        pytest.param(True, 2, id="the subwoofer of a 1.1 set"),
        pytest.param(False, 4, id="no such speaker"),
    ],
)
async def test_a_speaker_without_which_the_set_makes_up_no_layout_stays(
    mass: MusicAssistant, center: bool, number: int
) -> None:
    """A speaker without which the others make up no layout stays: the set is taken apart instead."""
    sendspin = _sendspin(mass)
    player = await _compose_with_subwoofer(mass, sendspin, center=center)
    set_protocol = _set_of(sendspin, player)
    stored = dict((mass.config.get_protocol_record(set_protocol.protocol_id) or {})["values"])

    with pytest.raises(InvalidDataError):
        await mass.players.remove_multi_channel_speaker(player.player_id, number)

    assert (mass.config.get_protocol_record(set_protocol.protocol_id) or {})["values"] == stored
    assert sendspin.multi_channel_player_of(SUB) == set_protocol.protocol_id
    assert SUB in _group_client_ids(set_protocol)


async def test_two_speakers_go_in_and_out_of_a_set_together(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Two speakers that only together make up a layout with a set are added in one request.

    Two speakers leave in one request too: the speakers that stay move up to their numbers, and
    the ones that went are players of their own again.
    """
    sendspin = _sendspin(mass)
    player, left, right = await _compose(mass, sendspin, stores_group=True)
    set_protocol = _set_of(sendspin, player)
    center = await _add_speaker(sendspin, CENTER, "Kitchen center", stores_group=True)
    sub = await _add_speaker(sendspin, SUB, "Kitchen sub", stores_group=True)
    center_player_id, sub_player_id = _player_id(sendspin, CENTER), _player_id(sendspin, SUB)
    saved: list[MassEvent] = []
    mass.subscribe(saved.append, EventType.PLAYER_CONFIG_UPDATED, player.player_id)
    given: list[str] = []
    store_group = set_protocol._store_group

    def _store_group(client_id: str, *, edited: bool = False) -> None:
        given.append(client_id)
        store_group(client_id, edited=edited)

    monkeypatch.setattr(set_protocol, "_store_group", _store_group)

    await mass.players.add_multi_channel_speaker(
        player.player_id,
        center_player_id,
        SpeakerChannel.FRONT_CENTER,
        sub_player_id,
        SpeakerChannel.LFE,
    )

    await _wait_for(lambda: {CENTER, SUB} <= _group_client_ids(set_protocol))
    await asyncio.sleep(0.2)
    # one config event per edit, with the speakers the set has by then
    assert [list(event.data.values).count("speaker_4_channel_setting") for event in saved] == [1]
    assert center.group_commands == [_stored_group(set_protocol, SpeakerChannel.FRONT_CENTER)]
    assert sub.group_commands == [_stored_group(set_protocol, SpeakerChannel.LFE)]
    assert player.channel_layout == ChannelLayout.LAYOUT_3_1
    assert mass.players.get_player(center_player_id) is None
    assert mass.players.get_player(sub_player_id) is None
    assert {sendspin.multi_channel_player_of(client_id) for client_id in (CENTER, SUB)} == {
        set_protocol.protocol_id
    }
    assert _speakers_of(mass, set_protocol) == {
        "speaker_1_client_id": LEFT,
        "speaker_1_channel": ["front_left"],
        "speaker_2_client_id": RIGHT,
        "speaker_2_channel": ["front_right"],
        "speaker_3_client_id": CENTER,
        "speaker_3_channel": ["front_center"],
        "speaker_4_client_id": SUB,
        "speaker_4_channel": ["lfe"],
    }

    given.clear()
    await mass.players.remove_multi_channel_speaker(player.player_id, 2, 1)

    # both speakers that went lose the group, the two that stay are given it and keep theirs
    assert (left.group_commands[-1], right.group_commands[-1]) == (None, None)
    # the speakers answer the removal
    await asyncio.sleep(0)
    assert _released(mass, sendspin) == {
        LEFT: {_group_id(player): RELEASED_LET_GO},
        RIGHT: {_group_id(player): RELEASED_LET_GO},
    }
    assert given == [CENTER, SUB]
    assert (len(center.group_commands), len(sub.group_commands)) == (1, 1)
    await asyncio.sleep(0.2)
    assert [list(event.data.values).count("speaker_3_channel_setting") for event in saved] == [1, 0]
    state = mass.players.get_player(player.player_id)
    assert state is not None
    assert state.channel_layout == ChannelLayout.LAYOUT_1_1
    assert _speakers_of(mass, set_protocol) == {
        "speaker_1_client_id": CENTER,
        "speaker_1_channel": ["front_center"],
        "speaker_2_client_id": SUB,
        "speaker_2_channel": ["lfe"],
    }
    assert {sendspin.multi_channel_player_of(client_id) for client_id in (LEFT, RIGHT)} == {None}
    await _wait_for_own_players(sendspin, LEFT, RIGHT)
    assert not {LEFT, RIGHT} & _group_client_ids(set_protocol)
    assert {CENTER, SUB} <= _group_client_ids(set_protocol)


@pytest.mark.parametrize(
    ("refusal", "error", "translation_key"),
    [
        pytest.param(
            "away",
            PlayerUnavailableError,
            "multi_channel_speaker_unavailable",
            id="the second speaker is away",
        ),
        pytest.param(
            "a channel the set has",
            InvalidDataError,
            "multi_channel_no_layout",
            id="no layout with the second speaker",
        ),
        pytest.param(
            "left and right on a one-channel speaker",
            InvalidDataError,
            "multi_channel_speaker_one_channel",
            id="channels the second speaker can not play",
        ),
    ],
)
async def test_a_speaker_the_set_could_take_stays_out_when_the_speaker_named_with_it_is_refused(
    mass: MusicAssistant,
    refusal: str,
    error: type[MusicAssistantError],
    translation_key: str,
) -> None:
    """A subwoofer a pair could take alone is not added when the speaker named with it is refused."""
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    stored = dict((mass.config.get_protocol_record(set_protocol.protocol_id) or {})["values"])
    await _add_speaker(sendspin, SUB, "Kitchen sub")
    await _add_speaker(sendspin, CENTER, "Kitchen center", formats=[MONO_FORMAT])
    center_player_id, sub_player_id = _player_id(sendspin, CENTER), _player_id(sendspin, SUB)
    channels: dict[str, SpeakerChannel | list[SpeakerChannel]] = {
        "a channel the set has": SpeakerChannel.FRONT_LEFT,
        "left and right on a one-channel speaker": list(LEFT_AND_RIGHT),
    }
    channel = channels.get(refusal, SpeakerChannel.FRONT_CENTER)
    if refusal == "away":
        _go_away(sendspin, CENTER)

    with pytest.raises(error) as refused:
        await mass.players.add_multi_channel_speaker(
            player.player_id, sub_player_id, SpeakerChannel.LFE, center_player_id, channel
        )

    assert refused.value.translation_key == translation_key
    assert (mass.config.get_protocol_record(set_protocol.protocol_id) or {})["values"] == stored
    assert player.channel_layout == ChannelLayout.STEREO
    assert sendspin.multi_channel_player_of(SUB) is None
    assert mass.players.get_player(sub_player_id) is not None
    assert SUB not in _group_client_ids(set_protocol)


@pytest.mark.parametrize(
    ("second_number", "translation_key", "translation_args"),
    [
        pytest.param(
            1,
            "multi_channel_last_speakers",
            ["Kitchen left, Kitchen sub"],
            id="no layout without the two",
        ),
        pytest.param(4, "multi_channel_unknown_speaker", [], id="no such second speaker"),
    ],
)
async def test_a_speaker_that_could_go_stays_when_the_speaker_named_with_it_can_not(
    mass: MusicAssistant,
    second_number: int,
    translation_key: str,
    translation_args: list[str],
) -> None:
    """The subwoofer of a 2.1 set, which could go alone, stays when the removal as a whole is refused."""
    sendspin = _sendspin(mass)
    player = await _compose_with_subwoofer(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    stored = dict((mass.config.get_protocol_record(set_protocol.protocol_id) or {})["values"])

    with pytest.raises(InvalidDataError) as refused:
        await mass.players.remove_multi_channel_speaker(player.player_id, 3, second_number)

    assert (refused.value.translation_key, refused.value.translation_args) == (
        translation_key,
        translation_args,
    )
    assert (mass.config.get_protocol_record(set_protocol.protocol_id) or {})["values"] == stored
    assert player.channel_layout == ChannelLayout.LAYOUT_2_1
    assert sendspin.multi_channel_player_of(SUB) == set_protocol.protocol_id
    assert SUB in _group_client_ids(set_protocol)


def test_stored_speakers_move_up_past_each_speaker_that_went() -> None:
    """Without speakers 1 and 3 of four, speaker 2 is stored as 1 and speaker 4 as 2."""
    values = {
        CONF_CROSSOVER_FREQUENCY: 90,
        "speaker_1_client_id": LEFT,
        "speaker_1_output_delay": 10,
        "speaker_2_client_id": RIGHT,
        "speaker_2_output_delay": 20,
        "speaker_3_client_id": CENTER,
        "speaker_3_output_delay": 30,
        "speaker_4_client_id": SUB,
        "speaker_4_output_delay": 40,
    }

    kept = multi_channel._without_speakers(values, (3, 1))

    assert kept == {
        CONF_CROSSOVER_FREQUENCY: 90,
        "speaker_1_client_id": RIGHT,
        "speaker_1_output_delay": 20,
        "speaker_2_client_id": SUB,
        "speaker_2_output_delay": 40,
    }


async def test_a_set_is_stored_once_on_each_of_its_speakers(mass: MusicAssistant) -> None:
    """
    Each speaker of a set that lets a server store its group gets the group with its channel.

    A speaker that reports the group back gets nothing more, also when the set takes it again.
    """
    sendspin = _sendspin(mass)
    player, left, right = await _compose(mass, sendspin, stores_group=True)
    set_protocol = _set_of(sendspin, player)

    await set_protocol.take_speakers(rejoin=True)

    assert left.group_commands == [_stored_group(set_protocol, SpeakerChannel.FRONT_LEFT)]
    assert right.group_commands == [_stored_group(set_protocol, SpeakerChannel.FRONT_RIGHT)]
    assert len(set_protocol.protocol_id.removeprefix(MULTI_CHANNEL_ID_PREFIX)) == 43


async def test_a_speaker_that_can_not_store_its_group_gets_none(mass: MusicAssistant) -> None:
    """A speaker that does not let a server store its group plays in its set as before."""
    sendspin = _sendspin(mass)
    left = await _add_speaker(sendspin, LEFT, "Kitchen left", stores_group=True)
    right = await _add_speaker(sendspin, RIGHT, "Kitchen right")

    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {
            _player_id(sendspin, LEFT): SpeakerChannel.FRONT_LEFT,
            _player_id(sendspin, RIGHT): SpeakerChannel.FRONT_RIGHT,
        },
    )

    set_protocol = _set_of(sendspin, player)
    await _wait_for(lambda: {LEFT, RIGHT} <= _group_client_ids(set_protocol))
    assert left.group_commands == [_stored_group(set_protocol, SpeakerChannel.FRONT_LEFT)]
    assert right.group_commands == []


async def test_changed_channels_are_stored_on_the_speakers(mass: MusicAssistant) -> None:
    """Speakers that swap their channels get the group with their new channel."""
    sendspin = _sendspin(mass)
    player, left, right = await _compose(mass, sendspin, stores_group=True)
    set_protocol = _set_of(sendspin, player)

    await mass.config.save_player_config(
        player.player_id, {"speaker_1_channel_setting": "front_right"}
    )

    assert left.group_commands[1:] == [_stored_group(set_protocol, SpeakerChannel.FRONT_RIGHT)]
    assert right.group_commands[1:] == [_stored_group(set_protocol, SpeakerChannel.FRONT_LEFT)]


async def test_a_new_name_is_stored_on_the_speakers_cut_to_what_the_spec_allows(
    mass: MusicAssistant,
) -> None:
    """A renamed set is stored with its new name, cut to 64 bytes without splitting a character."""
    sendspin = _sendspin(mass)
    player, left, right = await _compose(mass, sendspin, stores_group=True)
    set_protocol = _set_of(sendspin, player)
    # 40 characters of 2 bytes each
    name = "Ä" * 40

    await mass.config.save_player_config(player.player_id, {"name": name})

    await _wait_for(lambda: len(left.group_commands) == 2 and len(right.group_commands) == 2)
    assert left.group_commands[1] == _stored_group(
        set_protocol, SpeakerChannel.FRONT_LEFT, name="Ä" * 32
    )
    assert right.group_commands[1] == _stored_group(
        set_protocol, SpeakerChannel.FRONT_RIGHT, name="Ä" * 32
    )


async def test_a_speaker_that_answers_late_gets_its_group_once(mass: MusicAssistant) -> None:
    """A speaker that has not answered the group it got gets no second copy of it."""
    sendspin = _sendspin(mass)
    left = await _add_speaker(
        sendspin, LEFT, "Kitchen left", stores_group=True, reports_group=False
    )
    await _add_speaker(sendspin, RIGHT, "Kitchen right", stores_group=True)
    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {
            _player_id(sendspin, LEFT): SpeakerChannel.FRONT_LEFT,
            _player_id(sendspin, RIGHT): SpeakerChannel.FRONT_RIGHT,
        },
    )
    set_protocol = _set_of(sendspin, player)
    await _wait_for(lambda: {LEFT, RIGHT} <= _group_client_ids(set_protocol))

    # a new playback session takes the speakers again
    await set_protocol.take_speakers(rejoin=True)
    left.answer_group()

    assert left.group_commands == [_stored_group(set_protocol, SpeakerChannel.FRONT_LEFT)]


async def test_a_speaker_that_reports_another_group_gets_its_set_again_only_on_a_new_connection(
    mass: MusicAssistant,
) -> None:
    """
    A speaker that reports another group after it got the group of its set gets nothing more.

    Another server may store its own group on the speaker; the two never store theirs in turn.
    The speaker gets the group of its set once it connects again.
    """
    sendspin = _sendspin(mass)
    player, left, _ = await _compose(mass, sendspin, stores_group=True)
    own_group = _stored_group(_set_of(sendspin, player), SpeakerChannel.FRONT_LEFT)

    left.report_group(
        MultichannelGroup(
            id="B" * 43, name="Elsewhere", speakers=[MultichannelSpeaker(channel="front_right")]
        )
    )
    left.report_group(None)
    await asyncio.sleep(0.1)
    assert left.group_commands == [own_group]
    _go_away(sendspin, LEFT)
    _come_back(sendspin, LEFT)

    await _wait_for(lambda: len(left.group_commands) == 2)
    assert left.group_commands == [own_group, own_group]
    assert left.multichannel_group == own_group


async def test_a_speaker_that_comes_back_with_the_group_of_its_set_gets_nothing(
    mass: MusicAssistant,
) -> None:
    """A speaker that connects again and reports the group of its set gets nothing."""
    sendspin = _sendspin(mass)
    player, left, _ = await _compose(mass, sendspin, stores_group=True)

    _go_away(sendspin, LEFT)
    _come_back(sendspin, LEFT)

    await _wait_for(lambda: LEFT in _group_client_ids(_set_of(sendspin, player)))
    await asyncio.sleep(0.2)
    assert len(left.group_commands) == 1


async def test_a_speaker_away_when_its_set_changed_gets_the_change_once_it_is_back(
    mass: MusicAssistant,
) -> None:
    """A speaker that comes back with the group it had before it went away gets the new one."""
    sendspin = _sendspin(mass)
    player, left, right = await _compose(mass, sendspin, stores_group=True)
    set_protocol = _set_of(sendspin, player)
    _go_away(sendspin, RIGHT)

    await mass.config.save_player_config(
        player.player_id, {"speaker_1_channel_setting": "front_right"}
    )
    assert left.group_commands[-1] == _stored_group(set_protocol, SpeakerChannel.FRONT_RIGHT)
    assert len(right.group_commands) == 1
    _come_back(sendspin, RIGHT)

    await _wait_for(lambda: len(right.group_commands) == 2)
    assert right.group_commands[1] == _stored_group(set_protocol, SpeakerChannel.FRONT_LEFT)


async def test_a_speaker_away_when_its_set_was_renamed_gets_the_new_name_once_it_is_back(
    mass: MusicAssistant,
) -> None:
    """
    A speaker that was away when its set got a new name gets the group under that name.

    It gets it once: from then on the speaker is one that the change reached, which keeps a
    name another server gives the group.
    """
    sendspin = _sendspin(mass)
    player, left, right = await _compose(mass, sendspin, stores_group=True)
    set_protocol = _set_of(sendspin, player)
    renamed = _stored_group(set_protocol, SpeakerChannel.FRONT_RIGHT, name="Den")
    _go_away(sendspin, RIGHT)

    await mass.config.save_player_config(player.player_id, {"name": "Den"})
    await _wait_for(lambda: len(left.group_commands) == 2)
    assert len(right.group_commands) == 1
    _come_back(sendspin, RIGHT)

    await _wait_for(lambda: len(right.group_commands) == 2)
    assert right.group_commands[1] == renamed
    await _wait_for(lambda: right.multichannel_group == renamed)
    _go_away(sendspin, RIGHT)
    right.multichannel_group = _stored_group(
        set_protocol, SpeakerChannel.FRONT_RIGHT, name="Lounge"
    )
    _come_back(sendspin, RIGHT)
    await _wait_for(lambda: set_protocol.plays_with(RIGHT) and RIGHT not in set_protocol._joining)
    await asyncio.sleep(0.2)
    assert len(right.group_commands) == 2


async def test_a_speaker_the_server_forgot_gets_the_new_name_of_its_set_once_it_is_back(
    mass: MusicAssistant,
) -> None:
    """
    A speaker that was away for so long that the server forgot it gets the renamed group.

    The server drops a client some minutes after it disconnected, so the speaker comes back
    as one the server does not know, with the group it had before the rename.
    """
    sendspin = _sendspin(mass)
    player, left, _ = await _compose(mass, sendspin, stores_group=True)
    set_protocol = _set_of(sendspin, player)
    before = _stored_group(set_protocol, SpeakerChannel.FRONT_RIGHT)
    _go_away(sendspin, RIGHT)
    await sendspin.server_api.remove_client(RIGHT)
    await _wait_for(lambda: RIGHT not in sendspin._client_event_versions)
    assert sendspin.server_api.get_client(RIGHT) is None
    # the set has seen the speaker go, long before it is back
    await asyncio.sleep(0.2)

    await mass.config.save_player_config(player.player_id, {"name": "Den"})
    await _wait_for(lambda: len(left.group_commands) == 2)
    right = await _add_speaker(
        sendspin, RIGHT, "Kitchen right", stores_group=True, group=before, as_player=False
    )

    await _wait_for(lambda: set_protocol.plays_with(RIGHT) and RIGHT not in set_protocol._joining)
    await asyncio.sleep(0.2)
    assert right.group_commands == [
        _stored_group(set_protocol, SpeakerChannel.FRONT_RIGHT, name="Den")
    ]


async def test_a_speaker_that_took_no_group_when_its_set_was_renamed_gets_the_new_name_later(
    mass: MusicAssistant,
) -> None:
    """A connected speaker that let no server store a group at the rename gets it once it does."""
    sendspin = _sendspin(mass)
    player, left, right = await _compose(mass, sendspin, stores_group=True)
    set_protocol = _set_of(sendspin, player)
    right.stores_group = False

    await mass.config.save_player_config(player.player_id, {"name": "Den"})
    await _wait_for(lambda: len(left.group_commands) == 2)
    assert len(right.group_commands) == 1
    _go_away(sendspin, RIGHT)
    right.stores_group = True
    _come_back(sendspin, RIGHT)

    await _wait_for(lambda: len(right.group_commands) == 2)
    assert right.group_commands[1] == _stored_group(
        set_protocol, SpeakerChannel.FRONT_RIGHT, name="Den"
    )


async def test_a_speaker_that_got_the_new_name_of_its_set_gets_nothing_once_it_is_back(
    mass: MusicAssistant,
) -> None:
    """A speaker a rename reached keeps the name another server gives the group after it."""
    sendspin = _sendspin(mass)
    player, _, right = await _compose(mass, sendspin, stores_group=True)
    set_protocol = _set_of(sendspin, player)
    await mass.config.save_player_config(player.player_id, {"name": "Den"})
    await _wait_for(
        lambda: (
            right.multichannel_group
            == _stored_group(set_protocol, SpeakerChannel.FRONT_RIGHT, name="Den")
        )
    )

    _go_away(sendspin, RIGHT)
    right.multichannel_group = _stored_group(
        set_protocol, SpeakerChannel.FRONT_RIGHT, name="Lounge"
    )
    _come_back(sendspin, RIGHT)

    await _wait_for(lambda: set_protocol.plays_with(RIGHT) and RIGHT not in set_protocol._joining)
    await asyncio.sleep(0.2)
    assert len(right.group_commands) == 2


async def test_a_set_combined_before_its_speakers_could_store_it_is_stored_once_they_can(
    mass: MusicAssistant,
) -> None:
    """Speakers that let a server store their group once they connect again get their set."""
    sendspin = _sendspin(mass)
    player, left, right = await _compose(mass, sendspin)
    set_protocol = _set_of(sendspin, player)

    for client_id, speaker in ((LEFT, left), (RIGHT, right)):
        _go_away(sendspin, client_id)
        speaker.stores_group = True
        _come_back(sendspin, client_id)

    await _wait_for(lambda: len(left.group_commands) == 1 and len(right.group_commands) == 1)
    assert left.group_commands == [_stored_group(set_protocol, SpeakerChannel.FRONT_LEFT)]
    assert right.group_commands == [_stored_group(set_protocol, SpeakerChannel.FRONT_RIGHT)]


async def test_a_speaker_that_takes_two_channels_no_more_gets_no_group_of_two_channels(
    mass: MusicAssistant,
) -> None:
    """
    A speaker on left and right that comes back taking one channel only is given no group.

    Its role refuses a group of two speakers. It joins its set all the same, and brings the
    subwoofer back.
    """
    sendspin = _sendspin(mass)
    main = await _add_speaker(sendspin, CENTER, "Kitchen center", stores_group=True)
    await _add_speaker(sendspin, SUB, "Kitchen sub")
    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {
            _player_id(sendspin, CENTER): SpeakerChannel.FRONT_CENTER,
            _player_id(sendspin, SUB): SpeakerChannel.LFE,
        },
    )
    set_protocol = _set_of(sendspin, player)
    await _combined(mass, set_protocol, {CENTER, SUB})
    assert _speakers_of(mass, set_protocol)["speaker_1_channel"] == ["front_left", "front_right"]
    assert len(main.group_commands) == 1
    _go_away(sendspin, CENTER)
    await _wait_for(lambda: SUB not in _group_client_ids(set_protocol))
    main.formats = [MONO_FORMAT]
    # it lost its group as well, so its set has a group to store on it
    main.multichannel_group = None

    _come_back(sendspin, CENTER)

    await _wait_for(lambda: SUB in _group_client_ids(set_protocol))
    await asyncio.sleep(0.2)
    assert set_protocol.plays_with(CENTER)
    assert len(main.group_commands) == 1


async def test_a_group_the_role_of_a_speaker_refuses_does_not_count_as_sent(
    mass: MusicAssistant,
) -> None:
    """A group the role of a speaker refused is sent again over the same connection."""
    sendspin = _sendspin(mass)
    left = await _add_speaker(
        sendspin, LEFT, "Kitchen left", stores_group=True, formats=[MONO_FORMAT]
    )
    client = sendspin.server_api.get_client(LEFT)
    assert client is not None
    group = _reported("front_left", "front_right")

    with pytest.raises(ValueError, match="no supported format with 2 channels"):
        sendspin.write_group(client, group, ChannelLayout.STEREO)
    left.formats = [SPEAKER_FORMAT]
    sendspin.write_group(client, group, ChannelLayout.STEREO)

    assert left.group_commands == [group]


async def test_a_speaker_added_to_a_set_and_removed_again_gets_and_loses_its_group(
    mass: MusicAssistant,
) -> None:
    """Adding or removing a speaker stores or removes the group of that speaker only."""
    sendspin = _sendspin(mass)
    player, left, right = await _compose(mass, sendspin, stores_group=True)
    set_protocol = _set_of(sendspin, player)
    sub = await _add_speaker(sendspin, SUB, "Kitchen sub", stores_group=True)

    await mass.players.add_multi_channel_speaker(
        player.player_id, _player_id(sendspin, SUB), SpeakerChannel.LFE
    )
    assert sub.group_commands == [_stored_group(set_protocol, SpeakerChannel.LFE)]
    sub.reports_group = False
    await mass.players.remove_multi_channel_speaker(player.player_id, 3)

    assert sub.group_commands == [_stored_group(set_protocol, SpeakerChannel.LFE), None]
    assert (len(left.group_commands), len(right.group_commands)) == (1, 1)
    await _wait_for_own_players(sendspin, SUB)
    sub.answer_group()
    assert _released(mass, sendspin) == {SUB: {_group_id(player): RELEASED_LET_GO}}


async def test_the_speakers_that_stay_after_a_removal_are_given_the_group_of_the_set(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal stores the group of the set on the speakers that stay, not on the one that went."""
    sendspin = _sendspin(mass)
    player = await _compose_with_subwoofer(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    given: list[str] = []
    store_group = set_protocol._store_group

    def _store_group(client_id: str, *, edited: bool = False) -> None:
        given.append(client_id)
        store_group(client_id, edited=edited)

    monkeypatch.setattr(set_protocol, "_store_group", _store_group)

    await mass.players.remove_multi_channel_speaker(player.player_id, 3)

    assert given == [LEFT, RIGHT]


async def test_a_speaker_added_back_to_the_set_it_was_removed_from_is_forgotten(
    mass: MusicAssistant,
) -> None:
    """A speaker the user adds to the set it was removed from again is no longer let go of it."""
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin, stores_group=True)
    await _add_speaker(sendspin, SUB, "Kitchen sub", stores_group=True)
    await mass.players.add_multi_channel_speaker(
        player.player_id, _player_id(sendspin, SUB), SpeakerChannel.LFE
    )
    await mass.players.remove_multi_channel_speaker(player.player_id, 3)
    await _wait_for_own_players(sendspin, SUB)
    assert SUB in _released(mass, sendspin)

    await mass.players.add_multi_channel_speaker(
        player.player_id, _player_id(sendspin, SUB), SpeakerChannel.LFE
    )

    assert _released(mass, sendspin) == {}


async def test_a_speaker_removed_from_its_set_switches_without_it(
    mass: MusicAssistant,
) -> None:
    """A speaker removed from a set moves alone when it switches, and the set stays."""
    sendspin = _sendspin(mass)
    player = await _compose_with_subwoofer(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    await mass.players.remove_multi_channel_speaker(player.player_id, 3)
    await _wait_for_own_players(sendspin, SUB)
    await _add_speaker(sendspin, DEN, "Den")
    den_client = sendspin.server_api.get_client(DEN)
    subwoofer = sendspin.server_api.get_client(SUB)
    assert den_client is not None
    assert subwoofer is not None
    den_client.group._set_playback_state(PlaybackStateType.PLAYING)

    await subwoofer.handle_switch_command()

    assert subwoofer.group is den_client.group
    assert _group_client_ids(set_protocol) == {set_protocol.protocol_id, LEFT, RIGHT}


async def test_taking_a_set_apart_removes_its_group_from_its_speakers(
    mass: MusicAssistant,
) -> None:
    """
    The connected speakers of a set taken apart lose its group.

    The group is to be removed from each until it reports that it holds none, and is let go of
    then.
    """
    sendspin = _sendspin(mass)
    player, left, right = await _compose(mass, sendspin, stores_group=True)
    group_id = _group_id(player)
    left.reports_group = right.reports_group = False

    await _remove_set(mass, sendspin, player)

    assert (left.group_commands[-1], right.group_commands[-1]) == (None, None)
    assert _released(mass, sendspin) == {
        LEFT: {group_id: RELEASED_TO_CLEAR},
        RIGHT: {group_id: RELEASED_TO_CLEAR},
    }
    left.answer_group()
    right.answer_group()
    assert _released(mass, sendspin) == {
        LEFT: {group_id: RELEASED_LET_GO},
        RIGHT: {group_id: RELEASED_LET_GO},
    }


async def test_a_speaker_let_go_of_a_set_is_left_alone_when_the_group_comes_back(
    mass: MusicAssistant,
) -> None:
    """
    A speaker that confirmed it holds no group is left alone when another server stores it again.

    It gets no second removal, also on a later connection.
    """
    sendspin = _sendspin(mass)
    player, left, _ = await _compose(mass, sendspin, stores_group=True)
    group_id = _group_id(player)
    own_group = _stored_group(_set_of(sendspin, player), SpeakerChannel.FRONT_LEFT)
    await _remove_set(mass, sendspin, player)
    assert left.group_commands == [own_group, None]
    assert _released(mass, sendspin)[LEFT] == {group_id: RELEASED_LET_GO}

    _go_away(sendspin, LEFT)
    # another server stores the group on the speaker again
    left.multichannel_group = own_group
    _come_back(sendspin, LEFT)

    await asyncio.sleep(0.3)
    assert left.group_commands == [own_group, None]
    assert left.multichannel_group == own_group
    assert _released(mass, sendspin)[LEFT] == {group_id: RELEASED_LET_GO}


async def test_a_speaker_that_holds_no_group_and_can_not_store_one_is_let_go_at_once(
    mass: MusicAssistant,
) -> None:
    """A connected speaker that reports no group and can not store one is let go of at once."""
    sendspin = _sendspin(mass)
    player, left, right = await _compose(mass, sendspin)
    group_id = _group_id(player)

    await _remove_set(mass, sendspin, player)

    assert _released(mass, sendspin) == {
        LEFT: {group_id: RELEASED_LET_GO},
        RIGHT: {group_id: RELEASED_LET_GO},
    }
    assert (left.group_commands, right.group_commands) == ([], [])


async def test_a_set_taken_apart_before_its_speakers_answered_leaves_nothing_on_them(
    mass: MusicAssistant,
) -> None:
    """A set taken apart before its speakers answered the group they got is removed from them."""
    sendspin = _sendspin(mass)
    left = await _add_speaker(
        sendspin, LEFT, "Kitchen left", stores_group=True, reports_group=False
    )
    right = await _add_speaker(
        sendspin, RIGHT, "Kitchen right", stores_group=True, reports_group=False
    )
    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {
            _player_id(sendspin, LEFT): SpeakerChannel.FRONT_LEFT,
            _player_id(sendspin, RIGHT): SpeakerChannel.FRONT_RIGHT,
        },
    )
    set_protocol = _set_of(sendspin, player)
    stored = [
        _stored_group(set_protocol, SpeakerChannel.FRONT_LEFT),
        _stored_group(set_protocol, SpeakerChannel.FRONT_RIGHT),
    ]
    group_id = _group_id(player)
    await _wait_for(lambda: {LEFT, RIGHT} <= _group_client_ids(set_protocol))

    await _remove_set(mass, sendspin, player)
    assert _released(mass, sendspin) == {
        LEFT: {group_id: RELEASED_TO_CLEAR},
        RIGHT: {group_id: RELEASED_TO_CLEAR},
    }
    for speaker in (left, right):
        # the group it got when the set was combined, then its removal
        speaker.answer_group()
        speaker.answer_group()

    assert (left.multichannel_group, right.multichannel_group) == (None, None)
    assert (left.group_commands, right.group_commands) == ([stored[0], None], [stored[1], None])
    assert _released(mass, sendspin) == {
        LEFT: {group_id: RELEASED_LET_GO},
        RIGHT: {group_id: RELEASED_LET_GO},
    }


async def test_a_speaker_away_when_its_set_is_taken_apart_loses_its_group_once_it_is_back(
    mass: MusicAssistant,
) -> None:
    """A speaker that is away while its set is taken apart loses the group once it connects."""
    sendspin = _sendspin(mass)
    player, _, right = await _compose(mass, sendspin, stores_group=True)
    group_id = _group_id(player)
    _go_away(sendspin, RIGHT)

    await _remove_set(mass, sendspin, player)
    await _wait_for(lambda: _released(mass, sendspin).get(RIGHT) == {group_id: RELEASED_TO_CLEAR})
    assert None not in right.group_commands
    right.reports_group = False
    _come_back(sendspin, RIGHT)

    await _wait_for(lambda: right.group_commands[-1:] == [None])
    await _wait_for_own_players(sendspin, RIGHT)
    right.answer_group()
    assert _released(mass, sendspin)[RIGHT] == {group_id: RELEASED_LET_GO}


async def test_a_speaker_away_when_its_set_is_taken_apart_loses_its_group_after_a_restart(
    mass: MusicAssistant,
) -> None:
    """The group of a set taken apart is removed from a speaker that connects after a restart."""
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin, stores_group=True)
    group_id = _group_id(player)
    kept_group = _stored_group(_set_of(sendspin, player), SpeakerChannel.FRONT_RIGHT)
    _go_away(sendspin, RIGHT)
    await _remove_set(mass, sendspin, player)
    await _wait_for(lambda: _released(mass, sendspin).get(RIGHT) == {group_id: RELEASED_TO_CLEAR})
    instance_id = sendspin.instance_id

    await mass.unload_provider(instance_id)
    await mass.load_provider(instance_id)
    sendspin = _sendspin(mass)
    assert sendspin._released_speakers[RIGHT] == {group_id: RELEASED_TO_CLEAR}
    right = await _add_speaker(
        sendspin, RIGHT, "Kitchen right", stores_group=True, reports_group=False, group=kept_group
    )

    await _wait_for(lambda: right.group_commands == [None])
    right.answer_group()
    assert _released(mass, sendspin)[RIGHT] == {group_id: RELEASED_LET_GO}


async def test_a_speaker_that_keeps_the_group_of_its_former_set_loses_it_once_per_connection(
    mass: MusicAssistant,
) -> None:
    """A speaker that still reports the group of a set taken apart gets it removed again."""
    sendspin = _sendspin(mass)
    player, _, right = await _compose(mass, sendspin, stores_group=True)
    group_id = _group_id(player)
    right.reports_group = False
    await _remove_set(mass, sendspin, player)
    assert right.group_commands[1:] == [None]

    # a report or a check on the same connection sends no second removal
    sendspin._follow_reported_group(RIGHT)
    assert right.group_commands[1:] == [None]
    _go_away(sendspin, RIGHT)
    _come_back(sendspin, RIGHT)

    await _wait_for(lambda: right.group_commands[1:] == [None, None])
    await asyncio.sleep(0.2)
    assert right.group_commands[1:] == [None, None]
    assert _released(mass, sendspin)[RIGHT] == {group_id: RELEASED_TO_CLEAR}


async def test_a_speaker_combined_and_taken_apart_again_gets_each_change_at_once(
    mass: MusicAssistant,
) -> None:
    """A speaker that goes up in a set again on the same connection gets its group and loses it."""
    sendspin = _sendspin(mass)
    player, left, _ = await _compose(mass, sendspin, stores_group=True)
    first = _stored_group(_set_of(sendspin, player), SpeakerChannel.FRONT_LEFT)
    await _remove_set(mass, sendspin, player)

    again = await mass.players.create_multi_channel_player(
        "sendspin",
        "Kitchen",
        {
            _player_id(sendspin, LEFT): SpeakerChannel.FRONT_LEFT,
            _player_id(sendspin, RIGHT): SpeakerChannel.FRONT_RIGHT,
        },
    )
    second = _stored_group(_set_of(sendspin, again), SpeakerChannel.FRONT_LEFT)
    await _remove_set(mass, sendspin, again)

    assert left.group_commands == [first, None, second, None]


async def test_a_speaker_keeps_the_newest_groups_it_was_let_go_of(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Beyond the groups kept per speaker, the oldest one it was let go of goes first."""
    monkeypatch.setattr(provider_module, "MAX_RELEASED_GROUPS", 2)
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin, stores_group=True)
    group_ids = [_group_id(player)]
    await _remove_set(mass, sendspin, player)
    for _ in range(2):
        again = await mass.players.create_multi_channel_player(
            "sendspin",
            "Kitchen",
            {
                _player_id(sendspin, LEFT): SpeakerChannel.FRONT_LEFT,
                _player_id(sendspin, RIGHT): SpeakerChannel.FRONT_RIGHT,
            },
        )
        group_ids.append(_group_id(again))
        await _remove_set(mass, sendspin, again)

    assert list(_released(mass, sendspin)[LEFT]) == group_ids[1:]


async def test_a_speaker_that_can_not_remove_the_group_of_its_former_set_keeps_it_until_it_can(
    mass: MusicAssistant,
) -> None:
    """
    A speaker that comes back without letting a server store its group keeps the group.

    A client that holds a pairing does so on a connection that is not paired. It loses the
    group once it connects again letting the server store its group.
    """
    sendspin = _sendspin(mass)
    player, _, right = await _compose(mass, sendspin, stores_group=True)
    group_id = _group_id(player)
    _go_away(sendspin, RIGHT)
    await _remove_set(mass, sendspin, player)
    right.stores_group = False
    _come_back(sendspin, RIGHT)
    await _wait_for_own_players(sendspin, RIGHT)
    await asyncio.sleep(0.2)

    assert len(right.group_commands) == 1
    assert _released(mass, sendspin)[RIGHT] == {group_id: RELEASED_TO_CLEAR}
    _go_away(sendspin, RIGHT)
    right.stores_group = True
    _come_back(sendspin, RIGHT)

    await _wait_for(lambda: right.group_commands[1:] == [None])
    await _wait_for(lambda: _released(mass, sendspin).get(RIGHT) == {group_id: RELEASED_LET_GO})


async def test_a_speaker_let_go_of_two_groups_keeps_both(mass: MusicAssistant) -> None:
    """
    A speaker let go of a second group while it still reports the first one keeps both.

    The second is let go of at once, as the speaker reports the first; the first once the speaker
    reports no group.
    """
    sendspin = _sendspin(mass)
    player, _, right = await _compose(mass, sendspin, stores_group=True)
    first = _group_id(player)
    _go_away(sendspin, RIGHT)
    await _remove_set(mass, sendspin, player)
    # back on a connection that does not let a server store its group
    right.stores_group = False
    _come_back(sendspin, RIGHT)
    await _wait_for_own_players(sendspin, RIGHT)
    again = await mass.players.create_multi_channel_player(
        "sendspin",
        "Den",
        {
            _player_id(sendspin, LEFT): SpeakerChannel.FRONT_LEFT,
            _player_id(sendspin, RIGHT): SpeakerChannel.FRONT_RIGHT,
        },
    )
    second = _group_id(again)

    await _remove_set(mass, sendspin, again)
    sendspin._follow_reported_group(RIGHT)

    assert _released(mass, sendspin)[RIGHT] == {first: RELEASED_TO_CLEAR, second: RELEASED_LET_GO}
    right.report_group(None)
    assert _released(mass, sendspin)[RIGHT] == {first: RELEASED_LET_GO, second: RELEASED_LET_GO}


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        pytest.param("{not json", {}, id="damaged"),
        pytest.param(json.dumps([RIGHT]), {}, id="a list"),
        pytest.param(
            json.dumps(
                {
                    RIGHT: {"G" * 43: RELEASED_LET_GO, "H" * 43: "gone", "I" * 43: 3},
                    LEFT: "G" * 43,
                    DEN: {},
                }
            ),
            {RIGHT: {"G" * 43: RELEASED_LET_GO}},
            id="entries of the wrong type",
        ),
        pytest.param(json.dumps({RIGHT: ["G" * 43]}), {}, id="a list of group ids"),
    ],
)
async def test_damaged_stored_let_go_speakers_are_left_out(
    mass: MusicAssistant,
    caplog: pytest.LogCaptureFixture,
    stored: str,
    expected: dict[str, dict[str, str]],
) -> None:
    """What is damaged in the stored speakers let go of a set is left out, and the server loads."""
    instance_id = _sendspin(mass).instance_id
    await mass.unload_provider(instance_id)
    mass.config.set_raw_provider_config_value(instance_id, CONF_RELEASED_SPEAKERS, stored)

    with caplog.at_level(logging.WARNING):
        await mass.load_provider(instance_id)

    sendspin = _sendspin(mass)
    assert sendspin.available
    assert sendspin._released_speakers == expected
    assert "damaged" in caplog.text


async def test_speakers_that_report_a_set_made_elsewhere_become_that_set(
    mass: MusicAssistant,
) -> None:
    """
    Speakers that report one group with channels that make up a layout become its player.

    The player has the group id and the name they report, and each speaker the channel it
    reports. A speaker that reports what the set holds gets nothing.
    """
    sendspin = _sendspin(mass)
    left = await _add_speaker(
        sendspin, LEFT, "Kitchen left", stores_group=True, group=_reported("front_left")
    )
    right = await _add_speaker(
        sendspin,
        RIGHT,
        "Kitchen right",
        stores_group=True,
        group=_reported("front_right"),
        as_player=False,
    )

    await _wait_for(
        lambda: (
            (found := _found_set(sendspin)) is not None
            and {LEFT, RIGHT} <= _group_client_ids(found)
        )
    )
    found = _found_set(sendspin)
    assert found is not None
    assert found.player is not None
    assert (found.player.name, found.player.type, found.player.channel_layout) == (
        "Living room",
        PlayerType.MULTI_CHANNEL,
        ChannelLayout.STEREO,
    )
    assert sendspin.get_protocol(LEFT) is None
    assert sendspin.get_protocol(RIGHT) is None
    assert _plays(sendspin, LEFT)[1] == SpeakerChannel.FRONT_LEFT
    assert _plays(sendspin, RIGHT)[1] == SpeakerChannel.FRONT_RIGHT
    assert (left.group_commands, right.group_commands) == ([], [])


async def test_a_set_set_up_on_its_speakers_is_never_written(mass: MusicAssistant) -> None:
    """
    A set its speakers report without letting a server store it becomes a player all the same.

    A change of its channels or its name in Music Assistant never reaches the speakers.
    """
    sendspin = _sendspin(mass)
    left = await _add_speaker(sendspin, LEFT, "Kitchen left", group=_reported("front_left"))
    right = await _add_speaker(
        sendspin, RIGHT, "Kitchen right", group=_reported("front_right"), as_player=False
    )
    await _wait_for_found_set(sendspin)
    found = _found_set(sendspin)
    assert found is not None
    assert found.player is not None

    await mass.config.save_player_config(
        found.player.player_id, {"speaker_1_channel_setting": "front_right", "name": "Den"}
    )

    await asyncio.sleep(0.2)
    assert (left.group_commands, right.group_commands) == ([], [])
    assert left.multichannel_group == _reported("front_left")


async def test_a_subwoofer_that_reports_the_group_of_a_set_joins_it(mass: MusicAssistant) -> None:
    """A subwoofer that connects later and reports the group of a set makes it a 2.1 player."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left", group=_reported("front_left"))
    await _add_speaker(
        sendspin, RIGHT, "Kitchen right", group=_reported("front_right"), as_player=False
    )
    await _wait_for_found_set(sendspin)

    sub = await _add_speaker(
        sendspin, SUB, "Kitchen sub", stores_group=True, group=_reported("lfe"), as_player=False
    )

    found = _found_set(sendspin)
    assert found is not None
    await _wait_for(lambda: SUB in _group_client_ids(found))
    assert found.player is not None
    assert found.player.channel_layout == ChannelLayout.LAYOUT_2_1
    assert sendspin.multi_channel_player_of(SUB) == found.protocol_id
    assert sub.group_commands == []


async def test_a_subwoofer_joins_a_found_set_while_a_speaker_of_it_is_away(
    mass: MusicAssistant,
) -> None:
    """
    A subwoofer that reports the group of a set joins it while a speaker of the set is away.

    The record of the set stands for the speaker that reports nothing.
    """
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left", group=_reported("front_left"))
    await _add_speaker(
        sendspin, RIGHT, "Kitchen right", group=_reported("front_right"), as_player=False
    )
    await _wait_for_found_set(sendspin)
    found = _found_set(sendspin)
    assert found is not None
    assert found.player is not None
    await _wait_for(lambda: {LEFT, RIGHT} <= _group_client_ids(found))
    _go_away(sendspin, RIGHT)

    await _add_speaker(sendspin, SUB, "Kitchen sub", group=_reported("lfe"), as_player=False)

    await _wait_for(lambda: SUB in _group_client_ids(found))
    assert found.player.channel_layout == ChannelLayout.LAYOUT_2_1
    assert _speakers_of(mass, found) == {
        "speaker_1_client_id": LEFT,
        "speaker_1_channel": ["front_left"],
        "speaker_2_client_id": RIGHT,
        "speaker_2_channel": ["front_right"],
        "speaker_3_client_id": SUB,
        "speaker_3_channel": ["lfe"],
    }


async def test_a_center_speaker_and_a_subwoofer_that_report_a_group_become_a_1_1_player(
    mass: MusicAssistant,
) -> None:
    """A center speaker and a subwoofer that report one group become a 1.1 player."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, CENTER, "Kitchen center", group=_reported("front_center"))
    await _add_speaker(sendspin, SUB, "Kitchen sub", group=_reported("lfe"), as_player=False)

    await _wait_for_found_set(sendspin)
    found = _found_set(sendspin)
    assert found is not None
    assert found.player is not None
    assert found.player.channel_layout == ChannelLayout.LAYOUT_1_1


async def test_a_speaker_that_reports_left_and_right_with_a_subwoofer_becomes_a_2_1_player(
    mass: MusicAssistant,
) -> None:
    """A speaker that reports left and right in one group with a subwoofer forms a 2.1 player."""
    sendspin = _sendspin(mass)
    await _add_speaker(
        sendspin, CENTER, "Kitchen center", group=_reported("front_left", "front_right")
    )
    await _add_speaker(sendspin, SUB, "Kitchen sub", group=_reported("lfe"), as_player=False)

    await _wait_for_found_set(sendspin)
    found = _found_set(sendspin)
    assert found is not None
    assert found.player is not None
    assert found.player.channel_layout == ChannelLayout.LAYOUT_2_1
    values = (mass.config.get_protocol_record(found.protocol_id) or {})["values"]
    assert values["speaker_1_channel"] == ["front_left", "front_right"]
    assert _plays(sendspin, CENTER) == (found.protocol_id, None, True)


async def test_a_one_channel_speaker_that_reports_left_and_right_is_left_as_it_is(
    mass: MusicAssistant,
) -> None:
    """A speaker that takes one channel only and reports left and right forms no set."""
    sendspin = _sendspin(mass)
    await _add_speaker(
        sendspin,
        CENTER,
        "Kitchen center",
        group=_reported("front_left", "front_right"),
        formats=[MONO_FORMAT],
    )
    await _add_speaker(sendspin, SUB, "Kitchen sub", group=_reported("lfe"))

    await _assert_no_set_found(mass, sendspin, CENTER, SUB)


async def test_a_set_found_without_a_name_is_named_after_its_speakers(
    mass: MusicAssistant,
) -> None:
    """
    A set its speakers report without a name is named after them.

    The speakers keep the group as they report it: reading a set stores nothing on them.
    """
    sendspin = _sendspin(mass)
    left = await _add_speaker(
        sendspin, LEFT, "Kitchen left", stores_group=True, group=_reported("front_left", name=None)
    )
    right = await _add_speaker(
        sendspin,
        RIGHT,
        "Kitchen right",
        stores_group=True,
        group=_reported("front_right", name=None),
        as_player=False,
    )

    await _wait_for_found_set(sendspin)
    found = _found_set(sendspin)
    assert found is not None
    assert found.player is not None
    assert found.player.name == "Kitchen left + Kitchen right"
    await _wait_for(lambda: {LEFT, RIGHT} <= _group_client_ids(found))
    await asyncio.sleep(0.2)
    assert (left.group_commands, right.group_commands) == ([], [])
    assert left.multichannel_group == _reported("front_left", name=None)


async def test_speakers_that_report_a_set_under_different_names_keep_the_name_they_report(
    mass: MusicAssistant,
) -> None:
    """
    A found set takes the first name its speakers report, and stores it on none of them.

    A speaker of it that connects again gets nothing either.
    """
    sendspin = _sendspin(mass)
    left = await _add_speaker(
        sendspin, LEFT, "Kitchen left", stores_group=True, group=_reported("front_left")
    )
    right = await _add_speaker(
        sendspin,
        RIGHT,
        "Kitchen right",
        stores_group=True,
        group=_reported("front_right", name="Lounge"),
        as_player=False,
    )
    await _wait_for_found_set(sendspin)
    found = _found_set(sendspin)
    assert found is not None
    assert found.player is not None
    assert found.player.name == "Living room"
    await _wait_for(lambda: {LEFT, RIGHT} <= _group_client_ids(found))

    _go_away(sendspin, RIGHT)
    _come_back(sendspin, RIGHT)

    await _wait_for(lambda: found.plays_with(RIGHT) and RIGHT not in found._joining)
    await asyncio.sleep(0.2)
    assert (left.group_commands, right.group_commands) == ([], [])
    assert right.multichannel_group == _reported("front_right", name="Lounge")


@pytest.mark.parametrize("name", [None, "Lounge"], ids=["no name", "another name"])
async def test_a_subwoofer_that_reports_the_group_of_a_set_under_another_name_joins_it_as_it_is(
    mass: MusicAssistant, name: str | None
) -> None:
    """A subwoofer that joins a found set keeps the group it reports, whatever its name."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left", group=_reported("front_left"))
    await _add_speaker(
        sendspin, RIGHT, "Kitchen right", group=_reported("front_right"), as_player=False
    )
    await _wait_for_found_set(sendspin)
    found = _found_set(sendspin)
    assert found is not None
    assert found.player is not None

    sub = await _add_speaker(
        sendspin,
        SUB,
        "Kitchen sub",
        stores_group=True,
        group=_reported("lfe", name=name),
        as_player=False,
    )

    await _wait_for(lambda: SUB in _group_client_ids(found))
    await asyncio.sleep(0.2)
    assert found.player.channel_layout == ChannelLayout.LAYOUT_2_1
    assert sub.group_commands == []
    assert sub.multichannel_group == _reported("lfe", name=name)


async def _find_set_named_differently(
    sendspin: SendspinProvider,
) -> tuple[SendspinMultiChannelPlayer, _SpeakerRole, _SpeakerRole]:
    """Let a left and a right speaker report one group, as Living room and as Lounge."""
    left = await _add_speaker(
        sendspin, LEFT, "Kitchen left", stores_group=True, group=_reported("front_left")
    )
    right = await _add_speaker(
        sendspin,
        RIGHT,
        "Kitchen right",
        stores_group=True,
        group=_reported("front_right", name="Lounge"),
        as_player=False,
    )
    await _wait_for_found_set(sendspin)
    found = _found_set(sendspin)
    assert found is not None
    await _wait_for(lambda: {LEFT, RIGHT} <= _group_client_ids(found))
    return found, left, right


async def test_a_subwoofer_added_here_to_a_found_set_gives_each_speaker_the_name_of_the_set(
    mass: MusicAssistant,
) -> None:
    """
    A speaker added to a set here is a change made here: each speaker gets the name of the set.

    A speaker that reports the group under that name already gets nothing.
    """
    sendspin = _sendspin(mass)
    found, left, right = await _find_set_named_differently(sendspin)
    assert found.player is not None
    sub = await _add_speaker(sendspin, SUB, "Kitchen sub", stores_group=True)

    await mass.players.add_multi_channel_speaker(
        found.player.player_id, _player_id(sendspin, SUB), SpeakerChannel.LFE
    )

    await _wait_for(lambda: SUB in _group_client_ids(found))
    await asyncio.sleep(0.2)
    assert left.group_commands == []
    assert right.group_commands == [_reported("front_right")]
    assert sub.group_commands == [_reported("lfe")]


async def test_a_subwoofer_that_joins_a_found_set_from_its_report_leaves_each_speaker_its_name(
    mass: MusicAssistant,
) -> None:
    """A speaker that joins a set from the group it reports is no change made here."""
    sendspin = _sendspin(mass)
    found, left, right = await _find_set_named_differently(sendspin)

    sub = await _add_speaker(
        sendspin,
        SUB,
        "Kitchen sub",
        stores_group=True,
        group=_reported("lfe", name="Den"),
        as_player=False,
    )

    await _wait_for(lambda: SUB in _group_client_ids(found))
    await asyncio.sleep(0.2)
    assert (left.group_commands, right.group_commands, sub.group_commands) == ([], [], [])
    assert right.multichannel_group == _reported("front_right", name="Lounge")


async def test_two_speakers_that_report_the_group_of_a_set_join_it_together(
    mass: MusicAssistant,
) -> None:
    """
    Speakers that only together make up a layout with a found set join it in one go.

    The first of them to report changes nothing, and nothing is stored on a speaker.
    """
    sendspin = _sendspin(mass)
    found, left, right = await _find_set_named_differently(sendspin)
    assert found.player is not None
    saved: list[MassEvent] = []
    mass.subscribe(saved.append, EventType.PLAYER_CONFIG_UPDATED, found.player.player_id)

    # the names a speaker stores the surround pair of a set without rear speakers under
    side_left = await _add_speaker(
        sendspin, CENTER, "Kitchen surround left", stores_group=True, group=_reported("back_left")
    )
    await asyncio.sleep(0.3)
    assert sendspin.multi_channel_player_of(CENTER) is None
    assert saved == []
    side_right = await _add_speaker(
        sendspin,
        SUB,
        "Kitchen surround right",
        stores_group=True,
        group=_reported("back_right"),
        as_player=False,
    )

    await _wait_for(lambda: {CENTER, SUB} <= _group_client_ids(found))
    await asyncio.sleep(0.2)
    assert found.player.channel_layout == ChannelLayout.LAYOUT_4_0
    assert [list(event.data.values).count("speaker_4_channel_setting") for event in saved] == [1]
    assert _speakers_of(mass, found) == {
        "speaker_1_client_id": LEFT,
        "speaker_1_channel": ["front_left"],
        "speaker_2_client_id": RIGHT,
        "speaker_2_channel": ["front_right"],
        "speaker_3_client_id": CENTER,
        "speaker_3_channel": ["side_left"],
        "speaker_4_client_id": SUB,
        "speaker_4_channel": ["side_right"],
    }
    assert [role.group_commands for role in (left, right, side_left, side_right)] == [
        [],
        [],
        [],
        [],
    ]


async def test_a_speaker_that_reports_its_set_under_another_name_gets_the_record_only_for_channels(
    mass: MusicAssistant,
) -> None:
    """
    A speaker of a found set that another server renames keeps the group it reports.

    One that reports other channels gets the group of its set: the record of the set wins.
    """
    sendspin = _sendspin(mass)
    left = await _add_speaker(
        sendspin, LEFT, "Kitchen left", stores_group=True, group=_reported("front_left")
    )
    await _add_speaker(
        sendspin,
        RIGHT,
        "Kitchen right",
        stores_group=True,
        group=_reported("front_right"),
        as_player=False,
    )
    await _wait_for_found_set(sendspin)
    found = _found_set(sendspin)
    assert found is not None
    await _wait_for(lambda: {LEFT, RIGHT} <= _group_client_ids(found))

    left.report_group(_reported("front_left", name="Lounge"))
    await asyncio.sleep(0.2)
    assert left.group_commands == []

    left.report_group(_reported("front_right", name="Lounge"))
    await _wait_for(lambda: len(left.group_commands) == 1)
    assert left.group_commands == [_reported("front_left")]


async def test_a_found_set_renamed_here_is_stored_under_its_new_name(mass: MusicAssistant) -> None:
    """A change of a found set made here reaches its speakers, with the name of the set."""
    sendspin = _sendspin(mass)
    left = await _add_speaker(
        sendspin, LEFT, "Kitchen left", stores_group=True, group=_reported("front_left")
    )
    right = await _add_speaker(
        sendspin,
        RIGHT,
        "Kitchen right",
        stores_group=True,
        group=_reported("front_right"),
        as_player=False,
    )
    await _wait_for_found_set(sendspin)
    found = _found_set(sendspin)
    assert found is not None
    assert found.player is not None
    await _wait_for(lambda: {LEFT, RIGHT} <= _group_client_ids(found))

    await mass.config.save_player_config(found.player.player_id, {"name": "Den"})

    await _wait_for(lambda: len(left.group_commands) == 1 and len(right.group_commands) == 1)
    assert left.group_commands == [_reported("front_left", name="Den")]
    assert right.group_commands == [_reported("front_right", name="Den")]


async def test_a_lone_speaker_that_reports_a_group_stays_a_player_of_its_own(
    mass: MusicAssistant,
) -> None:
    """
    A speaker whose partner is not connected is a player of its own and gets nothing.

    That holds also while the server knows its partner from an earlier connection.
    """
    sendspin = _sendspin(mass)
    right = await _add_speaker(
        sendspin, RIGHT, "Kitchen right", stores_group=True, group=_reported("front_right")
    )
    _go_away(sendspin, RIGHT)
    left = await _add_speaker(
        sendspin, LEFT, "Kitchen left", stores_group=True, group=_reported("front_left")
    )

    await _assert_no_set_found(mass, sendspin, LEFT)
    assert (left.group_commands, right.group_commands) == ([], [])


@pytest.mark.parametrize(
    ("left_group", "right_group"),
    [
        pytest.param(_reported("front_left"), _reported("front_left"), id="one channel twice"),
        pytest.param(_reported("front_left"), _reported("back_left"), id="no layout"),
        pytest.param(
            _reported("front_left"), _reported("front_wide_left"), id="a channel of a newer spec"
        ),
        pytest.param(
            _reported("front_left", "front_right"),
            _reported("front_right"),
            id="two speakers on one client",
        ),
        pytest.param(
            _reported("front_left"),
            _reported("front_right", group_id="H" * 43),
            id="two group ids",
        ),
    ],
)
async def test_speakers_whose_reports_make_up_no_set_stay_as_they_are(
    mass: MusicAssistant, left_group: MultichannelGroup, right_group: MultichannelGroup
) -> None:
    """Speakers whose reported groups make up no set are players of their own and get nothing."""
    sendspin = _sendspin(mass)
    left = await _add_speaker(sendspin, LEFT, "Kitchen left", stores_group=True, group=left_group)
    right = await _add_speaker(
        sendspin, RIGHT, "Kitchen right", stores_group=True, group=right_group, as_player=False
    )

    await _assert_no_set_found(mass, sendspin, LEFT, RIGHT)
    assert mass.config.get_protocol_record(f"{MULTI_CHANNEL_ID_PREFIX}{'H' * 43}") is None
    assert (left.group_commands, right.group_commands) == ([], [])


async def test_more_speakers_on_a_channel_than_a_layout_has_make_up_no_set(
    mass: MusicAssistant,
) -> None:
    """A third speaker that reports a channel of a group the others make up keeps them apart."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left", group=_reported("front_left"))
    await _add_speaker(sendspin, DEN, "Den", group=_reported("front_left"))
    await _add_speaker(
        sendspin, RIGHT, "Kitchen right", group=_reported("front_right"), as_player=False
    )

    await _assert_no_set_found(mass, sendspin, LEFT, DEN, RIGHT)


async def test_a_speaker_of_another_set_that_reports_a_group_keeps_that_group_apart(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A group that a speaker of a set reports as well forms no set while that speaker is taken.

    Combining is not even tried.
    """
    sendspin = _sendspin(mass)
    player, left, _ = await _compose(mass, sendspin)
    create = AsyncMock()
    monkeypatch.setattr(sendspin, "create_multi_channel_player", create)
    # set up on the speaker itself, which does not let a server store its group
    left.report_group(_reported("front_left"))

    await _add_speaker(sendspin, DEN, "Den", group=_reported("front_right"))

    await _assert_no_set_found(mass, sendspin, DEN)
    create.assert_not_awaited()
    assert sendspin.multi_channel_player_of(LEFT) == _set_of(sendspin, player).protocol_id


async def test_a_found_set_taken_apart_while_its_speakers_are_away_stays_apart(
    mass: MusicAssistant,
) -> None:
    """Speakers that come back with the group of a set taken apart lose it and stay apart."""
    sendspin = _sendspin(mass)
    left = await _add_speaker(
        sendspin, LEFT, "Kitchen left", stores_group=True, group=_reported("front_left")
    )
    right = await _add_speaker(
        sendspin,
        RIGHT,
        "Kitchen right",
        stores_group=True,
        group=_reported("front_right"),
        as_player=False,
    )
    await _wait_for_found_set(sendspin)
    found = _found_set(sendspin)
    assert found is not None
    assert found.player is not None
    _go_away(sendspin, LEFT)
    _go_away(sendspin, RIGHT)
    await mass.players.remove(found.player.player_id)
    await _wait_for(
        lambda: (
            _released(mass, sendspin)
            == {LEFT: {ELSEWHERE: RELEASED_TO_CLEAR}, RIGHT: {ELSEWHERE: RELEASED_TO_CLEAR}}
        )
    )

    _come_back(sendspin, LEFT)
    _come_back(sendspin, RIGHT)

    await _wait_for(lambda: left.group_commands == [None] and right.group_commands == [None])
    await _assert_no_set_found(mass, sendspin, LEFT, RIGHT)
    await _wait_for(
        lambda: (
            _released(mass, sendspin)
            == {LEFT: {ELSEWHERE: RELEASED_LET_GO}, RIGHT: {ELSEWHERE: RELEASED_LET_GO}}
        )
    )


async def test_a_set_set_up_on_its_speakers_and_taken_apart_stays_apart_also_after_a_restart(
    mass: MusicAssistant,
) -> None:
    """
    Speakers that keep reporting the group of a set taken apart stay players of their own.

    They keep the group, as they do not let a server remove it, and are never combined into
    it again, also not after a restart.
    """
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left", group=_reported("front_left"))
    await _add_speaker(
        sendspin, RIGHT, "Kitchen right", group=_reported("front_right"), as_player=False
    )
    await _wait_for_found_set(sendspin)
    found = _found_set(sendspin)
    assert found is not None
    assert found.player is not None

    await _remove_set(mass, sendspin, found.player)

    await _assert_no_set_found(mass, sendspin, LEFT, RIGHT)
    assert _released(mass, sendspin) == {
        LEFT: {ELSEWHERE: RELEASED_TO_CLEAR},
        RIGHT: {ELSEWHERE: RELEASED_TO_CLEAR},
    }
    instance_id = sendspin.instance_id
    await mass.unload_provider(instance_id)
    await mass.load_provider(instance_id)
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left", group=_reported("front_left"))
    await _add_speaker(sendspin, RIGHT, "Kitchen right", group=_reported("front_right"))
    await _assert_no_set_found(mass, sendspin, LEFT, RIGHT)


async def test_a_subwoofer_does_not_bring_back_the_speakers_of_a_set_taken_apart(
    mass: MusicAssistant,
) -> None:
    """A subwoofer that reports the group of a set taken apart forms no set with its speakers."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left", group=_reported("front_left"))
    await _add_speaker(
        sendspin, RIGHT, "Kitchen right", group=_reported("front_right"), as_player=False
    )
    await _wait_for_found_set(sendspin)
    found = _found_set(sendspin)
    assert found is not None
    assert found.player is not None
    await _remove_set(mass, sendspin, found.player)

    await _add_speaker(sendspin, SUB, "Kitchen sub", group=_reported("lfe"), as_player=False)

    await _assert_no_set_found(mass, sendspin, LEFT, RIGHT, SUB)


async def test_a_subwoofer_removed_from_a_found_set_does_not_join_it_again(
    mass: MusicAssistant,
) -> None:
    """A subwoofer removed from a set it still reports the group of stays a player of its own."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left", group=_reported("front_left"))
    await _add_speaker(
        sendspin, RIGHT, "Kitchen right", group=_reported("front_right"), as_player=False
    )
    await _wait_for_found_set(sendspin)
    await _add_speaker(sendspin, SUB, "Kitchen sub", group=_reported("lfe"), as_player=False)
    found = _found_set(sendspin)
    assert found is not None
    assert found.player is not None
    await _wait_for(lambda: SUB in _group_client_ids(found))

    await mass.players.remove_multi_channel_speaker(found.player.player_id, 3)
    await _wait_for(
        lambda: (protocol := sendspin.get_protocol(SUB)) is not None and protocol.player is not None
    )
    _go_away(sendspin, SUB)
    _come_back(sendspin, SUB)

    await asyncio.sleep(0.3)
    assert sendspin.multi_channel_player_of(SUB) is None
    assert found.player.channel_layout == ChannelLayout.STEREO
    assert _released(mass, sendspin) == {SUB: {ELSEWHERE: RELEASED_TO_CLEAR}}


async def test_a_set_set_up_on_its_speakers_stays_apart_after_they_were_combined_by_hand(
    mass: MusicAssistant,
) -> None:
    """
    Speakers let go of two sets while they report the first one stay apart from both.

    The set they report was taken apart, then they were combined by hand and taken apart again.
    """
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left", group=_reported("front_left"))
    await _add_speaker(
        sendspin, RIGHT, "Kitchen right", group=_reported("front_right"), as_player=False
    )
    await _wait_for_found_set(sendspin)
    found = _found_set(sendspin)
    assert found is not None
    assert found.player is not None
    await _remove_set(mass, sendspin, found.player)
    by_hand = await mass.players.create_multi_channel_player(
        "sendspin",
        "Den",
        {
            _player_id(sendspin, LEFT): SpeakerChannel.FRONT_LEFT,
            _player_id(sendspin, RIGHT): SpeakerChannel.FRONT_RIGHT,
        },
    )
    by_hand_id = _group_id(by_hand)

    await _remove_set(mass, sendspin, by_hand)
    _go_away(sendspin, LEFT)
    _come_back(sendspin, LEFT)

    await _assert_no_set_found(mass, sendspin, LEFT, RIGHT)
    assert _released(mass, sendspin) == {
        LEFT: {ELSEWHERE: RELEASED_TO_CLEAR, by_hand_id: RELEASED_LET_GO},
        RIGHT: {ELSEWHERE: RELEASED_TO_CLEAR, by_hand_id: RELEASED_LET_GO},
    }


async def test_a_set_found_that_fails_to_combine_leaves_its_speakers_as_they_were(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Speakers whose set fails to combine keep their group and are players of their own again.

    Nothing of them is kept as let go of a set, and combining them is not tried again.
    """
    sendspin = _sendspin(mass)
    register = MagicMock()
    # the player of the set never registers
    monkeypatch.setattr(sendspin, "_register_virtual_player_client", register)
    monkeypatch.setattr(provider_module, "VIRTUAL_PLAYER_REGISTER_TIMEOUT", 0.2)
    left = await _add_speaker(
        sendspin, LEFT, "Kitchen left", stores_group=True, group=_reported("front_left")
    )
    right = await _add_speaker(
        sendspin,
        RIGHT,
        "Kitchen right",
        stores_group=True,
        group=_reported("front_right"),
        as_player=False,
    )

    await _wait_for(lambda: register.call_count == 1)
    await _wait_for_own_players(sendspin, LEFT, RIGHT)
    await asyncio.sleep(0.5)

    assert register.call_count == 1
    assert mass.config.get_protocol_record(f"{MULTI_CHANNEL_ID_PREFIX}{ELSEWHERE}") is None
    assert (left.group_commands, right.group_commands) == ([], [])
    assert left.multichannel_group == _reported("front_left")
    assert right.multichannel_group == _reported("front_right")
    assert _released(mass, sendspin) == {}


async def test_a_speaker_that_starts_reporting_the_group_of_its_partner_forms_the_set(
    mass: MusicAssistant,
) -> None:
    """A connected speaker whose group is set up while it plays alone forms the set with its partner."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left", group=_reported("front_left"))
    right = await _add_speaker(sendspin, RIGHT, "Kitchen right")
    await asyncio.sleep(0.2)
    assert _found_set(sendspin) is None

    right.report_group(_reported("front_right"))

    await _wait_for_found_set(sendspin)


async def test_a_speaker_that_registers_after_the_check_of_its_connection_forms_the_set(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A speaker whose own player is set up only after its connection was looked at forms the set."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left", group=_reported("front_left"))

    async def _slow_enrichment(_players: Any) -> None:
        await asyncio.sleep(0.3)

    monkeypatch.setattr(sendspin, "_apply_hass_esphome_enrichment", _slow_enrichment)
    await _add_speaker(
        sendspin, RIGHT, "Kitchen right", group=_reported("front_right"), as_player=False
    )

    await _wait_for_found_set(sendspin)


async def test_a_set_found_that_fails_after_taking_its_speakers_is_not_tried_again(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Speakers whose set fails once their own players are gone are players of their own again.

    They keep their group, nothing of them is kept as let go of a set, and combining them is
    not tried again although they register again.
    """
    sendspin = _sendspin(mass)
    take_speakers = SendspinMultiChannelPlayer.take_speakers

    async def _take_and_fail(self: SendspinMultiChannelPlayer, *, rejoin: bool = False) -> None:
        await take_speakers(self, rejoin=rejoin)
        raise RuntimeError("Could not take the speakers")

    monkeypatch.setattr(SendspinMultiChannelPlayer, "take_speakers", _take_and_fail)
    create = AsyncMock(side_effect=sendspin.create_multi_channel_player)
    monkeypatch.setattr(sendspin, "create_multi_channel_player", create)
    left = await _add_speaker(
        sendspin, LEFT, "Kitchen left", stores_group=True, group=_reported("front_left")
    )
    right = await _add_speaker(
        sendspin,
        RIGHT,
        "Kitchen right",
        stores_group=True,
        group=_reported("front_right"),
        as_player=False,
    )

    await _wait_for(lambda: create.await_count == 1)
    await _wait_for_own_players(sendspin, LEFT, RIGHT)
    await asyncio.sleep(0.5)

    assert create.await_count == 1
    assert mass.config.get_protocol_record(f"{MULTI_CHANNEL_ID_PREFIX}{ELSEWHERE}") is None
    assert (left.group_commands, right.group_commands) == ([], [])
    assert _released(mass, sendspin) == {}


async def test_a_found_set_taken_apart_here_stays_apart_when_another_server_stores_it_again(
    mass: MusicAssistant,
) -> None:
    """
    Speakers let go of a set here are left alone when another server stores its group again.

    Nothing is formed and nothing is removed from them, also after a restart.
    """
    sendspin = _sendspin(mass)
    left = await _add_speaker(
        sendspin, LEFT, "Kitchen left", stores_group=True, group=_reported("front_left")
    )
    right = await _add_speaker(
        sendspin,
        RIGHT,
        "Kitchen right",
        stores_group=True,
        group=_reported("front_right"),
        as_player=False,
    )
    await _wait_for_found_set(sendspin)
    found = _found_set(sendspin)
    assert found is not None
    assert found.player is not None
    await _remove_set(mass, sendspin, found.player)
    assert (left.group_commands, right.group_commands) == ([None], [None])
    assert _released(mass, sendspin) == {
        LEFT: {ELSEWHERE: RELEASED_LET_GO},
        RIGHT: {ELSEWHERE: RELEASED_LET_GO},
    }

    for client_id, speaker, channel in ((LEFT, left, "front_left"), (RIGHT, right, "front_right")):
        _go_away(sendspin, client_id)
        # another server that still holds the set stores its group on the speaker again
        speaker.multichannel_group = _reported(channel)
        _come_back(sendspin, client_id)

    await _assert_no_set_found(mass, sendspin, LEFT, RIGHT)
    assert (left.group_commands, right.group_commands) == ([None], [None])
    instance_id = sendspin.instance_id
    await mass.unload_provider(instance_id)
    await mass.load_provider(instance_id)
    sendspin = _sendspin(mass)
    left = await _add_speaker(
        sendspin, LEFT, "Kitchen left", stores_group=True, group=_reported("front_left")
    )
    right = await _add_speaker(
        sendspin, RIGHT, "Kitchen right", stores_group=True, group=_reported("front_right")
    )
    await _assert_no_set_found(mass, sendspin, LEFT, RIGHT)
    assert (left.group_commands, right.group_commands) == ([], [])


async def test_a_subwoofer_removed_here_does_not_join_when_another_server_stores_it_again(
    mass: MusicAssistant,
) -> None:
    """A subwoofer removed from a found set here stays out when another server stores it again."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left", group=_reported("front_left"))
    await _add_speaker(
        sendspin, RIGHT, "Kitchen right", group=_reported("front_right"), as_player=False
    )
    await _wait_for_found_set(sendspin)
    sub = await _add_speaker(
        sendspin, SUB, "Kitchen sub", stores_group=True, group=_reported("lfe"), as_player=False
    )
    found = _found_set(sendspin)
    assert found is not None
    assert found.player is not None
    await _wait_for(lambda: SUB in _group_client_ids(found))
    await mass.players.remove_multi_channel_speaker(found.player.player_id, 3)
    await _wait_for_own_players(sendspin, SUB)
    assert sub.group_commands == [None]
    # the subwoofer answers the removal
    await asyncio.sleep(0)
    assert _released(mass, sendspin) == {SUB: {ELSEWHERE: RELEASED_LET_GO}}

    _go_away(sendspin, SUB)
    # another server that still holds the set stores its group on the subwoofer again
    sub.multichannel_group = _reported("lfe")
    _come_back(sendspin, SUB)

    await asyncio.sleep(0.3)
    assert sendspin.multi_channel_player_of(SUB) is None
    assert found.player.channel_layout == ChannelLayout.STEREO
    assert sub.group_commands == [None]
