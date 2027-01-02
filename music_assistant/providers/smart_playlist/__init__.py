"""Smart Playlist provider setup."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .provider import (
    CONF_AI_DESCRIPTIONS,
    CONF_AI_ENGINE,
    MAX_AI_DESCRIPTION_BYTES,
    SUPPORTED_FEATURES,
    SmartPlaylistProvider,
)

__all__ = [
    "CONF_AI_DESCRIPTIONS",
    "CONF_AI_ENGINE",
    "MAX_AI_DESCRIPTION_BYTES",
    "SmartPlaylistProvider",
    "setup",
]

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return SmartPlaylistProvider(mass, manifest, config, SUPPORTED_FEATURES)
