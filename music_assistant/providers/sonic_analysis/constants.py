"""Constants of the Sonic Analysis provider, readable without its model libraries."""

from __future__ import annotations

from typing import Final

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType

ANALYSIS_VERSION: Final = 2

CLAP_SAMPLING_FAST: Final = "fast"
CLAP_SAMPLING_BALANCED: Final = "balanced"
CLAP_SAMPLING_THOROUGH: Final = "thorough"

CONF_CLAP_SAMPLING: Final = "clap_sampling"

CONF_ENTRY_CLAP_SAMPLING: Final = ConfigEntry(
    key=CONF_CLAP_SAMPLING,
    type=ConfigEntryType.STRING,
    default_value=CLAP_SAMPLING_FAST,
    options=[
        ConfigValueOption(CLAP_SAMPLING_FAST),
        ConfigValueOption(CLAP_SAMPLING_BALANCED),
        ConfigValueOption(CLAP_SAMPLING_THOROUGH),
    ],
    required=False,
)
