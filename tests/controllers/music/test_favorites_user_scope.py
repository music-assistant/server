"""
Favorite and library writes reach only the music sources the acting user may write to.

One library item maps to one instance per account on a shared server, so before this every
write fanned out to all of them: one person's star landed in everybody else's account.
Ownership decides who receives a write, which is a narrower question than who may see a
source, so a shared account is readable and still never written to.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from functools import partial
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from music_assistant_models.auth import Scope, User, UserRole
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import ArtistType, MediaType, ProviderSharing, ProviderType
from music_assistant_models.errors import InsufficientPermissions, MusicAssistantError
from music_assistant_models.media_items import (
    Album,
    Artist,
    Audiobook,
    MediaItemType,
    ProviderMapping,
    Track,
    UniqueList,
)

from music_assistant.constants import HOMEASSISTANT_SYSTEM_USER
from music_assistant.controllers.music import MusicController
from music_assistant.controllers.music.favorites import FavoritesStore
from music_assistant.helpers.api import run_api_command
from music_assistant.models.music_provider import MusicProvider
from tests.common import set_music_source_access

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Mapping

    from music_assistant.controllers.music.media.base import MediaControllerBase
    from music_assistant.mass import MusicAssistant

GET_CURRENT_USER = "music_assistant.controllers.music.controller.get_current_user"

ME = "user-me"
SOMEBODY_ELSE = "user-else"
MINE = "opensubsonic--mine"
THEIRS = "opensubsonic--theirs"
A_THIRD = "opensubsonic--third"
ALSO_MINE = "opensubsonic--also-mine"
WHOLE_HOME = "filesystem--nas"


def _user(user_id: str = ME, role: UserRole = UserRole.USER) -> User:
    return User(user_id=user_id, username=user_id, role=role)


def _owned(owner: str, sharing: ProviderSharing = ProviderSharing.PRIVATE) -> ProviderAccess:
    return ProviderAccess(owner=owner, sharing=sharing)


def _mapping(instance_id: str, item_id: str, in_library: bool = False) -> ProviderMapping:
    return ProviderMapping(
        item_id=item_id,
        provider_domain=instance_id.split("--", maxsplit=1)[0],
        provider_instance=instance_id,
        in_library=in_library,
    )


def _controller(
    sources: Mapping[str, ProviderAccess | None],
    unavailable: set[str] | None = None,
    served_by: Mapping[str, str] | None = None,
    likes_sources: set[str] | None = None,
) -> MusicController:
    """
    Build a controller stub whose only live parts are the access records and the registry.

    :param sources: The configured music sources and the access record each carries.
    :param unavailable: Sources whose provider is loaded but not available.
    :param served_by: Sources whose lookup widens to another instance, the way
        ``mass.get_provider`` widens to a sibling account of the same domain.
    :param likes_sources: Sources whose library tracks are their likes, like Spotify.
    """
    controller = MusicController.__new__(MusicController)
    controller.mass = Mock()
    controller.genres = AsyncMock()
    controller.mass.music.favorites = FavoritesStore(controller.mass)
    controller._library_like_locks = defaultdict(asyncio.Lock)
    set_music_source_access(controller.mass, dict(sources))
    unavailable = unavailable or set()
    served_by = served_by or {}
    likes_sources = likes_sources or set()
    providers: dict[str, Mock] = {}

    def _provider_for(instance_id: str) -> Mock:
        if instance_id not in providers:
            prov = Mock(
                spec=MusicProvider,
                set_favorite=AsyncMock(),
                library_add=AsyncMock(return_value=True),
                library_remove=AsyncMock(return_value=True),
                list_library_track=AsyncMock(),
                unlist_library_track=AsyncMock(),
                library_tracks_are_likes=instance_id in likes_sources,
            )
            prov.mass = controller.mass
            # the real rule, against the access records and the users of this stub
            prov.library_tracks_are_user_likes = partial(
                MusicProvider.library_tracks_are_user_likes, prov
            )
            providers[instance_id] = prov
        prov = providers[instance_id]
        prov.type = ProviderType.MUSIC
        prov.instance_id = instance_id
        prov.available = instance_id not in unavailable
        return prov

    def _get_provider(
        instance_id: str, return_unavailable: bool = False, **_kwargs: object
    ) -> Mock | None:
        served = served_by.get(instance_id, instance_id)
        if served not in sources:
            return None
        if served in unavailable and not return_unavailable:
            return None
        return _provider_for(served)

    def _create_task(target: object, *_args: object, **_kwargs: object) -> Mock:
        # the real create_task runs the coroutine; here it is only recorded, so close it
        # to keep an unawaited coroutine out of the warning filter
        if hasattr(target, "close"):
            target.close()
        return Mock()

    controller.mass.get_provider.side_effect = _get_provider
    controller.mass.create_task.side_effect = _create_task
    controller.providers_seen = providers  # type: ignore[attr-defined]
    return controller


def _as_user(monkeypatch: pytest.MonkeyPatch, user: User | None) -> None:
    monkeypatch.setattr(GET_CURRENT_USER, lambda: user)


THREE_ACCOUNTS: dict[str, ProviderAccess | None] = {
    MINE: _owned(ME),
    THEIRS: _owned(SOMEBODY_ELSE, ProviderSharing.EVERYONE),
    A_THIRD: _owned("user-third", ProviderSharing.EVERYONE),
}
THREE_MAPPINGS = [
    _mapping(MINE, "mine-42"),
    _mapping(THEIRS, "theirs-42"),
    _mapping(A_THIRD, "third-42"),
]
# the same track as a library item: in the library on every account
THREE_LIBRARY_MAPPINGS = [
    _mapping(MINE, "mine-42", in_library=True),
    _mapping(THEIRS, "theirs-42", in_library=True),
    _mapping(A_THIRD, "third-42", in_library=True),
]


def test_a_write_reaches_only_the_source_the_user_owns(monkeypatch: pytest.MonkeyPatch) -> None:
    """The defect this fixes: one star must not land in three accounts."""
    _as_user(monkeypatch, _user())
    controller = _controller(THREE_ACCOUNTS)

    targets = controller._write_target_mappings(THREE_MAPPINGS)

    assert [m.provider_instance for m in targets] == [MINE]


@pytest.mark.parametrize(
    "sharing",
    [ProviderSharing.EVERYONE, ProviderSharing.MEMBERS, ProviderSharing.SELECTED],
)
def test_another_persons_source_is_never_written_to(
    monkeypatch: pytest.MonkeyPatch, sharing: ProviderSharing
) -> None:
    """Sharing an account makes it readable, never writable: that is the whole point."""
    _as_user(monkeypatch, _user())
    access = ProviderAccess(owner=SOMEBODY_ELSE, sharing=sharing, shared_users=[ME])
    controller = _controller({MINE: _owned(ME), THEIRS: access})

    targets = controller._write_target_mappings(
        [_mapping(MINE, "mine-42"), _mapping(THEIRS, "theirs-42")]
    )

    assert [m.provider_instance for m in targets] == [MINE]


def test_a_source_of_the_whole_home_is_written_to(monkeypatch: pytest.MonkeyPatch) -> None:
    """A source nobody owns (the household NAS) belongs to everyone, so it takes the write."""
    _as_user(monkeypatch, _user())
    controller = _controller({WHOLE_HOME: None, THEIRS: _owned(SOMEBODY_ELSE)})

    targets = controller._write_target_mappings(
        [_mapping(WHOLE_HOME, "nas-42"), _mapping(THEIRS, "theirs-42")]
    )

    assert [m.provider_instance for m in targets] == [WHOLE_HOME]


def test_an_unowned_source_the_user_may_not_see_is_not_written_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Owner None is not by itself a write right: the user must be allowed to see it too."""
    _as_user(monkeypatch, _user())
    hidden = ProviderAccess(sharing=ProviderSharing.PRIVATE)
    controller = _controller({MINE: _owned(ME), WHOLE_HOME: hidden})

    targets = controller._write_target_mappings(
        [_mapping(MINE, "mine-42"), _mapping(WHOLE_HOME, "nas-42")]
    )

    assert [m.provider_instance for m in targets] == [MINE]


