"""A circuit breaker that stops using the proxy while it keeps failing."""

from __future__ import annotations

from time import monotonic

from .constants import BREAKER_MAX_PAUSE, BREAKER_PAUSE, BREAKER_THRESHOLD


class CircuitBreaker:
    """
    Stops proxy use after failures in a row, and lets one request try again after a pause.

    The pause doubles with each failed try, up to a maximum; a success closes the breaker.
    """

    def __init__(self) -> None:
        """Initialize a closed breaker."""
        self._failures = 0
        self._pause = BREAKER_PAUSE
        # monotonic time the breaker lets a request try again, None while closed
        self._open_until: float | None = None
        # whether a request was let through to try and its outcome is not known yet
        self._trying = False

    @property
    def is_open(self) -> bool:
        """Return whether requests skip the proxy."""
        return self._open_until is not None

    @property
    def seconds_left(self) -> int:
        """Return the seconds until the next request may try the proxy again."""
        if self._open_until is None:
            return 0
        return max(0, round(self._open_until - monotonic()))

    def allows(self) -> bool:
        """Return whether a request may use the proxy; once a pause ends, one request tries."""
        if self._open_until is None:
            return True
        now = monotonic()
        if now < self._open_until:
            return False
        # the next request may try only after another pause, whatever becomes of this one
        self._open_until = now + self._pause
        self._trying = True
        return True

    def record_success(self) -> bool:
        """Record an answer from the proxy; return whether this closed the breaker."""
        was_open = self._open_until is not None
        self._failures = 0
        self._pause = BREAKER_PAUSE
        self._open_until = None
        self._trying = False
        return was_open

    def record_failure(self) -> bool:
        """Record a failure; return whether this opened the breaker."""
        if self._open_until is not None:
            # a request sent before the breaker opened does not lengthen the pause
            if self._trying:
                self._trying = False
                self._pause = min(self._pause * 2, BREAKER_MAX_PAUSE)
                self._open_until = monotonic() + self._pause
            return False
        self._failures += 1
        if self._failures < BREAKER_THRESHOLD:
            return False
        self._open_until = monotonic() + self._pause
        return True
