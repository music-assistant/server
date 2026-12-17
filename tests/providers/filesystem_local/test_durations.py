"""Tests for the durations the Local files provider takes from the files it reads."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from music_assistant.helpers.tags import AudioTags
from tests.providers.filesystem_local.conftest import make_provider

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant.mass import MusicAssistant
    from music_assistant.providers.filesystem_local import LocalFileSystemProvider

PARSE_TAGS_TARGET = "music_assistant.providers.filesystem_local.async_parse_tags"
# the duration of a file as its tags give it, and as it is kept. The first two tell a
# kept fraction from one that is cut and from one that is rounded
_DURATIONS = [(256.013, 256.013), (275.999, 275.999), (180.0, 180), (None, 0)]
_DURATION_IDS = ["fraction_below_half", "fraction_above_half", "whole", "unknown"]


def _make_tags(duration: float | None, chapters: bool = False, **tags: str) -> AudioTags:
    """
    Build the tags of an audio file.

    :param duration: The duration of the file in seconds, None when it is not known.
    :param chapters: Whether the file holds a chapter marker.
    :param tags: The tags of the file, by normalized tag name.
    """
    raw: dict[str, Any] = {}
    if chapters:
        raw["chapters"] = [{"id": 1, "start_time": "0", "end_time": "60.5"}]
    return AudioTags(
        raw=raw,
        sample_rate=44100,
        channels=2,
        bits_per_sample=16,
        format="mp3",
        bit_rate=128,
        duration=duration,
        tags={"title": "Title", **tags},
        has_cover_image=False,
        filename="file.mp3",
    )


def _make_source(mass: MusicAssistant, folder: Path, *files: str) -> LocalFileSystemProvider:
    """
    Build a Local files source on a folder that holds the given files.

    :param mass: The server the source belongs to.
    :param folder: The folder of the source.
    :param files: The paths of the files in it, relative to the folder.
    """
    for file in files:
        (folder / file).parent.mkdir(parents=True, exist_ok=True)
        (folder / file).write_bytes(b"dummy audio")
    provider = make_provider(mass, folder)
    provider.cache = MagicMock(get=AsyncMock(return_value=None), set=AsyncMock())
    return provider


@pytest.mark.parametrize(("tag_duration", "duration"), _DURATIONS, ids=_DURATION_IDS)
async def test_track_keeps_the_fraction_of_its_duration(
    mass_minimal: MusicAssistant, tmp_path: Path, tag_duration: float | None, duration: float
) -> None:
    """A track is as long as its file says, and 0 when the file does not say."""
    provider = _make_source(mass_minimal, tmp_path, "track.mp3")
    provider._resolve_artists_with_mbids = AsyncMock(return_value=[])  # type: ignore[method-assign]
    file_item = await provider.resolve("track.mp3")

    track = await provider._parse_track(file_item, _make_tags(tag_duration))

    assert track.duration == duration


@pytest.mark.parametrize(("tag_duration", "duration"), _DURATIONS, ids=_DURATION_IDS)
async def test_podcast_episode_keeps_the_fraction_of_its_duration(
    mass_minimal: MusicAssistant, tmp_path: Path, tag_duration: float | None, duration: float
) -> None:
    """A podcast episode and its stream are as long as the file says, 0 when it does not say."""
    provider = _make_source(mass_minimal, tmp_path, "Podcast/episode.mp3")
    file_item = await provider.resolve("Podcast/episode.mp3")
    tags = _make_tags(tag_duration)

    episode = await provider._parse_podcast_episode(file_item, tags)
    with patch(PARSE_TAGS_TARGET, AsyncMock(return_value=tags)):
        streamdetails = await provider._get_stream_details_for_podcast_episode(
            "Podcast/episode.mp3"
        )

    assert episode.duration == duration
    assert streamdetails.duration == duration


@pytest.mark.parametrize(("tag_duration", "duration"), _DURATIONS, ids=_DURATION_IDS)
async def test_sound_effect_keeps_the_fraction_of_its_duration(
    mass_minimal: MusicAssistant, tmp_path: Path, tag_duration: float | None, duration: float
) -> None:
    """A sound effect is as long as its file says, and 0 when the file does not say."""
    provider = _make_source(mass_minimal, tmp_path, "effect.mp3")
    file_item = await provider.resolve("effect.mp3")

    sound_effect = await provider._parse_sound_effect(file_item, _make_tags(tag_duration))

    assert sound_effect.duration == duration


@pytest.mark.parametrize("chapters", [True, False], ids=["chapter_markers", "no_chapters"])
@pytest.mark.parametrize(("tag_duration", "duration"), _DURATIONS, ids=_DURATION_IDS)
async def test_audiobook_in_one_file_keeps_the_fraction_of_its_duration(
    mass_minimal: MusicAssistant,
    tmp_path: Path,
    tag_duration: float | None,
    duration: float,
    chapters: bool,
) -> None:
    """An audiobook in a single file is as long as that file says, 0 when it does not say."""
    provider = _make_source(mass_minimal, tmp_path, "Author/Book.m4b")
    file_item = await provider.resolve("Author/Book.m4b")
    tags = _make_tags(tag_duration, chapters=chapters, album="Book")

    with patch(PARSE_TAGS_TARGET, AsyncMock(return_value=tags)):
        audiobook = await provider._parse_audiobook(file_item, tags)

    assert audiobook.duration == duration


async def test_audiobook_in_several_files_is_as_long_as_its_files(
    mass_minimal: MusicAssistant, tmp_path: Path
) -> None:
    """An audiobook of one file per chapter lasts the sum of its files, fractions included."""
    files = {"part1.mp3": 256.013, "part2.mp3": 275.999, "part3.mp3": 180.0}
    provider = _make_source(mass_minimal, tmp_path, *(f"Author/Book/{name}" for name in files))
    file_item = await provider.resolve("Author/Book/part1.mp3")

    async def _parse(path: str, _size: int | None = None, **_kwargs: Any) -> AudioTags:
        name = path.rsplit("/", 1)[-1]
        return _make_tags(files[name], album="Book", track=name[4])

    with patch(PARSE_TAGS_TARGET, AsyncMock(side_effect=_parse)):
        audiobook = await provider._parse_audiobook(
            file_item, _make_tags(files["part1.mp3"], album="Book", track="1")
        )

    assert audiobook.duration == pytest.approx(712.012)
    assert audiobook.metadata.chapters is not None
    assert [chapter.end for chapter in audiobook.metadata.chapters] == pytest.approx(
        [256.013, 532.012, 712.012]
    )
