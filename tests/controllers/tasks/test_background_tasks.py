"""Tests for the background tasks controller."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.background_task import TaskSchedule
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import (
    MediaType,
    ProviderFeature,
    ProviderType,
    TaskScheduleType,
    TaskStatus,
)
from music_assistant_models.errors import InvalidDataError
from music_assistant_models.provider import ProviderManifest

import music_assistant.controllers.music.media.playlists as playlists_module
from music_assistant.constants import CONF_MISSING_METADATA_SCAN_HOURLY_MIGRATED
from music_assistant.controllers.cache import CacheController
from music_assistant.controllers.config.migrations import migrate
from music_assistant.controllers.metadata import MetaDataController
from music_assistant.controllers.metadata.constants import (
    MISSING_METADATA_SCAN_TASK_ID,
    MUSICBRAINZ_LINK_TASK_ID,
    PLAYLIST_METADATA_SCAN_TASK_ID,
    THUMB_CACHE_CLEANUP_TASK_ID,
)
from music_assistant.controllers.music import MusicController
from music_assistant.controllers.music.media.genres import GenreController
from music_assistant.controllers.music.media.playlists import PlaylistController
from music_assistant.controllers.tasks import (
    TasksController,
    get_current_task,
    get_current_task_id,
    report_current_task_failure,
    set_current_task_report,
    update_current_task_progress,
    update_current_task_progress_from_index,
    update_current_task_progress_text,
)
from music_assistant.controllers.tasks.constants import TASK_UPDATE_TIMER_ID
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    set_current_user,
)
from music_assistant.helpers.datetime import local_clock_time_to_utc
from music_assistant.helpers.throttle_retry import (
    RequestPriority,
    current_priority,
    request_priority,
)
from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import MusicProvider


async def _wait_for_task_status(
    controller: TasksController,
    task_id: str,
    *statuses: TaskStatus,
    timeout: float = 2.0,
) -> None:
    """Wait until a managed task reaches one of the expected statuses."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if controller.get_task(task_id).status in statuses:
            return
        await asyncio.sleep(0.01)
    msg = (
        f"Task {task_id} did not reach one of {[status.value for status in statuses]} "
        f"before timeout"
    )
    raise AssertionError(msg)


@pytest.fixture
async def tasks_controller(mass_minimal: MusicAssistant) -> AsyncGenerator[TasksController]:
    """Set up the background tasks controller on a minimal Music Assistant instance."""
    controller = TasksController(mass_minimal)
    mass_minimal.tasks = controller
    await controller.setup(await mass_minimal.config.get_core_config(controller.domain))
    controller.initialized.set()
    try:
        yield controller
    finally:
        mass_minimal.cancel_timer(TASK_UPDATE_TIMER_ID)
        await controller.close()


async def test_run_background_task(tasks_controller: TasksController) -> None:
    """Ad hoc background tasks should transition to success and capture context."""
    handler_started = asyncio.Event()
    seen_task_id: str | None = None

    async def handler() -> None:
        nonlocal seen_task_id
        current_task = get_current_task()
        assert current_task is not None
        seen_task_id = get_current_task_id()
        update_current_task_progress(42, "Processing playlist items")
        update_current_task_progress_text("Refreshing playlist")
        await asyncio.to_thread(
            set_current_task_report,
            "## Result\n\nAdded 42 playlist items.",
        )
        await asyncio.sleep(0)
        handler_started.set()

    task = tasks_controller.run_background_task(
        name="Add tracks to playlist",
        handler=handler,
        user_id="user-123",
    )

    await handler_started.wait()
    await _wait_for_task_status(tasks_controller, task.id, TaskStatus.SUCCESS)

    task = tasks_controller.get_task(task.id)
    assert seen_task_id == task.id
    assert task.status == TaskStatus.SUCCESS
    assert task.user_id == "user-123"
    assert task.last_run_user_id == "user-123"
    assert task.started_at is not None
    assert task.finished_at is not None
    assert task.progress == 42
    assert task.progress_text == "Refreshing playlist"
    assert task.report == "## Result\n\nAdded 42 playlist items."
    assert any("Task started" in line for line in task.logs)
    assert any("Task completed successfully" in line for line in task.logs)


async def test_task_can_report_partial_success(tasks_controller: TasksController) -> None:
    """Task context helpers should surface progress and non-fatal failures."""

    async def handler() -> None:
        progress = update_current_task_progress_from_index(2, 4, "Matching playlist items")
        assert progress == 50
        report_current_task_failure("Skipped duplicate playlist item")

    task = tasks_controller.run_background_task(
        name="Update playlist",
        handler=handler,
        allow_retry=True,
    )

    await _wait_for_task_status(tasks_controller, task.id, TaskStatus.PARTIAL_SUCCESS)

    task = tasks_controller.get_task(task.id)
    assert task.status == TaskStatus.PARTIAL_SUCCESS
    assert task.allow_retry is True
    assert task.failure_count == 1
    assert task.failure_messages == ["Skipped duplicate playlist item"]
    assert task.progress == 50
    assert task.progress_text == "Matching playlist items"
    assert any("completed with 1 issue" in line for line in task.logs)


