"""Tests for the _resample_extract helper and its asyncio.to_thread offload (T2.3)."""

from __future__ import annotations

import inspect
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.media_items import AudioFormat

import music_assistant.providers.sonic_analysis.provider as sonic_mod
from music_assistant.providers.sonic_analysis.provider import (
    ANALYSIS_SAMPLE_RATE,
    SonicAnalysisProvider,
)

# ---------------------------------------------------------------------------
# Helpers shared across tests
# ---------------------------------------------------------------------------


def _make_provider() -> SonicAnalysisProvider:
    """Construct a SonicAnalysisProvider with mocked MA infrastructure."""
    mass = MagicMock()
    mass.streams.audio_analysis.set_audio_analysis = AsyncMock()
    mass.streams.audio_analysis.get_audio_analysis_version = AsyncMock(return_value=None)
    mass.create_task = MagicMock(side_effect=lambda coro: coro.close() or MagicMock())

    manifest = MagicMock()
    manifest.domain = "sonic_analysis"

    p = SonicAnalysisProvider.__new__(SonicAnalysisProvider)
    p.logger = MagicMock()
    p.mass = mass
    p.manifest = manifest
    p._sessions = {}
    p._clap_model = MagicMock()
    p._clap_prompt_order = []
    p._clap_text_embeddings = None
    p.post_analysis = AsyncMock()  # type: ignore[method-assign]
    p.config = MagicMock()
    p.config.get_value = MagicMock(return_value="fast")
    return p


def _make_audio_format(sample_rate: int = 22050) -> AudioFormat:
    """Return the mono float AudioFormat the provider gets at the given sample rate."""
    return AudioFormat(
        content_type=ContentType.PCM_F32LE,
        sample_rate=sample_rate,
        bit_depth=32,
        channels=1,
    )


async def _start_session(
    provider: SonicAnalysisProvider,
    session_id: str,
    sample_rate: int = 22050,
) -> None:
    """
    Seed _sessions and call _start_analysis.

    :param provider: The provider instance to register the session on.
    :param session_id: The session ID to register.
    :param sample_rate: PCM sample rate in Hz.
    """
    from music_assistant.models.audio_analysis_provider import AnalysisSessionData  # noqa: PLC0415

    af = _make_audio_format(sample_rate)
    sd = MagicMock()
    sd.item_id = "track-t23"
    sd.provider = "test_provider"
    sd.media_type = MediaType.TRACK
    sd.duration = 60.0
    provider._sessions[session_id] = AnalysisSessionData(streamdetails=sd, audio_format=af)
    await provider._start_analysis(session_id, sd, af)


def _make_one_block_pcm(sample_rate: int = 22050) -> bytes:
    """Build exactly one 10-second block of mono float PCM at the given sample rate."""
    n_samples = sample_rate * 10
    audio: np.ndarray = np.sin(2 * np.pi * 440 * np.arange(n_samples) / sample_rate) * 0.5
    return audio.astype(np.float32).tobytes()


# ---------------------------------------------------------------------------
# Test 1: _resample_extract exists and is callable
# ---------------------------------------------------------------------------


def test_resample_extract_is_callable() -> None:
    """_resample_extract must be a callable exported from the module."""
    fn = getattr(sonic_mod, "_resample_extract", None)
    assert callable(fn), "_resample_extract must be a module-level callable"


# ---------------------------------------------------------------------------
# Test 2: _resample_extract returns the expected 2-tuple
# ---------------------------------------------------------------------------


def test_resample_extract_returns_two_tuple() -> None:
    """_resample_extract must return (post_resample, BlockFeatures|None)."""
    from music_assistant.providers.sonic_analysis.provider import _resample_extract  # noqa: PLC0415

    audio = np.zeros(ANALYSIS_SAMPLE_RATE * 10, dtype=np.float32)

    result = _resample_extract(audio, None, ANALYSIS_SAMPLE_RATE, None)

    assert isinstance(result, tuple), "Return value must be a tuple"
    assert len(result) == 2, "Return tuple must have exactly 2 elements"
    post, bf = result
    assert isinstance(post, np.ndarray), "post_resample must be np.ndarray"
    # bf may be None for silent/short audio, but type must be correct
    from music_assistant.providers.sonic_analysis.helpers import BlockFeatures  # noqa: PLC0415

    assert bf is None or isinstance(bf, BlockFeatures)


# ---------------------------------------------------------------------------
# Test 3: process_pcm_chunk uses asyncio.to_thread for resample+extract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_process_pcm_chunk_offloads_via_run_offloaded() -> None:
    """
    process_pcm_chunk must call _resample_extract off the event loop.

    Verified by:
    1. Patching _resample_extract with a MagicMock that returns a valid 2-tuple.
    2. Asserting the mock was called once per block.
    3. Asserting the source of process_pcm_chunk routes through the offload seam.
    """
    provider = _make_provider()
    session_id = "sess-t23-offload"
    await _start_session(provider, session_id, ANALYSIS_SAMPLE_RATE)

    pcm_bytes = _make_one_block_pcm(ANALYSIS_SAMPLE_RATE)
    n_samples = ANALYSIS_SAMPLE_RATE * 10
    dummy_audio = np.zeros(n_samples, dtype=np.float32)

    mock_helper = MagicMock(return_value=(dummy_audio, None))

    with patch.object(sonic_mod, "_resample_extract", mock_helper):
        await provider.process_pcm_chunk(session_id, pcm_bytes)

    assert mock_helper.call_count == 1, (
        f"_resample_extract must be called once per block; got {mock_helper.call_count}"
    )

    # Structural check: process_pcm_chunk must offload resample+extract off the event loop
    # (via the concurrency-bounded _run_offloaded seam rather than running it inline).
    source = inspect.getsource(provider.process_pcm_chunk)
    assert "_run_offloaded" in source, (
        "process_pcm_chunk must offload resample+extract via _run_offloaded (CPU offload)"
    )
    assert "_resample_extract" in source, "process_pcm_chunk must reference _resample_extract"
