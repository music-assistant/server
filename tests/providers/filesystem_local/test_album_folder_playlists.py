"""Tests for ignoring the playlists that sit in an album folder next to its tracks."""

from __future__ import annotations

import asyncio
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import MediaType

from music_assistant.providers.filesystem_local import LocalFileSystemProvider
from music_assistant.providers.filesystem_local.constants import (
    CONF_ENTRY_CONTENT_TYPE,
    CONF_ENTRY_IGNORE_ALBUM_PLAYLISTS,
    CONF_ENTRY_LIBRARY_SYNC_PLAYLISTS,
    CONF_ENTRY_LIBRARY_SYNC_TRACKS,
    CONF_FILE_NAMES_REREAD_DUE,
    CONF_FOLDER_NAMES_REREAD_DUE,
    CONF_REREAD_ALL_FILES_DUE,
    CONF_VARIOUS_ARTISTS_REREAD_DUE,
)
from music_assistant.providers.filesystem_local.helpers import FileSystemItem

# an album folder in the top folder, with the playlist of the album next to its tracks
ALBUM_TRACK = "Album (FLAC)/01 Track.flac"
ALBUM_PLAYLIST = "Album (FLAC)/Album (FLAC).m3u"

FileState = Literal["new", "unchanged"]


def _create_provider(
    ignore_album_playlists: bool = True, sync_playlists: bool = True
) -> LocalFileSystemProvider:
    """
    Create a music LocalFileSystemProvider with mocked dependencies.

    :param ignore_album_playlists: Whether playlists in album folders are ignored.
    :param sync_playlists: Whether playlists are synced to the library.
    """
    config_values = {
        CONF_ENTRY_CONTENT_TYPE.key: "music",
        CONF_ENTRY_LIBRARY_SYNC_TRACKS.key: True,
        CONF_ENTRY_LIBRARY_SYNC_PLAYLISTS.key: sync_playlists,
        CONF_ENTRY_IGNORE_ALBUM_PLAYLISTS.key: ignore_album_playlists,
    }
    with patch.object(LocalFileSystemProvider, "__init__", lambda *_a, **_kw: None):
        provider = LocalFileSystemProvider.__new__(LocalFileSystemProvider)
    provider.config = MagicMock(get_value=MagicMock(side_effect=config_values.get))
    provider.media_content_type = "music"
    provider.sync_running = False
    provider._sync_lyrics_changes = {}
    provider.logger = MagicMock()
    provider.available = True
    provider.base_path = "/media"
    provider.mass = MagicMock()
    provider.mass.create_task = lambda coro, **_kwargs: asyncio.ensure_future(coro)
    # the one-time sync steps are done
    provider.mass.config.get_raw_provider_config_value = MagicMock(
        side_effect=lambda _instance_id, key, _default=None: (
            key
            not in (
                CONF_REREAD_ALL_FILES_DUE,
                CONF_VARIOUS_ARTISTS_REREAD_DUE,
                CONF_FILE_NAMES_REREAD_DUE,
                CONF_FOLDER_NAMES_REREAD_DUE,
            )
        )
    )
    provider.mass.storage.get_unavailable_locations = AsyncMock(return_value=[])
    # no lyrics file was read for a track before
    provider.cache = MagicMock(get=AsyncMock(return_value=None), get_all=AsyncMock(return_value={}))
    provider._process_deletions = AsyncMock()  # type: ignore[method-assign]
    provider._process_orphaned_albums_and_artists = AsyncMock()  # type: ignore[method-assign]
    provider._set_available = MagicMock()  # type: ignore[method-assign]
    return provider


