"""Tests for the length of a Local files track that shares its library track with another file."""

from __future__ import annotations

import wave
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import InvalidDataError
from music_assistant_models.media_items import ProviderMapping, Track

from music_assistant.mass import MusicAssistant
from music_assistant.providers.filesystem_local import LocalFileSystemProvider
from tests.providers.filesystem_local.conftest import make_provider

ORIGINAL = "Original/01 - Track.wav"
REMIX = "Remix/01 - Track.wav"


@pytest.fixture
def provider(mass_minimal: MusicAssistant, tmp_path: Path) -> LocalFileSystemProvider:
    """
    Provide a source with an original of 2 seconds, merged with a remix of 3 seconds.

    The library track has the length of the remix.

    :param mass_minimal: The minimal server the source belongs to.
    :param tmp_path: Temporary directory for the files.
    """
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
    return provider


async def test_a_merged_track_streams_with_the_length_of_the_file_itself(
    provider: LocalFileSystemProvider,
) -> None:
    """The original is streamed with its own length, not with that of the remix."""
    stream_details = await provider.get_stream_details(ORIGINAL, MediaType.TRACK)

    assert stream_details.duration == 2


async def test_a_merged_track_with_unreadable_tags_still_streams(
    provider: LocalFileSystemProvider,
) -> None:
    """A file whose tags are refused is streamed with the length of the library track."""
    provider._parse_tags = AsyncMock(side_effect=InvalidDataError)  # type: ignore[method-assign]

    stream_details = await provider.get_stream_details(ORIGINAL, MediaType.TRACK)

    assert stream_details.duration == 3
