"""Shared fixtures for the controller tests."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

import music_assistant.controllers.streams.audio as audio_mod
from music_assistant.controllers.storage.backends import mountinfo
from music_assistant.helpers.provider_access import PlaybackSources
from tests.common import virtual_loop_clock
from tests.controllers.streams.stream_slot_rig import SingleStreamProvider, SlotRig

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


@pytest.fixture
def discoverable_tmp_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Let storage discovery find a mount in the temporary folder of a test.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    # the temporary folder of the tests may lie below a system path, which discovery leaves out
    monkeypatch.setattr(mountinfo, "SYSTEM_PATHS", ())


@pytest.fixture
async def virtual_clock() -> AsyncGenerator[None]:
    """
    Run the test on a clock that moves only while the event loop has nothing to do.

    A wait then ends only once the test itself waits, however busy the machine is.
    """
    with virtual_loop_clock():
        yield


@pytest.fixture
async def rig(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: None,  # noqa: ARG001
) -> AsyncGenerator[SlotRig]:
    """
    Build the stream slot rig with every music source open to the queue's playback.

    A test can pass another provider class through indirect parametrization. The test runs on
    the virtual clock.

    :param request: Pytest request, with the provider class as its param, if any.
    :param monkeypatch: Pytest monkeypatch fixture.
    :param virtual_clock: Runs the test on a clock that moves only while the loop is idle.
    """
    monkeypatch.setattr(
        audio_mod, "playback_sources", AsyncMock(return_value=PlaybackSources(None, []))
    )
    rig = SlotRig(getattr(request, "param", SingleStreamProvider))
    yield rig
    await rig.close()