async def test_task_report_updates_from_thread_and_clears_on_retry(
    tasks_controller: TasksController,
) -> None:
    """Task reports should dispatch from threads and reset before a retry."""
    retry_started = asyncio.Event()
    finish_retry = asyncio.Event()
    attempt = 0

    async def handler() -> None:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            raise RuntimeError("First attempt failed")
        retry_started.set()
        await finish_retry.wait()

    task = tasks_controller.run_background_task(
        name="Retry report test",
        handler=handler,
        allow_retry=True,
    )
    await _wait_for_task_status(tasks_controller, task.id, TaskStatus.FAILED)
    previous_updated_at = task.updated_at
    tasks_controller._signal_task_update()

    await asyncio.to_thread(
        tasks_controller.set_task_report,
        task.id,
        "## First attempt\n\nSome items could not be processed.",
    )
    await asyncio.sleep(0)

    assert task.report == "## First attempt\n\nSome items could not be processed."
    assert task.updated_at > previous_updated_at
    assert tasks_controller._scheduled_task_update_at is not None

    tasks_controller.retry_task(task.id)
    await retry_started.wait()

    task = tasks_controller.get_task(task.id)
    assert task.report is None

    finish_retry.set()
    await _wait_for_task_status(tasks_controller, task.id, TaskStatus.SUCCESS)


async def test_stale_task_context_cannot_update_retry_report(
    tasks_controller: TasksController,
) -> None:
    """A worker from an earlier run should not update the current run report."""
    worker_started = threading.Event()
    release_worker = threading.Event()
    worker_finished = threading.Event()
    retry_started = asyncio.Event()
    finish_retry = asyncio.Event()
    attempt = 0

    def worker() -> None:
        worker_started.set()
        release_worker.wait()
        set_current_task_report("Report from cancelled run")
        worker_finished.set()

    async def handler() -> None:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            await asyncio.to_thread(worker)
            return
        retry_started.set()
        await finish_retry.wait()

    task = tasks_controller.run_background_task(
        name="Stale report test",
        handler=handler,
        allow_retry=True,
    )
    assert await asyncio.to_thread(worker_started.wait, 2)

    tasks_controller.cancel_task(task.id)
    await _wait_for_task_status(tasks_controller, task.id, TaskStatus.CANCELLED)
    tasks_controller.retry_task(task.id)
    await retry_started.wait()

    release_worker.set()
    assert await asyncio.to_thread(worker_finished.wait, 2)
    await asyncio.sleep(0)

    assert task.report is None

    finish_retry.set()
    await _wait_for_task_status(tasks_controller, task.id, TaskStatus.SUCCESS)


async def test_stale_task_context_cannot_update_recreated_task_report(
    tasks_controller: TasksController,
) -> None:
    """A worker from a replaced task should not update its replacement report."""
    worker_started = threading.Event()
    release_worker = threading.Event()
    worker_finished = threading.Event()
    replacement_started = asyncio.Event()
    finish_replacement = asyncio.Event()

    def worker() -> None:
        worker_started.set()
        release_worker.wait()
        set_current_task_report("Report from replaced task")
        worker_finished.set()

    async def first_handler() -> None:
        await asyncio.to_thread(worker)

    async def replacement_handler() -> None:
        replacement_started.set()
        await finish_replacement.wait()

    task = tasks_controller.run_background_task(
        task_id="recreated_task_report",
        name="Recreated report test",
        handler=first_handler,
    )
    assert await asyncio.to_thread(worker_started.wait, 2)
    tasks_controller.cancel_task(task.id)
    await _wait_for_task_status(tasks_controller, task.id, TaskStatus.CANCELLED)

    replacement = tasks_controller.run_background_task(
        task_id=task.id,
        name="Recreated report test",
        handler=replacement_handler,
    )
    await replacement_started.wait()

    release_worker.set()
    assert await asyncio.to_thread(worker_finished.wait, 2)
    await asyncio.sleep(0)

    assert replacement.report is None

    finish_replacement.set()
    await _wait_for_task_status(tasks_controller, replacement.id, TaskStatus.SUCCESS)


async def test_scheduled_report_reset_is_persisted_while_pending(
    mass_minimal: MusicAssistant,
    tasks_controller: TasksController,
) -> None:
    """A queued scheduled run should persist its cleared report."""
    blocker_started = asyncio.Event()
    release_blocker = asyncio.Event()
    tasks_controller._max_concurrent_tasks = 1

    async def blocker() -> None:
        blocker_started.set()
        await release_blocker.wait()

    async def scheduled_handler() -> None:
        """No-op scheduled task handler."""

    tasks_controller.run_background_task(name="Block task slot", handler=blocker)
    await blocker_started.wait()
    task = tasks_controller.register_scheduled_task(
        task_id="scheduled_report_reset",
        name="Scheduled report reset",
        handler=scheduled_handler,
        schedule=TaskSchedule.hourly(every=12),
    )
    tasks_controller.set_task_report(task.id, "Previous report")

    tasks_controller.run_task(task.id)

    persisted_states = mass_minimal.config.get("core/tasks/scheduled_task_states", {})
    assert persisted_states[task.id]["status"] == TaskStatus.PENDING.value
    assert persisted_states[task.id]["report"] is None

    release_blocker.set()
    await _wait_for_task_status(tasks_controller, task.id, TaskStatus.SUCCESS)


async def test_priority_task_runs_before_normal(tasks_controller: TasksController) -> None:
    """Priority tasks should be queued ahead of normal tasks."""
    execution_order: list[str] = []
    blocker = asyncio.Event()

    async def blocking_handler() -> None:
        await blocker.wait()

    async def make_handler(label: str) -> Callable[[], Awaitable[None]]:
        async def handler() -> None:
            execution_order.append(label)

        return handler

    # Limit concurrency to 1 so tasks queue up.
    tasks_controller._max_concurrent_tasks = 1

    # Start a blocking task to saturate concurrency.
    tasks_controller.run_background_task(
        name="blocker",
        handler=blocking_handler,
    )

    # Queue two normal tasks, then one priority task.
    normal_handler_1 = await make_handler("normal-1")
    normal_handler_2 = await make_handler("normal-2")
    priority_handler = await make_handler("priority")
    tasks_controller.run_background_task(name="normal-1", handler=normal_handler_1)
    tasks_controller.run_background_task(name="normal-2", handler=normal_handler_2)
    tasks_controller.run_background_task(name="priority", handler=priority_handler, priority=True)

    # Unblock — the priority task should run before the normal ones.
    blocker.set()
    await asyncio.sleep(0.1)

    assert execution_order[0] == "priority"


