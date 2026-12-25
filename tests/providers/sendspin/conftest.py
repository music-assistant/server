"""Fixtures for the Sendspin provider tests."""

import asyncio
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from music_assistant.providers.sendspin import multi_channel
from tests.common import virtual_loop_clock

# the real server with fake providers, for the tests that register Sendspin protocols with it
from tests.scenarios.conftest import scenario  # noqa: F401


@pytest.fixture
async def virtual_clock() -> AsyncGenerator[None]:
    """
    Run the test, and a server it boots, on a clock that moves only while the loop is idle.

    Time passes only once nothing can run and no work runs in a thread, so a test does not depend
    on how fast or busy the machine is. The monotonic clock of a multi-channel player follows it.
    """
    loop = asyncio.get_running_loop()
    with (
        virtual_loop_clock(),
        # its only clock: when a level it sent and the speaker did not report has expired
        patch.object(multi_channel, "time", SimpleNamespace(monotonic=lambda: loop.time())),
    ):
        yield
