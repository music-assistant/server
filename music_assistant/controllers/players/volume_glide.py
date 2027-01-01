"""
Smooth volume transitions.

A protocol that declares PlayerFeature.SMOOTH_VOLUME applies a volume command the moment it
arrives, so a quick series of levels makes the volume glide to a new level instead of jumping.
"""

from __future__ import annotations

import asyncio
import math
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from music_assistant.models.player_protocol import PlayerProtocol

# How long a glide takes, and how often it sends a level on its way.
GLIDE_DURATION: Final[float] = 0.5
GLIDE_STEP_INTERVAL: Final[float] = 0.05
# How long after its last step the device may still report a level the glide sent.
GLIDE_ECHO_WINDOW: Final[float] = 2.0


class VolumeGlide:
    """
    The steps from the level of a volume control to a target level, on the scale of its device.

    While the device reports the levels it passes on the way, the player shows the target.
    """

    def __init__(
        self,
        protocol: PlayerProtocol,
        from_level: int,
        target: int,
        *,
        follows: VolumeGlide | None = None,
    ) -> None:
        """
        Initialize the glide.

        :param protocol: The protocol that controls the volume of the player.
        :param from_level: The level the device is at, or on its way to.
        :param target: The level to glide to.
        :param follows: The glide this one takes over from, whose levels may still come back.
        """
        self.protocol = protocol
        self.target = target
        self.level_sent = from_level
        self._steps = glide_steps(from_level, target)
        self._levels = {from_level}
        if follows is not None and follows.protocol is protocol:
            self._levels |= follows._levels
        self._started_at = 0.0

    def is_echo(self, protocol: PlayerProtocol, level: int | None) -> bool:
        """
        Return whether a level a protocol reports is one its device passes on its way to the target.

        :param protocol: The protocol that reports the level.
        :param level: The level it reports, on the scale of its device.
        """
        return protocol is self.protocol and level in self._levels

    async def start(self) -> None:
        """Send the first step, at once."""
        self._started_at = asyncio.get_running_loop().time()
        await self._send(self._steps[0][1])

    async def finish(self) -> None:
        """Send the other steps on their time, then wait while the device reports them back."""
        loop = asyncio.get_running_loop()
        for offset, level in self._steps[1:]:
            await asyncio.sleep(self._started_at + offset - loop.time())
            await self._send(level)
        await asyncio.sleep(GLIDE_ECHO_WINDOW)

    async def _send(self, level: int) -> None:
        """Send a level to the protocol."""
        # known before the device can report it back
        self._levels.add(level)
        self.level_sent = level
        await self.protocol.volume_set(level)


def glide_steps(from_level: int, to_level: int) -> list[tuple[float, int]]:
    """
    Return the steps of a glide: when to send each level, in seconds after the first, and the level.

    The levels move evenly to the target, the first at once and the last on the target. A level
    is only sent when the whole number changes, so a small change takes a few steps.

    :param from_level: The level the glide starts from.
    :param to_level: The level it glides to.
    """
    count = round(GLIDE_DURATION / GLIDE_STEP_INTERVAL)
    distance = abs(to_level - from_level)
    direction = 1 if to_level >= from_level else -1
    steps: list[tuple[float, int]] = []
    for step in range(1, count + 1):
        # rounded toward the target, so the first step already moves
        level = from_level + direction * math.ceil(distance * step / count)
        if not steps or level != steps[-1][1]:
            steps.append(((step - 1) * GLIDE_STEP_INTERVAL, level))
    return steps