async def test_run_task_now_runs_before_other_pending_tasks(
    tasks_controller: TasksController,
) -> None:
    """Manually running a scheduled task should queue it ahead of pending tasks."""
    execution_order: list[str] = []
    blocker = asyncio.Event()

    async def blocking_handler() -> None:
        await blocker.wait()

    def make_handler(label: str) -> Callable[[], Awaitable[None]]:
        async def handler() -> None:
            execution_order.append(label)

        return handler

    tasks_controller._max_concurrent_tasks = 1
    tasks_controller.run_background_task(name="blocker", handler=blocking_handler)
    tasks_controller.run_background_task(name="normal", handler=make_handler("normal"))
    tasks_controller.register_scheduled_task(
        task_id="scheduled",
        name="Scheduled",
        handler=make_handler("scheduled"),
        schedule=TaskSchedule.hourly(every=12),
    )

    tasks_controller.run_task("scheduled")
    blocker.set()
    await _wait_for_task_status(tasks_controller, "scheduled", TaskStatus.SUCCESS)
    await asyncio.sleep(0.05)

    assert execution_order == ["scheduled", "normal"]


async def test_run_task_now_moves_already_pending_task_to_front(
    tasks_controller: TasksController,
) -> None:
    """Running a task that is already pending should move it to the front of the queue."""
    execution_order: list[str] = []
    blocker = asyncio.Event()

    async def blocking_handler() -> None:
        await blocker.wait()

    def make_handler(label: str) -> Callable[[], Awaitable[None]]:
        async def handler() -> None:
            execution_order.append(label)

        return handler

    tasks_controller._max_concurrent_tasks = 1
    tasks_controller.run_background_task(name="blocker", handler=blocking_handler)
    tasks_controller.register_scheduled_task(
        task_id="scheduled",
        name="Scheduled",
        handler=make_handler("scheduled"),
        schedule=TaskSchedule.hourly(every=12),
    )
    tasks_controller.run_background_task(name="normal", handler=make_handler("normal"))
    # simulate the schedule timer firing while the queue is busy
    tasks_controller._queue_task(tasks_controller._tasks["scheduled"], reset_logs=True)
    assert tasks_controller.get_task("scheduled").status == TaskStatus.PENDING

    tasks_controller.run_task("scheduled")
    blocker.set()
    await _wait_for_task_status(tasks_controller, "scheduled", TaskStatus.SUCCESS)
    await asyncio.sleep(0.05)

    assert execution_order == ["scheduled", "normal"]


async def test_retry_task_runs_before_other_pending_tasks(
    tasks_controller: TasksController,
) -> None:
    """Retrying a failed task should queue it ahead of pending tasks."""
    execution_order: list[str] = []
    blocker = asyncio.Event()
    attempt = 0

    async def blocking_handler() -> None:
        await blocker.wait()

    async def failing_once_handler() -> None:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            raise RuntimeError("First attempt failed")
        execution_order.append("retry")

    async def normal_handler() -> None:
        execution_order.append("normal")

    tasks_controller._max_concurrent_tasks = 1
    task = tasks_controller.run_background_task(
        name="Retry", handler=failing_once_handler, allow_retry=True
    )
    await _wait_for_task_status(tasks_controller, task.id, TaskStatus.FAILED)

    tasks_controller.run_background_task(name="blocker", handler=blocking_handler)
    tasks_controller.run_background_task(name="normal", handler=normal_handler)
    tasks_controller.retry_task(task.id)
    blocker.set()
    await _wait_for_task_status(tasks_controller, task.id, TaskStatus.SUCCESS)
    await asyncio.sleep(0.05)

    assert execution_order == ["retry", "normal"]


async def test_task_runs_without_the_user_context_of_its_caller(
    tasks_controller: TasksController,
) -> None:
    """A managed task is a server-side job, it never acts as the user that queued it."""
    seen_users: list[User | None] = []

    async def handler() -> None:
        seen_users.append(get_current_user())

    set_current_user(User(user_id="user-123", username="user123", role=UserRole.USER))
    try:
        task = tasks_controller.run_background_task(
            name="Add playlist tracks",
            handler=handler,
            user_id="user-123",
        )
        await _wait_for_task_status(tasks_controller, task.id, TaskStatus.SUCCESS)
    finally:
        set_current_user(None)

    assert seen_users == [None]
    assert tasks_controller.get_task(task.id).user_id == "user-123"


async def test_task_runs_with_low_priority_whatever_its_caller_had(
    tasks_controller: TasksController,
) -> None:
    """A managed task queued during playback makes its requests as background work."""
    seen: list[RequestPriority] = []

    async def handler() -> None:
        seen.append(current_priority())

    with request_priority(RequestPriority.HIGH):
        task = tasks_controller.run_background_task(name="Sync library", handler=handler)
    await _wait_for_task_status(tasks_controller, task.id, TaskStatus.SUCCESS)

    assert seen == [RequestPriority.LOW]


