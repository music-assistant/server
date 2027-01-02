"""
Multi-channel players of the Sendspin provider.

A multi-channel player combines Sendspin speakers into one player, each speaker playing its own
channels. It is a silent client of the server that leads the Sendspin group its speakers play in,
or follows another leader together with them. Its protocol record holds its speakers, which have
no protocol of their own while they belong to it.
"""

from __future__ import annotations

import asyncio
import base64
import re
import secrets
import time
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, cast, runtime_checkable

from aiosendspin.models.player import MultichannelGroup, MultichannelSpeaker
from aiosendspin.models.types import PlayerCommand
from aiosendspin.server import VolumeChangedEvent
from aiosendspin.server.events import ClientAvailabilityChangedEvent, ClientGroupChangedEvent
from aiosendspin.server.roles.player.events import (
    MultichannelGroupChangedEvent,
    OutputDelayChangedEvent,
)
from aiosendspin.server.roles.player.types import PlayerRoleProtocol
from aiosendspin.util import FRIENDLY_NAME_MAX_BYTES, truncate_utf8
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import (
    ChannelLayout,
    ConfigEntryType,
    PlaybackState,
    PlayerType,
    SpeakerChannel,
)
from music_assistant_models.errors import InvalidDataError

from music_assistant.constants import (
    CONF_CROSSOVER_FREQUENCY,
    CONF_ENTRY_STEREO_SOURCES,
    CONF_HIGH_PASS_MAIN_SPEAKERS,
    CONF_OUTPUT_CHANNELS,
    CONF_PLAYER_PROTOCOLS,
    CONF_STEREO_SOURCES,
    CONF_SUBWOOFER_LEVEL,
    CONF_SUBWOOFER_OWN_CROSSOVER,
    CROSSOVER_FREQUENCIES,
    DEFAULT_CROSSOVER_FREQUENCY,
    DEFAULT_HIGH_PASS_MAIN_SPEAKERS,
    DEFAULT_SUBWOOFER_LEVEL,
    DEFAULT_SUBWOOFER_OWN_CROSSOVER,
)
from music_assistant.helpers.ffmpeg import get_layout_stream_channels

from .constants import (
    CONF_SENDSPIN_STATIC_DELAY,
    CONF_SPEAKER_CHANNEL,
    CONF_SPEAKER_CHANNEL_SETTING,
    CONF_SPEAKER_CLIENT_ID,
    CONF_SPEAKER_DISPLAY_NAME,
    CONF_SPEAKER_NAME,
    CONF_SPEAKER_OUTPUT_DELAY,
    CONF_SPEAKER_STATE,
    DEFAULT_SENDSPIN_STATIC_DELAY,
    MULTI_CHANNEL_ID_PREFIX,
)
from .player import CONF_ENTRY_SMOOTH_TRANSITIONS, SendspinPlayer

if TYPE_CHECKING:
    from collections.abc import Callable

    from aiosendspin.models import AudioCodec
    from aiosendspin.models.core import ClientHelloPayload
    from aiosendspin.server import ClientEvent, SendspinGroup
    from aiosendspin.server.audio import AudioFormat as SendspinAudioFormat
    from aiosendspin.server.client import SendspinClient
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.models.player import Player

    from .playback import SendspinPlaybackSession
    from .provider import SendspinProvider

_FRONT_PAIR = (SpeakerChannel.FRONT_LEFT, SpeakerChannel.FRONT_RIGHT)
# the surround pair of a player; next to it a player with rear speakers has the rear pair
_SIDE_PAIR = (SpeakerChannel.SIDE_LEFT, SpeakerChannel.SIDE_RIGHT)
_REAR_PAIR = (SpeakerChannel.BACK_LEFT, SpeakerChannel.BACK_RIGHT)
# The channels of each layout a multi-channel player can have, in the order they are shown.
# This is every layout that is served: making a player, the choices of its settings and the
# reading of a group that speakers report all follow from it.
LAYOUT_CHANNELS: dict[ChannelLayout, tuple[SpeakerChannel, ...]] = {
    ChannelLayout.STEREO: _FRONT_PAIR,
    ChannelLayout.LAYOUT_2_1: (*_FRONT_PAIR, SpeakerChannel.LFE),
    ChannelLayout.LAYOUT_1_1: (SpeakerChannel.FRONT_CENTER, SpeakerChannel.LFE),
    ChannelLayout.LAYOUT_3_0: (*_FRONT_PAIR, SpeakerChannel.FRONT_CENTER),
    ChannelLayout.LAYOUT_3_1: (*_FRONT_PAIR, SpeakerChannel.FRONT_CENTER, SpeakerChannel.LFE),
    ChannelLayout.LAYOUT_4_0: (*_FRONT_PAIR, *_SIDE_PAIR),
    ChannelLayout.LAYOUT_4_1: (*_FRONT_PAIR, SpeakerChannel.LFE, *_SIDE_PAIR),
    ChannelLayout.LAYOUT_5_0: (*_FRONT_PAIR, SpeakerChannel.FRONT_CENTER, *_SIDE_PAIR),
    ChannelLayout.LAYOUT_5_1: (
        *_FRONT_PAIR,
        SpeakerChannel.FRONT_CENTER,
        SpeakerChannel.LFE,
        *_SIDE_PAIR,
    ),
    ChannelLayout.LAYOUT_7_1: (
        *_FRONT_PAIR,
        SpeakerChannel.FRONT_CENTER,
        SpeakerChannel.LFE,
        *_SIDE_PAIR,
        *_REAR_PAIR,
    ),
}
# The channels of a speaker that plays the left and right channel of a stereo stream.
STEREO_PAIR = _FRONT_PAIR
# A speaker stores the surround pair of a player without rear speakers under the names of the
# rear pair, as the Sendspin spec names the surround pair of 5.1.
_SIDE_PAIR_STORED_AS = dict(zip(_SIDE_PAIR, _REAR_PAIR, strict=True))
# The separator of the channels of a speaker in the value of its channel setting.
CHANNEL_SEPARATOR = "||"
# The subwoofer levels (dB) a player with a subwoofer offers.
SUBWOOFER_LEVEL_RANGE = (-12, 0)
# A stored value of one speaker of a multi-channel player, by the number of the speaker.
SPEAKER_KEY = re.compile(r"^speaker_(?P<number>\d+)_(?P<field>.+)$")
# Seconds a speaker that connected again has to report the state it kept, before it takes the
# volume of its player.
SPEAKER_JOIN_GRACE = 2.0
# Delay to let the changes of several speakers end in one restart of the playback.
CHANNEL_CHANGE_DEBOUNCE = 1.0
# Seconds a speaker that changed group has to settle, as a move passes through a solo group.
SPEAKER_GROUP_SETTLE = 0.5
# Seconds within which a speaker reports a level or delay it got, if it reports it at all.
UNREPORTED_EXPIRY = 5.0


@dataclass(frozen=True, slots=True)
class SetSpeaker:
    """A speaker of a multi-channel player, as the record of the player holds it."""

    number: int
    client_id: str
    name: str
    # in the order of the channels in the stream of the speaker
    channels: tuple[SpeakerChannel, ...]

    @property
    def is_subwoofer(self) -> bool:
        """Return whether the speaker plays the LFE channel alone, so no music by itself."""
        return self.channels == (SpeakerChannel.LFE,)

    @property
    def takes_bass(self) -> bool:
        """Return whether the speaker plays the LFE channel, alone or next to a main channel."""
        return SpeakerChannel.LFE in self.channels


@dataclass(frozen=True, slots=True)
class SpeakerOutput:
    """What a client plays, and with the output settings of which protocol."""

    # its own protocol, or the multi-channel player it is a speaker of
    protocol_id: str
    # in the order of its stream; None for every channel of a stereo stream
    channels: tuple[SpeakerChannel, ...] | None = None
    # whether the subwoofer of its multi-channel player takes the bass
    with_subwoofer: bool = False
    # For a speaker of a multi-channel player with a centre, surround or rear speakers: the
    # channel count it is sent, the layout of that player, and how that plays a stereo source.
    wire_channels: int | None = None
    layout: ChannelLayout | None = None
    stereo_sources: str | None = None

    @property
    def player_channels(self) -> tuple[SpeakerChannel, ...] | None:
        """Return every channel the multi-channel player of such a speaker has a speaker for."""
        return LAYOUT_CHANNELS[self.layout] if self.layout is not None else None


@dataclass(frozen=True, slots=True)
class StreamSetup:
    """What a multi-channel player is streamed as: what each speaker plays, and the bass."""

    # the layout of a player with a centre, surround or rear speakers, None for a player that
    # plays in a stereo stream
    layout: ChannelLayout | None
    # The channels each speaker plays, by client id. In a stereo stream None for every
    # channel, and for a subwoofer that is away.
    channels: Mapping[str, tuple[SpeakerChannel, ...] | None]
    # the channel count each speaker of a player with a layout is sent, by client id
    wire_channels: Mapping[str, int]
    with_subwoofer: bool
    crossover: tuple[Any, ...]
    stereo_sources: str | None


