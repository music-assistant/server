"""
Tests of Sendspin multi-channel players with a centre, surround or rear speakers.

Such a player is streamed in 5.1 or 7.1, of which each speaker plays its own channels.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from aiosendspin.models.types import AudioCodec
from aiosendspin.server.audio import AudioFormat as SendspinAudioFormat
from music_assistant_models.enums import ChannelLayout, SpeakerChannel
from music_assistant_models.errors import InvalidDataError

from music_assistant.constants import (
    CONF_CROSSOVER_FREQUENCY,
    CONF_HIGH_PASS_MAIN_SPEAKERS,
    CONF_STEREO_SOURCES,
    CONF_SUBWOOFER_LEVEL,
    CONF_SUBWOOFER_OWN_CROSSOVER,
    STEREO_SOURCES_ALL_SPEAKERS,
    STEREO_SOURCES_FRONT_SPEAKERS,
)
from music_assistant.controllers.webserver.helpers.api_output import api_output_context
from music_assistant.helpers.ffmpeg import get_ffmpeg_layout_filter
from music_assistant.providers.sendspin import multi_channel
from music_assistant.providers.sendspin.multi_channel import (
    LAYOUT_CHANNELS,
    SendspinMultiChannelPlayer,
    SpeakerOutput,
)
from tests.helpers.test_dsp_bass_management import low_passed

from .test_multi_channel import (
    CENTER,
    ELSEWHERE,
    FC,
    FL,
    FR,
    LEFT,
    LFE,
    MONO_FORMAT,
    RIGHT,
    SPEAKER_FORMAT,
    SUB,
    _add_speaker,
    _come_back,
    _found_set,
    _go_away,
    _group_client_ids,
    _held,
    _player_id,
    # the speaker changes of the multi-channel tests take effect as quickly here
    _quick_speaker_changes,  # noqa: F401
    _reported,
    _sendspin,
    _set_of,
    _speakers_of,
    _wait_for,
    _wait_for_found_set,
    _wait_for_own_players,
)

if TYPE_CHECKING:
    from aiosendspin.models.player import MultichannelGroup, SupportedAudioFormat

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player
    from music_assistant.providers.sendspin.multi_channel import SetSpeaker
    from music_assistant.providers.sendspin.provider import SendspinProvider

    from .test_multi_channel import _SpeakerRole

pytestmark = pytest.mark.usefixtures("virtual_clock")

C = SpeakerChannel
SIDE_LEFT = "speaker-surround-left"
SIDE_RIGHT = "speaker-surround-right"
REAR_LEFT = "speaker-rear-left"
REAR_RIGHT = "speaker-rear-right"
SL, SR, BL, BR = (C.SIDE_LEFT,), (C.SIDE_RIGHT,), (C.BACK_LEFT,), (C.BACK_RIGHT,)
# one speaker on each channel of a 5.1 player, by client id
SPEAKERS_5_1: dict[str, SpeakerChannel | list[SpeakerChannel]] = {
    LEFT: C.FRONT_LEFT,
    RIGHT: C.FRONT_RIGHT,
    CENTER: C.FRONT_CENTER,
    SUB: C.LFE,
    SIDE_LEFT: C.SIDE_LEFT,
    SIDE_RIGHT: C.SIDE_RIGHT,
}
# the place of each channel in a 5.1 stream
STREAM_5_1 = [C.FRONT_LEFT, C.FRONT_RIGHT, C.FRONT_CENTER, C.LFE, C.SIDE_LEFT, C.SIDE_RIGHT]
RATE = 48000
THREE_CHANNELS = [
    MONO_FORMAT.__class__(codec=AudioCodec.FLAC, channels=3, sample_rate=48000, bit_depth=24)
]


def _layout(player: Player) -> ChannelLayout | None:
    """Return the layout a player has now."""
    return player.channel_layout


async def _compose_wide(
    mass: MusicAssistant,
    sendspin: SendspinProvider,
    channels: dict[str, SpeakerChannel | list[SpeakerChannel]],
    *,
    stores_group: bool = False,
    formats: dict[str, list[SupportedAudioFormat]] | None = None,
) -> tuple[Player, dict[str, _SpeakerRole]]:
    """
    Combine speakers into the multi-channel player Lounge.

    :param channels: The channels of each speaker, by its client id.
    :param stores_group: The speakers let a server store their group.
    :param formats: The formats of the speakers that play other ones than two-channel audio.
    :return: The player and the player role of each speaker.
    """
    roles = {
        client_id: await _add_speaker(
            sendspin,
            client_id,
            client_id.replace("speaker-", "Lounge "),
            stores_group=stores_group,
            formats=(formats or {}).get(client_id),
        )
        for client_id in channels
    }
    player = await mass.players.create_multi_channel_player(
        "sendspin",
        "Lounge",
        {_player_id(sendspin, client_id): channel for client_id, channel in channels.items()},
    )
    await _wait_for(lambda: set(channels) <= _group_client_ids(_set_of(sendspin, player)))
    return player, roles


def _let_stream(set_protocol: SendspinMultiChannelPlayer) -> MagicMock:
    """
    Let the session of a set send it audio.

    :return: The check for a restart of that session, which counts how often it is asked.
    """
    session = cast("Any", set_protocol.playback_session)
    session._playback_running = True
    session.check_restart_later = MagicMock()
    return cast("MagicMock", session.check_restart_later)


def _tone(frequency: float, level: float = 0.25) -> np.ndarray[Any, Any]:
    """Return one second of a tone."""
    return level * np.sin(2 * np.pi * frequency * np.arange(RATE) / RATE)


async def _choices_sent(
    mass: MusicAssistant, player: Player, key: str
) -> list[tuple[Any, str | None]]:
    """
    Return the choices of a setting of a player, each with the title a client is sent.

    :param player: The player.
    :param key: The key of the setting.
    """
    config = await mass.config.get_player_config(player.player_id)
    with api_output_context(mass, None):
        options = config.to_dict()["values"][key]["options"]
    return [(option["value"], option.get("title")) for option in options]


def _tone_level(played: np.ndarray[Any, Any], frequency: int) -> float:
    """Return the level of a tone in one channel of what a speaker played, once it settled."""
    settled = played[RATE // 2 : RATE // 2 + 19200]
    phase = np.exp(-2j * np.pi * frequency * np.arange(len(settled)) / RATE)
    return float(2 * abs(np.sum(settled * phase)) / len(settled))


async def _speaker_plays(
    set_protocol: SendspinMultiChannelPlayer, client_id: str, source: np.ndarray[Any, Any]
) -> np.ndarray[Any, Any]:
    """
    Return the frames a speaker of a set is sent of a source, through its real filter process.

    :param set_protocol: The protocol of the set.
    :param client_id: The client id of the speaker.
    :param source: The frames the session pulls, one row per frame.
    """
    session = set_protocol.playback_session
    session._pull_channels = source.shape[1]
    config = session._read_pipeline_config(client_id, publish=False)
    ffmpeg = session._create_member_ffmpeg(config)
    await ffmpeg.start()
    try:
        await ffmpeg.write(source.astype("<f4").tobytes())
        await ffmpeg.write_eof()
        output = b""
        while chunk := await ffmpeg.read(65536):
            output += chunk
    finally:
        await ffmpeg.close()
    return np.frombuffer(output, dtype="<f4").reshape(-1, config.output_channels)


@pytest.mark.parametrize(
    ("layout", "channels", "stream_channels"),
    [
        (ChannelLayout.STEREO, [*FL, *FR], None),
        (ChannelLayout.LAYOUT_2_1, [*FL, *FR, *LFE], None),
        (ChannelLayout.LAYOUT_1_1, [*FC, *LFE], None),
        (ChannelLayout.LAYOUT_3_0, [*FL, *FR, *FC], 6),
        (ChannelLayout.LAYOUT_3_1, [*FL, *FR, *FC, *LFE], 6),
        (ChannelLayout.LAYOUT_4_0, [*FL, *FR, *SL, *SR], 6),
        (ChannelLayout.LAYOUT_4_1, [*FL, *FR, *LFE, *SL, *SR], 6),
        (ChannelLayout.LAYOUT_5_0, [*FL, *FR, *FC, *SL, *SR], 6),
        (ChannelLayout.LAYOUT_5_1, [*FL, *FR, *FC, *LFE, *SL, *SR], 6),
        (ChannelLayout.LAYOUT_7_1, [*FL, *FR, *FC, *LFE, *SL, *SR, *BL, *BR], 8),
    ],
)
def test_a_layout_is_its_channels_once_and_plays_in_a_stream_of_its_width(
    layout: ChannelLayout, channels: list[SpeakerChannel], stream_channels: int | None
) -> None:
    """Each layout a player can have is made of its channels, on one speaker each or shared."""
    assert list(LAYOUT_CHANNELS[layout]) == channels
    assert list(LAYOUT_CHANNELS).index(layout) == [
        ChannelLayout.STEREO,
        ChannelLayout.LAYOUT_2_1,
        ChannelLayout.LAYOUT_1_1,
        ChannelLayout.LAYOUT_3_0,
        ChannelLayout.LAYOUT_3_1,
        ChannelLayout.LAYOUT_4_0,
        ChannelLayout.LAYOUT_4_1,
        ChannelLayout.LAYOUT_5_0,
        ChannelLayout.LAYOUT_5_1,
        ChannelLayout.LAYOUT_7_1,
    ].index(layout)
    assert multi_channel.layout_of([(channel,) for channel in reversed(channels)]) == layout
    assert multi_channel.layout_of([tuple(channels[:2]), *((c,) for c in channels[2:])]) == (
        layout if len(channels) > 2 else None
    )
    assert multi_channel.layout_of([(channel,) for channel in channels[1:]]) in (
        None,
        # a 2.1 without its left speaker is no layout, a 3.1 without it neither
        *(known for known in LAYOUT_CHANNELS if list(LAYOUT_CHANNELS[known]) == channels[1:]),
    )
    assert multi_channel.plays_in_layout(layout) is (stream_channels is not None)
    player = cast("Any", SimpleSet(layout))
    assert SendspinMultiChannelPlayer.layout_channel_count(player) == stream_channels
    assert SendspinMultiChannelPlayer.speaker_layout(player) == (
        layout if stream_channels is not None else None
    )


class SimpleSet:
    """What the layout readers of a set read of it."""

    def __init__(self, layout: ChannelLayout) -> None:
        """Keep the layout."""
        self._attr_channel_layout = layout


@pytest.mark.parametrize(
    ("layout", "channels", "fits"),
    [
        (ChannelLayout.STEREO, FL, True),
        (ChannelLayout.LAYOUT_2_1, (*FL, *FR), True),
        (ChannelLayout.LAYOUT_2_1, (*FR, *FL), False),
        (ChannelLayout.LAYOUT_2_1, (*FL, *LFE), False),
        (ChannelLayout.LAYOUT_1_1, (*FC, *LFE), False),
        (ChannelLayout.LAYOUT_3_1, (*FC, *LFE), True),
        (ChannelLayout.LAYOUT_3_0, (*FL, *FC, *FR), True),
        (ChannelLayout.LAYOUT_5_1, (*SL, *SR), True),
        (ChannelLayout.LAYOUT_7_1, (*FL, *FR, *FC, *LFE, *SL, *SR, *BL, *BR), True),
        (None, FL, True),
        (None, (*FC, *LFE), False),
    ],
)
def test_a_speaker_holds_any_channels_of_a_5_1_or_7_1_stream_and_one_or_the_pair_of_a_stereo_one(
    layout: ChannelLayout | None, channels: tuple[SpeakerChannel, ...], fits: bool
) -> None:
    """One speaker plays any channels of a player with a centre, surround or rear speakers."""
    assert multi_channel.split_fits(layout, channels) is fits


@pytest.mark.parametrize(
    ("layout", "channels", "names"),
    [
        (ChannelLayout.LAYOUT_5_1, (*SL, *SR), ["back_left", "back_right"]),
        (ChannelLayout.LAYOUT_4_0, SR, ["back_right"]),
        (ChannelLayout.LAYOUT_5_0, (*FC, *SL), ["front_center", "back_left"]),
        (ChannelLayout.LAYOUT_7_1, (*SL, *SR), ["side_left", "side_right"]),
        (ChannelLayout.LAYOUT_7_1, (*BL, *BR), ["back_left", "back_right"]),
        (ChannelLayout.LAYOUT_3_1, (*FL, *FR), ["front_left", "front_right"]),
        (None, SL, ["back_left"]),
    ],
)
def test_a_speaker_stores_the_side_pair_as_the_spec_names_it(
    layout: ChannelLayout | None, channels: tuple[SpeakerChannel, ...], names: list[str]
) -> None:
    """The surround pair goes by the names of the rear pair, unless the set has rear speakers."""
    assert multi_channel.stored_channel_names(channels, layout) == names


@pytest.mark.parametrize(
    ("layout", "reported", "agrees"),
    [
        (ChannelLayout.LAYOUT_5_1, _reported("back_left"), True),
        (ChannelLayout.LAYOUT_5_1, _reported("side_left"), True),
        (ChannelLayout.LAYOUT_5_1, _reported("back_right"), False),
        (ChannelLayout.LAYOUT_7_1, _reported("back_left"), True),
        (ChannelLayout.LAYOUT_7_1, _reported("side_left"), False),
    ],
)
def test_a_report_of_a_side_speaker_agrees_under_either_name_without_rear_speakers(
    layout: ChannelLayout, reported: MultichannelGroup, agrees: bool
) -> None:
    """Next to rear speakers a speaker has to report the very name its set stored on it."""
    group = _reported(*multi_channel.stored_channel_names(SL if agrees else BL, layout))
    if layout is ChannelLayout.LAYOUT_7_1:
        group = _reported("back_left")

    assert multi_channel.report_agrees(reported, group, layout) is agrees


FRONT_5_1 = {
    "left": _reported("front_left"),
    "right": _reported("front_right"),
    "center": _reported("front_center"),
    "sub": _reported("lfe"),
}
HELD_FRONT = {"left": FL, "right": FR, "center": FC, "sub": LFE}


@pytest.mark.parametrize(
    ("record", "reports", "speakers"),
    [
        pytest.param(
            [],
            FRONT_5_1 | {"a": _reported("back_left"), "b": _reported("back_right")},
            HELD_FRONT | {"a": SL, "b": SR},
            id="a 5.1 whose surround pair goes by the names of the rear pair",
        ),
        pytest.param(
            [],
            FRONT_5_1 | {"a": _reported("side_left"), "b": _reported("side_right")},
            HELD_FRONT | {"a": SL, "b": SR},
            id="a 5.1 whose surround pair goes by its own names",
        ),
        pytest.param(
            [],
            FRONT_5_1
            | {
                "d": _reported("back_right"),
                "c": _reported("back_left"),
                "b": _reported("side_right"),
                "a": _reported("side_left"),
            },
            HELD_FRONT | {"a": SL, "b": SR, "c": BL, "d": BR},
            id="a 7.1, in the order of the layout",
        ),
        pytest.param(
            _held(**HELD_FRONT, c=SL, d=SR),
            {
                "c": _reported("back_left"),
                "d": _reported("back_right"),
                "a": _reported("side_left"),
                "b": _reported("side_right"),
            },
            HELD_FRONT | {"c": BL, "d": BR, "a": SL, "b": SR},
            id="the rear pair of a 7.1 was read as its surround pair, which reports later",
        ),
        pytest.param(
            _held(**HELD_FRONT, a=SL, b=SR),
            {
                "a": _reported("side_left"),
                "b": _reported("side_right"),
                "c": _reported("back_left"),
                "d": _reported("back_right"),
            },
            HELD_FRONT | {"a": SL, "b": SR, "c": BL, "d": BR},
            id="the surround pair of a 7.1 was read first, its rear pair reports later",
        ),
        pytest.param(
            _held(**HELD_FRONT, c=SL, d=SR),
            {"a": _reported("side_left"), "b": _reported("side_right")},
            None,
            id="surround speakers next to a surround pair of the record that reports nothing",
        ),
        pytest.param(
            _held(**HELD_FRONT, a=SL, b=SR, c=BL, d=BR),
            {"c": _reported("back_left")},
            HELD_FRONT | {"a": SL, "b": SR, "c": BL, "d": BR},
            id="one rear speaker of the 7.1 of the record reports alone",
        ),
        pytest.param(
            _held(**HELD_FRONT, a=SL, b=SR),
            {"c": _reported("back_left")},
            None,
            id="one rear speaker next to the 5.1 of the record",
        ),
        pytest.param(
            [],
            {
                "bar": _reported("front_left", "front_right", "front_center"),
                "a": _reported("back_left"),
                "b": _reported("back_right"),
            },
            {"bar": (*FL, *FR, *FC), "a": SL, "b": SR},
            id="a 5.0 of a speaker on three channels and a surround pair",
        ),
    ],
)
def test_a_group_with_side_and_rear_speakers_is_read_as_a_whole(
    record: list[SetSpeaker],
    reports: dict[str, MultichannelGroup],
    speakers: dict[str, tuple[SpeakerChannel, ...]] | None,
) -> None:
    """
    The names of the side pair and the rear pair are read once for all speakers of a group.

    As two pairs when the group holds both, else both as its surround pair; a speaker of the
    record gets other channels by it once the pair that was missing reports.
    """
    read = multi_channel.read_reported_set(record, reports)

    assert read == speakers
    assert read is None or list(read) == list(cast("dict[str, Any]", speakers))


async def test_six_speakers_combine_into_a_5_1_player(mass: MusicAssistant) -> None:
    """
    Six speakers become one 5.1 player, each on its own channel of a 5.1 stream.

    A speaker is sent its channel in two channels when it takes those, else in the one
    channel it takes, and stores its channel as the spec names it.
    """
    sendspin = _sendspin(mass)
    player, roles = await _compose_wide(
        mass, sendspin, SPEAKERS_5_1, stores_group=True, formats={CENTER: [MONO_FORMAT]}
    )
    set_protocol = _set_of(sendspin, player)
    set_id = set_protocol.protocol_id

    assert player.channel_layout == ChannelLayout.LAYOUT_5_1
    assert (set_protocol.layout_channel_count(), set_protocol.streamed_layout) == (6, 6)
    assert set_protocol.pull_channel_count(6) == 6
    assert set_protocol.layout_owners() == [set_protocol]
    assert [
        _speakers_of(mass, set_protocol)[f"speaker_{number}_channel"] for number in range(1, 7)
    ] == [["front_left"], ["front_right"], ["front_center"], ["lfe"], ["side_left"], ["side_right"]]
    await _wait_for(lambda: all(role.multichannel_group is not None for role in roles.values()))
    assert {
        client_id: [speaker.channel for speaker in cast("Any", role.multichannel_group).speakers]
        for client_id, role in roles.items()
    } == {
        LEFT: ["front_left"],
        RIGHT: ["front_right"],
        CENTER: ["front_center"],
        SUB: ["lfe"],
        SIDE_LEFT: ["back_left"],
        SIDE_RIGHT: ["back_right"],
    }
    assert sendspin.speaker_output(CENTER) == SpeakerOutput(
        set_id, FC, True, 1, ChannelLayout.LAYOUT_5_1, STEREO_SOURCES_FRONT_SPEAKERS
    )
    assert sendspin.speaker_output(SIDE_RIGHT) == SpeakerOutput(
        set_id, SR, True, 2, ChannelLayout.LAYOUT_5_1, STEREO_SOURCES_FRONT_SPEAKERS
    )
    assert sendspin.speaker_output(SUB).player_channels == LAYOUT_CHANNELS[ChannelLayout.LAYOUT_5_1]
    assert sendspin.layout_owner(SIDE_LEFT) is set_protocol
    assert sendspin.layout_owner(set_id) is set_protocol
    assert {
        client_id: cast("Any", role.preferred_formats[-1][0]).channels
        for client_id, role in roles.items()
    } == {LEFT: 2, RIGHT: 2, CENTER: 1, SUB: 2, SIDE_LEFT: 2, SIDE_RIGHT: 2}
    for client_id, channel in SPEAKERS_5_1.items():
        config = set_protocol.playback_session._read_pipeline_config(client_id, publish=False)
        assert (config.input_channels, config.output_channels) == (
            2,
            1 if client_id == CENTER else 2,
        )
        assert (config.requires_transform, config.channel_conform, config.on_layout) == (
            True,
            False,
            True,
        )
        # a stereo source is placed in the layout first
        assert config.filter_params[0] == get_ffmpeg_layout_filter(
            ChannelLayout.LAYOUT_5_1, 2, STEREO_SOURCES_FRONT_SPEAKERS
        )
        assert len(config.filter_params) > 1, channel


async def test_each_speaker_of_a_5_1_player_plays_its_own_channel(mass: MusicAssistant) -> None:
    """
    A speaker plays its channel of a 5.1 source, and of a stereo source what its place gets.

    The subwoofer plays the bass of every channel, which the other speakers then leave out;
    a stereo source plays on the front pair alone, so centre and surround speakers are silent.
    """
    sendspin = _sendspin(mass)
    player, _ = await _compose_wide(mass, sendspin, SPEAKERS_5_1)
    set_protocol = _set_of(sendspin, player)
    # a tone of its own on each channel, well above the crossover
    source = np.stack([_tone(1000 + 500 * index) for index in range(6)], axis=1)
    source[:, 3] = _tone(40)
    settled = slice(RATE // 2, RATE - 2400)

    for index, client_id in enumerate(SPEAKERS_5_1):
        played = await _speaker_plays(set_protocol, client_id, source)
        assert played.shape[1] == 2
        np.testing.assert_array_equal(played[:, 0], played[:, 1])
        spectrum = np.abs(np.fft.rfft(played[settled, 0]))
        heard = {
            round(float(frequency))
            for frequency in np.fft.rfftfreq(len(played[settled, 0]), 1 / RATE)[
                spectrum > spectrum.max() / 20
            ]
        }
        assert heard, client_id
        assert all(
            abs(frequency - (40 if client_id == SUB else 1000 + 500 * index)) < 20
            for frequency in heard
        ), (client_id, sorted(heard)[:10])

    stereo = np.stack([_tone(1000), _tone(1500)], axis=1)
    left = await _speaker_plays(set_protocol, LEFT, stereo)
    assert abs(np.sqrt(np.mean(left[settled, 0] ** 2)) / (0.25 / np.sqrt(2)) - 1) < 0.05
    spectrum = np.abs(np.fft.rfft(left[settled, 0]))
    assert abs(np.fft.rfftfreq(len(left[settled, 0]), 1 / RATE)[spectrum.argmax()] - 1000) < 20
    for client_id in (CENTER, SIDE_LEFT, SIDE_RIGHT):
        played = await _speaker_plays(set_protocol, client_id, stereo)
        assert len(played)
        # silent to the last bit
        assert not played.any(), client_id


async def test_all_channel_stereo_plays_a_stereo_source_on_every_speaker_of_its_side(
    mass: MusicAssistant,
) -> None:
    """With "All channel stereo" the surround speakers play their side of a stereo source."""
    sendspin = _sendspin(mass)
    channels = {key: value for key, value in SPEAKERS_5_1.items() if key != SUB}
    player, _ = await _compose_wide(mass, sendspin, channels)
    set_protocol = _set_of(sendspin, player)
    stereo = np.stack([_tone(1000), _tone(1500)], axis=1)
    settled = slice(RATE // 2, RATE - 2400)

    def _loudest(played: np.ndarray[Any, Any]) -> float:
        spectrum = np.abs(np.fft.rfft(played[settled, 0]))
        return float(np.fft.rfftfreq(len(played[settled, 0]), 1 / RATE)[spectrum.argmax()])

    assert not (await _speaker_plays(set_protocol, SIDE_RIGHT, stereo)).any()

    await mass.config.save_player_config(
        player.player_id, {CONF_STEREO_SOURCES: STEREO_SOURCES_ALL_SPEAKERS}
    )

    assert sendspin.speaker_output(SIDE_RIGHT).stereo_sources == STEREO_SOURCES_ALL_SPEAKERS
    assert abs(_loudest(await _speaker_plays(set_protocol, SIDE_RIGHT, stereo)) - 1500) < 20
    assert abs(_loudest(await _speaker_plays(set_protocol, SIDE_LEFT, stereo)) - 1000) < 20


async def test_a_speaker_plays_several_channels_of_a_player_with_a_center(
    mass: MusicAssistant,
) -> None:
    """
    One speaker holds any channels of a player with a centre, in audio of that channel count.

    A soundbar on left, right and centre is sent three channels, each its own.
    """
    sendspin = _sendspin(mass)
    bar = [C.FRONT_LEFT, C.FRONT_RIGHT, C.FRONT_CENTER]
    player, roles = await _compose_wide(
        mass,
        sendspin,
        {LEFT: bar, SIDE_LEFT: C.SIDE_LEFT, SIDE_RIGHT: C.SIDE_RIGHT},
        stores_group=True,
        formats={LEFT: THREE_CHANNELS},
    )
    set_protocol = _set_of(sendspin, player)

    assert player.channel_layout == ChannelLayout.LAYOUT_5_0
    assert sendspin.speaker_output(LEFT) == SpeakerOutput(
        set_protocol.protocol_id,
        tuple(bar),
        False,
        3,
        ChannelLayout.LAYOUT_5_0,
        STEREO_SOURCES_FRONT_SPEAKERS,
    )
    assert roles[LEFT].preferred_formats[-1] == (
        SendspinAudioFormat(sample_rate=48000, bit_depth=24, channels=3),
        AudioCodec.FLAC,
    )
    await _wait_for(lambda: roles[LEFT].multichannel_group is not None)
    assert [
        speaker.channel for speaker in cast("Any", roles[LEFT].multichannel_group).speakers
    ] == ["front_left", "front_right", "front_center"]
    source = np.stack([_tone(1000 + 500 * index) for index in range(6)], axis=1)
    played = await _speaker_plays(set_protocol, LEFT, source)
    assert played.shape[1] == 3
    # each channel sample for sample: this player has no subwoofer that takes its bass
    np.testing.assert_allclose(played[: RATE // 2], source[: RATE // 2, :3], atol=1e-6)


@pytest.mark.parametrize(
    ("channels", "formats", "translation_key", "args"),
    [
        pytest.param(
            {LEFT: [C.FRONT_LEFT, C.FRONT_RIGHT, C.FRONT_CENTER], SUB: C.LFE},
            {},
            "multi_channel_speaker_channel_count",
            ["Lounge left", "3"],
            id="three channels on a speaker that takes two",
        ),
        pytest.param(
            {LEFT: C.FRONT_LEFT, RIGHT: C.FRONT_RIGHT, CENTER: [C.FRONT_CENTER, C.LFE]},
            {CENTER: [MONO_FORMAT]},
            "multi_channel_speaker_channel_count",
            ["Lounge center", "2"],
            id="center and subwoofer on a one-channel speaker",
        ),
        pytest.param(
            {LEFT: C.FRONT_LEFT, RIGHT: [C.FRONT_RIGHT, C.LFE]},
            {},
            "multi_channel_speaker_channels",
            ["Lounge right"],
            id="right and subwoofer on one speaker of a 2.1 player",
        ),
    ],
)
async def test_channels_a_speaker_can_not_play_together_are_refused(
    mass: MusicAssistant,
    channels: dict[str, SpeakerChannel | list[SpeakerChannel]],
    formats: dict[str, list[SupportedAudioFormat]],
    translation_key: str,
    args: list[str],
) -> None:
    """A speaker needs audio of the channel count it holds, and a stereo stream splits one way."""
    sendspin = _sendspin(mass)
    for client_id in channels:
        await _add_speaker(
            sendspin,
            client_id,
            client_id.replace("speaker-", "Lounge "),
            formats=formats.get(client_id),
        )

    with pytest.raises(InvalidDataError) as refusal:
        await mass.players.create_multi_channel_player(
            "sendspin",
            "Lounge",
            {_player_id(sendspin, client_id): channel for client_id, channel in channels.items()},
        )

    assert refusal.value.translation_key == translation_key
    assert refusal.value.translation_args == args
    for client_id in channels:
        assert sendspin.multi_channel_player_of(client_id) is None


async def test_speakers_go_in_and_out_of_a_player_one_layout_at_a_time(
    mass: MusicAssistant,
) -> None:
    """
    A centre speaker makes a pair a 3.0 player, a surround pair comes and goes in one request.

    One surround speaker alone stays, as the others make up no layout without it.
    """
    sendspin = _sendspin(mass)
    player, _ = await _compose_wide(mass, sendspin, {LEFT: C.FRONT_LEFT, RIGHT: C.FRONT_RIGHT})
    set_protocol = _set_of(sendspin, player)
    for client_id in (CENTER, SIDE_LEFT, SIDE_RIGHT):
        await _add_speaker(sendspin, client_id, client_id.replace("speaker-", "Lounge "))
    assert sendspin.speaker_output(LEFT) == SpeakerOutput(set_protocol.protocol_id, FL)
    assert set_protocol.speaker_layout(streamed=True) is None

    with pytest.raises(InvalidDataError) as refusal:
        await mass.players.add_multi_channel_speaker(
            player.player_id, _player_id(sendspin, SIDE_LEFT), C.SIDE_LEFT
        )
    assert refusal.value.translation_key == "multi_channel_no_layout"

    await mass.players.add_multi_channel_speaker(
        player.player_id, _player_id(sendspin, CENTER), C.FRONT_CENTER
    )
    await _wait_for(lambda: CENTER in _group_client_ids(set_protocol))
    assert _layout(player) == ChannelLayout.LAYOUT_3_0
    assert set_protocol.streamed_layout == 6
    assert sendspin.speaker_output(LEFT) == SpeakerOutput(
        set_protocol.protocol_id,
        FL,
        False,
        2,
        ChannelLayout.LAYOUT_3_0,
        STEREO_SOURCES_FRONT_SPEAKERS,
    )

    await mass.players.add_multi_channel_speaker(
        player.player_id,
        _player_id(sendspin, SIDE_LEFT),
        C.SIDE_LEFT,
        _player_id(sendspin, SIDE_RIGHT),
        C.SIDE_RIGHT,
    )
    await _wait_for(lambda: {SIDE_LEFT, SIDE_RIGHT} <= _group_client_ids(set_protocol))
    assert _layout(player) == ChannelLayout.LAYOUT_5_0
    assert sendspin.speaker_output(SIDE_LEFT).layout == ChannelLayout.LAYOUT_5_0

    with pytest.raises(InvalidDataError) as refusal:
        await mass.players.remove_multi_channel_speaker(player.player_id, 4)
    assert refusal.value.translation_key == "multi_channel_no_layout_without"
    assert refusal.value.translation_args == ["Lounge surround-left"]
    assert _layout(player) == ChannelLayout.LAYOUT_5_0

    await mass.players.remove_multi_channel_speaker(player.player_id, 4, 5)
    await _wait_for_own_players(sendspin, SIDE_LEFT, SIDE_RIGHT)
    assert _layout(player) == ChannelLayout.LAYOUT_3_0

    await mass.players.remove_multi_channel_speaker(player.player_id, 3)
    await _wait_for_own_players(sendspin, CENTER)
    assert _layout(player) == ChannelLayout.STEREO
    assert set_protocol.speaker_layout(streamed=True) is None
    assert sendspin.speaker_output(LEFT) == SpeakerOutput(set_protocol.protocol_id, FL)


async def test_a_speaker_stays_when_the_others_hold_channels_a_stereo_stream_does_not_split(
    mass: MusicAssistant,
) -> None:
    """A centre speaker stays next to a speaker on right and subwoofer, which 2.1 can not play."""
    sendspin = _sendspin(mass)
    player, _ = await _compose_wide(
        mass,
        sendspin,
        {LEFT: C.FRONT_LEFT, RIGHT: [C.FRONT_RIGHT, C.LFE], CENTER: C.FRONT_CENTER},
    )
    assert _layout(player) == ChannelLayout.LAYOUT_3_1

    with pytest.raises(InvalidDataError) as refusal:
        await mass.players.remove_multi_channel_speaker(player.player_id, 3)

    assert refusal.value.translation_key == "multi_channel_speaker_channels"
    assert refusal.value.translation_args == ["Lounge right"]
    assert _layout(player) == ChannelLayout.LAYOUT_3_1
    assert sendspin.multi_channel_player_of(CENTER) == _set_of(sendspin, player).protocol_id


# one speaker on front left and right, a centre speaker and a subwoofer, by client id
PAIR_CENTER_SUB: dict[str, SpeakerChannel | list[SpeakerChannel]] = {
    LEFT: [C.FRONT_LEFT, C.FRONT_RIGHT],
    CENTER: C.FRONT_CENTER,
    SUB: C.LFE,
}


async def test_a_speaker_stays_when_the_pair_it_would_leave_takes_no_two_channel_audio(
    mass: MusicAssistant,
) -> None:
    """
    A centre speaker stays next to a speaker on left and right that takes one channel only.

    Without the centre that speaker alone would play the music, in a stereo stream it can not
    take. The player keeps its speakers and what is stored of it. The surround speakers go:
    the others play on in a 5.1 stream without them.
    """
    sendspin = _sendspin(mass)
    player, roles = await _compose_wide(
        mass, sendspin, {**PAIR_CENTER_SUB, SIDE_LEFT: C.SIDE_LEFT, SIDE_RIGHT: C.SIDE_RIGHT}
    )
    set_protocol = _set_of(sendspin, player)
    _go_away(sendspin, LEFT)
    roles[LEFT].formats = [MONO_FORMAT]
    _come_back(sendspin, LEFT)
    await _wait_for(lambda: LEFT not in _group_client_ids(set_protocol))
    await mass.players.remove_multi_channel_speaker(player.player_id, 4, 5)
    await _wait_for_own_players(sendspin, SIDE_LEFT, SIDE_RIGHT)
    record = mass.config.get_protocol_record(set_protocol.protocol_id) or {}
    stored = dict(record["values"])

    with pytest.raises(InvalidDataError) as refusal:
        await mass.players.remove_multi_channel_speaker(player.player_id, 2)

    assert refusal.value.translation_key == "multi_channel_speaker_one_channel"
    assert refusal.value.translation_args == ["Lounge left"]
    assert (_layout(player), player.available) == (ChannelLayout.LAYOUT_3_1, True)
    assert sendspin.multi_channel_player_of(CENTER) == set_protocol.protocol_id
    assert _group_client_ids(set_protocol) & set(PAIR_CENTER_SUB) == {CENTER, SUB}
    record = mass.config.get_protocol_record(set_protocol.protocol_id) or {}
    assert record["values"] == stored


@pytest.mark.parametrize("away", [True, False], ids=["away", "lists no formats"])
async def test_a_speaker_goes_when_nothing_tells_the_pair_it_leaves_takes_no_two_channel_audio(
    mass: MusicAssistant, away: bool
) -> None:
    """A speaker on left and right that is away, or lists no formats, keeps no centre speaker."""
    sendspin = _sendspin(mass)
    player, roles = await _compose_wide(mass, sendspin, PAIR_CENTER_SUB)
    if away:
        _go_away(sendspin, LEFT)
        roles[LEFT].formats = [MONO_FORMAT]
    else:
        roles[LEFT].formats = []

    await mass.players.remove_multi_channel_speaker(player.player_id, 2)

    await _wait_for_own_players(sendspin, CENTER)
    assert _layout(player) == ChannelLayout.LAYOUT_2_1


async def test_a_player_with_a_center_has_the_stereo_upmix_and_each_speaker_its_choices(
    mass: MusicAssistant,
) -> None:
    """
    A player with a centre offers how it plays stereo, and each speaker the channels of the others.

    Channels that one speaker plays together are one choice, which a speaker is offered when
    its client takes audio of that many channels.
    """
    sendspin = _sendspin(mass)
    player, _ = await _compose_wide(
        mass,
        sendspin,
        {
            LEFT: C.FRONT_LEFT,
            RIGHT: C.FRONT_RIGHT,
            CENTER: [C.FRONT_CENTER, C.LFE],
            SUB: C.SIDE_LEFT,
            SIDE_RIGHT: C.SIDE_RIGHT,
        },
        formats={SUB: [MONO_FORMAT]},
    )
    set_protocol = _set_of(sendspin, player)

    entries = {entry.key: entry for entry in await set_protocol.get_config_entries()}

    upmix = entries[CONF_STEREO_SOURCES]
    assert upmix.translation_key == "multi_channel_stereo_sources"
    assert [option.value for option in upmix.options] == ["front_speakers", "all_speakers", "upmix"]
    assert upmix.default_value == "front_speakers"
    choices = {
        key: [(option.value, option.title) for option in entry.options]
        for key, entry in entries.items()
        if key.endswith("_channel_setting")
    }
    both = ("front_center||lfe", None)
    # every title comes from the translations
    assert choices["speaker_1_channel_setting"] == [
        ("front_left", None),
        ("front_right", None),
        both,
        ("side_left", None),
        ("side_right", None),
    ]
    # a one-channel speaker is not offered two channels
    assert both not in choices["speaker_4_channel_setting"]
    assert len(choices["speaker_4_channel_setting"]) == 4
    assert await _choices_sent(mass, player, "speaker_1_channel_setting") == [
        ("front_left", "Left"),
        ("front_right", "Right"),
        ("front_center||lfe", "Center + subwoofer"),
        ("side_left", "Surround left"),
        ("side_right", "Surround right"),
    ]

    _go_away(sendspin, RIGHT)
    entries = {entry.key: entry for entry in await set_protocol.get_config_entries()}
    assert entries["speaker_2_state"].translation_key == "speaker_offline_not_heard"


async def test_channels_without_a_text_of_their_own_are_a_choice_without_a_title(
    mass: MusicAssistant,
) -> None:
    """The pairs of a position and centre with subwoofer have a text, any other list has none."""
    sendspin = _sendspin(mass)
    player, _ = await _compose_wide(
        mass,
        sendspin,
        {
            LEFT: [C.FRONT_LEFT, C.FRONT_RIGHT],
            CENTER: [C.FRONT_CENTER, C.SIDE_LEFT],
            SIDE_RIGHT: [C.SIDE_RIGHT, C.LFE],
        },
    )

    assert await _choices_sent(mass, player, "speaker_1_channel_setting") == [
        ("front_left||front_right", "Left + right"),
        ("front_center||side_left", None),
        ("side_right||lfe", None),
    ]


@pytest.mark.parametrize(
    ("speakers", "shared", "main_channel"),
    [
        (
            {
                LEFT: [C.FRONT_LEFT, C.FRONT_RIGHT],
                CENTER: [C.FRONT_CENTER, C.LFE],
                SIDE_LEFT: [C.SIDE_LEFT, C.SIDE_RIGHT],
            },
            CENTER,
            2,
        ),
        (
            {
                LEFT: [C.FRONT_LEFT, C.FRONT_RIGHT],
                CENTER: C.FRONT_CENTER,
                SIDE_LEFT: [C.SIDE_LEFT, C.LFE],
                SIDE_RIGHT: C.SIDE_RIGHT,
            },
            SIDE_LEFT,
            4,
        ),
    ],
    ids=["centre", "surround"],
)
async def test_a_speaker_on_the_subwoofer_and_another_channel_is_the_subwoofer_of_its_player(
    mass: MusicAssistant,
    speakers: dict[str, SpeakerChannel | list[SpeakerChannel]],
    shared: str,
    main_channel: int,
) -> None:
    """
    A speaker on the LFE and the centre or a surround channel takes the bass of the others.

    The player has the settings of a crossover, the others leave their bass to it for music
    in stereo and in 5.1 alike, and its other channel plays as a main speaker.
    """
    sendspin = _sendspin(mass)
    player, _ = await _compose_wide(mass, sendspin, speakers)
    set_protocol = _set_of(sendspin, player)

    assert _layout(player) == ChannelLayout.LAYOUT_5_1
    assert {
        CONF_SUBWOOFER_OWN_CROSSOVER,
        CONF_HIGH_PASS_MAIN_SPEAKERS,
        CONF_CROSSOVER_FREQUENCY,
        CONF_SUBWOOFER_LEVEL,
    } <= {entry.key for entry in await set_protocol.get_config_entries()}
    for client_id in speakers:
        assert sendspin.speaker_output(client_id).with_subwoofer

    # music in 5.1: bass on the left, a note on its other channel and the LFE of the music
    source = np.zeros((RATE, 6))
    source[:, 0], source[:, main_channel], source[:, 3] = _tone(40), _tone(1000), _tone(50)
    both = await _speaker_plays(set_protocol, shared, source)
    front = await _speaker_plays(set_protocol, LEFT, source)
    assert both.shape[1] == 2
    assert _tone_level(both[:, 0], 1000) == pytest.approx(0.25, rel=0.01)
    assert _tone_level(both[:, 0], 40) < 1e-4
    assert _tone_level(both[:, 1], 40) == pytest.approx(0.25 * 0.5 * low_passed(40, 80), rel=0.01)
    assert _tone_level(both[:, 1], 50) == pytest.approx(0.25 * 1.58, rel=0.01)
    assert _tone_level(both[:, 1], 1000) < 1e-4
    assert _tone_level(front[:, 0], 40) == pytest.approx(0.25 * (1 - low_passed(40, 80)), rel=0.01)

    # music in stereo: its bass plays on the LFE of this speaker too, its other channel is silent
    stereo = np.stack([_tone(40), _tone(1000)], axis=1)
    both = await _speaker_plays(set_protocol, shared, stereo)
    assert not both[:, 0].any()
    assert _tone_level(both[:, 1], 40) == pytest.approx(0.25 * 0.5 * low_passed(40, 80), rel=0.01)

    # a level of the subwoofer turns its LFE down, and its other channel plays on as it did
    await mass.config.save_player_config(player.player_id, {CONF_SUBWOOFER_LEVEL: -6})
    both = await _speaker_plays(set_protocol, shared, source)
    assert _tone_level(both[:, 0], 1000) == pytest.approx(0.25, rel=0.01)
    assert _tone_level(both[:, 1], 50) == pytest.approx(0.25 * 1.58 * 10 ** (-6 / 20), rel=0.01)


async def test_the_others_play_the_bass_while_the_speaker_with_the_subwoofer_is_away(
    mass: MusicAssistant,
) -> None:
    """A speaker on the centre and the LFE that leaves has the stream start again without it."""
    sendspin = _sendspin(mass)
    player, _ = await _compose_wide(
        mass,
        sendspin,
        {
            LEFT: [C.FRONT_LEFT, C.FRONT_RIGHT],
            CENTER: [C.FRONT_CENTER, C.LFE],
            SIDE_LEFT: [C.SIDE_LEFT, C.SIDE_RIGHT],
        },
    )
    set_protocol = _set_of(sendspin, player)
    asked = _let_stream(set_protocol)

    _go_away(sendspin, SIDE_LEFT)
    await asyncio.sleep(0.3)
    assert asked.call_count == 0

    _go_away(sendspin, LEFT)
    await asyncio.sleep(0.3)
    # it plays the centre, so it stays while no other speaker plays
    assert CENTER in _group_client_ids(set_protocol)
    assert asked.call_count == 0
    _come_back(sendspin, LEFT)
    await _wait_for(lambda: LEFT in _group_client_ids(set_protocol))

    _go_away(sendspin, CENTER)
    await asyncio.sleep(0.3)

    assert asked.call_count >= 1
    assert set_protocol.stream_outdated()
    entries = {entry.key: entry for entry in await set_protocol.get_config_entries()}
    assert entries["speaker_2_state"].translation_key == "speaker_offline_not_heard"
    cast("Any", set_protocol.playback_session)._playback_running = False
    await set_protocol.follow_session_sample_rate(None)
    assert not sendspin.speaker_output(LEFT).with_subwoofer
    source = np.zeros((RATE, 6))
    source[:, 0] = _tone(40)
    front = await _speaker_plays(set_protocol, LEFT, source)
    assert _tone_level(front[:, 0], 40) == pytest.approx(0.25, rel=0.01)


async def test_a_stereo_pair_has_no_stereo_upmix(mass: MusicAssistant) -> None:
    """A player that plays in a stereo stream has nothing to place a stereo source in."""
    sendspin = _sendspin(mass)
    player, _ = await _compose_wide(mass, sendspin, {LEFT: C.FRONT_LEFT, RIGHT: C.FRONT_RIGHT})
    set_protocol = _set_of(sendspin, player)

    entries = {entry.key: entry for entry in await set_protocol.get_config_entries()}

    assert CONF_STEREO_SOURCES not in entries
    _go_away(sendspin, RIGHT)
    entries = {entry.key: entry for entry in await set_protocol.get_config_entries()}
    assert entries["speaker_2_state"].translation_key == "speaker_offline"


async def test_channels_swapped_in_the_settings_are_stored_as_the_spec_names_them(
    mass: MusicAssistant,
) -> None:
    """A speaker set to the channel of another swaps with it, on the speakers as well."""
    sendspin = _sendspin(mass)
    player, roles = await _compose_wide(mass, sendspin, SPEAKERS_5_1, stores_group=True)
    set_protocol = _set_of(sendspin, player)
    await _wait_for(lambda: all(role.multichannel_group is not None for role in roles.values()))

    await mass.config.save_player_config(
        player.player_id, {"speaker_3_channel_setting": "side_right"}
    )

    await _wait_for(
        lambda: (
            [s.channel for s in cast("Any", roles[CENTER].multichannel_group).speakers]
            == ["back_right"]
        )
    )
    assert [s.channel for s in cast("Any", roles[SIDE_RIGHT].multichannel_group).speakers] == [
        "front_center"
    ]
    assert player.channel_layout == ChannelLayout.LAYOUT_5_1
    assert sendspin.speaker_output(CENTER).channels == SR
    assert sendspin.speaker_output(SIDE_RIGHT).channels == FC
    assert _speakers_of(mass, set_protocol)["speaker_3_channel"] == ["side_right"]


async def test_a_stream_that_runs_keeps_what_it_was_started_with(mass: MusicAssistant) -> None:
    """
    A player with a centre plays what its stream was started with until the stream starts again.

    A change of its speakers, its stereo upmix or its bass asks the session for a restart, and
    only a new stream plays with it.
    """
    sendspin = _sendspin(mass)
    player, _ = await _compose_wide(mass, sendspin, SPEAKERS_5_1)
    set_protocol = _set_of(sendspin, player)
    started_with = {client_id: sendspin.speaker_output(client_id) for client_id in SPEAKERS_5_1}
    asked = _let_stream(set_protocol)
    assert not set_protocol.stream_outdated()

    await mass.config.save_player_config(
        player.player_id, {CONF_STEREO_SOURCES: STEREO_SOURCES_ALL_SPEAKERS}
    )

    assert asked.call_count == 1
    assert set_protocol.stream_outdated()
    assert {client_id: sendspin.speaker_output(client_id) for client_id in SPEAKERS_5_1} == (
        started_with
    )

    await mass.config.save_player_config(
        player.player_id, {"speaker_3_channel_setting": "side_right"}
    )

    assert asked.call_count == 2
    assert sendspin.speaker_output(CENTER).channels == FC
    assert sendspin.speaker_output(SIDE_RIGHT).channels == SR

    # the stream ends, and the new one prepares its speakers first
    cast("Any", set_protocol.playback_session)._playback_running = False
    await set_protocol.follow_session_sample_rate(None)

    assert not set_protocol.stream_outdated()
    assert sendspin.speaker_output(CENTER) == SpeakerOutput(
        set_protocol.protocol_id,
        SR,
        True,
        2,
        ChannelLayout.LAYOUT_5_1,
        STEREO_SOURCES_ALL_SPEAKERS,
    )


async def test_a_speaker_that_is_away_leaves_the_others_their_own_channels(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    While a speaker of a 5.1 player is away, the others play on as they did, without a restart.

    Only the subwoofer changes the stream of the others, which play the bass themselves
    without it.
    """
    sendspin = _sendspin(mass)
    restart = AsyncMock()
    monkeypatch.setattr(mass.players, "on_player_dsp_change", restart)
    player, _ = await _compose_wide(mass, sendspin, SPEAKERS_5_1)
    set_protocol = _set_of(sendspin, player)
    started_with = {client_id: sendspin.speaker_output(client_id) for client_id in SPEAKERS_5_1}
    asked = _let_stream(set_protocol)

    _go_away(sendspin, CENTER)
    await asyncio.sleep(0.3)

    assert asked.call_count == 0
    assert not set_protocol.stream_outdated()
    assert {client_id: sendspin.speaker_output(client_id) for client_id in SPEAKERS_5_1} == (
        started_with
    )
    assert cast("Any", mass.players.get_player(player.player_id)).available

    _come_back(sendspin, CENTER)
    await _wait_for(lambda: CENTER in _group_client_ids(set_protocol))
    await asyncio.sleep(0.3)
    assert asked.call_count == 0

    _go_away(sendspin, SUB)
    await asyncio.sleep(0.3)

    assert asked.call_count >= 1
    assert set_protocol.stream_outdated()
    # until the stream starts again the others leave the bass out
    assert sendspin.speaker_output(LEFT).with_subwoofer
    restart.assert_not_awaited()