async def _sync(
    provider: LocalFileSystemProvider,
    files: dict[str, FileState],
    cue_stems: set[str] | None = None,
) -> tuple[set[str], set[str]]:
    """
    Run a library sync over a scan that found the given files.

    Return the files the sync read and the files it removed from the library.

    :param provider: The provider to sync.
    :param files: Every file the scan found, new or unchanged since the previous sync.
    :param cue_stems: Absolute paths (without extension) of the CUE sheets the scan found.
    """
    unchanged = {path for path, state in files.items() if state == "unchanged"}
    cast("MagicMock", provider.mass).music.database.get_rows_from_query = AsyncMock(
        return_value=[
            {"provider_item_id": path, "details": "1", "available": 1} for path in unchanged
        ]
    )

    async def _enumerate(**kwargs: Any) -> None:
        kwargs["cur_filenames"].update(unchanged)
        kwargs["cue_stems"].update(cue_stems or set())
        kwargs["items_to_process"].extend(
            (
                FileSystemItem(
                    filename=path.rpartition("/")[2],
                    relative_path=path,
                    absolute_path=f"/media/{path}",
                    is_dir=False,
                    checksum="1",
                ),
                None,
            )
            for path, state in files.items()
            if state == "new"
        )

    provider._enumerate_files_for_sync = _enumerate  # type: ignore[method-assign]
    process_item = AsyncMock(return_value=True)
    provider._process_item_async = process_item  # type: ignore[method-assign]
    await provider.sync_library(MediaType.TRACK)
    deletions = cast("AsyncMock", provider._process_deletions)
    deletions.assert_awaited_once()
    read_files = {call.args[0].relative_path for call in process_item.await_args_list}
    return read_files, deletions.call_args.args[0]


@pytest.mark.parametrize("track_state", ["new", "unchanged"])
@pytest.mark.parametrize("playlist_state", ["new", "unchanged"])
async def test_playlist_next_to_its_album_tracks_is_ignored(
    playlist_state: FileState, track_state: FileState
) -> None:
    """A playlist in an album folder is not read, and leaves the library when it was in it."""
    provider = _create_provider()

    read_files, deleted = await _sync(
        provider, {ALBUM_TRACK: track_state, ALBUM_PLAYLIST: playlist_state}
    )

    assert read_files == ({ALBUM_TRACK} if track_state == "new" else set())
    assert deleted == ({ALBUM_PLAYLIST} if playlist_state == "unchanged" else set())


@pytest.mark.parametrize(
    "files",
    [
        pytest.param({"Mix.m3u": "unchanged", "Track.flac": "unchanged"}, id="top_folder"),
        pytest.param({"Playlists/Mix.m3u": "unchanged"}, id="folder_without_tracks"),
        pytest.param(
            {"Album/Album.m3u": "unchanged", "Album/CD1/01 Track.flac": "unchanged"},
            id="tracks_only_in_a_subfolder",
        ),
    ],
)
async def test_playlist_outside_an_album_folder_is_kept(files: dict[str, FileState]) -> None:
    """A playlist without tracks next to it, or in the top folder, stays in the library."""
    provider = _create_provider()

    _, deleted = await _sync(
        provider, {**files, ALBUM_TRACK: "unchanged", ALBUM_PLAYLIST: "unchanged"}
    )

    assert deleted == {ALBUM_PLAYLIST}


@pytest.mark.parametrize(
    ("ignore_album_playlists", "sync_playlists"),
    [
        pytest.param(False, True, id="option_off"),
        pytest.param(True, False, id="playlist_sync_off"),
    ],
)
async def test_album_folder_playlist_is_kept(
    ignore_album_playlists: bool, sync_playlists: bool
) -> None:
    """A playlist in an album folder stays in the library when the option or playlist sync is off."""
    provider = _create_provider(
        ignore_album_playlists=ignore_album_playlists, sync_playlists=sync_playlists
    )

    _, deleted = await _sync(provider, {ALBUM_TRACK: "unchanged", ALBUM_PLAYLIST: "unchanged"})

    assert deleted == set()


async def test_album_folder_playlist_is_read_when_the_option_is_off() -> None:
    """A new playlist in an album folder is read when the option is off."""
    provider = _create_provider(ignore_album_playlists=False)

    read_files, _ = await _sync(provider, {ALBUM_TRACK: "new", ALBUM_PLAYLIST: "new"})

    assert read_files == {ALBUM_TRACK, ALBUM_PLAYLIST}


async def test_audio_file_of_a_cue_sheet_counts_as_a_track() -> None:
    """A playlist next to a CUE sheet and its audio file is ignored like any album playlist."""
    provider = _create_provider()

    read_files, deleted = await _sync(
        provider,
        {
            "Album/Album.cue": "unchanged",
            "Album/Album.flac": "new",
            "Album/Album.m3u": "unchanged",
        },
        cue_stems={"/media/Album/Album"},
    )

    assert read_files == set()
    assert deleted == {"Album/Album.m3u"}
