"""Sync Group Player Provider implementation."""

from __future__ import annotations

from typing import TYPE_CHECKING

import shortuuid
from music_assistant_models.enums import ProtocolRole
from music_assistant_models.errors import PlayerCommandFailed

from music_assistant.constants import CONF_DYNAMIC_GROUP_MEMBERS, CONF_GROUP_MEMBERS
from music_assistant.models.player_provider import PlayerProvider

from .constants import SGP_PREFIX
from .player import SyncGroupPlayer

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry

    from music_assistant.models.player import Player


class SyncGroupProvider(PlayerProvider):
    """Sync Group Player Provider."""

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to setup this provider."""
        # nothing to configure (for now)
        return ()

    async def create_group_player(
        self, name: str, members: list[str], dynamic: bool = True
    ) -> Player:
        """
        Create new Sync Group Player.

        :param name: Name of the group player.
        :param members: List of player ids to add to the group.
        :param dynamic: Whether the group is dynamic (members can change).
        """
        # validation to ensure all members are compatible (can_group_with check)
        members = [x for x in members if x in [y.player_id for y in self.mass.players]]
        final_members: list[str] = []
        # the first member that can group with others; later members are checked against
        # it. groupable_with, not can_group_with: what any member plays now must not
        # decide who is in the new group (e.g. the leaders of two zones that both play)
        first: Player | None = None
        for member_id in members:
            member = self.mass.players.get_player(member_id)
            if member is None or not member.available or member.offline_by_power_control:
                continue
            if first is None:
                if member.groupable_with:
                    first = member
            elif member_id not in first.groupable_with:
                self.logger.info(
                    "Leaving %s out of new group %s: it can't group with %s",
                    member.name,
                    name,
                    first.name,
                )
                continue
            final_members.append(member_id)
        protocol_id = f"{SGP_PREFIX}{shortuuid.random(8).lower()}"
        self.mass.config.create_protocol_record(
            protocol_id,
            provider=self.instance_id,
            player_id=None,
            role=ProtocolRole.VIRTUAL,
            default_name=name,
        )
        self.mass.config.set_protocol_value(protocol_id, CONF_GROUP_MEMBERS, final_members)
        self.mass.config.set_protocol_value(protocol_id, CONF_DYNAMIC_GROUP_MEMBERS, dynamic)
        group = SyncGroupPlayer(self, protocol_id)
        # attaching creates the player of the group, which keeps the record stored above
        await self.mass.players.register(group)
        if (player := group.player) is None:
            raise PlayerCommandFailed(f"Could not create group player {name}")
        return player

    async def discover_players(self) -> None:
        """Register every stored sync group that has no attached protocol."""
        for protocol_id in self.mass.config.get_protocol_ids_of_provider(self.instance_id):
            if self.get_protocol(protocol_id):
                continue  # already attached
            await self.mass.players.register(SyncGroupPlayer(self, protocol_id))