async def test_a_speaker_added_to_a_stream_that_runs_plays_from_its_next_start(
    mass: MusicAssistant,
) -> None:
    """
    A speaker that comes next to a player that is sent audio stays out of the group until then.

    The stream plays on with the speakers it was started with, and is asked to start again.
    """
    sendspin = _sendspin(mass)
    channels = {key: value for key, value in SPEAKERS_5_1.items() if key != SUB}
    player, _ = await _compose_wide(mass, sendspin, channels)
    set_protocol = _set_of(sendspin, player)
    await _add_speaker(sendspin, SUB, "Lounge sub")
    asked = _let_stream(set_protocol)

    await mass.players.add_multi_channel_speaker(player.player_id, _player_id(sendspin, SUB), C.LFE)
    await asyncio.sleep(0.3)

    assert player.channel_layout == ChannelLayout.LAYOUT_5_1
    assert sendspin.multi_channel_player_of(SUB) == set_protocol.protocol_id
    assert SUB not in _group_client_ids(set_protocol)
    assert sendspin.speaker_output(LEFT).layout == ChannelLayout.LAYOUT_5_0
    assert not sendspin.speaker_output(LEFT).with_subwoofer
    assert asked.call_count >= 1
    assert set_protocol.stream_outdated()

    # the stream ends, and the new one prepares its speakers first
    cast("Any", set_protocol.playback_session)._playback_running = False
    await set_protocol.follow_session_sample_rate(None)

    assert SUB in _group_client_ids(set_protocol)
    assert sendspin.speaker_output(LEFT) == SpeakerOutput(
        set_protocol.protocol_id,
        FL,
        True,
        2,
        ChannelLayout.LAYOUT_5_1,
        STEREO_SOURCES_FRONT_SPEAKERS,
    )
    assert sendspin.speaker_output(SUB).channels == LFE