def test_a_guest_is_not_written_to_a_members_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """A guest may not use a members-only source, so a write never reaches it either."""
    _as_user(monkeypatch, _user("guest", UserRole.GUEST))
    members_only = ProviderAccess(sharing=ProviderSharing.MEMBERS)
    controller = _controller({WHOLE_HOME: members_only})

    assert controller._write_target_mappings([_mapping(WHOLE_HOME, "nas-42")]) == []


def test_every_own_source_is_written_to(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two accounts of one person are both theirs, so both take the write."""
    _as_user(monkeypatch, _user())
    controller = _controller(
        {MINE: _owned(ME), ALSO_MINE: _owned(ME), THEIRS: _owned(SOMEBODY_ELSE)}
    )

    targets = controller._write_target_mappings(
        [_mapping(MINE, "a"), _mapping(ALSO_MINE, "b"), _mapping(THEIRS, "c")]
    )

    assert [m.provider_instance for m in targets] == [MINE, ALSO_MINE]


def test_nothing_is_forwarded_when_the_user_owns_none_of_the_mapped_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No source of the user's own means NOTHING is written, not somebody else's account."""
    _as_user(monkeypatch, _user())
    controller = _controller(THREE_ACCOUNTS)

    targets = controller._write_target_mappings(THREE_MAPPINGS[1:])

    assert targets == []


def test_an_unreadable_access_record_is_not_written_to(monkeypatch: pytest.MonkeyPatch) -> None:
    """A record we can not parse hides its source, so a write must not reach it either."""
    _as_user(monkeypatch, _user())
    controller = _controller({MINE: _owned(ME), THEIRS: None})
    controller.mass.config.get = Mock(  # type: ignore[method-assign]
        side_effect=lambda key, default=None: (
            {
                MINE: {
                    "type": ProviderType.MUSIC.value,
                    "domain": "opensubsonic",
                    "instance_id": MINE,
                    "access": _owned(ME).to_dict(),
                },
                THEIRS: {
                    "type": ProviderType.MUSIC.value,
                    "domain": "opensubsonic",
                    "instance_id": THEIRS,
                    "access": {"sharing": "not-a-sharing-value"},
                },
            }
            if key == "providers"
            else {
                "type": ProviderType.MUSIC.value,
                "domain": "opensubsonic",
                "instance_id": THEIRS,
                "access": {"sharing": "not-a-sharing-value"},
            }
            if key.endswith(THEIRS)
            else default
        )
    )

    targets = controller._write_target_mappings(
        [_mapping(MINE, "mine-42"), _mapping(THEIRS, "theirs-42")]
    )

    assert [m.provider_instance for m in targets] == [MINE]


def test_no_current_user_writes_everywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    """An internal caller (library sync, a plugin) is not a person and is not narrowed."""
    _as_user(monkeypatch, None)
    controller = _controller(THREE_ACCOUNTS)

    targets = controller._write_target_mappings(THREE_MAPPINGS)

    assert len(targets) == 3


async def test_add_item_to_favorites_writes_only_to_the_own_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The star reaches the user's own account and no other."""
    _as_user(monkeypatch, _user())
    controller = _controller(THREE_ACCOUNTS)
    full_item = Mock(
        provider="library",
        item_id="42",
        media_type=MediaType.TRACK,
        provider_mappings=THREE_LIBRARY_MAPPINGS,
    )
    controller.get_item = AsyncMock(return_value=full_item)  # type: ignore[method-assign]
    ctrl = Mock(set_favorite=AsyncMock())
    controller.get_controller = Mock(return_value=ctrl)  # type: ignore[method-assign]
    controller.library_favorites_edit_supported = Mock(return_value=True)  # type: ignore[method-assign]

    await controller.add_item_to_favorites(full_item)

    seen = controller.providers_seen  # type: ignore[attr-defined]
    seen[MINE].set_favorite.assert_awaited_once_with("mine-42", MediaType.TRACK, True)
    assert THEIRS not in seen
    assert A_THIRD not in seen
    ctrl.set_favorite.assert_awaited_once_with("42", True, [ME])


async def test_remove_item_from_favorites_writes_only_to_the_own_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unstarring is scoped the same way as starring."""
    _as_user(monkeypatch, _user())
    controller = _controller(THREE_ACCOUNTS)
    full_item = Mock(
        provider="library",
        item_id="42",
        media_type=MediaType.TRACK,
        provider_mappings=THREE_LIBRARY_MAPPINGS,
    )
    controller.get_item = AsyncMock(return_value=full_item)  # type: ignore[method-assign]
    ctrl = Mock(set_favorite=AsyncMock(), get_library_item=AsyncMock(return_value=full_item))
    controller.get_controller = Mock(return_value=ctrl)  # type: ignore[method-assign]
    controller.library_favorites_edit_supported = Mock(return_value=True)  # type: ignore[method-assign]

    await controller.remove_item_from_favorites(MediaType.TRACK, "42")

    seen = controller.providers_seen  # type: ignore[attr-defined]
    seen[MINE].set_favorite.assert_called_once_with("mine-42", MediaType.TRACK, None)
    assert THEIRS not in seen
    ctrl.set_favorite.assert_awaited_once_with("42", None, [ME])


async def test_remove_item_from_library_writes_only_to_the_own_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The provider-side removal goes to the user's own account; the library row still goes."""
    _as_user(monkeypatch, _user())
    controller = _controller(THREE_ACCOUNTS)
    mappings = [
        _mapping(MINE, "mine-42", in_library=True),
        _mapping(THEIRS, "theirs-42", in_library=True),
    ]
    full_item = Mock(media_type=MediaType.TRACK, provider_mappings=mappings)
    ctrl = Mock(
        get_library_item=AsyncMock(return_value=full_item),
        get_sources_of_items_removed_with=AsyncMock(return_value=[]),
        remove_item_from_library=AsyncMock(),
        check_removal_allowed=Mock(),
    )
    controller.get_controller = Mock(return_value=ctrl)  # type: ignore[method-assign]
    controller.library_edit_supported = Mock(return_value=True)  # type: ignore[method-assign]
    controller.library_sync_back_enabled = Mock(return_value=True)  # type: ignore[method-assign]

    await controller.remove_item_from_library(MediaType.TRACK, "42")

    seen = controller.providers_seen  # type: ignore[attr-defined]
    seen[MINE].library_remove.assert_called_once_with("mine-42", MediaType.TRACK)
    assert THEIRS not in seen
    # the other account's mapping keeps its in_library flag: nothing was removed there
    assert [m.in_library for m in mappings] == [False, True]
    ctrl.remove_item_from_library.assert_awaited_once_with("42", True)


REMOVAL_SOURCES: dict[str, ProviderAccess | None] = {
    MINE: _owned(ME),
    THEIRS: _owned(SOMEBODY_ELSE, ProviderSharing.EVERYONE),
    WHOLE_HOME: None,
}


def _removal(
    monkeypatch: pytest.MonkeyPatch, in_library: Mapping[str, bool], user: User | None
) -> tuple[MusicController, Mock]:
    """Return a controller holding one track with these mappings, and its tracks controller."""
    _as_user(monkeypatch, user)
    controller = _controller(REMOVAL_SOURCES)
    mappings = [_mapping(source, "42", in_library=held) for source, held in in_library.items()]
    full_item = Mock(media_type=MediaType.TRACK, provider_mappings=mappings)
    ctrl = Mock(
        get_library_item=AsyncMock(return_value=full_item),
        get_sources_of_items_removed_with=AsyncMock(return_value=[]),
        remove_item_from_library=AsyncMock(),
    )
    controller.get_controller = Mock(return_value=ctrl)  # type: ignore[method-assign]
    controller.library_edit_supported = Mock(return_value=True)  # type: ignore[method-assign]
    controller.library_sync_back_enabled = Mock(return_value=True)  # type: ignore[method-assign]
    return controller, ctrl


@pytest.mark.parametrize("role", [UserRole.USER, UserRole.ADMIN])
@pytest.mark.parametrize(
    "in_library",
    [
        pytest.param({THEIRS: True}, id="only-theirs"),
        pytest.param({THEIRS: True, MINE: False}, id="own-account-does-not-hold-it"),
        pytest.param({THEIRS: True, "smart_playlist": True}, id="plugin-does-not-count"),
        pytest.param({THEIRS: True, "spotify--gone": True}, id="gone-source-does-not-count"),
    ],
)
async def test_an_item_only_others_hold_is_not_removed(
    monkeypatch: pytest.MonkeyPatch, in_library: dict[str, bool], role: UserRole
) -> None:
    """Removing the row would hide the item from the user whose account holds it."""
    controller, ctrl = _removal(monkeypatch, in_library, _user(role=role))

    with pytest.raises(InsufficientPermissions) as err:
        await controller.remove_item_from_library(MediaType.TRACK, "42")

    assert err.value.translation_key == "library_item_of_other_user"
    ctrl.remove_item_from_library.assert_not_awaited()
    assert controller.providers_seen == {}  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("in_library", "user"),
    [
        pytest.param({THEIRS: True, MINE: True}, _user(), id="own-account-holds-it-too"),
        pytest.param({THEIRS: True, WHOLE_HOME: True}, _user(), id="whole-home-holds-it-too"),
        pytest.param({THEIRS: False}, _user(), id="in-nobodys-library"),
        pytest.param({"smart_playlist": True}, _user(), id="only-a-plugin"),
        pytest.param({"spotify--gone": True}, _user(), id="only-a-gone-source"),
        pytest.param({THEIRS: True}, None, id="internal-caller"),
    ],
)
async def test_any_other_item_is_removed(
    monkeypatch: pytest.MonkeyPatch, in_library: dict[str, bool], user: User | None
) -> None:
    """Only an item that nobody but others hold is refused."""
    controller, ctrl = _removal(monkeypatch, in_library, user)

    await controller.remove_item_from_library(MediaType.TRACK, "42")

    ctrl.remove_item_from_library.assert_awaited_once_with("42", True)


