"""An analysis provider that does not take the analysis audio, so that no worker can run it."""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant.models.audio_analysis_provider import AudioAnalysisProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.provider import ProviderManifest
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType
    from music_assistant.models.audio_analysis import AudioAnalysisData

# every instance that ran its async init
INITIALIZED: list[WholeFileAnalysisProvider] = []


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider instance with given configuration."""
    return WholeFileAnalysisProvider(mass, manifest, config)


class WholeFileAnalysisProvider(AudioAnalysisProvider):
    """Provider that takes the PCM of the stream as it is."""

    async def handle_async_init(self) -> None:
        """Ask for what the analysis of a whole file needs."""
        INITIALIZED.append(self)

    async def process_pcm_chunk(self, session_id: str, pcm_chunk: bytes) -> None:
        """Take a chunk of the audio of a session."""

    async def _start_analysis(
        self, session_id: str, streamdetails: StreamDetails, audio_format: AudioFormat
    ) -> bool:
        return True

    async def _finalize(self, session_id: str) -> AudioAnalysisData | None:
        return None
