"""Tests for resolving and caching the track pages of builtin playlists."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType, ProviderType
from music_assistant_models.media_items import Track

from music_assistant.helpers.playlists import PlaylistItem, ProviderMappingInfo, generate_m3u
from music_assistant.providers.builtin import BuiltinProvider

ITEM_ID = "Artist/Album/01.flac"
LOCAL_ID = "filesystem_local--local"
SHARE_ID = "filesystem_nfs--share"  # a converted NFS source keeps its instance id


def _make_provider(tmp_path: Path) -> BuiltinProvider:
    """Return a BuiltinProvider where only the local files source of two is loaded."""
    provider = BuiltinProvider.__new__(BuiltinProvider)
    provider.mass = MagicMock()
    provider.logger = MagicMock()
    provider.config = MagicMock(instance_id="builtin")
    provider._playlist_locks = {}
    local = MagicMock(
        domain="filesystem_local",
        instance_id=LOCAL_ID,
        type=ProviderType.MUSIC,
        is_streaming_provider=False,
    )
    cast("Any", provider.mass.get_provider).side_effect = lambda ref: (
        local if ref in ("filesystem_local", LOCAL_ID) else None
    )
    provider.mass.config.get.return_value = {
        LOCAL_ID: {"domain": "filesystem_local"},
        SHARE_ID: {"domain": "filesystem_local"},
    }
    provider.mass.cache.get = AsyncMock(return_value=None)
    provider.mass.cache.set = AsyncMock()
    controller = provider.mass.music.get_controller.return_value
    controller.get_library_item_by_prov_id = AsyncMock(return_value=None)
    playlist_file = tmp_path / "road_trip.m3u"
    playlist_file.write_text("")
    provider._playlist_file = MagicMock(return_value=str(playlist_file))  # type: ignore[method-assign]
    return provider


def _entry(*instance_ids: str) -> PlaylistItem:
    """Return a playlist entry of the track on the given file sources."""
    return PlaylistItem(
        path=f"filesystem_local://track/{ITEM_ID}",
        metadata={"media_type": MediaType.TRACK.value, "name": "Song"},
        providers=[ProviderMappingInfo("filesystem_local", ITEM_ID, i) for i in instance_ids],
    )


@pytest.mark.parametrize(
    ("instance_ids", "expiration"),
    [((SHARE_ID,), 300), ((LOCAL_ID, SHARE_ID), 3600 * 24), ((LOCAL_ID,), 3600 * 24)],
    ids=["source-down", "one-of-two-sources-down", "source-up"],
)
async def test_entry_of_an_unloaded_file_source_stays_on_its_own_source(
    tmp_path: Path, instance_ids: tuple[str, ...], expiration: int
) -> None:
    """An entry keeps its own source when it is down, a page with an entry that can't play is kept briefly."""
    provider = _make_provider(tmp_path)
    m3u = generate_m3u("Road trip", [_entry(*instance_ids)])
    provider._read_m3u_file = AsyncMock(return_value=m3u)  # type: ignore[method-assign]

    [track] = await provider._get_user_playlist_tracks("road_trip", 0)

    assert {m.provider_instance for m in track.provider_mappings} == set(instance_ids)
    cache_set = cast("AsyncMock", provider.mass.cache.set)
    assert cache_set.await_args is not None
    assert cache_set.await_args.kwargs["expiration"] == expiration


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
