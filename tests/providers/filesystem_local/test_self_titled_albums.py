"""Tests for parsing self-titled albums."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from music_assistant_models.enums import AlbumType

from music_assistant.providers.filesystem_local import LocalFileSystemProvider


def _provider() -> Any:
    """Create a bare provider whose folders hold no NFO or image files."""
    with patch.object(LocalFileSystemProvider, "__init__", lambda *_a, **_kw: None):
        provider: Any = LocalFileSystemProvider.__new__(LocalFileSystemProvider)
    provider.logger = MagicMock()
    provider.mass = MagicMock()
    provider.config = MagicMock(instance_id="filesystem_local--test")
    provider.config.get_value = MagicMock(return_value="various_artists")
    provider.manifest = MagicMock(domain="filesystem_local")
    provider.media_content_type = "music"
    provider.cache = MagicMock()
    provider.cache.get = AsyncMock(return_value=None)
    provider.cache.set = AsyncMock()
    provider.sync_running = False
    provider._sync_nfo_by_dir = {}
    provider._sync_nfo_index_ready = False
    provider._missing_album_artist_warned = set()
    provider._cue = MagicMock()
    provider.exists = AsyncMock(return_value=True)
    provider._scandir = AsyncMock(return_value=[])
    provider._get_local_images = AsyncMock(return_value=[])
    provider._resolve_artists_with_mbids = AsyncMock(return_value=[])
    return provider


def _tags() -> Any:
    """Build the tags of a track on the album Weezer."""
    return MagicMock(
        album="Weezer",
        album_sort=None,
        album_artists=("Weezer",),
        barcode=None,
        musicbrainz_albumid=None,
        musicbrainz_releasegroupid=None,
        year=None,
        album_type=AlbumType.ALBUM,
        filename="track.flac",
        bit_rate=None,
    )


async def test_two_self_titled_albums_in_their_own_folders_are_two_albums() -> None:
    """Each self-titled album gets its own folder as its id, not the artist folder."""
    provider = _provider()

    blue = await provider._parse_album(
        track_path="Weezer/1994 - Weezer/01 My Name Is Jonas.flac", track_tags=_tags()
    )
    green = await provider._parse_album(
        track_path="Weezer/2001 - Weezer/01 Don't Let Go.flac", track_tags=_tags()
    )

    assert blue.item_id == "Weezer/1994 - Weezer"
    assert green.item_id == "Weezer/2001 - Weezer"
