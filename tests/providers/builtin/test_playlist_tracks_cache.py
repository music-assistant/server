"""Tests for resolving and caching the track pages of builtin playlists."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from music_assistant_models.enums import MediaType, ProviderType
from music_assistant_models.media_items import Track

from music_assistant.helpers.playlists import PlaylistItem, ProviderMappingInfo, generate_m3u
from music_assistant.providers.builtin import BuiltinProvider

ITEM_ID = "Artist/Album/01.flac"
LOCAL_ID = "filesystem_local--local"
SHARE_ID = "filesystem_nfs--share"  # a converted NFS source keeps its instance id


class _MemoryCache:
    """Cache that, like the real one, only returns a row whose checksum matches."""

    def __init__(self) -> None:
        """Initialize an empty cache."""
        self.rows: dict[str, tuple[str | None, Any]] = {}

    async def get(self, key: str, checksum: str | None = None, **kwargs: Any) -> Any:
        """Return the stored data when the checksum matches."""
        stored_checksum, data = self.rows.get(key, (None, None))
        return data if stored_checksum == checksum else None

    async def set(self, key: str, data: Any, checksum: str | None = None, **kwargs: Any) -> None:
        """Store the data with its checksum."""
        self.rows[key] = (checksum, data)


def _make_provider(tmp_path: Path, *entries: PlaylistItem) -> BuiltinProvider:
    """Return a BuiltinProvider with the given playlist, where only the local source is loaded."""
    provider = BuiltinProvider.__new__(BuiltinProvider)
    provider.mass = MagicMock()
    provider.logger = MagicMock()
    provider.config = MagicMock(instance_id="builtin")
    provider._playlist_locks = {}
    provider.mass.config.get.return_value = {
        LOCAL_ID: {"domain": "filesystem_local"},
        SHARE_ID: {"domain": "filesystem_local"},
    }
    provider.mass.cache = _MemoryCache()
    controller = provider.mass.music.get_controller.return_value
    controller.get_library_item_by_prov_id = AsyncMock(return_value=None)
    playlist_file = tmp_path / "road_trip.m3u"
    playlist_file.write_text("")
    provider._playlist_file = MagicMock(return_value=str(playlist_file))  # type: ignore[method-assign]
    m3u = generate_m3u("Road trip", list(entries))
    provider._read_m3u_file = AsyncMock(return_value=m3u)  # type: ignore[method-assign]
    _set_loaded_sources(provider, LOCAL_ID)
    return provider


def _set_loaded_sources(provider: BuiltinProvider, *instance_ids: str) -> None:
    """Make the given Local files sources the loaded and available ones."""
    loaded = {
        instance_id: MagicMock(
            domain="filesystem_local",
            instance_id=instance_id,
            type=ProviderType.MUSIC,
            available=True,
            is_streaming_provider=False,
        )
        for instance_id in instance_ids
    }
    cast("Any", provider.mass).providers = list(loaded.values())
    cast("Any", provider.mass.get_provider).side_effect = lambda ref: (
        loaded.get(ref) or next((prov for prov in loaded.values() if prov.domain == ref), None)
    )


def _entry(*instance_ids: str) -> PlaylistItem:
    """Return a playlist entry of the track on the given file sources."""
    return PlaylistItem(
        path=f"filesystem_local://track/{ITEM_ID}",
        metadata={"media_type": MediaType.TRACK.value, "name": "Song"},
        providers=[ProviderMappingInfo("filesystem_local", ITEM_ID, i) for i in instance_ids],
    )


async def test_entry_of_an_unloaded_file_source_stays_on_its_own_source(tmp_path: Path) -> None:
    """An entry whose source is down stays on that source as unavailable."""
    provider = _make_provider(tmp_path, _entry(SHARE_ID))

    [track] = await provider._get_user_playlist_tracks("road_trip", 0)

    assert [(m.provider_instance, m.available) for m in track.provider_mappings] == [
        (SHARE_ID, False)
    ]


async def test_page_is_built_again_once_its_source_is_loaded(tmp_path: Path) -> None:
    """A page cached while a source was down is built again once that source is loaded."""
    provider = _make_provider(tmp_path, _entry(SHARE_ID))
    await provider._get_user_playlist_tracks("road_trip", 0)

    _set_loaded_sources(provider, LOCAL_ID, SHARE_ID)
    [track] = await provider._get_user_playlist_tracks("road_trip", 0)

    assert [(m.provider_instance, m.available) for m in track.provider_mappings] == [
        (SHARE_ID, True)
    ]


async def test_page_is_served_from_cache_until_the_playlist_changes(tmp_path: Path) -> None:
    """A page with an entry that is gone for good is cached, an edit of the playlist builds it again."""
    provider = _make_provider(tmp_path, _entry(SHARE_ID))
    read_m3u = cast("AsyncMock", provider._read_m3u_file)

    await provider._get_user_playlist_tracks("road_trip", 0)
    await provider._get_user_playlist_tracks("road_trip", 0)
    assert read_m3u.await_count == 1

    playlist_file = Path(provider._playlist_file("road_trip"))
    mtime_ns = playlist_file.stat().st_mtime_ns + 1_000_000_000
    os.utime(playlist_file, ns=(mtime_ns, mtime_ns))
    await provider._get_user_playlist_tracks("road_trip", 0)
    assert read_m3u.await_count == 2


async def test_entry_of_an_unloaded_file_source_resolves_to_its_own_library_track(
    tmp_path: Path,
) -> None:
    """The library track of the entry's own source wins over one of another source."""
    provider = _make_provider(tmp_path)
    own, other = MagicMock(spec=Track), MagicMock(spec=Track)
    library_tracks = {SHARE_ID: own, "filesystem_local": other}
    controller = cast("Any", provider.mass.music.get_controller).return_value
    controller.get_library_item_by_prov_id.side_effect = lambda _id, ref: library_tracks.get(ref)

    assert await provider._resolve_playlist_item(_entry(SHARE_ID)) is own
