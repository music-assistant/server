"""Test that nothing in the test process holds on to the server of a finished test."""

from __future__ import annotations

import gc
import weakref
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

# the server of the run before the current one, per test, within this test process
_server_of_earlier_run: dict[str, weakref.ref[MusicAssistant]] = {}


def _server_kept_from_the_run_before(test: str, mass: MusicAssistant) -> MusicAssistant | None:
    """
    Return the server of the run of a test before this one, if it is still alive.

    :param test: Name of the test, shared by its runs.
    :param mass: The server of this run.
    """
    earlier = _server_of_earlier_run.get(test)
    _server_of_earlier_run[test] = weakref.ref(mass)
    gc.collect()
    return earlier() if earlier else None


@pytest.mark.parametrize("_run", ["one server", "the next server"])
async def test_the_server_of_a_finished_test_is_freed(mass: MusicAssistant, _run: str) -> None:
    """Verify the server of the run before this one is gone once this run has its own."""
    # an HTTP session is what made a server stay for the rest of the test run
    assert not mass.http_session.closed

    assert _server_kept_from_the_run_before("http session", mass) is None


@pytest.mark.parametrize(
    "error", [RuntimeError("one server"), RuntimeError("the next server")], ids=str
)
async def test_a_raised_error_parameter_does_not_keep_the_server(
    mass: MusicAssistant, error: RuntimeError
) -> None:
    """Verify an error that a test got as a parameter and raised lets go of its server."""
    # the traceback of the error reaches the server through this frame
    with pytest.raises(RuntimeError):
        raise error

    assert _server_kept_from_the_run_before("error parameter", mass) is None
