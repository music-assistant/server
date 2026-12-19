"""The room correction session, made of its layers."""

from __future__ import annotations

from .result import Result
from .session_base import StepError

__all__ = ["RoomCorrectionSession", "StepError"]


class RoomCorrectionSession(Result):
    """One measurement of one player, from the phone check to the applied correction."""
