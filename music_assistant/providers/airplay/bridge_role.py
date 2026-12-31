"""
Sendspin player role of the bridge of an AirPlay player.

The role plays one of the PCM formats the AirPlay player takes, and takes the one Sendspin
prefers. That makes the Sendspin provider pick its format for every playback session, as it
does for a Sendspin player that follows the sample rate of what it plays.
"""

from __future__ import annotations

from typing import ClassVar

from aiosendspin.server.roles.registry import register_role

from music_assistant.providers.sendspin.bridge_role import SelectableFormatBridgeRole

AIRPLAY_BRIDGE_ROLE_ID = "player@_airplay_bridge"


class AirPlayBridgeRole(SelectableFormatBridgeRole):
    """Bridge player role that plays the format Sendspin prefers of those its player takes."""

    follows_underlying_quality: ClassVar[bool] = True

    @property
    def role_id(self) -> str:
        """Return role identifier."""
        return AIRPLAY_BRIDGE_ROLE_ID


register_role(AIRPLAY_BRIDGE_ROLE_ID, lambda client: AirPlayBridgeRole(client=client))
