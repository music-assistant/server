"""Sync Group Player Provider implementation."""

from __future__ import annotations

from typing import TYPE_CHECKING

import shortuuid
from music_assistant_models.enums import PlayerType, ProtocolRole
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
        reference: Player | None = None
        for member_id in members:
            member = self.mass.players.get_player(member_id)
            if member is None or not member.available or member.offline_by_power_control:
                continue
            if member.type == PlayerType.GROUP:
                continue  # a group player syncs with no player
            if reference is None:
                # the first member that lists players to group with is the one the
                # members after it are checked against
                if self._group_options(member):
                    reference = member
            elif not self._can_share_group(reference, member):
                # member is not compatible with the current group, skip it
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

    def _can_share_group(self, player: Player, other: Player) -> bool:
        """
        Return whether two players can be members of the same sync group.

        :param player: One of the two players.
        :param other: The other player.
        """
        # can_group_with holds what a player can take as a member right now, which leaves
        # out a player that leads a playing group. The two can sync when either names the
        # other.
        options, other_options = self._group_options(player), self._group_options(other)
        return other.player_id in options or player.player_id in other_options

    def _group_options(self, player: Player) -> set[str]:
        """
        Return the ids of the players a player can group with.

        :param player: The player.
        """
        if not player.can_group_with and player.synced_to:
            # a player that follows another one lists nothing, its sync leader stands in
            leader = self.mass.players.get_player(player.synced_to)
            return leader.can_group_with if leader else set()
        return player.can_group_with
