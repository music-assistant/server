"""Tests for the audiobook a Local files source makes of a folder with one file per chapter."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from music_assistant.helpers.tags import AudioTags
from music_assistant.providers.filesystem_local.constants import IsChapterFile
from tests.providers.filesystem_local.conftest import make_provider

if TYPE_CHECKING:
    from music_assistant_models.media_items import Audiobook

    from music_assistant.mass import MusicAssistant

PARSE_TAGS_TARGET = "music_assistant.providers.filesystem_local.async_parse_tags"
BOOK_FOLDER = "Author/Book"


def _make_tags(
    file_name: str, track: int | None, disc: int | None = None, album: str | None = "Book"
) -> AudioTags:
    """
    Build the tags of a chapter file of the book, titled after its path without extension.

    :param file_name: The path of the file in the book folder.
    :param track: The track number of the file, None when the file has no track tag.
    :param disc: The disc number of the file, None when the file has no disc tag.
    :param album: The album tag of the file, None when the file has no album tag.
    """
    tags = {"title": str(Path(file_name).with_suffix(""))}
    if album is not None:
        tags["album"] = album
    if track is not None:
        tags["track"] = str(track)
    if disc is not None:
        tags["disc"] = str(disc)
    return AudioTags(
        raw={},
        sample_rate=44100,
        channels=2,
        bits_per_sample=16,
        format="mp3",
        bit_rate=128,
        duration=60.0,
        tags=tags,
        has_cover_image=False,
        filename=file_name,
    )


async def _parse_folder(
    mass: MusicAssistant, folder: Path, files: dict[str, AudioTags], book_folder: str = BOOK_FOLDER
) -> list[Audiobook]:
    """
    Parse every file of a book folder as an audiobook and return the books they give.

    :param mass: The server the source belongs to.
    :param folder: The folder of the source.
    :param files: The tags of each file in the book folder, by its path in the book folder.
    :param book_folder: The book folder, relative to the folder of the source.
    """
    for name in files:
        (folder / book_folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / book_folder / name).write_bytes(b"dummy audio")
    provider = make_provider(mass, folder)
    provider.cache = MagicMock(get=AsyncMock(return_value=None), set=AsyncMock())

    async def _parse(path: str, _size: int | None = None, **_kwargs: Any) -> AudioTags:
        return files[Path(path).relative_to(folder / book_folder).as_posix()]

    books: list[Audiobook] = []
    with patch(PARSE_TAGS_TARGET, AsyncMock(side_effect=_parse)):
        for name, tags in files.items():
            file_item = await provider.resolve(str(Path(book_folder, name)))
            try:
                books.append(await provider._parse_audiobook(file_item, tags))
            except IsChapterFile:
                continue
    return books


def _chapter_names(book: Audiobook) -> list[str]:
    """
    Return the names of the chapters of a book, in their order.

    :param book: The book.
    """
    return [chapter.name for chapter in book.metadata.chapters or []]


async def test_restarting_track_numbers_give_one_book_in_file_name_order(
    mass_minimal: MusicAssistant, tmp_path: Path
) -> None:
    """Track numbers that restart per part without disc tags give one book in file name order."""
    names = [f"{index:03d} - Part.mp3" for index in range(1, 10)]
    files = {name: _make_tags(name, track=index % 3 + 1) for index, name in enumerate(names)}

    books = await _parse_folder(mass_minimal, tmp_path, files)

    assert [book.item_id for book in books] == [f"{BOOK_FOLDER}/001 - Part.mp3"]
    assert _chapter_names(books[0]) == [Path(name).stem for name in names]


async def test_a_book_on_several_discs_gives_one_book_in_disc_order(
    mass_minimal: MusicAssistant, tmp_path: Path
) -> None:
    """A book on several discs with track numbers per disc gives one book in disc order."""
    files = {
        f"{track:02d} - Disc {disc}.mp3": _make_tags(f"{track:02d} - Disc {disc}.mp3", track, disc)
        for disc in (1, 2, 3)
        for track in (1, 2, 3)
    }

    books = await _parse_folder(mass_minimal, tmp_path, files)

    assert [book.item_id for book in books] == [f"{BOOK_FOLDER}/01 - Disc 1.mp3"]
    assert _chapter_names(books[0]) == [Path(name).stem for name in files]


async def test_unique_track_numbers_order_the_chapters(
    mass_minimal: MusicAssistant, tmp_path: Path
) -> None:
    """Unique track numbers order the chapters of the book, whatever the file names say."""
    files = {
        "a.mp3": _make_tags("a.mp3", track=3),
        "b.mp3": _make_tags("b.mp3", track=1),
        "c.mp3": _make_tags("c.mp3", track=2),
    }

    books = await _parse_folder(mass_minimal, tmp_path, files)

    assert [book.item_id for book in books] == [f"{BOOK_FOLDER}/b.mp3"]
    assert _chapter_names(books[0]) == ["b", "c", "a"]


async def test_files_without_track_tags_follow_the_numbers_in_their_names(
    mass_minimal: MusicAssistant, tmp_path: Path
) -> None:
    """Files without track tags give the chapters in the order of the numbers in their names."""
    files = {f"Part {index}.mp3": _make_tags(f"Part {index}.mp3", None) for index in range(1, 13)}

    books = await _parse_folder(mass_minimal, tmp_path, files)

    assert [book.item_id for book in books] == [f"{BOOK_FOLDER}/Part 1.mp3"]
    assert _chapter_names(books[0]) == [Path(name).stem for name in files]


async def test_restarting_track_numbers_follow_the_numbers_in_the_file_names(
    mass_minimal: MusicAssistant, tmp_path: Path
) -> None:
    """Track numbers that restart per part give the chapters in the numeric order of the names."""
    files = {
        f"Part {part} - {track}.mp3": _make_tags(f"Part {part} - {track}.mp3", track)
        for part in (1, 2, 10)
        for track in (1, 2)
    }

    books = await _parse_folder(mass_minimal, tmp_path, files)

    assert [book.item_id for book in books] == [f"{BOOK_FOLDER}/Part 1 - 1.mp3"]
    assert _chapter_names(books[0]) == [Path(name).stem for name in files]


async def test_disc_folders_give_one_book_in_disc_order(
    mass_minimal: MusicAssistant, tmp_path: Path
) -> None:
    """The disc folders of a book with disc tags give one book in disc and track order."""
    files = {
        f"Disc {disc}/{track:02d}.mp3": _make_tags(f"Disc {disc}/{track:02d}.mp3", track, disc)
        for disc in (1, 2)
        for track in (1, 2, 3)
    }

    books = await _parse_folder(mass_minimal, tmp_path, files)

    assert [book.item_id for book in books] == [f"{BOOK_FOLDER}/Disc 1/01.mp3"]
    assert _chapter_names(books[0]) == [str(Path(name).with_suffix("")) for name in files]


async def test_disc_folders_without_disc_tags_give_one_book_in_folder_order(
    mass_minimal: MusicAssistant, tmp_path: Path
) -> None:
    """Disc folders whose track numbers restart without disc tags give one book in their order."""
    files = {
        f"CD{disc}/{track:02d}.mp3": _make_tags(f"CD{disc}/{track:02d}.mp3", track)
        for disc in (1, 2, 10)
        for track in (1, 2)
    }

    books = await _parse_folder(mass_minimal, tmp_path, files)

    assert [book.item_id for book in books] == [f"{BOOK_FOLDER}/CD1/01.mp3"]
    assert _chapter_names(books[0]) == [str(Path(name).with_suffix("")) for name in files]


async def test_volume_folders_are_books_of_their_own(
    mass_minimal: MusicAssistant, tmp_path: Path
) -> None:
    """The volume folders of a series give a book each, also when their album tags match."""
    files = {
        f"Volume {volume}/{track:02d}.mp3": _make_tags(f"Volume {volume}/{track:02d}.mp3", track)
        for volume in (1, 2)
        for track in (1, 2)
    }

    books = await _parse_folder(mass_minimal, tmp_path, files)

    assert [book.item_id for book in books] == [
        f"{BOOK_FOLDER}/Volume 1/01.mp3",
        f"{BOOK_FOLDER}/Volume 2/01.mp3",
    ]
    assert [_chapter_names(book) for book in books] == [
        ["Volume 1/01", "Volume 1/02"],
        ["Volume 2/01", "Volume 2/02"],
    ]


async def test_a_book_in_disc_folders_without_album_tag_is_named_after_its_folder(
    mass_minimal: MusicAssistant, tmp_path: Path
) -> None:
    """A book in disc folders without album tag takes the name of the folder above its discs."""
    files = {
        f"CD{disc}/{track:02d}.mp3": _make_tags(f"CD{disc}/{track:02d}.mp3", track, album=None)
        for disc in (1, 2)
        for track in (1, 2)
    }

    books = await _parse_folder(mass_minimal, tmp_path, files)

    assert [(book.item_id, book.name) for book in books] == [(f"{BOOK_FOLDER}/CD1/01.mp3", "Book")]
    assert len(_chapter_names(books[0])) == 4


async def test_disc_folders_at_the_root_of_the_source_are_books_of_their_own(
    mass_minimal: MusicAssistant, tmp_path: Path
) -> None:
    """A disc folder at the root of the source has no folder above it to join, so holds a book."""
    files = {
        f"CD{disc}/{track:02d}.mp3": _make_tags(f"CD{disc}/{track:02d}.mp3", track, disc)
        for disc in (1, 2)
        for track in (1, 2)
    }

    books = await _parse_folder(mass_minimal, tmp_path, files, book_folder="")

    assert [book.item_id for book in books] == ["CD1/01.mp3", "CD2/01.mp3"]
    assert [_chapter_names(book) for book in books] == [["CD1/01", "CD1/02"], ["CD2/01", "CD2/02"]]


@pytest.mark.parametrize("with_track_tags", [False, True])
async def test_disc_folders_with_an_album_tag_per_disc_stay_books_of_their_own(
    mass_minimal: MusicAssistant, tmp_path: Path, with_track_tags: bool
) -> None:
    """Disc folders whose files name a different album per disc give a book per disc."""
    files = {
        f"CD{disc}/{track:02d}.mp3": _make_tags(
            f"CD{disc}/{track:02d}.mp3",
            track if with_track_tags else None,
            album=f"Book (Disc {disc})",
        )
        for disc in (1, 2)
        for track in (1, 2)
    }

    books = await _parse_folder(mass_minimal, tmp_path, files)

    assert [(book.item_id, book.name) for book in books] == [
        (f"{BOOK_FOLDER}/CD1/01.mp3", "Book (Disc 1)"),
        (f"{BOOK_FOLDER}/CD2/01.mp3", "Book (Disc 2)"),
    ]
    assert [_chapter_names(book) for book in books] == [["CD1/01", "CD1/02"], ["CD2/01", "CD2/02"]]


async def test_the_first_file_of_a_later_disc_is_a_chapter_after_one_read(
    mass_minimal: MusicAssistant, tmp_path: Path
) -> None:
    """The first file of a later disc is known as a chapter after reading one other file."""
    files = {
        f"CD{disc}/{track:02d}.mp3": _make_tags(f"CD{disc}/{track:02d}.mp3", track, disc)
        for disc in (1, 2, 3)
        for track in (1, 2, 3)
    }
    for name in files:
        (tmp_path / BOOK_FOLDER / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / BOOK_FOLDER / name).write_bytes(b"dummy audio")
    provider = make_provider(mass_minimal, tmp_path)
    parse_tags = AsyncMock(
        side_effect=lambda path, *_args, **_kwargs: files[
            Path(path).relative_to(tmp_path / BOOK_FOLDER).as_posix()
        ]
    )

    with patch(PARSE_TAGS_TARGET, parse_tags):
        file_item = await provider.resolve(f"{BOOK_FOLDER}/CD3/01.mp3")
        with pytest.raises(IsChapterFile):
            await provider._parse_audiobook(file_item, files["CD3/01.mp3"])

    assert parse_tags.await_count == 1
