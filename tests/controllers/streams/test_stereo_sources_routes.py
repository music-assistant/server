"""Stereo files on a player that plays 5.1 or 7.1, through the stream routes of a booted server."""

from __future__ import annotations

import asyncio
import subprocess
from typing import TYPE_CHECKING

import numpy as np
import pytest
from music_assistant_models.enums import (
    ContentType,
    CrossfadeMode,
    MediaType,
    PlaybackState,
    PlayerFeature,
    VolumeNormalizationMode,
)
from music_assistant_models.media_items import AudioFormat, AudioSource

from music_assistant.constants import (
    CONF_CROSSFADE_DURATION,
    CONF_CROSSFADE_MODE,
    CONF_OUTPUT_CHANNELS,
    CONF_PLAYBACK_QUALITY,
    CONF_PLAYER_QUEUES,
    CONF_STEREO_SOURCES,
    CONF_VOLUME_NORMALIZATION_TRACKS,
    MULTI_CHANNEL_LAYOUTS,
    PlaybackQuality,
)
from music_assistant.controllers.players import config_changes
from music_assistant.helpers import ffmpeg as ffmpeg_helper
from music_assistant.models.player_protocol import PlayableFormat, PlayerProtocol
from tests.controllers.streams.multi_channel_rig import (
    LAYOUTS,
    LEVEL,
    OTHER_TONES,
    RATE,
    TONES,
    add_demo_players,
    assert_tones,
    channel_tones,
    fetch_stream,
    file_details,
    file_provider,
    in_place,
    load_files,
    played_in,
    wait_for_queue,
    write_tones,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from music_assistant_models.player import PlayerMedia

    from music_assistant.mass import MusicAssistant

PLAYER_ID = "demo_0"
WIDE_FORMATS = [
    PlayableFormat(ContentType.FLAC, (44100, RATE), (16, 24), channels=(2, 6, 8)),
    PlayableFormat(ContentType.MP3, (44100, RATE), (16,)),
]
LEFT, RIGHT = TONES[0], TONES[1]
# the speakers of each side of a layout, by channel index in FLAC order
SIDES = {6: ("L", "R", "", "", "L", "R"), 8: ("L", "R", "", "", "L", "R", "L", "R")}
CENTRE, LFE = 2, 3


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
    # it takes its next item ahead of time and plays gapless, so its item streams crossfade
    player.supported_features.update({PlayerFeature.ENQUEUE, PlayerFeature.GAPLESS_PLAYBACK})
    mass.config.set_protocol_value(
        PLAYER_ID, CONF_PLAYBACK_QUALITY, PlaybackQuality.LOSSLESS_COMPRESSED
    )
    return player


@pytest.fixture
def built_args(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Return the arguments of every FFmpeg process the test starts, as they are built."""
    built: list[list[str]] = []
    get_ffmpeg_args = ffmpeg_helper.get_ffmpeg_args

    def _record(*args: object, **kwargs: object) -> list[str]:
        built.append(result := get_ffmpeg_args(*args, **kwargs))  # type: ignore[arg-type]
        return result

    monkeypatch.setattr(ffmpeg_helper, "get_ffmpeg_args", _record)
    return built


def _buffer_reads(built: list[list[str]]) -> list[str]:
    """Return the filter graphs of the FFmpeg processes that read PCM from a pipe."""
    return [
        args[args.index("-af") + 1]
        for args in built
        if args[args.index("-i") + 1] == "-" and "-af" in args
    ]


def _play_in(mass: MusicAssistant, channels: int, stereo_sources: str | None) -> None:
    """Set the output channels of the player and how it plays stereo sources."""
    mass.config.set_protocol_value(PLAYER_ID, CONF_OUTPUT_CHANNELS, MULTI_CHANNEL_LAYOUTS[channels])
    if stereo_sources is not None:
        mass.config.set_protocol_value(PLAYER_ID, CONF_STEREO_SOURCES, stereo_sources)


def _on_every_speaker(channels: int, left: int, right: int) -> list[dict[int, float]]:
    """Return what `assert_tones` expects of each side on every speaker of that side."""
    tone = {"L": {left: LEVEL}, "R": {right: LEVEL}, "": {}}
    return [tone[side] for side in SIDES[channels]]


def _sine(tone: int, seconds: float) -> np.ndarray:
    """Return a tone at the level of the rig."""
    return LEVEL * np.sin(2 * np.pi * tone * np.arange(int(seconds * RATE)) / RATE)


def _write_flac(path: Path, frames: np.ndarray) -> AudioFormat:
    """
    Write float frames to a 24-bit FLAC file and return its format.

    :param path: The file to write.
    :param frames: The audio, one row per frame.
    """
    channels = frames.shape[1]
    subprocess.run(  # noqa: S603
        [
            *("ffmpeg", "-y", "-v", "error", "-f", "f32le", "-ar", str(RATE)),
            *("-channel_layout", LAYOUTS[channels], "-i", "-", "-c:a", "flac"),
            *("-sample_fmt", "s32", "-bits_per_raw_sample", "24", str(path)),
        ],
        input=frames.astype("<f4").tobytes(),
        check=True,
        capture_output=True,
    )
    return AudioFormat(
        content_type=ContentType.FLAC, sample_rate=RATE, bit_depth=24, channels=channels
    )


def _frames(pcm: bytes, pcm_format: AudioFormat) -> np.ndarray:
    """Return a float stream of the rig as an array of frames."""
    assert pcm_format.content_type == ContentType.PCM_F32LE, pcm_format
    return np.frombuffer(pcm, "<f4").reshape(-1, pcm_format.channels)


async def _until(condition: Callable[[], bool]) -> None:
    """Wait for a condition the server reaches in a task of its own."""
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("route", ["single", "flow"])
@pytest.mark.parametrize("source_channels", [1, 2])
@pytest.mark.parametrize("channels", [6, 8])
async def test_front_speakers_only_plays_on_the_front_pair(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    channels: int,
    source_channels: int,
    route: str,
) -> None:
    """The default places a stereo or mono file with the widening alone, nothing else."""
    _play_in(mass, channels, "front_speakers")
    audio_format = write_tones(tmp_path / "file.flac", source_channels, 2)
    (item,) = await load_files(mass, wide_player, [(tmp_path / "file.flac", audio_format, 2)])

    pcm, pcm_format = await fetch_stream(mass, route, item, wide_player, channels)

    assert_tones(pcm, pcm_format, played_in(source_channels, channels))
    # the read of the item from its buffer widens it, as without the setting
    widening = ffmpeg_helper._get_channel_conform_filter(source_channels, channels)
    assert widening in _buffer_reads(built_args)
    assert not any("surround=" in arg or "BL=FL" in arg for args in built_args for arg in args)


@pytest.mark.parametrize("route", ["single", "flow"])
@pytest.mark.parametrize("channels", [6, 8])
async def test_all_speakers_plays_each_side_on_every_speaker_of_that_side(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    channels: int,
    route: str,
) -> None:
    """Left on every left speaker and right on every right one, at the level of the file."""
    _play_in(mass, channels, "all_speakers")
    audio_format = write_tones(tmp_path / "stereo.flac", 2, 2)
    (item,) = await load_files(mass, wide_player, [(tmp_path / "stereo.flac", audio_format, 2)])

    pcm, pcm_format = await fetch_stream(mass, route, item, wide_player, channels)

    assert_tones(pcm, pcm_format, _on_every_speaker(channels, LEFT, RIGHT))
    # the read places the item in place of the widening, so its other filters run on stereo
    placement = ffmpeg_helper.get_ffmpeg_stereo_source_filter("all_speakers", 2, channels)
    assert placement in _buffer_reads(built_args)


async def test_the_placement_follows_the_volume_normalization(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gain of the item applies to the stereo audio, ahead of its placement."""
    _play_in(mass, 6, "all_speakers")
    audio = mass.streams.audio
    monkeypatch.setattr(
        audio, "_resolve_normalization_mode", lambda *_: VolumeNormalizationMode.FIXED_GAIN
    )
    monkeypatch.setattr(audio, "_fixed_normalization_gain", lambda _: -6.0)
    audio_format = write_tones(tmp_path / "stereo.flac", 2, 2)
    (item,) = await load_files(mass, wide_player, [(tmp_path / "stereo.flac", audio_format, 2)])

    pcm, pcm_format = await fetch_stream(mass, "single", item, wide_player, 6)

    gain = 10 ** (-6 / 20)
    expected = [
        {tone: level * gain for tone, level in tones.items()}
        for tones in _on_every_speaker(6, LEFT, RIGHT)
    ]
    assert_tones(pcm, pcm_format, expected)
    placement = ffmpeg_helper.get_ffmpeg_stereo_source_filter("all_speakers", 2, 6)
    assert f"volume=-6.0dB,{placement}" in _buffer_reads(built_args)


@pytest.mark.parametrize("channels", [6, 8])
async def test_the_upmix_spreads_a_stereo_file_over_the_speakers(
    mass: MusicAssistant, wide_player: PlayerProtocol, tmp_path: Path, channels: int
) -> None:
    """What both sides share reaches the centre, what they do not the surrounds, never the LFE."""
    _play_in(mass, channels, "upmix")
    shared, opposite = _sine(LEFT, 2), _sine(RIGHT, 2)
    audio_format = _write_flac(
        tmp_path / "stereo.flac", np.stack([shared + opposite, shared - opposite], axis=1)
    )
    (item,) = await load_files(mass, wide_player, [(tmp_path / "stereo.flac", audio_format, 2)])

    pcm, pcm_format = await fetch_stream(mass, "single", item, wide_player, channels)

    tones = channel_tones(pcm, pcm_format)
    assert tones[CENTRE].get(LEFT, 0) > LEVEL / 4, tones
    for channel in range(4, channels):
        assert tones[channel].get(RIGHT, 0) > LEVEL / 8, (channel, tones)
    assert not tones[LFE], tones
    # the item keeps its length to the frame
    assert len(_frames(pcm, pcm_format)) == 2 * RATE


async def test_a_raised_and_limited_item_keeps_its_length_and_timing_in_the_upmix(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A positive gain and its limiter run ahead of the upmix, which keeps every frame in place."""
    _play_in(mass, 6, "upmix")
    audio = mass.streams.audio
    monkeypatch.setattr(
        audio, "_resolve_normalization_mode", lambda *_: VolumeNormalizationMode.FIXED_GAIN
    )
    monkeypatch.setattr(audio, "_fixed_normalization_gain", lambda _: 6.0)
    source = np.stack([_sine(LEFT, 2), _sine(RIGHT, 2)], axis=1)
    source[RATE] = 0.4
    audio_format = _write_flac(tmp_path / "stereo.flac", source)
    (item,) = await load_files(mass, wide_player, [(tmp_path / "stereo.flac", audio_format, 2)])

    pcm, pcm_format = await fetch_stream(mass, "single", item, wide_player, 6)

    frames = _frames(pcm, pcm_format)
    assert len(frames) == 2 * RATE
    # the impulse both sides share lands on the centre, at its own frame
    assert np.abs(frames[:, CENTRE]).argmax() == RATE
    placement = ffmpeg_helper.get_ffmpeg_stereo_source_filter("upmix", 2, 6)
    assert any(
        graph.startswith("volume=6.0dB,alimiter=") and graph.endswith(f",{placement}")
        for graph in _buffer_reads(built_args)
    ), _buffer_reads(built_args)


@pytest.mark.parametrize("stereo_sources", ["all_speakers", "upmix"])
@pytest.mark.parametrize("channels", [6, 8])
async def test_a_surround_file_is_never_placed(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    channels: int,
    stereo_sources: str,
) -> None:
    """A file with channels of its own plays them, whatever the setting says of stereo."""
    _play_in(mass, channels, stereo_sources)
    for source_channels in (4, 6):
        path = tmp_path / f"{source_channels}.flac"
        audio_format = write_tones(path, source_channels, 2)
        (item,) = await load_files(mass, wide_player, [(path, audio_format, 2)])

        pcm, pcm_format = await fetch_stream(mass, "single", item, wide_player, channels)

        assert_tones(pcm, pcm_format, played_in(source_channels, channels))


@pytest.mark.parametrize("channels", [6, 8])
async def test_a_crossfade_from_a_stereo_file_to_a_surround_file_keeps_the_layout(
    mass: MusicAssistant, wide_player: PlayerProtocol, tmp_path: Path, channels: int
) -> None:
    """The placed stereo file mixes into the surround file channel by channel."""
    _play_in(mass, channels, "all_speakers")
    mass.config.set_raw_core_config_value(CONF_PLAYER_QUEUES, CONF_CROSSFADE_DURATION, 3)
    mass.config.set_raw_core_config_value(
        CONF_PLAYER_QUEUES, CONF_CROSSFADE_MODE, CrossfadeMode.STANDARD_CROSSFADE
    )
    first = write_tones(tmp_path / "stereo.flac", 2, 10)
    second = write_tones(tmp_path / "wide.flac", channels, 10, OTHER_TONES)
    items = await load_files(
        mass,
        wide_player,
        [(tmp_path / "stereo.flac", first, 10), (tmp_path / "wide.flac", second, 10)],
    )
    mass.player_queues.set_crossfade(items[0].queue_id, True)
    preparation = mass.player_queues.prepare_next_audio_buffer(
        items[0].queue_id, items[0].queue_item_id
    )
    assert preparation is not None
    await preparation

    pcm, pcm_format = await fetch_stream(mass, "flow", items[0], wide_player, channels)

    assert pcm_format.channels == channels
    assert_tones(pcm, pcm_format, _on_every_speaker(channels, LEFT, RIGHT))
    placed = _on_every_speaker(channels, LEFT, RIGHT)
    mixed = channel_tones(pcm, pcm_format, start=8.25)
    assert [sorted(tones) for tones in mixed] == [
        sorted({*placed[channel], OTHER_TONES[channel]}) for channel in range(channels)
    ]
    assert_tones(pcm, pcm_format, in_place(channels, OTHER_TONES), start=11)


@pytest.mark.parametrize("channels", [6, 8])
async def test_a_crossfade_out_of_an_upmixed_file_keeps_its_timing(
    mass: MusicAssistant, wide_player: PlayerProtocol, tmp_path: Path, channels: int
) -> None:
    """The upmixed file fades out at its own frames, and the flow keeps its length."""
    _play_in(mass, channels, "upmix")
    mass.config.set_raw_core_config_value(CONF_PLAYER_QUEUES, CONF_CROSSFADE_DURATION, 3)
    mass.config.set_raw_core_config_value(
        CONF_PLAYER_QUEUES, CONF_CROSSFADE_MODE, CrossfadeMode.STANDARD_CROSSFADE
    )
    outgoing = np.stack([_sine(LEFT, 10), _sine(RIGHT, 10)], axis=1)
    # in the crossfade, half a second before the end: the fade takes the last frames to silence
    marker = 10 * RATE - RATE // 2
    outgoing[marker] = 0.9
    incoming = np.stack([_sine(OTHER_TONES[channel], 10) for channel in range(channels)], axis=1)
    # the centre of the next file stays silent, so it carries the marker alone
    incoming[:, CENTRE] = 0
    items = await load_files(
        mass,
        wide_player,
        [
            (tmp_path / "stereo.flac", _write_flac(tmp_path / "stereo.flac", outgoing), 10),
            (tmp_path / "wide.flac", _write_flac(tmp_path / "wide.flac", incoming), 10),
        ],
    )
    mass.player_queues.set_crossfade(items[0].queue_id, True)
    preparation = mass.player_queues.prepare_next_audio_buffer(
        items[0].queue_id, items[0].queue_item_id
    )
    assert preparation is not None
    await preparation

    pcm, pcm_format = await fetch_stream(mass, "flow", items[0], wide_player, channels)

    frames = _frames(pcm, pcm_format)
    assert len(frames) == 17 * RATE
    assert np.abs(frames[:, CENTRE]).argmax() == marker
    # the upmix leaves the LFE silent up to where the next file comes in
    assert not frames[: 7 * RATE, LFE].any()


async def test_a_saved_change_restarts_the_queue_that_plays(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new choice saved while the queue plays stops it and plays it again, with that choice."""
    _play_in(mass, 6, "front_speakers")
    audio_format = write_tones(tmp_path / "stereo.flac", 2, 10)
    (item,) = await load_files(mass, wide_player, [(tmp_path / "stereo.flac", audio_format, 10)])
    monkeypatch.setattr(config_changes, "CONFIG_CHANGE_RESUME_DELAY", 0)
    plays: list[str] = []
    play_media = type(wide_player).play_media

    async def _play_media(protocol: PlayerProtocol, media: PlayerMedia) -> None:
        plays.append(mass.streams.audio.get_stereo_sources(protocol))
        await play_media(protocol, media)

    monkeypatch.setattr(type(wide_player), "play_media", _play_media)
    stops: list[str] = []
    stop = mass.player_queues.stop

    async def _stop(queue_id: str) -> None:
        stops.append(queue_id)
        await stop(queue_id)

    monkeypatch.setattr(mass.player_queues, "stop", _stop)
    await mass.player_queues.play_index(item.queue_id, 0)
    await _until(lambda: wide_player.playback_state == PlaybackState.PLAYING)
    assert wide_player.player is not None

    await mass.config.save_player_config(
        wide_player.player.player_id, {CONF_STEREO_SOURCES: "upmix"}
    )

    await _until(lambda: len(plays) == 2)
    assert stops == [item.queue_id]
    assert plays == ["front_speakers", "upmix"]


@pytest.mark.parametrize("stereo_sources", ["front_speakers", "all_speakers"])
async def test_a_live_source_follows_the_setting_of_the_player_it_plays_on(
    mass: MusicAssistant, wide_player: PlayerProtocol, tmp_path: Path, stereo_sources: str
) -> None:
    """A stereo live source is placed where it is widened, on the player of its session."""
    _play_in(mass, 6, stereo_sources)
    provider = file_provider(mass)
    details = file_details(
        tmp_path / "live.flac", write_tones(tmp_path / "live.flac", 2, 2), provider
    )
    details.media_type = MediaType.AUDIO_SOURCE
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=RATE, bit_depth=32, channels=6
    )
    assert wide_player.player is not None
    sessions = mass.players.audio_sources
    source = AudioSource(
        item_id="line_in", provider=provider, name="Line in", provider_mappings=set()
    )
    session = sessions.start(wide_player.player.player_id, source, provider)
    assert sessions.claim(session, session.playback_session_id, "stream-1")

    pcm = b"".join(
        [
            chunk
            async for chunk in mass.streams.audio.get_audio_source_stream(
                details, pcm_format, source_session=session, stream_session_id="stream-1"
            )
        ]
    )

    expected = (
        played_in(2, 6) if stereo_sources == "front_speakers" else _on_every_speaker(6, LEFT, RIGHT)
    )
    assert_tones(pcm, pcm_format, expected)
