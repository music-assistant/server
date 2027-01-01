"""An analysis provider that no machine can run."""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant_models.errors import UnsupportedSystemError

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType


async def setup(
    mass: MusicAssistant,  # noqa: ARG001
    manifest: ProviderManifest,  # noqa: ARG001
    config: ProviderConfig,  # noqa: ARG001
) -> ProviderInstanceType:
    """Refuse to load, as a provider does on a machine that lacks what it needs."""
    raise UnsupportedSystemError("This machine lacks the hardware of this provider")
