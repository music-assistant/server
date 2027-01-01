"""Tests for the audio analysis of a buffer in more than two channels."""

from __future__ import annotations

import asyncio
import gc
import subprocess
import sys
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams import audio_analysis
from music_assistant.controllers.streams.audio_analysis import (
    AudioAnalysisController,
    _SharedStereoMix,
)
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.helpers.audio import fold_pcm_to_stereo
from music_assistant.helpers.ffmpeg import get_ffmpeg_stream
from music_assistant.models.audio_analysis_provider import AnalysisAudio
from tests.controllers.streams.test_audio_analysis_controller import (
    _await_tasks,
    _create_mock_provider,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

RATE = 48000
# sample format, bits and the largest difference with FFmpeg's fold, in steps of that format
SAMPLE_FORMATS = (
    (ContentType.PCM_S16LE, 16, 2),
    (ContentType.PCM_S24LE, 24, 2),
    (ContentType.PCM_S32LE, 32, 512),
    (ContentType.PCM_F32LE, 32, 1e-6),
)


def _pcm_format(channels: int, content_type: ContentType = ContentType.PCM_S16LE) -> AudioFormat:
    """Return a PCM format in a number of channels."""
    bit_depth = 16 if content_type == ContentType.PCM_S16LE else 32
    if content_type == ContentType.PCM_S24LE:
        bit_depth = 24
    return AudioFormat(
        content_type=content_type, sample_rate=RATE, bit_depth=bit_depth, channels=channels
    )


def _encode(samples: np.ndarray, content_type: ContentType, bits: int) -> bytes:
    """Return samples between -1 and 1 as PCM in a sample format."""
    if content_type == ContentType.PCM_F32LE:
        return samples.astype("<f4").tobytes()
    values: np.ndarray = np.rint(samples * (2 ** (bits - 1) - 1)).astype(np.int32).reshape(-1)
    if bits == 16:
        return values.astype("<i2").tobytes()
    if bits == 32:
        return values.astype("<i4").tobytes()
    packed = np.empty((values.size, 3), dtype=np.uint8)
    for byte in range(3):
        packed[:, byte] = (values >> (8 * byte)) & 0xFF
    return packed.tobytes()


def _decode(pcm: bytes, content_type: ContentType, bits: int) -> np.ndarray:
    """Return the samples of PCM in a sample format, in steps of that format."""
    if content_type == ContentType.PCM_F32LE:
        return np.frombuffer(pcm, "<f4").astype(np.float64)
    if bits != 24:
        return np.frombuffer(pcm, f"<i{bits // 8}").astype(np.float64)
    packed = np.frombuffer(pcm, np.uint8).reshape(-1, 3).astype(np.int32)
    values = packed[:, 0] | (packed[:, 1] << 8) | (packed[:, 2] << 16)
    return np.where(values >= 1 << 23, values - (1 << 24), values).astype(np.float64)


def _providers(mass: MagicMock, *instance_ids: str) -> list[MagicMock]:
    """Give a mocked server its analysis providers."""
    providers = {
        instance_id: _create_mock_provider(instance_id=instance_id) for instance_id in instance_ids
    }
    mass.get_providers.return_value = list(providers.values())
    mass.get_provider = MagicMock(side_effect=providers.__getitem__)
    return list(providers.values())


def _chunks_given_to(provider: MagicMock) -> list[bytes]:
    """Return the audio a provider got, chunk by chunk."""
    return [call.args[1] for call in provider.process_pcm_chunk.call_args_list]


@pytest.fixture
def mass() -> MagicMock:
    """Return a mocked server that keeps the tasks it starts."""
    mass = MagicMock()
    mass._created_tasks = []

    def _create_task(coro):  # type: ignore[no-untyped-def]
        task = asyncio.ensure_future(coro)
        mass._created_tasks.append(task)
        return task

    mass.create_task = MagicMock(side_effect=_create_task)
    return mass


@pytest.fixture
def controller(mass: MagicMock) -> AudioAnalysisController:
    """Return the analysis controller of a mocked server."""
    streams = MagicMock()
    streams.mass = mass
    controller = AudioAnalysisController(streams)
    controller._database_ready = True
    return controller


@pytest.fixture
def stream_details() -> MagicMock:
    """Return the stream details of a track."""
    details = MagicMock()
    details.seek_position = 0
    details.provider = "test_prov"
    details.media_type = "track"
    details.item_id = "test_123"
    details.uri = "test_prov://track/test_123"
    details.duration = None
    return details


@pytest.mark.parametrize("channels", [6, 8])
@pytest.mark.parametrize(("content_type", "bits", "tolerance"), SAMPLE_FORMATS)
async def test_the_stereo_mix_is_the_one_ffmpeg_makes(
    channels: int, content_type: ContentType, bits: int, tolerance: float
) -> None:
    """The stereo mix the analysis gets equals FFmpeg's fold of the same audio, at full scale."""
    noise = np.random.default_rng(channels).uniform(-1, 1, size=(RATE, channels))
    pcm = _encode(noise, content_type, bits)
    wide = _pcm_format(channels, content_type)

    async def _source() -> AsyncGenerator[bytes]:
        yield pcm

    folded = b"".join(
        [
            chunk
            async for chunk in get_ffmpeg_stream(
                audio_input=_source(),
                input_format=wide,
                output_format=_pcm_format(2, content_type),
            )
        ]
    )
    mix = fold_pcm_to_stereo(pcm, wide)

    assert len(mix) == len(folded) == len(pcm) // channels * 2
    difference = np.abs(_decode(mix, content_type, bits) - _decode(folded, content_type, bits))
    assert difference.max() <= tolerance


def test_the_audio_helpers_load_without_numpy() -> None:
    """The module that holds the fold imports numpy only where it folds."""
    code = "import sys, music_assistant.helpers.audio; sys.exit('numpy' in sys.modules)"

    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0  # noqa: S603


@pytest.mark.parametrize("channels", [6, 8])
async def test_two_providers_share_one_stereo_mix_per_chunk(
    channels: int, controller: AudioAnalysisController, mass: MagicMock, stream_details: MagicMock
) -> None:
    """Every chunk of a wide buffer is folded once and reaches both providers in stereo."""
    first, second = _providers(mass, "first", "second")
    wide = _pcm_format(channels)
    buffer = AudioBuffer(wide)
    chunks = [
        _encode(np.full((RATE, channels), level), ContentType.PCM_S16LE, 16)
        for level in (0.1, 0.2, 0.3)
    ]

    with patch.object(audio_analysis, "fold_pcm_to_stereo", wraps=fold_pcm_to_stereo) as fold:
        await controller.start_analysis(buffer, stream_details)
        for chunk in chunks:
            await buffer._put(chunk)
        await buffer._set_eof()
        await _await_tasks(mass)

    assert fold.call_count == len(chunks)
    expected = [fold_pcm_to_stereo(chunk, wide) for chunk in chunks]
    assert _chunks_given_to(first) == expected
    assert _chunks_given_to(second) == expected
    for provider in (first, second):
        audio_format = provider.start_analysis.call_args.kwargs["audio_format"]
        assert audio_format.channels == 2
        assert "channels=2" in audio_format.output_format_str
        provider.finalize.assert_called_once()


async def test_a_stereo_buffer_reaches_the_providers_as_it_is(
    controller: AudioAnalysisController, mass: MagicMock, stream_details: MagicMock
) -> None:
    """A buffer in two channels is not folded."""
    (provider,) = _providers(mass, "only")
    stereo = _pcm_format(2)
    buffer = AudioBuffer(stereo)
    chunk = _encode(np.full((RATE, 2), 0.1), ContentType.PCM_S16LE, 16)

    with patch.object(audio_analysis, "fold_pcm_to_stereo") as fold:
        await controller.start_analysis(buffer, stream_details)
        await buffer._put(chunk)
        await buffer._set_eof()
        await _await_tasks(mass)

    fold.assert_not_called()
    assert _chunks_given_to(provider) == [chunk]
    assert provider.start_analysis.call_args.kwargs["audio_format"] == stereo


async def test_a_wide_buffer_gives_analysis_audio_of_its_stereo_mix(
    controller: AudioAnalysisController, mass: MagicMock, stream_details: MagicMock
) -> None:
    """A provider that takes the analysis audio gets the mean of the stereo mix, in mono float."""
    (provider,) = _providers(mass, "only")
    provider.takes_analysis_audio = True
    provider._run_offloaded = AsyncMock(side_effect=lambda func, *args: func(*args))
    wide = _pcm_format(6)
    levels = np.array([0.6, 0.2, 0.1, 0.0, 0.3, 0.1])
    chunk = _encode(np.tile(levels, (RATE, 1)), ContentType.PCM_S16LE, 16)
    provider._sessions = {}

    async def _start(session_id: str, audio_format: AudioFormat, **_: object) -> bool:
        session = MagicMock(analysis_audio=AnalysisAudio(audio_format), worker=None)
        provider._sessions[session_id] = session
        return True

    provider.start_analysis = AsyncMock(side_effect=_start)
    buffer = AudioBuffer(wide)
    await controller.start_analysis(buffer, stream_details)
    await buffer._put(chunk)
    await buffer._set_eof()
    await _await_tasks(mass)

    stereo = np.frombuffer(fold_pcm_to_stereo(chunk, wide), "<i2").reshape(-1, 2)
    (given,) = _chunks_given_to(provider)
    expected = (stereo.sum(axis=1) / 65536).astype("<f4")
    np.testing.assert_array_equal(np.frombuffer(given, "<f4"), expected)


async def test_a_live_source_is_analysed_on_its_stereo_mix(
    controller: AudioAnalysisController,
) -> None:
    """Audio of a live source in six channels is folded, in two channels it is passed on."""
    wide = _pcm_format(6)
    chunk = _encode(np.full((RATE, 6), 0.1), ContentType.PCM_S16LE, 16)
    stereo_chunk = chunk[: len(chunk) // 3]

    assert await controller._stereo_mix(wide, chunk) == fold_pcm_to_stereo(chunk, wide)
    assert await controller._stereo_mix(_pcm_format(2), stereo_chunk) is stereo_chunk


async def test_a_provider_that_reads_far_behind_gets_its_own_mix() -> None:
    """A chunk that left the shared window is folded again, the window stays bounded."""
    fold = AsyncMock(side_effect=lambda chunk: chunk[:1])
    shared = _SharedStereoMix(fold)

    for number in range(audio_analysis.SHARED_STEREO_MIX_SECONDS + 2):
        assert await shared.get(number, bytes([number, 0])) == bytes([number])
    assert len(shared._mixes) == audio_analysis.SHARED_STEREO_MIX_SECONDS
    newest = audio_analysis.SHARED_STEREO_MIX_SECONDS + 1
    assert await shared.get(newest, bytes([newest, 0])) == bytes([newest])
    assert fold.await_count == newest + 1

    assert await shared.get(0, b"\x00\x00") == b"\x00"
    assert fold.await_count == newest + 2
    assert len(shared._mixes) == audio_analysis.SHARED_STEREO_MIX_SECONDS


@pytest.mark.parametrize("ending", ["end of the audio", "buffer cleared", "provider fails"])
async def test_no_stereo_mix_is_kept_once_a_session_has_ended(
    ending: str, controller: AudioAnalysisController, mass: MagicMock, stream_details: MagicMock
) -> None:
    """However a session ends, the stereo mix of its buffer goes with it."""
    first, second = _providers(mass, "first", "second")
    if ending == "provider fails":
        first.process_pcm_chunk = AsyncMock(side_effect=RuntimeError("boom"))
        second.process_pcm_chunk = AsyncMock(side_effect=RuntimeError("boom"))
    buffer = AudioBuffer(_pcm_format(6))
    chunk = _encode(np.full((RATE, 6), 0.1), ContentType.PCM_S16LE, 16)

    await controller.start_analysis(buffer, stream_details)
    for _ in range(3):
        await buffer._put(chunk)
    for _ in range(100):
        if second.process_pcm_chunk.call_count >= (1 if ending == "provider fails" else 3):
            break
        await asyncio.sleep(0.01)
    if ending != "provider fails":
        # a session that goes on holds its mix
        assert any(isinstance(obj, _SharedStereoMix) for obj in gc.get_objects())
    if ending == "buffer cleared":
        await buffer.clear()
    else:
        await buffer._set_eof()
    await _await_tasks(mass)
    mass._created_tasks.clear()
    # the loop lets go of the tasks it just finished
    await asyncio.sleep(0)

    assert controller._active_sessions == {}
    assert controller._workers == {}
    gc.collect()
    assert not any(isinstance(obj, _SharedStereoMix) for obj in gc.get_objects())
