"""The recordings the music files of a source were identified as by their sound."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Final

from mashumaro.exceptions import InvalidFieldValue, MissingField

from music_assistant.models.audio_analysis import TrackIdentification

from .constants import CACHE_CATEGORY_FILES_TO_NAME, CACHE_CATEGORY_TRACK_IDENTIFICATIONS

if TYPE_CHECKING:
    from . import LocalFileSystemProvider

# an identification is kept until its file is removed: the file is never analysed again
IDENTIFICATIONS_CACHE_EXPIRATION: Final[int] = 86400 * 365 * 10
# the cache key of the files the next sync reads again to take their identification
FILES_TO_NAME_KEY: Final[str] = "files"


class TrackIdentifications:
    """
    The recording each music file of a source was identified as, by the path of the file.

    Also holds the files the next sync reads again to take the title and artists of their
    identification, so that holds after a restart as well.
    """

    def __init__(self, provider: LocalFileSystemProvider) -> None:
        """
        Initialize the identifications of a source.

        :param provider: The source the files belong to.
        """
        self._provider = provider
        self._files_to_name_lock = asyncio.Lock()

    async def store(self, path: str, identification: TrackIdentification, read_again: bool) -> None:
        """
        Store the identification of a file.

        :param path: The relative path of the file.
        :param identification: The recording the file was identified as.
        :param read_again: Whether the next sync reads the file again.
        """
        provider = self._provider
        await provider.cache.set(
            path,
            identification.to_dict(),
            expiration=IDENTIFICATIONS_CACHE_EXPIRATION,
            provider=provider.instance_id,
            category=CACHE_CATEGORY_TRACK_IDENTIFICATIONS,
            persistent=True,
        )
        if not read_again:
            return
        async with self._files_to_name_lock:
            files = await self._files_to_name()
            if path not in files:
                await self._store_files_to_name(files | {path})

    async def get(self, path: str) -> TrackIdentification | None:
        """
        Return the identification of a file, None when there is none or it is unreadable.

        :param path: The relative path of the file.
        """
        provider = self._provider
        stored = await provider.cache.get(
            path,
            provider=provider.instance_id,
            category=CACHE_CATEGORY_TRACK_IDENTIFICATIONS,
            allow_bypass=False,
        )
        if not isinstance(stored, dict):
            return None
        try:
            return TrackIdentification.from_dict(stored)
        except MissingField, InvalidFieldValue, TypeError, ValueError:
            return None

    async def files_to_read_again(self) -> frozenset[str]:
        """Return the files the next sync reads again to take their identification."""
        return await self._files_to_name()

    async def read_again(self, paths: frozenset[str]) -> None:
        """
        Mark files as read again, so a later sync does not read them for this anymore.

        :param paths: The relative paths of the files a sync read again.
        """
        if not paths:
            return
        async with self._files_to_name_lock:
            files = await self._files_to_name()
            if files & paths:
                await self._store_files_to_name(files - paths)

    async def forget(self, path: str) -> None:
        """
        Remove the identification of a file that is gone.

        :param path: The relative path of the file.
        """
        provider = self._provider
        await provider.cache.delete(
            path, category=CACHE_CATEGORY_TRACK_IDENTIFICATIONS, provider=provider.instance_id
        )

    async def forget_all(self) -> None:
        """Remove all identifications of the source, for a source that is removed."""
        provider = self._provider
        for category in (CACHE_CATEGORY_TRACK_IDENTIFICATIONS, CACHE_CATEGORY_FILES_TO_NAME):
            await provider.cache.delete(None, category=category, provider=provider.instance_id)

    async def _files_to_name(self) -> frozenset[str]:
        """Return the stored files to read again, empty when there are none."""
        provider = self._provider
        stored = await provider.cache.get(
            FILES_TO_NAME_KEY,
            provider=provider.instance_id,
            category=CACHE_CATEGORY_FILES_TO_NAME,
            allow_bypass=False,
        )
        if not isinstance(stored, list):
            return frozenset()
        return frozenset(path for path in stored if isinstance(path, str))

    async def _store_files_to_name(self, files: frozenset[str]) -> None:
        """Store the files to read again, or remove the entry when there are none."""
        provider = self._provider
        if not files:
            await provider.cache.delete(
                FILES_TO_NAME_KEY,
                category=CACHE_CATEGORY_FILES_TO_NAME,
                provider=provider.instance_id,
            )
            return
        await provider.cache.set(
            FILES_TO_NAME_KEY,
            sorted(files),
            expiration=IDENTIFICATIONS_CACHE_EXPIRATION,
            provider=provider.instance_id,
            category=CACHE_CATEGORY_FILES_TO_NAME,
            persistent=True,
        )
