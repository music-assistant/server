"""
Calibration session orchestration of the Sendspin provider.

A session takes a set of speakers over, groups them onto a hidden Sendspin virtual
player and plays the calibration track on it, so a probe can measure one speaker at
a time. See CALIBRATION.md for the design.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from typing import TYPE_CHECKING, Any

from mashumaro import DataClassDictMixin
from music_assistant_models.constants import PLAYER_CONTROL_NONE
from music_assistant_models.enums import PlaybackState, PlayerFeature, PlayerType
from music_assistant_models.errors import (
    ActionUnavailable,
    InvalidDataError,
    PlayerUnavailableError,
    UnsupportedFeaturedException,
)

from music_assistant.helpers.shared_playback import (
    SENDSPIN_DOMAIN,
    SharedPlaybackSession,
    is_remote_session_host,
)

from .constants import MAX_SENDSPIN_STATIC_DELAY
from .multi_channel import SendspinMultiChannelPlayer

if TYPE_CHECKING:
    import logging
    from collections.abc import Callable, Coroutine, Mapping

    from music_assistant_models.media_items import AudioSource
    from music_assistant_models.player import PlayerMedia

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player
    from music_assistant.models.player_protocol import PlayerProtocol

    from .provider import SendspinProvider

# only seen in logs and diagnostics, the anchor is hidden from the UI
ANCHOR_DISPLAY_NAME = "Sendspin Calibration"

# An allowlist: Sendspin also registers display, visualizer and light players.
CALIBRATABLE_PLAYER_TYPES = (PlayerType.PLAYER, PlayerType.MULTI_CHANNEL)

# States in which a player is considered busy with the user's own content.
BUSY_PLAYBACK_STATES = (PlaybackState.PLAYING, PlaybackState.PAUSED)


class SilenceMethod(StrEnum):
    """How a session took a player out of the mix, and therefore how to put it back."""

    MUTE = "mute"
    VOLUME = "volume"


@dataclass
class CalibrationPlayer(DataClassDictMixin):
    """
    A speaker a calibration session can be run against, as the user sees it.

    :param player_id: Id of the player.
    :param name: Name of the player.
    :param busy: Whether it is playing or paused, which start_session refuses unless forced.
    :param adjustable: Whether MA can write the measured static delay to it.
    :param silent: Whether it is muted or at volume 0, which start_session refuses.
    """

    player_id: str
    name: str
    busy: bool
    adjustable: bool
    silent: bool


@dataclass
class CalibrationResult(DataClassDictMixin):
    """
    The static delays a session resolved, in milliseconds per player id.

    :param applied: The delay now set on each speaker MA could write to, replacing what it had.
    :param previous: The delay each of those speakers carried before the session.
    :param manual: For each speaker MA can not write to, the delay to add on the device itself.
    """

    applied: dict[str, int]
    previous: dict[str, int]
    manual: dict[str, int]


@dataclass
class CalibrationSessionState(DataClassDictMixin):
    """The state of a calibration session, as rendered by a client."""

    anchor_player_id: str
    player_ids: list[str]
    soloed_player_id: str | None
    streaming: bool


@dataclass(frozen=True, slots=True)
class StaticDelaySnapshot:
    """
    The static delay a session took off a member, and where to write it back to.

    :param sendspin_protocol_id: Id of the Sendspin protocol the delay came off.
    :param delay_ms: The delay, in milliseconds.
    :param carrier_id: Id of the protocol that carried the output then, None for a
        Sendspin client of its own.
    """

    sendspin_protocol_id: str
    delay_ms: int
    carrier_id: str | None


@dataclass(frozen=True, slots=True)
class PlayerSnapshot:
    """Everything a calibration session must put back on a player it commandeered."""

    player_id: str
    powered: bool
    synced_to: str | None
    active_group: str | None
    # the players that were synced to this one, without the player itself
    followers: tuple[str, ...]
    active_source: str | None
    current_media: PlayerMedia | None
    volume_level: int | None
    volume_muted: bool
    was_playing: bool


class CalibrationSession:
    """
    One running calibration session over a group of Sendspin players.

    Build it with :meth:`create`, start its stream with :meth:`begin`, walk the
    speakers with :meth:`solo`, and end it with :meth:`stop`. :meth:`stop` restores
    every player the session touched and is safe to call more than once.
    """

    def __init__(
        self,
        sendspin: SendspinProvider,
        shared_session: SharedPlaybackSession,
        snapshots: dict[str, PlayerSnapshot],
        on_owed_delays_changed: Callable[[Mapping[str, StaticDelaySnapshot]], None] | None = None,
    ) -> None:
        """Initialize the session. Use the :meth:`create` factory instead."""
        self.sendspin = sendspin
        self.mass: MusicAssistant = sendspin.mass
        self.logger: logging.Logger = sendspin.logger
        self.translation_owner = sendspin.translation_owner
        self._shared_session = shared_session
        self._snapshots = snapshots
        self._on_owed_delays_changed = on_owed_delays_changed
        # how far a stop got, so one that was cancelled part-way is picked up from there
        self._released: set[str] = set()
        self._restored: set[str] = set()
        self._anchor_closed = False
        self._torn_down = False
        self._silenced: dict[str, SilenceMethod] = {}
        # the delays this session zeroed and still owes back, by member id
        self._zeroed_delays: dict[str, StaticDelaySnapshot] = {}
        # the carrier each member MA can write a delay to is measured over, by member id
        self._measured_carriers: dict[str, str | None] = {}
        # the delay each of those members carried when the session took it
        self._delays_before: dict[str, int] = {}
        self._soloed_player_id: str | None = None
        self._stopped = False
        self._track: AudioSource | None = None

    @classmethod
    async def create(
        cls,
        sendspin: SendspinProvider,
        player_ids: list[str],
        force: bool = False,
        on_owed_delays_changed: Callable[[Mapping[str, StaticDelaySnapshot]], None] | None = None,
    ) -> CalibrationSession:
        """
        Take the given players over and group them onto a new calibration anchor.

        Every member is silenced and has its static delay set to zero. :meth:`stop` puts
        both back.

        :param sendspin: The Sendspin provider that owns the session.
        :param player_ids: The players to calibrate, in the order given.
        :param force: Take over players that are busy playing the user's own content.
        :param on_owed_delays_changed: Called with the static delays the session has
            taken off and not put back yet, each time that set changes.
        :raises InvalidDataError: If no players were given, or the same player twice.
        :raises PlayerUnavailableError: If a given player is unknown or unavailable.
        :raises UnsupportedFeaturedException: If a given player does not render over
            Sendspin, or has neither a mute nor a volume control.
        :raises ActionUnavailable: If a player is busy playing and ``force`` was not set,
            or if one could not be silenced.
        :return: The session, which is not streaming yet.
        """
        mass = sendspin.mass
        translation_owner = sendspin.translation_owner
        if not player_ids:
            raise InvalidDataError(
                "A calibration session needs at least one player",
                translation_key="calibration_no_players",
                translation_owner=translation_owner,
            )
        if len(set(player_ids)) != len(player_ids):
            raise InvalidDataError(
                "Duplicate player ids in the calibration session",
                translation_key="calibration_duplicate_players",
                translation_owner=translation_owner,
            )
        players = [_validate_player(sendspin, player_id) for player_id in player_ids]
        _reject_silent_players(players, translation_owner)
        if not force:
            _reject_busy_players(players, translation_owner)
        snapshots = {player.player_id: _snapshot(player) for player in players}
        shared_session = await SharedPlaybackSession.create_remote(
            mass,
            owner_instance_id=sendspin.instance_id,
            display_name=ANCHOR_DISPLAY_NAME,
        )
        # the session only owns what it managed to group and zero, so a failure halfway
        # restores those players and leaves the untouched ones alone
        session = cls(sendspin, shared_session, {}, on_owed_delays_changed)
        try:
            for player in players:
                try:
                    await shared_session.add_guest_listener(player.player_id)
                except asyncio.CancelledError:
                    # cut short, so it may have joined all the same: released either way
                    session._snapshots[player.player_id] = snapshots[player.player_id]
                    raise
                session._snapshots[player.player_id] = snapshots[player.player_id]
                # after the grouping: a mute only takes the lock that survives a group
                # volume change once the player is in the group
                await session._silence_member(player)
                await session._zero_static_delay(sendspin, player)
        except BaseException:
            # also a cancellation, e.g. the server going down while the session starts:
            # nothing else owns these players yet, so nothing else would put them back
            await session.stop()
            raise
        return session

    @property
    def anchor_player_id(self) -> str:
        """Return the player_id of the hidden anchor that leads the calibration group."""
        return self._shared_session.player_id

    @property
    def player_ids(self) -> list[str]:
        """Return the players this session commandeered, in the order given."""
        return list(self._snapshots)

    @property
    def soloed_player_id(self) -> str | None:
        """Return the player currently isolated for measurement, if any."""
        return self._soloed_player_id

    @property
    def stopped(self) -> bool:
        """Return whether this session has already been torn down."""
        return self._stopped

    @property
    def streaming(self) -> bool:
        """Return whether the anchor still plays the calibration track."""
        playing = self.mass.players.audio_sources.get(self.anchor_player_id)
        return (
            self._track is not None
            and playing is not None
            and not playing.paused
            and playing.source_id == self._track.item_id
            and playing.provider_instance_id == self.sendspin.instance_id
        )

    @property
    def state(self) -> CalibrationSessionState:
        """Return the session state a client renders its progress from."""
        return CalibrationSessionState(
            anchor_player_id=self.anchor_player_id,
            player_ids=self.player_ids,
            soloed_player_id=self._soloed_player_id,
            streaming=self.streaming,
        )

    async def begin(self, audio_source: AudioSource) -> None:
        """
        Start the calibration track on the anchor. Call it once per session.

        :param audio_source: The calibration AudioSource to stream.
        """
        self._track = audio_source
        # a live source is not queue content: it is selected on the player
        await self.mass.players.select_source(self.anchor_player_id, audio_source.uri)

    async def solo(self, player_id: str) -> None:
        """
        Make one member of the session audible and silence every other one.

        The stream keeps running. A probe should discard the first chirp periods after
        this returns.

        :param player_id: The member to isolate.
        :raises ActionUnavailable: If the session has been stopped, or another member
            could not be silenced.
        :raises InvalidDataError: If the given player is not a member of the session.
        :raises PlayerUnavailableError: If the member is no longer available.
        """
        if self._stopped:
            raise ActionUnavailable(
                "This calibration session has been stopped",
                translation_key="calibration_session_stopped",
                translation_owner=self.translation_owner,
            )
        if player_id not in self._snapshots:
            raise InvalidDataError(
                f"Player {player_id} is not part of this calibration session",
                translation_key="calibration_player_not_in_session",
                translation_args=[player_id],
                translation_owner=self.translation_owner,
            )
        # the target comes up before the others go down, and is never muted here, so
        # it has as long as this call takes to settle
        await self._unsilence(player_id)
        self._soloed_player_id = player_id
        audible: list[str] = []
        for other_id in self._snapshots:
            if other_id == player_id:
                continue
            await self._silence(other_id)
            # one that has gone can not be silenced, and is not heard either
            other = self._reachable_member(other_id)
            if other_id not in self._silenced and other is not None:
                audible.append(other.state.name)
        if audible:
            # a reading taken now would be of more than one speaker, with nothing to show it
            names = ", ".join(audible)
            raise ActionUnavailable(
                f"Player {names} could not be silenced for calibration",
                translation_key="calibration_player_not_silenced",
                translation_args=[names],
                translation_owner=self.translation_owner,
            )

    def is_measured_over(self, player_id: str, carrier_id: str | None) -> bool:
        """
        Return whether a member is still carried by the protocol it was measured over.

        :param player_id: The session member to check.
        :param carrier_id: Id of the protocol that carries the member's output now, None
            for a Sendspin client of its own.
        :return: True also for a member that accepted no static delay when the session
            took it.
        """
        if player_id not in self._measured_carriers:
            return True
        return self._measured_carriers[player_id] == carrier_id

    def static_delay_before(self, player_id: str) -> int | None:
        """
        Return the static delay a member carried when the session took it.

        :param player_id: The session member to look up.
        :return: The delay in milliseconds, None for a member that did not accept a
            static delay at that point.
        """
        return self._delays_before.get(player_id)

    def keep_applied_static_delay(self, player_id: str) -> None:
        """
        Keep the static delay now set on a member, instead of restoring its old one at stop.

        Call it for each member a correction was written to.

        :param player_id: The session member whose new delay must survive the stop.
        """
        if self._zeroed_delays.pop(player_id, None) is not None:
            self._report_owed_delays()

    async def stop(self) -> None:
        """
        End the session and restore every player it took over.

        Failures are logged, not raised. Safe to call more than once, and a call that
        was cancelled part-way is finished by the next one.
        """
        if self._torn_down:
            return
        # before anything is torn down: stopping the stream fires on_source_unselected,
        # which checks this flag to not start a second stop
        self._stopped = True
        self._soloed_player_id = None
        # nested so that neither the stream stop nor the restore can leave the
        # hidden anchor player registered behind them
        try:
            await self._stop_calibration_stream()
        finally:
            try:
                await self._restore_players()
            finally:
                await self._close_shared_session()
        self._torn_down = True

    async def _stop_calibration_stream(self) -> None:
        """Stop the calibration track on the anchor and let go of it as its source."""
        try:
            await self.mass.players.deselect_source(self.anchor_player_id)
        except Exception as err:  # noqa: BLE001
            # deliberately broad: a player provider can raise anything here, and it may
            # not keep the restore from running. CancelledError still propagates.
            self.logger.warning("Could not stop the calibration stream: %s", err)

    async def _restore_players(self) -> None:
        """Put delay, volume, mute, group membership, power and playback back as found."""
        # Every member leaves the calibration group before any of them is put back: a
        # member that was synced to another one can only rejoin it once that one is out.
        for snapshot in self._snapshots.values():
            if snapshot.player_id not in self._released:
                await self._release_player(snapshot)
                self._released.add(snapshot.player_id)
        for snapshot in self._snapshots.values():
            if snapshot.player_id not in self._restored:
                await self._restore_player(snapshot)
                self._restored.add(snapshot.player_id)
        self._report_stranded_static_delays()

    async def _release_player(self, snapshot: PlayerSnapshot) -> None:
        """Give a member its static delay back and take it out of the calibration group."""
        name = self._name_of(snapshot.player_id)
        # the delay goes first: leaving the group can take the Sendspin client offline
        await self._restore_step(
            name, "restore the static delay", self._restore_static_delay(snapshot.player_id)
        )
        player = self.mass.players.get_player(snapshot.player_id)
        if player is not None and player.state.available:
            await self._restore_step(
                name, "release from the calibration group", self._ungroup(player)
            )

    async def _restore_player(self, snapshot: PlayerSnapshot) -> None:
        """Put volume, mute, grouping, power and playback of a released player back."""
        player = self._reachable_member(snapshot.player_id)
        if player is None:
            self.logger.warning(
                "Can not restore player %s after calibration: it is no longer available",
                snapshot.player_id,
            )
            # neither can be put back on a player that is away, and nothing else will
            method = self._silenced.get(snapshot.player_id)
            if method == SilenceMethod.VOLUME:
                self.logger.warning(
                    "Player %s is left at volume 0 after calibration; set it back to %s by hand",
                    snapshot.player_id,
                    snapshot.volume_level,
                )
            elif method == SilenceMethod.MUTE:
                self.logger.warning(
                    "Player %s is left muted after calibration; unmute it by hand",
                    snapshot.player_id,
                )
            return
        name = player.state.name
        await self._restore_step(
            name, "restore the volume", self._restore_volume_and_mute(player, snapshot)
        )
        await self._restore_step(
            name, "restore the grouping", self._restore_grouping(player, snapshot)
        )
        await self._restore_step(
            name, "restore playback", self._restore_power_and_playback(player, snapshot)
        )

    def _name_of(self, player_id: str) -> str:
        """Return the name of a member for a log message, its id once it has gone."""
        player = self.mass.players.get_player(player_id)
        return player.state.name if player is not None else player_id

    def _reachable_member(self, player_id: str) -> Player | None:
        """Return a member that can take a command, None for one that has gone."""
        player = self.mass.players.get_player(player_id)
        return player if can_take_commands(self.sendspin, player) else None

    async def _restore_step(self, name: str, what: str, step: Coroutine[Any, Any, None]) -> None:
        """
        Run one restore step, logging rather than raising when it fails.

        :param name: The name of the player being restored, for the log message.
        :param what: What the step was trying to do, for the log message.
        :param step: The step to run.
        """
        try:
            await step
        except Exception as err:  # noqa: BLE001
            # deliberately broad: a player provider can raise anything here, and one
            # failed step may not strand the rest. CancelledError still propagates.
            self.logger.warning("Could not %s for player %s: %s", what, name, err)

    async def _zero_static_delay(self, sendspin: SendspinProvider, player: Player) -> None:
        """
        Set the static delay of a member to zero for the session, recording what it had.

        Does nothing for a member MA can not write a delay to, or one already at zero.

        :param sendspin: The Sendspin provider the delay is written through.
        :param player: The member to zero.
        """
        protocol = resolve_sendspin_protocol(player)
        if protocol is None or not sendspin.supports_player_static_delay(protocol.protocol_id):
            return
        carrier_id = sendspin.get_player_static_delay_carrier(protocol.protocol_id)
        self._measured_carriers[player.player_id] = carrier_id
        delay_ms = sendspin.get_player_static_delay(protocol.protocol_id)
        self._delays_before[player.player_id] = delay_ms
        if delay_ms == 0:
            return
        # recorded and reported ahead of the write: the zero is stored with the player,
        # and a server that goes down in between would not know what to put back
        self._zeroed_delays[player.player_id] = StaticDelaySnapshot(
            protocol.protocol_id, delay_ms, carrier_id
        )
        self._report_owed_delays()
        try:
            await sendspin.set_player_static_delay(protocol.protocol_id, 0)
        except Exception:
            # a write that did not land leaves nothing to undo
            del self._zeroed_delays[player.player_id]
            self._report_owed_delays()
            raise

    async def _restore_static_delay(self, player_id: str) -> None:
        """Give a member back the static delay this session took off it and still owes."""
        zeroed = self._zeroed_delays.get(player_id)
        if zeroed is None:
            return
        await put_static_delay_back(self.sendspin, zeroed)
        # dropped only once the value is back, so anything that raised above is still
        # owed and gets named by the sweep at the end of the restore
        del self._zeroed_delays[player_id]
        self._report_owed_delays()

    def _report_owed_delays(self) -> None:
        """Tell the owner of the session which static delays it still has to put back."""
        if self._on_owed_delays_changed is not None:
            self._on_owed_delays_changed(self._zeroed_delays)

    def _report_stranded_static_delays(self) -> None:
        """Warn about every static delay this session zeroed and could not put back."""
        for player_id, zeroed in self._zeroed_delays.items():
            self.logger.warning(
                "Player %s is left with a static delay of 0 after calibration; "
                "set it back to %s ms by hand",
                player_id,
                zeroed.delay_ms,
            )

    async def _ungroup(self, player: Player) -> None:
        """Release a player from the calibration group."""
        await self._shared_session.remove_guest_listener(player.player_id)

    async def _restore_volume_and_mute(self, player: Player, snapshot: PlayerSnapshot) -> None:
        """Undo the silencing this session applied to a player, and only that."""
        method = self._silenced.pop(player.player_id, None)
        if method is None:
            return
        try:
            if method == SilenceMethod.VOLUME and snapshot.volume_level is not None:
                await self.mass.players.set_volume_instantly(
                    player.player_id, snapshot.volume_level
                )
            elif method == SilenceMethod.MUTE:
                await self.mass.players.cmd_volume_mute(player.player_id, snapshot.volume_muted)
        except BaseException:
            # also on a cancellation: the record stays, so the stop still undoes this
            self._silenced[player.player_id] = method
            raise

    async def _restore_grouping(self, player: Player, snapshot: PlayerSnapshot) -> None:
        """Put a player back in the group it belonged to, or give it its own followers back."""
        await self._rejoin_previous_leader(player, snapshot)
        # a follower that is a member itself rejoins through its own snapshot
        followers = [
            follower_id
            for follower_id in snapshot.followers
            if follower_id not in self._snapshots
            and can_take_commands(self.sendspin, self.mass.players.get_player(follower_id))
        ]
        if followers:
            await self.mass.players.cmd_set_members(player.player_id, player_ids_to_add=followers)

    async def _rejoin_previous_leader(self, player: Player, snapshot: PlayerSnapshot) -> None:
        """
        Rejoin a player to the sync leader or group player it belonged to.

        A group that can not take members back is restarted instead, which re-forms
        it from its own configuration.
        """
        previous_leader = snapshot.synced_to or snapshot.active_group
        if previous_leader is None:
            return
        leader = self.mass.players.get_player(previous_leader)
        if leader is not None and PlayerFeature.SET_MEMBERS not in leader.state.supported_features:
            if snapshot.active_group == previous_leader and snapshot.was_playing:
                # restarted by the server itself, so it takes no other player's stream
                with self.mass.players.without_member_power_on():
                    await self.mass.players.cmd_play(previous_leader)
            return
        await self.mass.players.cmd_set_members(
            previous_leader, player_ids_to_add=[player.player_id]
        )

    async def _restore_power_and_playback(self, player: Player, snapshot: PlayerSnapshot) -> None:
        """Switch a player that was off back off, or resume what it was playing."""
        if not snapshot.powered:
            await self.mass.players.cmd_power(player.player_id, False)
            return
        # a member of a group is restarted by the group it rejoined
        if not snapshot.was_playing or snapshot.synced_to or snapshot.active_group:
            return
        # the player may have been on a plugin's source rather than its own
        # queue, so resume through the player controller with what it was playing;
        # resumed by the server itself, so it takes no other player's stream
        with self.mass.players.without_member_power_on():
            await self.mass.players.cmd_resume(
                player.player_id, snapshot.active_source, snapshot.current_media
            )

    async def _close_shared_session(self) -> None:
        """Remove the hidden anchor player and its queue, once."""
        if self._anchor_closed:
            return
        self._anchor_closed = True
        try:
            await self._shared_session.close()
        except Exception as err:  # noqa: BLE001
            # deliberately broad: nothing may propagate out of a teardown.
            # CancelledError still propagates.
            self.logger.warning("Could not remove the calibration anchor player: %s", err)

    async def _silence_member(self, player: Player) -> None:
        """
        Silence a member as the session takes it, raising when that fails.

        :param player: The member to silence.
        :raises ActionUnavailable: If the member could not be made inaudible.
        """
        await self._silence(player.player_id)
        if player.player_id not in self._silenced:
            raise ActionUnavailable(
                f"Player {player.state.name} could not be silenced for calibration",
                translation_key="calibration_player_not_silenced",
                translation_args=[player.state.name],
                translation_owner=self.translation_owner,
            )

    async def _silence(self, player_id: str) -> None:
        """Make a member inaudible, by its mute control or else by its volume."""
        # from the session's own record, not from live state: a volume command only
        # shows there once the client acknowledged it
        if player_id in self._silenced:
            return
        snapshot = self._snapshots[player_id]
        player = self._reachable_member(player_id)
        if player is None:
            return
        if player.state.mute_control != PLAYER_CONTROL_NONE:
            method = SilenceMethod.MUTE
        elif snapshot.volume_level is not None:
            # a Sendspin client only has a mute control when it implements
            # PlayerCommand.MUTE; volume zero silences the rest
            method = SilenceMethod.VOLUME
        else:
            self.logger.warning(
                "Can not take player %s out of the calibration mix: it has no usable control",
                player.state.name,
            )
            return
        try:
            if method == SilenceMethod.MUTE:
                await self.mass.players.cmd_volume_mute(player_id, True)
            else:
                await self.mass.players.set_volume_instantly(player_id, 0)
        except Exception as err:  # noqa: BLE001
            # deliberately broad: the caller decides what a member that is not
            # silenced means. CancelledError still propagates.
            self.logger.warning("Could not silence player %s: %s", player.state.name, err)
            return
        self._silenced[player_id] = method

    async def _unsilence(self, player_id: str) -> None:
        """
        Undo the silencing of the member that is about to be measured.

        :param player_id: The member to make audible.
        :raises PlayerUnavailableError: If the member is no longer available.
        """
        player = self._reachable_member(player_id)
        if player is None:
            name = self._name_of(player_id)
            raise PlayerUnavailableError(
                f"Player {name} is not available",
                translation_key="calibration_player_unavailable",
                translation_args=[name],
                translation_owner=self.translation_owner,
            )
        await self._restore_volume_and_mute(player, self._snapshots[player_id])


async def put_static_delay_back(sendspin: SendspinProvider, owed: StaticDelaySnapshot) -> None:
    """
    Give a Sendspin output back a static delay a calibration session took off it.

    An output that is not there to take it gets the delay in what is stored of it, which a
    bridge is given when it registers again. A Sendspin client of its own registers with the
    delay it kept, so the delay is logged for the user to set by hand.

    :param sendspin: The Sendspin provider the delay is written through.
    :param owed: The delay to put back, and where.
    """
    try:
        await sendspin.set_player_static_delay(
            owed.sendspin_protocol_id, owed.delay_ms, carrier_id=owed.carrier_id
        )
    except PlayerUnavailableError, UnsupportedFeaturedException:
        stored = sendspin.store_player_static_delay(
            owed.sendspin_protocol_id, owed.delay_ms, carrier_id=owed.carrier_id
        )
        if stored and owed.carrier_id is None:
            sendspin.logger.warning(
                "Could not put the static delay of %s back; set it to %s ms by hand",
                owed.sendspin_protocol_id,
                owed.delay_ms,
            )


def can_take_commands(sendspin: SendspinProvider, player: Player | None) -> bool:
    """
    Return whether a command sent to the given player reaches its speaker.

    :param sendspin: The Sendspin provider the speaker plays through.
    :param player: The player to check, None for one that is gone.
    """
    if player is None or not player.state.available:
        return False
    output = player.get_output_protocol_by_domain(SENDSPIN_DOMAIN)
    protocol = player.get_output_protocol(output.output_protocol_id) if output else None
    # a player stays available for a while after its Sendspin client dropped off
    return protocol is None or not sendspin.is_player_client_disconnected(protocol.protocol_id)


def is_silent(player: Player) -> bool:
    """
    Return whether the given player is muted or turned all the way down.

    :param player: The player to check.
    """
    return bool(player.state.volume_muted) or player.state.volume_level == 0


def resolve_sendspin_protocol(player: Player) -> PlayerProtocol | None:
    """
    Return the Sendspin protocol the given player renders audio through.

    :param player: The player to resolve.
    :return: The protocol, None when the player has no Sendspin output that can take a
        stream.
    """
    output = player.get_output_protocol_by_domain(SENDSPIN_DOMAIN)
    if output is None or not output.available:
        return None
    return player.get_output_protocol(output.output_protocol_id)


def is_eligible(mass: MusicAssistant, player: Player) -> bool:
    """
    Return whether the given player can take part in a calibration session.

    :param mass: MusicAssistant instance.
    :param player: The player to check.
    """
    if not player.state.available:
        return False
    if (protocol := resolve_sendspin_protocol(player)) is None:
        # only a speaker that renders over Sendspin can be given a Sendspin static delay
        return False
    if isinstance(protocol, SendspinMultiChannelPlayer):
        # each speaker of a set built in Music Assistant has an output delay of its own
        return False
    if player.state.type not in CALIBRATABLE_PLAYER_TYPES:
        return False
    if is_remote_session_host(mass, player.player_id):
        # the hidden anchor of a session (of a calibration or of a plugin) is not a speaker
        return False
    # A speaker that accepts no static delay is eligible all the same: it is measured,
    # and the others are normalised against it. One with neither a mute nor a volume
    # control can not be taken out of the mix.
    return (
        player.state.mute_control != PLAYER_CONTROL_NONE
        or player.state.volume_control != PLAYER_CONTROL_NONE
    )


def is_busy(player: Player) -> bool:
    """
    Return whether the given player is holding content of the user's own.

    :param player: The player to check.
    """
    return player.state.playback_state in BUSY_PLAYBACK_STATES


def resolve_static_delays(
    offsets_ms: Mapping[str, float],
    current_delays_ms: Mapping[str, int],
    translation_owner: str,
) -> dict[str, int]:
    """
    Turn a session's measured arrival offsets into absolute static delays.

    The earliest speaker gets 0, and every later one the delay that brings it forward
    to meet it.

    :param offsets_ms: Measured arrival offset per player id, in milliseconds.
    :param current_delays_ms: The static delay MA applies to each player of the group
        now, 0 for a player it applies none to. Its keys define the group.
    :param translation_owner: Translation owner for the errors raised here.
    :raises InvalidDataError: If no measurements were given, if ``offsets_ms`` does not
        cover exactly the group, if a measurement is not a finite number, or if one
        implies a delay beyond the range Sendspin carries.
    :return: The static delay to apply per player, in milliseconds.
    """
    if not offsets_ms:
        raise InvalidDataError(
            "No measurements were given to apply",
            translation_key="calibration_no_measurements",
            translation_owner=translation_owner,
        )
    _reject_uncovered_group(offsets_ms, current_delays_ms, translation_owner)
    # ahead of the minimum below: min() only returns a NaN that comes first
    _reject_unusable_offsets(offsets_ms, translation_owner)
    totals_ms = {
        player_id: offset_ms + current_delays_ms[player_id]
        for player_id, offset_ms in offsets_ms.items()
    }
    earliest_ms = min(totals_ms.values())
    # the earliest speaker lands on 0, so only the top of the range can be exceeded
    delays_ms = {
        player_id: round(total_ms - earliest_ms) for player_id, total_ms in totals_ms.items()
    }
    for player_id, delay_ms in delays_ms.items():
        if delay_ms > MAX_SENDSPIN_STATIC_DELAY:
            raise InvalidDataError(
                f"Measurements put player {player_id} {delay_ms} ms behind the earliest speaker, "
                f"more than the {MAX_SENDSPIN_STATIC_DELAY} ms Sendspin can correct",
                translation_key="calibration_delay_out_of_range",
                translation_args=[player_id, delay_ms, MAX_SENDSPIN_STATIC_DELAY],
                translation_owner=translation_owner,
            )
    return delays_ms


def _validate_player(sendspin: SendspinProvider, player_id: str) -> Player:
    """Return the player with the given id, if it can take part in a calibration session."""
    mass = sendspin.mass
    translation_owner = sendspin.translation_owner
    player = mass.players.get_player(player_id)
    if player is None or not can_take_commands(sendspin, player):
        # named as the user knows it, which only a player that is gone altogether is not
        name = player.state.name if player is not None else player_id
        raise PlayerUnavailableError(
            f"Player {name} is not available",
            translation_key="calibration_player_unavailable",
            translation_args=[name],
            translation_owner=translation_owner,
        )
    if not is_eligible(mass, player):
        raise UnsupportedFeaturedException(
            f"Player {player.state.name} can not take part in a calibration session",
            translation_key="calibration_player_not_eligible",
            translation_args=[player.state.name],
            translation_owner=translation_owner,
        )
    return player


def _reject_silent_players(players: list[Player], translation_owner: str) -> None:
    """Raise when any of the given players is muted or turned all the way down."""
    silent = [p for p in players if is_silent(p)]
    if not silent:
        return
    names = ", ".join(p.state.name for p in silent)
    raise ActionUnavailable(
        f"{names} is muted or turned all the way down; turn it up before calibrating",
        translation_key="calibration_player_silent",
        translation_args=[names],
        translation_owner=translation_owner,
    )


def _reject_busy_players(players: list[Player], translation_owner: str) -> None:
    """Raise when any of the given players is busy with the user's own content."""
    busy = [p for p in players if is_busy(p)]
    if not busy:
        return
    names = ", ".join(p.state.name for p in busy)
    raise ActionUnavailable(
        f"{names} is currently playing; stop it first or start the session with force",
        translation_key="calibration_player_busy",
        translation_args=[names],
        translation_owner=translation_owner,
    )


