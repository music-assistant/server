"""Tests for the move of stored library sync schedules when a marked provider loads."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import timedelta
from typing import Any

import pytest
from music_assistant_models.background_task import TaskSchedule
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import ProviderType
from music_assistant_models.provider import ProviderManifest

from music_assistant.constants import CONF_LIBRARY_SYNC_SCHEDULE_PENDING
from music_assistant.controllers.music import MusicController
from music_assistant.controllers.music.constants import INITIAL_SYNC_DELAY
from music_assistant.controllers.tasks import TasksController
from music_assistant.controllers.tasks.constants import TASK_STATE_CONFIG_KEY, TASK_UPDATE_TIMER_ID
from music_assistant.helpers.datetime import utc
from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import MusicProvider

INSTANCE_ID = "test_provider--instance"
TRACKS_TASK_ID = f"music_sync_{INSTANCE_ID}_track"
ALBUMS_TASK_ID = f"music_sync_{INSTANCE_ID}_album"
PENDING_KEY = f"providers/{INSTANCE_ID}/values/{CONF_LIBRARY_SYNC_SCHEDULE_PENDING}"
TASK_STATES_KEY = f"core/tasks/{TASK_STATE_CONFIG_KEY}"


class _StreamingProvider(MusicProvider):
    """Streaming provider with the default sync schedule."""


class _LocalProvider(MusicProvider):
    """Provider of a local library with the default sync schedule."""

    @property
    def is_streaming_provider(self) -> bool:
        """Return False for this local provider."""
        return False


@pytest.fixture
def switched_off() -> set[str]:
    """Return the media types whose library sync setting is off."""
    return set()


@pytest.fixture
async def mass(
    mass_minimal: MusicAssistant, monkeypatch: pytest.MonkeyPatch, switched_off: set[str]
) -> AsyncGenerator[MusicAssistant]:
    """Return a minimal mass with the tasks and music controllers, syncing tracks and albums."""
    mass_minimal.tasks = TasksController(mass_minimal)
    await mass_minimal.tasks.setup(await mass_minimal.config.get_core_config("tasks"))
    mass_minimal.tasks.initialized.set()
    mass_minimal.music = MusicController(mass_minimal)
    monkeypatch.setattr(
        mass_minimal.music,
        "library_supported",
        lambda _prov, media_type: media_type in ("track", "album"),
    )

    async def _get_provider_config_value(_instance_id: str, key: str) -> bool:
        return key.removeprefix("library_sync_").removesuffix("s") not in switched_off

    monkeypatch.setattr(
        mass_minimal.config, "get_provider_config_value", _get_provider_config_value
    )
    try:
        yield mass_minimal
    finally:
        mass_minimal.cancel_timer(TASK_UPDATE_TIMER_ID)
        await mass_minimal.tasks.close()


def _add_provider(
    mass: MusicAssistant,
    provider_cls: type[MusicProvider],
    task_states: Any,
    pending: bool = True,
) -> None:
    """Register a loaded provider with the given stored task states."""
    provider = provider_cls(
        mass,
        manifest=ProviderManifest(
            type=ProviderType.MUSIC,
            domain="test_provider",
            name="Test provider",
            description="Test provider",
            codeowners=["@music-assistant"],
        ),
        config=ProviderConfig(
            values={},
            type=ProviderType.MUSIC,
            domain="test_provider",
            instance_id=INSTANCE_ID,
            name="Test provider",
        ),
    )
    provider.available = True
    mass._providers[INSTANCE_ID] = provider
    mass.config.ensure_core_config_base("tasks")
    mass.config.set(TASK_STATES_KEY, task_states)
    if pending:
        mass.config.set(PENDING_KEY, True)


def _hourly(every: int, enabled: bool = True) -> dict[str, Any]:
    return {"type": "hourly", "enabled": enabled, "every": every}


def _state(schedule: dict[str, Any]) -> dict[str, Any]:
    return {"status": "idle", "schedule": schedule}


def _stored_schedule(mass: MusicAssistant, task_id: str) -> Any:
    return mass.config.get(TASK_STATES_KEY)[task_id]["schedule"]


@pytest.mark.parametrize(
    ("provider_cls", "stored", "pending", "expected"),
    [
        (_StreamingProvider, _hourly(12), True, _hourly(24)),
        (_StreamingProvider, _hourly(12, enabled=False), True, _hourly(24, enabled=False)),
        (_LocalProvider, _hourly(12), True, _hourly(12)),
        (_StreamingProvider, _hourly(6), True, _hourly(6)),
        (
            _StreamingProvider,
            {"type": "daily", "enabled": True, "every": 12, "hour": 3, "minute": 0},
            True,
            {"type": "daily", "enabled": True, "every": 12, "hour": 3, "minute": 0},
        ),
        (_StreamingProvider, _hourly(12), False, _hourly(12)),
    ],
    ids=[
        "streaming-12h-moves",
        "streaming-12h-paused-moves-and-stays-paused",
        "local-12h-kept",
        "streaming-6h-kept",
        "streaming-daily-kept",
        "unmarked-kept",
    ],
)
async def test_load_moves_only_a_marked_streaming_provider_off_the_former_default(
    mass: MusicAssistant,
    provider_cls: type[MusicProvider],
    stored: dict[str, Any],
    pending: bool,
    expected: dict[str, Any],
) -> None:
    """A marked streaming provider on hourly/12 moves to 24; anything else keeps its schedule."""
    _add_provider(mass, provider_cls, {TRACKS_TASK_ID: _state(stored)}, pending)

    await mass.music.schedule_provider_sync(INSTANCE_ID)

    assert _stored_schedule(mass, TRACKS_TASK_ID) == expected
    assert mass.config.get(PENDING_KEY) is None


async def test_a_schedule_picked_after_the_move_is_kept_on_the_next_load(
    mass: MusicAssistant,
) -> None:
    """The move happens once, so a user setting the sync back to 12 hours keeps it."""
    _add_provider(mass, _StreamingProvider, {TRACKS_TASK_ID: _state(_hourly(12))})
    await mass.music.schedule_provider_sync(INSTANCE_ID)
    assert mass.tasks.get_task(TRACKS_TASK_ID).schedule == TaskSchedule.hourly(every=24)

    mass.tasks.update_task_schedule(TRACKS_TASK_ID, TaskSchedule.hourly(every=12))
    await mass.music.schedule_provider_sync(INSTANCE_ID)

    assert mass.tasks.get_task(TRACKS_TASK_ID).schedule == TaskSchedule.hourly(every=12)
    assert _stored_schedule(mass, TRACKS_TASK_ID) == _hourly(12)


async def test_the_schedule_of_a_media_type_whose_sync_is_off_moves_too(
    mass: MusicAssistant, switched_off: set[str]
) -> None:
    """A media type switched on after the move starts on 24 hours."""
    switched_off.add("album")
    _add_provider(
        mass,
        _StreamingProvider,
        {TRACKS_TASK_ID: _state(_hourly(12)), ALBUMS_TASK_ID: _state(_hourly(12))},
    )
    await mass.music.schedule_provider_sync(INSTANCE_ID)
    assert _stored_schedule(mass, ALBUMS_TASK_ID) == _hourly(24)

    switched_off.clear()
    await mass.music.schedule_provider_sync(INSTANCE_ID)

    assert mass.tasks.get_task(ALBUMS_TASK_ID).schedule == TaskSchedule.hourly(every=24)


async def test_an_overdue_task_still_runs_after_the_initial_delay(mass: MusicAssistant) -> None:
    """A task that last ran days ago runs right after the load, not a day later."""
    last_run = utc() - timedelta(days=3)
    _add_provider(
        mass,
        _StreamingProvider,
        {TRACKS_TASK_ID: {**_state(_hourly(12)), "last_run": last_run.isoformat()}},
    )

    await mass.music.schedule_provider_sync(INSTANCE_ID)

    task = mass.tasks.get_task(TRACKS_TASK_ID)
    assert task.schedule == TaskSchedule.hourly(every=24)
    assert task.last_run == last_run
    assert task.next_run is not None
    assert task.next_run <= utc() + timedelta(seconds=INITIAL_SYNC_DELAY)


@pytest.mark.parametrize(
    "task_states",
    [None, "broken", {TRACKS_TASK_ID: "broken"}, {TRACKS_TASK_ID: {"schedule": "broken"}}],
    ids=["missing", "states-not-a-dict", "state-not-a-dict", "schedule-not-a-dict"],
)
async def test_stored_data_of_a_wrong_shape_is_skipped(
    mass: MusicAssistant, task_states: Any
) -> None:
    """The load goes on with the default schedule and the marker is cleared."""
    _add_provider(mass, _StreamingProvider, task_states)

    await mass.music.schedule_provider_sync(INSTANCE_ID)

    assert mass.tasks.get_task(TRACKS_TASK_ID).schedule == TaskSchedule.hourly(every=24)
    assert mass.config.get(PENDING_KEY) is None
