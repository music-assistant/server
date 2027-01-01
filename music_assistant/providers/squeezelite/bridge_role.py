"""
Sendspin player role of the bridge of a slimproto player.

The role plays one of the PCM formats the hello of its client lists, and takes the one
Sendspin prefers. That makes the Sendspin provider pick its format for every playback
session, as it does for a Sendspin player that follows the sample rate of what it plays.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, ClassVar

from aiosendspin.server.roles.registry import register_role

from music_assistant.providers.sendspin.bridge_role import SelectableFormatBridgeRole

if TYPE_CHECKING:
    from aiosendspin.models.player import SupportedAudioFormat

SLIMPROTO_BRIDGE_ROLE_ID = "player@_slimproto_bridge"


class SlimprotoBridgeRole(SelectableFormatBridgeRole):
    """
    Bridge player role that plays the format Sendspin prefers for its player.

    Where the bit depth of the audio is known, the format is played in no more bits than that.
    The delay of a slimproto player is the sync delay setting of that player, which its bridge
    applies.
    """

    follows_underlying_quality: ClassVar[bool] = True

    # returns the most bits a sample of the next stream has, None when that is not known
    _bit_depth_limit: Callable[[], int | None] | None = None

    @property
    def role_id(self) -> str:
        """Return role identifier."""
        return SLIMPROTO_BRIDGE_ROLE_ID

    def limit_bit_depth(self, bit_depth_limit: Callable[[], int | None]) -> None:
        """
        Play a format in no more bits than the audio it is asked for has.

        :param bit_depth_limit: Returns the most bits a sample of the next stream has, None
            when that is not known.
        """
        self._bit_depth_limit = bit_depth_limit

    def _played_format(self, chosen: SupportedAudioFormat) -> SupportedAudioFormat:
        """
        Return the format the role plays for the one selected, in no more bits than the audio.

        :param chosen: The listed format Sendspin selected, or the default one.
        """
        limit = self._bit_depth_limit() if self._bit_depth_limit else None
        if limit is None or limit >= chosen.bit_depth:
            return chosen
        # the highest depth within the limit, else the lowest the player plays
        return min(
            (
                fmt
                for fmt in self.get_supported_formats() or []
                if (fmt.codec, fmt.sample_rate, fmt.channels)
                == (chosen.codec, chosen.sample_rate, chosen.channels)
            ),
            key=lambda fmt: (0, -fmt.bit_depth) if fmt.bit_depth <= limit else (1, fmt.bit_depth),
        )


register_role(SLIMPROTO_BRIDGE_ROLE_ID, lambda client: SlimprotoBridgeRole(client=client))