@pytest.fixture
def library_remove() -> AsyncMock:
    """Return the call that takes an item out of the library of a music source."""
    return AsyncMock(return_value=True)


@pytest.fixture
async def shared_library(
    music_mass_module: MusicAssistant, monkeypatch: pytest.MonkeyPatch, library_remove: AsyncMock
) -> MusicAssistant:
    """Return a server with a real library, fed by the sources of several users."""
    mass = music_mass_module
    set_music_source_access(mass, REMOVAL_SOURCES)
    monkeypatch.setattr(mass.cache, "delete", AsyncMock())
    streams = Mock()
    streams.audio_analysis.delete_audio_analysis = AsyncMock()
    monkeypatch.setattr(mass, "streams", streams, raising=False)
    monkeypatch.setattr(mass.webserver.auth, "get_user", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "music_assistant.controllers.music.controller.exact_provider",
        Mock(return_value=Mock(spec=MusicProvider, library_remove=library_remove)),
    )
    monkeypatch.setattr(mass.music, "library_edit_supported", Mock(return_value=True))
    monkeypatch.setattr(mass.music, "library_sync_back_enabled", Mock(return_value=True))
    return mass


def _held_by(*sources: str) -> set[ProviderMapping]:
    """Return the mappings of a new item that is in the library of these sources."""
    return {_mapping(source, uuid4().hex, in_library=True) for source in sources}


async def _add_artist(
    mass: MusicAssistant, *sources: str, artist_type: ArtistType = ArtistType.SINGER
) -> Artist:
    """Add an artist held by these sources to the library."""
    return await mass.music.artists.add_item_to_library(
        Artist(
            item_id="0",
            provider="library",
            name=uuid4().hex,
            artist_type=artist_type,
            provider_mappings=_held_by(*sources),
        )
    )


async def _add_album(mass: MusicAssistant, artist: Artist, *sources: str) -> Album:
    """Add an album of this artist, held by these sources, to the library."""
    return await mass.music.albums.add_item_to_library(
        Album(
            item_id="0",
            provider="library",
            name=uuid4().hex,
            artists=UniqueList([artist]),
            provider_mappings=_held_by(*sources),
        )
    )


