"""Tests for the move of stored library sync schedules when a marked provider loads."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from music_assistant_models.background_task import TaskSchedule
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import ProviderType
from music_assistant_models.provider import ProviderManifest

from music_assistant.constants import CONF_LIBRARY_SYNC_SCHEDULE_PENDING
from music_assistant.controllers.music import MusicController
from music_assistant.controllers.tasks import TasksController
from music_assistant.controllers.tasks.constants import TASK_STATE_CONFIG_KEY, TASK_UPDATE_TIMER_ID
from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import MusicProvider

INSTANCE_ID = "test_provider--instance"
TASK_ID = f"music_sync_{INSTANCE_ID}_track"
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
async def mass(
    mass_minimal: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[MusicAssistant]:
    """Return a minimal mass with the tasks and music controllers, syncing tracks only."""
    mass_minimal.tasks = TasksController(mass_minimal)
    await mass_minimal.tasks.setup(await mass_minimal.config.get_core_config("tasks"))
    mass_minimal.tasks.initialized.set()
    mass_minimal.music = MusicController(mass_minimal)
    monkeypatch.setattr(
        mass_minimal.music, "library_supported", lambda _prov, media_type: media_type == "track"
    )
    monkeypatch.setattr(
        mass_minimal.config, "get_provider_config_value", AsyncMock(return_value=True)
    )
    try:
        yield mass_minimal
    finally:
        mass_minimal.cancel_timer(TASK_UPDATE_TIMER_ID)
        await mass_minimal.tasks.close()


def _add_provider(
    mass: MusicAssistant,
    provider_cls: type[MusicProvider],
    stored_schedule: dict[str, Any],
    pending: bool,
) -> None:
    """Register a loaded provider whose track sync task has the given stored schedule."""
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
    mass.config.set(TASK_STATES_KEY, {TASK_ID: {"status": "idle", "schedule": stored_schedule}})
    if pending:
        mass.config.set(PENDING_KEY, True)


def _hourly(every: int, enabled: bool = True) -> dict[str, Any]:
    return {"type": "hourly", "enabled": enabled, "every": every}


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
    _add_provider(mass, provider_cls, stored, pending)

    await mass.music.schedule_provider_sync(INSTANCE_ID)

    assert mass.config.get(TASK_STATES_KEY)[TASK_ID]["schedule"] == expected
    assert mass.config.get(PENDING_KEY) is None


async def test_a_schedule_picked_after_the_move_is_kept_on_the_next_load(
    mass: MusicAssistant,
) -> None:
    """The move happens once, so a user setting the sync back to 12 hours keeps it."""
    _add_provider(mass, _StreamingProvider, _hourly(12), pending=True)
    await mass.music.schedule_provider_sync(INSTANCE_ID)
    assert mass.tasks.get_task(TASK_ID).schedule == TaskSchedule.hourly(every=24)

    mass.tasks.update_task_schedule(TASK_ID, TaskSchedule.hourly(every=12))
    await mass.music.schedule_provider_sync(INSTANCE_ID)

    assert mass.tasks.get_task(TASK_ID).schedule == TaskSchedule.hourly(every=12)
    assert mass.config.get(TASK_STATES_KEY)[TASK_ID]["schedule"] == _hourly(12)
