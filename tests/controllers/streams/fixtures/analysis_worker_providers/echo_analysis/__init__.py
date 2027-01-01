"""An analysis provider without models: its result tells which analysis audio it was handed."""

from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np

from music_assistant.models.audio_analysis import AudioAnalysisData
from music_assistant.models.audio_analysis_provider import AudioAnalysisProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.provider import ProviderManifest
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider instance with given configuration."""
    return EchoAnalysisProvider(mass, manifest, config)


class EchoAnalysisProvider(AudioAnalysisProvider):
    """Provider that describes the audio of a session, on the analysis threads of the server."""

    takes_analysis_audio = True
    analysis_version = 2

    async def handle_async_init(self) -> None:
        """Bring up the inference runtime, as the providers with models do."""
        self.mass.streams.audio_analysis.ensure_inference_runtime_configured()
        # per session the sample rate and the chunks of its audio
        self._audio: dict[str, tuple[int, list[bytes]]] = {}

    async def process_pcm_chunk(self, session_id: str, pcm_chunk: bytes) -> None:
        """Keep a chunk of the audio of a session."""
        self._audio[session_id][1].append(pcm_chunk)

    async def cancel(self, session_id: str) -> None:
        """Cancel a session."""
        self._audio.pop(session_id, None)
        await super().cancel(session_id)

    async def _start_analysis(
        self, session_id: str, streamdetails: StreamDetails, audio_format: AudioFormat
    ) -> bool:
        self._audio[session_id] = (audio_format.sample_rate, [])
        return True

    async def _finalize(self, session_id: str) -> AudioAnalysisData | None:
        sample_rate, chunks = self._audio.pop(session_id)
        return await self._run_offloaded(_describe, sample_rate, chunks)


def _describe(sample_rate: int, chunks: list[bytes]) -> AudioAnalysisData:
    """Return the analysis of audio: its duration, and the level and size of each chunk."""
    return AudioAnalysisData(
        duration=sum(len(chunk) for chunk in chunks) / 4 / sample_rate,
        rms_energy=[float(np.abs(np.frombuffer(chunk, "<f4")).mean()) for chunk in chunks],
        extra_data={"sample_rate": sample_rate, "chunk_bytes": [len(chunk) for chunk in chunks]},
    )
