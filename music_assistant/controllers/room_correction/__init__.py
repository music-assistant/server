"""
Room correction: correct how a player sounds in its room.

The controller keeps the room correction profiles of each player and plays the chosen one
as the first stage of the player's DSP.
"""

from __future__ import annotations

from .controller import RoomCorrectionController

__all__ = ["RoomCorrectionController"]
