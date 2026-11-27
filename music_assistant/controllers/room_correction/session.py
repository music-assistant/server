"""The room correction session, made of its layers."""

from __future__ import annotations

from .blind_session import BlindCompare
from .session_base import StepError

__all__ = ["RoomCorrectionSession", "StepError"]


class RoomCorrectionSession(BlindCompare):
    """One measurement of one player, from the phone check to the applied correction."""
