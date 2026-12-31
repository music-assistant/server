"""
Outputs Mixin for the Player Controller.

Selects the protocol that renders the audio of a player, makes it the active output
and clears it again once the player stops or an external source takes it over.

This module provides the OutputsMixin class which is inherited by
PlayerController to add the output selection.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant_models.enums import PlaybackState, PlayerFeature
from music_assistant_models.errors import PlayerCommandFailed, PlayerUnavailableError

from music_assistant.constants import (
    CONF_PREFERRED_OUTPUT_PROTOCOL,
    OUTPUT_PROTOCOL_NATIVE,
    VERBOSE_LOG_LEVEL,
)
from music_assistant.models.player import Player

from .base import _PlayerControllerBase
from .grouping import apply_group_change, grouping_snapshot
from .grouping_plan import (
    ChangeKind,
    GroupChange,
    GroupRules,
    ProtocolLeg,
    first_grouped_protocol,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from music_assistant_models.player import OutputProtocol

    from music_assistant.models.player_protocol import PlayerProtocol


# How long the active output protocol of a stopped player waits for the player to report idle
# before it is cleared anyway: a device may keep reporting playing for a while after a stop.
ACTIVE_OUTPUT_CLEAR_TIMEOUT = 10


class OutputsMixin(_PlayerControllerBase):
    """Mixin class providing the output selection for PlayerController."""

    def schedule_active_output_protocol_clear(self, player: Player) -> None:
        """
        Clear the player's active output protocol once it stops playing.

        A device may keep reporting PLAYING for a short while after a stop
        command, so the clear is deferred until the player reports IDLE (with a
        timeout as fallback). Starting a new session cancels the pending clear
        (see Player.set_active_output_protocol).

        :param player: The player whose active output protocol must be cleared.
        """
        # Deduplicated per player via task_id: if a clear is already pending we
        # keep it, so the single tracked task stays cancellable by a new session.
        self.mass.create_task(
            self._clear_active_output_protocol_when_idle(player),
            task_id=f"clear_active_protocol_{player.player_id}",
        )

    def get_playback_protocol(self, player: Player) -> PlayerProtocol | None:
        """
        Return the protocol a player plays through, as far as it is known.

        That is the one it plays on, else the one it played on last, else the one it would pick.

        :param player: The player.
        """
        if player.active_output_protocol:
            return player.resolve_output_protocol()
        if (last_protocol := player.last_output_protocol) is not None:
            return last_protocol
        try:
            protocol, _ = self._select_best_output_protocol(player)
        except PlayerCommandFailed:
            # nothing can be played to right now, such as while the device is away
            return player.resolve_output_protocol()
        return protocol

    def get_fresh_start_protocol(self, player: Player) -> PlayerProtocol | None:
        """
        Return the protocol a player would play through if it started to play now.

        Unlike `get_playback_protocol` this leaves out what it plays on or played on last, as a
        player that starts to play selects its output anew. While nothing can be played to, such
        as while the device is away, that is the last one known.

        :param player: The player.
        """
        try:
            protocol, _ = self._select_best_output_protocol(player)
        except PlayerCommandFailed:
            return player.last_output_protocol or player.resolve_output_protocol()
        return protocol

    def get_next_play_protocol(self, player: Player) -> PlayerProtocol | None:
        """
        Return the protocol a player would play through if it was told to play now.

        That is the output of the session it plays or has paused, and what a fresh start picks
        (see `get_fresh_start_protocol`) for a player that does neither.

        :param player: The player.
        """
        # the rule play_media selects its output by
        active = player.active_output_protocol
        if (
            player.playback_state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
            and active
            and active != OUTPUT_PROTOCOL_NATIVE
            and (protocol := player.attached_protocols.get(active)) is not None
        ):
            return protocol
        return self.get_fresh_start_protocol(player)

    def get_next_group_protocols(
        self, leader: Player, member_ids: Sequence[str]
    ) -> tuple[PlayerProtocol | None, list[PlayerProtocol]]:
        """
        Return the protocols a leader and its members would play through if they grouped now.

        Nothing is grouped by asking.

        :param leader: The player that would lead.
        :param member_ids: The players that would join it, which it can group with.
        :return: The protocol of the leader, None when it has none to play on, and the
            protocols that would join that one.
        """
        # the rules a join goes by
        rules = GroupRules(grouping_snapshot(self), note=lambda _note: None)
        view = rules.held_player(leader.player_id)
        lists = rules.translate(view, member_ids, ())
        leg = rules.protocol_leg(view, lists)
        if isinstance(leg, ProtocolLeg) and leg.add:
            # a play picks the grouped protocol
            protocol = self.get_protocol(leg.protocol_id)
            joining = leg.add
        else:
            protocol = self.get_next_play_protocol(leader)
            native = rules.native_leg(view, lists.native_add, ())
            joining = (
                native.add
                if native and protocol and native.protocol_id == protocol.protocol_id
                else ()
            )
        return protocol, [x for x in map(self.get_protocol, joining) if x is not None]

    def _get_transport_protocol(self, player: Player) -> PlayerProtocol:
        """
        Return the protocol that takes the transport commands for what the device plays itself.

        That is the audio protocol whose app is shown on the player, else its own protocol.

        :param player: The player the command was issued on.
        :raises PlayerUnavailableError: When the player has neither of them attached.
        """
        if protocol := player.foreign_protocol or player.own_protocol:
            return protocol
        msg = f"Player {player.name} has no protocol that can take this command"
        raise PlayerUnavailableError(msg)

    async def _clear_active_output_protocol_when_idle(self, player: Player) -> None:
        """Wait for the player to stop playing, then clear its active output protocol."""
        await self._wait_for_playback_state(
            player, PlaybackState.IDLE, timeout=ACTIVE_OUTPUT_CLEAR_TIMEOUT
        )
        player.set_active_output_protocol(None)

    def _check_external_source_takeover(self, player: Player) -> None:
        """
        Handle when an external source takes over playback on a player.

        When a player renders over an output protocol other than its native one (e.g. in an
        AirPlay group) and its published active_source becomes one Music Assistant does not
        manage, its output is set back to native and that protocol leaves its group.
        While such an output is active, a player by itself always publishes a Music Assistant
        source, so this covers a player that follows a parent: a member whose native sync
        leader plays a source of its own device (e.g. a TV input).

        This prevents the situation where the player appears grouped via protocol
        but is actually playing from a different source.

        :param player: The player whose active_source changed.
        """
        # Not a takeover if the device itself is not actively playing
        own = player.own_protocol
        if own is None or own.playback_state != PlaybackState.PLAYING:
            return

        # Only relevant if we have an active output protocol (not native)
        if (
            not player.active_output_protocol
            or player.active_output_protocol == OUTPUT_PROTOCOL_NATIVE
        ):
            return

        new_source = player.active_source

        # Check if new source is external (not MA-managed)
        if self._is_ma_managed_source(player, new_source):
            return

        # Get the active protocol
        protocol_player = player.attached_protocols.get(player.active_output_protocol)
        if not protocol_player:
            return

        # If the source matches the active protocol's domain, it's expected - not a takeover
        # e.g., source "airplay" when using AirPlay protocol is normal
        if new_source and new_source.lower() == protocol_player.provider.domain.lower():
            return

        if (
            new_source
            and new_source.lower() in ("airplay", "cast", "chromecast", "network")
            and protocol_player.provider.domain.lower() == "sendspin"
        ):
            # Special case for Sendspin bridge: if the new source matches cast or airplay and the
            # active protocol is Sendspin, we consider this a normal behavior and not a takeover
            return

        # Confirmed external source takeover
        self.logger.info(
            "External source '%s' took over on %s while playing via protocol %s - "
            "clearing active output protocol and ungrouping",
            new_source,
            player.name,
            protocol_player.provider.domain,
        )

        # Set active output protocol to native
        player.set_active_output_protocol(OUTPUT_PROTOCOL_NATIVE)

        # Ungroup the protocol (async task)
        self.mass.create_task(
            apply_group_change(
                self,
                GroupChange(kind=ChangeKind.LEAVE_PROTOCOL, target_id=protocol_player.protocol_id),
                protocol=protocol_player,
            )
        )

    async def _activate_output_protocol(self, player: Player, output_protocol_id: str) -> None:
        """
        Make an output the active output of a player, starting at the level of the player.

        :param player: The player whose output is (re)selected.
        :param output_protocol_id: Id of the output that takes the audio, "native" for
            the own protocol of the player.
        """
        volume_control = player.volume_control_for_output(output_protocol_id)
        mute_control = player.mute_control_for_output(output_protocol_id)
        # a control that takes over, or any while the player keeps the level or mute it had
        await self._hand_over_volume(
            player,
            volume_control
            if player.holds_volume(PlayerFeature.VOLUME_SET)
            or volume_control != player.volume_control
            else None,
            mute_control
            if player.holds_volume(PlayerFeature.VOLUME_MUTE) or mute_control != player.mute_control
            else None,
        )
        player.release_held_volume()
        player.set_active_output_protocol(output_protocol_id)

    def _select_best_output_protocol(
        self, player: Player
    ) -> tuple[PlayerProtocol, OutputProtocol | None]:
        """
        Select the best available output protocol for a player.

        Selection priority:
        1. Output protocol that is currently grouped/synced with other players.
        2. User's preferred output protocol (from player settings).
        3. Native playback (if the native protocol of the player supports PLAY_MEDIA).
        4. The player's declared default output protocol domain, if available.
        5. Best available protocol by priority.

        Returns tuple of (target_protocol, output_protocol).
        output_protocol is None when using native playback.
        """
        self.logger.log(
            VERBOSE_LOG_LEVEL,
            "Selecting output protocol for %s",
            player.name,
        )

        # 1. Check if any output protocol is currently grouped
        if protocol := self._get_grouped_output_protocol(player):
            self.logger.log(
                VERBOSE_LOG_LEVEL,
                "Selected protocol for %s: %s (grouped)",
                player.name,
                protocol.provider.name,
            )
            return protocol, player.get_linked_protocol(protocol.protocol_id)

        own = player.own_protocol
        native_playback = (
            own is not None
            and PlayerFeature.PLAY_MEDIA in own.supported_features
            and own.available_for_playback
        )

        # 2. Check for user's preferred output protocol.
        # The value is only stored while it differs from the entry's default: "native" when a
        # native output is available, otherwise "auto". A player without a native output (e.g. a
        # LinkPlay shell) therefore has no stored preference by default and gets its default
        # output domain applied in step 4.
        preferred = self.mass.config.get_player_value(
            player.player_id, CONF_PREFERRED_OUTPUT_PROTOCOL
        )
        if preferred and preferred != "auto":
            if preferred == OUTPUT_PROTOCOL_NATIVE:
                if own is not None and native_playback:
                    self.logger.log(
                        VERBOSE_LOG_LEVEL,
                        "Selected protocol for %s: native (user preference)",
                        player.name,
                    )
                    return own, None
            else:
                for protocol in player.audio_protocols:
                    if protocol.protocol_id == preferred:
                        if protocol.available_for_playback:
                            self.logger.log(
                                VERBOSE_LOG_LEVEL,
                                "Selected protocol for %s: %s (user preference)",
                                player.name,
                                protocol.provider.name,
                            )
                            return protocol, player.get_linked_protocol(protocol.protocol_id)
                        break

        # 3. Use native playback if available
        if own is not None and native_playback:
            self.logger.log(VERBOSE_LOG_LEVEL, "Selected protocol for %s: native", player.name)
            return own, None

        # 4. Use the player's preferred default protocol domain, if it declares one and a
        # matching audio protocol is available (e.g. a LinkPlay shell prefers DLNA). This
        # never influences grouping; it only steers the default output for playback. "Auto"
        # is the entry default here, so it consistently resolves to this domain default.
        if own is not None and (default_domain := own.default_output_protocol_domain):
            for protocol in player.audio_protocols:
                if protocol.provider.domain != default_domain:
                    continue
                if protocol.available_for_playback:
                    self.logger.log(
                        VERBOSE_LOG_LEVEL,
                        "Selected protocol for %s: %s (default domain %s)",
                        player.name,
                        protocol.provider.name,
                        default_domain,
                    )
                    return protocol, player.get_linked_protocol(protocol.protocol_id)

        # 5. Fall back to best protocol by priority
        for protocol in player.audio_protocols:
            if protocol.available_for_playback:
                self.logger.log(
                    VERBOSE_LOG_LEVEL,
                    "Selected protocol for %s: %s (priority-based)",
                    player.name,
                    protocol.provider.name,
                )
                return protocol, player.get_linked_protocol(protocol.protocol_id)

        raise PlayerCommandFailed(
            f"Player {player.name} has no available output protocols",
            translation_key="player_not_available",
            translation_owner=self.translation_owner,
            translation_args=[player.name],
        )

    def _get_grouped_output_protocol(self, player: Player) -> PlayerProtocol | None:
        """
        Return the audio protocol that is currently grouped with other players, if any.

        :param player: The player to check the audio protocols of.
        """
        return first_grouped_protocol(player.audio_protocols)

    def _get_control_target(
        self,
        player: Player,
        required_feature: PlayerFeature,
        require_active: bool = False,
    ) -> PlayerProtocol | None:
        """
        Get the best protocol to send audio-path commands to.

        Resolves commands that travel with the audio (enqueue, pause, and an
        announcement the device cannot handle itself), so the output that renders the
        audio outranks the native protocol. Volume and mute resolve through the
        controls of the player instead (:attr:`Player.volume_control`).

        :param player: The player the command was issued on.
        :param required_feature: The feature the resolved target has to support.
        :param require_active: Only accept the output that is already rendering,
            instead of falling back to an idle one.
        """
        # If we have an active protocol, use that
        if (
            player.active_output_protocol
            and player.active_output_protocol != OUTPUT_PROTOCOL_NATIVE
            and (protocol := player.attached_protocols.get(player.active_output_protocol))
            and required_feature in protocol.supported_features
        ):
            return protocol

        own = player.own_protocol
        own_supports = own is not None and required_feature in own.supported_features

        # if the native protocol renders and supports the required feature, use that
        if player.active_output_protocol == OUTPUT_PROTOCOL_NATIVE and own_supports:
            return own

        # If require_active is set, and no active protocol found, return None
        if require_active:
            return None

        # if the native protocol supports the required feature, use that
        if own is not None and own_supports and own.available_for_playback:
            return own

        # An output the user explicitly picked owns the audio, so a command that has to
        # start playback on an idle player follows it rather than the priority below.
        # The stored value survives a protocol that moved to another player, so it only
        # counts while it still names one of this player's own outputs.
        preferred = self.mass.config.get_player_value(
            player.player_id, CONF_PREFERRED_OUTPUT_PROTOCOL
        )
        if preferred and preferred not in ("auto", OUTPUT_PROTOCOL_NATIVE):
            for protocol in player.audio_protocols:
                if protocol.protocol_id != preferred:
                    continue
                if (
                    protocol.available_for_playback
                    and required_feature in protocol.supported_features
                ):
                    return protocol
                break

        # Otherwise, use the best available audio protocol, ordered by the same
        # priority that regular playback selection applies.
        for protocol in player.audio_protocols:
            if protocol.available_for_playback and required_feature in protocol.supported_features:
                return protocol

        return None
