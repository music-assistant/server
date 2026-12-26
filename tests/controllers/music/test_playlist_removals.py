"""Tests for removing items from a playlist while other edits of it are under way."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import ProviderFeature, TaskStatus
from music_assistant_models.errors import (
    InsufficientPermissions,
    InvalidDataError,
    ResourceBusyError,
    ResourceTemporarilyUnavailable,
)

from music_assistant.controllers.music.media.playlists import PlaylistController
from music_assistant.helpers.throttle_retry import RequestPriority, current_priority

from .test_playlist_edits import (
    _EditablePlaylistProvider,
    _library_playlist,
    _listed,
    _uris,
    _wait_for,
    _with_provider,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant_models.background_task import BackgroundTask
    from music_assistant_models.media_items import Track

    from music_assistant.mass import MusicAssistant

GET_USER = "music_assistant.controllers.music.media.playlists.get_current_user"


class _SlowPlaylistProvider(_EditablePlaylistProvider):
    """Music service holding one playlist, whose edits wait until they are let through."""

    def __init__(self, mass: MusicAssistant, track_ids: list[str]) -> None:
        """
        Initialize the stub provider.

        :param mass: The MusicAssistant instance, whose cache keeps the pages.
        :param track_ids: The ids of the tracks of the playlist, in playlist order.
        """
        super().__init__(mass, track_ids)
        self._supported_features |= {ProviderFeature.PLAYLIST_TRACKS_MOVE}
        self.resume_edit = asyncio.Event()
        self.edit_error: Exception | None = None
        self.removals: list[tuple[int, ...]] = []
        self.priorities: set[RequestPriority] = set()

    async def remove_playlist_tracks(
        self, prov_playlist_id: str, positions_to_remove: tuple[int, ...]
    ) -> None:
        """Remove the tracks at the given positions once the edit is let through."""
        self.removals.append(positions_to_remove)
        self.priorities.add(current_priority())
        await self.resume_edit.wait()
        if self.edit_error is not None:
            raise self.edit_error
        await super().remove_playlist_tracks(prov_playlist_id, positions_to_remove)

    async def move_playlist_track(
        self, prov_playlist_id: str, from_position: int, to_position: int
    ) -> None:
        """Move one track once the edit is let through."""
        await self.resume_edit.wait()
        self.track_ids.insert(to_position - 1, self.track_ids.pop(from_position - 1))


@pytest.fixture(name="mass")
def mass_fixture(music_mass_with_audio_analysis: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance with a cache store and the stored audio analysis."""
    return music_mass_with_audio_analysis


async def _settled(*tasks: BackgroundTask) -> None:
    """Wait until the tasks have ended, however they did."""
    await _wait_for(lambda: all(task.finished_at is not None for task in tasks))


async def test_removals_wait_for_the_one_under_way(mass: MusicAssistant) -> None:
    """Songs removed one after another all go, though each removal moves the songs after it."""
    provider = _SlowPlaylistProvider(mass, ["t1", "t2", "t3", "t4", "t5"])
    with _with_provider(mass, provider):
        playlist = await _library_playlist(mass)
        remove = mass.music.playlists.remove_playlist_tracks
        first = await remove(playlist.item_id, (1,), _uris("t1"))
        await _wait_for(lambda: provider.removals == [(1,)])
        # both from the listing that still holds the first song
        second = await remove(playlist.item_id, (3,), _uris("t3"))
        third = await remove(playlist.item_id, (5,), _uris("t5"))
        provider.resume_edit.set()
        await _settled(first)
    assert second is third is first
    assert first.status is TaskStatus.SUCCESS
    assert provider.track_ids == ["t2", "t4"]
    # the ones that waited share a request, and go before other work in the background
    assert provider.removals == [(1,), (2, 4)]
    assert provider.priorities == {RequestPriority.NORMAL}


