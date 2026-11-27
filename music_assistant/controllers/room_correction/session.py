"""The room correction session, made of its layers."""

from __future__ import annotations

from .session_base import SessionBase, StepError

__all__ = ["RoomCorrectionSession", "StepError"]


class RoomCorrectionSession(SessionBase):
    """One measurement session of one player, with its capture client."""
