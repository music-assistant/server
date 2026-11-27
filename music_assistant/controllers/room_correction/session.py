"""The room correction session, made of its layers."""

from __future__ import annotations

from .measuring import Measuring
from .session_base import StepError

__all__ = ["RoomCorrectionSession", "StepError"]


class RoomCorrectionSession(Measuring):
    """One measurement of one player, from the phone check to the last spot."""