async def test_user_scoped_task_visibility(tasks_controller: TasksController) -> None:
    """Non-admin users should only see and access their own tasks."""

    async def handler() -> None:
        """No-op test handler."""

    user_task = tasks_controller.run_background_task(
        name="Add playlist tracks",
        handler=handler,
        user_id="user-123",
    )
    system_task = tasks_controller.run_background_task(
        name="Database cleanup",
        handler=handler,
    )

    all_tasks = tasks_controller.list_tasks_for_user(None)
    assert {task.id for task in all_tasks} >= {user_task.id}

    set_current_user(
        User(
            user_id="user-123",
            username="user123",
            role=UserRole.USER,
        )
    )
    try:
        visible_tasks = tasks_controller.list_tasks()
        assert [task.id for task in visible_tasks] == [user_task.id]
        assert tasks_controller.get_task(user_task.id).id == user_task.id
        with pytest.raises(InvalidDataError):
            tasks_controller.get_task(system_task.id)
    finally:
        set_current_user(None)


def _register_blocking_task(
    tasks_controller: TasksController,
    task_id: str,
    handler: Callable[[], Awaitable[None]],
) -> None:
    """Register and immediately queue a scheduled task with the given handler."""
    tasks_controller.register_scheduled_task(
        task_id=task_id,
        name="Test sync",
        handler=handler,
        schedule=TaskSchedule.hourly(every=12),
    )
    tasks_controller.run_task(task_id)


async def test_unregister_scheduled_task_and_wait_waits_for_running_task(
    tasks_controller: TasksController,
) -> None:
    """Unregistering with a wait should only return once the cancelled task unwound."""
    started = asyncio.Event()
    cleanup_finished = False

    async def handler() -> None:
        nonlocal cleanup_finished
        started.set()
        try:
            await asyncio.sleep(30)
        finally:
            # cleanup that yields to the event loop, like a sync closing its resources
            await asyncio.sleep(0.05)
            cleanup_finished = True

    _register_blocking_task(tasks_controller, "test_sync_task", handler)
    await asyncio.wait_for(started.wait(), timeout=2)

    assert await tasks_controller.unregister_scheduled_task_and_wait("test_sync_task") is True
    assert cleanup_finished is True
    assert "test_sync_task" not in tasks_controller._tasks


async def test_unregister_scheduled_task_and_wait_gives_up_after_timeout(
    tasks_controller: TasksController,
) -> None:
    """A task that ignores cancellation must not block the caller indefinitely."""
    started = asyncio.Event()
    unwound = asyncio.Event()

    async def handler() -> None:
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            # cleanup that outlives the caller's patience
            await asyncio.sleep(0.3)
            unwound.set()
            raise

    _register_blocking_task(tasks_controller, "test_sync_task", handler)
    await asyncio.wait_for(started.wait(), timeout=2)

    unregistered = await tasks_controller.unregister_scheduled_task_and_wait(
        "test_sync_task", timeout=0.05
    )

    assert unregistered is False
    assert not unwound.is_set()
    # the task still finishes (and cleans itself up) on its own
    await asyncio.wait_for(unwound.wait(), timeout=2)
    await asyncio.sleep(0)
    assert "test_sync_task" not in tasks_controller._tasks


async def test_unregister_scheduled_task_and_wait_from_within_the_task(
    tasks_controller: TasksController,
) -> None:
    """A task that unregisters itself must not wait for itself."""
    unregistered: bool | None = None
    returned = asyncio.Event()

    async def handler() -> None:
        nonlocal unregistered
        # yield once so the managed task is fully registered before it cancels itself
        await asyncio.sleep(0)
        unregistered = await tasks_controller.unregister_scheduled_task_and_wait("test_sync_task")
        returned.set()
        await asyncio.sleep(30)

    _register_blocking_task(tasks_controller, "test_sync_task", handler)

    await asyncio.wait_for(returned.wait(), timeout=2)
    assert unregistered is True


async def test_unschedule_provider_sync_waits_for_running_sync(
    mass_minimal: MusicAssistant,
    tasks_controller: TasksController,
) -> None:
    """Unscheduling a provider sync should wait for an in-flight sync of that provider."""
    music = MusicController(mass_minimal)
    mass_minimal.music = music
    task_id = music._get_sync_task_id("test_provider--instance", MediaType.TRACK)
    started = asyncio.Event()
    cleanup_finished = False

    async def handler() -> None:
        nonlocal cleanup_finished
        started.set()
        try:
            await asyncio.sleep(30)
        finally:
            await asyncio.sleep(0.05)
            cleanup_finished = True

    _register_blocking_task(tasks_controller, task_id, handler)
    await asyncio.wait_for(started.wait(), timeout=2)

    await music.unschedule_provider_sync("test_provider--instance")

    assert cleanup_finished is True
    assert task_id not in tasks_controller._tasks


