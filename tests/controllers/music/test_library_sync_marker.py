"""Tests for skipping a scheduled library sync when the provider's sync marker is unchanged."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock, PropertyMock, patch

import pytest
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import InvalidDataError, RetriesExhausted

from music_assistant.models.music_provider import (
    LIBRARY_FULL_SYNC_INTERVAL,
    MAX_LOGGED_SYNC_FAILURES,
    MusicProvider,
    NothingToSync,
)
from tests.common import set_music_source_access

MARKER = "10|abc"
STATE_KEY = "library_sync_state.track"


class MarkerProvider(MusicProvider):
    """Provider whose library sync marker is set by the test."""

    marker: str | Exception | None = MARKER

    async def get_library_sync_marker(self, media_type: MediaType) -> str | None:
        """Return the marker under test, or raise it."""
        if isinstance(self.marker, Exception):
            raise self.marker
        return self.marker


def _provider(
    marker: str | Exception | None, state: dict[str, Any] | None
) -> tuple[MarkerProvider, AsyncMock]:
    """Return a bare provider with the given marker and stored sync state, plus its cache.set."""
    cache_set = AsyncMock()
    provider = object.__new__(MarkerProvider)
    provider.marker = marker
    provider.mass = MagicMock(
        cache=Mock(get=AsyncMock(return_value=state), set=cache_set, delete=AsyncMock())
    )
    provider.logger = MagicMock()
    provider.config = Mock(instance_id="test--1")
    return provider, cache_set


def _cache_delete(provider: MarkerProvider) -> AsyncMock:
    """Return the cache.delete mock of the given provider."""
    return cast("AsyncMock", provider.mass.cache.delete)


@contextmanager
def _patched(user_id: str | None = None, run: Any = None) -> Iterator[AsyncMock]:
    """Replace the sync run itself and the task that runs it."""
    run_sync = AsyncMock(side_effect=run)
    with (
        patch.object(MarkerProvider, "_run_library_sync", run_sync),
        patch(
            "music_assistant.models.music_provider.get_current_task",
            return_value=Mock(last_run_user_id=user_id),
        ),
    ):
        yield run_sync


async def test_unchanged_marker_skips_scheduled_sync() -> None:
    """A scheduled run with an unchanged marker and a recent full sync is skipped."""
    provider, cache_set = _provider(MARKER, {"marker": MARKER, "full_sync_at": time.time()})
    with _patched() as run_sync, pytest.raises(NothingToSync):
        await provider.sync_library(MediaType.TRACK)
    run_sync.assert_not_awaited()
    cache_set.assert_not_awaited()
    _cache_delete(provider).assert_not_awaited()


@pytest.mark.parametrize(("album_tracks", "skipped"), [(True, True), (False, False)])
async def test_album_tracks_setting_is_part_of_the_album_marker(
    album_tracks: bool, skipped: bool
) -> None:
    """A changed album tracks setting runs the album sync although the listing is unchanged."""
    provider, _ = _provider(MARKER, {"marker": f"{MARKER}|True", "full_sync_at": time.time()})
    provider.library_sync_album_tracks_enabled = Mock(  # type: ignore[method-assign]
        return_value=album_tracks
    )
    with _patched() as run_sync:
        if skipped:
            with pytest.raises(NothingToSync):
                await provider.sync_library(MediaType.ALBUM)
        else:
            await provider.sync_library(MediaType.ALBUM)
    assert run_sync.await_count == (0 if skipped else 1)


@pytest.mark.parametrize(
    ("media_type", "likes", "skipped"),
    [(MediaType.TRACK, True, False), (MediaType.TRACK, False, True), (MediaType.ALBUM, True, True)],
)
async def test_likes_are_part_of_the_track_marker(
    media_type: MediaType, likes: bool, skipped: bool
) -> None:
    """A source whose library tracks are its likes runs its track sync once after the change."""
    stored_marker = f"{MARKER}|True" if media_type == MediaType.ALBUM else MARKER
    provider, cache_set = _provider(MARKER, {"marker": stored_marker, "full_sync_at": time.time()})
    provider.library_sync_album_tracks_enabled = Mock(  # type: ignore[method-assign]
        return_value=True
    )
    set_music_source_access(provider.mass, {"test--1": None})
    with (
        patch.object(
            MarkerProvider,
            "library_tracks_are_likes",
            new_callable=PropertyMock,
            return_value=likes,
        ),
        _patched() as run_sync,
    ):
        if skipped:
            with pytest.raises(NothingToSync):
                await provider.sync_library(media_type)
        else:
            await provider.sync_library(media_type)
            # the next scheduled run finds the marker with the suffix and is skipped again
            assert cache_set.call_args.kwargs["data"]["marker"] == f"{MARKER}|likes:"
    assert run_sync.await_count == (0 if skipped else 1)


@pytest.mark.parametrize(("owner", "skipped"), [("user-a", True), ("user-b", False), (None, False)])
async def test_the_owner_of_a_library_of_likes_is_part_of_the_track_marker(
    owner: str | None, skipped: bool
) -> None:
    """A source whose likes go to another user now runs its track sync once after the change."""
    provider, cache_set = _provider(
        MARKER, {"marker": f"{MARKER}|likes:user-a", "full_sync_at": time.time()}
    )
    set_music_source_access(
        provider.mass, {"test--1": ProviderAccess(owner=owner) if owner else None}
    )
    with (
        patch.object(
            MarkerProvider, "library_tracks_are_likes", new_callable=PropertyMock, return_value=True
        ),
        _patched() as run_sync,
    ):
        if skipped:
            with pytest.raises(NothingToSync):
                await provider.sync_library(MediaType.TRACK)
        else:
            await provider.sync_library(MediaType.TRACK)
            assert cache_set.call_args.kwargs["data"]["marker"] == f"{MARKER}|likes:{owner or ''}"
    assert run_sync.await_count == (0 if skipped else 1)


async def test_changed_marker_syncs_and_stores_marker() -> None:
    """A changed marker runs the sync and stores the marker read before it."""
    provider, cache_set = _provider(MARKER, {"marker": "old", "full_sync_at": time.time()})
    with _patched() as run_sync:
        await provider.sync_library(MediaType.TRACK)
    run_sync.assert_awaited_once_with(MediaType.TRACK)
    cache_set.assert_awaited_once()
    kwargs = cache_set.call_args.kwargs
    assert kwargs["key"] == STATE_KEY
    assert kwargs["provider"] == "test--1"
    assert kwargs["data"]["marker"] == MARKER
    assert kwargs["expiration"] == 2 * LIBRARY_FULL_SYNC_INTERVAL


async def test_no_marker_always_syncs() -> None:
    """A provider without a marker runs every sync in full and stores no state."""
    provider, cache_set = _provider(None, {"marker": MARKER, "full_sync_at": time.time()})
    with _patched() as run_sync:
        await provider.sync_library(MediaType.TRACK)
    run_sync.assert_awaited_once_with(MediaType.TRACK)
    cache_set.assert_not_awaited()


async def test_user_started_sync_runs_with_unchanged_marker() -> None:
    """A sync started by a user always runs."""
    provider, _ = _provider(MARKER, {"marker": MARKER, "full_sync_at": time.time()})
    with _patched(user_id="user") as run_sync:
        await provider.sync_library(MediaType.TRACK)
    run_sync.assert_awaited_once_with(MediaType.TRACK)


async def test_failing_marker_check_syncs() -> None:
    """A failing marker check runs a full sync and stores no marker."""
    provider, cache_set = _provider(
        RetriesExhausted("throttled"), {"marker": MARKER, "full_sync_at": time.time()}
    )
    with _patched() as run_sync:
        await provider.sync_library(MediaType.TRACK)
    run_sync.assert_awaited_once_with(MediaType.TRACK)
    cache_set.assert_not_awaited()


async def test_old_full_sync_runs_with_unchanged_marker() -> None:
    """An unchanged marker does not skip once the last full sync is a week old."""
    stale = time.time() - LIBRARY_FULL_SYNC_INTERVAL - 1
    provider, _ = _provider(MARKER, {"marker": MARKER, "full_sync_at": stale})
    with _patched() as run_sync:
        await provider.sync_library(MediaType.TRACK)
    run_sync.assert_awaited_once_with(MediaType.TRACK)


@pytest.mark.parametrize(
    ("marker", "stored_marker", "user_id"),
    [
        (MARKER, "old", None),
        (MARKER, MARKER, "user"),
        (RetriesExhausted("throttled"), MARKER, None),
    ],
    ids=[
        "scheduled-run-after-a-change",
        "user-run-of-an-unchanged-library",
        "failed-check-of-an-unchanged-library",
    ],
)
async def test_incomplete_sync_leaves_no_marker(
    marker: str | Exception, stored_marker: str, user_id: str | None
) -> None:
    """A run that skipped an item for the first time leaves no marker, so the next run runs."""
    provider, cache_set = _provider(marker, {"marker": stored_marker, "full_sync_at": time.time()})

    async def skip_an_item(media_type: MediaType) -> None:
        # the marker of the last complete run is gone before the run reads anything
        _cache_delete(provider).assert_awaited_once_with(STATE_KEY, provider="test--1")
        provider.report_skipped_sync_item(media_type, "track_1", InvalidDataError("bad item"))

    with _patched(user_id=user_id, run=skip_an_item) as run_sync:
        await provider.sync_library(MediaType.TRACK)
    run_sync.assert_awaited_once_with(MediaType.TRACK)
    if isinstance(marker, Exception):
        cache_set.assert_not_awaited()
        return
    cache_set.assert_awaited_once()
    stored = cache_set.await_args_list[0].kwargs["data"]
    assert (stored["marker"], stored["failed_items"]) == (None, ["track_1"])


class FakeCache:
    """
    Cache that keeps the sync state between runs.

    Like the real one it stores JSON and no longer returns an entry once it expired.
    """

    def __init__(self, state: dict[str, Any] | None = None) -> None:
        """Initialize the cache with the given stored sync state."""
        self.data: dict[str, tuple[str, float]] = {}
        if state is not None:
            self.data[STATE_KEY] = (json.dumps(state), float("inf"))

    @property
    def state(self) -> dict[str, Any] | None:
        """Return the stored sync state, expired or not."""
        return json.loads(self.data[STATE_KEY][0]) if STATE_KEY in self.data else None

    async def get(self, key: str, **kwargs: Any) -> Any:
        """Return the stored value of the given key, None once it expired."""
        if key not in self.data:
            return None
        value, expires = self.data[key]
        return json.loads(value) if time.time() < expires else None

    async def set(self, key: str, data: Any, expiration: float, **kwargs: Any) -> None:
        """Store the given value under the given key for the given number of seconds."""
        self.data[key] = (json.dumps(data), time.time() + expiration)

    async def delete(self, key: str, **kwargs: Any) -> None:
        """Remove the given key."""
        self.data.pop(key, None)


def _stateful_provider(state: dict[str, Any] | None = None) -> tuple[MarkerProvider, FakeCache]:
    """Return a bare provider whose sync state is kept between runs."""
    provider, _ = _provider(MARKER, None)
    cache = FakeCache(state)
    provider.mass = MagicMock(cache=cache)
    return provider, cache


async def _sync(
    provider: MarkerProvider,
    failed_items: list[str | None],
    user_id: str | None = None,
    crash: bool = False,
) -> bool:
    """
    Run a library sync in which the given items fail.

    :param provider: The provider to sync.
    :param failed_items: References of the items that fail, None for one without a reference.
    :param user_id: The user that started the run, None for a scheduled run.
    :param crash: Whether the run raises after its failures.
    :return: Whether the run was skipped.
    """

    async def fail_items(media_type: MediaType) -> None:
        for item_id in failed_items:
            provider.report_skipped_sync_item(media_type, item_id, InvalidDataError("bad item"))
        if crash:
            raise RuntimeError("crash")

    with _patched(user_id=user_id, run=fail_items) as run_sync:
        try:
            await provider.sync_library(MediaType.TRACK)
        except NothingToSync:
            return True
        except RuntimeError:
            if not crash:
                raise
    run_sync.assert_awaited_once_with(MediaType.TRACK)
    return False


async def test_repeated_failure_stores_marker() -> None:
    """An item that fails in two runs in a row no longer keeps the next runs from skipping."""
    provider, cache = _stateful_provider()
    assert not await _sync(provider, ["track_1"])
    assert cache.state is not None
    assert cache.state["marker"] is None
    assert not await _sync(provider, ["track_1"])
    assert cache.state == {
        "marker": MARKER,
        "full_sync_at": cache.state["full_sync_at"],
        "failed_items": ["track_1"],
    }
    assert await _sync(provider, [])


async def test_repeated_failure_costs_one_weekly_full_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An item that keeps failing is recognised by the weekly full sync, so the next run skips."""
    provider, cache = _stateful_provider()
    assert not await _sync(provider, ["track_1"])
    assert not await _sync(provider, ["track_1"])
    assert await _sync(provider, ["track_1"])
    a_week_later = time.time() + LIBRARY_FULL_SYNC_INTERVAL + 1
    monkeypatch.setattr(time, "time", lambda: a_week_later)
    assert not await _sync(provider, ["track_1"])
    assert cache.state is not None
    assert cache.state["marker"] == MARKER
    assert await _sync(provider, ["track_1"])