async def test_a_speaker_whose_client_takes_its_channels_no_more_leaves_the_group(
    mass: MusicAssistant,
) -> None:
    """
    A speaker that comes back taking no audio of its channel count is sent nothing.

    It leaves the group at once, its player says why, and it is back once it takes the count.
    """
    sendspin = _sendspin(mass)
    bar = [C.FRONT_LEFT, C.FRONT_RIGHT, C.FRONT_CENTER]
    player, roles = await _compose_wide(
        mass,
        sendspin,
        {LEFT: bar, SIDE_LEFT: C.SIDE_LEFT, SIDE_RIGHT: C.SIDE_RIGHT},
        formats={LEFT: THREE_CHANNELS},
    )
    set_protocol = _set_of(sendspin, player)
    _let_stream(set_protocol)

    _go_away(sendspin, LEFT)
    roles[LEFT].formats = [MONO_FORMAT]
    _come_back(sendspin, LEFT)
    await asyncio.sleep(0.3)

    assert LEFT not in _group_client_ids(set_protocol)
    entries = {entry.key: entry for entry in await set_protocol.get_config_entries()}
    state = entries["speaker_1_state"]
    assert (state.default_value, state.translation_key, state.translation_params) == (
        "unsupported",
        "speaker_channels_unsupported",
        ["Lounge left", "3"],
    )

    _go_away(sendspin, LEFT)
    roles[LEFT].formats = THREE_CHANNELS
    _come_back(sendspin, LEFT)

    await _wait_for(lambda: LEFT in _group_client_ids(set_protocol))
    entries = {entry.key: entry for entry in await set_protocol.get_config_entries()}
    assert entries["speaker_1_state"].default_value == "online"


