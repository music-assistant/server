"""
Creative Tonie plugin for Music Assistant.

Manages the Creative Tonies (Toniebox) of a mytonies account in a view of the app: tracks of
the user's own files are added to a draft of a tonie, and saving the draft uploads them to the
Tonie Cloud and sets the chapters, their titles and their order.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .provider import CreativeTonieProvider

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Create the provider instance."""
    return CreativeTonieProvider(mass, manifest, config, set())
