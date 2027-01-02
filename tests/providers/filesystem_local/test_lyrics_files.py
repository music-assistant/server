"""Tests for the synced lyrics a Local files source reads from the .lrc file next to a track."""

from __future__ import annotations

import errno
import os
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import ProviderUnavailableError

from music_assistant.constants import CONF_PROVIDERS
from music_assistant.helpers.tags import AudioTags
from music_assistant.mass import MusicAssistant
from music_assistant.providers.filesystem_local import LocalFileSystemProvider
from music_assistant.providers.filesystem_local.constants import CACHE_CATEGORY_LYRICS_FILES
from music_assistant.providers.filesystem_local.helpers import FileSystemItem, recursive_iter

INSTANCE_ID = "filesystem_local--music"
PARSE_TAGS_TARGET = "music_assistant.providers.filesystem_local.async_parse_tags"
WALK_TARGET = "music_assistant.providers.filesystem_local.recursive_iter"
TRACK_PATH = "The Band/First Album/First Song.mp3"
LYRICS = "[00:01.00]This is the first line of our song\n[00:05.00]This is the second line"
OTHER_LYRICS = "[00:02.00]This is the new first line\n[00:06.00]This is the new second line"
ENHANCED_LYRICS = (
    "[00:01.00]<00:01.00>First <00:01.50>line\n[00:03.00]<00:03.00>Second <00:03.50>line"
)
# synced lyrics as the tags of a file hold them: text and milliseconds
TAG_LYRICS = [("From the tags", 3000)]


def _tags(synced_lyrics: list[tuple[str, int]] | None) -> Callable[..., Awaitable[AudioTags]]:
    """
    Return a tag reader for dummy tracks, their artist and album taken from their folders.

    :param synced_lyrics: The synced lyrics in the tags of every track, if any.
    """

    async def _parse(path: str, _size: int | None = None, **_kwargs: Any) -> AudioTags:
        file = Path(path)
        artist = file.parent.parent.name
        tags: dict[str, Any] = {
            "title": file.stem,
            "artist": artist,
            "albumartist": artist,
            "album": file.parent.name,
        }
        if synced_lyrics:
            tags["synchronizedlyrics"] = synced_lyrics
        return AudioTags(
            raw={},
            sample_rate=44100,
            channels=2,
            bits_per_sample=16,
            format="mp3",
            bit_rate=128,
            duration=180.0,
            tags=tags,
            has_cover_image=False,
            filename=file.name,
        )

    return _parse