async def test_a_connection_that_comes_back_in_a_stream_is_checked_for_its_channel_count(
    mass: MusicAssistant,
) -> None:
    """
    A speaker whose connection comes back while it is sent audio keeps its channel count.

    Its format is set again when its client still takes the count. One that takes it no more
    leaves the group at once, without a restart of the stream of the others.
    """
    sendspin = _sendspin(mass)
    bar = [C.FRONT_LEFT, C.FRONT_RIGHT, C.FRONT_CENTER]
    player, roles = await _compose_wide(
        mass,
        sendspin,
        {LEFT: bar, SIDE_LEFT: C.SIDE_LEFT, SIDE_RIGHT: C.SIDE_RIGHT},
        formats={LEFT: THREE_CHANNELS},
    )
    set_protocol = _set_of(sendspin, player)
    restart = _let_stream(set_protocol)

    roles[LEFT].preferred_formats.clear()
    sendspin._set_format_again(LEFT)

    assert cast("Any", roles[LEFT].preferred_formats[-1][0]).channels == 3
    assert LEFT in _group_client_ids(set_protocol)

    roles[LEFT].formats = [MONO_FORMAT]
    roles[LEFT].preferred_formats.clear()
    sendspin._set_format_again(LEFT)

    await _wait_for(lambda: LEFT not in _group_client_ids(set_protocol))
    assert roles[LEFT].preferred_formats == []
    entries = {entry.key: entry for entry in await set_protocol.get_config_entries()}
    assert entries["speaker_1_state"].translation_key == "speaker_channels_unsupported"
    assert restart.call_count == 0


