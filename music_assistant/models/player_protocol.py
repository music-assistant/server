"""
Base class for the protocol objects of a Player Provider.

A PlayerProtocol is the provider's handle on one device over one protocol: it reports what
the device says about itself and carries out the commands for it. Player Provider
implementations subclass it and look up their own objects through the provider
(`get_protocol`, `protocols`).

The player that users, clients and the queue see is the Player a protocol is attached to
(`self.player`), which is owned by the players controller. A protocol has no published
state of its own: the state of its player is derived from what all its protocols report.
"""

from __future__ import annotations

import builtins
import logging
import time
from abc import ABC
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import Enum, StrEnum
from typing import TYPE_CHECKING, Any, TypeVar, cast, final, overload

from music_assistant_models.config_entries import MULTI_VALUE_SPLITTER, ConfigValueType
from music_assistant_models.constants import EXTRA_ATTRIBUTES_TYPES
from music_assistant_models.enums import (
    ChannelLayout,
    ContentType,
    IdentifierType,
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
    ProtocolRole,
)
from music_assistant_models.errors import ActionUnavailable
from music_assistant_models.player import (
    DeviceInfo,
    PlayerMedia,
    PlayerOption,
    PlayerOptionValueType,
    PlayerSoundMode,
    PlayerSource,
)
from music_assistant_models.unique_list import UniqueList
from propcache import under_cached_property as cached_property

