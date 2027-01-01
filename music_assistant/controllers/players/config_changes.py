"""
Config Changes Mixin for the Player Controller.

What a changed config of a player, of one of its protocols or of its DSP does to the
player and to what it plays.

This module provides the ConfigChangesMixin class which is inherited by
PlayerController to add the handling of config changes.

It also holds the playback quirks a user tries on a protocol until the server restarts.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, cast

from music_assistant_models.enums import PlaybackState, PlayerFeature, PlayerType
from music_assistant_models.errors import InvalidDataError, MusicAssistantError

from music_assistant.constants import (
    ATTR_ENABLED,
    ATTR_GROUP_VOLUME_SNAPSHOT,
    CONF_MAX_VOLUME,
    CONF_MIN_VOLUME,
    CONF_POWER_CONTROL,
    CONF_POWER_CONTROL_CUTS_POWER,
    STREAM_START_TIMEOUT,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import system_auth_context
from music_assistant.models.player import Player
from music_assistant.models.player_provider import PlayerProvider

from .base import _PlayerControllerBase
from .constants import DSP_RESTART_FOLLOW_UP_RETRIES, DSP_RESTART_SETTLE_SECONDS

if TYPE_CHECKING:
    from music_assistant_models.config_entries import PlayerConfig

    from music_assistant.models.player_protocol import PlaybackQuirk, PlayerProtocol


# How long a queue that is restarted for a changed setting waits after its stop before it
# resumes, so the stop has reached the device before the new stream starts.
CONFIG_CHANGE_RESUME_DELAY = 1

# The settings that decide whether, and at which control, the power of a player is cut.
_POWER_CUT_KEYS = frozenset(
    {f"values/{CONF_POWER_CONTROL}", f"values/{CONF_POWER_CONTROL_CUTS_POWER}"}
)


class ConfigChangesMixin(_PlayerControllerBase):
    """Mixin class providing the handling of config changes for PlayerController."""

    async def on_player_config_change(self, config: PlayerConfig, changed_keys: set[str]) -> None:
        """Call (by config manager) when the configuration of a player changes."""
        min_vol_changed = f"values/{CONF_MIN_VOLUME}" in changed_keys
        max_vol_changed = f"values/{CONF_MAX_VOLUME}" in changed_keys
        if min_vol_changed or max_vol_changed:
            raw_min = config.get_value(CONF_MIN_VOLUME)
            raw_max = config.get_value(CONF_MAX_VOLUME)
            min_vol = int(cast("int", raw_min)) if raw_min is not None else 0
            max_vol = int(cast("int", raw_max)) if raw_max is not None else 100
            if min_vol > max_vol:
                msg = "Minimum volume cannot exceed maximum volume"
                raise InvalidDataError(msg)
        player_id = config.player_id
        player = self._players.get(player_id)
        if ATTR_ENABLED in changed_keys and not config.enabled:
            if player is not None:
                await self._disable_player(player)
            return
        if ATTR_ENABLED in changed_keys and player is None:
            await self._enable_player(player_id)
            return
        if not player:
            return  # a player that is not there takes its config when it comes back

        if changed_keys & _POWER_CUT_KEYS:
            # what is kept about its power belongs to the control and the setting it had
            self._drop_power_state(player, release=True)
        # ensure player state gets updated with any updated config
        player.set_config(await self.mass.config.get_player_object_config(player))
        if (own := player.own_protocol) is not None:
            # the settings of its own protocol are part of the config of the player
            own.set_config(await self._get_protocol_config(own))
            # as the server, as at attach: what the provider starts there outlives this save
            with system_auth_context():
                await own.on_config_updated()
        player.update_state()
        await self._restart_playback_after_config_change(
            player,
            any(
                v.requires_reload
                for v in config.values.values()
                if f"values/{v.key}" in changed_keys
            ),
        )

    async def on_protocol_config_change(self, protocol_id: str, changed_keys: set[str]) -> None:
        """
        Call (by config manager) when the configuration of one protocol of a player changes.

        :param protocol_id: Id of the protocol.
        :param changed_keys: The keys that changed: ``enabled`` for whether the user
            wants the protocol used, ``values/<key>`` for a setting, ``setup_data/<key>``
            for what a setup flow collected.
        """
        protocol = self._protocols.get(protocol_id)
        if ATTR_ENABLED in changed_keys:
            player_id = self.get_player_id_of_protocol(protocol_id)
            if not self.wants_protocol(protocol_id):
                # the user switched this output of the player off
                await self.unregister(protocol_id)
                # a protocol that waits for the place of its domain may take it now
                self._schedule_held_protocols()
                if player_id:
                    # and one it ranked above stands for the device again
                    self._schedule_protocol_roles(player_id)
                return
            if player_id:
                # a protocol switched on again ranks above others again
                self._schedule_protocol_roles(player_id)
                if player := self._players.get(player_id):
                    # and gets its place back from one that rides on another protocol
                    await self._hold_derived_protocols_without_place(player)
            if protocol is None or protocol.player is None:
                # its provider registers it when it looks for its devices again
                stored = self.mass.config.get_protocol_record(protocol_id) or {}
                provider = self.mass.get_provider(str(stored.get("provider")))
                if isinstance(provider, PlayerProvider):
                    provider.schedule_discovery()
                return
        if protocol is None or (player := protocol.player) is None:
            return
        config = await self._get_protocol_config(protocol)
        protocol.set_config(config)
        with system_auth_context():
            await protocol.on_config_updated()
        player.update_state()
        await self._restart_playback_after_config_change(
            player,
            any(
                v.requires_reload
                for v in config.values.values()
                if f"values/{v.key}" in changed_keys
            ),
        )

    async def on_player_dsp_change(
        self, player_id: str, *, after_group_change: bool = False
    ) -> asyncio.Future[float]:
        """
        Apply a changed DSP setup to playback, restarting it where the streams cannot follow.

        :param player_id: The player whose DSP settings (or group shape) changed.
        :param after_group_change: Whether the call follows a group membership change
            instead of an edit of the DSP settings themselves.
        :return: Resolves with the event loop time the change is heard: after a restart the
            time its play command returned, and now when nothing plays the change.
        """
        heard_at = await self._apply_dsp_change(player_id, after_group_change)
        if isinstance(heard_at, asyncio.Future):
            return heard_at
        heard: asyncio.Future[float] = self.mass.loop.create_future()
        heard.set_result(self.mass.loop.time() if heard_at is None else heard_at)
        return heard

    def get_playback_quirks_override(self, protocol_id: str) -> set[PlaybackQuirk] | None:
        """
        Return the playback quirks that are tried on a protocol instead of the declared ones.

        :param protocol_id: The id of the protocol.
        :return: The quirks, None while the declared ones count.
        """
        override = self._playback_quirks_overrides.get(protocol_id)
        return None if override is None else set(override)

    async def override_playback_quirks(
        self, protocol: PlayerProtocol, quirks: set[PlaybackQuirk]
    ) -> None:
        """
        Deliver audio by other playback quirks than the declared ones, until the server restarts.

        The declared quirks of the protocol end its override. What its player plays starts again
        when anything changes, unless the player is synced to a leader.

        :param protocol: The protocol to deliver the audio of.
        :param quirks: The quirks to deliver its audio by.
        """
        if quirks == protocol.playback_quirks:
            return
        declared = protocol.declared_playback_quirks
        if quirks == declared:
            previous = set(self._playback_quirks_overrides.pop(protocol.protocol_id))
            action, added, removed = "cleared, was", previous - declared, declared - previous
        else:
            self._playback_quirks_overrides[protocol.protocol_id] = frozenset(quirks)
            action, added, removed = "set", quirks - declared, declared - quirks
        self.logger.info(
            "Playback quirks override of %s %s (added: %s, removed: %s)",
            protocol.protocol_id,
            action,
            ", ".join(sorted(quirk.value for quirk in added)) or "none",
            ", ".join(sorted(quirk.value for quirk in removed)) or "none",
        )
        # a synced player renders the stream its leader fetches
        if protocol.player is not None and not protocol.player.synced_to:
            await self._restart_playback_after_config_change(protocol.player, requires_restart=True)

    async def _apply_dsp_change(
        self, player_id: str, after_group_change: bool
    ) -> float | asyncio.Future[float] | None:
        """
        Apply a changed DSP setup to playback, as on_player_dsp_change does.

        :param player_id: The player whose DSP settings (or group shape) changed.
        :param after_group_change: Whether the call follows a group membership change.
        :return: The event loop time the change is heard, None for now, or a future that
            resolves with it once the restart or the follow-up that applies the change tells.
        """
        # signal player provider that the config changed
        if not (player := self.get_player(player_id)):
            return None
        if not after_group_change:
            heard_at = await self.mass.streams.audio.hand_over_dsp(
                self.mass.config.get_player_dsp_config_id(player_id)
            )
            if heard_at is not None:
                self.logger.debug("Applied the DSP change of Player %s while it plays", player_id)
                return heard_at
        now = time.monotonic()
        since_restart = now - self._dsp_restarted_at.get(player_id, float("-inf"))
        # checked before the playback state, which a player that restarts reports as not playing.
        # One that does not report playing yet gets the time a stream has to deliver its audio
        settling = since_restart < DSP_RESTART_SETTLE_SECONDS or (
            player.playback_state != PlaybackState.PLAYING
            and since_restart < STREAM_START_TIMEOUT
            and not self._halted_by_command(player)
        )
        if not after_group_change and settling:
            # the restarted stream may read this config itself, else the follow-up applies it
            self.mass.call_later(
                max(0.0, DSP_RESTART_SETTLE_SECONDS - since_restart),
                self._dsp_change_after_restart,
                player_id,
                now,
                task_id=f"dsp_change_after_restart_{player_id}",
            )
            # shared with a change the follow-up of which this one replaces
            return self._dsp_follow_ups.setdefault(player_id, self.mass.loop.create_future())
        if player.playback_state != PlaybackState.PLAYING:
            return None
        if not after_group_change:
            self._dsp_restarted_at[player_id] = now
        if active_queue := self.get_active_queue(player):
            # a group change the provider reported can hand this player a queue it is not
            # rendering (a Sonos that becomes coordinator of a group playing another
            # player's queue falls back to its own, idle queue); resuming that would
            # replace the music with the wrong queue. Only checked after a group change;
            # an edit of the DSP settings needs no such evidence.
            if after_group_change and not self.mass.player_queues.is_playing_queue(
                active_queue.queue_id, player
            ):
                self.logger.debug(
                    "Not restarting %s after DSP change: it is not playing queue %s",
                    player.name,
                    active_queue.queue_id,
                )
                return None
            self.logger.info("Restarting playback of Player %s after DSP change", player_id)
            restarted: asyncio.Future[float] = self.mass.loop.create_future()
            # this will restart the queue stream/playback
            self.mass.call_later(
                0,
                self._resume_queue_after_dsp_change,
                self.mass.player_queues.player_id_for(active_queue.queue_id),
                active_queue.queue_id,
                restarted,
            )
            return restarted
        if after_group_change and not self._is_ma_managed_source(player, player.active_source):
            # an external source (a tv input, a connect session) has no stream of ours
            # to rebuild; stopping and starting it would only interrupt it
            self.logger.debug(
                "Not restarting %s after DSP change: it is playing external source %s",
                player.name,
                player.active_source,
            )
            return None
        restarted = self.mass.loop.create_future()
        # in a task of its own, so a follow-up that replaces the one running this cannot cancel
        # it between stop and play
        self.mass.call_later(
            0,
            self._restart_player_after_dsp_change,
            player_id,
            self.get_playback_owner(player).stop_called,
            restarted,
        )
        return restarted

    async def _restart_playback_after_config_change(
        self, player: Player, requires_restart: bool
    ) -> None:
        """
        Restart the queue a player is playing, for a changed setting that needs it.

        :param player: The player whose config or playback quirks changed.
        :param requires_restart: Whether a setting changed that only applies to a new stream.
        """
        if not requires_restart or not player.active_source:
            return
        resume_queue = self.mass.player_queues.get(
            self.queue_id_for_source(player.player_id, player.active_source)
        )
        # if the PlayerQueue was playing, restart playback
        if resume_queue and resume_queue.state == PlaybackState.PLAYING:
            # always stop first to ensure the player uses the new config
            await self.mass.player_queues.stop(resume_queue.queue_id)
            # a timer keeps the context it is set in: the resume is no command that
            # starts a group
            with self.without_member_power_on():
                self.mass.call_later(
                    CONFIG_CHANGE_RESUME_DELAY,
                    self.mass.player_queues.resume,
                    resume_queue.queue_id,
                    False,
                )

    def _handle_group_dsp_change(
        self, player: Player, prev_group_members: list[str], new_group_members: list[str]
    ) -> None:
        """Handle DSP reload when group membership changes."""
        # reset cached group volume snapshot since membership changed
        player.extra_data.pop(ATTR_GROUP_VOLUME_SNAPSHOT, None)
        if player.synced_to and player.synced_to != player.player_id:
            # a sync child renders its leader's stream, so its own DSP setting cannot
            # require a restart (a leader that just became a child reports its members
            # as gone, which would otherwise read as the group shrinking)
            return
        prev_child_count = len(prev_group_members)
        new_child_count = len(new_group_members)
        is_player_group = player.type == PlayerType.GROUP

        # handle special case for PlayerGroups: since there are no leaders,
        # DSP still always work with a single player in the group.
        multi_device_dsp_threshold = 1 if is_player_group else 0

        prev_is_multiple_devices = prev_child_count > multi_device_dsp_threshold
        new_is_multiple_devices = new_child_count > multi_device_dsp_threshold

        if prev_is_multiple_devices == new_is_multiple_devices:
            return  # no change in multi-device status

        supports_multi_device_dsp = PlayerFeature.MULTI_DEVICE_DSP in player.supported_features

        dsp_enabled: bool
        if player.type == PlayerType.GROUP:
            # Since player groups do not have leaders, we will use the only child
            # that was in the group before and after the change
            if prev_is_multiple_devices:
                if childs := new_group_members:
                    # We shrank the group from multiple players to a single player
                    # So the now only child will control the DSP
                    dsp_enabled = self.mass.streams.audio.player_dsp_active(childs[0])
                else:
                    dsp_enabled = False
            elif childs := prev_group_members:
                # We grew the group from a single player to multiple players,
                # let's see if the previous single player had DSP enabled
                dsp_enabled = self.mass.streams.audio.player_dsp_active(childs[0])
            else:
                dsp_enabled = False
        else:
            dsp_enabled = self.mass.streams.audio.player_dsp_active(player.player_id)

        if dsp_enabled and not supports_multi_device_dsp:
            # We now know that the group configuration has changed so:
            # - multi-device DSP is not supported
            # - we switched from a group with multiple players to a single player
            #   (or vice versa)
            # - the leader has DSP enabled
            self.mass.create_task(
                self.mass.players.on_player_dsp_change(player.player_id, after_group_change=True)
            )

    async def _dsp_change_after_restart(
        self, player_id: str, changed_at: float, retries: int = DSP_RESTART_FOLLOW_UP_RETRIES
    ) -> None:
        """
        Apply a DSP change made during a restart, unless the restarted stream read it.

        :param player_id: The player whose DSP settings changed.
        :param changed_at: The monotonic time of the change.
        :param retries: How many more times to wait for the player to report playing.
        """
        dsp_config_id = self.mass.config.get_player_dsp_config_id(player_id)
        read = self.mass.streams.audio.dsp_read_since(dsp_config_id, changed_at)
        player = self.get_player(player_id)
        if (
            not read
            and retries > 0
            and player
            and player.playback_state != PlaybackState.PLAYING
            and not self._halted_by_command(player)
        ):
            # the restarted player may not report playing yet, which the change only waits for.
            # A stop or pause command since then ends the wait, as nothing will play
            self.mass.call_later(
                DSP_RESTART_SETTLE_SECONDS,
                self._dsp_change_after_restart,
                player_id,
                changed_at,
                retries - 1,
                task_id=f"dsp_change_after_restart_{player_id}",
            )
            return
        # a change that comes from here on gets a follow-up and a future of its own
        heard = self._dsp_follow_ups.pop(player_id)
        applied: asyncio.Future[float] | None = None
        try:
            if not read:
                applied = await self.on_player_dsp_change(player_id)
        finally:
            if applied is None:
                # read by the restarted stream, or the change could not be applied
                heard.set_result(self.mass.loop.time())
            else:
                applied.add_done_callback(lambda told: heard.set_result(told.result()))

    def _halted_by_command(self, player: Player) -> bool:
        """Return whether a stop or pause command halted the queue of a player since it played."""
        if (queue := self.get_active_queue(player)) is None:
            return False
        queue_data = self.mass.player_queues.queue_data_or_none(queue.queue_id)
        return queue_data is not None and queue_data.halted_by_command

    async def _resume_queue_after_dsp_change(
        self, player_id: str, queue_id: str, restarted: asyncio.Future[float]
    ) -> None:
        """
        Resume a queue to apply a DSP change, unless it moved, was emptied or stopped meanwhile.

        :param player_id: The player that held the queue when the restart was scheduled.
        :param queue_id: The queue to resume.
        :param restarted: Resolved with the event loop time at which this has run.
        """
        try:
            # a running command (e.g. a leadership transfer) may move the queue away meanwhile
            async with self.get_group_and_player_lock(player_id):
                queue = self.mass.player_queues.get(queue_id)
                if (
                    queue is None
                    or not queue.items
                    or self.mass.player_queues.queue_id_for(player_id) != queue_id
                ):
                    self.logger.debug(
                        "Not restarting queue %s after DSP change: it moved or is empty", queue_id
                    )
                    return
                player = self.get_player(player_id)
                queue_data = self.mass.player_queues.queue_data_or_none(queue_id)
                if (
                    player is None
                    or player.playback_state != PlaybackState.PLAYING
                    or (queue_data is not None and queue_data.halted_by_command)
                ):
                    # a stop or pause that held the lock is not undone, also while the player
                    # does not report the state it left yet
                    self.logger.debug(
                        "Not restarting queue %s after DSP change: it no longer plays", queue_id
                    )
                    return
                # restarted by the server itself, so it takes no other player's stream
                with self.without_member_power_on():
                    await self.mass.player_queues.resume(queue_id, False)
        finally:
            restarted.set_result(self.mass.loop.time())

    async def _restart_player_after_dsp_change(
        self, player_id: str, stop_called: bool, restarted: asyncio.Future[float]
    ) -> None:
        """
        Stop and start a player without a queue to apply a DSP change, unless it stopped.

        :param player_id: The player to restart.
        :param stop_called: Whether a stop was called on the owner of its playback when the
            restart was planned.
        :param restarted: Resolved with the event loop time at which this has run.
        """
        try:
            # a running command (e.g. a stop) may end the playback meanwhile, which stays ended
            async with self.get_group_and_player_lock(player_id):
                player = self.get_player(player_id)
                if (
                    player is None
                    or player.playback_state != PlaybackState.PLAYING
                    # a stop since, also while the player does not report the state it left yet
                    or (self.get_playback_owner(player).stop_called and not stop_called)
                ):
                    self.logger.debug(
                        "Not restarting %s after DSP change: it no longer plays", player_id
                    )
                    return
                self.logger.info("Restarting playback of Player %s after DSP change", player_id)
                # if the player is not using a queue, we need to stop and start playback, which
                # is no command that starts a group
                try:
                    with self.without_member_power_on():
                        await self.cmd_stop(player_id)
                        await self.cmd_play(player_id)
                except MusicAssistantError as err:
                    self.logger.warning(
                        "Could not restart playback of Player %s after DSP change: %s",
                        player_id,
                        err,
                    )
        finally:
            restarted.set_result(self.mass.loop.time())
