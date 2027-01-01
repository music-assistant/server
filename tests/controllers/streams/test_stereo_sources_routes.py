"""Stereo files on a player that plays 5.1 or 7.1, through the stream routes of a booted server."""

from __future__ import annotations

import asyncio
import subprocess
from contextlib import aclosing
from typing import TYPE_CHECKING, Any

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
from music_assistant_models.media_items import Album, AudioFormat, AudioSource, ItemMapping
from music_assistant_models.queue_item import QueueItemOrigin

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
from music_assistant.controllers.streams import audio as audio_module
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.constants import (
    CONF_BUFFER_SIZE,
    STREAM_HEAD_START,
    BufferSize,
    PacingProfile,
)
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
from tests.helpers.test_stereo_source_filter import _place

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable
    from pathlib import Path

    from music_assistant_models.player import PlayerMedia
    from music_assistant_models.queue_item import QueueItem
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.controllers.streams.audio_processing import AudioOutputPlan
    from music_assistant.helpers.dsp import ComplexFilter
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
# where the placement splits a file: below it a file stays on the front pair
SPLIT = 250
# how far a file that plays on in another read may lie from the file placed in one go: -80 dBFS
JOINED = 1e-4
# the upmix looks half a window ahead, so it places the last window of a file that ends
# without the file that follows: how far that window may lie from the files placed in one go
UPMIX_WINDOW, UPMIX_FILE_END = 4096, 0.01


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