from music_assistant.constants import (
    CONF_CACHED_ARP_MAC,
    CONF_ENABLE_ICY_METADATA,
    CONF_ENTRY_SAMPLE_RATES,
    CONF_LIVE_SOURCE_PLAYBACK_QUALITY,
    CONF_PLAYBACK_METHOD,
    CONF_PLAYBACK_QUALITY,
    CONF_RADIO_PLAYBACK_QUALITY,
    CONF_SAMPLE_RATES,
    SAME_AS_PLAYBACK_QUALITY,
    IcyMetadata,
    PlaybackMethod,
    PlaybackQuality,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Sequence

    from music_assistant_models.config_entries import (
        ConfigActionResult,
        ConfigEntry,
        PlayerConfig,
    )
    from music_assistant_models.enums import RepeatMode
    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.queue_item import QueueItem

    from .player import Player
    from .player_provider import PlayerProvider
    from .setup_flow import SetupSession
    from .troubleshoot import TroubleshootProblem

LOGGER = logging.getLogger(__name__)

# TypeVar for config value type inference
_ConfigValueT = TypeVar("_ConfigValueT", bound=ConfigValueType)

# config-derived cached property (propcache key in PlayerProtocol._cache); it is
# only invalidated by set_config, all other cached properties (including those defined
# by provider implementations) are invalidated on every state update
_CONFIG_CACHED_PROPS = frozenset({"enabled"})

# the (sample_rate, bit_depth) pairs the sample rates setting offers
_SAMPLE_RATES_SETTING_PAIRS = [
    (int(sample_rate), int(bit_depth))
    for sample_rate, bit_depth in (
        str(option.value).split(MULTI_VALUE_SPLITTER, 1)
        for option in CONF_ENTRY_SAMPLE_RATES.options or []
    )
]


def _clamp_elapsed_time(elapsed_time: float | None) -> float | None:
    """Return elapsed_time clamped to a non-negative value."""
    return max(0.0, elapsed_time) if elapsed_time is not None else None


class AnnouncementFeature(Enum):
    """
    Server-side hints about how a player behaves during an announcement.

    Read by the players controller to route and time an announcement. Not part of
    PlayerFeature and never sent to clients.
    """

    SUPPORTS_VOLUME = "supports_volume"
    """The native announcement route applies a requested volume level."""

    APPLIES_VOLUME = "applies_volume"
    """The player mixes the clip into running audio and sets/restores the level itself."""

    COORDINATES_START = "coordinates_start"
    """
    The player lines up its start with the other members of a group announcement.

    It also plays the clip in place: it stays in its group, and keeps its own members,
    while the clip plays. Such a player announces under its own lock alone, so
    announcements to several members of one group play at the same time.

    A player reporting this is expected to also report SUPPORTS_VOLUME, so a group
    announcement that fans out to its members is never diverted to the builtin path.
    """


class PlaybackQuirk(Enum):
    """
    Server-side traits of how a player wants its audio delivered.

    Read by the streams controller and by providers that serve a stream themselves. The
    troubleshooter offers the ones that apply to a player by their value, to try others until
    the server restarts, see `PlayerProtocol.applicable_playback_quirks`.
    """

    FETCHES_FILES = "fetches_files"
    """
    The player is built around files rather than streams.

    Such a player wants to know the length of a track up front, and pauses, resumes and
    seeks by asking for a part of it. It gets a track, a podcast episode or an audiobook
    as a file where that is possible, see `StreamsController.item_delivery`. A codec whose
    playable formats declare their deliveries goes by those instead.
    """

    REQUIRES_COMPLETE_FILES = "requires_complete_files"
    """
    The player needs every file to have the length it declared.

    A file (see FETCHES_FILES) declares its length before its audio is known to the
    end, and can end before it. Set this for a player that takes the answer to a request
    past the end of a file as an error instead of as the end of the track. A file that
    misses a little is filled up with silence to its declared length for it, and a track
    that is mixed with its neighbours is no file for it.
    """

    REQUIRES_CONTENT_LENGTH = "requires_content_length"
    """
    The player needs a Content-Length on a stream whose length is not known.

    Set this only for a player that stops or loops the audio without one. Every stream
    without a length then declares one it never reaches, and is held open after its audio
    ends until the player played out what it received. A file (see FETCHES_FILES), the
    parts of an HLS stream and an announcement are sent with their real length.
    """

    REQUIRES_ZERO_WAV_DATA_SIZE = "requires_zero_wav_data_size"
    """The player needs zero instead of 0xFFFFFFFF for unknown WAV data sizes."""

    REQUIRES_CONTENT_RANGE = "requires_content_range"
    """
    The player needs a stream it asks for as a part of a file to be answered as one.

    Set this for a player that asks for a live source or a radio station with a Range
    request that names both ends, and that only plays when the answer is that part of a
    file with a length. Such a request for the first bytes of the stream is answered with
    those bytes of a stream of its own, which declares a size and ends there. Every other
    request is answered as for any player.
    """

    KEEPS_OLD_NEXT_TRACK = "keeps_old_next_track"
    """
    The player keeps the next track it was handed when it gets new media to play.

    Set this for a DLNA renderer that goes on into that old track when the new media ends. The
    track is then taken back before the new media starts, by handing over an empty one. That is
    no part of the UPnP standard, and there are renderers that play nothing after it.
    """


# the deprecated properties of a protocol that a quirk stands for
_DEPRECATED_QUIRK_PROPERTIES = {
    "fetches_files": PlaybackQuirk.FETCHES_FILES,
    "requires_complete_files": PlaybackQuirk.REQUIRES_COMPLETE_FILES,
    "requires_content_length": PlaybackQuirk.REQUIRES_CONTENT_LENGTH,
    "requires_zero_wav_data_size": PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE,
}


class NativeAnnouncementUnavailable(Exception):
    """
    Raised by play_announcement when the player cannot play the announcement natively after all.

    Only before anything of the announcement was heard: the players controller then plays
    it with its default implementation. Never sent to clients.
    """


class Delivery(StrEnum):
    """
    How a player can be handed a stream.

    A file is WAV or MP3, an HLS stream FLAC or Dolby Digital Plus (E-AC-3); a way that a
    playable format names for another codec is not used.
    """

    # one response without a length
    STREAM = "stream"
    # a file with a length, which the player fetches in parts
    FILE = "file"
    # an HLS playlist of fragmented MP4 segments: one with its length for a queue item that has
    # one, a live one for a stream without a length
    HLS = "hls"


@dataclass(frozen=True)
class PlayableFormat:
    """
    A codec a player plays, with the sample rates and bit depths it plays it in.

    The deliveries are the only ways the player takes a stream in the codec, in order of
    preference. None declared leaves it to the traits of its protocol, see
    `PlayerProtocol.deliveries_for`. The channels are the channel counts the player takes a
    stream of the codec in: 2 for stereo, 6 for 5.1 and 8 for 7.1. A layout that is listed
    only in a codec that no playback quality level picks is played for the items with more
    than two channels alone (see `ItemDelivery.multi_channel_codec`). Dolby Digital Plus goes
    out as HLS at 48 kHz only. Passthrough says that the player also decodes what a local
    file in the codec carries beyond its channels, such as Dolby Atmos, so the user can choose
    to have such a file passed through (see `ItemDelivery.passes_through`).
    """

    codec: ContentType
    sample_rates: tuple[int, ...]
    bit_depths: tuple[int, ...]
    deliveries: tuple[Delivery, ...] = ()
    channels: tuple[int, ...] = (2,)
    passthrough: bool = False


def playable_formats_for(
    codecs: Iterable[ContentType], pairs: Iterable[tuple[int, int]]
) -> list[PlayableFormat]:
    """
    Return the playable formats of codecs a player plays in the same sample rates and bit depths.

    :param codecs: The codecs, in order of preference.
    :param pairs: The (sample_rate, bit_depth) pairs the player plays each of them in.
    """
    bit_depths_of_rate: dict[int, set[int]] = {}
    for sample_rate, bit_depth in pairs:
        bit_depths_of_rate.setdefault(sample_rate, set()).add(bit_depth)
    # one format for the sample rates that share their bit depths
    rates_of_bit_depths: dict[tuple[int, ...], list[int]] = {}
    for sample_rate, bit_depths in bit_depths_of_rate.items():
        rates_of_bit_depths.setdefault(tuple(sorted(bit_depths)), []).append(sample_rate)
    return [
        PlayableFormat(codec, tuple(sample_rates), bit_depths)
        for codec in dict.fromkeys(codecs)
        for bit_depths, sample_rates in rates_of_bit_depths.items()
    ]


class PlayerProtocol(ABC):
    """
    Base representation of one device on one protocol, as its provider handles it.

    Player Provider implementations should inherit from this base model.
    """

    # The role this protocol has for its device: the vendor's own control plane (native),
    # control without an audio path, an audio path next to another protocol (audio) or
    # no device at all (virtual). Read when the protocol attaches.
    _attr_role: ProtocolRole = ProtocolRole.NATIVE

    _attr_type: PlayerType = PlayerType.PLAYER
    _attr_channel_layout: ChannelLayout | None = None
    _attr_supported_features: set[PlayerFeature]
    _attr_group_members: list[str]
    _attr_static_group_members: list[str]
    _attr_device_info: DeviceInfo
    _attr_can_group_with: set[str]
    _attr_source_list: list[PlayerSource]
    _attr_sound_mode_list: list[PlayerSoundMode]
    _attr_options: list[PlayerOption]
    _attr_available: bool = True
    _attr_name: str | None = None
    _attr_powered: bool | None = None
    _attr_playback_state: PlaybackState = PlaybackState.IDLE
    _attr_volume_level: int | None = None
    _attr_volume_muted: bool | None = None
    _attr_elapsed_time: float | None = None
    _attr_elapsed_time_last_updated: float | None = None
    _attr_active_source: str | None = None
    _attr_active_sound_mode: str | None = None
    _attr_current_media: PlayerMedia | None = None
    _attr_needs_poll: bool = False
    _attr_poll_interval: int = 30
    _attr_hidden_by_default: bool = False
    _attr_private: bool = False
    _attr_expose_to_ha_by_default: bool = True
    _attr_enabled_by_default: bool = True
    _attr_session_only: bool = False
    _attr_needs_setup: bool = False
    _attr_setup_reason: str | None = None
    _attr_underlying_protocol_id: str | None = None
    # Seconds an external source may sit paused before its session is considered ended.
    # Set this on players whose device keeps a source such as Spotify Connect loaded and
    # paused after the app released it, offering nothing that tells an abandoned session
    # apart from a real pause - time is then the only signal left. Leave at None for
    # devices that report a source they no longer play as stopped by themselves.
    _attr_external_pause_idle_timeout: int | None = None
    # Set this on players whose device names the service it plays itself, so a source
    # on its own source list counts as a takeover of the remembered MA queue. Leave at
    # False for devices that also list the transport our own stream arrives on.
    _attr_trusts_reported_source: bool = False
    _attr_paused_position_reliable: bool = False
    _attr_stops_on_pause: bool = False
    # Set this on players that can drop the item handed over to play next, also once its
    # audio was sent, and play another one in its place.
    _attr_replaces_enqueued_media: bool = False
    # Set this on players that may stop at the end of an item instead of playing the next one.
    _attr_end_of_item_advance_delay: float | None = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Warn once about a protocol class that overrides a deprecated property."""
        super().__init_subclass__(**kwargs)
        if "requires_flow_mode" in cls.__dict__:
            LOGGER.warning(
                "%s.%s overrides requires_flow_mode, which is deprecated and stops being read "
                "in a later release: declare playback_methods instead",
                cls.__module__,
                cls.__qualname__,
            )
        for name, quirk in _DEPRECATED_QUIRK_PROPERTIES.items():
            if name in cls.__dict__:
                LOGGER.warning(
                    "%s.%s overrides %s, which is deprecated and stops being read "
                    "in a later release: declare %s in default_playback_quirks instead",
                    cls.__module__,
                    cls.__qualname__,
                    name,
                    quirk,
                )

    def __init__(self, provider: PlayerProvider, protocol_id: str) -> None:
        """Initialize the protocol object."""
        # set mass as public variable
        self.mass = provider.mass
        self.logger = provider.logger
        # initialize mutable attributes
        self._attr_supported_features = set()
        self._attr_group_members = []
        self._attr_static_group_members = []
        self._attr_device_info = DeviceInfo()
        self._attr_can_group_with = set()
        self._attr_source_list = []
        self._attr_sound_mode_list = []
        self._attr_options = []
        # do not override/overwrite these private attributes below!
        self._cache: dict[str, Any] = {}  # storage dict for cached properties
        self._protocol_id = protocol_id
        self._provider = provider
        self._player: Player | None = None
        self._config = self.mass.config.get_base_protocol_config(protocol_id, self.provider_id)
        self._extra_attributes: dict[str, Any] = {}
        self._reported_mac: str | None = None
        # called once when the protocol is detached from its player
        self._on_detach_callbacks: list[Callable[[], None]] = []

    @property
    def available(self) -> bool:
        """
        Return if the player is available.

        A protocol that rides on another one is available only while that one is attached
        and can play: it reaches its device through it.
        """
        if (underlying_protocol_id := self.underlying_protocol_id) is not None:
            underlying = self.mass.players.get_protocol(underlying_protocol_id)
            if (
                underlying is None
                or underlying.player is None
                or not underlying.available_for_playback
            ):
                return False
        return self._attr_available

    @property
    def type(self) -> PlayerType:
        """Return the type of the player."""
        return self._attr_type

    @property
    def channel_layout(self) -> ChannelLayout | None:
        """Return how the speakers of a multi-channel player are laid out, None if not known."""
        return self._attr_channel_layout

    @property
    def name(self) -> str | None:
        """Return the name of the player."""
        return self._attr_name

    @property
    def supported_features(self) -> set[PlayerFeature]:
        """Return the supported features of the player."""
        return self._attr_supported_features

    @property
    def playback_state(self) -> PlaybackState:
        """Return the current playback state of the player."""
        return self._attr_playback_state

    @property
    def requires_flow_mode(self) -> bool:
        """
        Return if the player needs flow mode for (queue) playback.

        Deprecated: a provider declares `playback_methods` instead.
        """
        # Default implementation: True if the player does not support PlayerFeature.ENQUEUE
        return PlayerFeature.ENQUEUE not in self.supported_features

    @property
    def default_playback_quirks(self) -> set[PlaybackQuirk]:
        """
        Return the quirks in how the player wants its audio delivered.

        Override this for a player that has any of them, see PlaybackQuirk.
        """
        return set()

    @property
    @final
    def playback_quirks(self) -> set[PlaybackQuirk]:
        """
        Return the quirks to deliver the audio of the player by.

        Those are the ones its provider declares, or the ones the user tries instead until the
        server restarts, see `PlayerController.override_playback_quirks`.
        """
        override = self.mass.players.get_playback_quirks_override(self.protocol_id)
        return self.declared_playback_quirks if override is None else override

    @property
    @final
    def declared_playback_quirks(self) -> set[PlaybackQuirk]:
        """Return the quirks the provider declares for the player."""
        return self.default_playback_quirks | {
            # read for a provider that still overrides a deprecated property
            quirk
            for name, quirk in _DEPRECATED_QUIRK_PROPERTIES.items()
            if hasattr(type(self), name) and getattr(self, name)
        }

    @property
    def applicable_playback_quirks(self) -> set[PlaybackQuirk]:
        """
        Return the quirks that make a difference for the player, which a user can try.

        Override this for a player whose provider reads a quirk that no other provider does.
        """
        return set(PlaybackQuirk) - {PlaybackQuirk.KEEPS_OLD_NEXT_TRACK}

    @property
    def can_seek_in_file(self) -> bool:
        """
        Return if the player can seek in the file it plays now, by itself.

        A seek in a queue item that is served to such a player as a file or as an HLS stream
        with its length (see `deliveries_for`) then goes to `seek`, with the position in it,
        instead of starting a new playback at the position. Override this for a player whose
        `seek` moves within such an item, with what the device reports about what it plays now.
        """
        return False

    @property
    def reads_wav_header(self) -> bool:
        """
        Return if the player reads the header of a WAV stream.

        Set this to False for a player that is told the PCM format over its own protocol and
        plays the header of a WAV stream as audio. Such a player gets uncompressed audio as
        raw PCM without a header instead, in the format the Content-Type of the stream states.
        """
        return True

    @property
    def default_icy_metadata(self) -> IcyMetadata | None:
        """
        Return the track info to send inside an endless stream when the user picked none.

        An endless stream is a queue in flow mode, a radio station or a live source. Only a
        player that asks for ICY metadata gets it. Return None for a player that never asks for
        it, or has no use for it: the player then gets no setting for it either.
        """
        return IcyMetadata.DISABLED

    @property
    @final
    def icy_metadata(self) -> IcyMetadata:
        """Return the track info to send inside an endless stream, from its setting."""
        if (default := self.default_icy_metadata) is None:
            return IcyMetadata.DISABLED
        conf_value = self._config.get_value(CONF_ENABLE_ICY_METADATA)
        return IcyMetadata(conf_value) if isinstance(conf_value, str) else default

    @property
    def uses_http_streaming(self) -> bool:
        """
        Return if the player gets its audio as an HTTP stream from the server.

        A player that is fed its audio over a protocol of its own does not get the settings
        that only apply to HTTP streams.
        """
        return True

    @property
    def follows_source_play_times(self) -> bool:
        """
        Return if the player plays a live source at the play times that source gives, if any.

        Those are the times of ``get_audio_source_timing`` on the provider of the source. A
        player that does not follow them plays the audio of a live source as it arrives.
        """
        return False

    @property
    def keeps_live_source_reserve(self) -> bool:
        """
        Return if the player keeps a reserve of its own of the raw PCM of a live source.

        A source that can deliver faster than it plays is then read at playback speed from the
        start. Any other player gets the first half second of it at once, as its reserve.
        """
        return False

    @property
    @final
    def playback_quality_codecs(self) -> dict[PlaybackQuality, ContentType]:
        """
        Return the codec the player is streamed in for each playback quality level it can play.

        The levels are those of the codecs of `playable_formats`, each with the first codec of
        its level. A level left out is listed as unavailable in the settings. A protocol without
        levels gets no playback quality setting.
        """
        codecs: dict[PlaybackQuality, ContentType] = {}
        for playable in self.playable_formats:
            if playable.codec != ContentType.UNKNOWN:
                codecs.setdefault(PlaybackQuality.from_codec(playable.codec), playable.codec)
        return codecs

    @property
    def default_playback_quality(self) -> PlaybackQuality:
        """
        Return the playback quality level to use when the user picked none.

        The default is the highest level of `playback_quality_codecs`: uncompressed audio
        where the player offers it.
        """
        codecs = self.playback_quality_codecs
        # PlaybackQuality lists the levels from high to low; a protocol without levels is
        # streamed in FLAC (see `output_codec`)
        return next(
            (level for level in PlaybackQuality if level in codecs),
            PlaybackQuality.LOSSLESS_COMPRESSED,
        )

    @property
    def playback_quality_protocol_id(self) -> str:
        """
        Return the id of the protocol whose playback quality settings decide what this one is sent.

        That is its own id, unless it is a bridge that sends its audio on in the playback
        quality of the protocol it rides on.
        """
        return self.protocol_id

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """
        Return the codecs the player plays, in order of preference, with their rates and depths.

        A codec can have more than one entry. Each codec gives the player the playback quality
        level it belongs to (see `playback_quality_codecs`); an entry in `ContentType.UNKNOWN`
        gives the sample rates and bit depths of a player whose codec Music Assistant does not
        pick, without a level. Unless the player declares its sample rates (see
        `declares_supported_sample_rates`), the user's sample rates setting narrows them. The
        default is WAV, FLAC and MP3 in every sample rate and bit depth that setting offers.
        """
        return playable_formats_for(
            (ContentType.WAV, ContentType.FLAC, ContentType.MP3), _SAMPLE_RATES_SETTING_PAIRS
        )

    @property
    def declares_supported_sample_rates(self) -> bool:
        """
        Return whether the playable formats hold the sample rates the player plays.

        Otherwise the user's sample rates setting narrows them: an HTTP based player gets the
        generic setting when it gives no sample rates setting of its own.
        """
        return False

    @property
    def needs_short_hls_segments(self) -> bool:
        """
        Return whether the player needs short segments in an HLS stream with a length.

        Set this for a player that can not hold two segments of 10 seconds of FLAC: it gets
        segments of 2 seconds. A live HLS stream has short segments for every player.
        """
        return False

    @final
    def deliveries_for(self, codec: ContentType) -> tuple[Delivery, ...]:
        """
        Return the ways the player can be handed a stream in a codec, in order of preference.

        Those the playable formats of the codec declare, and only those. Else what the traits
        of the protocol give: a file for a player with `PlaybackQuirk.FETCHES_FILES`,
        then a stream for what can be handed over in no other way.

        :param codec: The codec the stream is in.
        """
        declared = [
            delivery
            for playable in self.playable_formats
            if playable.codec == codec
            for delivery in playable.deliveries
        ]
        if declared:
            return tuple(dict.fromkeys(declared))
        if PlaybackQuirk.FETCHES_FILES in self.playback_quirks:
            return (Delivery.FILE, Delivery.STREAM)
        return (Delivery.STREAM,)

    @final
    def deliverable_codec(self, codec: ContentType, deliveries: Iterable[Delivery]) -> ContentType:
        """
        Return the codec a stream goes out in that can only be handed over in some ways.

        That is the codec itself when the player takes it in one of those ways (see
        `deliveries_for`), else the uncompressed level of the player.

        :param codec: The codec the player is streamed in.
        :param deliveries: The ways the stream can be handed over.
        """
        if not set(deliveries).isdisjoint(self.deliveries_for(codec)):
            return codec
        return self.playback_quality_codecs.get(
            PlaybackQuality.LOSSLESS_UNCOMPRESSED, ContentType.WAV
        )

    @property
    @final
    def output_codec(self) -> ContentType:
        """Return the codec the player is streamed in, from its playback quality setting."""
        codecs = self.playback_quality_codecs
        if not codecs:
            return ContentType.FLAC
        conf_quality = self._config.get_value(CONF_PLAYBACK_QUALITY)
        # a stored level the protocol does not offer now falls back to the default
        if isinstance(conf_quality, str) and conf_quality in codecs:
            return codecs[PlaybackQuality(conf_quality)]
        return codecs.get(self.default_playback_quality) or next(iter(codecs.values()))

    @property
    def live_source_codecs(self) -> dict[PlaybackQuality, ContentType]:
        """
        Return the codec the player is streamed a live source in, for each level it can play one in.

        A live source is a source such as Spotify Connect or AirPlay Receiver that plays on the
        player. A level left out is listed as unavailable in the setting for live sources. The
        default is the levels of `playback_quality_codecs` plus uncompressed audio as WAV.
        """
        return {
            PlaybackQuality.LOSSLESS_UNCOMPRESSED: ContentType.WAV,
            **self.playback_quality_codecs,
        }

    @property
    def default_live_source_quality(self) -> PlaybackQuality | None:
        """
        Return the playback quality level for a live source when the user picked none.

        None plays a live source in the playback quality of the player, which only a protocol
        whose `live_source_codecs` hold all of its `playback_quality_codecs` can do.
        """
        return None

    @property
    @final
    def live_sources_can_follow_playback_quality(self) -> bool:
        """Return whether a live source can be streamed at every playback quality level."""
        return self.playback_quality_codecs.items() <= self.live_source_codecs.items()

    @final
    def output_codec_for(self, media_type: MediaType, source_is_lossy: bool = False) -> ContentType:
        """
        Return the codec the player is streamed a kind of media in.

        A live source and a radio station follow a playback quality setting of their own. A
        podcast episode and an audiobook follow their source: one that is known to be lossy
        is streamed in the compressed level, when the player has one. Anything else takes the
        playback quality of the player (see `output_codec`).

        :param media_type: The type of the media to stream.
        :param source_is_lossy: Whether the radio station, podcast episode or audiobook is
            known to hold lossy audio.
        """
        if media_type == MediaType.AUDIO_SOURCE:
            return self._live_source_codec()
        if media_type == MediaType.RADIO:
            return self._radio_codec(source_is_lossy)
        if media_type in (MediaType.PODCAST_EPISODE, MediaType.AUDIOBOOK):
            return self._codec_following_source(source_is_lossy)
        return self.output_codec

    @property
    def playback_methods(self) -> set[PlaybackMethod]:
        """
        Return the playback methods the player can play a queue with.

        A method left out is listed as unavailable in the settings. Every player is offered
        track by track and the continuous stream, and the player queue with
        `PlayerFeature.ENQUEUE`. A player that plays track by track gets each next item from the
        queue once it went idle at the end of an item, so it must report the item it plays and
        its position while it plays (see also `requests_next_item`). Override this to leave
        track by track out for a player that gets a queue as one stream pushed to it, or that
        cannot report the end of an item.
        """
        if type(self).requires_flow_mode is not PlayerProtocol.requires_flow_mode:
            # read for a provider that still overrides the deprecated requires_flow_mode
            if self.requires_flow_mode:
                return {PlaybackMethod.CONTINUOUS}
            return {PlaybackMethod.PLAYER_QUEUE, PlaybackMethod.CONTINUOUS}
        methods = {PlaybackMethod.TRACK_BY_TRACK, PlaybackMethod.CONTINUOUS}
        if PlayerFeature.ENQUEUE in self.supported_features:
            methods.add(PlaybackMethod.PLAYER_QUEUE)
        return methods

    @property
    def default_playback_method(self) -> PlaybackMethod:
        """
        Return the playback method to use when the user picked none.

        The default is the player queue when the protocol offers it, else the continuous stream.
        """
        if PlaybackMethod.PLAYER_QUEUE in self.playback_methods:
            return PlaybackMethod.PLAYER_QUEUE
        return PlaybackMethod.CONTINUOUS

    @property
    @final
    def playback_method(self) -> PlaybackMethod:
        """Return the playback method the player plays a queue with, from its setting."""
        conf_method = self._config.get_value(CONF_PLAYBACK_METHOD)
        # a stored method the protocol does not offer now falls back to the default
        if isinstance(conf_method, str) and conf_method in self.playback_methods:
            return PlaybackMethod(conf_method)
        return self.default_playback_method

    @property
    def requests_next_item(self) -> bool:
        """
        Return if the player asks for the next item of a queue itself when it plays track by track.

        The queue then leaves such a player alone at the end of an item, instead of starting
        the next item on it.
        """
        return False

    def pull_channel_count(
        self, source_channels: int | None, joining: Sequence[PlayerProtocol] = ()
    ) -> int | None:
        """
        Return the channel count this protocol pulls the audio of a source in, or None.

        None, the default, is for a protocol that plays the stream of the streams controller
        as it is (see `StreamsAudio.stream_channel_count`). A protocol that pulls raw PCM
        (`StreamsController.get_stream()`) and converts it for each of its players itself
        returns the count it asks for there: 2, 6 (5.1) or 8 (7.1). The audio of a queue
        item is kept ready for that count, and two items are mixed into each other only when
        they are pulled in the same count.

        :param source_channels: Channel count of the source, None for the most channels the
            protocol pulls any source in.
        :param joining: Protocols that are to join the group of this one before it plays.
        """
        return None

    def layout_channel_count(self) -> int | None:
        """
        Return the channel count of the 5.1 or 7.1 layout this protocol plays music in, or None.

        That is the layout its output channels setting asks for when its playable formats list it
        for the codec music goes out in, whoever it plays with (see
        `StreamsAudio.requested_channel_count`). None for stereo, also for a player that
        plays the layout only for items with more than two channels (see
        `ItemDelivery.multi_channel_codec`): its other music plays in stereo.
        """
        channels = self.mass.streams.audio.requested_channel_count(self, self.output_codec)
        return channels if channels > 2 else None

    def live_stream_head_start(self, codec: ContentType) -> float:
        """
        Return the seconds of silence a live stream in the given codec starts with for this player.

        Applies to a live source that plays on the player (such as Spotify Connect or AirPlay
        Receiver), never to a radio station. Such a source has no audio ahead of itself when it
        starts. A player that needs some gets this much silence first, and silence again
        whenever the stream falls under half of that ahead of real time. The default, 0, sends a
        live stream as it comes.

        :param codec: The codec the player is streamed in.
        """
        return 0

    def has_received_next_item(self, queue_item: QueueItem) -> bool:
        """
        Return whether the player already holds the given queue item as the one it plays next.

        Outside flow mode, a crossfade into an item the player has not received yet is
        skipped, so that boundary plays gapless instead. The default is True: a player that
        takes its next item from `enqueue_next_media` gets it before the boundary. Override
        this for a player that learns its next item another way, such as by reading a queue
        itself.

        :param queue_item: The queue item that follows the one playing out.
        """
        return True

    def on_file_requested_again(self) -> None:  # noqa: B027
        """
        Handle the player asking again for the file of the track it plays.

        A player that fetches files does so when it resumes or seeks by itself, see
        `PlaybackQuirk.FETCHES_FILES`. Override this for a player that does not report its
        new position by itself, to read its state back from the device. It is called on the
        event loop and must return quickly.
        """

    def on_queue_position_served(self, queue_index: int, queue_item_id: str) -> None:  # noqa: B027
        """
        Handle callback when a stream request addressed by queue position arrives.

        Called for every such GET request, before it is answered.

        :param queue_index: The queue position the player fetched.
        :param queue_item_id: The queue item that is served for that position.
        """
        # optional callback, for a player that fetches its queue items by position

    def resolve_output_protocol(self) -> PlayerProtocol:
        """
        Return the protocol that renders the audio of a stream asked for under this protocol's id.

        That is this protocol itself. Override this for a protocol whose streams another
        protocol renders, such as a group whose leader plays its stream: the output format,
        DSP and stream callbacks are then those of that protocol.
        """
        return self

    @property
    def device_info(self) -> DeviceInfo:
        """
        Return the device info of the player.

        Software players that share a host report an id of their own instance among its
        identifiers as UUID or SERIAL_NUMBER, and the zones of one chassis their zone as ZONE
        (MAIN_ZONE for the zone the protocols of the chassis without a zone play on).
        """
        return self._attr_device_info

    @property
    def elapsed_time(self) -> float | None:
        """Return the elapsed time in (fractional) seconds of the current track (if any)."""
        return _clamp_elapsed_time(self._attr_elapsed_time)

    @property
    def elapsed_time_last_updated(self) -> float | None:
        """
        Return when the elapsed time was last updated.

        return: The (UTC) timestamp when the elapsed time was last updated,
        or None if it was never updated (or unknown).
        """
        return self._attr_elapsed_time_last_updated

    @property
    def needs_poll(self) -> bool:
        """Return if the player needs to be polled for state updates."""
        return self._attr_needs_poll

    @property
    def poll_interval(self) -> int:
        """
        Return the (dynamic) poll interval for the player.

        Only used if 'needs_poll' is set to True.
        This should return the interval in seconds.
        """
        return self._attr_poll_interval

    @property
    def hidden_by_default(self) -> bool:
        """Return if the player should be hidden in the UI by default."""
        return self._attr_hidden_by_default

    @property
    def private(self) -> bool:
        """Return if the player may not be offered to other clients as a target."""
        return self._attr_private

    @property
    def expose_to_ha_by_default(self) -> bool:
        """Return if the player should be exposed to Home Assistant by default."""
        return self._attr_expose_to_ha_by_default

    @property
    def enabled_by_default(self) -> bool:
        """Return if the player should be enabled by default."""
        return self._attr_enabled_by_default

    @property
    def session_only(self) -> bool:
        """
        Return if the player only exists while its device is connected.

        True for something that is no device to keep track of once it is gone, such as
        a browser tab, an app or a virtual player.
        """
        return self._attr_session_only

    @property
    def static_group_members(self) -> list[str]:
        """
        Return the static group members for a player group.

        For PlayerType.GROUP return the ids of members that must/can not be removed by the
        user: player ids for a ProtocolRole.VIRTUAL protocol, else protocol ids.
        For all other player types return an empty list.
        """
        return self._attr_static_group_members

    @property
    def needs_setup(self) -> bool:
        """
        Return if the player needs setup.

        If True, the player needs some sort of (initial) setup before it can be used,
        such as completing an authentication flow or providing additional configuration.
        """
        return self._attr_needs_setup

    @property
    def setup_reason(self) -> str | None:
        """
        Return a short (translatable) slug describing why the player needs setup.

        Only meaningful while ``needs_setup`` is True; surfaced next to the "Setup
        required" indicator so the UI can explain what to do (e.g. "pairing_required"
        or "password_required"). Returns None when there is no specific reason.
        """
        return self._attr_setup_reason

    @property
    @final
    def available_for_playback(self) -> bool:
        """
        Return if the protocol can currently be used to play (or control) audio.

        A device that is reachable but still needs setup - an unpaired AirPlay
        receiver, for example - can not accept a stream, so it must never be
        picked as an output protocol or command target. Neither can a protocol
        the user switched off.
        """
        return self.enabled and self.available and not self.needs_setup

    @property
    @final
    def implements_setup_flow(self) -> bool:
        """Return if this player implements its own interactive setup flow."""
        return type(self).run_setup_flow is not PlayerProtocol.run_setup_flow

    @property
    def setup_flow_available(self) -> bool:
        """
        Return if this player's setup flow currently has anything to offer.

        Override to hide the reconfigure action while there is nothing left to set up,
        so the user is not sent into a flow that can only abort. Only consulted for a
        player that implements a flow of its own.
        """
        return True

    @property
    @final
    def has_setup_flow(self) -> bool:
        """
        Return if an interactive setup flow can be started for this protocol.

        Unlike ``needs_setup`` this stays True once setup completed, so the UI can
        offer to re-run the flow on demand (e.g. to redo a pairing step that was skipped).
        """
        return self.implements_setup_flow and self.setup_flow_available

    @property
    def powered(self) -> bool | None:
        """
        Return if the player is powered on.

        If the player does not support PlayerFeature.POWER,
        or the state is (currently) unknown, this property may return None.
        """
        return self._attr_powered

    @property
    def volume_level(self) -> int | None:
        """
        Return the current volume level (0..100) of the player.

        If the player does not support PlayerFeature.VOLUME_SET,
        or the state is (currently) unknown, this property may return None.
        """
        return self._attr_volume_level

    @property
    def volume_muted(self) -> bool | None:
        """
        Return the current mute state of the player.

        If the player does not support PlayerFeature.VOLUME_MUTE,
        or the state is (currently) unknown, this property may return None.
        """
        return self._attr_volume_muted

    @property
    def can_glide_volume(self) -> bool:
        """
        Return if the volume can glide to a new level right now.

        Only consulted for a player that supports PlayerFeature.SMOOTH_VOLUME. Override this
        for one that takes a quick series of levels only some of the time.
        """
        return True

    @property
    def active_source(self) -> str | None:
        """
        Return the (id of) the active source of the player.

        Set to None if the player is not currently playing a source or
        the id of this protocol if it is currently playing a MA queue,
        else the id of the source it plays, such as one of its source_list.
        """
        return self._attr_active_source

    @property
    def external_pause_idle_timeout(self) -> int | None:
        """
        Return the seconds an external source may sit paused before its session counts as ended.

        None for a device that reports a source it no longer plays as stopped by itself.
        """
        return self._attr_external_pause_idle_timeout

    @property
    def trusts_reported_source(self) -> bool:
        """
        Return whether a source this player lists for itself counts as a takeover.

        Most devices do not report their active source accurately, so only the sources
        in EXTERNAL_SOURCES are trusted. A provider that does report accurately can opt
        in, so a service Music Assistant has no name of its own for is recognised too.
        """
        return self._attr_trusts_reported_source

    @property
    def paused_position_reliable(self) -> bool:
        """
        Return if the paused player's elapsed time is the device's own report of its position.

        A paused player's position is not trusted by default, as many players reset or
        freeze it. Set this only while the elapsed time comes from the device itself,
        so the queue (also in flow mode) follows it while paused.
        """
        return self._attr_paused_position_reliable

    @property
    def stops_on_pause(self) -> bool:
        """
        Return whether a pause of what the player plays now would stop it instead.

        Set (or override) this for a player that supports PlayerFeature.PAUSE but can not
        resume what it plays now, so its pause stops it. Its pause is then not called but it is
        stopped, as a player without a pause of its own: its own queue shows as paused until the
        pause timeout and plays on from where it was.
        """
        return self._attr_stops_on_pause

    @property
    def replaces_enqueued_media(self) -> bool:
        """
        Return if the player can still replace the item handed over to play next.

        The queue then keeps that item free to move until shortly before it plays or a crossfade
        into it is prepared, and hands over the item that follows instead.
        """
        return self._attr_replaces_enqueued_media

    @property
    def end_of_item_advance_delay(self) -> float | None:
        """
        Return the seconds after which the queue plays on for a player that stopped at an item end.

        Read while the player plays from its own queue (`PlaybackMethod.PLAYER_QUEUE`). A player
        that stopped at the end of an item while a next one is pending gets that much time to
        play on by itself, also when it was handed the next item, before the queue starts that
        item on it. None leaves the player alone.
        """
        return self._attr_end_of_item_advance_delay

    @property
    def group_members(self) -> list[str]:
        """
        Return the group members of the player.

        If there are other players synced/grouped with this player,
        this should return the protocol id's of this provider synced to this player
        (player ids for a ProtocolRole.VIRTUAL protocol).
        A sync leader includes its own id (as first item in the list), a
        PlayerType.GROUP lists its members only.

        If there are currently no group members, this should return an empty list.
        """
        return self._attr_group_members

    @property
    def live_session_members(self) -> list[str]:
        """
        Return the id's of the players that take part in this player's live playback session.

        Defaults to :attr:`group_members`, which is the right answer where grouping and
        the playback session are the same thing. Providers where the two drift apart
        (a member the session dropped, one that never managed to join it, or no session
        at all) should override this and answer from the session itself, so callers can
        tell actual playback partners from tracked group membership.
        """
        return self.group_members

    @property
    def can_hand_over_session(self) -> bool:
        """
        Return whether the sync session this player leads plays on when it leaves the session.

        A sync group then changes its leader without a stop and without a restart: it calls
        `set_members` with only this player's own id in `player_ids_to_remove`, which must
        keep the session playing for its members, and then `set_members` with the remaining
        members in `player_ids_to_add` on a member the session still feeds (see
        `live_session_members`), which leads the session from then on. Without it, the group
        stops the session and forms it anew around another leader, with a short gap.
        The answer may depend on what the player plays at the moment it is asked.
        """
        return False

    @property
    def hands_over_own_queue(self) -> bool:
        """
        Return whether the own queue of this player plays on when it leaves the group it leads.

        A `set_members` call with only this player's own id in `player_ids_to_remove` then keeps
        the group playing, led by a member the devices pick, and moves the playing queue of this
        player to the player of that member (`move_playing_queue`) before it returns. A call that
        returns without that move leaves the queue to be stopped and started again on a member,
        as it is without this. The answer may depend on what the player plays at the moment it
        is asked.
        """
        return False

    @property
    def can_group_with(self) -> set[str]:
        """
        Return the id's of players this player can group with.

        This should return set of protocol id's this player can group/sync with
        (player ids for a ProtocolRole.VIRTUAL protocol)
        or just the provider's instance_id if all players can group with each other.
        """
        return self._attr_can_group_with

    @property
    def native_grouping_requires_own_stream(self) -> bool:
        """
        Return whether native grouping only works while this player renders its own stream.

        Device-side grouping keeps working whatever feeds the leader, so members can
        stay natively grouped while the leader streams over another protocol.
        Grouping that attaches members to the leader's own stream has nothing for
        them to join once the leader moves to a protocol.
        """
        return False

    @property
    def is_active_session(self) -> bool:
        """
        Return whether this group player is currently holding (capturing) its members.

        Used by the state derivation to decide whether children should be
        considered "owned" by this group at this moment. Non-group players should
        always return ``False``. Group implementations should return ``True`` while
        a session is being formed, while it is actively playing/paused, and during
        any idle grace period; and ``False`` once the group is fully dormant.
        While it is ``True``, a STOP command calls ``stop()`` also when the group is idle.
        """
        return False

    @property
    def synced_to(self) -> str | None:
        """Return the id of the protocol this player is synced to (sync leader)."""
        # default implementation, feel free to override if your
        # provider has a more efficient way to determine this
        if self.type == PlayerType.GROUP:
            return None
        for protocol in self.mass.players.iter_protocols(self.provider_id):
            if protocol.type == PlayerType.GROUP or not protocol.available:
                continue
            if self.protocol_id in protocol.group_members and protocol is not self:
                return protocol.protocol_id
        return None

    @property
    def current_media(self) -> PlayerMedia | None:
        """Return the current media being played by the player."""
        return self._attr_current_media

    @property
    def source_list(self) -> list[PlayerSource]:
        """Return list of available (native) sources for this player."""
        return self._attr_source_list

    @property
    def active_sound_mode(self) -> str | None:
        """Return active sound mode of this player."""
        return self._attr_active_sound_mode

    @cached_property
    def sound_mode_list(self) -> UniqueList[PlayerSoundMode]:
        """Return available PlayerSoundModes for Player."""
        return UniqueList(self._attr_sound_mode_list)

    @cached_property
    def options(self) -> UniqueList[PlayerOption]:
        """Return all PlayerOptions for Player."""
        return UniqueList(self._attr_options)

    @property
    def default_output_protocol_domain(self) -> str | None:
        """
        Return the protocol domain this player prefers as its default output, if any.

        A player that has no native audio path of its own (e.g. a control/grouping shell
        for a device whose playback runs over an audio protocol) can point the automatic
        output selection at a specific protocol domain (such as ``dlna``). The base player
        has no preference; an explicit user selection always overrides this default.
        """
        return None

    @property
    def grouping_locked(self) -> bool:
        """
        Return whether ALL grouping must be suppressed in this player's exposed state.

        This is the broad, final lock: while it holds, ``SET_MEMBERS`` is withdrawn and no
        group targets are offered in the final state, even ones an audio protocol of the
        player would otherwise supply. It must therefore be reserved for a genuinely read-only
        topology — for example a device in an externally-created cross-backend group that
        Music Assistant keeps read-only — and NOT used merely because a device's own native
        grouping capability is unavailable. A provider that only wants to disable its native
        grouping path (e.g. while its control API is unreachable) should instead withhold the
        native ``SET_MEMBERS`` from ``supported_features`` and return no native
        ``can_group_with`` candidates, leaving core free to still group via an audio protocol.
        """
        return False

    @property
    def prefer_native_grouping(self) -> bool:
        """
        Return whether this player should group natively before any audio protocol.

        A device that runs its own multiroom (e.g. a LinkPlay speaker exposed as a control
        shell) should keep grouping on its native path rather than route it through a linked
        AirPlay/DLNA protocol that merely happens to be its preferred playback output. When
        this is set, grouping selection tries native grouping first; the usual compatibility
        checks still decide whether native grouping is actually possible, and every other
        player keeps the default protocol-first ordering. A group that is on an audio protocol
        that can group members already, and that the player can play on, takes the player on
        that protocol instead. Playback output selection is unaffected.
        """
        return False

    def is_native_group_compatible(self, other: PlayerProtocol) -> bool:
        """
        Return whether this player can natively group with the given player.

        Native grouping normally works between any two players of the same provider
        instance. A provider that hosts several incompatible device backends behind a
        single instance can narrow this so the grouping layer never routes a cross-backend
        pair onto a native group it cannot form.

        :param other: The player considered for a native group with this one.
        """
        return self.provider.instance_id == other.provider.instance_id

    @asynccontextmanager
    async def prepare_play_media(self) -> AsyncIterator[None]:
        """Scope provider preparation across auto-power and the ensuing playback."""
        yield

    async def power(self, powered: bool) -> None:
        """
        Handle POWER command on the player.

        Will only be called if the PlayerFeature.POWER is supported.

        :param powered: bool if player should be powered on or off.
        """
        raise NotImplementedError("power needs to be implemented when PlayerFeature.POWER is set")

    async def volume_set(self, volume_level: int) -> None:
        """
        Handle VOLUME_SET command on the player.

        Will only be called if the PlayerFeature.VOLUME_SET is supported.

        :param volume_level: volume level (0..100) to set on the player.
        """
        raise NotImplementedError(
            "volume_set needs to be implemented when PlayerFeature.VOLUME_SET is set"
        )

    async def volume_mute(self, muted: bool) -> None:
        """
        Handle VOLUME MUTE command on the player.

        Will only be called if the PlayerFeature.VOLUME_MUTE is supported.

        :param muted: bool if player should be muted.
        """
        raise NotImplementedError(
            "volume_mute needs to be implemented when PlayerFeature.VOLUME_MUTE is set"
        )

    async def play(self) -> None:
        """Handle PLAY command on the player."""
        raise NotImplementedError("play needs to be implemented")

    async def stop(self) -> None:
        """
        Handle STOP command on the player.

        Will be called to stop the stream/playback if the player has play_media support.
        """
        raise NotImplementedError(
            "stop needs to be implemented when PlayerFeature.PLAY_MEDIA is set"
        )

    async def pause(self) -> None:
        """
        Handle PAUSE command on the player.

        Will only be called if the player reports PlayerFeature.PAUSE is supported.
        """
        raise NotImplementedError("pause needs to be implemented when PlayerFeature.PAUSE is set")

    async def hold(self) -> None:
        """
        Silence the player while what it plays is paused, ready for a play_media to play on.

        Called instead of pause for a stream that ends with the pause, so the player does not
        have to support pausing. A player that can stay connected meanwhile keeps its connection;
        by default it is stopped.
        """
        await self.stop()

    async def next_track(self) -> None:
        """
        Handle NEXT_TRACK command on the player.

        Will only be called if the player reports PlayerFeature.NEXT_PREVIOUS
        is supported and the player's currently selected source supports it.
        """
        raise NotImplementedError(
            "next_track needs to be implemented when PlayerFeature.NEXT_PREVIOUS is set"
        )

    async def previous_track(self) -> None:
        """
        Handle PREVIOUS_TRACK command on the player.

        Will only be called if the player reports PlayerFeature.NEXT_PREVIOUS
        is supported and the player's currently selected source supports it.
        """
        raise NotImplementedError(
            "previous_track needs to be implemented when PlayerFeature.NEXT_PREVIOUS is set"
        )

    async def seek(self, position: int) -> None:
        """
        Handle SEEK command on the player.

        Seek to a specific position in the current track.
        Will only be called if the player reports PlayerFeature.SEEK is
        supported and the player is NOT currently playing a MA queue, or
        when it reports `can_seek_in_file` for the queue item it plays as a file or as an HLS
        stream with its length.

        :param position: The position to seek to, in seconds.
        """
        raise NotImplementedError("seek needs to be implemented when PlayerFeature.SEEK is set")

    async def resync_live_source(  # noqa: B027
        self, get_position: Callable[[], float | None]
    ) -> None:
        """
        Play on from what a live source delivers now, at the position it jumped to.

        What the player still has queued is the audio from before the jump. A player that
        queues a long lead can drop it here, so the new position is heard sooner.

        :param get_position: Returns the source's position now, in seconds, or None
            when the source does not play; read at the moment the re-sync starts.
        """

    async def set_shuffle(self, shuffle_enabled: bool) -> None:
        """
        Handle SET SHUFFLE command on the player.

        Will only be called if the player's currently active source declares
        ``can_shuffle``.

        :param shuffle_enabled: Whether the source should play its content shuffled.
        """
        raise NotImplementedError(
            "set_shuffle needs to be implemented when a source declares can_shuffle"
        )

    async def set_repeat(self, repeat_mode: RepeatMode) -> None:
        """
        Handle SET REPEAT command on the player.

        Will only be called if the player's currently active source declares
        ``can_repeat``.

        :param repeat_mode: The repeat mode the source should apply.
        """
        raise NotImplementedError(
            "set_repeat needs to be implemented when a source declares can_repeat"
        )

    async def play_media(
        self,
        media: PlayerMedia,
    ) -> None:
        """
        Handle PLAY MEDIA command on given player.

        This is called by the Player controller to start playing Media on the player,
        which can be a MA queue item/stream or a native source.
        The provider's own implementation should work out how to handle this request.

        :param media: Details of the item that needs to be played on the player.
        """
        raise NotImplementedError(
            "play_media needs to be implemented when PlayerFeature.PLAY_MEDIA is set"
        )

    def get_shared_stream(
        self, media: PlayerMedia, pcm_format: AudioFormat
    ) -> AsyncGenerator[bytes] | None:
        """
        Return the audio of the one stream this group renders for all of its members.

        Override in the protocol of a group that hands its members media of a stream it
        produces itself. A member that takes raw audio asks for it here, under the media
        it was handed (whose ``source_id`` is the id of the queue of the group player).

        :param media: The media a member was asked to play.
        :param pcm_format: The PCM format the member wants the audio in.
        :return: The audio, or None when the media is not that of such a shared stream.
        """
        return None

    def get_shared_stream_url(self, media: PlayerMedia, protocol: PlayerProtocol) -> str | None:
        """
        Return the url of the one stream this group renders for all of its members.

        Override in the protocol of a group that hands its members media of a stream it
        produces itself. A member that fetches its audio over HTTP asks for the url here,
        under the media it was handed (whose ``source_id`` is the id of the queue of the
        group player), once the protocol that plays it is known.

        :param media: The media a member was asked to play.
        :param protocol: The protocol of the member that plays the media.
        :return: The url, or None when the media is not that of such a shared stream.
        """
        return None

    def plays_shared_stream(self, media: PlayerMedia) -> bool:
        """
        Return whether this group still plays the one stream it handed a member as this media.

        Override in the protocol of a group that hands its members media of a stream it
        produces itself. A member that lost that stream asks here whether to fetch it again.

        :param media: The media a member was asked to play.
        :return: Whether the stream the media belongs to still plays, with the member it was
            handed to still in the group; False for any other media.
        """
        return False

    def leave_shared_stream(self, media: PlayerMedia) -> None:
        """
        Let the member this group handed this media go, as it no longer plays it.

        Override in the protocol of a group that hands its members media of a stream it
        produces itself. A member that another app or source took over tells the group here,
        so the group plays on without it.

        :param media: The media a member was asked to play.
        """
        return

    async def on_group_content_takeover(self) -> object | None:
        """Prepare a protocol group before a new content owner joins it."""
        return None

    async def on_group_content_takeover_finished(self, token: object) -> None:
        """Finish a protocol-group content takeover transaction."""
        return

    async def on_group_content_takeover_aborted(self, token: object) -> None:
        """Abort a protocol-group content takeover without publishing old content."""
        return

    async def enqueue_next_media(self, media: PlayerMedia) -> None:
        """
        Handle enqueuing of the next (queue) item on the player.

        Called when player reports it started buffering a queue item
        and when the queue items updated.

        A PlayerProvider implementation is in itself responsible for handling this
        so that the queue items keep playing until its empty or the player stopped.

        Will only be called if the player reports PlayerFeature.ENQUEUE is
        supported and the player is currently playing a MA queue.

        This will NOT be called if the end of the queue is reached (and repeat disabled).
        This will NOT be called if the player is using flow mode to playback the queue.
        This will NOT be called if the player plays the queue track by track.

        :param media: Details of the item that needs to be enqueued on the player.
        """
        raise NotImplementedError(
            "enqueue_next_media needs to be implemented when PlayerFeature.ENQUEUE is set"
        )

    @property
    def announcement_features(self) -> set[AnnouncementFeature]:
        """
        Return the announcement-behaviour hints for this player.

        SUPPORTS_VOLUME is reported by default: an announcement played through the
        builtin path always applies the level via the device volume, and most native
        routes honour it too. A provider whose native announcement ignores the level
        drops it, so the controller uses the builtin path once a level is requested.
        APPLIES_VOLUME and COORDINATES_START are opt-in (see AnnouncementFeature).
        """
        return {AnnouncementFeature.SUPPORTS_VOLUME}

    async def play_announcement(
        self, announcement: PlayerMedia, volume_level: int | None = None
    ) -> None:
        """
        Handle (native) playback of an announcement on the player.

        Will only be called if the PlayerFeature.PLAY_ANNOUNCEMENT is supported.

        :param announcement: Details of the announcement that needs to be played on the player.
        :param volume_level: The volume level to play the announcement at (0..100).
            If not set, the player should use the current volume level.
        :raises NativeAnnouncementUnavailable: If the player turns out unable to play it,
            before anything of it was heard.
        """
        raise NotImplementedError(
            "play_announcement needs to be implemented when PlayerFeature.PLAY_ANNOUNCEMENT is set"
        )

    @asynccontextmanager
    async def prepare_select_source(self, source: str) -> AsyncIterator[None]:
        """
        Scope provider preparation across auto-power and the ensuing source selection.

        :param source: The source(id) that is about to be selected.
        """
        yield

    async def select_source(self, source: str) -> None:
        """
        Handle SELECT SOURCE command on the player.

        Will only be called if the PlayerFeature.SELECT_SOURCE is supported.

        :param source: The source(id) to select, as defined in the source_list.
        """
        raise NotImplementedError(
            "select_source needs to be implemented when PlayerFeature.SELECT_SOURCE is set"
        )

    async def select_sound_mode(self, sound_mode: str) -> None:
        """
        Handle SELECT SOUND MODE command on the player.

        Will only be called if the PlayerFeature.SELECT_SOUND_MODE is supported.

        :param sound_mode: The sound_mode(id) to select, as defined in the sound_mode_list.
        """
        raise NotImplementedError(
            "select_sound_mode needs to be implemented when PlayerFeature.SELECT_SOUND_MODE is set"
        )

    async def set_option(self, option_key: str, option_value: PlayerOptionValueType) -> None:
        """
        Handle SET_OPTION command on the player.

        Will only be called if the PlayerFeature.OPTIONS is supported.

        :param option_key: The option_key of the PlayerOption
        :param option_value: The new value of the PlayerOption
        """
        raise NotImplementedError(
            "set_option needs to be implemented when PlayerFeature.OPTIONS is set"
        )

    async def set_members(
        self,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """
        Handle SET_MEMBERS command on the player.

        Group or ungroup the given child player(s) to/from this player.
        Will only be called if the PlayerFeature.SET_MEMBERS is supported.

        :param player_ids_to_add: List of protocol id's to add to the group
            (player ids for a ProtocolRole.VIRTUAL protocol).
        :param player_ids_to_remove: List of protocol id's to remove from the group
            (player ids for a ProtocolRole.VIRTUAL protocol).
        """
        raise NotImplementedError(
            "set_members needs to be implemented when PlayerFeature.SET_MEMBERS is set"
        )

    async def poll(self) -> None:
        """
        Poll player for state updates.

        This is called by the players controller
        if the 'needs_poll' property is True.
        """
        raise NotImplementedError("poll needs to be implemented when needs_poll is True")

    async def can_restart_lost_stream(self) -> bool:
        """Check for a source change at the device before recovering a lost stream."""
        return True

    async def refresh_volume(self) -> None:  # noqa: B027
        """
        Read the level and mute of the device afresh, before another protocol acts on them.

        Called right before an AirPlay session of the same device starts at the level of this
        protocol, so a protocol that only learns a change made on the device itself (with its
        remote or its app) at its next poll can read it first. A device that does not answer
        keeps the level this protocol holds; that is handled here, nothing is raised. The
        default keeps the level as it is.
        """

    async def get_config_entries(self) -> list[ConfigEntry]:
        """
        Return all (provider/player specific) Config Entries for the player.

        Called only for an existing player: read current values via ``self.config``/
        ``self.get_config_value`` and capabilities via ``self.supported_features``.
        To override a default config entry, define an entry with the same key.
        Include ``ConfigEntryType.ACTION`` entries for one-shot buttons and handle their
        presses in ``handle_config_action``.
        """
        return []

    async def handle_config_action(
        self, action: str
    ) -> list[ConfigEntry] | ConfigActionResult | None:
        """
        Run the one-shot side effect for a pressed action button from this player's config.

        Override to run the side effect for each ``ConfigEntryType.ACTION`` entry this
        player declares. Return a ``ConfigActionResult`` to report the outcome (a message
        to show and/or a url to open), or None when there is nothing to report. Raise to
        report failure to the caller. Returning entries re-renders the config form from the
        owning player's freshly resolved entries; the returned entries themselves are not
        shown, so they serve only as the signal that a re-render is needed.

        :param action: The action id of the pressed button (an entry's ``action`` key).
        """
        raise ActionUnavailable(f"Unknown action: {action}")

    async def get_troubleshoot_problems(self) -> list[TroubleshootProblem]:
        """
        Return the problems the troubleshooter offers for a player playing through this protocol.

        Each problem shows as a card next to the playback problems the troubleshooter offers
        itself, with the settings of this protocol in the config of its player. Leave a problem
        out while its settings can not help, such as with a setting that has no effect on how this
        protocol plays right now.
        """
        return []

    async def run_setup_flow(self, session: SetupSession) -> None:
        """
        Run the interactive setup flow for this player (e.g. pairing).

        Override in player implementations that require user interaction to become
        usable; players without an override report that there is nothing to set up.

        :param session: The setup flow session used to interact with the user.
        """
        raise NotImplementedError

    @overload
    def get_config_value(
        self, key: str, default: _ConfigValueT, *, return_type: builtins.type[_ConfigValueT] = ...
    ) -> _ConfigValueT: ...

    @overload
    def get_config_value(
        self, key: str, default: ConfigValueType = ..., *, return_type: builtins.type[_ConfigValueT]
    ) -> _ConfigValueT: ...

    @overload
    def get_config_value(
        self, key: str, default: ConfigValueType = ..., *, return_type: None = ...
    ) -> ConfigValueType: ...

    def get_config_value(
        self,
        key: str,
        default: ConfigValueType = None,
        *,
        return_type: builtins.type[_ConfigValueT | ConfigValueType] | None = None,
    ) -> _ConfigValueT | ConfigValueType:
        """
        Return a single config value from this player's active configuration.

        Entry defaults are already applied to the active configuration, so the
        default is only returned when the key itself is not present.

        :param key: The config key to retrieve.
        :param default: Value to return when the key is not present in the config.
        :param return_type: Optional type hint for type inference (e.g., str, int, bool).
            Note: This parameter is used purely for static type checking and does not
            perform runtime type validation. Callers are responsible for ensuring the
            specified type matches the actual config value type.
        """
        return self.config.get_value(key, default)

    def get_setup_value(self, key: str, default: ConfigValueType = None) -> ConfigValueType:
        """
        Return a value collected by this player's setup flow (from setup_data).

        Encrypted (string) values are decrypted transparently. Reads setup_data only
        (no fallback to the config values): player-owned credentials/pairing data live
        exclusively in setup_data, with a one-time migration moving any legacy values.

        :param key: The setup data key to retrieve.
        :param default: Value to return when the key is not present.
        """
        setup_data = self._config.setup_data
        if key in setup_data:
            value = setup_data[key]
            return self.mass.config.decrypt_string(value) if isinstance(value, str) else value
        return default

    async def on_config_updated(self) -> None:
        """
        Handle logic when the protocol is attached or its config is updated.

        Override this method in your player implementation if you need
        to perform any additional setup logic after the protocol is attached and
        the self.config was loaded, and whenever the config changes.
        """
        return

    async def on_attach(self, player: Player) -> None:
        """
        Handle logic when the protocol is attached to its player.

        Called after the config was loaded and on_config_updated ran, also when the
        same object attaches again after it was detached.

        :param player: The player the protocol is attached to, also available as self.player.
        """
        return

    async def on_detach(self) -> None:
        """
        Handle logic when the protocol is detached from its player.

        self.player is already None when this runs: release what the protocol holds itself.
        """
        callbacks, self._on_detach_callbacks = self._on_detach_callbacks, []
        for callback in callbacks:
            try:
                callback()
            except Exception:  # one failing callback must not stop the others
                self.logger.exception(
                    "Error calling on_detach callback for protocol %s", self.protocol_id
                )

    async def on_remove(self) -> None:
        """
        Handle logic when the protocol is removed for good.

        Called after the protocol was detached and its config was deleted, also for an
        object the provider holds that is not attached. Override this method in your
        player implementation if the provider keeps something of its own about the
        device, such as an entry in its list of manually added devices. The players
        controller holds an object that is not attached only weakly, so a provider with
        such a list keeps a reference to the object of every device on it. What the
        provider keeps about a device it holds no object for goes in
        PlayerProvider.on_protocol_removed.
        """
        return

    async def on_power_cut(self) -> None:
        """
        Handle the power of the device being cut at its external power control.

        Called for a player whose power control (a smart plug) is set to cut the power of
        the player itself: once that control has read off for a while, or right after a
        power off through it. The device is gone, so drop what the protocol holds of it,
        stop trying to reach it and read unavailable. Override this when the provider
        would otherwise keep a dead connection, or read available for long.
        """
        return

    async def on_power_restored(self) -> None:
        """
        Handle the power of the device being back, once its start-up time is over.

        Called when the start-up time of the player has passed since its power control
        came on, also when on_power_cut was not called before that. Connect to the device
        now, without relying on what the protocol still holds of it, and return once it is
        reached or can not be: the players controller waits at most 10 seconds before the
        playback that waited for the start-up goes to the protocols that read available.
        Override this when the provider would otherwise only reach the device again on a
        reconnect of its own, which can be minutes away.
        """
        return

    def on_external_source_ended(self) -> None:
        """
        Stop reporting the external source the device has loaded.

        Called when the session of that source is gone while the device keeps reporting
        it, see Player.mark_external_source_ended. Override this when the reported
        values do not come from the attributes cleared here.
        """
        self._attr_playback_state = PlaybackState.IDLE
        self._attr_active_source = None
        self._attr_current_media = None

    async def ungroup(self) -> None:
        """
        Handle UNGROUP command on the player.

        Remove the player from any (sync)groups it currently is grouped to.
        If this player is the sync leader (or group player),
        all child's will be ungrouped and the group dissolved.

        Will only be called if the PlayerFeature.SET_MEMBERS is supported.
        """
        # convenience helper method
        # no need to implement unless your player/provider has an optimized way to execute this
        # default implementation will simply call set_members
        if self.synced_to:
            if leader := self.provider.get_protocol(self.synced_to):
                # if this player is synced to another player, remove self from that group
                await leader.set_members(player_ids_to_remove=[self.protocol_id])
        elif self.group_members:
            await self.set_members(player_ids_to_remove=self.group_members)

    def rejoins_group(self, group_id: str) -> bool:
        """
        Return whether this protocol brings itself back to a group player it fell out of.

        :param group_id: Id of the group player.
        """
        return False

    @property
    def left_group_by_itself(self) -> bool:
        """
        Return whether this protocol left its group by itself.

        A group player with fixed members does not add it back on its own: the next playback
        of the group does. A dynamic group drops a member that left its leader by itself.
        """
        return False

    def lets_out_for_announcement(self, player_id: str) -> bool:
        """
        Return whether this group player plays on without a member while that plays an announcement.

        When it does, a group whose members can not change keeps the member:
        take_out_for_announcement takes it out of the playback of the group for the
        announcement, and take_back_after_announcement takes it back afterwards.

        :param player_id: Id of the member.
        """
        return False

    async def take_out_for_announcement(self, player_id: str) -> None:
        """
        Take a member out of the playback of this group player, which plays on without it.

        Only called when lets_out_for_announcement says so, under the playback locks of the
        group player and of the member.

        :param player_id: Id of the member.
        """
        raise NotImplementedError(
            "take_out_for_announcement needs to be implemented when lets_out_for_announcement "
            "can return True"
        )

    async def take_back_after_announcement(self, player_id: str) -> None:
        """
        Take a member back into the playback of this group player after its announcement.

        Called after take_out_for_announcement, also when the announcement failed, under the
        playback locks of the group player and of the member.

        :param player_id: Id of the member.
        """
        raise NotImplementedError(
            "take_back_after_announcement needs to be implemented when "
            "lets_out_for_announcement can return True"
        )

    def counts_in(self, player_id: str) -> bool:
        """
        Return whether a player belongs to the session of this group player.

        A member that fell out of playback still does, as it is part of it again once it is back.

        :param player_id: Id of the player.
        """
        return self.is_active_session and player_id in self.group_members

    def on_group_member_updated(
        self, member_player: Player, changed_values: dict[str, tuple[Any, Any]]
    ) -> None:
        """Handle callback when a group member of the group player is updated."""
        # optional callback
        # default implementation will simply trigger an update for the state of the player
        self._trigger_player_update()

    def on_group_updated(
        self, group_player: Player, changed_values: dict[str, tuple[Any, Any]]
    ) -> None:
        """Handle callback when a group player is updated this player is a member of."""
        # optional callback
        # default implementation will simply trigger an update for the state of the player
        self._trigger_player_update()

    async def on_session_leader_lost(self, leader: PlayerProtocol) -> bool:
        """
        Handle callback when the leader of the session of this group player lost its stream.

        Runs under the playback locks of the group player and of the player of the leader.

        :param leader: The protocol that lost its stream.
        :return: Whether the session plays on, led by another member.
        """
        # optional callback for group players that can hand their session over
        return False

    async def on_session_moved(self, leader: PlayerProtocol, holder: PlayerProtocol) -> bool:
        """
        Handle callback when the leader of the session of this group player left it by itself.

        The session plays on, held by a player that followed that leader, which is not
        always a member of the group. Runs under the playback lock of the group player.

        :param leader: The protocol that led the session.
        :param holder: The protocol of the player that holds the session now.
        :return: Whether the group follows that player.
        """
        # optional callback for group players that can follow a session that changed hands
        return False

    def on_sync_parent_updated(
        self, sync_parent: Player, changed_values: dict[str, tuple[Any, Any]]
    ) -> None:
        """Handle callback when the sync leader of the player of this protocol is updated."""
        # optional callback
        # default implementation will simply trigger an update for the state of the player
        self._trigger_player_update()

    def on_player_media_updated(self) -> None:  # noqa: B027
        """Handle callback when the current media of the player is updated."""
        # optional callback for players that want to be informed when the final
        # current media is updated (after applying group/sync membership logic).
        # for instance to update any display information on the physical player.

    # DO NOT OVERWRITE BELOW !
    # These properties and methods are either managed by core logic or they
    # are used to perform a very specific function. Overwriting these may
    # produce undesirable effects.

    @property
    @final
    def protocol_id(self) -> str:
        """Return the id of the protocol object."""
        return self._protocol_id

    @property
    @final
    def provider(self) -> PlayerProvider:
        """Return the provider of the protocol."""
        return self._provider

    @property
    @final
    def provider_id(self) -> str:
        """Return the provider (instance) id of the protocol."""
        return self._provider.instance_id

    @property
    @final
    def translation_owner(self) -> str:
        """Return the translation owner namespace ("provider.<domain>") of the provider."""
        return self._provider.translation_owner

    @property
    @final
    def player(self) -> Player | None:
        """Return the player this protocol is attached to, None while it is not attached."""
        return self._player

    @property
    @final
    def role(self) -> ProtocolRole:
        """Return the role this protocol reports for its device."""
        return self._attr_role

    @property
    @final
    def config(self) -> PlayerConfig:
        """
        Return the config of the protocol.

        It has no name: the name the user gave the device is self.player.config.name.
        """
        return self._config

    @cached_property
    @final
    def enabled(self) -> bool:
        """Return if the user wants this protocol used (the output toggle in its config)."""
        return self._config.enabled

    @property
    @final
    def display_name(self) -> str:
        """Return the name to show for the device: that of its player, else its own."""
        if self._player is not None:
            return self._player.name
        return self.name or self._config.default_name or self.protocol_id

    @property
    @final
    def extra_attributes(self) -> dict[str, EXTRA_ATTRIBUTES_TYPES]:
        """
        Return the extra attributes of the player.

        This is a dict that can be used to pass any extra (serializable)
        attributes over the API, to be consumed by the UI (or another APi client, such as HA).
        This is not persisted and not used or validated by the core logic.
        """
        return self._extra_attributes

    @property
    @final
    def identifiers(self) -> frozenset[tuple[IdentifierType, str]]:
        """
        Return every identifier this protocol knows of its device as (type, value) pairs.

        A device with several MAC addresses (the one its provider reported and the one
        ARP resolved) holds a pair for each.
        """
        identifiers = set(self.device_info.identifiers.items())
        cached_arp_mac = self.mass.config.get_protocol_value(self.protocol_id, CONF_CACHED_ARP_MAC)
        for mac_address in (self._reported_mac, cached_arp_mac):
            if mac_address and isinstance(mac_address, str):
                identifiers.add((IdentifierType.MAC_ADDRESS, mac_address))
        return frozenset(identifiers)

    @final
    def get_supported_sample_rates(
        self, codec: ContentType | None = None, channels: int = 2
    ) -> list[tuple[int, int]]:
        """
        Return the resolved (sample_rate, bit_depth) pairs the player can play.

        Those of its ``playable_formats`` when the player declares its sample rates, else the
        user's ``CONF_SAMPLE_RATES`` selection, with a safe ``[(44100, 16)]`` fallback.

        :param codec: Return the pairs the player plays this codec in (see
            ``playable_formats``); a codec it lists no format for gets every pair.
        :param channels: The channel count of the stream: the pairs come from the formats that
            list it.
        """
        playable_formats = [
            playable for playable in self.playable_formats if channels in playable.channels
        ]
        if self.declares_supported_sample_rates:
            declared = {
                (sample_rate, bit_depth)
                for playable in playable_formats
                for sample_rate in playable.sample_rates
                for bit_depth in playable.bit_depths
            }
            return self._pairs_playable_in(
                codec, sorted(declared) or [(44100, 16)], playable_formats
            )
        config_rates: list[tuple[int, int]] = []
        if conf := self.config.get_value(CONF_SAMPLE_RATES):
            conf = cast("list[str]", conf)
            for item in conf:
                # tolerate legacy/malformed entries: anything that does not parse as
                # `<rate><splitter><bit_depth>` is skipped and we fall back to defaults
                try:
                    sample_rate_str, bit_depth_str = item.split(MULTI_VALUE_SPLITTER, 1)
                    config_rates.append((int(sample_rate_str.strip()), int(bit_depth_str.strip())))
                except ValueError, TypeError:
                    self.logger.warning(
                        "Ignoring malformed CONF_SAMPLE_RATES entry %r for player %s",
                        item,
                        self.protocol_id,
                    )
        return self._pairs_playable_in(codec, config_rates or [(44100, 16)], playable_formats)

    @property
    def corrected_elapsed_time(self) -> float | None:
        """Return the corrected/realtime elapsed time."""
        if self.elapsed_time is None or self.elapsed_time_last_updated is None:
            return None
        if self.playback_state == PlaybackState.PLAYING:
            return _clamp_elapsed_time(
                self.elapsed_time + (time.time() - self.elapsed_time_last_updated)
            )
        return _clamp_elapsed_time(self.elapsed_time)

    @property
    @final
    def flow_mode(self) -> bool:
        """Return if the player(protocol) plays a queue as one continuous stream."""
        return self.playback_method is PlaybackMethod.CONTINUOUS

    @property
    @final
    def mixes_item_boundaries(self) -> bool:
        """
        Return if the player(protocol) mixes one queue item into the next with its playback method.

        That is what a crossfade and a declared tail overlap need: a continuous stream, or the
        next item handed over ahead of time to a player that plays gapless.
        """
        return self.flow_mode or (
            self.playback_method is PlaybackMethod.PLAYER_QUEUE
            and PlayerFeature.GAPLESS_PLAYBACK in self.supported_features
        )

    @property
    @final
    def underlying_protocol_id(self) -> str | None:
        """
        Return the id of the protocol this (derived) protocol runs on top of, if any.

        Set by bridge implementations (e.g. a Sendspin bridge riding on an AirPlay
        protocol), so the derived protocol attaches to the player of the protocol it
        rides on instead of being matched by its device identifiers.
        """
        return self._attr_underlying_protocol_id

    @final
    def update_state(self, force_update: bool = False, signal_event: bool = True) -> None:
        """
        Publish what the protocol reports through the state of its player.

        This method should be called whenever a reported value changed, also before the
        protocol is attached to a player: it is then matched to its player again on what
        it reports.

        :param force_update: If True, always recalculate the state, even when no
        (known) input changed. An update event still only fires when the
        recalculated state actually differs.
        :param signal_event: If True, signal the state update event to the PlayerController.
        """
        if (player := self._player) is None:
            # a protocol that waits for its player is matched again on what it reports now
            self.mass.players.on_unattached_protocol_update(self)
            return
        if player.attached_protocols.get(self._protocol_id) is not self:
            # a debounced update of an object that was detached or replaced meanwhile
            return
        player.update_state(force_update=force_update, signal_event=signal_event)

    @final
    def set_current_media(  # noqa: PLR0913
        self,
        uri: str,
        media_type: MediaType = MediaType.UNKNOWN,
        title: str | None = None,
        artist: str | None = None,
        album: str | None = None,
        image_url: str | None = None,
        duration: float | None = None,
        source_id: str | None = None,
        queue_item_id: str | None = None,
        custom_data: dict[str, Any] | None = None,
        clear_all: bool = False,
    ) -> None:
        """
        Set current_media helper.

        Assumes use of '_attr_current_media'.
        """
        if self._attr_current_media is None or clear_all:
            self._attr_current_media = PlayerMedia(
                uri=uri,
                media_type=media_type,
            )
        self._attr_current_media.uri = uri
        if media_type != MediaType.UNKNOWN:
            self._attr_current_media.media_type = media_type
        if title:
            self._attr_current_media.title = title
        if artist:
            self._attr_current_media.artist = artist
        if album:
            self._attr_current_media.album = album
        if image_url:
            self._attr_current_media.image_url = image_url
        if duration:
            self._attr_current_media.duration = duration
        if source_id:
            self._attr_current_media.source_id = source_id
        if queue_item_id:
            self._attr_current_media.queue_item_id = queue_item_id
        if custom_data:
            self._attr_current_media.custom_data = custom_data

    @final
    def set_config(self, config: PlayerConfig) -> None:
        """
        Set/update the config of the protocol.

        May only be called by the PlayerController.
        """
        self._config = config
        # config feeds several (cached) values, so invalidate all cached
        # properties (including the config-derived ones)
        self._cache.clear()
        if self._player is not None:
            self._player.mark_state_dirty()

    @final
    def invalidate_cache(self) -> None:
        """Drop the cached properties that do not come from the config."""
        for key in list(self._cache):
            if key not in _CONFIG_CACHED_PROPS:
                del self._cache[key]

    @final
    def set_player(self, player: Player | None) -> None:
        """
        Set the player this protocol is attached to.

        May only be called by the PlayerController.

        :param player: The player, or None when the protocol is detached.
        """
        self._player = player

    @final
    def set_reported_mac(self, mac_address: str | None) -> None:
        """
        Set the MAC address the provider reported where ARP resolved another one.

        May only be called by the PlayerController.

        :param mac_address: The reported MAC address, or None when it is the resolved one.
        """
        self._reported_mac = mac_address

    @final
    def supports_feature(self, feature: PlayerFeature) -> bool:
        """Return True if this player supports the given feature."""
        return feature in self.supported_features

    def __hash__(self) -> int:
        """Return a hash of the protocol object."""
        return hash(self.protocol_id)

    def __str__(self) -> str:
        """Return a string representation of the protocol object."""
        return f"Protocol {self.name} ({self.protocol_id})"

    def __repr__(self) -> str:
        """Return a string representation of the protocol object."""
        return f"<PlayerProtocol name={self.name} id={self.protocol_id} available={self.available}>"

    def __eq__(self, other: object) -> bool:
        """Check equality of two protocol objects."""
        if not isinstance(other, PlayerProtocol):
            return False
        return self.protocol_id == other.protocol_id

    def __ne__(self, other: object) -> bool:
        """Check inequality of two protocol objects."""
        return not self.__eq__(other)

    def _update_setup_data(self, key: str, value: ConfigValueType, immediate: bool = True) -> None:
        """
        Update a single setup_data value for this protocol (e.g. a rotated pairing credential).

        :param key: The setup data key to update.
        :param value: The new value; strings are encrypted at rest.
        :param immediate: Persist to disk right away (the default) instead of on the
            debounced save timer, so a critical value survives a crash.
        """
        stored_value = self.mass.config.encrypt_string(value) if isinstance(value, str) else value
        self.mass.config.set_protocol_setup_value(
            self.protocol_id, key, stored_value, immediate=immediate
        )

    @final
    def _trigger_player_update(self) -> None:
        """Trigger a (debounced) state update of the player this protocol is attached to."""
        if self._player is not None:
            self.mass.players.trigger_player_update(self._player.player_id)

    @final
    def _live_source_codec(self) -> ContentType:
        """Return the codec the player is streamed a live source in, from its setting for them."""
        codecs = self.live_source_codecs
        choice = self._config.get_value(CONF_LIVE_SOURCE_PLAYBACK_QUALITY)
        if isinstance(choice, str) and choice in codecs:
            return codecs[PlaybackQuality(choice)]
        follows = (
            choice == SAME_AS_PLAYBACK_QUALITY and self.live_sources_can_follow_playback_quality
        )
        # a stored value the protocol does not offer falls back to its default
        default = self.default_live_source_quality
        if not follows and default is not None and default in codecs:
            return codecs[default]
        return self.output_codec

    @final
    def _radio_codec(self, station_is_lossy: bool) -> ContentType:
        """
        Return the codec the player is streamed a radio station in, from its setting for radio.

        :param station_is_lossy: Whether the station is known to send lossy audio.
        """
        codecs = self.playback_quality_codecs
        choice = self._config.get_value(CONF_RADIO_PLAYBACK_QUALITY)
        if isinstance(choice, str) and choice in codecs:
            return codecs[PlaybackQuality(choice)]
        # following the station is the default, also for a stored value the protocol no
        # longer offers
        if choice != SAME_AS_PLAYBACK_QUALITY:
            return self._codec_following_source(station_is_lossy)
        return self.output_codec

    @final
    def _codec_following_source(self, source_is_lossy: bool) -> ContentType:
        """
        Return the codec the player is streamed media in that follows its source.

        :param source_is_lossy: Whether the source is known to hold lossy audio.
        """
        codecs = self.playback_quality_codecs
        if source_is_lossy and PlaybackQuality.COMPRESSED in codecs:
            return codecs[PlaybackQuality.COMPRESSED]
        return self.output_codec

    @final
    def _pairs_playable_in(
        self,
        codec: ContentType | None,
        pairs: list[tuple[int, int]],
        playable_formats: list[PlayableFormat],
    ) -> list[tuple[int, int]]:
        """
        Return the (sample_rate, bit_depth) pairs of a list as the player plays them in a codec.

        :param codec: The codec, or None for the pairs as they are.
        :param pairs: The pairs the player plays in any codec.
        :param playable_formats: The playable formats of the player.
        """
        if codec is None:
            return pairs
        bit_depths_of_rate: dict[int, set[int]] = {}
        for playable in playable_formats:
            if playable.codec != codec:
                continue
            for sample_rate in playable.sample_rates:
                bit_depths_of_rate.setdefault(sample_rate, set()).update(playable.bit_depths)
        if not bit_depths_of_rate:
            return pairs
        # a pair with more bits than the codec takes at that sample rate plays in the
        # highest bit depth the codec does take
        playable_pairs = [
            (
                sample_rate,
                max(
                    (depth for depth in bit_depths_of_rate[sample_rate] if depth <= bit_depth),
                    default=min(bit_depths_of_rate[sample_rate]),
                ),
            )
            for sample_rate, bit_depth in pairs
            if sample_rate in bit_depths_of_rate
        ]
        if not playable_pairs:
            # none of the sample rates is one the codec plays in: all it does play in
            playable_pairs = [
                (sample_rate, bit_depth)
                for sample_rate, bit_depths in bit_depths_of_rate.items()
                for bit_depth in sorted(bit_depths)
            ]
        return list(dict.fromkeys(playable_pairs))

    @final
    def _universal_group_protocol(self, media: PlayerMedia) -> PlayerProtocol | None:
        """Return the protocol of the group that handed over the stream of a universal group."""
        group = (
            self.mass.players.get_player(self.mass.player_queues.player_id_for(media.source_id))
            if media.source_id
            else None
        )
        return group.own_protocol if group is not None else None


__all__ = [
    # explicitly re-export the models we imported from the models package,
    # for convenience reasons
    "EXTRA_ATTRIBUTES_TYPES",
    "AnnouncementFeature",
    "Delivery",
    "DeviceInfo",
    "NativeAnnouncementUnavailable",
    "PlayableFormat",
    "PlaybackQuirk",
    "PlayerMedia",
    "PlayerProtocol",
    "PlayerSource",
    "playable_formats_for",
]