@runtime_checkable
class GroupStoringRole(Protocol):
    """The player role of a speaker that reports the multichannel group it belongs to."""

    @property
    def multichannel_group(self) -> MultichannelGroup | None:
        """Return the multichannel group the speaker reports, None for none."""

    @property
    def state_supported_commands(self) -> list[PlayerCommand]:
        """Return the player commands the speaker accepts."""

    def set_multichannel_group(self, group: MultichannelGroup | None) -> None:
        """Store a multichannel group on the speaker, or remove it with None."""


def new_group_id() -> str:
    """Return a new group id: 32 random bytes in base64url without padding."""
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()


def group_id_of(protocol_id: str) -> str:
    """
    Return the group id of a multi-channel player.

    :param protocol_id: The id of the protocol of the multi-channel player.
    """
    return protocol_id.removeprefix(MULTI_CHANNEL_ID_PREFIX)


def reported_group(client: SendspinClient) -> MultichannelGroup | None:
    """
    Return the multichannel group a client reports, as it reported it last.

    :param client: The client.
    :return: The group, or None when it reports none.
    """
    role = _group_storing_role(client)
    return role.multichannel_group if role is not None else None


def group_store(client: SendspinClient) -> GroupStoringRole | None:
    """
    Return the player role through which a server stores the group of a connected client.

    :param client: The client.
    :return: The role, or None while the client is not connected or does not let a server
        store its group.
    """
    role = _group_storing_role(client)
    if (
        not client.is_connected
        or role is None
        or PlayerCommand.SET_MULTICHANNEL_GROUP not in role.state_supported_commands
    ):
        return None
    return role


def layout_of(speaker_channels: Iterable[Sequence[SpeakerChannel]]) -> ChannelLayout | None:
    """
    Return the layout that speakers on these channels make up, None for no known layout.

    The speakers make up a layout when they are at least two and play each channel of it once.

    :param speaker_channels: The channels of each speaker.
    """
    speaker_channels = list(speaker_channels)
    if len(speaker_channels) < 2:
        return None
    channels = sorted(channel for channels in speaker_channels for channel in channels)
    for layout, layout_channels in LAYOUT_CHANNELS.items():
        if channels == sorted(layout_channels):
            return layout
    return None


def plays_in_layout(layout: ChannelLayout | None) -> bool:
    """
    Return whether speakers in a layout play in a 5.1 or 7.1 stream, each its own channels.

    That is a layout with a centre, surround or rear speakers. A stereo pair and a player
    with a subwoofer alone play in a stereo stream.

    :param layout: The layout, None for none.
    """
    return layout is not None and get_layout_stream_channels(layout) is not None


def split_fits(layout: ChannelLayout | None, channels: Sequence[SpeakerChannel]) -> bool:
    """
    Return whether one speaker can hold these channels of a layout.

    Any of them in a layout with a centre, surround or rear speakers. In a stereo stream a
    speaker plays one channel, or front left and right.

    :param layout: The layout the speakers make together.
    :param channels: The channels of the speaker, in the order of its stream.
    """
    return plays_in_layout(layout) or len(channels) == 1 or tuple(channels) == STEREO_PAIR


def stored_channel_names(
    channels: Iterable[SpeakerChannel], layout: ChannelLayout | None
) -> list[str]:
    """
    Return the names a speaker stores its channels under in the group of its set.

    The surround pair goes by the names of the rear pair in a set without rear speakers, as
    the Sendspin spec names the surround pair of 5.1, and by its own names next to them.

    :param channels: The channels of the speaker, in the order of its stream.
    :param layout: The layout the speakers of the set make together.
    """
    if _has_rear_pair(layout):
        return [channel.value for channel in channels]
    return [_SIDE_PAIR_STORED_AS.get(channel, channel).value for channel in channels]


def report_agrees(
    reported: MultichannelGroup | None, group: MultichannelGroup, layout: ChannelLayout | None
) -> bool:
    """
    Return whether the group a speaker reports is the group of its set, whatever its name.

    In a set without rear speakers the names of the side pair and of the rear pair both
    stand for its surround pair.

    :param reported: The group the speaker reports, None for none.
    :param group: The group of the set for that speaker.
    :param layout: The layout the speakers of the set make together.
    """
    if reported is None or reported.id != group.id:
        return False
    literal = _has_rear_pair(layout)
    return _read_names(reported, literal=literal) == _read_names(group, literal=literal)


def read_reported_set(
    record: Iterable[SetSpeaker], reports: Mapping[str, MultichannelGroup]
) -> dict[str, tuple[SpeakerChannel, ...]] | None:
    """
    Return the speakers of the set that a group makes up, read as a whole.

    Those are the speakers its record holds and every other speaker that reports the group.
    A speaker of the record whose report differs from the record has the channels of the
    record. The names of the side pair and of the rear pair are read once for all reports:
    as two pairs when the reports hold both or the record holds a rear speaker that does not
    report, else both as the surround pair. So a set with rear speakers whose surround
    speakers report later is first read without them, and its speakers get other channels
    once they do.

    :param record: The speakers the record of the set holds, none for a group without a set.
    :param reports: The group each connected client reports, by client id.
    :return: The channels of each speaker by client id, the speakers of the record first and
        the other ones after them in the order of the layout, or None when they make up no
        layout.
    """
    held = {speaker.client_id: speaker.channels for speaker in record}
    record_literal = _has_rear_pair(layout_of(held.values()))
    # the reports that count: a speaker of the record reports what the record holds
    counted = {
        client_id: group
        for client_id, group in reports.items()
        if client_id not in held or _read_names(group, literal=record_literal) == held[client_id]
    }
    reported_names = {speaker.channel for group in counted.values() for speaker in group.speakers}
    literal = (
        {channel.value for channel in _REAR_PAIR} & reported_names
        and {channel.value for channel in _SIDE_PAIR} & reported_names
    ) or any(
        channel in _REAR_PAIR
        for client_id, channels in held.items()
        if client_id not in counted
        for channel in channels
    )
    speakers = {
        client_id: _read_names(counted[client_id], literal=bool(literal))
        if client_id in counted
        else channels
        for client_id, channels in held.items()
    }
    others = {
        client_id: _read_names(group, literal=bool(literal))
        for client_id, group in counted.items()
        if client_id not in held
    }
    if (layout := layout_of([*speakers.values(), *others.values()])) is None:
        return None
    order = LAYOUT_CHANNELS[layout]
    return speakers | dict(sorted(others.items(), key=lambda item: order.index(item[1][0])))


def takes_channels(client: SendspinClient, count: int) -> bool:
    """
    Return whether a client takes audio of a channel count, which it needs to play that many.

    :param client: The client.
    :param count: The channel count.
    """
    return any(fmt.channels == count for fmt in _supported_formats(client))


def playable_channel_counts(client: SendspinClient) -> list[int]:
    """
    Return how many channels of a set a client can play together, each count in ascending order.

    :param client: The client.
    """
    # one channel needs no format of its own: a wider stream then carries it
    return sorted({1, *(fmt.channels for fmt in _supported_formats(client))})


def stored_speakers(values: Mapping[str, Any]) -> list[SetSpeaker]:
    """
    Return the speakers in the stored values of a multi-channel player.

    :param values: The stored values of the protocol of the multi-channel player.
    """
    speakers: list[SetSpeaker] = []
    number = 1
    while isinstance(client_id := values.get(CONF_SPEAKER_CLIENT_ID.format(n=number)), str):
        name = values.get(CONF_SPEAKER_NAME.format(n=number))
        channels = values.get(CONF_SPEAKER_CHANNEL.format(n=number))
        speakers.append(
            SetSpeaker(
                number=number,
                client_id=client_id,
                name=name if isinstance(name, str) else client_id,
                # an older record holds the one channel of a speaker as a string
                channels=tuple(
                    SpeakerChannel(str(channel))
                    for channel in (channels if isinstance(channels, list) else [channels])
                ),
            )
        )
        number += 1
    return speakers


