"""Tests for the library sync of a Local files source with audiobooks."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, PropertyMock, patch

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import InvalidDataError
from music_assistant_models.media_items import Audiobook, ProviderMapping

from music_assistant.constants import CONF_PROVIDERS, DB_TABLE_PROVIDER_MAPPINGS
from music_assistant.helpers.tags import AudioTags
from music_assistant.mass import MusicAssistant
from music_assistant.providers.filesystem_local import LocalFileSystemProvider
from music_assistant.providers.filesystem_local.constants import (
    CONF_AUTHOR_NARRATOR_REPARSE_DONE,
    CONF_CHAPTER_FOLDER_REPARSE_DONE,
    CONF_FILE_NAME_ORDER_REPARSE_DONE,
    CONF_MULTI_BOOK_FOLDER_REPARSE_DONE,
    CONF_REREAD_ALL_FILES_DUE,
    CONF_STALE_REFS_PRUNE_DONE,
)
from music_assistant.providers.filesystem_local.helpers import FileSystemItem

INSTANCE_ID = "filesystem_local--audiobooks"
PARSE_TAGS_TARGET = "music_assistant.providers.filesystem_local.async_parse_tags"
CHAPTER_DURATION = 42.0


def _write_files(folder: Path, *names: str) -> None:
    """
    Create dummy audio files; their tags are supplied by the parse spy.

    :param folder: The folder to write the files in.
    :param names: The file names.
    """
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_bytes(b"dummy audio")


def _change_file(file: Path) -> None:
    """
    Change a file on disk, as retagging it would.

    :param file: The file to change.
    """
    file.write_bytes(b"retagged dummy audio")
    os.utime(file, (2_000_000_000, 2_000_000_000))


async def _parse(path: str, _size: int | None = None, **_kwargs: Any) -> AudioTags:
    """
    Return the tags of a dummy file, derived from its name.

    A file named ``untitled`` has no title tag, and only the files below a ``Tagged Author``
    folder have an author tag.

    An ``.m4b`` file is a book with embedded chapters, a ``partN`` file is chapter N of the
    book named after its folder, any other file is an untagged file of that book. A ``partN``
    file with embedded chapters is an ``.m4b`` named ``partN``. A file in a ``CDn`` folder is
    on disc N of the book named after the folder above it.

    :param path: The absolute path of the file.
    """
    file = Path(path)
    tags: dict[str, Any] = {}
    if "Tagged Author" in file.parts:
        tags["albumartist"] = "Tagged Author"
    if file.stem != "untitled":
        tags["title"] = file.stem
    raw: dict[str, Any] = {}
    book_folder = file.parent
    if book_folder.name.startswith("CD"):
        tags["disc"] = book_folder.name.removeprefix("CD")
        book_folder = book_folder.parent
    if file.suffix == ".m4b" and not file.stem.startswith("part"):
        tags["album"] = file.stem
    else:
        tags["album"] = book_folder.name
        if file.stem.startswith("part"):
            tags["track"] = file.stem.removeprefix("part")
    if file.suffix == ".m4b":
        raw["chapters"] = [{"id": 1, "start_time": "0", "end_time": str(CHAPTER_DURATION)}]
    return AudioTags(
        raw=raw,
        sample_rate=44100,
        channels=2,
        bits_per_sample=16,
        format="mp3",
        bit_rate=128,
        duration=CHAPTER_DURATION,
        tags=tags,
        has_cover_image=False,
        filename=file.name,
    )


async def _load_provider(mass: MusicAssistant, folder: Path) -> LocalFileSystemProvider:
    """
    Load a Local files source with audiobooks on the given folder.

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
            "setup_data": {
                "path": mass.config.encrypt_string(str(folder)),
                "content_type": "audiobooks",
            },
        },
    )
    await mass.load_provider(INSTANCE_ID)
    return cast("LocalFileSystemProvider", mass.get_provider(INSTANCE_ID))