def _write(path: Path, data: bytes, mtime: int) -> None:
    """
    Write a file with the given modification time, as a tool writing it later would.

    :param path: The file to write.
    :param data: The content of the file.
    :param mtime: The modification time to give the file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (mtime, mtime))


async def _load_provider(mass: MusicAssistant, folder: Path) -> LocalFileSystemProvider:
    """
    Load a Local files music source on the given folder.

    :param mass: The server to load the source on.
    :param folder: The folder of the source.
    """
    mass.config.set(
        f"{CONF_PROVIDERS}/{INSTANCE_ID}",
        {
            "type": "music",
            "domain": "filesystem_local",
            "instance_id": INSTANCE_ID,
            "enabled": True,
            "values": {},
            "setup_data": {"path": mass.config.encrypt_string(str(folder))},
        },
    )
    await mass.load_provider(INSTANCE_ID)
    return cast("LocalFileSystemProvider", mass.get_provider(INSTANCE_ID))


async def _sync(
    provider: LocalFileSystemProvider, synced_lyrics: list[tuple[str, int]] | None = None
) -> int:
    """
    Run a library sync of the given source and return how many audio files it read.

    :param provider: The source to sync.
    :param synced_lyrics: The synced lyrics in the tags of every track, if any.
    """
    parse = AsyncMock(side_effect=_tags(synced_lyrics))
    with patch(PARSE_TAGS_TARGET, new=parse):
        await provider.sync_library(MediaType.TRACK)
    return parse.await_count


async def _stored_lyrics(mass: MusicAssistant, track_path: str = TRACK_PATH) -> str | None:
    """
    Return the synced lyrics the library holds for a track.

    :param mass: The server whose library to read.
    :param track_path: The path of the track in its source.
    """
    track = await mass.music.tracks.get_library_item_by_prov_id(track_path, INSTANCE_ID)
    assert track is not None
    return track.metadata.lrc_lyrics


@contextmanager
def _failing_lyrics_reads(provider: LocalFileSystemProvider) -> Iterator[None]:
    """
    Make every read of a lyrics file of the given source fail, as a dropped connection would.

    :param provider: The source whose lyrics files fail to read.
    """
    read_file = provider._read_file

    async def _read_file(path: str) -> bytes:
        if path.endswith(".lrc"):
            raise ProviderUnavailableError("WebDAV request timed out")
        return await read_file(path)

    with patch.object(provider, "_read_file", new=_read_file):
        yield


@contextmanager
def _walk_failing_on(path: str) -> Iterator[None]:
    """
    Make the walk of a sync fail to read one file, which leaves its scan incomplete.

    :param path: The path of the file in its source.
    """

    def _walk(*args: Any, **kwargs: Any) -> Iterator[FileSystemItem]:
        for item in recursive_iter(*args, **kwargs):
            if item.relative_path == path:
                kwargs["scan_errors"].record_entry_error(OSError(errno.EIO, "i/o error"), path)
                continue
            yield item

    with patch(WALK_TARGET, new=_walk):
        yield


@pytest.mark.parametrize("lyrics_file", ["First Song.lrc", "First Song.LRC"])
async def test_a_lyrics_file_added_after_a_sync_is_read_on_the_next_sync(
    mass: MusicAssistant, tmp_path: Path, lyrics_file: str
) -> None:
    """A .lrc file that comes next to a track already in the library is read once."""
    music = tmp_path / "music"
    _write(music / TRACK_PATH, b"dummy audio", 1_900_000_000)
    provider = await _load_provider(mass, music)
    await _sync(provider)
    assert await _stored_lyrics(mass) is None

    _write(
        music / TRACK_PATH.replace("First Song.mp3", lyrics_file),
        LYRICS.encode(),
        1_950_000_000,
    )

    assert await _sync(provider) == 1
    assert await _stored_lyrics(mass) == LYRICS
    # read once: the next sync finds nothing new
    assert await _sync(provider) == 0


async def test_an_enhanced_lyrics_file_provides_word_timings(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """Enhanced LRC word timings from a sidecar reach the stored track metadata."""
    music = tmp_path / "music"
    _write(music / TRACK_PATH, b"dummy audio", 1_900_000_000)
    _write(
        music / TRACK_PATH.replace(".mp3", ".lrc"),
        ENHANCED_LYRICS.encode(),
        1_900_000_000,
    )
    provider = await _load_provider(mass, music)
    await _sync(provider)

    track = await mass.music.tracks.get_library_item_by_prov_id(TRACK_PATH, INSTANCE_ID)
    assert track is not None
    assert track.metadata.lrc_lyrics == "[00:01.00]First line\n[00:03.00]Second line"
    documents = track.metadata.word_lyrics
    assert documents is not None
    assert len(documents) == 1
    lines = documents[0].lines
    assert [line.text for line in lines] == ["First line", "Second line"]
    assert [line.start for line in lines] == [1.0, 3.0]
    assert lines[0].words is not None
    assert [(word.text, word.start) for word in lines[0].words] == [
        ("First ", 1.0),
        ("line", 1.5),
    ]


async def test_a_changed_lyrics_file_is_read_on_the_next_sync(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """An edited .lrc file replaces the lyrics of its track, also when the track did not change."""
    music = tmp_path / "music"
    lyrics_path = music / TRACK_PATH.replace(".mp3", ".lrc")
    _write(music / TRACK_PATH, b"dummy audio", 1_900_000_000)
    _write(lyrics_path, LYRICS.encode(), 1_900_000_000)
    provider = await _load_provider(mass, music)
    await _sync(provider)
    assert await _stored_lyrics(mass) == LYRICS

    _write(lyrics_path, OTHER_LYRICS.encode(), 2_000_000_000)

    assert await _sync(provider) == 1
    assert await _stored_lyrics(mass) == OTHER_LYRICS
    assert await _sync(provider) == 0


@pytest.mark.parametrize(
    ("synced_lyrics", "expected"),
    [(None, None), (TAG_LYRICS, "[00:03.00]From the tags")],
    ids=["no lyrics in the tags", "synced lyrics in the tags"],
)
async def test_a_removed_lyrics_file_drops_its_lyrics_on_the_next_sync(
    mass: MusicAssistant,
    tmp_path: Path,
    synced_lyrics: list[tuple[str, int]] | None,
    expected: str | None,
) -> None:
    """A .lrc file wins over the synced lyrics in the tags until it is removed."""
    music = tmp_path / "music"
    lyrics_path = music / TRACK_PATH.replace(".mp3", ".lrc")
    _write(music / TRACK_PATH, b"dummy audio", 1_900_000_000)
    _write(lyrics_path, LYRICS.encode(), 1_900_000_000)
    provider = await _load_provider(mass, music)
    await _sync(provider, synced_lyrics)
    assert await _stored_lyrics(mass) == LYRICS

    lyrics_path.unlink()

    assert await _sync(provider, synced_lyrics) == 1
    assert await _stored_lyrics(mass) == expected
    assert await _sync(provider, synced_lyrics) == 0


@pytest.mark.parametrize(
    ("lyrics", "encoding"),
    [
        ("[00:01.00]这是我们这首歌的第一行\n[00:05.00]这是我们这首歌的第二行", "gbk"),
        (
            "[00:01.00]Это первая строка нашей песни\n[00:05.00]Это вторая строка нашей песни",
            "cp1251",
        ),
        (LYRICS, "utf-8-sig"),
    ],
    ids=["gbk", "cp1251", "utf-8 with byte order mark"],
)
async def test_a_lyrics_file_is_decoded_in_its_own_charset(
    mass: MusicAssistant, tmp_path: Path, lyrics: str, encoding: str
) -> None:
    """A .lrc file that is not plain UTF-8 still gives its track the lyrics as written."""
    music = tmp_path / "music"
    _write(music / TRACK_PATH, b"dummy audio", 1_900_000_000)
    _write(music / TRACK_PATH.replace(".mp3", ".lrc"), lyrics.encode(encoding), 1_900_000_000)
    provider = await _load_provider(mass, music)

    await _sync(provider)

    assert await _stored_lyrics(mass) == lyrics


async def test_a_track_with_an_upper_case_extension_gets_its_lyrics_file(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """The lyrics file of "Song.MP3" is "Song.lrc"."""
    music = tmp_path / "music"
    track_path = TRACK_PATH.replace(".mp3", ".MP3")
    _write(music / track_path, b"dummy audio", 1_900_000_000)
    _write(music / TRACK_PATH.replace(".mp3", ".lrc"), LYRICS.encode(), 1_900_000_000)
    provider = await _load_provider(mass, music)

    await _sync(provider)

    assert await _stored_lyrics(mass, track_path) == LYRICS


@pytest.mark.parametrize("lyrics_file", ["First Song.lrc", "First Song.LRC"])
async def test_reading_a_track_outside_a_sync_leaves_its_new_lyrics_file_to_the_sync(
    mass: MusicAssistant, tmp_path: Path, lyrics_file: str
) -> None:
    """A track read outside a sync gets its new .lrc file, and the next sync still stores it."""
    music = tmp_path / "music"
    _write(music / TRACK_PATH, b"dummy audio", 1_900_000_000)
    provider = await _load_provider(mass, music)
    await _sync(provider)
    _write(
        music / TRACK_PATH.replace("First Song.mp3", lyrics_file),
        LYRICS.encode(),
        1_950_000_000,
    )

    with patch(PARSE_TAGS_TARGET, new=AsyncMock(side_effect=_tags(None))):
        track = await provider.get_track(TRACK_PATH)

    assert track.metadata.lrc_lyrics == LYRICS
    assert await _sync(provider) == 1
    assert await _stored_lyrics(mass) == LYRICS


@pytest.mark.parametrize("new_lyrics", [OTHER_LYRICS, None], ids=["changed", "removed"])
async def test_a_lyrics_file_change_waits_for_its_track_to_be_stored(
    mass: MusicAssistant, tmp_path: Path, new_lyrics: str | None
) -> None:
    """A sync that fails to store the track of a changed .lrc file leaves it to the next sync."""
    music = tmp_path / "music"
    lyrics_path = music / TRACK_PATH.replace(".mp3", ".lrc")
    _write(music / TRACK_PATH, b"dummy audio", 1_900_000_000)
    _write(lyrics_path, LYRICS.encode(), 1_900_000_000)
    provider = await _load_provider(mass, music)
    await _sync(provider)
    if new_lyrics is None:
        lyrics_path.unlink()
    else:
        _write(lyrics_path, new_lyrics.encode(), 2_000_000_000)

    store = AsyncMock(side_effect=RuntimeError("database is locked"))
    with patch.object(provider, "_add_track_to_library", new=store):
        assert await _sync(provider) == 1
    assert await _stored_lyrics(mass) == LYRICS

    assert await _sync(provider) == 1
    assert await _stored_lyrics(mass) == new_lyrics
    assert await _sync(provider) == 0


async def test_a_lyrics_file_that_fails_to_read_is_read_again_on_the_next_sync(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """A .lrc file whose download fails during a sync is read again once the source is back."""
    music = tmp_path / "music"
    _write(music / TRACK_PATH, b"dummy audio", 1_900_000_000)
    provider = await _load_provider(mass, music)
    await _sync(provider)
    _write(music / TRACK_PATH.replace(".mp3", ".lrc"), LYRICS.encode(), 1_950_000_000)

    with _failing_lyrics_reads(provider):
        assert await _sync(provider) == 1
    assert await _stored_lyrics(mass) is None

    assert await _sync(provider) == 1
    assert await _stored_lyrics(mass) == LYRICS
    assert await _sync(provider) == 0


async def test_a_track_that_fails_to_resolve_leaves_its_lyrics_file_to_the_next_sync(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """A track the source cannot reach skips only its new .lrc file, until the next sync."""
    music = tmp_path / "music"
    other_track_path = "The Band/Second Album/Other Song.mp3"
    _write(music / TRACK_PATH, b"dummy audio", 1_900_000_000)
    _write(music / other_track_path, b"dummy audio", 1_900_000_000)
    provider = await _load_provider(mass, music)
    await _sync(provider)
    _write(music / TRACK_PATH.replace(".mp3", ".lrc"), LYRICS.encode(), 1_950_000_000)
    _write(music / other_track_path.replace(".mp3", ".lrc"), OTHER_LYRICS.encode(), 1_950_000_000)
    resolve = provider.resolve

    async def _resolve(file_path: str) -> FileSystemItem:
        if file_path == TRACK_PATH:
            raise ProviderUnavailableError("WebDAV request timed out")
        return await resolve(file_path)

    with patch.object(provider, "resolve", new=_resolve):
        assert await _sync(provider) == 1
    assert await _stored_lyrics(mass, other_track_path) == OTHER_LYRICS
    assert await _stored_lyrics(mass) is None

    assert await _sync(provider) == 1
    assert await _stored_lyrics(mass) == LYRICS
    assert await _sync(provider) == 0


async def test_a_recorded_lyrics_file_that_fails_to_read_is_read_again_on_the_next_sync(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """A changed track whose unchanged .lrc file fails to read gets its lyrics on the next sync."""
    music = tmp_path / "music"
    _write(music / TRACK_PATH, b"dummy audio", 1_900_000_000)
    _write(music / TRACK_PATH.replace(".mp3", ".lrc"), LYRICS.encode(), 1_900_000_000)
    provider = await _load_provider(mass, music)
    await _sync(provider)
    _write(music / TRACK_PATH, b"new dummy audio", 2_000_000_000)

    with _failing_lyrics_reads(provider):
        assert await _sync(provider) == 1
    assert await _stored_lyrics(mass) is None

    assert await _sync(provider) == 1
    assert await _stored_lyrics(mass) == LYRICS
    assert await _sync(provider) == 0


async def test_a_track_read_after_an_incomplete_walk_still_gets_its_lyrics_file(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """A changed track gets its .lrc file also when the walk of the sync failed on that file."""
    music = tmp_path / "music"
    lyrics_path = TRACK_PATH.replace(".mp3", ".lrc")
    _write(music / TRACK_PATH, b"dummy audio", 1_900_000_000)
    _write(music / lyrics_path, LYRICS.encode(), 1_900_000_000)
    provider = await _load_provider(mass, music)
    await _sync(provider)
    _write(music / TRACK_PATH, b"new dummy audio", 2_000_000_000)

    with _walk_failing_on(lyrics_path):
        assert await _sync(provider) == 1

    assert await _stored_lyrics(mass) == LYRICS


async def test_a_lyrics_file_whose_track_the_walk_missed_waits_for_a_complete_walk(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """A new .lrc file seen by a walk that failed on its track is read once a walk sees both."""
    music = tmp_path / "music"
    _write(music / TRACK_PATH, b"dummy audio", 1_900_000_000)
    provider = await _load_provider(mass, music)
    await _sync(provider)
    _write(music / TRACK_PATH.replace(".mp3", ".lrc"), LYRICS.encode(), 1_950_000_000)

    with _walk_failing_on(TRACK_PATH):
        assert await _sync(provider) == 0

    assert await _sync(provider) == 1
    assert await _stored_lyrics(mass) == LYRICS
    assert await _sync(provider) == 0


async def test_a_lyrics_file_removed_with_its_track_leaves_nothing_behind(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """Removing a track together with its .lrc file leaves no lyrics change to later syncs."""
    music = tmp_path / "music"
    lyrics_path = music / TRACK_PATH.replace(".mp3", ".lrc")
    _write(music / TRACK_PATH, b"dummy audio", 1_900_000_000)
    _write(lyrics_path, LYRICS.encode(), 1_900_000_000)
    _write(music / "The Band/Second Album/Other Song.mp3", b"dummy audio", 1_900_000_000)
    provider = await _load_provider(mass, music)
    await _sync(provider)

    (music / TRACK_PATH).unlink()
    lyrics_path.unlink()
    await _sync(provider)

    assert await mass.cache.get_all(INSTANCE_ID, CACHE_CATEGORY_LYRICS_FILES) == {}
