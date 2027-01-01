"""Smart Fades on a server that can not run its analysis: an analysis worker runs it."""

from __future__ import annotations

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

from music_assistant.models.audio_analysis_provider import (
    ACCUMULATING_ANALYSIS_MAX_DURATION_SECONDS,
    RemoteOnlyAnalysisProvider,
)

from .constants import ANALYSIS_VERSION


class RemoteOnlySmartFadesProvider(RemoteOnlyAnalysisProvider):
    """Smart Fades without its models: its tracks are analysed on an analysis worker."""

    analysis_version = ANALYSIS_VERSION
    max_analysis_duration = ACCUMULATING_ANALYSIS_MAX_DURATION_SECONDS

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return config entries for this provider."""
        return (
            *await super().get_config_entries(),
            ConfigEntry(
                key="analysis_not_used_for_crossfade",
                type=ConfigEntryType.ALERT,
                required=False,
                hidden=self.mass.streams.smart_fades_use_analysis,
            ),
        )
