"""
Group Commands Mixin for the Player Controller.

The entries of a group change (group, ungroup, set members, the group players
themselves) and a player leaving its group when it can no longer be part of it.

This module provides the GroupCommandsMixin class which is inherited by
PlayerController to add the grouping commands.
"""

from __future__ import annotations

import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any, cast

from music_assistant_models.auth import Scope
from music_assistant_models.constants import PLAYER_CONTROL_NONE
from music_assistant_models.enums import (
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
    ProviderFeature,
)
from music_assistant_models.errors import (
    PlayerUnavailableError,
    ProviderUnavailableError,
    UnsupportedFeaturedException,
)

from music_assistant.constants import ATTR_AVAILABLE, ATTR_ENABLED, ATTR_POWERED
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    has_player_access,
    system_auth_context,
)
from music_assistant.helpers.api import api_command
from music_assistant.helpers.audio import two_channel_output_mode
from music_assistant.models.player import Player
from music_assistant.models.player_provider import PlayerProvider

from .base import _PlayerControllerBase
from .constants import UNGROUP_ON_POWER_OFF_TYPES, PlayerLockPurpose, SwitchedOffAction
from .grouping import apply_group_change, grouping_snapshot, route_group_change
from .grouping_plan import ChangeKind, GroupChange, elect_ad_hoc_leader, set_members_group
from .helpers import handle_player_command

if TYPE_CHECKING:
    from music_assistant.models.player_protocol import PlayerProtocol


# How long an MA power off command claims the power off the player reports back. Covers
# the stop the command waits on and a power control that reports the new state some
# time later.
POWER_OFF_IN_PROGRESS_EXPIRY = 30.0


def _member_ids(player_ids: list[str] | None) -> tuple[str, ...] | None:
    """
    Return the players a member change names, keeping whether they were given at all.

    :param player_ids: The player ids a command was given, None when not given.
    """
    return tuple(player_ids) if player_ids is not None else None