async def test_a_song_removed_twice_spares_its_other_entry(mass: MusicAssistant) -> None:
    """Asking again for a removal that is under way leaves the song's second entry alone."""
    provider = _SlowPlaylistProvider(mass, ["t1", "t2", "t1"])
    with _with_provider(mass, provider):
        playlist = await _library_playlist(mass)
        remove = mass.music.playlists.remove_playlist_tracks
        task = await remove(playlist.item_id, (1,), _uris("t1"))
        await _wait_for(lambda: provider.removals == [(1,)])
        await remove(playlist.item_id, (1,), _uris("t1"))
        provider.resume_edit.set()
        await _settled(task)
    assert provider.track_ids == ["t2", "t1"]


async def test_a_removal_that_waited_takes_the_picked_entry_of_a_song(mass: MusicAssistant) -> None:
    """Of a song that is in the playlist twice, the entry goes that was picked before the shift."""
    provider = _SlowPlaylistProvider(mass, ["x", "y", "a", "b", "a"])
    with _with_provider(mass, provider):
        playlist = await _library_playlist(mass)
        remove = mass.music.playlists.remove_playlist_tracks
        task = await remove(playlist.item_id, (1, 2), _uris("x", "y"))
        await _wait_for(lambda: provider.removals == [(1, 2)])
        await remove(playlist.item_id, (3,), _uris("a"))
        provider.resume_edit.set()
        await _settled(task)
    assert provider.track_ids == ["b", "a"]


async def test_a_song_that_moved_is_removed_where_it_is_now(mass: MusicAssistant) -> None:
    """A removal from an outdated listing takes the song that was picked, not its successor."""
    provider = _SlowPlaylistProvider(mass, ["t1", "t2"])
    provider.resume_edit.set()
    with _with_provider(mass, provider):
        playlist = await _library_playlist(mass)
        assert await _listed(mass, playlist) == ["t1", "t2"]
        # changed in the app of the service, so the kept listing does not know
        provider.track_ids.insert(0, "new")
        task = await mass.music.playlists.remove_playlist_tracks(
            playlist.item_id, (1,), _uris("t1")
        )
        await _settled(task)
    assert task.status is TaskStatus.SUCCESS
    assert provider.track_ids == ["new", "t2"]


async def test_a_song_that_is_gone_is_reported(mass: MusicAssistant) -> None:
    """A song that is no longer in the playlist is an issue of the task, the others are removed."""
    provider = _SlowPlaylistProvider(mass, ["t1", "t2"])
    provider.resume_edit.set()
    with _with_provider(mass, provider):
        playlist = await _library_playlist(mass)
        remove = mass.music.playlists.remove_playlist_tracks
        task = await remove(playlist.item_id, (1, 2), _uris("gone", "t1"))
        await _settled(task)
        assert task.status is TaskStatus.PARTIAL_SUCCESS
        assert task.failure_messages == [
            "1 of the items to remove are no longer in playlist Edited"
        ]
        # nothing at all is left to ask the service for
        task = await remove(playlist.item_id, (1,), _uris("gone"))
        await _settled(task)
    assert task.status is TaskStatus.PARTIAL_SUCCESS
    assert provider.track_ids == ["t2"]
    assert provider.removals == [(1,)]


async def test_a_playlist_that_can_not_be_read_to_its_end_is_left_alone(
    mass: MusicAssistant,
) -> None:
    """A song on a page that fails to load is not taken for gone, nor for its other entry."""
    provider = _SlowPlaylistProvider(mass, ["t1", "t2", "t1"])
    provider.resume_edit.set()
    get_page = provider.get_playlist_tracks

    async def _fail_after_the_first_page(prov_playlist_id: str, page: int = 0) -> list[Track]:
        if page:
            raise ResourceTemporarilyUnavailable("the service is down")
        return await get_page(prov_playlist_id, page)

    with (
        _with_provider(mass, provider),
        patch.object(provider, "get_playlist_tracks", _fail_after_the_first_page),
    ):
        playlist = await _library_playlist(mass)
        task = await mass.music.playlists.remove_playlist_tracks(
            playlist.item_id, (3,), _uris("t1")
        )
        await _settled(task)
    assert task.status is TaskStatus.FAILED
    assert provider.track_ids == ["t1", "t2", "t1"]