async def _sync(provider: LocalFileSystemProvider) -> tuple[list[str], list[str]]:
    """
    Run a library sync and return the files it read and the books it wrote to the library.

    :param provider: The source to sync.
    """
    audiobooks = provider.mass.music.audiobooks
    with (
        patch(PARSE_TAGS_TARGET, new=AsyncMock(side_effect=_parse)) as parse_tags,
        patch.object(
            audiobooks, "add_item_to_library", wraps=audiobooks.add_item_to_library
        ) as add_item_to_library,
    ):
        await provider.sync_library(MediaType.AUDIOBOOK)
    read = {
        Path(call.args[0]).relative_to(provider.base_path) for call in parse_tags.await_args_list
    }
    added = [call.args[0].item_id for call in add_item_to_library.await_args_list]
    return sorted(str(path) for path in read), sorted(added)


async def _library_mappings(mass: MusicAssistant) -> list[str]:
    """
    Return the files the audiobooks in the library are mapped to.

    :param mass: The server that holds the library.
    """
    return sorted(
        mapping.item_id
        for audiobook in await mass.music.audiobooks.library_items()
        for mapping in audiobook.provider_mappings
    )


async def _store_book_for_chapter_file(
    mass: MusicAssistant, book_file: str, chapter_file: str
) -> None:
    """
    Store a book for a chapter file of a multi-file book, next to the book of its first file.

    :param mass: The server that holds the library.
    :param book_file: The file the multi-file book is stored for.
    :param chapter_file: The chapter file to store a book for.
    """
    audiobook = await mass.music.audiobooks.get_library_item_by_prov_id(book_file, INSTANCE_ID)
    assert audiobook is not None
    folder_signature = next(iter(audiobook.provider_mappings)).details
    await mass.music.audiobooks.add_item_to_library(
        Audiobook(
            item_id=chapter_file,
            provider=INSTANCE_ID,
            name=f"{audiobook.name} part 2",
            provider_mappings={
                ProviderMapping(
                    item_id=chapter_file,
                    provider_domain="filesystem_local",
                    provider_instance=INSTANCE_ID,
                    details=folder_signature,
                    in_library=True,
                )
            },
        )
    )


async def test_a_second_sync_reads_no_chapter_file(mass: MusicAssistant, tmp_path: Path) -> None:
    """A sync without changes on disk reads no file and writes no book."""
    _write_files(tmp_path / "Author" / "Book", "part1.mp3", "part2.mp3", "part3.mp3")
    _write_files(tmp_path / "Author", "Single A.m4b", "Single B.m4b")
    provider = await _load_provider(mass, tmp_path)

    _, added = await _sync(provider)
    assert added == ["Author/Book/part1.mp3", "Author/Single A.m4b", "Author/Single B.m4b"]

    read, added = await _sync(provider)
    assert read == []
    assert added == []
    assert await _library_mappings(mass) == [
        "Author/Book/part1.mp3",
        "Author/Single A.m4b",
        "Author/Single B.m4b",
    ]


