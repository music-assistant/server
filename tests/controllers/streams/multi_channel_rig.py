"""
The helpers for tests of streams in 5.1 and 7.1.

A test file holds one tone per channel, so a test tells from the tones a channel of the
output holds, and from their levels, where every channel of the source went.
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
from typing import TYPE_CHECKING

import numpy as np
import pytest
from music_assistant_models.enums import ContentType, MediaType, ProviderTier, StreamType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.mass import PROVIDERS_PATH
from music_assistant.models.media_capabilities import AudioStreamMixin

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player_protocol import PlayerProtocol

# the playback session the queues of these tests are in
SESSION_ID = "session"
RATE = 48000
# the tone of each channel of a file, in the order of its layout
TONES = (300, 500, 700, 900, 1100, 1300, 1500, 1700)
# the tones of the channels of a second file, which no channel of the first one holds
OTHER_TONES = (400, 600, 800, 1000, 1200, 1400, 1600, 1800)
# the tones of a 5.1 file that goes out as Dolby Digital Plus, and of a second one: that codec keeps
# little more than the bass of the subwoofer channel, which gets the lowest tone
SURROUND_TONES = (500, 700, 900, 300, 1100, 1300)
OTHER_SURROUND_TONES = (600, 800, 1000, 400, 1200, 1400)
LEVEL = 0.25
# the layout of a file by its channel count: the one FLAC gives that count
LAYOUTS = {1: "mono", 2: "stereo", 4: "quad", 6: "5.1", 8: "7.1"}
# the level a channel has after FFmpeg folded 7.1 to 5.1 without clipping, and that of a
# rear channel in the surround channel it is folded into
FOLDED_7_1 = LEVEL / (1 + 2**-0.5)
FOLDED_7_1_REAR = FOLDED_7_1 * 2**-0.5

_SAMPLE_TYPES = {
    ContentType.PCM_S16LE: ("<i2", 2**15),
    ContentType.PCM_S32LE: ("<i4", 2**31),
    ContentType.PCM_F32LE: ("<f4", 1),
}


def tone_pcm(channels: int, seconds: float = 1.0, tones: tuple[int, ...] = TONES) -> bytes:
    """
    Return float PCM at 48 kHz with one tone per channel.

    :param channels: The channel count of the audio.
    :param seconds: Length of the audio.
    :param tones: The tone of each channel.
    """
    time = np.arange(round(seconds * RATE)) / RATE
    return (
        np.stack([LEVEL * np.sin(2 * np.pi * tones[c] * time) for c in range(channels)], axis=1)
        .astype("<f4")
        .tobytes()
    )


def write_tones(
    path: Path,
    channels: int,
    seconds: float = 1.0,
    tones: tuple[int, ...] = TONES,
    bit_depth: int = 16,
) -> AudioFormat:
    """
    Write a FLAC file with one tone per channel and return its format.

    :param path: The file to write.
    :param channels: The channel count of the file.
    :param seconds: Length of the file.
    :param tones: The tone of each channel.
    :param bit_depth: The bit depth of the file: 16 or 24.
    """
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "f32le",
            "-ar",
            str(RATE),
            "-channel_layout",
            LAYOUTS[channels],
            "-i",
            "-",
            "-c:a",
            "flac",
            *(
                ["-sample_fmt", "s16"]
                if bit_depth == 16
                else ["-sample_fmt", "s32", "-bits_per_raw_sample", "24"]
            ),
            str(path),
        ],
        input=tone_pcm(channels, seconds, tones),
        check=True,
        capture_output=True,
    )
    return AudioFormat(
        content_type=ContentType.FLAC, sample_rate=RATE, bit_depth=bit_depth, channels=channels
    )


def file_details(path: Path, audio_format: AudioFormat, provider: str = "test") -> StreamDetails:
    """
    Return the stream details of a local file.

    :param path: The file.
    :param audio_format: The format of the file.
    :param provider: The provider the file is of.
    """
    return StreamDetails(
        provider=provider,
        item_id=path.name,
        audio_format=audio_format,
        media_type=MediaType.TRACK,
        stream_type=StreamType.LOCAL_FILE,
        path=str(path),
    )


def decode(audio: bytes, channels: int, target_level: int = 0) -> tuple[bytes, AudioFormat]:
    """
    Decode an audio file to float PCM, keeping its channels and sample rate.

    :param audio: The file.
    :param channels: The channel count the file must have.
    :param target_level: The level in dB a decoder of Dolby Digital brings the dialogue to, 0 to
        leave the volume alone.
    """
    decoder_args = ["-target_level", str(target_level)] if target_level else []
    probe = subprocess.run(
        [  # noqa: S607
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=channels,sample_rate",
            "-of",
            "csv=p=0",
            "-",
        ],
        input=audio,
        check=True,
        capture_output=True,
    )
    # a stream with side data, as Dolby Digital Plus in MP4 has, gets a field after these two
    sample_rate, found_channels = (int(value) for value in probe.stdout.decode().split(",")[:2])
    assert found_channels == channels
    pcm = subprocess.run(  # noqa: S603
        ["ffmpeg", "-v", "error", *decoder_args, "-i", "-", "-f", "f32le", "-"],  # noqa: S607
        input=audio,
        check=True,
        capture_output=True,
    ).stdout
    return pcm, AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=sample_rate, bit_depth=32, channels=channels
    )


def channel_tones(
    pcm: bytes, pcm_format: AudioFormat, start: float = 0.25, seconds: float = 0.5
) -> list[dict[int, float]]:
    """
    Return the tones each channel of PCM audio holds, with their levels.

    :param pcm: The audio, in 16 or 32 bit integers or in floats.
    :param pcm_format: The format of the audio.
    :param start: Where the part that is measured starts, in seconds.
    :param seconds: Length of the part that is measured, a multiple of 0.1.
    """
    sample_type, full_scale = _SAMPLE_TYPES[pcm_format.content_type]
    frames = np.frombuffer(pcm, sample_type).reshape(-1, pcm_format.channels) / full_scale
    first = round(start * pcm_format.sample_rate)
    part = frames[first : first + round(seconds * pcm_format.sample_rate)]
    assert len(part) == round(seconds * pcm_format.sample_rate), "the audio is too short"
    spectrum = np.abs(np.fft.rfft(part, axis=0)) * 2 / len(part)
    return [
        {
            tone: float(level)
            for tone in sorted({*TONES, *OTHER_TONES})
            # a tone below -60 dB is the noise of a 16 bit source or of a resampler
            if (level := spectrum[round(tone * seconds), channel]) > 0.001
        }
        for channel in range(pcm_format.channels)
    ]


def assert_tones(
    pcm: bytes,
    pcm_format: AudioFormat,
    expected: list[dict[int, float]],
    start: float = 0.25,
) -> None:
    """
    Check which tones each channel of PCM audio holds, and at which level.

    :param pcm: The audio.
    :param pcm_format: The format of the audio.
    :param expected: The level of each tone a channel holds, for each channel.
    :param start: Where the part that is measured starts, in seconds.
    """
    found = channel_tones(pcm, pcm_format, start)
    assert [sorted(tones) for tones in found] == [sorted(tones) for tones in expected], found
    for channel, tones in enumerate(expected):
        assert found[channel] == pytest.approx(tones, rel=0.02), (channel, found)


def in_place(channels: int, tones: tuple[int, ...] = TONES) -> list[dict[int, float]]:
    """
    Return what `assert_tones` expects of audio that holds the tone of each channel in place.

    :param channels: The channel count of the audio.
    :param tones: The tone of each channel.
    """
    return [{tones[channel]: LEVEL} for channel in range(channels)]


def front_pair(channels: int, tones: tuple[int, ...] = TONES) -> list[dict[int, float]]:
    """
    Return what `assert_tones` expects of a stereo file that plays in a wider layout.

    :param channels: The channel count of the audio.
    :param tones: The tone of each channel of the file.
    """
    return [{tones[0]: LEVEL}, {tones[1]: LEVEL}, *({} for _ in range(channels - 2))]


def folded_to_stereo(channels: int) -> list[dict[int, float]]:
    """
    Return what `assert_tones` expects of a file that FFmpeg folded to stereo without clipping.

    :param channels: The channel count of the file: 4, 6 or 8.
    """
    names = {4: "FL FR BL BR", 6: "FL FR FC LFE BL BR", 8: "FL FR FC LFE BL BR SL SR"}[
        channels
    ].split()
    tone = dict(zip(names, TONES, strict=False))
    sides = []
    for side in "LR":
        others = [tone[name] for name in ("FC", f"B{side}", f"S{side}") if name in tone]
        level = LEVEL / (1 + len(others) * 2**-0.5)
        sides.append({tone[f"F{side}"]: level, **dict.fromkeys(others, level * 2**-0.5)})
    return sides


def played_in(source_channels: int, stream_channels: int) -> list[dict[int, float]]:
    """
    Return what `assert_tones` expects of a tone file in a stream of a channel count.

    :param source_channels: The channel count of the file: 1, 2, 4, 6 or 8.
    :param stream_channels: The channel count of the stream: 2, 6 or 8.
    """
    if source_channels == 1:
        # mono plays on both front speakers at its own level
        return front_pair(stream_channels, (TONES[0], TONES[0]))
    if source_channels == 2:
        return front_pair(stream_channels)
    if stream_channels == 2:
        return folded_to_stereo(source_channels)
    if source_channels == stream_channels:
        return in_place(source_channels)
    if source_channels == 8:
        # 7.1 in a 5.1 stream: the side pair is the surround pair, and each rear channel is
        # folded into the surround channel of its side
        folded = [{TONES[channel]: FOLDED_7_1} for channel in range(4)]
        return [
            *folded,
            {TONES[6]: FOLDED_7_1, TONES[4]: FOLDED_7_1_REAR},
            {TONES[7]: FOLDED_7_1, TONES[5]: FOLDED_7_1_REAR},
        ]
    if source_channels == 4:
        # front pair in place, no centre and no subwoofer
        front_left, front_right, left, right = in_place(4)
        fronts: list[dict[int, float]] = [front_left, front_right, {}, {}]
    else:
        *fronts, left, right = in_place(6)
    # the second pair of quad and the surround pair of 5.1 play on the surround speakers:
    # the last pair of a 5.1 stream, and the side pair of a 7.1 stream behind a silent rear pair
    return [*fronts, left, right] if stream_channels == 6 else [*fronts, {}, {}, left, right]


async def add_demo_players(mass: MusicAssistant, number_of_players: int) -> None:
    """
    Set the demo player provider up on a booted server.

    :param mass: The booted server.
    :param number_of_players: The number of players the provider makes: demo_0, demo_1, ...
    """
    domain = "_demo_player_provider"
    # a server outside dev mode leaves the providers out whose folder starts with an underscore
    await mass.register_provider_manifest(os.path.join(PROVIDERS_PATH, domain), ProviderTier.CORE)
    await mass.config._create_provider_instance(domain, {"number_of_players": number_of_players})


async def wait_for_queue(mass: MusicAssistant, protocol_id: str) -> PlayerProtocol:
    """Return a protocol of the demo provider once its player and the queue of it exist."""
    async with asyncio.timeout(20):
        while True:
            protocol = mass.players.get_protocol(protocol_id)
            if (
                protocol is not None
                and protocol.player is not None
                and mass.player_queues.get(
                    mass.player_queues.queue_id_for(protocol.player.player_id)
                )
            ):
                return protocol
            await asyncio.sleep(0.05)


def file_provider(mass: MusicAssistant) -> str:
    """Return a loaded provider that leaves a local path for ffmpeg to open."""
    return next(
        provider.instance_id
        for provider in mass.get_providers()
        if not isinstance(provider, AudioStreamMixin)
    )


async def load_files(
    mass: MusicAssistant, player: PlayerProtocol, files: list[tuple[Path, AudioFormat, float]]
) -> list[QueueItem]:
    """
    Put files on the queue of a player and return their queue items.

    :param mass: The booted server.
    :param player: The player the files play on.
    :param files: The path, the format and the length in seconds of each file.
    """
    assert player.player is not None
    queue_id = mass.player_queues.queue_id_for(player.player.player_id)
    items = []
    for path, audio_format, seconds in files:
        details = file_details(path, audio_format, file_provider(mass))
        details.duration = seconds
        details.allow_seek = details.can_seek = True
        details.queue_id = queue_id
        items.append(
            QueueItem(
                queue_id=queue_id,
                queue_item_id=path.name,
                name=path.name,
                duration=seconds,
                streamdetails=details,
            )
        )
    await mass.player_queues.load(queue_id, items, keep_remaining=False, keep_played=False)
    # the queue plays its first item, in a playback session
    mass.player_queues.queue_data(queue_id).session_id = SESSION_ID
    mass.player_queues.queue_data(queue_id).queue.current_index = 0
    loaded = []
    for item in items:
        queue_item = mass.player_queues.get_item(queue_id, item.queue_item_id)
        assert queue_item is not None
        queue_item.streamdetails = item.streamdetails
        loaded.append(queue_item)
    return loaded


async def fetch_body(
    mass: MusicAssistant, route: str, item: QueueItem, player: PlayerProtocol
) -> tuple[bytes, str]:
    """
    Fetch the stream of a queue item as a player does and return its bytes and Content-Type.

    :param mass: The booted server.
    :param route: The route of the stream: single or flow.
    :param item: The queue item the stream is of, or starts at.
    :param player: The player that fetches the stream, in the codec of its playback quality.
    """
    url = (
        f"{mass.streams.base_url}/{route}/{SESSION_ID}/{item.queue_id}"
        f"/{item.queue_item_id}/{player.protocol_id}.{player.output_codec.value}"
    )
    async with asyncio.timeout(60), mass.http_session.get(url) as response:
        assert response.status == 200, await response.text()
        return await response.read(), response.headers["Content-Type"]


async def fetch_stream(
    mass: MusicAssistant, route: str, item: QueueItem, player: PlayerProtocol, channels: int
) -> tuple[bytes, AudioFormat]:
    """
    Fetch the stream of a queue item as a player does and return it as PCM.

    :param mass: The booted server.
    :param route: The route of the stream: single or flow.
    :param item: The queue item the stream is of, or starts at.
    :param player: The player that fetches the stream, in the codec of its playback quality.
    :param channels: The channel count the stream must have.
    """
    body, content_type = await fetch_body(mass, route, item, player)
    if player.reads_wav_header or player.output_codec != ContentType.WAV:
        return decode(body, channels)
    # raw PCM, which states its format in its Content-Type
    stated = dict(re.findall(r"(rate|bitrate|channels)=(\d+)", content_type))
    assert int(stated["channels"]) == channels, content_type
    return body, AudioFormat(
        content_type=ContentType.from_bit_depth(int(stated["bitrate"])),
        sample_rate=int(stated["rate"]),
        bit_depth=int(stated["bitrate"]),
        channels=channels,
    )
