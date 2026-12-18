"""Tests for the Smart Playlist plugin provider."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import (
    MediaType,
    ProviderSharing,
)
from music_assistant_models.errors import (
    InsufficientPermissions,
)
from music_assistant_models.media_items import (
    BrowseFolder,
    ItemMapping,
)

from music_assistant.providers.smart_playlist import (
    SmartPlaylistProvider,
)
from music_assistant.providers.smart_playlist.helpers import (
    SmartPlaylistRules,
)
from tests.common import set_music_source_access
from tests.providers.smart_playlist.helpers import (
    _library_track,
    _make_ai_plugin,
)


@pytest.mark.asyncio
async def test_folder_tracks_browses_recursively() -> None:
    """Folder tracks come from browsing the folders and their subfolders."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "smart_playlist"
    config = MagicMock()
    config.get_value.return_value = "GLOBAL"
    plugin = SmartPlaylistProvider(mass, manifest, config, set())
    root, sub = "filesystem_local--abc://Rock", "filesystem_local--abc://Rock/Classic"
    gone = "filesystem_local--abc://Deleted"
    listings: dict[str, list[Any]] = {
        root: [
            BrowseFolder(item_id="back", provider="x", path="filesystem_local--abc://", name=".."),
            BrowseFolder(item_id="Rock/Classic", provider="x", path=sub, name="Classic"),
            _library_track("1"),
            # not in the library (yet), so no smart playlist can hold it
            ItemMapping(media_type=MediaType.TRACK, item_id="new.mp3", provider="x", name="new"),
        ],
        # more than one page of a browse listing
        sub: [_library_track(str(i)) for i in range(2, 602)],
    }

    async def browse(path: str, *, limit: int = 500) -> list[Any]:
        if path == gone:
            raise FileNotFoundError(path)
        if path not in listings:
            msg = "hidden"
            raise InsufficientPermissions(msg)
        return listings[path][:limit] if limit else listings[path]

    mass.music.browse = AsyncMock(side_effect=browse)

    tracks = await plugin._folder_tracks([root, sub, gone, "filesystem_local--hidden://Diary"])
    assert {t.item_id for t in tracks} == {str(i) for i in range(1, 602)}
    # the subfolder is in the rule and under the folder, yet browsed once
    assert [c.args[0] for c in mass.music.browse.call_args_list].count(sub) == 1
    # the parent entry is not followed
    assert "filesystem_local--abc://" not in [c.args[0] for c in mass.music.browse.call_args_list]

    # a parent full of explicit tracks still leaves the clean ones of its subfolder in
    explicit_tracks = [_library_track("e1"), _library_track("e2")]
    for track in explicit_tracks:
        track.metadata.explicit = True
    listings[root] = [*explicit_tracks, listings[root][1]]
    listings[sub] = [_library_track("clean")]
    assert [t.item_id for t in await plugin._folder_tracks([root], False)] == ["clean"]

    # a background refresh has no user for browse to check, only the user's sources
    mass.music.browse.reset_mock()
    assert await plugin._folder_tracks([root], None, ["filesystem_local--other"]) == []
    mass.music.browse.assert_not_called()


@pytest.mark.asyncio
async def test_rules_hide_folders_on_hidden_music_sources(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Folders on sources hidden from the user are left out of responses but kept on save."""
    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    mass = cast("Any", plugin.mass)
    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(return_value=None)
    shared, private = "filesystem_local--shared://80s", "filesystem_local--private://Diary"
    plugin._rules_store["abc"] = SmartPlaylistRules(folder_paths=[private, shared])
    set_music_source_access(
        mass,
        {
            "filesystem_local--shared": None,
            "filesystem_local--private": ProviderAccess(
                owner="user-a", sharing=ProviderSharing.PRIVATE
            ),
        },
    )
    guest = User(user_id="user-b", username="user-b", role=UserRole.GUEST)
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.provider.get_current_user", lambda: guest
    )

    rules = await plugin.get_smart_playlist_rules("abc")
    assert rules is not None
    assert rules["folder_paths"] == [shared]
    [listed] = await plugin.list_smart_playlists()
    assert listed["rules"]["folder_paths"] == [shared]
    assert "Diary" not in listed["summary"]

    # an unchanged save keeps the stored order, so it is no rule change
    await plugin.update_smart_playlist_rules("abc", {"folder_paths": [shared]})
    assert plugin._rules_store["abc"].folder_paths == [private, shared]
    await plugin.update_smart_playlist_rules("abc", {"folder_paths": []})
    assert plugin._rules_store["abc"].folder_paths == [private]
