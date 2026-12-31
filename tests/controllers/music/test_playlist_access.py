"""Tests for who may see, play, edit and share a Music Assistant playlist."""

from __future__ import annotations

from contextlib import ExitStack
from copy import deepcopy
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch
from uuid import uuid4

import pytest
from music_assistant_models.access import PlaylistAccess
from music_assistant_models.auth import Scope, User, UserRole
from music_assistant_models.background_task import BackgroundTask
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import (
    ImageType,
    MediaType,
    ProviderFeature,
    ProviderSharing,
    ProviderType,
)
from music_assistant_models.errors import (
    InsufficientPermissions,
    InvalidDataError,
    MediaNotFoundError,
    ProviderUnavailableError,
    RateLimited,
    ResourceTemporarilyUnavailable,
)
from music_assistant_models.media_items import (
    Album,
    Genre,
    MediaItemImage,
    Playlist,
    ProviderMapping,
    Track,
    UniqueList,
)

from music_assistant.constants import (
    CONF_PROVIDERS,
    DB_TABLE_GENRE_MEDIA_ITEM_MAPPING,
    DB_TABLE_PLAYLISTS,
    HOMEASSISTANT_SYSTEM_USER,
)
from music_assistant.controllers.music import MusicController
from music_assistant.controllers.music.constants import CACHE_CATEGORY_SEARCH_RESULTS
from music_assistant.controllers.tasks.context import (
    ACTIVE_TASK_CONTEXT,
    TaskExecutionContext,
    report_current_task_failure,
)
from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.builtin import BuiltinProvider
from tests.common import set_music_source_access

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from music_assistant.controllers.music.media.playlists import PlaylistController
    from music_assistant.mass import MusicAssistant

# the server fixture below is module scoped, so the tests must share its event loop
pytestmark = pytest.mark.asyncio(loop_scope="module")

OWNER = User(user_id="user-owner", username="owner", role=UserRole.USER)
MEMBER = User(user_id="user-member", username="member", role=UserRole.USER)
GUEST = User(user_id="user-guest", username="guest", role=UserRole.GUEST)
ADMIN = User(user_id="user-admin", username="admin", role=UserRole.ADMIN)
HA_SYSTEM = User(user_id="user-ha", username=HOMEASSISTANT_SYSTEM_USER, role=UserRole.SERVICE)
USERS = {user.user_id: user for user in (OWNER, MEMBER, GUEST, ADMIN, HA_SYSTEM)}