async def test_a_speaker_that_stays_out_is_checked_for_its_channel_count_when_it_connects(
    mass: MusicAssistant,
) -> None:
    """
    A speaker that left the group by itself tells when its client takes its channels no more.

    It stays out until the next start, as a speaker does whose connection comes back at once,
    and its state follows the formats its client lists by then.
    """
    sendspin = _sendspin(mass)
    player, roles = await _compose_wide(
        mass,
        sendspin,
        {
            LEFT: C.FRONT_LEFT,
            RIGHT: C.FRONT_RIGHT,
            CENTER: [C.FRONT_CENTER, C.LFE],
            SIDE_LEFT: C.SIDE_LEFT,
            SIDE_RIGHT: C.SIDE_RIGHT,
        },
    )
    set_protocol = _set_of(sendspin, player)
    center = sendspin.server_api.get_client(CENTER)
    assert center is not None
    await center.ungroup()
    await asyncio.sleep(0.3)

    async def _state() -> tuple[Any, ...]:
        entries = {entry.key: entry for entry in await set_protocol.get_config_entries()}
        state = entries["speaker_3_state"]
        return state.default_value, state.translation_key, state.translation_params

    for formats, state in (
        ([MONO_FORMAT], ("unsupported", "speaker_channels_unsupported", ["Lounge center", "2"])),
        ([SPEAKER_FORMAT], ("online", "speaker_online", ["Lounge center"])),
    ):
        _go_away(sendspin, CENTER)
        roles[CENTER].formats = formats
        _come_back(sendspin, CENTER)
        await asyncio.sleep(0.3)

        assert await _state() == state
        assert CENTER not in _group_client_ids(set_protocol)

    await set_protocol.take_speakers(rejoin=True)
    assert CENTER in _group_client_ids(set_protocol)


