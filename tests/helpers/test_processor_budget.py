"""Tests for the processor budget of background work."""

from __future__ import annotations

from types import SimpleNamespace

import psutil
import pytest

from music_assistant.helpers import processor_budget
from music_assistant.helpers.processor_budget import ProcessorBudget, ProcessorTimeMeter


class _FakeProcess:
    """A process whose processor time the test sets."""

    def __init__(self, used: float = 0.0) -> None:
        """
        Initialize the process.

        :param used: The processor time used so far in seconds.
        """
        self.used = used
        self.zombie = False
        self.running_children: list[_FakeProcess] = []

    def children(self, recursive: bool = False) -> list[_FakeProcess]:
        """Return the running children."""
        assert recursive, "the children of a child process must count too"
        return list(self.running_children)

    def cpu_times(self) -> SimpleNamespace:
        """Return the processor time, split over user and system time."""
        if self.zombie:
            raise psutil.ZombieProcess(1)
        return SimpleNamespace(user=self.used * 0.75, system=self.used * 0.25)


class _FakeHost:
    """A clock and a processor time that only move when the test says so."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """
        Initialize the host and take over the clock of the budget.

        :param monkeypatch: Pytest monkeypatch fixture.
        """
        self.now = 1000.0
        self.used = 50.0
        self.readings = 0
        monkeypatch.setattr(processor_budget, "time", SimpleNamespace(monotonic=lambda: self.now))

    def read(self) -> float:
        """Return the processor time used so far."""
        self.readings += 1
        return self.used

    def work(self, seconds: float, cores: float) -> None:
        """
        Let time pass with a number of cores in use.

        :param seconds: How long.
        :param cores: The number of cores in use.
        """
        self.now += seconds
        self.used += seconds * cores


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> _FakeHost:
    """Return a host with a clock and a processor time the test controls."""
    return _FakeHost(monkeypatch)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> _FakeProcess:
    """Return a fake server process that a new meter reads."""
    process = _FakeProcess(used=100.0)
    monkeypatch.setattr(psutil, "Process", lambda: process)
    return process


async def test_budget_rests_until_the_average_is_met(host: _FakeHost) -> None:
    """Work above the budget asks for the rest that brings the average back to it."""
    budget = ProcessorBudget(2, host.read)
    assert await budget.get_rest_seconds() == 0

    host.work(1, cores=4)
    rest = await budget.get_rest_seconds()

    # 4 processor seconds take 2 seconds on 2 cores, of which 1 has passed
    assert rest == pytest.approx(1)
    host.work(rest, cores=0)
    assert await budget.get_rest_seconds() == pytest.approx(0)


async def test_budget_does_not_rest_below_the_budget(host: _FakeHost) -> None:
    """Work that stays below the budget is never held back."""
    budget = ProcessorBudget(2, host.read)

    for _ in range(20):
        assert await budget.get_rest_seconds() == 0
        host.work(0.5, cores=1.9)


async def test_budget_averages_at_the_budget(host: _FakeHost) -> None:
    """Work that takes the rests it is asked for ends up at the budget, not above or far below."""
    budget = ProcessorBudget(2, host.read)
    await budget.get_rest_seconds()
    started_at, used_before = host.now, host.used

    for _ in range(200):
        host.work(0.1, cores=3.5)
        host.work(await budget.get_rest_seconds(), cores=0)

    average = (host.used - used_before) / (host.now - started_at)
    assert average == pytest.approx(2, abs=0.1)


async def test_budget_does_not_make_up_for_a_quiet_stretch(host: _FakeHost) -> None:
    """After a long quiet stretch no more than a second of unused budget is spent."""
    budget = ProcessorBudget(2, host.read)
    await budget.get_rest_seconds()

    host.work(3600, cores=0.1)
    assert await budget.get_rest_seconds() == 0
    # the second of unused budget is gone after a second at twice the budget
    host.work(1, cores=4)
    assert await budget.get_rest_seconds() == pytest.approx(0)

    host.work(1, cores=4)
    assert await budget.get_rest_seconds() == pytest.approx(1)


async def test_budget_limits_its_readings(host: _FakeHost) -> None:
    """The processor time is read at most four times per second, however often a rest is asked."""
    budget = ProcessorBudget(2, host.read)

    for _ in range(100):
        await budget.get_rest_seconds()
        host.work(0.01, cores=1)

    assert host.readings == 4


def test_meter_counts_the_server_and_its_children(server: _FakeProcess) -> None:
    """The processor time is that of the server and every running child together."""
    server.running_children = [_FakeProcess(3), _FakeProcess(4)]

    assert ProcessorTimeMeter().read() == pytest.approx(107)


def test_meter_keeps_counting_an_ended_child(server: _FakeProcess) -> None:
    """The end of a child changes nothing, and what the others use goes on counting."""
    ending, running = _FakeProcess(3), _FakeProcess(4)
    server.running_children = [ending, running]
    meter = ProcessorTimeMeter()
    meter.read()

    ending.used = 5
    assert meter.read() == pytest.approx(109)
    # it is still listed for a moment, without a time to read
    ending.zombie = True
    assert meter.read() == pytest.approx(109)
    server.running_children = [running]
    assert meter.read() == pytest.approx(109)

    running.used = 6
    server.running_children = [running, _FakeProcess(1)]
    assert meter.read() == pytest.approx(112)
