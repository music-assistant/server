"""Hold background work of the server to an average number of processor cores."""

from __future__ import annotations

import asyncio
import os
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
# Seconds of budget that can be overused before the rest is let go. It covers a few heavy steps
# in a row, and lets the work go on soon after other work of the server used up the budget.
MAX_OVERUSED_SECONDS: Final[float] = 3.0


class ProcessorBudget:
    """
    Keeps the average processor use of the server at a number of cores.

    The work it holds back asks for a rest between its steps. Everything the server and its
    child processes do counts, from the first time a rest was asked for. Only the last seconds
    matter: neither a quiet nor a busy stretch is made up for in full.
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
        self._read_processor_time = read_processor_time or read_total_processor_time
        self._lock = asyncio.Lock()
        # monotonic time and processor time of the last reading
        self._last_reading: tuple[float, float] | None = None
        # processor seconds used above the budget, below zero while some of it is unused
        self._overuse = 0.0

    async def get_rest_seconds(self) -> float:
        """Return how long to rest to be back at the budget, 0 when there is room in it."""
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
            # a reading can miss a child that ends during it: taken as it is, the return of that
            # child in the next reading would count as new use
            used = max(used, last_used)
            self._overuse += (used - last_used) - self.cores * (now - last_time)
            self._overuse = min(
                max(self._overuse, -self.cores * MAX_UNUSED_SECONDS),
                self.cores * MAX_OVERUSED_SECONDS,
            )
        self._last_reading = (now, used)


def read_total_processor_time() -> float:
    """
    Return the processor time in seconds used so far by the server and every process it started.

    Only the difference between two readings has a meaning. A process that ends during a reading
    can be missing from it, and is back in the next one. Blocking: call it in a thread.
    """
    # os.times() has the time of the children that ended, however short they lived. It is read
    # first, so that no child is counted both as ended and as running.
    used = sum(os.times()[:4])
    for child in psutil.Process().children(recursive=True):
        with suppress(psutil.Error):
            # user and system time, and on Linux those of its own ended children
            used += sum(child.cpu_times()[:4])
    return used
