"""Tests for local media search matching."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, Mock

from music_assistant_models.enums import MediaType

from tests.providers.filesystem_local.conftest import make_provider

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


async def test_local_provider_search_passes_provider_filter_to_shared_search(
    tmp_path: Path,
    mass_minimal: MusicAssistant,
) -> None:
    """The shared matching path remains scoped to this local provider."""
    controllers = {
        name: Mock(search_library_items=AsyncMock(return_value=[]))
        for name in ("tracks", "albums", "artists", "playlists", "audiobooks", "podcasts")
    }
    provider = make_provider(mass_minimal, tmp_path)
    cast("Any", provider).mass = SimpleNamespace(music=SimpleNamespace(**controllers))

    await provider.search("21 pilots", [MediaType.TRACK], limit=5)

    controllers["tracks"].search_library_items.assert_awaited_once_with(
        "21 pilots", 5, provider_filter=[provider.instance_id]
    )
