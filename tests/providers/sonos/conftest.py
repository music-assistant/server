"""Fixtures for the Sonos provider tests."""

import asyncio
import itertools
import threading
from collections.abc import AsyncGenerator
from unittest.mock import patch

import pytest
from music_assistant_models.enums import CoreState

from music_assistant.mass import MusicAssistant
from tests.common import virtual_loop_clock


@pytest.fixture
async def timer_mass() -> AsyncGenerator[MusicAssistant]:
    """Create a bare MusicAssistant exposing the real task/timer machinery."""
    mass = object.__new__(MusicAssistant)
    mass.loop = asyncio.get_running_loop()
    mass.loop_thread_id = threading.get_ident()
    mass._tracked_timers = {}
    mass._tracked_tasks = {}
    mass._state = CoreState.RUNNING
    yield mass
    for handle in mass._tracked_timers.values():
        handle.cancel()
    for task in mass._tracked_tasks.values():
        task.cancel()


@pytest.fixture
async def virtual_clock() -> AsyncGenerator[None]:
    """
    Run a test on time that moves only when the event loop has nothing to do.

    The timers of the loop and every read of time.time and time.monotonic follow it, so a
    test does not depend on how fast or busy the machine is.
    """
    loop = asyncio.get_running_loop()
    reads = itertools.count()
    with (
        virtual_loop_clock(),
        patch("time.monotonic", lambda: loop.time()),
        # a later read of the time of day gives a later time, as on a real clock
        patch("time.time", lambda: loop.time() + next(reads) / 1_000_000),
    ):
        yield