@pytest.fixture
async def playlists(
    music_mass_module: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> PlaylistController:
    """Return the playlist controller of a database-only server with a mocked user store."""
    monkeypatch.setattr(
        music_mass_module.webserver.auth, "get_user", AsyncMock(side_effect=USERS.get)
    )
    # the database-only server runs no cache database
    monkeypatch.setattr(music_mass_module.cache, "delete", AsyncMock())
    # remove_item_from_library routes audio analysis cleanup through the AA controller
    music_mass_module.streams = MagicMock()
    music_mass_module.streams.audio_analysis.delete_audio_analysis = AsyncMock()
    return music_mass_module.music.playlists


def _as_user(user: User | None) -> ExitStack:
    """Run the enclosed block as the given user (None for an internal caller)."""
    stack = ExitStack()
    for module in ("media.playlists", "media.base", "controller"):
        stack.enter_context(
            patch(
                f"music_assistant.controllers.music.{module}.get_current_user",
                return_value=user,
            )
        )
    return stack


def _playlist(
    name: str,
    access: PlaylistAccess | None = None,
    provider_domain: str = "builtin",
    item_id: str | None = None,
) -> Playlist:
    """Build a provider playlist ready to be added to the library."""
    item_id = item_id or uuid4().hex
    return Playlist(
        item_id=item_id,
        provider=provider_domain,
        name=name,
        provider_mappings={
            ProviderMapping(
                item_id=item_id,
                provider_domain=provider_domain,
                provider_instance=provider_domain,
                in_library=True,
            )
        },
        owner="Music Assistant",
        is_editable=True,
        access=access,
    )


async def _add(playlists: PlaylistController, playlist: Playlist) -> Playlist:
    """Add the playlist to the library as an internal caller and return the library item."""
    with _as_user(None):
        return await playlists.add_item_to_library(playlist)


async def _visible_ids(playlists: PlaylistController, user: User | None) -> set[str]:
    """Return the library ids the given user sees in the playlist listing."""
    with _as_user(user):
        return {item.item_id for item in await playlists.library_items(limit=1000)}


def _sharing_cases() -> Iterator[Any]:
    """Yield (record, user, visible) cases, one per sharing mode and viewer."""
    private = PlaylistAccess(owner=OWNER.user_id)
    selected = PlaylistAccess(
        owner=OWNER.user_id, sharing=ProviderSharing.SELECTED, shared_users=[MEMBER.user_id]
    )
    members = PlaylistAccess(owner=OWNER.user_id, sharing=ProviderSharing.MEMBERS)
    everyone = PlaylistAccess(owner=OWNER.user_id, sharing=ProviderSharing.EVERYONE)
    yield pytest.param(private, OWNER, True, id="private-owner")
    yield pytest.param(private, MEMBER, False, id="private-member")
    yield pytest.param(private, ADMIN, False, id="private-admin")
    yield pytest.param(selected, MEMBER, True, id="selected-listed-member")
    yield pytest.param(selected, GUEST, False, id="selected-other-user")
    yield pytest.param(members, MEMBER, True, id="members-member")
    yield pytest.param(members, ADMIN, True, id="members-admin")
    yield pytest.param(members, GUEST, False, id="members-guest")
    yield pytest.param(everyone, GUEST, True, id="everyone-guest")
    yield pytest.param(None, GUEST, True, id="household-guest")


@pytest.mark.parametrize(("access", "user", "visible"), list(_sharing_cases()))
async def test_listing_follows_the_access_record(
    playlists: PlaylistController, access: PlaylistAccess | None, user: User, visible: bool
) -> None:
    """A listing only holds the playlists the calling user may see, and counts the same way."""
    added = await _add(playlists, _playlist("Listing", access))

    assert (added.item_id in await _visible_ids(playlists, user)) is visible
    with _as_user(user):
        count = await playlists.library_count()
    assert count == len(await _visible_ids(playlists, user))


async def test_listing_is_unfiltered_for_internal_callers(playlists: PlaylistController) -> None:
    """Without a user context every playlist is listed, the sync and other internals rely on it."""
    added = await _add(playlists, _playlist("Internal", PlaylistAccess(owner=OWNER.user_id)))

    assert added.item_id in await _visible_ids(playlists, None)


async def test_access_record_survives_the_library_round_trip(
    playlists: PlaylistController,
) -> None:
    """The record is served on the full item and on the summary item alike."""
    access = PlaylistAccess(
        owner=OWNER.user_id,
        sharing=ProviderSharing.SELECTED,
        shared_users=[MEMBER.user_id],
        collaborative=True,
    )
    added = await _add(playlists, _playlist("Round trip", access))

    assert added.access == access
    with _as_user(OWNER):
        summaries = await playlists.library_items(search="Round trip")
        full_items = await playlists.library_items(search="Round trip", summary=False)
    assert [x.access for x in summaries if x.item_id == added.item_id] == [access]
    assert [x.access for x in full_items if x.item_id == added.item_id] == [access]


async def test_only_a_music_assistant_playlist_keeps_a_record(
    playlists: PlaylistController,
) -> None:
    """A playlist of a music service follows the access of that service instead."""
    added = await _add(
        playlists,
        _playlist("Service", PlaylistAccess(owner=OWNER.user_id), provider_domain="spotify"),
    )

    assert added.access is None


async def test_unreadable_record_hides_the_playlist(
    playlists: PlaylistController, music_mass_module: MusicAssistant
) -> None:
    """A record that can not be read hides its playlist instead of exposing it."""
    added = await _add(playlists, _playlist("Broken", PlaylistAccess(owner=OWNER.user_id)))
    await music_mass_module.music.database.update(
        DB_TABLE_PLAYLISTS, {"item_id": int(added.item_id)}, {"access": "{not json"}
    )

    assert added.item_id not in await _visible_ids(playlists, OWNER)


async def test_get_and_tracks_hide_a_playlist_the_caller_may_not_see(
    playlists: PlaylistController,
) -> None:
    """A single-item fetch behaves as if the playlist does not exist, by library and builtin id."""
    added = await _add(playlists, _playlist("Hidden", PlaylistAccess(owner=OWNER.user_id)))
    builtin_id = next(iter(added.provider_mappings)).item_id

    with _as_user(OWNER):
        assert (await playlists.get(added.item_id, "library")).item_id == added.item_id
        # the access check passes; the database-only server runs no builtin provider
        with pytest.raises(ProviderUnavailableError):
            await playlists.tracks(builtin_id, "builtin")
        with pytest.raises(ProviderUnavailableError):
            _ = [x async for x in playlists.iter_tracks(builtin_id, "builtin")]
    with _as_user(MEMBER), pytest.raises(MediaNotFoundError):
        await playlists.get(added.item_id, "library")
    for item_id, provider in ((added.item_id, "library"), (builtin_id, "builtin")):
        with _as_user(MEMBER), pytest.raises(MediaNotFoundError):
            await playlists.tracks(item_id, provider)
        with _as_user(MEMBER), pytest.raises(MediaNotFoundError):
            _ = [x async for x in playlists.iter_tracks(item_id, provider)]


async def test_dynamic_album_feed_resolves_library_id_and_checks_access(
    playlists: PlaylistController,
) -> None:
    """Only a user allowed to see the playlist may request its album feed."""
    playlist = _playlist("Album feed", PlaylistAccess(owner=OWNER.user_id))
    playlist.is_dynamic = True
    added = await _add(playlists, playlist)
    provider_id = next(iter(added.provider_mappings)).item_id
    album = Album(item_id="a1", provider="library", name="Album", provider_mappings=set())
    provider = MagicMock()
    provider.has_dynamic_playlist_album_feed = AsyncMock(return_value=True)
    provider.get_dynamic_playlist_album = AsyncMock(return_value=album)

    with (
        patch.object(playlists, "_playlist_provider", return_value=provider) as lookup,
        patch("music_assistant.controllers.music.media.base.exact_provider", return_value=provider),
    ):
        with _as_user(OWNER):
            assert await playlists.has_dynamic_album_feed(added)
            provider.get_dynamic_playlist_album.assert_not_awaited()
            assert await playlists.dynamic_album(added) == (True, album)
        assert provider.has_dynamic_playlist_album_feed.await_count == 2
        provider.get_dynamic_playlist_album.assert_awaited_once_with(provider_id)
        assert lookup.call_count == 2
        lookup.assert_called_with("builtin", True)
        with _as_user(MEMBER), pytest.raises(MediaNotFoundError):
            await playlists.dynamic_album(added)


async def test_dynamic_album_feed_distinguishes_modes_and_errors(
    playlists: PlaylistController,
) -> None:
    """Track feeds, empty album feeds and provider failures stay distinct."""
    playlist = _playlist("Album feed")
    playlist.is_dynamic = True
    album = Album(item_id="a1", provider="library", name="Album", provider_mappings=set())
    provider = MagicMock()
    mode = provider.has_dynamic_playlist_album_feed = AsyncMock()
    feed = provider.get_dynamic_playlist_album = AsyncMock()
    with patch.object(playlists, "_playlist_provider", return_value=provider), _as_user(None):
        mode.return_value = False
        assert not await playlists.has_dynamic_album_feed(playlist)
        assert await playlists.dynamic_album(playlist) == (False, None)
        feed.assert_not_awaited()
        mode.return_value = True
        assert await playlists.has_dynamic_album_feed(playlist)
        feed.return_value = None
        assert await playlists.dynamic_album(playlist) == (True, None)
        feed.return_value = album
        assert await playlists.dynamic_album(playlist) == (True, album)
        feed.side_effect = ProviderUnavailableError("unavailable")
        with pytest.raises(ProviderUnavailableError, match="unavailable"):
            await playlists.dynamic_album(playlist)
        playlist.is_dynamic = False
        assert not await playlists.has_dynamic_album_feed(playlist)
        with pytest.raises(InvalidDataError, match="Only dynamic playlists"):
            await playlists.dynamic_album(playlist)


@pytest.mark.parametrize("stage", ["provider", "capability"])
@pytest.mark.parametrize(
    "error", [MediaNotFoundError("missing"), ProviderUnavailableError("offline")]
)
async def test_dynamic_album_detection_error_can_fall_back_to_tracks(
    playlists: PlaylistController, stage: str, error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    """A playback probe may fall back on an expected detection error, with a warning."""
    playlist = _playlist("Dynamic")
    playlist.is_dynamic = True
    provider = MagicMock()
    provider.has_dynamic_playlist_album_feed = AsyncMock(
        side_effect=error if stage == "capability" else None
    )
    provider.get_dynamic_playlist_album = AsyncMock()
    lookup = AsyncMock(
        side_effect=error if stage == "provider" else None, return_value=("p", provider)
    )

    with patch.object(playlists, "_dynamic_album_provider", lookup):
        assert await playlists.dynamic_album(playlist, fallback_to_tracks=True) == (False, None)

    provider.get_dynamic_playlist_album.assert_not_awaited()
    assert str(error) in caplog.text


@pytest.mark.parametrize(
    "error",
    [
        InsufficientPermissions("denied"),
        ResourceTemporarilyUnavailable("wait", backoff_time=60),
        RateLimited("limited", backoff_time=60),
        MediaNotFoundError("limited", translation_key="rate_limited"),
    ],
)
async def test_dynamic_album_detection_does_not_fall_back_on_wait_or_permission(
    playlists: PlaylistController, error: Exception
) -> None:
    """A playback probe never retries through tracks when access is denied or a service says wait."""
    playlist = _playlist("Dynamic")
    playlist.is_dynamic = True
    with (
        patch.object(playlists, "_dynamic_album_provider", AsyncMock(side_effect=error)),
        pytest.raises(type(error)),
    ):
        await playlists.dynamic_album(playlist, fallback_to_tracks=True)


async def test_dynamic_album_fallback_does_not_skip_playlist_access(
    playlists: PlaylistController,
) -> None:
    """The ordinary track path checks visibility again after an inconclusive playback probe."""
    playlist = _playlist("Hidden dynamic", PlaylistAccess(owner=OWNER.user_id))
    playlist.is_dynamic = True
    added = await _add(playlists, playlist)

    with _as_user(MEMBER):
        assert await playlists.dynamic_album(added, fallback_to_tracks=True) == (False, None)
        with pytest.raises(MediaNotFoundError):
            await playlists.tracks(added.item_id, "library", allow_dynamic_tracks=True)


async def test_dynamic_album_selection_error_does_not_fall_back(
    playlists: PlaylistController,
) -> None:
    """A confirmed album feed never becomes a track feed when album selection fails."""
    playlist = _playlist("Dynamic")
    playlist.is_dynamic = True
    provider = MagicMock()
    provider.has_dynamic_playlist_album_feed = AsyncMock(return_value=True)
    provider.get_dynamic_playlist_album = AsyncMock(side_effect=MediaNotFoundError("album missing"))
    with (
        patch.object(playlists, "_dynamic_album_provider", AsyncMock(return_value=("p", provider))),
        pytest.raises(MediaNotFoundError, match="album missing"),
    ):
        await playlists.dynamic_album(playlist, fallback_to_tracks=True)


async def test_internal_callers_see_every_playlist(playlists: PlaylistController) -> None:
    """Without a user context (metadata refresh, background tasks) nothing is hidden."""
    added = await _add(playlists, _playlist("Internal", PlaylistAccess(owner=OWNER.user_id)))
    builtin_id = next(iter(added.provider_mappings)).item_id

    with _as_user(None):
        assert (await playlists.get(added.item_id, "library")).item_id == added.item_id
        with pytest.raises(ProviderUnavailableError):
            await playlists.tracks(builtin_id, "builtin")
        playlists.check_removal_allowed(added)


async def test_sync_update_keeps_the_record(playlists: PlaylistController) -> None:
    """A provider sync re-adds the playlist without a record, which must not drop it."""
    access = PlaylistAccess(owner=OWNER.user_id, sharing=ProviderSharing.MEMBERS)
    added = await _add(playlists, _playlist("Resynced", access))
    builtin_id = next(iter(added.provider_mappings)).item_id

    resynced = await _add(playlists, _playlist("Resynced", item_id=builtin_id))

    assert resynced.item_id == added.item_id
    assert resynced.access == access


async def test_get_library_item_command_hides_hidden_playlists(
    playlists: PlaylistController, music_mass_module: MusicAssistant
) -> None:
    """The library lookup command does not hand out a playlist the caller may not see."""
    added = await _add(playlists, _playlist("Looked up", PlaylistAccess(owner=OWNER.user_id)))
    lookup = music_mass_module.music.get_library_item_by_prov_id

    with _as_user(OWNER):
        found = await lookup(MediaType.PLAYLIST, added.item_id, "library")
    assert found is not None
    assert found.item_id == added.item_id
    with _as_user(MEMBER):
        assert await lookup(MediaType.PLAYLIST, added.item_id, "library") is None


async def test_genre_overview_hides_hidden_playlists(
    playlists: PlaylistController, music_mass_module: MusicAssistant
) -> None:
    """The playlists row of a genre overview only holds what the caller may see."""
    added = await _add(playlists, _playlist("Genre bound", PlaylistAccess(owner=OWNER.user_id)))
    genre = await music_mass_module.music.genres.add_item_to_library(
        Genre(item_id="0", provider="library", name=f"Genre {uuid4().hex}", provider_mappings=set())
    )
    await music_mass_module.music.database.insert(
        DB_TABLE_GENRE_MEDIA_ITEM_MAPPING,
        {
            "genre_id": int(genre.item_id),
            "media_id": int(added.item_id),
            "media_type": MediaType.PLAYLIST.value,
        },
    )

    with _as_user(OWNER):
        owner_rows = await music_mass_module.music.genres.get_overview(genre.item_id)
    with _as_user(MEMBER):
        member_rows = await music_mass_module.music.genres.get_overview(genre.item_id)

    assert [x.item_id for row in owner_rows for x in row.items] == [added.item_id]
    assert member_rows == []


async def test_search_results_are_cached_per_user(
    playlists: PlaylistController, music_mass_module: MusicAssistant
) -> None:
    """A cached search never serves one user the private playlists of another."""
    added = await _add(playlists, _playlist("Cachedsearch", PlaylistAccess(owner=OWNER.user_id)))
    cache_keys: list[str] = []

    async def fake_cache_get(key: str, **_kwargs: Any) -> None:
        cache_keys.append(key)

    # an empty library search retries through the translations controller
    translations = MagicMock()
    translations.reverse_lookup_media_names = AsyncMock(return_value=[])
    with (
        patch.object(music_mass_module.cache, "get", fake_cache_get),
        patch.object(music_mass_module.cache, "set", AsyncMock()),
        patch.object(music_mass_module, "translations", translations, create=True),
    ):
        with _as_user(OWNER):
            owner_results = await music_mass_module.music.search(
                "Cachedsearch", providers=["library"]
            )
        with _as_user(MEMBER):
            member_results = await music_mass_module.music.search(
                "Cachedsearch", providers=["library"]
            )
        # the same member, demoted to guest, gets an entry of its own as well
        with _as_user(User(user_id=MEMBER.user_id, username=MEMBER.username, role=UserRole.GUEST)):
            await music_mass_module.music.search("Cachedsearch", providers=["library"])

    assert [x.item_id for x in owner_results.playlists] == [added.item_id]
    assert member_results.playlists == []
    assert len(set(cache_keys)) == 3


async def test_favorite_removal_hides_hidden_playlists(
    playlists: PlaylistController, music_mass_module: MusicAssistant
) -> None:
    """The favorite of a playlist is only changed by someone who may see it."""
    added = await _add(playlists, _playlist("Favorite", PlaylistAccess(owner=OWNER.user_id)))
    await playlists.set_favorite(added.item_id, True, [OWNER.user_id])
    remove = music_mass_module.music.remove_item_from_favorites

    with _as_user(MEMBER), pytest.raises(MediaNotFoundError):
        await remove(MediaType.PLAYLIST, added.item_id)
    with _as_user(OWNER):
        assert (await playlists.get_library_item(added.item_id)).favorite is True
        await remove(MediaType.PLAYLIST, added.item_id)
        assert (await playlists.get_library_item(added.item_id)).favorite is None


async def test_sync_lookups_stay_unfiltered(playlists: PlaylistController) -> None:
    """The lookups the library sync uses find a hidden playlist, so it is never added twice."""
    added = await _add(playlists, _playlist("Synced", PlaylistAccess(owner=OWNER.user_id)))

    with _as_user(MEMBER):
        found = await playlists.get_library_item_by_prov_mappings(added.provider_mappings)
    assert found is not None
    assert found.item_id == added.item_id


@pytest.mark.parametrize(
    ("user", "expected"),
    [
        pytest.param(
            OWNER,
            PlaylistAccess(owner=OWNER.user_id, sharing=ProviderSharing.MEMBERS),
            id="member",
        ),
        pytest.param(HA_SYSTEM, None, id="home-assistant-system-user"),
        pytest.param(None, None, id="internal"),
    ],
)
async def test_create_playlist_records_the_creator_as_owner(
    playlists: PlaylistController,
    music_mass_module: MusicAssistant,
    user: User | None,
    expected: PlaylistAccess | None,
) -> None:
    """
    A new playlist is owned by its creator and shared with all users except guests.

    System callers make playlists of the whole home.
    """
    provider = MagicMock()
    provider.domain = provider.instance_id = "builtin"
    provider.name = "Music Assistant"
    provider.supported_features = {
        ProviderFeature.PLAYLIST_CREATE_TRACKS,
        ProviderFeature.PLAYLIST_TRACKS_EDIT,
    }
    provider.create_playlist = AsyncMock(return_value=_playlist("Created"))

    with (
        _as_user(user),
        patch.object(music_mass_module, "get_provider", return_value=provider),
        patch("music_assistant.controllers.music.media.playlists.MusicProvider", MagicMock),
    ):
        created = await playlists.create_playlist("Created", media_types=[MediaType.TRACK])

    assert created.access == expected


async def test_home_assistant_plays_a_new_playlist_until_it_is_made_personal(
    playlists: PlaylistController, music_mass_module: MusicAssistant
) -> None:
    """The Home Assistant account verifies and plays a new playlist, but not a personal one."""
    provider = MagicMock()
    provider.domain = provider.instance_id = "builtin"
    provider.name = "Music Assistant"
    provider.supported_features = {ProviderFeature.PLAYLIST_CREATE_TRACKS}
    provider.create_playlist = AsyncMock(return_value=_playlist("For automations"))
    # a music source of the owner alone narrows the sources of the Home Assistant account
    sources = {
        "builtin": None,
        "spotify--owner": ProviderAccess(owner=OWNER.user_id, sharing=ProviderSharing.PRIVATE),
    }
    set_music_source_access(music_mass_module, sources)
    music = music_mass_module.music
    try:
        with (
            _as_user(OWNER),
            patch.object(music_mass_module, "get_provider", return_value=provider),
            patch("music_assistant.controllers.music.media.playlists.MusicProvider", MagicMock),
        ):
            created = await playlists.create_playlist("For automations")
        # the uri Home Assistant builds for a library playlist
        uri = f"library://playlist/{created.item_id}"
        with _as_user(HA_SYSTEM):
            assert await music.verify_item_uri(uri) is True
        music.check_item_playable_for_user(created, HA_SYSTEM)

        with _as_user(OWNER):
            personal = await playlists.set_access(
                created.item_id, ProviderSharing.PRIVATE, owner=OWNER.user_id
            )
        with _as_user(HA_SYSTEM):
            assert await music.verify_item_uri(uri) is False
        with pytest.raises(MediaNotFoundError):
            music.check_item_playable_for_user(personal, HA_SYSTEM)
    finally:
        for instance_id in sources:
            music_mass_module.config.remove(f"{CONF_PROVIDERS}/{instance_id}")


@pytest.mark.parametrize("strict", [True, False], ids=["strict", "domain-fallback"])
async def test_create_playlist_only_on_a_source_of_the_user(
    playlists: PlaylistController, music_mass_module: MusicAssistant, strict: bool
) -> None:
    """A member creates a playlist on its own account, never on a hidden one."""
    theirs, mine = "spotify--theirs", "spotify--mine"
    providers: dict[str, MagicMock] = {}
    for instance_id in (theirs, mine):
        provider = providers[instance_id] = MagicMock(spec=MusicProvider)
        provider.domain, provider.instance_id, provider.name = "spotify", instance_id, instance_id
        provider.type, provider.available = ProviderType.MUSIC, True
        provider.is_streaming_provider = True
        provider.supported_features = {ProviderFeature.PLAYLIST_CREATE_TRACKS}
        provider.create_playlist = AsyncMock(
            return_value=_playlist("Created", provider_domain=instance_id)
        )
    sources = {
        theirs: ProviderAccess(owner=OWNER.user_id, sharing=ProviderSharing.PRIVATE),
        mine: ProviderAccess(owner=MEMBER.user_id, sharing=ProviderSharing.PRIVATE),
    }
    set_music_source_access(music_mass_module, sources)
    try:
        with (
            _as_user(MEMBER),
            patch.object(
                music_mass_module, "get_provider", side_effect=lambda x, **_: providers.get(x)
            ),
            patch.object(
                music_mass_module, "get_provider_instances", return_value=list(providers.values())
            ),
            patch("music_assistant.controllers.music.media.playlists.MusicProvider", MagicMock),
        ):
            if strict:
                with pytest.raises(InsufficientPermissions):
                    await playlists.create_playlist(
                        "Created", provider_instance_or_domain=theirs, strict_provider_instance=True
                    )
            else:
                # the hidden account of the service is served by the member's own one
                await playlists.create_playlist("Created", provider_instance_or_domain=theirs)
                providers[mine].create_playlist.assert_awaited_once()
            await playlists.create_playlist(
                "Created", provider_instance_or_domain=mine, strict_provider_instance=strict
            )
        # the library mirrors a mapping onto the sibling account, so the request is what counts
        providers[theirs].create_playlist.assert_not_awaited()
        assert providers[mine].create_playlist.await_count == (1 if strict else 2)
    finally:
        for instance_id in sources:
            music_mass_module.config.remove(f"{CONF_PROVIDERS}/{instance_id}")


@pytest.mark.parametrize("name", ["AC/DC Mix", "Rock... Mix", "Back\\slash"])
async def test_create_playlist_accepts_path_characters_in_the_name(
    playlists: PlaylistController, music_mass_module: MusicAssistant, name: str
) -> None:
    """A playlist name may contain slashes and dots; the provider receives it unchanged."""
    provider = MagicMock()
    provider.domain = provider.instance_id = "builtin"
    provider.name = "Music Assistant"
    provider.supported_features = {
        ProviderFeature.PLAYLIST_CREATE_TRACKS,
        ProviderFeature.PLAYLIST_TRACKS_EDIT,
    }
    provider.create_playlist = AsyncMock(return_value=_playlist(name))

    with (
        _as_user(None),
        patch.object(music_mass_module, "get_provider", return_value=provider),
        patch("music_assistant.controllers.music.media.playlists.MusicProvider", MagicMock),
    ):
        await playlists.create_playlist(name, media_types=[MediaType.TRACK])

    provider.create_playlist.assert_awaited_once_with(name, media_types={MediaType.TRACK})


async def test_owner_shares_its_playlist(
    playlists: PlaylistController, music_mass_module: MusicAssistant
) -> None:
    """The owner decides who may see its playlist and whether they may edit it."""
    added = await _add(playlists, _playlist("Mine", PlaylistAccess(owner=OWNER.user_id)))

    with _as_user(OWNER):
        updated = await playlists.set_access(
            added.item_id,
            ProviderSharing.SELECTED,
            owner=OWNER.user_id,
            shared_users=[MEMBER.user_id, OWNER.user_id, MEMBER.user_id],
            collaborative=True,
        )

    assert updated.access == PlaylistAccess(
        owner=OWNER.user_id,
        sharing=ProviderSharing.SELECTED,
        shared_users=[MEMBER.user_id],
        collaborative=True,
    )
    assert added.item_id in await _visible_ids(playlists, MEMBER)
    # cached search results held the playlists a user could see before the change
    dropped = music_mass_module.cache.delete
    assert isinstance(dropped, AsyncMock)
    dropped.assert_awaited_once_with(None, category=CACHE_CATEGORY_SEARCH_RESULTS, provider="music")


async def test_set_access_refuses_everyone_but_the_owner_or_an_admin(
    playlists: PlaylistController,
) -> None:
    """A member the playlist is shared with may not change its sharing or owner."""
    added = await _add(
        playlists,
        _playlist("Shared", PlaylistAccess(owner=OWNER.user_id, sharing=ProviderSharing.MEMBERS)),
    )

    with _as_user(MEMBER), pytest.raises(InsufficientPermissions) as err:
        await playlists.set_access(added.item_id, ProviderSharing.EVERYONE, owner=OWNER.user_id)
    assert err.value.translation_key == "playlist_not_owned"
    with _as_user(OWNER), pytest.raises(InsufficientPermissions):
        await playlists.set_access(added.item_id, ProviderSharing.PRIVATE, owner=MEMBER.user_id)
    with _as_user(ADMIN):
        updated = await playlists.set_access(
            added.item_id, ProviderSharing.PRIVATE, owner=MEMBER.user_id
        )
    assert updated.access == PlaylistAccess(owner=MEMBER.user_id)
    # a library manager repairs a private playlist it can not see itself
    with _as_user(ADMIN):
        repaired = await playlists.set_access(
            added.item_id, ProviderSharing.MEMBERS, owner=OWNER.user_id
        )
    assert repaired.access == PlaylistAccess(owner=OWNER.user_id, sharing=ProviderSharing.MEMBERS)


async def test_set_access_validates_the_users_on_the_record(
    playlists: PlaylistController,
) -> None:
    """Unknown users are refused; a guest and the Home Assistant system user can not own one."""
    added = await _add(playlists, _playlist("Validated"))

    with _as_user(ADMIN), pytest.raises(InvalidDataError) as err:
        await playlists.set_access(added.item_id, ProviderSharing.PRIVATE, owner="nobody")
    assert err.value.translation_key == "unknown_or_disabled_user"
    assert err.value.translation_args == ["nobody"]
    with _as_user(ADMIN), pytest.raises(InvalidDataError) as err:
        await playlists.set_access(added.item_id, ProviderSharing.PRIVATE, owner=GUEST.user_id)
    assert err.value.translation_key == "playlist_owner_must_be_member"
    with _as_user(ADMIN), pytest.raises(InvalidDataError) as err:
        await playlists.set_access(
            added.item_id, ProviderSharing.SELECTED, owner=OWNER.user_id, shared_users=["nobody"]
        )
    assert err.value.translation_key == "unknown_or_disabled_user"
    assert err.value.translation_args == ["nobody"]
    with _as_user(ADMIN), pytest.raises(InvalidDataError) as err:
        await playlists.set_access(added.item_id, ProviderSharing.PRIVATE, owner=HA_SYSTEM.user_id)
    assert err.value.translation_key == "playlist_owner_must_be_member"
    with _as_user(MEMBER), pytest.raises(InsufficientPermissions):
        # a playlist of the whole home is only handed out by an admin
        await playlists.set_access(added.item_id, ProviderSharing.PRIVATE, owner=MEMBER.user_id)


async def test_set_access_keeps_an_ownerless_playlist_visible(
    playlists: PlaylistController,
) -> None:
    """A playlist without an owner must be shared with someone, and only an admin edits it."""
    added = await _add(playlists, _playlist("Curated"))

    with _as_user(ADMIN), pytest.raises(InvalidDataError):
        await playlists.set_access(added.item_id, ProviderSharing.PRIVATE)
    with _as_user(ADMIN), pytest.raises(InvalidDataError):
        await playlists.set_access(added.item_id, ProviderSharing.SELECTED, shared_users=[])
    with _as_user(ADMIN):
        curated = await playlists.set_access(added.item_id, ProviderSharing.MEMBERS)
    assert curated.access == PlaylistAccess(owner=None, sharing=ProviderSharing.MEMBERS)
    assert added.item_id in await _visible_ids(playlists, MEMBER)
    with _as_user(MEMBER), pytest.raises(InsufficientPermissions):
        await playlists.add_playlist_tracks(added.item_id, ["library://track/1"])


async def test_set_access_refuses_a_music_service_playlist(playlists: PlaylistController) -> None:
    """A playlist of a music service keeps following the sharing of that service."""
    added = await _add(playlists, _playlist("Service", provider_domain="spotify"))

    with _as_user(ADMIN), pytest.raises(InvalidDataError) as err:
        await playlists.set_access(added.item_id, ProviderSharing.PRIVATE, owner=OWNER.user_id)
    assert err.value.translation_key == "playlist_follows_source"


@pytest.mark.parametrize(
    ("access", "user", "allowed"),
    [
        pytest.param(None, MEMBER, True, id="household-anyone"),
        pytest.param(
            PlaylistAccess(owner=OWNER.user_id, sharing=ProviderSharing.MEMBERS),
            OWNER,
            True,
            id="shared-owner",
        ),
        pytest.param(
            PlaylistAccess(owner=OWNER.user_id, sharing=ProviderSharing.MEMBERS),
            MEMBER,
            False,
            id="shared-member",
        ),
        pytest.param(
            PlaylistAccess(owner=OWNER.user_id, sharing=ProviderSharing.MEMBERS),
            ADMIN,
            True,
            id="shared-admin",
        ),
        pytest.param(
            PlaylistAccess(
                owner=OWNER.user_id, sharing=ProviderSharing.MEMBERS, collaborative=True
            ),
            MEMBER,
            True,
            id="collaborative-member",
        ),
        pytest.param(
            PlaylistAccess(owner=OWNER.user_id, collaborative=True),
            MEMBER,
            False,
            id="collaborative-but-private",
        ),
        pytest.param(PlaylistAccess(owner=OWNER.user_id), ADMIN, True, id="private-admin"),
    ],
)
async def test_editing_the_items_needs_the_owner_unless_collaborative(
    playlists: PlaylistController,
    music_mass_module: MusicAssistant,
    access: PlaylistAccess | None,
    user: User,
    allowed: bool,
) -> None:
    """Adding and removing items is for the owner, or for everyone once the flag is set."""
    added = await _add(playlists, _playlist("Edited", access))
    expected_error: type[Exception] = InsufficientPermissions
    if access is not None and access.sharing == ProviderSharing.PRIVATE and user != OWNER:
        expected_error = MediaNotFoundError

    with (
        _as_user(user),
        patch.object(music_mass_module.tasks, "run_background_task") as run_task,
    ):
        if allowed:
            await playlists.add_playlist_tracks(added.item_id, ["library://track/1"])
            await playlists.remove_playlist_tracks(added.item_id, (1,), ["library://track/1"])
            assert run_task.call_count == 2
        else:
            with pytest.raises(expected_error):
                await playlists.add_playlist_tracks(added.item_id, ["library://track/1"])
            with pytest.raises(expected_error):
                await playlists.remove_playlist_tracks(added.item_id, (1,))
            run_task.assert_not_called()


@pytest.mark.parametrize(
    ("access", "provider_domain", "user", "expected_error"),
    [
        pytest.param(None, "builtin", MEMBER, None, id="ownerless-member"),
        pytest.param(
            PlaylistAccess(owner=OWNER.user_id), "builtin", OWNER, None, id="private-owner"
        ),
        pytest.param(
            PlaylistAccess(owner=OWNER.user_id),
            "builtin",
            MEMBER,
            MediaNotFoundError,
            id="private-member",
        ),
        pytest.param(
            PlaylistAccess(owner=OWNER.user_id), "builtin", ADMIN, None, id="private-admin"
        ),
        pytest.param(
            PlaylistAccess(
                owner=OWNER.user_id, sharing=ProviderSharing.MEMBERS, collaborative=True
            ),
            "builtin",
            MEMBER,
            InsufficientPermissions,
            id="collaborative-member",
        ),
        pytest.param(None, "spotify", MEMBER, InsufficientPermissions, id="service-member"),
        pytest.param(None, "spotify", ADMIN, None, id="service-admin"),
    ],
)
async def test_update_needs_the_owner_unless_there_is_none(
    playlists: PlaylistController,
    access: PlaylistAccess | None,
    provider_domain: str,
    user: User,
    expected_error: type[Exception] | None,
) -> None:
    """A member updates its own Music Assistant playlist or one without an owner, an admin any."""
    added = await _add(playlists, _playlist("Before", access, provider_domain))
    update = deepcopy(added)
    update.name = "After"
    # who a playlist serves is only set through set_access
    update.access = PlaylistAccess(owner=MEMBER.user_id, sharing=ProviderSharing.EVERYONE)

    with _as_user(user):
        if expected_error is None:
            await playlists.update_playlist(added.item_id, update, overwrite=True)
        else:
            with pytest.raises(expected_error):
                await playlists.update_playlist(added.item_id, update, overwrite=True)

    stored = await playlists.get_library_item(added.item_id)
    assert stored.name == ("Before" if expected_error else "After")
    assert stored.access == added.access


async def test_update_refuses_a_member_a_playlist_that_is_not_editable(
    playlists: PlaylistController,
) -> None:
    """A playlist the app does not offer for editing, such as the favorites, stays with an admin."""
    playlist = _playlist("Not editable")
    playlist.is_editable = False
    added = await _add(playlists, playlist)
    hidden = _playlist("Hidden and not editable", PlaylistAccess(owner=OWNER.user_id))
    hidden.is_editable = False
    hidden_added = await _add(playlists, hidden)
    update = deepcopy(added)
    update.name = "Renamed"

    with _as_user(MEMBER), pytest.raises(InsufficientPermissions):
        await playlists.update_playlist(added.item_id, update, overwrite=True)
    with _as_user(MEMBER), pytest.raises(MediaNotFoundError):
        # a playlist the member may not see is not even confirmed to exist
        await playlists.update_playlist(hidden_added.item_id, hidden_added, overwrite=True)
    with _as_user(ADMIN):
        await playlists.update_playlist(added.item_id, update, overwrite=True)

    assert (await playlists.get_library_item(added.item_id)).name == "Renamed"


async def test_update_by_a_member_only_changes_the_name_and_image(
    playlists: PlaylistController,
) -> None:
    """Whatever else a member sends along, only the name and image of the playlist change."""
    added = await _add(playlists, _playlist("Mine", PlaylistAccess(owner=OWNER.user_id)))
    update = deepcopy(added)
    update.name = "Renamed"
    update.sort_name = "renamed playlist"
    update.metadata.images = UniqueList(
        [
            MediaItemImage(
                type=ImageType.THUMB, path="https://example.com/cover.jpg", provider="builtin"
            )
        ]
    )
    update.provider_mappings = {
        ProviderMapping(item_id="taken", provider_domain="spotify", provider_instance="spotify")
    }
    update.is_editable = False
    update.is_dynamic = True

    with _as_user(OWNER):
        await playlists.update_playlist(added.item_id, update, overwrite=True)

    stored = await playlists.get_library_item(added.item_id)
    assert stored.name == "Renamed"
    assert stored.sort_name == "renamed playlist"
    assert stored.image is not None
    assert stored.image.path == "https://example.com/cover.jpg"
    assert {(x.provider_instance, x.item_id) for x in stored.provider_mappings} == {
        (x.provider_instance, x.item_id) for x in added.provider_mappings
    }
    assert stored.is_editable
    assert not stored.is_dynamic


async def test_only_the_playlist_update_command_is_open_to_members(
    music_mass_module: MusicAssistant,
) -> None:
    """The playlist update command checks the caller itself, the others need library.manage."""
    scopes = {
        command: handler.required_scope
        for command, handler in music_mass_module.command_handlers.items()
        if command.startswith("music/") and command.endswith("/update")
    }

    assert scopes.pop("music/playlists/update") == Scope.LIBRARY_WRITE
    assert "music/tracks/update" in scopes
    assert set(scopes.values()) == {Scope.LIBRARY_MANAGE}


async def test_removal_needs_the_owner_even_when_collaborative(
    playlists: PlaylistController,
) -> None:
    """Deleting a personal playlist stays with its owner or an admin."""
    access = PlaylistAccess(
        owner=OWNER.user_id, sharing=ProviderSharing.MEMBERS, collaborative=True
    )
    added = await _add(playlists, _playlist("Removed", access))
    household = await _add(playlists, _playlist("Household"))

    private = await _add(playlists, _playlist("Private", PlaylistAccess(owner=OWNER.user_id)))

    with _as_user(MEMBER), pytest.raises(InsufficientPermissions):
        playlists.check_removal_allowed(added)
    with _as_user(MEMBER), pytest.raises(MediaNotFoundError):
        # a hidden playlist is not even confirmed to exist
        playlists.check_removal_allowed(private)
    with _as_user(ADMIN):
        # a library manager is never masked
        playlists.check_removal_allowed(private)
    with _as_user(MEMBER):
        playlists.check_removal_allowed(household)
    with _as_user(OWNER):
        playlists.check_removal_allowed(added)
    with _as_user(ADMIN):
        playlists.check_removal_allowed(added)


async def test_library_remove_command_checks_the_owner(
    playlists: PlaylistController, music_mass_module: MusicAssistant
) -> None:
    """The library remove command asks the controller before it deletes the playlist."""
    access = PlaylistAccess(owner=OWNER.user_id, sharing=ProviderSharing.MEMBERS)
    added = await _add(playlists, _playlist("Removed by command", access))

    with _as_user(MEMBER), pytest.raises(InsufficientPermissions):
        await music_mass_module.music.remove_item_from_library(MediaType.PLAYLIST, added.item_id)
    with _as_user(None):
        assert (await playlists.get_library_item(added.item_id)).access == access

    with _as_user(OWNER):
        await music_mass_module.music.remove_item_from_library(MediaType.PLAYLIST, added.item_id)
    with _as_user(None), pytest.raises(MediaNotFoundError):
        await playlists.get_library_item(added.item_id)


async def test_adding_a_hidden_playlist_as_source_is_refused_inside_the_task(
    playlists: PlaylistController, music_mass_module: MusicAssistant
) -> None:
    """The items to add are resolved as the caller, so a hidden playlist can not be copied."""
    hidden = await _add(playlists, _playlist("Hidden source", PlaylistAccess(owner=OWNER.user_id)))
    target = await _add(playlists, _playlist("Target", PlaylistAccess(owner=MEMBER.user_id)))
    read_only = await _add(
        playlists,
        _playlist(
            "Read only", PlaylistAccess(owner=OWNER.user_id, sharing=ProviderSharing.MEMBERS)
        ),
    )
    provider = MagicMock()
    provider.domain = provider.instance_id = "builtin"
    provider.available = True
    provider.supported_features = {ProviderFeature.PLAYLIST_TRACKS_EDIT}
    provider.get_playlist_tracks = AsyncMock(return_value=[])

    with (
        patch.object(music_mass_module, "get_provider", return_value=provider),
        patch("music_assistant.controllers.music.media.playlists.MusicProvider", MagicMock),
    ):
        with pytest.raises(MediaNotFoundError):
            await playlists._handle_add_playlist_tracks(
                target.item_id, [f"library://playlist/{hidden.item_id}"], MEMBER.user_id
            )
        # the right to edit the target is checked again when the task runs
        with pytest.raises(InsufficientPermissions):
            await playlists._handle_add_playlist_tracks(read_only.item_id, [], MEMBER.user_id)
        # as is the account itself: disabled, removed or without the right to change the library
        with pytest.raises(InsufficientPermissions):
            await playlists._handle_add_playlist_tracks(target.item_id, [], "user-gone")
        with pytest.raises(InsufficientPermissions):
            await playlists._handle_add_playlist_tracks(target.item_id, [], GUEST.user_id)


async def test_a_music_assistant_playlist_takes_no_uri_of_a_hidden_source(
    playlists: PlaylistController, music_mass_module: MusicAssistant
) -> None:
    """The builtin provider stores the uri as given, so one naming a hidden source is left out."""
    target = await _add(playlists, _playlist("Target", PlaylistAccess(owner=MEMBER.user_id)))
    provider = MagicMock(spec=BuiltinProvider)
    provider.domain = provider.instance_id = "builtin"
    provider.type, provider.available = ProviderType.MUSIC, True
    provider.supported_features = {ProviderFeature.PLAYLIST_TRACKS_EDIT}
    provider.get_playlist_tracks = AsyncMock(return_value=[])
    provider.add_playlist_items = AsyncMock(return_value=[])
    sources = {
        "builtin": None,
        "spotify_theirs": ProviderAccess(owner=OWNER.user_id, sharing=ProviderSharing.PRIVATE),
        "spotify_mine": ProviderAccess(owner=MEMBER.user_id, sharing=ProviderSharing.PRIVATE),
        "qobuz--theirs": ProviderAccess(owner=OWNER.user_id, sharing=ProviderSharing.PRIVATE),
    }
    set_music_source_access(music_mass_module, sources)
    try:
        with patch.object(music_mass_module, "get_provider", return_value=provider):
            # by instance id, and by domain of a service the user has no account of; the
            # rest of the batch is still added
            await playlists._handle_add_playlist_tracks(
                target.item_id,
                [
                    "spotify_theirs://track/t1",
                    "spotify_mine://track/t1",
                    "qobuz://track/t1",
                    "library://track/1",
                ],
                MEMBER.user_id,
            )
        provider.add_playlist_items.assert_awaited_once_with(
            next(iter(target.provider_mappings)).item_id,
            ["spotify_mine://track/t1", "library://track/1"],
            {},
        )
    finally:
        for instance_id in sources:
            music_mass_module.config.remove(f"{CONF_PROVIDERS}/{instance_id}")


async def test_add_task_does_not_count_items_the_provider_skipped(
    playlists: PlaylistController, music_mass_module: MusicAssistant
) -> None:
    """Items the provider reports as skipped are not counted as added."""
    target = await _add(playlists, _playlist("Partial add", provider_domain="deezer"))
    provider = MagicMock()
    provider.domain = provider.instance_id = "deezer"
    provider.available = True
    provider.supported_features = {ProviderFeature.PLAYLIST_TRACKS_EDIT}
    provider.get_playlist_tracks = AsyncMock(return_value=[])
    provider.forget_playlist_tracks = AsyncMock()

    async def add_tracks(_prov_playlist_id: str, uris: list[str]) -> None:
        report_current_task_failure(f"Can't add {uris[-1]}")

    provider.add_playlist_tracks = AsyncMock(side_effect=add_tracks)
    task = BackgroundTask(name="add")
    progress_texts: list[str | None] = []

    def add_failure(_task_id: str, _message: str) -> None:
        task.failure_count += 1

    context = TaskExecutionContext(
        task_id=task.id,
        get_task=lambda _task_id: task,
        update_progress=lambda _task_id, _progress, text: progress_texts.append(text),
        update_progress_text=lambda _task_id, text: progress_texts.append(text),
        add_failure=add_failure,
        update_report=lambda _task_id, _markdown: None,
    )
    token = ACTIVE_TASK_CONTEXT.set(context)
    try:
        with (
            patch.object(music_mass_module, "get_provider", return_value=provider),
            patch("music_assistant.controllers.music.media.playlists.MusicProvider", MagicMock),
            patch.object(playlists, "_request_metadata_refresh", AsyncMock()),
        ):
            await playlists._handle_add_playlist_tracks(
                target.item_id,
                ["deezer://track/1", "deezer://track/2", "deezer://track/3"],
                MEMBER.user_id,
            )
    finally:
        ACTIVE_TASK_CONTEXT.reset(token)

    assert progress_texts[-1] == "Added 2 item(s) to playlist, 1 left out"


async def test_library_add_command_ignores_a_supplied_record(
    music_mass_module: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adding a playlist through the generic library command never sets its owner or sharing."""
    monkeypatch.setattr(music_mass_module.metadata, "update_metadata", AsyncMock())
    crafted = _playlist("Crafted", PlaylistAccess(owner=OWNER.user_id))
    provider = MagicMock(spec=BuiltinProvider)
    provider.domain = provider.instance_id = "builtin"
    provider.available = True
    provider.library_add = AsyncMock()
    # the playlist is read from the builtin provider, not taken from the caller
    provider.get_playlist = AsyncMock(
        return_value=_playlist(
            "Stored",
            PlaylistAccess(owner=OWNER.user_id, sharing=ProviderSharing.EVERYONE),
            item_id=crafted.item_id,
        )
    )

    with _as_user(MEMBER), patch.object(music_mass_module, "get_provider", return_value=provider):
        added = await music_mass_module.music.add_item_to_library(crafted)

    assert isinstance(added, Playlist)
    assert added.name == "Stored"
    assert added.access is None


async def test_library_add_command_fetches_a_playlist_instead_of_trusting_it(
    playlists: PlaylistController,
    music_mass_module: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crafted playlist can neither move another playlist's mapping nor reach a hidden one."""
    monkeypatch.setattr(music_mass_module.metadata, "update_metadata", AsyncMock())
    private = await _add(
        playlists, _playlist("Private target", PlaylistAccess(owner=OWNER.user_id))
    )
    own = await _add(playlists, _playlist("Own target", PlaylistAccess(owner=MEMBER.user_id)))
    service = await _add(playlists, _playlist("Service target", provider_domain="spotify"))

    def crafted(target: Playlist) -> Playlist:
        playlist = _playlist("Crafted", item_id=next(iter(target.provider_mappings)).item_id)
        playlist.provider_mappings |= service.provider_mappings
        playlist.is_editable = False
        return playlist

    with _as_user(MEMBER), pytest.raises(MediaNotFoundError):
        await music_mass_module.music.add_item_to_library(crafted(private), overwrite_existing=True)
    with _as_user(MEMBER):
        await music_mass_module.music.add_item_to_library(crafted(own), overwrite_existing=True)

    for playlist in (private, own, service):
        stored = await playlists.get_library_item(playlist.item_id)
        assert stored.provider_mappings == playlist.provider_mappings
    stored_own = await playlists.get_library_item(own.item_id)
    assert stored_own.name == "Own target"
    assert stored_own.is_editable


async def test_library_add_of_a_matching_item_needs_the_right_to_edit(
    playlists: PlaylistController,
) -> None:
    """Re-adding a provider item that matches a personal playlist rewrites it only for its owner."""
    access = PlaylistAccess(
        owner=OWNER.user_id, sharing=ProviderSharing.MEMBERS, collaborative=True
    )
    added = await _add(playlists, _playlist("Original", access))
    builtin_id = next(iter(added.provider_mappings)).item_id

    # a collaborator may change the items, not the record itself
    with _as_user(MEMBER), pytest.raises(InsufficientPermissions):
        await playlists.add_item_to_library(
            _playlist("Hijacked", item_id=builtin_id), overwrite_existing=True
        )
    assert (await playlists.get_library_item(added.item_id)).name == "Original"
    with _as_user(OWNER):
        renamed = await playlists.add_item_to_library(
            _playlist("Renamed", item_id=builtin_id), overwrite_existing=True
        )
    assert renamed.item_id == added.item_id
    assert renamed.name == "Renamed"
    assert renamed.access == added.access


async def test_collaborator_edit_completes_its_bookkeeping(
    playlists: PlaylistController, music_mass_module: MusicAssistant
) -> None:
    """The refresh marker an item change leaves behind needs no right to rewrite the record."""
    access = PlaylistAccess(
        owner=OWNER.user_id, sharing=ProviderSharing.MEMBERS, collaborative=True
    )
    added = await _add(playlists, _playlist("Collaborative", access))
    provider = MagicMock()
    provider.domain = provider.instance_id = "builtin"
    provider.available = True
    provider.supported_features = {ProviderFeature.PLAYLIST_TRACKS_EDIT}
    provider.remove_playlist_tracks = AsyncMock()
    provider.forget_playlist_tracks = AsyncMock()
    listing = MagicMock()
    listing.__aiter__.return_value = [MagicMock(position=1, uri="a")]

    with (
        patch.object(music_mass_module, "get_provider", return_value=provider),
        patch("music_assistant.controllers.music.media.playlists.MusicProvider", MagicMock),
        patch.object(playlists, "iter_tracks", return_value=listing),
    ):
        await playlists._handle_remove_playlist_tracks(added.item_id, {(1, "a")}, MEMBER.user_id)

    provider.remove_playlist_tracks.assert_awaited_once()
    assert (await playlists.get_library_item(added.item_id)).metadata.last_refresh is None


async def test_release_user_playlists(
    playlists: PlaylistController, music_mass_module: MusicAssistant
) -> None:
    """A removed user's playlists become household playlists and it leaves every share list."""
    owned = await _add(playlists, _playlist("Owned", PlaylistAccess(owner=MEMBER.user_id)))
    sole_recipient = await _add(
        playlists,
        _playlist(
            "Sole recipient",
            PlaylistAccess(sharing=ProviderSharing.SELECTED, shared_users=[MEMBER.user_id]),
        ),
    )
    shared_with = await _add(
        playlists,
        _playlist(
            "Shared with",
            PlaylistAccess(
                owner=OWNER.user_id,
                sharing=ProviderSharing.SELECTED,
                shared_users=[MEMBER.user_id, GUEST.user_id],
            ),
        ),
    )
    untouched = await _add(playlists, _playlist("Untouched", PlaylistAccess(owner=OWNER.user_id)))
    unreadable = await _add(
        playlists, _playlist("Unreadable", PlaylistAccess(owner=MEMBER.user_id))
    )
    await music_mass_module.music.database.update(
        DB_TABLE_PLAYLISTS,
        {"item_id": int(unreadable.item_id)},
        {"access": '{"owner": "user-member", "shared_users": "not a list"}'},
    )

    await playlists.release_user_playlists(MEMBER.user_id)

    assert (await playlists.get_library_item(owned.item_id)).access is None
    # nobody would be left who may see the ownerless playlist, so it becomes household
    assert (await playlists.get_library_item(sole_recipient.item_id)).access is None
    assert (await playlists.get_library_item(shared_with.item_id)).access == PlaylistAccess(
        owner=OWNER.user_id, sharing=ProviderSharing.SELECTED, shared_users=[GUEST.user_id]
    )
    assert (await playlists.get_library_item(untouched.item_id)).access == untouched.access
    # the record only we write never looks like this, so the row must not outlive the test
    await playlists.remove_item_from_library(unreadable.item_id)


@pytest.fixture
def plugin_provider(music_mass_module: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> str:
    """Serve a plugin provider that composes playlists, such as the smart playlists, by its id."""
    instance_id = "smart_playlist"
    provider = MagicMock()
    provider.domain = provider.instance_id = instance_id
    provider.type = ProviderType.PLUGIN
    monkeypatch.setattr(
        music_mass_module,
        "get_provider",
        lambda requested, *_args, **_kwargs: provider if requested == instance_id else None,
    )
    return instance_id


async def test_a_plugin_playlist_keeps_its_record_and_is_shared_by_its_owner(
    playlists: PlaylistController, plugin_provider: str
) -> None:
    """A playlist Music Assistant composes through a plugin carries a record of its own."""
    added = await _add(
        playlists,
        _playlist("Plugin", PlaylistAccess(owner=OWNER.user_id), provider_domain=plugin_provider),
    )
    assert added.access == PlaylistAccess(owner=OWNER.user_id)

    with _as_user(OWNER):
        updated = await playlists.set_access(
            added.item_id, ProviderSharing.MEMBERS, owner=OWNER.user_id
        )

    assert updated.access == PlaylistAccess(owner=OWNER.user_id, sharing=ProviderSharing.MEMBERS)


async def test_tracks_by_plugin_id_hide_a_playlist_the_caller_may_not_see(
    playlists: PlaylistController, plugin_provider: str
) -> None:
    """The items of a private plugin playlist can not be read by its id on the plugin."""
    added = await _add(
        playlists,
        _playlist(
            "Plugin hidden", PlaylistAccess(owner=OWNER.user_id), provider_domain=plugin_provider
        ),
    )
    plugin_id = next(iter(added.provider_mappings)).item_id

    with _as_user(MEMBER), pytest.raises(MediaNotFoundError):
        await playlists.tracks(plugin_id, plugin_provider)


async def test_owner_renames_its_plugin_playlist(
    playlists: PlaylistController, plugin_provider: str
) -> None:
    """A member may change the name of a plugin playlist it owns, like a built-in one."""
    added = await _add(
        playlists,
        _playlist(
            "Plugin before", PlaylistAccess(owner=OWNER.user_id), provider_domain=plugin_provider
        ),
    )
    update = deepcopy(added)
    update.name = "Plugin after"

    with _as_user(OWNER):
        await playlists.update_playlist(added.item_id, update, overwrite=True)

    assert (await playlists.get_library_item(added.item_id)).name == "Plugin after"


SHARED_SERVICE = "spotify--owner"
HOME_SERVICE = "qobuz--home"
# who may change the playlists on the account of OWNER, shared with all, and on the one of the home
SOURCE_WRITE_CASES = [
    pytest.param(SHARED_SERVICE, OWNER, True, id="owner"),
    pytest.param(SHARED_SERVICE, MEMBER, False, id="another-user"),
    pytest.param(SHARED_SERVICE, ADMIN, False, id="admin"),
    pytest.param(SHARED_SERVICE, None, True, id="internal-caller"),
    pytest.param(HOME_SERVICE, MEMBER, True, id="source-without-owner"),
]


def _service_provider(instance_id: str) -> MagicMock:
    """Return a mocked streaming service that can create and edit playlists."""
    provider = MagicMock(spec=MusicProvider)
    provider.instance_id = provider.name = instance_id
    provider.domain = instance_id.split("--", maxsplit=1)[0]
    provider.type, provider.available = ProviderType.MUSIC, True
    provider.is_streaming_provider = True
    provider.supported_features = {
        ProviderFeature.PLAYLIST_CREATE_TRACKS,
        ProviderFeature.PLAYLIST_TRACKS_EDIT,
        ProviderFeature.PLAYLIST_TRACKS_MOVE,
    }
    provider.supported_media_types = {MediaType.TRACK}
    provider.get_playlist_tracks = AsyncMock(return_value=[])
    provider.create_playlist = AsyncMock(
        side_effect=lambda name, **_: _playlist(name, provider_domain=instance_id)
    )
    provider.add_playlist_tracks = AsyncMock(return_value=None)
    provider.remove_playlist_tracks = AsyncMock()
    provider.move_playlist_track = AsyncMock()
    provider.move_playlist_tracks = AsyncMock()
    return provider


@pytest.fixture
def services(
    music_mass_module: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> Iterator[dict[str, MagicMock]]:
    """Serve an account of OWNER that is shared with all, and one without an owner."""
    providers = {
        instance_id: _service_provider(instance_id)
        for instance_id in (SHARED_SERVICE, HOME_SERVICE, "builtin")
    }
    monkeypatch.setattr(
        music_mass_module, "get_provider", lambda requested, *_args, **_: providers.get(requested)
    )
    monkeypatch.setattr(
        MusicController, "providers", PropertyMock(return_value=list(providers.values()))
    )
    monkeypatch.setattr(music_mass_module.metadata, "update_metadata", AsyncMock())
    sources = {
        SHARED_SERVICE: ProviderAccess(owner=OWNER.user_id, sharing=ProviderSharing.EVERYONE),
        HOME_SERVICE: None,
        "builtin": None,
        # hidden from all others, so the sources of every user in these tests are narrowed
        "tidal--guest": ProviderAccess(owner=GUEST.user_id, sharing=ProviderSharing.PRIVATE),
    }
    set_music_source_access(music_mass_module, sources)
    yield providers
    for instance_id in sources:
        music_mass_module.config.remove(f"{CONF_PROVIDERS}/{instance_id}")


@pytest.mark.parametrize(("instance_id", "user", "allowed"), SOURCE_WRITE_CASES)
@pytest.mark.parametrize(
    "command",
    [
        "add_playlist_tracks",
        "add_playlist_items",
        "remove_playlist_tracks",
        "move_playlist_track",
        "move_playlist_tracks",
    ],
)
async def test_only_the_owner_of_the_source_edits_a_playlist_on_it(
    playlists: PlaylistController,
    music_mass_module: MusicAssistant,
    services: dict[str, MagicMock],
    command: str,
    instance_id: str,
    user: User | None,
    allowed: bool,
) -> None:
    """Whoever may merely see a music source is refused every change to the items on it."""
    added = await _add(playlists, _playlist("On a service", provider_domain=instance_id))
    args: tuple[Any, ...] = {
        "add_playlist_tracks": (["library://track/1"],),
        "add_playlist_items": ([],),
        "remove_playlist_tracks": ((1,), ["library://track/1"]),
        "move_playlist_track": (2, 1),
        "move_playlist_tracks": ([2, 3], 1),
    }[command]
    provider = services[instance_id]

    with (
        _as_user(user),
        patch.object(music_mass_module.tasks, "run_background_task") as run_task,
    ):
        if allowed:
            await getattr(playlists, command)(added.item_id, *args)
        else:
            with pytest.raises(InsufficientPermissions) as err:
                await getattr(playlists, command)(added.item_id, *args)
            assert err.value.translation_key == "source_playlists_owner_only"

    moves = provider.move_playlist_track.await_count + provider.move_playlist_tracks.await_count
    assert run_task.call_count + moves == (1 if allowed else 0)


@pytest.mark.parametrize(("instance_id", "user", "allowed"), SOURCE_WRITE_CASES)
async def test_a_queued_edit_needs_the_owner_of_the_source(
    playlists: PlaylistController,
    services: dict[str, MagicMock],
    instance_id: str,
    user: User | None,
    allowed: bool,
) -> None:
    """The user a queued change runs as is checked again, as the source may have changed owner."""
    added = await _add(playlists, _playlist("Queued", provider_domain=instance_id))
    user_id = user.user_id if user else None
    removal = {(1, "library://track/1")}

    if allowed:
        await playlists._handle_add_playlist_tracks(added.item_id, [], user_id)
        await playlists._handle_remove_playlist_tracks(added.item_id, removal, user_id)
        services[instance_id].get_playlist_tracks.assert_awaited()
        return
    for edit in (
        playlists._handle_add_playlist_tracks(added.item_id, [], user_id),
        playlists._handle_remove_playlist_tracks(added.item_id, removal, user_id),
    ):
        with pytest.raises(InsufficientPermissions) as err:
            await edit
        assert err.value.translation_key == "source_playlists_owner_only"
    services[instance_id].get_playlist_tracks.assert_not_awaited()


# accounts on one media server, in the order in which a read picks them
ACCOUNT_OF_OWNER = "opensubsonic--1-owner"
ACCOUNT_OF_HOME = "opensubsonic--2-home"
ACCOUNT_OF_MEMBER = "opensubsonic--3-member"


@pytest.fixture
def accounts(
    playlists: PlaylistController,  # noqa: ARG001 - replaces the streams controller
    music_mass_module: MusicAssistant,
    services: dict[str, MagicMock],
) -> Iterator[dict[str, MagicMock]]:
    """Serve accounts of OWNER, MEMBER and the home on one media server, each shared with all."""
    audio_analysis = music_mass_module.streams.audio_analysis
    audio_analysis.get_tracks_audio_metadata = AsyncMock(return_value=[None])  # type: ignore[method-assign]
    owners = {ACCOUNT_OF_OWNER: OWNER, ACCOUNT_OF_MEMBER: MEMBER, ACCOUNT_OF_HOME: None}
    for instance_id in owners:
        services[instance_id] = provider = _service_provider(instance_id)
        provider.is_streaming_provider = False
        track = Track(item_id="t1", provider=instance_id, name="One", provider_mappings=set())
        track.position = 1
        provider.get_playlist_tracks.side_effect = lambda _, page=0, track=track: (
            [] if page else [track]
        )
    set_music_source_access(
        music_mass_module,
        {
            instance_id: ProviderAccess(owner=owner.user_id, sharing=ProviderSharing.EVERYONE)
            if owner
            else None
            for instance_id, owner in owners.items()
        },
    )
    yield {instance_id: services[instance_id] for instance_id in owners}
    for instance_id in owners:
        music_mass_module.config.remove(f"{CONF_PROVIDERS}/{instance_id}")


async def _add_listed_by(
    playlists: PlaylistController, *instance_ids: str, copied_to: Iterable[str] = ()
) -> Playlist:
    """
    Add one playlist that each of these accounts lists to the library.

    :param copied_to: Accounts that only got a copy of the link, as on a streaming service.
    """
    playlist = _playlist("On the media server", provider_domain="opensubsonic")
    playlist.provider_mappings = {
        ProviderMapping(
            item_id=playlist.item_id,
            provider_domain="opensubsonic",
            provider_instance=instance_id,
            in_library=None if instance_id in copied_to else True,
        )
        for instance_id in (*instance_ids, *copied_to)
    }
    return await _add(playlists, playlist)


async def _edit(
    playlists: PlaylistController, edit: str, playlist_id: str, user: User | None
) -> None:
    """Make one change to a playlist with one track, the way its queued task or command does."""
    user_id = user.user_id if user else None
    if edit == "add":
        await playlists._handle_add_playlist_tracks(
            playlist_id, ["opensubsonic://track/t2"], user_id
        )
    elif edit == "remove":
        # named as listed for the user
        listed = [item async for item in playlists.iter_tracks(playlist_id, "library")]
        removal = {(1, str(listed[0].uri))}
        await playlists._handle_remove_playlist_tracks(playlist_id, removal, user_id)
    elif edit == "move":
        await playlists.move_playlist_track(playlist_id, 1, 2)
    else:
        await playlists.move_playlist_tracks(playlist_id, [1], 2)


def _edited(accounts: dict[str, MagicMock]) -> list[str]:
    """Return the accounts through which a playlist was changed."""
    return [
        instance_id
        for instance_id, provider in accounts.items()
        for change in (
            provider.add_playlist_tracks,
            provider.remove_playlist_tracks,
            provider.move_playlist_track,
            provider.move_playlist_tracks,
        )
        for _ in range(change.await_count)
    ]


@pytest.mark.parametrize("edit", ["add", "remove", "move", "move-block"])
@pytest.mark.parametrize(
    ("listed_by", "user", "target"),
    [
        pytest.param(
            [ACCOUNT_OF_OWNER, ACCOUNT_OF_MEMBER], MEMBER, ACCOUNT_OF_MEMBER, id="own-sorts-last"
        ),
        pytest.param(
            [ACCOUNT_OF_OWNER, ACCOUNT_OF_MEMBER], OWNER, ACCOUNT_OF_OWNER, id="own-sorts-first"
        ),
        pytest.param(
            [ACCOUNT_OF_OWNER, ACCOUNT_OF_HOME], ADMIN, ACCOUNT_OF_HOME, id="source-without-owner"
        ),
        pytest.param(
            [ACCOUNT_OF_HOME, ACCOUNT_OF_MEMBER],
            MEMBER,
            ACCOUNT_OF_MEMBER,
            id="own-sorts-after-source-without-owner",
        ),
        pytest.param(
            [ACCOUNT_OF_OWNER, ACCOUNT_OF_MEMBER], None, ACCOUNT_OF_OWNER, id="internal-caller"
        ),
        pytest.param([ACCOUNT_OF_OWNER, ACCOUNT_OF_MEMBER], ADMIN, None, id="none-writable"),
    ],
)
async def test_an_edit_goes_through_an_account_the_user_may_change(
    playlists: PlaylistController,
    accounts: dict[str, MagicMock],
    edit: str,
    listed_by: list[str],
    user: User | None,
    target: str | None,
) -> None:
    """A playlist that several accounts list is changed through the one of the user."""
    added = await _add_listed_by(playlists, *listed_by)

    with _as_user(user):
        if target is None:
            with pytest.raises(InsufficientPermissions) as err:
                await _edit(playlists, edit, added.item_id, user)
            assert err.value.translation_key == "source_playlists_owner_only"
        else:
            await _edit(playlists, edit, added.item_id, user)

    assert _edited(accounts) == ([target] if target else [])


@pytest.mark.parametrize(
    ("user", "source"),
    [
        pytest.param(MEMBER, ACCOUNT_OF_MEMBER, id="own-account"),
        pytest.param(OWNER, ACCOUNT_OF_OWNER, id="own-account-sorts-first"),
        pytest.param(ADMIN, ACCOUNT_OF_OWNER, id="no-own-account"),
        pytest.param(None, ACCOUNT_OF_OWNER, id="internal-caller"),
    ],
)
async def test_a_playlist_is_listed_from_the_account_an_edit_goes_to(
    playlists: PlaylistController,
    accounts: dict[str, MagicMock],
    user: User | None,
    source: str,
) -> None:
    """The positions a user sees are those of the copy that an edit changes."""
    added = await _add_listed_by(playlists, ACCOUNT_OF_OWNER, ACCOUNT_OF_MEMBER)

    with _as_user(user):
        listed = [item async for item in playlists.iter_tracks(added.item_id, "library")]

    assert [item.provider for item in listed] == [source]
    others = [provider for instance_id, provider in accounts.items() if instance_id != source]
    assert not any(provider.get_playlist_tracks.await_count for provider in others)


async def test_a_playlist_is_still_listed_with_the_own_account_down(
    playlists: PlaylistController, accounts: dict[str, MagicMock]
) -> None:
    """Another account that lists the playlist serves it to look at and to play."""
    added = await _add_listed_by(playlists, ACCOUNT_OF_OWNER, ACCOUNT_OF_MEMBER)
    accounts[ACCOUNT_OF_MEMBER].available = False

    with _as_user(MEMBER):
        listed = [item async for item in playlists.iter_tracks(added.item_id, "library")]

    assert [item.provider for item in listed] == [ACCOUNT_OF_OWNER]


async def test_an_edit_does_not_fall_back_on_the_account_of_another_user(
    playlists: PlaylistController, accounts: dict[str, MagicMock]
) -> None:
    """With the own account down the change fails, also when another account has the playlist."""
    added = await _add_listed_by(playlists, ACCOUNT_OF_OWNER, ACCOUNT_OF_MEMBER)
    accounts[ACCOUNT_OF_MEMBER].available = False

    with _as_user(MEMBER), pytest.raises(MediaNotFoundError):
        await _edit(playlists, "add", added.item_id, MEMBER)

    assert _edited(accounts) == []


async def test_an_edit_falls_back_on_an_account_without_an_owner(
    playlists: PlaylistController, accounts: dict[str, MagicMock]
) -> None:
    """With the own account down the change goes through an account without an owner."""
    added = await _add_listed_by(playlists, ACCOUNT_OF_HOME, ACCOUNT_OF_MEMBER)
    accounts[ACCOUNT_OF_MEMBER].available = False

    with _as_user(MEMBER):
        await _edit(playlists, "add", added.item_id, MEMBER)

    assert _edited(accounts) == [ACCOUNT_OF_HOME]


@pytest.mark.parametrize(
    ("held_by", "target"),
    [
        pytest.param(ACCOUNT_OF_HOME, ACCOUNT_OF_HOME, id="source-without-owner"),
        pytest.param(ACCOUNT_OF_OWNER, None, id="source-of-another-user"),
    ],
)
async def test_an_account_with_only_a_copied_link_is_passed_over(
    playlists: PlaylistController,
    accounts: dict[str, MagicMock],
    held_by: str,
    target: str | None,
) -> None:
    """The link copied to the user's own account is not the playlist in its library."""
    added = await _add_listed_by(playlists, held_by, copied_to=[ACCOUNT_OF_MEMBER])

    with _as_user(MEMBER):
        listed = [item async for item in playlists.iter_tracks(added.item_id, "library")]
        if target is None:
            with pytest.raises(InsufficientPermissions) as err:
                await _edit(playlists, "add", added.item_id, MEMBER)
            assert err.value.translation_key == "source_playlists_owner_only"
        else:
            await _edit(playlists, "add", added.item_id, MEMBER)

    assert [item.provider for item in listed] == [held_by]
    assert _edited(accounts) == ([target] if target else [])


async def test_adding_a_single_track_needs_the_owner_of_the_source(
    playlists: PlaylistController, services: dict[str, MagicMock]
) -> None:
    """Adding one track without a queued task goes by the same rule."""
    added = await _add(playlists, _playlist("Single", provider_domain=SHARED_SERVICE))

    with _as_user(MEMBER), pytest.raises(InsufficientPermissions) as err:
        await playlists.add_playlist_track(added.item_id, "library://track/1")
    assert err.value.translation_key == "source_playlists_owner_only"
    services[SHARED_SERVICE].get_playlist_tracks.assert_not_awaited()


@pytest.mark.usefixtures("services")
async def test_a_playlist_of_a_hidden_source_does_not_name_its_owner(
    playlists: PlaylistController,
) -> None:
    """An edit on a source the user may not see is a miss, not a refusal about its owner."""
    added = await _add(playlists, _playlist("Out of sight", provider_domain="tidal--guest"))

    with _as_user(MEMBER), pytest.raises(MediaNotFoundError):
        await playlists.add_playlist_tracks(added.item_id, ["library://track/1"])


async def test_a_plugin_playlist_ignores_the_owners_of_music_sources(
    playlists: PlaylistController, music_mass_module: MusicAssistant, plugin_provider: str
) -> None:
    """A plugin is no music source, so its playlists stay editable next to a hidden source."""
    hidden = "tidal--guest"
    set_music_source_access(
        music_mass_module,
        {hidden: ProviderAccess(owner=GUEST.user_id, sharing=ProviderSharing.PRIVATE)},
    )
    try:
        added = await _add(
            playlists,
            _playlist(
                "Smart", PlaylistAccess(owner=MEMBER.user_id), provider_domain=plugin_provider
            ),
        )
        with _as_user(MEMBER):
            playlists.check_edit_allowed(added)
    finally:
        music_mass_module.config.remove(f"{CONF_PROVIDERS}/{hidden}")


@pytest.mark.parametrize(
    ("instance_id", "user", "allowed"),
    [*SOURCE_WRITE_CASES, pytest.param("builtin", MEMBER, True, id="builtin")],
)
async def test_only_the_owner_of_the_source_creates_a_playlist_on_it(
    playlists: PlaylistController,
    services: dict[str, MagicMock],
    instance_id: str,
    user: User | None,
    allowed: bool,
) -> None:
    """A playlist is not created on an account that is only shared with the user."""
    with _as_user(user):
        if allowed:
            await playlists.create_playlist("New", provider_instance_or_domain=instance_id)
        else:
            with pytest.raises(InsufficientPermissions) as err:
                await playlists.create_playlist("New", provider_instance_or_domain=instance_id)
            assert err.value.translation_key == "source_playlists_owner_only"

    assert services[instance_id].create_playlist.await_count == (1 if allowed else 0)


@pytest.mark.parametrize(
    ("instance_id", "user", "allowed"),
    [*SOURCE_WRITE_CASES, pytest.param("builtin", MEMBER, True, id="builtin")],
)
async def test_only_the_owner_of_the_source_copies_a_playlist_to_it(
    playlists: PlaylistController,
    music_mass_module: MusicAssistant,
    services: dict[str, MagicMock],
    instance_id: str,
    user: User | None,
    allowed: bool,
) -> None:
    """Copying to an account that is only shared with the user is refused before it is queued."""
    # reading the source of the copy is what sharing is for
    source = await _add(playlists, _playlist("Copied", provider_domain=SHARED_SERVICE))

    with (
        _as_user(user),
        patch.object(music_mass_module.tasks, "run_background_task") as run_task,
    ):
        if allowed:
            await playlists.migrate_playlist(source.item_id, services[instance_id].instance_id)
        else:
            with pytest.raises(InsufficientPermissions) as err:
                await playlists.migrate_playlist(source.item_id, services[instance_id].instance_id)
            assert err.value.translation_key == "source_playlists_owner_only"

    assert run_task.call_count == (1 if allowed else 0)


SERVICE_OF_OWNER = "deezer--1-owner"
SERVICE_OF_HOME = "deezer--2-home"
SERVICE_OF_MEMBER = "deezer--3-member"


@pytest.fixture
def service_accounts(
    music_mass_module: MusicAssistant,
    services: dict[str, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[..., None]]:
    """Return a function that serves accounts of one streaming service, each shared with all."""
    owners = {
        "deezer": OWNER,
        SERVICE_OF_OWNER: OWNER,
        SERVICE_OF_HOME: None,
        SERVICE_OF_MEMBER: MEMBER,
    }

    def _serve(*instance_ids: str) -> None:
        for instance_id in instance_ids:
            services[instance_id] = _service_provider(instance_id)
        accounts = [services[instance_id] for instance_id in instance_ids]
        services["deezer"] = accounts[0]
        monkeypatch.setattr(
            MusicController,
            "providers",
            PropertyMock(return_value=[services["builtin"], *accounts]),
        )
        monkeypatch.setattr(
            music_mass_module, "get_provider_instances", lambda *_args, **_: accounts
        )
        set_music_source_access(
            music_mass_module,
            {
                instance_id: ProviderAccess(owner=owner.user_id, sharing=ProviderSharing.EVERYONE)
                if (owner := owners[instance_id])
                else None
                for instance_id in instance_ids
            },
        )

    yield _serve
    for instance_id in owners:
        music_mass_module.config.remove(f"{CONF_PROVIDERS}/{instance_id}")


@pytest.mark.parametrize("command", ["copy", "create"])
@pytest.mark.parametrize(
    ("instance_ids", "requested", "user", "expected"),
    [
        pytest.param(
            [SERVICE_OF_OWNER, SERVICE_OF_MEMBER], "deezer", MEMBER, SERVICE_OF_MEMBER, id="own"
        ),
        pytest.param(
            [SERVICE_OF_OWNER, SERVICE_OF_HOME, SERVICE_OF_MEMBER],
            "deezer",
            MEMBER,
            SERVICE_OF_MEMBER,
            id="own-before-the-one-of-the-home",
        ),
        pytest.param(
            [SERVICE_OF_OWNER, SERVICE_OF_HOME], "deezer", MEMBER, SERVICE_OF_HOME, id="home"
        ),
        pytest.param([SERVICE_OF_OWNER], "deezer", MEMBER, None, id="none"),
        pytest.param(
            [SERVICE_OF_OWNER, SERVICE_OF_MEMBER], "deezer", None, SERVICE_OF_OWNER, id="internal"
        ),
        pytest.param(
            [SERVICE_OF_OWNER, SERVICE_OF_MEMBER],
            SERVICE_OF_MEMBER,
            MEMBER,
            SERVICE_OF_MEMBER,
            id="exact-own",
        ),
        pytest.param(
            [SERVICE_OF_OWNER, SERVICE_OF_MEMBER], SERVICE_OF_OWNER, MEMBER, None, id="exact-other"
        ),
        pytest.param(
            ["deezer", SERVICE_OF_MEMBER], "deezer", MEMBER, None, id="exact-other-by-domain-as-id"
        ),
    ],
)
async def test_a_service_by_name_is_an_account_the_user_may_change(
    playlists: PlaylistController,
    music_mass_module: MusicAssistant,
    services: dict[str, MagicMock],
    service_accounts: Callable[..., None],
    command: str,
    instance_ids: list[str],
    requested: str,
    user: User | None,
    expected: str | None,
) -> None:
    """A new playlist goes to the account of the user, which an exact account id never does."""
    service_accounts(*instance_ids)
    source = await _add(playlists, _playlist("Copied", provider_domain="builtin"))

    async def _run() -> str:
        """Run the command and return the account it goes to."""
        if command == "copy":
            with patch.object(music_mass_module.tasks, "run_background_task") as run_task:
                await playlists.migrate_playlist(source.item_id, requested)
            return str(run_task.call_args.kwargs["metadata"]["destination_provider"])
        await playlists.create_playlist("New", provider_instance_or_domain=requested)
        [created_on] = [x for x in instance_ids if services[x].create_playlist.await_count]
        return created_on

    with _as_user(user):
        if expected:
            assert await _run() == expected
            return
        with pytest.raises(InsufficientPermissions) as err:
            await _run()
    assert err.value.translation_key == "source_playlists_owner_only"


async def test_a_media_server_by_name_is_not_the_hidden_account_loaded_first(
    playlists: PlaylistController,
    music_mass_module: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new playlist goes to the own account, also when the first one is private to another user."""
    owners = {ACCOUNT_OF_OWNER: OWNER, ACCOUNT_OF_MEMBER: MEMBER}
    accounts = {instance_id: _service_provider(instance_id) for instance_id in owners}
    for account in accounts.values():
        account.is_streaming_provider = False
    monkeypatch.setattr(music_mass_module, "_providers", accounts)
    set_music_source_access(
        music_mass_module,
        {
            instance_id: ProviderAccess(owner=owner.user_id, sharing=ProviderSharing.PRIVATE)
            for instance_id, owner in owners.items()
        },
    )
    try:
        with _as_user(MEMBER):
            await playlists.create_playlist("New", provider_instance_or_domain="opensubsonic")
        # without an account of their own there is nothing to fall back on
        with _as_user(ADMIN), pytest.raises(InsufficientPermissions):
            await playlists.create_playlist("New", provider_instance_or_domain="opensubsonic")
    finally:
        for instance_id in owners:
            music_mass_module.config.remove(f"{CONF_PROVIDERS}/{instance_id}")

    accounts[ACCOUNT_OF_MEMBER].create_playlist.assert_awaited_once()
    accounts[ACCOUNT_OF_OWNER].create_playlist.assert_not_awaited()