class GroupCommandsMixin(_PlayerControllerBase):
    """Mixin class providing the grouping commands for PlayerController."""

    async def cmd_set_members(
        self,
        target_player: str,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
        *,
        on_request: bool = False,
    ) -> None:
        """
        Join/unjoin given player(s) to/from target player.

        Will add the given player(s) to the target player (sync leader or group player).
        A player to add that is switched off at its external power control is powered on
        first, and is left out when it can not be played to once it started up.
        Does not check the current user's player access, see check_grouping_access.

        :param target_player: player_id of the syncgroup leader or group player.
        :param player_ids_to_add: List of player_id's to add to the target player.
        :param player_ids_to_remove: List of player_id's to remove from the target player.
        :param on_request: The user asked for the change in the member list of the group: a
            sync leader taken out of its own group hands it to a member also when its queue
            is stopped or empty.

        :raises UnsupportedFeaturedException: if the target player does not support grouping.
        :raises PlayerUnavailableError: if the target player is not available.
        """
        parent_player = self._get_reachable_player(target_player)
        # the members are changed under the current ids of their players
        if player_ids_to_add is not None:
            player_ids_to_add = [self._command_player_id(pid) for pid in player_ids_to_add]
        if player_ids_to_remove is not None:
            player_ids_to_remove = [self._command_player_id(pid) for pid in player_ids_to_remove]
        # refused, passed on to the group player that holds the target, or the target is
        # released from the player it is synced to first
        if await route_group_change(
            self,
            GroupChange(
                kind=ChangeKind.ROUTE,
                target_id=parent_player.player_id,
                add=_member_ids(player_ids_to_add),
                remove=_member_ids(player_ids_to_remove),
            ),
        ):
            return

        # a player that is removed while it is still powered on for the target stays out of it
        for member_id in player_ids_to_remove or []:
            if member := self.get_player(member_id):
                self._cancel_power_on(member)
        if player_ids_to_add:
            # no lock while a player starts up: that takes far longer than other
            # commands wait for the lock
            left_out = await self._power_on_members(parent_player, player_ids_to_add)
            player_ids_to_add = [pid for pid in player_ids_to_add if pid not in left_out]

        # Use lock for playback commands to prevent protocol switches from
        # racing with concurrent play_media / play_index / resume calls.
        # A target whose group leaves member changes to it (a static group) is changed under
        # that group's lock too: moving its output to another protocol resumes the group.
        async with self.get_group_and_player_lock(parent_player.player_id):
            await self._handle_set_members(
                parent_player, player_ids_to_add, player_ids_to_remove, on_request=on_request
            )

    def check_grouping_access(
        self,
        target_player: str,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """
        Check that the current user may make the given cmd_set_members request.

        Call this before cmd_set_members for a request that comes from a client.

        Adding players needs access to the target player and to every player added.
        Removing players needs access to the target player or to every player removed, so a
        user can always take a player of their own out of a group. When the target player is
        a member of a group player, removing needs access to that group player as well, or to
        every player removed. A request that adds nothing needs access to the target player
        when it is empty, or when the target player is synced to another player (as it is
        detached from that player first).

        :param target_player: player_id of the syncgroup leader or group player.
        :param player_ids_to_add: List of player_id's to add to the target player.
        :param player_ids_to_remove: List of player_id's to remove from the target player.
        :raises InsufficientPermissions: if the current user may not make the request.
        """
        if (current_user := get_current_user()) is None:
            return
        target = self.get_player(target_player)
        group_id = set_members_group(grouping_snapshot(self), target_player) if target else None
        if player_ids_to_add:
            # a group player the command is passed on to only gains players the user may use
            for player_id in (target_player, *player_ids_to_add):
                self.check_player_access(player_id)
        elif not player_ids_to_remove or (target and target.synced_to and not group_id):
            # cmd_set_members detaches a synced target first, unless it passes the
            # command on to the target's group player
            self.check_player_access(target_player)
        if not player_ids_to_remove:
            return
        owners = [target_player, group_id] if group_id else [target_player]
        if not all(has_player_access(current_user, pid, self.get_player(pid)) for pid in owners):
            for player_id in player_ids_to_remove:
                self.check_player_access(player_id)

    @api_command("players/cmd/group", required_scope=Scope.PLAYERS_CONTROL)
    @handle_player_command(switched_off=SwitchedOffAction.RUN)
    async def cmd_group(self, player_id: str, target_player: str) -> None:
        """
        Handle GROUP command for given player.

        Join/add the given player(id) to the given (leader) player/sync group.
        A player that is synced to another player is released from it first. So is a synced
        target player, unless it plays in a group player: that group player then takes the join.
        If the player can not be grouped with the target player, it is left out with a warning.

        NOTE: This is a convenience helper for cmd_set_members.

        :param player_id: player_id of the player to handle the command.
        :param target_player: player_id of the syncgroup leader or group player.

        :raises UnsupportedFeaturedException: if the target player does not support grouping.
        :raises PlayerUnavailableError: if the target player is not available.
        :raises PlayerCommandFailed: if the join moves a playing group to a protocol a member lacks.
        :raises InsufficientPermissions: if the user may not use the player or target player.
        """
        self.check_grouping_access(target_player, player_ids_to_add=[player_id])
        await self.cmd_set_members(target_player, player_ids_to_add=[player_id])

    @api_command("players/cmd/group_many", required_scope=Scope.PLAYERS_CONTROL)
    async def cmd_group_many(self, target_player: str, child_player_ids: list[str]) -> None:
        """
        Join given player(s) to target player.

        Will add the given player(s) to the target player (sync leader or group player).
        This is a (deprecated) alias for cmd_set_members.

        :raises InsufficientPermissions: if the user may not use the target player or a child.
        """
        self.check_grouping_access(target_player, player_ids_to_add=child_player_ids)
        await self.cmd_set_members(target_player, player_ids_to_add=child_player_ids)

    @api_command("players/cmd/ungroup", required_scope=Scope.PLAYERS_CONTROL)
    @handle_player_command(switched_off=SwitchedOffAction.IGNORE)
    async def cmd_ungroup(self, player_id: str) -> None:
        """
        Handle UNGROUP command for given player.

        Remove the given player from any (sync)groups it currently is synced to.
        On a group player, or a static member of the group player it plays in, this ends the
        session of that group: the group player is powered off, or stopped without power control.
        If the player is not currently grouped to any other player,
        this will silently be ignored.
        """
        await apply_group_change(self, GroupChange(kind=ChangeKind.UNGROUP, target_id=player_id))

    @api_command("players/cmd/ungroup_many", required_scope=Scope.PLAYERS_CONTROL)
    async def cmd_ungroup_many(self, player_ids: list[str]) -> None:
        """Handle UNGROUP command for all the given players."""
        for player_id in list(player_ids):
            with suppress(PlayerUnavailableError):
                await self.cmd_ungroup(player_id)

    @api_command("players/create_group_player", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def create_group_player(
        self, provider: str, name: str, members: list[str], dynamic: bool = True
    ) -> Player:
        """
        Create a new (permanent) Group Player.

        :param provider: The provider (id) to create the group player for.
        :param name: Name of the new group player.
        :param members: List of player ids to add to the group.
        :param dynamic: Whether the group is dynamic (members can change).
        """
        if not (provider_instance := self.mass.get_provider(provider)):
            raise ProviderUnavailableError(f"Provider {provider} not found")
        provider_instance = cast("PlayerProvider", provider_instance)
        if ProviderFeature.CREATE_GROUP_PLAYER not in provider_instance.supported_features:
            raise UnsupportedFeaturedException(
                f"Provider {provider} does not support creating group players"
            )
        return await provider_instance.create_group_player(name, members, dynamic)

    @api_command("players/remove_group_player", required_scope=Scope.CONFIG_PLAYERS_WRITE)
    async def remove_group_player(self, player_id: str) -> None:
        """
        Remove a group player for good.

        :param player_id: ID of the group player to remove.
        """
        if (player := self.get_player(player_id)) and player.type != PlayerType.GROUP:
            raise UnsupportedFeaturedException(f"Player {player.name} is not a group player")
        await self.remove(player_id)

    async def handle_session_leader_loss(self, player: Player, protocol: PlayerProtocol) -> None:
        """
        Take a player whose protocol lost the stream of the session it leads out of that session.

        The group player it plays in hands the session to a member when it can, and keeps the
        player as a member. Otherwise the player leaves its group, which plays on under another
        member or ends. Skips permission checks; the caller holds the
        get_group_and_player_lock of the player.

        :param player: The player that leads the session.
        :param protocol: Its protocol that lost the stream.
        """
        group = self.get_player(player.active_group) if player.active_group else None
        if (
            group
            and group.own_protocol
            and await group.own_protocol.on_session_leader_lost(protocol)
        ):
            return
        await self._handle_set_members(player, player_ids_to_remove=[player.player_id])

    def _handle_membership_cleanup_on_state_change(
        self, player: Player, changed_values: dict[str, tuple[Any, Any]]
    ) -> None:
        """Detach a player from its (sync)groups when a state change requires it."""
        # A player that became unavailable or disabled can no longer be commanded,
        # so we drop it from its parent group/leader directly. The same goes for a player
        # that is offline because it is switched off at its power control, which is still
        # reported as available.
        became_inactive = (
            (ATTR_AVAILABLE in changed_values and changed_values[ATTR_AVAILABLE][1] is False)
            or (ATTR_ENABLED in changed_values and changed_values[ATTR_ENABLED][1] is False)
            or player.offline_by_power_control
        )
        if became_inactive and (player.active_group or player.synced_to):
            self.mass.create_task(self._cleanup_player_memberships(player.player_id))

        # A player whose power was turned off outside of an MA power command (e.g. its
        # linked power control was switched off directly) must be unsynced too. We act
        # only on an explicit on->off transition, leaving players without power control
        # (powered == None) untouched. The player is still reachable here, so we route
        # through cmd_ungroup, which also hands over the playback of a sync leader that
        # plays its own queue.
        if changed_values.get(ATTR_POWERED) != (True, False):
            return
        # An MA power command ungroups the player itself before it flips the power, and a
        # provider may keep listing the followers on a leader for a while after that
        # (Sonos does), so the transition it causes would ungroup a second time. The
        # marker expires: a command whose device never reported off must not claim the
        # next external power off.
        issued_at = player.power_off_issued_at
        player.set_power_off_issued_at(None)
        if issued_at is not None and time.monotonic() - issued_at < POWER_OFF_IN_PROGRESS_EXPIRY:
            return
        if player.offline_by_power_control:
            # it went offline along with its power, so it was detached above instead
            return
        if player.type in UNGROUP_ON_POWER_OFF_TYPES and (
            player.synced_to or player.active_group or player.group_members
        ):
            self.mass.create_task(self.cmd_ungroup(player.player_id))

    async def _cleanup_player_memberships(self, player_id: str) -> None:
        """Ensure a player is detached from any groups or syncgroups."""
        await apply_group_change(self, GroupChange(kind=ChangeKind.LEAVE, target_id=player_id))

    async def _detach_member(self, member: Player) -> None:
        """
        Remove a sync member from the player it is synced to.

        Skips permission checks and locking (internal use only).

        :param member: The sync member to detach.
        """
        await apply_group_change(
            self, GroupChange(kind=ChangeKind.DETACH, target_id=member.player_id), member
        )

    @api_command("players/cmd/set_members", required_scope=Scope.PLAYERS_CONTROL)
    async def _api_cmd_set_members(
        self,
        target_player: str,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        """
        Join/unjoin given player(s) to/from target player.

        Will add the given player(s) to the target player (sync leader or group player).

        :param target_player: player_id of the syncgroup leader or group player.
        :param player_ids_to_add: List of player_id's to add to the target player.
        :param player_ids_to_remove: List of player_id's to remove from the target player.

        :raises UnsupportedFeaturedException: if the target player does not support grouping.
        :raises PlayerUnavailableError: if the target player is not available.
        :raises InsufficientPermissions: if the user may not use a player whose grouping changes.
        """
        self.check_grouping_access(target_player, player_ids_to_add, player_ids_to_remove)
        await self.cmd_set_members(
            target_player, player_ids_to_add, player_ids_to_remove, on_request=True
        )

    async def _handle_set_members(
        self,
        parent_player: Player,
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
        *,
        new_content: bool = False,
        on_request: bool = False,
    ) -> tuple[PlayerProtocol, object] | None:
        """
        Handle the actual set_members logic.

        Skips permission checks and locking (internal use only).

        :param parent_player: The parent player to add/remove members to/from.
        :param player_ids_to_add: List of player_id's to add to the parent player.
        :param player_ids_to_remove: List of player_id's to remove from the parent player.
        :param new_content: Set when the caller is about to publish new content, so the
            protocol owner can clear its stale metadata before the member joins.
        :param on_request: The user asked for the change in the member list of the group
            (see cmd_set_members).
        :return: The opened takeover transaction as a ``(owner, token)`` pair, or None
            when there is nothing to finish. On success the caller owns the returned
            transaction and must call ``on_group_content_takeover_finished`` or
            ``on_group_content_takeover_aborted`` on it; a raised call is already aborted.
        """
        return await apply_group_change(
            self,
            GroupChange(
                kind=ChangeKind.MEMBERS,
                target_id=parent_player.player_id,
                add=_member_ids(player_ids_to_add),
                remove=_member_ids(player_ids_to_remove),
                new_content=new_content,
                on_request=on_request,
            ),
            parent_player,
        )

    async def _transfer_ad_hoc_leadership(
        self, leader: Player, remaining_members: list[str]
    ) -> None:
        """
        Transfer leadership of an ad-hoc sync group to a remaining member.

        Called when the sync leader of an ad-hoc group is unjoined while other
        members remain. On a protocol that hands its own queue over (see
        _own_queue_handed_over) the leader steps out, and the queue moves while it plays to
        the member its devices pick. A queue that plays in a session the new leader can lead on
        (see _session_to_hand_over) moves to it without a stop: the old leader steps out of the
        session. Otherwise a queue with items is moved to a newly selected leader, which
        resumes it at the saved position when it played and was not paused or stopped since
        (accepting a brief audio gap).
        An empty queue stays with the old leader, and the new leader keeps its own.
        The other remaining members are regrouped under the new leader.

        :param leader: The current sync leader being removed from the group.
        :param remaining_members: Available group members (excluding the leader)
            that should keep playing under a new leader.
        """
        active_queue = self.get_active_queue(leader)
        # read before the leader steps out, which ends its own playback
        was_playing = active_queue is not None and active_queue.state == PlaybackState.PLAYING
        # The user's permission was checked on the player they acted on; the new leader
        # is the server's choice, so these steps run as the server.
        with system_auth_context():
            async with self.get_playback_locks(leader.player_id, *remaining_members):
                if await self._own_queue_handed_over(leader, remaining_members):
                    return
                new_leader_id = elect_ad_hoc_leader(
                    grouping_snapshot(self), leader.player_id, remaining_members
                )
                self.logger.info(
                    "Transferring leadership of %s to %s (%s remaining member(s))",
                    leader.name,
                    new_leader_id,
                    len(remaining_members),
                )
                hand_over = self._session_to_hand_over(leader, new_leader_id, remaining_members)
                if hand_over is not None:
                    session, new_leader_protocol, other_protocol_ids = hand_over
                    await self._hand_over_session(
                        leader, session, new_leader_protocol, other_protocol_ids
                    )
                    return
            # a queue that was just cleared can still read as playing: it has no music to hand over
            moved_queue = active_queue if active_queue is not None and active_queue.items else None
            # a queue that a command halted by now (a pause, or a stop its player does not show
            # yet) does not play on
            if (
                moved_queue is None
                or self.mass.player_queues.queue_data(moved_queue.queue_id).halted_by_command
            ):
                was_playing = False
            if moved_queue is not None:
                # Move the queue to the new leader. transfer_queue frees the new leader from
                # the old leader's group and stops the old leader; the playback position
                # survives because stop() stores it in resume_pos.
                await self.mass.player_queues.transfer_queue(
                    self.mass.player_queues.queue_id_for(leader.player_id),
                    self.mass.player_queues.queue_id_for(new_leader_id),
                    auto_play=False,
                )
            else:
                # nothing to move: free the new leader from the old leader's group the way
                # transfer_queue frees its target
                async with self.wait_for_player_update(
                    new_leader_id, attribute_name="synced_to", attribute_value=None, timeout=5
                ):
                    await self.cmd_ungroup(new_leader_id)
            # regroup the other remaining members under the new leader
            other_members = [m for m in remaining_members if m != new_leader_id]
            if other_members:
                await self.cmd_set_members(new_leader_id, player_ids_to_add=other_members)
            if was_playing:
                # resumed by the server itself, so it takes no other player's stream
                with self.without_member_power_on():
                    await self.mass.player_queues.resume(
                        self.mass.player_queues.queue_id_for(new_leader_id)
                    )

    async def _own_queue_handed_over(self, leader: Player, remaining_members: list[str]) -> bool:
        """
        Let a leader step out of its group for its devices to pick the member that leads on.

        That is a leader whose session protocol hands its own queue over, in a session that
        holds exactly the members that stay, while its queue is not about to start another item.
        Skips permission checks and locking (internal use only); the caller holds the playback
        locks of the leader and of every member that stays.

        :param leader: The leader that leaves its group.
        :param remaining_members: The members that stay.
        :return: Whether the leader's queue moved to the player of a member that stays; False
            when the leader did not step out, or stepped out without that move.
        """
        session = leader.resolve_output_protocol()
        if (
            session is None
            or not session.hands_over_own_queue
            or self._session_protocols_of(session, remaining_members) is None
        ):
            return False
        queues = self.mass.player_queues
        queue_id = queues.queue_id_for(leader.player_id)
        # a step within the queue that is still on its way would start its item on the leader
        if queues.queue_data(queue_id).transitioning:
            return False
        self.logger.info(
            "Transferring leadership of %s to the member its devices pick (%s remaining member(s))",
            leader.name,
            len(remaining_members),
        )
        await session.set_members(player_ids_to_remove=[session.protocol_id])
        return queues.player_id_for(queue_id) in remaining_members

    def _session_to_hand_over(
        self, leader: Player, new_leader_id: str, remaining_members: list[str]
    ) -> tuple[PlayerProtocol, PlayerProtocol, list[str]] | None:
        """
        Return the session a leader that leaves its group can step out of, for a member to lead.

        That is a session that plays the leader's own queue as one stream, on a protocol that
        hands its session over, to exactly the members that stay, which can all play on it now,
        and whose stream the new leader can play as it is.

        :param leader: The leader that leaves its group.
        :param new_leader_id: The member that takes the group over.
        :param remaining_members: The members that stay, the new leader among them.
        :return: The protocol of the session, that of the new leader in it and those of the
            other members that stay; None when the music has to stop and start again.
        """
        queues = self.mass.player_queues
        queue = queues.get(queues.queue_id_for(leader.player_id))
        # a queue that was just cleared can still read as playing: it has no music to hand over
        if queue is None or not queue.items or queue.state != PlaybackState.PLAYING:
            return None
        queue_data = queues.queue_data(queue.queue_id)
        # a queue that reads as playing just after a stop has no session left, and a step
        # within the queue moves its position on by itself
        if queue_data.session_id is None or queue_data.transitioning:
            return None
        session = leader.resolve_output_protocol()
        if session is None or not session.can_hand_over_session:
            return None
        # only a stream that plays on by itself is handed over: the flow stream of the queue, or
        # a radio station or live source (never in flow mode) on a protocol that is handed no
        # next item ahead of time, which would open through the new leader
        live_item = queue.current_item is not None and queue.current_item.media_type in (
            MediaType.RADIO,
            MediaType.AUDIO_SOURCE,
        )
        if not queue.flow_mode and (
            not live_item or PlayerFeature.ENQUEUE in session.supported_features
        ):
            return None
        if (protocols := self._session_protocols_of(session, remaining_members)) is None:
            return None
        new_leader_protocol = protocols[new_leader_id]
        # without multi-device DSP the session plays one stream, built for the leader that
        # started it, which the new leader would have to restart for its DSP, room correction or
        # channels
        output_channels = self.mass.streams.audio.get_output_channels
        if PlayerFeature.MULTI_DEVICE_DSP not in session.supported_features and (
            self.mass.streams.audio.player_dsp_active(new_leader_id)
            or two_channel_output_mode(
                output_channels(new_leader_protocol, new_leader_protocol.protocol_id)
            )
            != two_channel_output_mode(output_channels(session, session.protocol_id))
        ):
            return None
        # the overlay is mixed into the stream when it opens, and goes with each player
        new_leader_queue = queues.get(queues.queue_id_for(new_leader_id))
        if queue.overlay_enabled or (
            new_leader_queue is not None and new_leader_queue.overlay_enabled
        ):
            return None
        other_protocol_ids = [
            protocols[member_id].protocol_id
            for member_id in remaining_members
            if member_id != new_leader_id
        ]
        return session, new_leader_protocol, other_protocol_ids

    def _session_protocols_of(
        self, session: PlayerProtocol, remaining_members: list[str]
    ) -> dict[str, PlayerProtocol] | None:
        """
        Return the protocols in a session of the members that stay when its leader leaves.

        :param session: The protocol of the session the leader leads.
        :param remaining_members: The members that stay.
        :return: The protocol of each member that stays, by its player id; None when the session
            does not hold exactly those members, each on the session's protocol and able to
            play on it now.
        """
        domain = session.provider.domain
        protocols: dict[str, PlayerProtocol] = {}
        for member_id in remaining_members:
            if (member := self.get_player(member_id)) is None:
                return None
            protocol = next(
                (
                    attached
                    for attached in member.attached_protocols.values()
                    if attached.provider.domain == domain
                ),
                None,
            )
            # when a member can not play on the session, the provider may pass the session on to
            # that member while the queue goes to the new leader
            if protocol is None or not protocol.available_for_playback:
                return None
            protocols[member_id] = protocol
        live_ids = set(session.live_session_members) - {session.protocol_id}
        if live_ids != {protocol.protocol_id for protocol in protocols.values()}:
            return None
        return protocols

    async def _hand_over_session(
        self,
        leader: Player,
        session: PlayerProtocol,
        new_leader_protocol: PlayerProtocol,
        other_protocol_ids: list[str],
    ) -> None:
        """
        Let a leader step out of its playing session, for the new leader to lead it on.

        The leader's queue moves to the new leader while it plays, and the new leader takes
        the other members that stay over. Skips permission checks and locking (internal use
        only); the caller holds the playback locks of the leader and of every member that stays.

        :param leader: The leader that leaves its group.
        :param session: The protocol of the session (see _session_to_hand_over).
        :param new_leader_protocol: The protocol of the new leader in the session.
        :param other_protocol_ids: The protocols of the other members that stay.
        """
        new_leader = new_leader_protocol.player
        assert new_leader is not None  # it is a protocol of a member
        queues = self.mass.player_queues
        moved_queue_id = queues.queue_id_for(leader.player_id)
        new_leader_queue_id = queues.queue_id_for(new_leader.player_id)
        self.logger.debug(
            "%s steps out of its playing session, which %s leads on",
            leader.name,
            new_leader.name,
        )
        with queues.changing_hands(moved_queue_id, new_leader_queue_id):
            if (
                new_leader.active_output_protocol is None
                or new_leader.resolve_output_protocol() is not new_leader_protocol
            ):
                await self._activate_output_protocol(new_leader, new_leader_protocol.protocol_id)
            await session.set_members(player_ids_to_remove=[session.protocol_id])
            # it plays nothing anymore, so its own protocol is its output again
            self.schedule_active_output_protocol_clear(leader)
            queues.move_playing_queue(moved_queue_id, new_leader_queue_id)
            if other_protocol_ids:
                await new_leader_protocol.set_members(player_ids_to_add=other_protocol_ids)

    async def _release_group_session(self, group_id: str) -> None:
        """
        Release the session of a group player: power it off, or stop it without power control.

        Skips permission checks (internal use only).

        :param group_id: player_id of the group player.
        :raises PlayerUnavailableError: When the group player is not available.
        """
        group = self.get_player(group_id, raise_unavailable=True)
        assert group is not None  # for type checking
        async with self.get_player_lock(group.player_id, PlayerLockPurpose.PLAYBACK):
            if group.power_control != PLAYER_CONTROL_NONE:
                await self._handle_cmd_power(group.player_id, False)
            elif group.playback_state in (PlaybackState.PLAYING, PlaybackState.PAUSED):
                # as at a power off, a group that plays stops along with its queue
                await self._stop_player_or_its_queue(group)
            else:
                await self._handle_cmd_stop(group.player_id)
