"""Sonic Analysis on a server that can not run its analysis: an analysis worker runs it."""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant.models.audio_analysis_provider import (
    ACCUMULATING_ANALYSIS_MAX_DURATION_SECONDS,
    RemoteOnlyAnalysisProvider,
)

from .constants import ANALYSIS_VERSION, CONF_CLAP_SAMPLING, CONF_ENTRY_CLAP_SAMPLING

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry


class RemoteOnlySonicAnalysisProvider(RemoteOnlyAnalysisProvider):
    """Sonic Analysis without its model: its tracks are analysed on an analysis worker."""

    analysis_version = ANALYSIS_VERSION
    max_analysis_duration = ACCUMULATING_ANALYSIS_MAX_DURATION_SECONDS
    analysis_settings = (CONF_CLAP_SAMPLING,)

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to configure this provider."""
        # the worker analyses with the settings of this server, so they stay here to set
        return (*await super().get_config_entries(), CONF_ENTRY_CLAP_SAMPLING)
