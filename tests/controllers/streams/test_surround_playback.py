"""Decode surround files through a booted server and check which tone each speaker gets."""

from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import CHANNEL_ORDER_ALSA
from music_assistant.helpers.audio import decoded_pcm_format
from music_assistant.helpers.surround import channel_order_filter
from music_assistant.mass import MusicAssistant
from music_assistant.models.media_capabilities import AudioStreamMixin

# One sine per speaker, in FLAC order. Silence is reported as 0.
_QUAD_TONES = (200, 400, 600, 800)
_SURROUND_TONES = (200, 400, 600, 800, 1000, 1200)
_SAMPLE_RATE = 48000
_LAYOUT_NAMES = {
    2: ("FL", "FR"),
    4: ("FL", "FR", "BL", "BR"),
    6: ("FL", "FR", "FC", "LFE", "BL", "BR"),
}


def _write_tones(path: Path, layout: str, frequencies: tuple[int, ...]) -> None:
    """Write a short FLAC whose channels are pure tones in the given layout."""
    names = _LAYOUT_NAMES[len(frequencies)]
    command = ["ffmpeg", "-y", "-v", "error"]
    for frequency in frequencies:
        command += [
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={frequency}:duration=0.5:sample_rate={_SAMPLE_RATE}",
        ]
    inputs = "".join(f"[{index}:a]" for index in range(len(frequencies)))
    mapping = "|".join(f"{index}.0-{name}" for index, name in enumerate(names))
    command += [
        "-filter_complex",
        (
            f"{inputs}join=inputs={len(frequencies)}:channel_layout={layout}:"
            f"map={mapping}"
        ),
        "-c:a",
        "flac",
        str(path),
    ]
    subprocess.run(command, check=True, capture_output=True)  # noqa: S603


def _source_format(channels: int) -> AudioFormat:
    return AudioFormat(
        content_type=ContentType.FLAC,
        codec_type=ContentType.FLAC,
        sample_rate=_SAMPLE_RATE,
        bit_depth=16,
        channels=channels,
    )


def _details(path: Path, audio_format: AudioFormat, provider: str) -> StreamDetails:
    return StreamDetails(
        provider=provider,
        item_id=path.name,
        audio_format=audio_format,
        media_type=MediaType.TRACK,
        stream_type=StreamType.LOCAL_FILE,
        path=str(path),
    )


def _file_provider(mass: MusicAssistant) -> str:
    """Return a loaded provider that leaves a local path for ffmpeg to open."""
    for provider in mass.get_providers():
        if not isinstance(provider, AudioStreamMixin):
            return provider.instance_id
    msg = "the booted server has no provider that leaves a file path alone"
    raise AssertionError(msg)


