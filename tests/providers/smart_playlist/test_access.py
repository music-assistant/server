"""Tests for the Smart Playlist plugin provider."""

from __future__ import annotations

from functools import partial
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.access import PlaylistAccess
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import (
    ProviderSharing,
)
from music_assistant_models.errors import (
    InsufficientPermissions,
    MediaNotFoundError,
)
from music_assistant_models.media_items import (
    Playlist,
    ProviderMapping,
)
from music_assistant_models.media_items.metadata import MediaItemMetadata

from music_assistant.controllers.music.media.playlists import PlaylistController
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    user_auth_context,
)
from music_assistant.providers.smart_playlist.helpers import (
    SmartPlaylistRules,
)
from tests.common import set_music_source_access
from tests.providers.smart_playlist.helpers import (
    _capture_scheduled,
    _make_ai_plugin,
    _make_library_item,
)


def _library_playlist(name: str, db_id: str) -> Playlist:
    """Build a library playlist of a smart playlist."""
    return Playlist(
        item_id=db_id,
        provider="library",
        name=name,
        provider_mappings={
            ProviderMapping(
                item_id=name.lower(),
                provider_domain="smart_playlist",
                provider_instance="smart_playlist",
            )
        },
    )


@pytest.mark.asyncio
async def test_create_smart_playlist_records_the_creator_as_owner(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new smart playlist is owned by its creator and shared with all users except guests."""
    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    mass = cast("Any", plugin.mass)
    mass.create_task = MagicMock(side_effect=_capture_scheduled([]))
    mass.music.playlists.add_item_to_library = AsyncMock(return_value=MagicMock())
    mass.music.playlists.new_playlist_access = partial(
        PlaylistController.new_playlist_access, mass.music.playlists
    )
    creator = User(user_id="user-a", username="a", role=UserRole.USER)
    monkeypatch.setattr(
        "music_assistant.providers.smart_playlist.provider.get_current_user", lambda: creator
    )

    await plugin.create_smart_playlist("Mine", {"favorites_only": True})

    added = mass.music.playlists.add_item_to_library.await_args.args[0]
    assert added.access == PlaylistAccess(owner=creator.user_id, sharing=ProviderSharing.MEMBERS)


@pytest.mark.asyncio
async def test_listings_leave_out_a_smart_playlist_the_caller_may_not_see(
    tmp_path: Any,
) -> None:
    """Browse, recommendations, the list and the rules only serve visible smart playlists."""
    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    mass = cast("Any", plugin.mass)
    library_items = {
        "shown": _library_playlist("Shown", "1"),
        "hidden": _library_playlist("Hidden", "2"),
    }
    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(
        side_effect=lambda pid, _instance: library_items[pid]
    )
    mass.music.playlists.visible_to_caller = MagicMock(
        side_effect=lambda item: item is not library_items["hidden"]
    )
    for pid in library_items:
        plugin._rules_store[pid] = SmartPlaylistRules(favorites_only=True)
        plugin._names_store[pid] = pid.title()

    browsed = await plugin.browse("")
    recommended = await plugin.get_recommendation_items("smart_playlists")
    listed = await plugin.list_smart_playlists()

    assert [x.name for x in browsed] == ["Shown"]
    assert [x.name for x in recommended] == ["Shown"]
    assert [x["playlist_id"] for x in listed] == ["shown"]
    assert await plugin.get_smart_playlist_rules("shown") is not None
    assert await plugin.get_smart_playlist_rules("hidden") is None


@pytest.mark.asyncio
async def test_update_rules_needs_the_right_to_edit_the_playlist(tmp_path: Any) -> None:
    """Only who may edit the playlist changes its rules, and a collaborator's edit is described."""
    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    mass = cast("Any", plugin.mass)
    mass.create_task = MagicMock(side_effect=_capture_scheduled([]))
    mass.call_later = MagicMock()
    stored_rules = SmartPlaylistRules(favorites_only=True)
    plugin._rules_store["abc"] = stored_rules
    plugin._names_store["abc"] = "Shared"
    library_item = _make_library_item(plugin, "abc")
    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(return_value=library_item)
    existing = _library_playlist("Shared", "7")
    existing.metadata = MediaItemMetadata(description="Old text.")
    mass.music.playlists.get_library_item = AsyncMock(return_value=existing)
    writers: list[User | None] = []
    mass.music.playlists.update_item_in_library = AsyncMock(
        side_effect=lambda *_args, **_kwargs: writers.append(get_current_user())
    )
    set_music_source_access(mass, {})
    collaborator = User(user_id="user-b", username="b", role=UserRole.USER)

    mass.music.playlists.check_edit_allowed = MagicMock(
        side_effect=InsufficientPermissions("Only the owner of Shared may change it")
    )
    with user_auth_context(collaborator), pytest.raises(InsufficientPermissions):
        await plugin.update_smart_playlist_rules("abc", {"genre_ids": [1]})
    assert plugin._rules_store["abc"] is stored_rules
    mass.music.playlists.check_edit_allowed.assert_called_once_with(library_item)

    mass.music.playlists.check_edit_allowed = MagicMock()
    with user_auth_context(collaborator):
        await plugin.update_smart_playlist_rules("abc", {"genre_ids": [1]})
    assert plugin._rules_store["abc"].genre_ids == [1]
    # the description follows from the rule change, so it is written by the server itself
    assert writers == [None]
    written = mass.music.playlists.update_item_in_library.await_args.args[1]
    assert written.metadata.description.startswith("[Smart Playlist]")


@pytest.mark.asyncio
async def test_plugin_does_not_serve_a_smart_playlist_the_caller_may_not_see(
    tmp_path: Any,
) -> None:
    """A hidden smart playlist is not handed out by its id on the plugin or its library id."""
    plugin = _make_ai_plugin(tmp_path)
    await plugin.handle_async_init()
    mass = cast("Any", plugin.mass)
    plugin._rules_store["abc"] = SmartPlaylistRules(favorites_only=True)
    plugin._names_store["abc"] = "Hidden"
    library_item = _make_library_item(plugin, "abc")
    mass.music.playlists.get_library_item = AsyncMock(return_value=library_item)
    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(return_value=library_item)
    mass.music.playlists.visible_to_caller = MagicMock(return_value=False)

    assert await plugin.get_playlist_tracks("7") == []
    for playlist_id in ("abc", "7"):
        with pytest.raises(MediaNotFoundError):
            await plugin.get_playlist(playlist_id)
