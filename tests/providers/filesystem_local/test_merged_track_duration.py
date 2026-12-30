"""Tests for the length of a Local files track that shares its library track with another file."""

from __future__ import annotations

import wave
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import ProviderMapping, Track

from music_assistant.mass import MusicAssistant
from tests.providers.filesystem_local.conftest import make_provider

ORIGINAL = "Original/01 - Track.wav"
REMIX = "Remix/01 - Track.wav"


async def test_a_merged_track_streams_with_the_length_of_the_file_itself(
    mass_minimal: MusicAssistant, tmp_path: Path
) -> None:
    """The library track has the length of the remix, the original is streamed with its own."""
    for path, seconds in ((ORIGINAL, 2), (REMIX, 3)):
        (tmp_path / path).parent.mkdir()
        with wave.open(str(tmp_path / path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(8000)
            wav.writeframes(bytes(2 * 8000 * seconds))
    provider = make_provider(mass_minimal, tmp_path)
    provider.cache = MagicMock(get=AsyncMock(return_value=None), set=AsyncMock())
    library_track = Track(
        item_id="1",
        provider="library",
        name="Track",
        duration=3,
        provider_mappings={
            ProviderMapping(
                item_id=path,
                provider_domain=provider.domain,
                provider_instance=provider.instance_id,
            )
            for path in (ORIGINAL, REMIX)
        },
    )
    mass_minimal.music = MagicMock()
    mass_minimal.music.tracks.get_library_item_by_prov_id = AsyncMock(return_value=library_track)

    stream_details = await provider.get_stream_details(ORIGINAL, MediaType.TRACK)

    assert stream_details.duration == 2