async def test_a_removal_waits_for_a_move(mass: MusicAssistant) -> None:
    """A removal asked for during a move takes the song from where the move left it."""
    provider = _SlowPlaylistProvider(mass, ["t1", "t2", "t3"])
    with _with_provider(mass, provider):
        playlist = await _library_playlist(mass)
        playlists = mass.music.playlists
        move = asyncio.create_task(playlists.move_playlist_track(playlist.item_id, 3, 1))
        await _wait_for(lambda: playlists._order_locks[playlist.item_id].locked())
        task = await playlists.remove_playlist_tracks(playlist.item_id, (1,), _uris("t1"))
        await _wait_for(lambda: task.status is TaskStatus.RUNNING)
        assert provider.removals == []
        provider.resume_edit.set()
        await move
        await _settled(task)
    assert provider.track_ids == ["t3", "t2"]


async def test_a_failed_removal_leaves_nothing_for_the_next(mass: MusicAssistant) -> None:
    """The songs of a removal that failed stay, and the next removal does not take them along."""
    provider = _SlowPlaylistProvider(mass, ["t1", "t2", "t3"])
    provider.edit_error = ResourceTemporarilyUnavailable("the service is down")
    with _with_provider(mass, provider):
        playlist = await _library_playlist(mass)
        remove = mass.music.playlists.remove_playlist_tracks
        failed = await remove(playlist.item_id, (1,), _uris("t1"))
        await _wait_for(lambda: provider.removals == [(1,)])
        await remove(playlist.item_id, (2,), _uris("t2"))
        provider.resume_edit.set()
        await _settled(failed)
        assert failed.status is TaskStatus.FAILED
        provider.edit_error = None
        task = await remove(playlist.item_id, (3,), _uris("t3"))
        await _settled(task)
    assert task is not failed
    assert provider.track_ids == ["t1", "t2"]


async def test_a_removal_cancelled_before_it_started_leaves_nothing_for_the_next(
    mass: MusicAssistant,
) -> None:
    """A removal cancelled while it waits for a free slot is not carried out later."""
    provider = _SlowPlaylistProvider(mass, ["t1", "t2"])
    provider.resume_edit.set()
    with _with_provider(mass, provider):
        playlist = await _library_playlist(mass)
        remove = mass.music.playlists.remove_playlist_tracks
        with patch.object(mass.tasks, "_max_concurrent_tasks", 0):
            cancelled = await remove(playlist.item_id, (1,), _uris("t1"))
            assert cancelled.status is TaskStatus.PENDING
            mass.tasks.cancel_task(cancelled.id)
        task = await remove(playlist.item_id, (2,), _uris("t2"))
        await _settled(task)
    assert provider.track_ids == ["t1"]


async def test_the_removals_of_two_users_take_turns(mass: MusicAssistant) -> None:
    """Each user gets a task of their own, and both remove the song they picked."""
    provider = _SlowPlaylistProvider(mass, ["t1", "t2", "t3"])
    with (
        _with_provider(mass, provider),
        patch.object(mass.music.playlists, "_task_user", AsyncMock(return_value=None)),
        patch.object(mass.music.playlists, "_get_editable_library_item") as get_playlist,
        patch(GET_USER) as get_user,
    ):
        get_user.return_value = None
        playlist = await _library_playlist(mass)
        get_playlist.return_value = playlist
        remove = mass.music.playlists.remove_playlist_tracks
        get_user.return_value = User(user_id="one", username="one", role=UserRole.USER)
        first = await remove(playlist.item_id, (1,), _uris("t1"))
        get_user.return_value = User(user_id="two", username="two", role=UserRole.USER)
        second = await remove(playlist.item_id, (2,), _uris("t2"))
        get_user.return_value = None
        await _wait_for(lambda: provider.removals == [(1,)])
        provider.resume_edit.set()
        await _settled(first, second)
    assert (first.user_id, second.user_id) == ("one", "two")
    assert provider.removals == [(1,), (1,)]
    assert provider.track_ids == ["t3"]