@pytest.mark.parametrize(
    ("first", "later", "first_record"),
    [
        pytest.param(("back_left", "back_right"), ("side_left", "side_right"), "side", id="rear"),
        pytest.param(("side_left", "side_right"), ("back_left", "back_right"), "side", id="side"),
    ],
)
async def test_a_7_1_set_made_elsewhere_is_read_whichever_pair_connects_first(
    mass: MusicAssistant, first: tuple[str, str], later: tuple[str, str], first_record: str
) -> None:
    """
    The speakers of a 7.1 set become that set in either order, and nothing is stored on them.

    The pair that connects first is the surround pair of a 5.1 player; once the other pair
    reports, the rear speakers get their own channels.
    """
    sendspin = _sendspin(mass)
    names = {LEFT: "front_left", RIGHT: "front_right", CENTER: "front_center", SUB: "lfe"}
    names |= dict(zip((SIDE_LEFT, SIDE_RIGHT), first, strict=True))
    roles = {
        client_id: await _add_speaker(
            sendspin,
            client_id,
            client_id,
            stores_group=True,
            group=_reported(name),
            as_player=False,
        )
        for client_id, name in names.items()
    }
    await _wait_for_found_set(sendspin)
    found = cast("SendspinMultiChannelPlayer", _found_set(sendspin))
    await _wait_for(lambda: set(names) <= _group_client_ids(found))
    assert cast("Any", found.player).channel_layout == ChannelLayout.LAYOUT_5_1
    assert _speakers_of(mass, found)["speaker_5_channel"] == [f"{first_record}_left"]

    for client_id, name in zip((REAR_LEFT, REAR_RIGHT), later, strict=True):
        roles[client_id] = await _add_speaker(
            sendspin,
            client_id,
            client_id,
            stores_group=True,
            group=_reported(name),
            as_player=False,
        )

    await _wait_for(lambda: {REAR_LEFT, REAR_RIGHT} <= _group_client_ids(found))
    await asyncio.sleep(0.2)
    assert cast("Any", found.player).channel_layout == ChannelLayout.LAYOUT_7_1
    stored = _speakers_of(mass, found)
    assert {
        stored[f"speaker_{number}_client_id"]: stored[f"speaker_{number}_channel"]
        for number in range(1, 9)
    } == {client_id: [name] for client_id, name in names.items()} | dict(
        zip((REAR_LEFT, REAR_RIGHT), ([later[0]], [later[1]]), strict=True)
    )
    assert sendspin.speaker_output(SIDE_LEFT).channels == (C(first[0]),)
    assert sendspin.speaker_output(REAR_LEFT).layout == ChannelLayout.LAYOUT_7_1
    assert [role.group_commands for role in roles.values()] == [[]] * 8


