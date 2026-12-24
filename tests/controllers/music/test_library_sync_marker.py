"""Tests for skipping a scheduled library sync when the provider's sync marker is unchanged."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import InvalidDataError, RetriesExhausted

from music_assistant.models.music_provider import (
    LIBRARY_FULL_SYNC_INTERVAL,
    MusicProvider,
    NothingToSync,
)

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
    provider.mass = MagicMock(cache=Mock(get=AsyncMock(return_value=state), set=cache_set))
    provider.logger = MagicMock()
    provider.config = Mock(instance_id="test--1")
    return provider, cache_set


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
    assert kwargs["expiration"] == LIBRARY_FULL_SYNC_INTERVAL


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


async def test_incomplete_sync_stores_no_marker() -> None:
    """A run that skipped an item stores no marker, so the next run is not skipped."""
    provider, cache_set = _provider(MARKER, {"marker": "old", "full_sync_at": time.time()})

    async def skip_an_item(media_type: MediaType) -> None:
        provider.report_skipped_sync_item(media_type, "track_1", InvalidDataError("bad item"))

    with _patched(run=skip_an_item) as run_sync:
        await provider.sync_library(MediaType.TRACK)
    run_sync.assert_awaited_once_with(MediaType.TRACK)
    cache_set.assert_not_awaited()