async def test_a_removal_by_position_alone_does_not_wait(mass: MusicAssistant) -> None:
    """Without uris nothing tells which song is meant once the order changes, so it is refused."""
    provider = _SlowPlaylistProvider(mass, ["t1", "t2", "t3"])
    with _with_provider(mass, provider):
        playlist = await _library_playlist(mass)
        remove = mass.music.playlists.remove_playlist_tracks
        with pytest.raises(InvalidDataError):
            await remove(playlist.item_id, (4,))
        task = await remove(playlist.item_id, (2,))
        with pytest.raises(ResourceBusyError):
            await remove(playlist.item_id, (3,))
        provider.resume_edit.set()
        await _settled(task)
    assert provider.track_ids == ["t1", "t3"]


async def test_the_order_holds_while_a_position_is_looked_up(mass: MusicAssistant) -> None:
    """A removal by position takes the song listed there, as no move gets in between."""
    provider = _SlowPlaylistProvider(mass, ["t1", "t2", "t3"])
    provider.resume_edit.set()
    provider.gate.clear()
    with _with_provider(mass, provider):
        playlist = await _library_playlist(mass)
        playlists = mass.music.playlists
        removal = asyncio.create_task(playlists.remove_playlist_tracks(playlist.item_id, (3,)))
        await _wait_for(lambda: provider.pages_fetched > 0)
        with pytest.raises(ResourceBusyError):
            await playlists.move_playlist_track(playlist.item_id, 1, 3)
        provider.gate.set()
        await _settled(await removal)
    assert provider.track_ids == ["t1", "t2"]


async def test_the_account_is_checked_when_the_removal_gets_its_turn(mass: MusicAssistant) -> None:
    """A removal is refused once the account lost its rights while the removal waited."""
    provider = _SlowPlaylistProvider(mass, ["t1", "t2"])
    playlists = mass.music.playlists
    with (
        _with_provider(mass, provider),
        patch.object(playlists, "_task_user", AsyncMock(return_value=None)) as task_user,
    ):
        playlist = await _library_playlist(mass)
        async with playlists._order_locks[playlist.item_id]:
            task = await playlists.remove_playlist_tracks(playlist.item_id, (1,), _uris("t1"))
            await _wait_for(lambda: task.status is TaskStatus.RUNNING)
            task_user.side_effect = InsufficientPermissions("the account was disabled")
        await _settled(task)
    assert task.status is TaskStatus.FAILED
    assert provider.removals == []


async def test_uris_that_do_not_match_the_positions_are_refused(mass: MusicAssistant) -> None:
    """A removal needs one uri for each position."""
    provider = _SlowPlaylistProvider(mass, ["t1", "t2"])
    with _with_provider(mass, provider):
        playlist = await _library_playlist(mass)
        with pytest.raises(InvalidDataError, match="one uri for each"):
            await mass.music.playlists.remove_playlist_tracks(playlist.item_id, (1, 2), _uris("t1"))


@pytest.mark.parametrize(
    ("listed", "wanted", "expected"),
    [
        pytest.param("abc", {(2, "b")}, (2,), id="where it was"),
        pytest.param("bc", {(2, "b")}, (1,), id="moved up"),
        pytest.param("xxabc", {(2, "b")}, (4,), id="moved down"),
        pytest.param("ac", {(2, "b"), (3, "c")}, (2,), id="gone"),
        pytest.param("baca", {(4, "a")}, (4,), id="the nearest of two entries"),
        pytest.param("abca", {(2, "a"), (5, "a")}, (1, 4), id="both entries, moved up"),
        pytest.param("xaa", {(1, "a"), (2, "a")}, (2, 3), id="both entries, moved down"),
        pytest.param("ba", {(1, "a"), (3, "a")}, (2,), id="two wanted, one left"),
    ],
)
async def test_current_positions(
    listed: str, wanted: set[tuple[int, str]], expected: tuple[int, ...]
) -> None:
    """Each item is found at the nearest position that holds it, and each entry is used once."""

    async def _listing() -> AsyncGenerator[MagicMock]:
        for index, uri in enumerate(listed, start=1):
            yield MagicMock(position=index, uri=uri)

    assert await PlaylistController._current_positions(_listing(), wanted) == expected
