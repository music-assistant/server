"""
Stereo and mono files through the stream routes of a booted server, to a stereo player.

The FFmpeg commands such a stream runs are kept as a snapshot with the level of the audio
they deliver, and a stream that gets no processing delivers the audio of its file.
"""

from __future__ import annotations

import re
import subprocess
from typing import TYPE_CHECKING

import numpy as np
import pytest
from music_assistant_models.dsp import (
    AudioChannel,
    DSPConfig,
    ParametricEQBand,
    ParametricEQFilter,
)
from music_assistant_models.enums import VolumeNormalizationMode
from music_assistant_models.helpers import set_global_cache_values

from music_assistant.constants import (
    CACHE_ATTR_LIBSOXR_PRESENT,
    CONF_PLAYBACK_QUALITY,
    CONF_VOLUME_NORMALIZATION_TRACKS,
    PlaybackQuality,
)
from music_assistant.helpers.audio import create_streaming_wave_header
from music_assistant.helpers.process import AsyncProcess
from tests.controllers.streams.multi_channel_rig import (
    LEVEL,
    TONES,
    add_demo_players,
    assert_tones,
    decode,
    fetch_body,
    load_files,
    played_in,
    wait_for_queue,
    write_tones,
)

if TYPE_CHECKING:
    from pathlib import Path

    from syrupy.assertion import SnapshotAssertion

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player_protocol import PlayerProtocol

PLAYER_ID = "demo_0"
# a DSP that treats the left channel apart from the right one
LEFT_CHANNEL_DSP = DSPConfig(
    enabled=True,
    filters=[
        ParametricEQFilter(
            enabled=True,
            per_channel_preamp={AudioChannel.FL: -3.0},
            bands=[ParametricEQBand(frequency=500, q=1.0, gain=-6.0, channel=AudioChannel.FL)],
        )
    ],
)
# what it does to the tone of the left channel: the preamp and the 2.81 dB the band takes
# off 300 Hz
LEFT_CHANNEL_DSP_GAIN = 10 ** ((-3.0 - 2.81) / 20)


@pytest.fixture
async def stereo_player(mass: MusicAssistant) -> PlayerProtocol:
    """Return a stereo player of a booted server."""
    await add_demo_players(mass, 1)
    return await wait_for_queue(mass, PLAYER_ID)