async def _add_track(
    mass: MusicAssistant, artist: Artist, album: Album | None, *sources: str
) -> Track:
    """Add a track of this artist, held by these sources, to the library."""
    return await mass.music.tracks.add_item_to_library(
        Track(
            item_id="0",
            provider="library",
            name=uuid4().hex,
            duration=180,
            artists=UniqueList([artist]),
            album=album,
            provider_mappings=_held_by(*sources),
        )
    )


async def _add_audiobook(mass: MusicAssistant, author: Artist, *sources: str) -> Audiobook:
    """Add an audiobook of this author or narrator, held by these sources, to the library."""
    is_author = author.artist_type == ArtistType.AUTHOR
    return await mass.music.audiobooks.add_item_to_library(
        Audiobook(
            item_id="0",
            provider="library",
            name=uuid4().hex,
            duration=3600,
            authors=UniqueList([author] if is_author else []),
            narrators=UniqueList([] if is_author else [author]),
            provider_mappings=_held_by(*sources),
        )
    )


async def _add_with_dependent(mass: MusicAssistant, dependent: str, *sources: str) -> MediaItemType:
    """
    Add an own item to the library with one item below it that these sources hold.

    :param mass: The server to add them to.
    :param dependent: Which item below which item, one of DEPENDENTS.
    :param sources: The sources that have the item below it in their library.
    :return: The own item, whose removal takes the other one with it.
    """
    if dependent in ("book-of-author", "book-of-narrator"):
        artist_type = ArtistType(dependent.removeprefix("book-of-"))
        author = await _add_artist(mass, MINE, artist_type=artist_type)
        await _add_audiobook(mass, author, *sources)
        return author
    artist = await _add_artist(mass, MINE)
    if dependent == "track-of-artist":
        await _add_track(mass, artist, None, *sources)
        return artist
    if dependent == "album-of-artist":
        await _add_album(mass, artist, *sources)
        return artist
    # by somebody else, so it only goes because it is on the album
    album = await _add_album(mass, artist, MINE)
    await _add_track(mass, await _add_artist(mass, MINE), album, *sources)
    return album if dependent == "track-of-album" else artist


async def _library_rows(mass: MusicAssistant) -> set[tuple[Any, ...]]:
    """Return every library item with its sources and whether it is in their library."""
    rows = await mass.music.database.get_rows_from_query(
        "SELECT media_type, item_id, provider_instance, in_library FROM provider_mappings", limit=0
    )
    return {tuple(row) for row in rows}


DEPENDENTS = [
    "track-of-album",
    "album-of-artist",
    "track-on-album-of-artist",
    "track-of-artist",
    "book-of-author",
    "book-of-narrator",
]


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("role", [UserRole.USER, UserRole.ADMIN])
@pytest.mark.parametrize("dependent", DEPENDENTS)
async def test_a_removal_that_takes_an_item_only_others_hold_is_refused(
    shared_library: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    library_remove: AsyncMock,
    dependent: str,
    role: UserRole,
) -> None:
    """The own album or artist stays as a whole when something of another user goes with it."""
    item = await _add_with_dependent(shared_library, dependent, THEIRS)
    before = await _library_rows(shared_library)
    _as_user(monkeypatch, _user(role=role))

    with pytest.raises(InsufficientPermissions) as err:
        await shared_library.music.remove_item_from_library(item.media_type, item.item_id)

    assert err.value.translation_key == "library_removal_affects_other_user"
    assert await _library_rows(shared_library) == before
    library_remove.assert_not_called()


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("dependent", ["none", "track-of-album", "book-of-author"])
async def test_the_remove_command_of_a_media_type_goes_by_the_same_rule(
    shared_library: MusicAssistant, monkeypatch: pytest.MonkeyPatch, dependent: str
) -> None:
    """An administrator does not get around it with the command only administrators have."""
    mass = shared_library
    item: MediaItemType
    if dependent == "none":
        item = await _add_track(mass, await _add_artist(mass, MINE), None, THEIRS)
        error = "library_item_of_other_user"
    else:
        item = await _add_with_dependent(mass, dependent, THEIRS)
        error = "library_removal_affects_other_user"
    before = await _library_rows(mass)
    _as_user(monkeypatch, _user(role=UserRole.ADMIN))
    command = mass.command_handlers[f"music/{item.media_type.value}s/remove"]
    assert command.required_scope == Scope.LIBRARY_MANAGE

    with pytest.raises(InsufficientPermissions) as err:
        await run_api_command(mass, command, {"item_id": item.item_id})

    assert err.value.translation_key == error
    assert await _library_rows(mass) == before


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("dependent", ["none", "track-of-album", "book-of-author"])
async def test_the_remove_command_of_a_media_type_removes_what_is_nobodys(
    shared_library: MusicAssistant, monkeypatch: pytest.MonkeyPatch, dependent: str
) -> None:
    """An item of a source without an owner is removed, with all that depends on it."""
    mass = shared_library
    before = await _library_rows(mass)
    item: MediaItemType
    if dependent == "none":
        item = await _add_track(mass, await _add_artist(mass, WHOLE_HOME), None, WHOLE_HOME)
    else:
        item = await _add_with_dependent(mass, dependent, WHOLE_HOME)
    _as_user(monkeypatch, _user(role=UserRole.ADMIN))

    command = mass.command_handlers[f"music/{item.media_type.value}s/remove"]
    await run_api_command(mass, command, {"item_id": item.item_id})

    left = {row[:2] for row in await _library_rows(mass) - before}
    assert {media_type for media_type, _ in left} <= {MediaType.ARTIST.value}
    assert (item.media_type.value, int(item.item_id)) not in left


async def _unlink(mass: MusicAssistant, item: MediaItemType, source: str) -> None:
    """Unlink the item from this source with the API command."""
    mapping = next(x for x in item.provider_mappings if x.provider_instance == source)
    await mass.music.remove_provider_mapping(item.media_type, item.item_id, mapping)


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("dependent", ["none", "track-of-album"])
async def test_unlinking_the_last_source_goes_by_the_removal_rule(
    shared_library: MusicAssistant, monkeypatch: pytest.MonkeyPatch, dependent: str
) -> None:
    """An administrator does not remove an item of another user by unlinking its only source."""
    mass = shared_library
    item: MediaItemType
    if dependent == "none":
        item = await _add_track(mass, await _add_artist(mass, MINE), None, THEIRS)
        source, error = THEIRS, "library_item_of_other_user"
    else:
        item = await _add_with_dependent(mass, dependent, THEIRS)
        source, error = MINE, "library_removal_affects_other_user"
    before = await _library_rows(mass)
    _as_user(monkeypatch, _user(role=UserRole.ADMIN))

    with pytest.raises(InsufficientPermissions) as err:
        await _unlink(mass, item, source)

    assert err.value.translation_key == error
    assert await _library_rows(mass) == before


