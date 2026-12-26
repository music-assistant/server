"""Helpers for the AI controller."""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from typing import Final

from music_assistant_models.errors import (
    ActionUnavailable,
    ResourceBusyError,
    ResourceTemporarilyUnavailable,
)

from music_assistant.constants import CONF_AI
from music_assistant.helpers.throttle_retry import MAX_RETRY_AFTER

CALL_LIMIT_PERIOD: Final[int] = 60
# seconds without calls to an engine that keeps failing, unless it asked for a longer wait
TEXT_ENGINE_BACKOFF: Final[int] = 60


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
        if self.get_wait() > 0:
            return False
        self._calls.append(time.monotonic())
        return True

    def give_back(self) -> None:
        """Take back the last counted call, for a call that was not made after all."""
        self._calls.pop()

    def get_wait(self) -> float:
        """Return the seconds until a call can be counted, 0 when it can be now."""
        now = time.monotonic()
        while self._calls and now - self._calls[0] >= CALL_LIMIT_PERIOD:
            self._calls.popleft()
        if len(self._calls) < self._max_calls:
            return 0
        return CALL_LIMIT_PERIOD - (now - self._calls[0])


class TextEngineGate:
    """Decides when one text engine may be called: its limits and its back off."""

    def __init__(self, max_calls: int, max_background_calls: int) -> None:
        """
        Initialize the gate.

        :param max_calls: How many calls the engine gets within any minute.
        :param max_background_calls: How many of those can be background calls.
        """
        self._limit = CallLimit(max_calls)
        self._background_limit = CallLimit(max_background_calls)
        # held by the background call whose turn it is, the others line up for it
        self._background_turn = asyncio.Lock()
        self._last_call_failed = False
        self._backs_off_until = 0.0

    def enter(self) -> None:
        """
        Count a call that a person waits for.

        :raises ResourceBusyError: When the engine backs off or its calls are used.
        """
        self._check_back_off()
        if not self._limit.take():
            raise text_engine_busy_error()

    async def enter_background(self) -> None:
        """
        Wait until there is room for a background call, and count it.

        :raises ResourceBusyError: When the engine backs off.
        """
        # not only once it is its turn, so a call does not line up for an engine that backs off
        self._check_back_off()
        async with self._background_turn:
            # a call that a person waits for can take the room this call waited for
            while wait := max(self._limit.get_wait(), self._background_limit.get_wait()):
                await asyncio.sleep(wait)
            self._check_back_off()
            self._limit.take()
            self._background_limit.take()

    def report_reply(self) -> None:
        """Take note that the engine replied."""
        self._last_call_failed = False

    def report_error(self, asked_wait: int | None) -> None:
        """
        Take note that the engine failed, and back off when it asks for that or keeps failing.

        :param asked_wait: How many seconds the engine asks to be left alone, 0 when it does not
            say how long and None when it does not ask for it.
        """
        now = time.monotonic()
        # a single error can be a hiccup, which a second attempt of the caller gets past
        if self._last_call_failed or asked_wait is not None:
            backoff = max(TEXT_ENGINE_BACKOFF, min(asked_wait or 0, MAX_RETRY_AFTER))
            # a call that was under way does not shorten a longer wait
            self._backs_off_until = max(self._backs_off_until, now + backoff)
        self._last_call_failed = True

    def get_back_off(self) -> int:
        """Return how many seconds the engine is not called, 0 when it can be right away."""
        return max(0, math.ceil(self._backs_off_until - time.monotonic()))

    def _check_back_off(self) -> None:
        """Raise the busy error while the engine backs off."""
        if self.get_back_off():
            raise text_engine_busy_error()


def no_text_engine_error() -> ActionUnavailable:
    """Return the error for a request that needs a text engine while there is none."""
    return ActionUnavailable(
        "No AI engine is available",
        translation_key="no_text_engine",
        translation_owner=f"core.{CONF_AI}",
    )


def text_engine_busy_error() -> ResourceBusyError:
    """Return the error for a request that would call a text engine too often or too soon."""
    return ResourceBusyError(
        "The AI engine is busy",
        translation_key="text_engine_busy",
        translation_owner=f"core.{CONF_AI}",
    )


def text_engine_failed_error(backoff_time: int = 0) -> ResourceTemporarilyUnavailable:
    """
    Return the error for a text engine that failed or gave an unusable reply.

    :param backoff_time: How many seconds the engine is not called, 0 when it can be right away.
    """
    return ResourceTemporarilyUnavailable(
        "The AI engine could not answer",
        backoff_time=backoff_time,
        translation_key="text_engine_failed",
        translation_owner=f"core.{CONF_AI}",
    )
