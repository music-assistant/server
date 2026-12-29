"""The codec the player of each provider is streamed in when its user picked no playback quality."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.player import DeviceInfo

from music_assistant.constants import (
    CONF_PLAYBACK_METHOD,
    CONF_PLAYBACK_QUALITY,
    PlaybackMethod,
    PlaybackQuality,
)
from music_assistant.models.player_protocol import PlayerProtocol
from music_assistant.providers._demo_player_provider.player import DemoPlayer
from music_assistant.providers.airplay.control_player import AirPlayControlPlayer
from music_assistant.providers.airplay.player import AirPlayPlayer, GenericAirPlayPlayer
from music_assistant.providers.airplay.speaker import AirPlaySpeaker
from music_assistant.providers.alexa import AlexaPlayer
from music_assistant.providers.amplipi.player import AmpliPiZonePlayer
from music_assistant.providers.bluesound.player import BluesoundPlayer
from music_assistant.providers.bose_soundtouch.player import BoseSoundTouchPlayer
from music_assistant.providers.chromecast.player import ChromecastPlayer
from music_assistant.providers.dlna.player import DLNAPlayer
from music_assistant.providers.fully_kiosk.player import FullyKioskPlayer
from music_assistant.providers.hass_players.player import HomeAssistantPlayer
from music_assistant.providers.heos.player import HeosPlayer
from music_assistant.providers.mpd.player import MPDPlayer
from music_assistant.providers.musiccast.player import MusicCastPlayer
from music_assistant.providers.raumfeld.player import RaumfeldPlayer
from music_assistant.providers.roku_media_assistant.player import MediaAssistantPlayer
from music_assistant.providers.samsung_wam.player import WamPlayer
from music_assistant.providers.sendspin.multi_channel import SendspinMultiChannelPlayer
from music_assistant.providers.sendspin.player import (
    SendspinPlayer,
    SendspinSourcePlayer,
    SendspinVisualizerPlayer,
)
from music_assistant.providers.snapcast.player import SnapCastPlayer
from music_assistant.providers.sonos.player import SonosPlayer
from music_assistant.providers.sonos_s1.player import SonosPlayer as SonosS1Player
from music_assistant.providers.squeezelite.player import SqueezelitePlayer
from music_assistant.providers.sync_group.player import SyncGroupPlayer
from music_assistant.providers.universal_group.player import UniversalGroupPlayer
from music_assistant.providers.wiim.linkplay_player import LinkPlayPlayer
from music_assistant.providers.wiim.player import WiimPlayer
from music_assistant.providers.yandex_station.player import YandexStationPlayer

UNCOMPRESSED = PlaybackQuality.LOSSLESS_UNCOMPRESSED
LOSSLESS = PlaybackQuality.LOSSLESS_COMPRESSED
COMPRESSED = PlaybackQuality.COMPRESSED
WAV = ContentType.WAV
FLAC = ContentType.FLAC
MP3 = ContentType.MP3

# an AirPlay device that is in no set
AIRPLAY_STATE: dict[str, Any] = {"airplay_discovery_info": None}
# the class, the state it plays in, and its default level with the codec of a track, a
# lossless radio station, a lossy radio station and a live source
DEFAULTS: list[Any] = [
    pytest.param(AirPlayPlayer, AIRPLAY_STATE, LOSSLESS, *[ContentType.ALAC] * 4, id="airplay"),
    pytest.param(
        AirPlayControlPlayer, AIRPLAY_STATE, LOSSLESS, *[ContentType.ALAC] * 4, id="airplay_control"
    ),
    pytest.param(
        GenericAirPlayPlayer, AIRPLAY_STATE, LOSSLESS, *[ContentType.ALAC] * 4, id="airplay_generic"
    ),
    pytest.param(
        AirPlaySpeaker, AIRPLAY_STATE, LOSSLESS, *[ContentType.ALAC] * 4, id="airplay_speaker"
    ),
    pytest.param(AlexaPlayer, {}, UNCOMPRESSED, WAV, WAV, MP3, WAV, id="alexa"),
    pytest.param(AmpliPiZonePlayer, {}, UNCOMPRESSED, WAV, WAV, MP3, WAV, id="amplipi"),
    # the levels of a Bluesound player depend on its playback method, which is cached
    pytest.param(BluesoundPlayer, {"_cache": {}}, LOSSLESS, FLAC, FLAC, MP3, FLAC, id="bluesound"),
    pytest.param(BoseSoundTouchPlayer, {}, COMPRESSED, MP3, MP3, MP3, MP3, id="bose_soundtouch"),
    pytest.param(
        ChromecastPlayer,
        {"cast_info": MagicMock(is_audio_group=False, manufacturer="Google Inc.")},
        COMPRESSED,
        MP3,
        MP3,
        MP3,
        WAV,
        id="chromecast",
    ),
    pytest.param(DLNAPlayer, {}, UNCOMPRESSED, WAV, WAV, MP3, WAV, id="dlna"),
    pytest.param(FullyKioskPlayer, {}, COMPRESSED, *[ContentType.AAC] * 4, id="fully_kiosk"),
    pytest.param(
        HomeAssistantPlayer,
        {"_entity_data": {}},
        COMPRESSED,
        MP3,
        MP3,
        MP3,
        MP3,
        id="hass_players",
    ),
    pytest.param(
        HomeAssistantPlayer,
        {
            "_entity_data": {
                "esphome_supported_audio_formats": [
                    {"format": "flac", "purpose": 0, "sample_rate": 48000, "sample_bytes": 2}
                ]
            }
        },
        LOSSLESS,
        FLAC,
        FLAC,
        FLAC,
        FLAC,
        id="hass_players_esphome",
    ),
    pytest.param(
        HeosPlayer,
        {"_device": MagicMock(model="HEOS 3")},
        UNCOMPRESSED,
        WAV,
        WAV,
        MP3,
        WAV,
        id="heos",
    ),
    pytest.param(MPDPlayer, {}, COMPRESSED, MP3, MP3, MP3, WAV, id="mpd"),
    pytest.param(MusicCastPlayer, {}, UNCOMPRESSED, WAV, WAV, MP3, WAV, id="musiccast"),
    pytest.param(RaumfeldPlayer, {}, LOSSLESS, FLAC, FLAC, MP3, FLAC, id="raumfeld"),
    pytest.param(MediaAssistantPlayer, {}, UNCOMPRESSED, WAV, WAV, MP3, WAV, id="roku"),
    pytest.param(WamPlayer, {}, UNCOMPRESSED, WAV, WAV, MP3, WAV, id="samsung_wam"),
    # a Sendspin client declares its own formats; without a connected client there are none
    pytest.param(SendspinPlayer, {"api": MagicMock()}, LOSSLESS, *[FLAC] * 4, id="sendspin"),
    pytest.param(
        SendspinMultiChannelPlayer,
        {"api": MagicMock(), "_speaker_listeners": {}},
        LOSSLESS,
        *[FLAC] * 4,
        id="sendspin_multi_channel",
    ),
    pytest.param(
        SendspinSourcePlayer, {"api": MagicMock()}, LOSSLESS, *[FLAC] * 4, id="sendspin_source"
    ),
    pytest.param(
        SendspinVisualizerPlayer,
        {"api": MagicMock()},
        LOSSLESS,
        *[FLAC] * 4,
        id="sendspin_visualizer",
    ),
    # the codec of the built-in Snapserver is a setting of the provider
    pytest.param(
        SnapCastPlayer,
        {"_provider": MagicMock(transport_codec="flac")},
        LOSSLESS,
        *[FLAC] * 4,
        id="snapcast",
    ),
    pytest.param(
        SnapCastPlayer,
        {"_provider": MagicMock(transport_codec="pcm")},
        UNCOMPRESSED,
        *[ContentType.PCM_S16LE] * 4,
        id="snapcast_pcm",
    ),
    pytest.param(
        SnapCastPlayer,
        {"_provider": MagicMock(transport_codec=None)},
        LOSSLESS,
        *[FLAC] * 4,
        id="snapcast_external_server",
    ),
    pytest.param(SonosPlayer, {}, LOSSLESS, FLAC, FLAC, MP3, WAV, id="sonos"),
    pytest.param(SonosS1Player, {}, UNCOMPRESSED, WAV, WAV, MP3, WAV, id="sonos_s1"),
    pytest.param(
        SqueezelitePlayer,
        {"_sample_rates": (44100, 48000), "client": MagicMock(device_type="squeezeplay")},
        LOSSLESS,
        FLAC,
        FLAC,
        MP3,
        WAV,
        id="squeezelite",
    ),
    pytest.param(
        SqueezelitePlayer,
        {
            "_sample_rates": (44100, 48000),
            "client": MagicMock(device_type="boom", supported_codecs=["flc", "pcm", "mp3"]),
        },
        COMPRESSED,
        MP3,
        MP3,
        MP3,
        WAV,
        id="squeezebox_logitech_firmware",
    ),
    pytest.param(WiimPlayer, {}, UNCOMPRESSED, WAV, WAV, MP3, WAV, id="wiim"),
    pytest.param(YandexStationPlayer, {}, UNCOMPRESSED, WAV, WAV, MP3, WAV, id="yandex_station"),
    # no playback quality setting and never streamed in a codec of their own
    pytest.param(SyncGroupPlayer, {}, UNCOMPRESSED, WAV, WAV, MP3, WAV, id="sync_group"),
    pytest.param(UniversalGroupPlayer, {}, UNCOMPRESSED, WAV, WAV, MP3, WAV, id="universal_group"),
    pytest.param(LinkPlayPlayer, {}, UNCOMPRESSED, WAV, WAV, MP3, WAV, id="wiim_linkplay"),
    pytest.param(DemoPlayer, {}, UNCOMPRESSED, WAV, WAV, MP3, WAV, id="demo"),
]


@pytest.fixture(autouse=True)
def _airplay_lossless_at_16_bit() -> Iterator[None]:
    """Keep AirPlay players at 16 bit, which their codec does not depend on, and without AAC."""
    with (
        patch.object(
            AirPlayPlayer, "hires_playback_enabled", new_callable=PropertyMock, return_value=False
        ),
        patch.object(
            AirPlaySpeaker, "hires_playback_enabled", new_callable=PropertyMock, return_value=False
        ),
        patch.object(AirPlayPlayer, "_takes_aac", new_callable=PropertyMock, return_value=False),
    ):
        yield


@pytest.mark.parametrize(
    ("protocol_class", "state", "level", "track", "radio", "lossy_radio", "live"), DEFAULTS
)
def test_default_playback_quality(
    protocol_class: type[PlayerProtocol],
    state: dict[str, Any],
    level: PlaybackQuality,
    track: ContentType,
    radio: ContentType,
    lossy_radio: ContentType,
    live: ContentType,
) -> None:
    """Without a stored setting, a player is streamed in the codecs of the default of its kind."""
    protocol = _protocol(protocol_class, state)

    assert protocol.default_playback_quality is level
    # a default the player does not offer would show as a disabled option in its settings
    assert level in protocol.playback_quality_codecs or not protocol.playback_quality_codecs
    assert protocol.output_codec_for(MediaType.TRACK) == track
    assert protocol.output_codec_for(MediaType.RADIO, source_is_lossy=False) == radio
    assert protocol.output_codec_for(MediaType.RADIO, source_is_lossy=True) == lossy_radio
    assert protocol.output_codec_for(MediaType.AUDIO_SOURCE) == live


@pytest.mark.parametrize(
    ("protocol_class", "stored", "codec"),
    [
        (AlexaPlayer, "compressed", MP3),
        (AmpliPiZonePlayer, "lossless_compressed", FLAC),
        (RaumfeldPlayer, "lossless_compressed", FLAC),
        (MediaAssistantPlayer, "compressed", MP3),
        (WamPlayer, "lossless_compressed", FLAC),
    ],
)
def test_a_picked_playback_quality_wins(
    protocol_class: type[PlayerProtocol], stored: str, codec: ContentType
) -> None:
    """A playback quality the user picked is kept over the default of the player."""
    protocol = _protocol(protocol_class, {}, stored)

    assert protocol.output_codec_for(MediaType.TRACK) == codec
    assert protocol.output_codec_for(MediaType.AUDIO_SOURCE) == codec


@pytest.mark.parametrize("method", [PlaybackMethod.CONTINUOUS, PlaybackMethod.TRACK_BY_TRACK])
def test_a_picked_flac_plays_on_bluesound_with_every_playback_method(
    method: PlaybackMethod,
) -> None:
    """FLAC picked for a Bluesound player plays as HLS, with every playback method."""
    protocol = _protocol(BluesoundPlayer, {"_cache": {}}, "lossless_compressed", method.value)

    assert protocol.output_codec_for(MediaType.TRACK) == FLAC
    assert protocol.output_codec_for(MediaType.AUDIO_SOURCE) == FLAC


def _protocol(
    protocol_class: type[PlayerProtocol],
    state: dict[str, Any],
    stored: str | None = None,
    playback_method: str | None = None,
) -> PlayerProtocol:
    """
    Return a protocol of the given class with no stored settings but its playback quality and method.

    :param protocol_class: The protocol class to create.
    :param state: Attributes the playback quality of the protocol depends on.
    :param stored: The stored playback quality.
    :param playback_method: The stored playback method.
    """
    # the protocol's __init__ depends on a full provider/mass wiring; the playback quality
    # only reads the config, the given state and the attributes the base class sets
    protocol = object.__new__(protocol_class)
    protocol._attr_group_members = []
    protocol._attr_device_info = DeviceInfo()
    for name, value in state.items():
        setattr(protocol, name, value)
    values = {CONF_PLAYBACK_QUALITY: stored, CONF_PLAYBACK_METHOD: playback_method}
    config = MagicMock()
    config.get_value = MagicMock(side_effect=lambda key, default=None: values.get(key, default))
    protocol._config = config
    return protocol
