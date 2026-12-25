"""Helpers for the AI controller."""

from __future__ import annotations

import time
from collections import deque
from typing import Final

from music_assistant_models.errors import (
    ActionUnavailable,
    ResourceBusyError,
    ResourceTemporarilyUnavailable,
)

from music_assistant.constants import CONF_AI

CALL_LIMIT_PERIOD: Final[int] = 60


class CallLimit:
    """Counts calls and tells when the maximum within a rolling minute is reached."""

    def __init__(self, max_calls: int) -> None:
        """
        Initialize the limit.

        :param max_calls: How many calls are allowed within any minute.
        """
        self._max_calls = max_calls
        self._calls: deque[float] = deque()

    def take(self) -> bool:
        """Count a call and return True, or return False when the maximum is reached."""
        now = time.monotonic()
        while self._calls and now - self._calls[0] >= CALL_LIMIT_PERIOD:
            self._calls.popleft()
        if len(self._calls) >= self._max_calls:
            return False
        self._calls.append(now)
        return True

    def give_back(self) -> None:
        """Take back the last counted call, for a call that was not made after all."""
        self._calls.pop()


def no_text_engine_error() -> ActionUnavailable:
    """Return the error for a request that needs a text engine while there is none."""
    return ActionUnavailable(
        "No default AI engine is available",
        translation_key="no_text_engine",
        translation_owner=f"core.{CONF_AI}",
    )


def text_engine_busy_error() -> ResourceBusyError:
    """Return the error for a request that would call a text engine too often."""
    return ResourceBusyError(
        "The AI engine is busy",
        translation_key="text_engine_busy",
        translation_owner=f"core.{CONF_AI}",
    )


def text_engine_failed_error() -> ResourceTemporarilyUnavailable:
    """Return the error for a text engine that failed or gave an unusable reply."""
    return ResourceTemporarilyUnavailable(
        "The AI engine could not answer",
        translation_key="text_engine_failed",
        translation_owner=f"core.{CONF_AI}",
    )