@pytest.mark.asyncio(loop_scope="module")
async def test_a_source_of_another_user_is_unlinked_while_another_one_remains(
    shared_library: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wrong match is repaired whoever owns the source, as the item itself stays."""
    mass = shared_library
    track = await _add_track(mass, await _add_artist(mass, MINE), None, THEIRS, WHOLE_HOME)
    _as_user(monkeypatch, _user(role=UserRole.ADMIN))

    await _unlink(mass, track, THEIRS)

    left = await mass.music.tracks.get_library_item(track.item_id)
    assert {x.provider_instance for x in left.provider_mappings} == {WHOLE_HOME}


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("source", [MINE, WHOLE_HOME])
async def test_unlinking_the_last_source_the_user_may_change_removes_the_item(
    shared_library: MusicAssistant, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """An item of the user or of the home goes along with its last source, also a second time."""
    mass = shared_library
    track = await _add_track(mass, await _add_artist(mass, MINE), None, source)
    _as_user(monkeypatch, _user(role=UserRole.ADMIN))

    await _unlink(mass, track, source)
    await _unlink(mass, track, source)

    rows = {row[:2] for row in await _library_rows(mass)}
    assert (MediaType.TRACK.value, int(track.item_id)) not in rows


@pytest.mark.asyncio(loop_scope="module")
async def test_the_server_itself_unlinks_the_last_source_within_the_request_of_a_user(
    shared_library: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cleanup of the server does not go by who asked for the change it follows."""
    mass = shared_library
    track = await _add_track(mass, await _add_artist(mass, MINE), None, THEIRS)
    mapping = next(iter(track.provider_mappings))
    _as_user(monkeypatch, _user(role=UserRole.ADMIN))

    await mass.music.tracks.remove_provider_mapping(track.item_id, THEIRS, mapping.item_id)

    rows = {row[:2] for row in await _library_rows(mass)}
    assert (MediaType.TRACK.value, int(track.item_id)) not in rows


@pytest.mark.asyncio(loop_scope="module")
async def test_the_server_itself_removes_an_item_within_the_request_of_a_user(
    shared_library: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cleanup that follows a change at a source is not stopped by who asked for that change."""
    mass = shared_library
    album = await _add_with_dependent(mass, "track-of-album", THEIRS)
    _as_user(monkeypatch, _user())

    await mass.music.albums.remove_item_from_library(album.item_id)

    rows = {row[:2] for row in await _library_rows(mass)}
    assert (MediaType.ALBUM.value, int(album.item_id)) not in rows


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize(
    ("sources", "user"),
    [
        pytest.param([THEIRS, MINE], _user(), id="own-account-holds-it-too"),
        pytest.param([WHOLE_HOME], _user(), id="source-without-an-owner"),
        pytest.param([THEIRS], None, id="internal-caller"),
    ],
)
@pytest.mark.parametrize("dependent", DEPENDENTS)
async def test_any_other_removal_takes_the_items_below_it(
    shared_library: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    dependent: str,
    sources: list[str],
    user: User | None,
) -> None:
    """An item the user may remove by itself does not stand in the way of the removal."""
    before = await _library_rows(shared_library)
    item = await _add_with_dependent(shared_library, dependent, *sources)
    _as_user(monkeypatch, user)

    await shared_library.music.remove_item_from_library(item.media_type, item.item_id)

    left = await _library_rows(shared_library) - before
    # only the artist of the album or of the track on it may be left
    assert {row[0] for row in left} <= {MediaType.ARTIST.value}
    assert (item.media_type.value, int(item.item_id)) not in {row[:2] for row in left}


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("remove", ["album", "artist", "author"])
async def test_the_sources_are_those_of_exactly_the_removed_items(
    shared_library: MusicAssistant, monkeypatch: pytest.MonkeyPatch, remove: str
) -> None:
    """Every item that goes along is reported once, and an item that stays is not."""
    mass = shared_library
    _as_user(monkeypatch, None)
    artist, other_artist = await _add_artist(mass, "self"), await _add_artist(mass, "stays-1")
    author = await _add_artist(mass, "self", artist_type=ArtistType.AUTHOR)
    album = await _add_album(mass, artist, "self" if remove == "album" else "album")
    other_album = await _add_album(mass, other_artist, "stays-2")
    track = await _add_track(mass, artist, album, "a", "b")
    await mass.music.tracks.add_provider_mappings(
        track.item_id, [_mapping("not-in-library", uuid4().hex)]
    )
    await _add_track(mass, other_artist, album, "c")
    await _add_track(mass, artist, other_album, "d")
    await _add_track(mass, other_artist, other_album, "stays-3")
    await _add_audiobook(mass, author, "e", "f")
    cases: dict[str, tuple[MediaItemType, list[set[str]]]] = {
        "album": (album, [{"a", "b"}, {"c"}]),
        "artist": (artist, [{"a", "b"}, {"album"}, {"c"}, {"d"}]),
        "author": (author, [{"e", "f"}]),
    }
    item, expected = cases[remove]
    before = await _library_rows(mass)
    ctrl = cast("MediaControllerBase[MediaItemType]", mass.music.get_controller(item.media_type))

    sources = await ctrl.get_sources_of_items_removed_with(item)
    await mass.music.remove_item_from_library(item.media_type, item.item_id)

    assert sorted(sources, key=sorted) == expected
    removed = {row[2] for row in before - await _library_rows(mass)}
    assert removed - {"not-in-library"} == {"self"}.union(*expected)


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("dependent", DEPENDENTS)
async def test_a_removal_that_leaves_the_items_below_it_still_fails_on_them(
    shared_library: MusicAssistant, monkeypatch: pytest.MonkeyPatch, dependent: str
) -> None:
    """Without recursive nothing goes along, so the items that are still linked are the reason."""
    item = await _add_with_dependent(shared_library, dependent, THEIRS)
    before = await _library_rows(shared_library)
    _as_user(monkeypatch, _user())

    with pytest.raises(MusicAssistantError, match=r"still has \w+ linked"):
        await shared_library.music.remove_item_from_library(
            item.media_type, item.item_id, recursive=False
        )

    assert await _library_rows(shared_library) == before


async def test_add_item_to_library_writes_only_to_the_own_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The provider-side add goes to the own account, and only that mapping reads in_library."""
    _as_user(monkeypatch, _user())
    controller = _controller(THREE_ACCOUNTS)
    mappings = [_mapping(MINE, "mine-42"), _mapping(THEIRS, "theirs-42")]
    item = Mock(provider="builtin", media_type=MediaType.TRACK, provider_mappings=mappings)
    ctrl = Mock(add_item_to_library=AsyncMock(return_value=item))
    controller.get_controller = Mock(return_value=ctrl)  # type: ignore[method-assign]
    controller.library_edit_supported = Mock(return_value=True)  # type: ignore[method-assign]
    controller.library_sync_back_enabled = Mock(return_value=True)  # type: ignore[method-assign]
    controller.mass.metadata.update_metadata = AsyncMock()  # type: ignore[method-assign]

    await controller.add_item_to_library(item)

    seen = controller.providers_seen  # type: ignore[attr-defined]
    assert seen[MINE].library_add.call_count == 1
    assert THEIRS not in seen
    assert [m.in_library for m in mappings] == [True, False]


async def test_a_dislike_on_a_provider_item_pulls_it_into_the_library(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dislike needs a library row, but never a library add on a music source."""
    _as_user(monkeypatch, _user())
    controller = _controller(THREE_ACCOUNTS)
    prov_item = Mock(
        provider=MINE, item_id="mine-42", media_type=MediaType.TRACK, provider_mappings=set()
    )
    library_item = Mock(
        provider="library",
        item_id="42",
        media_type=MediaType.TRACK,
        provider_mappings=THREE_MAPPINGS,
    )
    controller.get_item = AsyncMock(return_value=prov_item)  # type: ignore[method-assign]
    controller.add_item_to_library = AsyncMock()  # type: ignore[method-assign]
    ctrl = Mock(
        set_favorite=AsyncMock(),
        add_item_to_library=AsyncMock(return_value=library_item),
        get_visible_library_item_by_prov_id=AsyncMock(return_value=None),
    )
    controller.get_controller = Mock(return_value=ctrl)  # type: ignore[method-assign]
    controller.library_favorites_edit_supported = Mock(return_value=True)  # type: ignore[method-assign]

    await controller.set_item_favorite(prov_item, False)

    # the row is written straight to the library, the source's library is left alone
    ctrl.add_item_to_library.assert_awaited_once_with(prov_item)
    controller.add_item_to_library.assert_not_awaited()
    ctrl.set_favorite.assert_awaited_once_with("42", False, [ME])
    seen = controller.providers_seen  # type: ignore[attr-defined]
    seen[MINE].set_favorite.assert_called_once_with("mine-42", MediaType.TRACK, False)
    assert THEIRS not in seen


async def test_a_like_after_a_dislike_puts_the_item_in_the_library(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row a dislike left behind is not in any library; a like adds it for real."""
    _as_user(monkeypatch, _user())
    controller = _controller(THREE_ACCOUNTS)
    disliked_row = Mock(
        provider="library",
        item_id="42",
        media_type=MediaType.TRACK,
        provider_mappings={_mapping(MINE, "mine-42", in_library=False)},
    )
    library_item = Mock(
        provider="library",
        item_id="42",
        media_type=MediaType.TRACK,
        provider_mappings={_mapping(MINE, "mine-42", in_library=True)},
    )
    controller.get_item = AsyncMock(return_value=disliked_row)  # type: ignore[method-assign]
    controller.add_item_to_library = AsyncMock(return_value=library_item)  # type: ignore[method-assign]
    ctrl = Mock(set_favorite=AsyncMock())
    controller.get_controller = Mock(return_value=ctrl)  # type: ignore[method-assign]
    controller.library_favorites_edit_supported = Mock(return_value=True)  # type: ignore[method-assign]

    await controller.set_item_favorite(disliked_row, True)

    controller.add_item_to_library.assert_awaited_once_with(disliked_row)
    ctrl.set_favorite.assert_awaited_once_with("42", True, [ME])
    seen = controller.providers_seen  # type: ignore[attr-defined]
    seen[MINE].set_favorite.assert_awaited_once_with("mine-42", MediaType.TRACK, True)


async def test_a_like_adds_the_item_to_the_own_library_when_only_another_member_holds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another member's library holding the item does not make it the user's own."""
    _as_user(monkeypatch, _user())
    controller = _controller(THREE_ACCOUNTS)
    row = Mock(
        provider="library",
        item_id="42",
        media_type=MediaType.TRACK,
        provider_mappings={
            _mapping(MINE, "mine-42", in_library=False),
            _mapping(THEIRS, "theirs-42", in_library=True),
        },
    )
    controller.get_item = AsyncMock(return_value=row)  # type: ignore[method-assign]
    controller.add_item_to_library = AsyncMock(return_value=row)  # type: ignore[method-assign]
    ctrl = Mock(set_favorite=AsyncMock())
    controller.get_controller = Mock(return_value=ctrl)  # type: ignore[method-assign]
    controller.library_favorites_edit_supported = Mock(return_value=True)  # type: ignore[method-assign]

    await controller.set_item_favorite(row, True)

    controller.add_item_to_library.assert_awaited_once_with(row)


async def test_clearing_a_favorite_on_a_provider_item_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An item that is not in the library has no state to clear, so it is not pulled in."""
    _as_user(monkeypatch, _user())
    controller = _controller(THREE_ACCOUNTS)
    prov_item = Mock(
        provider=MINE, item_id="mine-42", media_type=MediaType.TRACK, provider_mappings=set()
    )
    controller.get_item = AsyncMock(return_value=prov_item)  # type: ignore[method-assign]
    controller.add_item_to_library = AsyncMock()  # type: ignore[method-assign]
    ctrl = Mock(
        set_favorite=AsyncMock(), get_visible_library_item_by_prov_id=AsyncMock(return_value=None)
    )
    controller.get_controller = Mock(return_value=ctrl)  # type: ignore[method-assign]

    await controller.set_item_favorite(prov_item, None)

    controller.add_item_to_library.assert_not_awaited()
    ctrl.set_favorite.assert_not_awaited()


async def test_a_down_own_source_is_skipped_rather_than_served_by_a_sibling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The user's own account being down must not let a sibling account take the write.

    ``mass.get_provider`` widens to another instance of the same domain, which is right for
    playback and wrong for a write, so the write paths resolve the exact instance instead.
    """
    _as_user(monkeypatch, _user())
    controller = _controller(THREE_ACCOUNTS, unavailable={MINE}, served_by={MINE: THEIRS})
    full_item = Mock(
        provider="library",
        item_id="42",
        media_type=MediaType.TRACK,
        provider_mappings=THREE_LIBRARY_MAPPINGS,
    )
    controller.get_item = AsyncMock(return_value=full_item)  # type: ignore[method-assign]
    ctrl = Mock(set_favorite=AsyncMock())
    controller.get_controller = Mock(return_value=ctrl)  # type: ignore[method-assign]
    controller.library_favorites_edit_supported = Mock(return_value=True)  # type: ignore[method-assign]

    await controller.add_item_to_favorites(full_item)

    seen = controller.providers_seen  # type: ignore[attr-defined]
    assert all(not prov.set_favorite.called for prov in seen.values())
    # the library row is still the user's own, so the star is not lost
    ctrl.set_favorite.assert_awaited_once_with("42", True, [ME])


# sources whose library tracks are their likes (like Spotify): MINE, THEIRS and WHOLE_HOME;
# ALSO_MINE keeps a favorite of its own (like Apple Music)
LIKES_ACCOUNTS: dict[str, ProviderAccess | None] = {
    **THREE_ACCOUNTS,
    ALSO_MINE: _owned(ME),
    WHOLE_HOME: None,
}
HOME_ASSISTANT = User(user_id="user-ha", username=HOMEASSISTANT_SYSTEM_USER, role=UserRole.SERVICE)


def _likes_controller(
    sync_back: bool = True, users: tuple[User, ...] = (_user(ME), _user(SOMEBODY_ELSE))
) -> tuple[MusicController, Mock]:
    """
    Return a controller stub whose MINE, THEIRS and WHOLE_HOME sources hold their likes.

    Background tasks are kept until :func:`_run_tasks` runs them.

    :param sync_back: Whether library sync back is on for every source.
    :param users: The users of the home.
    """
    controller = _controller(LIKES_ACCOUNTS, likes_sources={MINE, THEIRS, WHOLE_HOME})
    mass = cast("Mock", controller.mass)
    mass.webserver.auth.list_users = AsyncMock(return_value=list(users))
    pending: list[Coroutine[Any, Any, Any]] = []
    mass.create_task.side_effect = lambda target, *_a, **_k: pending.append(target)
    controller.pending_tasks = pending  # type: ignore[attr-defined]
    ctrl = Mock(set_favorite=AsyncMock())
    controller.get_controller = Mock(return_value=ctrl)  # type: ignore[method-assign]
    controller.library_edit_supported = Mock(return_value=True)  # type: ignore[method-assign]
    controller.library_sync_back_enabled = Mock(return_value=sync_back)  # type: ignore[method-assign]
    controller.library_favorites_edit_supported = Mock(return_value=True)  # type: ignore[method-assign]
    return controller, ctrl


async def _run_tasks(controller: MusicController) -> None:
    """Run the background tasks the controller started, as the event loop would."""
    pending: list[Coroutine[Any, Any, Any]] = controller.pending_tasks  # type: ignore[attr-defined]
    while pending:
        await pending.pop(0)


def _library_track(*mappings: ProviderMapping) -> Track:
    """Return library track 42 with the given provider mappings."""
    return Track(item_id="42", provider="library", name="Track", provider_mappings=set(mappings))


@pytest.mark.parametrize("in_library", [False, True])
async def test_a_like_adds_the_track_to_a_library_that_holds_the_likes(
    monkeypatch: pytest.MonkeyPatch, in_library: bool
) -> None:
    """
    A like is a library add on the service, not a favorite.

    Also for a track the library holds without a like at the service, such as one an album
    import brought in.
    """
    _as_user(monkeypatch, _user())
    controller, _ = _likes_controller()
    row = _library_track(
        _mapping(MINE, "mine-42", in_library=in_library),
        _mapping(ALSO_MINE, "also-42", in_library=True),
    )
    controller.get_item = AsyncMock(return_value=row)  # type: ignore[method-assign]

    await controller.add_item_to_favorites(row)
    await _run_tasks(controller)

    seen = controller.providers_seen  # type: ignore[attr-defined]
    seen[MINE].library_add.assert_awaited_once()
    added = seen[MINE].library_add.call_args.args[0]
    assert (added.provider, added.item_id) == (MINE, "mine-42")
    seen[MINE].list_library_track.assert_awaited_once_with(42, "mine-42")
    seen[MINE].set_favorite.assert_not_called()
    seen[MINE].library_remove.assert_not_called()
    # the other source keeps its own favorite
    seen[ALSO_MINE].set_favorite.assert_awaited_once_with("also-42", MediaType.TRACK, True)


@pytest.mark.parametrize("in_library", [True, False])
@pytest.mark.parametrize("favorite", [None, False])
async def test_a_removed_like_or_a_dislike_removes_the_track_from_that_library(
    monkeypatch: pytest.MonkeyPatch, favorite: bool | None, in_library: bool
) -> None:
    """Taking the like off or disliking the track removes it there, then unlists it."""
    _as_user(monkeypatch, _user())
    controller, ctrl = _likes_controller()
    row = _library_track(
        _mapping(MINE, "mine-42", in_library=in_library),
        _mapping(ALSO_MINE, "also-42", in_library=True),
    )
    controller.get_item = AsyncMock(return_value=row)  # type: ignore[method-assign]

    await controller.set_item_favorite(row, favorite)
    await _run_tasks(controller)

    seen = controller.providers_seen  # type: ignore[attr-defined]
    seen[MINE].library_remove.assert_awaited_once_with("mine-42", MediaType.TRACK)
    seen[MINE].unlist_library_track.assert_awaited_once_with(42)
    seen[MINE].library_add.assert_not_called()
    seen[MINE].set_favorite.assert_not_called()
    ctrl.set_favorite.assert_awaited_once_with("42", favorite, [ME])


@pytest.mark.parametrize("favorite", [True, None])
async def test_a_write_the_service_did_not_confirm_keeps_the_listing(
    monkeypatch: pytest.MonkeyPatch, favorite: bool | None
) -> None:
    """Only an add or removal the service confirmed changes what the last listing holds."""
    _as_user(monkeypatch, _user())
    controller, _ = _likes_controller()
    row = _library_track(_mapping(MINE, "mine-42", in_library=True))
    controller.get_item = AsyncMock(return_value=row)  # type: ignore[method-assign]
    mine = cast("Mock", controller.mass.get_provider(MINE))
    mine.library_add.return_value = False
    mine.library_remove.return_value = False

    await controller.set_item_favorite(row, favorite)
    await _run_tasks(controller)

    assert mine.library_add.await_count + mine.library_remove.await_count == 1
    mine.list_library_track.assert_not_awaited()
    mine.unlist_library_track.assert_not_awaited()


@pytest.mark.parametrize("favorite", [True, None, False])
async def test_nothing_is_written_to_that_library_with_sync_back_off(
    monkeypatch: pytest.MonkeyPatch, favorite: bool | None
) -> None:
    """With sync back off the service's library is left alone, whatever the user does."""
    _as_user(monkeypatch, _user())
    controller, ctrl = _likes_controller(sync_back=False)
    row = _library_track(
        _mapping(MINE, "mine-42", in_library=not favorite),
        _mapping(ALSO_MINE, "also-42", in_library=True),
    )
    controller.get_item = AsyncMock(return_value=row)  # type: ignore[method-assign]

    await controller.set_item_favorite(row, favorite)
    await _run_tasks(controller)

    seen = controller.providers_seen  # type: ignore[attr-defined]
    seen[MINE].library_add.assert_not_called()
    seen[MINE].library_remove.assert_not_called()
    seen[MINE].set_favorite.assert_not_called()
    ctrl.set_favorite.assert_awaited_once_with("42", favorite, [ME])


async def test_another_members_library_of_likes_is_never_written_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The user's unlike removes the track from their own account only."""
    _as_user(monkeypatch, _user())
    controller, ctrl = _likes_controller()
    row = _library_track(
        _mapping(MINE, "mine-42", in_library=True), _mapping(THEIRS, "theirs-42", in_library=True)
    )
    controller.get_item = AsyncMock(return_value=row)  # type: ignore[method-assign]
    ctrl.get_library_item = AsyncMock(return_value=row)

    await controller.remove_item_from_favorites(MediaType.TRACK, "42")
    await _run_tasks(controller)

    seen = controller.providers_seen  # type: ignore[attr-defined]
    seen[MINE].library_remove.assert_awaited_once_with("mine-42", MediaType.TRACK)
    assert THEIRS not in seen


@pytest.mark.parametrize("outside_the_library", ["provider_track", "disliked_row"])
async def test_a_like_on_a_track_outside_the_library_stores_it_once(
    monkeypatch: pytest.MonkeyPatch, outside_the_library: str
) -> None:
    """
    A like on a track outside the library stores one library row.

    The service gets the add of the library and the confirmed one of the like, which is the
    same add twice.
    """
    _as_user(monkeypatch, _user())
    controller, ctrl = _likes_controller()
    liked: Track
    if outside_the_library == "provider_track":
        liked = Track(
            item_id="mine-42",
            provider=MINE,
            name="Track",
            provider_mappings={_mapping(MINE, "mine-42")},
        )
    else:
        liked = _library_track(_mapping(MINE, "mine-42", in_library=False))
    # what the database hands back: the add stored the mapping as in the library
    stored = _library_track(_mapping(MINE, "mine-42", in_library=True))
    controller.get_item = AsyncMock(return_value=liked)  # type: ignore[method-assign]
    ctrl.get_visible_library_item_by_prov_id = AsyncMock(return_value=None)
    ctrl.add_item_to_library = AsyncMock(return_value=stored)
    controller.mass.metadata.update_metadata = AsyncMock()  # type: ignore[method-assign]

    await controller.add_item_to_favorites(liked)
    await _run_tasks(controller)

    seen = controller.providers_seen  # type: ignore[attr-defined]
    ctrl.add_item_to_library.assert_awaited_once()
    assert seen[MINE].library_add.await_count == 2
    seen[MINE].list_library_track.assert_awaited_once_with(42, "mine-42")
    seen[MINE].set_favorite.assert_not_called()
    ctrl.set_favorite.assert_awaited_once_with("42", True, [ME])


async def test_an_unlike_taken_back_before_the_next_sync_adds_the_track_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A like right after an unlike must add the track back, not trust the last sync."""
    _as_user(monkeypatch, _user())
    controller, _ = _likes_controller()
    row = _library_track(
        _mapping(MINE, "mine-42", in_library=True),
        _mapping(ALSO_MINE, "also-42", in_library=True),
    )
    controller.get_item = AsyncMock(return_value=row)  # type: ignore[method-assign]

    await controller.set_item_favorite(row, None)
    await controller.set_item_favorite(row, True)
    await _run_tasks(controller)

    seen = controller.providers_seen  # type: ignore[attr-defined]
    seen[MINE].library_remove.assert_awaited_once_with("mine-42", MediaType.TRACK)
    seen[MINE].library_add.assert_awaited_once()


@pytest.mark.parametrize(
    ("source", "users", "coupled"),
    [
        # a source of the whole home in a home of two people holds no one person's likes
        pytest.param(WHOLE_HOME, (_user(ME), _user(SOMEBODY_ELSE)), False, id="home-two"),
        pytest.param(WHOLE_HOME, (_user(ME),), True, id="home-one"),
        # the Home Assistant system user is no person
        pytest.param(WHOLE_HOME, (_user(ME), HOME_ASSISTANT), True, id="home-one-ha"),
        pytest.param(
            WHOLE_HOME, (_user(ME), _user(SOMEBODY_ELSE), HOME_ASSISTANT), False, id="home-two-ha"
        ),
        pytest.param(MINE, (_user(ME), _user(SOMEBODY_ELSE)), True, id="owned-two"),
    ],
)
async def test_only_an_account_of_one_user_writes_likes_to_its_library(
    monkeypatch: pytest.MonkeyPatch, source: str, users: tuple[User, ...], coupled: bool
) -> None:
    """The library of an account several users share is no user's likes, so it is not written."""
    _as_user(monkeypatch, _user())
    controller, _ = _likes_controller(users=users)
    row = _library_track(
        _mapping(source, "liked-42", in_library=True),
        _mapping(ALSO_MINE, "also-42", in_library=True),
    )
    controller.get_item = AsyncMock(return_value=row)  # type: ignore[method-assign]

    await controller.set_item_favorite(row, True)
    await controller.set_item_favorite(row, None)
    await _run_tasks(controller)

    prov = controller.providers_seen[source]  # type: ignore[attr-defined]
    assert prov.library_add.await_count == (1 if coupled else 0)
    assert prov.library_remove.await_count == (1 if coupled else 0)
    # an account that is not coupled takes the favorite as any other source does
    assert prov.set_favorite.call_count == (0 if coupled else 2)


async def test_a_quick_unlike_and_like_reach_the_service_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A like given while the service still handles the unlike before it waits for that."""
    _as_user(monkeypatch, _user())
    controller, _ = _likes_controller()
    row = _library_track(_mapping(MINE, "mine-42", in_library=True))
    controller.get_item = AsyncMock(return_value=row)  # type: ignore[method-assign]
    mine = cast("Mock", controller.mass.get_provider(MINE))
    writes: list[str] = []
    removal_answered = asyncio.Event()

    def _record(write: str, result: bool | None = None) -> Callable[..., bool | None]:
        def _side_effect(*_args: object) -> bool | None:
            writes.append(write)
            return result

        return _side_effect

    async def _library_remove(*_args: object) -> bool:
        writes.append("remove")
        await removal_answered.wait()
        return True

    mine.library_remove.side_effect = _library_remove
    mine.unlist_library_track.side_effect = _record("unlist")
    mine.library_add.side_effect = _record("add", True)
    mine.list_library_track.side_effect = _record("list")

    await controller.set_item_favorite(row, None)
    await controller.set_item_favorite(row, True)
    pending: list[Coroutine[Any, Any, Any]] = controller.pending_tasks  # type: ignore[attr-defined]
    running = [asyncio.create_task(write) for write in pending]
    for _ in range(5):
        await asyncio.sleep(0)
    removal_answered.set()
    await asyncio.gather(*running)

    assert writes == ["remove", "unlist", "add", "list"]
