"""Bass management of a player that plays 5.1 or 7.1, through the stream routes of a booted server."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest
from music_assistant_models.enums import (
    ContentType,
    PlaybackState,
    PlayerFeature,
    VolumeNormalizationMode,
)

from music_assistant.constants import (
    CONF_BASS_MANAGEMENT,
    CONF_CROSSOVER_FREQUENCY,
    CONF_OUTPUT_CHANNELS,
    CONF_PLAYBACK_QUALITY,
    CONF_STEREO_SOURCES,
    CONF_VOLUME_NORMALIZATION_TRACKS,
    DEFAULT_CROSSOVER_FREQUENCY,
    MULTI_CHANNEL_LAYOUTS,
    STEREO_SOURCES_ALL_SPEAKERS,
    STEREO_SOURCES_FRONT_SPEAKERS,
    STEREO_SOURCES_UPMIX,
    PlaybackQuality,
)
from music_assistant.controllers.players import config_changes
from music_assistant.models.player_protocol import PlayableFormat, PlayerProtocol
from tests.controllers.streams import multi_channel_rig
from tests.controllers.streams.multi_channel_rig import (
    LEVEL,
    RATE,
    add_demo_players,
    fetch_stream,
    load_files,
    wait_for_queue,
    write_tones,
)
from tests.helpers.test_dsp_bass_management import BASS_GAIN, low_passed, tone_level

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant_models.config_entries import ConfigValueType
    from music_assistant_models.player import PlayerMedia

    from music_assistant.controllers.streams.audio_processing import AudioOutputPlan
    from music_assistant.mass import MusicAssistant

PLAYER_ID = "demo_0"
WIDE_FORMATS = [PlayableFormat(ContentType.FLAC, (RATE,), (16, 24), channels=(2, 6, 8))]
# a stereo file with its bass on the left, and a 5.1 file with bass on its front left and its
# surround left: the tone of each channel
STEREO_TONES = (40, 500)
WIDE_TONES = (40, 500, 700, 900, 60, 1300)
LFE = 3


@pytest.fixture
async def wide_player(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> PlayerProtocol:
    """
    Return a player that plays 5.1 and 7.1 in FLAC on its own.

    :param mass: The booted server the player is of.
    :param monkeypatch: Gives the player its formats.
    """
    await add_demo_players(mass, 1)
    # the level of a file is the level of its stream
    mass.config.set_raw_core_config_value(
        "streams", CONF_VOLUME_NORMALIZATION_TRACKS, VolumeNormalizationMode.DISABLED
    )
    player = await wait_for_queue(mass, PLAYER_ID)
    player_type = type(player)
    monkeypatch.setattr(player_type, "playable_formats", property(lambda _self: WIDE_FORMATS))
    monkeypatch.setattr(player_type, "declares_supported_sample_rates", property(lambda _: True))
    player.supported_features.discard(PlayerFeature.SET_MEMBERS)
    mass.config.set_protocol_value(
        PLAYER_ID, CONF_PLAYBACK_QUALITY, PlaybackQuality.LOSSLESS_COMPRESSED
    )
    return player


async def _play(
    mass: MusicAssistant,
    player: PlayerProtocol,
    path: Path,
    tones: tuple[int, ...],
    route: str,
    channels: int,
) -> np.ndarray[Any, Any]:
    """
    Return the frames of the stream the player gets of a file with one tone per channel.

    :param mass: The booted server.
    :param player: The player that fetches the stream.
    :param path: Where the file is written.
    :param tones: The tone of each channel of the file.
    :param route: The route of the stream: single or flow.
    :param channels: The channel count of the stream.
    """
    mass.config.set_protocol_value(PLAYER_ID, CONF_OUTPUT_CHANNELS, MULTI_CHANNEL_LAYOUTS[channels])
    # in 24 bits, which the stream keeps: a stream in 16 bits is dithered, also where it is silent
    audio_format = write_tones(path, len(tones), 3, tones, bit_depth=24)
    (item,) = await load_files(mass, player, [(path, audio_format, 3)])
    pcm, pcm_format = await fetch_stream(mass, route, item, player, channels)
    assert pcm_format.content_type == ContentType.PCM_F32LE, pcm_format
    return np.frombuffer(pcm, "<f4").reshape(-1, channels)


@pytest.mark.parametrize("route", ["single", "flow"])
@pytest.mark.parametrize("channels", [6, 8])
async def test_a_stereo_file_plays_its_bass_on_the_lfe(
    mass: MusicAssistant, wide_player: PlayerProtocol, tmp_path: Path, channels: int, route: str
) -> None:
    """The bass of the front pair comes from the LFE channel and is taken off the pair."""
    mass.config.set_protocol_value(PLAYER_ID, CONF_BASS_MANAGEMENT, True)

    frames = await _play(mass, wide_player, tmp_path / "stereo.flac", STEREO_TONES, route, channels)

    assert tone_level(frames, "LFE", 40) == pytest.approx(
        LEVEL * BASS_GAIN * low_passed(40, 80), rel=0.01
    )
    assert tone_level(frames, "FL", 40) == pytest.approx(LEVEL * (1 - low_passed(40, 80)), rel=0.01)
    assert tone_level(frames, "FR", 500) == pytest.approx(LEVEL, rel=0.01)


@pytest.mark.parametrize("route", ["single", "flow"])
@pytest.mark.parametrize("bit_depth", [16, 24])
@pytest.mark.parametrize("channels", [6, 8])
async def test_loud_bass_of_an_integer_stream_plays_as_in_float(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    channels: int,
    bit_depth: int,
    route: str,
) -> None:
    """The bass of every speaker together, over full scale in integer samples, reaches the LFE."""
    for key, value in (
        (CONF_OUTPUT_CHANNELS, MULTI_CHANNEL_LAYOUTS[channels]),
        (CONF_BASS_MANAGEMENT, True),
    ):
        mass.config.set_protocol_value(PLAYER_ID, key, value)
    level = 0.87
    monkeypatch.setattr(multi_channel_rig, "LEVEL", level)
    # the same bass on every main speaker of the file, whose own LFE channel is silent
    tones = tuple(0 if channel == LFE else 80 for channel in range(channels))
    audio_format = write_tones(tmp_path / "bass.flac", channels, 3, tones, bit_depth=bit_depth)
    (item,) = await load_files(mass, wide_player, [(tmp_path / "bass.flac", audio_format, 3)])
    assert item.streamdetails is not None
    # as the server resolves it when it gets the stream details of a queue item
    item.streamdetails.volume_normalization_mode = mass.streams.audio._resolve_normalization_mode(
        item.streamdetails, item.queue_id
    )
    assert item.streamdetails.volume_normalization_mode == VolumeNormalizationMode.DISABLED
    plans: list[AudioOutputPlan] = []
    get_player_output_plan = mass.streams.audio.get_player_output_plan

    def _get_player_output_plan(*args: Any, **kwargs: Any) -> AudioOutputPlan:
        plans.append(get_player_output_plan(*args, **kwargs))
        return plans[-1]

    monkeypatch.setattr(mass.streams.audio, "get_player_output_plan", _get_player_output_plan)

    pcm, pcm_format = await fetch_stream(mass, route, item, wide_player, channels)

    assert {plan.input_format.bit_depth for plan in plans} == {bit_depth}
    assert pcm_format.content_type == ContentType.PCM_F32LE, pcm_format
    frames = np.frombuffer(pcm, "<f4").reshape(-1, channels)
    main_speakers = channels - 1
    assert tone_level(frames, "LFE", 80) == pytest.approx(
        level * main_speakers * BASS_GAIN * low_passed(80, 80), rel=0.002
    )
    assert tone_level(frames, "LFE", 240) < 1e-5


@pytest.mark.parametrize("route", ["single", "flow"])
@pytest.mark.parametrize(
    "stereo_sources",
    [STEREO_SOURCES_FRONT_SPEAKERS, STEREO_SOURCES_ALL_SPEAKERS, STEREO_SOURCES_UPMIX],
)
@pytest.mark.parametrize("source_channels", [1, 2])
@pytest.mark.parametrize("channels", [6, 8])
async def test_the_lfe_holds_the_same_bass_however_a_stereo_file_is_placed(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    channels: int,
    source_channels: int,
    stereo_sources: str,
    route: str,
) -> None:
    """The bass of a stereo or mono file is as loud on the LFE with every stereo upmix choice."""
    mass.config.set_protocol_value(PLAYER_ID, CONF_BASS_MANAGEMENT, True)
    mass.config.set_protocol_value(PLAYER_ID, CONF_STEREO_SOURCES, stereo_sources)
    # a deep tone, and one at the crossover frequency, where the LFE is 6 dB down
    crossover = DEFAULT_CROSSOVER_FREQUENCY
    tones = (40, crossover)[-source_channels:]

    frames = await _play(mass, wide_player, tmp_path / "file.flac", tones, route, channels)

    for tone in tones:
        # what the front pair alone gives: a mono file plays on both of its speakers
        front_pair = (3 - source_channels) * LEVEL * BASS_GAIN * low_passed(tone, crossover)
        difference = 20 * np.log10(tone_level(frames, "LFE", tone) / front_pair)
        assert abs(difference) < (0.05 if stereo_sources == STEREO_SOURCES_FRONT_SPEAKERS else 0.2)


@pytest.mark.parametrize("route", ["single", "flow"])
async def test_without_bass_management_the_bass_stays_on_its_speaker(
    mass: MusicAssistant, wide_player: PlayerProtocol, tmp_path: Path, route: str
) -> None:
    """A player that does not use the setting plays a stereo file with a silent LFE channel."""
    frames = await _play(mass, wide_player, tmp_path / "stereo.flac", STEREO_TONES, route, 6)

    assert not frames[:, LFE].any()
    assert tone_level(frames, "FL", 40) == pytest.approx(LEVEL, rel=0.01)


async def test_a_5_1_file_keeps_its_lfe_next_to_the_bass_of_its_speakers(
    mass: MusicAssistant, wide_player: PlayerProtocol, tmp_path: Path
) -> None:
    """The LFE of a 5.1 file plays at its level, with the bass of the other channels on top."""
    mass.config.set_protocol_value(PLAYER_ID, CONF_BASS_MANAGEMENT, True)
    mass.config.set_protocol_value(PLAYER_ID, CONF_CROSSOVER_FREQUENCY, 120)

    frames = await _play(mass, wide_player, tmp_path / "wide.flac", WIDE_TONES, "single", 6)

    assert tone_level(frames, "LFE", 900) == pytest.approx(LEVEL, rel=0.01)
    for frequency in (40, 60):
        assert tone_level(frames, "LFE", frequency) == pytest.approx(
            LEVEL * BASS_GAIN * low_passed(frequency, 120), rel=0.01
        )
    assert tone_level(frames, "SL", 60) == pytest.approx(
        LEVEL * (1 - low_passed(60, 120)), rel=0.01
    )


@pytest.mark.parametrize(
    ("key", "value"), [(CONF_BASS_MANAGEMENT, True), (CONF_CROSSOVER_FREQUENCY, 120)]
)
async def test_a_saved_change_restarts_the_queue_that_plays(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    value: ConfigValueType,
) -> None:
    """A change of the setting or its frequency stops the queue and plays it again, with it."""
    mass.config.set_protocol_value(PLAYER_ID, CONF_OUTPUT_CHANNELS, "5.1")
    if key != CONF_BASS_MANAGEMENT:
        mass.config.set_protocol_value(PLAYER_ID, CONF_BASS_MANAGEMENT, True)
    audio_format = write_tones(tmp_path / "stereo.flac", 2, 10)
    (item,) = await load_files(mass, wide_player, [(tmp_path / "stereo.flac", audio_format, 10)])
    monkeypatch.setattr(config_changes, "CONFIG_CHANGE_RESUME_DELAY", 0)
    plays: list[ConfigValueType] = []
    play_media = type(wide_player).play_media

    async def _play_media(protocol: PlayerProtocol, media: PlayerMedia) -> None:
        plays.append(mass.config.get_protocol_value(PLAYER_ID, key))
        await play_media(protocol, media)

    monkeypatch.setattr(type(wide_player), "play_media", _play_media)
    stops: list[str] = []
    stop = mass.player_queues.stop

    async def _stop(queue_id: str) -> None:
        stops.append(queue_id)
        await stop(queue_id)

    monkeypatch.setattr(mass.player_queues, "stop", _stop)
    await mass.player_queues.play_index(item.queue_id, 0)
    async with asyncio.timeout(10):
        while wide_player.playback_state != PlaybackState.PLAYING:
            await asyncio.sleep(0.02)
    assert wide_player.player is not None

    await mass.config.save_player_config(wide_player.player.player_id, {key: value})

    async with asyncio.timeout(10):
        while len(plays) < 2:
            await asyncio.sleep(0.02)
    assert stops == [item.queue_id]
    assert plays == [None, value]