async def test_scheduled_task_state_is_restored(mass_minimal: MusicAssistant) -> None:
    """Scheduled tasks should restore their edited schedule and persisted runtime state."""
    controller = TasksController(mass_minimal)
    mass_minimal.tasks = controller
    await controller.setup(await mass_minimal.config.get_core_config(controller.domain))

    async def handler() -> None:
        """No-op test handler."""

    task = controller.register_scheduled_task(
        task_id="sync_spotify_artists",
        name="Sync artists for Spotify",
        handler=handler,
        schedule=TaskSchedule.hourly(every=3),
        initial_delay=1800,
    )
    controller.set_task_enabled(task.id, False)
    controller.update_task_schedule(
        task.id,
        TaskSchedule.weekly(days_of_week=[1, 3, 5], hour=7, minute=15),
    )
    task.status = TaskStatus.PARTIAL_SUCCESS
    task.last_run = datetime(2026, 3, 19, 5, 30, tzinfo=UTC)
    task.last_run_user_id = "admin-user"
    task.failure_count = 2
    task.failure_messages[:] = ["Album import failed", "Artwork lookup failed"]
    task.report = "## Sync result\n\nImported 12 artists."
    controller._persist_scheduled_task_state(controller._get_managed_task(task.id))

    persisted_states = mass_minimal.config.get("core/tasks/scheduled_task_states", {})
    assert isinstance(persisted_states, dict)
    assert task.id in persisted_states

    mass_minimal.cancel_timer(TASK_UPDATE_TIMER_ID)
    await controller.close()

    restored = TasksController(mass_minimal)
    mass_minimal.tasks = restored
    await restored.setup(await mass_minimal.config.get_core_config(restored.domain))
    try:
        restored_task = restored.register_scheduled_task(
            task_id="sync_spotify_artists",
            name="Sync artists for Spotify",
            handler=handler,
            schedule=TaskSchedule.hourly(every=6),
            initial_delay=1800,
        )

        assert restored_task.status == TaskStatus.PARTIAL_SUCCESS
        assert restored_task.last_run == datetime(2026, 3, 19, 5, 30, tzinfo=UTC)
        assert restored_task.last_run_user_id == "admin-user"
        assert restored_task.failure_count == 2
        assert restored_task.failure_messages == [
            "Album import failed",
            "Artwork lookup failed",
        ]
        assert restored_task.report == "## Sync result\n\nImported 12 artists."
        assert restored_task.schedule is not None
        assert restored_task.schedule.enabled is False
        assert restored_task.schedule.type == TaskScheduleType.WEEKLY
        assert restored_task.schedule.days_of_week == [1, 3, 5]
        assert restored_task.schedule.hour == 7
        assert restored_task.schedule.minute == 15
        assert restored_task.next_run is None
    finally:
        mass_minimal.cancel_timer(TASK_UPDATE_TIMER_ID)
        await restored.close()