@pytest.mark.parametrize(
    "second_failures",
    [["track_2"], ["track_1", "track_2"], []],
    ids=["other-item", "one-more-item", "no-failures"],
)
async def test_changed_failures_follow_the_last_run(second_failures: list[str | None]) -> None:
    """Only the failures of the run before count, so a changed set of failed items runs again."""
    provider, cache = _stateful_provider()
    assert not await _sync(provider, ["track_1"])
    assert not await _sync(provider, second_failures)
    assert cache.state is not None
    # a run without failures stores its marker as it always does
    assert cache.state["marker"] == (MARKER if not second_failures else None)
    assert await _sync(provider, ["track_1"]) == (not second_failures)


async def test_failure_without_reference_stores_no_marker() -> None:
    """A failed item without a reference keeps every next run from skipping."""
    provider, cache = _stateful_provider()
    assert not await _sync(provider, ["track_1", None])
    assert not await _sync(provider, ["track_1", None])
    assert STATE_KEY not in cache.data
    assert not await _sync(provider, ["track_1", None])


@pytest.mark.parametrize(
    ("failures", "skipped"),
    [(MAX_LOGGED_SYNC_FAILURES, True), (MAX_LOGGED_SYNC_FAILURES + 1, False)],
    ids=["at-the-limit", "over-the-limit"],
)
async def test_many_failures_store_no_marker(failures: int, skipped: bool) -> None:
    """A run in which more items fail than the logging limit never stores its marker."""
    failed_items: list[str | None] = [f"track_{index}" for index in range(failures)]
    provider, _ = _stateful_provider()
    assert not await _sync(provider, failed_items)
    assert not await _sync(provider, failed_items)
    assert await _sync(provider, failed_items) == skipped


async def test_changed_marker_runs_despite_stored_failures() -> None:
    """A marker stored with failed items still makes a changed listing run in full."""
    provider, cache = _stateful_provider(
        {"marker": "old", "full_sync_at": time.time(), "failed_items": ["track_1"]}
    )
    assert not await _sync(provider, ["track_1"])
    assert cache.state is not None
    assert cache.state["marker"] == MARKER


async def test_user_run_does_not_skip_with_stored_failures() -> None:
    """A run started by a user runs although a marker with failed items is unchanged."""
    provider, _ = _stateful_provider(
        {"marker": MARKER, "full_sync_at": time.time(), "failed_items": ["track_1"]}
    )
    assert not await _sync(provider, [], user_id="user")


async def test_crashed_run_leaves_no_failures_to_compare() -> None:
    """A run that crashes keeps neither the marker nor the failed items of the run before it."""
    provider, cache = _stateful_provider(
        {"marker": None, "full_sync_at": time.time(), "failed_items": ["track_1"]}
    )
    assert not await _sync(provider, ["track_1"], crash=True)
    assert STATE_KEY not in cache.data
    assert not await _sync(provider, ["track_1"])
    assert cache.state is not None
    assert cache.state["marker"] is None