@pytest.fixture
def stream_log(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """
    Return what happens to the streams of queue items, as it happens.

    Each entry names an event and a file: "read" for a stream of the item that is opened,
    "started" and "streamed" for the start and the end of a play that is reported.
    """
    log: list[tuple[str, str]] = []
    audio = mass.streams.audio
    get_queue_item_stream = audio.get_queue_item_stream
    started, streamed = audio._notify_provider_stream_started, audio._notify_provider_streamed

    def _read(queue_item: QueueItem, *args: Any, **kwargs: Any) -> Any:
        log.append(("read", queue_item.queue_item_id))
        return get_queue_item_stream(queue_item, *args, **kwargs)

    def _started(streamdetails: StreamDetails, *args: Any, **kwargs: Any) -> bool:
        log.append(("started", streamdetails.item_id))
        return started(streamdetails, *args, **kwargs)

    def _streamed(streamdetails: StreamDetails, *args: Any, **kwargs: Any) -> None:
        log.append(("streamed", streamdetails.item_id))
        streamed(streamdetails, *args, **kwargs)

    monkeypatch.setattr(audio, "get_queue_item_stream", _read)
    monkeypatch.setattr(audio, "_notify_provider_stream_started", _started)
    monkeypatch.setattr(audio, "_notify_provider_streamed", _streamed)
    return log


def _buffer_reads(built: list[list[str]]) -> list[str]:
    """Return the filter graphs of the FFmpeg processes that read PCM from a pipe."""
    return [
        args[args.index(option) + 1]
        for args in built
        for option in ("-af", "-filter_complex")
        if args[args.index("-i") + 1] == "-" and option in args
    ]


def _opened_files(built: list[list[str]]) -> list[str]:
    """Return the name of the file each FFmpeg process opened, one entry for each time."""
    opened = [args[args.index("-i") + 1] for args in built]
    return sorted(path.rpartition("/")[2] for path in opened if path != "-")


def _placed(placement: ComplexFilter | None, source: str, output: str) -> str:
    """
    Return a placement as it stands in a filter graph.

    :param placement: The placement.
    :param source: The label of the audio it reads.
    :param output: The label of the audio it gives.
    """
    assert placement is not None
    return placement.body.replace("{in}", source).replace("{out}", output)


def _play_in(mass: MusicAssistant, channels: int, stereo_sources: str | None) -> None:
    """Set the output channels of the player and how it plays stereo sources."""
    mass.config.set_protocol_value(PLAYER_ID, CONF_OUTPUT_CHANNELS, MULTI_CHANNEL_LAYOUTS[channels])
    if stereo_sources is not None:
        mass.config.set_protocol_value(PLAYER_ID, CONF_STEREO_SOURCES, stereo_sources)


def _on_every_speaker(channels: int, left: int, right: int) -> list[dict[int, float]]:
    """
    Return what `assert_tones` expects of each side on every speaker of that side.

    The share of a tone below the split plays on the front speaker of its side at its own
    level. The rest plays on every speaker of the side, at the level that makes them
    together as loud as the front speaker alone.
    """
    tones = {"L": left, "R": right}
    share = SIDES[channels].count("L") ** -0.5
    expected: list[dict[int, float]] = []
    for speaker, side in enumerate(SIDES[channels]):
        if not side:
            expected.append({})
            continue
        low = 1 / (1 + (tones[side] / SPLIT) ** 4)
        front = low if speaker < 2 else 0
        expected.append({tones[side]: LEVEL * (front + share * (1 - low))})
    return expected


def _sine(tone: int, seconds: float) -> np.ndarray:
    """Return a tone at the level of the rig."""
    return LEVEL * np.sin(2 * np.pi * tone * np.arange(int(seconds * RATE)) / RATE)


def _bass(seconds: float) -> np.ndarray:
    """Return stereo music whose bass plays on at full level wherever it is cut."""
    time = np.arange(int(seconds * RATE)) / RATE
    return np.stack(
        [
            np.sum(
                [
                    level * np.sin(2 * np.pi * tone * time + side * phase)
                    for tone, level, phase in ((110, 0.3, 0.7), (220, 0.06, 0.3), (330, 0.03, 1.1))
                ],
                axis=0,
            )
            for side in (0, 1)
        ],
        axis=1,
    )


def _write_flac(
    path: Path, frames: np.ndarray, bit_depth: int = 24, rate: int = RATE
) -> AudioFormat:
    """
    Write float frames to a FLAC file and return its format.

    :param path: The file to write.
    :param frames: The audio, one row per frame.
    :param bit_depth: The bit depth of the file: 16 or 24.
    :param rate: The sample rate of the frames.
    """
    channels = frames.shape[1]
    sample_format = (
        ("-sample_fmt", "s16")
        if bit_depth == 16
        else ("-sample_fmt", "s32", "-bits_per_raw_sample", "24")
    )
    subprocess.run(  # noqa: S603
        [
            *("ffmpeg", "-y", "-v", "error", "-f", "f32le", "-ar", str(rate)),
            *("-channel_layout", LAYOUTS[channels], "-i", "-", "-c:a", "flac"),
            *sample_format,
            str(path),
        ],
        input=frames.astype("<f4").tobytes(),
        check=True,
        capture_output=True,
    )
    return AudioFormat(
        content_type=ContentType.FLAC, sample_rate=rate, bit_depth=bit_depth, channels=channels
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
    assert not any("-filter_complex" in args for args in built_args)
    assert not any("surround=" in arg or "asplit" in arg for args in built_args for arg in args)


@pytest.mark.parametrize("route", ["single", "flow"])
@pytest.mark.parametrize("source_channels", [1, 2])
@pytest.mark.parametrize("channels", [6, 8])
async def test_all_speakers_plays_each_side_on_every_speaker_of_that_side(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    channels: int,
    source_channels: int,
    route: str,
) -> None:
    """Left on every left speaker and right on every right one, as loud together as the file."""
    _play_in(mass, channels, "all_speakers")
    audio_format = write_tones(tmp_path / "file.flac", source_channels, 2)
    (item,) = await load_files(mass, wide_player, [(tmp_path / "file.flac", audio_format, 2)])

    pcm, pcm_format = await fetch_stream(mass, route, item, wide_player, channels)

    right = RIGHT if source_channels == 2 else LEFT
    assert_tones(pcm, pcm_format, _on_every_speaker(channels, LEFT, right))
    # the read places the item in place of the widening, so its other filters run on stereo
    placement = ffmpeg_helper.get_ffmpeg_stereo_source_filter(
        "all_speakers", source_channels, channels
    )
    placed = _placed(placement, "0:a", "dsp1")
    assert any(graph.startswith(placed) for graph in _buffer_reads(built_args))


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
    placed = _placed(placement, "dsp1", "dsp2")
    assert any(
        graph.startswith(f"[0:a]volume=-6.0dB[dsp1];{placed}")
        for graph in _buffer_reads(built_args)
    ), _buffer_reads(built_args)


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
        graph.startswith("[0:a]volume=6.0dB,alimiter=")
        and f"[dsp1];{_placed(placement, 'dsp1', 'dsp2')}" in graph
        for graph in _buffer_reads(built_args)
    ), _buffer_reads(built_args)


@pytest.mark.parametrize("route", ["single", "flow"])
@pytest.mark.parametrize("bit_depth", [16, 24])
@pytest.mark.parametrize("stereo_sources", ["all_speakers", "upmix"])
async def test_a_file_in_integer_samples_is_placed_as_in_float(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stereo_sources: str,
    bit_depth: int,
    route: str,
) -> None:
    """A stream that stays in the integers of its file places the file without clipping a part."""
    _play_in(mass, 6, stereo_sources)
    # the part above the split of a square wave at 0.55 reaches 1.1 where the wave turns
    full_scale = 2 ** (bit_depth - 1)
    wave = np.round(0.55 * full_scale * np.sign(_sine(50, 3) + 1e-9)) / full_scale
    source = np.stack([wave, wave], axis=1)
    audio_format = _write_flac(tmp_path / "square.flac", source, bit_depth)
    (item,) = await load_files(mass, wide_player, [(tmp_path / "square.flac", audio_format, 3)])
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

    pcm, pcm_format = await fetch_stream(mass, route, item, wide_player, 6)

    assert {plan.input_format.bit_depth for plan in plans} == {bit_depth}
    np.testing.assert_allclose(
        _frames(pcm, pcm_format), _place(stereo_sources, source, 6), atol=1.5 / full_scale
    )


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


def _crossfade(mass: MusicAssistant, seconds: int) -> None:
    """Let the queues crossfade over a number of seconds."""
    mass.config.set_raw_core_config_value(CONF_PLAYER_QUEUES, CONF_CROSSFADE_DURATION, seconds)
    mass.config.set_raw_core_config_value(
        CONF_PLAYER_QUEUES, CONF_CROSSFADE_MODE, CrossfadeMode.STANDARD_CROSSFADE
    )


async def _load_cut(
    mass: MusicAssistant,
    player: PlayerProtocol,
    tmp_path: Path,
    whole: np.ndarray,
    cuts: list[int],
) -> list[QueueItem]:
    """
    Put audio on the queue of a player as files that follow each other.

    :param mass: The booted server.
    :param player: The player the files play on.
    :param tmp_path: Where the files are written.
    :param whole: The audio.
    :param cuts: The frames where a file ends and the next one starts.
    """
    files = []
    for index, (start, end) in enumerate(zip([0, *cuts], [*cuts, len(whole)], strict=True)):
        path = tmp_path / f"{index}.flac"
        files.append((path, _write_flac(path, whole[start:end]), (end - start) / RATE))
    return await load_files(mass, player, files)


def _assert_joined(
    stereo_sources: str,
    frames: np.ndarray,
    want: np.ndarray,
    join: int,
    upmix_file_end: float = UPMIX_FILE_END,
) -> None:
    """
    Assert that files played back to back are the files placed in one go.

    :param stereo_sources: The stereo sources choice.
    :param frames: The stream.
    :param want: The files placed in one go.
    :param join: The frame where the second file starts.
    :param upmix_file_end: How far the last window of the first file may lie from it in
        the upmix.
    """
    assert len(frames) == len(want)
    file_end = slice(join - UPMIX_WINDOW, join)
    np.testing.assert_allclose(frames[: file_end.start], want[: file_end.start], atol=JOINED)
    np.testing.assert_allclose(
        frames[file_end],
        want[file_end],
        atol=upmix_file_end if stereo_sources == "upmix" else JOINED,
    )
    np.testing.assert_allclose(frames[join:], want[join:], atol=JOINED)


@pytest.mark.parametrize("stereo_sources", ["front_speakers", "all_speakers", "upmix"])
async def test_two_files_back_to_back_play_as_one_in_the_continuous_stream(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    stereo_sources: str,
) -> None:
    """The second file starts on the end of the first: no click where music plays on."""
    _play_in(mass, 6, stereo_sources)
    whole = _bass(6)
    items = await _load_cut(mass, wide_player, tmp_path, whole, [3 * RATE])

    pcm, pcm_format = await fetch_stream(mass, "flow", items[0], wide_player, 6)

    _assert_joined(
        stereo_sources, _frames(pcm, pcm_format), _place(stereo_sources, whole, 6), 3 * RATE
    )
    if stereo_sources == "front_speakers":
        # nothing is placed, so no read starts ahead of its file
        assert _buffer_reads(built_args) == [ffmpeg_helper._get_channel_conform_filter(2, 6)] * 2


@pytest.mark.parametrize("stereo_sources", ["all_speakers", "upmix"])
async def test_the_tracks_of_an_album_play_as_one_in_a_queue_that_crossfades(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    stream_log: list[tuple[str, str]],
    stereo_sources: str,
) -> None:
    """A track that follows its album without a fade starts on the end of the track before."""
    _play_in(mass, 6, stereo_sources)
    _crossfade(mass, 3)
    whole = _bass(16)
    items = await _load_cut(mass, wide_player, tmp_path, whole, [8 * RATE])
    album = Album(item_id="1", provider="library", name="Album", provider_mappings=set())
    for item in items:
        item.origin = QueueItemOrigin(container=ItemMapping.from_item(album))
    mass.player_queues.set_crossfade(items[0].queue_id, True)
    preparation = mass.player_queues.prepare_next_audio_buffer(
        items[0].queue_id, items[0].queue_item_id
    )
    assert preparation is not None
    await preparation

    pcm, pcm_format = await fetch_stream(mass, "flow", items[0], wide_player, 6)

    _assert_joined(
        stereo_sources, _frames(pcm, pcm_format), _place(stereo_sources, whole, 6), 8 * RATE
    )
    # each file is still decoded once
    assert _opened_files(built_args) == ["0.flac", "1.flac"]
    # the track was read ahead for its fade and read again, and its play is reported once
    assert [stream_log.count((event, "1.flac")) for event in ("read", "started", "streamed")] == [
        2,
        1,
        1,
    ]


@pytest.mark.parametrize(("next_track", "reads"), [("in a full buffer", 2), ("not seekable", 1)])
async def test_a_track_of_an_album_starts_on_the_end_before_it_whatever_its_buffer_keeps(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    stream_log: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    next_track: str,
    reads: int,
) -> None:
    """
    The read ahead for a fade that does not play leaves the start of the track in its buffer.

    A full buffer of a minute keeps the 12 seconds behind its reader. One that is not seekable
    hands out each second once, so its track is not read ahead.
    """
    _play_in(mass, 6, "all_speakers")
    _crossfade(mass, 3)
    seconds = (8, 8)
    if next_track == "in a full buffer":
        mass.config.set_raw_core_config_value("streams", CONF_BUFFER_SIZE, BufferSize.MINIMAL)
        _crossfade(mass, 15)
        seconds = (20, 64)
        # the test does not wait for a minute of audio at the pace of a player
        monkeypatch.setitem(STREAM_HEAD_START, PacingProfile.BUFFERED, sum(seconds))
    whole = _bass(sum(seconds))
    items = await _load_cut(mass, wide_player, tmp_path, whole, [seconds[0] * RATE])
    album = Album(item_id="1", provider="library", name="Album", provider_mappings=set())
    for item in items:
        item.origin = QueueItemOrigin(container=ItemMapping.from_item(album))
    assert items[1].streamdetails is not None
    if next_track == "not seekable":
        items[1].streamdetails.allow_seek = False
    mass.player_queues.set_crossfade(items[0].queue_id, True)
    preparation = mass.player_queues.prepare_next_audio_buffer(
        items[0].queue_id, items[0].queue_item_id
    )
    assert preparation is not None
    await preparation
    if next_track == "in a full buffer":
        audio = mass.streams.audio
        get_queue_item_stream = audio.get_queue_item_stream
        next_buffer = items[1].streamdetails.buffer
        assert isinstance(next_buffer, AudioBuffer)

        async def _at_the_pace_of_a_player(
            queue_item: QueueItem, *args: Any, **kwargs: Any
        ) -> AsyncGenerator[bytes]:
            async with aclosing(get_queue_item_stream(queue_item, *args, **kwargs)) as stream:
                async for chunk in stream:
                    yield chunk
            if queue_item is items[0]:
                # the buffer is full, and the read ahead has long had its seconds
                await _until(lambda: next_buffer.filled_up.is_set())
                await _until(lambda: next_buffer._read_position >= 11)

        monkeypatch.setattr(audio, "get_queue_item_stream", _at_the_pace_of_a_player)

    pcm, pcm_format = await fetch_stream(mass, "flow", items[0], wide_player, 6)

    _assert_joined(
        "all_speakers",
        _frames(pcm, pcm_format),
        _place("all_speakers", whole, 6),
        seconds[0] * RATE,
    )
    assert _opened_files(built_args) == ["0.flac", "1.flac"]
    assert [stream_log.count((event, "1.flac")) for event in ("read", "started", "streamed")] == [
        reads,
        1,
        1,
    ]


async def test_a_track_in_surround_that_was_read_ahead_stays_as_it_is(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    stream_log: list[tuple[str, str]],
) -> None:
    """A track in 5.1 is not placed, so it starts on nothing and is not read again."""
    _play_in(mass, 6, "all_speakers")
    _crossfade(mass, 3)
    files: list[tuple[Path, AudioFormat, float]] = [
        (tmp_path / "0.flac", _write_flac(tmp_path / "0.flac", _bass(8)), 8),
        (tmp_path / "1.flac", write_tones(tmp_path / "1.flac", 6, 8), 8),
    ]
    items = await load_files(mass, wide_player, files)
    album = Album(item_id="1", provider="library", name="Album", provider_mappings=set())
    for item in items:
        item.origin = QueueItemOrigin(container=ItemMapping.from_item(album))
    mass.player_queues.set_crossfade(items[0].queue_id, True)
    preparation = mass.player_queues.prepare_next_audio_buffer(
        items[0].queue_id, items[0].queue_item_id
    )
    assert preparation is not None
    await preparation

    pcm, pcm_format = await fetch_stream(mass, "flow", items[0], wide_player, 6)

    assert len(pcm) == 16 * pcm_format.pcm_sample_size
    assert _opened_files(built_args) == ["0.flac", "1.flac"]
    # the read that was started ahead is the one that plays, and its play is reported once
    assert [stream_log.count((event, "1.flac")) for event in ("read", "started", "streamed")] == [
        1,
        1,
        1,
    ]
    placed = [graph for graph in _buffer_reads(built_args) if "asplit" in graph]
    assert len(placed) == 1
    assert not any("atrim" in graph for graph in placed)


@pytest.mark.parametrize("gain_by", ["filter", "gain stage"])
@pytest.mark.parametrize("stereo_sources", ["all_speakers", "upmix"])
async def test_a_file_starts_on_the_end_before_it_at_the_gain_that_end_played_at(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    stereo_sources: str,
    gain_by: str,
) -> None:
    """Two files at gains of their own play as their gained audio placed in one go."""
    _play_in(mass, 6, stereo_sources)
    whole, gains = _bass(6), {"0.flac": -6.6, "1.flac": -0.3}
    items = await _load_cut(mass, wide_player, tmp_path, whole, [3 * RATE])
    audio = mass.streams.audio
    if gain_by == "filter":
        mode = VolumeNormalizationMode.FIXED_GAIN
        monkeypatch.setattr(
            audio, "_fixed_normalization_gain", lambda details: gains[details.item_id]
        )
    else:
        mode = VolumeNormalizationMode.DYNAMIC
        for item in items:
            assert item.streamdetails is not None
            audio.item_gains.get_or_create(item.streamdetails, gains[item.queue_item_id])
    monkeypatch.setattr(audio, "_resolve_normalization_mode", lambda *_: mode)

    pcm, pcm_format = await fetch_stream(mass, "flow", items[0], wide_player, 6)

    gained = whole.copy()
    gained[: 3 * RATE] *= 10 ** (gains["0.flac"] / 20)
    gained[3 * RATE :] *= 10 ** (gains["1.flac"] / 20)
    _assert_joined(
        stereo_sources,
        _frames(pcm, pcm_format),
        _place(stereo_sources, gained, 6),
        3 * RATE,
        # the file that follows, which the upmix of the first file does not see, is louder
        upmix_file_end=2 * UPMIX_FILE_END,
    )
    placed = [graph for graph in _buffer_reads(built_args) if "asplit" in graph]
    assert [
        f"volume={gain}dB" in graph for gain, graph in zip(gains.values(), placed, strict=True)
    ] == [gain_by == "filter"] * 2
    # a gain stage has gained the end it leaves, a filter has not
    assert ["afade=" in graph for graph in placed] == [False, gain_by == "filter"]


@pytest.mark.parametrize("stereo_sources", ["all_speakers", "upmix"])
async def test_a_third_file_starts_where_the_filters_of_the_files_before_it_did(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stereo_sources: str,
) -> None:
    """Three files at gains of their own: the third is placed as the files in one go too."""
    _play_in(mass, 6, stereo_sources)
    whole, gains = _bass(9), {"0.flac": -6.6, "1.flac": -0.3, "2.flac": -3.0}
    cuts = [3 * RATE, 6 * RATE]
    # the first file does not end on a window of the upmix
    assert cuts[0] % 2048
    items = await _load_cut(mass, wide_player, tmp_path, whole, cuts)
    audio = mass.streams.audio
    monkeypatch.setattr(audio, "_fixed_normalization_gain", lambda details: gains[details.item_id])
    monkeypatch.setattr(
        audio, "_resolve_normalization_mode", lambda *_: VolumeNormalizationMode.FIXED_GAIN
    )

    pcm, pcm_format = await fetch_stream(mass, "flow", items[0], wide_player, 6)

    gained = whole.copy()
    for start, end, gain in zip([0, *cuts], [*cuts, len(whole)], gains.values(), strict=True):
        gained[start:end] *= 10 ** (gain / 20)
    frames, want = _frames(pcm, pcm_format), _place(stereo_sources, gained, 6)
    assert len(frames) == len(want)
    np.testing.assert_allclose(frames[cuts[1] :], want[cuts[1] :], atol=JOINED)


@pytest.mark.parametrize("stereo_sources", ["all_speakers", "upmix"])
async def test_the_track_after_a_resume_with_a_fade_in_starts_on_its_end(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    stereo_sources: str,
) -> None:
    """A track that resumes with a fade-in starts on nothing, and leaves its end to the next."""
    _play_in(mass, 6, stereo_sources)
    whole = _bass(12)
    items = await _load_cut(mass, wide_player, tmp_path, whole, [8 * RATE])
    assert items[0].streamdetails is not None
    items[0].streamdetails.seek_position = 2
    items[0].streamdetails.fade_in = True

    pcm, pcm_format = await fetch_stream(mass, "flow", items[0], wide_player, 6)

    frames, want = _frames(pcm, pcm_format), _place(stereo_sources, whole[2 * RATE :], 6)
    # from where the fade-in of 3 seconds is over, and the filters have forgotten it
    faded = 3 * RATE + RATE // 10
    assert np.abs(frames[: RATE // 10]).max() < 0.1 * np.abs(want[: RATE // 10]).max()
    _assert_joined(stereo_sources, frames[faded:], want[faded:], 6 * RATE - faded)
    placed = [graph for graph in _buffer_reads(built_args) if "asplit" in graph]
    assert ["afade" in graph for graph in placed] == [True, False]
    # the upmix cuts its own delay in every read
    cuts = [graph.count("atrim=") - (stereo_sources == "upmix") for graph in placed]
    assert cuts == [0, 1]


@pytest.mark.parametrize("stereo_sources", ["all_speakers", "upmix"])
async def test_the_track_after_one_at_another_speed_starts_on_its_end(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    stereo_sources: str,
) -> None:
    """A track at another speed starts on nothing, and leaves its end to the next."""
    _play_in(mass, 6, stereo_sources)
    items = await _load_cut(mass, wide_player, tmp_path, _bass(8), [4 * RATE])
    items[0].extra_attributes["playback_speed"] = 1.25

    pcm, pcm_format = await fetch_stream(mass, "flow", items[0], wide_player, 6)

    # the bass plays on through the join, which a track that starts on nothing steps into
    steps = np.abs(np.diff(_frames(pcm, pcm_format), axis=0))
    assert steps.max() < 0.05
    placed = [graph for graph in _buffer_reads(built_args) if "asplit" in graph]
    assert ["atempo" in graph for graph in placed] == [True, False]
    cuts = [graph.count("atrim=") - (stereo_sources == "upmix") for graph in placed]
    assert cuts == [0, 1]


@pytest.mark.parametrize("short_files", [(1000, 0), (1000, 1500, 500)])
@pytest.mark.parametrize("stereo_sources", ["all_speakers", "upmix"])
async def test_short_and_empty_files_sit_between_two_files_unheard(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    stereo_sources: str,
    short_files: tuple[int, ...],
) -> None:
    """Files shorter than a lead-in, and one without audio, pass the end before them on."""
    _play_in(mass, 6, stereo_sources)
    whole = _bass(6)
    cuts = [3 * RATE + sum(short_files[:count]) for count in range(len(short_files) + 1)]
    items = await _load_cut(mass, wide_player, tmp_path, whole, cuts)

    pcm, pcm_format = await fetch_stream(mass, "flow", items[0], wide_player, 6)

    frames, want = _frames(pcm, pcm_format), _place(stereo_sources, whole, 6)
    assert len(frames) == len(want)
    # the upmix places the end of each file without the file that follows
    settled = cuts[-1] if stereo_sources == "upmix" else 0
    np.testing.assert_allclose(frames[settled:], want[settled:], atol=JOINED)
    np.testing.assert_allclose(frames[:settled], want[:settled], atol=UPMIX_FILE_END)


@pytest.mark.parametrize("stereo_sources", ["all_speakers", "upmix"])
async def test_files_at_another_sample_rate_than_the_stream_play_as_one(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    stereo_sources: str,
) -> None:
    """A file starts on the end before it in its own frames, ahead of the resampling."""
    _play_in(mass, 6, stereo_sources)
    rate = 44100
    time = np.arange(6 * rate) / rate
    whole = np.stack([0.3 * np.sin(2 * np.pi * 110 * time + side * 0.7) for side in (0, 1)], axis=1)
    files: list[tuple[Path, AudioFormat, float]] = [
        (tmp_path / "first.flac", _write_flac(tmp_path / "first.flac", _bass(2)), 2),
        (tmp_path / "0.flac", _write_flac(tmp_path / "0.flac", whole[: 3 * rate], rate=rate), 3),
        (tmp_path / "1.flac", _write_flac(tmp_path / "1.flac", whole[3 * rate :], rate=rate), 3),
    ]
    items = await load_files(mass, wide_player, files)

    pcm, pcm_format = await fetch_stream(mass, "flow", items[0], wide_player, 6)

    frames = _frames(pcm, pcm_format)
    assert (pcm_format.sample_rate, len(frames)) == (RATE, 8 * RATE)
    # the tone plays on through the join: a file that starts on nothing bends it there
    join = 5 * RATE
    bend = np.abs(np.diff(frames, n=2, axis=0)).max(axis=1)
    assert bend[join - 100 : join + 100].max() < 0.01
    lead_in = ffmpeg_helper.get_stereo_source_lead_in(3 * rate)
    assert f"atrim=start_sample={lead_in},aresample" in _buffer_reads(built_args)[-1]


@pytest.mark.parametrize("stereo_sources", ["all_speakers", "upmix"])
async def test_the_item_stream_after_a_crossfade_goes_on_as_its_file(
    mass: MusicAssistant, wide_player: PlayerProtocol, tmp_path: Path, stereo_sources: str
) -> None:
    """The stream of an item whose start the fade before it played starts on that start."""
    _play_in(mass, 6, stereo_sources)
    _crossfade(mass, 3)
    second = _bass(8)
    files: list[tuple[Path, AudioFormat, float]] = [
        (tmp_path / "first.flac", _write_flac(tmp_path / "first.flac", _bass(8)), 8),
        (tmp_path / "second.flac", _write_flac(tmp_path / "second.flac", second), 8),
    ]
    items = await load_files(mass, wide_player, files)
    mass.player_queues.set_crossfade(items[0].queue_id, True)
    preparation = mass.player_queues.prepare_next_audio_buffer(
        items[0].queue_id, items[0].queue_item_id
    )
    assert preparation is not None
    await preparation
    await fetch_stream(mass, "single", items[0], wide_player, 6)

    pcm, pcm_format = await fetch_stream(mass, "single", items[1], wide_player, 6)

    frames, want = _frames(pcm, pcm_format), _place(stereo_sources, second, 6)
    # the stream starts in the audio the fade read, and reads on from 3 seconds into the file
    assert 5 * RATE < len(frames) < 6 * RATE
    np.testing.assert_allclose(frames, want[-len(frames) :], atol=JOINED)


@pytest.mark.parametrize("stereo_sources", ["all_speakers", "upmix"])
async def test_a_seek_starts_on_the_audio_ahead_of_it(
    mass: MusicAssistant, wide_player: PlayerProtocol, tmp_path: Path, stereo_sources: str
) -> None:
    """An item stream that starts inside its file plays the file as placed from its start."""
    _play_in(mass, 6, stereo_sources)
    whole = _bass(5)
    (item,) = await _load_cut(mass, wide_player, tmp_path, whole, [])
    assert item.streamdetails is not None
    item.streamdetails.seek_position = 2

    pcm, pcm_format = await fetch_stream(mass, "single", item, wide_player, 6)

    frames = _frames(pcm, pcm_format)
    assert len(frames) == 3 * RATE
    np.testing.assert_allclose(frames, _place(stereo_sources, whole, 6)[2 * RATE :], atol=JOINED)


@pytest.mark.parametrize("starts", ["fades in", "at another speed"])
async def test_a_read_that_fades_in_or_plays_at_another_speed_starts_on_nothing(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    starts: str,
) -> None:
    """A fade-in starts on silence, and another speed leaves no frame count to cut by."""
    _play_in(mass, 6, "all_speakers")
    (item,) = await _load_cut(mass, wide_player, tmp_path, _bass(5), [])
    assert item.streamdetails is not None
    item.streamdetails.seek_position = 2
    if starts == "fades in":
        item.streamdetails.fade_in = True
    else:
        item.extra_attributes["playback_speed"] = 1.25

    await fetch_stream(mass, "single", item, wide_player, 6)

    (graph,) = _buffer_reads(built_args)
    assert "asplit" in graph
    assert "atrim" not in graph


async def test_a_file_after_a_file_in_5_1_starts_on_nothing(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
) -> None:
    """The end of a stereo file is no start for the stereo file after the next one."""
    _play_in(mass, 6, "all_speakers")
    files: list[tuple[Path, AudioFormat, float]] = [
        (tmp_path / "0.flac", _write_flac(tmp_path / "0.flac", _bass(2)), 2),
        (tmp_path / "wide.flac", write_tones(tmp_path / "wide.flac", 6, 2), 2),
        (tmp_path / "2.flac", _write_flac(tmp_path / "2.flac", _bass(2)), 2),
    ]
    items = await load_files(mass, wide_player, files)

    pcm, pcm_format = await fetch_stream(mass, "flow", items[0], wide_player, 6)

    assert len(_frames(pcm, pcm_format)) == 6 * RATE
    placed = [graph for graph in _buffer_reads(built_args) if "asplit" in graph]
    assert len(placed) == 2
    assert not any("atrim" in graph for graph in placed)


@pytest.mark.parametrize("read_ahead", [True, False])
async def test_a_file_that_fades_in_over_the_one_before_starts_on_nothing(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    read_ahead: bool,
) -> None:
    """A crossfade plays the start of a file over the end of the one before, not after it."""
    _play_in(mass, 6, "all_speakers")
    _crossfade(mass, 3)
    items = await _load_cut(mass, wide_player, tmp_path, _bass(16), [8 * RATE])
    mass.player_queues.set_crossfade(items[0].queue_id, True)
    preparation = mass.player_queues.prepare_next_audio_buffer(
        items[0].queue_id, items[0].queue_item_id
    )
    assert preparation is not None
    await preparation
    if not read_ahead:
        # as for a file whose start the stream could not read while the one before played
        monkeypatch.setattr(
            audio_module._IncomingFadePrefetcher, "ensure_started", lambda *_args, **_kwargs: None
        )

    pcm, pcm_format = await fetch_stream(mass, "flow", items[0], wide_player, 6)

    assert len(_frames(pcm, pcm_format)) == 13 * RATE
    placed = [graph for graph in _buffer_reads(built_args) if "asplit" in graph]
    assert len(placed) == 2
    assert not any("atrim" in graph for graph in placed)


async def test_the_track_after_one_that_faded_in_starts_on_its_end(
    mass: MusicAssistant, wide_player: PlayerProtocol, tmp_path: Path
) -> None:
    """A track that was read ahead for its fade leaves its end for the next track of its album."""
    _play_in(mass, 6, "all_speakers")
    _crossfade(mass, 3)
    album_tracks = _bass(16)
    whole = np.concatenate([_bass(8), album_tracks])
    items = await _load_cut(mass, wide_player, tmp_path, whole, [8 * RATE, 16 * RATE])
    album = Album(item_id="1", provider="library", name="Album", provider_mappings=set())
    for item in items[1:]:
        item.origin = QueueItemOrigin(container=ItemMapping.from_item(album))
    mass.player_queues.set_crossfade(items[0].queue_id, True)
    preparation = mass.player_queues.prepare_next_audio_buffer(
        items[0].queue_id, items[0].queue_item_id
    )
    assert preparation is not None
    await preparation

    pcm, pcm_format = await fetch_stream(mass, "flow", items[0], wide_player, 6)

    frames = _frames(pcm, pcm_format)
    assert len(frames) == 21 * RATE
    # from where the fade into the album is over, through the join of its two tracks
    np.testing.assert_allclose(
        frames[-12 * RATE :], _place("all_speakers", album_tracks, 6)[-12 * RATE :], atol=JOINED
    )