@pytest.fixture
async def commands(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> list[str]:
    """
    Return the list the FFmpeg commands the server runs are added to.

    A command is kept as one line, without what differs from run to run or between machines.
    """
    # the resampler follows what the FFmpeg of the machine is built with, which the server
    # has looked up once it runs
    request.getfixturevalue("stereo_player")
    await set_global_cache_values({CACHE_ATTR_LIBSOXR_PRESENT: False})
    run: list[str] = []
    start = AsyncProcess.__init__

    def _record(self: AsyncProcess, args: list[str], *more: object, **named: object) -> None:
        if args[0].endswith("ffmpeg"):
            line = " ".join(args).replace(str(tmp_path), "<files>")
            line = re.sub(r"pipe:\d+", "pipe:<fd>", line)
            # the last digits of a filter coefficient follow the maths library
            run.append(re.sub(r"\d+\.\d{9,}", lambda found: f"{float(found[0]):.9g}", line))
        start(self, args, *more, **named)  # type: ignore[arg-type]

    monkeypatch.setattr(AsyncProcess, "__init__", _record)
    return run


def _samples(path: Path) -> np.ndarray:
    """Return the 16 bit samples of a file, one row per frame."""
    channels = int(
        subprocess.run(  # noqa: S603
            [  # noqa: S607
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=channels",
                "-of",
                "csv=p=0",
                str(path),
            ],
            check=True,
            capture_output=True,
        ).stdout
    )
    pcm = subprocess.run(  # noqa: S603
        ["ffmpeg", "-v", "error", "-i", str(path), "-f", "s16le", "-"],  # noqa: S607
        check=True,
        capture_output=True,
    ).stdout
    return np.frombuffer(pcm, "<i2").reshape(-1, channels)


@pytest.mark.parametrize("route", ["single", "flow"])
@pytest.mark.parametrize("dsp", [False, True], ids=["plain", "dsp"])
@pytest.mark.parametrize("channels", [2, 1], ids=["stereo", "mono"])
async def test_the_ffmpeg_commands_of_a_stereo_stream(
    mass: MusicAssistant,
    stereo_player: PlayerProtocol,
    commands: list[str],
    tmp_path: Path,
    snapshot: SnapshotAssertion,
    channels: int,
    dsp: bool,
    route: str,
) -> None:
    """
    A stereo or mono file plays through the same FFmpeg commands, with and without DSP.

    The stream holds the tones of the file at their level, the left one as the DSP leaves it.
    """
    assert stereo_player.player is not None
    if dsp:
        await mass.config.save_dsp_config(stereo_player.player.player_id, LEFT_CHANNEL_DSP)
    audio_format = write_tones(tmp_path / "file.flac", channels, 2)
    (item,) = await load_files(mass, stereo_player, [(tmp_path / "file.flac", audio_format, 2)])
    commands.clear()

    body, _ = await fetch_body(mass, route, item, stereo_player)

    assert sorted(commands) == snapshot
    # the audio those commands deliver: the file's tones, the left one turned down by the DSP
    pcm, pcm_format = decode(body, 2)
    left = LEVEL * (LEFT_CHANNEL_DSP_GAIN if dsp else 1)
    assert_tones(pcm, pcm_format, [{TONES[0]: left}, {TONES[channels - 1]: LEVEL}])


@pytest.mark.parametrize("route", ["single", "flow"])
@pytest.mark.parametrize(
    ("channels", "bit_depth", "quality"),
    [
        (6, 16, PlaybackQuality.LOSSLESS_UNCOMPRESSED),
        (2, 24, PlaybackQuality.LOSSLESS_UNCOMPRESSED),
        (2, 16, PlaybackQuality.LOSSLESS_COMPRESSED),
    ],
    ids=["5.1-file", "24-bit-file", "flac-stream"],
)
async def test_the_ffmpeg_commands_of_other_stereo_streams(
    mass: MusicAssistant,
    stereo_player: PlayerProtocol,
    commands: list[str],
    tmp_path: Path,
    snapshot: SnapshotAssertion,
    channels: int,
    bit_depth: int,
    quality: PlaybackQuality,
    route: str,
) -> None:
    """
    A 5.1 file, a 24 bit file and a stream in FLAC play through the same FFmpeg commands.

    The stream holds the tones of the file, those of a 5.1 file folded to stereo.
    """
    mass.config.set_protocol_value(stereo_player.protocol_id, CONF_PLAYBACK_QUALITY, quality)
    audio_format = write_tones(tmp_path / "file.flac", channels, 2, bit_depth=bit_depth)
    (item,) = await load_files(mass, stereo_player, [(tmp_path / "file.flac", audio_format, 2)])
    commands.clear()

    body, _ = await fetch_body(mass, route, item, stereo_player)

    assert sorted(commands) == snapshot
    pcm, pcm_format = decode(body, 2)
    assert_tones(pcm, pcm_format, played_in(channels, 2))


@pytest.mark.parametrize("route", ["single", "flow"])
@pytest.mark.parametrize("channels", [2, 1], ids=["stereo", "mono"])
async def test_a_stream_without_processing_delivers_the_audio_of_its_file(
    mass: MusicAssistant,
    stereo_player: PlayerProtocol,
    tmp_path: Path,
    channels: int,
    route: str,
) -> None:
    """A stereo file reaches the player channel for channel, a mono one on both channels."""
    mass.config.set_raw_core_config_value(
        "streams", CONF_VOLUME_NORMALIZATION_TRACKS, VolumeNormalizationMode.DISABLED
    )
    mass.config.set_protocol_value(
        stereo_player.protocol_id, CONF_PLAYBACK_QUALITY, PlaybackQuality.LOSSLESS_UNCOMPRESSED
    )
    audio_format = write_tones(tmp_path / "file.flac", channels, 2)
    (item,) = await load_files(mass, stereo_player, [(tmp_path / "file.flac", audio_format, 2)])
    source = _samples(tmp_path / "file.flac")

    body, _ = await fetch_body(mass, route, item, stereo_player)

    stereo = audio_format.__class__(
        content_type=stereo_player.output_codec, sample_rate=48000, bit_depth=16, channels=2
    )
    header = create_streaming_wave_header(stereo)
    assert len(header) == 44
    assert body[:44] == header
    played = np.frombuffer(body[44:], "<i2").reshape(-1, 2)
    assert len(played) >= len(source)
    # the stream is dithered where it is brought to 16 bit, which moves a sample two steps
    # at most
    for channel in (0, 1):
        np.testing.assert_allclose(
            played[: len(source), channel], source[:, channel % channels], atol=2
        )
    assert np.abs(played[len(source) :]).max(initial=0) <= 2
