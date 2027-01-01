"""Rig for the fades that listen to both tracks: tones at known levels, and the mixer that fades them."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import numpy as np
from music_assistant_models.enums import ContentType, CrossfadeMode, MediaType, StreamType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.item_gain import ItemGains
from music_assistant.controllers.streams.smart_fades.fades import SmartFade
from music_assistant.controllers.streams.smart_fades.mixer import SmartFadesMixer
from music_assistant.models.audio_analysis import AudioAnalysisData

SAMPLE_RATE = 48000
PCM = AudioFormat(
    content_type=ContentType.PCM_F32LE, sample_rate=SAMPLE_RATE, bit_depth=32, channels=2
)
SILENT = -200.0
# the loudness of the outgoing track in LUFS, and the level of its music, which has quieter parts too
USUAL = -17.0
MUSIC = USUAL + 3
TRACK_SECONDS = 240.0

# (seconds, level at the start, level at the end), one after another
type Part = tuple[float, float, float]


def pcm_format_of(channels: int) -> AudioFormat:
    """Return the format of the tests in another number of channels."""
    return AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=SAMPLE_RATE,
        bit_depth=32,
        channels=channels,
    )


def tone(*parts: Part, pcm_format: AudioFormat = PCM) -> bytes:
    """Return a stereo tone that plays at the given levels, on the scale of a loudness in LUFS."""
    levels = np.concatenate(
        [np.linspace(first, last, int(seconds * SAMPLE_RATE)) for seconds, first, last in parts]
    )
    # with the power of two channels added up, a sine is as loud as its peak
    tone = 10 ** (levels / 20) * np.sin(2 * np.pi * 440 * np.arange(len(levels)) / SAMPLE_RATE)
    stereo = np.repeat(tone, 2)
    if pcm_format.content_type == ContentType.PCM_S16LE:
        return (stereo * 32767).astype("<i2").tobytes()
    return stereo.astype("<f4").tobytes()


def track_details(item_id: str = "in", loudness: float | None = None) -> StreamDetails:
    """Return the stream details of a track."""
    return StreamDetails(
        provider="test",
        item_id=item_id,
        audio_format=PCM,
        media_type=MediaType.TRACK,
        stream_type=StreamType.HTTP,
        loudness=loudness,
        duration=int(TRACK_SECONDS),
    )


def analysis_with_vocals(
    tail_seconds: float, *sung: tuple[float, float], silent_from: float | None = None
) -> AudioAnalysisData:
    """Return an analysis without beats, of a track that is sung at the given seconds of its tail."""
    bins = 1800
    offset = TRACK_SECONDS - tail_seconds
    scale = bins / TRACK_SECONDS
    vocal_activity = np.full(bins, 0.05)
    for first, last in sung:
        vocal_activity[int((offset + first) * scale) : int((offset + last) * scale)] = 0.9
    rms_energy = np.full(bins, 0.5)
    if silent_from is not None:
        rms_energy[int((offset + silent_from) * scale) :] = 0.0
    return AudioAnalysisData(
        duration=TRACK_SECONDS,
        rms_energy=rms_energy.tolist(),
        vocal_activity=vocal_activity.tolist(),
    )


def filled_buffer(*seconds: bytes) -> AudioBuffer:
    """Return an audio buffer that holds the given seconds and still waits for the rest."""
    audio_buffer = AudioBuffer(PCM)
    audio_buffer._chunks.extend(seconds)
    return audio_buffer


def fades_mixer(
    outgoing_analysis: AudioAnalysisData | None = None, *, radio_style: bool = True
) -> SmartFadesMixer:
    """Return a mixer that knows at most the analysis of the outgoing track."""

    async def _get_audio_analysis(item_id: str, *_args: object, **_kwargs: object) -> object:
        return outgoing_analysis if item_id == "out" else None

    streams = MagicMock()
    streams.logger = logging.getLogger("smart_fades")
    streams.audio.item_gains = ItemGains()
    streams.audio_analysis.get_audio_analysis = AsyncMock(side_effect=_get_audio_analysis)
    streams.audio_analysis.get_running_loudness.return_value = None
    streams.plays_radio_style.return_value = radio_style
    return SmartFadesMixer(streams)


async def build_fade(
    mixer: SmartFadesMixer,
    tail: bytes,
    *,
    outgoing: StreamDetails | None = None,
    incoming: StreamDetails | None = None,
    mode: CrossfadeMode = CrossfadeMode.SMART_CROSSFADE,
    with_analysis: bool = False,
    pcm_format: AudioFormat = PCM,
    fade_in_seconds: float | None = None,
) -> SmartFade:
    """Build the fade the mixer picks for a tail, as long as the start of the next track by default."""
    return await mixer.build(
        fade_in_streamdetails=incoming or track_details(),
        fade_out_streamdetails=outgoing or track_details("out", USUAL),
        pcm_format=pcm_format,
        standard_crossfade_duration=8,
        mode=mode,
        with_analysis=with_analysis,
        fade_out_data=tail,
        fade_in_bytes_len=len(tail)
        if fade_in_seconds is None
        else int(fade_in_seconds * pcm_format.pcm_sample_size),
    )


def peak(mix: np.ndarray, start: float, end: float) -> float:
    """Return the highest sample of a rendered mix between two moments in seconds."""
    return float(np.abs(mix[int(start * SAMPLE_RATE) * 2 : int(end * SAMPLE_RATE) * 2]).max())