class SendspinMultiChannelPlayer(SendspinPlayer):
    """
    A player made of Sendspin speakers, each of which plays its own channels.

    One volume and one DSP apply to the whole player. The speaker on the LFE is its
    subwoofer, which in a player with a centre, surround or rear speakers can play a main
    channel next to it. While the subwoofer is away the main speakers play the full range.
    While a main speaker is away, the other main speakers of a stereo pair or a player with
    a subwoofer alone play every channel; in a player with a centre, surround or rear
    speakers each speaker keeps its own channels.
    """

    _speakers: tuple[SetSpeaker, ...] = ()
    _streamed_setup = StreamSetup(None, {}, {}, False, (), None)

    def __init__(
        self,
        provider: SendspinProvider,
        protocol_id: str,
        initial_hello: ClientHelloPayload | None = None,
    ) -> None:
        """
        Initialize the multi-channel player.

        :param provider: The Sendspin provider instance.
        :param protocol_id: The client id of the silent client of the player.
        :param initial_hello: Optional hello payload of that client.
        """
        super().__init__(provider, protocol_id, initial_hello)
        self.api.assigned_multichannel_group_id = group_id_of(protocol_id)
        self._attr_type = PlayerType.MULTI_CHANNEL
        self._speaker_listeners: dict[str, tuple[SendspinClient, Callable[[], None]]] = {}
        # levels and delays sent to a speaker that it has not reported back yet
        self._sent_volumes: dict[str, list[tuple[int, float]]] = {}
        self._sent_mutes: dict[str, list[tuple[bool, float]]] = {}
        self._sent_delays: dict[str, list[tuple[int, float]]] = {}
        # the volume and mute each speaker reported last
        self._reported_levels: dict[str, tuple[int | None, bool | None]] = {}
        # speakers that connected again, which still report the state they kept
        self._joining: set[str] = set()
        # speakers that left the group on their own, back at the next playback start
        self._left: set[str] = set()
        # subwoofers kept out of the group while no main speaker plays in it
        self._set_aside: set[str] = set()
        # speakers that could not be given a change of this player made here
        self._missed_change: set[str] = set()
        # speakers whose client takes no audio in the channel count they are streamed in
        self._unfit: set[str] = set()
        self._take_lock = asyncio.Lock()
        self._load_speakers()
        # What the speakers play. A player with a centre, surround or rear speakers keeps it
        # from the start of its stream to the end.
        # until its speakers are taken, a player counts with all of them
        self._take_setup(self._stream_setup(complete=True))
        self._refresh_speaker_state()

    def speaker_channel(self, client_id: str) -> SpeakerChannel | None:
        """
        Return the channel a speaker of this player plays.

        :param client_id: The client id of the speaker.
        :return: Its channel, or None when it plays every channel: a speaker on front left and
            right, and a main speaker while another main speaker of this player is away.
        """
        channels = self._current_channels().get(client_id)
        return channels[0] if channels is not None and len(channels) == 1 else None

    @property
    def subwoofer_plays(self) -> bool:
        """Return whether the subwoofer of this player plays, taking the bass of the others."""
        return (SpeakerChannel.LFE,) in self._current_channels().values()

    def plays_with(self, client_id: str) -> bool:
        """
        Return whether a speaker of this player is in the group this player plays in.

        :param client_id: The client id of the speaker.
        """
        client = self._sendspin_provider.server_api.get_client(client_id)
        # a group lists a client that joins before the client names its group, and the
        # session plans the client in between
        return client is not None and client in self.api.group.clients

    def speaker_output(self, client_id: str) -> SpeakerOutput:
        """
        Return what a speaker of this player plays, with the output settings of this player.

        A speaker of a player with a centre, surround or rear speakers plays what the stream
        of that player was started with, until that stream starts again.

        :param client_id: The client id of the speaker.
        """
        setup = self._streamed_setup
        if setup.layout is None and not plays_in_layout(self._attr_channel_layout):
            channel = self.speaker_channel(client_id)
            return SpeakerOutput(
                self.protocol_id, None if channel is None else (channel,), self.subwoofer_plays
            )
        channels = setup.channels.get(client_id)
        if setup.layout is None:
            # a stereo stream that is about to start again in the layout of this player
            one_channel = channels is not None and len(channels) == 1
            return SpeakerOutput(
                self.protocol_id, channels if one_channel else None, setup.with_subwoofer
            )
        if channels is None:
            # a speaker the stream was not started with, until it left the group
            return SpeakerOutput(self.protocol_id)
        return SpeakerOutput(
            self.protocol_id,
            channels,
            setup.with_subwoofer,
            setup.wire_channels.get(client_id),
            setup.layout,
            setup.stereo_sources,
        )

    def layout_channel_count(self) -> int | None:
        """
        Return the channel count of the stream the speakers of this player pick their channels from.

        Six (5.1) or eight (7.1) for a player with a centre, surround or rear speakers, None
        for a stereo pair and a player with a subwoofer alone, which play in a stereo stream.
        """
        layout = self._attr_channel_layout
        return get_layout_stream_channels(layout) if layout is not None else None

    def speaker_layout(self, *, streamed: bool = False) -> ChannelLayout | None:
        """
        Return the layout this player plays in when it has a centre, surround or rear speakers.

        :param streamed: The layout its stream was started in, in place of the one it has now.
        """
        layout = self._streamed_setup.layout if streamed else self._attr_channel_layout
        return layout if plays_in_layout(layout) else None

    def stream_outdated(self) -> bool:
        """
        Return whether the stream of this player was started for another set-up than it has now.

        That is other speakers, channels, bass settings or stereo upmix of a player that has
        a centre, surround or rear speakers, or had them when its stream started. A main
        speaker without the LFE that is away or back changes nothing.
        """
        setup, streamed = self._stream_setup(), self._streamed_setup
        return (setup.layout is not None or streamed.layout is not None) and setup != streamed

    async def take_speakers(self, *, rejoin: bool = False) -> None:
        """
        Take the speakers of this player into the group it plays in.

        A speaker that still has a protocol of its own loses it first: the speaker belongs
        to this player, and a player that has no other protocol left goes with it. A speaker
        that is unavailable stays out, and so does one that left the group on its own.

        :param rejoin: Take back the speakers that left the group on their own, as a new
            playback session does.
        """
        async with self._take_lock:
            for speaker in self._speakers:
                record = self.mass.config.get_protocol_record(speaker.client_id)
                if record is not None and record.get("provider") == self.provider.instance_id:
                    await self.mass.players.remove_protocol(speaker.client_id)
            for speaker in self._speakers:
                await self._take_speaker(speaker.client_id, rejoin=rejoin)
        self._on_speakers_changed(restart=not rejoin)

    def layout_with(
        self,
        added: Iterable[Sequence[SpeakerChannel]],
        held: Mapping[str, tuple[SpeakerChannel, ...]] | None = None,
    ) -> ChannelLayout | None:
        """
        Return the layout this player has with more speakers, None when they make up none.

        :param added: The channels of each speaker that comes next to its speakers.
        :param held: Other channels for speakers this player has already, by client id.
        """
        held = held or {}
        return layout_of(
            [
                *(held.get(speaker.client_id, speaker.channels) for speaker in self._speakers),
                *added,
            ]
        )

    def add_speakers(
        self,
        members: Mapping[SendspinPlayer, tuple[SpeakerChannel, ...]],
        *,
        held: Mapping[str, tuple[SpeakerChannel, ...]] | None = None,
    ) -> None:
        """
        Store speakers as the next speakers of this player, which take_speakers then takes.

        Nothing is stored when they make up no layout with the speakers of this player.

        :param members: The channels each speaker plays, in the order of its stream, by the
            Sendspin protocol of the speaker.
        :param held: Other channels for speakers this player has already, by client id, as
            a group that is read from what its speakers report can give them.
        :raises InvalidDataError: When the channels make up no layout a player can have.
        """
        held = held or {}
        if self.layout_with(members.values(), held) is None:
            names = ", ".join(member.display_name for member in members)
            raise InvalidDataError(
                f"With {names} the speakers of {self.display_name} make up no layout",
                translation_key="multi_channel_no_layout",
                translation_owner=self._sendspin_provider.translation_owner,
            )
        for speaker in self._speakers:
            if (channels := held.get(speaker.client_id, speaker.channels)) != speaker.channels:
                self.mass.config.set_protocol_value(
                    self.protocol_id,
                    CONF_SPEAKER_CHANNEL.format(n=speaker.number),
                    [channel.value for channel in channels],
                )
        for number, (member, channels) in enumerate(members.items(), len(self._speakers) + 1):
            for key, value in (
                (CONF_SPEAKER_CLIENT_ID, member.protocol_id),
                (CONF_SPEAKER_NAME, member.display_name),
                (CONF_SPEAKER_CHANNEL, [channel.value for channel in channels]),
                (
                    CONF_SPEAKER_OUTPUT_DELAY,
                    member.config.get_value(
                        CONF_SENDSPIN_STATIC_DELAY, member.static_delay_default_ms
                    ),
                ),
            ):
                self.mass.config.set_protocol_value(self.protocol_id, key.format(n=number), value)
        self._load_speakers()

    def remove_speakers(self, numbers: Collection[int]) -> list[str]:
        """
        Let speakers of this player go, which plays on with its other speakers.

        The speakers that stay move up to the numbers that came free. No speaker goes when one
        of them can not.

        :param numbers: The number of each speaker.
        :return: The client id of each speaker.
        :raises InvalidDataError: When this player has no such speaker, or its other speakers
            make up no layout a player can have with the channels they play, or one of them
            takes no audio of its channels in the stereo stream they would play in.
        """
        leaving = [speaker for speaker in self._speakers if speaker.number in numbers]
        if len(leaving) != len(set(numbers)):
            unknown = sorted(set(numbers) - {speaker.number for speaker in leaving})
            raise InvalidDataError(
                f"{self.display_name} has no speaker {', '.join(map(str, unknown))}",
                translation_key="multi_channel_unknown_speaker",
                translation_owner=self._sendspin_provider.translation_owner,
            )
        staying = [speaker for speaker in self._speakers if speaker not in leaving]
        layout = layout_of(speaker.channels for speaker in staying)
        if layout is None:
            names = ", ".join(speaker.name for speaker in leaving)
            raise InvalidDataError(
                f"Without {names} the speakers of {self.display_name} make up no layout",
                translation_key="multi_channel_last_speakers"
                if len(staying) < 2
                else "multi_channel_no_layout_without",
                translation_owner=self._sendspin_provider.translation_owner,
                translation_args=[names],
            )
        for speaker in staying:
            if not split_fits(layout, speaker.channels):
                raise InvalidDataError(
                    f"{speaker.name} can not play its channels in a {layout.value} player",
                    translation_key="multi_channel_speaker_channels",
                    translation_owner=self._sendspin_provider.translation_owner,
                    translation_args=[speaker.name],
                )
            # in a 5.1 or 7.1 stream the player plays on without such a speaker, in a stereo
            # stream it is the only one that plays the music
            if not plays_in_layout(layout) and self._lacks_channel_count(speaker):
                raise InvalidDataError(
                    f"{speaker.name} takes no two-channel audio, so it can not play front left "
                    "and front right",
                    translation_key="multi_channel_speaker_one_channel",
                    translation_owner=self._sendspin_provider.translation_owner,
                    translation_args=[speaker.name],
                )
        for speaker in leaving:
            client_id = speaker.client_id
            self._stop_listening(client_id)
            self.mass.cancel_timer(f"sendspin_mc_join_{client_id}")
            self.mass.cancel_timer(f"sendspin_mc_group_{client_id}")
            self._joining.discard(client_id)
            self._left.discard(client_id)
            self._set_aside.discard(client_id)
            self._missed_change.discard(client_id)
            self._unfit.discard(client_id)
            for sent in (self._sent_volumes, self._sent_mutes, self._sent_delays):
                sent.pop(client_id, None)
            self._reported_levels.pop(client_id, None)
        values = (self.mass.config.get_protocol_record(self.protocol_id) or {}).get("values") or {}
        self.mass.config.set(
            f"{CONF_PLAYER_PROTOCOLS}/{self.protocol_id}/values",
            _without_speakers(values, numbers),
        )
        self._load_speakers()
        self._on_speakers_changed()
        return [speaker.client_id for speaker in leaving]

    def on_speaker_changed(self, client_id: str) -> None:
        """
        Follow a speaker of this player that connected, went away or was removed.

        :param client_id: The client id of the speaker.
        """
        client = self._sendspin_provider.server_api.get_client(client_id)
        if client is not None and client.connection is not None:
            self._joining.add(client_id)
            self.mass.call_later(
                SPEAKER_JOIN_GRACE,
                self._join_speaker,
                client_id,
                task_id=f"sendspin_mc_join_{client_id}",
            )
        else:
            self._joining.discard(client_id)
            self.mass.cancel_timer(f"sendspin_mc_join_{client_id}")
            # what was sent over the connection that ended may never have arrived
            self._sent_volumes.pop(client_id, None)
            self._sent_mutes.pop(client_id, None)
            self._sent_delays.pop(client_id, None)
            self._reported_levels.pop(client_id, None)
            if client is None:
                self._stop_listening(client_id)
                self._left.discard(client_id)
                self._set_aside.discard(client_id)
                self._unfit.discard(client_id)
        self._on_speakers_changed()

    def on_speaker_reconnected(self, client_id: str) -> None:
        """
        Follow a speaker whose connection came back while this player is sent audio.

        Its client may list other formats than before. One that takes no audio in the channel
        count the speaker is streamed in leaves the group at once, so it is sent nothing.

        :param client_id: The client id of the speaker.
        """
        client = self._sendspin_provider.server_api.get_client(client_id)
        wire_channels = self._streamed_setup.wire_channels.get(client_id)
        if (
            client is None
            or wire_channels is None
            or not self.plays_with(client_id)
            or self._streaming_session() is None
        ):
            return
        if takes_channels(client, wire_channels):
            if (role := _player_role(client)) is not None:
                self._set_speaker_format(client_id, role)
            return
        self.mass.create_task(
            self._take_out_unfit(client), task_id=f"sendspin_mc_unfit_{client_id}"
        )

    async def prepare_speaker(self, client_id: str) -> None:
        """
        Prepare a speaker of this player that joins a stream that runs.

        In a player with a centre, surround or rear speakers its format is set for what this
        player is streamed as, which is what this player has now when the speaker is the
        first of it in that stream.

        :param client_id: The client id of the speaker.
        """
        if self._streamed_setup.layout is None and not plays_in_layout(self._attr_channel_layout):
            # its format was set when it was taken, and it plays the channels of now
            return
        # once the speakers that come with it are in the group, which all count
        async with self._take_lock:
            self._follow_setup()
        role = next((r for speaker_id, r in self._speaker_roles() if speaker_id == client_id), None)
        if role is not None:
            self._set_speaker_format(client_id, role)

    def store_group(self, *, edited: bool = True) -> None:
        """
        Store the group of this player on each of its speakers that lets a server store it.

        :param edited: The player was changed here, so each speaker gets the group with its
            name, one that can not be given it now once it can. Without a change only a
            speaker that reports another group or other channels gets it.
        """
        for speaker in self._speakers:
            self._store_group(speaker.client_id, edited=edited)

    async def volume_set(self, volume_level: int) -> None:
        """Set the volume of every speaker of this player."""
        self._attr_volume_level = volume_level
        for client_id, role in self._speaker_roles():
            self._send_level(client_id, role)
        self.update_state()

    async def volume_mute(self, muted: bool) -> None:
        """Mute or unmute every speaker of this player."""
        self._attr_volume_muted = muted
        for client_id, role in self._speaker_roles():
            self._send_level(client_id, role)
        self.update_state()

    async def follow_session_sample_rate(
        self,
        item_streamdetails: StreamDetails | None,
        *,
        crossfade_enabled: bool = False,
        overlay_active: bool = False,
        later_item: bool = False,
    ) -> None:
        """
        Prepare the speakers for a new playback session, or for a later item of one.

        The speakers that left the group on their own come back for a new session, and the
        format of every speaker follows the sample rate of the item the session sends.

        :param item_streamdetails: Stream details of the item the session sends, if any.
        :param crossfade_enabled: Whether the session blends the audio of its items.
        :param overlay_active: Whether an audio overlay is mixed into the session.
        :param later_item: The item follows another one this player played in the session.
        """
        if not later_item:
            await self.take_speakers(rejoin=True)
        await super().follow_session_sample_rate(
            item_streamdetails,
            crossfade_enabled=crossfade_enabled,
            overlay_active=overlay_active,
            later_item=later_item,
        )
        for client_id, role in self._speaker_roles():
            self._set_speaker_format(client_id, role)

    async def get_speaker_session_format(
        self, client_id: str, start_streamdetails: StreamDetails
    ) -> tuple[SendspinAudioFormat, AudioCodec] | None:
        """
        Return the Sendspin format and codec a speaker plays in a session starting with an item.

        The speakers follow the sample rate this player picks for the session.

        :param client_id: The client id of the speaker.
        :param start_streamdetails: Stream details of the first item of the session.
        :return: The format and codec, or None for a speaker that does not play with this player.
        """
        role = next((r for speaker_id, r in self._speaker_roles() if speaker_id == client_id), None)
        if role is None:
            return None
        pcm_format = await self.mass.streams.audio.select_flow_pcm_format(
            self, start_streamdetails=start_streamdetails
        )
        return self._played_session_format(
            role, pcm_format.sample_rate, self._streamed_channels(client_id)
        )

    async def get_config_entries(self) -> list[ConfigEntry]:
        """Return the config entries of this player: one set per speaker."""
        entries = [
            # each speaker plays its channel, the player itself every channel
            ConfigEntry(
                key=CONF_OUTPUT_CHANNELS,
                type=ConfigEntryType.STRING,
                default_value="stereo",
                required=False,
                hidden=True,
            ),
        ]
        if plays_in_layout(self._attr_channel_layout):
            entries.append(
                ConfigEntry(
                    key=CONF_STEREO_SOURCES,
                    type=ConfigEntryType.STRING,
                    options=CONF_ENTRY_STEREO_SOURCES.options,
                    default_value=CONF_ENTRY_STEREO_SOURCES.default_value,
                    required=False,
                    translation_key="multi_channel_stereo_sources",
                )
            )
        if self._has_subwoofer():
            entries.extend(self._crossover_entries())
        entries.append(CONF_ENTRY_SMOOTH_TRANSITIONS)
        for speaker in self._speakers:
            number = speaker.number
            entries.extend(
                (
                    self._speaker_state_entry(speaker),
                    # the record has no entries, so a config save never changes it: the name
                    # shows under a key of its own, and a channel comes in through a setting
                    ConfigEntry(
                        key=CONF_SPEAKER_DISPLAY_NAME.format(n=number),
                        type=ConfigEntryType.LABEL,
                        default_value=speaker.name,
                        translation_key="speaker_display_name",
                    ),
                    ConfigEntry(
                        key=CONF_SPEAKER_CHANNEL_SETTING.format(n=number),
                        type=ConfigEntryType.STRING,
                        default_value=_channel_choice(speaker.channels),
                        # titled by the translations, which hold the pairs of a position
                        # and center with the subwoofer; any other list has no title
                        options=[
                            ConfigValueOption(_channel_choice(channels))
                            for channels in self._channel_choices(speaker)
                        ],
                        translation_key="speaker_channel",
                        translation_params=[speaker.name],
                    ),
                    ConfigEntry(
                        key=CONF_SPEAKER_OUTPUT_DELAY.format(n=number),
                        type=ConfigEntryType.INTEGER,
                        default_value=DEFAULT_SENDSPIN_STATIC_DELAY,
                        range=(0, 5000),
                        required=False,
                        immediate_apply=True,
                        translation_key="speaker_output_delay",
                        translation_params=[speaker.name],
                    ),
                )
            )
        return entries

    async def on_config_updated(self) -> None:
        """Apply a changed setting of this player, or a changed channel or output delay of a speaker."""
        channels_changed = self._take_channel_settings()
        self._load_speakers()
        self.store_group(edited=channels_changed)
        self._on_speakers_changed(channels_changed=channels_changed)
        for client_id, role in self._speaker_roles():
            self._send_output_delay(client_id, role)
            if channels_changed:
                self._set_speaker_format(client_id, role)

    async def on_attach(self, player: Player) -> None:
        """Take the speakers into the group of this player once it is attached."""
        await super().on_attach(player)
        self.mass.create_task(self.take_speakers())

    async def on_detach(self) -> None:
        """Stop following the speakers when this player is detached."""
        for client_id in list(self._speaker_listeners):
            self._stop_listening(client_id)
        for speaker in self._speakers:
            self.mass.cancel_timer(f"sendspin_mc_join_{speaker.client_id}")
            self.mass.cancel_timer(f"sendspin_mc_group_{speaker.client_id}")
        self._joining.clear()
        self.mass.cancel_timer(f"sendspin_mc_channels_{self.protocol_id}")
        await super().on_detach()

    async def on_remove(self) -> None:
        """Let the speakers go, which come back as players of their own."""
        await self._sendspin_provider.release_multi_channel_player(self.protocol_id)

    @property
    def _sendspin_provider(self) -> SendspinProvider:
        """Return the Sendspin provider of this player."""
        return cast("SendspinProvider", self.provider)

    def _refresh_client_info(
        self,
        sendspin_client: SendspinClient,
        hello_payload: ClientHelloPayload | None = None,
    ) -> None:
        """Refresh the player from its silent client, as the player of a device."""
        super()._refresh_client_info(sendspin_client, hello_payload=hello_payload)
        self.is_builtin_client = False
        self._attr_expose_to_ha_by_default = True
        self._attr_hidden_by_default = False
        self._attr_private = False
        self._attr_session_only = False
        self._attr_available = self._main_speaker_online()

    def _on_group_changed(self, new_group: SendspinGroup) -> None:
        """Bring the speakers along to the group this player joined."""
        super()._on_group_changed(new_group)
        if self.player is not None:
            self.mass.create_task(self.take_speakers())

    def _load_speakers(self) -> None:
        """Read the speakers from the stored record of this player."""
        record = self.mass.config.get_protocol_record(self.protocol_id) or {}
        self._speakers = tuple(stored_speakers(record.get("values") or {}))
        self._attr_channel_layout = layout_of(speaker.channels for speaker in self._speakers)

    def _channel_choices(self, speaker: SetSpeaker) -> list[tuple[SpeakerChannel, ...]]:
        """
        Return the channels a speaker of this player can be set to, each as one choice.

        Those are the channels of each speaker it can swap with, and for the main speaker of a
        speaker with a subwoofer also front center or front left and right.

        :param speaker: The speaker.
        """
        choices = [
            other.channels
            for other in self._speakers
            if other is speaker
            or (self._can_hold(speaker, other.channels) and self._can_hold(other, speaker.channels))
        ]
        if (
            len(self._speakers) == 2
            and self._has_subwoofer()
            and not speaker.is_subwoofer
            and not plays_in_layout(self._attr_channel_layout)
        ):
            alternative = (
                (SpeakerChannel.FRONT_CENTER,) if speaker.channels == STEREO_PAIR else STEREO_PAIR
            )
            if self._can_hold(speaker, alternative):
                choices.append(alternative)
        order = list(SpeakerChannel)
        return sorted(choices, key=lambda channels: order.index(channels[0]))

    def _can_hold(self, speaker: SetSpeaker, channels: tuple[SpeakerChannel, ...]) -> bool:
        """Return whether a speaker of this player can play channels: more than one in audio of that count."""
        if len(channels) == 1:
            return True
        client = self._sendspin_provider.server_api.get_client(speaker.client_id)
        return client is not None and takes_channels(client, len(channels))

    def _lacks_channel_count(self, speaker: SetSpeaker) -> bool:
        """
        Return whether a speaker of this player is known to take no audio of its channel count.

        Known of a speaker on more than one channel that is connected and lists its formats:
        one that is away can come back with other formats.
        """
        client = self._sendspin_provider.server_api.get_client(speaker.client_id)
        if len(speaker.channels) == 1 or client is None or client.connection is None:
            return False
        return bool(_supported_formats(client)) and not takes_channels(
            client, len(speaker.channels)
        )

    def _take_channel_settings(self) -> bool:
        """
        Store the channels the user set for the speakers in the record of this player.

        Channels taken from a speaker that kept its own swap the two. Channels that make up
        no layout change nothing.

        :return: Whether the channels of a speaker changed.
        """
        values = (self.mass.config.get_protocol_record(self.protocol_id) or {}).get("values") or {}
        previous = {speaker.number: speaker.channels for speaker in self._speakers}
        channels = dict(previous)
        for speaker in self._speakers:
            key = CONF_SPEAKER_CHANNEL_SETTING.format(n=speaker.number)
            if key not in values:
                continue
            choice = values[key]
            # a setting that stayed would shadow the channel the record gets from a swap
            self.mass.config.remove(f"{CONF_PLAYER_PROTOCOLS}/{self.protocol_id}/values/{key}")
            choices = {_channel_choice(option): option for option in self._channel_choices(speaker)}
            if isinstance(choice, str) and choice in choices:
                channels[speaker.number] = choices[choice]
        set_numbers = [number for number in channels if channels[number] != previous[number]]
        for number in set_numbers:
            # a channel taken from a speaker that kept its own swaps the two
            other = next(
                (
                    other
                    for other, channel in channels.items()
                    if other not in set_numbers and channel == channels[number]
                ),
                None,
            )
            if other is not None:
                channels[other] = previous[number]
        if layout_of(channels.values()) is None:
            return False
        changed = False
        for number, speaker_channels in channels.items():
            if speaker_channels != previous[number]:
                self.mass.config.set_protocol_value(
                    self.protocol_id,
                    CONF_SPEAKER_CHANNEL.format(n=number),
                    [channel.value for channel in speaker_channels],
                )
                changed = True
        return changed

    def _speaker_number(self, client_id: str) -> int | None:
        """Return the number of a speaker of this player in its record."""
        return next((s.number for s in self._speakers if s.client_id == client_id), None)

    def _is_online(self, client_id: str) -> bool:
        """Return whether a speaker of this player is connected."""
        client = self._sendspin_provider.server_api.get_client(client_id)
        return client is not None and client.connection is not None

    def _played_sample_rates(self, player_role: PlayerRoleProtocol | None) -> list[tuple[int, int]]:
        """
        Return the (sample_rate, bit_depth) pairs the connected speakers play.

        :param player_role: The player role of the client of this player, None while it has none.
        """
        rates = {
            (fmt.sample_rate, fmt.bit_depth)
            for client_id, role in self._speaker_roles()
            for fmt in self._stream_formats(role, self._streamed_channels(client_id))
        }
        return sorted(rates) if rates else [(44100, 16)]

    def _speaker_roles(self) -> list[tuple[str, PlayerRoleProtocol]]:
        """Return the player role of every connected speaker that plays with this player."""
        roles: list[tuple[str, PlayerRoleProtocol]] = []
        for client_id, (client, _) in self._speaker_listeners.items():
            if (
                client.connection is None
                or client_id in self._joining
                or client.group is not self.api.group
            ):
                continue
            role = next(
                (r for r in client.roles_by_family("player") if isinstance(r, PlayerRoleProtocol)),
                None,
            )
            if role is not None:
                roles.append((client_id, role))
        return roles

    def _current_channels(self) -> dict[str, tuple[SpeakerChannel, ...] | None]:
        """
        Return the channels each speaker plays now.

        A main speaker plays every channel (None) while another main speaker is away, and a
        subwoofer that is away plays none (None as well).
        """
        present = {
            s.client_id
            for s in self._speakers
            if self._is_online(s.client_id) and self.plays_with(s.client_id)
        }
        complete = all(s.client_id in present for s in self._speakers if not s.is_subwoofer)
        channels: dict[str, tuple[SpeakerChannel, ...] | None] = {}
        for speaker in self._speakers:
            plays = speaker.client_id in present if speaker.is_subwoofer else complete
            channels[speaker.client_id] = speaker.channels if plays else None
        return channels

    def _has_subwoofer(self) -> bool:
        """Return whether a speaker of this player takes the bass of the others on its LFE channel."""
        return any(speaker.takes_bass for speaker in self._speakers)

    def _is_subwoofer(self, client_id: str) -> bool:
        """Return whether a speaker of this player plays the LFE channel alone."""
        return any(s.client_id == client_id and s.is_subwoofer for s in self._speakers)

    def _main_speaker_online(self) -> bool:
        """Return whether a speaker of this player that plays the music is connected."""
        return any(
            self._is_online(s.client_id) and s.client_id not in self._unfit
            for s in self._speakers
            if not s.is_subwoofer
        )

    def _main_speaker_plays(self) -> bool:
        """Return whether a main speaker of this player is connected and in the group it plays in."""
        return any(
            self._is_online(s.client_id) and self.plays_with(s.client_id)
            for s in self._speakers
            if not s.is_subwoofer
        )

    async def _set_subwoofer_aside(self) -> None:
        """Take the subwoofer out of the group while no main speaker plays in it."""
        async with self._take_lock:
            if self._main_speaker_plays():
                return
            for speaker in self._speakers:
                client = self._sendspin_provider.server_api.get_client(speaker.client_id)
                if (
                    client is None
                    or not speaker.is_subwoofer
                    or not self.plays_with(speaker.client_id)
                ):
                    continue
                # a subwoofer can not play the music alone
                self._set_aside.add(speaker.client_id)
                await self.api.group.remove_client(client)

    def _offline_translation_key(self, speaker: SetSpeaker) -> str:
        """Return the translation key that says what plays while a speaker is offline."""
        if speaker.is_subwoofer:
            return "subwoofer_offline"
        if any(s.number != speaker.number and not s.is_subwoofer for s in self._speakers):
            # the other speakers of a player with a centre, surround or rear speakers keep
            # their own channels
            return (
                "speaker_offline_not_heard"
                if plays_in_layout(self._attr_channel_layout)
                else "speaker_offline"
            )
        return "only_speaker_offline"

    def _speaker_state_entry(self, speaker: SetSpeaker) -> ConfigEntry:
        """Return the entry that says whether a speaker of this player is there to play."""
        key = CONF_SPEAKER_STATE.format(n=speaker.number)
        if not self._is_online(speaker.client_id):
            return ConfigEntry(
                key=key,
                type=ConfigEntryType.LABEL,
                default_value="offline",
                translation_key=self._offline_translation_key(speaker),
                translation_params=[speaker.name],
            )
        if speaker.client_id in self._unfit:
            count = self._streamed_channels(speaker.client_id) or len(speaker.channels)
            return ConfigEntry(
                key=key,
                type=ConfigEntryType.LABEL,
                default_value="unsupported",
                translation_key="speaker_channels_unsupported",
                translation_params=[speaker.name, str(count)],
            )
        return ConfigEntry(
            key=key,
            type=ConfigEntryType.LABEL,
            default_value="online",
            translation_key="speaker_online",
            translation_params=[speaker.name],
        )

    def _crossover_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the entries of how this player splits the bass with its subwoofer."""
        return (
            ConfigEntry(
                key=CONF_SUBWOOFER_OWN_CROSSOVER,
                type=ConfigEntryType.BOOLEAN,
                default_value=DEFAULT_SUBWOOFER_OWN_CROSSOVER,
                required=False,
            ),
            ConfigEntry(
                key=CONF_HIGH_PASS_MAIN_SPEAKERS,
                type=ConfigEntryType.BOOLEAN,
                default_value=DEFAULT_HIGH_PASS_MAIN_SPEAKERS,
                required=False,
            ),
            ConfigEntry(
                key=CONF_CROSSOVER_FREQUENCY,
                type=ConfigEntryType.INTEGER,
                default_value=DEFAULT_CROSSOVER_FREQUENCY,
                options=[
                    ConfigValueOption(frequency, title=f"{frequency} Hz")
                    for frequency in CROSSOVER_FREQUENCIES
                ],
                required=False,
            ),
            ConfigEntry(
                key=CONF_SUBWOOFER_LEVEL,
                type=ConfigEntryType.INTEGER,
                default_value=DEFAULT_SUBWOOFER_LEVEL,
                range=SUBWOOFER_LEVEL_RANGE,
                required=False,
            ),
        )

    def _crossover_settings(self) -> tuple[Any, ...]:
        """Return the stored settings of how this player splits the bass with its subwoofer."""
        return tuple(
            self.mass.config.get_protocol_value(self.protocol_id, entry.key, entry.default_value)
            for entry in self._crossover_entries()
        )

    async def _join_speaker(self, client_id: str) -> None:
        """Take a speaker that connected again, once it reported the state it kept."""
        self._joining.discard(client_id)
        async with self._take_lock:
            await self._take_speaker(client_id)
        self._on_speakers_changed()

    async def _take_speaker(self, client_id: str, *, rejoin: bool = False) -> None:
        """
        Take a speaker into the group of this player and give it the state of the player.

        :param client_id: The client id of the speaker.
        :param rejoin: Also take it when it left the group on its own.
        """
        provider = self._sendspin_provider
        client = provider.server_api.get_client(client_id)
        # a speaker that still has a protocol of its own is taken once that is removed
        if client is None or self.player is None or provider.get_protocol(client_id) is not None:
            return
        self._listen_to(client)
        client.assigned_multichannel_group_id = group_id_of(self.protocol_id)
        self._store_group(client_id)
        if not client.available:
            return
        # one that left on its own stays out, and its state still tells whether it can play
        stays_out = client_id in self._left and not rejoin
        if not stays_out and self._waits_for_start(client_id):
            if self.plays_with(client_id):
                # it played in the group as a player of its own
                await self.api.group.remove_client(client)
            return
        if not self._takes_wire_channels(client):
            await self._take_out_unfit(client, publish=False)
            return
        self._unfit.discard(client_id)
        if stays_out:
            return
        self._left.discard(client_id)
        is_subwoofer = self._is_subwoofer(client_id)
        if is_subwoofer and not self._main_speaker_plays():
            # a subwoofer can not play the music alone
            self._set_aside.add(client_id)
            return
        self._set_aside.discard(client_id)
        await self.api.group.add_client(client)
        if not is_subwoofer:
            # a main speaker brings back the subwoofer that was set aside
            for subwoofer_id in list(self._set_aside):
                await self._take_speaker(subwoofer_id)
        if client.connection is None:
            return
        if (role := _player_role(client)) is None:
            return
        if self._attr_volume_level is None:
            # the first speaker brings the volume of this player
            self._attr_volume_level = role.get_player_volume()
            self._attr_volume_muted = role.get_player_muted()
        self._reported_levels[client_id] = (role.get_player_volume(), role.get_player_muted())
        self._send_level(client_id, role)
        self._send_output_delay(client_id, role)
        self._set_speaker_format(client_id, role)

    def _listen_to(self, client: SendspinClient) -> None:
        """Follow the events of the client of a speaker."""
        client_id = client.client_id
        if (listener := self._speaker_listeners.get(client_id)) and listener[0] is client:
            return
        self._stop_listening(client_id)
        self._speaker_listeners[client_id] = (
            client,
            client.add_event_listener(self._on_speaker_event),
        )

    def _stop_listening(self, client_id: str) -> None:
        """Stop following the events of the client of a speaker."""
        if (listener := self._speaker_listeners.pop(client_id, None)) is not None:
            listener[1]()

    def _on_speaker_event(self, client: SendspinClient, event: ClientEvent) -> None:
        """Handle an event of the client of a speaker."""
        match event:
            case VolumeChangedEvent(volume=volume, muted=muted):
                self._take_speaker_level(client.client_id, volume, muted)
            case OutputDelayChangedEvent(output_delay_ms=delay_ms):
                client_id = client.client_id
                if (
                    (number := self._speaker_number(client_id)) is None
                    or client_id in self._joining
                    or _take_echo(self._sent_delays.setdefault(client_id, []), delay_ms)
                ):
                    return
                key = CONF_SPEAKER_OUTPUT_DELAY.format(n=number)
                if self.mass.config.get_protocol_value(self.protocol_id, key) != delay_ms:
                    self.mass.config.set_protocol_value(self.protocol_id, key, delay_ms)
            case MultichannelGroupChangedEvent():
                # the record of this player wins over a group the speaker reports
                self._store_group(client.client_id)
            case ClientAvailabilityChangedEvent(available=True) if (
                client.client_id not in self._joining
                and client.previous_group_id is None
                and not self.plays_with(client.client_id)
            ):
                # it was unavailable when this player took its speakers, so it never left
                self.mass.create_task(
                    self._join_speaker(client.client_id),
                    task_id=f"sendspin_mc_available_{client.client_id}",
                )
            case ClientGroupChangedEvent(new_group=group) if (
                group is not self.api.group
                or client.client_id in self._left
                or client.client_id in self._set_aside
            ):
                self.mass.call_later(
                    SPEAKER_GROUP_SETTLE,
                    self._follow_speaker_group,
                    client.client_id,
                    task_id=f"sendspin_mc_group_{client.client_id}",
                )

    async def _follow_speaker_group(self, client_id: str) -> None:
        """Follow a speaker that changed group: another group, one of its own, or back."""
        client = self._sendspin_provider.server_api.get_client(client_id)
        # a speaker that is gone or away is followed through its connection
        if client is None or client.connection is None:
            return
        if client_id in self._set_aside:
            if self.plays_with(client_id):
                # it came back by itself, such as through its switch
                await self._set_subwoofer_aside()
            return
        if client_id in self._unfit:
            # taken out here, and back once its client takes the channel count
            return
        if self.plays_with(client_id):
            if client_id not in self._left:
                return
            # it came back by itself, such as through its switch
            async with self._take_lock:
                await self._take_speaker(client_id, rejoin=True)
        else:
            # it left, as unavailable or on its own: it comes back at the next playback start
            self._left.add(client_id)
        self._on_speakers_changed()

    def _take_speaker_level(self, client_id: str, volume: int, muted: bool) -> None:
        """
        Take a volume or mute a speaker reports, and give it to the other speakers.

        A report of a level this player sent changes nothing, so the speakers never
        send each other's levels back and forth. A speaker reports its volume and mute
        together, so a level it reports unchanged since its previous report changes nothing.
        """
        previous_volume, previous_muted = self._reported_levels.get(client_id, (None, None))
        self._reported_levels[client_id] = (volume, muted)
        if client_id in self._joining or not self.plays_with(client_id):
            return
        changed = False
        if (
            volume != previous_volume
            and not _take_echo(self._sent_volumes.setdefault(client_id, []), volume)
            and volume != self._attr_volume_level
        ):
            self._attr_volume_level = volume
            changed = True
        if (
            muted != previous_muted
            and not _take_echo(self._sent_mutes.setdefault(client_id, []), muted)
            and muted != self._attr_volume_muted
        ):
            self._attr_volume_muted = muted
            changed = True
        if not changed:
            return
        for other_id, role in self._speaker_roles():
            if other_id != client_id:
                self._send_level(other_id, role)
        self.update_state()

    def _send_level(self, client_id: str, role: PlayerRoleProtocol) -> None:
        """Send the volume and mute of this player to a speaker that has another."""
        volume = self._attr_volume_level
        sent_volumes = self._sent_volumes.setdefault(client_id, [])
        if (
            volume is not None
            and (reported_volume := role.get_player_volume()) is not None
            and _last_known(sent_volumes, reported_volume) != volume
        ):
            _remember(sent_volumes, volume)
            role.set_player_volume(volume)
        muted = self._attr_volume_muted
        sent_mutes = self._sent_mutes.setdefault(client_id, [])
        if (
            muted is not None
            and (reported_muted := role.get_player_muted()) is not None
            and _last_known(sent_mutes, reported_muted) != muted
        ):
            _remember(sent_mutes, muted)
            role.set_player_mute(muted)

    def _send_output_delay(self, client_id: str, role: PlayerRoleProtocol) -> None:
        """Send the stored output delay of a speaker to it, when it has another."""
        if (number := self._speaker_number(client_id)) is None:
            return
        delay_ms = self.mass.config.get_protocol_value(
            self.protocol_id,
            CONF_SPEAKER_OUTPUT_DELAY.format(n=number),
            DEFAULT_SENDSPIN_STATIC_DELAY,
        )
        sent_delays = self._sent_delays.setdefault(client_id, [])
        if isinstance(delay_ms, int) and _last_known(sent_delays, role.get_output_delay_ms()) != (
            delay_ms
        ):
            _remember(sent_delays, delay_ms)
            role.set_output_delay(delay_ms)

    def _streamed_channels(self, client_id: str) -> int | None:
        """Return the number of channels a speaker of this player must be streamed in, None for any."""
        if (wire_channels := self._streamed_setup.wire_channels.get(client_id)) is not None:
            return wire_channels
        speaker = next((s for s in self._speakers if s.client_id == client_id), None)
        # a speaker on one channel takes its channel from whatever format it is streamed in
        if speaker is None or len(speaker.channels) == 1:
            return None
        return len(speaker.channels)

    def _set_speaker_format(self, client_id: str, role: PlayerRoleProtocol) -> None:
        """Set the format a speaker of this player is streamed in, for the session sample rate."""
        if (wire_channels := self._streamed_setup.wire_channels.get(client_id)) is not None:
            # never left to the client: a format it asks for itself must not replace the
            # channel count its audio is made in
            played = self._played_session_format(role, self._session_sample_rate, wire_channels)
            if played is not None and played[0].channels == wire_channels:
                role.set_preferred_format(*played)
            return
        role.set_preferred_format(
            *self._session_format(
                role, self._session_sample_rate, self._streamed_channels(client_id)
            )
        )

    def _store_group(self, client_id: str, *, edited: bool = False) -> None:
        """
        Store the group of this player on a speaker of it that takes audio of its channel count.

        :param client_id: The client id of the speaker.
        :param edited: The player was changed here, so the speaker gets the group with its name.
        """
        speaker = next((s for s in self._speakers if s.client_id == client_id), None)
        if speaker is None:
            return
        edited = edited or client_id in self._missed_change
        client = self._sendspin_provider.server_api.get_client(client_id)
        if client is None or group_store(client) is None:
            if edited:
                # it gets the change the next time its group is stored
                self._missed_change.add(client_id)
            return
        if not self._can_hold(speaker, speaker.channels):
            return
        layout = self._attr_channel_layout
        self._sendspin_provider.write_group(
            client,
            MultichannelGroup(
                id=group_id_of(self.protocol_id),
                # aiosendspin refuses a longer name
                name=truncate_utf8(self.display_name, FRIENDLY_NAME_MAX_BYTES),
                speakers=[
                    MultichannelSpeaker(channel=name)
                    for name in stored_channel_names(speaker.channels, layout)
                ],
            ),
            layout,
            edited=edited,
        )
        self._missed_change.discard(client_id)

    def _refresh_speaker_state(self) -> None:
        """Refresh what this player reports from its speakers."""
        self._attr_available = self._main_speaker_online()
        if roles := [role for _, role in self._speaker_roles()]:
            # the volume commands every speaker accepts
            self._sync_control_features(
                set.intersection(*(set(role.state_supported_commands) for role in roles))
            )

    def _on_speakers_changed(self, *, channels_changed: bool = False, restart: bool = True) -> None:
        """
        Publish a change of the speakers, and play the channels they play now.

        The subwoofer of this player leaves the group while none of its main speakers plays
        in it, and the playback this player leads stops once none of them is connected.

        :param channels_changed: Whether the channel of a speaker changed.
        :param restart: Start a running stream again for other channels; False for a session
            that starts, which plays the channels of now already.
        """
        self._refresh_speaker_state()
        if not self._main_speaker_plays():
            self.mass.create_task(
                self._set_subwoofer_aside(), task_id=f"sendspin_mc_aside_{self.protocol_id}"
            )
        if (
            not self._attr_available
            and self._attr_playback_state == PlaybackState.PLAYING
            and self.player is not None
            and self.player.synced_to is None
        ):
            # an unavailable player takes no stop command; the playback of a group it follows
            # goes on for the other players
            self.mass.create_task(self.stop(), task_id=f"sendspin_mc_stop_{self.protocol_id}")
        setup, streamed = self._stream_setup(), self._streamed_setup
        if not restart:
            self.mass.cancel_timer(f"sendspin_mc_channels_{self.protocol_id}")
            self._take_setup(setup)
        elif setup.layout is not None or streamed.layout is not None:
            # a stream in the layout of this player plays on as it was started
            self._follow_setup()
        else:
            if (channels_changed or setup != streamed) and self.player is not None:
                # the speakers of a running stream play other channels from a new stream
                self.mass.call_later(
                    CHANNEL_CHANGE_DEBOUNCE,
                    self.mass.players.on_player_dsp_change,
                    self.player.player_id,
                    task_id=f"sendspin_mc_channels_{self.protocol_id}",
                )
            self._take_setup(setup)
        self.update_state()

    def _stream_setup(self, *, complete: bool = False) -> StreamSetup:
        """
        Return what this player is streamed as when its stream starts now.

        :param complete: As with every speaker there, whichever is away.
        """
        layout = self._attr_channel_layout
        if not plays_in_layout(layout):
            channels: Mapping[str, tuple[SpeakerChannel, ...] | None] = (
                {speaker.client_id: speaker.channels for speaker in self._speakers}
                if complete
                else self._current_channels()
            )
            return StreamSetup(
                None,
                channels,
                {},
                (SpeakerChannel.LFE,) in channels.values(),
                self._crossover_settings(),
                None,
            )
        with_subwoofer = any(
            speaker.takes_bass
            and (
                complete
                or (self._is_online(speaker.client_id) and self.plays_with(speaker.client_id))
            )
            for speaker in self._speakers
        )
        return StreamSetup(
            layout,
            {speaker.client_id: speaker.channels for speaker in self._speakers},
            {speaker.client_id: self._wire_channels(speaker) for speaker in self._speakers},
            with_subwoofer,
            # without the subwoofer nothing splits the bass
            self._crossover_settings() if with_subwoofer else (),
            self.mass.streams.audio.get_stereo_sources(self),
        )

    def _wire_channels(self, speaker: SetSpeaker) -> int:
        """
        Return the channel count a speaker of a player with a layout is sent.

        One per channel of a speaker on more than one. A speaker on one channel gets it in
        two channels when its client takes two-channel audio, else in the channel count of
        the first format its client lists.
        """
        if len(speaker.channels) > 1:
            return len(speaker.channels)
        client = self._sendspin_provider.server_api.get_client(speaker.client_id)
        formats = _supported_formats(client) if client is not None else []
        if not formats:
            # away: the count it was streamed in last
            return self._streamed_setup.wire_channels.get(speaker.client_id, 2)
        return 2 if any(fmt.channels == 2 for fmt in formats) else formats[0].channels

    def _takes_wire_channels(self, client: SendspinClient) -> bool:
        """Return whether the client of a speaker takes audio in the channel count it is sent."""
        speaker = next((s for s in self._speakers if s.client_id == client.client_id), None)
        if speaker is None or not plays_in_layout(self._attr_channel_layout):
            return True
        if not _supported_formats(client):
            # known once it is connected
            return True
        wire_channels = (
            self._streamed_setup.wire_channels.get(client.client_id)
            if self._streaming_session() is not None
            else None
        )
        return takes_channels(client, wire_channels or self._wire_channels(speaker))

    async def _take_out_unfit(self, client: SendspinClient, *, publish: bool = True) -> None:
        """
        Keep a speaker out of the group whose client takes no audio in its channel count.

        It is back when the stream of this player starts in a count the client takes, or
        when the client lists the count again.

        :param client: The client of the speaker.
        :param publish: Publish the change of the speakers of this player.
        """
        self._unfit.add(client.client_id)
        if self.plays_with(client.client_id):
            await self.api.group.remove_client(client)
        if publish:
            self._on_speakers_changed()

    def _waits_for_start(self, client_id: str) -> bool:
        """Return whether a speaker joins this player only when its stream starts again."""
        streamed = self._streamed_setup
        if client_id in streamed.channels or (
            streamed.layout is None and not plays_in_layout(self._attr_channel_layout)
        ):
            return False
        # a stream in the layout of this player plays on with the speakers it was started with
        return self._streaming_session() is not None

    def _follow_setup(self) -> None:
        """
        Take what this player is streamed as from what it has now, unless it is sent audio.

        A stream that runs keeps what it was started with: it is asked to start again.
        """
        if (setup := self._stream_setup()) == self._streamed_setup:
            return
        if (session := self._streaming_session()) is not None:
            session.check_restart_later()
        else:
            self._take_setup(setup)

    def _take_setup(self, setup: StreamSetup) -> None:
        """Take what the speakers of this player play from now on."""
        self._streamed_setup = setup
        self.streamed_layout = (
            get_layout_stream_channels(setup.layout) if setup.layout is not None else None
        )

    def _streaming_session(self) -> SendspinPlaybackSession | None:
        """Return the session that sends this player or one of its speakers audio, None for none."""
        players = self.session_players()
        session = players[0].playback_session if players else None
        if session is None:
            return None
        streams = session.streams(self.protocol_id) or any(
            session.streams(speaker.client_id) for speaker in self._speakers
        )
        return session if streams else None


def _channel_choice(channels: Iterable[SpeakerChannel]) -> str:
    """Return the value of the channel setting that stands for the channels of a speaker."""
    return CHANNEL_SEPARATOR.join(channel.value for channel in channels)


def _has_rear_pair(layout: ChannelLayout | None) -> bool:
    """Return whether a layout has rear speakers next to its surround speakers."""
    return layout is not None and _REAR_PAIR[0] in LAYOUT_CHANNELS[layout]


def _read_names(group: MultichannelGroup, *, literal: bool) -> tuple[SpeakerChannel, ...]:
    """
    Return the channels a speaker holds in a group it stores.

    :param group: The group.
    :param literal: Read the names of the rear pair as the rear pair, else as the surround
        pair, which a set without rear speakers stores under those names.
    """
    channels = (SpeakerChannel(speaker.channel) for speaker in group.speakers)
    if literal:
        return tuple(channels)
    read_as = dict(zip(_REAR_PAIR, _SIDE_PAIR, strict=True))
    return tuple(read_as.get(channel, channel) for channel in channels)


def _player_role(client: SendspinClient) -> PlayerRoleProtocol | None:
    """Return the player role of a client, None for a client without one."""
    return next(
        (r for r in client.roles_by_family("player") if isinstance(r, PlayerRoleProtocol)), None
    )


def _supported_formats(client: SendspinClient) -> list[Any]:
    """Return the audio formats the player role of a client lists."""
    role = _player_role(client)
    return list(role.get_supported_formats() or []) if role is not None else []


def _group_storing_role(client: SendspinClient) -> GroupStoringRole | None:
    """Return the player role of a client that reports its multichannel group, if it has one."""
    return next(
        (role for role in client.roles_by_family("player") if isinstance(role, GroupStoringRole)),
        None,
    )


def _without_speakers(values: Mapping[str, Any], numbers: Collection[int]) -> dict[str, Any]:
    """Return the stored values of a multi-channel player without speakers, renumbering the rest."""
    kept: dict[str, Any] = {}
    for key, value in values.items():
        if (match := SPEAKER_KEY.match(key)) is None:
            kept[key] = value
        elif (number := int(match["number"])) not in numbers:
            # a speaker moves up by the speakers that went before it
            moved_up = sum(removed < number for removed in set(numbers))
            kept[f"speaker_{number - moved_up}_{match['field']}"] = value
    return kept


def _last_known[T](sent: list[tuple[T, float]], reported: T) -> T:
    """Return the level a speaker has, counting the last one sent that it did not report yet."""
    return unreported[-1][0] if (unreported := _unreported(sent)) else reported


def _remember[T](sent: list[tuple[T, float]], value: T) -> None:
    """Keep a level sent to a speaker until it reports it back, or no longer will."""
    _unreported(sent).append((value, time.monotonic()))


def _take_echo[T](sent: list[tuple[T, float]], value: T) -> bool:
    """Return whether a reported level was sent, forgetting it and the levels sent before it."""
    unreported = _unreported(sent)
    index = next((i for i, (sent_value, _) in enumerate(unreported) if sent_value == value), None)
    if index is None:
        return False
    del unreported[: index + 1]
    return True


def _unreported[T](sent: list[tuple[T, float]]) -> list[tuple[T, float]]:
    """Forget the levels sent too long ago for a speaker to report them, and return the rest."""
    expired_before = time.monotonic() - UNREPORTED_EXPIRY
    while sent and sent[0][1] < expired_before:
        del sent[0]
    return sent
