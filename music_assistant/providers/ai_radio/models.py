"""Data models for AI Radio."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from .constants import RENDER_COOLDOWN_SECONDS, RENDER_FAILURES_BEFORE_COOLDOWN


@dataclass(slots=True)
class RenderHealth:
    """Consecutive render failures of one queue DJ and the cool-down they trigger."""

    failures: int = 0
    # loop time the cool-down ends; None while the DJ renders freely
    cooldown_until: float | None = None

    def cooling_down(self, now: float) -> bool:
        """Return whether the DJ must not render at the given loop time."""
        return self.cooldown_until is not None and now < self.cooldown_until

    def record_failure(self, now: float) -> bool:
        """Count a failed render and return whether that starts the cool-down."""
        self.failures += 1
        # a render that was already in flight when the pause started fails late: that
        # neither extends the pause nor announces it again
        if self.failures < RENDER_FAILURES_BEFORE_COOLDOWN or self.cooling_down(now):
            return False
        self.cooldown_until = now + RENDER_COOLDOWN_SECONDS
        return True

    def record_success(self, now: float) -> None:
        """Clear the failure count after a render that succeeded outside the cool-down."""
        # a render that was already in flight when the pause started proves nothing about
        # the engine now, so the pause runs its course and the first render after it decides
        if self.cooling_down(now):
            return
        self.failures = 0
        self.cooldown_until = None


@dataclass(slots=True)
class Slot:
    """Insertion slot between source tracks."""

    when: str
    at_index: int
    prev_index: int | None
    next_index: int | None
    very_next_index: int | None
    minute_mark: float


@dataclass(slots=True)
class PlannedSection:
    """A section that should be generated for a run."""

    order: int
    clip_id: str
    section_id: str
    section_name: str
    when: str
    insert_at_index: int
    prompt: str
    max_chars: int
    web_search_mode: str
    # when true, a failed weather fetch skips the clip instead of airing it without a forecast
    weather_required: bool = False
    # when true, the section's break may be split so its tail plays over the next record's intro
    allow_post: bool = False
    # the sections this plan airs: one id, or every id a merged meta section combines
    section_ids: list[str] = field(default_factory=list)


@dataclass(slots=True)
class DJQueueState:
    """State container for one sticky queue DJ."""

    queue_id: str
    host_id: str
    dj_session_id: str
    # the player the apps last showed this DJ on (they read the status by player)
    player_id: str = ""
    # non-empty when this DJ was auto-armed by playing a show's radio item, empty for a
    # manual pick (which is never auto-detached)
    station_id: str = ""
    show_last_track_id: str = ""
    history_restored: bool = False
    clip_counter: int = 0
    # queue_item_id of the DJ clip whose current play got its aired stamp, empty between clips
    airing_clip_id: str = ""
    # wall-clock times of the last hour at which each section aired on this queue; unlike the
    # stamps on the queue items these outlive a queue clear or replace
    aired_sections: dict[str, list[float]] = field(default_factory=dict)
    # a freshly armed state may only plan once the previous host's clips are cleared
    ready: bool = False
    replan_pending: bool = False
    render_health: RenderHealth = field(default_factory=RenderHealth, repr=False, compare=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)
    task: asyncio.Task[Any] | None = field(default=None, repr=False, compare=False)
