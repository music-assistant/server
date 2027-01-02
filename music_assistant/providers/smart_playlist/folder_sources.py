"""Ordering of tracks found in selected filesystem folders."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from music_assistant_models.errors import InvalidDataError

from music_assistant.helpers.util import is_disc_dir

if TYPE_CHECKING:
    from music_assistant_models.media_items import Track


def ordered_folder_groups(
    tracks: list[Track],
    folder_paths: list[str],
    album_folders: dict[int, set[tuple[str, str]]],
) -> list[list[Track]]:
    """Group folder tracks into albums or filename-ordered folders."""
    files: list[tuple[Track, str, str]] = []
    for track in tracks:
        candidates = sorted(
            (mapping.provider_instance, mapping.item_id)
            for mapping in track.provider_mappings
            if any(
                mapping.provider_instance == path.partition("://")[0]
                and (
                    not (root := path.partition("://")[2].strip("/"))
                    or mapping.item_id.startswith(f"{root}/")
                )
                for path in folder_paths
            )
        )
        if not candidates:
            raise InvalidDataError(f"No selected folder file mapping for track {track.item_id}")
        provider, filename = candidates[0]
        files.append((track, provider, filename))

    def folder_key(provider: str, filename: str) -> tuple[str, str]:
        folder = PurePosixPath(filename).parent
        if is_disc_dir(folder.name):
            folder = folder.parent
        return provider, str(folder)

    def folder_disc(filename: str) -> int | None:
        folder = PurePosixPath(filename).parent.name
        disc = re.search(r"\d+", folder) if is_disc_dir(folder) else None
        return int(disc.group()) if disc else None

    unsafe_folders = {
        folder_key(provider, filename)
        for track, provider, filename in files
        if (
            not track.album
            or track.album.provider != "library"
            or track.track_number <= 0
            or ((disc := folder_disc(filename)) is not None and track.disc_number != disc)
            or folder_key(provider, filename)
            not in album_folders.get(int(track.album.item_id), set())
        )
    }
    unsafe_albums = {
        (track.album.provider, track.album.item_id)
        for track, provider, filename in files
        if track.album and folder_key(provider, filename) in unsafe_folders
    }
    album_tracks: dict[tuple[str, str], list[tuple[Track, str, str]]] = {}
    ungrouped: list[tuple[Track, str, str]] = []
    for entry in files:
        track = entry[0]
        if track.album and (track.album.provider, track.album.item_id) not in unsafe_albums:
            album_tracks.setdefault((track.album.provider, track.album.item_id), []).append(entry)
        else:
            ungrouped.append(entry)

    result = [
        [
            track
            for track, _, _ in sorted(
                entries,
                key=lambda entry: (
                    entry[0].disc_number or 1,
                    entry[0].track_number,
                    entry[2].casefold(),
                ),
            )
        ]
        for entries in album_tracks.values()
    ]
    folders: dict[tuple[str, str], list[tuple[Track, str, str]]] = {}
    for entry in ungrouped:
        _, provider, filename = entry
        folders.setdefault(folder_key(provider, filename), []).append(entry)

    def filename_key(entry: tuple[Track, str, str]) -> tuple[int, str]:
        path = PurePosixPath(entry[2])
        return (folder_disc(entry[2]) or 0, path.name.casefold())

    result.extend(
        [track for track, _, _ in sorted(entries, key=filename_key)] for entries in folders.values()
    )
    return result
