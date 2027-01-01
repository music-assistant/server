"""Test that nothing in the test process holds on to the server of a finished test."""

from __future__ import annotations

import gc
import weakref
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

# the server of the run before this one, within this test process
_earlier_servers: list[weakref.ref[MusicAssistant]] = []


@pytest.mark.parametrize("_run", ["one server", "the next server"])
async def test_the_server_of_a_finished_test_is_freed(mass: MusicAssistant, _run: str) -> None:
    """Verify the server of the run before this one is gone once this run has its own."""
    # an HTTP session is what made a server stay for the rest of the test run
    assert not mass.http_session.closed
    earlier = list(_earlier_servers)
    _earlier_servers[:] = [weakref.ref(mass)]

    gc.collect()

    assert [server() for server in earlier] == [None] * len(earlier)