async def test_a_changed_chapter_refreshes_its_audiobook(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """A changed or added chapter file makes the next sync refresh its own book only."""
    book = tmp_path / "Author" / "Book"
    _write_files(book, "part1.mp3", "part2.mp3", "part3.mp3")
    _write_files(tmp_path / "Author", "Single.m4b")
    provider = await _load_provider(mass, tmp_path)
    await _sync(provider)

    _change_file(book / "part2.mp3")
    _write_files(book, "part4.mp3")
    _, added = await _sync(provider)

    assert added == ["Author/Book/part1.mp3"]
    audiobook = await mass.music.audiobooks.get_library_item_by_prov_id(
        "Author/Book/part1.mp3", INSTANCE_ID
    )
    assert audiobook is not None
    assert audiobook.duration == 4 * CHAPTER_DURATION
    assert len(audiobook.metadata.chapters or []) == 4


@pytest.mark.parametrize("image_name", ["cover.jpg", "Book Title.jpg"])
async def test_new_artwork_refreshes_its_audiobook(
    mass: MusicAssistant, tmp_path: Path, image_name: str
) -> None:
    """Artwork added to the folder of a multi-file book reaches the library on the next sync."""
    book = tmp_path / "Author" / "Book"
    _write_files(book, "part1.mp3", "part2.mp3")
    provider = await _load_provider(mass, tmp_path)
    await _sync(provider)

    (book / image_name).write_bytes(b"dummy image")
    _, added = await _sync(provider)

    assert added == ["Author/Book/part1.mp3"]
    audiobook = await mass.music.audiobooks.get_library_item_by_prov_id(
        "Author/Book/part1.mp3", INSTANCE_ID
    )
    assert audiobook is not None
    assert audiobook.image is not None
    assert audiobook.image.path.startswith(f"Author/Book/{image_name}")


async def test_a_book_split_over_files_with_embedded_chapters_reads_no_part_again(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """A book whose first part has embedded chapters still takes the other parts as chapters."""
    _write_files(tmp_path / "Author" / "Book", "part1.m4b", "part2.mp3")
    provider = await _load_provider(mass, tmp_path)
    await _sync(provider)

    read, added = await _sync(provider)

    assert read == []
    assert added == []


async def test_a_refreshed_multi_file_book_is_read_once_more(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """A multi-file book refreshed by hand is read once more by the next sync, then skipped."""
    _write_files(tmp_path / "Author" / "Book", "part1.mp3", "part2.mp3")
    provider = await _load_provider(mass, tmp_path)
    await _sync(provider)
    audiobook = await mass.music.audiobooks.get_library_item_by_prov_id(
        "Author/Book/part1.mp3", INSTANCE_ID
    )
    assert audiobook is not None
    with patch(PARSE_TAGS_TARGET, new=AsyncMock(side_effect=_parse)):
        await mass.music.refresh_item(audiobook)

    _, added = await _sync(provider)
    assert added == ["Author/Book/part1.mp3"]

    read, added = await _sync(provider)
    assert read == []
    assert added == []


async def test_a_new_book_next_to_single_file_books_adds_only_that_book(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """A book added to a folder of books with embedded chapters leaves the others untouched."""
    _write_files(tmp_path / "Author", "Single A.m4b", "Single B.m4b")
    provider = await _load_provider(mass, tmp_path)
    await _sync(provider)

    _write_files(tmp_path / "Author", "Single C.m4b")
    _, added = await _sync(provider)

    assert added == ["Author/Single C.m4b"]


async def test_a_file_that_became_a_chapter_leaves_the_library(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """A book stored for a file that is now a chapter of another book is removed."""
    book = tmp_path / "Author" / "Untagged"
    _write_files(book, "b.mp3", "c.mp3")
    provider = await _load_provider(mass, tmp_path)
    await _sync(provider)
    assert await _library_mappings(mass) == ["Author/Untagged/b.mp3"]

    # without track tags, the first file by name holds the book
    _write_files(book, "a.mp3")
    await _sync(provider)

    assert await _library_mappings(mass) == ["Author/Untagged/a.mp3"]
    read, _ = await _sync(provider)
    assert read == []


async def test_a_book_that_became_a_chapter_makes_way_for_the_whole_book(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """A part stored as a book of its own gives its library item to the book of all parts."""
    book = tmp_path / "Tagged Author" / "Book"
    _write_files(book, "part4.m4b")
    provider = await _load_provider(mass, tmp_path)
    await _sync(provider)
    stored_book = await mass.music.audiobooks.get_library_item_by_prov_id(
        "Tagged Author/Book/part4.m4b", INSTANCE_ID
    )
    assert stored_book is not None
    assert stored_book.duration == CHAPTER_DURATION

    _write_files(book, "part1.mp3", "part2.mp3", "part3.mp3")
    # the second sync proves that the book stays as it is
    for _ in range(2):
        await _sync(provider)
        assert len(await mass.music.audiobooks.library_items()) == 1
        audiobook = await mass.music.audiobooks.get_library_item(stored_book.item_id)
        assert audiobook.duration == 4 * CHAPTER_DURATION
        assert [chapter.name for chapter in audiobook.metadata.chapters or []] == [
            "part1",
            "part2",
            "part3",
            "part4",
        ]
        assert [mapping.item_id for mapping in audiobook.provider_mappings] == [
            "Tagged Author/Book/part1.mp3"
        ]

    read, _ = await _sync(provider)
    assert read == []


async def test_a_first_part_with_embedded_chapters_gets_the_later_parts(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """A first part stored as a book of its own takes the parts that arrive later as chapters."""
    book = tmp_path / "Author" / "Book"
    _write_files(book, "part1.m4b")
    provider = await _load_provider(mass, tmp_path)
    await _sync(provider)

    _write_files(book, "part2.m4b", "part3.m4b")
    _, added = await _sync(provider)

    assert added == ["Author/Book/part1.m4b"]
    assert await _library_mappings(mass) == ["Author/Book/part1.m4b"]
    audiobook = await mass.music.audiobooks.get_library_item_by_prov_id(
        "Author/Book/part1.m4b", INSTANCE_ID
    )
    assert audiobook is not None
    assert audiobook.duration == 3 * CHAPTER_DURATION
    assert len(audiobook.metadata.chapters or []) == 3

    read, _ = await _sync(provider)
    assert read == []


async def test_a_book_that_became_a_chapter_is_removed_after_an_incomplete_scan(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """A folder that can not be read does not keep a chapter in the library as its own book."""
    book = tmp_path / "Tagged Author" / "Book"
    _write_files(book, "part2.m4b")
    provider = await _load_provider(mass, tmp_path)
    await _sync(provider)

    _write_files(book, "part1.mp3")
    with patch(
        "music_assistant.providers.filesystem_local.ScanErrors.incomplete",
        new=PropertyMock(return_value=True),
    ):
        await _sync(provider)

    assert await _library_mappings(mass) == ["Tagged Author/Book/part1.mp3"]
    audiobook = await mass.music.audiobooks.get_library_item_by_prov_id(
        "Tagged Author/Book/part1.mp3", INSTANCE_ID
    )
    assert audiobook is not None
    assert audiobook.duration == 2 * CHAPTER_DURATION


async def test_a_failed_read_of_a_changed_file_is_reported_by_the_recheck(
    mass: MusicAssistant, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A new file that can not be read during the recheck is reported, the others still count."""
    book = tmp_path / "Author" / "Book"
    _write_files(book, "part3.m4b")
    provider = await _load_provider(mass, tmp_path)
    await _sync(provider)
    _write_files(book, "part1.mp3", "part2.mp3")
    recheck, parse_tags = provider._recheck_audiobooks, provider._parse_tags
    failed: list[str] = []

    async def _fail_once(item: FileSystemItem) -> AudioTags:
        if item.filename == "part1.mp3" and not failed:
            failed.append(item.filename)
            raise InvalidDataError("no result in time")
        return await parse_tags(item)

    async def _recheck(*args: Any) -> None:
        with patch.object(provider, "_parse_tags", new=_fail_once):
            await recheck(*args)

    with (
        patch.object(provider, "_recheck_audiobooks", new=_recheck),
        patch(
            "music_assistant.providers.filesystem_local.report_current_task_failure"
        ) as report_failure,
    ):
        await _sync(provider)

    assert failed == ["part1.mp3"]
    assert "Error processing Author/Book/part1.mp3 - no result in time" in caplog.text
    report_failure.assert_called_once_with(
        "Failed to process Author/Book/part1.mp3: no result in time"
    )
    assert await _library_mappings(mass) == ["Author/Book/part1.mp3"]


@pytest.mark.parametrize(
    ("stored_file", "new_files"),
    [
        # listed as a chapter of the new book, but a book of its own by its own tags
        ("untitled.m4b", ["a.mp3", "b.mp3"]),
        # has the name of the new book, but one part does not make a book of several files
        ("Author.m4b", ["part1.mp3"]),
    ],
)
async def test_a_book_of_its_own_stays_next_to_a_new_book(
    mass: MusicAssistant, tmp_path: Path, stored_file: str, new_files: list[str]
) -> None:
    """A stored book with embedded chapters stays when loose files next to it become a book."""
    _write_files(tmp_path / "Author", stored_file)
    provider = await _load_provider(mass, tmp_path)
    await _sync(provider)

    _write_files(tmp_path / "Author", *new_files)
    _, added = await _sync(provider)

    assert added == [f"Author/{new_files[0]}"]
    assert await _library_mappings(mass) == sorted(
        [f"Author/{stored_file}", f"Author/{new_files[0]}"]
    )


@pytest.mark.parametrize("track", [None, "1"])
async def test_a_new_book_reads_the_books_next_to_it_at_most_once(
    mass: MusicAssistant, tmp_path: Path, track: str | None
) -> None:
    """A new book in a folder of single-file books makes the sync read no other book twice."""
    folder = tmp_path / "Books"
    stored_books = [f"Book {number}.m4b" for number in range(30)]
    _write_files(folder, *stored_books)
    provider = await _load_provider(mass, tmp_path)

    async def _parse_with_track(path: str, size: int | None = None, **kwargs: Any) -> AudioTags:
        tags = await _parse(path, size, **kwargs)
        if track:
            tags.tags["track"] = track
        return tags

    with patch(PARSE_TAGS_TARGET, new=AsyncMock(side_effect=_parse_with_track)) as parse_tags:
        await provider.sync_library(MediaType.AUDIOBOOK)
        parse_tags.reset_mock()
        _write_files(folder, "New Book.m4b")
        await provider.sync_library(MediaType.AUDIOBOOK)

    read = [Path(call.args[0]).name for call in parse_tags.await_args_list]
    assert "New Book.m4b" in read
    # reading the new book looks for its chapter files once, the other books add nothing to that
    assert len([name for name in read if name != "New Book.m4b"]) <= len(stored_books)
    assert len(await _library_mappings(mass)) == len(stored_books) + 1


async def test_a_multi_file_book_from_an_earlier_version_is_read_once(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """A multi-file book stored before folder signatures existed is read once more, then skipped."""
    book = tmp_path / "Author" / "Book"
    _write_files(book, "part1.mp3", "part2.mp3")
    _write_files(tmp_path / "Author", "Single.m4b")
    provider = await _load_provider(mass, tmp_path)
    await _sync(provider)
    # what an install that synced before folder signatures existed has stored
    await mass.music.database.update(
        DB_TABLE_PROVIDER_MAPPINGS,
        {"provider_instance": INSTANCE_ID, "provider_item_id": "Author/Book/part1.mp3"},
        {"details": str(int((book / "part1.mp3").stat().st_mtime))},
    )
    mass.config.set_raw_provider_config_value(INSTANCE_ID, CONF_CHAPTER_FOLDER_REPARSE_DONE, False)

    _, added = await _sync(provider)
    assert added == ["Author/Book/part1.mp3"]

    read, added = await _sync(provider)
    assert read == []
    assert added == []


async def test_the_books_stored_for_chapter_files_are_removed_once(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """The one-time cleanup reads a folder with several books again and keeps only its book."""
    _write_files(tmp_path / "Author" / "Book", "part1.mp3", "part2.mp3", "part3.mp3")
    _write_files(tmp_path / "Author" / "Other", "part1.mp3", "part2.mp3")
    provider = await _load_provider(mass, tmp_path)
    await _sync(provider)
    # what an earlier version could store for a book whose track numbers restart per part
    await _store_book_for_chapter_file(mass, "Author/Book/part1.mp3", "Author/Book/part2.mp3")

    read, _ = await _sync(provider)
    assert read == []
    assert await _library_mappings(mass) == [
        "Author/Book/part1.mp3",
        "Author/Book/part2.mp3",
        "Author/Other/part1.mp3",
    ]

    mass.config.set_raw_provider_config_value(
        INSTANCE_ID, CONF_MULTI_BOOK_FOLDER_REPARSE_DONE, False
    )
    read, added = await _sync(provider)
    assert read == ["Author/Book/part1.mp3", "Author/Book/part2.mp3", "Author/Book/part3.mp3"]
    assert added == ["Author/Book/part1.mp3"]
    assert await _library_mappings(mass) == ["Author/Book/part1.mp3", "Author/Other/part1.mp3"]
    assert len(await mass.music.audiobooks.library_items()) == 2

    read, _ = await _sync(provider)
    assert read == []


async def test_books_in_plain_file_name_order_are_reordered_once(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """The one-time reorder reads a book whose file names sort differently by number again."""
    _write_files(tmp_path / "Author" / "Book", "Chapter 1.mp3", "Chapter 2.mp3", "Chapter 10.mp3")
    _write_files(tmp_path / "Author" / "Other", "a.mp3", "b.mp3")
    provider = await _load_provider(mass, tmp_path)
    # what an earlier version stored, which ordered the files by their plain names
    with patch("music_assistant.providers.filesystem_local.natural_sort_key", new=str.lower):
        await _sync(provider)
    audiobook = await mass.music.audiobooks.get_library_item_by_prov_id(
        "Author/Book/Chapter 1.mp3", INSTANCE_ID
    )
    assert audiobook is not None
    assert [chapter.name for chapter in audiobook.metadata.chapters or []] == [
        "Chapter 1",
        "Chapter 10",
        "Chapter 2",
    ]

    mass.config.set_raw_provider_config_value(INSTANCE_ID, CONF_FILE_NAME_ORDER_REPARSE_DONE, False)
    read, added = await _sync(provider)
    assert read == [
        "Author/Book/Chapter 1.mp3",
        "Author/Book/Chapter 10.mp3",
        "Author/Book/Chapter 2.mp3",
    ]
    assert added == ["Author/Book/Chapter 1.mp3"]
    audiobook = await mass.music.audiobooks.get_library_item_by_prov_id(
        "Author/Book/Chapter 1.mp3", INSTANCE_ID
    )
    assert audiobook is not None
    assert [chapter.name for chapter in audiobook.metadata.chapters or []] == [
        "Chapter 1",
        "Chapter 2",
        "Chapter 10",
    ]

    read, _ = await _sync(provider)
    assert read == []


async def test_the_books_stored_for_disc_folders_become_one_book(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """The books an earlier version stored for the disc folders of a book become one book."""
    book = tmp_path / "Author" / "Book"
    _write_files(book / "CD1", "part1.mp3", "part2.mp3", "part3.mp3")
    _write_files(book / "CD2", "part1.mp3", "part2.mp3", "part3.mp3")
    provider = await _load_provider(mass, tmp_path)
    # what an earlier version stored, which made a book of each disc folder
    with patch(
        "music_assistant.providers.filesystem_local.get_audiobook_folder", new=lambda folder: folder
    ):
        await _sync(provider)
    assert await _library_mappings(mass) == [
        "Author/Book/CD1/part1.mp3",
        "Author/Book/CD2/part1.mp3",
    ]
    first_disc_book = await mass.music.audiobooks.get_library_item_by_prov_id(
        "Author/Book/CD1/part1.mp3", INSTANCE_ID
    )
    assert first_disc_book is not None

    read, added = await _sync(provider)
    assert read == [
        f"Author/Book/{disc}/{part}.mp3"
        for disc in ("CD1", "CD2")
        for part in ("part1", "part2", "part3")
    ]
    assert added == ["Author/Book/CD1/part1.mp3"]
    assert await _library_mappings(mass) == ["Author/Book/CD1/part1.mp3"]
    audiobook = await mass.music.audiobooks.get_library_item_by_prov_id(
        "Author/Book/CD1/part1.mp3", INSTANCE_ID
    )
    assert audiobook is not None
    assert audiobook.item_id == first_disc_book.item_id
    assert audiobook.duration == 6 * CHAPTER_DURATION
    assert len(audiobook.metadata.chapters or []) == 6
    assert len(await mass.music.audiobooks.library_items()) == 1

    read, _ = await _sync(provider)
    assert read == []


async def test_a_changed_file_on_a_later_disc_refreshes_its_audiobook(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """A changed or added file in a later disc folder refreshes the book of the first disc."""
    book = tmp_path / "Author" / "Book"
    _write_files(book / "CD1", "part1.mp3", "part2.mp3")
    _write_files(book / "CD2", "part1.mp3", "part2.mp3")
    provider = await _load_provider(mass, tmp_path)
    _, added = await _sync(provider)
    assert added == ["Author/Book/CD1/part1.mp3"]

    _change_file(book / "CD2" / "part2.mp3")
    _write_files(book / "CD2", "part3.mp3")
    _, added = await _sync(provider)

    assert added == ["Author/Book/CD1/part1.mp3"]
    audiobook = await mass.music.audiobooks.get_library_item_by_prov_id(
        "Author/Book/CD1/part1.mp3", INSTANCE_ID
    )
    assert audiobook is not None
    assert audiobook.duration == 5 * CHAPTER_DURATION
    assert len(audiobook.metadata.chapters or []) == 5


async def test_artwork_above_the_disc_folders_reaches_the_audiobook(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """Artwork added to the folder above the disc folders of a book reaches the library."""
    book = tmp_path / "Author" / "Book"
    _write_files(book / "CD1", "part1.mp3", "part2.mp3")
    _write_files(book / "CD2", "part1.mp3", "part2.mp3")
    provider = await _load_provider(mass, tmp_path)
    await _sync(provider)

    (book / "cover.jpg").write_bytes(b"dummy image")
    _, added = await _sync(provider)

    assert added == ["Author/Book/CD1/part1.mp3"]
    audiobook = await mass.music.audiobooks.get_library_item_by_prov_id(
        "Author/Book/CD1/part1.mp3", INSTANCE_ID
    )
    assert audiobook is not None
    assert audiobook.image is not None
    assert audiobook.image.path.startswith("Author/Book/cover.jpg")


async def test_a_forced_reparse_reads_every_book_again(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """The one-time reparse that promotes authors and narrators to artists reads every book."""
    _write_files(tmp_path / "Author" / "Book", "part1.mp3", "part2.mp3")
    _write_files(tmp_path / "Author", "Single.m4b")
    provider = await _load_provider(mass, tmp_path)
    await _sync(provider)
    mass.config.set_raw_provider_config_value(INSTANCE_ID, CONF_AUTHOR_NARRATOR_REPARSE_DONE, False)

    _, added = await _sync(provider)

    assert added == ["Author/Book/part1.mp3", "Author/Single.m4b"]


async def test_reading_all_files_again_reads_every_book_once(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """A sync that has to read all files again reads every unchanged book, the next one none."""
    _write_files(tmp_path / "Author" / "Book", "part1.mp3", "part2.mp3")
    _write_files(tmp_path / "Author", "Single.m4b")
    provider = await _load_provider(mass, tmp_path)
    await _sync(provider)
    mass.config.set_raw_provider_config_value(INSTANCE_ID, CONF_REREAD_ALL_FILES_DUE, True)

    read, added = await _sync(provider)
    assert read == ["Author/Book/part1.mp3", "Author/Book/part2.mp3", "Author/Single.m4b"]
    assert added == ["Author/Book/part1.mp3", "Author/Single.m4b"]

    _, added = await _sync(provider)
    assert added == []


async def test_the_stale_refs_prune_runs_once(mass: MusicAssistant, tmp_path: Path) -> None:
    """The prune of dead album and artist links runs after the first complete sync only."""
    _write_files(tmp_path / "Author", "Single.m4b")
    provider = await _load_provider(mass, tmp_path)

    with patch.object(
        provider, "_prune_all_missing_local_refs", new=AsyncMock(return_value=True)
    ) as prune:
        await _sync(provider)
        await _sync(provider)

    prune.assert_awaited_once()
    assert mass.config.get_raw_provider_config_value(INSTANCE_ID, CONF_STALE_REFS_PRUNE_DONE)
