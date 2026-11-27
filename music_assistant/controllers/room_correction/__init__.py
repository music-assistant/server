"""
Room correction: measure how a player sounds in its room with a phone and correct it.

The session controller plays test signals, records them through a capture client and
hands the recordings to the engine in `music_assistant.helpers.room_correction`. The
result is stored as a profile that the player plays as the first stage of its DSP.
"""

from __future__ import annotations

from .controller import RoomCorrectionController

__all__ = ["RoomCorrectionController"]
