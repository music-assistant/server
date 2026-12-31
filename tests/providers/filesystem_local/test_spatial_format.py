"""Tests for the spatial format the Local files provider takes from the files it reads."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import ContentType, MediaType, SpatialFormat

from music_assistant.helpers.tags import AudioTags
from tests.providers.filesystem_local.conftest import make_provider

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant.mass import MusicAssistant

PARSE_TAGS_TARGET = "music_assistant.providers.filesystem_local.async_parse_tags"
FILE_NAME = "Atmos.m4a"


def _make_tags(profile: str | None) -> AudioTags:
    """
    Build the tags of a Dolby Digital Plus file from what ffprobe tells of it.

    :param profile: The profile of the audio stream, None when ffprobe reports none.
    """
    audio_stream = {"codec_type": "audio", "codec_name": "eac3", "channels": 6}
    if profile:
        audio_stream["profile"] = profile
    return AudioTags.parse(
        {
            "format": {"filename": FILE_NAME, "format_name": "mp4", "duration": "180"},
            "streams": [audio_stream],
        }
    )


@pytest.mark.parametrize(
    ("profile", "spatial_format"),
    [("Dolby Digital Plus + Dolby Atmos", SpatialFormat.DOLBY_ATMOS), (None, None)],
    ids=["atmos", "plain"],
)
async def test_an_atmos_file_says_so_in_its_mapping_and_stream_details(
    mass_minimal: MusicAssistant,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile: str | None,
    spatial_format: SpatialFormat | None,
) -> None:
    """Every kind of item made from an Atmos file carries the format, and so does its stream."""
    music = MagicMock()
    music.tracks.get_library_item_by_prov_id = AsyncMock(return_value=None)
    monkeypatch.setattr(mass_minimal, "music", music, raising=False)
    (tmp_path / FILE_NAME).write_bytes(b"dummy audio")
    provider = make_provider(mass_minimal, tmp_path)
    provider.cache = MagicMock(get=AsyncMock(return_value=None), set=AsyncMock())
    provider._resolve_artists_with_mbids = AsyncMock(return_value=[])  # type: ignore[method-assign]
    file_item = await provider.resolve(FILE_NAME)
    tags = _make_tags(profile)

    with patch(PARSE_TAGS_TARGET, AsyncMock(return_value=tags)):
        items = [
            await provider._parse_track(file_item, tags),
            await provider._parse_audiobook(file_item, tags),
            await provider._parse_podcast_episode(file_item, tags),
            await provider._parse_sound_effect(file_item, tags),
        ]
        streams = [
            await provider.get_stream_details(FILE_NAME, MediaType.TRACK),
            await provider.get_stream_details(FILE_NAME, MediaType.PODCAST_EPISODE),
        ]

    formats = [mapping.audio_format for item in items for mapping in item.provider_mappings]
    formats += [stream.audio_format for stream in streams]
    assert [audio_format.codec_type for audio_format in formats] == [ContentType.EAC3] * 6
    assert [audio_format.spatial_format for audio_format in formats] == [spatial_format] * 6