async def test_add_playlist_tracks_creates_and_runs_background_task(
    mass_minimal: MusicAssistant,
    tasks_controller: TasksController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Playlist controller should return and execute a managed background task."""
    playlist_controller = PlaylistController(mass_minimal)
    handler_called = asyncio.Event()

    async def fake_get_library_item(_db_playlist_id: int) -> SimpleNamespace:
        mapping = SimpleNamespace(provider_domain="builtin", provider_instance="builtin")
        return SimpleNamespace(name="Test playlist", access=None, provider_mappings=[mapping])

    async def fake_handle_add_playlist_tracks(
        db_playlist_id: str | int,
        uris: list[str],
        user_id: str | None,
        parent_uri: str | None,
        known_items: object,
    ) -> None:
        assert db_playlist_id == "42"
        assert uris == ["spotify://track/1", "spotify://track/2"]
        assert user_id == "user-123"
        assert parent_uri == "spotify://playlist/3"
        assert known_items is None
        handler_called.set()

    monkeypatch.setattr(playlist_controller, "get_library_item", fake_get_library_item)
    monkeypatch.setattr(
        playlist_controller,
        "_handle_add_playlist_tracks",
        fake_handle_add_playlist_tracks,
    )
    monkeypatch.setattr(
        playlists_module,
        "get_current_user",
        lambda: SimpleNamespace(user_id="user-123"),
    )

    task = await playlist_controller.add_playlist_tracks(
        "42",
        ["spotify://track/1", "spotify://track/2"],
        "spotify://playlist/3",
    )

    await handler_called.wait()
    await _wait_for_task_status(tasks_controller, task.id, TaskStatus.SUCCESS)

    task = tasks_controller.get_task(task.id)
    assert task.translation_key == "background_task.add_playlist_tracks"
    assert task.translation_args == ["Test playlist"]
    assert task.user_id == "user-123"
    assert task.last_run_user_id == "user-123"
    assert task.metadata == {
        "task_domain": "playlist_add_tracks",
        "playlist_id": "42",
        "playlist_name": "Test playlist",
        "item_count": 2,
    }


class DummyMusicProvider(MusicProvider):
    """Minimal music provider used for scheduling tests."""

    async def sync_library(self, media_type: MediaType) -> None:
        """No-op sync implementation for tests."""


async def test_schedule_provider_sync_registers_scheduled_background_tasks(
    mass_minimal: MusicAssistant,
    tasks_controller: TasksController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Music controller should register scheduled sync tasks for supported media types."""
    monkeypatch.setattr(
        mass_minimal.config,
        "get_provider_config_value",
        AsyncMock(return_value=True),
    )

    music = MusicController(mass_minimal)
    mass_minimal.music = music

    provider_config = ProviderConfig(
        values={},
        type=ProviderType.MUSIC,
        domain="test_provider",
        instance_id="test_provider--instance",
        name="Spotify",
    )
    monkeypatch.setattr(provider_config, "get_value", lambda *_args, **_kwargs: "GLOBAL")

    provider = DummyMusicProvider(
        mass_minimal,
        manifest=ProviderManifest(
            type=ProviderType.MUSIC,
            domain="test_provider",
            name="Test provider",
            description="Test provider",
            codeowners=["@music-assistant"],
        ),
        config=provider_config,
        supported_features={
            ProviderFeature.LIBRARY_ARTISTS,
            ProviderFeature.LIBRARY_ALBUMS,
        },
    )
    provider.available = True
    mass_minimal._providers[provider.instance_id] = provider

    await music.schedule_provider_sync(provider.instance_id)

    artists_task = tasks_controller.get_task(music._get_sync_task_id(provider, MediaType.ARTIST))
    albums_task = tasks_controller.get_task(music._get_sync_task_id(provider, MediaType.ALBUM))

    assert artists_task.status == TaskStatus.IDLE
    assert artists_task.translation_key == "background_task.sync_provider_artists"
    assert artists_task.translation_args == ["Spotify"]
    assert artists_task.metadata == {
        "task_domain": "music_sync",
        "provider_domain": "test_provider",
        "provider_instance": "test_provider--instance",
        "provider_name": "Spotify",
        "media_type": "artist",
    }
    assert artists_task.schedule == TaskSchedule.hourly(every=24)
    assert artists_task.next_run is not None
    assert artists_task.allow_retry is True

    assert albums_task.translation_key == "background_task.sync_provider_albums"
    assert albums_task.metadata["media_type"] == "album"
    assert albums_task.schedule == TaskSchedule.hourly(every=24)

    with pytest.raises(InvalidDataError):
        tasks_controller.get_task(music._get_sync_task_id(provider, MediaType.TRACK))


async def test_on_provider_unload_keeps_persisted_sync_state(
    mass_minimal: MusicAssistant,
    tasks_controller: TasksController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whether persisted sync state survives is decided by unload_provider, not by the hook."""
    music = MusicController(mass_minimal)
    mass_minimal.music = music

    provider_config = ProviderConfig(
        values={},
        type=ProviderType.MUSIC,
        domain="test_provider",
        instance_id="test_provider--instance",
        name="Test provider",
    )
    monkeypatch.setattr(provider_config, "get_value", lambda *_args, **_kwargs: "GLOBAL")
    provider = DummyMusicProvider(
        mass_minimal,
        manifest=ProviderManifest(
            type=ProviderType.MUSIC,
            domain="test_provider",
            name="Test provider",
            description="Test provider",
            codeowners=["@music-assistant"],
        ),
        config=provider_config,
    )

    async def handler() -> None:
        """No-op sync handler for a task that is never run."""

    task_id = music._get_sync_task_id(provider, MediaType.TRACK)
    tasks_controller.register_scheduled_task(
        task_id=task_id,
        name="Sync tracks",
        handler=handler,
        schedule=TaskSchedule.hourly(every=12),
    )
    assert task_id in tasks_controller._get_persisted_task_states()

    await music.on_provider_unload(provider)

    assert task_id in tasks_controller._get_persisted_task_states()


async def test_core_maintenance_tasks_register_nightly_schedules(
    mass_minimal: MusicAssistant,
    tasks_controller: TasksController,
) -> None:
    """Core maintenance controllers should register their recurring background tasks."""
    maintenance_hour, maintenance_minute = local_clock_time_to_utc(4, 0)
    cleanup_hour, cleanup_minute = local_clock_time_to_utc(5, 0)
    maintenance_schedule = TaskSchedule.daily(hour=maintenance_hour, minute=maintenance_minute)
    cleanup_schedule = TaskSchedule.daily(hour=cleanup_hour, minute=cleanup_minute)
    cache = CacheController(mass_minimal)
    mass_minimal.cache = cache
    cache._register_cleanup_task()

    music = MusicController(mass_minimal)
    mass_minimal.music = music
    db_cleanup_task = music._register_database_cleanup_task()
    provider_mapping_task = music._register_provider_mapping_correction_task()
    genre_scan_task = music.genres.register_scheduled_scan_task()

    metadata = MetaDataController(mass_minimal)
    mass_minimal.metadata = metadata
    metadata._register_maintenance_tasks()

    cache_task = tasks_controller.get_task("cache_database_cleanup")
    artist_scan_task = tasks_controller.get_task(MISSING_METADATA_SCAN_TASK_ID)
    playlist_scan_task = tasks_controller.get_task(PLAYLIST_METADATA_SCAN_TASK_ID)
    thumb_cleanup_task = tasks_controller.get_task(THUMB_CACHE_CLEANUP_TASK_ID)

    assert cache_task.translation_key == "background_task.cache_database_cleanup"
    assert cache_task.translation_owner == "core.cache"
    assert cache_task.schedule == maintenance_schedule
    assert cache_task.metadata == {"task_domain": "cache_database_cleanup"}

    assert db_cleanup_task.schedule == cleanup_schedule
    assert provider_mapping_task.translation_key == "background_task.correct_provider_mappings"
    assert provider_mapping_task.translation_owner == "core.music"
    assert provider_mapping_task.schedule == TaskSchedule.daily(
        every=30,
        hour=maintenance_hour,
        minute=maintenance_minute,
    )
    assert provider_mapping_task.metadata == {"task_domain": "music_provider_mapping_correction"}
    assert genre_scan_task.schedule == maintenance_schedule

    assert artist_scan_task.translation_key == "background_task.scan_missing_metadata"
    assert artist_scan_task.translation_owner == "core.metadata"
    assert artist_scan_task.metadata == {"task_domain": "metadata_missing_artist_metadata_scan"}

    assert playlist_scan_task.translation_key == "background_task.refresh_playlist_metadata"
    assert playlist_scan_task.translation_owner == "core.metadata"
    assert playlist_scan_task.metadata == {"task_domain": "metadata_playlist_metadata_scan"}

    # Metadata maintenance tasks pick a random time spread across the full day
    # to avoid spiking the shared MusicBrainz mirror, but share one time per instance.
    assert playlist_scan_task.schedule is not None
    assert playlist_scan_task.schedule.type == TaskScheduleType.DAILY
    assert playlist_scan_task.schedule.hour is not None
    assert playlist_scan_task.schedule.minute is not None
    assert 0 <= playlist_scan_task.schedule.hour <= 23
    assert 0 <= playlist_scan_task.schedule.minute <= 59
    assert thumb_cleanup_task.schedule == playlist_scan_task.schedule
    assert artist_scan_task.schedule == TaskSchedule.hourly()


async def test_missing_metadata_scan_first_run_is_spread_over_an_hour(
    mass_minimal: MusicAssistant,
    tasks_controller: TasksController,
) -> None:
    """A new install runs the hourly missing metadata scan at a random moment of its first hour."""
    assert mass_minimal.config._data[CONF_MISSING_METADATA_SCAN_HOURLY_MIGRATED] is True
    metadata = MetaDataController(mass_minimal)
    mass_minimal.metadata = metadata
    with patch(
        "music_assistant.controllers.metadata.controller.random.uniform", return_value=1234.5
    ) as uniform:
        metadata._register_maintenance_tasks()

    uniform.assert_called_once_with(0, 3600)
    scan = tasks_controller._get_managed_task(MISSING_METADATA_SCAN_TASK_ID)
    assert scan.task_info.schedule == TaskSchedule.hourly()
    assert scan.timer_delay == 1234.5


async def test_missing_metadata_scan_moves_an_existing_daily_schedule_to_hourly(
    mass_minimal: MusicAssistant,
    tasks_controller: TasksController,
) -> None:
    """An install that ran the scan daily runs it hourly after its settings are migrated."""
    last_run = datetime.now(UTC) - timedelta(minutes=20)
    tasks_controller._set_persisted_task_states(
        {
            MISSING_METADATA_SCAN_TASK_ID: {
                "status": "success",
                "last_run": last_run.isoformat(),
                "schedule": {
                    "type": "daily",
                    "enabled": True,
                    "every": 1,
                    "hour": 3,
                    "minute": 12,
                },
                "schedule_enabled": True,
            }
        }
    )
    mass_minimal.config._data.pop(CONF_MISSING_METADATA_SCAN_HOURLY_MIGRATED)
    assert await migrate(mass_minimal.config._data) is True

    metadata = MetaDataController(mass_minimal)
    mass_minimal.metadata = metadata
    metadata._register_maintenance_tasks()

    scan = tasks_controller.get_task(MISSING_METADATA_SCAN_TASK_ID)
    assert scan.schedule == TaskSchedule.hourly()
    assert scan.status == TaskStatus.SUCCESS
    assert scan.last_run == last_run
    # a run within the last hour still counts: the next one follows an hour after it
    assert scan.next_run == last_run + timedelta(hours=1)
    stored = tasks_controller._get_persisted_task_states()[MISSING_METADATA_SCAN_TASK_ID]
    assert stored["schedule"] == {"type": "hourly", "enabled": True, "every": 1}


async def test_missing_metadata_scan_keeps_a_paused_or_later_picked_daily_schedule(
    mass_minimal: MusicAssistant,
    tasks_controller: TasksController,
) -> None:
    """A paused scan stays paused, and a daily schedule picked after the move stays daily."""
    daily = {"type": "daily", "enabled": True, "every": 1, "hour": 3, "minute": 12}
    paused = {**daily, "enabled": False}
    tasks_controller._set_persisted_task_states(
        {MISSING_METADATA_SCAN_TASK_ID: {"schedule": paused, "schedule_enabled": False}}
    )
    mass_minimal.config._data.pop(CONF_MISSING_METADATA_SCAN_HOURLY_MIGRATED)
    await migrate(mass_minimal.config._data)

    metadata = MetaDataController(mass_minimal)
    mass_minimal.metadata = metadata
    metadata._register_maintenance_tasks()

    scan = tasks_controller.get_task(MISSING_METADATA_SCAN_TASK_ID)
    assert scan.schedule == TaskSchedule(type=TaskScheduleType.HOURLY, enabled=False, every=1)
    assert scan.next_run is None

    # the user picks a daily schedule again; a later migration and registration keep it
    tasks_controller.update_task_schedule(scan.id, TaskSchedule.daily(hour=3, minute=12))
    assert await migrate(mass_minimal.config._data) is False
    metadata._register_maintenance_tasks()
    assert tasks_controller.get_task(MISSING_METADATA_SCAN_TASK_ID).schedule == TaskSchedule(
        type=TaskScheduleType.DAILY, enabled=False, every=1, hour=3, minute=12
    )


async def test_musicbrainz_link_task_registers_hourly(
    mass_minimal: MusicAssistant,
    tasks_controller: TasksController,
) -> None:
    """The MusicBrainz link run is bounded and paced, so it runs hourly."""
    metadata = MetaDataController(mass_minimal)
    mass_minimal.metadata = metadata
    metadata._register_maintenance_tasks()

    musicbrainz_link_task = tasks_controller.get_task(MUSICBRAINZ_LINK_TASK_ID)

    assert musicbrainz_link_task.translation_key == "background_task.link_library_to_musicbrainz"
    assert musicbrainz_link_task.translation_owner == "core.metadata"
    assert musicbrainz_link_task.metadata == {"task_domain": "metadata_musicbrainz_link"}
    assert musicbrainz_link_task.schedule == TaskSchedule.hourly()
    assert musicbrainz_link_task.allow_retry


async def test_music_sync_completion_queues_database_cleanup_background_task(
    mass_minimal: MusicAssistant,
    tasks_controller: TasksController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completed sync task should queue database cleanup as a managed task."""
    cleanup_hour, cleanup_minute = local_clock_time_to_utc(5, 0)
    cleanup_schedule = TaskSchedule.daily(hour=cleanup_hour, minute=cleanup_minute)
    music = MusicController(mass_minimal)
    mass_minimal.music = music
    cleanup_started = asyncio.Event()

    async def fake_cleanup_database() -> None:
        cleanup_started.set()

    monkeypatch.setattr(music, "_cleanup_database", fake_cleanup_database)
    provider_config = ProviderConfig(
        values={},
        type=ProviderType.MUSIC,
        domain="test_provider",
        instance_id="test_provider--instance",
        name="Spotify",
    )
    monkeypatch.setattr(provider_config, "get_value", lambda *_args, **_kwargs: "GLOBAL")
    provider = DummyMusicProvider(
        mass_minimal,
        manifest=ProviderManifest(
            type=ProviderType.MUSIC,
            domain="test_provider",
            name="Test provider",
            description="Test provider",
            codeowners=["@music-assistant"],
        ),
        config=provider_config,
        supported_features={ProviderFeature.LIBRARY_ARTISTS},
    )

    sync_task = tasks_controller.run_background_task(
        task_id=music._get_sync_task_id(provider, MediaType.ARTIST),
        name=music._get_sync_task_name(provider, MediaType.ARTIST),
        handler=music._create_provider_sync_handler(provider, MediaType.ARTIST),
        metadata=music._get_sync_task_metadata(provider, MediaType.ARTIST),
    )

    await _wait_for_task_status(tasks_controller, sync_task.id, TaskStatus.SUCCESS)
    await cleanup_started.wait()
    await _wait_for_task_status(tasks_controller, "music_database_cleanup", TaskStatus.SUCCESS)

    task = tasks_controller.get_task("music_database_cleanup")
    assert task.translation_key == "background_task.database_cleanup"
    assert task.schedule == cleanup_schedule
    assert task.metadata == {
        "task_domain": "music_database_cleanup",
    }


async def test_genre_scan_queues_managed_background_task(
    mass_minimal: MusicAssistant,
    tasks_controller: TasksController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Manual genre scans should run as managed background tasks."""
    maintenance_hour, maintenance_minute = local_clock_time_to_utc(4, 0)
    maintenance_schedule = TaskSchedule.daily(hour=maintenance_hour, minute=maintenance_minute)
    genre_controller = GenreController(mass_minimal)
    mass_minimal.music = cast("Any", SimpleNamespace(active_sync_tasks=[], domain="music"))
    monkeypatch.setattr(genre_controller, "_bulk_scan_unmapped_genres", AsyncMock(return_value=3))

    result = await genre_controller.scan_mappings()

    assert result["status"] == "triggered"
    await _wait_for_task_status(tasks_controller, "genre_mapping_scan", TaskStatus.SUCCESS)

    task = tasks_controller.get_task("genre_mapping_scan")
    assert task.translation_key == "background_task.scan_genre_mappings"
    assert task.schedule == maintenance_schedule
    assert task.metadata == {
        "task_domain": "genre_mapping_scan",
    }
    status = await genre_controller.get_scanner_status()
    assert status["running"] is False
    assert status["last_scan_mapped"] == 3


async def test_schedule_update_metadata_uses_managed_background_task(
    mass_minimal: MusicAssistant,
    tasks_controller: TasksController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scheduled metadata lookups should run through the tasks controller."""
    metadata = MetaDataController(mass_minimal)
    mass_minimal.metadata = metadata
    lookup_started = asyncio.Event()
    release_lookup = asyncio.Event()
    resolved_item = SimpleNamespace(
        name="Test Artist",
        media_type=MediaType.ARTIST,
        provider="library",
        uri="artist://library/123",
        metadata=SimpleNamespace(last_refresh=0),
        provider_mappings=[SimpleNamespace(in_library=True)],
    )

    async def fake_update_metadata(item: object, force_refresh: bool = False) -> object:
        assert item == resolved_item.uri
        assert force_refresh is False
        lookup_started.set()
        await release_lookup.wait()
        return item

    monkeypatch.setattr(metadata, "update_metadata", fake_update_metadata)
    metadata.schedule_update_metadata(cast("Any", resolved_item))

    task_id = metadata._get_metadata_lookup_task_id(resolved_item.uri)
    await lookup_started.wait()

    task = tasks_controller.get_task(task_id)
    assert task.translation_key == "background_task.update_metadata"
    assert task.translation_owner == "core.metadata"
    assert task.metadata == {
        "task_domain": "metadata_lookup",
        "item_uri": resolved_item.uri,
    }

    release_lookup.set()
    deadline = asyncio.get_running_loop().time() + 2.0
    while asyncio.get_running_loop().time() < deadline:
        if tasks_controller.get_task(task_id).status == TaskStatus.SUCCESS:
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("Metadata lookup task did not finish successfully")


async def test_schedule_update_metadata_goes_ahead_of_pending_work(
    mass_minimal: MusicAssistant,
    tasks_controller: TasksController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The metadata update of an opened item runs before background work queued earlier."""
    metadata = MetaDataController(mass_minimal)
    mass_minimal.metadata = metadata
    execution_order: list[str] = []
    blocker = asyncio.Event()

    async def blocking_handler() -> None:
        await blocker.wait()

    async def sync_handler() -> None:
        execution_order.append("sync")

    async def fake_update_metadata(item: object) -> object:
        execution_order.append("metadata")
        return item

    monkeypatch.setattr(metadata, "update_metadata", fake_update_metadata)
    tasks_controller._max_concurrent_tasks = 1
    tasks_controller.run_background_task(name="blocker", handler=blocking_handler)
    tasks_controller.run_background_task(name="sync", handler=sync_handler)
    metadata.schedule_update_metadata(
        cast(
            "Any",
            SimpleNamespace(
                name="Test Artist",
                media_type=MediaType.ARTIST,
                provider="library",
                uri="artist://library/123",
                metadata=SimpleNamespace(last_refresh=0),
                provider_mappings=[SimpleNamespace(in_library=True)],
            ),
        )
    )

    blocker.set()
    await asyncio.sleep(0.1)

    assert execution_order == ["metadata", "sync"]