def _tones(pcm: bytes, audio_format: AudioFormat) -> list[int]:
    """Return the dominant tone of each channel, or 0 when the channel is silent."""
    channels = audio_format.channels
    if audio_format.content_type == ContentType.PCM_F32LE:
        width = 4
        dtype = "<f4"
        scale = 1.0
    elif audio_format.content_type == ContentType.PCM_S16LE:
        width = 2
        dtype = "<i2"
        scale = 1 / 32768
    else:
        msg = f"unexpected PCM type {audio_format.content_type}"
        raise AssertionError(msg)
    pcm = pcm[: len(pcm) // (width * channels) * (width * channels)]
    samples = np.frombuffer(pcm, dtype=dtype).astype(np.float32) * scale
    frames = samples[: len(samples) // channels * channels].reshape(-1, channels)
    # the resampler needs a few milliseconds before the tone is stable
    frames = frames[int(0.05 * audio_format.sample_rate) :]
    loudness = np.sqrt((frames**2).mean(axis=0))
    audible = float(loudness.max()) * 0.05
    window = np.hanning(len(frames))
    found: list[int] = []
    for channel in range(channels):
        if loudness[channel] < audible:
            found.append(0)
            continue
        spectrum = np.abs(np.fft.rfft(frames[:, channel] * window))
        spectrum[0] = 0
        frequencies = np.fft.rfftfreq(len(frames), 1 / audio_format.sample_rate)
        found.append(int(frequencies[spectrum.argmax()]))
    return found


def _near(actual: list[int], expected: tuple[int, ...]) -> None:
    """Accept a detected tone when it lands within a few hertz of the requested one."""
    assert len(actual) == len(expected), actual
    for got, wanted in zip(actual, expected, strict=True):
        if wanted == 0:
            assert got == 0, actual
        else:
            assert abs(got - wanted) <= 15, actual


async def _decode(
    mass: MusicAssistant,
    details: StreamDetails,
    pcm_format: AudioFormat,
    filter_params: list[str] | None = None,
) -> bytes:
    chunks: list[bytes] = []
    async for chunk in mass.streams.audio.get_media_stream(
        details, pcm_format, filter_params=filter_params
    ):
        chunks.append(chunk)
    pcm = b"".join(chunks)
    assert pcm, "the stream produced no audio"
    return pcm


async def test_a_booted_server_keeps_each_surround_tone(mass: MusicAssistant, tmp_path: Path) -> None:
    """
    A local server plays a quad file, a 5.1 file and a stereo file to the widths the buffer stores.

    Four channels are the width between stereo and 5.1. The raw PCM of that decode is opened
    again, which is the next start, and a 5.1 file widened to 7.1 is the width above.
    """
    provider = _file_provider(mass)
    quad = tmp_path / "quad.flac"
    surround = tmp_path / "surround.flac"
    stereo = tmp_path / "stereo.flac"
    _write_tones(quad, "quad", _QUAD_TONES)
    _write_tones(surround, "5.1", _SURROUND_TONES)
    _write_tones(stereo, "stereo", (200, 400))

    quad_source = _source_format(4)
    quad_details = _details(quad, quad_source, provider)
    # a quad player stores four channels; the decode must not fold them into 4.0
    quad_buffer = decoded_pcm_format(quad_details, max_channels=4)
    assert quad_buffer.channels == 4
    quad_pcm = await _decode(mass, quad_details, quad_buffer)
    _near(_tones(quad_pcm, quad_buffer), _QUAD_TONES)

    # the next start reads that buffer back. The layout has to survive the raw reopen.
    stored = tmp_path / "quad.pcm"
    stored.write_bytes(quad_pcm)
    reread = await _decode(mass, _details(stored, quad_buffer, provider), quad_buffer)
    _near(_tones(reread, quad_buffer), _QUAD_TONES)

    # the same quad file on a 5.1 player is stored at six channels: fronts and backs, centre quiet
    wide_buffer = decoded_pcm_format(quad_details, max_channels=6)
    assert wide_buffer.channels == 6
    widened = await _decode(mass, quad_details, wide_buffer)
    _near(_tones(widened, wide_buffer), (200, 400, 0, 0, 600, 800))

    surround_details = _details(surround, _source_format(6), provider)
    surround_buffer = decoded_pcm_format(surround_details, max_channels=6)
    assert surround_buffer.channels == 6
    surround_pcm = await _decode(mass, surround_details, surround_buffer)
    _near(_tones(surround_pcm, surround_buffer), _SURROUND_TONES)

    # the channel-order pan is the last filter of the stream that reads the buffer
    session = AudioFormat(
        content_type=ContentType.PCM_F32LE,
        codec_type=ContentType.PCM_F32LE,
        sample_rate=_SAMPLE_RATE,
        bit_depth=32,
        channels=6,
    )
    stored_surround = tmp_path / "surround.pcm"
    stored_surround.write_bytes(surround_pcm)
    order = channel_order_filter(6, CHANNEL_ORDER_ALSA)
    assert order is not None
    reordered = await _decode(
        mass,
        _details(stored_surround, surround_buffer, provider),
        session,
        filter_params=[order],
    )
    # ALSA surround51 is front left, front right, rear left, rear right, centre, LFE
    _near(_tones(reordered, session), (200, 400, 1000, 1200, 600, 800))

    # a 5.1 source on a 7.1 player is the next width up: the two sides stay silent
    seven = decoded_pcm_format(surround_details, max_channels=8)
    assert seven.channels == 8
    seven_pcm = await _decode(mass, surround_details, seven)
    _near(_tones(seven_pcm, seven), (*_SURROUND_TONES, 0, 0))

    # stereo on a surround player stays on the front pair
    stereo_details = _details(stereo, _source_format(2), provider)
    stereo_buffer = decoded_pcm_format(stereo_details, max_channels=6)
    assert stereo_buffer.channels == 2
    stereo_pcm = await _decode(mass, stereo_details, stereo_buffer)
    front_session = AudioFormat(
        content_type=ContentType.PCM_F32LE,
        codec_type=ContentType.PCM_F32LE,
        sample_rate=_SAMPLE_RATE,
        bit_depth=32,
        channels=6,
    )
    stored_stereo = tmp_path / "stereo.pcm"
    stored_stereo.write_bytes(stereo_pcm)
    fronts = await _decode(
        mass, _details(stored_stereo, stereo_buffer, provider), front_session
    )
    _near(_tones(fronts, front_session), (200, 400, 0, 0, 0, 0))