def _reject_uncovered_group(
    offsets_ms: Mapping[str, float],
    current_delays_ms: Mapping[str, int],
    translation_owner: str,
) -> None:
    """Raise unless the measurements cover exactly the players of the calibrated group."""
    if unknown_ids := offsets_ms.keys() - current_delays_ms.keys():
        player_id = min(unknown_ids)
        raise InvalidDataError(
            f"Player {player_id} is not part of this calibration session",
            translation_key="calibration_player_not_in_session",
            translation_args=[player_id],
            translation_owner=translation_owner,
        )
    if unmeasured_ids := current_delays_ms.keys() - offsets_ms.keys():
        player_id = min(unmeasured_ids)
        raise InvalidDataError(
            f"Player {player_id} was not measured, so the group can not be equalised",
            translation_key="calibration_player_not_measured",
            translation_args=[player_id],
            translation_owner=translation_owner,
        )


def _reject_unusable_offsets(offsets_ms: Mapping[str, float], translation_owner: str) -> None:
    """Raise when any measured offset is not a finite number."""
    for player_id, offset_ms in offsets_ms.items():
        if not isfinite(offset_ms):
            raise InvalidDataError(
                f"Measured offset {offset_ms} for player {player_id} is not a finite number",
                translation_key="calibration_offset_not_finite",
                translation_args=[player_id],
                translation_owner=translation_owner,
            )


def _snapshot(player: Player) -> PlayerSnapshot:
    """Capture everything a session must put back on the given player."""
    return PlayerSnapshot(
        player_id=player.player_id,
        # a player without power control has no power state to restore, so it counts
        # as powered - otherwise the restore would switch it off for good
        powered=player.state.power_control == PLAYER_CONTROL_NONE or bool(player.state.powered),
        synced_to=player.state.synced_to,
        active_group=player.state.active_group,
        followers=tuple(
            member_id for member_id in player.state.group_members if member_id != player.player_id
        ),
        active_source=player.state.active_source,
        current_media=player.state.current_media,
        volume_level=player.state.volume_level,
        volume_muted=bool(player.state.volume_muted),
        was_playing=player.state.playback_state == PlaybackState.PLAYING,
    )
