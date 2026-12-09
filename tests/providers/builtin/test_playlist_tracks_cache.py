"""Tests for the cached track pages of builtin playlists."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType

from music_assistant.helpers.playlists import PlaylistItem, ProviderMappingInfo, generate_m3u
from music_assistant.providers.builtin import BuiltinProvider

LOCAL_ID = "filesystem_local--local"
SHARE_ID = "filesystem_nfs--share"  # a converted NFS source keeps its instance id


def _make_provider(tmp_path: Path) -> BuiltinProvider:
    """Return a BuiltinProvider where only the local files source is loaded."""
    provider = BuiltinProvider.__new__(BuiltinProvider)
    provider.mass = MagicMock()
    provider.logger = MagicMock()
    provider.config = MagicMock(instance_id="builtin")
    provider._playlist_locks = {}
    local = MagicMock(domain="filesystem_local", instance_id=LOCAL_ID, is_streaming_provider=False)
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


@pytest.mark.parametrize(
    ("instance_id", "expiration"),
    [(SHARE_ID, 300), (LOCAL_ID, 3600 * 24)],
    ids=["source-down", "source-up"],
)
async def test_entry_of_an_unloaded_file_source_stays_on_its_own_source(
    tmp_path: Path, instance_id: str, expiration: int
) -> None:
    """An entry keeps its own source when it is down, and that page is cached only briefly."""
    provider = _make_provider(tmp_path)
    m3u = generate_m3u(
        "Road trip",
        [
            PlaylistItem(
                path="filesystem_local://track/Artist/Album/01.flac",
                metadata={"media_type": MediaType.TRACK.value, "name": "Song"},
                providers=[
                    ProviderMappingInfo("filesystem_local", "Artist/Album/01.flac", instance_id)
                ],
            )
        ],
    )
    provider._read_m3u_file = AsyncMock(return_value=m3u)  # type: ignore[method-assign]

    [track] = await provider._get_user_playlist_tracks("road_trip", 0)

    assert track.provider == instance_id
    assert {m.provider_instance for m in track.provider_mappings} == {instance_id}
    cache_set = cast("AsyncMock", provider.mass.cache.set)
    assert cache_set.await_args is not None
    assert cache_set.await_args.kwargs["expiration"] == expiration