async def test_side_speakers_that_wait_join_once_the_pair_of_the_record_reports(
    mass: MusicAssistant,
) -> None:
    """
    Speakers that make up no layout with a set yet join when a speaker of the set reports.

    A 7.1 set whose rear pair was read as its surround pair: the surround speakers come first
    after a restart of the rear ones, and wait for what those report.
    """
    sendspin = _sendspin(mass)
    names = {LEFT: "front_left", RIGHT: "front_right", CENTER: "front_center", SUB: "lfe"}
    names |= {REAR_LEFT: "back_left", REAR_RIGHT: "back_right"}
    roles = {
        client_id: await _add_speaker(
            sendspin,
            client_id,
            client_id,
            stores_group=True,
            group=_reported(name),
            as_player=False,
        )
        for client_id, name in names.items()
    }
    await _wait_for_found_set(sendspin)
    found = cast("SendspinMultiChannelPlayer", _found_set(sendspin))
    await _wait_for(lambda: set(names) <= _group_client_ids(found))
    for client_id in (REAR_LEFT, REAR_RIGHT):
        _go_away(sendspin, client_id)
    await asyncio.sleep(0.2)

    for client_id, name in ((SIDE_LEFT, "side_left"), (SIDE_RIGHT, "side_right")):
        roles[client_id] = await _add_speaker(
            sendspin, client_id, client_id, stores_group=True, group=_reported(name)
        )
    await asyncio.sleep(0.3)
    assert sendspin.multi_channel_player_of(SIDE_LEFT) is None
    assert cast("Any", found.player).channel_layout == ChannelLayout.LAYOUT_5_1

    for client_id in (REAR_LEFT, REAR_RIGHT):
        _come_back(sendspin, client_id)

    await _wait_for(lambda: {SIDE_LEFT, SIDE_RIGHT} <= _group_client_ids(found))
    assert cast("Any", found.player).channel_layout == ChannelLayout.LAYOUT_7_1
    assert sendspin.speaker_output(REAR_LEFT).channels == BL
    assert sendspin.speaker_output(SIDE_LEFT).channels == SL
    assert found.protocol_id.endswith(ELSEWHERE)
    assert [role.group_commands for role in roles.values()] == [[]] * 8
