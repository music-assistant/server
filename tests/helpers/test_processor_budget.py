"""Tests for the processor budget of background work."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from types import SimpleNamespace

import psutil
import pytest

from music_assistant.helpers import processor_budget
from music_assistant.helpers.processor_budget import (
    MAX_OVERUSED_SECONDS,
    ProcessorBudget,
    read_total_processor_time,
)

# keeps a core busy for BUSY_SECONDS of processor time
BUSY_SECONDS = 0.3
BUSY_SCRIPT = f"import time\nwhile time.process_time() < {BUSY_SECONDS}: pass\n"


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


async def test_budget_lets_go_of_a_long_overuse(host: _FakeHost) -> None:
    """After a long stretch above the budget the rest is over within a few seconds."""
    budget = ProcessorBudget(2, host.read)
    await budget.get_rest_seconds()

    for _ in range(3600):
        host.work(1, cores=4)
        await budget.get_rest_seconds()
    assert await budget.get_rest_seconds() == pytest.approx(MAX_OVERUSED_SECONDS)

    host.work(MAX_OVERUSED_SECONDS, cores=0)
    assert await budget.get_rest_seconds() == 0


async def test_budget_takes_a_lower_reading_as_no_use(host: _FakeHost) -> None:
    """A child that one reading misses is not counted as new use when the next one has it."""
    budget = ProcessorBudget(1, host.read)
    rests = []

    for host.used in (100.0, 94.0, 100.4):
        rests.append(await budget.get_rest_seconds())
        host.now += 0.25

    assert rests == [0, 0, 0]


async def test_budget_limits_its_readings(host: _FakeHost) -> None:
    """The processor time is read at most four times per second, however often a rest is asked."""
    budget = ProcessorBudget(2, host.read)

    for _ in range(100):
        await budget.get_rest_seconds()
        host.work(0.01, cores=1)

    assert host.readings == 4


async def test_processor_time_has_a_child_that_ended_between_two_readings() -> None:
    """A child that was never seen running counts in the next reading."""
    own_before, before = time.process_time(), read_total_processor_time()

    child = await asyncio.create_subprocess_exec(sys.executable, "-c", BUSY_SCRIPT)
    assert await child.wait() == 0

    used = read_total_processor_time() - before - (time.process_time() - own_before)
    # the start of the interpreter comes on top
    assert BUSY_SECONDS - 0.05 <= used < BUSY_SECONDS * 3


async def test_processor_time_counts_a_child_of_a_child_once() -> None:
    """A child of a child counts while it runs, and no second time once it has ended."""
    grandchild = f"{BUSY_SCRIPT}print('busy', flush=True)\ninput()\n"
    script = f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {grandchild!r}])\n"
    own_before, before = time.process_time(), read_total_processor_time()

    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    assert child.stdout is not None
    assert await child.stdout.readline() == b"busy\n"
    while_running = read_total_processor_time() - before - (time.process_time() - own_before)
    await child.communicate(b"\n")
    assert child.returncode == 0
    after = read_total_processor_time() - before - (time.process_time() - own_before)

    assert while_running >= BUSY_SECONDS - 0.05
    assert while_running - 0.05 <= after < while_running + BUSY_SECONDS / 2


def test_processor_time_survives_children_that_end_during_a_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child that ends during a reading is not counted twice, and one that is gone is no error."""
    ended = 0.0

    def _end_after_reading() -> tuple[float, ...]:
        nonlocal ended
        ended += 5
        return (4.0, 1.0, 0.0, 0.0)

    def _gone() -> tuple[float, ...]:
        raise psutil.NoSuchProcess(1)

    children = [SimpleNamespace(cpu_times=_end_after_reading), SimpleNamespace(cpu_times=_gone)]
    server = SimpleNamespace(children=lambda **_: list(children))
    monkeypatch.setattr(psutil, "Process", lambda: server)
    monkeypatch.setattr(os, "times", lambda: (90.0, 10.0, ended, 0.0, 0.0))

    assert read_total_processor_time() == pytest.approx(105)
    children.clear()
    assert read_total_processor_time() == pytest.approx(105)
