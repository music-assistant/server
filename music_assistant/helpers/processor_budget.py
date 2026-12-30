"""Hold background work of the server to an average number of processor cores."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Final

import psutil

# Shortest time between two readings of the processor time, which cost a walk over all processes.
MEASURE_INTERVAL_SECONDS: Final[float] = 0.25
# Seconds of unused budget that can be spent later. It evens out short rests and nothing more,
# so a quiet stretch is not followed by a burst.
MAX_UNUSED_SECONDS: Final[float] = 1.0


class ProcessorTimeMeter:
    """Reads the processor time used by the server and every child process it had."""

    def __init__(self) -> None:
        """Initialize the meter."""
        self._server = psutil.Process()
        # processor time of each running child at the last reading
        self._children: dict[psutil.Process, float] = {}
        # processor time of the children that have ended since the meter was made
        self._ended_children = 0.0

    def read(self) -> float:
        """
        Return the processor time used so far in seconds, which never goes down.

        Only the difference between two readings has a meaning. Blocking: call it in a thread.
        """
        running: dict[psutil.Process, float] = {}
        for child in self._server.children(recursive=True):
            # a child that ended but is still listed keeps its last known time
            running[child] = self._children.get(child, 0.0)
            with suppress(psutil.Error):
                times = child.cpu_times()
                running[child] = times.user + times.system
        self._ended_children += sum(
            used for child, used in self._children.items() if child not in running
        )
        self._children = running
        server = self._server.cpu_times()
        server_used: float = server.user + server.system
        return server_used + self._ended_children + sum(running.values())


class ProcessorBudget:
    """
    Keeps the average processor use of the server at a number of cores.

    The work it holds back asks for a rest between its steps. Everything the server and its
    child processes do counts, from the first time a rest was asked for.
    """

    def __init__(
        self, cores: float, read_processor_time: Callable[[], float] | None = None
    ) -> None:
        """
        Initialize the budget.

        :param cores: The number of cores the server may use on average.
        :param read_processor_time: Returns the processor time used so far in seconds, called
            in a thread. Defaults to that of the server and its child processes.
        """
        self.cores = cores
        self._read_processor_time = read_processor_time or ProcessorTimeMeter().read
        self._lock = asyncio.Lock()
        # monotonic time and processor time of the last reading
        self._last_reading: tuple[float, float] | None = None
        # processor seconds used above the budget, below zero while some of it is unused
        self._overuse = 0.0

    async def get_rest_seconds(self) -> float:
        """Return how long to rest for the average to be back at the budget, 0 when it is."""
        async with self._lock:
            if (
                self._last_reading is None
                or time.monotonic() - self._last_reading[0] >= MEASURE_INTERVAL_SECONDS
            ):
                await self._measure()
        return max(0.0, self._overuse / self.cores)

    async def _measure(self) -> None:
        """Add what was used since the last reading and take off the budget of that time."""
        used = await asyncio.to_thread(self._read_processor_time)
        now = time.monotonic()
        if self._last_reading is not None:
            last_time, last_used = self._last_reading
            self._overuse += (used - last_used) - self.cores * (now - last_time)
            self._overuse = max(self._overuse, -self.cores * MAX_UNUSED_SECONDS)
        self._last_reading = (now, used)
