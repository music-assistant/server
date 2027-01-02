"""Tests for the Audiobookshelf session sync and cleanup."""

from __future__ import annotations

import asyncio
import time
from typing import cast
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aioaudiobookshelf.exceptions import RefreshTokenExpiredError
from aioaudiobookshelf.exceptions import ServiceUnavailableError as AbsServiceUnavailableError
from aioaudiobookshelf.exceptions import SessionNotFoundError as AbsSessionNotFoundError
from aioaudiobookshelf.exceptions import SessionSyncError as AbsSessionSyncError
from aioaudiobookshelf.exceptions import (
    SessionSyncNotFoundError as AbsSessionSyncNotFoundError,
)
from aioaudiobookshelf.schema.calls_me import FinishedStateUpdate
from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import Audiobook, Podcast, PodcastEpisode

from music_assistant.models.music_provider import PlayReport
from music_assistant.providers.audiobookshelf import Audiobookshelf
from music_assistant.providers.audiobookshelf.helpers import ProgressGuard, SessionHelper


def _make_episode() -> Mock:
    """Create a minimal podcast episode as returned by the provider."""
    episode = Mock(spec=PodcastEpisode)
    episode.duration = 600
    episode.name = "Test Episode"
    return episode


def _install_session(provider: Audiobookshelf) -> SessionHelper:
    """Add a session helper to the provider, keyed by mass item id."""
    # handle_async_init() normally initializes these, but the fixture skips it.
    # The progress guard would throttle rapid test calls, so bypass it.
    provider.sessions = {}
    provider.progress_guard = Mock()
    provider.progress_guard.guard_ok_mass.return_value = True
    # the non-session fallback path also updates media progress
    provider._client.update_my_media_progress = AsyncMock()  # type: ignore[method-assign]
    session = SessionHelper(
        abs_session_id="abs_session_1", device_slot=0, last_sync_time=time.time()
    )
    provider.sessions["pod1 ep1"] = session
    return session


async def _play(provider: Audiobookshelf) -> None:
    """Invoke on_played for a podcast episode at position 100."""
    await provider.on_played(
        media_type=MediaType.PODCAST_EPISODE,
        prov_item_id="pod1 ep1",
        fully_played=False,
        position=100,
        media_item=_make_episode(),
    )


@pytest.mark.parametrize(
    ("error", "kept"), [(AbsSessionSyncError, True), (AbsSessionSyncNotFoundError, False)]
)
async def test_session_removed_only_when_gone(
    provider: Audiobookshelf, error: type[Exception], kept: bool
) -> None:
    """A failing sync falls back to the progress update, only a session gone in abs is removed."""
    _install_session(provider)
    provider._client.sync_open_session = AsyncMock(side_effect=error)  # type: ignore[method-assign]

    for _ in range(10):
        await _play(provider)

    assert ("pod1 ep1" in provider.sessions) is kept
    assert cast("AsyncMock", provider._client.update_my_media_progress).await_count == 10


async def test_late_sync_404_keeps_replacement_session(provider: Audiobookshelf) -> None:
    """A 404 for a session replaced while its sync was pending leaves the replacement."""
    _install_session(provider)
    replacement = SessionHelper(
        abs_session_id="abs_session_2", device_slot=0, last_sync_time=time.time()
    )

    async def _replace_then_fail(**_: object) -> None:
        provider.sessions["pod1 ep1"] = replacement
        raise AbsSessionSyncNotFoundError

    provider._client.sync_open_session = AsyncMock(side_effect=_replace_then_fail)  # type: ignore[method-assign]

    await _play(provider)

    assert provider.sessions["pod1 ep1"] is replacement


@pytest.mark.parametrize(
    ("close_result", "kept"),
    [(None, False), (AbsSessionNotFoundError, False), (AbsServiceUnavailableError, True)],
)
async def test_stale_session_removed_only_when_closed(
    provider: Audiobookshelf, close_result: type[Exception] | None, kept: bool
) -> None:
    """A stale session stays until abs confirms it closed, so its device is not reused."""
    session = _install_session(provider)
    session.last_sync_time = 0
    provider.create_session_lock = asyncio.Lock()
    provider._client.close_open_session = AsyncMock(side_effect=close_result)  # type: ignore[method-assign]

    with (
        patch("asyncio.sleep", AsyncMock(side_effect=[None, asyncio.CancelledError])),
        pytest.raises(asyncio.CancelledError),
    ):
        await provider._cleanup_open_sessions_loop()

    assert ("pod1 ep1" in provider.sessions) is kept


