"""The circuit breaker."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from music_assistant.controllers.provider_proxy.breaker import CircuitBreaker

if TYPE_CHECKING:
    from .conftest import ManualClock


def _opened() -> CircuitBreaker:
    """Return a breaker that just opened."""
    circuit = CircuitBreaker()
    assert not circuit.record_failure()
    assert not circuit.record_failure()
    assert circuit.record_failure()
    return circuit


@pytest.mark.usefixtures("clock")
def test_opens_after_three_failures_in_a_row() -> None:
    """Three failures in a row open the breaker; a success in between starts the count over."""
    circuit = CircuitBreaker()
    circuit.record_failure()
    circuit.record_failure()
    assert not circuit.record_success()
    circuit.record_failure()
    assert circuit.allows()
    circuit = _opened()
    assert circuit.is_open
    assert not circuit.allows()
    assert circuit.seconds_left == 60


def test_one_request_tries_after_the_pause(clock: ManualClock) -> None:
    """After the pause one request tries, the next ones wait for another pause."""
    circuit = _opened()
    clock.now += 60
    assert circuit.allows()
    assert not circuit.allows()
    assert circuit.record_success()
    assert not circuit.is_open
    assert circuit.allows()


def test_failed_try_doubles_the_pause_up_to_the_maximum(clock: ManualClock) -> None:
    """Each failed try doubles the pause, up to 15 minutes."""
    circuit = _opened()
    for expected in (120, 240, 480, 900, 900):
        clock.now += 1000
        assert circuit.allows()
        assert not circuit.record_failure()
        assert circuit.seconds_left == expected


@pytest.mark.usefixtures("clock")
def test_late_failures_do_not_lengthen_the_pause() -> None:
    """A failure of a request sent before the breaker opened leaves the pause as it is."""
    circuit = _opened()
    circuit.record_failure()
    circuit.record_failure()
    assert circuit.seconds_left == 60
