"""
Sendspin player role of the bridge of an AirPlay player.

The role plays one of the PCM formats the AirPlay player takes, and takes the one Sendspin
prefers. That makes the Sendspin provider pick its format for every playback session, as it
does for a Sendspin player that follows the sample rate of what it plays.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, ClassVar

from aiosendspin.server.roles.registry import register_role

from music_assistant.providers.sendspin.bridge_role import SelectableFormatBridgeRole

if TYPE_CHECKING:
    from aiosendspin.models.player import SupportedAudioFormat

AIRPLAY_BRIDGE_ROLE_ID = "player@_airplay_bridge"


class AirPlayBridgeRole(SelectableFormatBridgeRole):
    """Bridge player role that plays the format Sendspin prefers of those its player takes."""

    follows_underlying_quality: ClassVar[bool] = True

    # returns the formats the player takes now, None until the bridge hands it over
    _player_formats: Callable[[], list[SupportedAudioFormat]] | None = None

    @property
    def role_id(self) -> str:
        """Return role identifier."""
        return AIRPLAY_BRIDGE_ROLE_ID

    def follow_formats(self, player_formats: Callable[[], list[SupportedAudioFormat]]) -> None:
        """
        List the formats the player takes at the time they are asked for.

        Those can change after the hello: the 24-bit formats of a receiver are known once it
        was probed, and 24-bit playback can be switched on or off.

        :param player_formats: Returns the formats the player takes, its default first.
        """
        self._player_formats = player_formats

    def get_supported_formats(self) -> list[SupportedAudioFormat] | None:
        """Return the formats the player takes, the one it plays by default first."""
        if self._player_formats is None:
            return super().get_supported_formats()
        return self._player_formats()


register_role(AIRPLAY_BRIDGE_ROLE_ID, lambda client: AirPlayBridgeRole(client=client))