async def test_fully_played_with_session_marks_finished(
    provider: Audiobookshelf,
) -> None:
    """Finishing an item with an open session marks it finished in abs."""
    _install_session(provider)
    sync_open_session = AsyncMock()
    provider._client.sync_open_session = sync_open_session  # type: ignore[method-assign]
    update_my_media_progress = AsyncMock()
    provider._client.update_my_media_progress = update_my_media_progress  # type: ignore[method-assign]

    await provider.on_played(
        media_type=MediaType.PODCAST_EPISODE,
        prov_item_id="pod1 ep1",
        fully_played=True,
        position=600,
        media_item=_make_episode(),
    )

    sync_open_session.assert_awaited_once()
    update_my_media_progress.assert_awaited_once_with(
        item_id="pod1",
        episode_id="ep1",
        duration_seconds=600,
        progress_seconds=600,
        is_finished=True,
    )


@pytest.mark.parametrize("has_progress", [True, False])
async def test_marked_unplayed_episode_gets_no_new_progress(
    provider: Audiobookshelf, has_progress: bool
) -> None:
    """Marking an episode unplayed removes its progress, and never creates one at 0."""
    _install_session(provider)
    # without a session, the progress update falls back to the call that would create one
    provider.sessions.clear()
    progress = Mock(id_="progress1") if has_progress else None
    provider._client.get_my_media_progress = AsyncMock(return_value=progress)  # type: ignore[method-assign]
    remove_my_media_progress = AsyncMock()
    provider._client.remove_my_media_progress = remove_my_media_progress  # type: ignore[method-assign]

    await provider.on_played(
        media_type=MediaType.PODCAST_EPISODE,
        prov_item_id="pod1 ep1",
        fully_played=False,
        position=0,
        media_item=_make_episode(),
    )

    assert remove_my_media_progress.await_count == int(has_progress)
    cast("AsyncMock", provider._client.update_my_media_progress).assert_not_awaited()


async def test_marked_items_are_finished_in_one_request(provider: Audiobookshelf) -> None:
    """Played books and episodes share a request, also when it is repeated after a new login."""
    provider.progress_guard = ProgressGuard()
    provider.reauthenticate = AsyncMock()  # type: ignore[method-assign]
    provider.on_played = AsyncMock()  # type: ignore[method-assign]
    update_batch = AsyncMock(side_effect=[RefreshTokenExpiredError, None])
    provider._client.update_my_finished_states_batch = update_batch  # type: ignore[method-assign]

    def _report(media_item: Mock, prov_item_id: str, fully_played: bool = True) -> PlayReport:
        return PlayReport(
            media_item=media_item,
            prov_item_id=prov_item_id,
            fully_played=fully_played,
            position=600 if fully_played else 0,
        )

    await provider.on_played_batch(
        [
            _report(Mock(spec=Audiobook), "book1"),
            _report(_make_episode(), "pod1 ep1"),
            # abs before v2.33.0 crashes on a podcast without an episode
            _report(Mock(spec=Podcast), "pod1"),
            _report(
                Mock(spec=PodcastEpisode, media_type=MediaType.PODCAST_EPISODE), "pod1 ep2", False
            ),
        ]
    )

    assert update_batch.await_count == 2
    update_batch.assert_awaited_with(
        items=[
            FinishedStateUpdate(library_item_id="book1", is_finished=True),
            FinishedStateUpdate(library_item_id="pod1", episode_id="ep1", is_finished=True),
        ]
    )
    # the echo of the own update is not taken for progress made in another client
    assert not provider.progress_guard.guard_ok_mass("book1")
    assert not provider.progress_guard.guard_ok_mass("pod1", "ep1")
    [unplayed] = provider.on_played.await_args_list
    assert unplayed.kwargs["prov_item_id"] == "pod1 ep2"


@pytest.mark.parametrize(
    ("media_type", "media_class", "prov_item_id"),
    [
        (MediaType.PODCAST_EPISODE, PodcastEpisode, "pod1 ep1"),
        (MediaType.AUDIOBOOK, Audiobook, "book1"),
    ],
)
async def test_marking_played_can_be_undone_at_once(
    provider: Audiobookshelf,
    media_type: MediaType,
    media_class: type[PodcastEpisode | Audiobook],
    prov_item_id: str,
) -> None:
    """An undo reaches abs right after the item was marked as played."""
    _install_session(provider)
    provider.sessions.clear()
    provider.progress_guard = ProgressGuard()
    provider._client.get_my_media_progress = AsyncMock(return_value=Mock(id_="progress1"))  # type: ignore[method-assign]
    remove_my_media_progress = AsyncMock()
    provider._client.remove_my_media_progress = remove_my_media_progress  # type: ignore[method-assign]
    media_item = Mock(spec=media_class, duration=600)
    media_item.name = "Item"

    for fully_played, position in ((True, 600), (False, 0)):
        await provider.on_played(media_type, prov_item_id, fully_played, position, media_item)

    cast("AsyncMock", provider._client.update_my_media_progress).assert_awaited_once()
    remove_my_media_progress.assert_awaited_once_with(media_progress_id="progress1")
    # the echo of the undo is not taken for progress made in another client
    item_id, _, episode_id = prov_item_id.partition(" ")
    assert not provider.progress_guard.guard_ok_mass(item_id, episode_id or None)
