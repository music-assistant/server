"""The codecs, sample rates and bit depths the player of each provider offers to be streamed in."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from music_assistant_models.config_entries import MULTI_VALUE_SPLITTER
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import DeviceInfo

from music_assistant.constants import (
    CONF_ENTRY_SAMPLE_RATES,
    CONF_PLAYBACK_METHOD,
    CONF_SAMPLE_RATES,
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
from music_assistant.providers.msx_bridge.player import MSXPlayer
from music_assistant.providers.musiccast.player import MusicCastPlayer
from music_assistant.providers.raumfeld.player import RaumfeldPlayer
from music_assistant.providers.roku_media_assistant.player import MediaAssistantPlayer
from music_assistant.providers.samsung_wam.player import WamPlayer
from music_assistant.providers.sendspin.player import (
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
from tests.common import offered_formats, pairs_of_every_codec

UNCOMPRESSED = PlaybackQuality.LOSSLESS_UNCOMPRESSED
LOSSLESS = PlaybackQuality.LOSSLESS_COMPRESSED
COMPRESSED = PlaybackQuality.COMPRESSED
WAV = ContentType.WAV
FLAC = ContentType.FLAC
MP3 = ContentType.MP3
DEFAULT_LEVELS = [(UNCOMPRESSED, WAV), (LOSSLESS, FLAC), (COMPRESSED, MP3)]
# every pair the sample rates setting offers
EVERY_OPTION = [
    (int(rate), int(depth))
    for rate, depth in (
        str(option.value).split(MULTI_VALUE_SPLITTER, 1)
        for option in CONF_ENTRY_SAMPLE_RATES.options
    )
]
HIRES_RATES = [
    (rate, depth) for rate in (44100, 48000, 88200, 96000, 176400, 192000) for depth in (16, 24)
]

# the class, the state its formats depend on, its levels and its default level: the players
# whose sample rates and bit depths are the selection of the sample rates setting
FOLLOWING_THE_SETTING: list[Any] = [
    pytest.param(AlexaPlayer, {}, DEFAULT_LEVELS, UNCOMPRESSED, id="alexa"),
    pytest.param(AmpliPiZonePlayer, {}, DEFAULT_LEVELS, UNCOMPRESSED, id="amplipi"),
    pytest.param(BoseSoundTouchPlayer, {}, DEFAULT_LEVELS, COMPRESSED, id="bose_soundtouch"),
    pytest.param(DLNAPlayer, {}, DEFAULT_LEVELS, UNCOMPRESSED, id="dlna"),
    pytest.param(
        FullyKioskPlayer,
        {},
        [(UNCOMPRESSED, WAV), (LOSSLESS, FLAC), (COMPRESSED, ContentType.AAC)],
        COMPRESSED,
        id="fully_kiosk",
    ),
    pytest.param(
        HomeAssistantPlayer, {"_entity_data": {}}, DEFAULT_LEVELS, COMPRESSED, id="hass_players"
    ),
    pytest.param(MPDPlayer, {}, [(UNCOMPRESSED, WAV), (COMPRESSED, MP3)], COMPRESSED, id="mpd"),
    pytest.param(MSXPlayer, {}, [(LOSSLESS, FLAC), (COMPRESSED, MP3)], COMPRESSED, id="msx"),
    pytest.param(MusicCastPlayer, {}, DEFAULT_LEVELS, UNCOMPRESSED, id="musiccast"),
    # a room that leads no group
    pytest.param(
        RaumfeldPlayer, {"_attr_group_members": []}, DEFAULT_LEVELS, UNCOMPRESSED, id="raumfeld"
    ),
    pytest.param(MediaAssistantPlayer, {}, DEFAULT_LEVELS, UNCOMPRESSED, id="roku"),
    pytest.param(WiimPlayer, {}, DEFAULT_LEVELS, UNCOMPRESSED, id="wiim"),
    pytest.param(LinkPlayPlayer, {}, DEFAULT_LEVELS, UNCOMPRESSED, id="wiim_linkplay"),
    pytest.param(YandexStationPlayer, {}, DEFAULT_LEVELS, UNCOMPRESSED, id="yandex_station"),
    pytest.param(DemoPlayer, {}, DEFAULT_LEVELS, UNCOMPRESSED, id="demo"),
]


@pytest.mark.parametrize(("protocol_class", "state", "levels", "default"), FOLLOWING_THE_SETTING)
@pytest.mark.parametrize("selection", [None, [(44100, 16), (48000, 16)], EVERY_OPTION])
def test_formats_of_a_player_that_follows_the_setting(
    protocol_class: type[PlayerProtocol],
    state: dict[str, Any],
    levels: list[tuple[PlaybackQuality, ContentType]],
    default: PlaybackQuality,
    selection: list[tuple[int, int]] | None,
) -> None:
    """Every codec plays in the pairs the user selected, or in 44.1 kHz/16 bit without any."""
    protocol = _protocol(protocol_class, state, selection)

    assert offered_formats(protocol) == {
        "levels": levels,
        "default": default,
        "declares_rates": False,
        "pairs": pairs_of_every_codec(selection or [(44100, 16)]),
    }


@pytest.mark.parametrize(
    ("selection", "flac_pairs"),
    [
        (None, [(44100, 16)]),
        ([(44100, 16), (48000, 16)], [(44100, 16), (48000, 16)]),
        (EVERY_OPTION, [(44100, 16), (48000, 16)]),
        ([(96000, 24)], [(44100, 16), (48000, 16)]),
    ],
    ids=["no_selection", "safe_selection", "every_option", "hires_only"],
)
def test_formats_of_a_cast_player(
    selection: list[tuple[int, int]] | None, flac_pairs: list[tuple[int, int]]
) -> None:
    """A Cast player plays the selected pairs, FLAC only in 16 bit at 44.1 and 48 kHz."""
    protocol = _protocol(ChromecastPlayer, {}, selection)

    assert offered_formats(protocol) == {
        "levels": DEFAULT_LEVELS,
        "default": COMPRESSED,
        "declares_rates": False,
        "pairs": {**pairs_of_every_codec(selection or [(44100, 16)]), FLAC: flac_pairs},
    }


@pytest.mark.parametrize("playback_method", list(PlaybackMethod))
def test_formats_of_a_bluesound_player(playback_method: PlaybackMethod) -> None:
    """A Bluesound player plays FLAC with every playback method, as HLS; WAV stays its default."""
    protocol = _protocol(
        BluesoundPlayer, {"_cache": {}}, EVERY_OPTION, {CONF_PLAYBACK_METHOD: playback_method}
    )

    assert offered_formats(protocol) == {
        "levels": DEFAULT_LEVELS,
        "default": UNCOMPRESSED,
        "declares_rates": False,
        "pairs": pairs_of_every_codec(EVERY_OPTION),
    }


@pytest.mark.parametrize("model", ["Era 100", "Arc"])
def test_formats_of_a_hires_sonos_speaker(model: str) -> None:
    """A Sonos speaker plays WAV and MP3 in 16 bit, FLAC in up to 24 bit, at 44.1 and 48 kHz."""
    protocol = _protocol(SonosPlayer, {"_attr_device_info": DeviceInfo(model=model)}, EVERY_OPTION)

    assert offered_formats(protocol) == {
        "levels": DEFAULT_LEVELS,
        "default": LOSSLESS,
        "declares_rates": False,
        "pairs": {
            **pairs_of_every_codec(EVERY_OPTION),
            WAV: [(44100, 16), (48000, 16)],
            FLAC: [(44100, 16), (44100, 24), (48000, 16), (48000, 24)],
            MP3: [(44100, 16), (48000, 16)],
        },
    }


@pytest.mark.parametrize("model", ["Connect:Amp", "Table lamp"])
def test_formats_of_a_sonos_speaker_without_hires(model: str) -> None:
    """A Sonos model not verified for 24 bit plays every codec in 16 bit."""
    protocol = _protocol(SonosPlayer, {"_attr_device_info": DeviceInfo(model=model)}, EVERY_OPTION)

    assert offered_formats(protocol)["pairs"] == {
        **pairs_of_every_codec(EVERY_OPTION),
        WAV: [(44100, 16), (48000, 16)],
        FLAC: [(44100, 16), (48000, 16)],
        MP3: [(44100, 16), (48000, 16)],
    }


def test_formats_of_a_sonos_speaker_follow_the_selection() -> None:
    """The sample rates the user leaves out are left out for every codec of a Sonos speaker."""
    protocol = _protocol(
        SonosPlayer, {"_attr_device_info": DeviceInfo(model="Era 100")}, [(48000, 24)]
    )

    assert offered_formats(protocol)["pairs"] == {
        **pairs_of_every_codec([(48000, 24)]),
        WAV: [(48000, 16)],
        FLAC: [(48000, 24)],
        MP3: [(48000, 16)],
    }


@pytest.mark.parametrize("protocol_class", [SendspinSourcePlayer, SendspinVisualizerPlayer])
def test_formats_of_a_sendspin_player_without_audio(protocol_class: type[PlayerProtocol]) -> None:
    """A Sendspin client that plays no audio offers no levels, in 44.1 kHz/16 bit."""
    protocol = _protocol(protocol_class, {"api": MagicMock()})

    assert offered_formats(protocol) == {
        "levels": [],
        "default": LOSSLESS,
        "declares_rates": False,
        "pairs": pairs_of_every_codec([(44100, 16)]),
    }


@pytest.mark.parametrize(
    ("hires", "pairs"),
    [(False, [(44100, 16)]), (True, [(44100, 24), (48000, 24)])],
)
@pytest.mark.parametrize(
    "protocol_class",
    [AirPlayPlayer, AirPlayControlPlayer, GenericAirPlayPlayer, AirPlaySpeaker],
)
def test_formats_of_an_airplay_player(
    protocol_class: type[AirPlayPlayer], hires: bool, pairs: list[tuple[int, int]]
) -> None:
    """An AirPlay player plays ALAC, in 44.1 kHz/16 bit or in its 24 bit rates with hi-res on."""
    protocol = _protocol(protocol_class, {}, [(96000, 24)])

    with patch.object(
        protocol_class, "hires_playback_enabled", new_callable=PropertyMock, return_value=hires
    ):
        assert offered_formats(protocol) == {
            "levels": [(LOSSLESS, ContentType.ALAC)],
            "default": LOSSLESS,
            "declares_rates": True,
            "pairs": pairs_of_every_codec(pairs),
        }


@pytest.mark.parametrize(
    ("model", "pairs"),
    [("HEOS 3", [(44100, 16), (48000, 16)]), ("HEOS 3 HS2", HIRES_RATES)],
)
def test_formats_of_a_heos_player(model: str, pairs: list[tuple[int, int]]) -> None:
    """A HEOS player of the first generation plays 16 bit up to 48 kHz, a later one hi-res."""
    device = MagicMock(player_id=1, model=model)
    protocol = HeosPlayer(_provider(), device)
    protocol.set_device_info()
    _set_config(protocol, EVERY_OPTION)

    assert offered_formats(protocol) == {
        "levels": DEFAULT_LEVELS,
        "default": UNCOMPRESSED,
        "declares_rates": True,
        "pairs": pairs_of_every_codec(pairs),
    }


@pytest.mark.parametrize(
    ("max_sample_rate", "pairs"),
    [
        (96000, [(rate, depth) for rate in (44100, 48000, 88200, 96000) for depth in (16, 24)]),
        (384000, HIRES_RATES),
        (
            22050,
            [(rate, depth) for rate in (8000, 11025, 12000, 16000, 22050) for depth in (16, 24)],
        ),
    ],
)
def test_formats_of_a_squeezelite_player(
    max_sample_rate: int, pairs: list[tuple[int, int]]
) -> None:
    """A squeezelite player plays every codec up to the highest sample rate of the client."""
    client = MagicMock(device_model="SqueezeLite", max_sample_rate=max_sample_rate)
    protocol = SqueezelitePlayer(_provider(), "aa:bb:cc:dd:ee:ff", client)
    _set_config(protocol, EVERY_OPTION)

    assert offered_formats(protocol) == {
        "levels": DEFAULT_LEVELS,
        "default": UNCOMPRESSED,
        "declares_rates": True,
        "pairs": pairs_of_every_codec(pairs),
    }


def test_formats_of_a_samsung_wam_speaker() -> None:
    """A Samsung speaker plays every codec in up to 192 kHz/24 bit."""
    protocol = WamPlayer(_provider(), "192.168.1.5", "uuid:1", "aa:bb:cc:dd:ee:ff", MagicMock())
    _set_config(protocol, EVERY_OPTION)

    assert offered_formats(protocol) == {
        "levels": DEFAULT_LEVELS,
        "default": UNCOMPRESSED,
        "declares_rates": True,
        "pairs": pairs_of_every_codec(HIRES_RATES),
    }


def test_formats_of_a_sonos_s1_speaker() -> None:
    """A Sonos S1 speaker plays every codec in 16 bit at 44.1 and 48 kHz."""
    protocol = SonosS1Player(_provider(), MagicMock(uid="RINCON_1"), False)
    _set_config(protocol, EVERY_OPTION)

    assert offered_formats(protocol) == {
        "levels": DEFAULT_LEVELS,
        "default": UNCOMPRESSED,
        "declares_rates": True,
        "pairs": pairs_of_every_codec([(44100, 16), (48000, 16)]),
    }


def test_formats_of_a_universal_group() -> None:
    """A universal group plays every codec in the one format it shares with its members."""
    protocol = UniversalGroupPlayer(_provider(), "ugp_1")
    _set_config(protocol, EVERY_OPTION)

    assert offered_formats(protocol) == {
        "levels": DEFAULT_LEVELS,
        "default": UNCOMPRESSED,
        "declares_rates": True,
        "pairs": pairs_of_every_codec([(44100, 16)]),
    }


@pytest.mark.parametrize(
    ("transport_codec", "levels", "default"),
    [
        ("flac", [(LOSSLESS, FLAC)], LOSSLESS),
        ("pcm", [(UNCOMPRESSED, ContentType.PCM_S16LE)], UNCOMPRESSED),
        ("opus", [(COMPRESSED, ContentType.OPUS)], COMPRESSED),
        (None, [], LOSSLESS),
    ],
)
def test_formats_of_a_snapcast_player(
    transport_codec: str | None,
    levels: list[tuple[PlaybackQuality, ContentType]],
    default: PlaybackQuality,
) -> None:
    """A Snapcast player plays the codec of the built-in Snapserver in the format of the stream."""
    provider = _provider()
    provider.transport_codec = transport_codec
    provider.stream_audio_format = AudioFormat(
        content_type=ContentType.PCM_S24LE, sample_rate=96000, bit_depth=24
    )
    protocol = SnapCastPlayer(provider, "ma_amp", MagicMock())
    _set_config(protocol, EVERY_OPTION)

    assert offered_formats(protocol) == {
        "levels": levels,
        "default": default,
        "declares_rates": True,
        "pairs": pairs_of_every_codec([(96000, 24)]),
    }


@pytest.mark.parametrize(
    ("formats", "level", "pairs"),
    [
        (
            [{"format": "flac", "purpose": 0, "sample_rate": 48000, "sample_bytes": 2}],
            (LOSSLESS, FLAC),
            [(48000, 16)],
        ),
        (
            [
                {"format": "mp3", "purpose": 1, "sample_rate": 16000, "sample_bytes": 2},
                {"format": "flac", "purpose": 0, "sample_rate": 48000, "sample_bytes": 3},
                {"format": "flac", "purpose": 0, "sample_rate": 44100, "sample_bytes": None},
            ],
            (LOSSLESS, FLAC),
            [(16000, 16), (44100, 16), (48000, 24)],
        ),
        (
            [{"format": "mp3", "purpose": 1, "sample_rate": 48000, "sample_bytes": 2}],
            (COMPRESSED, MP3),
            [(48000, 16)],
        ),
    ],
)
def test_formats_of_an_esphome_media_player(
    formats: list[dict[str, Any]],
    level: tuple[PlaybackQuality, ContentType],
    pairs: list[tuple[int, int]],
) -> None:
    """An ESPHome media player plays the codec of its media pipeline in the formats it announces."""
    provider = _provider()
    provider.mass.streams.base_url = "http://192.168.1.2:8097"
    protocol = HomeAssistantPlayer(
        provider,
        MagicMock(),
        "media_player.voice_pe",
        {"state": "idle", "attributes": {"supported_features": 0}},
        {},
        {"esphome_supported_audio_formats": formats},
        {},
    )
    _set_config(protocol, EVERY_OPTION)

    assert offered_formats(protocol) == {
        "levels": [level],
        "default": level[0],
        "declares_rates": True,
        "pairs": pairs_of_every_codec(pairs),
    }


@pytest.mark.parametrize(
    ("member_selections", "pairs"),
    [
        # a room on its own: its own selection
        ([], [(44100, 16), (96000, 24)]),
        # the pairs every room of the group plays
        ([[(44100, 16), (48000, 16), (96000, 24)]], [(44100, 16), (96000, 24)]),
        ([[(48000, 16)]], [(44100, 16)]),
    ],
)
def test_formats_of_a_raumfeld_room_that_leads_a_group(
    member_selections: list[list[tuple[int, int]]], pairs: list[tuple[int, int]]
) -> None:
    """A Raumfeld room that leads a group plays the pairs that each room of the group plays."""
    members = {
        f"room_{index}": _protocol(RaumfeldPlayer, {}, selection)
        for index, selection in enumerate(member_selections, start=1)
    }
    provider = MagicMock()
    provider.get_protocol.side_effect = members.get
    leader = _protocol(
        RaumfeldPlayer,
        {
            "_protocol_id": "room_0",
            "_provider": provider,
            "_attr_group_members": ["room_0", *members],
        },
        [(44100, 16), (96000, 24)],
    )
    if not members:
        # a room on its own follows the setting
        assert offered_formats(leader)["declares_rates"] is False
        assert offered_formats(leader)["pairs"] == pairs_of_every_codec(pairs)
        return

    assert offered_formats(leader) == {
        "levels": DEFAULT_LEVELS,
        "default": UNCOMPRESSED,
        "declares_rates": True,
        "pairs": pairs_of_every_codec(pairs),
    }


@pytest.mark.parametrize(
    ("leader_selection", "pairs"),
    [
        (None, [(44100, 16), (48000, 16)]),
        ([(44100, 16), (44100, 24), (96000, 24)], [(44100, 16), (44100, 24), (96000, 24)]),
    ],
)
def test_formats_of_a_sync_group(
    leader_selection: list[tuple[int, int]] | None, pairs: list[tuple[int, int]]
) -> None:
    """A sync group plays every codec in the pairs of its sync leader, 44.1 and 48 kHz without."""
    protocol = SyncGroupPlayer(_provider(), "syncgroup_1")
    _set_config(protocol, EVERY_OPTION)
    leader = None if leader_selection is None else _protocol(DLNAPlayer, {}, leader_selection)

    with patch.object(SyncGroupPlayer, "_active_session_protocol", return_value=leader):
        assert offered_formats(protocol) == {
            "levels": DEFAULT_LEVELS,
            "default": UNCOMPRESSED,
            "declares_rates": True,
            "pairs": pairs_of_every_codec(pairs),
        }


def _protocol(
    protocol_class: type[PlayerProtocol],
    state: dict[str, Any],
    selection: list[tuple[int, int]] | None = None,
    values: dict[str, Any] | None = None,
) -> Any:
    """
    Return a protocol of the given class with the given state and stored settings.

    :param protocol_class: The protocol class to create.
    :param state: Attributes the formats of the protocol depend on.
    :param selection: The pairs stored in the sample rates setting.
    :param values: Other stored settings.
    """
    # the protocol's __init__ depends on a full provider/mass wiring; the formats only read
    # the config and the given state
    protocol = object.__new__(protocol_class)
    protocol._cache = {}
    for name, value in state.items():
        setattr(protocol, name, value)
    _set_config(protocol, selection, values)
    return protocol


def _set_config(
    protocol: PlayerProtocol,
    selection: list[tuple[int, int]] | None,
    values: dict[str, Any] | None = None,
) -> None:
    """
    Give a protocol a config with the given sample rates selection and other settings.

    :param protocol: The protocol.
    :param selection: The pairs stored in the sample rates setting.
    :param values: Other stored settings.
    """
    stored: dict[str, Any] = {**(values or {})}
    if selection is not None:
        stored[CONF_SAMPLE_RATES] = [
            f"{sample_rate}{MULTI_VALUE_SPLITTER}{bit_depth}"
            for sample_rate, bit_depth in selection
        ]
    config = MagicMock()
    config.get_value = MagicMock(side_effect=lambda key, default=None: stored.get(key, default))
    protocol._config = config
    protocol._cache = {}


def _provider() -> MagicMock:
    """Return a provider that lets a protocol be created."""
    provider = MagicMock(instance_id="test", domain="test")
    provider.mass.config.get_base_protocol_config.return_value = MagicMock()
    return provider
