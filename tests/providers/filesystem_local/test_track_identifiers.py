"""Tests for the AcoustID and ISRCs the Local files provider stores for a track."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from music_assistant_models.enums import ExternalID

from music_assistant.helpers.tags import write_identifier_tags
from tests.providers.filesystem_local.conftest import make_provider

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

UNTAGGED_MP3 = (
    Path(__file__).parent.parent.parent / "fixtures" / "MyArtist - MyTitle without Tags.mp3"
)
ACOUSTID = "9c4a2b1e-6f3d-4e8a-b5c7-2d1f0e9a8b7c"
ISRCS = ["USRC17607839", "GBAYE0601498", "NLA507100025", "DEUM71500123"]


async def test_a_track_keeps_the_identifiers_written_to_its_file(
    mass_minimal: MusicAssistant, tmp_path: Path
) -> None:
    """The AcoustID and every ISRC the AcoustID lookup writes to a file come back on its next read."""
    shutil.copy(UNTAGGED_MP3, tmp_path / "track.mp3")
    assert await write_identifier_tags(str(tmp_path / "track.mp3"), acoustid=ACOUSTID, isrcs=ISRCS)
    provider = make_provider(mass_minimal, tmp_path)
    provider.cache = MagicMock(get=AsyncMock(return_value=None), set=AsyncMock())
    provider._resolve_artists_with_mbids = AsyncMock(return_value=[])  # type: ignore[method-assign]
    file_item = await provider.resolve("track.mp3")

    track = await provider._parse_track(file_item, await provider._parse_tags(file_item))

    assert (ExternalID.ACOUSTID, ACOUSTID) in track.external_ids
    assert {value for id_type, value in track.external_ids if id_type == ExternalID.ISRC} == set(
        ISRCS
    )
